"""Rerun the cuck rule's backtest on Polymarket's own public history. Read-only and paper only.

For every WTI 15-minute and hourly Up/Down window in the date range it downloads the market's
terms, outcome and 1-minute ask history (``/v1/price-history``), plus WTI 1-minute prices. Then it
replays the cuck rule with one contract per window, held to official settlement:

* The rule: hourly windows only, from 12 minutes to 30 seconds before the end. Buy the side where
  Oil D (the market blend) beats the ask plus 1c slippage by at least 10c after the entry fee.
* Fill: the ask plus 1c (``--fill slip``, default), or the next minute's ask (``--fill next``).
* Oil price: ``--lag 0`` lines the price up with the ask, which slightly flatters the bot because
  the live bot sees the price 2-3 s late. ``--lag 60`` and ``--lag 120`` give the model a price 1 or
  2 minutes older than the market's.

Polymarket stamps each history point at the start of its minute, but the value is the book about
one minute later. The script accounts for this, so ``--lag 0`` is the aligned case.

    python scripts/cuck_backtest.py --start 2026-11-23 --end 2026-12-03 --lag 60
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import statistics
import sys
import time
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.wti.models import CUCK_DEFAULTS, ModelSet, _logit  # noqa: E402

GATEWAY = "https://gateway.polymarket.us"


def get(path, tries=4):
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(GATEWAY + path, timeout=20) as response:
                return json.load(response)
        except Exception:
            if attempt == tries - 1:
                raise
            time.sleep(1.5 * (attempt + 1))


def slug_time(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d-%H%Mz")


def window(job):
    horizon, start = job
    key = f"wti-updown-{horizon}-{slug_time(start)}"
    try:
        market = get(f"/v1/events?slug={key}")["events"][0]["markets"][0]
    except (IndexError, KeyError, TypeError, OSError, ValueError):
        return None
    terms = market.get("assetPriceTerms") or {}
    if not terms.get("priceToBeat") or not terms.get("settlementPrice") or not market.get("outcomePrices"):
        return None
    end = start + (900 if horizon == "15m" else 3600)
    history = get(f"/v1/price-history?symbol={market['slug']}&timestamp.startTimestamp={start - 60}"
                  f"&timestamp.endTimestamp={end + 60}&fidelity=1").get("history") or []
    return {"key": key, "h": horizon, "start": start, "end": end, "ptb": float(terms["priceToBeat"]["value"]),
            "up": float(json.loads(market["outcomePrices"])[0]), "fee": market["feeCoefficient"],
            "prices": [(p["timestamp"], p["longPrice"], p["shortPrice"]) for p in history]}


def download(start, end):
    jobs = [(h, t) for t in range(start, end, 900) for h in ("15m", "1h") if h == "15m" or t % 3600 == 0]
    with ThreadPoolExecutor(6) as pool:
        windows = [w for w in pool.map(window, jobs) if w]
    minutes = {}
    for chunk in range(start - 4 * 3600, end + 3600, 6 * 3600):
        series = get(f"/v1/asset-prices/history?assets=commodity:wti&bucket=ASSET_PRICE_BUCKET_1M"
                     f"&from={chunk}&to={chunk + 6 * 3600}")["series"][0]["candles"]
        minutes.update({int(c["timestamp"]): float(c["close"]) for c in series if c.get("tickCount")})
    return windows, sorted(minutes.items())


def replay(windows, minutes, lag, fill, edge, last, stop_before, lo, hi):
    times = [t for t, _ in minutes]
    model = ModelSet(None, None)
    fee = lambda p, theta: theta * p * (1 - p)  # noqa: E731
    results = []
    for w in windows:
        if w["h"] != "1h":
            continue
        points = sorted(w["prices"])
        for i, (stamp, up_ask, down_ask) in enumerate(points):
            left = w["end"] - (stamp + 60)  # the point's value is the book about a minute after its stamp
            if not stop_before <= left <= last or not (0 < up_ask < 1 and 0 < down_ask < 1):
                continue
            seen = stamp + 60 - lag  # newest oil price the model may use
            from bisect import bisect_right
            j = bisect_right(times, seen - 60)
            closes = [c for _, c in minutes[max(0, j - 181):j]]
            if len(closes) < 31:
                continue
            fair_a = model.model_a(w["ptb"], closes[-1], left, closes, None, 0, 0)
            mid = min(max((up_ask + 1 - down_ask) / 2, 0.01), 0.99)
            fair = 1 / (1 + math.exp(-(0.5 * _logit(fair_a) + 0.5 * _logit(mid))))
            side = None
            for name, f, ask in (("UP", fair, up_ask + 0.01), ("DOWN", 1 - fair, down_ask + 0.01)):
                if lo <= ask - 0.01 <= hi and f - ask - fee(ask, w["fee"]) >= edge:
                    side = name
                    break
            if side is None:
                continue
            if fill == "next":
                if i + 1 >= len(points):
                    break
                ask = points[i + 1][1] if side == "UP" else points[i + 1][2]
            else:
                ask = (up_ask if side == "UP" else down_ask) + 0.01
            if not 0 < ask < 0.995:
                break
            won = w["up"] if side == "UP" else 1 - w["up"]
            results.append((w["start"], won - ask - fee(ask, w["fee"])))
            break
    return results


def summary(results):
    pnl = [r for _, r in results]
    if len(pnl) < 2:
        return f"{len(pnl)} trades"
    mean, se = statistics.mean(pnl), statistics.pstdev(pnl) / math.sqrt(len(pnl))
    return (f"{len(pnl)} trades · {sum(p > 0 for p in pnl) / len(pnl):.0%} won · {mean * 100:+.1f}c per $1 contract "
            f"after fees (t={mean / se:.1f}) · total {sum(pnl):+.2f} per contract")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--start", required=True, help="UTC date, e.g. 2026-11-23")
    parser.add_argument("--end", required=True, help="UTC date (exclusive)")
    parser.add_argument("--lag", type=int, default=0, choices=(0, 60, 120, 180))
    parser.add_argument("--fill", choices=("slip", "next"), default="slip")
    parser.add_argument("--edge", type=float, default=CUCK_DEFAULTS["MIN_EDGE"] - 0.01,
                        help="edge after fee over the ask plus 1c (0.10 matches the live 11c over the ask)")
    parser.add_argument("--cache", type=Path, help="save/load the downloaded history here")
    args = parser.parse_args(argv)
    parse = lambda d: int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())  # noqa: E731
    if args.cache and args.cache.is_file():
        windows, minutes = json.loads(args.cache.read_text())
    else:
        windows, minutes = download(parse(args.start), parse(args.end))
        if args.cache:
            args.cache.write_text(json.dumps([windows, minutes]))
    lo, hi = (float(x) for x in CUCK_DEFAULTS["PRICE_RANGE"].split("-"))
    results = replay(windows, minutes, args.lag, args.fill, args.edge, CUCK_DEFAULTS["LAST_SECONDS"],
                     CUCK_DEFAULTS["STOP_BEFORE_END"], lo, hi)
    days = sorted({start // 86400 for start, _ in results})
    cut = days[int(len(days) * 0.6)] if days else 0
    print(f"Cuck rule backtest · {len(windows)} windows · oil price lag {args.lag}s · fill {args.fill} · PAPER ONLY")
    print("  all:          " + summary(results))
    print("  first 60%:    " + summary([r for r in results if r[0] // 86400 < cut]))
    print("  last 40%:     " + summary([r for r in results if r[0] // 86400 >= cut]))


if __name__ == "__main__":
    main()
