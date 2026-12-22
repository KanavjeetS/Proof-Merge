"""Capture SQLite SELECT activity from the lab after fixture setup."""

import hashlib
import re
from collections import Counter

_LITERALS = re.compile(r"'(?:[^']|'')*'|(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])")


class SqlReadCounter:
    """Group trusted sample SELECTs into stable fingerprints."""

    def __init__(self) -> None:
        self.counts: Counter[str] = Counter()

    def record(self, statement: str) -> None:
        words = statement.split(maxsplit=1)
        if not words or words[0].casefold() != "select":
            return
        normalized = " ".join(_LITERALS.sub("?", statement).casefold().split())
        fingerprint = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        self.counts[fingerprint] += 1
