"""Serializable benchmark admission and receipt identities, without importing runner or scorer.

The receipt is a consistency commitment, not a signature or host attestation.
"""

from dataclasses import asdict, dataclass
from pathlib import PurePosixPath

from .canonical import SCHEMA, digest, is_digest
from .fields import ContractError, choice, integer, key, record, string

COMPATIBLE_LICENCES = ("0BSD", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "MIT")


@dataclass(frozen=True, slots=True)
class AdmissionSpec:
    benchmark_id: str
    version: int
    registry_sha256: str
    case_id: str
    case_sha256: str
    licence: str
    source_licence: dict[str, str]


def parse_source_licence(value: object) -> dict[str, str]:
    licence = record(value, "source_licence", ("path", "base_sha256", "head_sha256"))
    path = string(licence["path"], "licence path", 512)
    if PurePosixPath(path).is_absolute() or ".." in PurePosixPath(path).parts or "\\" in path:
        raise ContractError("Licence path must be relative to the pinned Git tree")
    if not all(is_digest(licence[f"{side}_sha256"]) for side in ("base", "head")):
        raise ContractError("Source licence digests must be SHA-256")
    return dict(licence)


def parse_admission(value: object) -> AdmissionSpec:
    fields = record(value, "benchmark admission", ("benchmark_id", "version", "registry_sha256", "case_id",
                                                    "case_sha256", "licence", "source_licence"))
    for name in ("registry_sha256", "case_sha256"):
        if not is_digest(fields[name]):
            raise ContractError(f"Admission {name} must be SHA-256")
    return AdmissionSpec(key(fields["benchmark_id"], "benchmark_id"),
                         integer(fields["version"], "version", 1_000_000, 1), fields["registry_sha256"],
                         key(fields["case_id"], "case id"), fields["case_sha256"],
                         choice(fields["licence"], "reviewed licence", COMPATIBLE_LICENCES),
                         parse_source_licence(fields["source_licence"]))


def make_receipt(spec: AdmissionSpec, manifest: dict) -> dict:
    """Compute the expected receipt for one frozen case from its actual manifest.

    The runner calls this only after verifying licence bytes in both exported
    trees. The scorer recomputes it from the curator's frozen registry.
    """
    if manifest.get("mode") != "revisions" or manifest.get("cases") != [spec.case_id]:
        raise ContractError("Benchmark admission requires one exact Git comparison")
    if manifest.get("comparison") != "explicit" or manifest.get("interventions") != [] or "verifies" in manifest:
        raise ContractError("Benchmark admission requires explicit revisions without interventions or patches")
    for name in ("source_sha256", "lockfile_sha256"):
        arms = record(manifest[name], name, ("base", "head"))
        if not all(is_digest(value) for value in arms.values()):
            raise ContractError(f"Benchmark admission {name} must contain exact SHA-256 digests")
    return {"schema": SCHEMA, "spec": asdict(spec), "measurement": {
        "repository": manifest["repository"], "base": manifest["base"], "head": manifest["head"],
        "policy_sha256": manifest["policy_sha256"], "source_sha256": manifest["source_sha256"],
        "lockfile_sha256": manifest["lockfile_sha256"], "runtime_sha256": digest(manifest["runner"]),
        "workload_sha256": digest(manifest["workload"]), "descriptor_sha256": digest(manifest["descriptor"]),
        "provenance_sha256": digest(manifest["case_provenance"][spec.case_id]),
    }}
