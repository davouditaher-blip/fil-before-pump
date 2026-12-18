# Live-trading readiness gate

## Current safety state

- Live exchange execution is not implemented. `execution_safety.LIVE_EXECUTION_IMPLEMENTED` is hard-coded to `False`.
- Setting `LIVE_ORDERS_ENABLED=1` cannot arm live orders.
- Paper state mutation is opt-in only: `PAPER_TRADING_ENABLED=1`.
- Paper mutation is blocked by default because `PAPER_TRADING_KILL_SWITCH` defaults to `1`.
- The global `EMERGENCY_STOP=1` overrides paper opt-in.
- The paper simulator accepts only timestamped Binance, Bybit, or Gate USDT-futures prices no older than 120 seconds. Missing, stale, future-dated, malformed, or unsupported-source prices fail closed.
- The simulator never uses the plan's cached `price_usd` as a substitute for a fresh futures quote.
- Paper state remains `PAPER_ONLY`; `orders_enabled` must remain `false`.

## Paper Trading accounting and reporting

- Entry and exit fills include a conservative provisional 5 bps slippage allowance per side (`SLIPPAGE_RATE=0.0005`) in addition to the 5 bps taker fee per side.
- Long entries are filled above the observed market quote; long exits are filled below it. Stop sizing includes adverse exit slippage and both taker fees.
- Open-position equity marks include estimated exit slippage and exit fees. Closed records retain market trigger price, simulated fill price, entry/exit slippage cost, fees, gross PnL and net PnL.
- `summary.performance` reports net profit, Profit Factor, maximum peak-to-trough drawdown, accounted closed-trade count, win rate, expectancy and total modeled slippage. Legacy/unaccounted positions are excluded from these metrics and counted separately.
- Profit Factor is undefined (`null`) when there are no losing closed trades; it must not be interpreted as a pass until a meaningful sample exists.
- The 5 bps slippage assumption is a conservative placeholder, not a measured venue-specific estimate. Before any live-trading proposal, replace or validate it against observed spread, order size, volatility and venue execution data.

## Required paper-forward evidence before any live-execution proposal

All conditions below must pass; a high win rate alone is not sufficient.

- [ ] At least 90 consecutive calendar days of forward paper observations.
- [ ] At least 100 fully closed, uniquely identified paper positions.
- [ ] Positive net expectancy after taker fees and a separately measured or conservatively modelled slippage allowance.
- [ ] Profit factor of at least 1.20 after all costs.
- [ ] Maximum peak-to-trough equity drawdown no greater than 5%.
- [ ] No breach of the 1% account-risk-per-position cap, 4x leverage cap, 3% stop-loss cap, 10-position cap, or 3 USDT daily realized-loss limit.
- [ ] Zero entries from stale/missing prices, unsupported venues, malformed risk inputs, or non-`PAPER_READY` signals.
- [ ] Zero duplicate entries, unintended same-cycle re-entries, or unaccounted position records.
- [ ] Corrupt-state, restart/recovery, lock contention, API timeout, rate-limit, and data-gap scenarios all fail safely and are evidenced in CI.
- [ ] An independent review of the exchange adapter, order sizing, reduce-only exits, liquidation distance, funding, precision/lot-size filters, rate limits, retries/idempotency, and reconciliation has passed.
- [ ] Exchange testnet/sandbox verification has passed without real funds.

## Approval sequence

1. Complete the forward paper evidence above and publish the metrics/report artifact.
2. Review and approve a separate live-execution design and adapter; do not reuse paper functions as an order router.
3. Keep the global emergency stop active while configuring exchange permissions. Use trade-only permissions; withdrawals must never be enabled.
4. Require a separate explicit owner approval to arm a minimal-size live pilot.
5. Increase size only after the pilot is reconciled and independently reviewed.

## Emergency stop

Set `EMERGENCY_STOP=1` to block execution controls globally. Set `PAPER_TRADING_KILL_SWITCH=1` to block paper-state updates. Both controls override `PAPER_TRADING_ENABLED=1`. The paper kill switch defaults to ON.

This checklist is a readiness gate, not permission to trade. No workflow in this change runs a scan, backfill, paper simulation, or live order.
