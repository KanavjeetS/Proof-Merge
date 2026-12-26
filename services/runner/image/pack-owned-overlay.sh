#!/bin/sh
# Trusted build tree only; no guest workload is executed. Requires GNU tar and Python 3.11.
set -eu
export LC_ALL=C TZ=UTC PYTHONHASHSEED=0 SOURCE_DATE_EPOCH=0
python -m compileall -q -f --invalidation-mode checked-hash -s "$1" -p / "$1"
tar --sort=name --format=gnu --mtime=@0 --owner=0 --group=0 --numeric-owner \
    --mode='u+rwX,go+rX,go-w' --hard-dereference -C "$1" -cf "$2" .
