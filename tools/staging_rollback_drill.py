"""Candidate isolated release/rollback drill. UNEXECUTED until authorized on public GitHub CI."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.server
import io
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx

REPO = "KanavjeetS/Proof-Merge"
BRANCH = "codex/enterprise-evidence-hardening"
BASE = "45f3d6cad1cb2bc4f31378d117376e0e6f48afd7"
BASE_TREE = "fd383ea88b03ab8214559cbe9972be80f0525d73"
SCHEMA = "0005_check_selection"
DATABASE = "postgres:16-alpine@sha256:20edbde7749f822887a1a022ad526fde0a47d6b2be9a8364433605cf65099416"
BASE_IMAGES = (
    "node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400",
    "python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254",
)
SERVICES = ("api", "gateway", "ingress", "worker")
CONTAINER_PORTS = {"api": 8000, "ingress": 8001, "gateway": 8002}
VOLUME_TARGETS = {"database": "/var/lib/postgresql/data", "evidence": "/var/lib/proofmerge/evidence"}
PORTS = {"api": 18100, "ingress": 18101, "gateway": 18102}
TLS_PORT = 18443
ORIGIN = f"https://127.0.0.1:{TLS_PORT}"
HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "content-length",
}


def check(ok: object, label: str) -> None:
    if not ok:
        raise RuntimeError(label)
    print("ok", label, flush=True)


def sha(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True, timeout=60).strip()


def authorized_context(target: str) -> dict:
    """Fail closed on local desktops, private/fork PRs, and other branches."""
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
        or os.environ.get("RUNNER_OS") != "Linux"
        or os.environ.get("RUNNER_ARCH") != "X64"
        or os.environ.get("GITHUB_REPOSITORY") != REPO
        or os.environ.get("GITHUB_EVENT_NAME") != "pull_request"
        or os.environ.get("GITHUB_HEAD_REF") != BRANCH
    ):
        raise RuntimeError("This drill is restricted to the owned public standard GitHub runner/PR")
    data = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    pr = data["pull_request"]
    if (
        data["repository"]["private"]
        or pr["head"]["repo"]["full_name"] != REPO
        or pr["head"]["ref"] != BRANCH
        or pr["head"]["sha"] != target
    ):
        raise RuntimeError("Not the exact approved same-repository public PR")
    if not re.fullmatch(r"[0-9a-f]{40}", target) or git("rev-parse", "HEAD") != target:
        raise RuntimeError("Exact feature SHA mismatch")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise RuntimeError("Runner checkout is not clean")
    check(git("rev-parse", f"{BASE}^{{tree}}") == BASE_TREE, "pinned prior main tree")
    check(
        subprocess.run(["git", "merge-base", "--is-ancestor", BASE, target], check=False).returncode == 0,
        "baseline is an ancestor",
    )
    # Only the currently reviewed identical migration/compose/dependency contract is supported.
    check(
        subprocess.run(
            ["git", "diff", "--quiet", BASE, target, "--", "infra/compose.yaml", "infra/migrations", "infra/docker"],
            check=False,
        ).returncode
        == 0,
        "rollback-compatible identical infra/schema/build contract",
    )
    return {
        "baseline_commit": BASE,
        "baseline_tree": BASE_TREE,
        "candidate_commit": target,
        "candidate_tree": git("rev-parse", "HEAD^{tree}"),
        "run_id": os.environ["GITHUB_RUN_ID"],
        "attempt": os.environ["GITHUB_RUN_ATTEMPT"],
        "runner": "standard-public-github-ubuntu-24.04",
    }


def archive(ref: str, dest: Path) -> None:
    """Export only committed trusted source; no working-tree secrets, git config or generated caches."""
    raw = subprocess.check_output(["git", "archive", "--format=tar", ref], timeout=60)
    dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        members = tar.getmembers()
        for m in members:
            p = Path(m.name)
            if p.is_absolute() or ".." in p.parts or not (m.isfile() or m.isdir()):
                raise RuntimeError("Non-regular or unsafe Git archive member")
        tar.extractall(dest, members=members, filter="data")


class LocalProxy:
    """Fixture-only HTTPS transport; local self-signed cert trusted by the test client."""

    def __init__(self, directory: Path):
        self.cert, key = directory / "cert.pem", directory / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-x509",
                "-days",
                "1",
                "-keyout",
                str(key),
                "-out",
                str(self.cert),
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )

        class Handler(http.server.BaseHTTPRequestHandler):
            timeout = 15

            def log_message(self, *_args):
                # Never print cookie, bearer, URL/query or body.
                return

            def forward(self):
                parsed = urlsplit(self.path)
                if parsed.netloc or parsed.scheme or not self.path.startswith("/") or self.path.startswith("//"):
                    self.send_error(400)
                    return
                if self.headers.get("Transfer-Encoding"):
                    self.send_error(400)
                    return
                n = int(self.headers.get("Content-Length", "0"))
                if n < 0 or n > 16 * 1024 * 1024:
                    self.send_error(413)
                    return
                upstream = (
                    "ingress"
                    if parsed.path == "/v1/github/events"
                    else ("gateway" if parsed.path.startswith("/v1/runner/") else "api")
                )
                headers = [(a, b) for a, b in self.headers.items() if a.casefold() not in HOP]
                # Preserve Host and Origin; explicitly identify the fixture TLS termination.
                headers += [("X-Forwarded-Proto", "https")]
                try:
                    with httpx.Client(trust_env=False, follow_redirects=False, timeout=15) as local:
                        # Stream raw bytes so Content-Encoding/headers remain internally consistent.
                        with local.stream(
                            self.command,
                            f"http://127.0.0.1:{PORTS[upstream]}{self.path}",
                            headers=headers,
                            content=self.rfile.read(n),
                        ) as result:
                            body = b"".join(result.iter_raw())
                            self.send_response(result.status_code)
                            for k, v in result.headers.multi_items():
                                if k.casefold() not in HOP:
                                    self.send_header(k, v)
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
                except (httpx.HTTPError, OSError):
                    self.send_error(502)

            do_GET = forward
            do_POST = forward
            do_PATCH = forward
            do_DELETE = forward

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", TLS_PORT), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)


class Drill:
    def __init__(self, scratch: Path, target: str, receipt: dict):
        self.scratch, self.target, self.receipt = scratch, target, receipt
        self.project = "proofmerge-rollback-" + uuid4().hex[:10]
        self.baseline, self.candidate = scratch / "baseline", scratch / "candidate"
        archive(BASE, self.baseline)
        archive(target, self.candidate)
        self.override = scratch / "isolated.json"
        self.override.write_text(
            json.dumps({"networks": {n: {"internal": True, "enable_ipv6": False} for n in ("edge", "data")}})
        )
        self.env_file = scratch / "fixture.env"
        self.env_file.touch(mode=0o600)
        self.docker_home = scratch / "docker-home"
        self.docker_home.mkdir(mode=0o700)
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.docker_home),
            "DOCKER_CONFIG": str(self.docker_home),
            "LANG": "C.UTF-8",
        }
        self.images = {name: f"{self.project}-{name}:fixture" for name in ("baseline", "candidate")}
        self.image_ids = {}
        self.values = {
            "PROOFMERGE_IMAGE": self.images["baseline"],
            "PROOFMERGE_PUBLIC_URL": ORIGIN,
            "PROOFMERGE_GITHUB_WEBHOOK_SECRET": secrets.token_urlsafe(32),
            **{
                f"PROOFMERGE_{n}_DB_PASSWORD": secrets.token_urlsafe(24)
                for n in ("ADMIN", "MIGRATE", "API", "GATEWAY", "WEBHOOK", "WORKER")
            },
            **{f"PROOFMERGE_{n.upper()}_PORT": str(port) for n, port in PORTS.items()},
            "PROOFMERGE_GITHUB_APP_ID": "",
            "PROOFMERGE_GITHUB_CLIENT_ID": "",
            "PROOFMERGE_GITHUB_CLIENT_SECRET": "",
            "PROOFMERGE_GITHUB_PRIVATE_KEY_PATH": "/dev/null",
        }
        self.receipt["image_ids"] = self.image_ids
        self.receipt["checks"] = []
        self.proxy = None
        self.client = None
        self.repo = self.foreign = self.org = self.token = self.session = self.csrf = ""
        self.preserved = []
        self.persistence = None
        self.receipt["persistent_identity"] = []
        self.receipt["phase_container_ids"] = []

    def record_check(self, yes, label):
        check(yes, label)
        self.receipt["checks"].append(label)

    def docker(self, *args, data=None, timeout=180, capture=True):
        # Unix local daemon only; temporary Docker config excludes registry logins, remote contexts and git credentials.
        result = subprocess.run(
            ["docker", "--host", "unix:///var/run/docker.sock", *args],
            input=data,
            env=self.env,
            capture_output=capture,
            timeout=timeout,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"docker {args[0]} failed ({result.returncode}); runtime output withheld")
        return result.stdout or b""

    def compose(self, *args, **kwargs):
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in self.values.items()))
        return self.docker(
            "compose",
            "-p",
            self.project,
            "-f",
            str(self.candidate / "infra/compose.yaml"),
            "-f",
            str(self.override),
            "--env-file",
            str(self.env_file),
            *args,
            **kwargs,
        )

    def sql(self, statement):
        # SQL is fixed fixture-only or derived from a validated UUID. No output contains secret values.
        result = self.compose(
            "exec", "-T", "db", "psql", "-U", "postgres", "-d", "proofmerge", "-v", "ON_ERROR_STOP=1", "-tAc", statement
        )
        return result.decode().strip()

    def admin(self, *args):
        return json.loads(
            self.compose("run", "--rm", "-T", "--no-deps", "--pull", "never", "admin", *args)
            .decode()
            .strip()
            .splitlines()[-1]
        )

    def build(self):
        version = self.docker("version", "--format", "{{.Server.Os}} {{.Server.Version}}").decode().split()
        self.record_check(version[0] == "linux" and int(version[1].split(".")[0]) >= 28, "local Linux Docker >=28")
        self.receipt["docker_version"] = version[1]
        # Record actual registry digests and image IDs of the explicitly pinned base pulls.
        # This does not pin the Dockerfile frontend or attest every build-time executable.
        self.receipt["base_image_pulls"] = {}
        for reference in (DATABASE, *BASE_IMAGES):
            self.docker("pull", reference, timeout=300)
            pulled = json.loads(self.docker("image", "inspect", reference))[0]
            digest = reference.split("@")[1]
            matching = sorted(v for v in pulled["RepoDigests"] if v.endswith("@" + digest))
            self.record_check(
                bool(matching) and re.fullmatch(r"sha256:[0-9a-f]{64}", pulled["Id"]),
                f"{reference.split('@')[0]} digest-pinned image available locally",
            )
            self.receipt["base_image_pulls"][reference] = {"repo_digests": matching, "image_id": pulled["Id"]}
        self.receipt["postgres_image_id"] = self.receipt["base_image_pulls"][DATABASE]["image_id"]
        for name, path in (("baseline", self.baseline), ("candidate", self.candidate)):
            self.docker(
                "build",
                "-q",
                "-t",
                self.images[name],
                "-f",
                str(path / "infra/docker/Dockerfile"),
                str(path),
                timeout=900,
            )
            self.image_ids[name] = (
                self.docker("image", "inspect", "--format", "{{.Id}}", self.images[name]).decode().strip()
            )
            self.record_check(re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_ids[name]), f"{name} built image ID")
        self.record_check(
            self.image_ids["candidate"] != self.image_ids["baseline"], "candidate image differs from baseline"
        )
        config = json.loads(self.compose("config", "--format", "json"))
        self.record_check(
            all(
                config["networks"][n]["internal"] and not config["networks"][n].get("enable_ipv6", False)
                for n in ("data", "edge")
            ),
            "both runtime Compose networks explicitly internal and IPv6 disabled",
        )
        for service in ("ingress", "api", "gateway"):
            self.record_check(
                len(config["services"][service]["ports"]) == 1
                and [
                    (p["host_ip"], str(p["published"]), int(p["target"]), p["protocol"])
                    for p in config["services"][service]["ports"]
                ]
                == [("127.0.0.1", str(PORTS[service]), CONTAINER_PORTS[service], "tcp")],
                f"{service} exact configured loopback binding",
            )

    def provision_repo(self, org, installation, repository):
        self.admin("register-installation", "--org", org, "--github-installation-id", str(installation))
        repo = self.admin(
            "register-repository",
            "--org",
            org,
            "--github-installation-id",
            str(installation),
            "--github-repository-id",
            str(repository),
            "--full-name",
            f"fixture/repo-{repository}",
            "--approved-by",
            "4301",
        )["repo_id"]
        self.admin("grant-role", "--org", org, "--repo", repo, "--github-user-id", "4301", "--role", "owner")
        return str(UUID(repo))

    def bootstrap(self):
        self.compose("run", "--rm", "-T", "--pull", "never", "migrate")
        self.org = str(UUID(self.admin("create-org", "--slug", "rollback-main")["org_id"]))
        self.values["PROOFMERGE_ORG_ID"] = self.org
        self.repo = self.provision_repo(self.org, 4101, 4201)
        other = str(UUID(self.admin("create-org", "--slug", "rollback-foreign")["org_id"]))
        self.foreign = self.provision_repo(other, 4102, 4202)
        self.session = self.admin("create-session", "--github-user-id", "4301", "--login", "fixture")["session_token"]
        self.token = self.admin("create-runner", "--name", "fixture")["token"]
        self.record_check(
            self.sql("SELECT version_num FROM proofmerge.alembic_version") == SCHEMA, "baseline migration head"
        )
        self.start("baseline")
        self.proxy = LocalProxy(self.scratch)
        self.client = httpx.Client(
            base_url=ORIGIN, verify=str(self.proxy.cert), trust_env=False, timeout=15, follow_redirects=False
        )
        self.record_check(self.client.get("/v1/session").status_code == 401, "anonymous denied over fixture TLS")
        self.client.cookies.set("__Host-proofmerge", self.session)
        self.csrf = self.request("GET", "/v1/session", 200)["csrf_token"]

    def verify_persistence(self, phase, containers):
        db = containers["db"]
        self.record_check(db["Image"] == self.receipt["postgres_image_id"], f"{phase} exact DB image")
        volumes = {}
        for name in VOLUME_TARGETS:
            full_name = f"{self.project}_{name}"
            view = json.loads(self.docker("volume", "inspect", full_name))[0]
            self.record_check(
                view["Name"] == full_name
                and view["Driver"] == "local"
                and view["Scope"] == "local"
                and view["Labels"]["com.docker.compose.project"] == self.project
                and view["Labels"]["com.docker.compose.volume"] == name,
                f"{phase} {name} project-local volume identity",
            )
            # Named volume IDs are names; include creation timestamp and mountpoint
            # fingerprint so recreating a same-named volume does not silently pass.
            volumes[name] = {
                "name": view["Name"],
                "created_at": view["CreatedAt"],
                "mountpoint_sha256": sha(view["Mountpoint"].encode()),
                "driver": view["Driver"],
            }
        for service, (name, writable) in {
            "db": ("database", True),
            "api": ("evidence", False),
            "gateway": ("evidence", True),
            "worker": ("evidence", True),
        }.items():
            matches = [m for m in containers[service]["Mounts"] if m["Destination"] == VOLUME_TARGETS[name]]
            self.record_check(
                len(matches) == 1
                and matches[0]["Type"] == "volume"
                and matches[0]["Name"] == volumes[name]["name"]
                and matches[0]["RW"] is writable
                and sha(matches[0]["Source"].encode()) == volumes[name]["mountpoint_sha256"],
                f"{phase} {service} exact persistent mount and mode",
            )
        identity = {"db_container_id": db["Id"], "volumes": volumes}
        if self.persistence is None:
            self.persistence = identity
        else:
            self.record_check(identity == self.persistence, f"{phase} retained DB container and both volume identities")
        self.receipt["persistent_identity"].append({"phase": phase, **identity})

    def start(self, image_phase, phase=None):
        phase = phase or image_phase
        self.values["PROOFMERGE_IMAGE"] = self.images[image_phase]
        self.compose(
            "up", "-d", "--no-build", "--no-deps", "--pull", "never", "--wait", "--wait-timeout", "180", *SERVICES
        )
        containers = {}
        for service in (*SERVICES, "db"):
            cid = self.compose("ps", "-q", service).decode().strip()
            self.record_check(bool(cid), f"{phase} {service} container exists")
            view = json.loads(self.docker("inspect", cid))[0]
            containers[service] = view
            self.record_check(view["Id"] == cid and view["State"]["Running"], f"{phase} {service} exact running ID")
            if service in SERVICES:
                self.record_check(view["Image"] == self.image_ids[image_phase], f"{phase} {service} exact image")
            expected_ports = (
                {f"{CONTAINER_PORTS[service]}/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(PORTS[service])}]}
                if service in PORTS else {}
            )
            # Docker may include unbound EXPOSE fields; only actual nonempty bindings count.
            actual_ports = {k: v for k, v in (view["NetworkSettings"]["Ports"] or {}).items() if v}
            host_ports = {k: v for k, v in (view["HostConfig"]["PortBindings"] or {}).items() if v}
            self.record_check(
                actual_ports == host_ports == expected_ports and not view["HostConfig"]["PublishAllPorts"],
                f"{phase} {service} exact actual port binding",
            )
            expected_networks = {f"{self.project}_data"}
            if service != "db":
                expected_networks.add(f"{self.project}_edge")
            self.record_check(
                set(view["NetworkSettings"]["Networks"]) == expected_networks,
                f"{phase} {service} exact isolated network set",
            )
            if service == "db":
                continue
            route = self.compose(
                "exec",
                "-T",
                service,
                "python",
                "-c",
                "from pathlib import Path; rows=Path('/proc/net/route').read_text().splitlines()[1:]; "
                "assert not any(row.split()[1]=='00000000' for row in rows); print('no-default-route')",
            )
            self.record_check(route.decode().strip() == "no-default-route", f"{phase} {service} has no default route")
        for net in ("data", "edge"):
            view = json.loads(self.docker("network", "inspect", f"{self.project}_{net}"))[0]
            self.record_check(
                view["Internal"] is True and view["EnableIPv6"] is False and view["Driver"] == "bridge",
                f"{phase} {net} internal IPv4-only bridge",
            )
        observed_ids = {service: value["Id"] for service, value in containers.items()}
        for previous in self.receipt["phase_container_ids"]:
            self.record_check(
                all(observed_ids[service] != previous["containers"][service] for service in SERVICES),
                f"{phase} runtime containers replaced since {previous['phase']}",
            )
        self.receipt["phase_container_ids"].append({"phase": phase, "containers": observed_ids})
        self.verify_persistence(phase, containers)
        self.record_check(
            self.sql("SELECT version_num FROM proofmerge.alembic_version") == SCHEMA, f"{phase} schema compatible"
        )
        out = self.compose(
            "exec",
            "-T",
            "worker",
            "python",
            "-c",
            "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:9464/healthz').read()==b'ok\\n'; "
            "print('healthy')",
        )
        self.record_check(out.decode().strip() == "healthy", f"{phase} worker health response")
        metrics = self.compose(
            "exec",
            "-T",
            "worker",
            "python",
            "-c",
            "import urllib.request; body=urllib.request.urlopen('http://127.0.0.1:9464/metrics').read(); "
            "assert b'proofmerge_runs' in body and b'proofmerge_expired_leases' in body; print('metrics-ok')",
        )
        self.record_check(metrics.decode().strip() == "metrics-ok", f"{phase} worker metrics response")

    def ready(self, phase):
        # Gateway readiness uses a private loopback binding, not a public route.
        with httpx.Client(trust_env=False, timeout=10) as host:
            self.record_check(
                host.get(f"http://127.0.0.1:{PORTS['gateway']}/readyz").json() == {"status": "ok"},
                f"{phase} gateway JSON readiness",
            )
        self.record_check(self.request("GET", "/readyz", 200) == {"status": "ok"}, f"{phase} TLS API JSON readiness")
        page = self.client.get("/")
        self.record_check(
            page.status_code == 200 and "script-src 'self'" in page.headers.get("content-security-policy", ""),
            f"{phase} served dashboard CSP",
        )
        self.record_check(
            self.client.get(f"/v1/repos/{self.foreign}").status_code == 404, f"{phase} foreign tenant denied"
        )

    def request(self, method, path, code, **kwargs):
        assert self.client is not None
        r = self.client.request(method, path, **kwargs)
        self.record_check(r.status_code == code, f"{method} {path.split('/')[1]} response {code}")
        return r.json()

    def mutation(self, method, path, code, body, key):
        return self.request(
            method, path, code, json=body, headers={"Origin": ORIGIN, "X-CSRF-Token": self.csrf, "Idempotency-Key": key}
        )

    def signed_ingress_fixture(self):
        body = canonical({"action": "suspend", "installation": {"id": 4102}})
        signature = (
            "sha256="
            + hmac.new(self.values["PROOFMERGE_GITHUB_WEBHOOK_SECRET"].encode(), body, hashlib.sha256).hexdigest()
        )
        headers = {
            "X-GitHub-Event": "installation",
            "X-GitHub-Delivery": str(uuid4()),
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        }
        self.record_check(
            self.client.post("/v1/github/events", content=body, headers=headers).status_code == 202,
            "TLS ingress accepted verified fixture signature",
        )
        self.record_check(
            self.client.post("/v1/github/events", content=body + b" ", headers=headers).status_code == 401,
            "TLS ingress rejected modified signed fixture",
        )
        self.record_check(
            self.sql("SELECT count(*) FROM proofmerge.webhook_receipts") == "1",
            "one fixture webhook stored; no real provider intake",
        )

    def submit(self, seed, key):
        body = {
            "base": "a" * 40,
            "head": hashlib.sha1(seed.encode(), usedforsecurity=False).hexdigest(),
            "mode": "explicit",
        }
        path = f"/v1/repos/{self.repo}/runs"
        run = self.mutation("POST", path, 202, body, key)["run_id"]
        run = str(UUID(run))
        self.record_check(self.mutation("POST", path, 202, body, key)["run_id"] == run, "idempotent run ID")
        self.preserved.append((body, key, run))
        # Explicit API-created runs have no real GitHub check. Register a synthetic check intent only in fixture SQL.
        self.sql(
            "INSERT INTO proofmerge.check_runs (org_id,repo_id,comparison_id) "
            f"SELECT org_id,repo_id,comparison_id FROM proofmerge.runs WHERE id='{run}'::uuid"
        )
        return run

    def runner(self, phase, run, overdue=False):
        lease = self.request("POST", "/v1/runner/leases", 200, headers={"Authorization": f"Bearer {self.token}"})
        self.record_check(lease["run_id"] == run, "runner claimed intended run")
        headers = {"Authorization": f"Bearer {lease['capability']}"}
        generation = {"generation": lease["generation"]}
        path = f"/v1/runner/leases/{run}"
        self.request("POST", f"{path}/heartbeat", 200, json=generation, headers=headers)
        if overdue:
            # Controlled fault: worker unavailable, lease still live, first-start beyond budget.
            self.compose("stop", "worker", timeout=120)
            self.sql(
                f"UPDATE proofmerge.runs SET started_at=clock_timestamp()-interval '16 minutes' WHERE id='{run}'::uuid"
            )
        digest = lease["comparison_digest"]
        self.record_check(re.fullmatch(r"[0-9a-f]{64}", digest), "manifest digest shape")
        evidence = json.loads(
            self.docker(
                "run",
                "--rm",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                self.images[phase],
                "python",
                "-c",
                "import json,sys; from evals.lab.workloads import lab_evidence; "
                "print(json.dumps(lab_evidence(sys.argv[1])))",
                digest,
            )
        )
        if overdue:
            self.record_check(
                self.sql(
                    f"SELECT lease_expires_at > clock_timestamp() AND "
                    "started_at <= clock_timestamp() - interval '15 minutes' "
                    f"FROM proofmerge.runs WHERE id='{run}'::uuid"
                ) == "t",
                "overdue submission immediately preceded by live lease and expired first-start deadline",
            )
        result = self.request(
            "POST",
            f"{path}/complete",
            200,
            headers=headers,
            json={**generation, "outcome": "evidence", "evidence": evidence},
        )
        self.record_check(
            result == {"outcome": "failed" if overdue else "completed"}, f"{phase} expected completion result"
        )
        self.request(
            "POST",
            f"{path}/complete",
            409,
            headers=headers,
            json={**generation, "outcome": "evidence", "evidence": evidence},
        )
        report = self.request("GET", f"/v1/runs/{run}", 200)
        expected = (
            ("failed", "inconclusive", "deadline_exceeded") if overdue else ("complete", "fail", "budget_exceeded")
        )
        self.record_check(
            (report["state"], report["verdict"], report["reason_code"]) == expected, f"{phase} terminal verdict"
        )
        self.record_check(
            self.sql(
                f"SELECT count(*) FROM proofmerge.publication_outbox WHERE run_id='{run}'::uuid "
                "AND event_kind='check_finalized'"
            )
            == "1",
            f"{phase} exactly one final outbox intent",
        )
        self.record_check(report["enforcement"] == "advisory", f"{phase} terminal report advisory")
        if overdue:
            self.record_check(not report["artifacts"] and not report["findings"], "overdue evidence absent")
            self.compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--wait", "worker")
        else:
            # Gateway stores the exact canonical submitted document, not HTTP envelope.
            expected_bytes = canonical(evidence)
            self.record_check(len(report["artifacts"]) == 1, f"{phase} exactly one normal evidence artifact")
            a = report["artifacts"][0]
            self.record_check(
                a["digest"] == sha(expected_bytes) and a["size"] == len(expected_bytes),
                f"{phase} report artifact matches submitted evidence digest and size",
            )
            download = self.client.get(f"/v1/runs/{run}/artifacts/{a['key']}")
            self.record_check(
                download.status_code == 200
                and download.content == expected_bytes
                and sha(download.content) == a["digest"],
                f"{phase} authenticated download equals submitted canonical evidence",
            )
            finding = next((x for x in report["findings"] if x["case"] == "orders-20"), {})
            self.record_check(
                (finding.get("base"), finding.get("head")) == (1, 21), "owned synthetic SQL count 1 to 21"
            )
        return self.fingerprint(run)

    def cancel_candidate(self, run):
        lease = self.request("POST", "/v1/runner/leases", 200, headers={"Authorization": f"Bearer {self.token}"})
        self.record_check(lease["run_id"] == run, "candidate cancel fixture claimed")
        headers = {"Authorization": f"Bearer {lease['capability']}"}
        generation = {"generation": lease["generation"]}
        path = f"/v1/runner/leases/{run}"
        self.request("POST", f"{path}/heartbeat", 200, json=generation, headers=headers)
        self.mutation("POST", f"/v1/runs/{run}/cancel", 202, {}, "candidate-cancel-request")
        self.record_check(
            self.request("POST", f"{path}/heartbeat", 409, json=generation, headers=headers)["code"]
            == "cancel_requested",
            "cancellation stops live heartbeat",
        )
        self.record_check(
            self.request("POST", f"{path}/complete", 200, headers=headers, json={**generation, "outcome": "cancelled"})
            == {"outcome": "cancelled"},
            "candidate cancellation acknowledged",
        )
        report = self.request("GET", f"/v1/runs/{run}", 200)
        self.record_check(
            report["state"] == "cancelled"
            and report["enforcement"] == "advisory"
            and not report["artifacts"]
            and not report["findings"],
            "candidate advisory cancellation stores no evidence",
        )
        self.record_check(
            self.sql(
                f"SELECT count(*) FROM proofmerge.publication_outbox WHERE run_id='{run}'::uuid "
                "AND event_kind='check_finalized'"
            )
            == "1",
            "exactly one cancelled outbox intent",
        )
        return self.fingerprint(run)

    def fingerprint(self, run):
        report = self.request("GET", f"/v1/runs/{UUID(run)!s}", 200)
        self.record_check(report["enforcement"] == "advisory", "preserved report is advisory")
        expected_count = 1 if report["state"] == "complete" else 0
        self.record_check(len(report["artifacts"]) == expected_count, "preserved report exact artifact count")
        objects = {}
        for a in report["artifacts"]:
            r = self.client.get(f"/v1/runs/{run}/artifacts/{a['key']}")
            self.record_check(
                r.status_code == 200 and sha(r.content) == a["digest"] and len(r.content) == a["size"],
                "stored artifact digest and size verified",
            )
            objects[a["key"]] = {"digest": sha(r.content), "size": len(r.content)}
        # Stable terminal fields and exact artifact bytes; avoid unrelated dynamic UI metadata.
        fields = {
            k: report[k]
            for k in (
                "id",
                "repo_id",
                "state",
                "verdict",
                "enforcement",
                "reason_code",
                "comparison_digest",
                "started_at",
                "finished_at",
                "findings",
            )
        }
        return sha(canonical({"report": fields, "artifacts": objects}))

    def quiesce(self):
        self.record_check(
            self.sql("SELECT count(*) FROM proofmerge.runs WHERE state IN ('queued','leased','running','analyzing')")
            == "0",
            "no outstanding work before version switch",
        )
        self.compose("stop", *SERVICES, timeout=120)
        self.compose("rm", "-f", *SERVICES, timeout=120)
        self.record_check(
            not self.compose("ps", "-q", *SERVICES).strip(), "old gateway/worker/API/ingress removed before switch"
        )

    def verify_preserved(self, fingerprints, phase):
        for r, old in fingerprints.items():
            self.record_check(self.fingerprint(r) == old, f"{phase} preserved terminal report and artifact")
        for body, key, run in self.preserved:
            self.record_check(
                self.mutation("POST", f"/v1/repos/{self.repo}/runs", 202, body, key)["run_id"] == run,
                f"{phase} preserved idempotency key",
            )

    def execute(self):
        for port in (*PORTS.values(), TLS_PORT):
            with socket.socket() as s:
                s.bind(("127.0.0.1", port))
        began = time.monotonic()
        self.build()
        self.receipt["build_seconds"] = round(time.monotonic() - began, 3)
        began = time.monotonic()
        self.bootstrap()
        self.ready("baseline")
        self.signed_ingress_fixture()
        self.request(
            "POST",
            f"/v1/repos/{self.repo}/runs",
            403,
            json={"base": "a" * 40, "head": "b" * 40, "mode": "explicit"},
            headers={"Origin": ORIGIN, "Idempotency-Key": "bad-csrf"},
        )
        baseline_run = self.submit("baseline", "baseline-create")
        fingerprints = {baseline_run: self.runner("baseline", baseline_run)}
        self.quiesce()
        self.receipt["baseline_seconds"] = round(time.monotonic() - began, 3)
        began = time.monotonic()
        self.values["PROOFMERGE_IMAGE"] = self.images["candidate"]
        self.compose("run", "--rm", "-T", "--no-deps", "--pull", "never", "migrate")
        self.record_check(
            self.sql("SELECT version_num FROM proofmerge.alembic_version") == SCHEMA,
            "candidate migration compatibility",
        )
        self.start("candidate")
        self.ready("candidate")
        self.verify_preserved(fingerprints, "upgrade")
        overdue = self.submit("candidate-overdue", "candidate-overdue-create")
        fingerprints[overdue] = self.runner("candidate", overdue, overdue=True)
        cancelled = self.submit("candidate-cancelled", "candidate-cancelled-create")
        fingerprints[cancelled] = self.cancel_candidate(cancelled)
        candidate_run = self.submit("candidate-normal", "candidate-normal-create")
        fingerprints[candidate_run] = self.runner("candidate", candidate_run)
        self.quiesce()
        self.receipt["candidate_seconds"] = round(time.monotonic() - began, 3)
        began = time.monotonic()
        # Roll back executable images only; leave the migrated database and evidence volume in place.
        self.start("baseline", phase="rollback")
        self.ready("rollback")
        self.verify_preserved(fingerprints, "rollback")
        rollback = self.submit("rollback", "rollback-create")
        fingerprints[rollback] = self.runner("baseline", rollback)
        self.record_check(
            self.sql("SELECT count(*) FROM proofmerge.publication_outbox WHERE delivered_at IS NOT NULL") == "0",
            "synthetic outbox has no real GitHub publication",
        )
        self.record_check(
            self.sql("SELECT count(*) FROM proofmerge.publication_outbox WHERE event_kind='check_finalized'") == "5",
            "exactly five expected terminal intents across upgrade/rollback",
        )
        self.receipt["preserved_report_fingerprints"] = list(fingerprints.values())
        self.quiesce()
        self.receipt["rollback_seconds"] = round(time.monotonic() - began, 3)

    def close(self):
        try:
            try:
                if self.client is not None:
                    self.client.close()
            finally:
                if self.proxy is not None:
                    self.proxy.close()
        finally:
            self.compose("down", "--volumes", "--remove-orphans", timeout=120)
        for resource, cmd in (
            ("containers", ("ps", "-aq")),
            ("volumes", ("volume", "ls", "-q")),
            ("networks", ("network", "ls", "-q")),
        ):
            survivors = self.docker(*cmd, "--filter", f"label=com.docker.compose.project={self.project}")
            self.record_check(not survivors.strip(), f"cleanup has no labelled {resource}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--target", required=True)
    parser.add_argument("--execute-disposable-github-host", action="store_true", required=True)
    args = parser.parse_args()
    receipt = authorized_context(args.target)
    ok = False
    with tempfile.TemporaryDirectory(prefix="proofmerge-rollback-") as directory:
        drill = Drill(Path(directory), args.target, receipt)
        try:
            drill.execute()
            ok = True
        finally:
            drill.close()
    check(ok, "all disposable upgrade and rollback steps passed")
    # No credentials, fixture raw payloads or tenant IDs in the bounded public receipt.
    data = canonical(receipt)
    check(len(data) <= 16 * 1024, "bounded evidence receipt")
    full_digest = sha(data)
    for offset in range(0, len(data), 750):
        chunk = data[offset:offset + 750]
        record = {
            "offset": offset,
            "size": len(chunk),
            "total_size": len(data),
            "chunk_sha256": sha(chunk),
            "full_sha256": full_digest,
            "base64": base64.b64encode(chunk).decode("ascii"),
        }
        encoded = canonical(record).decode("ascii")
        check(len(encoded) <= 1400, "bounded receipt chunk")
        print("ROLLBACK_DRILL_RECEIPT_CHUNK", encoded, flush=True)
    print("ROLLBACK_DRILL_SHA256", full_digest, flush=True)


if __name__ == "__main__":
    main()
