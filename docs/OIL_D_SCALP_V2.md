# Oil D scalp-v2 paper experiment

`scalp-v2` is the next Oil D 15-minute WTI experiment for the execution paper account. It is **paper only**: the real-money pilot in [OIL_LIVE.md](OIL_LIVE.md) is unchanged and still trades with its own rules. Execution is modeled the same way as `scalp-v1`. The account uses WebSocket books, a 500 ms wait for a distinct confirming book and a 150 ms simulated order arrival. Fills take up to 25% of displayed depth, entry fees come from the market's fee coefficient, and positions close on official settlement. `scalp-v1` remains available and unchanged.

## What changes and why

| Rule | scalp-v1 | scalp-v2 | Reason |
| --- | --- | --- | --- |
| Buy limit | The first ask the signal saw | The highest price that still leaves Oil D's 2¢ edge after the entry fee, capped at 90¢ | Freezing the first ask turns away the trade whenever the price moves the signal's way, which is when the signal was right. Six of the first seven v1 signals expired this way. |
| WTI move | A 15-second move in the signal direction is required | Recorded, not required | By the time the batched settlement price shows a 15-second move, the book has already repriced. Requiring the move means buying late. |
| WTI price age | Within 10 seconds | Both the model input and the scalp reference within 3 seconds | When the reference is stale, the model sees an "edge" that is only old information. |
| Exit | 3¢ net target, 6¢ adverse stop, 60-second timeout | Hold to official settlement; take profit only at half the remaining upside; no stop or timeout | A taker round trip at 50¢ costs about 4.75¢ in fees plus the spread, against a 3¢ target. Settlement charges no exit fee, and the model forecasts the settlement price, not the next minute. |
| Exit depth at entry | Bids must cover the position | Not required | A position held to settlement does not need bids to sell into. |
| Latest entry | 70 seconds before the window ends, so the 60-second hold fits | Set by the desk's entry cutoff, 90 seconds before the end | Removing the hold removes the reason for the earlier cutoff. |

The signal itself, sizing (one contract), the 40¢ entry floor, the 2¢ spread limit, the $10 entry cap, the $20 loss limit and one attempt per contract are the same as v1.

Every sampled decision now also records model B's (fast volatility) fair value on the same inputs. This lets the edge check compare B against D without a second account.

## Edge check

The edge check is read-only. It answers whether signals made money at the prices that were actually available. For the first sampled signal on each contract, for D and for B, it walks the recorded WebSocket books after the signal and holds one contract to settlement under four entry rules:

* `dry_run`: the signal's own ask, filled instantly (the idealized replay);
* `frozen_ask`: the first fresh later book at or below the signal ask (v1);
* `fair_cap`: the first fresh later book at or below the fair-value limit (v2);
* `available`: the first fresh later book at any ask.

It also gives Brier scores for D, B and the book's own mid on every sampled decision whose contract has settled. Run it on the VM:

```bash
cd ~/nfl-fair-value
sudo docker compose exec -T wti-live-worker python -m backend.wti.oil_d_edge_check --hours 24
```

Add `--json` for each signal. If `available` loses money, the edge is gone by the time an order can arrive, and no entry rule will fix that. If `fair_cap` makes money where `frozen_ask` misses, v2's limit is recovering the missed trades. B's comparison uses decisions recorded after this release.

## Start scalp-v2

Starting a baseline archives the current paper ledger (kept as `paper-archive-*.sqlite3` in the same volume) and restarts the account at $100. Live entries must stay paused, and neither account can have an unresolved position.

```bash
cd ~/nfl-fair-value
sudo docker compose stop wti-live-worker
sudo docker compose run --rm --no-deps wti-live-worker \
  python -m backend.wti.oil_d_paper --start-scalp-baseline --strategy scalp-v2
sudo docker compose up -d --no-deps --wait --wait-timeout 90 wti-live-worker
sudo docker compose exec -T wti-live-worker python -m backend.wti.oil_d_paper --hours 1
```

The report's first line shows `scalp-v2`. To return to v1, use the same steps with `--strategy scalp-v1`. The Discord `/oilpaperlivetest` commands, the quote coverage report and the scalp report follow whichever experiment is active.

## Go / no-go before live

Run at least three active WTI sessions, then compare v2's paper ledger and the edge check over the same period:

* fills per qualifying signal well above v1's 1 in 7;
* positive net P&L after fees on the paper ledger, and `fair_cap` positive in the edge check;
* `available` close to `fair_cap`, which means the edge survives what is really on offer;
* B against D: whichever has the lower Brier score and positive `fair_cap` P&L is the model to carry forward.

Pointing the real-money pilot at these rules is a separate change.
