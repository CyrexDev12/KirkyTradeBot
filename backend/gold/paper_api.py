"""Private read-only views of the Gold execution paper account."""
from time import time as now

from fastapi import APIRouter, Header, Query

from ..trading.api import operator
from ..wti.live_chart import ChartTime
from ..wti.oil_d_paper_api import chart, status
from ..wti.oil_d_paper_store import events, history, paper_path
from . import GOLD_PAPER_ENTRY_CAP, GOLD_PAPER_LOSS_CAP, data_directory

router = APIRouter(prefix="/api/gold/paper-execution", tags=["Gold execution paper operator"])


def _path():
    return paper_path(data_directory())


@router.get("/status")
def paper_status(x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    return status(_path(), now(), label="Gold", entry_cap=GOLD_PAPER_ENTRY_CAP, loss_cap=GOLD_PAPER_LOSS_CAP)


@router.get("/events")
def paper_events(after: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
                 x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    return events(_path(), after=after, limit=limit)


@router.get("/chart")
def paper_chart(time: ChartTime = "24h", x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    return {"mode": "PAPER_ONLY", **chart(_path(), time, now(), label="Gold")}


@router.get("/history")
def paper_history(limit: int = Query(10, ge=1, le=10), x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    return {"mode": "PAPER_ONLY", **history(_path(), now(), limit=limit)}
