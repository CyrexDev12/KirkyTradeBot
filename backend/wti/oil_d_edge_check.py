"""Read-only edge check: did model signals make money at the prices that were really on offer?

For the first sampled signal on each 15-minute WTI contract, for Oil D (market blend) and model B
(fast volatility) on the same inputs, this walks the recorded WebSocket books after the signal and
compares four entries of one contract, each held to official settlement:

* ``dry_run``: the signal's own ask, filled instantly (what an idealized replay assumes);
* ``frozen_ask``: the first fresh, later book in the signal window asking at most the signal ask (scalp-v1);
* ``fair_cap``: the first such book asking at most the fair-value limit (scalp-v2);
* ``available``: the first such book at any ask (what was actually on offer).

A fill needs 25% of the displayed size at the ask to cover one contract. Entry fees use the market's
fee coefficient; settlement has no exit fee. It also scores D, B and the book's own mid price with
the Brier score on every sampled decision whose contract has an official payout.

    python -m backend.wti.oil_d_edge_check --hours 24 [--json]
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_DOWN
import json
from pathlib import Path
import sqlite3
import time

from .commodity import WTI
from .live_books import EXIT_BUFFER, SIGNAL_TTL, SUBMISSION_BUFFER
from .live_exit_policy_books import exit_timeline, load_exit_books
from .live_timing import readonly
from .oil_d_scalp import SCALP_DEPTH_SHARE, SCALP_QUANTITY, SCALP_V2, fair_limit
from .oil_d_scalp_data import scalp_data_path
from .oil_d_shadow_exits import official_payout
from .tape import tape_path

ZERO, ONE = Decimal(0), Decimal(1)
ENTRY_TRANSPORT_SECONDS = 0.15
POLICIES = ("dry_run", "frozen_ask", "fair_cap", "available")
MODELS = {"D": "model_fair_up", "B": "model_fair_up_b"}


def _dec(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return amount if amount.is_finite() else None


def _fee(price, theta):
    return theta * price * (ONE - price)


def _side_fair(fair_up, side):
    return fair_up if side == "UP" else ONE - fair_up


def _signal_from_sample(model, payload, settings):
    """Return (side, ask) for this model's signal in a sampled decision, or None."""
    sides = payload.get("sides") or {}
    contract = payload.get("contract") or {}
    theta = _dec(contract.get("theta"))
    if theta is None:
        return None
    if model == "D":
        side = payload.get("signal_side")
        ask = _dec((sides.get(side) or {}).get("ask")) if side in ("UP", "DOWN") else None
        return (side, ask) if ask is not None else None
    # Model B uses the desk's shared rule on the same top-of-book: best side, edge after the entry fee.
    fair_up = _dec(payload.get("model_fair_up_b"))
    if fair_up is None or payload.get("model_fair_up") is None:  # D's gates (window, inputs, news) must pass too
        return None
    best = None
    for side in ("UP", "DOWN"):
        ask = _dec((sides.get(side) or {}).get("ask"))
        if ask is None or not Decimal(str(settings.price_min)) <= ask <= Decimal(str(settings.price_max)):
            continue
        edge = _side_fair(fair_up, side) - ask - _fee(ask, theta)
        if edge >= Decimal(str(settings.min_edge)) and (best is None or edge > best[0]):
            best = (edge, side, ask)
    return (best[1], best[2]) if best else None


def _samples(path, since, as_of):
    if not path.is_file():
        return []
    with readonly(path) as db:
        try:
            rows = db.execute("SELECT at,slug,payload FROM decisions WHERE at BETWEEN ? AND ? AND slug IS NOT NULL "
                              "ORDER BY at,id", (since, as_of)).fetchall()
        except sqlite3.Error:
            return []
    out = []
    for at, slug, raw in rows:
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("contract"), dict):
            out.append((at, slug, payload))
    return out


def _first_signals(samples, settings):
    """The first sampled signal per contract for each model (one attempt per contract)."""
    found = {model: {} for model in MODELS}
    for at, slug, payload in samples:
        for model in MODELS:
            if slug in found[model]:
                continue
            signal = _signal_from_sample(model, payload, settings)
            fair_up = _dec(payload.get(MODELS[model]))
            if signal is None or fair_up is None:
                continue
            side, ask = signal
            book = payload.get("book") or {}
            found[model][slug] = {"model": model, "slug": slug, "at": at, "side": side, "ask": ask,
                                  "fair_up": fair_up, "contract": payload["contract"],
                                  "book_at": book.get("received_at")}
    return found


def _fills(signal, timeline, settings):
    """Entry price per policy on the first qualifying later book, or None when nothing qualified."""
    contract = signal["contract"]
    theta, tick, step = (_dec(contract.get(key)) for key in ("theta", "price_tick", "minimum_quantity"))
    if theta is None or tick is None or step is None or step <= ZERO:
        return {policy: None for policy in POLICIES}
    quantity = (SCALP_QUANTITY / step).to_integral_value(rounding=ROUND_DOWN) * step
    side, at = signal["side"], signal["at"]
    start = at + SCALP_V2.ready_delay_seconds + ENTRY_TRANSPORT_SECONDS
    deadline = min(at + settings.execution_latency_seconds + SIGNAL_TTL,
                   contract["end"] - max(EXIT_BUFFER, settings.entry_before_end_seconds) - SUBMISSION_BUFFER)
    cap = fair_limit(_side_fair(signal["fair_up"], side), theta, Decimal(str(settings.min_edge)), tick,
                     SCALP_V2.max_price)
    limits = {"frozen_ask": signal["ask"], "fair_cap": cap, "available": ONE}
    result = {"dry_run": signal["ask"], "frozen_ask": None, "fair_cap": None, "available": None}
    for received, book, _ in timeline:
        if received < start:
            continue
        if received > deadline:
            break
        if book is None or (signal["book_at"] is not None and book.at <= signal["book_at"]):
            continue
        asks = book.side_asks(side)
        if not asks:
            continue
        ask, size = _dec(asks[0][0]), _dec(asks[0][1])
        if ask is None or size is None or (SCALP_DEPTH_SHARE * size / step).to_integral_value(
                rounding=ROUND_DOWN) * step < quantity:
            continue
        for policy, limit in limits.items():
            if result[policy] is None and limit is not None and ask <= limit:
                result[policy] = ask
        if all(result[policy] is not None for policy in limits):
            break
    return result


def _empty():
    return {"signals": 0, "filled": 0, "settled": 0, "wins": 0, "pnl": ZERO, "paid": ZERO}


def report(directory, since, as_of, *, detail=False):
    directory = Path(directory)
    settings = WTI.settings()
    tape = tape_path(directory)
    samples = _samples(scalp_data_path(directory), since, as_of)
    signals = _first_signals(samples, settings)
    timelines, payouts = {}, {}

    def market(contract):
        slug = contract["slug"]
        if slug not in timelines:
            window, frames = (load_exit_books(tape, {"slug": slug, "window_start": contract["start"],
                                                     "window_end": contract["end"]}, as_of)
                              if tape.is_file() else (None, []))
            timelines[slug] = list(exit_timeline(window, frames, as_of=as_of)) if window is not None else []
            payouts[slug] = (official_payout(tape, slug, contract["start"], contract["end"], as_of)
                             if tape.is_file() else None)
        return timelines[slug], payouts[slug]

    totals = {model: {policy: _empty() for policy in POLICIES} for model in MODELS}
    rows = []
    for model, by_slug in signals.items():
        for signal in by_slug.values():
            timeline, payout = market(signal["contract"])
            fills = _fills(signal, timeline, settings)
            theta = _dec(signal["contract"].get("theta")) or ZERO
            row = {"model": model, "slug": signal["slug"], "signal_at": signal["at"], "side": signal["side"],
                   "signal_ask": signal["ask"], "fair_side": _side_fair(signal["fair_up"], signal["side"]),
                   "payout_up": payout, "entries": {}}
            for policy, price in fills.items():
                total = totals[model][policy]
                total["signals"] += 1
                if price is None:
                    row["entries"][policy] = None
                    continue
                total["filled"] += 1
                total["paid"] += price
                pnl = None
                if payout is not None:
                    pnl = _side_fair(payout, signal["side"]) - price - _fee(price, theta)
                    total["settled"] += 1
                    total["pnl"] += pnl
                    total["wins"] += pnl > 0
                row["entries"][policy] = {"price": price, "pnl_per_contract": pnl}
            rows.append(row)

    def summarize(total):
        filled, settled = total["filled"], total["settled"]
        return {"signals": total["signals"], "filled": filled,
                "fill_rate": round(filled / total["signals"], 3) if total["signals"] else None,
                "average_price": round(total["paid"] / filled, 4) if filled else None,
                "settled": settled, "wins": total["wins"], "pnl_per_contract_total": round(total["pnl"], 4),
                "pnl_per_fill": round(total["pnl"] / settled, 4) if settled else None}

    def payout(contract):
        # Scoring needs only the payout, so it never loads books for contracts without a signal.
        slug = contract["slug"]
        if slug not in payouts:
            payouts[slug] = (official_payout(tape, slug, contract["start"], contract["end"], as_of)
                             if tape.is_file() else None)
        return payouts[slug]

    calibration = _calibration(samples, payout)
    result = {"since": since, "as_of": as_of, "contracts_sampled": len({slug for _, slug, _ in samples}),
              "models": {model: {policy: summarize(totals[model][policy]) for policy in POLICIES}
                         for model in MODELS},
              "brier": calibration}
    if detail:
        result["signals"] = sorted(rows, key=lambda row: (row["signal_at"], row["model"]))
    return result


def _calibration(samples, payout_for):
    sums, counts, windows = defaultdict(lambda: ZERO), defaultdict(int), defaultdict(set)
    for _, slug, payload in samples:
        if payload.get("model_fair_up") is None:
            continue
        payout = payout_for(payload["contract"])
        if payout is None:
            continue
        up = (payload.get("sides") or {}).get("UP") or {}
        bid, ask = _dec(up.get("bid")), _dec(up.get("ask"))
        forecasts = {"D": _dec(payload.get("model_fair_up")), "B": _dec(payload.get("model_fair_up_b")),
                     "market_mid": (bid + ask) / 2 if bid is not None and ask is not None else None}
        for name, value in forecasts.items():
            if value is not None:
                sums[name] += (value - payout) ** 2
                counts[name] += 1
                windows[name].add(slug)
    return {name: {"score": round(sums[name] / counts[name], 4), "samples": counts[name],
                   "contracts": len(windows[name])} for name in counts}


def _money(value):
    return "n/a" if value is None else f"{value * 100:+.1f}c"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--directory", type=Path, default=WTI.directory())
    parser.add_argument("--json", action="store_true", help="include every signal and its entries")
    args = parser.parse_args(argv)
    if args.hours <= 0:
        parser.error("--hours must be positive")
    now = time.time()
    result = report(args.directory, now - args.hours * 3600, now, detail=args.json)
    if args.json:
        print(json.dumps(result, default=str, indent=2))
        return
    print(f"Oil D edge check | last {args.hours:g}h | {result['contracts_sampled']} contracts sampled | "
          "one contract, held to settlement | PAPER ONLY")
    for model, policies in result["models"].items():
        print(f"Model {model}")
        for policy, row in policies.items():
            rate = "n/a" if row["fill_rate"] is None else f"{row['fill_rate']:.0%}"
            price = "n/a" if row["average_price"] is None else f"{row['average_price'] * 100:.0f}c"
            print(f"  {policy:<10} {row['filled']:>3}/{row['signals']:<3} filled ({rate}) | avg {price} | "
                  f"settled {row['settled']} won {row['wins']} | total {_money(row['pnl_per_contract_total'])} "
                  f"| per fill {_money(row['pnl_per_fill'])}")
    if result["brier"]:
        print("Brier (lower is better) | " + " | ".join(
            f"{name} {row['score']:.4f} ({row['samples']} samples, {row['contracts']} contracts)"
            for name, row in result["brier"].items()))


if __name__ == "__main__":
    main()
