# Solana 1H Reversal Regime Bot

[![make.fun bounty](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![rank](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/amjoice/solana-1h-reversal-regime-20261216/rank.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
[![reward](https://make.fun/badge/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397/amjoice/solana-1h-reversal-regime-20261216/reward.svg)](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)

A deterministic hourly-bars trading bot for the make.fun
[Solana 1H Bars Sprint](https://make.fun/bounty/u-vinzsenzo-solana-1h-bars-sprint-7b8f6397)
(72-hour forward net PnL, long-only, 25% max weight per symbol).

## Strategy

1. **Probe first.** On the first tradable bar it invests 49% of equity
   equal-weight across the whole universe, so it participates from the
   start without committing to a direction it has not seen yet.
2. **Rebalance at bars 6, 30, 54** (then every 24). Symbols are ranked by
   a multi-horizon cross-sectional *reversal* score
   (`-(0.5*r3h + 1.0*r6h + 1.0*r12h + 0.5*r24h)`, recent losers first),
   with a hysteresis bonus for incumbents so rotation only happens on a
   clear signal. The top 5 are held.
3. **Regime-timed exposure.** Exposure follows the market regime (median
   and SOL 12h return): 98% invested when it is positive, 60% in a mild
   down regime, 20% in a hard down regime (below -2%).
4. **Low churn.** Deltas under 2% of equity are ignored, and rotations are
   staged over two bars (sells first, buys next bar) because sell proceeds
   do not fund buys in the same reply.

## Why this shape

Variants were backtested cold-start over rolling 72-hour windows on the
kit's dev dataset, on its mirror image (to avoid fitting a one-direction
sample), and on a longer external hourly sample of the same assets.
Cross-sectional momentum selection lost to buy-and-hold in both directions
(whipsaw plus fee/impact drag at ~15-30 bps per side); reversal selection
with 24h rebalancing and regime-timed exposure beat buy-and-hold in the
majority of down windows and stayed closest in up windows, with far fewer
trades than 6h/12h rebalancing.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the kit's bars-replay protocol shim.

## License

MIT.
