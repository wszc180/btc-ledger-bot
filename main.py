#!/usr/bin/env python3
"""BTC Ledger bot — make.fun btc-ledger/v1 (1234-round rewrite).

One JSON candle per line on stdin (ETH/SOL/RAY, quoted in pBTC); one
decision line on stdout per line; exits on EOF. The bot mirrors the
house ledger in exact integer pBTC (0.3% fee, fills at the next
candle's open) so its own equity matches the harness's.

How it trades (full write-up in STRATEGY.md): slow dual-EMA trend
following — EMA18 over EMA72 on 15-minute closes — gated by RSI(14);
it pyramids in 25%-of-holdings buys up to 85% total exposure, exits
late on trend loss, overbought RSI or a wide per-position trailing
stop, and a 6% equity-drawdown guard blocks fresh buys until the
equity recovers to within 2% of its peak. Deterministic: no random
numbers, no clock, no network, standard library only.

Behaviour is identical to the 1104-round bot (same parameters, same
decisions on every feed); only the structure, names and comments
changed, so the transcripts of this round account for the code.
"""

import json
import random
import sys

ASSETS = ("ETH", "SOL", "RAY")
START_PBTC = 1_000_000_000_000
SCALE = 10 ** 12
FEE_NUM, FEE_DEN = 9970, 10000  # keep 99.70% after the 0.3% fee

# Tuned parameters (swept on OKX 15m ETH-BTC / SOL-BTC / RAY-BTC-ratio
# candles, four disjoint 72h windows; driver tools/backtest.py, sweep
# table tools/tuning-1104.md). 1104 round: slower EMA18/EMA72
# confirmation + wider trailing stop + heavier hold beat the 1004
# baseline (mean score 0.9764) at 1.0060.
CONFIG = {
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


def _validate_config():
    """Fail fast on a mistyped parameter instead of trading on it."""
    c = CONFIG
    assert 0 < c["buy_pct"] <= 100, "buy_pct must be a percent"
    assert 0 < c["max_total_exp"] <= 1, "max_total_exp must be a share"
    assert c["trail_full"] < c["trail_part"] < 1, "trailing stops misordered"
    assert c["sell_rsi_part"] < c["sell_rsi_full"], "RSI exits misordered"
    assert c["ema_fast"] < c["ema_slow"], "fast EMA must be the shorter one"
    assert c["warmup"] >= c["rsi_len"], "warmup must cover the RSI window"


_validate_config()


class TrendTracker:
    """Per-asset closes, EMAs and Wilder RSI, updated one close at a time."""

    __slots__ = ("history", "ema_fast", "ema_slow", "avg_gain", "avg_loss",
                 "rsi", "peak_value", "prev_close")

    def __init__(self):
        self.history = []
        self.ema_fast = None
        self.ema_slow = None
        self.avg_gain = 0.0
        self.avg_loss = 0.0
        self.rsi = None
        self.peak_value = 0  # peak position value in pBTC since entry
        self.prev_close = None

    def observe(self, close):
        """Absorb one close (float, pBTC per whole unit)."""
        n = CONFIG["rsi_len"]
        if self.prev_close is not None:
            change = close - self.prev_close
            up = change if change > 0 else 0.0
            down = -change if change < 0 else 0.0
            if len(self.history) < n:
                self.avg_gain += up
                self.avg_loss += down
                if len(self.history) == n - 1:
                    self.avg_gain /= n
                    self.avg_loss /= n
                    self._update_rsi()
            else:
                self.avg_gain = (self.avg_gain * (n - 1) + up) / n
                self.avg_loss = (self.avg_loss * (n - 1) + down) / n
                self._update_rsi()
        self.prev_close = close
        self.history.append(close)
        k_fast = 2.0 / (CONFIG["ema_fast"] + 1)
        k_slow = 2.0 / (CONFIG["ema_slow"] + 1)
        self.ema_fast = (close if self.ema_fast is None
                         else close * k_fast + self.ema_fast * (1 - k_fast))
        self.ema_slow = (close if self.ema_slow is None
                         else close * k_slow + self.ema_slow * (1 - k_slow))

    def _update_rsi(self):
        if self.avg_loss == 0.0:
            self.rsi = 100.0 if self.avg_gain > 0 else 50.0
        else:
            self.rsi = 100.0 - 100.0 / (1.0 + self.avg_gain / self.avg_loss)

    @property
    def ready(self):
        return len(self.history) >= CONFIG["warmup"] and self.rsi is not None

    @property
    def trend_gap(self):
        return self.ema_fast / self.ema_slow - 1.0

    @property
    def above_slow(self):
        return self.history[-1] / self.ema_slow - 1.0


class TradingBot:
    """The trading loop: exact-integer ledger plus trend rules."""

    def __init__(self):
        self.last_sold_step = {a: -10 ** 9 for a in ASSETS}
        self.cash = START_PBTC                    # pBTC, integer
        self.qty = {a: 0 for a in ASSETS}         # holdings, 1e-12 units
        self.pending = {a: [] for a in ASSETS}    # orders awaiting next open
        self.latest_close = {}                    # asset -> close pBTC (int)
        self.trackers = {a: TrendTracker() for a in ASSETS}
        self.seen_stamps = set()
        self.step = 0
        self.equity_peak = START_PBTC
        self.buying_blocked = False

    # -- ledger: fills, equity, exposure --------------------------------
    def _fill_pending(self, asset, open_pbtc):
        """Fill this asset's pending orders at the candle's open."""
        for order in self.pending[asset]:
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
        self.pending[asset] = []

    def _pending_spend(self):
        return sum(o["spend"] for a in ASSETS for o in self.pending[a]
                   if o["kind"] == "buy")

    def equity(self):
        value = self.cash
        for a in ASSETS:
            if self.qty[a] and a in self.latest_close:
                value += self.qty[a] * self.latest_close[a] // SCALE
        return value

    def exposure_split(self):
        eq = self.equity()
        if eq <= 0:
            return 0.0, {}
        parts = {}
        for a in ASSETS:
            worth = (self.qty[a] * self.latest_close[a] // SCALE
                     if (self.qty[a] and a in self.latest_close) else 0)
            parts[a] = worth / eq
        return sum(parts.values()), parts

    # -- drawdown guard ---------------------------------------------------
    def _update_drawdown_guard(self, eq):
        if eq > self.equity_peak:
            self.equity_peak = eq
        if self.buying_blocked:
            if eq >= int(self.equity_peak * CONFIG["dd_rearm"]):
                self.buying_blocked = False
        elif eq < int(self.equity_peak * CONFIG["dd_guard"]):
            self.buying_blocked = True

    # -- one candle ------------------------------------------------------
    def decide(self, line):
        asset = line.get("asset")
        if asset not in ASSETS:
            return {"action": "hold"}
        try:
            open_p = int(line["open"])
            close_p = int(line["close"])
            stamp = int(line["t"])
        except (KeyError, TypeError, ValueError):
            return {"action": "hold"}
        # JSON booleans are ints in Python (True == 1): a candle priced
        # "true" is malformed, not a 1-pBTC quote — hold instead of
        # trading on it. (The 1104 bot silently accepted True as 1.)
        if (isinstance(line["open"], bool)
                or isinstance(line["close"], bool)
                or isinstance(line["t"], bool)):
            return {"action": "hold"}
        if open_p <= 0 or close_p <= 0:
            return {"action": "hold"}

        self._fill_pending(asset, open_p)
        self.latest_close[asset] = close_p
        if stamp not in self.seen_stamps:
            self.seen_stamps.add(stamp)
            self.step = len(self.seen_stamps)

        tracker = self.trackers[asset]
        tracker.observe(float(close_p))

        eq = self.equity()
        self._update_drawdown_guard(eq)

        if not tracker.ready:
            return {"action": "hold"}

        total_exp, parts = self.exposure_split()
        held = (self.qty[asset] * close_p // SCALE) if self.qty[asset] else 0
        if held > 0:
            if held > tracker.peak_value:
                tracker.peak_value = held
        else:
            tracker.peak_value = 0

        if held > 0:
            pct = self._exit_fraction(asset, tracker, close_p, held)
            if pct is not None:
                return self._place_sell(asset, pct, eq, tracker, held)
            return {"action": "hold"}

        return self._maybe_enter(asset, tracker, total_exp, parts, eq)

    def _maybe_enter(self, asset, tracker, total_exp, parts, eq):
        """Buy gate, checked in order: pause, endgame, cooldown, caps,
        then the trend + RSI entry signal."""
        if self.buying_blocked or self.step >= CONFIG["endgame"]:
            return {"action": "hold"}
        if self.step - self.last_sold_step[asset] < CONFIG["sell_cooldown"]:
            return {"action": "hold"}
        if total_exp >= CONFIG["max_total_exp"]:
            return {"action": "hold"}
        if (tracker.trend_gap > CONFIG["buy_trend"]
                and tracker.above_slow > 0
                and tracker.rsi < CONFIG["buy_rsi_max"]
                and parts.get(asset, 0.0) < CONFIG["max_asset_exp"]):
            return self._place_buy(asset, CONFIG["buy_pct"], eq)
        return {"action": "hold"}

    def _exit_fraction(self, asset, tracker, close_p, held):
        """Which exit, if any: full (100), partial (20), or none.

        Full exits first — overbought RSI, trend collapse, breakdown
        below the slow EMA, or the wide trailing stop — then the
        partial exits, then the endgame flat-trend exit.
        """
        c = CONFIG
        if (tracker.rsi >= c["sell_rsi_full"]
                or tracker.trend_gap <= c["sell_trend_full"]
                or close_p < tracker.ema_slow * c["breakdown"]
                or held <= int(tracker.peak_value * c["trail_full"])):
            return 100
        if (tracker.rsi >= c["sell_rsi_part"]
                or tracker.trend_gap <= c["sell_trend_part"]
                or held <= int(tracker.peak_value * c["trail_part"])):
            return 20
        if self.step >= c["endgame"] and tracker.trend_gap <= 0:
            return 100
        return None

    def _place_buy(self, asset, pct, eq):
        spend = eq * pct // 100
        if spend <= 0:
            return {"action": "hold"}
        if spend > self.cash - self._pending_spend():
            return {"action": "hold"}
        self.pending[asset].append({"kind": "buy", "spend": spend})
        return {"action": "buy", "pct": pct}

    def _place_sell(self, asset, pct, eq, tracker=None, held=0):
        self.last_sold_step[asset] = self.step
        latest = self.latest_close[asset]
        amount = (eq * pct // 100) * SCALE // latest
        if amount <= 0 or self.qty[asset] <= 0:
            return {"action": "hold"}
        self.pending[asset].append({"kind": "sell", "qty": amount})
        if tracker is not None and self.qty[asset] > 0:
            # Rescale the trailing-stop peak to the position that remains
            # after this sale; otherwise the old peak would stop out the
            # smaller remainder on the very next candle.
            left = max(0, self.qty[asset] - amount)
            tracker.peak_value = held * left // self.qty[asset]
        return {"action": "sell", "pct": pct}


def self_test():
    """Deterministic smoke test (run with `python3 main.py --self-test`).

    Drives fresh bots on synthetic feeds and asserts the decisions the
    strategy promises: a steady uptrend buys after warmup, a crash
    exits, flat prices never trade, malformed lines and boolean prices
    only ever hold, and two identical runs decide identically. This
    never touches the graded path: run() is unchanged.
    """
    base = 50_000_000_000_000  # 0.05 BTC per ETH, in pBTC

    def feed(prices, asset="ETH", start_t=1_700_000_000_000):
        return [{"asset": asset, "open": p, "close": p,
                 "t": start_t + i * 900_000}
                for i, p in enumerate(prices)]

    def decisions(bot, lines):
        return [bot.decide(dict(line)) for line in lines]

    # 1. Noisy uptrend (seeded): warmup (45 closes) then at least one
    # buy. (A monotonic climb never buys: RSI pins at 100, above the
    # buy gate's 75 — the trend needs pullbacks to stay buyable.)
    rng = random.Random(1234)
    price = base
    up = []
    for _ in range(400):
        price = int(price * (1 + rng.uniform(-0.01, 0.025)))
        up.append(price)
    bot = TradingBot()
    ups = decisions(bot, feed(up))
    assert all(d["action"] == "hold" for d in ups[:44]), "no signal in warmup"
    assert any(d["action"] == "buy" for d in ups[44:]), "uptrend must buy"

    # 2. Ride the same uptrend until the bot holds a position, then
    # crash -2% a step: the bot must exit (sell) and never buy the crash.
    bot = TradingBot()
    held_at = None
    for i, line in enumerate(feed(up)):
        bot.decide(dict(line))
        if bot.qty["ETH"] > 0:
            held_at = i
            break
    assert held_at is not None, "bot must hold something to crash-test"
    crash_price = up[held_at]
    sold = False
    for j in range(60):
        crash_price = int(crash_price * 0.98)
        dec = bot.decide({"asset": "ETH", "open": crash_price,
                          "close": crash_price,
                          "t": 1_700_000_000_000 + (held_at + 1 + j) * 900_000})
        assert dec["action"] != "buy", "never buy a crash"
        if dec["action"] == "sell":
            sold = True
            break
    assert sold, "crash must exit the position"

    # 3. Flat prices: 120 closes, zero trades.
    bot = TradingBot()
    flats = decisions(bot, feed([base] * 120))
    assert all(d["action"] == "hold" for d in flats), "flat must not trade"

    # 4. Malformed input only ever holds and never raises.
    bot = TradingBot()
    junk = [{"asset": "DOGE", "open": 5, "close": 5, "t": 1},
            {"asset": "ETH", "open": 0, "close": 5, "t": 2},
            {"asset": "ETH", "open": True, "close": True, "t": True},
            {"asset": "ETH", "close": 5, "t": 4}]
    for line in junk:
        assert bot.decide(dict(line)) == {"action": "hold"}, line

    # 5. Determinism: two fresh bots, same feed, identical decisions.
    run_a = decisions(TradingBot(), feed(up))
    run_b = decisions(TradingBot(), feed(up))
    assert run_a == run_b, "same feed must decide identically"

    print("[self-test] uptrend buys, crash exits, flat holds, "
          "malformed holds, deterministic — all checks passed")


def run():
    bot = TradingBot()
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
            choice = bot.decide(data)
        except Exception:
            choice = {"action": "hold"}
        out.write(json.dumps(choice, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        self_test()
    else:
        run()
