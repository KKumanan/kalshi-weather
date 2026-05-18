from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from nimbus_bot.core.exceptions import KalshiRestError
from nimbus_bot.execution import kalshi_rest
from nimbus_bot.execution.kalshi_raw import KalshiRawClient
from nimbus_bot.execution.kalshi_rest import PlacedOrder

logger = logging.getLogger(__name__)


class ManagedOrderStatus(str, Enum):
    """Coarse lifecycle bucket for bot-owned orders."""

    RESTING = "resting"
    CANCELED = "canceled"
    EXECUTED = "executed"
    UNKNOWN = "unknown"


@dataclass(slots=True)
class ManagedOrder:
    order_id: str
    client_order_id: str | None
    market_ticker: str
    side: str
    action: str
    status: ManagedOrderStatus
    yes_price_dollars: str | None
    initial_count: int
    remaining_count: int
    fill_count: int
    raw: dict[str, Any] = field(default_factory=dict)


class OrderManager:
    """
    Track orders submitted by the bot and reconcile against Kalshi REST.

    The exchange remains source of truth; this cache supports sizing and the
    SDD rule that the bot must not stack opposing YES/NO hedges on the same
    ticker (enforced at higher layers using positions + this map).
    """

    def __init__(self, raw: KalshiRawClient) -> None:
        self._raw = raw
        self._by_order_id: dict[str, ManagedOrder] = {}

    def record_placed(self, placed: PlacedOrder) -> ManagedOrder:
        mo = managed_order_from_raw(placed.raw)
        self._by_order_id[mo.order_id] = mo
        logger.info(
            "Recorded new order %s %s %s status=%s",
            mo.order_id,
            mo.action,
            mo.market_ticker,
            mo.status.value,
        )
        return mo

    def get(self, order_id: str) -> ManagedOrder | None:
        return self._by_order_id.get(order_id)

    def refresh(self, order_id: str) -> ManagedOrder:
        """Pull the latest order snapshot from Kalshi and update the cache."""
        placed = kalshi_rest.get_order_raw(self._raw, order_id=order_id)
        mo = managed_order_from_raw(placed.raw)
        self._by_order_id[order_id] = mo
        return mo

    def cancel_remote(self, order_id: str) -> None:
        kalshi_rest.cancel_order(self._raw, order_id=order_id)
        try:
            self.refresh(order_id)
        except KalshiRestError:
            logger.warning("Could not refresh order %s after cancel", order_id)

    def sync_resting_from_exchange(self) -> set[str]:
        """
        Refresh cache from open resting orders; return tickers with resting YES buys.
        """
        buy_tickers: set[str] = set()
        for order in self._raw.get_resting_orders():
            mo = managed_order_from_raw(order)
            self._by_order_id[mo.order_id] = mo
            if (
                mo.status == ManagedOrderStatus.RESTING
                and mo.side == "yes"
                and mo.action == "buy"
            ):
                buy_tickers.add(mo.market_ticker)
        return buy_tickers

    def resting_orders_for_ticker(self, market_ticker: str) -> list[ManagedOrder]:
        out: list[ManagedOrder] = []
        for mo in self._by_order_id.values():
            if mo.market_ticker == market_ticker and mo.status == ManagedOrderStatus.RESTING:
                out.append(mo)
        return out


def new_client_order_id(prefix: str = "nimbus") -> str:
    """Generate a unique client order id within Kalshi string constraints."""
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def managed_order_from_raw(order: dict[str, Any]) -> ManagedOrder:
    st = _map_status_raw(order.get("status"))
    return ManagedOrder(
        order_id=str(order.get("order_id") or ""),
        client_order_id=order.get("client_order_id"),
        market_ticker=str(order.get("ticker") or order.get("market_ticker") or ""),
        side=str(order.get("side") or ""),
        action=str(order.get("action") or ""),
        status=st,
        yes_price_dollars=order.get("yes_price_dollars"),
        initial_count=_int_or_zero(order.get("initial_count"), order.get("count")),
        remaining_count=_int_or_zero(order.get("remaining_count")),
        fill_count=_int_or_zero(order.get("fill_count")),
        raw=dict(order),
    )


def _int_or_zero(primary: Any, fallback: Any = None) -> int:
    for value in (primary, fallback):
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _map_status_raw(status: Any) -> ManagedOrderStatus:
    if status is None:
        return ManagedOrderStatus.UNKNOWN
    s = str(status).lower()
    if s == "resting":
        return ManagedOrderStatus.RESTING
    if s == "canceled":
        return ManagedOrderStatus.CANCELED
    if s == "executed":
        return ManagedOrderStatus.EXECUTED
    return ManagedOrderStatus.UNKNOWN
