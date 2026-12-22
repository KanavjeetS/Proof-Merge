"""ProofMerge command line entry point."""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import NoReturn
from uuid import uuid4

from evals.lab.workloads import CASES
from packages.core.policy import DECISIONS, DEFAULT_POLICY, decide

from . import lab
from .artifacts import SCHEMA, canonical_json, digest, load_run, read_json, save_run
from .render import render_markdown, render_pytest

POLICY_NAME = "proofmerge-policy.json"
DEFAULT_RUNS_DIR = Path(".proofmerge/runs")


class CLIParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(3, f"proofmerge: {message}\n")


def parser() -> argparse.ArgumentParser:
    cli = CLIParser(prog="proofmerge")
    cli.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Write an example policy")
    commands.add_parser("doctor", help="Print the local runtime and lab status")

    comparison = commands.add_parser("compare", help="Compare paired workloads")
    comparison.add_argument("--demo", action="store_true", help="Run bundled synthetic workloads")
    comparison.add_argument("--base", help="Full base commit ID")
    comparison.add_argument("--head", help="Full head commit ID")
    comparison.add_argument("--case", choices=CASES)
    comparison.add_argument("--policy", type=Path)

    pin = commands.add_parser("pin", help="Pin commit metadata without checking out source")
    pin.add_argument("--repo", type=Path, default=Path("."))
    pin.add_argument("--base", required=True)
    pin.add_argument("--head", required=True)

    replay = commands.add_parser("replay", help="Run a pinned case again")
    replay.add_argument("run")
    replay.add_argument("--case", required=True)

    export = commands.add_parser("export", help="Write stored evidence to stdout")
    export.add_argument("run")
    export.add_argument("--format", choices=("json", "markdown", "pytest"), default="json")
    export.add_argument("--case")
    return cli


def load_policy(path: Path | None) -> dict:
    if path is None and not Path(POLICY_NAME).exists():
        return DEFAULT_POLICY
    return read_json(path or Path(POLICY_NAME))


def store(runs_dir: Path, policy: dict, result: dict, parent_id: str | None = None) -> int:
    """Persist a finished run, print its summary and return the contract exit code."""
    run_id = str(uuid4())
    report = result["report"]
    prefix = "" if runs_dir.resolve() == DEFAULT_RUNS_DIR.resolve() else "--runs-dir <RUNS_DIR> "
    for finding in report["findings"]:
        finding["replay_command"] = f"proofmerge {prefix}replay {run_id} --case {finding['case']}"
    save_run(
        runs_dir,
        {
            "schema": SCHEMA,
            "id": run_id,
            "parent_id": parent_id,
            "comparison_sha256": digest(result["manifest"]),
            "manifest": result["manifest"],
            "policy": policy,
            "report": report,
            "evidence": result["evidence"],
        },
    )
    print(f"{report['verdict']} {run_id}")
    for finding in report["findings"]:
        print(f"{finding['case']} {finding['metric']}: {finding['base']} -> {finding['head']}")
    for gap in report["missingness"]:
        print(f"missing {gap['case']} {gap['metric']}: {gap['reason']}")
    return decide("complete", report["verdict"]).exit_code


def initialize() -> None:
    try:
        with Path(POLICY_NAME).open("xb") as stream:
            stream.write(json.dumps(DEFAULT_POLICY, indent=2).encode("ascii") + b"\n")
    except FileExistsError:
        print(f"Preserved existing {POLICY_NAME}")
    else:
        print(f"Wrote {POLICY_NAME}")


def run(args: argparse.Namespace) -> int:
    if args.command == "init":
        initialize()
    elif args.command == "doctor":
        print(json.dumps({"mode": lab.MODE, **lab.runtime()}, indent=2))
    elif args.command == "compare":
        if not args.demo or args.base is not None or args.head is not None:
            raise ValueError("This milestone supports compare --demo. Git revisions require the Linux runner")
        policy = load_policy(args.policy)
        return store(args.runs_dir, policy, lab.compare_lab(policy, args.case))
    elif args.command == "pin":
        from services.runner.revisions import pin_revisions

        print(canonical_json(asdict(pin_revisions(args.repo, args.base, args.head))).decode("ascii"))
    elif args.command == "replay":
        original = load_run(args.runs_dir, args.run)
        if args.case not in original["manifest"]["cases"]:
            raise ValueError("The selected case is absent from the original run")
        return store(args.runs_dir, original["policy"], lab.replay_lab(original, args.case), parent_id=args.run)
    else:
        artifact = load_run(args.runs_dir, args.run)
        if args.format == "json":
            print(canonical_json(artifact).decode("ascii"))
        elif args.format == "markdown":
            print(render_markdown(artifact))
        else:
            print(render_pytest(artifact, args.case))
    return 0


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        return run(args)
    except KeyboardInterrupt:
        return DECISIONS["cancelled"].exit_code
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"proofmerge: {exc}", file=sys.stderr)
        return DECISIONS["error"].exit_code


if __name__ == "__main__":
    sys.exit(main())
