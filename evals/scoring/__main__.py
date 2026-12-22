"""Score stored run artifacts: python -m evals.scoring --registry R --labels L --results DIR."""

import argparse
import json
import sys
from pathlib import Path
from typing import NoReturn

from packages.cli.artifacts import load_run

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
    runs = [case_runs(load_run(results, path.parent.name), benchmark) for path in sorted(results.glob("*/report.json"))]
    return score(benchmark, split, runs)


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
