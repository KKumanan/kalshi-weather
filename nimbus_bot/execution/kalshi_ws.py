from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any

import websockets

from kalshi_python_sync.auth import KalshiAuth

from nimbus_bot.core.config import NimbusSettings
from nimbus_bot.core.exceptions import KalshiWsError
from nimbus_bot.execution.kalshi_rest import TopOfBook

logger = logging.getLogger(__name__)

WS_SIGN_PATH = "/trade-api/ws/v2"


class KalshiTickerClient:
    """
    Authenticated WebSocket client focused on ``ticker`` updates for TOB prices.

    Kalshi requires RSA-PSS headers on the WebSocket handshake. The ``ticker``
    channel carries ``yes_bid_dollars`` / ``yes_ask_dollars`` suitable for the
    SDD edge check ``Edge = P_true - Book_Ask`` without reconstructing the book
    from ``orderbook_delta`` frames (those can be layered on later).
    """

    def __init__(
        self,
        settings: NimbusSettings,
        *,
        market_tickers: list[str],
        reconnect_base_s: float = 0.75,
        reconnect_max_s: float = 30.0,
    ) -> None:
        if not market_tickers:
            raise ValueError("market_tickers must be non-empty")
        self._settings = settings
        self._market_tickers = list(market_tickers)
        self._auth = KalshiAuth(
            settings.kalshi_api_key_id,
            settings.kalshi_private_key_pem,
        )
        self._reconnect_base_s = reconnect_base_s
        self._reconnect_max_s = reconnect_max_s
        self._latest: dict[str, TopOfBook] = {}
        self._lock = asyncio.Lock()
        self._next_msg_id = 1
        self._ws: Any = None

    def latest_top_of_book(self, market_ticker: str) -> TopOfBook | None:
        return self._latest.get(market_ticker)

    def close(self) -> None:
        self._latest.clear()

    async def run(
        self,
        on_message: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        """
        Maintain a connection indefinitely (reconnect with exponential backoff).

        Updates :meth:`latest_top_of_book` from ``type == "ticker"`` messages.
        """
        attempt = 0
        while True:
            try:
                headers = self._auth.create_auth_headers("GET", WS_SIGN_PATH)
                async with websockets.connect(
                    self._settings.kalshi_ws_url,
                    additional_headers=headers,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._ws = ws
                    attempt = 0
                    await self._send_subscribe(ws)
                    async for raw in ws:
                        data = _parse_json(raw)
                        await self._dispatch(data, on_message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                attempt += 1
                delay = min(
                    self._reconnect_max_s,
                    self._reconnect_base_s * (2 ** min(attempt, 8)),
                )
                delay += random.uniform(0.0, 0.25 * delay)
                logger.warning(
                    "Kalshi WS disconnected (%s). Reconnecting in %.2fs (attempt %s)",
                    exc,
                    delay,
                    attempt,
                )
                await asyncio.sleep(delay)

    async def _send_subscribe(self, ws: Any) -> None:
        msg_id = self._next_msg_id
        self._next_msg_id += 1
        payload = {
            "id": msg_id,
            "cmd": "subscribe",
            "params": {
                "channels": ["ticker"],
                "market_tickers": self._market_tickers,
            },
        }
        await ws.send(json.dumps(payload))

    async def _dispatch(
        self,
        data: dict[str, Any],
        on_message: Callable[[dict[str, Any]], Awaitable[None]] | None,
    ) -> None:
        mtype = data.get("type")
        if mtype == "error":
            inner = data.get("msg") or {}
            raise KalshiWsError(
                f"WebSocket error {inner.get('code')}: {inner.get('msg')}"
            )
        if mtype == "ticker":
            msg = data.get("msg") or {}
            ticker = msg.get("market_ticker")
            if not isinstance(ticker, str):
                return
            yb = _parse_opt_float(msg.get("yes_bid_dollars"))
            ya = _parse_opt_float(msg.get("yes_ask_dollars"))
            async with self._lock:
                self._latest[ticker] = TopOfBook(yes_bid=yb, yes_ask=ya)
        if on_message is not None:
            await on_message(data)


def _parse_json(raw: str | bytes) -> dict[str, Any]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise KalshiWsError(f"Invalid WebSocket JSON: {raw!r}") from exc
    if not isinstance(obj, dict):
        raise KalshiWsError("WebSocket payload must be a JSON object")
    return obj


def _parse_opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(str(value).strip()), 4)
    except ValueError:
        return None
