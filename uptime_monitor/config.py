"""Configuration loading and validation.

The YAML config holds non-secret settings only: the list of targets and the
timing tunables. Secrets (Telegram token / chat id) come from environment
variables and are handled in ``__main__`` — never from this file.

``load_config`` raises :class:`ConfigError` with a clear, actionable message on
any missing or malformed value, so the process can exit cleanly at startup.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import yaml

# Default set of HTTP status codes considered "healthy" when a target does not
# specify its own ``accepted_status`` list: any 2xx.
DEFAULT_ACCEPTED_STATUS = frozenset(range(200, 300))


class ConfigError(Exception):
    """Raised when the configuration file is missing or malformed."""


@dataclass(frozen=True)
class Target:
    """A single thing to monitor."""

    name: str
    url: str
    type: str  # "http" or "crl" — treated identically today (see README).
    accepted_status: frozenset[int]


@dataclass(frozen=True)
class Config:
    """Parsed, validated configuration."""

    targets: tuple[Target, ...]
    check_interval_seconds: int
    request_timeout_seconds: int
    confirm_delay_seconds: int
    repeat_alert_minutes: int


def _require_positive_int(raw: dict, key: str, default: int) -> int:
    value = raw.get(key, default)
    # ``bool`` is a subclass of ``int`` in Python; reject True/False explicitly.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"'{key}' must be a positive integer (got {value!r})")
    return value


def _parse_repeat_alert_minutes(raw: dict) -> int:
    value = raw.get("repeat_alert_minutes", 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(
            f"'repeat_alert_minutes' must be an integer >= 0 (got {value!r})"
        )
    return value


def _parse_accepted_status(value: object, index: int) -> frozenset[int]:
    if value is None:
        return DEFAULT_ACCEPTED_STATUS
    if not isinstance(value, list) or not value:
        raise ConfigError(
            f"targets[{index}].accepted_status must be a non-empty list of integers"
        )
    codes: set[int] = set()
    for code in value:
        if isinstance(code, bool) or not isinstance(code, int) or not (100 <= code <= 599):
            raise ConfigError(
                f"targets[{index}].accepted_status entries must be integers in "
                f"100-599 (got {code!r})"
            )
        codes.add(code)
    return frozenset(codes)


def _parse_target(item: object, index: int) -> Target:
    if not isinstance(item, dict):
        raise ConfigError(f"targets[{index}] must be a mapping")

    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"targets[{index}].name is required and must be a non-empty string")

    url = item.get("url")
    if not isinstance(url, str) or not url.strip():
        raise ConfigError(f"targets[{index}].url is required and must be a non-empty string")
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        raise ConfigError(
            f"targets[{index}].url must start with http:// or https:// (got {url!r})"
        )

    ttype = item.get("type", "http")
    if ttype not in ("http", "crl"):
        raise ConfigError(f"targets[{index}].type must be 'http' or 'crl' (got {ttype!r})")

    accepted_status = _parse_accepted_status(item.get("accepted_status"), index)
    return Target(name=name.strip(), url=url, type=ttype, accepted_status=accepted_status)


def load_config(path: str) -> Config:
    """Load and validate the YAML config at ``path``.

    Raises :class:`ConfigError` on any problem so the caller can log and exit.
    """
    if not os.path.isfile(path):
        raise ConfigError(f"Config file not found: {path}")

    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Could not parse YAML in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Top-level config must be a mapping/object")

    targets_raw = raw.get("targets")
    if not isinstance(targets_raw, list) or not targets_raw:
        raise ConfigError("'targets' must be a non-empty list")

    targets: list[Target] = []
    seen_names: set[str] = set()
    for index, item in enumerate(targets_raw):
        target = _parse_target(item, index)
        if target.name in seen_names:
            raise ConfigError(f"Duplicate target name: {target.name!r}")
        seen_names.add(target.name)
        targets.append(target)

    return Config(
        targets=tuple(targets),
        check_interval_seconds=_require_positive_int(raw, "check_interval_seconds", 300),
        request_timeout_seconds=_require_positive_int(raw, "request_timeout_seconds", 60),
        confirm_delay_seconds=_require_positive_int(raw, "confirm_delay_seconds", 60),
        repeat_alert_minutes=_parse_repeat_alert_minutes(raw),
    )
