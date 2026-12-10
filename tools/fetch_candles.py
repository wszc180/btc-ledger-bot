import json, subprocess, time
from datetime import datetime

def okx(inst, before_ms, limit=300):  # NOTE: OKX "after" pages backwards from the given ts
    url = f"https://www.okx.com/api/v5/market/candles?instId={inst}&bar=15m&after={before_ms}&limit={limit}"
    for attempt in range(3):
        r = subprocess.run(["curl","-s","-m","30",url], capture_output=True, text=True)
        try:
            d = json.loads(r.stdout)
        except Exception:
            time.sleep(2); continue
        if d.get("code") == "0":
            rows = sorted(d["data"], key=lambda x: int(x[0]))
            return rows
        time.sleep(2)
    raise RuntimeError(f"OKX failed {inst}: {r.stdout[:200]}")

def ts(s):
    return int(datetime.fromisoformat(s.replace("Z","+00:00")).timestamp()*1000)

windows = {
    "w1_practice_dec01_04": "2026-12-01T00:00:00Z",
    "w2_dec04_07": "2026-12-04T00:00:00Z",
    "w3_dec07_10": "2026-12-07T00:00:00Z",
    "w4_nov28_dec01": "2026-11-28T00:00:00Z",
}
for name, start in windows.items():
    t0 = ts(start); end = t0 + 288*900_000
    data = {}
    for inst in ["ETH-BTC","SOL-BTC","RAY-USDT","BTC-USDT"]:
        rows = [r for r in okx(inst, end) if t0 <= int(r[0]) < end]
        data[inst] = rows
        print(name, inst, len(rows), flush=True)
        time.sleep(0.5)
    json.dump(data, open(f"/home/hatch/workspace/agent-earning/round-1004-1210/backtest-data/{name}.json","w"))
print("done", flush=True)
