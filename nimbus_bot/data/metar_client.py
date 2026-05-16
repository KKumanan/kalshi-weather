from __future__ import annotations

import logging
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import requests
from metar.Metar import Metar, ParserError as MetarParserError
from requests import Response
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from nimbus_bot.core.exceptions import (
    METARConnectionError,
    METARError,
    METARHTTPError,
    METARTimeoutError,
    METARValidationError,
)

logger = logging.getLogger(__name__)

METAR_STATION_URL = (
    "https://tgftp.nws.noaa.gov/data/observations/metar/stations/{icao}.TXT"
)

DEFAULT_USER_AGENT = (
    "NimbusKalshiBot/0.1 (+https://github.com/weather-trading; ops@example.com)"
)

_ICAO_RE = re.compile(r"^[A-Z]{4}$")


@dataclass(frozen=True, slots=True)
class MetarObservation:
    """Latest decoded observation from a station METAR file."""

    icao: str
    observation_time_utc: datetime | None
    temp_f: float
    dewpoint_f: float | None
    raw_metar: str


class METARClient:
    """
    Fetch and decode METAR from NOAA tgftp (public HTTP).

    Uses the same station files Kalshi-style ASOS feeds rely on; includes
    retries because NWS edge endpoints occasionally reset connections.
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

    def __enter__(self) -> METARClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def fetch_latest_observation(self, icao: str) -> MetarObservation:
        code = normalize_icao(icao)
        url = METAR_STATION_URL.format(icao=code)
        body = self._request_text("GET", url)
        metar_line = _extract_metar_line(body, station=code)
        return _decode_metar(metar_line, icao=code)

    def _request_text(self, method: str, url: str) -> str:
        last_error: Exception | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                resp = self._session.request(
                    method,
                    url,
                    timeout=self._timeout_s,
                    headers={"Accept": "text/plain, */*"},
                )
            except requests.Timeout as exc:
                last_error = exc
                logger.warning(
                    "METAR timeout %s attempt %s/%s", url, attempt, self._max_attempts
                )
                if attempt >= self._max_attempts:
                    raise METARTimeoutError(
                        f"METAR request timed out after {attempt} attempts: {url}"
                    ) from exc
            except requests.ConnectionError as exc:
                last_error = exc
                logger.warning(
                    "METAR connection error %s attempt %s/%s: %s",
                    url,
                    attempt,
                    self._max_attempts,
                    exc,
                )
                if attempt >= self._max_attempts:
                    raise METARConnectionError(
                        f"METAR connection failed after {attempt} attempts: {url}"
                    ) from exc
            else:
                if resp.status_code == 200:
                    return _decode_text_body(resp, url)
                if resp.status_code == 404:
                    body = _safe_response_text(resp)
                    raise METARValidationError(
                        f"No METAR file for station (HTTP 404): {url}. Body: {body[:200]!r}"
                    )
                if _should_retry_status(resp.status_code):
                    body = _safe_response_text(resp)
                    logger.warning(
                        "METAR retryable HTTP %s for %s (attempt %s/%s): %s",
                        resp.status_code,
                        url,
                        attempt,
                        self._max_attempts,
                        body[:500],
                    )
                    last_error = METARHTTPError(
                        f"HTTP {resp.status_code} from METAR endpoint: {url}",
                        status_code=resp.status_code,
                        body=body,
                    )
                else:
                    body = _safe_response_text(resp)
                    raise METARHTTPError(
                        f"HTTP {resp.status_code} from METAR endpoint: {url}",
                        status_code=resp.status_code,
                        body=body,
                    )

            self._sleep_backoff(attempt)

        assert last_error is not None
        if isinstance(last_error, METARError):
            raise last_error
        raise METARConnectionError(f"METAR request failed for {url}") from last_error

    def _sleep_backoff(self, attempt: int) -> None:
        exp = min(
            self._max_backoff_s,
            self._base_backoff_s * (2 ** (attempt - 1)),
        )
        jitter = random.uniform(0.0, 0.25 * exp)
        time.sleep(exp + jitter)


def normalize_icao(icao: str) -> str:
    code = icao.strip().upper()
    if not _ICAO_RE.match(code):
        raise METARValidationError(
            f"Invalid ICAO code {icao!r} (expected 4 letters, got {code!r})"
        )
    return code


def _decode_text_body(resp: Response, url: str) -> str:
    resp.encoding = resp.encoding or "utf-8"
    text = resp.text
    if text is None or not str(text).strip():
        raise METARValidationError(f"Empty METAR response body: {url}")
    return str(text)


def _safe_response_text(resp: Response) -> str:
    try:
        return resp.text or ""
    except Exception:  # noqa: BLE001
        return ""


def _should_retry_status(code: int) -> bool:
    if code == 429:
        return True
    if 500 <= code <= 599:
        return True
    return False


def _extract_metar_line(body: str, *, station: str) -> str:
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    if not lines:
        raise METARValidationError(f"No non-empty lines in METAR file for {station}")

    candidates = [ln for ln in lines if ln.upper().startswith(station.upper() + " ")]
    line = candidates[-1] if candidates else lines[-1]

    if line.endswith("$"):
        line = line[:-1].strip()

    if not line:
        raise METARValidationError(f"METAR line empty after cleanup for {station}")
    return line


def _decode_metar(line: str, *, icao: str) -> MetarObservation:
    try:
        obs = Metar(line)
    except MetarParserError as exc:
        raise METARValidationError(
            f"Failed to parse METAR for {icao}: {line!r}"
        ) from exc

    if obs.temp is None:
        raise METARValidationError(f"METAR for {icao} has no temperature: {line!r}")

    try:
        temp_f = round(float(obs.temp.value("F")), 2)
    except (AttributeError, TypeError, ValueError) as exc:
        raise METARValidationError(
            f"METAR temperature not convertible to °F for {icao}: {line!r}"
        ) from exc

    dew_f: float | None = None
    if obs.dewpt is not None:
        try:
            dew_f = round(float(obs.dewpt.value("F")), 2)
        except (AttributeError, TypeError, ValueError):
            dew_f = None

    t = obs.time
    if isinstance(t, datetime):
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        obs_time = t.astimezone(timezone.utc)
    else:
        obs_time = None

    return MetarObservation(
        icao=icao,
        observation_time_utc=obs_time,
        temp_f=temp_f,
        dewpoint_f=dew_f,
        raw_metar=line,
    )


def _build_session(*, user_agent: str) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": user_agent})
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
