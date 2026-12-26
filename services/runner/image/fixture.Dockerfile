# Only the trusted owned fixture inputs enter the overlay. The pinned base itself is not rebuilt.
ARG BASE
FROM ${BASE} AS build
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONHASHSEED=0 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 TZ=UTC LC_ALL=C
COPY services/runner/image/requirements.lock /runtime/opt/proofmerge/requirements.lock
RUN umask 022 && python -m pip install --only-binary=:all: --no-compile --require-hashes --no-deps \
    --target /runtime/usr/local/lib/python3.11/site-packages -r /runtime/opt/proofmerge/requirements.lock
COPY packages/adapters /runtime/opt/proofmerge/packages/adapters
COPY packages/core /runtime/opt/proofmerge/packages/core
COPY services/runner/image/boot.py services/runner/image/verifier.py /runtime/opt/proofmerge/
COPY services/runner/image/pack-owned-overlay.sh /pack-owned-overlay.sh
RUN sh /pack-owned-overlay.sh /runtime /overlay.tar
FROM scratch
COPY --from=build /overlay.tar /overlay.tar
