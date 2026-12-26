"""Compare two pinned revisions of a local repository with a trusted workload bundle."""

import hashlib
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal, Protocol

from packages.core.admission import AdmissionSpec, make_receipt
from packages.core.canonical import MAX_JSON_BYTES, SCHEMA, digest, parse_json_object
from packages.core.evidence import evaluate, parse_evidence
from packages.core.fields import ContractError
from packages.core.policy import parse_policy, policy_digest
from packages.core.workload import Case, Intervention, Workload, descriptor, parse_descriptor, parse_workload

from .dependencies import check_dependencies
from .docker_driver import DATABASE_IMAGE, DockerDriver, GuestError, GuestStopped
from .revisions import pin_revisions, repository_identity
from .source import SourceArchive, export_tree
from .supervisor import Plan, Supervisor

MODE = "revisions"
RUNNER_VERSION = "1"
MAX_FIXTURE_BYTES = 262_144
CompareMode = Literal["merge_base", "explicit"]


@dataclass(frozen=True, slots=True)
class Bundle:
    document: dict
    workload: Workload
    fixture: str
    digest: str


def load_bundle(directory: Path) -> Bundle:
    """Read a workload bundle. Its digest covers the document and the fixture together."""
    with (directory / "workload.json").open("rb") as stream:
        document = parse_json_object(stream.read(MAX_JSON_BYTES + 1))
    workload = parse_workload(document)
    fixture = b""
    if workload.fixture is not None:
        path = directory / workload.fixture
        if path.is_symlink():
            raise ContractError("The fixture may not be a symbolic link")
        with path.open("rb") as stream:
            fixture = stream.read(MAX_FIXTURE_BYTES + 1)
        if len(fixture) > MAX_FIXTURE_BYTES:
            raise ContractError("The fixture exceeds the size limit")
        fixture = fixture.replace(b"\r\n", b"\n")
    identity = digest({"workload": document, "fixture_sha256": hashlib.sha256(fixture).hexdigest()})
    return Bundle(document, workload, fixture.decode("utf-8"), identity)


def select_cases(workload: Workload, names: tuple[str, ...]) -> tuple[Case, ...]:
    if not names:
        return workload.cases
    chosen = tuple(case for case in workload.cases if case.key in names)
    if len(chosen) != len(set(names)):
        raise ContractError("A selected case is absent from the workload")
    return chosen


def _select_intervention(workload: Workload, name: str | None) -> tuple[Intervention, ...]:
    if name is None:
        return ()
    chosen = tuple(item for item in workload.interventions if item.key == name)
    if not chosen:
        raise ContractError("The intervention is not registered in the workload")
    return chosen


@dataclass(frozen=True, slots=True)
class Request:
    repo: Path
    base: str
    head: str
    policy: dict
    bundle: Bundle
    cases: tuple[str, ...] = ()
    intervention: str | None = None
    mode: CompareMode = "merge_base"
    verifies: dict | None = None
    admission: AdmissionSpec | None = None


class ImageMetadata(Protocol):
    isolation: str
    resources: str

    def image(self) -> str: ...
    def installed(self) -> dict[str, str]: ...


class Prepared:
    """A comparison whose sources, dependencies and identity are all pinned."""

    def __init__(self, request: Request, driver: ImageMetadata) -> None:
        parse_policy(request.policy)
        self.request = request
        workload = request.bundle.workload
        self.cases = select_cases(workload, request.cases)
        self.interventions = _select_intervention(workload, request.intervention)
        pins = pin_revisions(request.repo, request.base, request.head)
        base = pins.merge_base if request.mode == "merge_base" else pins.base
        self.base: SourceArchive = export_tree(request.repo, base.tree)
        self.head: SourceArchive = export_tree(request.repo, pins.head.tree)
        image = driver.image()
        installed = driver.installed()
        lockfiles = {
            arm: check_dependencies(source, installed) for arm, source in (("base", self.base), ("head", self.head))
        }
        self.manifest: dict = {
            "schema": SCHEMA,
            "mode": MODE,
            "comparison": request.mode,
            "repository": repository_identity(request.repo, base, pins.object_format),
            "base": base.sha,
            "head": pins.head.sha,
            "requested_base": pins.base.sha,
            "merge_base": pins.merge_base.sha,
            "object_format": pins.object_format,
            "source_sha256": {"base": self.base.sha256, "head": self.head.sha256},
            "lockfile_sha256": {
                arm: hashlib.sha256(source.files[lockfiles[arm]]).hexdigest()
                for arm, source in (("base", self.base), ("head", self.head))
            },
            "cases": [case.key for case in self.cases],
            "interventions": [asdict(item) for item in self.interventions],
            "pairs": 3,
            "policy_sha256": policy_digest(request.policy),
            "workload": {"key": workload.key, "version": workload.version, "digest": request.bundle.digest},
            "runner": {
                "version": RUNNER_VERSION, "image": image, "database_image": DATABASE_IMAGE,
                "isolation": driver.isolation, "resources": driver.resources,
            },
        }
        self.manifest["descriptor"] = self.descriptor()
        self.manifest["case_provenance"] = {
            case.key: {
                "fixture_sha256": digest({"bundle_sha256": request.bundle.digest, "case": asdict(case)}),
                "seed": 0,  # the verifier feeds fixed, scripted inputs; not a claim about the application's RNG
                "environment": {
                    "runner": RUNNER_VERSION, "image": image, "database": workload.database,
                    "database_image": DATABASE_IMAGE, "isolation": driver.isolation, "resources": driver.resources,
                },
                "oracle": "verifier.http version 1",
            }
            for case in self.cases
        }
        if request.verifies:
            self.manifest["verifies"] = request.verifies
        if request.admission is not None:
            licence = request.admission.source_licence
            for side, source in (("base", self.base), ("head", self.head)):
                actual = source.files.get(licence["path"])
                if actual is None or hashlib.sha256(actual).hexdigest() != licence[f"{side}_sha256"]:
                    raise ContractError(f"Benchmark admission {side} licence evidence mismatch")
            self.manifest["admission"] = make_receipt(request.admission, self.manifest)

    def descriptor(self) -> dict:
        """Describe only the selected cases, so a partial selection has matching coverage."""
        summary = descriptor(self.request.bundle.workload, self.request.bundle.document)
        selected = {case.key for case in self.cases}
        return {**summary, "cases": [case for case in summary["cases"] if case["key"] in selected]}

    def terminal_evidence(self, comparison_digest: str, terminal: str) -> dict:
        """Keep an interrupted comparison auditable without inventing attempts, samples or findings."""
        records = self.manifest["case_provenance"]
        return {
            "schema": SCHEMA, "comparison_digest": comparison_digest, "terminal": terminal,
            "observations": {
                side: [{"case": case.key, "metric": metric, "samples": []}
                       for case in self.cases for metric in case.metrics]
                for side in ("base", "head")
            },
            "cases": {name: {"provenance_sha256": digest(item), "sources": {}, "base": [], "head": []}
                      for name, item in records.items()},
            "environment": records[self.cases[0].key]["environment"],
            "limitations": [{"code": terminal, "detail": "Execution stopped before a complete comparison"}],
        }

    def plan(self, comparison_digest: str) -> Plan:
        return Plan(
            run=comparison_digest[:32],
            comparison_digest=comparison_digest,
            workload=self.request.bundle.workload,
            fixture=self.request.bundle.fixture,
            base=self.base.data,
            head=self.head.data,
            cases=self.cases,
            interventions=self.interventions,
            environment={
                "runner": RUNNER_VERSION, "image": self.manifest["runner"]["image"],
                "database": self.request.bundle.workload.database, "database_image": DATABASE_IMAGE,
            },
            provenance={name: digest(value) for name, value in self.manifest["case_provenance"].items()},
        )
    def execute(self, driver: DockerDriver, comparison_digest: str, stop: threading.Event | None = None) -> dict:
        return Supervisor(driver, stop).run(self.plan(comparison_digest))


def compare_revisions(
    request: Request, driver: DockerDriver, stop: threading.Event | None = None,
    progress: Callable[[str], None] = lambda _: None, *, record_terminal: bool = False,
    validate_pins: Callable[[dict], None] | None = None,
) -> dict:
    """Run one comparison and return its manifest, report and evidence."""
    progress("Pinning revisions and preparing the runner image")
    driver.sweep()
    prepared = Prepared(request, driver)
    if validate_pins is not None:
        validate_pins(prepared.manifest)
    progress(f"Measuring {len(prepared.cases)} cases in three fresh pairs")
    comparison_digest = digest(prepared.manifest)
    try:
        evidence = prepared.execute(driver, comparison_digest, stop)
    except (GuestStopped, KeyboardInterrupt):
        if not record_terminal:
            raise
        evidence = prepared.terminal_evidence(comparison_digest, "cancelled")
    except GuestError:
        if not record_terminal:
            raise
        evidence = prepared.terminal_evidence(comparison_digest, "failed_run")
    report = evaluate(parse_evidence(evidence), request.policy, parse_descriptor(prepared.descriptor()))
    return {"manifest": prepared.manifest, "report": report, "evidence": evidence}
