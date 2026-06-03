"""Small pure helpers with no external dependencies (easy to unit-test)."""

from __future__ import annotations

from datetime import timedelta


def format_duration(delta: timedelta) -> str:
    """Render a duration as a compact human string, e.g. ``1h 23m 45s``.

    Sub-minute durations collapse to just seconds (``"45s"``). Negative inputs
    are clamped to zero.
    """
    total_seconds = max(0, int(delta.total_seconds()))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


def describe_statuses(statuses: frozenset[int]) -> str:
    """Compact a set of status codes for logging, e.g. ``{200..299}`` -> ``200-299``."""
    if not statuses:
        return "(none)"
    codes = sorted(statuses)
    parts: list[str] = []
    start = prev = codes[0]
    for code in codes[1:]:
        if code == prev + 1:
            prev = code
            continue
        parts.append(f"{start}-{prev}" if start != prev else str(start))
        start = prev = code
    parts.append(f"{start}-{prev}" if start != prev else str(start))
    return ",".join(parts)
