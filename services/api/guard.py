"""Outer ASGI layer: request IDs, bounded bodies, response headers and unexpected failures."""

import logging
from collections.abc import Callable, Mapping
from uuid import uuid4

from sqlalchemy.exc import OperationalError
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .problems import Problem, problem_response

_LOG = logging.getLogger("proofmerge.api")


class Guard:
    """Read at most the allowed body before the application sees it.

    The limit applies to the bytes actually received, so a false or missing
    Content-Length changes nothing.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        body_limit: Callable[[str], int],
        headers: Callable[[str], Mapping[str, str]] = lambda path: {},
    ) -> None:
        self._app = app
        self._body_limit = body_limit
        self._headers = headers

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        trace_id = str(uuid4())
        scope.setdefault("state", {})["trace_id"] = trace_id
        started = False

        async def respond(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                added = {"x-request-id": trace_id, **self._headers(scope["path"])}
                kept = [(name, value) for name, value in message.get("headers", []) if name.decode() not in added]
                message["headers"] = kept + [(name.encode(), value.encode()) for name, value in added.items()]
            await send(message)

        async def refuse(problem: Problem) -> None:
            await problem_response(problem, trace_id)(scope, receive, respond)

        limit = self._body_limit(scope["path"])
        body = bytearray()
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body.extend(message.get("body", b""))
            if len(body) > limit:
                await refuse(Problem(413, "body_too_large", "The request body is too large."))
                return
            more = message.get("more_body", False)
        delivered = False

        async def replay() -> Message:
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        try:
            await self._app(scope, replay, respond)
        except OperationalError:
            _LOG.exception("Database unavailable, trace_id=%s", trace_id)
            if started:
                raise
            await refuse(Problem(503, "database_unavailable", "The database is unavailable. Try again shortly."))
        except Exception:
            _LOG.exception("Unhandled error, trace_id=%s", trace_id)
            if started:
                raise
            await refuse(Problem(500, "internal_error", "The request could not be completed."))
