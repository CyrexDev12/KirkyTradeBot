"""Schedule and publish the NFL parlay board without running a trading desk."""

import asyncio
from contextlib import suppress
from datetime import datetime, timezone
import json
import logging
import os
import signal

from ..data import schedule_rows, schedules
from .inputs import TRADING_DIR
from .parlay import ParlayPublisher
from .store import Store


logger = logging.getLogger(__name__)
POLL_SECONDS = 60
HEARTBEAT_SECONDS = 15
HEALTH_PATH = TRADING_DIR / "parlay.health.json"


def _publish(publisher):
    publisher.tick(schedule_rows(schedules()), datetime.now(timezone.utc))


async def serve():
    store = Store(os.getenv("NFL_PAPER_DB", str(TRADING_DIR / "paper_trading.sqlite3")))
    publisher = ParlayPublisher(store)
    HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    state = {"last_check": None, "last_error": None}

    async def heartbeat():
        temporary = HEALTH_PATH.with_suffix(".tmp")
        while not stop.is_set():
            state["last_heartbeat"] = datetime.now(timezone.utc).isoformat()
            temporary.write_text(json.dumps(state), encoding="utf-8")
            temporary.replace(HEALTH_PATH)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), HEARTBEAT_SECONDS)

    async def publish():
        while not stop.is_set():
            try:
                await asyncio.to_thread(_publish, publisher)
            except Exception as exc:
                state["last_error"] = type(exc).__name__
                logger.exception("NFL parlay board check failed")
            else:
                state["last_error"] = None
            state["last_check"] = datetime.now(timezone.utc).isoformat()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_SECONDS)

    await asyncio.gather(heartbeat(), publish())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())
