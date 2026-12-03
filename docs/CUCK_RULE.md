# The cuck rule (oil)

The cuck rule is an **opt-in hourly leg for the Oil D live pilot** (`wti-live-worker`, `/oil-live`). A short historical replay reported positive modeled returns after entry fees on hourly WTI markets.

Oil D's 15-minute strategy is unchanged. The cuck rule *adds* entries on the WTI hourly market, which Oil D did not trade before. Both legs share the pilot's limits: one open position at a time, $1 maximum per entry, and the pilot loss limit. The code is in `backend/wti/cuck.py` and `Pilot.scan_cuck_entry`.

## The rule

* **Hourly windows only.**
* **Only in the last 12 minutes of the hour,** up to 30 seconds before the end.
* **Buy the side where Oil D's fair value (the market blend) beats the ask by 11¢ or more after the entry fee.** That is 10¢ of edge plus 1¢ allowed for slippage.
* **The ask at signal time is between 10¢ and 90¢.**
* **The live leg holds to official settlement** without a take-profit bracket or stop.
* **The live pilot applies its $1 entry cap and loss limit.** The same news and price-shock entry holds as Oil D's 15-minute entries apply.
* **The buy order is immediate-or-cancel at the fair-value limit**, using a fresh REST order book. The worker checks the hourly market at most once every two seconds during its entry window.

The live worker reads `WTI_CUCK_MIN_EDGE` (0.11), `WTI_CUCK_LAST_SECONDS` (720), `WTI_CUCK_STOP_BEFORE_END` (30), and `WTI_CUCK_PRICE_RANGE` (0.10–0.90) from its environment. On the VM, the live worker loads these settings from `.secrets/wti-live.env`. Add `CUCK` to `WTI_MODELS` in the oil desk worker's environment to run the separate paper model.

## Why

The reported replay used Polymarket's minute-level ask history and official outcomes from Nov 23 to Dec 2, 2026. The included `scripts/cuck_backtest.py` downloads 15-minute and hourly history and evaluates this hourly rule. It models one contract on the first qualifying signal per hour and holds to settlement. Each run reports a chronological split of the days with modeled trades.

Reported replay results for one contract per window after modeled fees follow.

| Oil price the model sees | Fill | Trades | Won | Per $1 contract | First 60% of days | Last 40% of days |
| --- | --- | --- | --- | --- | --- | --- |
| Same time as the ask | ask + 1¢ | 46 | 96% | +21.2¢ | +16.4¢ | +29.4¢ |
| Same time as the ask | next minute's ask | 46 | 96% | +18.2¢ | +14.0¢ | +25.3¢ |
| 1 minute older | ask + 1¢ | 53 | 89% | +17.7¢ | +13.3¢ | +23.8¢ |
| 1 minute older | next minute's ask | 53 | 89% | +15.7¢ | +11.4¢ | +21.7¢ |
| 2 minutes older | ask + 1¢ | 65 | 77% | +9.8¢ | +4.5¢ | +19.5¢ |

## Limits

* The reported history covers nine trading days. The later days come from the same short dataset.
* The minute-level history lacks order-book depth and cannot show whether a live IOC would have filled. An ask plus 1¢ and the next minute’s ask are modeled execution prices.
* The replay uses approximate price alignment and omits live news holds, risk checks, and competition for the single pilot position. Its trade counts and modeled returns do not establish live fill rates or profitability.

Run the same hourly replay with a 60-second reference lag using the following command.

```bash
python scripts/cuck_backtest.py --start 2026-11-23 --end 2026-12-03 --lag 60 --cache data/cuck-history.json
```

## Live

The hourly leg is off by default. To opt in, set `WTI_LIVE_CUCK=true` in the VM's `.secrets/wti-live.env` and recreate `wti-live-worker` using the [live update procedure](OIL_LIVE.md#pausing-and-updating). Any existing pause stays in effect. Either leg waits while the other holds the pilot's one open position. An hour whose start already has a live trade is skipped.

`/oil-live status` shows a "Cuck rule" line with the latest hourly check. Open positions read "cuck rule · hourly · held to settlement".

The 15-minute leg is on by default. Setting `WTI_LIVE_15M=false` stops new 15-minute entries. Existing positions continue under management even when their entry flag is off.

## The cuck chair: `/sendtocuckchair`

`/sendtocuckchair` pauses new entries on the Gold and Natural Gas paper desks. Only Administrators in the configured server can use it. Open positions keep being managed, exited, and settled. Oil and retired desks stay under their existing controls.

`/sendtocuckchair release:True` removes the chair's pauses. Any separate entry pause remains in effect. Gold and Natural Gas read the shared halt file at `data/control/halts.json`. The bot calls `POST /api/control/cuckchair` with the paper operator token, and `GET /api/control` shows the current pauses.
