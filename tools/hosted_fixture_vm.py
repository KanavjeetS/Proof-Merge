"""Owned-fixture-only verification across distinct standard GitHub-hosted VM jobs.

No external repo, live provider, artifact storage, deployment or arbitrary workload
input is supported. The individual unsigned receipts are passed as job outputs.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from packages.core.canonical import SCHEMA, canonical_json, digest, is_digest, parse_json_object
from packages.core.compare import REQUIRED_PAIRS
from packages.core.evidence import evaluate, parse_evidence
from packages.core.fields import integer, record, string
from packages.core.policy import DEFAULT_POLICY, MODEL_ATTEMPTS, ORACLE_FAILURES, SQL_READS
from packages.core.workload import parse_descriptor
from services.runner.comparison import ImageMetadata, Prepared, Request, load_bundle
from services.runner.dependencies import parse_lock
from services.runner.docker_driver import DATABASE_IMAGE, ROOT, DockerDriver, GuestError
from services.runner.supervisor import Supervisor
from tests.repositories import BUNDLE, PROBE, commit, create, git, reference_revision

REPOSITORY = "KanavjeetS/Proof-Merge"
BRANCH = "codex/enterprise-evidence-hardening"
CASES = ("orders-20", "orders-empty", "support-ticket")
ARMS = ("base", "head")
MAX_RECEIPT_BYTES = 24 * 1024
PROBE_SHA = hashlib.sha256(PROBE.encode()).hexdigest()
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")


def _image_id(value: object) -> str:
    if not isinstance(value, str) or not _IMAGE_ID.fullmatch(value):
        raise ValueError("Expected an immutable Docker image ID")
    return value


def _ci_context(expected_commit: str) -> dict:
    """Fail closed outside the dedicated owned public PR workflow's standard Linux jobs."""
    if (os.environ.get("GITHUB_REPOSITORY", "").casefold() != REPOSITORY.casefold()
            or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
            or os.environ.get("GITHUB_HEAD_REF") != BRANCH
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("RUNNER_OS") != "Linux" or os.environ.get("RUNNER_ARCH") != "X64"):
        raise ValueError("This command is restricted to the owned standard hosted fixture workflow")
    if not re.fullmatch(r"[0-9a-f]{40}", expected_commit):
        raise ValueError("Expected an exact source commit")
    if git(ROOT, "rev-parse", "HEAD") != expected_commit or git(ROOT, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("The checked-out owned source differs from the requested clean commit")
    # Do not emit raw machine identity. Distinct boot hashes are consistency
    # checks; they are not cryptographic host attestations.
    boot = Path("/proc/sys/kernel/random/boot_id").read_bytes().strip()
    if not re.fullmatch(rb"[0-9a-f-]{36}", boot):
        raise ValueError("Linux boot identity is unavailable")
    run_id, attempt = (os.environ.get(name, "") for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    if not all(re.fullmatch(r"[1-9][0-9]{0,20}", value) for value in (run_id, attempt)):
        raise ValueError("Hosted workflow identity is unavailable")
    return {"repo": REPOSITORY, "commit": expected_commit, "tree": git(ROOT, "rev-parse", "HEAD^{tree}"),
            "run_id": run_id, "attempt": attempt, "runner": "github-hosted/ubuntu-24.04/x64",
            "image_version": os.environ.get("ImageVersion", "unreported"),  # noqa: SIM112 - GitHub runner uses this case
            "kernel": platform.release(),
            "python": platform.python_version(), "boot_sha256": hashlib.sha256(boot).hexdigest()}


def _prepare(root: Path, metadata: ImageMetadata) -> Prepared:
    """Build pinned Git fixture arms from the exact owned reference files and containment probe."""
    repo = create(root / "fixture")
    revisions = {}
    for side in ARMS:
        files = reference_revision(side)
        files["app/main.py"] += PROBE.encode()
        revisions[side] = commit(repo, files, side)
    request = Request(repo, revisions["base"], revisions["head"], DEFAULT_POLICY, load_bundle(BUNDLE),
                      CASES, mode="explicit")
    return Prepared(request, metadata)


@dataclass(frozen=True, slots=True)
class _ExpectedImage:
    """Metadata for independent aggregate-side source/policy/fixture reconciliation; never executes code."""
    image_id: str
    isolation = DockerDriver.isolation
    resources = DockerDriver.resources

    def image(self) -> str:
        return _image_id(self.image_id)

    def installed(self) -> dict[str, str]:
        return parse_lock((ROOT / "services/runner/image/requirements.lock").read_text("utf-8"))



def _validate_arm(data: dict, manifest: dict, arm: str, pair: int) -> None:
    """Validate and allowlist raw owned-fixture measurements before any job output."""
    record(data, "one-arm measurement", ("observations", "cases", "limitations", "timing"))
    descriptor = parse_descriptor(manifest["descriptor"])
    required = set(descriptor.required)
    timing = record(data["timing"], "one-arm timing", ("startup-ms", "arms"))
    integer(timing["startup-ms"], "startup-ms", 900_000)
    if data["limitations"] or integer(timing["arms"], "arms", 1, 1) != 1:
        raise ValueError("Fixture arm did not complete; no success receipt will be emitted")
    observations = {}
    for raw in data["observations"]:
        row = record(raw, "one-arm observation", ("case", "metric", "samples"))
        key = row["case"], row["metric"]
        if (key in observations or key not in required or not isinstance(row["samples"], list)
                or len(row["samples"]) != 1):
            raise ValueError("Fixture arm telemetry is missing, duplicated or unexpected")
        observations[key] = integer(row["samples"][0], "observed count", 1_000_000)
    if set(observations) != required:
        raise ValueError("Fixture arm telemetry is incomplete")
    other = "head" if arm == "base" else "base"
    sources = {ORACLE_FAILURES: "verifier.http", SQL_READS: "pg_stat_statements",
               MODEL_ATTEMPTS: "verifier.model_gateway"}
    cases = {}
    for name, raw in record(data["cases"], "one-arm cases", CASES).items():
        row = record(raw, "one-arm case", ("sources", "input_size", "provenance_sha256", "attempt"))
        attempt = row["attempt"]
        expected = next(entry for entry in manifest["descriptor"]["cases"] if entry["key"] == name)
        if (row["provenance_sha256"] != digest(manifest["case_provenance"][name])
                or row["input_size"] != expected["input_size"] or attempt["pair"] != pair
                or attempt["oracle"] != "ok" or attempt["http_status"] != 200):
            raise ValueError("Fixture case provenance, pair or response oracle does not match")
        expected_sources = {metric: {"source": sources[metric], "version": "1", "completeness": "authoritative"}
                            for case, metric in required if case == name}
        if row["sources"] != expected_sources:
            raise ValueError("Fixture telemetry is not the known authoritative source")
        if any(read["operation"] not in {"SELECT", "SELECT orders", "SELECT items"} for read in attempt["sql"]):
            raise ValueError("Fixture SQL operation is not allowlisted")
        if any(call["operation"] != "classify-a" or call["model"] != "fixture-classifier-v1"
               or call["outcome"] != "success" for call in attempt["model"]):
            raise ValueError("Fixture model operation is not allowlisted")
        cases[name] = {key: row[key] for key in ("sources", "input_size", "provenance_sha256")}
        cases[name].update({arm: [attempt], other: []})
    # The core validates schema, bounded redacted fields, and counts against the
    # recorded attempts. Pad unused earlier pairs with missingness, never values.
    parse_evidence({"schema": SCHEMA, "comparison_digest": digest(manifest), "cases": cases,
                    "environment": manifest["case_provenance"][CASES[0]]["environment"],
                    "observations": {other: [], arm: [{"case": name, "metric": metric,
                      "samples": [None] * (pair - 1) + [value]} for (name, metric), value in observations.items()]}})

def measure(prepared: Prepared, driver: DockerDriver, context: dict, arm: str, pair: int) -> dict:
    """Collect redacted raw observations from one contained guest arm in one job."""
    if driver.survivors():
        raise ValueError("The fresh hosted job already contains labelled guests")
    manifest = prepared.manifest
    measurement = Supervisor(driver).one_arm(prepared.plan(digest(manifest)), arm, pair)
    if driver.survivors():
        raise ValueError("Fixture guest cleanup failed")
    _validate_arm(measurement, manifest, arm, pair)
    receipt = {"schema": SCHEMA, "context": context, "arm": arm, "pair": pair, "manifest": manifest,
               "measurement": measurement, "containment_probe_sha256": PROBE_SHA, "cleanup": "empty",
               "database_image_id": _image_id(driver.docker("image", "inspect", DATABASE_IMAGE, "--format", "{{.Id}}")),
               "docker_version": driver.check()}
    envelope = {"receipt": receipt, "sha256": digest(receipt)}
    # Bound the wire representation before touching GITHUB_OUTPUT. No raw source,
    # prompts, SQL literals, host identifiers, credentials or build archives leave the job.
    if len(canonical_json(envelope)) > MAX_RECEIPT_BYTES:
        raise ValueError("Fixture arm receipt exceeded its size limit")
    return envelope


def _read_receipt(envelope: dict, context: dict, arm: str, pair: int) -> dict:
    if len(canonical_json(envelope)) > MAX_RECEIPT_BYTES:
        raise ValueError("Fixture arm receipt exceeded its size limit")
    fields = record(envelope, "arm envelope", ("receipt", "sha256"))
    receipt = record(fields["receipt"], "arm receipt", ("schema", "context", "arm", "pair", "manifest", "measurement",
                      "containment_probe_sha256", "cleanup", "database_image_id", "docker_version"))
    if digest(receipt) != fields["sha256"] or type(receipt["schema"]) is not int or receipt["schema"] != SCHEMA:
        raise ValueError("Fixture arm receipt digest or schema is invalid")
    if receipt["arm"] != arm or integer(receipt["pair"], "pair", REQUIRED_PAIRS, 1) != pair:
        raise ValueError("Fixture receipt is assigned to the wrong arm or pair")
    seen = record(receipt["context"], "host context", context)
    shared = ("repo", "commit", "tree", "run_id", "attempt", "runner")
    if any(seen[key] != context[key] for key in shared) or not is_digest(seen["boot_sha256"]):
        raise ValueError("Fixture arm was measured on a different workflow revision or attempt")
    for key, value in (("image_version", seen["image_version"]), ("kernel", seen["kernel"]),
                       ("python", seen["python"]), ("docker_version", receipt["docker_version"])):
        # Version-only labels may enter a Markdown table. Reject missing/sentinel or markup values.
        if not re.fullmatch(r"[0-9][0-9A-Za-z.+_-]{0,127}", string(value, key, 128)):
            raise ValueError("Expected a reported, version-shaped hosted runtime identifier")
    if receipt["containment_probe_sha256"] != PROBE_SHA or receipt["cleanup"] != "empty":
        raise ValueError("Fixture containment probe or cleanup evidence is absent")
    _image_id(receipt["database_image_id"])
    _image_id(receipt["manifest"]["runner"]["image"])
    return receipt


def _reconcile(envelopes: dict[tuple[str, int], dict], context: dict) -> dict:
    """Check all six arms; never use the aggregate machine as a seventh measured runtime."""
    order = [(arm, pair) for pair in range(1, REQUIRED_PAIRS + 1) for arm in ARMS]
    if set(envelopes) != set(order):
        raise ValueError("Exactly six distinct fixture arm receipts are required")
    received = [_read_receipt(envelopes[(arm, pair)], context, arm, pair) for arm, pair in order]
    if len({item["context"]["boot_sha256"] for item in received}) != len(order):
        raise ValueError("Fixture arms did not report six distinct Linux boots")
    first = received[0]
    image = first["manifest"]["runner"]["image"]
    # Reconstruct approved Git source, workload, policy and per-case digests on
    # the aggregation job. The image ID is supplied by the measuring hosts and
    # must be exactly identical across every arm, not merely a mutable tag.
    with tempfile.TemporaryDirectory() as directory:
        expected_manifest = _prepare(Path(directory), _ExpectedImage(image)).manifest
    comparison_digest = digest(expected_manifest)
    stable = ("image_version", "python")
    strata: dict[str, list[str]] = {}
    for item in received:
        if digest(item["manifest"]) != comparison_digest:
            raise ValueError("Fixture arms differ in immutable image, source, policy or workload")
        if item["database_image_id"] != first["database_image_id"] or item["docker_version"] != first["docker_version"]:
            raise ValueError("Fixture arms used different PostgreSQL images or Docker versions")
        if any(item["context"][key] != first["context"][key] for key in stable):
            raise ValueError("Fixture arms used different hosted runtime versions")
        strata.setdefault(item["context"]["kernel"], []).append(f"{item['pair']}-{item['arm']}")
    descriptor = parse_descriptor(expected_manifest["descriptor"])
    required = set(descriptor.required)
    cases: dict[str, dict] = {name: {"base": [], "head": []} for name in CASES}
    samples: dict[str, dict[tuple[str, str], list[int]]] = {arm: {metric: [] for metric in required} for arm in ARMS}
    for item in received:
        arm, pair = item["arm"], item["pair"]
        _validate_arm(item["measurement"], expected_manifest, arm, pair)
        data = record(item["measurement"], "one-arm measurement", ("observations", "cases", "limitations", "timing"))
        timing = record(data["timing"], "one-arm timing", ("startup-ms", "arms"))
        if data["limitations"] or integer(timing["arms"], "arms", 1, 1) != 1:
            raise ValueError("Fixture arm has missing measurements")
        integer(timing["startup-ms"], "startup-ms", 900_000)
        observed = {}
        for raw in data["observations"]:
            row = record(raw, "one-arm observation", ("case", "metric", "samples"))
            key = row["case"], row["metric"]
            if (key in observed or key not in required or not isinstance(row["samples"], list)
                    or len(row["samples"]) != 1):
                raise ValueError("Fixture arm telemetry is missing, duplicated or unexpected")
            observed[key] = integer(row["samples"][0], "observed count", 1_000_000)
        if set(observed) != required:
            raise ValueError("Fixture arm telemetry is incomplete")
        for key, count in observed.items():
            samples[arm][key].append(count)
        for name, raw in record(data["cases"], "one-arm cases", CASES).items():
            row = record(raw, "one-arm case", ("sources", "input_size", "provenance_sha256", "attempt"))
            expected = next(entry for entry in expected_manifest["descriptor"]["cases"] if entry["key"] == name)
            if (row["provenance_sha256"] != digest(expected_manifest["case_provenance"][name])
                    or row["input_size"] != expected["input_size"] or row["attempt"]["pair"] != pair
                    or row["attempt"]["oracle"] != "ok" or row["attempt"]["http_status"] != 200):
                raise ValueError("Fixture case provenance, pair or response oracle does not match")
            source = {key: row[key] for key in ("sources", "input_size", "provenance_sha256")}
            if "sources" in cases[name] and any(
                digest(cases[name][key]) != digest(value) for key, value in source.items()
            ):
                raise ValueError("Fixture telemetry provenance differs between arms")
            cases[name].update(source)
            cases[name][arm].append(row["attempt"])
    evidence = {"schema": SCHEMA, "comparison_digest": comparison_digest,
                "observations": {arm: [{"case": name, "metric": metric, "samples": values}
                                      for (name, metric), values in sorted(samples[arm].items())] for arm in ARMS},
                "cases": cases, "environment": expected_manifest["case_provenance"][CASES[0]]["environment"]}
    report = evaluate(parse_evidence(evidence), DEFAULT_POLICY, descriptor)
    expected_counts = {("orders-20", SQL_READS): (1, 21), ("orders-empty", SQL_READS): (1, 1),
                       ("support-ticket", MODEL_ATTEMPTS): (1, 2),
                       **{(name, ORACLE_FAILURES): (0, 0) for name in CASES}}
    observed_counts = {(row["case"], row["metric"]): (row["base"], row["head"]) for row in report["measurements"]}
    if (report["verdict"] != "fail" or report["missingness"] or observed_counts != expected_counts
            or any((row["base_samples"], row["head_samples"]) !=
                   ([expected_counts[(row["case"], row["metric"])][0]] * REQUIRED_PAIRS,
                    [expected_counts[(row["case"], row["metric"])][1]] * REQUIRED_PAIRS)
                   for row in report["measurements"])):
        raise ValueError("The owned fixture did not reproduce the expected defects and clean controls in all pairs")
    if any(report["usage"][arm]["provenance"] != "simulated" or report["usage"][arm]["models"] !=
           {"fixture-classifier-v1": REQUIRED_PAIRS * (1 if arm == "base" else 2)} for arm in ARMS):
        raise ValueError("The model attempt evidence is not the known offline fixture")
    return {"schema": SCHEMA, "kind": "owned-fixture-count-reconciliation", "scope": "synthetic-development-only",
            "host_boundary": "distinct standard GitHub-hosted jobs; contained Docker guest, no VM attestation",
            "context": context, "arm_boots": [item["context"]["boot_sha256"] for item in received],
            "arm_receipts": [envelopes[key]["sha256"] for key in order], "manifest": expected_manifest,
            "comparison_sha256": comparison_digest, "evidence_sha256": digest(evidence),
            "measurements": report["measurements"], "verdict": report["verdict"],
            "model_usage": "simulated local gateway, no live provider traffic", "containment_probe_sha256": PROBE_SHA,
            "database_image_id": first["database_image_id"], "docker_version": first["docker_version"],
            "arm_runtime": {key: first["context"][key] for key in stable}, "kernel_strata": strata}


def _live_reconciliation(envelopes: dict[tuple[str, int], dict], context: dict) -> dict:
    record = _reconcile(envelopes, context)
    if not is_digest(context["boot_sha256"]) or context["boot_sha256"] in record["arm_boots"]:
        raise ValueError("Fixture arms and aggregation did not report distinct Linux boots")
    return record


def _strict_card(record: dict) -> dict:
    if len(record["kernel_strata"]) != 1:
        raise ValueError("Fixture arms used different hosted runtime versions (kernel); strict comparison rejected")
    return {**record, "kind": "owned-fixture-hosted-job-verification"}


def assemble(envelopes: dict[tuple[str, int], dict], context: dict) -> dict:
    """Exact-runtime aggregate; a portability observation does not satisfy this contract."""
    return _strict_card(_live_reconciliation(envelopes, context))


def _portability_summary(card: dict) -> str:
    # Called only after source, images, boots, all raw counts, oracles and cleanup validate.
    lines = ["## Owned synthetic fixture: count portability (not a strict comparison)", "",
             "All six assigned arms were included, across six distinct measuring boots. "
             "Each produced its prescribed counts and all 18 response oracles passed.",
             "", "| Observed kernel | Assigned pair-side arms |", "| --- | --- |"]
    for kernel, arms in sorted(card["kernel_strata"].items()):
        lines.append(f"| `{kernel}` | {', '.join(arms)} |")
    lines.extend(["", f"App image: `{card['manifest']['runner']['image']}`",
                  f"Database image: `{card['database_image_id']}`",
                  f"Runner image: `{card['arm_runtime']['image_version']}`; Python: `{card['arm_runtime']['python']}`; "
                  f"Docker: `{card['docker_version']}`", "",
                  "Every pair: populated orders 1 → 21 SQL reads; empty orders 1 → 1; scripted model attempts 1 → 2.",
                  f"Comparison digest: `{card['comparison_sha256']}`; evidence digest: `{card['evidence_sha256']}`.",
                  "", "Individual strata need not include both sides. No claim of equal timings or cross-kernel "
                  "causality, no external benchmark, enforcement authorization or VM attestation."])
    if len(card["kernel_strata"]) != 1:
        lines.append("**Mixed kernels: portability only. The strict exact-runtime gate fails.**")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    arm = commands.add_parser("arm")
    arm.add_argument("--side", choices=ARMS, required=True)
    arm.add_argument("--pair", type=int, choices=range(1, REQUIRED_PAIRS + 1), required=True)
    commands.add_parser("aggregate")
    args = parser.parse_args(argv)
    try:
        context = _ci_context(args.commit)
        if args.command == "arm":
            with tempfile.TemporaryDirectory() as directory:
                driver = DockerDriver(reproducible=True)
                result = measure(_prepare(Path(directory), driver), driver, context, args.side, args.pair)
            encoded = canonical_json(result).decode("ascii")
            with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.write(f"receipt={encoded}\n")
            print(encoded)
        else:
            envelopes = {}
            for pair in range(1, REQUIRED_PAIRS + 1):
                for side in ARMS:
                    raw = os.environ.get(f"PM_RECEIPT_{pair}_{side.upper()}", "").encode()
                    if not raw or len(raw) > MAX_RECEIPT_BYTES:
                        raise ValueError("Missing or oversized upstream fixture receipt")
                    envelopes[side, pair] = parse_json_object(raw)
            card = _live_reconciliation(envelopes, context)
            summary = Path(os.environ["GITHUB_STEP_SUMMARY"])
            with summary.open("a", encoding="utf-8") as output:
                output.write(_portability_summary(card))
            result = _strict_card(card)  # May fail the job AFTER publishing the distinct, weaker observation.
            print(json.dumps(result, indent=2))
            with summary.open("a", encoding="utf-8") as output:
                output.write("\n## Exact hosted runtime: verified for this owned synthetic fixture\n\n")
                output.write(f"Comparison SHA-256: `{result['comparison_sha256']}`\n\n")
                output.write("Detected both known defects, preserved the clean control and verified all oracles. "
                             "No external holdout or VM-grade attestation. See raw bounded arm receipts in job logs.\n")
        return 0
    except (OSError, ValueError, KeyError, TypeError, GuestError) as exc:
        print(f"hosted fixture: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
