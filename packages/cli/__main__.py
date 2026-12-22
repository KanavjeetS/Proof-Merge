"""ProofMerge command line entry point."""

import argparse
import hashlib
import json
import platform
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import NoReturn
from uuid import uuid4

from evals.lab.workloads import CASES, LAB_VERSION, run_lab_with_evidence
from packages.core.compare import Budget, Observation, compare

from .artifacts import SCHEMA, canonical_json, digest, load_run, read_json, save_run

POLICY_NAME = "proofmerge-policy.json"
DEFAULT_RUNS_DIR = Path(".proofmerge/runs")
BUDGETS = {
    "sql.select.count": (3, 2, "queries/request"),
    "inference.attempt.count": (1, 1, "attempts/request"),
    "http.oracle.failures": (0, 1, "assertion failures/request"),
}
DEFAULT_POLICY = {
    "schema": SCHEMA,
    "budgets": {
        metric: {"maximum": maximum, "minimum_increase": increase}
        for metric, (maximum, increase, _) in BUDGETS.items()
    },
}
EXIT_CODES = {"pass": 0, "fail": 1, "inconclusive": 2}


class CLIParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(3, f"proofmerge: {message}\n")


def parser() -> argparse.ArgumentParser:
    cli = CLIParser(prog="proofmerge")
    cli.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Write an example lab policy")
    commands.add_parser("doctor", help="Print the local runtime and lab status")

    comparison = commands.add_parser("compare", help="Compare paired workloads")
    comparison.add_argument("--demo", action="store_true", help="Run bundled synthetic workloads")
    comparison.add_argument("--base", help="Base revision for the planned Linux runner")
    comparison.add_argument("--head", help="Head revision for the planned Linux runner")
    comparison.add_argument("--case", choices=CASES)
    comparison.add_argument("--policy", type=Path, help="Use an explicit policy file")

    pin = commands.add_parser("pin", help="Inspect immutable revisions without executing them")
    pin.add_argument("--repo", type=Path, default=Path.cwd())
    pin.add_argument("--base", required=True, help="Full base commit object ID")
    pin.add_argument("--head", required=True, help="Full head commit object ID")

    replay = commands.add_parser("replay", help="Run a pinned lab case again")
    replay.add_argument("run")
    replay.add_argument("--case", choices=CASES, required=True)

    export = commands.add_parser("export", help="Write stored evidence to stdout")
    export.add_argument("run")
    export.add_argument("--format", choices=("json", "markdown", "pytest"), default="json")
    export.add_argument("--case", choices=CASES)
    return cli


def policy_budgets(policy: dict, case: str | None) -> tuple[Budget, ...]:
    metrics = policy.get("budgets")
    if set(policy) != {"schema", "budgets"} or type(policy["schema"]) is not int or policy["schema"] != SCHEMA:
        raise ValueError("Expected a version 1 policy")
    if not isinstance(metrics, dict) or metrics.keys() != BUDGETS.keys():
        raise ValueError("Policy must specify every lab budget")
    applicable = set(BUDGETS)
    if case and case.startswith("support-"):
        applicable.remove("sql.select.count")
    if case and case.startswith("orders-"):
        applicable.remove("inference.attempt.count")
    budgets = []
    for metric, fields in metrics.items():
        if not isinstance(fields, dict) or set(fields) != {"maximum", "minimum_increase"}:
            raise ValueError(f"Invalid budget fields for {metric}")
        maximum = fields["maximum"]
        increase = fields["minimum_increase"]
        if type(maximum) is not int or maximum < 0 or type(increase) is not int or increase < 1:
            raise ValueError(f"Invalid budget threshold for {metric}")
        if metric in applicable:
            budgets.append(Budget(metric, maximum, increase, BUDGETS[metric][2]))
    return tuple(budgets)


def lab_runtime() -> dict:
    source_root = Path(__file__).resolve().parents[2]
    components = ("packages/core", "packages/cli", "packages/adapters", "evals/lab")
    sources = {
        path.relative_to(source_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for component in components
        for path in (source_root / component).rglob("*.py")
    }
    return {
        "lab_version": LAB_VERSION,
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "system": platform.system(),
        "machine": platform.machine(),
        "sqlite": sqlite3.sqlite_version,
        "source_sha256": digest(sources),
    }


def expected_metrics(case: str) -> tuple[str, str]:
    activity = "sql.select.count" if case.startswith("orders-") else "inference.attempt.count"
    return ("http.oracle.failures", activity)


def require_observations(
    observations: tuple[Observation, ...], cases: list[str]
) -> tuple[Observation, ...]:
    expected = {(case, metric) for case in cases for metric in expected_metrics(case)}
    observed = {(item.case, item.metric) for item in observations}
    if observed - expected:
        raise ValueError("Workload returned measurements outside the selected cases")
    missing = tuple(
        Observation(case, metric, (None, None, None))
        for case, metric in sorted(expected - observed)
    )
    return observations + missing


def run_comparison(
    runs_dir: Path, policy: dict, case: str | None, *, parent_id: str | None = None
) -> str:
    budgets = policy_budgets(policy, case)
    runtime = lab_runtime()
    cases = [case] if case else list(CASES)
    manifest = {
        "mode": "bundled-lab",
        "base": "bundled-reference",
        "head": "bundled-regression",
        "cases": cases,
        "pairs": 3,
        "policy_sha256": digest(policy),
        "pricing": "unavailable_for_simulated_usage",
        "runtime": runtime,
    }
    base, head, evidence = run_lab_with_evidence(case)
    report = compare(require_observations(base, cases), require_observations(head, cases), budgets)
    run_id = str(uuid4())
    for finding in report["findings"]:
        replay = ["replay", run_id, "--case", finding["case"]]
        if runs_dir.resolve() != DEFAULT_RUNS_DIR.resolve():
            replay = ["--runs-dir", "<RUNS_DIR>", *replay]
        finding["replay_command"] = "proofmerge " + " ".join(replay)
    artifact = {
        "schema": SCHEMA,
        "id": run_id,
        "parent_id": parent_id,
        "comparison_sha256": digest(manifest),
        "manifest": manifest,
        "policy": policy,
        "report": report,
        "evidence": evidence,
    }
    save_run(runs_dir, artifact)
    print(f"{report['verdict']} {run_id}")
    for finding in report["findings"]:
        print(f"{finding['case']} {finding['metric']}: {finding['base']} -> {finding['head']}")
    return report["verdict"]


def render_markdown(artifact: dict) -> str:
    report = artifact["report"]
    coverage = report["coverage"]
    lines = [
        "# ProofMerge bundled lab",
        "",
        f"**{report['verdict'].upper()}**",
        "",
        f"Run `{artifact['id']}`",
        f"Comparison digest `{artifact['comparison_sha256']}`",
        "",
        f"Observed {coverage['observed']} of {coverage['required']} required measurements.",
        "Inference attempts are simulated. Spend is unknown.",
        "",
        "| Case | Metric | Base | Head | Change | Maximum | Pairs | Decision |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for measurement in report["measurements"]:
        lines.append(
            f"| {measurement['case']} | {measurement['metric']} | {measurement['base']} | "
            f"{measurement['head']} | {measurement['delta']} | {measurement['maximum']} | "
            f"{measurement['sample_size']} | {measurement['decision']} |"
        )
    if report["findings"]:
        lines.extend(["", "## Replay", ""])
        lines.extend(f"- `{item['replay_command']}`" for item in report["findings"])
    if report["missingness"]:
        lines.extend(["", "## Missing evidence", "", "```json",
                      json.dumps(report["missingness"], indent=2), "```"])
    return "\n".join(lines)


def render_pytest(artifact: dict, case: str | None) -> str:
    if case not in CASES:
        raise ValueError("pytest export requires --case from the bundled lab")
    findings = [item for item in artifact["report"]["findings"] if item["case"] == case]
    if not findings:
        raise ValueError("There is no confirmed finding to export for that case")
    budgets = policy_budgets(artifact["policy"], case)
    lab_version = artifact["manifest"]["runtime"]["lab_version"]
    return (
        "from evals.lab.workloads import LAB_VERSION, run_lab_with_evidence\n"
        "from packages.core.compare import Budget, compare\n\n\n"
        "def test_proofmerge_regression():\n"
        f"    assert LAB_VERSION == {lab_version!r}\n"
        f"    base, head, _ = run_lab_with_evidence({case!r})\n"
        f"    report = compare(base, head, {budgets!r})\n"
        "    assert report['verdict'] == 'pass', report\n"
    )


def main(argv: list[str] | None = None) -> int:
    cli = parser()
    args = cli.parse_args(argv)
    try:
        if args.command == "init":
            try:
                with Path(POLICY_NAME).open("xb") as stream:
                    stream.write(canonical_json(DEFAULT_POLICY) + b"\n")
            except FileExistsError:
                print(f"Preserved existing {POLICY_NAME}")
            else:
                print(f"Wrote {POLICY_NAME}")
        elif args.command == "doctor":
            print(json.dumps({"mode": "bundled-lab", **lab_runtime()}, indent=2))
        elif args.command == "compare":
            if not args.demo or args.base is not None or args.head is not None:
                raise ValueError("This milestone supports compare --demo. Git revisions require the Linux runner")
            policy_path = args.policy or Path(POLICY_NAME)
            policy = read_json(policy_path) if args.policy or policy_path.exists() else DEFAULT_POLICY
            return EXIT_CODES[run_comparison(args.runs_dir, policy, args.case)]
        elif args.command == "pin":
            from services.runner.revisions import pin_revisions

            pins = pin_revisions(args.repo, args.base, args.head)
            print(canonical_json(asdict(pins)).decode("ascii"))
        elif args.command == "replay":
            original = load_run(args.runs_dir, args.run)
            manifest = original["manifest"]
            if args.case not in manifest["cases"]:
                raise ValueError("The selected case is absent from the original run")
            if manifest["runtime"] != lab_runtime():
                raise ValueError("The original lab sources or runtime are unavailable")
            return EXIT_CODES[run_comparison(args.runs_dir, original["policy"], args.case, parent_id=args.run)]
        elif args.command == "export":
            artifact = load_run(args.runs_dir, args.run)
            if args.format == "json":
                print(canonical_json(artifact).decode("ascii"))
            elif args.format == "markdown":
                print(render_markdown(artifact))
            else:
                print(render_pytest(artifact, args.case))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"proofmerge: {exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
