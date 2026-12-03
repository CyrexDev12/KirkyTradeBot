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
