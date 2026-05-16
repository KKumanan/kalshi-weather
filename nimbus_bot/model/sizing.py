from __future__ import annotations

import math

from nimbus_bot.core.exceptions import ModelError

# SDD: maximum contracts per market.
MAX_CONTRACTS_PER_MARKET = 3


def kelly_lite_contracts(
    edge: float,
    yes_ask_price: float,
    available_cash: float,
    *,
    max_contracts: int = MAX_CONTRACTS_PER_MARKET,
) -> int:
    """
    Kelly-lite sizing per SDD section 5.2 / business rule 6.

    The SDD states::

        min(0.12 * available_cash, (edge * 0.25 * available_cash) / current_price)

    The first term is naturally interpreted as a **dollar** exposure cap (12% of
    cash); the second divides by price and is in **contracts** when ``price`` is
    dollars per YES contract. This implementation converts **both** branches to
    contracts using the same ``yes_ask_price`` denominator, which matches common
    binary-style sizing and keeps units consistent::

        min((0.12 * cash) / price, (edge * 0.25 * cash) / price)

    Returns a non-negative integer count floored at each step, capped at
    ``max_contracts`` (SDD default 3).
    """
    if max_contracts < 0:
        raise ModelError("max_contracts must be non-negative")
    if edge <= 0 or yes_ask_price <= 0 or available_cash <= 0:
        return 0
    if not all(math.isfinite(x) for x in (edge, yes_ask_price, available_cash)):
        raise ModelError("edge, yes_ask_price, and available_cash must be finite")

    cap_dollars = 0.12 * available_cash
    edge_dollars = edge * 0.25 * available_cash

    contracts_from_cap = cap_dollars / yes_ask_price
    contracts_from_edge = edge_dollars / yes_ask_price
    raw = min(contracts_from_cap, contracts_from_edge)
    if raw <= 0 or not math.isfinite(raw):
        return 0
    return int(min(max_contracts, math.floor(raw)))
