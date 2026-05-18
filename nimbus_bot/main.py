"""
Project Nimbus — Kalshi weather arbitrage orchestrator.
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from nimbus_bot.orchestrator.engine import run_orchestrator

logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Nimbus Kalshi weather bot")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single cycle then exit (default: loop forever)",
    )
    args = parser.parse_args()

    if args.once:
        asyncio.run(_run_once())
    else:
        asyncio.run(run_orchestrator())


async def _run_once() -> None:
    from nimbus_bot.core.config import load_settings, setup_logging
    from nimbus_bot.orchestrator.engine import NimbusOrchestrator, load_orchestrator_config

    settings = load_settings()
    setup_logging(settings.log_dir)
    orch = NimbusOrchestrator(settings, load_orchestrator_config())
    await orch.run_once()
    await orch._stop_ws()  # noqa: SLF001


if __name__ == "__main__":
    main()
