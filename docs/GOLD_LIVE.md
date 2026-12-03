# Gold live pilot

The Gold pilot trades verified 15-minute Gold Up/Down markets. It starts with entries paused and has a separate journal, credential file, and Discord channel. Historical Gold paper data remains available through `/gold-account` and `/gold-results`.

## Discord

An administrator in the configured server can use these commands.

| Command | Action |
| --- | --- |
| `/gold-live channel destination:#gold-live` | Choose the channel for live orders, fills, and alerts. |
| `/gold-live status` | Check the worker, entry state, position, and pilot limits. |
| `/gold-live history` | See the last 10 filled entries. |
| `/gold-live chart time:24h` | See the realized account balance and P&L once a pilot is configured. |
| `/gold-live off` | Pause new entries while the worker manages existing orders and exposure. |

## Deployment and entry controls

The `gold-live-worker` service reads `.secrets/gold-live.env` on Azure. For an approved account, set `GOLD_LIVE_KEY_ID` and `GOLD_LIVE_SECRET_KEY` in that VM-only file. Set `GOLD_LIVE_ENABLED=true` when preparing the account. `GOLD_LIVE_BUDGET_USD` defaults to a $12 ceiling. The operator chooses the actual starting allocation. A funded pilot allows up to $1 per entry including its fee reserve, one open position or unresolved order, and a $2 pilot loss limit.

Set the Discord channel, pause Oil D live entries and confirm both journals are flat before configuring a funded Gold pilot. Gold and Oil D share the VM's public request budget. One real-money pilot can be armed at a time. Oil D paper continues independently.

```bash
docker compose up -d --no-deps --force-recreate gold-live-worker
docker compose exec -T gold-live-worker python -m backend.gold.live_worker --begin-pilot gold-pilot-1 --budget-usd 12
```

The worker checks exchange buying power, positions, and working orders before recording the starting allocation. That step leaves entries paused. When the VM operator is ready to arm the funded pilot, use `docker compose exec -T gold-live-worker python -m backend.gold.live_worker --resume-operator-pause`. Use `/gold-live status` to verify the new state.

Entries require a fresh Gold WebSocket book and current settlement-index inputs with a PAXG cross-check. Entry scans use the WebSocket book without a second REST order-book polling loop. The worker can make budgeted requests for reference prices, market verification, exposure management, and official settlement.

## Gold execution paper account

Use `/gold-paper channel destination:#gold-paper` to route simulated orders, fills, skips, and activity summaries to a separate channel. `/gold-paper status`, `/gold-paper chart`, and `/gold-paper history` show the $100 simulated account and its last 10 filled entries. `/gold-account` and `/gold-results` still read the historical Chief Gold desk.

The paper worker uses the same 15-minute Gold point-settlement model as the live pilot. Both retain the former Chief desk's PAXG cross-check, after-fee entry filter, price band, take-profit and stop-loss brackets, and fair-value early exit. The execution test uses live-pilot limits of $1 per entry, a $2 loss threshold, and one active order or position. The old desk covered several horizons and sized positions as a fraction of its balance.

Gold paper uses the market-data access already available inside the WTI worker. It checks a fresh Gold book after the signal is ready, keeps the original limit, models a 150 ms order transit, matches displayed depth in venue lot sizes, and waits for official payouts. Fills and fees are simulated. The paper account accepts new entries while Gold real entries are paused. Its journal is stored at `/data/gold/paper-execution/paper.sqlite3`.
