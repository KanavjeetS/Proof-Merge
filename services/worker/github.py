"""A small GitHub App client over an injected HTTP client.

Endpoints and limits follow the REST documentation for API version 2026-03-10.
Errors carry a short code and never the request, token or response body.
"""

import json
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

import httpx
import jwt

API_VERSION = "2026-03-10"
DEFAULT_API_URL = "https://api.github.com"
OUTPUT_LIMIT = 65535
PERMISSIONS = {"checks": "write", "contents": "read", "metadata": "read", "pull_requests": "read"}
_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
_TIMEOUT_SECONDS = 10.0
_TOKEN_MARGIN_SECONDS = 300
_JWT_LIFETIME_SECONDS = 540
_CHECK_PAGES = 10
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_FULL_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


class GitHubError(Exception):
    """GitHub rejected the request. Subclasses say whether and when to retry."""

    code = "github_rejected"


class NotFound(GitHubError):
    code = "github_not_found"


class AuthError(GitHubError):
    code = "github_auth"


class Transient(GitHubError):
    code = "github_transient"


class RateLimited(GitHubError):
    code = "github_rate_limited"

    def __init__(self, retry_after: float) -> None:
        super().__init__("GitHub rate limit reached")
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class Target:
    """The installation and repository that one token is limited to."""

    installation_id: int
    repository_id: int
    full_name: str


@dataclass(frozen=True, slots=True)
class PullRequest:
    state: str
    base_sha: str
    base_ref: str
    base_repository_id: int
    head_sha: str
    head_repository_id: int | None
    author: str | None

    @property
    def fork(self) -> bool:
        """A deleted head repository is treated as a fork, the less trusted case."""
        return self.head_repository_id != self.base_repository_id


@dataclass(frozen=True, slots=True)
class CheckRun:
    id: int
    external_id: str


def api_url(value: str) -> str:
    """Accept HTTPS, or plain HTTP only on a loopback host, so tokens never cross a network in clear."""
    parts = urlsplit(value)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
        raise ValueError("PROOFMERGE_GITHUB_API_URL must use https unless it is a loopback address")
    if not parts.hostname or parts.username or parts.query or parts.fragment:
        raise ValueError("PROOFMERGE_GITHUB_API_URL must be a plain base URL")
    return value.rstrip("/")


class GitHubApp:
    def __init__(
        self,
        app_id: int,
        private_key: str,
        client: httpx.Client,
        base_url: str = DEFAULT_API_URL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app_id = app_id
        self._key = private_key
        self._client = client
        self._base = api_url(base_url)
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[tuple[int, int], tuple[str, float]] = {}
        self._blocked: dict[int, float] = {}

    def app_jwt(self) -> str:
        now = int(self._clock())
        claims = {"iat": now - 60, "exp": now + _JWT_LIFETIME_SECONDS, "iss": str(self.app_id)}
        return jwt.encode(claims, self._key, algorithm="RS256")

    def pull_request(self, target: Target, number: int) -> PullRequest:
        data = self._repo_call(target, "GET", f"/pulls/{int(number)}")
        try:
            base, head, user = data["base"], data["head"], data.get("user")
            head_repo = head.get("repo")
            pull = PullRequest(
                str(data["state"]),
                _sha(base["sha"]),
                str(base["ref"]),
                int(base["repo"]["id"]),
                _sha(head["sha"]),
                int(head_repo["id"]) if head_repo else None,
                str(user["login"]) if user else None,
            )
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Transient("GitHub returned an unexpected pull request") from None
        return pull

    def merge_base(self, target: Target, base_sha: str, head_sha: str) -> str:
        # Changed files are only listed on the first page, so the second keeps the response small.
        data = self._repo_call(
            target, "GET", f"/compare/{_sha(base_sha)}...{_sha(head_sha)}", params={"per_page": 1, "page": 2}
        )
        try:
            return _sha(data["merge_base_commit"]["sha"])
        except (KeyError, TypeError, ValueError):
            raise Transient("GitHub returned an unexpected comparison") from None

    def find_check_run(self, target: Target, head_sha: str, name: str, external_id: str) -> CheckRun | None:
        """Look up this app's check by the identifier we assigned, across all its runs for the commit."""
        for page in range(1, _CHECK_PAGES + 1):
            data = self._repo_call(
                target,
                "GET",
                f"/commits/{_sha(head_sha)}/check-runs",
                params={"check_name": name, "app_id": self.app_id, "filter": "all", "per_page": 100, "page": page},
            )
            try:
                runs = [CheckRun(int(run["id"]), str(run.get("external_id") or "")) for run in data["check_runs"]]
            except (KeyError, TypeError, ValueError, AttributeError):
                raise Transient("GitHub returned an unexpected check run list") from None
            for run in runs:
                if run.external_id == external_id:
                    return run
            if len(runs) < 100:
                return None
        raise Transient("Too many check runs to reconcile")

    def create_check_run(self, target: Target, fields: dict) -> int:
        data = self._repo_call(target, "POST", "/check-runs", body=fields)
        try:
            return int(data["id"])
        except (KeyError, TypeError, ValueError):
            raise Transient("GitHub returned an unexpected check run") from None

    def update_check_run(self, target: Target, check_run_id: int, fields: dict) -> None:
        self._repo_call(target, "PATCH", f"/check-runs/{int(check_run_id)}", body=fields)

    def _token(self, target: Target) -> str:
        key = (target.installation_id, target.repository_id)
        with self._lock:
            cached = self._tokens.get(key)
        if cached and cached[1] - _TOKEN_MARGIN_SECONDS > self._clock():
            return cached[0]
        data = self._send(
            target,
            "POST",
            f"/app/installations/{int(target.installation_id)}/access_tokens",
            self.app_jwt(),
            body={"repository_ids": [target.repository_id], "permissions": PERMISSIONS},
        )
        try:
            token = str(data["token"])
            expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
        except (KeyError, TypeError, ValueError, AttributeError):
            raise Transient("GitHub returned an unexpected installation token") from None
        with self._lock:
            self._tokens[key] = (token, expires)
        return token

    def _repo_call(
        self, target: Target, method: str, path: str, *, params: dict | None = None, body: dict | None = None
    ) -> dict:
        if not _FULL_NAME.fullmatch(target.full_name) or ".." in target.full_name:
            raise GitHubError("Invalid repository name")
        token = self._token(target)
        try:
            return self._send(target, method, f"/repos/{target.full_name}{path}", token, params=params, body=body)
        except AuthError:
            with self._lock:
                self._tokens.pop((target.installation_id, target.repository_id), None)
            raise

    def _send(
        self,
        target: Target,
        method: str,
        path: str,
        bearer: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
    ) -> dict:
        wait = self._blocked.get(target.installation_id, 0) - self._clock()
        if wait > 0:
            raise RateLimited(wait)
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {bearer}",
            "User-Agent": "proofmerge-worker",
            "X-GitHub-Api-Version": API_VERSION,
        }
        try:
            with self._client.stream(
                method, self._base + path, params=params, json=body, headers=headers,
                timeout=_TIMEOUT_SECONDS, follow_redirects=True,
            ) as response:
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > _MAX_RESPONSE_BYTES:
                        raise Transient("GitHub response exceeds the size limit")
        except httpx.HTTPError:
            raise Transient("GitHub could not be reached") from None
        if not response.is_success:
            error = self._error(response, bytes(content))
            if isinstance(error, RateLimited):
                self._blocked[target.installation_id] = self._clock() + error.retry_after
            raise error
        try:
            data = json.loads(bytes(content))
        except ValueError:
            raise Transient("GitHub returned invalid JSON") from None
        if not isinstance(data, dict):
            raise Transient("GitHub returned an unexpected document")
        return data

    def _error(self, response: httpx.Response, content: bytes) -> GitHubError:
        status = response.status_code
        retry_after = response.headers.get("retry-after", "")
        exhausted = response.headers.get("x-ratelimit-remaining") == "0"
        if status == 429 or (status == 403 and (retry_after or exhausted or b"rate limit" in content.lower())):
            if retry_after.isdigit():
                return RateLimited(float(retry_after))
            reset = response.headers.get("x-ratelimit-reset", "")
            if exhausted and reset.isdigit():
                return RateLimited(max(1.0, float(reset) - self._clock()))
            return RateLimited(60.0)
        if status in (401, 403):
            return AuthError(f"GitHub refused access with status {status}")
        if status == 404:
            return NotFound("GitHub resource not found")
        if status >= 500 or status == 408:
            return Transient(f"GitHub failed with status {status}")
        return GitHubError(f"GitHub rejected the request with status {status}")


def _sha(value: object) -> str:
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Expected a full commit ID")
    return value
