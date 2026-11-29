# Oil D paper trading handoff

## Running configuration

The Azure VM runs the `scalp-v1` Oil D paper account for 15-minute WTI Up/Down contracts. Its $100 baseline started on Nov 26, 2026 at 12:24 p.m. Arizona time. On Nov 28 at 4:53 p.m. Arizona time, both workers were healthy, the paper account was flat at $99.94, and the real-money pilot was paused and flat. A recorded live pause is required for new paper entries.

| Azure service | Image | Role |
| --- | --- | --- |
| `wti-worker` | `nfl-wti-reference:6df3e6737d72` | Records the WTI prices from every successful one-second history fetch that the desk already makes. Cached reads reuse the original timestamps. |
| `wti-live-worker` | `nfl-oil-d-short-wait:fcfa0ae3318b` | Runs the execution paper account, shares the WTI WebSocket, and records first fresh books, at-limit books, lookup durations, and fills. |

## Entry and exit rules

- Oil D first requires 2¢ of modeled settlement edge per contract after the estimated entry fee. It then requires an ask of at least 40¢, a spread of at most 2¢, and a 15-second WTI move in the signal direction. The latest WTI price must be at most 10 seconds old. The earlier price must be between 15 and 18 seconds before that latest price.
- The signal freezes its side and buy limit. The paper account requests one contract, rounded down to the exchange increment, and models 25% of displayed depth. It allows one order attempt per 15-minute contract and one unresolved position at a time. The account cap is $10 per entry including the fee reserve, and the realized loss limit is $20.
- The paper worker starts looking for a distinct confirming book 500 ms after the signal. The signal keeps its original expiry, normally eight seconds after creation and earlier near the contract cutoff. The confirming book must be at most three seconds old by receipt and five seconds old by venue timestamp. The worker rechecks the market, reference, price, spread, size, and modeled edge before sending.
- WebSocket books wake the evaluator. If a qualifying new book is still unavailable 500 ms after readiness, the worker can make one deadline-bound REST request through the shared public budget. A fresh book above the original cap is recorded as fresh and the bot waits for another quote. The simulated IOC still arrives 150 ms after it is sent.
- Exit rules use a 3¢ modeled net target, a 6¢ adverse executable mark, or a 60-second time exit. Unfilled exit quantity can remain open until official settlement. Reports flag gaps in quote coverage.

## What the paper data shows

The seven qualifying signals captured through the Nov 27 early close spanned five contracts. One paper order filled and closed for a $0.06 net loss. Six signals expired with missing WTI confirmation as the last recorded blocker. They spanned five contract windows, four of which received no order.

The last skipped signal was DOWN with an 82¢ cap. The first later WebSocket book asked 88¢ approximately one second after the signal, and a later book asked 91¢ around 1.90 seconds after it. The replay found zero fresh books at or below 82¢ through expiry.

Replaying all seven signals on the recorded WebSocket tape produced two simulated fills with the 2-second wait and the same two with the 500 ms wait. Both replays used the current WTI retry logic and the original expiry. The 500 ms version found a book at or below the cap sooner in four of the five cases where such a book appeared. Counterfactual REST responses and exit P&L are outside that comparison.

Before the WTI recorder rollout, the newer recorded price arrived in batches about 13.3 seconds apart at the median, while most adjacent source timestamps were one second apart. The short matched sample around the rollout showed a price within 10 seconds on 25 of 53 sampled seconds before and 32 of 53 after. The actual Oil D checks were 5 of 9 on each side. The active post-change sample lasted 54 seconds. The shorter-wait deployment was verified on Saturday, Nov 28 while the market was closed and had zero new qualifying signals at handoff.

## Read the reports

Run these commands from the application directory on Azure. The reports read the existing journals and can run while the workers are online.

```bash
cd ~/nfl-fair-value
sudo docker compose ps wti-worker wti-live-worker bot
sudo docker compose exec -T wti-live-worker python -m backend.wti.oil_d_paper --hours 24
sudo docker compose exec -T wti-live-worker python -m backend.wti.oil_d_quote_coverage --hours 24 --json
sudo docker compose exec -T wti-live-worker python -m backend.wti.oil_d_scalp_report --hours 24
```

- The paper journal reports orders, fills, closes, realized balance, and terminal skip reasons. Add `--json` for per-order execution details. The Discord command `/oilpaperlivetest status` shows the paper worker heartbeat and balance. Its configured channel receives orders, fills, skipped signals, exits, and an activity summary every 15 minutes.
- The quote report shows any fresh confirming book and the first fresh book at or below the original limit. The `at_limit` section covers the shorter-wait run and gives signal-to-book and ready-to-book timing, source, orders sent, and fill rates per tracked signal and per sent order. A fill means a positive simulated matched quantity. Trade rows also show full, partial, or zero fills. An at-limit quote can still fail the final checks or disappear before simulated arrival.
- The scalp report shows sampled screen outcomes and the number of distinct contracts, along with actual closes and short-horizon bid evidence. Repeated screening skips can occur on the same contract. A terminal entry skip means a signal passed screening and was held for confirmation before expiring or failing a later check. During closed hours, the activity summary can show many checks with no open contract.

All data paths are on the persistent predictions volume.

| Data | Container path |
| --- | --- |
| Paper account, trades, terminal skips, and status | `/data/wti/paper-execution/paper.sqlite3` |
| WTI reference samples and screening checks | `/data/wti/replay/oil-d-scalp.sqlite3` |
| Book confirmation, at-limit timing, and lookup duration | `/data/wti/replay/oil-d-quote-coverage.sqlite3` |
| Recorded WTI quotes, trades, and market windows | `/data/wti/replay/tape.sqlite3` |

## Deployment and recovery

- Build the Azure bundle from a clean checkout of the intended `main` commit with `python3 deploy/package.py --output .deploy/nfl-oil-d-paper-limits-azure.zip`. The packager reads the working tree and labels the bundle with `HEAD`. Follow the Azure update runbook for upload, backup, and verification. The running images above were installed as targeted Compose overrides. Use the image list to verify which build is active after a future bundle deployment. [Azure update runbook](../deploy/UPDATE_AZURE.md)
- The WTI recorder lives in `wti-worker`. The paper wait, entry execution, and quote reporting live in `wti-live-worker`. Check both container health and the paper heartbeat in the journal after deploying. Container health alone checks the shared service, while the paper report verifies its own heartbeat and `scalp-v1` baseline.
- Preserve the existing predictions and Discord state volumes and `.secrets` on the VM. The reporting schema changes add tables alongside the existing data. `--start-scalp-baseline` initializes a new experiment by archiving the previous ledger. Routine updates use the existing baseline. Use the saved previous image or the update runbook’s rollback on failure. [Live and paper operations](OIL_LIVE.md)

On the next active session, record the number of screened contracts, qualifying signals, at-limit confirmations, orders, and fills. Compare at-limit timing and actual fills for the same report window. Inspect WTI age and the final skip reason before attributing a missed entry to the book or the shorter wait.
