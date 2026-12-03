"""Operator endpoints for desk-wide halts (``/sendtocuckchair`` in Discord). Operator token required."""
from __future__ import annotations

from fastapi import APIRouter, Header
from pydantic import BaseModel

from . import control
from .trading import api as nfl

router = APIRouter(prefix="/api/control", tags=["control"])


class CuckChair(BaseModel):
    actor: str
    release: bool = False


def status():
    engine = nfl.store().load_engine(nfl.cfg())
    halts = control.read()["desks"]
    desks = {}
    for desk in control.DESKS:
        if desk == "nfl":
            paused, reason = engine.state.paused, engine.state.pause_reason
        else:
            entry = halts.get(desk)
            paused, reason = entry is not None, (entry or {}).get("reason")
        desks[desk] = {"name": control.NAMES[desk], "paused": bool(paused), "reason": reason}
    return {"desks": desks, "cuck_chair": all(desks[d]["paused"] for d in control.CUCK_CHAIR)}


@router.get("")
def get_status(x_paper_operator_token: str | None = Header(None)):
    nfl.operator(x_paper_operator_token)
    return status()


@router.post("/cuckchair")
def cuck_chair(body: CuckChair, x_paper_operator_token: str | None = Header(None)):
    """Bench every desk but oil (new entries stop; open positions are still managed and settled),
    or with ``release`` lift only the benches the cuck chair set."""
    nfl.operator(x_paper_operator_token)
    s, t = nfl.store(), nfl.now()
    engine = s.load_engine(nfl.cfg())
    if body.release:
        control.release(control.FILE_DESKS, reason=control.CUCK_REASON)
        if engine.state.paused and engine.state.pause_reason == control.CUCK_REASON:
            engine.resume(t, body.actor)
            s.commit(engine, t)
    else:
        control.halt(control.FILE_DESKS, control.CUCK_REASON, body.actor, now=t)
        if not engine.state.paused:  # never overwrite an operator's own NFL pause
            engine.pause(t, control.CUCK_REASON, body.actor)
            s.commit(engine, t)
    return status()
