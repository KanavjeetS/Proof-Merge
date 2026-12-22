"""Every error leaves the process as problem+json that never repeats what the caller sent."""

from collections.abc import Mapping
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException

MEDIA_TYPE = "application/problem+json"


class FieldError(BaseModel):
    location: str
    type: str


class ProblemBody(BaseModel):
    type: str
    title: str
    status: int
    detail: str
    code: str
    trace_id: str
    current_version: int | None = None
    errors: list[FieldError] | None = None


class Problem(Exception):
    """A refusal with a stable code and a message that is safe to show."""

    def __init__(
        self, status: int, code: str, detail: str, *, headers: Mapping[str, str] | None = None, **extra: object
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.headers = dict(headers or {})
        self.extra = extra


def problem_response(problem: Problem, trace_id: str) -> JSONResponse:
    return JSONResponse(
        {
            "type": "about:blank",
            "title": HTTPStatus(problem.status).phrase,
            "status": problem.status,
            "detail": problem.detail,
            "code": problem.code,
            "trace_id": trace_id,
            **problem.extra,
        },
        status_code=problem.status,
        media_type=MEDIA_TYPE,
        headers={**problem.headers, "X-Request-ID": trace_id},
    )


def _validation_errors(error: RequestValidationError) -> list[dict[str, str]]:
    """Name the failing fields. An unknown field name is caller input, so it is left out."""
    errors = []
    for entry in error.errors()[:20]:
        location = entry["loc"][:-1] if entry["type"] == "extra_forbidden" else entry["loc"]
        if entry["type"] == "json_invalid":
            location = location[:1]
        errors.append({"location": ".".join(str(part) for part in location), "type": str(entry["type"])})
    return errors


def install_handlers(app: FastAPI) -> None:
    @app.exception_handler(Problem)
    async def refused(request: Request, error: Problem) -> JSONResponse:
        return problem_response(error, request.state.trace_id)

    @app.exception_handler(HTTPException)
    async def framework_refusal(request: Request, error: HTTPException) -> JSONResponse:
        phrase = HTTPStatus(error.status_code).phrase
        code = phrase.lower().replace(" ", "_").replace("-", "_")
        problem = Problem(error.status_code, code, f"{phrase}.", headers=error.headers)
        return problem_response(problem, request.state.trace_id)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, error: RequestValidationError) -> JSONResponse:
        problem = Problem(
            422, "invalid_request", "The request does not match the expected schema.", errors=_validation_errors(error)
        )
        return problem_response(problem, request.state.trace_id)
