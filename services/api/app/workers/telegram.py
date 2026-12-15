"""Telegram Bot API transport. Successful return means API acceptance only."""

import asyncio
import json
import logging
from contextlib import suppress
from contextvars import ContextVar

import httpx

from app.core.config import settings

_SEND_DEADLINE_SECONDS = 10.0
_MAX_RECEIPT_BYTES = 64 * 1024
_TRANSPORT_ACTIVE: ContextVar[bool] = ContextVar("telegram_transport_active", default=False)


class _TelegramLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if not _TRANSPORT_ACTIVE.get():
            return True
        if record.name != "httpx" or not str(record.msg).startswith("HTTP Request:"):
            return False
        # Neither the token-bearing URL nor the peer's reason phrase is safe to log.
        args = record.args
        status = args[3] if isinstance(args, tuple) and len(args) > 3 else None
        record.msg = "HTTP Request: POST /bot[REDACTED]/sendMessage"
        record.args = ()
        if type(status) is int:
            record.msg += " (HTTP %d)"
            record.args = (status,)
        return True


# HTTPX logs URLs at INFO; httpcore can log peer-controlled headers/errors at DEBUG.
# Logger filters apply only to records emitted by that logger, not its descendants.
for _log_name in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_log_name).addFilter(_TelegramLogFilter())


class DeliveryDisabled(Exception):
    pass


class PermanentDeliveryError(RuntimeError):
    pass


async def _send_message(
    token: str, chat_id: int, text: str, transport: httpx.AsyncBaseTransport | None
) -> int:
    log_context = _TRANSPORT_ACTIVE.set(True)
    try:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SEND_DEADLINE_SECONDS
        # HTTPX timeouts bound individual I/O operations. This deadline also covers
        # a response that keeps making small amounts of progress without completing.
        async with asyncio.timeout_at(deadline):
            async with httpx.AsyncClient(
                timeout=_SEND_DEADLINE_SECONDS, transport=transport, follow_redirects=False
            ) as client:
                async with client.stream(
                    "POST",
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": chat_id, "text": text},
                    headers={"Accept-Encoding": "identity"},
                ) as response:
                    if response.status_code in {400, 403}:
                        raise PermanentDeliveryError("Telegram rejected the message or recipient")
                    response.raise_for_status()
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise ValueError("Unsupported Telegram receipt encoding")
                    receipt = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(receipt) + len(chunk) > _MAX_RECEIPT_BYTES:
                            raise ValueError("Telegram receipt too large")
                        receipt.extend(chunk)
            data = json.loads(receipt)
            if not isinstance(data, dict) or data.get("ok") is not True:
                raise ValueError("Telegram did not accept message")
            result = data.get("result")
            message_id = result.get("message_id") if isinstance(result, dict) else None
            if type(message_id) is not int:
                raise ValueError("Telegram did not accept message")
        if loop.time() >= deadline:
            raise TimeoutError()
        return message_id
    finally:
        _TRANSPORT_ACTIVE.reset(log_context)


def send_message(
    chat_id: int | None, text: str | None, *, transport: httpx.AsyncBaseTransport | None = None
) -> int:
    """Send from the sync worker, with an optional offline transport for tests.

    The deadline cancels cooperative network I/O, not a stalled OS or process.
    System DNS may finish independently after cancellation; it cannot send the POST.
    """
    if not settings.TELEGRAM_DELIVERY_ENABLED:
        raise DeliveryDisabled()
    token = settings.TELEGRAM_BOT_TOKEN
    if not token:
        raise RuntimeError("Telegram token missing")
    if (
        type(chat_id) is not int
        or chat_id <= 0
        or not isinstance(text, str)
        or not 0 < len(text) <= 4096
    ):
        raise PermanentDeliveryError("Invalid Telegram message")
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        raise RuntimeError("Telegram delivery requires a synchronous worker")

    loop = asyncio.new_event_loop()
    task = loop.create_task(_send_message(token, chat_id, text, transport))
    try:
        return loop.run_until_complete(task)
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError, RecursionError):
        # Do not propagate an exception containing the URL, request, or response.
        pass
    finally:
        try:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    loop.run_until_complete(task)
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            # Unlike asyncio.run(), do not join a system DNS lookup in the default
            # executor while the worker holds the outbox row lock.
            loop.close()
    raise RuntimeError("Telegram delivery failed; acceptance unconfirmed")
