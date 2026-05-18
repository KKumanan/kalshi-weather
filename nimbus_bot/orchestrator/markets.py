from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from nimbus_bot.execution.kalshi_raw import KalshiRawClient

logger = logging.getLogger(__name__)

# Kalshi high-temp series → ``station_map.json`` city key
SERIES_TO_CITY: dict[str, str] = {
    "KXHIGHCHI": "CHICAGO",
    "KXHIGHNY": "NEW_YORK",
    "KXHIGHLAX": "LOS_ANGELES",
    "KXHIGHMIA": "MIAMI",
    "KXHIGHAUS": "AUSTIN",
    "KXHIGHDEN": "DENVER",
    "KXHIGHPHX": "PHOENIX",
    "KXHIGHSEA": "SEATTLE",
    "KXHIGHBOS": "BOSTON",
    "KXHIGHATL": "ATLANTA",
    "KXHIGHHOU": "HOUSTON",
    "KXHIGHDFW": "DALLAS",
    "KXHIGHPHL": "PHILADELPHIA",
    "KXHIGHSFO": "SAN_FRANCISCO",
    "KXHIGHLAS": "LAS_VEGAS",
    "KXHIGHMSP": "MINNEAPOLIS",
    "KXHIGHDCA": "WASHINGTON_DC",
    "KXHIGHBWI": "BALTIMORE",
    "KXHIGHCLT": "CHARLOTTE",
    "KXHIGHDTW": "DETROIT",
}

_TICKER_DATE_RE = re.compile(r"-(\d{2}[A-Z]{3}\d{2})-", re.IGNORECASE)

_discovery_cache: tuple[date, float, list["WeatherMarket"]] | None = None
DEFAULT_CACHE_TTL_S = 120.0


@dataclass(frozen=True, slots=True)
class WeatherMarket:
    """Normalized open weather market ready for modeling."""

    ticker: str
    series_ticker: str
    city_key: str
    rules_primary: str
    strike_type: str | None
    floor_strike: float | None
    close_time: datetime
    occurrence_date: date
    raw: dict[str, Any]


def discover_same_day_weather_markets(
    raw: KalshiRawClient,
    *,
    today: date | None = None,
    cache_ttl_s: float = DEFAULT_CACHE_TTL_S,
    use_cache: bool = True,
) -> list[WeatherMarket]:
    """
    Poll Kalshi per known ``KXHIGH*`` series (small, bounded request count).

    Results cached to avoid hammering ``/markets`` every 60s cycle.
    """
    global _discovery_cache

    today = today or datetime.now(timezone.utc).date()
    now = time.monotonic()

    if use_cache and _discovery_cache is not None:
        cached_day, cached_at, cached_markets = _discovery_cache
        if cached_day == today and (now - cached_at) < cache_ttl_s:
            return list(cached_markets)

    date_tag = today.strftime("%y%b%d").upper()
    out: list[WeatherMarket] = []

    try:
        for series, city in SERIES_TO_CITY.items():
            rows = list(raw.iter_markets(status="open", series_ticker=series, limit=100))
            for row in rows:
                market = _row_to_weather_market(row, series=series, city=city, today=today, date_tag=date_tag)
                if market is not None:
                    out.append(market)
    except Exception as exc:
        if use_cache and _discovery_cache is not None and _discovery_cache[0] == today:
            logger.warning(
                "Market discovery failed (%s); using cached %s markets",
                exc,
                len(_discovery_cache[2]),
            )
            return list(_discovery_cache[2])
        raise

    _discovery_cache = (today, now, out)
    logger.info("Discovered %s same-day weather markets", len(out))
    return out


def _row_to_weather_market(
    row: dict[str, Any],
    *,
    series: str,
    city: str,
    today: date,
    date_tag: str,
) -> WeatherMarket | None:
    ticker = row.get("ticker")
    if not isinstance(ticker, str):
        return None
    if date_tag not in ticker.upper():
        return None
    if "-B" in ticker.upper() or "-T" not in ticker.upper():
        return None

    occ_date = _occurrence_date(row, ticker)
    if occ_date != today:
        return None

    close = _parse_iso(row.get("close_time") or row.get("expected_expiration_time"))
    if close is None:
        return None

    rules = row.get("rules_primary") or ""
    if not isinstance(rules, str):
        rules = ""

    return WeatherMarket(
        ticker=ticker,
        series_ticker=series,
        city_key=city,
        rules_primary=rules,
        strike_type=row.get("strike_type") if isinstance(row.get("strike_type"), str) else None,
        floor_strike=_as_float(row.get("floor_strike")),
        close_time=close,
        occurrence_date=occ_date,
        raw=row,
    )


def _occurrence_date(row: dict[str, Any], ticker: str) -> date | None:
    occ = row.get("occurrence_datetime")
    if isinstance(occ, str):
        dt = _parse_iso(occ)
        if dt:
            return dt.date()
    m = _TICKER_DATE_RE.search(ticker)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1).upper(), "%y%b%d").date()
    except ValueError:
        return None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_float(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None
