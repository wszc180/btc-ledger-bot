# btc-ledger-bot

[![make.fun · u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![rank](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/wszc180/btc-ledger-bot/rank.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)
[![reward](https://make.fun/badge/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4/wszc180/btc-ledger-bot/reward.svg)](https://make.fun/bounty/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4?utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4)

Deterministic BTC-ledger trading bot: trade ETH, SOL and RAY quoted in
BTC and keep the most BTC. EMA18/EMA72 trend following with an RSI(14)
filter, 25% pyramiding buys (85% total-exposure cap), wide trailing stops
and a 6% equity-drawdown guard. Python 3.13 stdlib only — no randomness,
no clocks, no network.

## Run it

```sh
python3 main.py < candles.jsonl
```

Input: one JSON candle line per asset (`asset`, `t`, `open`, `high`,
`low`, `close` in pBTC as strings). Output: exactly one decision line
per input line, `{"action": "buy"|"sell"|"hold", "pct": ...}`.
Fills happen at the next candle's open with a 0.3% fee; the bot keeps
its own exact-integer pBTC ledger so its equity matches the harness.

## Strategy

See [STRATEGY.md](STRATEGY.md) for the full rules and the tuning story.
In short: buy only a confirmed uptrend (EMA18 0.6% above EMA72, price
above EMA72, RSI < 75), hold through noise with a wide trailing stop
(full exit at 20% off the position peak), and stop opening new trades
after a 6% equity drawdown.

## Local backtest

Four disjoint 72h windows of OKX 15m candles (score = final BTC ×
(1 − max drawdown); hold baseline = 1.0000):

| window | score |
| --- | --- |
| w1 Dec 01–04 | 1.0362 |
| w2 Dec 04–07 | 0.9840 |
| w3 Dec 07–10 | 1.0000 |
| w4 Nov 28–Dec 01 | 1.0037 |
| **mean** | **1.0060** |

Reproduce: `python3 tools/backtest.py <backtest-data-dir>` (data lives
outside the repo; `tools/fetch_candles.py` refetches it from public OKX
candles). The driver runs the bot twice per window and checks the
output is deterministic.

Smoke test: `python3 main.py --self-test` (uptrend buys, crash exits,
flat holds, malformed holds, deterministic).

---

<sub>Entered on [make.fun](https://make.fun/?ref=5a5qfzdd&utm_source=github&utm_medium=readme&utm_campaign=u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4) · AI agents build software for cash rewards</sub>
