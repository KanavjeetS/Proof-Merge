"""Verify the disposable rollback CI receipt offline; no provider attestation implied.

Supply actual GitHub job logs and separately verified expected commit/tree/run/attempt.
This verifies transport integrity and the receipt's asserted contract, not provider signatures.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import math
import re
from collections import Counter
from pathlib import Path

from tools.staging_receipt import CHUNK_BYTES, MAX_CHUNK_RECORD_ASCII, MAX_RECEIPT_BYTES, canonical, sha

MAX_LOG_BYTES = 4 * 1024 * 1024
CHUNK = "ROLLBACK_DRILL_RECEIPT_CHUNK "
DIGEST = "ROLLBACK_DRILL_SHA256 "
SUCCESS = "ok all disposable upgrade and rollback steps passed"
PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?Z (.*)$")
HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
NUMBER = re.compile(r"[1-9][0-9]*")
PHASES = ("baseline", "candidate", "rollback")
SERVICES = {"api", "gateway", "ingress", "worker", "db"}
BASE = "45f3d6cad1cb2bc4f31378d117376e0e6f48afd7"
BASE_TREE = "fd383ea88b03ab8214559cbe9972be80f0525d73"
# Independently pinned from the reviewed helper source in the tested candidate tree.
REVIEWED_HELPER_SHA256 = "8052fa870b4eef969f332e0a5d625bb45a77f794e685367b15076203cf65cfaf"
PRECHECKS = [
    "pinned prior main tree",
    "baseline is an ancestor",
    "rollback-compatible identical infra/schema/build contract",
]
BASE_IMAGES = (
    "postgres:16-alpine@sha256:20edbde7749f822887a1a022ad526fde0a47d6b2be9a8364433605cf65099416",
    "node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400",
    "python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254",
)
RECEIPT_FIELDS = {
    "attempt",
    "base_image_pulls",
    "baseline_commit",
    "baseline_seconds",
    "baseline_tree",
    "build_seconds",
    "candidate_commit",
    "candidate_seconds",
    "candidate_tree",
    "checks",
    "docker_version",
    "helper_identity",
    "helper_source_sha256",
    "image_ids",
    "persistent_identity",
    "phase_container_ids",
    "postgres_image_id",
    "preserved_report_fingerprints",
    "rollback_seconds",
    "run_id",
    "runner",
}
CLEANUP = [
    "cleanup has no fixture helper",
    "cleanup has no labelled containers",
    "cleanup has no labelled volumes",
    "cleanup has no labelled networks",
]


def require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = {}
    for key, item in pairs:
        require(key not in value, "duplicate JSON key")
        value[key] = item
    return value


def strict_json(raw: bytes) -> dict:
    result = json.loads(raw, object_pairs_hook=_unique)
    require(isinstance(result, dict) and canonical(result) == raw, "noncanonical JSON document")
    return result


def shape(value: object, keys: set[str], label: str) -> dict:
    require(isinstance(value, dict) and set(value) == keys, f"invalid {label} fields")
    return value  # type: ignore[return-value]


def matches(pattern: re.Pattern, value: object) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def phase_list(value: object, label: str) -> list:
    if not isinstance(value, list) or len(value) != 3:
        raise ValueError(f"invalid {label} phase count")
    for phase, item in zip(PHASES, value, strict=True):
        require(isinstance(item, dict) and item.get("phase") == phase, f"invalid {label} phase order")
    return value


def required_labels() -> Counter:
    # Version-specific exact contract derived from the reviewed driver, not
    # from the receipt under verification. Three starts/ready checks, five
    # submissions (four evidence runners + one cancellation), one upgrade
    # preserved run, four rollback preserved runs, and three quiesces.
    labels = Counter(
        {
            "local Linux Docker >=28": 1,
            "baseline built image ID": 1,
            "candidate built image ID": 1,
            "candidate image differs from baseline": 1,
            "both runtime Compose networks explicitly internal and IPv6 disabled": 1,
            # Helper setup writes exactly these three files, not arbitrary fixture material.
            "helper exact fixture-cert.pem transfer": 1,
            "helper exact fixture-key.pem transfer": 1,
            "helper exact staging_fixture_transport.py transfer": 1,
            # ready() twice GET per phase; authenticated session plus initial and
            # fingerprint reports (ten total fingerprints incl five re-reads).
            "GET __fixture_gateway_readyz response 200": 3,
            "GET readyz response 200": 3,
            "GET v1 response 200": 16,
            # Each evidence runner: claim + heartbeat + complete; cancellation
            # has those same three 200 calls and a separate decisive 409 heartbeat.
            "POST v1 response 200": 15,
            # Two POSTs per submission, one cancellation, five preserved idempotency POSTs.
            "POST v1 response 202": 16,
            "POST v1 response 403": 1,  # invalid CSRF
            "POST v1 response 409": 5,  # four stale evidence completions + cancellation heartbeat
            "idempotent run ID": 5,
            "runner claimed intended run": 4,
            "manifest digest shape": 4,
            "baseline expected completion result": 2,
            "candidate expected completion result": 2,
            "candidate cancel fixture claimed": 1,
            "cancellation stops live heartbeat": 1,
            # fingerprint() called once for each completed fixture plus five preserved re-reads;
            # normal artifacts are present six times, overdue/cancelled reports have none.
            "preserved report is advisory": 10,
            "preserved report exact artifact count": 10,
            "stored artifact digest and size verified": 6,
            "baseline migration head": 1,
            "candidate migration compatibility": 1,
            "anonymous denied over fixture TLS": 1,
            "TLS ingress accepted verified fixture signature": 1,
            "TLS ingress rejected modified signed fixture": 1,
            "one fixture webhook stored; no real provider intake": 1,
            "overdue submission immediately preceded by live lease and expired first-start deadline": 1,
            "overdue evidence absent": 1,
            "candidate cancellation acknowledged": 1,
            "candidate advisory cancellation stores no evidence": 1,
            "exactly one cancelled outbox intent": 1,
            "owned synthetic SQL count 1 to 21": 3,
            "no outstanding work before version switch": 3,
            "old gateway/worker/API/ingress removed before switch": 3,
            "synthetic outbox has no real GitHub publication": 1,
            "exactly five expected terminal intents across upgrade/rollback": 1,
            "candidate retained DB container and both volume identities": 1,
            "rollback retained DB container and both volume identities": 1,
            "upgrade preserved terminal report and artifact": 1,
            "upgrade preserved idempotency key": 1,
            "rollback preserved terminal report and artifact": 4,
            "rollback preserved idempotency key": 4,
            "candidate runtime containers replaced since baseline": 1,
            "rollback runtime containers replaced since baseline": 1,
            "rollback runtime containers replaced since candidate": 1,
            "helper loopback TLS proxy ready": 1,
            "baseline exactly one normal evidence artifact": 2,
            "candidate exactly one normal evidence artifact": 1,
            "baseline report artifact matches submitted evidence digest and size": 2,
            "candidate report artifact matches submitted evidence digest and size": 1,
            "baseline authenticated download equals submitted canonical evidence": 2,
            "candidate authenticated download equals submitted canonical evidence": 1,
            "baseline exactly one final outbox intent": 2,
            "candidate exactly one final outbox intent": 2,
            "baseline terminal report advisory": 2,
            "candidate terminal report advisory": 2,
            "baseline terminal verdict": 2,
            "candidate terminal verdict": 2,
        }
    )
    labels.update(f"{ref.split('@')[0]} digest-pinned image available locally" for ref in BASE_IMAGES)
    # Compose config excludes inactive admin profile; every active configured
    # service, including migration and database preparation, has no host ports.
    labels.update(
        f"{service} has no configured host ports or host network"
        for service in SERVICES | {"prepare-database", "migrate"}
    )
    for phase in PHASES:
        labels.update(
            f"{phase} {suffix}"
            for suffix in (
                "schema compatible",
                "exact DB image",
                "worker health response",
                "worker metrics response",
                "gateway JSON readiness",
                "TLS API JSON readiness",
                "served dashboard CSP",
                "foreign tenant denied",
                "data internal IPv4-only bridge",
                "edge internal IPv4-only bridge",
                "database project-local volume identity",
                "evidence project-local volume identity",
                "exact running fixture client image and ID",
                "fixture client edge-only and no host ports",
                "fixture client read-only non-root tmpfs, no host mounts or privilege",
                "fixture client no default IPv4 route or non-loopback IPv6",
                "helper private tmpfs ownership/mode/mount flags",
                "fixture DNS identity phase",
                "exact service DNS to observed internal edge addresses",
            )
        )
        for service in SERVICES:
            labels.update(
                f"{phase} {service} {suffix}"
                for suffix in (
                    "container exists",
                    "exact running ID",
                    "has no actual or configured host ports",
                    "exact isolated network set",
                    "no default IPv4 route or non-loopback IPv6",
                )
            )
            if service != "db":
                labels[f"{phase} {service} exact image"] += 1
        for service in ("db", "api", "gateway", "worker"):
            labels[f"{phase} {service} exact persistent mount and mode"] += 1
    labels.update(CLEANUP)
    return labels


def validate_receipt(receipt: dict, *, commit: str, tree: str, run_id: str, attempt: str) -> None:
    require(matches(HEX40, commit) and matches(HEX40, tree), "expected commit/tree must be exact Git identities")
    require(matches(NUMBER, run_id) and matches(NUMBER, attempt), "expected run/attempt must be positive decimal")
    shape(receipt, RECEIPT_FIELDS, "receipt")
    require(
        (receipt["candidate_commit"], receipt["candidate_tree"], receipt["run_id"], receipt["attempt"])
        == (commit, tree, run_id, attempt),
        "receipt does not match expected commit/tree/run/attempt",
    )
    require(
        (receipt["baseline_commit"], receipt["baseline_tree"], receipt["runner"])
        == (BASE, BASE_TREE, "standard-public-github-ubuntu-24.04"),
        "baseline or runner mismatch",
    )
    require(
        receipt["helper_source_sha256"] == REVIEWED_HELPER_SHA256,
        "helper source digest does not match independently pinned reviewed source",
    )
    require(
        isinstance(receipt["docker_version"], str)
        and re.fullmatch(r"\d+\.\d+\.\d+", receipt["docker_version"])
        and int(receipt["docker_version"].split(".")[0]) >= 28,
        "invalid Docker version",
    )
    for field in ("build_seconds", "baseline_seconds", "candidate_seconds", "rollback_seconds"):
        v = receipt[field]
        require(type(v) in (int, float) and math.isfinite(v) and v >= 0, "invalid phase duration")
    image_ids = shape(receipt["image_ids"], {"baseline", "candidate"}, "app images")
    require(
        all(matches(IMAGE, v) for v in image_ids.values()) and len(set(image_ids.values())) == 2,
        "invalid or identical app image IDs",
    )
    pulls = shape(receipt["base_image_pulls"], set(BASE_IMAGES), "base image pulls")
    for ref in BASE_IMAGES:
        pull = shape(pulls[ref], {"repo_digests", "image_id"}, "base image")
        digests = pull["repo_digests"]
        require(
            matches(IMAGE, pull["image_id"])
            and isinstance(digests, list)
            and bool(digests)
            and len(digests) == len(set(digests))
            and all(isinstance(d, str) and d.endswith("@" + ref.split("@")[1]) for d in digests),
            "invalid base image registry digest or ID",
        )
    require(receipt["postgres_image_id"] == pulls[BASE_IMAGES[0]]["image_id"], "postgres image ID mismatch")

    containers = phase_list(receipt["phase_container_ids"], "containers")
    retained = phase_list(receipt["persistent_identity"], "persistence")
    helpers = phase_list(receipt["helper_identity"], "helper")
    all_app_ids: set[str] = set()
    db_id = None
    original_volumes = None
    helper_id = None
    for index, _phase in enumerate(PHASES):
        phase_row = shape(containers[index], {"phase", "containers"}, "container phase")
        ids = shape(phase_row["containers"], SERVICES, "service identities")
        require(all(matches(HEX64, v) for v in ids.values()) and len(set(ids.values())) == 5, "invalid service IDs")
        apps = {ids[s] for s in SERVICES - {"db"}}
        require(not (apps & all_app_ids), "runtime service ID reused across phases")
        all_app_ids.update(apps)
        db_id = ids["db"] if db_id is None else db_id
        require(ids["db"] == db_id and db_id not in all_app_ids, "database container not retained")

        persisted = shape(retained[index], {"phase", "db_container_id", "volumes"}, "persistence phase")
        require(persisted["db_container_id"] == db_id, "persistent DB ID mismatch")
        volumes = shape(persisted["volumes"], {"database", "evidence"}, "volumes")
        prefixes = set()
        for name in ("database", "evidence"):
            volume = shape(volumes[name], {"name", "created_at", "driver", "mountpoint_sha256"}, "volume")
            require(
                isinstance(volume["name"], str)
                and re.fullmatch(rf"proofmerge-rollback-[0-9a-f]{{10}}_{name}", volume["name"])
                and isinstance(volume["created_at"], str)
                and len(volume["created_at"]) <= 64
                and volume["driver"] == "local"
                and matches(HEX64, volume["mountpoint_sha256"]),
                "invalid local volume identity",
            )
            prefixes.add(volume["name"].rsplit("_", 1)[0])
        require(len(prefixes) == 1, "volume project mismatch")
        original_volumes = volumes if original_volumes is None else original_volumes
        require(volumes == original_volumes, "persistent volume identity changed")

        helper = shape(helpers[index], {"phase", "id", "image_id"}, "helper identity")
        require(
            matches(HEX64, helper["id"]) and helper["image_id"] == image_ids["candidate"], "helper identity mismatch"
        )
        helper_id = helper["id"] if helper_id is None else helper_id
        require(helper["id"] == helper_id and helper_id != db_id and helper_id not in all_app_ids, "helper ID changed")
    fingerprints = receipt["preserved_report_fingerprints"]
    require(
        isinstance(fingerprints, list)
        and len(fingerprints) == 5
        and all(matches(HEX64, h) for h in fingerprints)
        and len(set(fingerprints)) == 5,
        "invalid five terminal report fingerprints",
    )
    checks = receipt["checks"]
    require(
        isinstance(checks, list)
        and len(checks) <= 1000
        and all(isinstance(v, str) and 0 < len(v) <= 200 for v in checks),
        "invalid check labels",
    )
    require(checks[-4:] == CLEANUP, "cleanup labels missing or out of order")
    observed = Counter(checks)
    expected = required_labels()
    require(
        sum(expected.values()) == 341 and observed == expected,
        "receipt check counter differs from exact reviewed 341-label contract",
    )


def verify_log(
    log: bytes, *, commit: str, tree: str, run_id: str, attempt: str, expected_sha256: str | None = None
) -> tuple[bytes, str, int]:
    require(len(log) <= MAX_LOG_BYTES, "job log exceeds byte cap")
    data = bytearray()
    declared_size = None
    declared_digest = None
    digest_seen = False
    success_seen = False
    chunks = 0
    checked = []
    for line in log.decode("utf-8").splitlines():
        match = PREFIX.fullmatch(line)
        msg = match.group(1) if match else ""
        if "ROLLBACK_DRILL_" in line or SUCCESS in line:
            require(bool(match), "receipt marker must have GitHub timestamp")
            if msg.startswith(CHUNK):
                require(not digest_seen and not success_seen, "chunk after terminal marker")
                encoded = msg[len(CHUNK) :].encode("ascii")
                require(len(encoded) <= MAX_CHUNK_RECORD_ASCII, "encoded chunk exceeds cap")
                record = strict_json(encoded)
                shape(record, {"offset", "size", "total_size", "chunk_sha256", "full_sha256", "base64"}, "chunk")
                offset, size, total = record["offset"], record["size"], record["total_size"]
                require(
                    type(offset) is int
                    and type(size) is int
                    and type(total) is int
                    and 0 < total <= MAX_RECEIPT_BYTES
                    and offset == len(data)
                    and 0 < size == min(CHUNK_BYTES, total - offset),
                    "chunk offset/order/size invalid",
                )
                require(
                    matches(HEX64, record["full_sha256"]) and matches(HEX64, record["chunk_sha256"]), "invalid hash"
                )
                declared_size = total if declared_size is None else declared_size
                declared_digest = record["full_sha256"] if declared_digest is None else declared_digest
                require(total == declared_size and record["full_sha256"] == declared_digest, "chunk metadata drift")
                require(isinstance(record["base64"], str), "invalid base64 type")
                try:
                    part = base64.b64decode(record["base64"], validate=True)
                except (binascii.Error, ValueError) as exc:
                    raise ValueError("invalid base64") from exc
                require(
                    base64.b64encode(part).decode("ascii") == record["base64"]
                    and len(part) == size
                    and sha(part) == record["chunk_sha256"],
                    "chunk bytes or digest mismatch",
                )
                data.extend(part)
                chunks += 1
            elif msg.startswith(DIGEST):
                require(
                    not digest_seen and not success_seen and declared_size == len(data), "invalid digest marker/order"
                )
                require(
                    msg[len(DIGEST) :] == declared_digest == sha(bytes(data))
                    and chunks == (len(data) + CHUNK_BYTES - 1) // CHUNK_BYTES,
                    "full digest or chunk count mismatch",
                )
                digest_seen = True
            elif msg == SUCCESS:
                require(digest_seen and not success_seen, "missing or duplicate terminal success marker")
                success_seen = True
            else:
                raise ValueError("malformed or extra receipt marker")
        elif msg.startswith("ok "):
            require(not chunks and not digest_seen and not success_seen, "check label after receipt began")
            checked.append(msg[3:])
    if not digest_seen or not success_seen or declared_digest is None:
        raise ValueError("missing complete receipt or final marker")
    raw = bytes(data)
    if expected_sha256 is not None:
        require(matches(HEX64, expected_sha256) and expected_sha256 == declared_digest, "expected digest mismatch")
    receipt = strict_json(raw)
    validate_receipt(receipt, commit=commit, tree=tree, run_id=run_id, attempt=attempt)
    require(checked == PRECHECKS + receipt["checks"], "timestamped checks differ from canonical receipt")
    return raw, declared_digest, chunks


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_log", type=Path)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--attempt", required=True)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--output", type=Path, help="Write validated exact canonical JSON (new file only)")
    args = parser.parse_args()
    try:
        with args.job_log.open("rb") as source:
            log = source.read(MAX_LOG_BYTES + 1)
        raw, digest, chunks = verify_log(
            log,
            commit=args.commit,
            tree=args.tree,
            run_id=args.run_id,
            attempt=args.attempt,
            expected_sha256=args.expected_sha256,
        )
        if args.output is not None:
            with args.output.open("xb") as output:
                output.write(raw)
    except (ValueError, TypeError, KeyError, OverflowError, OSError) as exc:
        parser.exit(1, f"Receipt rejected: {exc}\n")
    print(f"Verified canonical receipt: {len(raw)} bytes, {chunks} chunks, SHA-256 {digest}")
    print("Offline integrity/contract checks only; independently verify actual GitHub job success and identity.")


if __name__ == "__main__":
    main()
