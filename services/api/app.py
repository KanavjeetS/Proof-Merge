"""Application factory for the GitHub ingress process."""

import os

from sqlalchemy import create_engine

from .ingress import create_ingress
from .receipts import ReceiptRecorder


def create_app():
    database_url = os.environ.get("PROOFMERGE_WEBHOOK_DATABASE_URL")
    secret = os.environ.get("PROOFMERGE_GITHUB_WEBHOOK_SECRET")
    if not database_url or not secret:
        raise RuntimeError("GitHub ingress needs its database URL and webhook secret")
    engine = create_engine(database_url, pool_pre_ping=True, hide_parameters=True)
    return create_ingress(secret=secret.encode("utf-8"), record_delivery=ReceiptRecorder(engine))
