"""Operator endpoints for Gold and Natural Gas paper-entry halts."""
from __future__ import annotations

from fastapi import APIRouter, Header
from pydantic import BaseModel

from . import control
from .trading.api import operator

router = APIRouter(prefix="/api/control", tags=["control"])


class CuckChair(BaseModel):
    actor: str
    release: bool = False


def status(saved):
    halts = saved["desks"]
    desks = {desk: {"name": control.NAMES[desk], "paused": desk in halts, "reason": halts.get(desk, {}).get("reason")}
             for desk in control.CUCK_CHAIR}
    return {"desks": desks, "cuck_chair": any(entry["reason"] == control.CUCK_REASON for entry in desks.values())}


@router.get("")
def get_status(x_paper_operator_token: str | None = Header(None)):
    operator(x_paper_operator_token)
    return status(control.read())


@router.post("/cuckchair")
def cuck_chair(body: CuckChair, x_paper_operator_token: str | None = Header(None)):
    """Pause new Gold and Natural Gas entries or lift the halts this command created."""
    operator(x_paper_operator_token)
    if body.release:
        return status(control.release(control.CUCK_CHAIR, reason=control.CUCK_REASON))
    return status(control.halt(control.CUCK_CHAIR, control.CUCK_REASON, body.actor))
