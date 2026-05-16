"""
Project Nimbus orchestrator (skeleton).

Loads configuration and logging, then runs the main asyncio loop. Full market
discovery, NOAA/METAR ingestion, and execution wiring are completed in later
iterations per the SDD.
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from nimbus_bot.core.config import load_settings, setup_logging

logger = logging.getLogger(__name__)


async def _async_main(markets: list[str]) -> None:
    settings = load_settings()
    setup_logging(settings.log_dir)

    from nimbus_bot.execution import build_kalshi_client, KalshiTickerClient

    client = build_kalshi_client(settings)
    stream = KalshiTickerClient(settings, market_tickers=markets)

    async def _log_ticker(event: dict) -> None:
        if event.get("type") == "ticker":
            msg = event.get("msg") or {}
            logger.debug("ticker %s", msg.get("market_ticker"))

    await stream.run(on_message=_log_ticker)


def main() -> None:
    parser = argparse.ArgumentParser(description="Nimbus Kalshi weather bot")
    parser.add_argument(
        "markets",
        nargs="*",
        help="Market tickers to stream on the WebSocket (demo: pass at least one)",
    )
    args = parser.parse_args()

    if not args.markets:
        raise SystemExit(
            "Provide at least one market ticker, e.g.:\n"
            "  python -m nimbus_bot.main KXHIGHCHI-25MAY12-T72\n"
            "(Or extend this entrypoint once the orchestrator discovers tickers.)"
        )

    asyncio.run(_async_main(list(args.markets)))


if __name__ == "__main__":
    main()
