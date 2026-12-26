"""Bounded, canonical log transport of the disposable rollback rehearsal receipt."""

import base64
import hashlib
import json

MAX_RECEIPT_BYTES = 32 * 1024
CHUNK_BYTES = 750
MAX_CHUNK_RECORD_ASCII = 1400


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def prepare_receipt(receipt: dict) -> tuple[list[str], str]:
    """Validate and serialize the entire receipt before emitting any success evidence."""
    data = canonical(receipt)
    if not 0 < len(data) <= MAX_RECEIPT_BYTES:
        raise RuntimeError("bounded evidence receipt")
    full_digest = sha(data)
    records = []
    for offset in range(0, len(data), CHUNK_BYTES):
        chunk = data[offset : offset + CHUNK_BYTES]
        record = {
            "offset": offset,
            "size": len(chunk),
            "total_size": len(data),
            "chunk_sha256": sha(chunk),
            "full_sha256": full_digest,
            "base64": base64.b64encode(chunk).decode("ascii"),
        }
        encoded = canonical(record).decode("ascii")
        if len(encoded) > MAX_CHUNK_RECORD_ASCII:
            raise RuntimeError("bounded receipt chunk")
        records.append(encoded)
    return records, full_digest


def emit_completed_receipt(receipt: dict) -> None:
    # Preflight every record; errors cannot produce an apparent successful receipt.
    records, digest = prepare_receipt(receipt)
    for record in records:
        print("ROLLBACK_DRILL_RECEIPT_CHUNK", record, flush=True)
    print("ROLLBACK_DRILL_SHA256", digest, flush=True)
    # Success is announced only after validated serialization AND all receipt records.
    print("ok all disposable upgrade and rollback steps passed", flush=True)
