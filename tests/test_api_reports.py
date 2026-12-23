"""Run reports, findings, artifacts and cost, fed by evidence that went through the gateway."""

import asyncio
import json
import unittest
from urllib.parse import quote

try:
    import httpx
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from tests.support import requires_database
from tests.test_api_app import ORIGIN, ApiCase, assert_problem

FINDING = "orders-20:sql.select.count"


@requires_database
class ReportTests(ApiCase):
    def setUp(self):
        super().setUp()
        self.run_id = self.finished_run()
        self.path = f"/v1/runs/{self.run_id}"

    def test_detail_reports_the_server_side_result(self):
        body = self.get(self.path, "reader").json()
        self.assertEqual((body["state"], body["verdict"], body["reason_code"]), ("complete", "fail", "budget_exceeded"))
        self.assertEqual(body["decision"], {"outcome": "fail", "exit_code": 1, "check_conclusion": "neutral"})
        self.assertEqual(body["findings"], [{
            "key": FINDING, "case": "orders-20", "metric": "sql.select.count", "base": 1, "head": 21, "delta": 20,
            "unit": "queries/request", "maximum": 3, "cause_status": "hypothesis",
        }])
        self.assertEqual(body["coverage"], {"required": 2, "observed": 2})
        self.assertEqual(len(body["measurements"]), 2)
        self.assertEqual(body["revisions"]["base"], "a" * 40)
        self.assertEqual(body["artifacts"][0]["expired"], False)
        self.assertIsNone(body["usage"]["head"]["total_nano_usd"])

    def test_enforced_policy_changes_the_conclusion(self):
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET enforcement = 'enforced' WHERE id = :id", id=self.run_id)
        self.assertEqual(self.get(self.path).json()["decision"]["check_conclusion"], "failure")

    def standing(self, run_id: object) -> tuple:
        """What the detail and the run list say about whether a result still counts."""
        detail = self.get(f"/v1/runs/{run_id}").json()
        page = self.get(f"/v1/repos/{self.repo.repo_id}/runs").json()
        listed = {item["id"]: item["current"] for item in page["items"]}
        self.assertEqual(listed[str(run_id)], detail["current"])
        return detail["current"], (detail["decision"] or {}).get("check_conclusion")

    def select(self, comparison_id: object) -> None:
        """What intake does when the pull request's head is this comparison again."""
        with self.tx() as sql:
            sql("UPDATE proofmerge.check_runs SET selected_at = clock_timestamp() WHERE comparison_id = :id",
                id=comparison_id)

    def test_only_the_selected_comparison_of_a_pull_request_is_current(self):
        first = self.finished_run(pull=7, check=True)
        path = f"/v1/runs/{first}"
        self.assertEqual(self.standing(first), (True, "neutral"))
        tag = self.get(path).headers["etag"]
        other_pull, *_ = self.seed_run(self.repo, pull=8, check=True)

        newer, *_ = self.seed_run(self.repo, pull=7, check=True)  # A new head.
        self.assertEqual(self.standing(first), (False, None))
        self.assertEqual(self.standing(newer), (True, None))
        self.assertEqual(self.standing(other_pull), (True, None))
        response = self.get(path, **{"If-None-Match": tag})
        self.assertEqual((response.status_code, response.json()["current"]), (200, False))
        decision = response.json()["decision"]
        self.assertEqual((decision["outcome"], decision["exit_code"], response.json()["verdict"]), ("fail", 1, "fail"))

        replayed = self.post(f"{path}/replay", "maintainer").json()["run_id"]  # Does not select it again.
        self.assertEqual([self.standing(run)[0] for run in (first, replayed, newer)], [False, False, True])

        comparison = self.rows("SELECT comparison_id FROM proofmerge.runs WHERE id = :id", id=first)[0]
        self.select(comparison["comparison_id"])  # The pull request returns to the earlier head.
        self.assertEqual([self.standing(run)[0] for run in (first, replayed, newer)], [False, True, False])

    def test_a_manual_run_is_current_until_a_newer_attempt_exists(self):
        self.assertEqual(self.standing(self.run_id), (True, "neutral"))
        tag = self.get(self.path).headers["etag"]
        child = self.post(f"{self.path}/replay", "maintainer").json()["run_id"]
        self.assertEqual(self.standing(self.run_id), (False, "neutral"))
        self.assertEqual(self.standing(child), (True, None))
        self.assertEqual(self.get(self.path, **{"If-None-Match": tag}).status_code, 200)

    def test_etag_supports_polling(self):
        first = self.get(self.path)
        tag = first.headers["etag"]
        for header in (tag, f"W/{tag}", f'"other", {tag}'):
            response = self.get(self.path, **{"If-None-Match": header})
            self.assertEqual((response.status_code, response.content, response.headers["etag"]), (304, b"", tag))
        self.assertEqual(self.get(self.path, **{"If-None-Match": '"stale"'}).status_code, 200)

    def test_finding_includes_paired_attempts_and_replay(self):
        body = self.get(f"{self.path}/findings/{quote(FINDING, safe='')}").json()
        self.assertEqual(body["evidence_status"], "available")
        self.assertEqual([len(body["attempts"][arm]) for arm in ("base", "head")], [3, 3])
        self.assertEqual(body["finding"]["first_divergence"]["head"], 20)
        self.assertEqual(body["replay"]["command"], "proofmerge compare --demo --case orders-20")
        assert_problem(self, self.get(f"{self.path}/findings/nope:nope"), 404, "finding_not_found")

    def fetch_once_decoded(self, path: str) -> dict:
        """TestClient decodes paths twice. This transport decodes once, as uvicorn does."""

        async def fetch():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN) as client:
                return (await client.get(path, headers=self.headers("owner"))).json()

        return asyncio.run(fetch())

    def test_escaped_finding_keys_round_trip(self):
        key = "a%2Fb:sql.select.count"
        with self.tx() as sql:
            evidence = dict(self.rows("SELECT evidence FROM proofmerge.findings WHERE run_id = :id", id=self.run_id)[0])
            sql("INSERT INTO proofmerge.findings (org_id, repo_id, run_id, finding_key, metric, evidence) "
                "VALUES (:org, :repo, :run, :key, 'sql.select.count', CAST(:evidence AS jsonb))",
                org=self.repo.org_id, repo=self.repo.repo_id, run=self.run_id, key=key,
                evidence=json.dumps({**evidence["evidence"], "key": key, "case": "a/b"}))
        body = self.fetch_once_decoded(f"{self.path}/findings/{quote(key, safe='')}")
        self.assertEqual((body["finding"]["key"], body["evidence_status"]), (key, "unavailable"))

    def test_artifact_download_expiry_and_loss(self):
        artifact = self.get(self.path).json()["artifacts"][0]
        url = f"{self.path}/artifacts/{artifact['key']}"
        response = self.get(url, "reader")
        self.assertEqual(len(response.content), artifact["size"])
        self.assertEqual(response.headers["content-disposition"], f'attachment; filename="{artifact["key"]}"')
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        assert_problem(self, self.get(f"{self.path}/artifacts/other.json"), 404, "artifact_not_found")

        object_key = self.rows("SELECT object_key FROM proofmerge.artifacts WHERE run_id = :id", id=self.run_id)[0]
        self.store.delete(object_key["object_key"])
        assert_problem(self, self.get(url), 503, "artifact_unavailable")
        self.assertEqual(self.get(f"{self.path}/findings/{FINDING}").json()["evidence_status"], "unavailable")

        with self.tx() as sql:
            sql("UPDATE proofmerge.artifacts SET created_at = now() - interval '2 days', "
                "expires_at = now() - interval '1 day' WHERE run_id = :id", id=self.run_id)
        assert_problem(self, self.get(url), 410, "artifact_expired")
        finding = self.get(f"{self.path}/findings/{FINDING}").json()
        self.assertEqual((finding["evidence_status"], finding["attempts"]), ("expired", None))
        self.assertTrue(self.get(self.path).json()["artifacts"][0]["expired"])

    def test_cost_never_totals_partial_data(self):
        cost = f"/v1/repos/{self.repo.repo_id}/cost"
        body = self.get(cost, "finance").json()
        self.assertEqual((body["runs_counted"], body["attempts"], body["total_nano_usd"]), (1, 0, None))

        def usage(total, with_usage):
            arm = {"provenance": "simulated", "attempts": 2, "attempts_with_usage": with_usage, "unknown_attempts": 0,
                   "successful_tasks": 3, "models": {"m": 2}, "total_nano_usd": total, "per_success_nano_usd": None,
                   "priced_as_of": "2026-01-01"}
            return json.dumps({"base": arm, "head": arm})

        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET usage = CAST(:usage AS jsonb) WHERE id = :id", id=self.run_id,
                usage=usage(2**60, 2))
        body = self.get(cost, "finance").json()
        self.assertEqual(body["total_nano_usd"], str(2**61))
        self.assertEqual(body["cost_per_successful_task_nano_usd"][:6], str(2**61 // 6)[:6])
        self.assertEqual((body["known_usage_fraction"], body["models"], body["priced_as_of"], body["provenance"]),
                         (1.0, {"m": 4}, "2026-01-01", "simulated"))
        self.assertEqual(self.get(self.path).json()["usage"]["head"]["total_nano_usd"], str(2**60))

        second = self.finished_run()
        with self.tx() as sql:
            sql("UPDATE proofmerge.runs SET usage = CAST(:usage AS jsonb) WHERE id = :id", id=second,
                usage=usage(None, 1))
        body = self.get(cost).json()
        self.assertEqual((body["total_nano_usd"], body["cost_per_successful_task_nano_usd"]), (None, None))
        self.assertEqual((body["attempts"], body["known_usage_fraction"]), (8, 0.75))
        assert_problem(self, self.get(f"{cost}?days=91"), 422, "invalid_request")

    def test_cost_merges_model_counts_and_drops_a_mixed_price_date(self):
        def arm(models, date):
            return {"provenance": "simulated", "attempts": 2, "attempts_with_usage": 2, "unknown_attempts": 0,
                    "successful_tasks": 1, "models": models, "total_nano_usd": 5, "per_success_nano_usd": None,
                    "priced_as_of": date}

        cost = f"/v1/repos/{self.repo.repo_id}/cost"
        for head_date, expected in (("2026-01-01", "2026-01-01"), ("2026-02-01", None), (None, None)):
            usage = {"base": arm({"m": 2}, "2026-01-01"), "head": arm({"m": 1, "n": 1}, head_date)}
            with self.tx() as sql:
                sql("UPDATE proofmerge.runs SET usage = CAST(:usage AS jsonb) WHERE id = :id", id=self.run_id,
                    usage=json.dumps(usage))
            body = self.get(cost).json()
            self.assertEqual((body["models"], body["total_nano_usd"], body["priced_as_of"]),
                             ({"m": 3, "n": 1}, "10", expected))
