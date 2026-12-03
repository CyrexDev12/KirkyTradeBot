"""Desk-wide entry halts shared by every worker (``/sendtocuckchair`` in Discord).

A halted desk opens no new paper trades. Its open positions keep being managed, exited and
settled, so nothing is stranded. Every worker container reads the same small JSON file under
the shared data volume, re-reading it only when it changes. The NFL desk uses its own engine
pause instead (``POST /api/paper/pause``), which keeps exits and settlement running the same way.

The cuck chair benches every desk except oil: the oil desk (the cuck rule) and the oil live pilot
keep trading.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

# Desks that the file-based halt controls; "nfl" is paused through its engine instead.
FILE_DESKS = ("btc", "updown", "gold", "gas")
DESKS = ("nfl",) + FILE_DESKS + ("oil",)
CUCK_CHAIR = tuple(d for d in DESKS if d != "oil")
CUCK_REASON = "cuck chair: only oil trades"
NAMES = {"nfl": "🏈 NFL Polymarket", "btc": "₿ BTC spot", "updown": "🎲 Crypto Up/Down", "gold": "🥇 Gold Up/Down",
         "gas": "🔥 Natural gas", "oil": "🛢️ Oil (cuck rule + live pilot)"}

_cache: dict = {"key": None, "data": {}}


def halts_path() -> Path:
    default = Path(__file__).resolve().parents[1] / "data"
    return Path(os.getenv("NFL_DATA_DIR", default)) / "control" / "halts.json"


def read(path: Path | None = None) -> dict:
    """``{"desks": {desk: {"reason", "by", "at"}}}``; an unreadable file halts nothing."""
    path = path or halts_path()
    try:
        stat = path.stat()
    except OSError:
        return {"desks": {}}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _cache["key"] != key:
        try:
            data = json.loads(path.read_text())
            desks = data.get("desks") if isinstance(data, dict) else None
            _cache["data"] = {"desks": {k: v for k, v in (desks or {}).items() if k in DESKS and isinstance(v, dict)}}
        except (OSError, ValueError):
            _cache["data"] = {"desks": {}}
        _cache["key"] = key
    return _cache["data"]


def halted(desk: str | None, path: Path | None = None) -> str | None:
    """The reason new entries on ``desk`` are halted, or None."""
    if not desk:
        return None
    entry = read(path)["desks"].get(desk)
    return f"paused: {entry.get('reason') or 'halted'}" if entry else None


def _write(desks: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, suffix=".tmp") as tmp:
        json.dump({"desks": desks}, tmp)
    os.replace(tmp.name, path)


def halt(desks, reason: str, by: str, path: Path | None = None, now: datetime | None = None) -> dict:
    path = path or halts_path()
    current = dict(read(path)["desks"])
    at = (now or datetime.now(timezone.utc)).isoformat()
    for desk in desks:
        if desk not in FILE_DESKS:
            raise ValueError(f"{desk!r} cannot be halted through the halt file")
        current[desk] = {"reason": reason, "by": by, "at": at}
    _write(current, path)
    return read(path)


def release(desks, path: Path | None = None, reason: str | None = None) -> dict:
    """Lift halts; with ``reason``, only the halts set for that reason."""
    path = path or halts_path()
    current = {d: v for d, v in read(path)["desks"].items()
               if d not in desks or (reason is not None and v.get("reason") != reason)}
    _write(current, path)
    return read(path)
