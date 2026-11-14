#!/usr/bin/env python3
"""
Bitcoin strategy bot — backtester + live paper trading, with a web dashboard.

Data: Binance public market data (no API key, no account needed).

Strategies (both run through the same code path in backtest and live):
  cross    fast MA crosses ABOVE slow MA -> BUY (all-in), crosses BELOW -> SELL.
           Optional: EMA instead of SMA, minimum gap, trend filter, RSI filter,
           stop-loss and trailing stop.
  fractal  "EMA ribbon + Williams fractal": trend when EMA20 > EMA50 > EMA100,
           price pulls back into the ribbon, a Williams fractal confirms the swing
           low, enter on the next open. Stop below EMA50 (EMA100 if the pullback
           went below EMA50), target = 1.5 x risk. Shorts mirrored, backtest only.

Signals are checked on CLOSED candles. Backtest fills happen at the next
candle's open; live fills at the current price. Market orders pay the taker fee
plus slippage, take-profit limit orders pay the maker fee. Nothing is ever sent
to an exchange.

Run:
  python app.py            # real Binance prices
  python app.py --demo     # simulated prices, works offline
Then open http://localhost:8000

Python 3.9+ standard library only.
"""

import argparse
import bisect
import datetime as dt
import json
import math
import random
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# When started as `python app.py` this module is __main__; register it as "app" too so
# futures.py (which does `import app`) shares this module instead of loading a second copy.
sys.modules.setdefault("app", sys.modules[__name__])

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"

INTERVALS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800,
             "1h": 3600, "2h": 7200, "4h": 14400, "6h": 21600, "12h": 43200, "1d": 86400}
MAX_BACKTEST_CANDLES = 200_000

DEFAULT_STRATEGY = {
    "kind": "cross",      # "cross" (MA crossover) or "fractal" (EMA ribbon + Williams fractal)
    # --- crossover ---
    "ma_type": "sma",     # "sma" or "ema"
    "fast": 20, "slow": 50,
    "gap": 0.0,           # % the averages must separate before a cross counts (0 = any cross)
    "trend_len": 0,       # only buy when close > SMA(trend_len); 0 = off
    "rsi_len": 14,
    "rsi_max": 0.0,       # only buy when RSI < rsi_max; 0 = off
    "stop": 0.0,          # stop-loss % below entry; 0 = off
    "trail": 0.0,         # trailing stop % below highest close since entry; 0 = off
    # --- EMA ribbon + Williams fractal ---
    "ema1": 20, "ema2": 50, "ema3": 100,
    "frac_n": 2,          # candles on each side of the fractal pivot (2 = classic 5-candle fractal)
    "pullback": "wick",   # "wick": pivot candle's low (high for shorts) reaches EMA1; "close": its close does
    "stop_buf": 0.0,      # extra % beyond the EMA used as the stop
    "rr": 1.5,            # target = rr x risk
    "skip_deep": True,    # skip setups whose pivot went through EMA3 (the stop would sit above the swing low)
    "trend_exit": False,  # close at the next open if the EMA order breaks while in a trade
    "shorts": False,      # mirrored short setups: futures / backtest only, never live
    # --- position size (both strategies) ---
    "sizing": "all_in",   # "all_in", "risk" (% of current equity) or "risk_fixed" (% of start cash, no compounding)
    "risk_pct": 1.0,      # risk sizing: % lost if the stop is hit; size capped at 1x equity (spot)
}
DEFAULT_COSTS = {"fee": 0.1, "fee_maker": 0.08, "slippage": 0.05}   # % per fill (OKX spot taker / maker)


# ==========================================================================
# Data sources
# ==========================================================================

def http_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"accept": "application/json",
                                               "user-agent": "sma-paper-bot/3.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


class Binance:
    """Binance spot market data. Public endpoints, no key required."""
    name, label = "binance", "Binance live prices"
    # data-api.binance.vision is Binance's market-data-only mirror (fallback)
    BASES = ["https://api.binance.com", "https://data-api.binance.vision"]

    def __init__(self):
        self.base_i = 0

    def _get(self, path, params):
        q = urllib.parse.urlencode(params)
        last = None
        for k in range(len(self.BASES)):
            i = (self.base_i + k) % len(self.BASES)
            try:
                data = http_json(f"{self.BASES[i]}{path}?{q}")
                self.base_i = i
                return data
            except urllib.error.HTTPError as e:
                if e.code in (418, 429):          # rate limited: don't hammer the mirror
                    raise
                if e.code == 400:
                    raise ValueError(e.read().decode(errors="ignore")[:200])
                last = e
            except Exception as e:
                last = e
        raise last

    @staticmethod
    def _parse(rows):
        now_ms = time.time() * 1000
        return [{"t": r[0] // 1000, "o": float(r[1]), "h": float(r[2]), "l": float(r[3]),
                 "c": float(r[4]), "closed": r[6] < now_ms} for r in rows]

    def recent(self, symbol, interval, n):
        rows = self._get("/api/v3/klines", {"symbol": symbol, "interval": interval,
                                            "limit": min(max(n, 2), 1000)})
        return self._parse(rows)

    def history(self, symbol, interval, start_ms, end_ms):
        out, cur, step = [], int(start_ms), INTERVALS[interval] * 1000
        while cur < end_ms:
            rows = self._get("/api/v3/klines", {"symbol": symbol, "interval": interval,
                                                "startTime": cur, "endTime": int(end_ms),
                                                "limit": 1000})
            if not rows:
                break
            out += self._parse(rows)
            cur = rows[-1][0] + step
            if len(rows) < 1000:
                break
            time.sleep(0.05)
        return [c for c in out if c["closed"]]


class Demo:
    """Simulated prices: a random walk with a slowly drifting trend.
    Live mode is accelerated: every poll closes one candle."""
    name, label = "demo", "Simulated prices (offline demo)"

    def __init__(self):
        self.live = None

    @staticmethod
    def _walk(rng, n, p, drift=0.0):
        out = []
        for _ in range(n):
            drift = 0.98 * drift + rng.gauss(0, 0.00006)
            o = p
            p = p * math.exp(drift + rng.gauss(0, 0.0018))
            h = max(o, p) * (1 + abs(rng.gauss(0, 0.0008)))
            l = min(o, p) * (1 - abs(rng.gauss(0, 0.0008)))
            out.append((o, h, l, p))
        return out, p, drift

    def history(self, symbol, interval, start_ms, end_ms):
        """Generated backwards from a fixed anchor (start of today), so the same
        candle always has the same price no matter how far back you ask."""
        step = INTERVALS[interval]
        anchor = int(time.time() // 86400 * 86400) // step * step
        t_end = int(end_ms // 1000 // step * step)
        oldest = int(start_ms // 1000 // step * step)
        n_back = (anchor - min(oldest, anchor)) // step + 1     # always generate the anchor candle itself
        rng = random.Random(f"{symbol}-{interval}-{anchor}")
        walk, _, _ = self._walk(rng, n_back, 68_000.0)       # walk[k] = candle at anchor - k*step (reversed)
        out = {}
        for k, (o, h, l, c) in enumerate(walk):
            out[anchor - k * step] = {"t": anchor - k * step, "o": c, "h": h, "l": l, "c": o, "closed": True}
        if t_end > anchor:                                      # forward part after the anchor
            rng2 = random.Random(f"{symbol}-{interval}-{anchor}-fwd")
            fwd, _, _ = self._walk(rng2, (t_end - anchor) // step, out[anchor]["c"])
            for k, (o, h, l, c) in enumerate(fwd, 1):
                out[anchor + k * step] = {"t": anchor + k * step, "o": o, "h": h, "l": l, "c": c, "closed": True}
        return [out[t] for t in sorted(out) if oldest <= t < t_end]

    def recent(self, symbol, interval, n):
        step = INTERVALS[interval]
        lv = self.live
        if lv is None or lv["interval"] != interval:
            now = time.time() * 1000
            hist = self.history(symbol, interval, now - step * 1000 * 600, now)
            lv = self.live = {"interval": interval, "candles": hist, "rng": random.Random(),
                              "drift": 0.0}
        else:
            last = lv["candles"][-1]
            walk, _, lv["drift"] = self._walk(lv["rng"], 1, last["c"], lv["drift"])
            o, h, l, c = walk[0]
            lv["candles"].append({"t": last["t"] + step, "o": o, "h": h, "l": l, "c": c, "closed": True})
            lv["candles"] = lv["candles"][-2000:]
        out = [dict(c) for c in lv["candles"][-n:]]
        out[-1]["closed"] = False
        return out


# ==========================================================================
# History cache (so repeated backtests don't re-download)
# ==========================================================================

def load_history(src, symbol, interval, start_ms, end_ms):
    """Candles with open time in [start_ms, end_ms). Cached per symbol/interval;
    only the missing stretches inside the requested range are downloaded, so a
    cache holding several separate periods never produces silent gaps."""
    if src.name == "demo" or getattr(src, "own_cache", False):     # demo data / sources with their own cache (forex)
        return src.history(symbol, interval, start_ms, end_ms)
    DATA_DIR.mkdir(exist_ok=True)
    f = DATA_DIR / f"{symbol}_{interval}.json"
    step = INTERVALS[interval]
    try:
        cache = json.loads(f.read_text()) if f.exists() else []
    except Exception:
        cache = []
    by_t = {c["t"]: c for c in cache}
    lo = -(-int(start_ms) // (step * 1000)) * step          # first candle open at/after start (s)
    hi = int(end_ms // 1000)
    missing, cur = [], lo
    for t in sorted(t for t in by_t if lo <= t < hi):
        if t > cur:
            missing.append((cur, t))
        cur = t + step
    if cur < hi:
        missing.append((cur, hi))
    added = 0
    for a, b in missing:
        for c in src.history(symbol, interval, a * 1000, b * 1000):
            added += c["t"] not in by_t
            by_t[c["t"]] = c
    if added:
        f.write_text(json.dumps([by_t[t] for t in sorted(by_t)], separators=(",", ":")))
    return [by_t[t] for t in sorted(by_t) if lo <= t < hi]


# ==========================================================================
# Indicators (all computed from candle closes; None until enough data)
# ==========================================================================

def sma(values, n):
    out, s = [None] * len(values), 0.0
    for i, v in enumerate(values):
        s += v
        if i >= n:
            s -= values[i - n]
        if i >= n - 1:
            out[i] = s / n
    return out


def ema(values, n):
    """EMA seeded with the SMA of the first n values. Skips leading Nones."""
    out = [None] * len(values)
    start = next((i for i, v in enumerate(values) if v is not None), None)
    if start is None or start + n > len(values):
        return out
    e = sum(values[start:start + n]) / n
    out[start + n - 1] = e
    k = 2 / (n + 1)
    for i in range(start + n, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(closes, n=14):
    """Wilder's RSI."""
    out = [None] * len(closes)
    if len(closes) <= n:
        return out
    g = l = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        g += max(d, 0)
        l += max(-d, 0)
    ag, al = g / n, l / n
    out[n] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        ag = (ag * (n - 1) + max(d, 0)) / n
        al = (al * (n - 1) + max(-d, 0)) / n
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def macd(closes, fast=12, slow=26, signal=9):
    a, b = ema(closes, fast), ema(closes, slow)
    line = [x - y if x is not None and y is not None else None for x, y in zip(a, b)]
    sig = ema(line, signal)
    hist = [x - y if x is not None and y is not None else None for x, y in zip(line, sig)]
    return line, sig, hist


def bollinger(closes, n=20, k=2.0):
    mid = sma(closes, n)
    up, lo = [None] * len(closes), [None] * len(closes)
    for i in range(n - 1, len(closes)):
        w = closes[i - n + 1:i + 1]
        m = mid[i]
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        up[i], lo[i] = m + k * sd, m - k * sd
    return mid, up, lo


def fractals(candles, n):
    """Williams fractals, reported on the bar where they become KNOWN.
    bull[i] / bear[i] is the index j = i - n of a pivot whose low is strictly
    lower (high strictly higher) than the n candles before AND the n after it.
    The last of those 'after' candles is bar i, so nothing here looks ahead."""
    lows, highs = [c["l"] for c in candles], [c["h"] for c in candles]
    bull, bear = [None] * len(candles), [None] * len(candles)
    for i in range(2 * n, len(candles)):
        j = i - n
        if all(lows[j] < lows[j - k] and lows[j] < lows[j + k] for k in range(1, n + 1)):
            bull[i] = j
        if all(highs[j] > highs[j - k] and highs[j] > highs[j + k] for k in range(1, n + 1)):
            bear[i] = j
    return bull, bear


def atr(candles, n=14):
    """Wilder's ATR: SMA of the first n true ranges, then RMA. None until ready."""
    out = [None] * len(candles)
    tr = []
    for i, c in enumerate(candles):
        pc = candles[i - 1]["c"] if i else None
        tr.append(c["h"] - c["l"] if pc is None else max(c["h"] - c["l"], abs(c["h"] - pc), abs(c["l"] - pc)))
    if len(tr) <= n:
        return out
    a = sum(tr[1:n + 1]) / n                  # first TR (no previous close) is skipped, like most charting tools
    out[n] = a
    for i in range(n + 1, len(tr)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def realized_vol(candles, n):
    """Annualised volatility: stdev of the last n log returns (close to close) x sqrt(candles
    per year), crypto trades 365 days a year. None until n returns exist."""
    step = candle_step(candles)
    per_year = 365 * 86400 / step
    C = [c["c"] for c in candles]
    out = [None] * len(C)
    lr = [None] + [math.log(C[i] / C[i - 1]) for i in range(1, len(C))]
    for i in range(n, len(C)):
        w = lr[i - n + 1:i + 1]
        m = sum(w) / n
        out[i] = math.sqrt(sum((x - m) ** 2 for x in w) / (n - 1) * per_year)
    return out


def candle_step(candles):
    """Candle length in seconds, inferred from the data (smallest gap between opens)."""
    gaps = [b["t"] - a["t"] for a, b in zip(candles[:200], candles[1:201]) if b["t"] > a["t"]]
    return min(gaps) if gaps else 60


def htf_ema_closed(candles, n, mult):
    """EMA(n) of a higher timeframe (mult x the chart interval, aligned to UTC multiples of
    it, as Binance aligns 1h / 4h candles), from CLOSED higher-timeframe candles only.
    out[i] = the value after the last higher-timeframe candle that has closed by the close
    of chart bar i. A higher-timeframe candle closes with its last chart bar; if that bar is
    missing in the data, it is taken as closed at the next bar (one bar late, never early)."""
    step = candle_step(candles)
    H = step * mult
    out = [None] * len(candles)
    closes, e, k = [], None, 2 / (n + 1)
    cur_key, cur_close = None, None

    def push(v):
        nonlocal e
        closes.append(v)
        if len(closes) == n:
            e = sum(closes) / n
        elif len(closes) > n:
            e = v * k + e * (1 - k)

    for i, c in enumerate(candles):
        key = c["t"] // H
        if cur_key is not None and key != cur_key:           # previous period ended without its last bar
            push(cur_close)
        cur_key, cur_close = key, c["c"]
        if (c["t"] + step) % H == 0:                         # this bar closes the higher-timeframe candle
            push(cur_close)
            cur_key = None
        out[i] = e
    return out


def stoch_rsi_k(closes, rsi_len=14, stoch_len=14, smooth=3):
    """Stochastic RSI %K (as TradingView: sma(stoch(rsi, rsi, rsi, stoch_len), smooth)).
    None where the RSI range of the window is zero (TradingView gives na there too)."""
    r, n = rsi(closes, rsi_len), len(closes)
    st, k = [None] * n, [None] * n
    for i in range(stoch_len - 1, n):
        w = r[i - stoch_len + 1:i + 1]
        if None in w:
            continue
        lo, hi = min(w), max(w)
        st[i] = (r[i] - lo) / (hi - lo) * 100 if hi > lo else None
    for i in range(smooth - 1, n):
        w = st[i - smooth + 1:i + 1]
        if None not in w:
            k[i] = sum(w) / smooth
    return r, k


def pivot_left_1(vals, left, i, hi=True):
    """ta.pivothigh / ta.pivotlow(left, 1) evaluated at bar i: the pivot is bar i-1, strictly
    above (below) the `left` bars before it and bar i after it. Returns the pivot value or None."""
    j = i - 1
    if j - left < 0:
        return None
    v = vals[j]
    if hi:
        ok = vals[i] < v and all(vals[j - q] < v for q in range(1, left + 1))
    else:
        ok = vals[i] > v and all(vals[j - q] > v for q in range(1, left + 1))
    return v if ok else None


def sfp_lux(candles, n, confirm=False):
    """Port of LuxAlgo's "Swing Failure Pattern" (volume validation 'None').
    Swing = ta.pivothigh(n, 1) (n candles left, 1 right); it replaces the previous swing
    and is never used up or dropped. Bearish SFP candle: high > swing, open < swing and
    close < swing (bullish mirrored). Confirmation: a later (or the same) close below the
    lowest low between the swing and the SFP (bullish: above the highest high), while the
    SFP is still the latest one, its swing is not closed through and is < 500 bars old.
    Returns (bull, bear): lists of (known_bar, sfp_bar). confirm=False: known at the SFP
    candle (the label as it appears live); confirm=True: known at the confirmation candle."""
    H, L, O, C = [c["h"] for c in candles], [c["l"] for c in candles], [c["o"] for c in candles], [c["c"] for c in candles]
    out = {1: [], -1: []}
    sw = {1: None, -1: None}                  # (price, bar) of the latest swing low (1) / high (-1)
    act = {1: None, -1: None}                 # active unconfirmed SFP: dict(j, sw, swb, opp)
    for i in range(len(candles)):
        for d in (-1, 1):                     # the script runs the bearish block first
            pv = pivot_left_1(H if d < 0 else L, n, i, hi=d < 0)
            if pv is not None:
                sw[d] = (pv, i - 1)
            if sw[d] is not None:
                lv, bx = sw[d]
                hit = (H[i] > lv and O[i] < lv and C[i] < lv) if d < 0 else (L[i] < lv and O[i] > lv and C[i] > lv)
                if hit:
                    seg = (L if d < 0 else H)[bx + 1:i]
                    opp = min([lv] + seg) if d < 0 else max([lv] + seg)
                    act[d] = {"j": i, "sw": lv, "swb": bx, "opp": opp, "done": False}
                    if not confirm:
                        out[d].append((i, i))
            a = act[d]
            if a and not a["done"]:
                if (C[i] < a["opp"]) if d < 0 else (C[i] > a["opp"]):
                    a["done"] = True
                    if confirm:
                        out[d].append((i, a["j"]))
                if not a["done"] and (i - a["swb"] > 500 or ((C[i] > a["sw"]) if d < 0 else (C[i] < a["sw"]))):
                    act[d] = None             # inactive before confirmation: the script deletes the label
    return out[1], out[-1]


def sfp(candles, n, swings="latest", tap_kills=False, src=False):
    """Swing failure patterns, flagged on the SFP candle itself (known at its close).
    Shared by the SFP strategies. Swings are strict pivots with n candles on each side
    (fractals(candles, n); n=1 = a 3-candle swing, known at the close of the candle after
    it); a swing only counts from the candle AFTER the one that confirms it.
    swings='latest': only the most recent swing low / high is tracked; 'all': every swing
    that is not used up or broken yet. Bullish SFP: low < swing low and close > swing low.
    A swing is used up by its first SFP, and dropped when a candle closes beyond it.
    tap_kills=True: any wick through the swing also uses it up ("untapped" swings only).
    src=True also returns, per SFP candle, the bars of the swings it swept."""
    bull_piv, bear_piv = fractals(candles, n)
    N = len(candles)
    bull, bear = [False] * N, [False] * N
    bsrc, ssrc = [None] * N, [None] * N
    los, his = [], []                         # (level, pivot bar)
    for i, c in enumerate(candles):
        if los:
            hit = [b for lv, b in los if c["l"] < lv < c["c"]]
            if hit:
                bull[i], bsrc[i] = True, hit
            los = [(lv, b) for lv, b in los
                   if not (c["l"] < lv < c["c"] or c["c"] < lv or (tap_kills and c["l"] < lv))]
        if his:
            hit = [b for hv, b in his if c["h"] > hv > c["c"]]
            if hit:
                bear[i], ssrc[i] = True, hit
            his = [(hv, b) for hv, b in his
                   if not (c["h"] > hv > c["c"] or c["c"] > hv or (tap_kills and c["h"] > hv))]
        if bull_piv[i] is not None:
            lv = (candles[bull_piv[i]]["l"], bull_piv[i])
            los = [lv] if swings == "latest" else los + [lv]
        if bear_piv[i] is not None:
            hv = (candles[bear_piv[i]]["h"], bear_piv[i])
            his = [hv] if swings == "latest" else his + [hv]
    return (bull, bear, bsrc, ssrc) if src else (bull, bear)


def strategy_lines(candles, p):
    """Everything the strategy reads, as series aligned with the candles.
    values_at(lines, i) is what the strategy sees at the close of bar i.
    Each registered strategy builds its own (see the strategy classes)."""
    return STRATEGIES[p["kind"]].lines(candles, p)


def chart_indicators(closes, lines):
    """Extra series for the chart panes (always computed)."""
    m_line, m_sig, m_hist = macd(closes)
    bb_mid, bb_up, bb_lo = bollinger(closes)
    return {"rsi": lines["rsi"], "macd": m_line, "macd_signal": m_sig, "macd_hist": m_hist,
            "bb_mid": bb_mid, "bb_up": bb_up, "bb_lo": bb_lo, "trend": lines["trend"]}


def chart_mas(s, lines):
    """The moving averages drawn on the price chart for this strategy (max 3;
    key = colour token: 'fast', 'slow' or 'ma3')."""
    return STRATEGIES[s["kind"]].mas(s, lines)


# ==========================================================================
# Strategy parameters
# ==========================================================================

def _bool(v):
    return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")


def parse_strategy(p, base=None, allow_shorts=True):
    s = dict(base or DEFAULT_STRATEGY)
    for k, v in DEFAULT_STRATEGY.items():
        if k not in s:
            s[k] = v
    for k in ("fast", "slow", "trend_len", "rsi_len", "ema1", "ema2", "ema3", "frac_n"):
        if k in p and p[k] not in (None, ""):
            s[k] = int(float(p[k]))
    for k in ("gap", "rsi_max", "stop", "trail", "rr", "stop_buf", "risk_pct"):
        if k in p and p[k] not in (None, ""):
            s[k] = float(p[k])
    for k in ("skip_deep", "trend_exit", "shorts"):
        if k in p and p[k] not in (None, ""):
            s[k] = _bool(p[k])
    if "kind" in p:
        k = str(p["kind"]).lower()
        s["kind"] = k if k in STRATEGIES else "cross"
    for cls in STRATEGIES.values():           # parameters of strategies added through the registry
        for spec in cls.PARAMS:
            k = spec["key"]
            if k not in BUILTIN_KEYS and k in p and p[k] not in (None, ""):
                s[k] = coerce_param(spec, p[k])
    if "ma_type" in p:
        s["ma_type"] = "ema" if str(p["ma_type"]).lower() == "ema" else "sma"
    if "pullback" in p:
        s["pullback"] = "close" if str(p["pullback"]).lower() == "close" else "wick"
    if "sizing" in p:
        v = str(p["sizing"]).lower()
        s["sizing"] = v if v in ("risk", "risk_fixed") else "all_in"
    if not allow_shorts:
        s["shorts"] = False
    if not 1 <= s["fast"] < s["slow"] <= 1000:
        raise ValueError("Fast average must be shorter than slow average (max 1000).")
    if s["trend_len"] < 0 or s["trend_len"] > 2000:
        raise ValueError("Trend filter length must be 0 (off) to 2000.")
    if not 2 <= s["rsi_len"] <= 200:
        raise ValueError("RSI length must be 2 to 200.")
    if not 0 <= s["rsi_max"] <= 100:
        raise ValueError("RSI limit must be 0 (off) to 100.")
    for k in ("gap", "stop", "trail", "stop_buf"):
        if not 0 <= s[k] < 50:
            raise ValueError(f"{k} must be between 0 and 50 %.")
    if not 1 <= s["ema1"] < s["ema2"] < s["ema3"] <= 1000:
        raise ValueError("EMA lengths must increase: fast < middle < slow (max 1000).")
    if not 1 <= s["frac_n"] <= 10:
        raise ValueError("Fractal size must be 1 to 10 candles on each side.")
    if not 0.1 <= s["rr"] <= 20:
        raise ValueError("Target must be 0.1 to 20 x risk.")
    if not 0 < s["risk_pct"] <= 100:
        raise ValueError("Risk per trade must be above 0 and at most 100 %.")
    for cls in STRATEGIES.values():
        cls.validate(s)
    return s


def coerce_param(spec, v):
    """Parse one registry parameter from a request (used for strategies added via @register)."""
    t = spec["type"]
    if t == "bool":
        return _bool(v)
    if t == "choice":
        v = str(v)
        if v not in [o[0] for o in spec["options"]]:
            raise ValueError(f"{spec['label']}: unknown option {v!r}.")
        return v
    v = int(float(v)) if t == "int" else float(v)
    if ("min" in spec and v < spec["min"]) or ("max" in spec and v > spec["max"]):
        raise ValueError(f"{spec['label']} must be between {spec.get('min', '-inf')} and {spec.get('max', 'inf')}.")
    return v


def warmup_bars(s):
    return STRATEGIES[s["kind"]].warmup(s)


def ma_name(s, which):
    return f"{'fast' if which == 'fast' else 'slow'} {s['ma_type'].upper()}({s[which]})"


def strategy_label(s):
    return STRATEGIES[s["kind"]].title(s)


# ==========================================================================
# Strategies — bar-by-bar decisions, shared by the spot backtest, the futures
# backtest (futures.py) and the live bot. Every strategy is one class,
# registered with @register; the dashboard builds its forms from the registry.
#
# To ADD a strategy: subclass BaseStrategy, set kind/label/PARAMS, implement
# lines(), mas(), on_close() and plan() (exit_levels() if it uses stops), and
# decorate it with @register. Existing strategies stay untouched.
#
#   lines(candles, p)        -> dict of series aligned with the candles (no look-ahead!)
#   on_close(v, bar, side)   -> {'event', 'action', 'reason', 'blocked', 'setups', ...}
#       v: values_at(lines, i) for this closed bar; side: 1 long, -1 short, 0 flat.
#       action: 'BUY' | 'SHORT' (open) or 'SELL' | 'EXIT' (close), filled on the next bar.
#       Futures only: 'BUY' while short / 'SHORT' while long = close and reverse.
#   plan(px, side, act)      -> {'stop', 'target'} for an entry filling at px, or None to skip it.
#   exit_levels(pos)         -> (stop, stop_kind, target) checked intrabar / on every live poll.
#   shorts                   -> constructor argument: None = the strategy's spot default,
#                               True/False = forced by the execution layer (futures).
# ==========================================================================

STRATEGIES = {}
BUILTIN_KEYS = set(DEFAULT_STRATEGY)        # parsed/validated by parse_strategy itself


def P(key, label, type_, default, **kw):
    """One strategy parameter, as shown in the dashboard forms.
    type_: 'int' | 'float' | 'bool' | 'choice'; kw: min, max, step, options=[(value, text)]."""
    spec = {"key": key, "label": label, "type": type_, "default": default, **kw}
    if type_ == "bool" and "options" not in spec:
        spec["options"] = [("1", "On"), ("0", "Off")]
    return spec


def register(cls):
    """Add a strategy to the registry (use as a class decorator)."""
    if cls.kind in STRATEGIES:
        raise ValueError(f"Strategy kind {cls.kind!r} is already registered.")
    owned = {s["key"] for c in STRATEGIES.values() for s in c.PARAMS}
    for spec in cls.PARAMS:
        if spec["key"] in owned:
            raise ValueError(f"{cls.__name__}: parameter {spec['key']!r} is already used by another strategy.")
        DEFAULT_STRATEGY.setdefault(spec["key"], spec["default"])
    STRATEGIES[cls.kind] = cls
    return cls


def strategy_registry():
    """What the dashboard needs to build its strategy pickers and forms."""
    def opts(spec):
        return [[str(int(v)) if isinstance(v, bool) else str(v), t] for v, t in spec.get("options", [])]
    return [{"kind": c.kind, "label": c.label, "title": c.title_text or c.label, "subtitle": c.subtitle,
             "help": c.HELP, "short_rules": c.short_rules, "spot_backtest_shorts": c.spot_backtest_shorts,
             "default_sizing": c.default_sizing,
             "params": [{**{k: v for k, v in s.items() if k != "options"}, "options": opts(s),
                         "default": (str(int(s["default"])) if s["type"] == "bool" else s["default"])} for s in c.PARAMS]}
            for c in STRATEGIES.values()]


class BaseStrategy:
    """Entries a strategy refuses in plan() can be counted in self.skips {reason: count}."""
    kind = "base"
    label = "Base"
    title_text = None             # heading of the strategy's settings block (default: label)
    subtitle = ""
    HELP = []                     # help lines (HTML) under the settings block
    PARAMS = []
    short_rules = False           # has mirrored short rules (used by the futures backtest)
    spot_backtest_shorts = False  # the spot backtester may run those shorts (labelled backtest only)
    default_sizing = "all_in"

    def __init__(self, p, state=None, shorts=None):
        self.p = p
        self.shorts = bool(shorts) if shorts is not None else False
        self.skips, self.last_skip = {}, None

    @staticmethod
    def lines(candles, p):
        raise NotImplementedError

    @staticmethod
    def mas(s, lines):
        return []

    @classmethod
    def warmup(cls, s):
        return 62

    @classmethod
    def title(cls, s):
        return cls.label

    @classmethod
    def validate(cls, s):
        pass

    def state(self):
        return {}

    def needs_prime(self):
        return False

    def reset_signal(self):
        pass

    def blockers(self, v, close):
        return []

    def plan(self, px, side, act):
        return {"stop": act.get("stop"), "target": act.get("target")}

    def opened(self, px, side=1):
        pass

    def closed(self):
        pass

    def exit_levels(self, pos):
        if not pos:
            return None, None, None
        return pos.get("stop"), "stop-loss", pos.get("target")

    # Working entry orders (e.g. a buy stop that waits several candles). The engines ask on
    # every candle while flat, before the exit check (so an entry and its stop / target can
    # happen in the same candle). Return (raw fill price, side, act) or None; act is passed
    # to plan() like an on_close() action.
    def order_bar(self, c):
        return None

    def order_tick(self, price, t):
        return None

    # Exits, called by the execution layers. Override only for exits that change while the
    # trade is open (e.g. a break-even stop); the defaults use exit_levels().
    fill_costs = None             # {'taker', 'slip'} (fractions), set by the execution layer before trading

    def exit_bar(self, pos, c):
        """Backtest: exit inside candle c -> (raw fill price, reason, is_limit) or None."""
        return exit_hit_bar(self.exit_levels(pos), pos["side"], c)

    def exit_tick(self, pos, price, t):
        """Live: exit at this price check -> (raw fill price, reason, is_limit) or None."""
        return exit_hit_price(self.exit_levels(pos), pos["side"], price)

    @classmethod
    def chart(cls, s, lines, candles, start):
        """Optional extra chart data (oscillator pane, markers); None = nothing extra."""
        return None


@register
class Strategy(BaseStrategy):
    """MA crossover.

    zone: 'bull' when fast is above slow by more than gap %, 'bear' when below
    by more than gap %. A move from bear to bull is a golden cross: it 'arms'
    an entry, which happens as soon as the filters pass (while still bull).
    A move to bear is a death cross: it disarms and exits. After a stop-loss
    exit the bot waits for a fresh golden cross.

    With shorts=True (futures only) it trades both ways: death cross -> short,
    golden cross -> cover (and go long). Spot never passes shorts, so spot
    behaviour is the long-only code path below, unchanged."""
    kind = "cross"
    label = "MA crossover"
    title_text = "MA crossover"
    subtitle = "0 turns an option off"
    short_rules = True
    PARAMS = [
        P("fast", "Fast average", "int", 20, min=1, max=999),
        P("slow", "Slow average", "int", 50, min=2, max=1000),
        P("ma_type", "Average type", "choice", "sma", options=[("sma", "SMA"), ("ema", "EMA")]),
        P("gap", "Min gap %", "float", 0.0, min=0, max=49.99, step=0.05),
        P("trend_len", "Trend filter SMA", "int", 0, min=0, max=2000, step=10),
        P("rsi_len", "RSI length", "int", 14, min=2, max=200),
        P("rsi_max", "Buy only if RSI <", "float", 0.0, min=0, max=100),
        P("stop", "Stop-loss %", "float", 0.0, min=0, max=49.99, step=0.5),
        P("trail", "Trailing stop %", "float", 0.0, min=0, max=49.99, step=0.5),
        P("x_trend_exit", "Close below the trend SMA", "bool", False, options=[(False, "Keep the position"), (True, "Sell (re-buy when back above)")]),
        P("x_atr_mult", "Chandelier exit (× ATR, 0 = off)", "float", 0.0, min=0, max=20, step=0.5),
        P("x_atr_len", "Chandelier ATR length", "int", 14, min=2, max=200),
        P("x_vol_target", "Volatility target % a year (0 = off)", "float", 0.0, min=0, max=500, step=5),
        P("x_vol_len", "Volatility lookback (candles)", "int", 30, min=5, max=1000),
    ]
    HELP = ["<b>Min gap</b> ignores crosses where the averages barely touch.",
            "<b>Trend filter</b> buys only above this long SMA (shorts: only below).",
            "<b>RSI filter</b> skips buys while RSI is above the limit (shorts: below 100 − limit).",
            "<b>Stop-loss</b> / <b>trailing stop</b>: % from the entry / best close since entry.",
            "<b>Trend exit</b>: sells on a close below the trend SMA (needs the trend filter) and buys back when a close is above it again while the fast average is still above the slow one.",
            "<b>Chandelier exit</b>: sells at the next open after a close below the best close since entry minus N × ATR.",
            "<b>Volatility target</b>: each entry buys min(1, target ÷ annualised volatility of the last N candles) of the cash; the rest stays in cash."]

    @staticmethod
    def lines(candles, p):
        closes = [c["c"] for c in candles]
        ma = ema if p["ma_type"] == "ema" else sma
        out = {"fast": ma(closes, p["fast"]), "slow": ma(closes, p["slow"]),
               "trend": sma(closes, p["trend_len"]) if p["trend_len"] else None,
               "rsi": rsi(closes, p["rsi_len"])}
        if p.get("x_atr_mult"):
            out["atr"] = atr(candles, p["x_atr_len"])
        if p.get("x_vol_target"):
            out["vol"] = realized_vol(candles, p["x_vol_len"])
        return out

    @staticmethod
    def mas(s, lines):
        t = s["ma_type"].upper()
        return [{"key": "fast", "label": f"Fast {t} ({s['fast']})", "data": lines["fast"]},
                {"key": "slow", "label": f"Slow {t} ({s['slow']})", "data": lines["slow"]}]

    @classmethod
    def warmup(cls, s):
        return max(s["slow"] * (3 if s["ma_type"] == "ema" else 1), s["trend_len"], s["rsi_len"] * 3, 60,
                   s.get("x_atr_len", 0) * 5 if s.get("x_atr_mult") else 0,
                   s.get("x_vol_len", 0) + 1 if s.get("x_vol_target") else 0) + 2

    @classmethod
    def title(cls, s):
        return f"{s['ma_type'].upper()} {s['fast']}/{s['slow']} crossover"

    @classmethod
    def validate(cls, s):
        if s.get("x_trend_exit") and not s["trend_len"]:
            raise ValueError("Trend exit needs the trend filter SMA (e.g. 200).")

    def __init__(self, p, state=None, shorts=None):
        super().__init__(p, state, shorts)
        self.zone, self.armed, self.entry, self.peak = None, False, None, None
        self.side, self.armed_dir = 1, 0
        if state:
            self.zone, self.armed = state.get("zone"), state.get("armed", False)
            self.entry, self.peak = state.get("entry"), state.get("peak")

    def state(self):
        return {"zone": self.zone, "armed": self.armed, "entry": self.entry, "peak": self.peak}

    def needs_prime(self):
        return self.zone is None

    def reset_signal(self):
        self.armed, self.armed_dir = False, 0

    def _zone_of(self, f, s):
        if f is None or s is None:
            return None
        rel = (f / s - 1) * 100
        if rel > self.p["gap"]:
            return "bull"
        if rel < -self.p["gap"]:
            return "bear"
        return None  # inside the gap band: keep the previous zone

    def blockers(self, v, close):
        out = []
        if self.p["trend_len"]:
            t = v.get("trend")
            if t is None:
                out.append(f"trend SMA({self.p['trend_len']}) not ready")
            elif close <= t:
                out.append(f"price below trend SMA({self.p['trend_len']})")
        if self.p["rsi_max"]:
            r = v.get("rsi")
            if r is None:
                out.append("RSI not ready")
            elif r >= self.p["rsi_max"]:
                out.append(f"RSI {r:.0f} >= {self.p['rsi_max']:g}")
        return out

    def blockers_dir(self, v, close, d):
        """Entry filters for direction d (shorts mirror the long filters)."""
        if d > 0:
            return self.blockers(v, close)
        out = []
        if self.p["trend_len"]:
            t = v.get("trend")
            if t is None:
                out.append(f"trend SMA({self.p['trend_len']}) not ready")
            elif close >= t:
                out.append(f"price above trend SMA({self.p['trend_len']})")
        if self.p["rsi_max"]:
            r, lim = v.get("rsi"), 100 - self.p["rsi_max"]
            if r is None:
                out.append("RSI not ready")
            elif r <= lim:
                out.append(f"RSI {r:.0f} <= {lim:g}")
        return out

    def _on_close_long_short(self, v, bar, side):
        """Futures mode: golden cross -> long, death cross -> short. A position
        against the new zone is closed on the cross and reversed right away when
        the entry filters allow it; otherwise the entry waits for the filters."""
        close = bar["c"]
        z = self._zone_of(v["fast"], v["slow"])
        event = None
        if z is not None:
            if self.zone is not None and z != self.zone:
                event = "up" if z == "bull" else "down"
            self.zone = z
        res = {"event": event, "action": None, "blocked": [], "setups": [],
               "reason": "cross" if event else "filters passed"}
        want = 1 if self.zone == "bull" else -1 if self.zone == "bear" else 0
        if event:
            self.armed_dir = want
        if side and event and side != want:
            b = self.blockers_dir(v, close, want)
            if b:
                res.update(action="EXIT", blocked=b)
            else:
                self.armed_dir = 0
                res["action"] = "BUY" if want > 0 else "SHORT"
            return res
        if side:
            self.peak = (max if side > 0 else min)(self.peak or close, close)
            return res
        if self.armed_dir and self.armed_dir == want:
            b = self.blockers_dir(v, close, want)
            if b:
                res["blocked"] = b
            else:
                self.armed_dir = 0
                res["action"] = "BUY" if want > 0 else "SHORT"
        return res

    def on_close(self, v, bar, side):
        if self.shorts:
            return self._on_close_long_short(v, bar, side)
        close, holding = bar["c"], side != 0
        z = self._zone_of(v["fast"], v["slow"])
        event = None
        if z is not None:
            if self.zone is not None and z != self.zone:
                event = "up" if z == "bull" else "down"
            self.zone = z
        res = {"event": event, "action": None, "blocked": [], "setups": [],
               "reason": "cross" if event else "filters passed"}
        if event == "up":
            self.armed = not holding
        elif event == "down":
            self.armed = False
            if holding:
                res["action"] = "SELL"
            return res
        if holding:
            self.peak = max(self.peak or close, close)
            p = self.p
            if p.get("x_trend_exit") and v.get("trend") is not None and close < v["trend"]:
                self.armed = True                       # re-buy once back above the trend SMA (while still bull)
                res.update(action="SELL", reason=f"close below SMA({p['trend_len']})")
            elif p.get("x_atr_mult") and v.get("atr") and close < self.peak - p["x_atr_mult"] * v["atr"]:
                res.update(action="SELL", reason=f"chandelier exit ({p['x_atr_mult']:g} x ATR)")
        elif self.armed and self.zone == "bull":
            b = self.blockers(v, close)
            if b:
                res["blocked"] = b
            else:
                self.armed = False
                res["action"] = "BUY"
                if self.p.get("x_vol_target"):
                    vol = v.get("vol")
                    res["size_frac"] = 1.0 if not vol else min(1.0, self.p["x_vol_target"] / 100 / vol)
        return res

    def plan(self, px, side, act):
        out = {"stop": px * (1 - side * self.p["stop"] / 100) if self.p["stop"] else None, "target": None}
        if act.get("size_frac") is not None:
            out["info"] = {"size_frac": act["size_frac"]}
        return out

    def opened(self, px, side=1):
        self.entry, self.peak, self.side = px, px, side

    def closed(self):
        self.entry, self.peak = None, None

    def stop_level(self):
        if self.entry is None:
            return None, None
        if self.side < 0:                       # short (futures): mirrored, peak = lowest close
            lvl, kind = None, None
            if self.p["stop"]:
                lvl, kind = self.entry * (1 + self.p["stop"] / 100), "stop-loss"
            if self.p["trail"] and self.peak:
                t = self.peak * (1 + self.p["trail"] / 100)
                if lvl is None or t < lvl:
                    lvl, kind = t, "trailing stop"
            return lvl, kind
        lvl, kind = None, None
        if self.p["stop"]:
            lvl, kind = self.entry * (1 - self.p["stop"] / 100), "stop-loss"
        if self.p["trail"] and self.peak:
            t = self.peak * (1 - self.p["trail"] / 100)
            if lvl is None or t > lvl:
                lvl, kind = t, "trailing stop"
        return lvl, kind

    def exit_levels(self, pos):
        lvl, kind = self.stop_level()
        return lvl, kind, None


@register
class FractalStrategy(BaseStrategy):
    """EMA ribbon + Williams fractal (long; shorts mirrored when enabled).

    At the close of bar i, a fractal whose pivot was bar i-n has just been
    confirmed. It is a setup when, at bar i's close, EMA1 > EMA2 > EMA3, and
    the pivot candle pulled back into the ribbon (its low reached EMA1; with
    pullback='close' its close did). Stop = EMA2 at bar i's close, or EMA3 if
    the pivot low went below EMA2, minus stop_buf %. Entry at bar i+1's open;
    target = entry + rr x (entry - stop). Signals while in a trade are ignored."""
    kind = "fractal"
    label = "EMA ribbon + fractal"
    title_text = "EMA ribbon + Williams fractal"
    subtitle = "signal on the confirming candle's close, entry at the next open"
    short_rules = True
    spot_backtest_shorts = True
    default_sizing = "risk"
    PARAMS = [
        P("ema1", "Fast EMA", "int", 20, min=1, max=998),
        P("ema2", "Middle EMA", "int", 50, min=2, max=999),
        P("ema3", "Slow EMA", "int", 100, min=3, max=1000),
        P("frac_n", "Fractal: candles each side", "int", 2, min=1, max=10),
        P("rr", "Target (× risk)", "float", 1.5, min=0.1, max=20, step=0.1),
        P("stop_buf", "Stop buffer %", "float", 0.0, min=0, max=49.99, step=0.05),
        P("pullback", "Pullback means", "choice", "wick", options=[("wick", "Wick reaches fast EMA"), ("close", "Close reaches fast EMA")]),
        P("skip_deep", "Pivot through slow EMA", "bool", True, options=[(True, "Skip the setup"), (False, "Allow (stop at slow EMA)")]),
        P("trend_exit", "EMA order breaks in a trade", "bool", False, options=[(False, "Keep stop / target"), (True, "Exit at next open")]),
    ]
    HELP = ["<b>Trend</b>: long only while EMA fast &gt; middle &gt; slow at the confirming candle's close (short: reversed).",
            "<b>Fractal</b>: the pivot's low is lower than N candles on each side. It is only known N candles later; the entry waits for that.",
            "<b>Pullback</b>: the pivot candle's wick (or close) reached the fast EMA.",
            "<b>Stop</b>: middle EMA, or slow EMA if the pullback went below the middle one, at the confirming candle, plus the buffer. <b>Target</b> = entry + R × risk.",
            "If a candle touches both the stop and the target, the stop counts. Signals during an open trade are ignored."]

    @staticmethod
    def lines(candles, p):
        closes = [c["c"] for c in candles]
        e1, e2, e3 = ema(closes, p["ema1"]), ema(closes, p["ema2"]), ema(closes, p["ema3"])
        bull_i, bear_i = fractals(candles, p["frac_n"])

        def piv(j, key):
            if j is None:
                return None
            c = candles[j]
            return {"t": c["t"], "x": c[key], "c": c["c"], "e1": e1[j], "e2": e2[j], "e3": e3[j]}
        return {"e1": e1, "e2": e2, "e3": e3, "trend": None, "rsi": rsi(closes, p["rsi_len"]),
                "bull": [piv(j, "l") for j in bull_i], "bear": [piv(j, "h") for j in bear_i]}

    @staticmethod
    def mas(s, lines):
        return [{"key": "fast", "label": f"EMA ({s['ema1']})", "data": lines["e1"]},
                {"key": "slow", "label": f"EMA ({s['ema2']})", "data": lines["e2"]},
                {"key": "ma3", "label": f"EMA ({s['ema3']})", "data": lines["e3"]}]

    @classmethod
    def warmup(cls, s):
        return max(s["ema3"] * 5, s["rsi_len"] * 3, 60) + 2 * s["frac_n"] + 2   # 5x: SMA seed has faded out

    @classmethod
    def title(cls, s):
        return f"EMA {s['ema1']}/{s['ema2']}/{s['ema3']} + fractal"

    def __init__(self, p, state=None, shorts=None):
        super().__init__(p, state, shorts)
        self.shorts = p["shorts"] if shorts is None else bool(shorts)   # spot default: the 'shorts' option

    def trend(self, v):
        e1, e2, e3 = v.get("e1"), v.get("e2"), v.get("e3")
        if None in (e1, e2, e3):
            return 0
        return 1 if e1 > e2 > e3 else -1 if e1 < e2 < e3 else 0

    def setup(self, d, v, close):
        """(setup, None) if the fractal confirmed on this bar is a valid entry in
        direction d, (None, reason) if one was confirmed but does not qualify,
        (None, None) if no fractal was confirmed on this bar."""
        p, f = self.p, v.get("bull" if d > 0 else "bear")
        if not f:
            return None, None
        if None in (f["e1"], f["e2"], f["e3"], v["e1"], v["e2"], v["e3"]):
            return None, "EMAs not ready"
        if self.trend(v) != d:
            return None, f"EMAs not stacked {'up' if d > 0 else 'down'}"
        ref = f["x"] if p["pullback"] == "wick" else f["c"]
        if d * (ref - f["e1"]) > 0:
            return None, f"no pullback to EMA {p['ema1']}"
        if p["skip_deep"] and d * (f["x"] - f["e3"]) < 0:
            return None, f"pullback went through EMA {p['ema3']}"
        deep = d * (f["x"] - f["e2"]) < 0
        stop = (v["e3"] if deep else v["e2"]) * (1 - d * p["stop_buf"] / 100)
        if d * (close - stop) <= 0:
            return None, "close already beyond the stop"
        return {"side": d, "stop": stop, "deep": deep, "pivot_t": f["t"], "x": f["x"]}, None

    def on_close(self, v, bar, side):
        p = self.p
        res = {"event": None, "action": None, "blocked": [], "setups": [], "reason": None}
        for d in ((1, -1) if self.shorts else (1,)):
            s, why = self.setup(d, v, bar["c"])
            if s:
                res["setups"].append(s)
            elif why:
                res["blocked"].append(f"{'bullish' if d > 0 else 'bearish'} fractal skipped: {why}")
        if side != 0:          # one position at a time: new signals are ignored
            if p["trend_exit"] and self.trend(v) != side:
                res.update(action="EXIT", reason="EMA order broke")
            return res
        if res["setups"]:
            s = res["setups"][0]          # long and short can't both qualify: the EMA order is exclusive
            ema_hit = p["ema2"] if s["deep"] else p["ema1"]
            res.update(event="fractal", action="BUY" if s["side"] > 0 else "SHORT", stop=s["stop"], setup=s,
                       reason=f"fractal, pullback to EMA {ema_hit}")
        return res

    def plan(self, px, side, act):
        stop = act["stop"]
        if side * (px - stop) <= 0:
            return None                   # opened beyond the stop: no valid risk, skip
        return {"stop": stop, "target": px + side * self.p["rr"] * abs(px - stop)}

    def exit_levels(self, pos):
        if not pos:
            return None, None, None
        return pos["stop"], "stop-loss", pos["target"]


K_EPS = 1e-9      # K differences below this are float noise (K flat at 0 / 100) and count as equal


class StopTargetBE(BaseStrategy):
    """Shared by the SFP strategies: fixed stop, fixed target, optional break-even move.
    plan() of a subclass puts into info: be (trigger), be_stop, be_t, entry_px, risk_px, mfe_r.
    Same candle, worst case: stop first; the break-even trigger, and if the same candle also
    reaches the break-even stop, exit there; the target last."""

    def _skip(self, why):
        self.last_skip = why
        self.skips[why] = self.skips.get(why, 0) + 1
        return None

    def _stop_too_tight(self, px, risk, pct, mult):
        """Minimum stop distance: pct % of price and mult x round-trip costs (0 = off)."""
        if pct > 0 and risk / px * 100 < pct:
            return f"stop closer than {pct}%"
        fc = self.fill_costs or {"taker": DEFAULT_COSTS["fee"] / 100, "slip": DEFAULT_COSTS["slippage"] / 100}
        if mult > 0 and risk / px < mult * 2 * (fc["taker"] + fc["slip"]):
            return f"stop smaller than {mult:g}x round-trip costs"
        return None

    def _be_stop(self, px, side, mode):
        """Break-even stop: the entry fill, or ('costs') the price where a market exit nets ~0."""
        if mode != "costs":
            return px
        fc = self.fill_costs or {"taker": DEFAULT_COSTS["fee"] / 100, "slip": DEFAULT_COSTS["slippage"] / 100}
        f, sl = fc["taker"], fc["slip"]
        return px * (1 + f) / ((1 - sl) * (1 - f)) if side > 0 else px * (1 - f) / ((1 + sl) * (1 + f))

    @staticmethod
    def _levels(pos):
        info = pos.get("info") or {}
        on = info.get("be_t") is not None
        return info, on, (info["be_stop"] if on else pos["stop"]), ("break-even" if on else "stop-loss")

    def exit_levels(self, pos):
        if not pos:
            return None, None, None
        _, _, stop, kind = self._levels(pos)
        return stop, kind, pos["target"]

    def exit_bar(self, pos, c):
        """Stop first; then the break-even trigger (worst case: price reached it and came
        back to the break-even stop in the same candle); then the target."""
        d = pos["side"]
        info, on, stop, kind = self._levels(pos)
        adverse, favour = (c["l"], c["h"]) if d > 0 else (c["h"], c["l"])
        if d * (adverse - stop) <= 0:                 # worst case: the stop came first, the candle's extreme is not counted
            return (min(c["o"], stop) if d > 0 else max(c["o"], stop)), kind, False
        if info.get("risk_px"):
            reach = min(favour, pos["target"]) if d > 0 else max(favour, pos["target"])    # nothing beyond the target counts
            info["mfe_r"] = max(info["mfe_r"], d * (reach - info["entry_px"]) / info["risk_px"])
        if not on and info.get("be") is not None and d * (favour - info["be"]) >= 0:
            info["be_t"] = c["t"]
            if d * (adverse - info["be_stop"]) <= 0:
                return info["be_stop"], "break-even", False
        if d * (favour - pos["target"]) >= 0:
            return pos["target"], "target", True
        return None

    def exit_tick(self, pos, price, t):
        d = pos["side"]
        info, on, stop, kind = self._levels(pos)
        if d * (price - stop) <= 0:
            return price, kind, False
        if info.get("risk_px"):
            info["mfe_r"] = max(info["mfe_r"], d * (price - info["entry_px"]) / info["risk_px"])
        if not on and info.get("be") is not None and d * (price - info["be"]) >= 0:
            info["be_t"] = t
        if d * (price - pos["target"]) >= 0:
            return pos["target"], "target", True
        return None


@register
class SfpDivergenceStrategy(StopTargetBE):
    """SFP + Stochastic RSI divergence + EMA 200 (long; mirrored shorts in futures only).

    At the close of bar t a K pivot is confirmed (trough at t-1: K[t-2] > K[t-1] < K[t]).
    It is compared with the previous K trough a. Long setup when: K[t-1] > K[a] (higher low
    on K), the lowest close (or low) in a+1..t is below the lowest one in a-2..a+2 (lower low
    on price), a bullish SFP happened in a..t, and close[t] > EMA. Entry at t+1's open.
    Stop = low of the SFP candle (lowest of them, or the latest). Target = highest high since
    the last close above the EMA (or of the last N candles); below min_rr x risk it becomes
    entry + min_rr x risk and the break-even move is off. Otherwise the stop moves to the
    entry once a high reaches entry + be_r x risk. One position at a time."""
    kind = "sfp"
    label = "SFP + Stoch RSI divergence"
    title_text = "SFP + Stoch RSI divergence + EMA 200"
    subtitle = "signal on the candle that confirms the K pivot, entry at the next open"
    short_rules = True
    spot_backtest_shorts = False          # shorts only in the futures backtest
    default_sizing = "risk"
    PARAMS = [
        P("sfp_ema", "Trend EMA", "int", 200, min=2, max=1000),
        P("sfp_rsi", "Stoch RSI: RSI length", "int", 14, min=2, max=200),
        P("sfp_stoch", "Stoch RSI: stoch length", "int", 14, min=2, max=200),
        P("sfp_smooth", "Stoch RSI: K smoothing", "int", 3, min=1, max=50),
        P("sfp_len1", "SFP swing length A (0 = off)", "int", 5, min=0, max=100),
        P("sfp_len2", "SFP swing length B (0 = off)", "int", 21, min=0, max=100),
        P("sfp_price", "Price lower low measured on", "choice", "close", options=[("close", "Closes"), ("wick", "Lows / highs (wicks)")]),
        P("sfp_stop_pick", "Several SFPs: stop at", "choice", "extreme", options=[("extreme", "The lowest low (highest high)"), ("latest", "The latest SFP")]),
        P("sfp_target", "Target", "choice", "ema_cross", options=[("ema_cross", "Extreme since the last EMA cross"), ("lookback", "Extreme of the last N candles")]),
        P("sfp_lookback", "Target lookback N", "int", 100, min=2, max=5000),
        P("sfp_min_rr", "Minimum target (× risk)", "float", 2.0, min=0.1, max=20, step=0.1),
        P("sfp_be_r", "Break-even after (× risk, 0 = off)", "float", 2.0, min=0, max=20, step=0.1),
        P("sfp_be_mode", "Break-even stop at", "choice", "entry", options=[("entry", "Entry price"), ("costs", "Entry + round-trip costs")]),
        # interpretation variants (diagnostics vs. the TradePro video; defaults = the original reading)
        P("sfp_pair", "Divergence: compare K pivot with", "choice", "prev", options=[("prev", "The previous K pivot"), ("recent", "Any K pivot within N candles (newest that qualifies)")]),
        P("sfp_pair_bars", "Divergence lookback N", "int", 60, min=3, max=1000),
        P("sfp_window", "SFP must be in", "choice", "pivots", options=[("pivots", "Previous K pivot … signal"), ("pad", "Previous K pivot − 2 … signal"), ("bars", "Last N candles before the signal")]),
        P("sfp_window_bars", "SFP window N", "int", 60, min=1, max=1000),
        P("sfp_swings", "SFP: swings tracked", "choice", "latest", options=[("latest", "Latest swing only"), ("all", "All unbroken swings")]),
        P("sfp_detector", "SFP detector", "choice", "fractal", options=[("fractal", "Own (pivot N each side)"), ("lux", "LuxAlgo port (SFP candle)"), ("lux_conf", "LuxAlgo port, only once confirmed")]),
        P("sfp_min_stop_pct", "Minimum stop distance % (0 = off)", "float", 0.15, min=0, max=20, step=0.01),
        P("sfp_min_stop_cost", "Minimum stop × round-trip costs (0 = off)", "float", 3.0, min=0, max=100, step=0.5),
    ]
    HELP = ["<b>Divergence</b>: when Stoch RSI K turns up (K[t-2] &gt; K[t-1] &lt; K[t], confirmed at t's close), the K low is compared with the previous K low: K higher, price lower (lowest close between them below the lowest close ±2 candles around the previous low).",
            "<b>SFP</b>: a candle wicks below the latest confirmed swing low (swing length A or B) and closes back above it. At least one in the stretch from the previous K low to the signal candle.",
            "<b>Trend</b>: close above the EMA on the signal candle. Entry at the next open; stop at the SFP candle's low.",
            "<b>Target</b>: the highest high since price last closed above the EMA (or of the last N candles). Below the minimum R it is set to entry + minimum R, with no break-even. Otherwise the stop moves to break-even once price reaches entry + the break-even R.",
            "If one candle touches the stop and the target / break-even trigger, the worse outcome counts. Shorts are mirrored and run only in the futures backtest."]

    @staticmethod
    def lines(candles, p):
        n = len(candles)
        C, H, L = [c["c"] for c in candles], [c["h"] for c in candles], [c["l"] for c in candles]
        e = ema(C, p["sfp_ema"])
        r, k = stoch_rsi_k(C, p["sfp_rsi"], p["sfp_stoch"], p["sfp_smooth"])
        ev = {1: set(), -1: set()}                            # SFP events: (bar where it is known, SFP candle)
        for ln in {p["sfp_len1"], p["sfp_len2"]} - {0}:
            if p["sfp_detector"] == "fractal":
                b, s_ = sfp(candles, ln, p["sfp_swings"])
                ev[1] |= {(i, i) for i in range(n) if b[i]}
                ev[-1] |= {(i, i) for i in range(n) if s_[i]}
            else:
                b, s_ = sfp_lux(candles, ln, confirm=p["sfp_detector"] == "lux_conf")
                ev[1] |= set(b)
                ev[-1] |= set(s_)
        ev = {d: sorted(ev[d]) for d in ev}
        ev_known = {d: [x[0] for x in ev[d]] for d in ev}
        sb, ss = [None] * n, [None] * n                       # per bar: SFP candles that became known on it
        for d, arr in ((1, sb), (-1, ss)):
            for kb, j in ev[d]:
                arr[kb] = (arr[kb] or []) + [j]
        # highest high since the last close-cross above the EMA, lowest low since the last cross below
        reg_hi, reg_lo, hi, lo = [None] * n, [None] * n, None, None
        for i in range(n):
            if e[i] is None:
                continue
            first = i == 0 or e[i - 1] is None
            up = not first and C[i] > e[i] and C[i - 1] <= e[i - 1]
            dn = not first and C[i] < e[i] and C[i - 1] >= e[i - 1]
            hi = H[i] if first or up else max(hi, H[i])
            lo = L[i] if first or dn else min(lo, L[i])
            reg_hi[i], reg_lo[i] = hi, lo
        pc_lo = L if p["sfp_price"] == "wick" else C
        pc_hi = H if p["sfp_price"] == "wick" else C
        long, short, kpiv = [None] * n, [None] * n, [0] * n
        hist = {1: [], -1: []}                                # earlier K pivot bars per side

        def setup(d, a, b, t):
            """Divergence between K pivots a (previous) and b = t-1, judged at t's close."""
            if d * (k[b] - k[a]) <= K_EPS:
                return None                                   # K made no higher low / lower high
            src = pc_lo if d > 0 else pc_hi
            ext = min if d > 0 else max
            if d * (ext(src[a + 1:t + 1]) - ext(src[max(0, a - 2):a + 3])) >= 0:
                return None                                   # price made no lower low / higher high
            rec = {"a": a, "b": b, "ok": False, "why": None}
            lo = {"pivots": a, "pad": max(0, a - 2), "bars": max(0, t - p["sfp_window_bars"] + 1)}[p["sfp_window"]]
            kn, evd = ev_known[d], ev[d]                     # SFP candle in [lo, t], already known at t
            sf = sorted({j for _, j in evd[bisect.bisect_left(kn, lo):bisect.bisect_right(kn, t)] if j >= lo})
            if not sf:
                rec["why"] = f"no {'bullish' if d > 0 else 'bearish'} SFP in the window"
            elif e[t] is None:
                rec["why"] = "EMA not ready"
            elif d * (C[t] - e[t]) <= 0:
                rec["why"] = f"close {'below' if d > 0 else 'above'} EMA {p['sfp_ema']}"
            else:
                X = L if d > 0 else H
                j = sf[-1] if p["sfp_stop_pick"] == "latest" else (min if d > 0 else max)(sf, key=lambda i: X[i])
                if p["sfp_target"] == "lookback":
                    w = (H if d > 0 else L)[max(0, t - p["sfp_lookback"] + 1):t + 1]
                    tgt = max(w) if d > 0 else min(w)
                else:
                    tgt = reg_hi[t] if d > 0 else reg_lo[t]
                rec.update(ok=True, stop=X[j], sfp_t=candles[j]["t"], target=tgt)
            return rec

        for t in range(2, n):
            k0, k1, k2 = k[t - 2], k[t - 1], k[t]
            if k0 is None or k1 is None or k2 is None:
                continue
            for d in (1, -1):
                if d * (k0 - k1) > K_EPS and d * (k2 - k1) > K_EPS:   # d=1: K trough at t-1, d=-1: K peak
                    kpiv[t] = d
                    if p["sfp_pair"] == "prev":
                        cands = hist[d][-1:]
                    else:                                     # newest earlier pivot that gives a full setup
                        cands = [a for a in reversed(hist[d]) if t - a <= p["sfp_pair_bars"]]
                    best = None
                    for a in cands:
                        rec = setup(d, a, t - 1, t)
                        if rec and rec["ok"]:
                            best = rec
                            break
                        best = best or rec
                    (long if d > 0 else short)[t] = best
                    hist[d].append(t - 1)
                    if len(hist[d]) > 200:
                        del hist[d][:100]
        return {"ema": e, "k": k, "rsi": r, "trend": None, "sfp_bull": sb, "sfp_bear": ss,
                "kpiv": kpiv, "long": long, "short": short}

    @staticmethod
    def mas(s, lines):
        return [{"key": "slow", "label": f"EMA ({s['sfp_ema']})", "data": lines["ema"]}]

    @classmethod
    def warmup(cls, s):
        osc = (s["sfp_rsi"] + s["sfp_stoch"] + s["sfp_smooth"]) * 5
        return max(s["sfp_ema"] * 5, osc, s["sfp_lookback"], 2 * max(s["sfp_len1"], s["sfp_len2"]) + 2, 60,
                   s["sfp_pair_bars"], s["sfp_window_bars"]) + 10

    @classmethod
    def title(cls, s):
        lens = "/".join(str(x) for x in (s["sfp_len1"], s["sfp_len2"]) if x)
        return f"SFP {lens} + Stoch RSI div + EMA {s['sfp_ema']}"

    @classmethod
    def validate(cls, s):
        if not s["sfp_len1"] and not s["sfp_len2"]:
            raise ValueError("SFP: at least one swing length must be above 0.")

    def __init__(self, p, state=None, shorts=None):
        super().__init__(p, state, shorts)          # spot: long only; futures passes shorts

    def on_close(self, v, bar, side):
        res = {"event": None, "action": None, "blocked": [], "setups": [], "reason": None}
        for d in ((1, -1) if self.shorts else (1,)):
            x = v["long" if d > 0 else "short"]
            if not x:
                continue
            if x["ok"]:
                res["setups"].append({"side": d, "pivot_t": bar["t"], "label": "DIV", "stop": x["stop"],
                                      "target": x["target"], "sfp_t": x["sfp_t"]})
            else:
                res["blocked"].append(f"{'bullish' if d > 0 else 'bearish'} divergence skipped: {x['why']}")
        if side != 0 or not res["setups"]:            # one position at a time
            return res
        s = res["setups"][0]                          # long needs close > EMA, short close < EMA: never both
        res.update(event="divergence", action="BUY" if s["side"] > 0 else "SHORT", stop=s["stop"],
                   target=s["target"], setup=s,
                   reason=f"{'bullish' if s['side'] > 0 else 'bearish'} Stoch RSI divergence + SFP")
        return res

    def plan(self, px, side, act):
        p, stop = self.p, act["stop"]
        if side * (px - stop) <= 0:
            return self._skip("opens beyond the stop")    # opens beyond the SFP extreme: no valid risk
        risk = abs(px - stop)
        tight = self._stop_too_tight(px, risk, p["sfp_min_stop_pct"], p["sfp_min_stop_cost"])
        if tight:
            return self._skip(tight)
        floor = px + side * p["sfp_min_rr"] * risk
        tgt, info = act["target"], {"tgt_ref": act["target"], "tgt_min": False, "be": None, "be_stop": None, "be_t": None,
                                    "entry_px": px, "risk_px": risk, "mfe_r": 0.0}
        if tgt is None or side * (tgt - floor) < 0:
            tgt, info["tgt_min"] = floor, True        # minimum target, and no break-even move
        elif p["sfp_be_r"] > 0 and side * (tgt - (px + side * p["sfp_be_r"] * risk)) > 0:
            info["be"] = px + side * p["sfp_be_r"] * risk
            info["be_stop"] = self._be_stop(px, side, p["sfp_be_mode"])    # "costs": a market exit there nets ~0
        return {"stop": stop, "target": tgt, "info": info}

    @classmethod
    def chart(cls, s, lines, candles, start):
        dirs = (1, -1) if s.get("shorts") else (1,)
        T, k = [c["t"] for c in candles], lines["k"]
        piv, divs, sfps = [], [], []
        for t in range(max(start, 2), len(candles)):
            d = lines["kpiv"][t]
            if d in dirs and t - 1 >= start:
                piv.append({"t": T[t - 1], "side": d})
            for d in dirs:
                x = (lines["long"] if d > 0 else lines["short"])[t]
                if x and x["a"] >= start:
                    divs.append({"t1": T[x["a"]], "v1": round(k[x["a"]], 2), "t2": T[x["b"]], "v2": round(k[x["b"]], 2),
                                 "side": d, "ok": x["ok"], "why": x["why"]})
            for j in lines["sfp_bull"][t] or []:              # marked on the SFP candle itself
                if j >= start:
                    sfps.append({"t": T[j], "side": 1})
            for j in (lines["sfp_bear"][t] or []) if -1 in dirs else []:
                if j >= start:
                    sfps.append({"t": T[j], "side": -1})
        return {"osc": {"label": f"Stoch RSI K ({s['sfp_rsi']}, {s['sfp_stoch']}, {s['sfp_smooth']})",
                        "data": [None if x is None else round(x, 2) for x in k[start:]], "levels": [80, 20]},
                "osc_pivots": piv, "osc_lines": divs, "price_marks": sfps, "price_mark_text": "SFP"}


@register
class StochResetSfpStrategy(StopTargetBE):
    """EMA 50 trend + Stoch RSI reset + SFP (TradePro #3). Described for shorts; longs mirrored.

    Correction start L: K was <= lo, then reaches >= hi at bar r (the "reset"); L = lowest
    low from the last K <= lo bar to r (option: of the N candles before r). Known at r.
    Short setup on an SFP candle s >= r: s sweeps an untapped 3-candle swing high (high
    above, close below; any wick above uses a swing up, a close above kills it), high[s]
    is the highest high since L, close[L] < EMA, and at most one close above the EMA from
    L to the entry candle (two = the correction is burned until the next L; the entry
    candle itself must close below). Red s: entry candle = s; green s: entry candle = s+1
    if it is red and makes no higher high, else the setup is void. Entry at the next open.
    Stop = high[s] (+ buffer). Target = low[L], or entry - 2R if that is closer; the stop
    moves to break-even when price reaches the closer of the two."""
    kind = "sreset"
    label = "EMA trend + Stoch RSI reset + SFP"
    title_text = "EMA 50 trend + Stoch RSI reset + SFP"
    subtitle = "entry at the open after the confirming candle"
    short_rules = True
    spot_backtest_shorts = False
    default_sizing = "risk"
    PARAMS = [
        P("sr_ema", "Trend EMA", "int", 50, min=2, max=1000),
        P("sr_rsi", "Stoch RSI: RSI length", "int", 14, min=2, max=200),
        P("sr_stoch", "Stoch RSI: stoch length", "int", 14, min=2, max=200),
        P("sr_smooth", "Stoch RSI: K smoothing", "int", 3, min=1, max=50),
        P("sr_hi", "K upper level", "float", 80, min=50, max=100, step=1),
        P("sr_lo", "K lower level", "float", 20, min=0, max=50, step=1),
        P("sr_L", "Correction start (L)", "choice", "kzone", options=[("kzone", "Extreme since K was last in the opposite zone"), ("lookback", "Extreme of the N candles before the reset")]),
        P("sr_L_bars", "L lookback N", "int", 50, min=2, max=1000),
        P("sr_swing", "Swing: candles each side", "int", 1, min=1, max=20),
        P("sr_stop_buf", "Stop buffer %", "float", 0.0, min=0, max=10, step=0.01),
        P("sr_min_rr", "Minimum target (× risk)", "float", 2.0, min=0.1, max=20, step=0.1),
        P("sr_be", "Break-even", "bool", True, options=[(True, "At the closer of L / minimum R"), (False, "Off")]),
        P("sr_be_mode", "Break-even stop at", "choice", "entry", options=[("entry", "Entry price"), ("costs", "Entry + round-trip costs")]),
        P("sr_min_stop_pct", "Minimum stop distance % (0 = off)", "float", 0.15, min=0, max=20, step=0.01),
        P("sr_min_stop_cost", "Minimum stop × round-trip costs (0 = off)", "float", 3.0, min=0, max=100, step=0.5),
    ]
    HELP = ["<b>Reset</b>: Stoch RSI K drops to the lower level, then reaches the upper one (short; long mirrored). <b>L</b> = the lowest low in between (or of the last N candles) = start of the correction.",
            "<b>Trend</b>: close below the EMA on L. At most one close above the EMA from L to the entry candle; a second one burns the correction until the next L.",
            "<b>SFP</b>: a candle wicks above an untapped 3-candle swing high and closes back below; its high must be the highest since L. Red: enter after it. Green: the next candle must be red with no higher high, else void.",
            "<b>Stop</b> at the SFP high. <b>Target</b> at L's low, at least the minimum R; the stop moves to break-even at the closer of the two. Shorts run only in the futures backtest."]

    @staticmethod
    def lines(candles, p):
        n = len(candles)
        O, H, L, C = ([c[x] for c in candles] for x in "ohlc")
        e = ema(C, p["sr_ema"])
        r, k = stoch_rsi_k(C, p["sr_rsi"], p["sr_stoch"], p["sr_smooth"])
        bull, bear, bsrc, ssrc = sfp(candles, p["sr_swing"], "all", tap_kills=True, src=True)
        hi, lo, N = p["sr_hi"], p["sr_lo"], p["sr_L_bars"]
        out = {1: [None] * n, -1: [None] * n}
        rej = {1: [None] * n, -1: [None] * n}
        newL = {1: [None] * n, -1: [None] * n}       # bar where an L becomes known -> L's bar
        for d in (1, -1):
            # d = trade direction. Short (d=-1): correction up, K <= lo then >= hi, L = lowest low.
            start_zone = (lambda v: v >= hi) if d > 0 else (lambda v: v <= lo)
            reset_zone = (lambda v: v <= lo) if d > 0 else (lambda v: v >= hi)
            SE = H if d > 0 else L                   # L's price: target side
            CE = L if d > 0 else H                   # correction extreme: SFP / stop side
            sf, src = (bull, bsrc) if d > 0 else (bear, ssrc)
            z, last_r, corr, pend = None, -1, None, None
            o, rj = out[d], rej[d]

            def wrong(j):                            # close on the wrong side of the EMA (short: above)
                return e[j] is not None and d * (C[j] - e[j]) < 0

            def good_colour(j):                      # short: red, long: green
                return d * (C[j] - O[j]) > 0

            def confirm(t, s_):
                if corr["wrong"] >= 2 or wrong(t):
                    rj[t] = (rj[t] or []) + ["one-close rule"]
                else:
                    o[t] = {"ok": True, "s": s_, "L": corr["L"], "stop": CE[s_], "target": SE[corr["L"]],
                            "sfp_t": candles[s_]["t"], "L_t": candles[corr["L"]]["t"], "swept": src[s_]}

            for i in range(n):
                if k[i] is None or e[i] is None:
                    continue
                if start_zone(k[i]):
                    z = i
                if corr is not None and wrong(i):
                    corr["wrong"] += 1
                if pend is not None:                 # the candle after a wrong-coloured SFP
                    s_, pend = pend, None
                    no_new = (L[i] >= L[s_]) if d > 0 else (H[i] <= H[s_])
                    if good_colour(i) and no_new:
                        confirm(i, s_)
                    else:
                        rj[i] = (rj[i] or []) + ["colour rule"]
                if reset_zone(k[i]) and z is not None and z > last_r:
                    rng = range(z, i + 1) if p["sr_L"] == "kzone" else range(max(0, i - N), i)
                    Lb = (max if d > 0 else min)(rng, key=lambda j: SE[j])
                    last_r = i
                    seg = CE[Lb:i]
                    corr = {"L": Lb, "trend": e[Lb] is not None and d * (C[Lb] - e[Lb]) > 0,
                            "wrong": sum(1 for j in range(Lb, i + 1) if wrong(j)),
                            "ext": (min(seg) if d > 0 else max(seg)) if seg else None}
                    newL[d][i] = Lb
                if corr is not None and sf[i]:
                    ext = corr["ext"]
                    if ext is None or d * (CE[i] - ext) < 0:     # new extreme of the correction
                        if not corr["trend"]:
                            rj[i] = (rj[i] or []) + ["trend at L"]
                        elif corr["wrong"] >= 2:
                            rj[i] = (rj[i] or []) + ["one-close rule"]
                        elif good_colour(i):
                            confirm(i, i)
                        else:
                            pend = i
                if corr is not None:
                    corr["ext"] = CE[i] if corr["ext"] is None else (min if d > 0 else max)(corr["ext"], CE[i])
        return {"ema": e, "k": k, "rsi": r, "trend": None, "long": out[1], "short": out[-1],
                "rej_long": rej[1], "rej_short": rej[-1], "newL_long": newL[1], "newL_short": newL[-1],
                "sfp_bull": bull, "sfp_bear": bear}

    @staticmethod
    def mas(s, lines):
        return [{"key": "slow", "label": f"EMA ({s['sr_ema']})", "data": lines["ema"]}]

    @classmethod
    def warmup(cls, s):
        return max(s["sr_ema"] * 5, (s["sr_rsi"] + s["sr_stoch"] + s["sr_smooth"]) * 5, 60) + s["sr_L_bars"] + 10

    @classmethod
    def title(cls, s):
        return f"EMA {s['sr_ema']} + Stoch RSI reset {s['sr_lo']:g}/{s['sr_hi']:g} + SFP"

    @classmethod
    def validate(cls, s):
        if not s["sr_lo"] < s["sr_hi"]:
            raise ValueError("Stoch RSI reset: the lower level must be below the upper level.")

    def reset_signal(self):
        self.skips = {}                              # the priming bar's rejections are not counted

    def on_close(self, v, bar, side):
        res = {"event": None, "action": None, "blocked": [], "setups": [], "reason": None}
        for d in ((1, -1) if self.shorts else (1,)):
            name = "long" if d > 0 else "short"
            for why in v["rej_" + name] or []:
                res["blocked"].append(f"{name} SFP rejected: {why}")
                if side == 0:
                    self._skip("rejected: " + why)
            x = v[name]
            if x and x["ok"]:
                res["setups"].append({"side": d, "pivot_t": x["sfp_t"], "label": "SFP", "stop": x["stop"],
                                      "target": x["target"], "L_t": x["L_t"]})
        if side != 0 or not res["setups"]:
            return res
        s_ = res["setups"][0]
        res.update(event="sfp", action="BUY" if s_["side"] > 0 else "SHORT", stop=s_["stop"], target=s_["target"],
                   setup=s_, reason=f"{'bullish' if s_['side'] > 0 else 'bearish'} SFP after a Stoch RSI reset")
        return res

    def plan(self, px, side, act):
        p = self.p
        stop = act["stop"] * (1 - side * p["sr_stop_buf"] / 100)
        if side * (px - stop) <= 0:
            return self._skip("opens beyond the stop")
        risk = abs(px - stop)
        tight = self._stop_too_tight(px, risk, p["sr_min_stop_pct"], p["sr_min_stop_cost"])
        if tight:
            return self._skip(tight)
        two, tl = px + side * p["sr_min_rr"] * risk, act["target"]
        info = {"tgt_ref": tl, "tgt_min": False, "be": None, "be_stop": None, "be_t": None,
                "entry_px": px, "risk_px": risk, "mfe_r": 0.0}
        if side * (tl - px) <= 0:                    # L is not on the profit side: minimum target, no break-even
            tgt, be, info["tgt_min"] = two, None, True
        elif side * (tl - two) >= 0:                 # L beyond the minimum: target L, break-even at the minimum
            tgt, be = tl, two
        else:                                        # L closer: target = minimum R, break-even at L
            tgt, be, info["tgt_min"] = two, tl, True
        if be is not None and p["sr_be"] and side * (tgt - be) > 0:
            info["be"], info["be_stop"] = be, self._be_stop(px, side, p["sr_be_mode"])
        return {"stop": stop, "target": tgt, "info": info}

    @classmethod
    def chart(cls, s, lines, candles, start):
        dirs = (1, -1) if s.get("shorts") else (1,)
        T = [c["t"] for c in candles]
        marks = []
        for t in range(start, len(candles)):
            for d in dirs:
                nm = "long" if d > 0 else "short"
                if (lines["sfp_bull"] if d > 0 else lines["sfp_bear"])[t]:
                    marks.append({"t": T[t], "side": d, "kind": "sfp"})
                Lb = lines["newL_" + nm][t]
                if Lb is not None and Lb >= start:
                    marks.append({"t": T[Lb], "side": -d, "kind": "L", "text": "L"})
                x = lines[nm][t]
                if x:
                    for b in x["swept"] or []:
                        if b >= start:
                            marks.append({"t": T[b], "side": -d, "kind": "swing"})
        return {"osc": {"label": f"Stoch RSI K ({s['sr_rsi']}, {s['sr_stoch']}, {s['sr_smooth']})",
                        "data": [None if x is None else round(x, 2) for x in lines["k"][start:]],
                        "levels": [s["sr_hi"], s["sr_lo"]]},
                "osc_pivots": [], "osc_lines": [], "price_marks": marks}


@register
class HoffmanIrbStrategy(StopTargetBE):
    """Rob Hoffman Inventory Retracement Bar (TradePro #14). Long; shorts mirrored (futures only).

    At bar t's close: t is a bullish IRB (open and close both <= high - z x range, i.e. an
    upper wick of at least z of the candle), EMA(20) > EMA(20) of the higher timeframe (only
    closed higher-timeframe candles), and the EMA slope (EMA[t] - EMA[t-5]) / (5 x ATR14[t])
    >= the threshold. Then a buy stop waits at high[t] + 1 tick from bar t+1; stop loss =
    low[t] - 1 tick; target = fill + rr x risk; no break-even. The order is cancelled when a
    candle trades below low[t] before the trigger, when a new valid IRB replaces it, after N
    candles, or when the trend conditions fail at a close. Fill at max(open, level) + slippage."""
    kind = "irb"
    label = "Hoffman IRB"
    title_text = "Hoffman Inventory Retracement Bar"
    subtitle = "buy stop above the IRB, filled inside a later candle"
    short_rules = True
    spot_backtest_shorts = False
    default_sizing = "risk"
    PARAMS = [
        P("irb_ema", "EMA length (both timeframes)", "int", 20, min=2, max=500),
        P("irb_htf_mult", "Higher timeframe (× chart interval)", "int", 4, min=2, max=96),
        P("irb_z", "IRB: wick share of the candle", "float", 0.45, min=0.05, max=0.95, step=0.01),
        P("irb_atr", "ATR length (slope)", "int", 14, min=2, max=200),
        P("irb_slope_bars", "Slope over N candles", "int", 5, min=1, max=100),
        # 0.1 = calibrated 2026-11-07 on 2023-06-01…09-30 15m (no costs): the threshold giving the trade count closest
        # to the author's ~2.5 / day (1.6 / day; 0 gave 4.3). Chosen by trade frequency, not by result. Frozen.
        P("irb_slope", "Minimum slope (EMA change / ATR per candle)", "float", 0.1, min=0, max=10, step=0.05),
        P("irb_tick", "Tick (price units beyond the IRB)", "float", 0.1, min=0, max=1000, step=0.1),
        P("irb_rr", "Target (× risk)", "float", 1.5, min=0.1, max=20, step=0.1),
        P("irb_expiry", "Cancel the order after N candles (0 = never)", "int", 20, min=0, max=1000),
        P("irb_cancel_break", "Price trades through the IRB's other end first", "bool", True, options=[(True, "Cancel the order"), (False, "Keep it")]),
        P("irb_replace", "New valid IRB while an order waits", "bool", True, options=[(True, "Replaces the order"), (False, "Is ignored")]),
        P("irb_cancel_trend", "Trend conditions fail at a close", "bool", True, options=[(True, "Cancel the order"), (False, "Keep it")]),
        P("irb_min_stop_pct", "Minimum stop distance % (0 = off)", "float", 0.15, min=0, max=20, step=0.01),
        P("irb_min_stop_cost", "Minimum stop × round-trip costs (0 = off)", "float", 3.0, min=0, max=100, step=0.5),
    ]
    HELP = ["<b>IRB</b>: a candle whose open and close both sit at least z (45 %) of its range below its high (long) — a pullback bar inside a trend.",
            "<b>Trend</b>: EMA 20 above the higher timeframe's EMA 20 (closed candles only) and the EMA slope, (EMA now − EMA 5 candles ago) / (5 × ATR 14), at least the threshold.",
            "<b>Entry</b>: buy stop 1 tick above the IRB high, waiting from the next candle; it is cancelled if price first trades below the IRB low, by a newer IRB, after N candles, or if the trend conditions fail. Stop 1 tick below the IRB low, target 1.5 R, no break-even.",
            "If the entry candle could also hit the stop and the target, the worse one counts. Shorts are mirrored and run only in the futures backtest."]

    @staticmethod
    def lines(candles, p):
        n = len(candles)
        O, H, L, C = ([c[x] for c in candles] for x in "ohlc")
        e = ema(C, p["irb_ema"])
        eh = htf_ema_closed(candles, p["irb_ema"], p["irb_htf_mult"])
        a = atr(candles, p["irb_atr"])
        m, z, tk = p["irb_slope_bars"], p["irb_z"], p["irb_tick"]
        slope = [None] * n
        for i in range(m, n):
            if e[i] is not None and e[i - m] is not None and a[i]:
                slope[i] = (e[i] - e[i - m]) / (m * a[i])
        cond = {1: [False] * n, -1: [False] * n}
        setup = {1: [None] * n, -1: [None] * n}
        for i in range(n):
            if None in (e[i], eh[i], slope[i]):
                continue
            cond[1][i] = e[i] > eh[i] and slope[i] >= p["irb_slope"]
            cond[-1][i] = e[i] < eh[i] and slope[i] <= -p["irb_slope"]
            rng = H[i] - L[i]
            if rng <= 0:
                continue
            if cond[1][i] and O[i] <= H[i] - z * rng and C[i] <= H[i] - z * rng:
                setup[1][i] = {"level": H[i] + tk, "stop": L[i] - tk, "cancel": L[i]}
            if cond[-1][i] and O[i] >= L[i] + z * rng and C[i] >= L[i] + z * rng:
                setup[-1][i] = {"level": L[i] - tk, "stop": H[i] + tk, "cancel": H[i]}
        return {"ema": e, "ema_htf": eh, "slope": slope, "atr": a, "rsi": rsi(C, 14), "trend": None,
                "cond_long": cond[1], "cond_short": cond[-1], "long": setup[1], "short": setup[-1]}

    @staticmethod
    def mas(s, lines):
        return [{"key": "fast", "label": f"EMA ({s['irb_ema']})", "data": lines["ema"]},
                {"key": "slow", "label": f"EMA ({s['irb_ema']}) × {s['irb_htf_mult']} TF", "data": lines["ema_htf"]}]

    @classmethod
    def warmup(cls, s):
        return max(s["irb_ema"] * s["irb_htf_mult"] * 5, s["irb_ema"] * 5, s["irb_atr"] * 5, 60) + s["irb_slope_bars"] + 10

    @classmethod
    def title(cls, s):
        return f"Hoffman IRB {s['irb_z']:g} · EMA {s['irb_ema']} / ×{s['irb_htf_mult']} TF · slope ≥ {s['irb_slope']:g}"

    def __init__(self, p, state=None, shorts=None):
        super().__init__(p, state, shorts)
        self.order = None
        self.order_stats, self.order_log = {"placed": 0, "filled": 0, "cancelled": {}}, []

    def reset_signal(self):
        self.order = None                            # never trade an order placed while priming
        self.order_stats, self.order_log, self.skips = {"placed": 0, "filled": 0, "cancelled": {}}, [], {}

    def _cancel(self, why, t):
        o, self.order = self.order, None
        cs = self.order_stats["cancelled"]
        cs[why] = cs.get(why, 0) + 1
        o["log"].update(t2=t, outcome="cancelled: " + why)

    def _fill(self, raw, t):
        o, self.order = self.order, None
        self.order_stats["filled"] += 1
        o["log"].update(t2=t, outcome="filled")
        d = o["side"]
        return raw, d, {"stop": o["stop"], "target": None, "reason": f"IRB {'buy' if d > 0 else 'sell'} stop at {o['level']:,.2f}"}

    def on_close(self, v, bar, side):
        p = self.p
        res = {"event": None, "action": None, "blocked": [], "setups": [], "reason": None}
        dirs = (1, -1) if self.shorts else (1,)
        o = self.order
        if o is not None:                            # close-of-candle cancellations of a waiting order
            o["age"] += 1
            if p["irb_cancel_trend"] and not v["cond_long" if o["side"] > 0 else "cond_short"]:
                self._cancel("trend conditions failed", bar["t"])
            elif p["irb_expiry"] and o["age"] >= p["irb_expiry"]:
                self._cancel(f"not filled within {p['irb_expiry']} candles", bar["t"])
        for d in dirs:
            x = v["long" if d > 0 else "short"]
            if not x:
                continue
            res["setups"].append({"side": d, "pivot_t": bar["t"], "label": "IRB"})
            if side != 0:
                continue                             # one position at a time: no orders while in a trade
            if self.order is not None and not p["irb_replace"]:
                continue
            tight = self._stop_too_tight(x["level"], abs(x["level"] - x["stop"]), p["irb_min_stop_pct"], p["irb_min_stop_cost"])
            if tight:
                self._skip("IRB rejected: " + tight)
                continue
            if self.order is not None:
                self._cancel("replaced by a newer IRB", bar["t"])
            log = {"t1": bar["t"], "t2": None, "side": d, "level": x["level"], "stop": x["stop"], "outcome": None}
            self.order_log.append(log)
            self.order = {**x, "side": d, "age": 0, "log": log}
            self.order_stats["placed"] += 1
            res["event"] = "order"
            res["blocked"].append(f"{'buy' if d > 0 else 'sell'} stop placed at {x['level']:,.2f}, stop {x['stop']:,.2f}")
        return res

    def order_bar(self, c):
        o = self.order
        if o is None:
            return None
        d, lvl, cl = o["side"], o["level"], o["cancel"]
        brk = self.p["irb_cancel_break"]
        if brk and d * (c["o"] - cl) < 0:            # opened beyond the IRB's other end: it broke first
            self._cancel("price broke the IRB before the trigger", c["t"])
            return None
        if d * ((c["h"] if d > 0 else c["l"]) - lvl) >= 0:
            # If the same candle also broke the IRB's other end, the order is assumed filled first (worst case).
            return self._fill(max(c["o"], lvl) if d > 0 else min(c["o"], lvl), c["t"])
        if brk and d * ((c["l"] if d > 0 else c["h"]) - cl) < 0:
            self._cancel("price broke the IRB before the trigger", c["t"])
        return None

    def order_tick(self, price, t):
        o = self.order
        if o is None:
            return None
        d = o["side"]
        if d * (price - o["level"]) >= 0:
            return self._fill(price, t)
        if self.p["irb_cancel_break"] and d * (price - o["cancel"]) < 0:
            self._cancel("price broke the IRB before the trigger", t)
        return None

    def plan(self, px, side, act):
        p, stop = self.p, act["stop"]
        if side * (px - stop) <= 0:
            return self._skip("opens beyond the stop")
        risk = abs(px - stop)
        tight = self._stop_too_tight(px, risk, p["irb_min_stop_pct"], p["irb_min_stop_cost"])
        if tight:
            return self._skip(tight)
        return {"stop": stop, "target": px + side * p["irb_rr"] * risk,
                "info": {"be": None, "be_stop": None, "be_t": None, "entry_px": px, "risk_px": risk, "mfe_r": 0.0}}

    @classmethod
    def chart(cls, s, lines, candles, start):
        dirs = (1, -1) if s.get("shorts") else (1,)
        marks = []
        for t in range(start, len(candles)):
            for d in dirs:
                if (lines["long"] if d > 0 else lines["short"])[t]:
                    marks.append({"t": candles[t]["t"], "side": d, "kind": "irb"})
        th = s["irb_slope"]
        return {"osc": {"label": f"EMA slope ({s['irb_slope_bars']} candles / ATR {s['irb_atr']})",
                        "data": [None if x is None else round(x, 3) for x in lines["slope"][start:]],
                        "levels": [th, -th] if th else [0, 0], "range": None},
                "osc_pivots": [], "osc_lines": [], "price_marks": marks}


def sma_opt(values, n):
    """SMA that is None while any value in the window is None."""
    out = [None] * len(values)
    for i in range(n - 1, len(values)):
        w = values[i - n + 1:i + 1]
        if None not in w:
            out[i] = sum(w) / n
    return out


@register
class EmaStochAtrStrategy(StopTargetBE):
    """3 EMA + Stoch RSI + ATR (TradePro #34). Long; short mirrored (futures / forex only).

    At bar t's close: EMA8 > EMA14 > EMA50 and Stoch RSI K crosses above D (K[t-1] <= D[t-1],
    K[t] > D[t]); optional zone: K[t-1] <= the lower level. Entry at t+1's open. ATR14 (RMA)
    of bar t: target = entry + 2 ATR, stop = entry - 3 ATR. No break-even. One position."""
    kind = "ema3k"
    label = "3 EMA + Stoch RSI + ATR"
    title_text = "3 EMA + Stoch RSI cross + ATR exits"
    subtitle = "signal on the candle close, entry at the next open"
    short_rules = True
    spot_backtest_shorts = False
    default_sizing = "risk"
    PARAMS = [
        P("ek_e1", "Fast EMA", "int", 8, min=1, max=500),
        P("ek_e2", "Middle EMA", "int", 14, min=2, max=500),
        P("ek_e3", "Slow EMA", "int", 50, min=3, max=1000),
        P("ek_rsi", "Stoch RSI: RSI length", "int", 14, min=2, max=200),
        P("ek_stoch", "Stoch RSI: stoch length", "int", 14, min=2, max=200),
        P("ek_k", "Stoch RSI: K smoothing", "int", 3, min=1, max=50),
        P("ek_d", "Stoch RSI: D smoothing", "int", 3, min=1, max=50),
        P("ek_zone", "K/D cross zone", "bool", False, options=[(False, "Anywhere"), (True, "Long only from below the lower level (short: above the upper)")]),
        P("ek_lo", "Lower level", "float", 20, min=0, max=50, step=1),
        P("ek_hi", "Upper level", "float", 80, min=50, max=100, step=1),
        P("ek_atr", "ATR length", "int", 14, min=2, max=200),
        P("ek_tp", "Target (× ATR)", "float", 2.0, min=0.1, max=20, step=0.1),
        P("ek_sl", "Stop (× ATR)", "float", 3.0, min=0.1, max=20, step=0.1),
        P("ek_min_stop_pct", "Minimum stop distance % (0 = off)", "float", 0.15, min=0, max=20, step=0.01),
        P("ek_min_stop_cost", "Minimum stop × round-trip costs (0 = off)", "float", 3.0, min=0, max=100, step=0.5),
    ]
    HELP = ["<b>Trend</b>: EMA 8 &gt; EMA 14 &gt; EMA 50 on the signal candle (short: reversed).",
            "<b>Signal</b>: Stoch RSI K crosses above D on the candle's close (short: below). Optionally only from below the lower level.",
            "<b>Exits</b>: from the next open, target 2 × ATR, stop 3 × ATR (ATR 14 of the signal candle). The break-even win rate is 60 % before costs. Shorts run only in the futures / forex backtests."]

    @staticmethod
    def lines(candles, p):
        C = [c["c"] for c in candles]
        n = len(C)
        e1, e2, e3 = ema(C, p["ek_e1"]), ema(C, p["ek_e2"]), ema(C, p["ek_e3"])
        r, k = stoch_rsi_k(C, p["ek_rsi"], p["ek_stoch"], p["ek_k"])
        d = sma_opt(k, p["ek_d"])
        a = atr(candles, p["ek_atr"])
        sig = {1: [None] * n, -1: [None] * n}
        for t in range(1, n):
            if None in (e1[t], e2[t], e3[t], k[t], d[t], k[t - 1], d[t - 1], a[t]):
                continue
            if e1[t] > e2[t] > e3[t] and k[t - 1] <= d[t - 1] and k[t] > d[t] and (not p["ek_zone"] or k[t - 1] <= p["ek_lo"]):
                sig[1][t] = {"atr": a[t]}
            if e1[t] < e2[t] < e3[t] and k[t - 1] >= d[t - 1] and k[t] < d[t] and (not p["ek_zone"] or k[t - 1] >= p["ek_hi"]):
                sig[-1][t] = {"atr": a[t]}
        return {"e1": e1, "e2": e2, "e3": e3, "k": k, "d": d, "atr": a, "rsi": r, "trend": None, "long": sig[1], "short": sig[-1]}

    @staticmethod
    def mas(s, lines):
        return [{"key": "fast", "label": f"EMA ({s['ek_e1']})", "data": lines["e1"]},
                {"key": "slow", "label": f"EMA ({s['ek_e2']})", "data": lines["e2"]},
                {"key": "ma3", "label": f"EMA ({s['ek_e3']})", "data": lines["e3"]}]

    @classmethod
    def warmup(cls, s):
        return max(s["ek_e3"] * 5, (s["ek_rsi"] + s["ek_stoch"] + s["ek_k"] + s["ek_d"]) * 5, s["ek_atr"] * 5, 60) + 10

    @classmethod
    def title(cls, s):
        return f"EMA {s['ek_e1']}/{s['ek_e2']}/{s['ek_e3']} + Stoch RSI + ATR {s['ek_tp']:g}/{s['ek_sl']:g}"

    @classmethod
    def validate(cls, s):
        if not s["ek_e1"] < s["ek_e2"] < s["ek_e3"]:
            raise ValueError("3 EMA: lengths must increase (fast < middle < slow).")

    def on_close(self, v, bar, side):
        res = {"event": None, "action": None, "blocked": [], "setups": [], "reason": None}
        for d in ((1, -1) if self.shorts else (1,)):
            x = v["long" if d > 0 else "short"]
            if x:
                res["setups"].append({"side": d, "pivot_t": bar["t"], "label": "X", "atr": x["atr"]})
        if side != 0 or not res["setups"]:
            return res
        s_ = res["setups"][0]
        res.update(event="cross", action="BUY" if s_["side"] > 0 else "SHORT", atr=s_["atr"], setup=s_,
                   reason=f"Stoch RSI K crossed {'above' if s_['side'] > 0 else 'below'} D, EMAs stacked")
        return res

    def plan(self, px, side, act):
        p, a = self.p, act["atr"]
        stop, tgt = px - side * p["ek_sl"] * a, px + side * p["ek_tp"] * a
        if side * (px - stop) <= 0:
            return self._skip("no valid stop")
        tight = self._stop_too_tight(px, abs(px - stop), p["ek_min_stop_pct"], p["ek_min_stop_cost"])
        if tight:
            return self._skip(tight)
        return {"stop": stop, "target": tgt,
                "info": {"be": None, "be_stop": None, "be_t": None, "entry_px": px, "risk_px": abs(px - stop), "mfe_r": 0.0}}

    @classmethod
    def chart(cls, s, lines, candles, start):
        return {"osc": {"label": f"Stoch RSI K ({s['ek_rsi']}, {s['ek_stoch']}, {s['ek_k']})",
                        "data": [None if x is None else round(x, 2) for x in lines["k"][start:]], "levels": [s["ek_hi"], s["ek_lo"]]},
                "osc_pivots": [], "osc_lines": [], "price_marks": []}


def make_strategy(p, state=None, shorts=None):
    return STRATEGIES[p["kind"]](p, state, shorts)


def values_at(lines, i):
    return {k: (v[i] if v is not None else None) for k, v in lines.items()}


def exit_hit_bar(levels, side, c):
    """Intrabar exit check for one candle. The stop is checked first, so a candle
    that touches both the stop and the target counts as a stop (conservative).
    Returns (raw fill price, reason, is_limit) or None."""
    stop, kind, target = levels
    if stop is not None and (c["l"] <= stop if side > 0 else c["h"] >= stop):
        return (min(c["o"], stop) if side > 0 else max(c["o"], stop)), kind, False
    if target is not None and (c["h"] >= target if side > 0 else c["l"] <= target):
        return target, "target", True
    return None


def exit_hit_price(levels, side, price):
    """Live version: one price instead of a candle range."""
    stop, kind, target = levels
    if stop is not None and side * (price - stop) <= 0:
        return price, kind, False
    if target is not None and side * (price - target) >= 0:
        return target, "target", True
    return None


# ==========================================================================
# Account: cash, one position, fills and costs (shared by backtest and live)
# ==========================================================================

def costs(p, base=None):
    b = {**DEFAULT_COSTS, "cash": 10_000, **(base or {})}
    get = lambda k: float(p[k]) if p.get(k) not in (None, "") else float(b[k])
    k = {"fee": get("fee") / 100, "maker": get("fee_maker") / 100, "slip": get("slippage") / 100, "cash": get("cash")}
    if not (0 <= k["fee"] < 0.05 and 0 <= k["maker"] < 0.05 and 0 <= k["slip"] < 0.05 and k["cash"] > 0):
        raise ValueError("Check fees, slippage and start cash.")
    return k


class Book:
    """Cash + at most one position. Market orders (entries, stops, signal exits)
    pay the taker fee and slippage; the take-profit is a resting limit order: it
    pays the maker fee and fills exactly at its price, with no slippage.

    Sizing: 'all_in' spends all cash (fee taken from it). 'risk' buys the size
    that loses risk_pct % of equity at the stop, capped at 1x equity (spot);
    capped trades are flagged 'clipped'. Shorts (backtest only) are 1x."""

    def __init__(self, acct, k):
        self.a, self.k = acct, k
        acct.setdefault("slip", 0.0)
        acct.setdefault("pos", None)
        if acct["pos"] is None and acct.get("btc", 0) > 0:      # state saved by an older version
            q = acct["btc"]
            px = acct["cost"] / q if acct.get("cost") else 0.0
            acct["pos"] = {"side": 1, "qty": q, "entry": px, "raw": px, "t": None, "stop": None,
                           "target": None, "risk": None, "cash0": acct.get("cost", 0.0), "tight": False}

    @staticmethod
    def new(cash):
        return {"cash": cash, "btc": 0.0, "cost": 0.0, "fees": 0.0, "slip": 0.0, "pos": None}

    @property
    def pos(self):
        return self.a["pos"]

    @property
    def side(self):
        return self.a["pos"]["side"] if self.a["pos"] else 0

    def equity(self, price):
        return self.a["cash"] + self.a["btc"] * price

    def entry_price(self, raw, side):
        return raw * (1 + side * self.k["slip"])

    def open(self, side, raw, t, reason, stop, target, p, info=None):
        """info: strategy data kept on the position (e.g. break-even levels) and copied
        onto the entry and exit records."""
        a, fee_r = self.a, self.k["fee"]
        cash0, px = a["cash"], self.entry_price(raw, side)
        qty, clipped = None, False
        if p.get("sizing") in ("risk", "risk_fixed") and stop is not None:
            base = self.k["cash"] if p["sizing"] == "risk_fixed" else cash0      # fixed: % of start cash
            qty = base * p["risk_pct"] / 100 / abs(px - stop)
            if qty * px * (1 + fee_r) > cash0:
                qty, clipped = None, True
        if qty is None:                                   # all-in, 1x equity
            frac = (info or {}).get("size_frac")
            if frac is not None and p.get("sizing", "all_in") == "all_in":
                qty = cash0 * frac / (px * (1 + fee_r))   # part of the cash (volatility target), rest stays in cash
                fee = qty * px * fee_r
            else:
                fee = cash0 * fee_r
                qty = (cash0 - fee) / px
        else:
            fee = qty * px * fee_r
        a["cash"] = cash0 - qty * px - fee if side > 0 else cash0 + qty * px - fee
        a["btc"], a["cost"] = side * qty, cash0
        slip = qty * abs(px - raw)
        a["fees"] += fee
        a["slip"] += slip
        rt = 2 * (fee_r + self.k["slip"])                 # round trip if stopped: taker + slippage, twice
        a["pos"] = {"side": side, "qty": qty, "entry": px, "raw": raw, "t": t, "stop": stop, "target": target,
                    "risk": qty * abs(px - stop) if stop is not None else None, "cash0": cash0,
                    "tight": stop is not None and abs(px - stop) / px < rt, "info": dict(info) if info else None}
        return {"t": t, "side": "BUY" if side > 0 else "SHORT", "price": px, "qty": qty, "fee": fee, "slip": slip,
                "equity": self.equity(raw), "reason": reason, "stop": stop, "target": target, "clipped": clipped,
                **(info or {})}

    def close(self, raw, t, reason, limit=False):
        a, pos = self.a, self.a["pos"]
        side, qty = pos["side"], pos["qty"]
        px = raw if limit else raw * (1 - side * self.k["slip"])
        fee = qty * px * (self.k["maker"] if limit else self.k["fee"])
        a["cash"] += qty * px - fee if side > 0 else -(qty * px + fee)
        slip = qty * abs(px - raw)
        a["fees"] += fee
        a["slip"] += slip
        a["btc"], a["cost"], a["pos"] = 0.0, 0.0, None
        pnl = a["cash"] - pos["cash0"]
        r = r_gross = None
        if pos["risk"]:
            r = pnl / pos["risk"]
            d = abs(pos["raw"] - pos["stop"])
            r_gross = side * (raw - pos["raw"]) / d if d > 0 else None
        return {"t": t, "side": "SELL" if side > 0 else "COVER", "price": px, "qty": qty, "fee": fee, "slip": slip,
                "equity": a["cash"], "pnl": pnl, "pnl_pct": (a["cash"] / pos["cash0"] - 1) * 100 if pos["cash0"] else 0.0,
                "r": r, "r_gross": r_gross, "reason": reason, "entry_t": pos["t"], "tight": pos["tight"],
                "risk": pos["risk"], **(pos.get("info") or {})}


# ==========================================================================
# Backtest
# ==========================================================================

STOP_REASONS = ("stop-loss", "trailing stop", "break-even")


def trade_stats(trades):
    exits = [t for t in trades if t["side"] in ("SELL", "COVER")]
    entries = [t for t in trades if t["side"] in ("BUY", "SHORT")]
    wins = [t for t in exits if t["pnl"] > 0]
    gross_win = sum(t["pnl"] for t in wins)
    gross_loss = -sum(t["pnl"] for t in exits if t["pnl"] <= 0)
    rs = [t["r"] for t in exits if t["r"] is not None]
    rg = [t["r_gross"] for t in exits if t["r_gross"] is not None]
    wr = [t["r"] for t in exits if t["r"] is not None and t["r"] > 0 and t["reason"] != "break-even"]
    lr = [t["r"] for t in exits if t["r"] is not None and t["r"] <= 0 and t["reason"] != "break-even"]
    best = worst = run = 0
    for t in exits:                       # a break-even exit ends both streaks
        run = 0 if t["reason"] == "break-even" else (max(run, 0) + 1) if t["pnl"] > 0 else (min(run, 0) - 1)
        best, worst = max(best, run), min(worst, run)
    mean = lambda xs: sum(xs) / len(xs) if xs else None
    return {
        "round_trips": len(exits),
        "short_trades": sum(1 for t in exits if t["side"] == "COVER"),
        "win_rate": (len(wins) / len(exits) * 100) if exits else None,
        "profit_factor": (gross_win / gross_loss) if gross_loss > 0 else None,
        "avg_trade_pct": mean([t["pnl_pct"] for t in exits]),
        "stops": sum(1 for t in exits if t["reason"] in STOP_REASONS and t["reason"] != "break-even"),
        "breakevens": sum(1 for t in exits if t["reason"] == "break-even"),
        "targets": sum(1 for t in exits if t["reason"] == "target"),
        "signal_exits": sum(1 for t in exits if t["reason"] not in STOP_REASONS + ("target",)),
        "r_trades": len(rs),
        "avg_r_gross": mean(rg),              # price move only, in R (before fees and slippage)
        "expectancy_r": mean(rs),             # net of all costs = win% x avg win + loss% x avg loss
        "avg_win_r": mean(wr), "avg_loss_r": mean(lr),
        "max_win_streak": best, "max_loss_streak": -worst,
        "tight_stops": sum(1 for t in exits if t["tight"]),
        "clipped": sum(1 for t in entries if t.get("clipped")),
        "detail": outcome_stats(trades),
    }


def outcome_stats(trades):
    """Trade outcomes in R, for all trades and per side. A 'break-even' exit (stop moved to
    the entry) is its own class; otherwise pnl > 0 is a win. Costs in R = (entry + exit fees,
    slippage and funding) / the trade's risk. ret_1pct = sum of net R x 1 %: the return at a
    fixed 1 % risk of the start cash, no compounding, no size cap."""
    rows, entry = [], None
    for t in trades:
        if t["side"] in ("BUY", "SHORT"):
            entry = t
        elif t.get("r") is not None and t.get("risk"):
            cost = t["fee"] + t["slip"] + (t.get("funding") or 0.0) + ((entry["fee"] + entry["slip"]) if entry else 0.0)
            rows.append({**t, "cost_r": cost / t["risk"],
                         "out": "be" if t["reason"] == "break-even" else "win" if t["pnl"] > 0 else "loss"})
            entry = None
        else:
            entry = None
    mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else None

    def one(xs):
        streak, run, last = {"win": 0, "be": 0, "loss": 0}, 0, None
        for x in xs:
            run = run + 1 if x["out"] == last else 1
            last = x["out"]
            streak[last] = max(streak[last], run)
        wins = [x["r"] for x in xs if x["out"] == "win"]
        rg = [x["r_gross"] for x in xs if x["r_gross"] is not None]
        mf = [x["mfe_r"] for x in xs if x.get("mfe_r") is not None]
        return {"trades": len(xs), "wins": len(wins), "be": sum(x["out"] == "be" for x in xs),
                "reach_2r_pct": round(sum(m >= 2 - 1e-9 for m in mf) / len(mf) * 100, 2) if mf else None,
                "losses": sum(x["out"] == "loss" for x in xs),
                "avg_win_r": mean(wins), "top_wins_r": [round(r, 2) for r in sorted(wins, reverse=True)[:5]],
                "streak_win": streak["win"], "streak_be": streak["be"], "streak_loss": streak["loss"],
                "exp_gross_r": mean(rg), "exp_net_r": mean([x["r"] for x in xs]),
                "ret_1pct": round(sum(x["r"] for x in xs), 3), "ret_1pct_gross": round(sum(rg), 3),
                "costs_r": round(sum(x["cost_r"] for x in xs), 3), "avg_cost_r": mean([x["cost_r"] for x in xs])}
    return {"all": one(rows), "long": one([x for x in rows if x["side"] == "SELL"]),
            "short": one([x for x in rows if x["side"] == "COVER"])}


def simulate(candles, lines, p, k, start, interval, detail=True):
    """Signal on bar i's close -> fill at bar i+1's open. Stops fill intrabar at
    the stop price (or the open if the candle gaps through it); targets fill at
    the target price. Stop wins if both are touched in the same candle."""
    strat = make_strategy(p)
    strat.fill_costs = {"taker": k["fee"], "slip": k["slip"]}
    book = Book(Book.new(k["cash"]), k)
    trades, equity, rets, signals = [], [], [], []
    peak_eq = prev_eq = k["cash"]
    mdd, bars_in, skipped, pending = 0.0, 0, 0, None
    n = len(candles)

    # prime on the bar before the test starts (no trading on history)
    if start > 0:
        strat.on_close(values_at(lines, start - 1), candles[start - 1], 0)
        strat.reset_signal()

    for i in range(start, n):
        c = candles[i]
        if pending:
            act, pending = pending, None
            if act["action"] in ("BUY", "SHORT") and book.side == 0:
                side = 1 if act["action"] == "BUY" else -1
                plan = strat.plan(book.entry_price(c["o"], side), side, act)
                if plan is None:
                    skipped += 1
                else:
                    trades.append(book.open(side, c["o"], c["t"], act["reason"], plan["stop"], plan["target"], p,
                                            plan.get("info")))
                    strat.opened(book.pos["entry"], side)
                    if act.get("mark"):
                        act["mark"]["taken"] = True
            elif act["action"] in ("SELL", "EXIT") and book.side != 0:
                trades.append(book.close(c["o"], c["t"], act["reason"]))
                strat.closed()
        if book.side == 0:
            fill = strat.order_bar(c)                     # a working entry order triggered inside this candle
            if fill:
                raw, side, act = fill
                plan = strat.plan(book.entry_price(raw, side), side, act)
                if plan is None:
                    skipped += 1
                else:
                    trades.append(book.open(side, raw, c["t"], act["reason"], plan["stop"], plan["target"], p,
                                            plan.get("info")))
                    strat.opened(book.pos["entry"], side)
        if book.side:
            hit = strat.exit_bar(book.pos, c)
            if hit:
                trades.append(book.close(hit[0], c["t"], hit[1], hit[2]))
                strat.closed()
        eq = book.equity(c["c"])
        if book.side:
            bars_in += 1
        peak_eq = max(peak_eq, eq)
        mdd = max(mdd, 1 - eq / peak_eq)
        rets.append(eq / prev_eq - 1)
        prev_eq = eq
        if detail:
            equity.append(eq)
        r = strat.on_close(values_at(lines, i), c, book.side)
        if detail:
            for s in r["setups"]:
                rec = {"t": c["t"], "pivot_t": s["pivot_t"], "side": s["side"], "taken": False, "label": s.get("label")}
                signals.append(rec)
                if s is r.get("setup"):
                    r["mark"] = rec
        if r["action"]:
            pending = r

    bars = max(n - start, 1)
    final = book.equity(candles[-1]["c"])
    mean = sum(rets) / len(rets) if rets else 0
    sd = math.sqrt(sum((x - mean) ** 2 for x in rets) / len(rets)) if rets else 0
    per_year = 365 * 86400 / INTERVALS[interval]
    stats = {
        "final": final, "return_pct": (final / k["cash"] - 1) * 100, "max_dd_pct": mdd * 100,
        "fees": book.a["fees"], "slippage": book.a["slip"], "costs": book.a["fees"] + book.a["slip"],
        "exposure_pct": bars_in / bars * 100,
        "sharpe": (mean / sd * math.sqrt(per_year)) if sd > 0 else None,
        "open_position": book.side != 0, "skipped": skipped, "skip_reasons": dict(getattr(strat, "skips", {})),
        **trade_stats(trades),
        "trades_per_month": sum(1 for t in trades if t["side"] in ("SELL", "COVER")) / (bars * INTERVALS[interval] / (30.4375 * 86400)),
        "trades_per_day": sum(1 for t in trades if t["side"] in ("SELL", "COVER")) / (bars * INTERVALS[interval] / 86400),
        "orders": dict(getattr(strat, "order_stats", {}) or {}) or None,
    }
    return {"stats": stats, "trades": trades, "equity": equity, "signals": signals, "orders": list(getattr(strat, "order_log", []))}


def buy_and_hold(candles, k, start):
    btc = k["cash"] * (1 - k["fee"]) / (candles[start]["o"] * (1 + k["slip"]))
    eq = [btc * c["c"] for c in candles[start:]]
    peak, mdd = k["cash"], 0.0
    for e in eq:
        peak = max(peak, e)
        mdd = max(mdd, 1 - e / peak)
    return eq, {"final": eq[-1], "return_pct": (eq[-1] / k["cash"] - 1) * 100, "max_dd_pct": mdd * 100}


SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT"]     # suggested in the dashboard; any Binance pair works
PRICE_KEYS = {"price", "stop", "target", "be", "be_stop", "liq", "tgt_ref", "entry_px"}


def price_dp(x):
    """Decimals that keep a price readable: 2 above 100 USD, 4 above 1 USD, else 6 (XRP)."""
    x = abs(x or 0)
    return 2 if x >= 100 else 4 if x >= 1 else 6


def base_asset(symbol):
    s = str(symbol).upper().removesuffix(".P")
    for q in ("USDT", "USDC", "FDUSD", "BUSD", "USD"):
        if s.endswith(q) and len(s) > len(q):
            return s[:-len(q)]
    return s


def r2(x, d=2):
    return None if x is None else round(x, d)


def rnd(d, digits=2):
    return {k: (round(v, digits) if isinstance(v, float) else v) for k, v in d.items()}


def parse_day(s):
    try:
        return dt.datetime.strptime(str(s).strip()[:10], "%Y-%m-%d").replace(tzinfo=dt.timezone.utc).timestamp() * 1000
    except ValueError:
        raise ValueError("Dates must look like 2021-03-26.")


def prepare(src, p, warm):
    interval = p.get("interval", "5m")
    if interval not in INTERVALS:
        raise ValueError(f"Unknown interval {interval}")
    symbol = str(p.get("symbol", "BTCUSDT")).upper().strip()
    now_ms = time.time() * 1000
    if p.get("start"):                       # explicit UTC dates; end date is inclusive
        start_ms = parse_day(p["start"])
        end_ms = min(parse_day(p["end"]) + 86_400_000, now_ms) if p.get("end") else now_ms
        if end_ms <= start_ms:
            raise ValueError("The end date must be after the start date.")
    else:
        days = float(p.get("days", 30))
        if days <= 0:
            raise ValueError("Period must be at least 1 day.")
        end_ms, start_ms = now_ms, now_ms - days * 86_400_000
    step = INTERVALS[interval]
    n = (end_ms - start_ms) / 1000 / step
    if n > MAX_BACKTEST_CANDLES:
        raise ValueError(f"Too many candles ({int(n):,}, max {MAX_BACKTEST_CANDLES:,}). "
                         f"Use a bigger interval or a shorter period.")
    candles = load_history(src, symbol, interval, start_ms - warm * step * 1000, end_ms)
    start = next((i for i, c in enumerate(candles) if c["t"] * 1000 >= start_ms), None)
    if start is None or len(candles) - start < 10:
        raise ValueError("Not enough price history returned for that period.")
    return symbol, interval, candles, start


def run_backtest(src, p, detail=True):
    s = parse_strategy(p, allow_shorts=True)
    k = costs(p)
    cross = {**s, "kind": "cross", "sizing": "all_in"} if s["kind"] != "cross" else None
    warm = max(warmup_bars(s), warmup_bars(cross) if cross else 0)
    symbol, interval, candles, start = prepare(src, p, warm)
    lines = strategy_lines(candles, s)
    res = simulate(candles, lines, s, k, start, interval, detail)
    bh_eq, bh = buy_and_hold(candles, k, start)
    cmp = None
    if cross:
        cr = simulate(candles, strategy_lines(candles, cross), cross, k, start, interval, detail)
        cmp = {"label": strategy_label(cross), "stats": rnd(cr["stats"], 3), "equity": [r2(x) for x in cr["equity"]]}
    view = candles[start:]
    out = {
        "symbol": symbol, "interval": interval, "strategy": s, "label": strategy_label(s), "cash": k["cash"],
        "costs": {"fee": k["fee"] * 100, "fee_maker": k["maker"] * 100, "slippage": k["slip"] * 100},
        "from": view[0]["t"], "to": view[-1]["t"], "source": src.label, "n_candles": len(view),
        "stats": rnd(res["stats"], 3), "bh_stats": rnd(bh), "compare": cmp,
    }
    if not detail:
        return out
    closes = [c["c"] for c in candles]
    ind = chart_indicators(closes, lines)
    dp = price_dp(min(c["c"] for c in view))
    cut = lambda a: None if a is None else [r2(x, max(4, dp + 2)) for x in a[start:]]
    out.update({
        "price_dp": dp, "base": base_asset(symbol),
        "candles": [[c["t"], round(c["o"], dp), round(c["h"], dp), round(c["l"], dp), round(c["c"], dp)] for c in view],
        "mas": [{**m, "data": cut(m["data"])} for m in chart_mas(s, lines)],
        "ind": {key: cut(v) for key, v in ind.items()},
        "equity": [r2(x) for x in res["equity"]], "bh": [r2(x) for x in bh_eq],
        "trades": [{key: (r2(v, 4) if key in ("r", "r_gross") else round(v, dp) if key in PRICE_KEYS and isinstance(v, float)
                    else r2(v) if isinstance(v, float) and key != "qty" else v)
                    for key, v in t.items()} for t in res["trades"]],
        "signals": [x for x in res["signals"] if x["pivot_t"] >= view[0]["t"]],
        "extra": STRATEGIES[s["kind"]].chart(s, lines, candles, start),
        "orders": [o for o in res["orders"] if o["t2"] is None or o["t2"] >= view[0]["t"]],
    })
    return out


def run_sweep(src, p):
    def parse(x):
        return sorted({int(v) for v in str(x).replace(" ", "").split(",") if v})
    fasts, slows = parse(p.get("fast_list", "5,10,20")), parse(p.get("slow_list", "30,50,100"))
    if not fasts or not slows:
        raise ValueError("Enter at least one fast and one slow value.")
    if len(fasts) * len(slows) > 400:
        raise ValueError("Too many combinations (max 400).")
    base = parse_strategy({**p, "kind": "cross", "fast": min(fasts), "slow": max(slows)})
    k = costs(p)
    symbol, interval, candles, start = prepare(src, p, warmup_bars(base))
    closes = [c["c"] for c in candles]
    ma = ema if base["ma_type"] == "ema" else sma
    cache = {n: ma(closes, n) for n in set(fasts) | set(slows)}
    trend = sma(closes, base["trend_len"]) if base["trend_len"] else None
    rs = rsi(closes, base["rsi_len"])
    _, bh = buy_and_hold(candles, k, start)
    rows = []
    for fa in fasts:
        for sl in slows:
            if fa >= sl:
                continue
            s = {**base, "fast": fa, "slow": sl}
            lines = {"fast": cache[fa], "slow": cache[sl], "trend": trend, "rsi": rs}
            st = simulate(candles, lines, s, k, start, interval, detail=False)["stats"]
            rows.append({"fast": fa, "slow": sl, **{key: r2(st[key]) for key in
                         ("return_pct", "max_dd_pct", "win_rate", "sharpe", "fees")},
                         "round_trips": st["round_trips"]})
    rows.sort(key=lambda r: r["return_pct"], reverse=True)
    return {"rows": rows, "bh_return_pct": r2(bh["return_pct"]), "symbol": symbol,
            "interval": interval, "candles": len(candles) - start}


# ==========================================================================
# Live paper trading
# ==========================================================================

def fmt_t(t):
    return time.strftime("%d %b %H:%M", time.localtime(t))


class LiveBot:
    def __init__(self, src, demo):
        self.src, self.demo = src, demo
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.state_file = HERE / ("paper_state_demo.json" if demo else "paper_state.json")
        self.settings = {"symbol": "BTCUSDT", "interval": "5m", **DEFAULT_COSTS,
                         "poll": 2 if demo else 10, "cash": 10_000.0, **DEFAULT_STRATEGY}
        self.candles, self.connected, self.error = [], False, ""
        self.last_poll = self.next_poll = 0.0
        self.paused = False
        self.acct, self.trades, self.activity, self.equity_hist = None, [], [], []
        self.last_eval_t, self.last_cross, self.strat = None, None, None
        self.waiting = []
        self._load()
        self.log("INFO", f"Bot started with {self.src.label.lower()}.")

    # ---- persistence ------------------------------------------------------
    def _load(self):
        if self.demo or not self.state_file.exists():
            return
        try:
            d = json.loads(self.state_file.read_text())
            self.settings.update(d.get("settings", {}))
            self.settings["shorts"] = False
            self.acct = d.get("acct")
            self.trades = d.get("trades", [])
            self.activity = d.get("activity", [])
            self.equity_hist = d.get("equity_hist", [])
            self.paused = d.get("paused", False)
            self.last_cross = d.get("last_cross")
            if self.acct:
                Book(self.acct, self.costs())          # upgrades accounts saved by older versions
            if d.get("strat"):
                self.strat = make_strategy(self.strategy_params(), d["strat"])
        except Exception as e:
            print("Could not read saved state:", e)

    def _save(self):
        if self.demo:
            return
        self.state_file.write_text(json.dumps({
            "settings": self.settings, "acct": self.acct, "trades": self.trades[-1000:],
            "activity": self.activity[-300:], "equity_hist": self.equity_hist[-5000:],
            "paused": self.paused, "last_cross": self.last_cross,
            "strat": self.strat.state() if self.strat else None}))

    def log(self, kind, msg):
        self.activity.append({"t": time.time(), "kind": kind, "msg": msg})
        self.activity = self.activity[-300:]
        print(f"[{kind}] {msg}")

    @property
    def base(self):
        return base_asset(self.settings["symbol"])

    def strategy_params(self):
        return {**{k: self.settings.get(k, v) for k, v in DEFAULT_STRATEGY.items()}, "shorts": False}

    def costs(self):
        return costs({}, {**self.settings, "cash": self.settings["cash"]})

    def book(self):
        return Book(self.acct, self.costs())

    # ---- account ----------------------------------------------------------
    def _new_account(self, price):
        st, k = self.settings, self.costs()
        self.acct = {**Book.new(st["cash"]), "start_cash": st["cash"], "started": time.time(),
                     "bh_btc": st["cash"] * (1 - k["fee"]) / (price * (1 + k["slip"]))}
        self.trades, self.equity_hist, self.last_cross = [], [], None
        if self.strat:
            self.strat.closed()
            self.strat.reset_signal()

    def _equity(self, price):
        return self.book().equity(price)

    def _enter(self, side, price, t, r):
        book = self.book()
        self.strat.fill_costs = {"taker": book.k["fee"], "slip": book.k["slip"]}
        plan = self.strat.plan(book.entry_price(price, side), side, r)
        if plan is None:
            self.log("SIGNAL", f"Entry skipped: {self.strat.last_skip or 'price is already beyond the stop'}.")
            return None
        tr = book.open(side, price, t, r["reason"], plan["stop"], plan["target"], self.strategy_params(), plan.get("info"))
        self.strat.opened(tr["price"], side)
        self.trades.append(tr)
        return tr

    def _exit(self, raw, t, reason, limit=False):
        tr = self.book().close(raw, t, reason, limit)
        self.strat.closed()
        self.trades.append(tr)
        return tr

    def _on_closed(self, closed, price, fill_t, first):
        p = self.strategy_params()
        v = values_at(strategy_lines(closed, p), -1)
        bar = closed[-1]
        if self.strat is None or (first and self.strat.needs_prime()):
            self.strat = self.strat or make_strategy(p)
            self.strat.on_close(v, bar, self.book().side)   # prime only: never act on a stale signal
            self.strat.reset_signal()
            return
        r = self.strat.on_close(v, bar, self.book().side)
        self.waiting = r["blocked"]
        if p["kind"] == "fractal":
            self._on_fractal(r, p, price, fill_t)
        elif p["kind"] == "cross":
            self._on_cross(r, p, price, fill_t)
        else:
            self._on_generic(r, p, price, fill_t)
        if r["event"] or r["action"]:
            self._save()

    def _on_cross(self, r, p, price, fill_t):
        F, S = ma_name(p, "fast"), ma_name(p, "slow")
        head = ""
        if r["event"] == "up":
            head = f"Golden cross: {F} crossed above {S}."
            self.last_cross = {"kind": "golden", "t": fill_t}
        elif r["event"] == "down":
            head = f"Death cross: {F} crossed below {S}."
            self.last_cross = {"kind": "death", "t": fill_t}
        if r["action"] == "BUY" and self.paused:
            self.log("CROSS", (head + " " if head else "") + "Entry signal skipped: trading is paused.")
        elif r["action"] == "BUY":
            tr = self._enter(1, price, fill_t, r)
            if tr:
                self.log("TRADE", f"{head or 'Entry filters passed.'} BUY {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f}")
                if self.last_cross and r["event"]:
                    self.last_cross.update(side="BUY", qty=tr["qty"], price=tr["price"])
        elif r["action"] == "SELL":
            tr = self._exit(price, fill_t, r["reason"])
            self.log("TRADE", f"{head} SELL {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f}")
            if self.last_cross:
                self.last_cross.update(side="SELL", qty=tr["qty"], price=tr["price"])
        elif r["event"] == "up" and r["blocked"]:
            self.log("CROSS", f"{head} Waiting: " + ", ".join(r["blocked"]) + ".")
        elif r["event"] == "up":
            self.log("CROSS", f"{head} Not traded: already holding {self.base}.")
        elif r["event"] == "down":
            self.log("CROSS", f"{head} Not traded: no {self.base} to sell.")

    def _on_fractal(self, r, p, price, fill_t):
        if r["action"] == "BUY":
            s = r["setup"]
            head = (f"Bullish fractal at {fmt_t(s['pivot_t'])} (low ${s['x']:,.2f}) after a pullback to "
                    f"EMA {p['ema2'] if s['deep'] else p['ema1']}.")
            self.last_cross = {"kind": "fractal", "t": s["pivot_t"]}
            if self.paused:
                self.log("SIGNAL", head + " Entry skipped: trading is paused.")
                return
            tr = self._enter(1, price, fill_t, r)
            if tr:
                self.last_cross.update(side="BUY", qty=tr["qty"], price=tr["price"])
                self.log("TRADE", f"{head} BUY {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f} · stop ${tr['stop']:,.2f}"
                                  f" · target ${tr['target']:,.2f}" + (" · size capped at 1x equity" if tr["clipped"] else ""))
        elif r["action"] == "EXIT":
            tr = self._exit(price, fill_t, r["reason"])
            self.log("TRADE", f"EMA order broke. SELL {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f} ({tr['r']:+.2f} R)")

    def _on_generic(self, r, p, price, fill_t):
        """Strategies added through the registry (long only in live)."""
        name = STRATEGIES[p["kind"]].label
        if r["action"] == "BUY":
            self.last_cross = {"kind": p["kind"], "t": fill_t}
            if self.paused:
                self.log("SIGNAL", f"{name}: entry signal skipped, trading is paused.")
                return
            tr = self._enter(1, price, fill_t, r)
            if tr:
                lv = (f" · stop ${tr['stop']:,.2f}" if tr["stop"] is not None else "") + \
                     (f" · target ${tr['target']:,.2f}" if tr["target"] is not None else "")
                self.log("TRADE", f"{name}: {r['reason'] or 'entry'}. BUY {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f}{lv}")
        elif r["action"] in ("SELL", "EXIT") and self.book().side:
            tr = self._exit(price, fill_t, r["reason"] or "exit signal")
            self.log("TRADE", f"{name}: {tr['reason']}. SELL {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f}")

    def _check_order(self, price, t):
        """A working entry order of the strategy (e.g. a buy stop), checked on every poll while flat."""
        if not self.strat or not self.acct or self.book().side or self.paused:
            return
        fill = self.strat.order_tick(price, t)
        if fill:
            raw, side, act = fill
            tr = self._enter(side, raw, t, act)
            if tr:
                self.log("TRADE", f"{act['reason']}: BUY {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f} · stop ${tr['stop']:,.2f}"
                                  f" · target ${tr['target']:,.2f}")
            self._save()

    def _check_exits(self, price, t):
        book = self.book() if self.acct else None
        if not self.strat or not book or not book.side:
            return
        info = book.pos.get("info") or {}
        be_before = info.get("be_t")
        hit = self.strat.exit_tick(book.pos, price, t)
        if not hit and info.get("be_t") != be_before:
            self.log("TRADE", f"Break-even trigger reached: stop moved to ${info['be_stop']:,.2f}.")
            self._save()
        if hit:
            raw, reason, limit = hit
            tr = self._exit(raw, t, reason, limit)
            what = f"Target hit (limit at ${raw:,.2f})" if limit else f"{reason.capitalize()} hit"
            rr = f" ({tr['r']:+.2f} R)" if tr["r"] is not None else ""
            self.log("TRADE", f"{what}. SELL {tr['qty']:.6f} {self.base} at ${tr['price']:,.2f}{rr}")
            self._save()

    # ---- loop -------------------------------------------------------------
    def poll(self):
        st = self.settings
        need = max(warmup_bars(self.strategy_params()) + 50, 300)
        cs = self.src.recent(st["symbol"], st["interval"], min(need, 1000))
        with self.lock:
            self.candles = cs
            if not self.connected:
                self.log("INFO", f"Connected to {self.src.label.lower()}.")
            self.connected, self.error = True, ""
            price = cs[-1]["c"]
            if self.acct is None:
                self._new_account(price)
                self.log("INFO", f"Paper account opened with ${st['cash']:,.2f}.")
                self._save()
            if self.acct.get("bh_btc") is None:            # symbol switched: buy & hold from now, on the new coin
                k = self.costs()
                self.acct["bh_btc"] = self._equity(price) * (1 - k["fee"]) / (price * (1 + k["slip"]))
            self._check_exits(price, cs[-1]["t"])
            self._check_order(price, cs[-1]["t"])
            closed = [c for c in cs if c["closed"]]
            if closed and closed[-1]["t"] != self.last_eval_t:
                first = self.last_eval_t is None
                self.last_eval_t = closed[-1]["t"]
                self._on_closed(closed, price, cs[-1]["t"], first)
                c = closed[-1]["c"]
                self.equity_hist.append({"t": closed[-1]["t"], "bot": self._equity(c),
                                         "bh": self.acct["bh_btc"] * c})
                self.equity_hist = self.equity_hist[-5000:]
                if len(self.equity_hist) % 12 == 0:
                    self._save()

    def run(self):
        backoff = 0
        while True:
            self.last_poll = time.time()
            try:
                self.poll()
                backoff = 0
            except Exception as e:
                msg = f"{type(e).__name__}: {e}"
                if isinstance(e, urllib.error.HTTPError) and e.code in (418, 429):
                    msg = f"Rate limited by the exchange (HTTP {e.code}). Waiting before retrying."
                with self.lock:
                    if msg != self.error:
                        self.log("ERROR", msg)
                    self.connected, self.error = False, msg
                backoff = min(backoff * 2 or 5, 300)
            wait = self.settings["poll"] + backoff
            self.next_poll = time.time() + wait
            self.wake.wait(wait)
            self.wake.clear()

    # ---- commands from the dashboard ----------------------------------------
    def set_paused(self, paused):
        with self.lock:
            self.paused = bool(paused)
            self.log("INFO", "Trading paused. No new buys; exits and stops still run." if self.paused else "Trading resumed.")
            self._save()

    def reset(self, cash=None):
        with self.lock:
            if cash:
                self.settings["cash"] = float(cash)
            price = self.candles[-1]["c"] if self.candles else None
            if price is None:
                self.acct = None
            else:
                self._new_account(price)
            self.log("INFO", f"Paper account reset with ${self.settings['cash']:,.2f}.")
            self._save()

    def update_settings(self, p):
        with self.lock:
            new = dict(self.settings)
            new.update(parse_strategy(p, self.strategy_params(), allow_shorts=False))
            if "poll" in p:
                new["poll"] = int(p["poll"])
            for k in ("fee", "fee_maker", "slippage"):
                if k in p:
                    new[k] = float(p[k])
            costs({}, {**new, "cash": new["cash"]})        # validates fees
            if "interval" in p:
                new["interval"] = p["interval"]
            if "symbol" in p:
                new["symbol"] = str(p["symbol"]).upper().strip()
            if new["interval"] not in INTERVALS:
                raise ValueError("Unknown interval.")
            if new["poll"] < (1 if self.demo else 5):
                raise ValueError("Price check interval is too short (min 5 s).")
            holding = bool(self.acct and self.acct.get("pos"))
            if new["symbol"] != self.settings["symbol"] and holding:
                raise ValueError("Sell or reset before switching the symbol.")
            if new["kind"] != self.settings["kind"] and holding:
                raise ValueError("Close the position (or reset) before switching the strategy.")
            changed = [k for k in new if new[k] != self.settings.get(k)]
            market = new["interval"] != self.settings["interval"] or new["symbol"] != self.settings["symbol"]
            strat_changed = any(k in DEFAULT_STRATEGY for k in changed)
            if market:
                self.candles, self.last_eval_t = [], None
            if new["symbol"] != self.settings["symbol"] and self.acct:
                self.acct["bh_btc"] = None                 # buy & hold is re-based on the new coin at the next price
                self.equity_hist = []
            self.settings = new
            if market or strat_changed:
                old = self.strat.state() if self.strat else {}
                self.strat = make_strategy(self.strategy_params(), {"entry": old.get("entry"), "peak": old.get("peak")})
                self.last_eval_t = None
            if changed:
                self.log("INFO", "Settings changed: " + ", ".join(f"{k}={new[k]}" for k in changed) + ".")
            self._save()
        self.wake.set()

    # ---- dashboard snapshot -----------------------------------------------
    def snapshot(self):
        with self.lock:
            st, cs = self.settings, self.candles
            out = {"settings": st, "source": self.src.label, "demo": self.demo,
                   "connected": self.connected, "error": self.error, "paused": self.paused,
                   "last_poll": self.last_poll, "next_poll": self.next_poll, "now": time.time(),
                   "activity": self.activity[-80:][::-1], "trades": self.trades[-200:],
                   "last_cross": self.last_cross}
            if not cs or not self.acct:
                out["ready"] = False
                return out
            closes = [c["c"] for c in cs]
            p = self.strategy_params()
            lines = strategy_lines(cs, p)
            price = closes[-1]
            book = self.book()
            a, pos = self.acct, book.pos
            eq = book.equity(price)
            bh = a["bh_btc"] * price
            step = INTERVALS[st["interval"]]
            last_closed = len(cs) - 2
            v = values_at(lines, last_closed)
            strat = self.strat or make_strategy(p)
            stop_lvl, stop_kind, target = strat.exit_levels(pos) if pos else (None, None, None)
            info = {"kind": p["kind"], "armed": bool(getattr(strat, "armed", False)),
                    "blockers": strat.blockers(v, closes[last_closed]), "stop": stop_lvl, "stop_kind": stop_kind,
                    "target": target, "rsi": lines["rsi"][last_closed],
                    "trend": lines["trend"][last_closed] if lines["trend"] else None}
            if p["kind"] == "fractal":
                lf_i = next((i for i in range(last_closed, -1, -1) if lines["bull"][i]), None)
                lf = None
                if lf_i is not None:
                    s, why = strat.setup(1, values_at(lines, lf_i), closes[lf_i])
                    f = lines["bull"][lf_i]
                    lf = {"t": f["t"], "x": f["x"], "ok": s is not None, "why": why, "confirmed_t": cs[lf_i]["t"]}
                info.update(e=[v["e1"], v["e2"], v["e3"]], ribbon=strat.trend(v), last_fractal=lf)
            out.update({
                "ready": True, "price": price, "base": self.base, "price_dp": price_dp(price),
                "candles": [[c["t"], c["o"], c["h"], c["l"], c["c"]] for c in cs],
                "mas": chart_mas(p, lines),
                "ind": chart_indicators(closes, lines),
                "candle_closes_at": self.next_poll if self.demo else cs[-1]["t"] + step,
                "account": {**a, "equity": eq, "pnl": eq - a["start_cash"],
                            "pnl_pct": (eq / a["start_cash"] - 1) * 100,
                            "open_pnl": (eq - pos["cash0"]) if pos else 0.0,
                            "avg_cost": pos["entry"] if pos else None},
                "bh_equity": bh,
                "closed_trades": sum(1 for t in self.trades if t["side"] in ("SELL", "COVER")),
                "equity_hist": self.equity_hist[-3000:] + [{"t": cs[-1]["t"], "bot": eq, "bh": bh}],
                "strat": info,
            })
            return out


# ==========================================================================
# Web server
# ==========================================================================

def make_handler(src, bot):
    page_path = HERE / "dashboard.html"

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            if not isinstance(body, bytes):
                body = json.dumps(body, separators=(",", ":")).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def do_GET(self):
            if self.path in ("/", "/index.html"):
                self._send(200, page_path.read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self._send(200, bot.snapshot())
            elif self.path == "/api/strategies":
                self._send(200, strategy_registry())
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            try:
                p = self._body()
                if self.path == "/api/backtest":
                    self._send(200, run_backtest(src, p))
                elif self.path == "/api/sweep":
                    self._send(200, run_sweep(src, p))
                elif self.path == "/api/forex/backtest":
                    import forex                    # separate module, backtest only
                    self._send(200, forex.run_forex_backtest(src, p))
                elif self.path == "/api/futures/backtest":
                    import futures                  # separate module; spot code does not depend on it
                    self._send(200, futures.run_futures_backtest(src, p))
                elif self.path == "/api/pause":
                    bot.set_paused(p.get("paused"))
                    self._send(200, {"ok": True})
                elif self.path == "/api/reset":
                    bot.reset(p.get("cash"))
                    self._send(200, {"ok": True})
                elif self.path == "/api/settings":
                    bot.update_settings(p)
                    self._send(200, {"ok": True})
                else:
                    self._send(404, {"error": "not found"})
            except ValueError as e:
                self._send(400, {"error": str(e)})
            except urllib.error.HTTPError as e:
                self._send(502, {"error": f"Exchange returned HTTP {e.code}. Try again in a minute."})
            except Exception as e:
                self._send(502, {"error": f"{type(e).__name__}: {e}"})

    return H


def main():
    ap = argparse.ArgumentParser(description="Strategy backtester + paper trading bot")
    ap.add_argument("--demo", action="store_true", help="simulated prices, no internet needed")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()

    src = Demo() if a.demo else Binance()
    bot = LiveBot(src, a.demo)
    threading.Thread(target=bot.run, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(src, bot))
    print(f"SMA Crossover Bot - {src.label}, paper trading only")
    print(f"Dashboard: http://localhost:{a.port}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
