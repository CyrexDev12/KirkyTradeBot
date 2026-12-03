# The cuck rule (oil)

The cuck rule is **Oil D's hourly leg in the live pilot** (`wti-live-worker`, `/oil-live`). It is the only oil strategy that has made money after fees on Polymarket's real prices, and it held up on data it was not tuned on.

Oil D's 15-minute strategy is unchanged. The cuck rule *adds* entries on the WTI hourly market, which Oil D did not trade before. Both legs share the pilot's limits: one open position at a time, $1 maximum per entry, and the pilot loss limit. The code is in `backend/wti/cuck.py` and `Pilot.scan_cuck_entry`.

## The rule

* **Hourly windows only.** The 15-minute oil markets showed no edge at any threshold, even with perfect timing.
* **Only in the last 12 minutes of the hour,** up to 30 seconds before the end.
* **Buy the side where Oil D's fair value (the market blend) beats the ask by 11¢ or more after the entry fee.** That is 10¢ of edge plus 1¢ allowed for slippage.
* **Asks between 10¢ and 90¢.**
* **Hold to official settlement.** There is no take-profit bracket and no stop. The desk still sells early if the market bids more than the model's value plus 1¢, after the fee.
* **Sizing and risk follow the live pilot's limits:** $1 maximum per entry and the pilot loss limit. The same news and price-shock entry holds as Oil D's 15-minute entries apply.
* **Execution:** an immediate-or-cancel buy at the fair-value limit, using a fresh REST order book. Each hour is checked about every 2 seconds during its last 12 minutes.

Each setting can be changed in `.env`: `WTI_CUCK_MIN_EDGE` (0.11), `WTI_CUCK_LAST_SECONDS` (720), `WTI_CUCK_STOP_BEFORE_END` (30), `WTI_CUCK_PRICE_RANGE` (0.10-0.90). `WTI_LIVE_CUCK=false` turns the hourly leg off. An optional paper account runs the same rule on the oil desk: add `CUCK` to `WTI_MODELS`.

## Why

Polymarket publishes each market's best ask on both sides, minute by minute, at `/v1/price-history`. Every WTI 15-minute and hourly window from Nov 23 to Dec 2, 2026 was replayed: 889 windows, 696 of them 15-minute and 170 hourly, with each one's official outcome. In the replay, every rule buys one contract on its first signal in a window and holds to settlement. Rules were ranked on the first 60% of days and judged only on the last 40%.

* **15-minute markets:** Oil A, B, C and D lost money at every edge threshold once the oil price was even a minute stale. They also broke even at best with perfect timing. This is where the old Oil D scalp traded.
* **Hourly markets, last 12 minutes:** the market is slow to catch up when oil has moved well away from the line. Buying when Oil D sees a large edge paid off in both halves of the data. It still paid off when the model was given an oil price one or two minutes older than the market's.

`scripts/cuck_backtest.py`, one contract per window, after fees:

| Oil price the model sees | Fill | Trades | Won | Per $1 contract | First 60% of days | Last 40% of days |
| --- | --- | --- | --- | --- | --- | --- |
| Same time as the ask | ask + 1¢ | 46 | 96% | +21.2¢ | +16.4¢ | +29.4¢ |
| Same time as the ask | next minute's ask | 46 | 96% | +18.2¢ | +14.0¢ | +25.3¢ |
| 1 minute older | ask + 1¢ | 53 | 89% | +17.7¢ | +13.3¢ | +23.8¢ |
| 1 minute older | next minute's ask | 53 | 89% | +15.7¢ | +11.4¢ | +21.7¢ |
| 2 minutes older | ask + 1¢ | 65 | 77% | +9.8¢ | +4.5¢ | +19.5¢ |

The live desk reads the oil price a few seconds late, so it sits between the first two rows and the "1 minute older" rows. That is about 5–7 trades a day.

## Limits

* **Nine trading days is a short history.** Paper-trade it before real money.
* **The history gives the top-of-book price, not its size.** The few hourly books checked live had 10–20 contracts at the top, which covers $1–5 trades.
* **The edge comes from the hourly market being slow.** If more traders start pricing it quickly, it will shrink. Rerun the backtest weekly:
  ```bash
  python scripts/cuck_backtest.py --start 2026-11-23 --end 2026-12-10 --lag 60 --cache data/cuck-history.json
  ```

## Live

The hourly leg trades whenever the live pilot's entries are on. It is on by default (`WTI_LIVE_CUCK=true`). It shares the pilot's single open position, so a 15-minute Oil D trade that is still open blocks a cuck entry, and a cuck position blocks 15-minute entries until it settles. An hour whose start already has a live trade is skipped.

`/oil-live status` shows a "Cuck rule" line with the latest hourly check. Open positions read "cuck rule · hourly · held to settlement".

The 15-minute leg showed no edge in the backtest. To run only the cuck rule, set `WTI_LIVE_15M=false`. Oil D's 15-minute entries stop, and the hourly leg and any open position carry on. It is on by default, so Oil D trades both legs.

## The cuck chair: `/sendtocuckchair`

`/sendtocuckchair` benches every bot except oil: NFL, BTC spot, crypto Up/Down, gold and natural gas. Only Administrators in the configured server can use it.

A benched bot stops opening new trades. Its open positions keep being managed, exited and settled, so nothing is stranded. Oil keeps trading, which covers the cuck rule, the other oil models and the oil live pilot. `/sendtocuckchair release:True` lifts the benches the chair set. A bot that was already paused for another reason, such as `/paper-pause` on NFL, stays paused.

How it works: NFL uses its existing engine pause. The other bots read a shared halt file at `data/control/halts.json` before each new entry. The bot calls `POST /api/control/cuckchair` with the paper operator token, and `GET /api/control` shows what is benched.
