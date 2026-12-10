# Tuning log — 1104 round (2026-12-10)

Driver: `tools/backtest.py` over the four local 72h windows in
`round-1004-1210/backtest-data/` (OKX 15m candles, 288 steps each).
Score = final BTC × (1 − max drawdown); hold baseline = 1.0000.
Baseline (1004 round) reproduced exactly before tuning.

## Round 1 — three axes, alone and combined

Baseline B0: EMA12/48, warmup 30, buy trend 0.003, RSI<75, 20% buys,
60%/40% caps, trail 0.92/0.88, breakdown 0.96, sell RSI 78/85,
sell trend −0.003/−0.008, DD guard 0.96, endgame 262, cooldown 8.

- A (slower trend): EMA24/96, warmup 60, buy trend 0.006
- B (wider trail): trail 0.86/0.80, breakdown 0.94, sell trend
  −0.008/−0.015, sell RSI 82/90
- C (aggressive hold): 85%/60% caps, 25% buys, DD guard 0.94,
  endgame 280, cooldown 4

| config | w1 | w2 | w3 | w4 | mean | max |
| --- | --- | --- | --- | --- | --- | --- |
| B0 baseline | 0.9931 | 0.9693 | 0.9481 | 0.9949 | 0.9764 | 0.9949 |
| A slow trend | 1.0051 | 0.9790 | 1.0000 | 0.9975 | 0.9954 | 1.0051 |
| B wide trail | 1.0240 | 0.9815 | 0.9276 | 1.0021 | 0.9838 | 1.0240 |
| C aggr hold | 0.9929 | 0.9620 | 0.9379 | 0.9982 | 0.9728 | 0.9982 |
| AB | 1.0269 | 0.9797 | 1.0000 | 1.0005 | 1.0018 | 1.0269 |
| AC | 1.0094 | 0.9760 | 1.0000 | 0.9995 | 0.9962 | 1.0094 |
| BC | 1.0255 | 0.9802 | 0.9135 | 1.0036 | 0.9807 | 1.0255 |
| **ABC** | 1.0311 | 0.9784 | 1.0000 | 0.9999 | 1.0024 | 1.0311 |
| ABC strong (36/120, trail .82/.75, 100%/80%, 30%) | 1.0261 | 0.9796 | 1.0000 | 0.9990 | 1.0012 | 1.0261 |

Single-parameter probes (vs B0): EMA24/96 alone 0.9923; buy-trend 0.006
alone 0.9885; wider trail alone = B (trail thresholds never bound in B0,
the B gain is all from the later sell triggers); exposure/DD-guard alone
no change (caps never bound in B0); BUY_PCT 25 alone 0.9708; endgame 280
+ cooldown 4 alone 0.9778. No-trade control (buy trend 9.99) ties hold
at exactly 1.0000 on all windows — noted, not used: a bot that never
trades is not an entry.

## Round 2 — refine around ABC

| config | w1 | w2 | w3 | w4 | mean | max |
| --- | --- | --- | --- | --- | --- | --- |
| ABC | 1.0311 | 0.9784 | 1.0000 | 0.9999 | 1.0024 | 1.0311 |
| ABC EMA20/80, warmup 50 | 1.0328 | 0.9814 | 1.0000 | 1.0025 | 1.0042 | 1.0328 |
| ABC EMA16/64, warmup 40 | 1.0360 | 0.9850 | 0.9740 | 1.0043 | 0.9998 | 1.0360 |
| ABC buy trend 0.004 | 1.0381 | 0.9807 | 0.9846 | 1.0044 | 1.0019 | 1.0381 |
| ABC buy trend 0.008 | 1.0275 | 0.9778 | 1.0000 | 0.9993 | 1.0011 | 1.0275 |
| ABC trail 0.84/0.78 | 1.0311 | 0.9784 | 1.0000 | 0.9999 | 1.0024 | 1.0311 |
| ABC BUY_PCT 20 | 1.0244 | 0.9819 | 1.0000 | 0.9999 | 1.0016 | 1.0244 |
| ABC BUY_PCT 30 | 1.0377 | 0.9750 | 1.0000 | 0.9999 | 1.0032 | 1.0377 |
| ABC RSI max 70 | 1.0338 | 0.9784 | 1.0000 | 0.9992 | 1.0029 | 1.0338 |

## Round 3 — refine around EMA20/80

| config | w1 | w2 | w3 | w4 | mean | max |
| --- | --- | --- | --- | --- | --- | --- |
| EMA20/80 | 1.0328 | 0.9814 | 1.0000 | 1.0025 | 1.0042 | 1.0328 |
| EMA20/80 + BUY_PCT 30 | 1.0397 | 0.9784 | 1.0000 | 1.0031 | 1.0053 | 1.0397 |
| EMA20/80 + RSI 70 | 1.0348 | 0.9814 | 1.0000 | 1.0025 | 1.0047 | 1.0348 |
| **EMA18/72, warmup 45** | **1.0362** | **0.9840** | **1.0000** | **1.0037** | **1.0060** | **1.0362** |
| EMA22/88, warmup 55 | 1.0316 | 0.9822 | 1.0000 | 1.0017 | 1.0039 | 1.0316 |
| EMA20/80 + BUY_PCT 30 + RSI 70 | 1.0422 | 0.9783 | 1.0000 | 1.0031 | 1.0059 | 1.0422 |

## Chosen (written into main.py)

EMA18/EMA72, warmup 45, buy trend 0.006, RSI(14) < 75, BUY_PCT 25,
caps 85%/60%, trail 0.86/0.80, breakdown 0.94, sell RSI 82/90,
sell trend −0.008/−0.015, DD guard 0.94 / re-arm 0.98, endgame 280,
cooldown 4. Final verified run on main.py itself: w1 1.0362 (final
1.049082, DD 1.23%, 9 trades), w2 0.9840 (final 1.002637, DD 1.86%,
14 trades), w3 1.0000 (0 trades), w4 1.0037 (final 1.008674, DD 0.50%,
1 trade); mean **1.0060**, all runs deterministic.

Caveat: EMA 16–24 / 64–96 all land within 0.002 of mean 1.004–1.006,
so the EMA pair is plateau, not a sharp optimum; the robust signal is
the direction (slower confirmation + wider stops + bigger size), and
w3's 1.0000 is zero trades, not skill. BUY_PCT 30 variants score a
touch higher on w1 but raise drawdown and lose w2; kept 25%.
