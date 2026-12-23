"""Start the Compose deployment with throwaway secrets and take one run through it.

Usage: python tools/deployment_smoke.py [--keep]

The script builds the image, prepares the database, provisions an organisation, repository, user and runner with the
operator commands, submits a run through the API, measures it with the real runner and checks the verdict. It also sends
a signed webhook, deletes the repository and restores a backup. It uses its own Compose project and ports,
and removes its containers and volumes at the end.
"""

import argparse
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PROJECT = "proofmerge-smoke"
PORTS = {"API": 18000, "INGRESS": 18001, "GATEWAY": 18002}
INSTALLATION, REPOSITORY, USER = 4101, 4201, 4301


class Deployment:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.secret = secrets.token_urlsafe(32)
        self.values = {
            "PROOFMERGE_PUBLIC_URL": f"http://127.0.0.1:{PORTS['API']}",
            "PROOFMERGE_GITHUB_WEBHOOK_SECRET": self.secret,
            **{f"PROOFMERGE_{name}_DB_PASSWORD": secrets.token_urlsafe(24)
               for name in ("ADMIN", "MIGRATE", "API", "GATEWAY", "WEBHOOK", "WORKER")},
            **{f"PROOFMERGE_{name}_PORT": str(port) for name, port in PORTS.items()},
        }

    def compose(self, *arguments: str, timeout: float = 300, capture: bool = False, data: str | None = None) -> str:
        env_file = self.directory / "env"
        env_file.write_text("".join(f"{name}={value}\n" for name, value in self.values.items()), "utf-8")
        result = subprocess.run(
            ["docker", "compose", "-p", PROJECT, "-f", str(ROOT / "infra/compose.yaml"), "--env-file", str(env_file),
             *arguments],
            timeout=timeout, check=False, input=None if data is None else data.encode(),
            stdout=subprocess.PIPE if capture else None,
        )
        if result.returncode:
            raise SystemExit(f"docker compose {arguments[0]} exited with {result.returncode}")
        return (result.stdout or b"").decode()

    def admin(self, *arguments: str, data: str | None = None) -> dict:
        output = self.compose("run", "--rm", "-T", "--no-deps", "admin", *arguments, capture=True, data=data)
        return json.loads(output.strip().splitlines()[-1])


def check(condition: object, message: str) -> None:
    if not condition:
        raise SystemExit(f"FAIL {message}")
    print(f"ok   {message}", flush=True)


def exercise(deployment: Deployment) -> None:
    import httpx

    started = time.monotonic()
    deployment.compose("run", "--rm", "-T", "migrate")
    deployment.values["PROOFMERGE_ORG_ID"] = deployment.admin("create-org", "--slug", "smoke")["org_id"]
    services = ("api", "gateway", "ingress", "worker")
    deployment.compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "240", *services)
    check(True, f"all services are healthy after {time.monotonic() - started:.0f}s")

    deployment.admin("register-installation", "--github-installation-id", str(INSTALLATION))
    repo = deployment.admin(
        "register-repository", "--github-installation-id", str(INSTALLATION), "--github-repository-id",
        str(REPOSITORY), "--full-name", "acme/orders", "--approved-by", str(USER),
    )["repo_id"]
    deployment.admin("grant-role", "--repo", repo, "--github-user-id", str(USER), "--role", "owner")
    session = deployment.admin("create-session", "--github-user-id", str(USER), "--login", "smoke")
    token = deployment.admin("create-runner", "--name", "smoke")["token"]

    api = httpx.Client(base_url=deployment.values["PROOFMERGE_PUBLIC_URL"], timeout=15)
    check(api.get("/v1/session").status_code == 401, "an anonymous request is refused")
    page = api.get("/")
    check(page.status_code == 200 and "script-src 'self'" in page.headers["content-security-policy"],
          "the dashboard is served with a strict content policy")
    api.cookies.set("proofmerge", session["session_token"])
    csrf = api.get("/v1/session").json()["csrf_token"]
    created = api.post(
        f"/v1/repos/{repo}/runs", json={"base": "a" * 40, "head": "b" * 40, "mode": "explicit"},
        headers={"Origin": deployment.values["PROOFMERGE_PUBLIC_URL"], "X-CSRF-Token": csrf,
                 "Idempotency-Key": uuid4().hex},
    )
    check(created.status_code == 202, "the API accepts a run")
    run_id = created.json()["run_id"]

    (deployment.directory / "runner-token").write_text(token, "utf-8")
    config = deployment.directory / "runner.json"
    config.write_text(json.dumps({
        "gateway_url": f"http://127.0.0.1:{PORTS['GATEWAY']}", "token_file": "runner-token", "repositories": [],
        "workloads": [],
    }), "utf-8")
    runner = subprocess.run(
        [sys.executable, "-m", "services.runner.agent", "--config", str(config), "--once"], cwd=ROOT, timeout=120,
        check=False,
    )
    check(runner.returncode == 0, "the runner completes one lease")
    run = api.get(f"/v1/runs/{run_id}").json()
    finding = next((item for item in run["findings"] if item["case"] == "orders-20"), {})
    check((run["state"], run["verdict"], finding.get("base"), finding.get("head")) == ("complete", "fail", 1, 21),
          "the run fails with 1 -> 21 reads on orders-20")
    detail = api.get(f"/v1/runs/{run_id}/findings/{finding['key']}").json()
    check(detail["evidence_status"] == "available" and detail["attempts"], "the API reads the stored evidence")

    body = json.dumps({"action": "suspend", "installation": {"id": INSTALLATION}}).encode()
    signature = "sha256=" + hmac.new(deployment.secret.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-GitHub-Event": "installation", "X-GitHub-Delivery": str(uuid4()), "X-Hub-Signature-256": signature,
               "Content-Type": "application/json"}
    ingress = f"http://127.0.0.1:{PORTS['INGRESS']}/v1/github/events"
    check(httpx.post(ingress, content=body, headers=headers, timeout=15).status_code == 202,
          "ingress accepts a signed delivery")
    check(httpx.post(ingress, content=body + b" ", headers=headers, timeout=15).status_code == 401,
          "ingress refuses a changed body")

    check(evidence_files(deployment) == 1, "the evidence volume holds the run's object")
    dump = deployment.compose(
        "exec", "-T", "db", "pg_dump", "-U", "postgres", "--clean", "--if-exists", "proofmerge", capture=True)
    receipt = deployment.admin("delete-repository", "--repo", repo, "--reason", "smoke_test")
    check(receipt["counts"]["runs"] == 1 and evidence_files(deployment) == 0,
          "deleting the repository removes its rows and its evidence")
    restore(deployment, dump, json.dumps(receipt))


def restore(deployment: Deployment, dump: str, receipt: str) -> None:
    """Follow the runbook onto an empty server."""
    deployment.compose("down", "--volumes", timeout=120)
    deployment.compose("run", "--rm", "-T", "prepare-database")
    deployment.compose("exec", "-T", "db", "psql", "-q", "-U", "postgres", "-d", "proofmerge", "-v", "ON_ERROR_STOP=1",
                       data=dump, capture=True)
    deployment.compose("run", "--rm", "-T", "migrate")
    replayed = [deployment.admin("replay-deletions", "--receipts", "-", data=receipt) for _ in range(2)]
    check([item["deleted"] for item in replayed] == [1, 0], "a restore does not bring back a deleted repository")


def evidence_files(deployment: Deployment) -> int:
    count = "import os; print(sum(len(files) for *_, files in os.walk(os.environ['PROOFMERGE_EVIDENCE_DIR'])))"
    return int(deployment.compose(
        "run", "--rm", "-T", "--no-deps", "--entrypoint", "python", "admin", "-c", count, capture=True,
    ).strip().splitlines()[-1])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="Leave the deployment running for inspection")
    args = parser.parse_args()
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    with tempfile.TemporaryDirectory() as directory:
        deployment = Deployment(Path(directory))
        try:
            deployment.compose("build", "migrate", timeout=1500)
            exercise(deployment)
        except SystemExit:
            with contextlib.suppress(SystemExit):
                deployment.compose("logs", "--tail", "30")
            raise
        finally:
            if not args.keep:
                deployment.compose("down", "--volumes", "--remove-orphans", timeout=120)
    return 0


if __name__ == "__main__":
    sys.exit(main())
