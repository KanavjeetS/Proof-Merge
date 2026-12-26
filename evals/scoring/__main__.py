"""Score stored run artifacts: python -m evals.scoring --registry R --labels L --results DIR."""

import argparse
import json
import sys
from pathlib import Path
from typing import NoReturn

from packages.cli.artifacts import load_run
from packages.core.canonical import digest
from packages.core.evidence import evaluate, parse_evidence
from packages.core.replay import check_patch_manifest, check_replay_identity, lineage_kind
from packages.core.workload import parse_descriptor

from .registry import SPLITS, Benchmark, load_benchmark
from .render import render_markdown
from .score import case_runs, exit_code, score

INVALID_INPUT = 3


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(INVALID_INPUT, f"scoring: {message}\n")


def parser() -> argparse.ArgumentParser:
    cli = Parser(prog="python -m evals.scoring")
    cli.add_argument("--registry", type=Path, required=True)
    cli.add_argument("--labels", type=Path, required=True)
    cli.add_argument("--results", type=Path, required=True)
    cli.add_argument("--frozen", type=Path, help="Digest ledger, frozen.json beside the registry by default")
    cli.add_argument("--split", choices=SPLITS, help="Required when the registry holds both splits")
    cli.add_argument("--format", choices=("json", "markdown"), default="markdown")
    return cli


def score_directory(benchmark: Benchmark, results: Path, split: str | None) -> dict:
    """Score every run stored under `results`. One unreadable run invalidates the whole score."""
    if split is None:
        present = {case.split for case in benchmark.cases.values()}
        if len(present) != 1:
            raise ValueError("the registry holds both splits, so choose one with --split")
        split = present.pop()
    if not results.is_dir():
        raise ValueError(f"{results} is not a results directory")
    artifacts = {path.parent.name: load_run(results, path.parent.name)
                 for path in sorted(results.glob("*/report.json"))}
    kinds = {run_id: lineage_kind(artifact) for run_id, artifact in artifacts.items()}
    for run_id, artifact in artifacts.items():
        comparison = digest(artifact["manifest"])
        if not comparison == artifact["comparison_sha256"] == artifact["evidence"]["comparison_digest"]:
            raise ValueError(f"Run {run_id} evidence does not belong to its manifest")
        if digest(artifact["policy"]) != artifact["manifest"]["policy_sha256"]:
            raise ValueError(f"Run {run_id} policy does not belong to its manifest")
        parent_id = artifact.get("parent_id")
        if parent_id is not None:
            if parent_id not in artifacts:
                raise ValueError(f"Run {run_id} has no stored parent")
            if kinds[run_id] == "patch":
                check_patch_manifest(artifacts[parent_id], artifact["manifest"])
            else:
                check_replay_identity(artifacts[parent_id]["manifest"], artifact["manifest"])
    # Resolve each chain once. A patch and all its descendants are operational
    # patch checks, not blinded benchmark evidence or exact-replay credit.
    excluded: dict[str, bool] = {}
    for run_id in artifacts:
        seen: set[str] = set()
        chain = []
        current: str | None = run_id
        while current is not None and current not in excluded:
            if current in seen:
                raise ValueError("Run lineage contains a cycle")
            seen.add(current)
            chain.append(current)
            current = artifacts[current].get("parent_id")
        is_patch = excluded[current] if current is not None else False
        for member in reversed(chain):
            is_patch = is_patch or kinds[member] == "patch"
            excluded[member] = is_patch
    # Exclusion is not permission to admit an unreadable or malformed receipt.
    for run_id, omit in excluded.items():
        if omit:
            artifact = artifacts[run_id]
            evaluate(parse_evidence(artifact["evidence"]), artifact["policy"],
                     parse_descriptor(artifact["manifest"]["descriptor"]))
    runs = [case_runs(artifact, benchmark, replay_verified=kinds[run_id] == "replay")
            for run_id, artifact in artifacts.items() if not excluded[run_id]]
    card = score(benchmark, split, runs)
    card["excluded_patch_runs"] = sorted(run_id for run_id, omit in excluded.items() if omit)
    return card


def render(card: dict, style: str) -> str:
    return json.dumps(card, indent=2) if style == "json" else render_markdown(card)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        benchmark = load_benchmark(args.registry, args.labels, args.frozen or args.registry.with_name("frozen.json"))
        card = score_directory(benchmark, args.results, args.split)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"scoring: {exc}", file=sys.stderr)
        return INVALID_INPUT
    print(render(card, args.format))
    return exit_code(card)


if __name__ == "__main__":
    sys.exit(main())
