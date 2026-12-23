"""Write the browser API description that the TypeScript client is generated from."""

import json
import tempfile
from pathlib import Path
from uuid import UUID

from services.common.database import connect
from services.common.evidence_store import FilesystemStore

from .app import build_control_app

OUTPUT = Path(__file__).resolve().parents[2] / "apps" / "web" / "openapi.json"


def render() -> str:
    """Build the app with placeholders; describing routes opens no connection."""
    with tempfile.TemporaryDirectory() as directory:
        engine = connect("postgresql+psycopg2://unused@127.0.0.1:1/unused")
        app = build_control_app(
            engine=engine, org_id=UUID(int=0), public_url="https://proofmerge.invalid",
            store=FilesystemStore(Path(directory)),
        )
        schema = app.openapi()
        engine.dispose()
    return json.dumps(schema, indent=2, sort_keys=True) + "\n"


def main() -> None:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_bytes(render().encode("utf-8"))
    print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
    main()
