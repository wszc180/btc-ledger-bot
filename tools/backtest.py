#!/usr/bin/env python3
"""Backtest driver for main.py (1234-round rewrite).

Re-implements the house ledger exactly (integer pBTC, fills at the next
candle's open, 0.3% fee, equity curve, score = final BTC x (1 - worst
drawdown)) and drives the real bot over OKX 15-minute candles.

Data: OKX public candles (ETH-BTC and SOL-BTC direct; RAY/BTC as the
RAY-USDT / BTC-USDT ratio per 15m bar, high/low widened the way the house
widens its ratio bars). Refetch with tools/fetch_candles.py; the JSON
files live outside the repo (round working dir) to keep the entry small.

Usage: python3 tools/backtest.py <data-dir> [--bot main.py]

Behaviour is identical to the 1104-round driver; only the structure,
names and comments changed.
"""
import json
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

SCALE = 10 ** 12
START = 1_000_000_000_000
FEE_NUM, FEE_DEN = 9970, 10000
ASSETS = ("ETH", "SOL", "RAY")


def to_pbtc_int(value):
    return int((Decimal(value) * SCALE).to_integral_value())


def after_fee(amount):
    """What remains of an amount after the house's 0.3% fee."""
    return amount * FEE_NUM // FEE_DEN


def build_steps(window):
    """window: {inst: [[ts,o,h,l,c,...], ...]} -> list of steps.

    Each step: {asset: (open, high, low, close)} in pBTC ints, plus t (close ms).
    """
    series = {}
    for inst in ("ETH-BTC", "SOL-BTC"):
        asset = inst.split("-")[0]
        series[asset] = {int(r[0]): tuple(to_pbtc_int(x) for x in r[1:5])
                         for r in window[inst]}
    ray = {int(r[0]): r for r in window["RAY-USDT"]}
    btc = {int(r[0]): r for r in window["BTC-USDT"]}
    out = {}
    for ts, r in ray.items():
        b = btc.get(ts)
        if not b:
            continue
        ro, rh, rl, rc = (Decimal(x) for x in r[1:5])
        bo, bh, bl, bc = (Decimal(x) for x in b[1:5])
        o = int((ro / bo * SCALE).to_integral_value())
        h = int((rh / bl * SCALE).to_integral_value())
        l = int((rl / bh * SCALE).to_integral_value())
        c = int((rc / bc * SCALE).to_integral_value())
        out[ts] = (o, h, l, c)
    series["RAY"] = out
    common = sorted(set(series["ETH"]) & set(series["SOL"]) & set(series["RAY"]))
    steps = []
    for ts in common:
        steps.append({"t": ts + 900_000,
                      "candles": {a: series[a][ts] for a in ASSETS}})
    return steps


class LedgerEngine:
    """The house ledger, re-implemented for backtesting."""

    def __init__(self):
        self.balance = START
        self.pos = {a: 0 for a in ASSETS}
        self.pending = []  # (asset, kind, spend|qty) in decision order
        self.latest = {}
        self.equity_curve = [START]
        self.peak = START
        self.worst_keep_num = START
        self.worst_keep_den = START
        self.trades = 0
        self.fees = 0

    def settle_pending(self, candles):
        for asset, kind, val in self.pending:
            o = candles[asset][0]
            if kind == "buy":
                qty = (after_fee(val) * SCALE) // o
                if qty > 0:
                    self.balance -= val
                    self.pos[asset] += qty
                    self.fees += val - after_fee(val)
                    self.trades += 1
            else:
                qty = min(val, self.pos[asset])
                if qty > 0:
                    proceeds = after_fee(qty * o // SCALE)
                    self.balance += proceeds
                    self.pos[asset] -= qty
                    self.fees += qty * o // SCALE - proceeds
                    self.trades += 1
        self.pending = []

    def equity(self):
        total = self.balance
        for a in ASSETS:
            if self.pos[a] and a in self.latest:
                total += self.pos[a] * self.latest[a] // SCALE
        return total

    def record_close(self):
        eq = self.equity()
        self.equity_curve.append(eq)
        if eq > self.peak:
            self.peak = eq
        if eq * self.worst_keep_den < self.worst_keep_num * self.peak:
            self.worst_keep_num, self.worst_keep_den = eq, self.peak

    def apply(self, asset, dec):
        if not isinstance(dec, dict):
            return
        action = dec.get("action")
        if action not in ("buy", "sell"):
            return
        pct = dec.get("pct")
        if not isinstance(pct, int) or not 20 <= pct <= 100:
            return
        eq = self.equity()
        if action == "buy":
            spend = eq * pct // 100
            reserved = sum(v for _, k, v in self.pending if k == "buy")
            if spend > 0 and spend <= self.balance - reserved:
                self.pending.append((asset, "buy", spend))
        else:
            latest = self.latest[asset]
            qty = (eq * pct // 100) * SCALE // latest
            if qty > 0 and self.pos[asset] > 0:
                self.pending.append((asset, "sell", qty))

    def result(self):
        final = self.balance
        for a in ASSETS:
            if self.pos[a]:
                v = self.pos[a] * self.latest[a] // SCALE
                final += after_fee(v)
                self.fees += v - after_fee(v)
        score = final * self.worst_keep_num // self.worst_keep_den
        dd_ppm = (self.worst_keep_den - self.worst_keep_num) * 1_000_000 // self.worst_keep_den
        return {"final_btc": final / SCALE, "score_btc": score / SCALE,
                "drawdown_ppm": dd_ppm, "trades": self.trades,
                "fees_btc": self.fees / SCALE}


def drive_bot(bot_path, steps):
    proc = subprocess.Popen([sys.executable, str(bot_path)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, bufsize=1)
    eng = LedgerEngine()
    decisions = []
    try:
        for step in steps:
            eng.settle_pending(step["candles"])
            for asset in ASSETS:
                o, h, l, c = step["candles"][asset]
                eng.latest[asset] = c
                line = {"asset": asset, "t": step["t"], "open": str(o),
                        "high": str(h), "low": str(l), "close": str(c),
                        "volume": "0"}
                proc.stdin.write(json.dumps(line) + "\n")
                proc.stdin.flush()
                ans = proc.stdout.readline()
                if not ans:
                    # The bot died mid-feed: stop driving it instead of
                    # crashing on an empty reply; decisions so far stand.
                    break
                dec = json.loads(ans)
                decisions.append(dec)
                eng.apply(asset, dec)
            eng.record_close()
        proc.stdin.close()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    return eng.result(), decisions


def main():
    data_dir = Path(sys.argv[1])
    bot_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).parent.parent / "main.py"
    for path in sorted(data_dir.glob("*.json")):
        window = json.load(open(path))
        steps = build_steps(window)
        result, dec1 = drive_bot(bot_path, steps)
        _, dec2 = drive_bot(bot_path, steps)
        det = "deterministic" if dec1 == dec2 else "NON-DETERMINISTIC!"
        buys = sum(1 for d in dec1 if d.get("action") == "buy")
        sells = sum(1 for d in dec1 if d.get("action") == "sell")
        print(f"{path.stem}: {len(steps)} steps, {det}")
        print(f"  final={result['final_btc']:.6f} BTC  score={result['score_btc']:.6f} BTC"
              f"  maxDD={result['drawdown_ppm']/10000:.2f}%  trades={result['trades']}"
              f" (buy {buys} / sell {sells})  fees={result['fees_btc']:.6f} BTC")
        print(f"  hold baseline: final=1.000000 BTC score=1.000000 BTC (0 trades)")


if __name__ == "__main__":
    main()
