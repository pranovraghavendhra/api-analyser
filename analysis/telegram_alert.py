"""
telegram_alert.py -- Non-blocking Telegram Bot alerting for API Traffic Analyser.
"""
import asyncio
import logging
import time

import aiohttp

logger = logging.getLogger(__name__)

_ALERT_COOLDOWN_SECONDS = 60
_last_alert_time: dict[str, float] = {}


async def send_telegram_alert(
    bot_token: str,
    chat_id: str,
    endpoint: str,
    error_rate: float,
    mean_latency_ms: float,
    timestamp: float,
) -> None:
    """Send a single Telegram alert message. Skips if within cooldown window."""
    now = time.time()
    last = _last_alert_time.get(endpoint, 0)
    if now - last < _ALERT_COOLDOWN_SECONDS:
        logger.debug("Telegram alert suppressed for %s (cooldown)", endpoint)
        return

    _last_alert_time[endpoint] = now

    from datetime import datetime, timezone
    dt = datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    message = (
        "\U0001f6a8 *CRITICAL ALERT*\n"
        f"`{endpoint}`\n\n"
        f"\u2022 Error rate: `{error_rate * 100:.1f}%`\n"
        f"\u2022 Mean latency: `{mean_latency_ms:.0f} ms`\n"
        f"\u2022 Time: `{dt}`\n\n"
        "_API Traffic Analyser -- Raspberry Pi 5_"
    )

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "Markdown",
        "disable_notification": False,
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                url, json=payload, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 200:
                    logger.info("Telegram alert sent for %s", endpoint)
                else:
                    body = await resp.text()
                    logger.warning(
                        "Telegram alert failed for %s: HTTP %s -- %s",
                        endpoint, resp.status, body[:200],
                    )
    except Exception as exc:
        logger.error("Telegram alert error for %s: %s", endpoint, exc)


def maybe_alert(
    cfg: dict,
    endpoint: str,
    is_critical: bool,
    error_rate: float,
    mean_latency_ms: float,
    timestamp: float,
) -> None:
    """Fire-and-forget Telegram alert if endpoint is critical and alerts are enabled."""
    telegram_cfg = cfg.get("telegram", {})
    if not telegram_cfg.get("enabled", False):
        return
    if not is_critical:
        return

    bot_token: str = telegram_cfg.get("bot_token", "")
    chat_id: str = telegram_cfg.get("chat_id", "")
    if not bot_token or not chat_id:
        logger.warning("Telegram enabled but bot_token/chat_id not set in config")
        return

    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            asyncio.ensure_future(
                send_telegram_alert(
                    bot_token, chat_id, endpoint,
                    error_rate, mean_latency_ms, timestamp,
                )
            )
        else:
            loop.run_until_complete(
                send_telegram_alert(
                    bot_token, chat_id, endpoint,
                    error_rate, mean_latency_ms, timestamp,
                )
            )
    except Exception as exc:
        logger.error("Could not schedule Telegram alert: %s", exc)
