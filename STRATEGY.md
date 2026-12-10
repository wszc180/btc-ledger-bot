# BTC Ledger bot — strategy

Deterministic trend-following bot for the make.fun `btc-ledger/v1`
harness: trade ETH, SOL and RAY quoted in BTC, keep the most BTC.
One JSON candle line per asset on stdin, one decision line on stdout,
stdlib only, no randomness, no clocks, no network.

## Rules

- **Trend:** EMA18 over EMA72 on 15-minute closes. Buy only when
  `EMA18 / EMA72 - 1 > 0.006`, price above EMA72, and RSI(14) < 75.
  45 closes of warmup before the first signal.
- **Sizing:** each buy spends 25% of total equity; at most 60% of equity
  in one asset, at most 85% of equity in assets overall. Buys pyramid
  while the trend holds.
- **Exits (checked before entries, in order):** full exit if RSI ≥ 90,
  trend ≤ −0.015, close < 94% of EMA72, or the position is 20% off its
  peak mark; partial exit (20% of equity) if RSI ≥ 82, trend ≤ −0.008,
  or the position is 14% off its peak mark. After step 280 no new buys
  and flat trends are exited.
- **Guards:** new buys are blocked once equity is 6% off its peak
  (re-armed within 2%); 4 steps of cooldown before rebuying an asset
  after selling it.
- **Ledger:** exact-integer pBTC accounting, 0.3% fee, fills at the next
  candle's open — the bot's internal equity matches the harness's.

`OVERSOLD_RSI = 28` is defined but unused: this version has no
mean-reversion entry; every entry is trend-confirmed.

## Why these parameters (1104 round)

The 1004-round baseline (EMA12/EMA48, 20% buys, 60% cap, tight 0.92/0.88
trailing stop, 4% drawdown guard) scored below hold on all four windows
(mean 0.9764). The 1104 sweep tested three axes, alone and combined:

- **A — slower trend confirmation:** EMA24/EMA96, warmup 60, buy trend 0.006
- **B — wider trailing stop / later exits:** trail 0.86/0.80, breakdown 0.94,
  sell trend −0.008/−0.015, sell RSI 82/90
- **C — more aggressive hold:** 85% total / 60% per-asset cap, 25% buys,
  6% drawdown guard, endgame 280, cooldown 4

Each axis alone helped (A 0.9954, B 0.9838, C 0.9728); A+B+C combined
reached 1.0024, and refining the EMAs to 18/72 (warmup 45) reached
**1.0060**. The full sweep table is in `tools/tuning-1104.md`.

## Backtest (four disjoint 72h windows, OKX 15m candles)

Score = final BTC × (1 − max drawdown); hold baseline scores exactly 1.0.

| window | final BTC | score | max DD | trades |
| --- | --- | --- | --- | --- |
| w1 Dec 01–04 (practice) | 1.049082 | **1.0362** | 1.23% | 9 |
| w2 Dec 04–07 | 1.002637 | 0.9840 | 1.86% | 14 |
| w3 Dec 07–10 | 1.000000 | 1.0000 | 0.00% | 0 |
| w4 Nov 28–Dec 01 | 1.008674 | **1.0037** | 0.50% | 1 |
| **mean** | | **1.0060** | | |

Reproduce with `python3 tools/backtest.py ../../backtest-data`
(run from this directory; data lives outside the repo). The driver runs
the bot twice per window and reports `deterministic`.

## 1234-round rewrite (behaviour-identical)

`main.py` and `tools/` were restructured in the 1234 round (renamed
classes and helpers, entry/exit gates split out of the candle loop);
the strategy, parameters and every decision are unchanged:

- Differential test (`round-1234-1210/difftest_btc.py`): 12 synthetic
  feeds (seeded random walks, flat/up/down/crash trends, a 1500-step
  run, empty/blank/malformed input, single-asset) — old and new bots
  emit byte-identical decisions, with real buys and sells exercised.
- Real backtest, same four OKX windows: scores unchanged
  (w1 1.0362, w2 0.9840, w3 1.0000, w4 1.0037; mean 1.0060).
- Two small hardenings found while rewriting: a candle priced with a
  JSON boolean is now held instead of being read as 1 pBTC, and the
  backtest driver stops cleanly if the bot dies mid-feed instead of
  crashing on an empty reply. Neither changes any decision on a real
  feed (verified by the differential test).
- `python3 main.py --self-test` runs the smoke test: noisy uptrend
  buys after warmup, a crash exits the position, flat prices never
  trade, malformed lines only hold, and two identical runs decide
  identically.

## Honest limits

- w3 scores exactly 1.0 because the slower filter takes **zero trades**
  there — the win over hold comes from w1/w4, not from every window.
- Four 72h windows is a small sample; the 18/72 refinement beat 20/80
  and 24/96 by < 0.002 of mean score, i.e. within noise. The robust
  finding is the direction (slower confirmation + wider stops), not the
  exact EMA pair.
- w2 still loses to hold (0.9840): in choppy windows the 0.3% fee per
  fill eats the trend gains.
