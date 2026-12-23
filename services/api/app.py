"""Application factories for the ingress, browser API and runner gateway processes."""

import os
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from sqlalchemy import Engine, create_engine, text

from services.common.database import connect
from services.common.evidence_store import MAX_OBJECT_BYTES, EvidenceStore, FilesystemStore

from . import audit, auth, cost, gateway, oauth, policies, reports, repositories, runs
from .context import Context, OAuthClient, PublicOrigin, context_of
from .guard import Guard
from .ingress import create_ingress
from .problems import MEDIA_TYPE, Problem, ProblemBody, install_handlers
from .receipts import ReceiptRecorder
from .schemas import Health
from .static import mount_web

CONTROL_BODY_BYTES = 64 * 1024
# A completion wraps one evidence object in a small envelope.
COMPLETION_BODY_BYTES = MAX_OBJECT_BYTES + 100 * 1024
_ROUTERS = (auth, oauth, repositories, runs, reports, policies, cost, audit)
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def create_app():
    database_url = os.environ.get("PROOFMERGE_WEBHOOK_DATABASE_URL")
    secret = os.environ.get("PROOFMERGE_GITHUB_WEBHOOK_SECRET")
    if not database_url or not secret:
        raise RuntimeError("GitHub ingress needs its database URL and webhook secret")
    engine = create_engine(database_url, pool_pre_ping=True, hide_parameters=True)
    return create_ingress(secret=secret.encode("utf-8"), record_delivery=ReceiptRecorder(engine))


def _required(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Set {name}")
    return value


def create_control_app() -> FastAPI:
    client_id = os.environ.get("PROOFMERGE_GITHUB_CLIENT_ID")
    client_secret = os.environ.get("PROOFMERGE_GITHUB_CLIENT_SECRET")
    sign_in = None
    if client_id and client_secret:
        sign_in = OAuthClient(client_id, client_secret, httpx.Client(timeout=10, follow_redirects=False))
    web_dir = os.environ.get("PROOFMERGE_WEB_DIR")
    return build_control_app(
        engine=connect(_required("PROOFMERGE_API_DATABASE_URL")),
        org_id=UUID(_required("PROOFMERGE_ORG_ID")),
        public_url=_required("PROOFMERGE_PUBLIC_URL"),
        store=FilesystemStore(Path(_required("PROOFMERGE_EVIDENCE_DIR"))),
        oauth_client=sign_in,
        web_dir=Path(web_dir) if web_dir else None,
    )


def create_gateway_app() -> FastAPI:
    return build_gateway_app(
        engine=connect(_required("PROOFMERGE_GATEWAY_DATABASE_URL")),
        org_id=UUID(_required("PROOFMERGE_ORG_ID")),
        store=FilesystemStore(Path(_required("PROOFMERGE_EVIDENCE_DIR"))),
    )


class _ControlApp(FastAPI):
    def openapi(self) -> dict:
        return _openapi(self)


def _base_app(title: str, app_type: type[FastAPI] = FastAPI) -> FastAPI:
    app = app_type(title=title, version="1", docs_url=None, redoc_url=None, openapi_url=None)
    install_handlers(app)

    @app.get("/healthz", operation_id="getHealth", response_model=Health)
    def healthz() -> Health:
        return Health(status="ok")

    return app


def _ready(engine: Engine) -> Health:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception:
        raise Problem(503, "database_unavailable", "The database is unavailable.") from None
    return Health(status="ok")


def _control_headers(path: str) -> dict[str, str]:
    headers = {
        "content-security-policy": _CSP,
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "referrer-policy": "no-referrer",
    }
    if path.startswith("/v1"):
        headers["cache-control"] = "no-store"
    return headers


def build_control_app(
    *,
    engine: Engine,
    org_id: UUID,
    public_url: str,
    store: EvidenceStore,
    oauth_client: OAuthClient | None = None,
    web_dir: Path | None = None,
) -> FastAPI:
    app = _base_app("ProofMerge control API", _ControlApp)
    app.state.context = Context(engine, org_id, PublicOrigin.parse(public_url), store, oauth_client)

    @app.get("/readyz", operation_id="getReadiness", response_model=Health)
    def readyz(request: Request) -> Health:
        return _ready(context_of(request).engine)

    for module in _ROUTERS:
        app.include_router(module.router)
    app.add_middleware(Guard, body_limit=lambda path: CONTROL_BODY_BYTES, headers=_control_headers)
    if web_dir is not None:
        mount_web(app, web_dir)
    return app


def build_gateway_app(*, engine: Engine, org_id: UUID, store: EvidenceStore) -> FastAPI:
    app = _base_app("ProofMerge runner gateway")
    app.state.context = gateway.GatewayContext(engine, org_id, store)

    @app.get("/readyz", operation_id="getReadiness", response_model=Health)
    def readyz() -> Health:
        return _ready(engine)

    app.include_router(gateway.router)
    app.add_middleware(
        Guard,
        body_limit=lambda path: COMPLETION_BODY_BYTES if path.endswith("/complete") else CONTROL_BODY_BYTES,
        headers=lambda path: {"cache-control": "no-store", "x-content-type-options": "nosniff"},
    )
    return app


def _openapi(app: FastAPI) -> dict:
    """Describe every error as the problem document the handlers really send."""
    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    problem = ProblemBody.model_json_schema(ref_template="#/components/schemas/{model}")
    components.update(problem.pop("$defs", {}))
    components["ProblemBody"] = problem
    for operations in schema["paths"].values():
        for operation in operations.values():
            responses = operation["responses"]
            responses.pop("422", None)
            responses["default"] = {
                "description": "Problem",
                "content": {MEDIA_TYPE: {"schema": {"$ref": "#/components/schemas/ProblemBody"}}},
            }
    components.pop("HTTPValidationError", None)
    components.pop("ValidationError", None)
    return schema
