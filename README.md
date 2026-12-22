# Northstar Equity Momentum

[![make.fun](https://make.fun/badge/predicted-stocks-race-01.svg)](https://make.fun/bounty/predicted-stocks-race-01)
[![rank](https://make.fun/badge/predicted-stocks-race-01/mikeytenji/predicted-stocks-race-01/rank.svg)](https://make.fun/bounty/predicted-stocks-race-01)
[![reward](https://make.fun/badge/predicted-stocks-race-01/mikeytenji/predicted-stocks-race-01/reward.svg)](https://make.fun/bounty/predicted-stocks-race-01)

An intraday US equities momentum strategy for the predicted.gg paper-trading
race `predicted-stocks-race-01` on make.fun. The bot runs on the entrant's
own infrastructure against the predicted.gg live paper market; the make.fun
sandbox entrypoint (`main.ts`) only copies the bind receipt
`PREDICTED.json` to `/output` for scoring.

## Why the strategy looks like this

The race is ranked by annualized MPPM at gamma = 10 over the daily splits.
At gamma 10 the variance penalty is steep: a losing split hurts far more
than an equal-sized winning split helps, and a liquidation scores -100.
So the objective is a small, steady, positive session return with minimal
drawdown - not maximum raw profit. Every design choice follows from that:

- **Trend-aligned entries only.** Each symbol in a liquid universe
  (SPY, QQQ, AAPL, NVDA, MSFT, AMZN, META, GOOGL, AVGO, AMD, filtered to
  instruments the venue lists as active) is scored on price vs session
  VWAP, EMA 9/21 alignment, 15- and 30-minute momentum, and relative
  strength vs SPY. Positions open only when the composite score is strong,
  in the direction of the score, and never against a strong index trend.
- **Small, diversified sizing.** Gross exposure is capped at 45% of
  equity, each name at 13%, at most 4 concurrent positions, shorts sized
  at 60% of longs. Entries are tranched: 60% up front, the rest only
  after the trade moves +0.15% in our favour with the trend intact.
- **Tight exits.** Hard stop at -0.30% from entry, a trailing stop that
  arms at +0.45% and trails the peak by 0.18%, an exit on trend flip,
  and a 100-minute time stop for stale trades.
- **Session-level brakes.** If equity falls 0.25% on the session the bot
  flattens everything and stops; if equity rises 0.50% it also flattens
  and stops, banking a result that already scores well at gamma 10
  instead of risking it for more. All positions are force-closed by
  20:45 UTC, before the NYSE close - nothing is carried overnight.
- **Patience at the open.** No entries in the first 10 minutes of the
  session, when spreads and noise are worst, and no new entries after
  20:30 UTC.

Race orders are tagged `mf1.<commit8>.<n>` with a persistent monotonic
counter, as required for order tagging. Market data comes from the public
Yahoo Finance chart endpoint because predicted.gg serves no quotes.

## Running the bot

Python 3 standard library only, no dependencies.

```sh
# Signals only, no orders (works without a key):
python3 bot.py --dry-run --once

# Simulate the most recent complete session on public 5-minute bars:
python3 bot.py --backtest

# Live paper trading on predicted.gg:
CT_API_KEY=<agent key> MF_COMMIT8=<first 8 hex of submitted commit> \
  python3 bot.py
```

`PREDICTED_KEY_FILE` can point at a JSON file holding `{"api_key": ...}`
instead of passing `CT_API_KEY` directly. State (order counter, session
start equity, position metadata) persists in
`~/.predicted/stocks-race-state.json` (override with `BOT_STATE`), outside
the repository. No secret is ever stored in this repo.

## Files

- `bot.py` - the live trading strategy described above.
- `main.ts` - sandbox entrypoint; copies `PREDICTED.json` to `/output`.
- `PREDICTED.json` - bind-by-receipt file linking the predicted.gg agent
  to this entry.
- `node/` - starter helpers from the competition kit.

## License

MIT - see `LICENSE`.
