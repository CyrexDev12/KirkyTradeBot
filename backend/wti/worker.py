"""PAPER_ONLY energy desk worker: one shared read-only data feed, five model accounts.

Every 5 seconds it reads the windows, books and settlement prices once, updates the news
calendar and shock detector, then lets each model's own Worker price, enter, exit and settle
on that same data. Run: ``python -m backend.wti.worker`` (crude, ``data/wti``) or
``python -m backend.natgas.worker`` (natural gas, ``data/natgas``).
"""
from __future__ import annotations

import asyncio
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from functools import partial
import json
import logging
import signal as os_signal
import sqlite3
import time

import httpx

from ..trading.venue import BASE, ReadOnlyVenueClient, public_request_scope
from ..updown.feed import Feed
from ..updown.model import sigma_per_second
from ..updown.store import Store
from ..updown.worker import ERRORS, Worker
from . import Rules
from .commodity import WTI, Commodity
from .events import Calendar, Detector, front_month_expiry
from .models import MODEL_INFO, ModelSet
from .oil_d_shadow_inputs import ShadowInputs, publish_shadow_inputs

from .oil_d_scalp_data import ScalpData

logger = logging.getLogger(__name__)
ANNOUNCE_AHEAD = 1800  # announce scheduled high/medium releases 30 minutes ahead


class SharedFeed:
    """Wraps a Feed so N model workers share each read within a tick (2-second cache)."""

    def __init__(self, feed, clock=time.time, ttl=2.0, capture=None, *, on_seconds=None):
        self.feed, self.clock, self.ttl, self._cache = feed, clock, ttl, {}
        self.capture = capture
        self.on_seconds = on_seconds

    async def _get(self, key, call, *, requested_after=None, signal_input=False, on_fetch=None):
        hit = self._cache.get(key)
        if hit and self.clock() - hit[0] < self.ttl and (requested_after is None or hit[2] >= requested_after):
            if isinstance(hit[1], Exception):
                raise hit[1]
            return hit[1]
        requested_at = self.clock()
        try:
            scope = public_request_scope("wti_signal") if self.capture and signal_input else nullcontext()
            with scope:
                value = await call()
        except ERRORS as exc:
            self._cache[key] = (self.clock(), exc, requested_at)
            raise
        received_at = self.clock()
        self._cache[key] = (received_at, value, requested_at)
        if len(self._cache) > 500:
            cutoff = self.clock() - 60
            self._cache = {k: v for k, v in self._cache.items() if v[0] >= cutoff}
        if on_fetch is not None:
            await on_fetch(value, received_at)
        return value

    async def window(self, product, start):
        window = await self._get(("window", product.key, start), lambda: self.feed.window(product, start),
                                 signal_input=product.key == "wti-15m")
        if self.capture:
            self.capture.window(window)
        return window

    async def settlement(self, product, start):
        async def fetch():
            result = await self.feed.settlement(product, start)
            if self.capture and product.key == "wti-15m":
                self.capture.settlement(result)
            return result
        return await self._get(("settle", product.key, start), fetch)

    async def book(self, slug):
        return await self._get(("book", slug), lambda: self.feed.book(slug), signal_input="-wti-updown-15m-" in slug)

    async def execution_book(self, slug, ready_at):
        return await self._get(("book", slug), lambda: self.feed.book(slug), requested_after=ready_at,
                               signal_input="-wti-updown-15m-" in slug)

    async def seconds(self, ids, lookback=120):
        return await self._get(("s", tuple(ids), lookback), lambda: self.feed.seconds(ids, lookback),
                               signal_input=True, on_fetch=self.on_seconds)

    async def minutes(self, ids, lookback=7200):
        return await self._get(("m", tuple(ids), lookback), lambda: self.feed.minutes(ids, lookback), signal_input=True)

    async def coinbase(self, product_id):
        raise ValueError("no Coinbase market for this product")


class InfoLog:
    """What the desk noticed: detected shocks/switches and announced releases (for Discord)."""

    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS info (id INTEGER PRIMARY KEY, at REAL NOT NULL,
                          kind TEXT NOT NULL, name TEXT NOT NULL, impact TEXT, key TEXT UNIQUE)""")

    def add(self, at, kind, name, impact, key):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO info(at,kind,name,impact,key) VALUES(?,?,?,?,?)",
                       (at, kind, name, impact, key))

    def since(self, after_id=0, limit=50):
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id,at,kind,name,impact FROM info WHERE id>? ORDER BY id LIMIT ?",
                              (after_id, limit)).fetchall()
            latest = db.execute("SELECT coalesce(max(id),0) FROM info").fetchone()[0]
        return {"events": [{"id": r[0], "at": datetime.fromtimestamp(r[1], timezone.utc).isoformat(), "kind": r[2],
                            "name": r[3], "impact": r[4]} for r in rows], "latest_id": latest}

    def recent(self, since):
        with closing(sqlite3.connect(self.path)) as db:
            return [{"at": datetime.fromtimestamp(r[0], timezone.utc).isoformat(), "kind": r[1], "name": r[2],
                     "impact": r[3]} for r in db.execute(
                "SELECT at,kind,name,impact FROM info WHERE at>=? AND kind='detected' ORDER BY at DESC", (since,))]


class Desk:
    def __init__(self, feed, settings=None, models=None, directory=None, clock=time.time, calendar=None,
                 commodity: Commodity = WTI, capture=None):
        self.commodity = commodity
        self.directory = directory or commodity.directory()
        self.clock, self.settings = clock, settings or commodity.settings()
        models = models or commodity.models()
        self._share_wti_inputs = any(product.key == "wti-15m" for product in self.settings.products)
        self.feed = SharedFeed(feed, clock, capture=capture,
                               on_seconds=self._record_scalp_reference if self._share_wti_inputs else None)
        self.calendar = calendar or Calendar(self.directory / "events.json", commodity.recurring, commodity.jumps)
        self.detector = Detector(roll_jump=commodity.roll_jump)
        self.info = InfoLog(self.directory / "info.sqlite3")
        self.rules = Rules.for_commodity(commodity, self.calendar, self.detector)
        self.modelset = ModelSet(self.calendar, self.detector)
        self._last_wti_inputs = None
        self._scalp_data = None
        self.workers = {}
        for model_id in models:
            if model_id not in MODEL_INFO:
                raise ValueError(f"Unknown {commodity.name} model {model_id!r}; choose from {', '.join(MODEL_INFO)}")
            store = Store(self.directory / "models" / model_id / "paper.sqlite3")
            self.workers[model_id] = Worker(store, self.feed, commodity.model_settings(model_id, self.settings),
                                            clock=clock,
                                            fair_fn=self.modelset.fair_fn(model_id), gate=self.rules.gate,
                                            pre_exit=self.rules.pre_exit, halt_key=commodity.short.lower(),
                                            on_intent=partial(capture.intent, model_id) if capture else None,
                                            tag={"model": model_id, "model_name": MODEL_INFO[model_id][0],
                                                 "commodity": commodity.key})
        self.errors = {}

    async def _record_scalp_reference(self, series, available_at):
        seconds = series.get("wti")
        if not seconds:
            return
        try:
            if self._scalp_data is None:
                self._scalp_data = await asyncio.to_thread(ScalpData, self.directory)
            await asyncio.to_thread(self._scalp_data.record_reference, seconds, available_at)
        except (OSError, ValueError, sqlite3.Error) as exc:
            if "scalp_reference" not in self.errors:
                logger.warning("Could not record Oil D scalp reference history", exc_info=True)
            self.errors["scalp_reference"] = f"{type(exc).__name__}: {exc}"[:200]
        else:
            self.errors.pop("scalp_reference", None)

    async def watch(self):
        """Update the detector and the info log before the models trade."""
        now = self.clock()
        ids = list(dict.fromkeys(p.index_id for p in self.settings.products))
        try:
            seconds = (await self.feed.seconds(ids)).get(self.commodity.key) or []
            minutes = (await self.feed.minutes(ids)).get(self.commodity.key) or []
            sigma = sigma_per_second([c for _, c in minutes[-121:]]) if len(minutes) > 31 else None
        except ERRORS as exc:
            self.errors["watch"] = f"{type(exc).__name__}: {exc}"[:200]
            return
        self.errors.pop("watch", None)
        for event in self.detector.update(seconds, sigma, self.calendar):
            self.info.add(event.at, "detected", event.name, event.impact, f"detected:{int(event.at)}:{event.name[:20]}")
        if self._share_wti_inputs and seconds and len(minutes) >= 31:
            index_at, index_price = seconds[-1]
            reference = (index_at, index_price, tuple(price for _, price in minutes[-121:]),
                         self.detector.last_shock(), self.detector.last_roll())
            if reference != self._last_wti_inputs:
                try:
                    await asyncio.to_thread(publish_shadow_inputs, self.directory, ShadowInputs(self.clock(), *reference))
                except (OSError, ValueError):
                    logger.warning("Could not publish Oil D shadow reference inputs.", exc_info=True)
                else:
                    self._last_wti_inputs = reference
        for event in self.calendar.between(now, now + ANNOUNCE_AHEAD):
            if event.impact != "low":
                self.info.add(event.at, "scheduled", event.name, event.impact, f"scheduled:{int(event.at)}:{event.name}")

    async def tick(self):
        await self.watch()
        for model_id, worker in self.workers.items():
            try:
                await worker.tick()
            except Exception:
                logger.exception("%s model %s cycle failed", self.commodity.name, model_id)
                worker.errors["cycle"] = "unexpected error (see logs)"

    def health(self):
        now = self.clock()
        nxt = next((e for e in self.calendar.between(now, now + 7 * 86400) if e.impact != "low"), None)
        label, expiry = front_month_expiry(datetime.fromtimestamp(now, timezone.utc).date(), self.commodity.expiry)
        return {"last_heartbeat": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
                "commodity": self.commodity.key, "markets": [p.key for p in self.settings.products],
                "models": list(self.workers), "lead_model": self.commodity.lead(), "errors": {**self.errors, **{f"{m}:{k}": v for m, w in self.workers.items()
                                                                     for k, v in w.errors.items()}},
                "next_news": nxt.to_dict() if nxt else None,
                "front_month": {"contract": label, "last_trading_day": expiry.isoformat()}}


async def serve(commodity: Commodity = WTI):
    directory = commodity.directory()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "health.json"
    stop = asyncio.Event()
    for signum in (os_signal.SIGTERM, os_signal.SIGINT):
        try:
            asyncio.get_running_loop().add_signal_handler(signum, stop.set)
        except NotImplementedError:
            pass
    headers = {"User-Agent": "nfl-fair-value-paper/1"}
    async with httpx.AsyncClient(base_url=BASE, timeout=10, headers=headers) as pm, \
            httpx.AsyncClient(timeout=8, headers=headers) as other:
        feed = Feed(ReadOnlyVenueClient(pm, min_interval=0.2), other)
        capture = None
        if commodity.key == "wti":
            from .replay_capture import Capture
            try:
                capture = Capture(directory, feed)
            except (OSError, sqlite3.Error):
                logger.exception("Could not start WTI replay capture")
        try:
            desk = Desk(feed, commodity=commodity, capture=capture)
            while not stop.is_set():
                try:
                    await desk.tick()
                except Exception:
                    logger.exception("%s desk cycle failed", commodity.name)
                    desk.errors["cycle"] = "unexpected error (see logs)"
                tmp = path.with_suffix(".tmp")
                health = desk.health()
                if capture:
                    health["replay_capture"] = capture.status
                tmp.write_text(json.dumps(health))
                tmp.replace(path)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
        finally:
            if capture:
                await capture.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())
