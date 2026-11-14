"""Data-mining experiment with safeguards against overfitting (BTCUSDT spot, long/cash).

Phases (run in this order, each one only looks at its own period):
    python research/rules_experiment.py fetch
    python research/rules_experiment.py search     # 2018-2022 + 200 shuffled searches
    python research/rules_experiment.py validate   # top 10 on 2023-2024
    python research/rules_experiment.py test       # survivors on 2025-01-01 -> today

Execution: signal at the close of bar i -> fill at the open of bar i+1. Time exit: sell at
the open N bars after the entry; the next signal may come from the close of the exit bar.
Condition exit: sell at the next open after a close where the condition is false.
Fee 0.1 % per side, no slippage. Equity marked at every open (log space).
Calmar = CAGR / max drawdown over the period. Standard library only.
"""
import bisect
import json
import math
import operator
import random
import sys
import time
import urllib.request
from datetime import datetime, timezone
from itertools import accumulate
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "research"
OUT = ROOT / "research" / "results"
SYMBOL = "BTCUSDT"
INTERVALS = {"30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
FEE = 0.001
LF = math.log(1 - FEE)
MIN_TRADES = 30
N_SHUFFLE = 200
EXITS = [5, 10, 20, "cond"]


def ts(d):
    return int(datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())


PERIODS = {"search": (ts("2018-01-01"), ts("2023-01-01")),
           "val": (ts("2023-01-01"), ts("2025-01-01")),
           "test": (ts("2025-01-01"), None)}


# ---------------------------------------------------------------- data
def fetch(interval):
    DATA.mkdir(parents=True, exist_ok=True)
    f = DATA / f"{SYMBOL}_{interval}.json"
    rows = json.loads(f.read_text()) if f.exists() else []
    step = INTERVALS[interval]
    cur = (rows[-1][0] + step) * 1000 if rows else ts("2017-08-01") * 1000
    now = time.time() * 1000
    while True:
        url = (f"https://data-api.binance.vision/api/v3/klines?symbol={SYMBOL}&interval={interval}"
               f"&startTime={cur}&limit=1000")
        req = urllib.request.Request(url, headers={"User-Agent": "sma-bot-research"})
        got = json.loads(urllib.request.urlopen(req, timeout=30).read())
        got = [r for r in got if r[6] < now]          # closed candles only
        if not got:
            break
        rows += [[r[0] // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5])] for r in got]
        cur = got[-1][0] + step * 1000
        if len(got) < 1000:
            break
    f.write_text(json.dumps(rows, separators=(",", ":")))
    return rows


def load(interval):
    return json.loads((DATA / f"{SYMBOL}_{interval}.json").read_text())


# ---------------------------------------------------------------- indicators
def sma(v, n):
    out, s = [None] * len(v), 0.0
    for i, x in enumerate(v):
        s += x
        if i >= n:
            s -= v[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(v, n):
    out = [None] * len(v)
    if len(v) < n:
        return out
    e = sum(v[:n]) / n
    out[n - 1] = e
    k = 2 / (n + 1)
    for i in range(n, len(v)):
        e = v[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(c, n=14):
    out = [None] * len(c)
    if len(c) <= n:
        return out
    g = sum(max(c[i] - c[i - 1], 0) for i in range(1, n + 1)) / n
    l = sum(max(c[i - 1] - c[i], 0) for i in range(1, n + 1)) / n
    out[n] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    for i in range(n + 1, len(c)):
        d = c[i] - c[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def atr(h, l, c, n=14):
    out = [None] * len(c)
    tr = [h[0] - l[0]] + [max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])) for i in range(1, len(c))]
    if len(tr) <= n:
        return out
    a = sum(tr[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(tr)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def rolling_median(v, n=100):
    """Median of the last n values (incl. the current one); None until n values exist."""
    out, win, srt = [None] * len(v), [], []
    for i, x in enumerate(v):
        if x is None:
            continue
        win.append(x)
        bisect.insort(srt, x)
        if len(win) > n:
            srt.pop(bisect.bisect_left(srt, win.pop(0)))
        if len(win) == n:
            out[i] = (srt[n // 2 - 1] + srt[n // 2]) / 2
    return out


DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def build_conds(rows, interval):
    """[(name, family, bytes)]: byte i = 1 if the condition holds at the close of bar i."""
    t = [r[0] for r in rows]
    h, l, c, v = ([r[k] for r in rows] for k in (2, 3, 4, 5))
    n = len(c)
    R = rsi(c, 14)
    E = {k: ema(c, k) for k in (20, 50, 200)}
    A = atr(h, l, c, 14)
    va = [A[i] / c[i] if A[i] is not None else None for i in range(n)]
    med = rolling_median(va, 100)
    vs = sma(v, 20)
    conds = []

    def add(name, fam, pred):
        conds.append((name, fam, bytes(1 if pred(i) else 0 for i in range(n))))

    for thr in (20, 30):
        add(f"RSI<{thr}", "rsi", lambda i, thr=thr: R[i] is not None and R[i] < thr)
    for thr in (70, 80):
        add(f"RSI>{thr}", "rsi", lambda i, thr=thr: R[i] is not None and R[i] > thr)
    for k in (20, 50, 200):
        e = E[k]
        add(f"close>EMA{k}", f"ema{k}", lambda i, e=e: e[i] is not None and c[i] > e[i])
        add(f"close<EMA{k}", f"ema{k}", lambda i, e=e: e[i] is not None and c[i] < e[i])
    for k in (5, 20, 60):
        add(f"ret{k}>0", f"ret{k}", lambda i, k=k: i >= k and c[i] > c[i - k])
        add(f"ret{k}<0", f"ret{k}", lambda i, k=k: i >= k and c[i] < c[i - k])
    add("ATR%>med100", "vol", lambda i: med[i] is not None and va[i] > med[i])
    add("ATR%<med100", "vol", lambda i: med[i] is not None and va[i] < med[i])
    add("volume>avg20", "volu", lambda i: vs[i] is not None and v[i] > vs[i])
    add("volume<avg20", "volu", lambda i: vs[i] is not None and v[i] < vs[i])
    if interval == "1d":
        wd = [datetime.fromtimestamp(x, timezone.utc).weekday() for x in t]
        for d in range(7):
            add(f"day={DAYS[d]}", "dow", lambda i, d=d: wd[i] == d)
    return conds


def rule_space(conds):
    """Singles + pairs from different families; each with every exit."""
    combos = [(i,) for i in range(len(conds))]
    combos += [(i, j) for i in range(len(conds)) for j in range(i + 1, len(conds))
               if conds[i][1] != conds[j][1]]
    return [(cb, ex) for cb in combos for ex in EXITS]


def combo_bytes(conds, ints, combo, n):
    if len(combo) == 1:
        return conds[combo[0]][2]
    return (ints[combo[0]] & ints[combo[1]]).to_bytes(n, "big")


def rule_name(conds, combo, ex):
    c = " & ".join(conds[i][0] for i in combo)
    return f"{c} -> exit {'when false' if ex == 'cond' else f'after {ex} bars'}"


# ---------------------------------------------------------------- engine
def trades_of(cb, ex, a, b):
    """Entries/exits (bar indices of the fills) for signals at closes a-1 .. b-2; forced exit at open b."""
    out = []
    lo, hi = max(a - 1, 0), b - 1
    i = cb.find(1, lo, hi)
    while i != -1:
        if ex == "cond":
            j = cb.find(0, i, hi)
            x = b if j == -1 else j + 1
            out.append((i + 1, x))
            if j == -1:
                break
            i = cb.find(1, j, hi)
        else:
            x = min(i + 1 + ex, b)
            out.append((i + 1, x))
            if x >= b:
                break
            i = cb.find(1, x, hi)
    return out


def perf(trades, L, T, a, b):
    """L[k] = log of the fill price at open k (L[n] = last close). Returns stats dict."""
    logeq = peak = mdd = 0.0
    sub = operator.sub
    wins = 0
    for e, x in trades:
        base = logeq + LF - L[e]
        seg = L[e:x + 1]
        rm = list(accumulate(seg, max, initial=peak - base))
        d = max(map(sub, rm[1:], seg))
        if d > mdd:
            mdd = d
        peak = base + rm[-1]
        new = base + L[x] + LF
        wins += new > logeq
        logeq = new
        if peak - logeq > mdd:
            mdd = peak - logeq
    years = (T[b] - T[a]) / (365.25 * 86400)
    cagr = math.exp(logeq / years) - 1
    dd = 1 - math.exp(-mdd)
    return {"trades": len(trades), "ret": math.exp(logeq) - 1, "cagr": cagr, "dd": dd,
            "calmar": cagr / dd if dd > 0 else float("inf"), "win": wins / len(trades) if trades else 0.0,
            "exposure": sum(x - e for e, x in trades) / (b - a)}


def prices(rows):
    step = rows[1][0] - rows[0][0]
    L = [math.log(r[1]) for r in rows] + [math.log(rows[-1][4])]
    T = [r[0] for r in rows] + [rows[-1][0] + step]
    return L, T


def period_idx(rows, period):
    lo, hi = PERIODS[period]
    T = [r[0] for r in rows]
    a = bisect.bisect_left(T, lo)
    b = len(rows) if hi is None else bisect.bisect_left(T, hi)
    return a, b


# ---------------------------------------------------------------- search
def search(rows, interval, a, b, keep=10):
    conds = build_conds(rows, interval)
    n = len(rows)
    ints = [int.from_bytes(c[2], "big") for c in conds]
    L, T = prices(rows)
    res = []
    space = rule_space(conds)
    cache_combo, cache_b = None, None
    for combo, ex in space:
        if combo != cache_combo:
            cache_combo, cache_b = combo, combo_bytes(conds, ints, combo, n)
        tr = trades_of(cache_b, ex, a, b)
        if len(tr) < MIN_TRADES:
            continue
        p = perf(tr, L, T, a, b)
        res.append((p["calmar"], combo, ex, p))
    res.sort(key=lambda r: -r[0])
    return conds, len(space), len(res), res[:keep]


def shuffled(rows, b, seed):
    """Bars 0..b (b = first bar after the search period, its open is the end price).
    Bar shapes (gap, high, low, close relative to open, volume) are permuted; times stay."""
    rows = rows[:b + 1]
    rel = [(rows[i][1] / rows[i - 1][4], rows[i][2] / rows[i][1], rows[i][3] / rows[i][1],
            rows[i][4] / rows[i][1], rows[i][5]) for i in range(1, len(rows))]
    random.Random(seed).shuffle(rel)
    out = [rows[0]]
    pc = rows[0][4]
    for (g, hh, ll, cc, vol), r in zip(rel, rows[1:]):
        o = pc * g
        out.append([r[0], o, o * hh, o * ll, o * cc, vol])
        pc = o * cc
    return out


_ROWS = {}


def _shuffle_job(args):
    interval, seed = args
    if interval not in _ROWS:
        _ROWS[interval] = load(interval)
    rows = _ROWS[interval]
    a, b = period_idx(rows, "search")
    syn = shuffled(rows, b, seed)
    _, _, ok, top = search(syn, interval, a, b)
    return interval, seed, ok, [r[0] for r in top]


def jdump(obj, f):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f).write_text(json.dumps(obj, indent=1, default=str))


def benchmarks(rows, interval, period):
    a, b = period_idx(rows, period)
    L, T = prices(rows)
    c = [r[4] for r in rows]
    e9, e21 = ema(c, 9), ema(c, 21)
    cb = bytes(1 if e9[i] is not None and e21[i] is not None and e9[i] > e21[i] else 0 for i in range(len(rows)))
    return {"bh": perf([(a, b)], L, T, a, b), "ema921": perf(trades_of(cb, "cond", a, b), L, T, a, b),
            "from": datetime.fromtimestamp(T[a], timezone.utc).date().isoformat(),
            "to": datetime.fromtimestamp(T[b], timezone.utc).date().isoformat()}


def run_search(intervals):
    out = {}
    for iv in intervals:
        rows = load(iv)
        a, b = period_idx(rows, "search")
        t0 = time.time()
        conds, nspace, ok, top = search(rows, iv, a, b)
        print(f"{iv}: {nspace} rules, {ok} with >= {MIN_TRADES} trades, {time.time() - t0:.1f}s", flush=True)
        out[iv] = {"n_rules": nspace, "n_ok": ok, "bench": benchmarks(rows, iv, "search"),
                   "top": [{"rule": rule_name(conds, cb, ex), "combo": list(cb), "exit": ex, **p}
                           for _, cb, ex, p in top]}
        for r in out[iv]["top"]:
            print(f"   {r['calmar']:6.2f}  {r['trades']:4d} tr  {r['rule']}")
    jdump(out, "search_real.json")
    jobs = [(iv, s) for iv in intervals for s in range(1, N_SHUFFLE + 1)]
    sh = {iv: [] for iv in intervals}
    t0 = time.time()
    with Pool(12) as pool:
        for k, (iv, seed, ok, cal) in enumerate(pool.imap_unordered(_shuffle_job, jobs, chunksize=1)):
            sh[iv].append({"seed": seed, "n_ok": ok, "top": cal})
            if k % 50 == 0:
                print(f"shuffle {k + 1}/{len(jobs)} {time.time() - t0:.0f}s", flush=True)
                jdump(sh, "search_shuffled.json")
    jdump(sh, "search_shuffled.json")


def rule_bytes(rows, iv, combo):
    conds = build_conds(rows, iv)
    ints = [int.from_bytes(c[2], "big") for c in conds]
    return combo_bytes(conds, ints, tuple(combo), len(rows))


def run_period(period, src_file, out_file, only_passed):
    found = json.loads((OUT / src_file).read_text())
    out = {}
    for iv, d in found.items():
        rows = load(iv)
        a, b = period_idx(rows, period)
        L, T = prices(rows)
        bench = benchmarks(rows, iv, period)
        res = []
        for r in d["top"]:
            if only_passed and not r.get("passed"):
                continue
            p = perf(trades_of(rule_bytes(rows, iv, r["combo"]), r["exit"], a, b), L, T, a, b)
            passed = p["calmar"] > 0 and p["calmar"] > bench["bh"]["calmar"]
            res.append({"rule": r["rule"], "combo": r["combo"], "exit": r["exit"],
                        "search_calmar": r.get("search_calmar", r["calmar"]), **p, "passed": passed})
        out[iv] = {"bench": bench, "top": res}
        print(f"{iv} {period}: B&H calmar {bench['bh']['calmar']:.2f}, EMA9/21 {bench['ema921']['calmar']:.2f}")
        for r in res:
            print(f"   {'PASS' if r['passed'] else '    '} {r['calmar']:6.2f} {r['trades']:4d} tr  {r['rule']}")
    jdump(out, out_file)


if __name__ == "__main__":
    cmd = sys.argv[1]
    ivs = sys.argv[2:] or list(INTERVALS)
    if cmd == "fetch":
        for iv in ivs:
            print(iv, len(fetch(iv)))
    elif cmd == "search":
        run_search(ivs)
    elif cmd == "validate":
        run_period("val", "search_real.json", "validation.json", False)
    elif cmd == "test":
        run_period("test", "validation.json", "test.json", True)
