"""FastAPI transport for verified GitHub App deliveries."""

from collections.abc import Callable
from http import HTTPStatus
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .webhooks import MAX_WEBHOOK_BYTES, Delivery, WebhookError, decode_delivery

DeliveryDisposition = Literal["recorded", "duplicate", "ignored"]
DeliveryRecorder = Callable[[Delivery], DeliveryDisposition]
_CONSUMED_HEADERS = ("x-hub-signature-256", "x-github-delivery", "x-github-event")


def _problem(error: WebhookError, trace_id: str) -> JSONResponse:
    return JSONResponse(
        {
            "type": "about:blank",
            "title": HTTPStatus(error.status_code).phrase,
            "status": error.status_code,
            "detail": str(error),
            "code": error.code,
            "trace_id": trace_id,
        },
        status_code=error.status_code,
        media_type="application/problem+json",
        headers={"X-Request-ID": trace_id},
    )


def _header(request: Request, name: str) -> str | None:
    values = request.headers.getlist(name)
    if len(values) > 1:
        raise WebhookError(
            "duplicate_webhook_header", "A GitHub webhook header was repeated."
        )
    return values[0] if values else None


async def _read_body(request: Request) -> bytes:
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_WEBHOOK_BYTES:
                raise WebhookError(
                    "webhook_body_too_large", "GitHub webhook body is too large.", 413
                )
            body.extend(chunk)
    except ClientDisconnect:
        raise WebhookError(
            "incomplete_webhook_body", "GitHub webhook body is incomplete."
        ) from None
    return bytes(body)


def create_ingress(*, secret: bytes, record_delivery: DeliveryRecorder) -> FastAPI:
    """Create ingress with a synchronous recorder that owns the transaction.

    The recorder returns only after accepting durable work, confirming an
    existing delivery, or determining that the authenticated event has no work.
    """
    app = FastAPI(title="ProofMerge GitHub ingress")

    @app.post("/v1/github/events", status_code=202)
    async def github_events(request: Request) -> JSONResponse:
        trace_id = str(uuid4())
        try:
            content_type = _header(request, "content-type")
            if (
                content_type is None
                or content_type.partition(";")[0].strip().lower() != "application/json"
            ):
                raise WebhookError(
                    "unsupported_webhook_media_type",
                    "GitHub webhook body must be JSON.",
                    415,
                )
            signature, delivery_id, event_name = (
                _header(request, name) for name in _CONSUMED_HEADERS
            )
            body = await _read_body(request)
            delivery = decode_delivery(
                body,
                secret=secret,
                signature=signature,
                delivery=delivery_id,
                event=event_name,
            )
        except WebhookError as error:
            return _problem(error, trace_id)

        try:
            disposition = await run_in_threadpool(record_delivery, delivery)
            if disposition not in ("recorded", "duplicate", "ignored"):
                raise ValueError("Unknown delivery disposition.")
        except Exception:
            return _problem(
                WebhookError(
                    "webhook_storage_unavailable",
                    "GitHub delivery could not be recorded.",
                    503,
                ),
                trace_id,
            )
        return JSONResponse(
            {"status": disposition},
            status_code=202,
            headers={"X-Request-ID": trace_id},
        )

    return app
