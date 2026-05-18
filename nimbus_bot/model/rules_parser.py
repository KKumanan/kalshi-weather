from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

StatKind = Literal["high", "low"]

_GREATER_RE = re.compile(
    r"\b(greater\s+than|more\s+than|above|over|at\s+least|>=|>)\b",
    re.IGNORECASE,
)
_LESS_RE = re.compile(
    r"\b(less\s+than|below|under|at\s+most|<=|<)\b",
    re.IGNORECASE,
)
_THRESHOLD_RE = re.compile(
    r"(-T|-B)(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ParsedContract:
    """Direction and temperature strike extracted from Kalshi rules text."""

    threshold_f: float
    strict_above: bool
    stat_kind: StatKind


def parse_contract_from_market(
    *,
    rules_primary: str,
    ticker: str,
    strike_type: str | None = None,
    floor_strike: float | int | None = None,
) -> ParsedContract | None:
    """
    Parse threshold and direction from ``rules_primary`` (SDD rule 4).

    Falls back to ticker suffix ``-T88`` / ``strike_type`` / ``floor_strike`` when
    rules text is ambiguous. Returns ``None`` for bracket-style ``-B`` tickers.
    """
    if not rules_primary or not rules_primary.strip():
        rules_primary = ""

    stat_kind: StatKind = "low" if _is_low_contract(rules_primary, ticker) else "high"

    m = _THRESHOLD_RE.search(ticker)
    if m and m.group(1).upper() == "B":
        return None

    threshold: float | None = None
    if m and m.group(1).upper() == "T":
        threshold = float(m.group(2))
    elif floor_strike is not None:
        threshold = float(floor_strike)

    if threshold is None:
        tm = re.search(r"(\d+(?:\.\d+)?)\s*°", rules_primary)
        if tm:
            threshold = float(tm.group(1))

    if threshold is None:
        return None

    strict_above = _parse_strict_above(
        rules_primary, strike_type=strike_type, ticker=ticker, stat_kind=stat_kind
    )
    return ParsedContract(
        threshold_f=threshold,
        strict_above=strict_above,
        stat_kind=stat_kind,
    )


def _is_low_contract(rules_primary: str, ticker: str) -> bool:
    blob = (rules_primary + " " + ticker).lower()
    if "lowest temperature" in blob or "low temp" in blob:
        return True
    if "highest temperature" in blob or "high temp" in blob:
        return False
    return "KXLOW" in ticker.upper()


def _parse_strict_above(
    rules_primary: str,
    *,
    strike_type: str | None,
    ticker: str,
    stat_kind: StatKind,
) -> bool:
    text = rules_primary
    if _GREATER_RE.search(text):
        return True
    if _LESS_RE.search(text):
        return False
    if ">" in text and "<" not in text:
        return True
    if "<" in text and ">" not in text:
        return False

    st = (strike_type or "").lower()
    if st in {"greater"}:
        return True
    if st in {"less"}:
        return False
    if st in {"greater_or_equal", "ge"}:
        return False
    if st in {"less_or_equal", "le"}:
        return False

    if "-T" in ticker.upper() and stat_kind == "high":
        return True
    return stat_kind == "high"
