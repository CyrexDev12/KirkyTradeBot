"""Private operator views of the Gold live journal and its entry stop."""
from datetime import datetime, timezone
import time

from fastapi import APIRouter, Header, Query

from ..trading.api import operator
from ..wti.live_api import Pause, _store, report
from ..wti.live_chart import ChartTime, chart
from ..wti.live_store import live_path, trade_history
from . import data_directory

router = APIRouter(prefix="/api/gold/live", tags=["Gold live operator"])
OFFLINE = "Waiting for a current Gold live worker heartbeat."


def _path():
    return live_path(data_directory())


def _report(journal):
    data = report(journal)
    if data["state"] == "offline":
        data["message"] = OFFLINE
    return data


@router.get("/status")
def live_status(x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    path = _path()
    if not path.is_file():
        return {
            "pilot_run": None, "configured": False, "enabled": False, "paused": False,
            "disabled_at": None, "disabled_reason": None, "last_heartbeat": None, "latest_id": 0,
            "state": "offline", "message": OFFLINE, "active_trade": None, "last_missed_entry": None,
            "worker_state": None, "worker_message": None,
        }
    return _report(_store(path))


@router.get("/chart")
def live_chart(time: ChartTime = "24h", x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    path = _path()
    if not path.is_file():
        return {"available": False, "message": "Waiting for the Gold live journal."}
    return chart(path, time, datetime.now(timezone.utc).timestamp())


@router.get("/history")
def live_history(limit: int = Query(10, ge=1, le=10), x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    return trade_history(_path(), limit)


@router.get("/events")
def live_events(after: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    path = _path()
    return _store(path).events(after, limit) if path.is_file() else {"events": [], "latest_id": 0}


@router.post("/off")
def live_off(body: Pause, x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    journal = _store(_path())
    journal.disable(time.time(), f"New entries stopped by {body.actor}. Existing positions stay under management.")
    return _report(journal)
