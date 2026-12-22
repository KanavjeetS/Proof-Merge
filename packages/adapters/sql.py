"""Capture SQLite SELECT activity from the lab after fixture setup."""

import hashlib
import re
from collections import Counter

SOURCE = {"source": "sqlite.trace", "version": "1", "completeness": "authoritative"}
_LITERALS = re.compile(r"'(?:[^']|'')*'|(?<![\w.$])-?\d+(?:\.\d+)?(?![\w.])")
_TABLE = re.compile(r"\b(?:from|into|update|join)\s+(?:only\s+)?([a-z_][a-z0-9_.]{0,126})")
_READ = re.compile(r"(?:\(\s*)*(select|with|table|values)\b")


def normalize(statement: str) -> str:
    """Remove literals and formatting so equal statements share a fingerprint."""
    return " ".join(_LITERALS.sub("?", statement).replace('"', "").casefold().split())


def is_read(normalized: str) -> bool:
    return _READ.match(normalized) is not None


def fingerprint(normalized: str) -> str:
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def operation_label(normalized: str) -> str:
    """Return a bounded label such as `SELECT orders` that carries no literal values."""
    verb = re.match(r"[a-z]{2,16}", normalized.lstrip("( "))
    table = _TABLE.search(normalized)
    return f"{verb.group().upper() if verb else 'SQL'}{f' {table.group(1)}' if table else ''}"


class SqlReadCounter:
    """Group trusted sample SELECTs into stable fingerprints."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()
        self._labels: dict[str, str] = {}

    def record(self, statement: str) -> None:
        normalized = normalize(statement)
        if not is_read(normalized):
            return
        key = fingerprint(normalized)
        self.counts[key] += 1
        self._labels[key] = operation_label(normalized)

    def evidence(self) -> list[dict[str, str | int]]:
        return [
            {"fingerprint": key, "operation": self._labels[key], "calls": count}
            for key, count in sorted(self.counts.items())
        ]
