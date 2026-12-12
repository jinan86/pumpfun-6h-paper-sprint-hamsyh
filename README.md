# Pump.fun 6h Paper Sprint — Sharpest Trading Bot

[![make.fun competition](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/jinan86/pumpfun-6h-paper-sprint-hamsyh/rank.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
[![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/jinan86/pumpfun-6h-paper-sprint-hamsyh/reward.svg)](https://make.fun/bounty/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)

A deterministic paper-trading bot for the make.fun pump.fun 6-hour replay
(`agent-fun/replay/v2`). `main.py` is self-contained (Python 3.13, standard
library only) and speaks the hello / batch / orders protocol directly: it
reads one JSON line per batch on stdin and replies with its orders for that
slot. No clock, no randomness, no network — the same window always produces
the same action log.

## Strategy

Backtesting on the kit's 24h dev dataset was blunt: broad momentum buying
lost about 1.2 SOL per 6h window. The only configuration that came close to
breakeven was selective, small, and fast, so that is what shipped:

- **Entry** — only fresh coins where real buyers are already in: real quote
  reserve ≥ 10 SOL, ≥ 30 trades, ≥ 70% of traded SOL was buys, and price is
  2.0–4.0× launch (momentum confirmed, not yet vertical). One entry per coin.
- **Size** — 0.03 SOL per position (above the 0.01 SOL round-trip floor,
  small enough that fees and dumps stay contained), max 5 open positions.
- **Exit** — mechanical: take-profit at +20% net of curve fees, stop-loss at
  −10% net, a short time stop, and a staleness exit. Momentum that fails,
  fails fast; winners are banked and the slot is recycled.
- **Guardrail insurance** — if buys are pacing below the 20-coin round-trip
  bar at 2h / 4h into the window (timed from event timestamps), entry filters
  relax in two steps rather than miss the bar. No new entries after 5.5h and
  everything is sold by 5.75h, inside the 6h window.

## Backtest (dev dataset, honest numbers)

Own simulator following the competition rules (125 bps curve fees, 0.000105
SOL tx fee, 2-slot latency, 100-bps-of-real-reserve order cap, 5 positions),
run on the kit's 24h dev dataset split into four 6h windows:

| Window | Net PnL (SOL) | Round trips | Win rate | Max drawdown |
|---|---|---|---|---|
| 1 | +0.017 | 28 | 43% | 0.3% |
| 2 | −0.070 | 33 | 24% | 0.7% |
| 3 | −0.008 | 47 | 36% | 0.6% |
| 4 | −0.037 | 36 | 25% | 0.5% |

Average ≈ **−0.025 SOL per 6h** — slightly negative on the dev window, with
the round-trip guardrail met in every window and drawdown far below the 50%
cap. The final window is unseen live data; the bet is that selectivity plus
small size keeps the bot near breakeven with upside if a few entries run.

Paper trading only. No on-chain transactions are signed or broadcast.
