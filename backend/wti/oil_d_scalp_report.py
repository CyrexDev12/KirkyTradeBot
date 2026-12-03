"""Read-only Oil D scalp report for the active paper run and recorded books."""

import argparse
from bisect import bisect_right
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import time

from .commodity import WTI
from .live_books import EXIT_BUFFER
from .live_exit_policy_books import exit_timeline, load_exit_books
from .live_exit_policy_strategy import ExitPolicy, ReplayPosition, replay_exit_policy
from .live_timing import as_decimal, distribution, number, readonly
from .oil_d_paper_store import STARTING_BUDGET, paper_path
from .oil_d_scalp import POLICIES, SCALP_DEPTH_SHARE, SCALP_EXIT_LATENCY, SCALP_V2
from .oil_d_scalp_data import STRATEGY_VERSION, scalp_data_path
from .oil_d_shadow_exits import official_payout
from .paper_execution import ZERO, PaperExecution
from .tape import tape_path


HORIZONS = (5, 15, 30, 60, 90)


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _journal(path, since, as_of):
    if not path.is_file():
        return None, None, None, []
    with readonly(path) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if not _table(db, "account") or not _table(db, "trades"):
            return None, None, None, []
        account = db.execute("SELECT started_at, realized FROM account WHERE id=1").fetchone()
        if account is None:
            return None, None, None, []
        baseline = None
        if _table(db, "paper_baseline"):
            baseline = db.execute("SELECT strategy FROM paper_baseline WHERE id=1").fetchone()
        strategy = baseline[0] if baseline and baseline[0] in POLICIES else STRATEGY_VERSION
        start = max(since, account["started_at"])
        rows = db.execute(
            """
            SELECT * FROM trades
            WHERE (sent_at BETWEEN ? AND ? OR (state='closed' AND closed_at BETWEEN ? AND ?))
              AND json_extract(payload,'$.strategy')=?
            ORDER BY sent_at, slug
            """,
            (start, as_of, start, as_of, strategy),
        )
        trades = [{**row, "payload": json.loads(row["payload"])} for row in rows]
    return account["started_at"], STARTING_BUDGET + Decimal(account["realized"]), baseline[0] if baseline else None, trades


def _decisions(path, since, as_of, strategy=STRATEGY_VERSION):
    rest = {"probes": 0, "attempts": 0, "fresh": 0, "used": 0, "results": {},
            "fresh_rate": None, "seconds": distribution([])}
    recorded = {"misses": 0, "fresh": 0, "used": 0, "eligible_windows": 0,
                "results": {}, "fresh_rate": None}
    result = {"available": False, "samples": 0, "sampled_windows": 0, "candidate_windows": 0,
              "eligible_windows": 0, "reasons": {}, "account_states": {}, "screening_rest": rest,
              "screening_recorded": recorded}
    eligible = set()
    if not path.is_file():
        return result, eligible
    with readonly(path) as db:
        db.execute("BEGIN")
        if not _table(db, "decisions"):
            return result, eligible
        reasons, states, sampled, candidates = Counter(), Counter(), set(), set()
        rest_results, rest_seconds = Counter(), []
        recorded_results, recorded_eligible = Counter(), set()
        rows = db.execute(
            """
            SELECT slug,reason,json_extract(payload,'$.account_state'),
                   json_extract(payload,'$.screening_rest.result'),
                   json_extract(payload,'$.screening_rest.attempted'),
                   json_extract(payload,'$.screening_rest.seconds'),
                   json_extract(payload,'$.book.source'),
                   json_extract(payload,'$.screening_recorded')
            FROM decisions
            WHERE at BETWEEN ? AND ? AND strategy_version=?
            """,
            (since, as_of, strategy),
        )
        for slug, reason, state, rest_result, attempted, seconds, book_source, recorded_result in rows:
            reasons[reason] += 1
            states[state or "unknown"] += 1
            if rest_result is not None:
                rest_results[rest_result] += 1
                rest["used"] += book_source == "rest"
                if attempted:
                    rest["attempts"] += 1
                    rest["fresh"] += rest_result == "usable"
                    duration = number(seconds)
                    if duration is not None and duration >= 0:
                        rest_seconds.append(duration)
            if recorded_result is not None:
                recorded_results[recorded_result] += 1
                if book_source == "recorded_rest":
                    recorded["used"] += 1
                    if slug is not None and reason == "scalp_candidate" and state == "flat":
                        recorded_eligible.add(slug)
            if slug is None:
                continue
            sampled.add(slug)
            if reason == "scalp_candidate":
                candidates.add(slug)
                if state == "flat":
                    eligible.add(slug)
        rest.update(probes=sum(rest_results.values()), results=dict(rest_results), seconds=distribution(rest_seconds))
        if rest["attempts"]:
            rest["fresh_rate"] = rest["fresh"] / rest["attempts"]
        misses = sum(recorded_results.values())
        fresh = recorded_results["usable"]
        recorded.update(misses=misses, fresh=fresh, eligible_windows=len(recorded_eligible),
                        results=dict(recorded_results), fresh_rate=fresh / misses if misses else None)
        result.update(available=True, samples=sum(reasons.values()), sampled_windows=len(sampled),
                      candidate_windows=len(candidates), eligible_windows=len(eligible), reasons=dict(reasons),
                      account_states=dict(states))
    return result, eligible


def _wti_reference_comparison(path, since, as_of, trades):
    """Compare actual cutoff cohorts and classify the ages seen by the 4s policy."""
    observed = {f"{cutoff}s": dict(screened_checks=0, qualified_windows=0, sent=0, fills=0)
                for cutoff in (3, 4)}
    qualified = {3: set(), 4: set()}
    compatible_screens, unknown_screens = set(), set()
    screen_ages = {}
    actual_fills = dict(three_second_compatible=0, four_second_dependent=0, unknown=0)
    if path.is_file():
        with readonly(path) as db:
            if _table(db, "decisions"):
                rows = db.execute("""
                    SELECT slug,at,reason,json_extract(payload,'$.account_state'),
                           json_extract(payload,'$.config.max_reference_age'),
                           json_extract(payload,'$.signal_at'),json_extract(payload,'$.reference.index_at'),
                           json_extract(payload,'$.model_inputs.index_at')
                    FROM decisions
                    WHERE at BETWEEN ? AND ? AND strategy_version=?
                """, (since, as_of, SCALP_V2.version))
                for slug, at, reason, state, cutoff_raw, signal, reference, model in rows:
                    cutoff = number(cutoff_raw)
                    if cutoff not in (3, 4):
                        continue
                    observed[f"{cutoff:g}s"]["screened_checks"] += 1
                    if slug is None or reason != "scalp_candidate" or state != "flat":
                        continue
                    qualified[cutoff].add(slug)
                    if cutoff != 4:
                        continue
                    raw_at, model_at = number(reference), number(model)
                    age = None
                    if raw_at is not None and model_at is not None and 0 < max(raw_at, model_at) <= at:
                        age = at - min(raw_at, model_at)
                    if age is None or age > 4:
                        unknown_screens.add(slug)
                    else:
                        if age <= 3:
                            compatible_screens.add(slug)
                        if signal is not None:
                            screen_ages[(slug, signal)] = age

    for cutoff, slugs in qualified.items():
        observed[f"{cutoff}s"]["qualified_windows"] = len(slugs)
    for trade in trades:
        data = trade["payload"]
        cutoff = number((data.get("scalp_config") or {}).get("max_reference_age"))
        if cutoff not in (3, 4) or not since <= trade["sent_at"] <= as_of:
            continue
        cohort = observed[f"{cutoff:g}s"]
        cohort["sent"] += 1
        entry = data.get("entry") or {}
        arrival = number(entry.get("arrival_at"))
        if (as_decimal(entry.get("filled_quantity")) or ZERO) <= ZERO or (arrival is not None and arrival > as_of):
            continue
        cohort["fills"] += 1
        if cutoff != 4:
            continue
        screen_age = screen_ages.get((trade["slug"], trade["signal_at"]))
        send_age = number(data.get("wti_reference_age_seconds_at_send"))
        if any(age is not None and 3 < age <= 4 for age in (screen_age, send_age)):
            actual_fills["four_second_dependent"] += 1
        elif screen_age is not None and send_age is not None and 0 <= send_age <= 3:
            actual_fills["three_second_compatible"] += 1
        else:
            actual_fills["unknown"] += 1

    return {
        "observed": observed,
        "same_observation_4s": {
            "qualified_windows": len(qualified[4]), "three_second_screen_windows": len(compatible_screens),
            "incremental_screen_windows": len(qualified[4] - compatible_screens - unknown_screens),
            "unknown_screen_windows": len(unknown_screens - compatible_screens), "actual_fills": actual_fills,
        },
    }


def _position(trade):
    data = trade["payload"]
    entry = data.get("entry") or {}
    quantity, average, gross, fee = (as_decimal(entry.get(key)) for key in
                                     ("filled_quantity", "average_price", "gross", "fee"))
    step, tick, coefficient = (as_decimal(data.get(key)) for key in
                               ("minimum_quantity", "price_tick", "fee_coefficient"))
    at, side = entry.get("arrival_at"), data.get("side")
    if (any(value is None for value in (quantity, average, gross, fee, step, tick, coefficient))
            or quantity <= ZERO or step <= ZERO or quantity % step
            or not ZERO < average < 1 or not ZERO < tick < 1 or coefficient < ZERO
            or gross <= ZERO or fee < ZERO or side not in ("UP", "DOWN")
            or not isinstance(at, (int, float)) or not trade["window_start"] <= at < trade["window_end"]):
        return None
    return ReplayPosition(side, quantity, average, fee, at, trade["window_end"], tick, step, coefficient, None), gross


def _markouts(position, entry_gross, timeline, as_of):
    cut = position.window_end - EXIT_BUFFER
    received = [row[0] for row in timeline]
    engine = PaperExecution(depth_share=SCALP_DEPTH_SHARE)
    for horizon in HORIZONS:
        arrival = position.entry_at + horizon + SCALP_EXIT_LATENCY
        if arrival > as_of:
            yield horizon, "pending", None
            continue
        if arrival >= cut:
            yield horizon, "after_cutoff", None
            continue
        index = bisect_right(received, arrival) - 1
        book, halted = timeline[index][1:] if index >= 0 else (None, False)
        matched = engine.match_ioc(
            book, side=position.side, action="sell", quantity=position.quantity, limit=position.price_tick,
            arrival_at=arrival, cutoff=cut, quantity_step=position.minimum_quantity,
            fee_coefficient=position.fee_coefficient, market_open=not halted, consume=False,
        )
        net = matched.gross - matched.fee - entry_gross - position.entry_fee if matched.outcome == "filled" else None
        status = matched.outcome if matched.outcome in ("filled", "partial") else matched.reason
        yield horizon, status, net


def _legacy(position, entry_gross, trade, timeline, yes_payout):
    """Replay the previous bracket on the same entry with conservative stream depth."""
    old = replace(position, yes_payout=yes_payout)
    data = trade["payload"]
    modeled = replay_exit_policy(
        old, timeline, ExitPolicy("legacy_bracket", 0),
        take_profit_fraction=Decimal(str(data.get("take_profit_fraction", ".5"))),
        stop_loss_fraction=Decimal(str(data.get("stop_loss_fraction", ".5"))),
        latency=SCALP_EXIT_LATENCY, depth_share=SCALP_DEPTH_SHARE,
    )
    if modeled.net_pnl is None:
        return None, modeled.reason or "unverified"
    return modeled.net_pnl + old.quantity * old.entry_price - entry_gross, None


def report(directory, since, as_of):
    directory = Path(directory)
    started, balance, strategy, trades = _journal(paper_path(directory), since, as_of)
    start = max(since, started) if started is not None else since
    decisions_path = scalp_data_path(directory)
    decisions, eligible = _decisions(decisions_path, start, as_of, strategy if strategy in POLICIES else STRATEGY_VERSION)
    attempted = {trade["slug"] for trade in trades if start <= trade["sent_at"] <= as_of}
    tape = tape_path(directory)
    outcomes, exits, legacy_missing = Counter(), Counter(), Counter()
    horizons = {horizon: {"net": ZERO, "positive": 0, "outcomes": Counter()} for horizon in HORIZONS}
    net = fees = eligible_net = actual_common = legacy_common = ZERO
    fills = closes = losses = wins = legacy_count = 0
    worst = None
    for trade in trades:
        data, slug = trade["payload"], trade["slug"]
        entry = data.get("entry") or {}
        if slug in attempted:
            outcomes[entry.get("outcome") or trade["state"]] += 1
        closed = trade["state"] == "closed" and start <= trade["closed_at"] <= as_of
        actual = as_decimal(data.get("net_pnl")) if closed else None
        if actual is not None:
            closes += 1
            net += actual
            if slug in eligible and slug in attempted:
                eligible_net += actual
            wins += actual > 0
            losses += actual < 0
            worst = actual if worst is None else min(worst, actual)
            fees += (as_decimal(entry.get("fee")) or ZERO) + (as_decimal(data.get("exit_state", {}).get("fees")) or ZERO)
            kinds = {event["kind"] for event in data.get("exit_events", [])
                     if (as_decimal(event.get("quantity")) or ZERO) > ZERO
                     and (event.get("match") is not None or event["kind"] == "settled")}
            exits.update(kinds or {"unknown"})
        position_data = _position(trade)
        if position_data is None:
            if actual is not None:
                legacy_missing["invalid_position"] += 1
            if slug in attempted and (as_decimal(entry.get("filled_quantity")) or ZERO) > ZERO:
                fills += 1
                for row in horizons.values():
                    row["outcomes"]["invalid_position"] += 1
            continue
        fills += slug in attempted
        position, entry_gross = position_data
        window, frames = load_exit_books(tape, trade, as_of)
        if window is None:
            if slug in attempted:
                for row in horizons.values():
                    row["outcomes"]["market_not_recorded"] += 1
            if actual is not None:
                legacy_missing["market_not_recorded"] += 1
            continue
        timeline = tuple(exit_timeline(window, frames, as_of=as_of))
        if slug in attempted:
            for horizon, outcome, mark in _markouts(position, entry_gross, timeline, as_of):
                row = horizons[horizon]
                row["outcomes"][outcome] += 1
                if mark is not None:
                    row["net"] += mark
                    row["positive"] += mark > ZERO
        if actual is None:
            continue
        if as_of < window.end:
            legacy_missing["window_still_open"] += 1
            continue
        yes = official_payout(tape, slug, window.start, window.end, as_of)
        legacy, reason = _legacy(position, entry_gross, trade, timeline, yes)
        if legacy is None:
            legacy_missing[reason] += 1
            continue
        legacy_count += 1
        legacy_common += legacy
        actual_common += actual
    for row in horizons.values():
        row["outcomes"] = dict(row["outcomes"])
    return {
        "strategy": strategy, "started_at": started, "as_of": as_of, "since": start, "balance": balance,
        "decisions": decisions, "attempted_windows": len(attempted), "filled_windows": fills,
        "eligible_without_attempt": len(eligible - attempted), "entry_outcomes": dict(outcomes),
        "realized_net_per_eligible_window": eligible_net / len(eligible) if eligible else None,
        "fill_rate": fills / len(attempted) if attempted else None, "worst_net": worst,
        "closed": closes, "wins": wins, "losses": losses, "net": net, "fees": fees, "exit_types": dict(exits),
        "latency_seconds": SCALP_EXIT_LATENCY, "depth_share": SCALP_DEPTH_SHARE, "markouts": horizons,
        "legacy_matched_trades": legacy_count, "actual_matched_net": actual_common,
        "legacy_matched_net": legacy_common, "legacy_exclusions": dict(legacy_missing),
        "wti_reference_comparison": _wti_reference_comparison(decisions_path, start, as_of, trades),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--directory", type=Path, default=WTI.directory(), help="WTI data directory, including exports")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.hours < 1:
        parser.error("--hours must be positive")
    now = time.time()
    data = report(args.directory, now - args.hours * 3600, now)
    if args.json:
        print(json.dumps(data, default=str, indent=2))
        return
    print(f"Oil D scalp PAPER ONLY | last {args.hours}h")
    if data["started_at"] is not None:
        stamp = datetime.fromtimestamp(data["started_at"], timezone.utc).isoformat()
        print(f"Active account {data['strategy'] or 'legacy'} since {stamp} | balance ${data['balance']:.4f}")
    else:
        print("No active paper account is recorded.")
    decisions = data["decisions"]
    print(f"Decision samples {decisions['samples']} | windows {decisions['sampled_windows']} seen, "
          f"{decisions['candidate_windows']} candidates, {decisions['eligible_windows']} eligible, "
          f"{data['attempted_windows']} attempted, {data['filled_windows']} filled")
    rest = decisions["screening_rest"]
    fresh_rate = "n/a" if rest["fresh_rate"] is None else f"{rest['fresh_rate']:.1%}"
    print(f"Screening REST | {rest['fresh']}/{rest['attempts']} fresh ({fresh_rate}) | {rest['used']} selected | "
          f"{rest['probes']} probes | outcomes {rest['results']}")
    if rest["seconds"]["samples"]:
        print(f"Screening REST latency | median {rest['seconds']['median']:g}s | p95 {rest['seconds']['p95']:g}s")
    recorded = decisions["screening_recorded"]
    recorded_rate = "n/a" if recorded["fresh_rate"] is None else f"{recorded['fresh_rate']:.1%}"
    print(f"Recorded REST screening | {recorded['fresh']}/{recorded['misses']} fresh ({recorded_rate}) | "
          f"{recorded['used']} selected | {recorded['eligible_windows']} eligible windows | "
          f"outcomes {recorded['results']}")
    comparison = data["wti_reference_comparison"]
    for cutoff, cohort in comparison["observed"].items():
        print(f"WTI {cutoff} observed | {cohort['screened_checks']} checks | {cohort['qualified_windows']} qualified windows | "
              f"{cohort['sent']} sent | {cohort['fills']} filled")
    same = comparison["same_observation_4s"]
    if same["qualified_windows"] or comparison["observed"]["4s"]["fills"]:
        print(f"Same 4s screens | {same['three_second_screen_windows']} windows qualified at 3s | "
              f"{same['incremental_screen_windows']} qualified only at 4s | {same['unknown_screen_windows']} unknown")
        filled = same["actual_fills"]
        print(f"Actual 4s fills | {filled['three_second_compatible']} had both observed ages within 3s | "
              f"{filled['four_second_dependent']} needed 4s at an observed check | {filled['unknown']} unknown")
    print(f"Entry outcomes {data['entry_outcomes']} | eligible windows with no attempt {data['eligible_without_attempt']}")
    if data["fill_rate"] is not None:
        print(f"Entry fill rate {data['fill_rate']:.1%} of attempted windows")
    print(f"Actual paper ${data['net']:+.4f} across {data['closed']} closes | "
          f"{data['wins']} wins, {data['losses']} losses | fees ${data['fees']:.4f}")
    if data["worst_net"] is not None:
        print(f"Worst closed trade ${data['worst_net']:+.4f}")
    if data["realized_net_per_eligible_window"] is not None:
        print(f"Realized per sampled eligible window ${data['realized_net_per_eligible_window']:+.4f}")
    print(f"Exit types {data['exit_types']} (a partial exit can count in several types)")
    print(f"Independent full-position sale marks | +{data['latency_seconds']}s latency | "
          f"{data['depth_share']:.0%} displayed WS depth | both modeled fees")
    for horizon, row in data["markouts"].items():
        print(f"  {horizon:2}s  net ${row['net']:+.4f} | {row['positive']} positive | {row['outcomes']}")
    print(f"Same-entry previous bracket proxy | {data['legacy_matched_trades']} matched | "
          f"scalp ledger ${data['actual_matched_net']:+.4f} | replay ${data['legacy_matched_net']:+.4f}")
    print(f"Bracket comparison exclusions {data['legacy_exclusions']}")


if __name__ == "__main__":
    main()
