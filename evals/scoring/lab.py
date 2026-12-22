"""Run the bundled lab twice and score it against its development registry.

The second run is an independent repeat, which measures reproducibility without
adding samples.
"""

import hashlib
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from packages.cli.artifacts import save_run
from packages.cli.lab import compare_lab
from packages.core.canonical import SCHEMA, digest
from packages.core.policy import DEFAULT_POLICY

from .__main__ import INVALID_INPUT, render, score_directory
from .registry import Benchmark, load_benchmark
from .score import exit_code

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = ROOT / "evals" / "registry"


def fixture_digest(case: str) -> str:
    """Identify a lab fixture by its source, independent of checkout line endings."""
    source = ROOT / "evals" / "lab" / ("orders.py" if case.startswith("orders-") else "support.py")
    return hashlib.sha256(source.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def lab_benchmark() -> Benchmark:
    benchmark = load_benchmark(REGISTRY / "lab-registry.json", REGISTRY / "lab-labels.json", REGISTRY / "frozen.json")
    stale = [name for name, case in benchmark.cases.items() if case.fixture_sha256 != fixture_digest(name)]
    if stale:
        raise ValueError(f"lab fixtures changed since the freeze: {', '.join(stale)}")
    return benchmark


def run_once(results: Path, parent_id: str | None) -> str:
    result = compare_lab(DEFAULT_POLICY, None)
    run_id = str(uuid4())
    save_run(
        results,
        {
            "schema": SCHEMA,
            "id": run_id,
            "parent_id": parent_id,
            "comparison_sha256": digest(result["manifest"]),
            "manifest": result["manifest"],
            "policy": DEFAULT_POLICY,
            "report": result["report"],
            "evidence": result["evidence"],
        },
    )
    return run_id


def main() -> int:
    try:
        benchmark = lab_benchmark()
        with tempfile.TemporaryDirectory() as directory:
            results = Path(directory)
            run_once(results, run_once(results, None))
            card = score_directory(benchmark, results, "development")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"scoring: {exc}", file=sys.stderr)
        return INVALID_INPUT
    print(render(card, "markdown"))
    return exit_code(card)


if __name__ == "__main__":
    sys.exit(main())
