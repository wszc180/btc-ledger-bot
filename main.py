#!/usr/bin/env python3
"""BTC Ledger bot — make.fun btc-ledger/v1 (1104-round rewrite).

One JSON candle per line on stdin (ETH/SOL/RAY, quoted in pBTC); one
decision line on stdout per line; exits on EOF. The bot shadows the
house ledger in exact integer pBTC (0.3% fee, fills at the next
candle's open) so its own equity matches the harness's.

How it trades (full write-up in STRATEGY.md): slow dual-EMA trend
following — EMA18 over EMA72 on 15-minute closes — gated by RSI(14);
it pyramids in 25%-of-holdings buys up to 85% total exposure, exits
late on trend loss, overbought RSI or a wide per-position trailing
stop, and a 6% equity-drawdown guard blocks fresh buys until the
equity recovers to within 2% of its peak. Deterministic: no random
numbers, no clock, no network, standard library only.
"""

import json
import sys

MARKETS = ("ETH", "SOL", "RAY")
START_PBTC = 1_000_000_000_000
SCALE = 10 ** 12
FEE_NUM, FEE_DEN = 9970, 10000  # keep 99.70% after the 0.3% fee

# Tuned parameters (swept on OKX 15m ETH-BTC / SOL-BTC / RAY-BTC-ratio
# candles, four disjoint 72h windows; driver tools/backtest.py, sweep
# table tools/tuning-1104.md). 1104 round: slower EMA18/EMA72
# confirmation + wider trailing stop + heavier hold beat the 1004
# baseline (mean score 0.9764) at 1.0060.
PARAMS = {
    "ema_fast": 18,
    "ema_slow": 72,
    "rsi_len": 14,
    "warmup": 45,            # closes seen before the first trade signal
    "buy_pct": 25,           # every trade moves 25% of total holdings
    "max_total_exp": 0.85,   # never hold more than 85% of equity in assets
    "max_asset_exp": 0.60,   # never more than 60% of equity in one asset
    "buy_trend": 0.006,      # EMA18 must sit this far above EMA72 to buy
    "buy_rsi_max": 75,
    "oversold_rsi": 28,      # defined but unused: no mean-reversion entry
    "sell_rsi_part": 82,
    "sell_rsi_full": 90,
    "sell_trend_part": -0.008,
    "sell_trend_full": -0.015,
    "breakdown": 0.94,       # close below 94% of EMA72: exit everything
    "trail_part": 0.86,      # 14% off the position peak: sell 20%
    "trail_full": 0.80,      # 20% off the position peak: exit everything
    "dd_guard": 0.94,        # block new buys once 6% off the equity peak
    "dd_rearm": 0.98,        # allow buys again once within 2% of the peak
    "endgame": 280,          # after this step, no new buys; exit flat trends
    "sell_cooldown": 4,      # steps to wait before rebuying after a sale
}


def _check_params():
    """Fail fast on a mistyped parameter instead of trading on it."""
    p = PARAMS
    assert 0 < p["buy_pct"] <= 100, "buy_pct must be a percent"
    assert 0 < p["max_total_exp"] <= 1, "max_total_exp must be a share"
    assert p["trail_full"] < p["trail_part"] < 1, "trailing stops misordered"
    assert p["sell_rsi_part"] < p["sell_rsi_full"], "RSI exits misordered"
    assert p["ema_fast"] < p["ema_slow"], "fast EMA must be the shorter one"
    assert p["warmup"] >= p["rsi_len"], "warmup must cover the RSI window"


_check_params()


class PriceSeries:
    """Per-asset closes, EMAs and Wilder RSI, updated one close at a time."""

    __slots__ = ("closes", "fast", "slow", "gain", "loss", "rsi",
                 "peak_value", "prev")

    def __init__(self):
        self.closes = []
        self.fast = None
        self.slow = None
        self.gain = 0.0
        self.loss = 0.0
        self.rsi = None
        self.peak_value = 0  # peak position value in pBTC since entry
        self.prev = None

    def feed(self, close):
        """Absorb one close (float, pBTC per whole unit)."""
        n = PARAMS["rsi_len"]
        if self.prev is not None:
            delta = close - self.prev
            up = delta if delta > 0 else 0.0
            down = -delta if delta < 0 else 0.0
            if len(self.closes) < n:
                self.gain += up
                self.loss += down
                if len(self.closes) == n - 1:
                    self.gain /= n
                    self.loss /= n
                    self._refresh_rsi()
            else:
                self.gain = (self.gain * (n - 1) + up) / n
                self.loss = (self.loss * (n - 1) + down) / n
                self._refresh_rsi()
        self.prev = close
        self.closes.append(close)
        kf = 2.0 / (PARAMS["ema_fast"] + 1)
        ks = 2.0 / (PARAMS["ema_slow"] + 1)
        self.fast = close if self.fast is None else close * kf + self.fast * (1 - kf)
        self.slow = close if self.slow is None else close * ks + self.slow * (1 - ks)

    def _refresh_rsi(self):
        if self.loss == 0.0:
            self.rsi = 100.0 if self.gain > 0 else 50.0
        else:
            self.rsi = 100.0 - 100.0 / (1.0 + self.gain / self.loss)

    @property
    def warmed_up(self):
        return len(self.closes) >= PARAMS["warmup"] and self.rsi is not None

    @property
    def trend(self):
        return self.fast / self.slow - 1.0

    @property
    def vs_slow(self):
        return self.closes[-1] / self.slow - 1.0


class LedgerBot:
    """The trading loop: exact-integer ledger plus trend rules."""

    def __init__(self):
        self.sold_at = {a: -10 ** 9 for a in MARKETS}
        self.cash = START_PBTC                    # pBTC, integer
        self.qty = {a: 0 for a in MARKETS}        # holdings, 1e-12 units
        self.queued = {a: [] for a in MARKETS}    # orders awaiting next open
        self.last_close = {}                      # asset -> close pBTC (int)
        self.series = {a: PriceSeries() for a in MARKETS}
        self.seen_times = set()
        self.step = 0
        self.peak_equity = START_PBTC
        self.buys_paused = False

    # -- ledger: fills, equity, exposure --------------------------------
    def _settle(self, asset, open_pbtc):
        """Fill this asset's queued orders at the candle's open."""
        for order in self.queued[asset]:
            if order["kind"] == "buy":
                spend = order["spend"]
                amount = ((spend * FEE_NUM // FEE_DEN) * SCALE) // open_pbtc
                if amount > 0:
                    self.cash -= spend
                    self.qty[asset] += amount
            else:  # sell
                amount = min(order["qty"], self.qty[asset])
                if amount > 0:
                    received = ((amount * open_pbtc // SCALE) * FEE_NUM) // FEE_DEN
                    self.cash += received
                    self.qty[asset] -= amount
        self.queued[asset] = []

    def _committed(self):
        return sum(o["spend"] for a in MARKETS for o in self.queued[a]
                   if o["kind"] == "buy")

    def total_equity(self):
        value = self.cash
        for a in MARKETS:
            if self.qty[a] and a in self.last_close:
                value += self.qty[a] * self.last_close[a] // SCALE
        return value

    def exposures(self):
        eq = self.total_equity()
        if eq <= 0:
            return 0.0, {}
        parts = {}
        for a in MARKETS:
            worth = (self.qty[a] * self.last_close[a] // SCALE
                     if (self.qty[a] and a in self.last_close) else 0)
            parts[a] = worth / eq
        return sum(parts.values()), parts

    # -- one candle ------------------------------------------------------
    def on_candle(self, line):
        asset = line.get("asset")
        if asset not in MARKETS:
            return {"action": "hold"}
        try:
            open_p = int(line["open"])
            close_p = int(line["close"])
            stamp = int(line["t"])
        except (KeyError, TypeError, ValueError):
            return {"action": "hold"}
        if open_p <= 0 or close_p <= 0:
            return {"action": "hold"}

        self._settle(asset, open_p)
        self.last_close[asset] = close_p
        if stamp not in self.seen_times:
            self.seen_times.add(stamp)
            self.step = len(self.seen_times)

        feed = self.series[asset]
        feed.feed(float(close_p))

        eq = self.total_equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        if self.buys_paused:
            if eq >= int(self.peak_equity * PARAMS["dd_rearm"]):
                self.buys_paused = False
        elif eq < int(self.peak_equity * PARAMS["dd_guard"]):
            self.buys_paused = True

        if not feed.warmed_up:
            return {"action": "hold"}

        total_exp, parts = self.exposures()
        held = (self.qty[asset] * close_p // SCALE) if self.qty[asset] else 0
        if held > 0:
            if held > feed.peak_value:
                feed.peak_value = held
        else:
            feed.peak_value = 0

        if held > 0:
            pct = self._exit_pct(asset, feed, close_p, held)
            if pct is not None:
                return self._sell(asset, pct, eq, feed, held)
            return {"action": "hold"}

        if self.buys_paused or self.step >= PARAMS["endgame"]:
            return {"action": "hold"}
        if self.step - self.sold_at[asset] < PARAMS["sell_cooldown"]:
            return {"action": "hold"}
        if total_exp >= PARAMS["max_total_exp"]:
            return {"action": "hold"}
        if (feed.trend > PARAMS["buy_trend"] and feed.vs_slow > 0
                and feed.rsi < PARAMS["buy_rsi_max"]
                and parts.get(asset, 0.0) < PARAMS["max_asset_exp"]):
            return self._buy(asset, PARAMS["buy_pct"], eq)
        return {"action": "hold"}

    def _exit_pct(self, asset, feed, close_p, held):
        """Which exit, if any: full (100), partial (20), or none.

        Full exits first — overbought RSI, trend collapse, breakdown
        below the slow EMA, or the wide trailing stop — then the
        partial exits, then the endgame flat-trend exit.
        """
        p = PARAMS
        if (feed.rsi >= p["sell_rsi_full"]
                or feed.trend <= p["sell_trend_full"]
                or close_p < feed.slow * p["breakdown"]
                or held <= int(feed.peak_value * p["trail_full"])):
            return 100
        if (feed.rsi >= p["sell_rsi_part"]
                or feed.trend <= p["sell_trend_part"]
                or held <= int(feed.peak_value * p["trail_part"])):
            return 20
        if self.step >= p["endgame"] and feed.trend <= 0:
            return 100
        return None

    def _buy(self, asset, pct, eq):
        spend = eq * pct // 100
        if spend <= 0:
            return {"action": "hold"}
        if spend > self.cash - self._committed():
            return {"action": "hold"}
        self.queued[asset].append({"kind": "buy", "spend": spend})
        return {"action": "buy", "pct": pct}

    def _sell(self, asset, pct, eq, feed=None, held=0):
        self.sold_at[asset] = self.step
        latest = self.last_close[asset]
        amount = (eq * pct // 100) * SCALE // latest
        if amount <= 0 or self.qty[asset] <= 0:
            return {"action": "hold"}
        self.queued[asset].append({"kind": "sell", "qty": amount})
        if feed is not None and self.qty[asset] > 0:
            # Rescale the trailing-stop peak to the position that remains
            # after this sale; otherwise the old peak would stop out the
            # smaller remainder on the very next candle.
            left = max(0, self.qty[asset] - amount)
            feed.peak_value = held * left // self.qty[asset]
        return {"action": "sell", "pct": pct}


def run():
    bot = LedgerBot()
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
            choice = bot.on_candle(data)
        except Exception:
            choice = {"action": "hold"}
        out.write(json.dumps(choice, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    run()
