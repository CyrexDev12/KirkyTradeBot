"""Shared paper-entry halts for Gold and Natural Gas.

Halts are stored in the shared data volume. The affected workers keep managing
existing positions while entry halts are in effect.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
from threading import Lock

CUCK_CHAIR = ("gold", "gas")
CUCK_REASON = "cuck chair entry halt"
NAMES = {"gold": "🥇 Gold Up/Down", "gas": "🔥 Natural Gas"}

# Standalone legacy workers can still read their previously recorded halts.
READABLE_DESKS = ("btc", "updown", *CUCK_CHAIR)
_update_lock = Lock()
_cached = (None, {"desks": {}})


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
    key = (str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size)
    global _cached
    cached_key, cached_data = _cached
    if key == cached_key:
        return cached_data
    try:
        data = json.loads(path.read_text())
        desks = data.get("desks") if isinstance(data, dict) else None
        entries = {k: v for k, v in desks.items() if isinstance(v, dict)} if isinstance(desks, dict) else {}
    except (OSError, ValueError):
        entries = {}
    result = {"desks": entries}
    _cached = key, result
    return result


def halted(desk: str | None, path: Path | None = None) -> str | None:
    """The reason new entries on ``desk`` are halted, or None."""
    if desk not in READABLE_DESKS:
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
    with _update_lock:
        previous = read(path)["desks"]
        current = dict(previous)
        at = (now or datetime.now(timezone.utc)).isoformat()
        for desk in desks:
            if desk not in CUCK_CHAIR:
                raise ValueError(f"{desk!r} cannot be halted through the halt file")
            current.setdefault(desk, {"reason": reason, "by": by, "at": at})
        if current != previous:
            _write(current, path)
        return {"desks": current}


def release(desks, path: Path | None = None, reason: str | None = None) -> dict:
    """Lift matching halts for the specified desks."""
    path = path or halts_path()
    with _update_lock:
        previous = read(path)["desks"]
        current = {d: v for d, v in previous.items()
                   if d not in CUCK_CHAIR or d not in desks or (reason is not None and v.get("reason") != reason)}
        if current != previous:
            _write(current, path)
        return {"desks": current}
