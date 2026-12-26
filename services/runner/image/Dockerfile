# Runner image for both guest roles. Dependencies are fixed here and never installed during a run.
ARG BASE
FROM ${BASE}
ARG SOURCE_DATE_EPOCH
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONNOUSERSITE=1 PIP_NO_CACHE_DIR=1
# The base image ships its standard library without bytecode, and guests cannot write any. Without this step every start
# would compile hundreds of modules again.
ENV COMPILE="python -m compileall -q -f --invalidation-mode unchecked-hash"
COPY services/runner/image/requirements.lock /opt/proofmerge/requirements.lock
RUN pip install --require-hashes --no-deps -r /opt/proofmerge/requirements.lock \
    && $COMPILE /usr/local/lib/python3.11 \
    && useradd --uid 10001 --no-create-home --no-log-init --shell /usr/sbin/nologin guest \
    && chage -d 0 guest
COPY packages/adapters /opt/proofmerge/packages/adapters
COPY packages/core /opt/proofmerge/packages/core
COPY services/runner/image/boot.py services/runner/image/verifier.py /opt/proofmerge/
RUN $COMPILE /opt/proofmerge
WORKDIR /opt/proofmerge
USER 10001:10001
