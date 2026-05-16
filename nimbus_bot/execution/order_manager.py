from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from kalshi_python_sync import KalshiClient
from kalshi_python_sync.exceptions import ApiException
from kalshi_python_sync.models.create_order_response import CreateOrderResponse
from kalshi_python_sync.models.order import Order
from kalshi_python_sync.models.order_status import OrderStatus

from nimbus_bot.core.exceptions import KalshiRestError
from nimbus_bot.execution import kalshi_rest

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

    def __init__(self, client: KalshiClient) -> None:
        self._client = client
        self._by_order_id: dict[str, ManagedOrder] = {}

    def record_create_response(self, resp: CreateOrderResponse) -> ManagedOrder:
        mo = managed_order_from_sdk(resp.order)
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
        try:
            remote = self._client.get_order(order_id=order_id)
        except ApiException as exc:
            raise kalshi_rest.wrap_kalshi_api_exception(exc) from exc
        mo = managed_order_from_sdk(remote)
        self._by_order_id[order_id] = mo
        return mo

    def cancel_remote(self, order_id: str) -> None:
        kalshi_rest.cancel_order(self._client, order_id=order_id)
        try:
            self.refresh(order_id)
        except KalshiRestError:
            logger.warning("Could not refresh order %s after cancel", order_id)

    def resting_orders_for_ticker(self, market_ticker: str) -> list[ManagedOrder]:
        out: list[ManagedOrder] = []
        for mo in self._by_order_id.values():
            if mo.market_ticker == market_ticker and mo.status == ManagedOrderStatus.RESTING:
                out.append(mo)
        return out


def new_client_order_id(prefix: str = "nimbus") -> str:
    """Generate a unique client order id within Kalshi string constraints."""
    return f"{prefix}-{uuid.uuid4().hex[:24]}"


def managed_order_from_sdk(order: Order) -> ManagedOrder:
    st = _map_status(order.status)
    return ManagedOrder(
        order_id=str(order.order_id),
        client_order_id=order.client_order_id,
        market_ticker=str(order.ticker),
        side=str(order.side),
        action=str(order.action),
        status=st,
        yes_price_dollars=order.yes_price_dollars,
        initial_count=int(order.initial_count),
        remaining_count=int(order.remaining_count),
        fill_count=int(order.fill_count),
        raw=order.to_dict(),
    )


def _map_status(status: OrderStatus) -> ManagedOrderStatus:
    if status == OrderStatus.RESTING:
        return ManagedOrderStatus.RESTING
    if status == OrderStatus.CANCELED:
        return ManagedOrderStatus.CANCELED
    if status == OrderStatus.EXECUTED:
        return ManagedOrderStatus.EXECUTED
    return ManagedOrderStatus.UNKNOWN
