"""Offline rollback receipt contract tests with no Docker or provider access."""

import base64
import copy
import json
import unittest
from pathlib import Path

from tools.staging_receipt import CHUNK_BYTES, canonical, prepare_receipt, sha
from tools.verify_staging_receipt import (
    CHUNK,
    DIGEST,
    PRECHECKS,
    REVIEWED_HELPER_SHA256,
    SUCCESS,
    required_labels,
    validate_receipt,
    verify_log,
)

RECEIPT = Path(__file__).resolve().parents[1] / "docs/disposable-release-rollback-receipt-51979634795.json"
OBSERVED = {
    "commit": "46b4c3d1c46a6b25df163fcdb96cbaf13efff952",
    "tree": "47eaf2d5439ac9030ebd372af27c1ccb9852c11e",
    "run_id": "51979634795",
    "attempt": "1",
}
OBSERVED_SHA = "6a8d6c599812ed430140e6db7a600124f45eddfc0cdc2ffbdd21ae8e9590956c"
SYNTHETIC = {"commit": "a" * 40, "tree": "b" * 40, "run_id": "42", "attempt": "2"}
TIMESTAMP = "2026-01-01T01:02:03.1234567Z "


def transcript(receipt, *, raw=None):
    """Synthetic timestamped wire logs, not provider logs; use for deterministic tamper tests."""
    if raw is None:
        chunks, digest = prepare_receipt(receipt)
    else:
        digest = sha(raw)
        chunks = []
        for offset in range(0, len(raw), CHUNK_BYTES):
            part = raw[offset : offset + CHUNK_BYTES]
            chunks.append(
                canonical(
                    {
                        "offset": offset,
                        "size": len(part),
                        "total_size": len(raw),
                        "chunk_sha256": sha(part),
                        "full_sha256": digest,
                        "base64": base64.b64encode(part).decode("ascii"),
                    }
                ).decode("ascii")
            )
    return [
        *[TIMESTAMP + "ok " + label for label in PRECHECKS + receipt["checks"]],
        *[TIMESTAMP + CHUNK + line for line in chunks],
        TIMESTAMP + DIGEST + digest,
        TIMESTAMP + SUCCESS,
    ]


def wire(lines):
    return ("\n".join(lines) + "\n").encode("utf-8")


def synthetic_receipt():
    receipt = json.loads(RECEIPT.read_bytes())
    receipt.update(
        candidate_commit=SYNTHETIC["commit"],
        candidate_tree=SYNTHETIC["tree"],
        run_id=SYNTHETIC["run_id"],
        attempt=SYNTHETIC["attempt"],
    )
    return receipt


class ReceiptVerificationTests(unittest.TestCase):
    def test_retained_actual_public_receipt_exact_digest_and_contract(self):
        raw = RECEIPT.read_bytes()
        self.assertEqual(len(raw), 19167)
        self.assertEqual(sha(raw), OBSERVED_SHA)
        receipt = json.loads(raw)
        self.assertEqual(len(receipt["checks"]), 341)
        self.assertEqual(canonical(receipt), raw)
        validate_receipt(receipt, **OBSERVED)
        # Re-serialize the retained actual document into a synthetic log to test
        # the verifier independently of access to provider logs; not a new CI result.
        recovered, digest, count = verify_log(wire(transcript(receipt)), **OBSERVED, expected_sha256=OBSERVED_SHA)
        self.assertEqual((recovered, digest, count), (raw, OBSERVED_SHA, 26))

    def test_synthetic_round_trip_and_expected_binding(self):
        receipt = synthetic_receipt()
        lines = transcript(receipt)
        self.assertEqual(verify_log(wire(lines), **SYNTHETIC)[0], canonical(receipt))
        for key, value in (("commit", "c" * 40), ("tree", "d" * 40), ("run_id", "43"), ("attempt", "3")):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "expected commit/tree/run/attempt"):
                verify_log(wire(lines), **{**SYNTHETIC, key: value})
        with self.assertRaisesRegex(ValueError, "expected digest mismatch"):
            verify_log(wire(lines), **SYNTHETIC, expected_sha256="f" * 64)

    def test_missing_reordered_duplicate_or_extra_chunk_fails(self):
        lines = transcript(synthetic_receipt())
        first = next(i for i, line in enumerate(lines) if CHUNK in line)
        cases = [
            lines[:first] + lines[first + 1 :],
            [*lines[:first], lines[first + 1], lines[first], *lines[first + 2 :]],
            [*lines[:first], lines[first], *lines[first:]],
            lines[:-1],
            lines[:-2] + lines[-1:],
            [*lines, lines[first]],
            [*lines, lines[-1]],
            [*lines, lines[-2]],
            [*lines, TIMESTAMP + "ROLLBACK_DRILL_UNKNOWN_MARKER"],
            [*lines[:first], lines[first].removeprefix(TIMESTAMP), *lines[first + 1 :]],
        ]
        for index, missing_or_extra in enumerate(cases):
            with self.subTest(case=index), self.assertRaises(ValueError):
                verify_log(wire(missing_or_extra), **SYNTHETIC)

    def test_bad_chunk_fields_and_canonical_encoding(self):
        lines = transcript(synthetic_receipt())
        first = next(i for i, line in enumerate(lines) if CHUNK in line)
        record = json.loads(lines[first].split(CHUNK, 1)[1])
        for field, value in (
            ("offset", 1),
            ("size", 749),
            ("total_size", 32769),
            ("offset", True),
            ("base64", "!" + record["base64"][1:]),
            ("chunk_sha256", "0" * 64),
            ("full_sha256", "0" * 64),
        ):
            changed = lines.copy()
            changed[first] = TIMESTAMP + CHUNK + canonical({**record, field: value}).decode("ascii")
            with self.subTest(field=field), self.assertRaises(ValueError):
                verify_log(wire(changed), **SYNTHETIC)
        for raw in (json.dumps(record), canonical(record).decode().replace('"offset":0', '"offset":0,"offset":0')):
            changed = lines.copy()
            changed[first] = TIMESTAMP + CHUNK + raw
            with self.assertRaises(ValueError):
                verify_log(wire(changed), **SYNTHETIC)

    def test_log_checks_must_match_exact_order(self):
        lines = transcript(synthetic_receipt())
        modified = lines.copy()
        modified[10], modified[11] = modified[11], modified[10]
        with self.assertRaisesRegex(ValueError, "timestamped checks differ"):
            verify_log(wire(modified), **SYNTHETIC)
        with self.assertRaisesRegex(ValueError, "timestamped checks differ"):
            verify_log(wire(lines[:10] + lines[11:]), **SYNTHETIC)

    def test_self_consistent_transport_cannot_hide_invalid_receipt_contract(self):
        source = synthetic_receipt()
        for operation in (
            lambda r: r["checks"].remove("overdue evidence absent"),
            lambda r: r["checks"].remove("candidate authenticated download equals submitted canonical evidence"),
            lambda r: r["persistent_identity"][1]["volumes"]["database"].update(created_at="different"),
            lambda r: r["phase_container_ids"][1]["containers"].update(
                api=r["phase_container_ids"][0]["containers"]["api"]
            ),
            lambda r: r["helper_identity"][1].update(image_id=r["image_ids"]["baseline"]),
            lambda r: r["preserved_report_fingerprints"].pop(),
            lambda r: r.update(extra="not part of schema"),
        ):
            mutated = copy.deepcopy(source)
            operation(mutated)
            with self.assertRaises(ValueError):
                verify_log(wire(transcript(mutated)), **SYNTHETIC)

    def test_exact_reviewed_check_counter_rejects_consistently_rehashed_changes(self):
        source = synthetic_receipt()
        self.assertEqual(sum(required_labels().values()), 341)
        critical = (
            "POST v1 response 403",
            "POST v1 response 409",
            "cancellation stops live heartbeat",
            "helper exact fixture-key.pem transfer",
            "candidate expected completion result",
            "idempotent run ID",
            "preserved report is advisory",
            "preserved report exact artifact count",
            "stored artifact digest and size verified",
        )
        for label in critical:
            for change in ("delete", "duplicate", "replace"):
                receipt = copy.deepcopy(source)
                checks = receipt["checks"]
                index = checks.index(label)
                if change == "delete":
                    checks.pop(index)
                elif change == "duplicate":
                    checks.insert(index, label)
                else:
                    checks[index] = "POST v1 response 202"
                # Both the receipt and every log label are changed together and
                # all hashes recomputed, so transport integrity alone still passes.
                with (
                    self.subTest(label=label, change=change),
                    self.assertRaisesRegex(ValueError, "exact reviewed 341-label contract"),
                ):
                    verify_log(wire(transcript(receipt)), **SYNTHETIC)

    def test_independently_pinned_helper_source_rejects_rehashed_mismatch(self):
        source_path = RECEIPT.parents[1] / "tools/staging_fixture_transport.py"
        self.assertEqual(sha(source_path.read_bytes()), REVIEWED_HELPER_SHA256)
        receipt = synthetic_receipt()
        self.assertEqual(receipt["helper_source_sha256"], REVIEWED_HELPER_SHA256)
        receipt["helper_source_sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "independently pinned reviewed source"):
            verify_log(wire(transcript(receipt)), **SYNTHETIC)

    def test_rehashed_noncanonical_json_rejected(self):
        receipt = synthetic_receipt()
        raw = json.dumps(receipt, indent=1).encode("ascii")
        with self.assertRaisesRegex(ValueError, "noncanonical JSON"):
            verify_log(wire(transcript(receipt, raw=raw)), **SYNTHETIC)
