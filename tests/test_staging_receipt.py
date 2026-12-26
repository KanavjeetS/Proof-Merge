"""Synthetic receipt transport regressions; no Docker, provider or network access."""

import base64
import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from tools.staging_receipt import MAX_RECEIPT_BYTES, canonical, emit_completed_receipt, prepare_receipt

PHASES = ("baseline", "candidate", "rollback")
SERVICES = ("api", "gateway", "ingress", "worker", "db")


def hexid(n):
    return f"{n:064x}"


def representative_receipt():
    """Fake identifiers only; match the real result schema and 345 observed check-label scale."""
    volumes = {
        name: {
            "name": f"proofmerge-rollback-synthetic_{name}",
            "created_at": "2026-01-01T00:00:00Z",
            "mountpoint_sha256": hexid(i + 1),
            "driver": "local",
        }
        for i, name in enumerate(("database", "evidence"))
    }
    return {
        "baseline_commit": "a" * 40,
        "baseline_tree": "b" * 40,
        "candidate_commit": "c" * 40,
        "candidate_tree": "d" * 40,
        "run_id": "12345678901",
        "attempt": "1",
        "runner": "standard-public-github-ubuntu-24.04",
        "image_ids": {"baseline": "sha256:" + hexid(50), "candidate": "sha256:" + hexid(51)},
        "checks": [f"synthetic {i:03d} expected verified fixture check" for i in range(345)],
        "persistent_identity": [{"phase": phase, "db_container_id": hexid(10), "volumes": volumes} for phase in PHASES],
        "phase_container_ids": [
            {
                "phase": phase,
                "containers": {
                    service: hexid(10 if service == "db" else 100 + i * 10 + j) for j, service in enumerate(SERVICES)
                },
            }
            for i, phase in enumerate(PHASES)
        ],
        "docker_version": "28.0.1",
        "base_image_pulls": {
            f"{image}@sha256:{hexid(i + 20)}": {
                "repo_digests": [f"{image.split(':')[0]}@sha256:{hexid(i + 20)}"],
                "image_id": "sha256:" + hexid(i + 30),
            }
            for i, image in enumerate(("postgres:16-alpine", "node:22-alpine", "python:3.11-slim-bookworm"))
        },
        "postgres_image_id": "sha256:" + hexid(30),
        "helper_source_sha256": hexid(60),
        "helper_identity": [{"phase": phase, "id": hexid(61), "image_id": "sha256:" + hexid(51)} for phase in PHASES],
        "build_seconds": 41.2,
        "baseline_seconds": 37.1,
        "candidate_seconds": 46.1,
        "rollback_seconds": 29.2,
        "preserved_report_fingerprints": [hexid(i + 70) for i in range(5)],
    }


class ReceiptTransportTests(unittest.TestCase):
    def test_representative_round_trip_above_previous_cap(self):
        sample = representative_receipt()
        expected = canonical(sample)
        self.assertGreater(len(expected), 16 * 1024)
        self.assertLessEqual(len(expected), MAX_RECEIPT_BYTES)
        records, digest = prepare_receipt(sample)
        self.assertEqual(digest, hashlib.sha256(expected).hexdigest())
        recovered = bytearray()
        for line in records:
            self.assertLessEqual(len(line.encode("ascii")), 1400)
            record = json.loads(line)
            self.assertEqual(record["offset"], len(recovered))
            self.assertEqual(record["total_size"], len(expected))
            self.assertEqual(record["full_sha256"], digest)
            chunk = base64.b64decode(record["base64"], validate=True)
            self.assertEqual(len(chunk), record["size"])
            self.assertLessEqual(len(chunk), 750)
            self.assertEqual(hashlib.sha256(chunk).hexdigest(), record["chunk_sha256"])
            recovered.extend(chunk)
        self.assertEqual(bytes(recovered), expected)
        self.assertEqual(json.loads(recovered), sample)

    def test_exact_32k_boundary_and_oversize_no_success(self):
        overhead = len(canonical({"padding": ""}))
        padding = "a" * (MAX_RECEIPT_BYTES - overhead)
        records, _ = prepare_receipt({"padding": padding})
        self.assertEqual(json.loads(records[-1])["total_size"], MAX_RECEIPT_BYTES)
        output = io.StringIO()
        with redirect_stdout(output), self.assertRaisesRegex(RuntimeError, "bounded evidence receipt"):
            emit_completed_receipt({"padding": padding + "a"})
        self.assertEqual(output.getvalue(), "")

    def test_serialization_error_never_prints_success_or_partial_receipt(self):
        for sample in ({"bad": object()}, {"bad": float("nan")}):
            output = io.StringIO()
            with redirect_stdout(output), self.assertRaises((TypeError, ValueError)):
                emit_completed_receipt(sample)
            self.assertEqual(output.getvalue(), "")
        output = io.StringIO()
        with patch("tools.staging_receipt.MAX_CHUNK_RECORD_ASCII", 200), redirect_stdout(output):
            with self.assertRaisesRegex(RuntimeError, "bounded receipt chunk"):
                emit_completed_receipt({"padding": "a" * 3000})
        self.assertEqual(output.getvalue(), "")

    def test_success_marker_after_chunks_and_digest_only(self):
        output = io.StringIO()
        with redirect_stdout(output):
            emit_completed_receipt(representative_receipt())
        lines = output.getvalue().splitlines()
        self.assertTrue(all(line.startswith("ROLLBACK_DRILL_RECEIPT_CHUNK ") for line in lines[:-2]))
        self.assertTrue(lines[-2].startswith("ROLLBACK_DRILL_SHA256 "))
        self.assertEqual(lines[-1], "ok all disposable upgrade and rollback steps passed")

    def test_output_error_never_prints_final_success(self):
        calls = []

        def broken(*args, **_kwargs):
            calls.append(args)
            if len(calls) == 2:
                raise OSError("synthetic log output failure")

        with patch("builtins.print", side_effect=broken), self.assertRaises(OSError):
            emit_completed_receipt(representative_receipt())
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call[0] == "ROLLBACK_DRILL_RECEIPT_CHUNK" for call in calls))
