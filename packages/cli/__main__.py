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

from . import lab, revisions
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
    comparison.add_argument("--case")
    comparison.add_argument("--policy", type=Path)
    _revision_options(comparison)
    comparison.add_argument("--mode", choices=("merge-base", "explicit"),
                            help="Compare the head with its merge base (default) or with the exact base")

    verify = commands.add_parser("verify-patch", help="Compare a new head with the original base of a failed run")
    verify.add_argument("run")
    verify.add_argument("--head", required=True, help="Full commit ID of the patched revision")
    _revision_options(verify)

    pin = commands.add_parser("pin", help="Pin commit metadata without checking out source")
    pin.add_argument("--repo", type=Path, default=Path("."))
    pin.add_argument("--base", required=True)
    pin.add_argument("--head", required=True)

    workload = commands.add_parser("workload", help="Validate a workload bundle and print its descriptor")
    workload.add_argument("bundle", type=Path)

    replay = commands.add_parser("replay", help="Run a pinned case again")
    replay.add_argument("run")
    replay.add_argument("--case", required=True)
    _revision_options(replay)

    export = commands.add_parser("export", help="Write stored evidence to stdout")
    export.add_argument("run")
    export.add_argument("--format", choices=("json", "markdown", "pytest"), default="json")
    export.add_argument("--case")
    return cli


def _revision_options(command: argparse.ArgumentParser) -> None:
    command.add_argument("--repo", type=Path, help="Trusted local clone with complete history")
    command.add_argument("--workload", type=Path, help="Workload bundle directory from the approved base")
    command.add_argument("--intervention", help="Registered intervention to test with a no-op control")


def _check_lab_options(args: argparse.Namespace) -> None:
    """Never present synthetic results as a comparison of a user-supplied repository."""
    for option in ("repo", "workload", "intervention", "base", "head", "mode"):
        if getattr(args, option, None) is not None:
            raise ValueError(f"--{option} is only valid for revision runs, not the bundled lab")


def load_policy(path: Path | None) -> dict:
    if path is None and not Path(POLICY_NAME).exists():
        return DEFAULT_POLICY
    return read_json(path or Path(POLICY_NAME))


def store(runs_dir: Path, policy: dict, result: dict, parent_id: str | None = None) -> int:
    """Persist a finished run, print its summary and return the contract exit code."""
    run_id = str(uuid4())
    report = result["report"]
    prefix = "" if runs_dir.resolve() == DEFAULT_RUNS_DIR.resolve() else "--runs-dir <RUNS_DIR> "
    suffix = " --repo <REPO> --workload <WORKLOAD>" if result["manifest"]["mode"] == revisions.MODE else ""
    for finding in report["findings"]:
        finding["replay_command"] = f"proofmerge {prefix}replay {run_id} --case {finding['case']}{suffix}"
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
        print(f"missing {gap['case'] or 'run'} {gap['metric'] or ''}: {gap.get('detail', gap['reason'])}")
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
        policy = load_policy(args.policy)
        if args.demo:
            _check_lab_options(args)
            if args.case is not None and args.case not in CASES:
                raise ValueError("The selected case is absent from the bundled lab")
            return store(args.runs_dir, policy, lab.compare_lab(policy, args.case))
        if not (args.base and args.head and args.workload):
            raise ValueError("Revision comparisons need --base, --head and --workload")
        mode = "explicit" if args.mode == "explicit" else "merge_base"
        return store(args.runs_dir, policy, revisions.compare(args, policy, args.base, args.head, mode))
    elif args.command == "pin":
        from services.runner.revisions import pin_revisions

        print(canonical_json(asdict(pin_revisions(args.repo, args.base, args.head))).decode("ascii"))
    elif args.command == "workload":
        from packages.core.workload import descriptor
        from services.runner.comparison import load_bundle

        bundle = load_bundle(args.bundle)
        print(canonical_json(descriptor(bundle.workload, bundle.document)).decode("ascii"))
        print(f"bundle digest: {bundle.digest}", file=sys.stderr)
    elif args.command == "replay":
        original = load_run(args.runs_dir, args.run)
        if args.case not in original["manifest"]["cases"]:
            raise ValueError("The selected case is absent from the original run")
        if original["manifest"]["mode"] == revisions.MODE:
            result = revisions.replay(original, args.case, args)
        else:
            _check_lab_options(args)
            result = lab.replay_lab(original, args.case, args)
        return store(args.runs_dir, original["policy"], result, parent_id=args.run)
    elif args.command == "verify-patch":
        original = load_run(args.runs_dir, args.run)
        result = revisions.verify_patch(original, args)
        return store(args.runs_dir, original["policy"], result, parent_id=args.run)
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
