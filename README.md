# SOL Paper Breakout — trend-following bot for hourly Solana bars

[![make.fun · u-bryanphan-solana-1h-bar-paper-e74995a9](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/xtractea/sol-paper-1225a/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/xtractea/sol-paper-1225a/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9)

Paper money only: simulated capital on make.fun's `solana-bars-1h`
template (`bars-forward-72h`, ranked by `net_pnl`). No real funds are
traded.

## Strategy

Concentrated breakout trend-following: at most three positions, only
in symbols proving a trend right now — closing through their recent
18-hour high range, or riding a fast-over-slow EMA stack with
positive six-hour drift, without an exhausted RSI. Entries are
refused when market breadth is poor (under 40% of symbols above
their slow EMA); in that regime the bot sits in cash instead of
riding the basket down. Position size shrinks as hourly volatility
rises, and the deployed budget scales with breadth.

Risk controls: 10% cash floor, per-name weight ceiling under the
venue cap, hard stop at -6% of cost, ATR-scaled trailing stop from
the peak close, EMA-breakdown exit, dead-money exit after 36 bars,
half the position banked at +12%, an 8-bar rebuy cooldown after any
exit, and SOL/JITOSOL treated as one correlated exposure. A
late-window catch-up keeps the minimum-trades guardrail fed with
small trend-aligned orders.

Deterministic and offline: no clock, no environment, no randomness.

## Layout

- `main.py` — the bot (strategy + bookkeeping).
- `vendor/makefun_bars.py` — the Python SDK shim for
  `agent-fun/bars-replay/v1`, copied from an earlier entry of ours
  built on the same house template, unmodified.
