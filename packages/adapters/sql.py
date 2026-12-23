"""Normalize SQL statements and decide which of them read."""

import hashlib
import re
from collections import Counter

SOURCE = {"source": "sqlite.trace", "version": "1", "completeness": "authoritative"}
_LITERALS = re.compile(r"'(?:[^']|'')*'|(?<![\w.$])-?\d+(?:\.\d+)?(?![\w.])")
_PLACEHOLDER = re.compile(r"\$\d+|%\(\w+\)s|%s")
_PLACEHOLDER_LIST = re.compile(r"\(\?(?: ?, ?\?)+\)")
_COMMENT = re.compile(r"/\*.*?\*/|--[^\n]*", re.DOTALL)
_TABLE = re.compile(r"\b(?:from|into|update|join)\s+(?:only\s+)?([a-z_][a-z0-9_.]{0,126})")
_READ = re.compile(r"(?:\(\s*)*(select|with|table|values)\b")
_CURSOR = re.compile(r"declare \S+ (?:[a-z]+ )*?cursor (?:with(?:out)? hold )?for ")
_COPY_QUERY = re.compile(r"copy \(")
_COPY_TABLE = re.compile(r"copy \S+(?: \([^)]*\))? to\b")
_DEFINITION = re.compile(r"(?:create|alter|drop|truncate|comment|grant|revoke)\b(?!.*\b(?:as|select|execute)\b)")
# Statements that never return rows from a table by themselves. Queries inside DO and CALL are recorded separately.
_NOT_READ = re.compile(
    r"(?:begin|start transaction|commit|end|rollback|abort|savepoint|release|set|reset|show|discard|deallocate|"
    r"fetch|move|close|listen|unlisten|notify|lock|insert|update|delete|merge|do|call|pragma|"
    r"copy \S+(?: \([^)]*\))? from)\b"
)
_FOREIGN_KEY_CHECK = re.compile(r"select \? from only \S+ x where .* for key share of x")


class UnknownStatement(ValueError):
    """A statement that may read in a way this version cannot count."""


def normalize(statement: str) -> str:
    """Remove literals, comments and formatting so equal statements share a fingerprint.

    Value lists collapse to one placeholder, because their length follows the
    input size rather than the shape of the query.
    """
    text = _COMMENT.sub(" ", _LITERALS.sub("?", statement))
    text = " ".join(_PLACEHOLDER.sub("?", text).replace('"', "").casefold().split())
    return _PLACEHOLDER_LIST.sub("(?)", text)


def is_read(normalized: str) -> bool:
    return _READ.match(normalized) is not None


def read_query(normalized: str, *, nested: bool = False) -> str | None:
    """Return the query that a statement reads with, or None when the statement does not read.

    Cursor names differ on every call, so a declared cursor is identified by its query. A nested foreign key check
    belongs to the write that caused it.
    """
    query = _CURSOR.sub("", normalized, count=1)
    if is_read(query):
        return None if nested and _FOREIGN_KEY_CHECK.fullmatch(query) else query
    if _COPY_QUERY.match(query):
        # PostgreSQL records the copied query a second time as nested, and only that entry is a read.
        return query if nested else None
    if _COPY_TABLE.match(query):
        return query
    if not query or _NOT_READ.match(query) or _DEFINITION.match(query):
        return None
    raise UnknownStatement(operation_label(query))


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
