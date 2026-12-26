"""Label-blind preflight and opt-in execution on a disposable runner host.

No source is downloaded or imported on the host. The registry, frozen ledger,
policy and trusted workload paths must come from the independent curator.
"""

import argparse
import hashlib
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

from packages.cli.artifacts import read_json, save_comparison
from packages.core.admission import make_receipt
from packages.core.canonical import SCHEMA, digest
from packages.core.fields import record, string
from packages.core.policy import parse_policy
from packages.core.replay import check_replay_identity
from services.runner.comparison import Request, compare_revisions, load_bundle
from services.runner.dependencies import check_dependencies, parse_lock
from services.runner.docker_driver import DockerDriver, GuestError
from services.runner.revisions import pin_revisions, repository_identity
from services.runner.source import export_tree

from .registry import COMPATIBLE_LICENCES, SPLITS, Case, RunnerRegistry, admission_spec, load_runner_registry

# This is a conservative intake allowlist, not legal advice or a licence detector.
ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class PlannedCase:
    case: Case
    request: Request
    inputs: dict


def preflight(registry: RunnerRegistry, mapping: dict, policy: dict, split: str,
              installed: dict[str, str]) -> list[PlannedCase]:
    """Check every supported case without executing application code or contacting Docker."""
    if digest(policy) != registry.policy_sha256:
        raise ValueError("Policy differs from the frozen registry")
    budgets = parse_policy(policy)
    selected = {case.id: case for case in registry.cases.values() if case.split == split and case.supported}
    if not selected:
        raise ValueError("No supported cases in the selected split")
    record(mapping, "case input mapping", selected)
    planned = []
    for name, case in sorted(selected.items()):
        inputs = record(mapping[name], f"{name} input", ("repo", "workload"))
        repo, workload = (Path(string(inputs[key], key, 4096)).resolve() for key in ("repo", "workload"))
        if case.licence not in COMPATIBLE_LICENCES or case.source_licence is None:
            raise ValueError(f"{name} lacks a reviewed compatible source licence")
        if case.runtime_sha256 is None:
            raise ValueError(f"{name} lacks a frozen runner runtime digest")
        pins = pin_revisions(repo, case.base, case.head)
        identity = repository_identity(repo, pins.base, pins.object_format)
        if (identity, pins.base.sha, pins.head.sha) != (case.repository, case.base, case.head):
            raise ValueError(f"{name} repository or revision identity mismatch")
        source_digests, lock_digests = {}, {}
        for side, tree in (("base", pins.base.tree), ("head", pins.head.tree)):
            source = export_tree(repo, tree)
            licence = source.files.get(case.source_licence["path"])
            if licence is None or hashlib.sha256(licence).hexdigest() != case.source_licence[f"{side}_sha256"]:
                raise ValueError(f"{name} {side} source licence evidence mismatch")
            lock = check_dependencies(source, installed)
            source_digests[side] = source.sha256
            lock_digests[side] = hashlib.sha256(source.files[lock]).hexdigest()
        bundle = load_bundle(workload)
        exercise = next((entry for entry in bundle.workload.cases if entry.key == name), None)
        if exercise is None:
            raise ValueError(f"{name} is absent from the approved workload bundle")
        fixture_sha = digest({"bundle_sha256": bundle.digest, "case": asdict(exercise)})
        if fixture_sha != case.fixture_sha256 or case.seed != 0 or case.oracle != "verifier.http version 1":
            raise ValueError(f"{name} fixture, seed or oracle mismatch")
        if exercise.holdout != (split == "holdout") or set(exercise.metrics) != set(case.required_telemetry):
            raise ValueError(f"{name} split or required telemetry mismatch")
        if any((budgets[k].maximum, budgets[k].minimum_increase) != v for k, v in case.thresholds.items()):
            raise ValueError(f"{name} policy threshold mismatch")
        request = Request(repo, case.base, case.head, policy, bundle, (name,), mode="explicit",
                          admission=admission_spec(registry, case))
        planned.append(PlannedCase(case, request, {
            "id": name, "repository": identity, "base": case.base, "head": case.head,
            "fixture_sha256": fixture_sha, "source_sha256": source_digests, "lockfile_sha256": lock_digests,
            "source_licence": case.source_licence, "runtime_sha256": case.runtime_sha256,
        }))
    return planned


def validate_prepared(plan: PlannedCase, manifest: dict) -> None:
    """Check actual runtime and re-pinned inputs before candidate code enters a guest."""
    case, inputs = plan.case, plan.inputs
    provenance = {"fixture_sha256": case.fixture_sha256, "seed": case.seed, "oracle": case.oracle,
                  "environment": case.environment}
    expected = {key: inputs[key] for key in ("repository", "base", "head", "source_sha256", "lockfile_sha256")}
    if any(manifest.get(key) != value for key, value in expected.items()):
        raise ValueError(f"{case.id} source changed after preflight")
    if (digest(manifest["runner"]) != case.runtime_sha256
            or digest(manifest["case_provenance"]) != digest({case.id: provenance})):
        raise ValueError(f"{case.id} runtime differs from frozen inputs")
    spec = plan.request.admission
    if spec is None or digest(manifest.get("admission")) != digest(make_receipt(spec, manifest)):
        raise ValueError(f"{case.id} lacks the verified benchmark admission receipt")


def execute(plan: list[PlannedCase], driver: DockerDriver, results: Path) -> list[dict]:
    """Run each case and a linked repeat; preserve terminal receipts and stop on interruption.

    Failure-mode exercises need independent operators to cause the intended fault;
    this routine does not invent them or inspect labels to make them pass.
    """
    completed = []
    for item in plan:
        receipt = _execute_case(item, driver, results)
        completed.append(receipt)
        if receipt["terminal"]:
            break
    return completed


def _execute_case(item: PlannedCase, driver: DockerDriver, results: Path) -> dict:
    first = compare_revisions(item.request, driver, record_terminal=True,
                              validate_pins=lambda manifest: validate_prepared(item, manifest))
    run_id = save_comparison(results, item.request.policy, first)
    receipt = {"case": item.case.id, "run": run_id, "replay": None,
               "terminal": first["evidence"].get("terminal")}
    if receipt["terminal"]:
        return receipt

    def validate_replay(manifest: dict) -> None:
        validate_prepared(item, manifest)
        check_replay_identity(first["manifest"], manifest)

    repeat = compare_revisions(item.request, driver, record_terminal=True, validate_pins=validate_replay)
    receipt["replay"] = save_comparison(results, item.request.policy, repeat, run_id, "replay")
    receipt["terminal"] = repeat["evidence"].get("terminal")
    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--frozen", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--split", choices=SPLITS, required=True)
    parser.add_argument("--case", help="Limit execution to one registered case after checking all inputs")
    parser.add_argument("--results", type=Path)
    parser.add_argument("--execute-on-disposable-host", action="store_true",
                        help="Operator confirms a dedicated disposable Linux host; not VM attestation")
    args = parser.parse_args(argv)
    try:
        registry = load_runner_registry(args.registry, args.frozen)
        policy, inputs = read_json(args.policy), read_json(args.inputs)
        installed = parse_lock((ROOT / "services/runner/image/requirements.lock").read_text("utf-8"))
        plan = preflight(registry, inputs, policy, args.split, installed)
        if args.case is not None:
            plan = [item for item in plan if item.case.id == args.case]
            if not plan:
                raise ValueError("Selected case is not supported in the requested split")
        report: dict = {"schema": SCHEMA, "benchmark": registry.id, "version": registry.version,
                        "split": args.split, "status": "preflight_only", "cases": [item.inputs for item in plan]}
        if args.execute_on_disposable_host:
            if args.results is None:
                raise ValueError("Execution requires --results")
            receipts = execute(plan, DockerDriver(), args.results)
            report.update(status="execution_attempted", runs=receipts)
            print(json.dumps(report, indent=2))
            return 1 if len(receipts) != len(plan) or any(r["terminal"] for r in receipts) else 0
        print(json.dumps(report, indent=2))
        return 0
    except (OSError, ValueError, KeyError, TypeError, GuestError) as error:
        print(f"holdout: {error}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
