from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone

from nimbus_bot.core.config import NimbusSettings, load_settings, setup_logging
from nimbus_bot.core.exceptions import StationMappingError
from nimbus_bot.data.metar_client import METARClient, MetarObservation
from nimbus_bot.data.noaa_client import (
    HourlyForecastBundle,
    NOAAClient,
    skip_trade_for_temperature_buffer,
)
from nimbus_bot.data.station_map import StationRecord, load_station_map, lookup_station
from nimbus_bot.execution import (
    KalshiTickerClient,
    OrderManager,
    build_kalshi_client,
    format_yes_price_dollars,
    get_rest_top_of_book,
    new_client_order_id,
    submit_limit_buy_yes,
    submit_limit_sell_yes,
)
from nimbus_bot.execution.kalshi_raw import KalshiRawClient
from nimbus_bot.model.probability import (
    p_true_daily_high_threshold,
    p_true_daily_low_threshold,
)
from nimbus_bot.model.rules_parser import ParsedContract, parse_contract_from_market
from nimbus_bot.model.sizing import kelly_lite_contracts
from nimbus_bot.orchestrator.markets import WeatherMarket, discover_same_day_weather_markets

logger = logging.getLogger(__name__)

MIN_EDGE = 0.05


@dataclass(frozen=True, slots=True)
class OrchestratorConfig:
    poll_interval_s: float = 60.0
    min_edge: float = MIN_EDGE
    dry_run: bool = True


def load_orchestrator_config() -> OrchestratorConfig:
    poll = float(os.environ.get("NIMBUS_POLL_SECONDS", "60"))
    min_edge = float(os.environ.get("NIMBUS_MIN_EDGE", str(MIN_EDGE)))
    dry = os.environ.get("NIMBUS_DRY_RUN", "1").strip().lower() in {"1", "true", "yes"}
    return OrchestratorConfig(
        poll_interval_s=poll,
        min_edge=min_edge,
        dry_run=dry,
    )


@dataclass(slots=True)
class StationWeather:
    metar: MetarObservation
    forecast_high_f: float


class NimbusOrchestrator:
    """SDD orchestrator: discover → weather → model → compare → execute."""

    def __init__(
        self,
        settings: NimbusSettings,
        config: OrchestratorConfig,
    ) -> None:
        self._settings = settings
        self._config = config
        self._station_map = load_station_map()
        self._raw = KalshiRawClient(settings)
        self._sdk = build_kalshi_client(settings)
        self._orders = OrderManager(self._raw)
        self._metar = METARClient()
        self._noaa = NOAAClient()
        self._stream: KalshiTickerClient | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._ws_tickers: frozenset[str] = frozenset()

    async def run_once(self) -> None:
        """Single discover → model → trade cycle (for smoke tests)."""
        await self._cycle()

    async def run(self) -> None:
        setup_logging(self._settings.log_dir)
        mode = "DRY_RUN" if self._config.dry_run else "LIVE"
        logger.info(
            "Nimbus orchestrator starting (%s, poll=%ss, min_edge=%.2f)",
            mode,
            self._config.poll_interval_s,
            self._config.min_edge,
        )

        try:
            while True:
                try:
                    await self._cycle()
                except Exception:
                    logger.exception("Orchestrator cycle failed")
                await asyncio.sleep(self._config.poll_interval_s)
        finally:
            await self._stop_ws()

    async def _cycle(self) -> None:
        markets = await asyncio.to_thread(
            discover_same_day_weather_markets,
            self._raw,
            cache_ttl_s=max(30.0, self._config.poll_interval_s - 5.0),
        )
        if not markets:
            logger.info("No same-day open weather threshold markets found")
            await self._stop_ws()
            return

        tickers = [m.ticker for m in markets]
        await self._ensure_ws(tickers)

        stations = self._unique_stations(markets)
        weather = await self._fetch_weather(stations)
        balance_cents, positions, resting_buys = await asyncio.gather(
            asyncio.to_thread(self._raw.get_balance_cents),
            asyncio.to_thread(self._raw.get_yes_positions),
            asyncio.to_thread(self._orders.sync_resting_from_exchange),
        )
        cash = balance_cents / 100.0

        logger.info(
            "Cycle: %s markets, %s stations, cash=$%.2f, positions=%s, resting_buys=%s",
            len(markets),
            len(stations),
            cash,
            len(positions),
            len(resting_buys),
        )

        for market in markets:
            try:
                await self._process_market(
                    market, weather, positions, cash, resting_buys
                )
            except Exception:
                logger.exception("Market %s failed", market.ticker)

    async def _process_market(
        self,
        market: WeatherMarket,
        weather: dict[str, StationWeather],
        positions: dict[str, int],
        cash: float,
        resting_buys: set[str],
    ) -> None:
        rules = market.rules_primary
        if not rules.strip():
            try:
                detail = self._raw.get_market(market.ticker)
                rules = str(detail.get("rules_primary") or "")
            except Exception:
                logger.warning("Could not load rules for %s", market.ticker)
                return

        contract = parse_contract_from_market(
            rules_primary=rules,
            ticker=market.ticker,
            strike_type=market.strike_type,
            floor_strike=market.floor_strike,
        )
        if contract is None:
            logger.debug("Skip non-threshold market %s", market.ticker)
            return

        try:
            station = lookup_station(self._station_map, market.city_key)
        except StationMappingError:
            logger.warning("No station map for %s (%s)", market.ticker, market.city_key)
            return

        wx = weather.get(station.icao)
        if wx is None:
            logger.warning("Missing weather for %s", station.icao)
            return

        hours = _hours_to_close(market.close_time)
        p_true = _compute_p_true(
            contract=contract,
            current_f=wx.metar.temp_f,
            forecast_f=wx.forecast_high_f,
            hours_to_resolution=hours,
        )

        tob = self._top_of_book(market)
        if tob is None or tob.yes_ask is None:
            logger.debug("No YES ask for %s", market.ticker)
            return

        yes_ask = float(tob.yes_ask)
        edge = p_true - yes_ask
        held = positions.get(market.ticker, 0)

        logger.info(
            "%s | P=%.3f ask=%.4f edge=%.3f | METAR=%.1f fcst=%.1f thr=%.1f | pos=%s",
            market.ticker,
            p_true,
            yes_ask,
            edge,
            wx.metar.temp_f,
            wx.forecast_high_f,
            contract.threshold_f,
            held,
        )

        if held > 0 and edge < 0:
            await self._exit_yes(market.ticker, held, tob.yes_bid)
            return

        if skip_trade_for_temperature_buffer(wx.forecast_high_f, contract.threshold_f):
            logger.info("Skip %s: 3°F buffer (fcst=%.1f thr=%.1f)", market.ticker, wx.forecast_high_f, contract.threshold_f)
            return

        if edge <= self._config.min_edge:
            return

        if held > 0:
            return

        if market.ticker in resting_buys:
            logger.info("Skip %s: resting YES buy already open", market.ticker)
            return

        count = kelly_lite_contracts(edge, yes_ask, cash)
        if count < 1:
            return

        price_str = format_yes_price_dollars(yes_ask)
        if self._config.dry_run:
            logger.info(
                "DRY_RUN BUY %s x%s @ %s (edge=%.3f P=%.3f)",
                market.ticker,
                count,
                price_str,
                edge,
                p_true,
            )
            return

        cid = new_client_order_id()
        placed = await asyncio.to_thread(
            submit_limit_buy_yes,
            self._raw,
            ticker=market.ticker,
            yes_price_dollars=price_str,
            count=count,
            client_order_id=cid,
        )
        self._orders.record_placed(placed)
        logger.info(
            "BUY %s x%s @ %s order_id=%s",
            market.ticker,
            count,
            price_str,
            placed.order_id,
        )

    async def _exit_yes(self, ticker: str, held: int, yes_bid: float | None) -> None:
        if yes_bid is None or yes_bid <= 0:
            logger.warning("Cannot exit %s: no YES bid", ticker)
            return
        price_str = format_yes_price_dollars(yes_bid)
        count = min(held, 3)
        if self._config.dry_run:
            logger.info("DRY_RUN SELL %s x%s @ %s", ticker, count, price_str)
            return
        cid = new_client_order_id("nimbus-exit")
        placed = await asyncio.to_thread(
            submit_limit_sell_yes,
            self._raw,
            ticker=ticker,
            yes_price_dollars=price_str,
            count=count,
            client_order_id=cid,
        )
        self._orders.record_placed(placed)
        logger.info("SELL %s x%s @ %s order_id=%s", ticker, count, price_str, placed.order_id)

    def _top_of_book(self, market: WeatherMarket):
        if self._stream is not None:
            tob = self._stream.latest_top_of_book(market.ticker)
            if tob is not None and tob.yes_ask is not None:
                return tob
        raw = market.raw
        yb = _parse_price_field(raw.get("yes_bid_dollars"))
        ya = _parse_price_field(raw.get("yes_ask_dollars"))
        if yb is not None or ya is not None:
            from nimbus_bot.execution.kalshi_rest import TopOfBook

            return TopOfBook(yes_bid=yb, yes_ask=ya)
        try:
            return get_rest_top_of_book(self._sdk, market.ticker)
        except Exception:
            return None

    def _unique_stations(self, markets: list[WeatherMarket]) -> dict[str, StationRecord]:
        out: dict[str, StationRecord] = {}
        for m in markets:
            try:
                st = lookup_station(self._station_map, m.city_key)
            except StationMappingError:
                continue
            out[st.icao] = st
        return out

    async def _fetch_weather(
        self, stations: dict[str, StationRecord]
    ) -> dict[str, StationWeather]:
        async def one(st: StationRecord) -> tuple[str, StationWeather]:
            metar, bundle = await asyncio.gather(
                asyncio.to_thread(self._metar.fetch_latest_observation, st.icao),
                asyncio.to_thread(self._noaa.fetch_hourly_forecast, st.lat, st.lon),
            )
            today = datetime.now(timezone.utc).date()
            fcst = _forecast_high_for_date(bundle, today)
            if fcst is None:
                fcst = max((p.temperature_f for p in bundle.periods), default=metar.temp_f)
            return st.icao, StationWeather(metar=metar, forecast_high_f=fcst)

        pairs = await asyncio.gather(
            *[one(st) for st in stations.values()],
            return_exceptions=True,
        )
        out: dict[str, StationWeather] = {}
        for item in pairs:
            if isinstance(item, Exception):
                logger.warning("Weather fetch failed: %s", item)
                continue
            icao, wx = item
            out[icao] = wx
        return out

    async def _ensure_ws(self, tickers: list[str]) -> None:
        key = frozenset(tickers)
        if key == self._ws_tickers and self._ws_task is not None and not self._ws_task.done():
            return
        await self._stop_ws()
        self._stream = KalshiTickerClient(self._settings, market_tickers=tickers)
        self._ws_tickers = key
        self._ws_task = asyncio.create_task(self._stream.run(), name="kalshi-ws")

    async def _stop_ws(self) -> None:
        if self._ws_task is not None:
            self._ws_task.cancel()
            try:
                await self._ws_task
            except asyncio.CancelledError:
                pass
            self._ws_task = None
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self._ws_tickers = frozenset()


def _compute_p_true(
    *,
    contract: ParsedContract,
    current_f: float,
    forecast_f: float,
    hours_to_resolution: float,
) -> float:
    if contract.stat_kind == "low":
        return p_true_daily_low_threshold(
            current_temp_f=current_f,
            forecast_low_f=forecast_f,
            threshold_f=contract.threshold_f,
            strict_below=not contract.strict_above,
            hours_to_resolution=hours_to_resolution,
        )
    return p_true_daily_high_threshold(
        current_temp_f=current_f,
        forecast_high_f=forecast_f,
        threshold_f=contract.threshold_f,
        strict_above=contract.strict_above,
        hours_to_resolution=hours_to_resolution,
    )


def _forecast_high_for_date(bundle: HourlyForecastBundle, target: date) -> float | None:
    temps: list[float] = []
    for p in bundle.periods:
        try:
            dt = datetime.fromisoformat(p.start_time_iso.replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.date() == target:
            temps.append(p.temperature_f)
    if not temps:
        return None
    return max(temps)


def _hours_to_close(close_time: datetime) -> float:
    now = datetime.now(timezone.utc)
    return max(0.0, (close_time - now).total_seconds() / 3600.0)


def _parse_price_field(value: object) -> float | None:
    if value is None:
        return None
    try:
        return round(float(str(value).strip()), 4)
    except ValueError:
        return None


async def run_orchestrator() -> None:
    settings = load_settings()
    config = load_orchestrator_config()
    orch = NimbusOrchestrator(settings, config)
    await orch.run()
