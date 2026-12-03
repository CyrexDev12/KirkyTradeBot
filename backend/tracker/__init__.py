"""Read-only tracker for the active commodity paper desks (data feed for Chief Beef Kirkey).

It reads each desk's own journal and health file (it never writes to them) and
returns, per desk, a traffic-light state plus balance, today's P&L, open risk and
record, and a single normalized list of recent trades across all desks:

* ``gold``    — Polymarket gold Up/Down 5m/15m/1h (``backend.gold``)
* ``oil-A`` … ``oil-E`` — Polymarket WTI crude Up/Down, one desk per competing model (``backend.wti``)
* ``gas-A`` … ``gas-E`` — Polymarket natural gas Up/Down, one desk per competing model (``backend.natgas``)

States: ``ok`` (healthy), ``warn`` (running but erroring, paused, at its daily loss
limit or in a deep drawdown), ``down`` (no heartbeat or a stale one).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)
CLOSED_STATUSES = ("WIN", "LOSS", "OUT", "TARGET", "STOP", "FLAT")
STALE_SECONDS = 180
DRAWDOWN_WARN = 0.20  # warn when balance is 20% or more below where the desk started


def _age(heartbeat: str | None, now: datetime) -> float | None:
    if not heartbeat:
        return None
    try:
        ts = datetime.fromisoformat(heartbeat.replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return max(0.0, (now - ts).total_seconds())


def _read_health(path: Path):
    try:
        return json.loads(path.read_text()) if path.is_file() else None
    except (OSError, ValueError):
        return None


def _desk(desk_id, name, emoji, now, health, **fields):
    age = _age((health or {}).get("last_heartbeat"), now)
    notes = list(fields.pop("notes", []))
    if health is None:
        state, notes = "down", ["worker not running (no heartbeat file)"] + notes
    elif age is None or age > STALE_SECONDS:
        state = "down"
        notes = [f"no heartbeat for {int(age // 60) if age else '?'} min"] + notes
    else:
        state = "warn" if fields.pop("warn", False) else "ok"
    fields.pop("warn", None)
    start, balance = fields.get("starting_balance"), fields.get("balance")
    if state == "ok" and start and balance is not None and balance <= start * (1 - DRAWDOWN_WARN):
        state = "warn"
        notes.append(f"down {1 - balance / start:.0%} from its starting balance")
    return {"id": desk_id, "name": name, "emoji": emoji, "state": state, "heartbeat_age_s": age,
            "notes": notes, **fields}


# ---------------------------------------------------------------- Up/Down desks
def _updown_like(desk_id, name, emoji, store, health_path, settings, now, limit=40, error_prefix=None):
    health = _read_health(health_path)
    if health and error_prefix:  # a shared worker (WTI): keep this model's errors and the desk's own
        health = {**health, "errors": {k: v for k, v in (health.get("errors") or {}).items()
                                       if k.startswith(error_prefix) or ":" not in k}}
    snap = store.snapshot(now.timestamp())
    acct = store.account(now.timestamp())
    trades = []
    for t in store.trades(limit):
        if t.get("status") == "CLOSED":
            if t.get("outcome") == "OFFICIAL_PAYOUT":
                status = "WIN" if t["net_pnl"] > 0 else "LOSS" if t["net_pnl"] < 0 else "FLAT"
            else:
                status = {"take_profit": "OUT", "pre_news": "OUT", "target": "TARGET", "stop_loss": "STOP"}.get(
                    t.get("exit_reason"), "WIN" if t.get("outcome") == t.get("side") else "LOSS")
        else:
            status = "OPEN"
        trades.append({"desk": desk_id, "id": str(t["id"]), "market": t.get("key") or t.get("asset"),
                       "side": t.get("side"), "stake": t.get("cost"), "status": status,
                       "pnl": t.get("net_pnl") if status != "OPEN" else None,
                       "at": t.get("closed_at") or t.get("opened_at")})
    notes, warn = [], False
    errors = {k: v for k, v in ((health or {}).get("errors") or {}).items() if not k.startswith("coinbase")}
    if errors:
        warn = True
        notes.append("errors: " + "; ".join(f"{k}: {v}" for k, v in list(errors.items())[:2])[:160])
    if snap["today_pnl"] <= -settings.daily_loss_limit * (snap["balance"] - snap["today_pnl"]):
        warn = True
        notes.append(f"hit its {settings.daily_loss_limit:.0%} daily loss limit")
    latest = acct.get("latest_decisions") or []
    if latest and not acct["open_trades"]:
        notes.append(f"latest check: {latest[0]['asset']} · {latest[0]['reason']}")
    return _desk(desk_id, name, emoji, now, health, warn=warn, notes=notes,
                 starting_balance=acct["starting_balance"], balance=acct["balance"],
                 realized_pnl=acct["realized_pnl"], today_pnl=acct["today_pnl"],
                 open_count=len(acct["open_trades"]), at_risk=acct["open_stake"], record=_record(trades)), trades


def _gold(now, limit=40):
    from ..gold import SETTINGS, data_directory
    from ..updown.api import _store

    directory = data_directory()
    return _updown_like("gold", "Gold Up/Down", "🥇", _store(directory / "paper.sqlite3"),
                        directory / "health.json", SETTINGS, now, limit)


def _record(trades):
    done = [t for t in trades if t["status"] in CLOSED_STATUSES]
    return {"wins": sum(t["pnl"] > 0 for t in done), "losses": sum(t["pnl"] < 0 for t in done),
            "closed": len(done), "recent_pnl": round(sum(t["pnl"] for t in done), 4)}


def _energy(commodity, model_id):
    def collect_model(now, limit=40):
        from ..updown.api import _store
        from ..wti.models import MODEL_INFO
        directory = commodity.directory()
        return _updown_like(f"{commodity.tracker}-{model_id}", f"{commodity.short} · {model_id} {MODEL_INFO[model_id][0]}",
                            commodity.emoji, _store(directory / "models" / model_id / "paper.sqlite3"),
                            directory / "health.json", commodity.settings(), now, limit, error_prefix=f"{model_id}:")
    return collect_model


def _energy_collectors():
    from ..wti.commodity import NATGAS, WTI
    from ..wti.models import MODEL_INFO
    return tuple((f"{c.tracker}-{m}", f"{c.short} · {m} {MODEL_INFO[m][0]}", c.emoji, _energy(c, m))
                 for c in (WTI, NATGAS) for m in c.models() if m in MODEL_INFO)


COLLECTORS = (("gold", "Gold Up/Down", "🥇", _gold), *_energy_collectors())


def collect(now: datetime | None = None, collectors=COLLECTORS, limit: int = 40):
    """Return ({desks: [...], totals: {...}}, trades) — each desk isolated from the others' failures."""
    now = now or datetime.now(timezone.utc)
    desks, trades = [], []
    for desk_id, name, emoji, fn in collectors:
        try:
            desk, desk_trades = fn(now, limit)
        except Exception as exc:  # one broken journal must not hide the other bots
            logger.warning("Tracker could not read %s: %s", desk_id, exc)
            desk, desk_trades = {"id": desk_id, "name": name, "emoji": emoji, "state": "down",
                                 "heartbeat_age_s": None, "notes": [f"could not read: {type(exc).__name__}"]}, []
        desks.append(desk)
        trades.extend(desk_trades)
    trades.sort(key=lambda t: t.get("at") or "", reverse=True)
    num = lambda k: sum(d.get(k) or 0 for d in desks)  # noqa: E731
    totals = {"balance": round(num("balance"), 2), "starting_balance": round(num("starting_balance"), 2),
              "today_pnl": round(num("today_pnl"), 2), "open_count": int(num("open_count")),
              "at_risk": round(num("at_risk"), 2),
              "states": {s: sum(d["state"] == s for d in desks) for s in ("ok", "warn", "down")}}
    return {"mode": "PAPER_ONLY", "as_of": now.isoformat(), "desks": desks, "totals": totals}, trades


def summarize(trades):
    """Totals over every trade given (the full roster, not just the recent ones)."""
    count = lambda status: sum(t["status"] == status for t in trades)  # noqa: E731
    closed = [t for t in trades if t["status"] in CLOSED_STATUSES]
    staked = sum(t.get("stake") or 0 for t in closed)
    net = sum(t["pnl"] or 0 for t in closed)
    decided = sum(t["pnl"] != 0 for t in closed)
    return {"open": count("OPEN") + count("WORKING"), "wins": count("WIN"), "losses": count("LOSS"),
            "outs": count("OUT"), "targets": count("TARGET"), "stops": count("STOP"), "flat": count("FLAT"),
            "closed": len(closed), "net_pnl": round(net, 4),
            "staked": round(staked, 4), "roi": round(net / staked, 4) if staked else None,
            "win_rate": round(sum((t["pnl"] or 0) > 0 for t in closed) / decided, 4) if decided else None}


def roster(now: datetime | None = None, collectors=COLLECTORS, limit: int = 500, desk: str | None = None):
    """Every desk with all of its trades (newest first) and totals over them."""
    status, trades = collect(now, [c for c in collectors if desk in (None, c[0])], limit)
    out = []
    for d in status["desks"]:
        mine = [t for t in trades if t["desk"] == d["id"]]
        out.append({"id": d["id"], "name": d["name"], "emoji": d["emoji"], "state": d["state"],
                    "balance": d.get("balance"), "starting_balance": d.get("starting_balance"),
                    "summary": summarize(mine), "trades": mine})
    every = [t for t in trades]
    return {"mode": "PAPER_ONLY", "as_of": status["as_of"], "desks": out, "totals": summarize(every)}
