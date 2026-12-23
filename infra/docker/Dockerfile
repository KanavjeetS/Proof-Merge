# syntax=docker/dockerfile:1.7
# Control-plane image. One image runs ingress, API, gateway, worker and migrations under different credentials.
ARG PYTHON=python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254

FROM node:22-alpine@sha256:83d923b3c7447fd998cbada9d918d67f64efc7375a104f4ce681f0e8cd496400 AS web
WORKDIR /web
COPY apps/web/package.json apps/web/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY apps/web/ ./
RUN npm run build

FROM ${PYTHON} AS dependencies
COPY infra/docker/requirements.lock /requirements.lock
RUN python -m venv /venv \
    && /venv/bin/pip install --no-cache-dir --require-hashes --no-deps -r /requirements.lock

FROM ${PYTHON}
ENV PATH=/venv/bin:$PATH PYTHONPATH=/srv/app PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 \
    PROOFMERGE_WEB_DIR=/srv/web PROOFMERGE_EVIDENCE_DIR=/var/lib/proofmerge/evidence
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin proofmerge \
    && install -d -o 10001 -g 10001 -m 0700 /var/lib/proofmerge /var/lib/proofmerge/evidence
COPY --from=dependencies /venv /venv
COPY --from=web /web/dist /srv/web
COPY packages/core /srv/app/packages/core
COPY packages/adapters /srv/app/packages/adapters
COPY evals/lab /srv/app/evals/lab
COPY services /srv/app/services
COPY infra/migrations /srv/app/infra/migrations
WORKDIR /srv/app
USER 10001:10001
CMD ["uvicorn", "services.api.app:create_control_app", "--factory", "--host", "0.0.0.0", "--port", "8000", \
     "--no-server-header", "--no-access-log", "--timeout-graceful-shutdown", "20"]
