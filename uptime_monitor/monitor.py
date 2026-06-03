"""The monitor core: fixed-cadence scheduler, concurrent checks, independent
failure-confirmation tasks, and the per-target alert state machine.

Scheduling model
----------------
A master cycle checks every target concurrently. Cycles run on a fixed grid
anchored at startup (start + N * interval) using a monotonic clock, so timing
jitter never accumulates into drift. Because each cycle is fully awaited before
the next is scheduled, cycles can never overlap; if a cycle ever overran a grid
slot we simply skip ahead to the next future slot.

When a target fails in a cycle we do NOT block the master loop. Instead we spawn
an independent confirmation task: wait ``confirm_delay_seconds``, re-check that
one target once, and only then run the alert logic. A per-target guard prevents
two confirmation tasks for the same target at once.

Alert state machine (per target), preventing alert spam:
  * Confirmed DOWN while UP    -> set DOWN, send "🔴 DOWN".
  * Confirmed DOWN while DOWN  -> suppress, unless ``repeat_alert_minutes`` has
                                  elapsed since the last alert (then remind once).
  * Any success while DOWN     -> set UP, send "🟢 RECOVERED" with downtime.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from .checker import CheckResult, check_target
from .config import Config, Target
from .notifier import TelegramNotifier
from .util import describe_statuses, format_duration

log = logging.getLogger(__name__)


@dataclass
class TargetState:
    status: str = "UP"                      # "UP" or "DOWN"
    down_since: datetime | None = None      # When confirmed down (UTC).
    last_alert_at: datetime | None = None   # When we last alerted (UTC).
    last_error: str | None = None


class Monitor:
    def __init__(
        self,
        config: Config,
        notifier: TelegramNotifier,
        client,  # httpx.AsyncClient, used by check_target
        shutdown: asyncio.Event,
    ) -> None:
        self._config = config
        self._notifier = notifier
        self._client = client
        self._shutdown = shutdown
        self._states: dict[str, TargetState] = {t.name: TargetState() for t in config.targets}
        self._pending: set[str] = set()              # targets with an in-flight confirmation
        self._tasks: set[asyncio.Task] = set()       # background confirmation tasks

    # ------------------------------------------------------------------ run loop
    async def run(self) -> None:
        self._log_startup_summary()
        loop = asyncio.get_running_loop()
        interval = self._config.check_interval_seconds
        # ``next_start`` lives on the monotonic clock and is advanced by exact
        # multiples of ``interval`` so the cadence never drifts.
        next_start = loop.time()
        try:
            while not self._shutdown.is_set():
                await self._safe_run_cycle()

                next_start += interval
                now = loop.time()
                if next_start <= now:
                    # The cycle overran its slot — skip missed ticks instead of
                    # firing a burst, keeping the grid aligned.
                    behind = now - next_start
                    skipped = 0
                    while next_start <= now:
                        next_start += interval
                        skipped += 1
                    log.warning(
                        "Cycle overran by %.1fs — skipping %d tick(s) to keep cadence",
                        behind, skipped,
                    )
                await self._sleep(next_start - now)
        finally:
            await self._drain_tasks()

    async def _safe_run_cycle(self) -> None:
        try:
            await self._run_cycle()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a cycle error must never kill the monitor.
            log.exception("Unexpected error during check cycle (continuing)")

    async def _run_cycle(self) -> None:
        targets = self._config.targets
        log.info("Cycle start — checking %d target(s) concurrently", len(targets))
        results = await asyncio.gather(
            *(check_target(self._client, t, self._config.request_timeout_seconds) for t in targets)
        )
        ok_count = 0
        for result in results:
            if result.ok:
                ok_count += 1
                log.debug("OK: %s — HTTP %s in %.2fs", result.target.name, result.status, result.elapsed)
                await self._handle_success(result)
            else:
                log.warning(
                    "FAIL: %s (%s) — %s (after %.2fs)",
                    result.target.name, result.target.url, result.error, result.elapsed,
                )
                self._start_confirmation(result.target)
        log.info("Cycle complete — %d ok, %d failed", ok_count, len(results) - ok_count)

    # ------------------------------------------------------- success / recovery
    async def _handle_success(self, result: CheckResult) -> None:
        state = self._states[result.target.name]
        if state.status != "DOWN":
            return  # already UP — nothing to do, and crucially nothing to spam.
        downtime = result.checked_at - (state.down_since or result.checked_at)
        state.status = "UP"
        state.down_since = None
        state.last_alert_at = None
        state.last_error = None
        log.info("RECOVERED: %s back UP after %s", result.target.name, format_duration(downtime))
        await self._send_recovery_alert(result, downtime)

    # ----------------------------------------------------- failure confirmation
    def _start_confirmation(self, target: Target) -> None:
        if target.name in self._pending:
            log.info("Confirmation already pending for %s — not starting another", target.name)
            return
        self._pending.add(target.name)
        task = asyncio.create_task(self._confirm(target), name=f"confirm:{target.name}")
        self._tasks.add(task)
        # Clean up bookkeeping whether the task finished or was cancelled.
        task.add_done_callback(self._tasks.discard)
        task.add_done_callback(lambda _t, name=target.name: self._pending.discard(name))

    async def _confirm(self, target: Target) -> None:
        delay = self._config.confirm_delay_seconds
        log.info("Confirmation scheduled for %s in %ds", target.name, delay)
        await self._sleep(delay)
        if self._shutdown.is_set():
            log.info("Shutdown in progress — abandoning confirmation for %s", target.name)
            return
        result = await check_target(self._client, target, self._config.request_timeout_seconds)
        if result.ok:
            # The confirmation re-check passed, so we do not escalate to DOWN.
            # Per the confirmation contract this causes no state change here: if
            # the target is already DOWN, its recovery is recorded by the next
            # regular cycle's check (which sends the RECOVERED alert).
            if self._states[target.name].status == "DOWN":
                log.info("Confirmation OK for %s (still marked DOWN) — recovery "
                         "will be recorded on the next cycle", target.name)
            else:
                log.info("Confirmation OK for %s — transient blip, no alert", target.name)
            return
        log.warning("Confirmation FAILED for %s — CONFIRMED DOWN: %s", target.name, result.error)
        await self._handle_confirmed_down(result)

    async def _handle_confirmed_down(self, result: CheckResult) -> None:
        state = self._states[result.target.name]
        now = result.checked_at
        state.last_error = result.error

        if state.status != "DOWN":
            state.status = "DOWN"
            state.down_since = now
            state.last_alert_at = now
            log.info("State change: %s UP -> DOWN", result.target.name)
            await self._send_down_alert(result, now)
            return

        # Already DOWN: stay quiet unless a periodic reminder is due.
        repeat = self._config.repeat_alert_minutes
        if repeat > 0 and state.last_alert_at is not None:
            elapsed_min = (now - state.last_alert_at).total_seconds() / 60.0
            if elapsed_min >= repeat:
                state.last_alert_at = now
                downtime = now - (state.down_since or now)
                log.info(
                    "%s still DOWN — sending reminder (%.1f min since last alert)",
                    result.target.name, elapsed_min,
                )
                await self._send_down_alert(result, now, downtime=downtime)
                return
        log.info("%s still DOWN — alert suppressed", result.target.name)

    # -------------------------------------------------------------- alert text
    async def _send_down_alert(
        self, result: CheckResult, when: datetime, downtime: timedelta | None = None
    ) -> None:
        target = result.target
        header = "🔴 STILL DOWN (reminder)" if downtime is not None else "🔴 DOWN"
        lines = [
            header,
            "",
            f"Target: {target.name}",
            f"URL: {target.url}",
            f"Reason: {result.error}",
        ]
        if downtime is not None:
            lines.append(f"Down for: {format_duration(downtime)}")
        lines.append(self._format_time_line(when))
        await self._notifier.send("\n".join(lines))

    async def _send_recovery_alert(self, result: CheckResult, downtime: timedelta) -> None:
        target = result.target
        lines = [
            "🟢 RECOVERED",
            "",
            f"Target: {target.name}",
            f"URL: {target.url}",
            f"Total downtime: {format_duration(downtime)}",
            self._format_time_line(result.checked_at),
        ]
        await self._notifier.send("\n".join(lines))

    @staticmethod
    def _format_time_line(when_utc: datetime) -> str:
        local = when_utc.astimezone()  # server local time
        return (
            f"Time: {local:%Y-%m-%d %H:%M:%S %Z} "
            f"({when_utc:%Y-%m-%d %H:%M:%S} UTC)"
        )

    # ----------------------------------------------------------------- helpers
    async def _sleep(self, seconds: float) -> None:
        """Sleep up to ``seconds``, returning early if shutdown is requested."""
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(self._shutdown.wait(), timeout=seconds)
        except TimeoutError:
            pass  # full duration elapsed without shutdown — the normal case.

    async def _drain_tasks(self) -> None:
        if not self._tasks:
            return
        log.info("Cancelling %d pending confirmation task(s)", len(self._tasks))
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _log_startup_summary(self) -> None:
        c = self._config
        log.info(
            "Settings: check_interval=%ds request_timeout=%ds confirm_delay=%ds repeat_alert=%dmin",
            c.check_interval_seconds, c.request_timeout_seconds,
            c.confirm_delay_seconds, c.repeat_alert_minutes,
        )
        if c.confirm_delay_seconds >= c.check_interval_seconds:
            log.warning(
                "confirm_delay_seconds (%d) >= check_interval_seconds (%d): confirmations "
                "may overlap the next cycle; consider lowering confirm_delay_seconds",
                c.confirm_delay_seconds, c.check_interval_seconds,
            )
        log.info("Monitoring %d target(s):", len(c.targets))
        for t in c.targets:
            log.info("  - %s [%s] %s (accept %s)", t.name, t.type, t.url, describe_statuses(t.accepted_status))
