"""Strict field readers. Each contract lists its fields, and anything else is rejected."""

import re
from collections.abc import Iterable

KEY = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")


class ContractError(ValueError):
    """A document does not satisfy its versioned contract."""


def record(value: object, where: str, required: Iterable[str], optional: Iterable[str] = ()) -> dict:
    if not isinstance(value, dict):
        raise ContractError(f"{where} must be an object")
    required, optional = set(required), set(optional)
    missing = sorted(required - value.keys())
    unknown = sorted(str(name)[:64] for name in value.keys() - required - optional)
    if missing:
        raise ContractError(f"{where} is missing {', '.join(missing)}")
    if unknown:
        raise ContractError(f"{where} has unknown fields {', '.join(unknown)}")
    return value


def items(value: object, where: str, maximum: int, minimum: int = 0) -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ContractError(f"{where} must be a list of {minimum} to {maximum} items")
    return value


def integer(value: object, where: str, maximum: int, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ContractError(f"{where} must be an integer from {minimum} to {maximum}")
    return value


def string(value: object, where: str, maximum: int = 256) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum or not value.isprintable():
        raise ContractError(f"{where} must be printable text of 1 to {maximum} characters")
    return value


def key(value: object, where: str) -> str:
    if not isinstance(value, str) or not KEY.fullmatch(value):
        raise ContractError(f"{where} must be a lowercase key")
    return value


def choice(value: object, where: str, allowed: Iterable[str]) -> str:
    allowed = tuple(allowed)
    if not isinstance(value, str) or value not in allowed:
        raise ContractError(f"{where} must be one of {', '.join(allowed)}")
    return value


def boolean(value: object, where: str) -> bool:
    if type(value) is not bool:
        raise ContractError(f"{where} must be true or false")
    return value


def unique(values: Iterable[str], where: str) -> None:
    values = list(values)
    if len(set(values)) != len(values):
        raise ContractError(f"{where} must be unique")
