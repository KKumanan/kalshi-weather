from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from nimbus_bot.core.exceptions import StationMappingError

_ICAO_RE = re.compile(r"^[A-Z]{4}$")


@dataclass(frozen=True, slots=True)
class StationRecord:
    """ASOS/airport station aligned with Kalshi resolution geography."""

    icao: str
    lat: float
    lon: float


def default_station_map_path() -> Path:
    return Path(__file__).resolve().parent / "station_map.json"


def normalize_market_key(kalshi_key: str) -> str:
    """Normalize Kalshi map keys to match ``station_map.json`` entries."""
    return kalshi_key.strip().upper().replace(" ", "_").replace("-", "_")


def load_station_map(path: Path | None = None) -> dict[str, StationRecord]:
    """
    Load and validate ``station_map.json``.

    Keys must be non-empty strings; each value must provide ``icao``, ``lat``,
    and ``lon`` with sane bounds.
    """
    p = path or default_station_map_path()
    try:
        raw_text = p.read_text(encoding="utf-8")
    except OSError as exc:
        raise StationMappingError(f"Cannot read station map file: {p}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise StationMappingError(f"Invalid JSON in station map: {p}") from exc

    if not isinstance(data, Mapping):
        raise StationMappingError("Station map root must be a JSON object")

    out: dict[str, StationRecord] = {}
    for key, val in data.items():
        if not isinstance(key, str) or not key.strip():
            raise StationMappingError("Station map keys must be non-empty strings")
        if not isinstance(val, Mapping):
            raise StationMappingError(f"Station map entry for {key!r} must be an object")

        icao = _require_str_field(val, "icao", key)
        lat = _require_float_field(val, "lat", key)
        lon = _require_float_field(val, "lon", key)

        icao_u = icao.strip().upper()
        if not _ICAO_RE.match(icao_u):
            raise StationMappingError(
                f"Invalid ICAO for market key {key!r}: {icao_u!r} (expected 4 letters)"
            )
        if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            raise StationMappingError(
                f"Invalid lat/lon for market key {key!r}: lat={lat}, lon={lon}"
            )

        nk = normalize_market_key(key)
        if nk in out and out[nk].icao != icao_u:
            raise StationMappingError(f"Duplicate normalized market key: {nk!r}")
        out[nk] = StationRecord(icao=icao_u, lat=float(lat), lon=float(lon))

    return out


def lookup_station(station_map: Mapping[str, StationRecord], kalshi_key: str) -> StationRecord:
    """Return the station row for a Kalshi market identifier or raise."""
    nk = normalize_market_key(kalshi_key)
    try:
        return station_map[nk]
    except KeyError as exc:
        raise StationMappingError(
            f"No station mapping for market key {kalshi_key!r} (normalized {nk!r})"
        ) from exc


def _require_str_field(obj: Mapping[str, Any], field: str, market_key: str) -> str:
    v = obj.get(field)
    if not isinstance(v, str) or not v.strip():
        raise StationMappingError(
            f"Station map entry {market_key!r} missing or invalid string {field!r}"
        )
    return v


def _require_float_field(obj: Mapping[str, Any], field: str, market_key: str) -> float:
    v = obj.get(field)
    if isinstance(v, bool):
        raise StationMappingError(
            f"Station map entry {market_key!r} has invalid numeric {field!r}"
        )
    if isinstance(v, (int, float)):
        return float(v)
    raise StationMappingError(
        f"Station map entry {market_key!r} missing or invalid numeric {field!r}"
    )
