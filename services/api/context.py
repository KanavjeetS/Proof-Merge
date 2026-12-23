"""Dependencies of one application instance, passed in explicitly so tests can replace them."""

from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import Request
from sqlalchemy import Engine

from services.common.evidence_store import EvidenceStore

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class OAuthClient:
    client_id: str
    client_secret: str
    http: httpx.Client


@dataclass(frozen=True)
class PublicOrigin:
    """The one origin browsers use, which decides the cookie flags and the CSRF check."""

    origin: str
    secure: bool

    @classmethod
    def parse(cls, url: str) -> "PublicOrigin":
        parts = urlsplit(url)
        secure = parts.scheme == "https"
        if not parts.hostname or parts.username or parts.path not in ("", "/") or parts.query or parts.fragment:
            raise ValueError("The public URL must be an origin such as https://proofmerge.example")
        if not secure and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
            raise ValueError("The public URL must use HTTPS unless it is on a loopback host")
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        port = "" if parts.port in (None, 443 if secure else 80) else f":{parts.port}"
        return cls(f"{parts.scheme}://{host}{port}", secure)

    def cookie_name(self, name: str) -> str:
        return f"__Host-{name}" if self.secure else name


@dataclass(frozen=True)
class Context:
    engine: Engine
    org_id: UUID
    public: PublicOrigin
    store: EvidenceStore
    oauth: OAuthClient | None


def context_of(request: Request) -> Context:
    return request.app.state.context
