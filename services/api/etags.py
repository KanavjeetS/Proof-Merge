"""Strong entity tags so that polling an unchanged resource transfers nothing."""

import hashlib

from fastapi import Request, Response
from pydantic import BaseModel


def conditional(request: Request, model: BaseModel) -> Response:
    body = model.model_dump_json().encode("utf-8")
    tag = f'"{hashlib.sha256(body).hexdigest()}"'
    known = {value.strip().removeprefix("W/") for value in request.headers.get("if-none-match", "").split(",")}
    if tag in known or "*" in known:
        return Response(status_code=304, headers={"ETag": tag})
    return Response(body, media_type="application/json", headers={"ETag": tag})
