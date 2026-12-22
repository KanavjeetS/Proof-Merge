"""Serve the built single-page application from the API origin."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.exceptions import HTTPException
from starlette.types import Receive, Scope, Send


def mount_web(app: FastAPI, directory: Path) -> None:
    """Answer unmatched reads with a built file, or with index.html for client-side routes.

    Installed as the router's fallback so that API routes keep their own 404 and 405 answers.
    """
    root = directory.resolve()
    index = root / "index.html"
    if not index.is_file():
        raise ValueError("The web directory needs an index.html")

    async def serve(scope: Scope, receive: Receive, send: Send) -> None:
        path = scope["path"]
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD") or f"{path}/".startswith("/v1/"):
            raise HTTPException(404)
        await FileResponse(_file(root, path[1:]) or index)(scope, receive, send)

    app.router.default = serve


def _file(root: Path, relative: str) -> Path | None:
    # Backslashes, drive letters and doubled slashes could name files elsewhere on Windows.
    if "\\" in relative or ":" in relative or "\x00" in relative or relative.startswith("/"):
        return None
    try:
        path = (root / relative).resolve()
        return path if path.is_relative_to(root) and path.is_file() else None
    except OSError:
        return None
