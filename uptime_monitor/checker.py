"""Single-target HTTP health check.

A check is a GET that must complete within a hard *total* timeout (connect +
read combined). We enforce that ceiling with ``asyncio.timeout`` rather than
httpx's per-phase timeouts, so "60s total" means exactly that — including any
redirects followed along the way.

``check_target`` never raises for an unhealthy/unreachable target: it always
returns a :class:`CheckResult`. This keeps a single bad target from ever
crashing a check cycle.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from .config import Target


@dataclass(frozen=True)
class CheckResult:
    target: Target
    ok: bool
    status: int | None       # HTTP status code, or None if no response arrived.
    error: str | None        # Human-readable failure reason, or None on success.
    elapsed: float           # Wall-clock seconds the check took.
    checked_at: datetime     # When the check started (timezone-aware UTC).


def _describe_error(exc: BaseException) -> str:
    name = type(exc).__name__
    message = str(exc).strip()
    return f"{name}: {message}" if message else name


async def check_target(
    client: httpx.AsyncClient, target: Target, timeout_seconds: int
) -> CheckResult:
    """Perform one GET against ``target`` and classify the outcome."""
    started = time.monotonic()
    checked_at = datetime.now(timezone.utc)

    try:
        # Hard total bound on the whole request (connect + read + redirects).
        async with asyncio.timeout(timeout_seconds):
            response = await client.get(target.url)
    except asyncio.CancelledError:
        # Shutdown — let it propagate so the task ends promptly.
        raise
    except TimeoutError:
        # Raised by ``asyncio.timeout`` when the budget is exhausted.
        return CheckResult(
            target, False, None,
            f"Timed out after {timeout_seconds}s (no response)",
            time.monotonic() - started, checked_at,
        )
    except httpx.HTTPError as exc:
        # Connection refused, DNS failure, TLS error, read error, etc.
        return CheckResult(
            target, False, None, _describe_error(exc),
            time.monotonic() - started, checked_at,
        )
    except Exception as exc:  # noqa: BLE001 - last-resort guard; a check must not crash a cycle.
        return CheckResult(
            target, False, None, f"Unexpected error: {_describe_error(exc)}",
            time.monotonic() - started, checked_at,
        )

    elapsed = time.monotonic() - started
    ok = response.status_code in target.accepted_status
    error = None if ok else f"Unexpected HTTP status {response.status_code}"
    return CheckResult(target, ok, response.status_code, error, elapsed, checked_at)
