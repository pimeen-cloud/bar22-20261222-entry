# Regime-Switching Dual-EMA Trend Follower

[![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/pimeen-cloud/bar22-20261222-entry/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f/leaderboard)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-8d67937f/pimeen-cloud/bar22-20261222-entry/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-8d67937f)

A deterministic paper-trading bot for make.fun's `solana-bars-1h`
template (1-hour bars, 72-hour forward window, ranked by net PnL).
Pure Python standard library, no network, no randomness.

## Strategy

- Each symbol tracks a fast (8h) and slow (24h) EMA of its close.
  The EMA spread divided by a volatility estimate (EMA of absolute
  hourly log returns) is the symbol's trend score.
- SOL's score plus market breadth (share of symbols with fast EMA
  above slow EMA) classify the tape as bull, neutral, or bear. A new
  regime must hold for four consecutive bars before it takes effect.
  Total exposure follows the regime: 98% bull, 65% neutral, 20% bear
  (mostly cash, but a small sleeve stays invested in case the bear
  read is wrong).
- Inside the exposure budget, weights tilt toward the strongest
  trends (proportional to `exp(0.8 * score)`, floored, capped at
  23.5% of equity per symbol).
- Drawdown guard: equity 3% below its peak scales exposure to 60%;
  6% below peak scales it to 30%. The guard relaxes in steps as
  equity recovers, cutting risk in a bad patch without locking the
  bot out of the rebound.
- Orders only fire when a position is 2.5%+ of equity from target, and
  weights recompute on a confirmed regime/guard change or daily, so
  turnover and fees stay low over a short window.

## Dev backtest

`backtest.py` replays the kit's dev dataset (136 hourly bars,
10,000 USDC paper capital, fills at next bar's open with 5 bps
slippage, pool-depth price impact, and 10 bps fees):

- Bot: **-152.13 USDC** net PnL, 2.32% max drawdown, 17 trades
- Equal-weight buy-and-hold: **-869.33 USDC** net PnL
- Rolling 72-hour windows (65): bot median -97.83 USDC vs
  buy-and-hold median -360.68 USDC; bot ahead in 58% of windows,
  with at least 8 trades in every window

The dev window was a broad downtrend, so the edge there came mostly
from staying in cash under a bear regime. That says little about a
rising tape; parameters were kept round and few rather than fitted
to this window.

## Run

The grader speaks to `main.py` over stdin/stdout
(`agent-fun/bars-replay/v1`). Locally:

```
python3 backtest.py <path-to-kit>
```
