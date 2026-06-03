"""Entry point: ``python -m uptime_monitor [config.yaml]``.

Loads and validates config, reads secrets from the environment, wires up the
shared httpx client / notifier / monitor, installs signal handlers for a clean
shutdown, and runs until SIGTERM/SIGINT.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys

import httpx

from .config import ConfigError, load_config
from .monitor import Monitor
from .notifier import TelegramNotifier

log = logging.getLogger("uptime_monitor")

DEFAULT_CONFIG_PATH = "config.yaml"
USER_AGENT = "uptime-monitor/1.0"


class _RedactFilter(logging.Filter):
    """Scrub a secret from every log record, no matter which library emits it.

    Defense-in-depth: httpx and other libraries can include full request URLs
    (which contain the bot token) in their log output. This guarantees the
    token is replaced with *** before anything reaches the stream.
    """

    def __init__(self, secret: str) -> None:
        super().__init__()
        self._secret = secret

    def filter(self, record: logging.LogRecord) -> bool:
        if self._secret:
            message = record.getMessage()
            if self._secret in message:
                # Store the fully-rendered, redacted text and drop args so the
                # formatter does no further %-substitution.
                record.msg = message.replace(self._secret, "***")
                record.args = ()
        return True


def setup_logging() -> None:
    """Log to stdout with ISO-8601 timestamps + levels (journald-friendly)."""
    # Force UTF-8 output regardless of the server locale, so non-ASCII log text
    # can never raise an encoding error when journald captures stdout.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    # httpx/httpcore log every request (URL included) at INFO — too noisy, and
    # the Telegram URL would carry the token. Our own check logging covers it.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def install_token_redaction(token: str) -> None:
    """Attach the redaction filter once the secret is known."""
    for handler in logging.getLogger().handlers:
        handler.addFilter(_RedactFilter(token))


def _resolve_config_path() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1]
    return os.environ.get("MONITOR_CONFIG", DEFAULT_CONFIG_PATH)


async def _run(config, token: str, chat_id: str) -> None:
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    # On Linux these wire SIGTERM/SIGINT to a graceful stop. add_signal_handler
    # is unsupported on some platforms (e.g. Windows) — degrade gracefully.
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except NotImplementedError:
            pass

    # No default timeout on the shared client: per-check timeouts are enforced
    # with asyncio.timeout, and the Telegram POST sets its own timeout.
    async with httpx.AsyncClient(
        follow_redirects=True,
        timeout=None,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        notifier = TelegramNotifier(client, token, chat_id)
        monitor = Monitor(config, notifier, client, shutdown)
        await monitor.run()

    log.info("Shutdown complete — goodbye")


def main() -> None:
    setup_logging()

    config_path = _resolve_config_path()
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        log.error("Configuration error: %s", exc)
        sys.exit(1)
    log.info("Loaded configuration from %s", config_path)

    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    missing = [
        name
        for name, value in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat_id))
        if not value
    ]
    if missing:
        log.error("Missing required environment variable(s): %s", ", ".join(missing))
        sys.exit(1)
    # Belt-and-suspenders: ensure the token can never appear in any log line.
    install_token_redaction(token)

    try:
        asyncio.run(_run(config, token, chat_id))
    except KeyboardInterrupt:
        # Fallback if SIGINT arrives before the async handler is installed.
        log.info("Interrupted — exiting")


if __name__ == "__main__":
    main()
