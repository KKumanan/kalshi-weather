from __future__ import annotations

import json
import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Mapping, MutableMapping, Sequence

import requests
from requests import Response
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from nimbus_bot.core.exceptions import (
    NOAAConnectionError,
    NOAAError,
    NOAAHTTPError,
    NOAATimeoutError,
    NOAAValidationError,
)

logger = logging.getLogger(__name__)

POINTS_URL = "https://api.weather.gov/points/{lat:.4f},{lon:.4f}"

# api.weather.gov requires a descriptive User-Agent with contact info.
DEFAULT_USER_AGENT = (
    "NimbusKalshiBot/0.1 (+https://github.com/weather-trading; ops@example.com)"
)

# SDD rule 3: 3°F buffer — forecast too close to strike is treated as non-actionable.
TEMPERATURE_BUFFER_F = 3.0


def skip_trade_for_temperature_buffer(
    forecast_temp_f: float,
    contract_threshold_f: float,
    *,
    buffer_f: float = TEMPERATURE_BUFFER_F,
) -> bool:
    """
    Return True when the trade must be skipped per the 3°F buffer rule.

    If the gridpoint forecast is within ``buffer_f`` degrees (inclusive) of the
    Kalshi contract threshold, the edge is treated as a coin flip and must not
    be traded.
    """
    return abs(float(forecast_temp_f) - float(contract_threshold_f)) <= float(
        buffer_f
    )


@dataclass(frozen=True, slots=True)
class HourlyForecastPeriod:
    """Single hourly period from api.weather.gov gridpoint hourly JSON."""

    number: int
    name: str
    start_time_iso: str
    end_time_iso: str
    temperature_f: float
    short_forecast: str


@dataclass(frozen=True, slots=True)
class HourlyForecastBundle:
    """Full hourly payload plus metadata for downstream probability models."""

    grid_id: str
    grid_x: int
    grid_y: int
    forecast_office: str
    update_time_iso: str | None
    periods: tuple[HourlyForecastPeriod, ...]


class NOAAClient:
    """
    Strictly validated client for api.weather.gov points + hourly forecast.

    NOAA frequently drops connections; this client uses connection pooling,
    urllib3 retries, and an additional backoff layer for status 429/5xx.
    """

    def __init__(
        self,
        *,
        session: requests.Session | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_s: tuple[float, float] = (5.0, 30.0),
        max_attempts: int = 5,
        base_backoff_s: float = 0.75,
        max_backoff_s: float = 8.0,
    ) -> None:
        self._owns_session = session is None
        self._session = session or _build_session(user_agent=user_agent)
        self._timeout_s = timeout_s
        self._max_attempts = max_attempts
        self._base_backoff_s = base_backoff_s
        self._max_backoff_s = max_backoff_s

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    def __enter__(self) -> NOAAClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def fetch_points_document(self, lat: float, lon: float) -> Mapping[str, Any]:
        """GET /points/{lat},{lon} and return the decoded GeoJSON object."""
        return self._request_json("GET", POINTS_URL.format(lat=lat, lon=lon))

    def fetch_hourly_forecast(self, lat: float, lon: float) -> HourlyForecastBundle:
        points = self.fetch_points_document(lat, lon)
        props = _require_mapping(points, "properties", context="points response")
        hourly_url = _require_str(
            props, "forecastHourly", context="points.properties"
        )
        hourly = self._request_json("GET", hourly_url)
        return _parse_hourly_bundle(hourly, points_meta=points)

    def _request_json(self, method: str, url: str) -> Mapping[str, Any]:
        last_error: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                resp = self._session.request(
                    method,
                    url,
                    timeout=self._timeout_s,
                    headers={"Accept": "application/geo+json"},
                )
            except requests.Timeout as exc:
                last_error = exc
                logger.warning("NOAA timeout %s attempt %s/%s", url, attempt, self._max_attempts)
                if attempt >= self._max_attempts:
                    raise NOAATimeoutError(f"NOAA request timed out after {attempt} attempts: {url}") from exc
            except requests.ConnectionError as exc:
                last_error = exc
                logger.warning(
                    "NOAA connection error %s attempt %s/%s: %s",
                    url,
                    attempt,
                    self._max_attempts,
                    exc,
                )
                if attempt >= self._max_attempts:
                    raise NOAAConnectionError(
                        f"NOAA connection failed after {attempt} attempts: {url}"
                    ) from exc
            else:
                if resp.status_code == 200:
                    return _decode_json_response(resp, url)
                if _should_retry_status(resp.status_code):
                    body = _safe_response_text(resp)
                    logger.warning(
                        "NOAA retryable HTTP %s for %s (attempt %s/%s): %s",
                        resp.status_code,
                        url,
                        attempt,
                        self._max_attempts,
                        body[:500],
                    )
                    last_error = NOAAHTTPError(
                        f"HTTP {resp.status_code} from NOAA: {url}",
                        status_code=resp.status_code,
                        body=body,
                    )
                else:
                    body = _safe_response_text(resp)
                    raise NOAAHTTPError(
                        f"HTTP {resp.status_code} from NOAA: {url}",
                        status_code=resp.status_code,
                        body=body,
                    )

            self._sleep_backoff(attempt)

        assert last_error is not None
        if isinstance(last_error, NOAAError):
            raise last_error
        raise NOAAConnectionError(f"NOAA request failed for {url}") from last_error

    def _sleep_backoff(self, attempt: int) -> None:
        exp = min(
            self._max_backoff_s,
            self._base_backoff_s * (2 ** (attempt - 1)),
        )
        jitter = random.uniform(0.0, 0.25 * exp)
        time.sleep(exp + jitter)


def _build_session(*, user_agent: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": user_agent,
            "Accept": "application/geo+json, application/json",
        }
    )
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.6,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _should_retry_status(code: int) -> bool:
    if code == 429:
        return True
    if 500 <= code <= 599:
        return True
    return False


def _safe_response_text(resp: Response) -> str:
    try:
        return resp.text or ""
    except Exception:  # noqa: BLE001 — best-effort logging only
        return ""


def _decode_json_response(resp: Response, url: str) -> Mapping[str, Any]:
    try:
        data = resp.json()
    except json.JSONDecodeError as exc:
        raise NOAAValidationError(f"Invalid JSON from NOAA: {url}") from exc
    if not isinstance(data, Mapping):
        raise NOAAValidationError(f"Expected JSON object from NOAA: {url}")
    return data


def _parse_hourly_bundle(
    hourly: Mapping[str, Any],
    *,
    points_meta: Mapping[str, Any],
) -> HourlyForecastBundle:
    props = _require_mapping(hourly, "properties", context="hourly forecast response")
    periods_raw = props.get("periods")
    if not isinstance(periods_raw, Sequence):
        raise NOAAValidationError("hourly.properties.periods must be a list")

    grid_id, grid_x, grid_y, office = _extract_grid_metadata(points_meta)
    update_time = props.get("updateTime")
    update_time_iso = update_time if isinstance(update_time, str) else None

    periods: list[HourlyForecastPeriod] = []
    for idx, item in enumerate(periods_raw):
        if not isinstance(item, Mapping):
            raise NOAAValidationError(f"hourly period[{idx}] must be an object")
        periods.append(_parse_hourly_period(item, index=idx))

    return HourlyForecastBundle(
        grid_id=grid_id,
        grid_x=grid_x,
        grid_y=grid_y,
        forecast_office=office,
        update_time_iso=update_time_iso,
        periods=tuple(periods),
    )


def _extract_grid_metadata(points: Mapping[str, Any]) -> tuple[str, int, int, str]:
    props = _require_mapping(points, "properties", context="points response")
    grid_id = _require_str(props, "gridId", context="points.properties")
    grid_x = _require_int(props, "gridX", context="points.properties")
    grid_y = _require_int(props, "gridY", context="points.properties")
    office = _require_str(props, "cwa", context="points.properties")
    return grid_id, grid_x, grid_y, office


def _parse_hourly_period(raw: Mapping[str, Any], *, index: int) -> HourlyForecastPeriod:
    number = _require_int(raw, "number", context=f"period[{index}]")
    name_val = raw.get("name")
    name = name_val.strip() if isinstance(name_val, str) else ""
    start = _require_str(raw, "startTime", context=f"period[{index}]")
    end = _require_str(raw, "endTime", context=f"period[{index}]")
    short = raw.get("shortForecast")
    short_forecast = short if isinstance(short, str) else ""

    temp = raw.get("temperature")
    if not isinstance(temp, (int, float)):
        raise NOAAValidationError(f"period[{index}].temperature missing or invalid")

    unit = raw.get("temperatureUnit")
    temp_f = float(temp)
    if isinstance(unit, str) and unit.upper() == "C":
        temp_f = _celsius_to_fahrenheit(temp_f)

    return HourlyForecastPeriod(
        number=number,
        name=name,
        start_time_iso=start,
        end_time_iso=end,
        temperature_f=temp_f,
        short_forecast=short_forecast,
    )


def _celsius_to_fahrenheit(c: float) -> float:
    return (c * 9.0 / 5.0) + 32.0


def _require_mapping(
    obj: Mapping[str, Any], key: str, *, context: str
) -> MutableMapping[str, Any]:
    val = obj.get(key)
    if not isinstance(val, Mapping):
        raise NOAAValidationError(f"{context}: missing or invalid '{key}'")
    return dict(val)


def _require_str(obj: Mapping[str, Any], key: str, *, context: str) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or not val.strip():
        raise NOAAValidationError(f"{context}: missing or invalid '{key}'")
    return val


def _require_int(obj: Mapping[str, Any], key: str, *, context: str) -> int:
    val = obj.get(key)
    if isinstance(val, bool):
        raise NOAAValidationError(f"{context}: '{key}' must be int")
    if isinstance(val, int):
        return val
    if isinstance(val, float) and val.is_integer():
        return int(val)
    raise NOAAValidationError(f"{context}: missing or invalid '{key}'")


def resolve_hourly_forecast_url(lat: float, lon: float) -> str:
    """
    Perform the points lookup and return the ``forecastHourly`` URL only.

    Useful when splitting the points and hourly fetches across async tasks.
    """
    with NOAAClient() as client:
        points = client.fetch_points_document(lat, lon)
    props = _require_mapping(points, "properties", context="points response")
    return _require_str(props, "forecastHourly", context="points.properties")
