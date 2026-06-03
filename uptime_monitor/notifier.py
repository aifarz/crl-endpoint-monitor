"""Telegram delivery via the Bot API ``sendMessage`` endpoint.

Delivery is best-effort: ``send`` retries with exponential backoff and, if it
still fails, logs an error and returns ``False`` — it never raises, so the
monitor keeps running even when Telegram is unreachable.

Security: the bot token must never reach the logs. It is embedded in the API
URL and therefore appears in httpx error strings (which include the request
URL), so every logged message is passed through :meth:`_redact` first.
"""

from __future__ import annotations

import asyncio
import logging

import httpx

log = logging.getLogger(__name__)

# Seconds to wait before each retry. The length also defines how many retries
# we make (here: 3 retries -> up to 4 total send attempts).
RETRY_BACKOFFS = (2, 4, 8)

# Per-attempt timeout for the Telegram POST itself. The shared httpx client has
# no default timeout (checks manage their own), so we set one explicitly here.
SEND_TIMEOUT_SECONDS = 30.0


class TelegramNotifier:
    def __init__(self, client: httpx.AsyncClient, token: str, chat_id: str) -> None:
        self._client = client
        self._token = token
        self._chat_id = chat_id
        self._api_url = f"https://api.telegram.org/bot{token}/sendMessage"

    def _redact(self, text: str) -> str:
        """Strip the bot token from any string before it is logged."""
        return text.replace(self._token, "***")

    async def send(self, text: str) -> bool:
        """Send ``text`` to the configured chat. Returns True on success."""
        payload = {"chat_id": self._chat_id, "text": text}
        attempt = 0
        max_attempts = len(RETRY_BACKOFFS) + 1
        while True:
            try:
                response = await self._client.post(
                    self._api_url, json=payload, timeout=SEND_TIMEOUT_SECONDS
                )
                response.raise_for_status()
                log.info("Telegram alert sent (attempt %d/%d)", attempt + 1, max_attempts)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - delivery is best-effort.
                reason = self._redact(str(exc)) or type(exc).__name__
                if attempt < len(RETRY_BACKOFFS):
                    backoff = RETRY_BACKOFFS[attempt]
                    log.warning(
                        "Telegram send failed (attempt %d/%d): %s — retrying in %ds",
                        attempt + 1, max_attempts, reason, backoff,
                    )
                    await asyncio.sleep(backoff)
                    attempt += 1
                else:
                    log.error(
                        "Telegram send failed after %d attempts, giving up: %s",
                        max_attempts, reason,
                    )
                    return False
