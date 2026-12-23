"""Start or stop the disposable PostgreSQL used by the test suite.

Usage: python tools/dev_db.py start|stop

Data lives in memory and durability is off, so never point real data at it.
"""

import subprocess
import sys
import time

NAME = "proofmerge-dev-db"
PORT = 55432
PASSWORD = "proofmerge-dev"  # noqa: S105 - loopback-only, in-memory test server
ADMIN_URL = f"postgresql+psycopg2://postgres:{PASSWORD}@127.0.0.1:{PORT}/postgres"
START_TIMEOUT = 30


def docker(*arguments: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *arguments], check=check, capture_output=True, text=True, timeout=60)


def stop() -> None:
    docker("rm", "-f", NAME, check=False)


def start() -> int:
    stop()
    docker(
        "run", "-d", "--name", NAME, "--memory", "512m",
        "-e", f"POSTGRES_PASSWORD={PASSWORD}", "-p", f"127.0.0.1:{PORT}:5432",
        "--tmpfs", "/var/lib/postgresql/data",
        "postgres:16-alpine",
        "-c", "fsync=off", "-c", "full_page_writes=off", "-c", "synchronous_commit=off",
        "-c", "max_connections=200",
    )
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        # Probe TCP. The image's init phase accepts only Unix sockets before its restart.
        if docker("exec", NAME, "pg_isready", "-q", "-h", "127.0.0.1", "-U", "postgres", check=False).returncode == 0:
            print(ADMIN_URL)
            return 0
        time.sleep(0.3)
    print(docker("logs", "--tail", "20", NAME, check=False).stderr, file=sys.stderr)
    stop()
    return 1


if __name__ == "__main__":
    if sys.argv[1:] == ["start"]:
        sys.exit(start())
    if sys.argv[1:] == ["stop"]:
        stop()
        sys.exit(0)
    sys.exit(__doc__)
