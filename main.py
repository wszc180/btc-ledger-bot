#!/usr/bin/env python3
"""BTC Ledger bot (make.fun btc-ledger/v1).

Reads one JSON candle line per asset (ETH/SOL/RAY, quoted in pBTC) on stdin,
answers each with exactly one decision line on stdout, then exits on EOF.

Strategy (see STRATEGY.md): dual-EMA trend following (EMA18 over EMA72 on
15-minute closes) with an RSI(14) filter, pyramiding buys of 25% of total
holdings up to an 85% total-exposure cap, late exits on trend loss,
overbought RSI or a wide per-position trailing stop, and an equity-drawdown
guard that blocks new buys after a 6% peak drawdown. The bot keeps its own
exact-integer ledger (pBTC, 0.3% fee, fills at the next candle's open) so
its internal equity matches the harness's. Fully deterministic: no
randomness, no clocks, no network, stdlib only.
"""

import json
import math
import sys

ASSETS = ("ETH", "SOL", "RAY")
START_PBTC = 1_000_000_000_000
FEE_NUM = 9970  # pay 99.70% after the 0.3% fee
FEE_DEN = 10000
SCALE = 10 ** 12

# Strategy parameters (tuned on OKX 15m ETH-BTC / SOL-BTC / RAY-BTC-ratio
# candles, four disjoint 72h windows; see tools/backtest.py and
# tools/tuning-1104.md. 1104 round: slower EMA18/EMA72 confirmation +
# wider trailing stop + more aggressive hold beat the 1004 baseline
# (mean score 0.9764) at 1.0060; see STRATEGY.md for the sweep table).
EMA_FAST = 18
EMA_SLOW = 72
RSI_LEN = 14
WARMUP = 45            # closes needed before the first trade signal
BUY_PCT = 25           # every trade is at least 25% of total holdings
MAX_TOTAL_EXPOSURE = 0.85   # never hold more than 85% of equity in assets
MAX_ASSET_EXPOSURE = 0.60   # never more than 60% of equity in one asset
BUY_TREND = 0.006     # EMA18 must sit this far above EMA72 to buy
BUY_RSI_MAX = 75
OVERSOLD_RSI = 28      # defined but unused: no mean-reversion entry in v1
SELL_RSI_PARTIAL = 82
SELL_RSI_FULL = 90
SELL_TREND_PARTIAL = -0.008
SELL_TREND_FULL = -0.015
BREAKDOWN = 0.94       # close below 94% of EMA72: full exit
TRAIL_PARTIAL = 0.86   # position 14% off its peak mark: sell 20%
TRAIL_FULL = 0.80      # position 20% off its peak mark: exit
DD_GUARD = 0.94        # block new buys once equity is 6% off its peak
DD_REARM = 0.98        # allow buys again once back within 2% of peak
ENDGAME_STEP = 280     # after this step, no new buys; exit flat trends
SELL_COOLDOWN = 4      # steps to wait before rebuying an asset after selling it


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "rsi_gain", "rsi_loss",
                 "rsi", "peak_mark", "prev_close")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.rsi_gain = 0.0
        self.rsi_loss = 0.0
        self.rsi = None
        self.peak_mark = 0      # peak position value in pBTC since entry
        self.prev_close = None

    def update(self, close):
        """Feed one close (float, pBTC per whole unit)."""
        if self.prev_close is not None:
            change = close - self.prev_close
            gain = change if change > 0 else 0.0
            loss = -change if change < 0 else 0.0
            if len(self.closes) < RSI_LEN:
                self.rsi_gain += gain
                self.rsi_loss += loss
                if len(self.closes) == RSI_LEN - 1:
                    self.rsi_gain /= RSI_LEN
                    self.rsi_loss /= RSI_LEN
                    self._set_rsi()
            else:
                self.rsi_gain = (self.rsi_gain * (RSI_LEN - 1) + gain) / RSI_LEN
                self.rsi_loss = (self.rsi_loss * (RSI_LEN - 1) + loss) / RSI_LEN
                self._set_rsi()
        self.prev_close = close
        self.closes.append(close)
        kf = 2.0 / (EMA_FAST + 1)
        ks = 2.0 / (EMA_SLOW + 1)
        self.ema_fast = close if self.ema_fast is None else close * kf + self.ema_fast * (1 - kf)
        self.ema_slow = close if self.ema_slow is None else close * ks + self.ema_slow * (1 - ks)

    def _set_rsi(self):
        if self.rsi_loss == 0.0:
            self.rsi = 100.0 if self.rsi_gain > 0 else 50.0
        else:
            rs = self.rsi_gain / self.rsi_loss
            self.rsi = 100.0 - 100.0 / (1.0 + rs)

    @property
    def ready(self):
        return len(self.closes) >= WARMUP and self.rsi is not None

    @property
    def trend(self):
        return self.ema_fast / self.ema_slow - 1.0

    @property
    def momentum(self):
        return self.closes[-1] / self.ema_slow - 1.0


class Bot:
    def __init__(self):
        self.last_sell_step = {a: -10 ** 9 for a in ASSETS}
        self.balance = START_PBTC            # pBTC, integer
        self.pos = {a: 0 for a in ASSETS}    # quantities, 1e-12 units
        self.pending = {a: [] for a in ASSETS}  # orders awaiting next open
        self.latest_close = {}               # asset -> close pBTC (int)
        self.state = {a: AssetState() for a in ASSETS}
        self.seen_t = set()
        self.step = 0
        self.equity_peak = START_PBTC
        self.buy_blocked = False

    # -- exact-integer ledger -------------------------------------------
    def _apply_fills(self, asset, open_pbtc):
        """Fill this asset's pending orders at the candle's open."""
        for order in self.pending[asset]:
            if order["kind"] == "buy":
                spend = order["spend"]
                qty = ((spend * FEE_NUM // FEE_DEN) * SCALE) // open_pbtc
                if qty > 0:
                    self.balance -= spend
                    self.pos[asset] += qty
            else:  # sell
                qty = min(order["qty"], self.pos[asset])
                if qty > 0:
                    proceeds = ((qty * open_pbtc // SCALE) * FEE_NUM) // FEE_DEN
                    self.balance += proceeds
                    self.pos[asset] -= qty
        self.pending[asset] = []

    def _reserved(self):
        return sum(o["spend"] for a in ASSETS for o in self.pending[a]
                   if o["kind"] == "buy")

    def equity(self):
        total = self.balance
        for a in ASSETS:
            if self.pos[a] and a in self.latest_close:
                total += self.pos[a] * self.latest_close[a] // SCALE
        return total

    def exposure(self):
        eq = self.equity()
        if eq <= 0:
            return 0.0, {}
        shares = {}
        for a in ASSETS:
            v = self.pos[a] * self.latest_close[a] // SCALE if (self.pos[a] and a in self.latest_close) else 0
            shares[a] = v / eq
        return sum(shares.values()), shares

    # -- decisions --------------------------------------------------------
    def decide(self, line):
        asset = line.get("asset")
        if asset not in ASSETS:
            return {"action": "hold"}
        try:
            open_p = int(line["open"])
            close_p = int(line["close"])
            t = int(line["t"])
        except (KeyError, TypeError, ValueError):
            return {"action": "hold"}
        if open_p <= 0 or close_p <= 0:
            return {"action": "hold"}

        self._apply_fills(asset, open_p)
        self.latest_close[asset] = close_p
        if t not in self.seen_t:
            self.seen_t.add(t)
            self.step = len(self.seen_t)

        st = self.state[asset]
        st.update(float(close_p))

        eq = self.equity()
        if eq > self.equity_peak:
            self.equity_peak = eq
        if self.buy_blocked:
            if eq >= int(self.equity_peak * DD_REARM):
                self.buy_blocked = False
        elif eq < int(self.equity_peak * DD_GUARD):
            self.buy_blocked = True

        if not st.ready:
            return {"action": "hold"}

        total_exp, shares = self.exposure()
        pos_val = (self.pos[asset] * close_p // SCALE) if self.pos[asset] else 0
        if pos_val > 0:
            if pos_val > st.peak_mark:
                st.peak_mark = pos_val
        else:
            st.peak_mark = 0

        trend = st.trend
        mom = st.momentum
        rsi = st.rsi

        # --- exits first: protect what we hold ---------------------------
        if pos_val > 0:
            if (rsi >= SELL_RSI_FULL or trend <= SELL_TREND_FULL
                    or close_p < st.ema_slow * BREAKDOWN
                    or pos_val <= int(st.peak_mark * TRAIL_FULL)):
                return self._sell(asset, 100, eq, st, pos_val)
            if (rsi >= SELL_RSI_PARTIAL or trend <= SELL_TREND_PARTIAL
                    or pos_val <= int(st.peak_mark * TRAIL_PARTIAL)):
                return self._sell(asset, 20, eq, st, pos_val)
            if self.step >= ENDGAME_STEP and trend <= 0:
                return self._sell(asset, 100, eq, st, pos_val)
            return {"action": "hold"}

        # --- entries ------------------------------------------------------
        if self.buy_blocked or self.step >= ENDGAME_STEP:
            return {"action": "hold"}
        if self.step - self.last_sell_step[asset] < SELL_COOLDOWN:
            return {"action": "hold"}
        if total_exp >= MAX_TOTAL_EXPOSURE:
            return {"action": "hold"}
        trend_buy = (trend > BUY_TREND and mom > 0 and rsi < BUY_RSI_MAX
                     and shares.get(asset, 0.0) < MAX_ASSET_EXPOSURE)
        if trend_buy:
            return self._buy(asset, BUY_PCT, eq)
        return {"action": "hold"}

    def _buy(self, asset, pct, eq):
        spend = eq * pct // 100
        if spend <= 0:
            return {"action": "hold"}
        if spend > self.balance - self._reserved():
            return {"action": "hold"}
        self.pending[asset].append({"kind": "buy", "spend": spend})
        return {"action": "buy", "pct": pct}

    def _sell(self, asset, pct, eq, st=None, pos_val=0):
        self.last_sell_step[asset] = self.step
        latest = self.latest_close[asset]
        qty = (eq * pct // 100) * SCALE // latest
        if qty <= 0 or self.pos[asset] <= 0:
            return {"action": "hold"}
        self.pending[asset].append({"kind": "sell", "qty": qty})
        if st is not None and self.pos[asset] > 0:
            # Rescale the trailing-stop peak to the position that remains
            # after this sale; otherwise the old peak would stop out the
            # smaller remainder on the very next candle.
            remaining = max(0, self.pos[asset] - qty)
            st.peak_mark = pos_val * remaining // self.pos[asset]
        return {"action": "sell", "pct": pct}


def main():
    bot = Bot()
    out = sys.stdout
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            print(json.dumps({"action": "hold"}), flush=True)
            continue
        try:
            data = json.loads(line)
            if not isinstance(data, dict):
                raise ValueError("not an object")
            decision = bot.decide(data)
        except Exception:
            decision = {"action": "hold"}
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
