"""Provisioning under the owner role, then used by the real applications."""

import json
import tempfile
import unittest
from pathlib import Path

try:
    from fastapi.testclient import TestClient
except ModuleNotFoundError:
    raise unittest.SkipTest("The control extra is not installed") from None

from evals.lab.workloads import lab_descriptor
from services.admin.__main__ import AdminError, run
from services.api.app import build_control_app, build_gateway_app
from services.common.evidence_store import FilesystemStore
from tests.support import DatabaseTestCase, requires_database


@requires_database
class AdminTests(DatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.owner = self.engine("proofmerge_owner")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.github_id = self.seed_repository().github_installation_id + 1
        self.org = run(self.owner, ["create-org", "--slug", f"admin-{self.github_id}"[:60]])["org_id"]

    def admin_command(self, *arguments: str) -> dict:
        return run(self.owner, [*arguments, "--org", self.org])

    def register(self) -> str:
        self.admin_command("register-installation", "--github-installation-id", str(self.github_id))
        return self.admin_command(
            "register-repository", "--github-installation-id", str(self.github_id), "--github-repository-id", "99",
            "--full-name", "acme/shop", "--approved-by", "5",
        )["repo_id"]

    def test_provisioned_repository_is_usable(self):
        repo = self.register()
        self.admin_command("grant-role", "--repo", repo, "--github-user-id", "5", "--role", "owner")
        session = self.admin_command("create-session", "--github-user-id", "5", "--login", "dev")["session_token"]
        token = self.admin_command("create-runner", "--name", "laptop")["token"]
        store = FilesystemStore(self.root / "evidence")
        app = build_control_app(
            engine=self.engine("proofmerge_api"), org_id=self.org_uuid(), public_url="http://localhost:8000",
            store=store,
        )
        client = TestClient(app, base_url="http://localhost:8000", cookies={"proofmerge": session})
        setup = client.get(f"/v1/repos/{repo}/setup").json()
        self.assertTrue(setup["policy"]["ok"] and setup["workload"]["ok"])
        gateway = TestClient(build_gateway_app(
            engine=self.engine("proofmerge_gateway"), org_id=self.org_uuid(), store=store
        ))
        bearer = {"Authorization": f"Bearer {token}"}
        self.assertEqual(gateway.post("/v1/runner/leases", headers=bearer).status_code, 204)
        self.assertTrue(client.get(f"/v1/repos/{repo}/setup").json()["runner"]["ok"])
        stored = self.rows("SELECT token_digest FROM proofmerge.runners WHERE org_id = :o", o=self.org)
        self.assertNotIn(token, str(stored))
        self.admin_command("revoke-runner", "--name", "laptop")
        self.assertEqual(gateway.post("/v1/runner/leases", headers=bearer).status_code, 401)
        actions = {row["action"] for row in self.rows(
            "SELECT action FROM proofmerge.audit_events WHERE org_id = :o", o=self.org)}
        self.assertLessEqual(
            {"organization.created", "installation.registered", "repository.registered", "policy.approved",
             "workload.registered", "member.granted_owner", "runner.created", "runner.revoked",
             "session.provisioned"},
            actions,
        )

    def org_uuid(self):
        from uuid import UUID

        return UUID(self.org)

    def test_register_workload_versions_and_validation(self):
        repo = self.register()
        path = self.root / "descriptor.json"
        path.write_text(json.dumps(lab_descriptor(("orders-1",))))
        arguments = ("register-workload", "--repo", repo, "--key", "smoke", "--descriptor", str(path),
                     "--approved-by", "5")
        self.assertEqual(self.admin_command(*arguments)["version"], 1)
        second = self.admin_command(*arguments, "--default")
        self.assertEqual(second["version"], 2)
        default = self.rows("SELECT default_workload_version_id AS id FROM proofmerge.repositories WHERE id = :r", r=repo)
        self.assertEqual(str(default[0]["id"]), second["workload_id"])
        path.write_text('{"schema": 1}')
        with self.assertRaises(ValueError):
            self.admin_command(*arguments)
        with self.assertRaises(AdminError):
            self.admin_command("grant-role", "--repo", self.org, "--github-user-id", "5", "--role", "reader")

    def test_duplicates_are_refused_and_revocation_removes_the_route(self):
        self.register()
        with self.assertRaisesRegex(AdminError, "constraint"):
            self.admin_command("register-installation", "--github-installation-id", str(self.github_id))
        route = "SELECT 1 FROM proofmerge_ingress.installation_routes WHERE github_installation_id = :g"
        self.assertEqual(len(self.rows(route, g=self.github_id)), 1)
        self.admin_command("revoke-installation", "--github-installation-id", str(self.github_id))
        self.assertEqual(self.rows(route, g=self.github_id), [])
        with self.assertRaises(AdminError):
            self.admin_command("revoke-installation", "--github-installation-id", str(self.github_id))
        with self.assertRaises(AdminError):
            self.register_again()

    def register_again(self):
        self.admin_command(
            "register-repository", "--github-installation-id", str(self.github_id), "--github-repository-id", "100",
            "--full-name", "acme/other", "--approved-by", "5",
        )
