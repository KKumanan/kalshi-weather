from __future__ import annotations

import logging
import random
import time
from typing import Any, Iterator

import requests
from kalshi_python_sync.auth import KalshiAuth

from nimbus_bot.core.config import NimbusSettings
from nimbus_bot.core.exceptions import KalshiRestError

logger = logging.getLogger(__name__)


class KalshiRawClient:
    """
    Thin authenticated REST client using raw JSON.

    Avoids SDK pydantic deserialization issues on partially-null market rows.
    Retries 429/5xx with exponential backoff (Kalshi rate limits discovery bursts).
    """

    def __init__(
        self,
        settings: NimbusSettings,
        *,
        max_attempts: int = 6,
        min_request_interval_s: float = 0.12,
    ) -> None:
        self._base = settings.kalshi_rest_host.rstrip("/")
        self._auth = KalshiAuth(
            settings.kalshi_api_key_id,
            settings.kalshi_private_key_pem,
        )
        self._session = requests.Session()
        self._max_attempts = max_attempts
        self._min_request_interval_s = min_request_interval_s
        self._last_request_at: float = 0.0

    def get(self, path: str, *, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not path.startswith("/"):
            path = "/" + path
        sign_path = "/trade-api/v2" + path.split("?")[0]
        url = self._base + path

        last_error: KalshiRestError | None = None
        for attempt in range(1, self._max_attempts + 1):
            self._throttle()
            headers = self._auth.create_auth_headers("GET", sign_path)
            try:
                resp = self._session.get(url, headers=headers, params=params, timeout=30)
            except requests.RequestException as exc:
                last_error = KalshiRestError(f"Kalshi GET failed: {path}")
                logger.warning(
                    "Kalshi GET %s connection error (attempt %s/%s): %s",
                    path,
                    attempt,
                    self._max_attempts,
                    exc,
                )
                if attempt >= self._max_attempts:
                    raise last_error from exc
                self._backoff(attempt, retry_after_s=None)
                continue

            if resp.status_code == 200:
                data = resp.json()
                if not isinstance(data, dict):
                    raise KalshiRestError(f"Kalshi GET {path}: expected JSON object")
                return data

            body = resp.text[:500]
            last_error = KalshiRestError(
                f"Kalshi GET {path} HTTP {resp.status_code}",
                status=resp.status_code,
                body=body,
            )
            if resp.status_code == 429 or 500 <= resp.status_code <= 599:
                retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
                logger.warning(
                    "Kalshi GET %s HTTP %s (attempt %s/%s), retrying",
                    path,
                    resp.status_code,
                    attempt,
                    self._max_attempts,
                )
                if attempt >= self._max_attempts:
                    raise last_error
                self._backoff(attempt, retry_after_s=retry_after)
                continue

            raise last_error

        assert last_error is not None
        raise last_error

    def post(self, path: str, *, json_body: dict[str, Any]) -> dict[str, Any]:
        if not path.startswith("/"):
            path = "/" + path
        sign_path = "/trade-api/v2" + path.split("?")[0]
        url = self._base + path

        last_error: KalshiRestError | None = None
        for attempt in range(1, self._max_attempts + 1):
            self._throttle()
            headers = self._auth.create_auth_headers("POST", sign_path)
            headers["Content-Type"] = "application/json"
            headers["Accept"] = "application/json"
            try:
                resp = self._session.post(
                    url, headers=headers, json=json_body, timeout=30
                )
            except requests.RequestException as exc:
                last_error = KalshiRestError(f"Kalshi POST failed: {path}")
                logger.warning(
                    "Kalshi POST %s connection error (attempt %s/%s): %s",
                    path,
                    attempt,
                    self._max_attempts,
                    exc,
                )
                if attempt >= self._max_attempts:
                    raise last_error from exc
                self._backoff(attempt, retry_after_s=None)
                continue

            if resp.status_code in (200, 201):
                data = resp.json()
                if not isinstance(data, dict):
                    raise KalshiRestError(f"Kalshi POST {path}: expected JSON object")
                return data

            body = resp.text[:500]
            last_error = KalshiRestError(
                f"Kalshi POST {path} HTTP {resp.status_code}",
                status=resp.status_code,
                body=body,
            )
            if resp.status_code == 429 or 500 <= resp.status_code <= 599:
                logger.warning(
                    "Kalshi POST %s HTTP %s (attempt %s/%s), retrying",
                    path,
                    resp.status_code,
                    attempt,
                    self._max_attempts,
                )
                if attempt >= self._max_attempts:
                    raise last_error
                self._backoff(attempt, retry_after_s=_parse_retry_after(resp.headers.get("Retry-After")))
                continue

            raise last_error

        assert last_error is not None
        raise last_error

    def delete(self, path: str) -> dict[str, Any]:
        if not path.startswith("/"):
            path = "/" + path
        sign_path = "/trade-api/v2" + path.split("?")[0]
        url = self._base + path

        last_error: KalshiRestError | None = None
        for attempt in range(1, self._max_attempts + 1):
            self._throttle()
            headers = self._auth.create_auth_headers("DELETE", sign_path)
            headers["Accept"] = "application/json"
            try:
                resp = self._session.delete(url, headers=headers, timeout=30)
            except requests.RequestException as exc:
                last_error = KalshiRestError(f"Kalshi DELETE failed: {path}")
                if attempt >= self._max_attempts:
                    raise last_error from exc
                self._backoff(attempt, retry_after_s=None)
                continue

            if resp.status_code in (200, 204):
                if not resp.text.strip():
                    return {}
                data = resp.json()
                return data if isinstance(data, dict) else {}

            body = resp.text[:500]
            last_error = KalshiRestError(
                f"Kalshi DELETE {path} HTTP {resp.status_code}",
                status=resp.status_code,
                body=body,
            )
            if resp.status_code == 429 or 500 <= resp.status_code <= 599:
                if attempt >= self._max_attempts:
                    raise last_error
                self._backoff(attempt, retry_after_s=_parse_retry_after(resp.headers.get("Retry-After")))
                continue
            raise last_error

        assert last_error is not None
        raise last_error

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request_at
        if elapsed < self._min_request_interval_s:
            time.sleep(self._min_request_interval_s - elapsed)
        self._last_request_at = time.monotonic()

    def _backoff(self, attempt: int, *, retry_after_s: float | None) -> None:
        if retry_after_s is not None and retry_after_s > 0:
            delay = retry_after_s
        else:
            delay = min(30.0, 0.5 * (2 ** (attempt - 1)))
        delay += random.uniform(0.0, 0.25 * delay)
        time.sleep(delay)

    def iter_markets(
        self,
        *,
        status: str | None = "open",
        series_ticker: str | None = None,
        limit: int = 200,
    ) -> Iterator[dict[str, Any]]:
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": min(limit, 1000)}
            if cursor:
                params["cursor"] = cursor
            if status:
                params["status"] = status
            if series_ticker:
                params["series_ticker"] = series_ticker
            page = self.get("/markets", params=params)
            markets = page.get("markets") or []
            if not isinstance(markets, list):
                break
            for m in markets:
                if isinstance(m, dict):
                    yield m
            cursor = page.get("cursor")
            if not cursor:
                break

    def get_market(self, ticker: str) -> dict[str, Any]:
        data = self.get(f"/markets/{ticker}")
        market = data.get("market")
        if not isinstance(market, dict):
            raise KalshiRestError(f"Missing market object for {ticker}")
        return market

    def get_balance_cents(self) -> int:
        data = self.get("/portfolio/balance")
        bal = data.get("balance")
        if not isinstance(bal, int):
            raise KalshiRestError("balance missing from portfolio response")
        return bal

    def get_yes_positions(self) -> dict[str, int]:
        """Map market_ticker -> net YES contracts (positive = long YES)."""
        data = self.get("/portfolio/positions", params={"limit": 200})
        positions = data.get("market_positions") or data.get("positions") or []
        out: dict[str, int] = {}
        if not isinstance(positions, list):
            return out
        for row in positions:
            if not isinstance(row, dict):
                continue
            ticker = row.get("ticker") or row.get("market_ticker")
            if not isinstance(ticker, str):
                continue
            pos = _parse_contract_count(
                row.get("position"),
                row.get("position_fp"),
                row.get("net_position"),
                row.get("net_position_fp"),
            )
            if pos is not None and pos != 0:
                out[ticker] = pos
        return out

    def get_resting_orders(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Open resting orders for duplicate-order guards."""
        data = self.get("/portfolio/orders", params={"status": "resting", "limit": limit})
        orders = data.get("orders") or []
        if not isinstance(orders, list):
            return []
        return [o for o in orders if isinstance(o, dict)]


def _parse_contract_count(*values: Any) -> int | None:
    for value in values:
        if value is None:
            continue
        try:
            n = int(float(str(value).strip()))
        except (TypeError, ValueError):
            continue
        return n
    return None


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value.strip())
    except ValueError:
        return None
