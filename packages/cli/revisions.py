"""Compare, replay and verify pinned Git revisions on disposable guests."""

import argparse
import sys
from pathlib import Path

MODE = "revisions"


def _run(
    args: argparse.Namespace, policy: dict, base: str, head: str, mode: str,
    cases: tuple[str, ...], intervention: str | None, original: dict | None = None, verifies: dict | None = None,
) -> dict:
    from services.runner.comparison import Request, compare_revisions, load_bundle
    from services.runner.docker_driver import DockerDriver, GuestError

    if args.workload is None:
        raise ValueError("Pass --workload with the original workload bundle")
    bundle = load_bundle(Path(args.workload))
    if original is not None and bundle.digest != original["manifest"]["workload"]["digest"]:
        raise ValueError("The workload bundle differs from the original run")
    driver = DockerDriver()
    if original is not None and driver.image() != original["manifest"]["runner"]["image"]:
        raise ValueError("The original runner image is unavailable, so this would not be a replay")
    request = Request(
        args.repo, base, head, policy, bundle, cases, intervention,
        "explicit" if mode == "explicit" else "merge_base", verifies,
    )
    try:
        return compare_revisions(
            request, driver, progress=lambda text: print(text, file=sys.stderr), record_terminal=True
        )
    except GuestError as error:
        raise ValueError(f"{error.code}: {error}") from error


def compare(args: argparse.Namespace, policy: dict, base: str, head: str, mode: str) -> dict:
    return _run(args, policy, base, head, mode, (args.case,) if args.case else (), args.intervention)


def replay(original: dict, case: str, args: argparse.Namespace) -> dict:
    """Run one pinned case again from the same source, workload, policy and image."""
    manifest = original["manifest"]
    result = _run(
        args, original["policy"], manifest["base"], manifest["head"], "explicit", (case,), args.intervention, original
    )
    if result["manifest"]["source_sha256"] != manifest["source_sha256"]:
        raise ValueError("The pinned sources differ from the original run")
    return result


def verify_patch(original: dict, args: argparse.Namespace) -> dict:
    """Compare a patched head with the original base on every case, including unseen controls."""
    manifest = original["manifest"]
    if manifest["mode"] != MODE:
        raise ValueError("Only a revision comparison can verify a patch")
    if not original["report"]["findings"]:
        raise ValueError("The original run has no confirmed finding to verify")
    verifies = {
        "run": original["id"],
        "head": manifest["head"],
        "comparison_sha256": original["comparison_sha256"],
        "findings": [item["key"] for item in original["report"]["findings"]],
    }
    return _run(
        args, original["policy"], manifest["base"], args.head, "explicit", (), args.intervention, original, verifies
    )
