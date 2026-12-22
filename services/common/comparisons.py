"""The frozen identity of a hosted comparison, shared by the API and the pull-request worker."""

from collections.abc import Mapping
from typing import Any

from packages.core.canonical import SCHEMA
from packages.core.compare import REQUIRED_PAIRS

SEED = 0


def comparison_manifest(
    *,
    mode: str,
    github_repository_id: int,
    base: str,
    head: str,
    target: str | None,
    workload: Mapping[str, Any],
    policy: Mapping[str, Any],
    fork: bool | None = None,
) -> dict[str, Any]:
    """Return the manifest whose canonical digest deduplicates comparisons.

    The policy version is part of the identity because enforcement and retention live on the version, outside the
    policy document's own digest. Changing either must lead to a new comparison. `fork` says whether the head comes
    from another repository. It is None when a person named the commits, and the runner then checks the branch itself.
    """
    return {
        "schema": SCHEMA,
        "mode": mode,
        "github_repository_id": github_repository_id,
        "base": base,
        "head": head,
        "target": target,
        "fork": fork,
        "workload": {
            "key": workload["workload_key"], "version": workload["version"], "digest": workload["bundle_digest"],
        },
        "policy_version": policy["version"],
        "policy_digest": policy["digest"],
        "pairs": REQUIRED_PAIRS,
        "seed": SEED,
    }
