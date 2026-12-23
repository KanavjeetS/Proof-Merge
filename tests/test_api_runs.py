"""Creating, listing, cancelling and replaying runs."""

import unittest
from concurrent.futures import ThreadPoolExecutor

try:
    from fastapi.testclient import TestClient
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from packages.core.canonical import digest
from packages.core.policy import DEFAULT_POLICY, policy_digest
from tests.support import requires_database
from tests.test_api_app import ORIGIN, ApiCase, assert_problem

BASE, HEAD = "a" * 40, "b" * 40


@requires_database
class CreateRunTests(ApiCase):
    def create(self, key=None, **body):
        payload = {"base": BASE, "head": HEAD, "mode": "explicit", **body}
        return self.post(f"/v1/repos/{self.repo.repo_id}/runs", "maintainer", body=payload, key=key)

    def count(self, table: str) -> int:
        return self.rows(f"SELECT count(*) AS n FROM proofmerge.{table} WHERE org_id = :org", org=self.repo.org_id)[0]["n"]

    def test_manifest_follows_the_decision_record(self):
        response = self.create(policy_version=1, workload_id=str(self.repo.workload_id))
        self.assertEqual(response.status_code, 202, response.text)
        run_id = response.json()["run_id"]
        self.assertEqual(response.json()["status_url"], f"/v1/runs/{run_id}")
        row = self.rows("SELECT manifest, digest FROM proofmerge.comparisons WHERE org_id = :org", org=self.repo.org_id)[0]
        workload = self.rows("SELECT * FROM proofmerge.workload_versions WHERE id = :id", id=self.repo.workload_id)[0]
        self.assertEqual(row["manifest"], {
            "schema": 1, "mode": "explicit", "github_repository_id": self.repo.github_repository_id,
            "base": BASE, "head": HEAD, "target": None, "fork": None,
            "workload": {"key": workload["workload_key"], "version": 1, "digest": workload["bundle_digest"]},
            "policy_version": 1, "policy_digest": policy_digest(DEFAULT_POLICY), "pairs": 3, "seed": 0,
        })
        self.assertEqual(row["digest"], digest(row["manifest"]))

    def test_idempotency_and_deduplication(self):
        first = self.create(key="one").json()["run_id"]
        self.assertEqual(self.create(key="one").json()["run_id"], first)
        assert_problem(self, self.create(key="one", head="c" * 40), 409, "idempotency_key_reused")
        self.assertEqual(self.create(key="two").json()["run_id"], first)
        self.assertEqual((self.count("comparisons"), self.count("runs")), (1, 1))

    def test_changing_only_enforcement_starts_a_new_comparison(self):
        first = self.create(key="one").json()["run_id"]
        with self.tx() as sql:
            sql("INSERT INTO proofmerge.policy_versions (org_id, repo_id, version, schema_version, digest, document, "
                "enforcement, created_by) SELECT org_id, repo_id, 2, schema_version, digest, document, 'enforced', 1 "
                "FROM proofmerge.policy_versions WHERE id = :id", id=self.repo.policy_id)
            sql("UPDATE proofmerge.repositories SET approved_policy_version_id = (SELECT id FROM "
                "proofmerge.policy_versions WHERE repo_id = :repo AND version = 2) WHERE id = :repo", repo=self.repo.repo_id)
        second = self.create(key="two").json()["run_id"]
        self.assertNotEqual(first, second)
        modes = {str(row["id"]): row["enforcement"] for row in self.rows(
            "SELECT id, enforcement FROM proofmerge.runs WHERE org_id = :org", org=self.repo.org_id)}
        self.assertEqual(modes, {first: "advisory", second: "enforced"})

    def test_concurrent_identical_requests_queue_one_run(self):
        headers = self.headers("maintainer", key="same")
        body = {"base": BASE, "head": HEAD, "mode": "explicit"}

        def send(index: int):
            own = headers if index % 2 else {**headers, "Idempotency-Key": f"other-{index}"}
            return TestClient(self.app, base_url=ORIGIN).post(
                f"/v1/repos/{self.repo.repo_id}/runs", headers=own, json=body
            )

        with ThreadPoolExecutor(8) as pool:
            responses = list(pool.map(send, range(16)))
        self.assertEqual({response.status_code for response in responses}, {202}, [r.text for r in responses])
        self.assertEqual(len({response.json()["run_id"] for response in responses}), 1)
        self.assertEqual((self.count("comparisons"), self.count("runs")), (1, 1))

    def test_refusals(self):
        assert_problem(self, self.create(policy_version=2), 409, "policy_version_stale")
        assert_problem(self, self.create(workload_id=str(self.seed_repository().workload_id)), 422, "unknown_workload")
        for body in ({"base": "main"}, {"mode": "merge_base"}, {"extra": "sneaky"}, {"policy_version": "1"}):
            response = self.create(**body)
            assert_problem(self, response, 422, "invalid_request")
            self.assertNotIn("sneaky", response.text)
            self.assertNotIn("main", response.text.replace("domain", ""))
        for key in ("x" * 129, "has space"):
            assert_problem(self, self.create(key=key), 422, "invalid_request")
        headers = self.headers("maintainer")
        del headers["Idempotency-Key"]
        response = self.client.post(
            f"/v1/repos/{self.repo.repo_id}/runs", headers=headers, json={"base": BASE, "head": HEAD, "mode": "explicit"}
        )
        assert_problem(self, response, 422, "invalid_request")
        with self.tx() as sql:
            sql("UPDATE proofmerge.repositories SET default_workload_version_id = NULL WHERE id = :id", id=self.repo.repo_id)
        assert_problem(self, self.create(), 409, "workload_missing")
        with self.tx() as sql:
            sql("UPDATE proofmerge.repositories SET approved_policy_version_id = NULL WHERE id = :id", id=self.repo.repo_id)
        assert_problem(self, self.create(), 409, "policy_not_approved")


@requires_database
class HistoryTests(ApiCase):
    def list(self, **params):
        response = self.client.get(
            f"/v1/repos/{self.repo.repo_id}/runs", headers=self.headers("reader"), params=params
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_pages_are_stable_while_new_runs_arrive(self):
        seeded = [str(self.seed_run(self.repo)[0]) for _ in range(5)]
        with self.tx() as sql:
            # Equal timestamps force the id half of the cursor to matter.
            sql("UPDATE proofmerge.runs SET created_at = '2026-01-01T00:00:00Z' WHERE org_id = :org", org=self.repo.org_id)
        first = self.list(limit=2)
        self.seed_run(self.repo)
        seen = [item["id"] for item in first["items"]]
        cursor = first["next_cursor"]
        while cursor:
            page = self.list(limit=2, cursor=cursor)
            seen += [item["id"] for item in page["items"]]
            cursor = page["next_cursor"]
        self.assertEqual(sorted(seen), sorted(seeded))
        for value in ("tampered", "W10", "a" * 250):
            response = self.get(f"/v1/repos/{self.repo.repo_id}/runs?cursor={value}")
            assert_problem(self, response, 422, "invalid_cursor")
        assert_problem(self, self.get(f"/v1/repos/{self.repo.repo_id}/runs?limit=101"), 422, "invalid_request")

    def test_filters_and_summary(self):
        finished = self.finished_run(pull=7)
        with self.tx() as sql:
            sql("UPDATE proofmerge.comparisons SET pull_author = 'dependabot[bot]' WHERE org_id = :org", org=self.repo.org_id)
        queued = str(self.seed_run(self.repo, pull=8)[0])
        item = self.list(verdict="fail")["items"][0]
        self.assertEqual(
            (item["id"], item["pull_number"], item["author"], item["state"], item["finding_count"], item["attempt"]),
            (finished, 7, "dependabot[bot]", "complete", 1, 1),
        )
        self.assertEqual(item["coverage"], {"required": 2, "observed": 2})
        for params, expected in (
            ({"pull": 8}, [queued]), ({"state": "queued"}, [queued]), ({"state": "complete"}, [finished]),
            ({"author": "dependabot[bot]"}, [finished]), ({"author": "nobody"}, []),
            ({"enforcement": "enforced"}, []), ({"created_after": "2999-01-01T00:00:00Z"}, []),
            ({"created_before": "2999-01-01T00:00:00Z", "pull": 7}, [finished]),
        ):
            self.assertEqual([row["id"] for row in self.list(**params)["items"]], expected, params)

    def test_cancel(self):
        run_id = str(self.seed_run(self.repo)[0])
        for key in ("stop", "stop", "again"):
            self.assertEqual(self.post(f"/v1/runs/{run_id}/cancel", "maintainer", key=key).status_code, 202)
        self.assertTrue(self.get(f"/v1/runs/{run_id}").json()["cancel_requested"])
        audits = self.rows("SELECT action FROM proofmerge.audit_events WHERE resource_id = :id", id=run_id)
        self.assertEqual(audits, [{"action": "run.cancel_requested"}])
        finished = self.finished_run()
        assert_problem(self, self.post(f"/v1/runs/{finished}/cancel"), 409, "run_finished")
        assert_problem(self, self.post(f"/v1/runs/{finished}/cancel", "maintainer", key="stop"), 409, "idempotency_key_reused")

    def test_replay_appends_a_linked_attempt_and_queues_a_check(self):
        parent = self.finished_run(check=True)
        response = self.post(f"/v1/runs/{parent}/replay", "maintainer", key="r1")
        self.assertEqual(response.status_code, 202, response.text)
        child = response.json()["run_id"]
        self.assertEqual(self.post(f"/v1/runs/{parent}/replay", "maintainer", key="r1").json()["run_id"], child)
        detail = self.get(f"/v1/runs/{child}").json()
        self.assertEqual((detail["attempt"], detail["parent_run_id"], detail["state"]), (2, parent, "queued"))
        outbox = self.rows("SELECT event_kind FROM proofmerge.publication_outbox WHERE run_id = :id", id=child)
        self.assertEqual(outbox, [{"event_kind": "check_queued"}])
        self.assertEqual(self.get(f"/v1/runs/{parent}").json()["state"], "complete")
        assert_problem(self, self.post(f"/v1/runs/{child}/replay"), 409, "run_not_finished")
        third = self.post(f"/v1/runs/{parent}/replay").json()["run_id"]
        self.assertEqual(self.get(f"/v1/runs/{third}").json()["attempt"], 3)
