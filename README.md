# solana-1h-bars-sprint

[![make.fun · u-vinzsenzo-solana-1h-bars-sprint-7b8f6397](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/aygal01/solana-1h-bars-sprint/rank.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/aygal01/solana-1h-bars-sprint/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

A deterministic washout dip-rotation bot for make.fun's hourly Solana
OHLCV bars replay harness (`agent-fun/bars-replay/v1`), built for the
72-hour forward net-PnL window. Single file, Python standard library
only: `main.py` speaks the line protocol directly.

## Strategy

- **Cash by default.** Hourly momentum-chasing bled fees in the dev
  window; the repeatable pattern was short-horizon mean reversion.
- **Washout entries.** When a symbol is down at least 2.5% over 12h
  (or 4% over 24h), it becomes a candidate. Every 8 bars the bot buys
  a basket of up to 5 deepest-dipped symbols, sized by dip depth
  (6/12/24h returns, shorter horizons weighted most), each capped at
  23.5% of equity — under the harness's 25% weight cap — with total
  exposure scaling from ~78% to 97% as the washout deepens.
- **Exits.** Positions leave at the next rebalance once the dip has
  healed, or immediately on a −8% stop, a +5% take-profit, or a
  trailing retrace after a +4% run. Stopped-out symbols sit out
  12 bars.
- **Regime guards.** In a broad uptrend with no dip on offer, the bot
  joins the trend leaders at 20% each instead of sitting in cash
  behind buy-and-hold. An equity drawdown brake halves exposure at
  −8% from peak and flattens at −13%, far inside the 25% guardrail.
- **Guardrail insurance.** A late-window fallback guarantees the
  minimum-trade count even in a flat tape.
- **Execution hygiene.** Buy orders refuse a >3% gap-up open
  (`max_slippage_bps`), sizes are capped so modelled pool impact
  stays under ~35 bps, dust rebalances are skipped, and sells are
  never assumed to fund same-bar buys (top-ups happen next bar).

## Local backtest (dev window, honest numbers)

Simulated against the kit's published 136-bar dev dataset with the
harness's fee/slippage/impact model, decisions on bar *k* filling at
bar *k+1*'s open:

- Full 136-bar dev window: **+$463 net PnL**, 65 trades, 4.1% max
  drawdown (equal-weight buy-and-hold lost roughly $800 over the
  same window).
- All 65 overlapping 72-bar windows inside it: mean −$5, median
  −$63, 35% profitable, worst −$408, best +$658, max drawdown 5.9%,
  at least 10 trades in every window.

The dev window was a broad downtrend, so these numbers mostly show
the bot avoids ruin and harvests snap-backs; they are not a promise
about the forward window.

## Run

The grader runs `python3 main.py`; it reads `hello`/`batch`/`done`
JSON lines on stdin and writes one `reply` line per batch on stdout.
No clock, no randomness, no network — two runs on the same data
produce byte-identical replies.

## License

MIT — see `LICENSE`.
