"""Check a revision's pinned dependencies against the fixed runner image."""

import re

from packages.core.fields import ContractError

from .source import SourceArchive, UnsupportedSource

LOCKFILES = ("requirements.lock", "requirements.txt")
_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]{0,99})(?:\[[A-Za-z0-9,._ -]{0,99}\])?==([A-Za-z0-9.!+_-]{1,64})")
_HASH = re.compile(r"\s+--hash=\S+|\s*\\\s*$")


def canonical_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_lock(text: str) -> dict[str, str]:
    """Read exact pins. Anything else cannot be compared with the image and is refused."""
    pins = {}
    for line in text.replace("\\\n", " ").splitlines():
        requirement = _HASH.sub("", line.split(" #")[0]).partition(";")[0].strip()
        if not requirement or requirement.startswith("#"):
            continue
        match = _PIN.fullmatch(requirement)
        if match is None:
            raise UnsupportedSource("The lockfile must pin every dependency with ==")
        pins[canonical_name(match.group(1))] = match.group(2)
    return pins


def check_dependencies(source: SourceArchive, installed: dict[str, str]) -> str:
    """Return the lockfile's name, or raise when the image cannot satisfy it."""
    name = next((candidate for candidate in LOCKFILES if candidate in source.files), None)
    if name is None:
        raise UnsupportedSource("The revision has no requirements.lock or requirements.txt")
    try:
        pins = parse_lock(source.files[name].decode("utf-8"))
    except UnicodeDecodeError:
        raise ContractError("The lockfile must be UTF-8") from None
    for package, version in sorted(pins.items()):
        if installed.get(package) != version:
            raise UnsupportedSource(f"{package}=={version} is not in the approved runner image")
    return name
