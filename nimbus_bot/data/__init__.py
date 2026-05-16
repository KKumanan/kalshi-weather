"""Weather and station data ingestion."""

from nimbus_bot.data.metar_client import METARClient, MetarObservation, normalize_icao
from nimbus_bot.data.noaa_client import (
    NOAAClient,
    HourlyForecastBundle,
    HourlyForecastPeriod,
    skip_trade_for_temperature_buffer,
)
from nimbus_bot.data.station_map import (
    StationRecord,
    default_station_map_path,
    load_station_map,
    lookup_station,
    normalize_market_key,
)

__all__ = [
    "METARClient",
    "MetarObservation",
    "NOAAClient",
    "HourlyForecastBundle",
    "HourlyForecastPeriod",
    "StationRecord",
    "default_station_map_path",
    "load_station_map",
    "lookup_station",
    "normalize_icao",
    "normalize_market_key",
    "skip_trade_for_temperature_buffer",
]
