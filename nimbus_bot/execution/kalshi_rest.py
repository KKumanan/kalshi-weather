from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Iterator

from kalshi_python_sync import Configuration, KalshiClient
from kalshi_python_sync.exceptions import ApiException
from kalshi_python_sync.models.create_order_response import CreateOrderResponse
from kalshi_python_sync.models.get_balance_response import GetBalanceResponse
from kalshi_python_sync.models.get_market_orderbook_response import GetMarketOrderbookResponse
from kalshi_python_sync.models.market import Market
from kalshi_python_sync.models.orderbook import Orderbook

from nimbus_bot.core.config import NimbusSettings
from nimbus_bot.core.exceptions import KalshiRestError

logger = logging.getLogger(__name__)

_PRICE_4DP = re.compile(r"^\d\.\d{4}$")


@dataclass(frozen=True, slots=True)
class TopOfBook:
    """Best YES bid and derived YES ask (1 minus best NO bid) in dollars."""

    yes_bid: float | None
    yes_ask: float | None


def build_kalshi_client(settings: NimbusSettings) -> KalshiClient:
    """Construct an authenticated ``KalshiClient`` (RSA-PSS via SDK)."""
    cfg = Configuration(host=settings.kalshi_rest_host)
    cfg.api_key_id = settings.kalshi_api_key_id
    cfg.private_key_pem = settings.kalshi_private_key_pem
    return KalshiClient(cfg)


def format_yes_price_dollars(price: float) -> str:
    """
    Format a Kalshi YES limit price as a fixed-point string with 4 decimals (SDD).

    Example: ``0.65`` → ``"0.6500"``.
    """
    if not (0.0 < price < 1.0):
        raise ValueError("YES limit price must be strictly between 0 and 1")
    s = f"{float(price):.4f}"
    if not _PRICE_4DP.match(s):
        raise ValueError(f"Could not normalize price to 4dp string: {s!r}")
    return s


def get_balance_usd(client: KalshiClient) -> float:
    """Return available balance in dollars (SDK reports cents)."""
    try:
        resp: GetBalanceResponse = client.get_balance()
    except ApiException as exc:
        raise wrap_kalshi_api_exception(exc) from exc
    return float(resp.balance) / 100.0


def iter_markets(
    client: KalshiClient,
    *,
    status: str | None = "open",
    series_ticker: str | None = None,
    limit: int = 200,
) -> Iterator[Market]:
    """Paginate ``get_markets`` until the cursor is exhausted."""
    cursor: str | None = None
    page_limit = max(1, min(limit, 1000))
    while True:
        try:
            page = client.get_markets(
                limit=page_limit,
                cursor=cursor,
                status=status,
                series_ticker=series_ticker,
            )
        except ApiException as exc:
            raise wrap_kalshi_api_exception(exc) from exc
        yield from page.markets
        if not page.cursor:
            break
        cursor = page.cursor


def get_rest_top_of_book(client: KalshiClient, market_ticker: str) -> TopOfBook:
    """Fetch the order book via REST and derive YES bid / YES ask."""
    try:
        resp: GetMarketOrderbookResponse = client.get_market_orderbook(
            ticker=market_ticker
        )
    except ApiException as exc:
        raise wrap_kalshi_api_exception(exc) from exc
    return top_of_book_from_orderbook(resp.orderbook)


def top_of_book_from_orderbook(book: Orderbook) -> TopOfBook:
    yes_bid = _best_bid_dollars(book.yes_dollars)
    no_bid = _best_bid_dollars(book.no_dollars)
    yes_ask = (1.0 - no_bid) if no_bid is not None else None
    if yes_ask is not None:
        yes_ask = round(float(yes_ask), 4)
    if yes_bid is not None:
        yes_bid = round(float(yes_bid), 4)
    return TopOfBook(yes_bid=yes_bid, yes_ask=yes_ask)


def submit_limit_buy_yes(
    client: KalshiClient,
    *,
    ticker: str,
    yes_price_dollars: str,
    count: int,
    client_order_id: str | None = None,
    post_only: bool = False,
) -> CreateOrderResponse:
    """
    Submit a limit BUY on the YES side using string ``yes_price_dollars`` (SDD).

    ``count`` is integer contracts (SDK model). ``yes_price_dollars`` must already
    match Kalshi's 4-decimal string format; use :func:`format_yes_price_dollars`.
    """
    if count < 1:
        raise ValueError("count must be at least 1")
    kwargs: dict[str, Any] = {
        "ticker": ticker,
        "side": "yes",
        "action": "buy",
        "type": "limit",
        "count": int(count),
        "yes_price_dollars": yes_price_dollars,
        "time_in_force": "good_till_canceled",
        "post_only": post_only,
    }
    if client_order_id:
        kwargs["client_order_id"] = client_order_id
    try:
        return client.create_order(**kwargs)
    except ApiException as exc:
        raise wrap_kalshi_api_exception(exc) from exc


def cancel_order(client: KalshiClient, *, order_id: str) -> None:
    try:
        client.cancel_order(order_id=order_id)
    except ApiException as exc:
        raise wrap_kalshi_api_exception(exc) from exc


def _best_bid_dollars(levels: list[list[str]] | None) -> float | None:
    if not levels:
        return None
    best: float | None = None
    for pair in levels:
        if len(pair) < 1:
            continue
        p = _parse_dollar(pair[0])
        if p is None:
            continue
        best = p if best is None else max(best, p)
    return best


def _parse_dollar(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(str(value).strip())
    except ValueError:
        logger.warning("Unparseable dollar field: %r", value)
        return None


def wrap_kalshi_api_exception(exc: ApiException) -> KalshiRestError:
    status = getattr(exc, "status", None)
    body = getattr(exc, "body", None)
    head = str(exc).strip().split("\n", 1)[0]
    return KalshiRestError(head, status=status, body=body)
