"""
Forex backtest (EUR/USD and other USD-quoted majors): a separate execution layer on top
of app.py. BACKTEST ONLY: nothing here places or simulates live orders.

The strategies are the same classes the spot and futures backtesters use
(app.STRATEGIES); only prices, execution and costs differ:

  prices     Dukascopy BID candles, read straight from the public datafeed
             (datafeed.dukascopy.com, the same .bi5 files the npm package dukascopy-node
             downloads; LZMA + 24-byte records, decoded with the standard library).
             Monthly 1h files are cached in data/dukascopy/<SYMBOL>/h1_<YYYY-MM>.json;
             4h = UTC-aligned 1h aggregates, 1d = New York close (17:00 New York).
             Zero-volume (weekend / holiday) candles are dropped, so there are no candles
             from Friday ~22:00 to Sunday ~22:00 UTC.
             Fallback if Dukascopy cannot be reached: Binance EURUSDT, clearly labelled as a
             crypto pair, not real forex.
  bid / ask  ask = bid + a fixed spread (pips). Longs buy at the ask and sell at the bid;
             shorts sell at the bid and buy back at the ask. A long's stop / target are
             checked on bid prices, a short's on ask prices.
  costs      spread (default 0.8 pip), optional commission per 100k lot per side (USD),
             optional swap per night in pips (long / short; > 0 = paid). One swap per New
             York day boundary crossed while in a trade (no triple Wednesday).
  gaps       a stop or target the market opens beyond (e.g. after a weekend) fills at the
             open: the stop at a worse price, the target at a better one.
  leverage   max 30:1 (ESMA retail limit), positions capped at equity x leverage.
             Risk sizing: units = equity x risk % / stop distance (= risk per pip x pips).
  results    R, %, and pips (net = after the spread, gross = bid to bid).
"""

import datetime as dt
import json
import lzma
import struct
import time
import urllib.error
import urllib.request

import app

PAIRS = {"EURUSD": {"point": 1e5, "pip": 0.0001}, "GBPUSD": {"point": 1e5, "pip": 0.0001},
         "AUDUSD": {"point": 1e5, "pip": 0.0001}, "NZDUSD": {"point": 1e5, "pip": 0.0001}}
FX_INTERVALS = ("1h", "4h", "1d")
DEFAULT_FOREX = {"spread": 0.8, "commission": 0.0, "swap_long": 0.0, "swap_short": 0.0, "leverage": 30, "shorts": True}
DUKA = "https://datafeed.dukascopy.com/datafeed"


# ==========================================================================
# Data
# ==========================================================================

def us_dst(t):
    """True if New York is on daylight time at unix time t (2nd Sunday of March 07:00 UTC
    to 1st Sunday of November 06:00 UTC)."""
    y = dt.datetime.fromtimestamp(t, dt.timezone.utc).year

    def sunday(month, nth):
        d = dt.datetime(y, month, 1, tzinfo=dt.timezone.utc)
        d += dt.timedelta(days=(6 - d.weekday()) % 7 + 7 * (nth - 1))
        return d.timestamp()
    return sunday(3, 2) + 7 * 3600 <= t < sunday(11, 1) + 6 * 3600


def ny_day(t):
    """Trading day (New York 17:00 close) a unix time belongs to."""
    close_utc = 21 if us_dst(t) else 22
    return int((t - close_utc * 3600) // 86400)


class Dukascopy:
    name, label = "dukascopy", "Dukascopy bid candles (forex)"
    own_cache = True                 # app.load_history leaves caching to this class

    def _get(self, url):
        wait = 2.0
        for attempt in range(25):    # the datafeed answers 503 / drops connections when asked too fast
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (backtest)"})
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return b""
                last = e
            except Exception as e:
                last = e
            time.sleep(wait)
            wait = min(wait * 1.6, 45)
        raise ValueError(f"Dukascopy did not answer ({type(last).__name__}: {last}).")

    def month_h1(self, symbol, y, m):
        """All non-flat 1h BID candles of one month (m = 1..12), cached once the month is over."""
        spec = PAIRS[symbol]
        d = app.DATA_DIR / "dukascopy" / symbol
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"h1_{y}-{m:02d}.json"
        if f.exists():
            return json.loads(f.read_text())
        start = int(dt.datetime(y, m, 1, tzinfo=dt.timezone.utc).timestamp())
        nxt = int(dt.datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=dt.timezone.utc).timestamp())
        if start > time.time():
            return []
        raw = self._get(f"{DUKA}/{symbol}/{y}/{m - 1:02d}/BID_candles_hour_1.bi5")
        out = []
        if raw:
            data = lzma.decompress(raw)
            for k in range(len(data) // 24):
                t, o, c, l, h, v = struct.unpack(">5if", data[k * 24:(k + 1) * 24])
                if v > 0:            # flat zero-volume candles = market closed (weekend / holiday)
                    p = spec["point"]
                    out.append({"t": start + t, "o": o / p, "h": h / p, "l": l / p, "c": c / p, "closed": True})
        if nxt < time.time() - 3 * 3600:                 # finished month: cache for good
            f.write_text(json.dumps(out, separators=(",", ":")))
        time.sleep(1.5)                                  # be gentle: the feed throttles bursts
        return out

    def history(self, symbol, interval, start_ms, end_ms):
        symbol = symbol.upper()
        if symbol not in PAIRS:
            raise ValueError(f"Forex symbol must be one of {', '.join(PAIRS)} (USD-quoted pairs).")
        if interval not in FX_INTERVALS:
            raise ValueError("Forex candles: 1h, 4h or 1d.")
        a, b = dt.datetime.fromtimestamp(start_ms / 1000, dt.timezone.utc), dt.datetime.fromtimestamp(end_ms / 1000, dt.timezone.utc)
        h1, y, m = [], a.year, a.month
        while (y, m) <= (b.year, b.month):
            h1 += self.month_h1(symbol, y, m)
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        lo, hi = start_ms / 1000, end_ms / 1000
        h1 = [c for c in h1 if lo <= c["t"] < hi]
        if interval == "1h":
            return h1
        groups = {}
        for c in h1:
            if interval == "4h":
                key, t0 = c["t"] // 14400, c["t"] // 14400 * 14400
            else:
                key = ny_day(c["t"])
                t0 = key * 86400 + (21 if us_dst(c["t"]) else 22) * 3600
            g = groups.get(key)
            if g is None:
                groups[key] = {"t": t0, "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"], "closed": True}
            else:
                g["h"], g["l"], g["c"] = max(g["h"], c["h"]), min(g["l"], c["l"]), c["c"]
        return [groups[k] for k in sorted(groups)]


# ==========================================================================
# Parameters
# ==========================================================================

def parse_forex(p, symbol):
    g = lambda key: p[key] if p.get(key) not in (None, "") else DEFAULT_FOREX[key]
    pip = PAIRS.get(symbol, {"pip": 0.0001})["pip"]
    k = {"spread_pips": float(g("spread")), "comm": float(g("commission")), "swap_l": float(g("swap_long")),
         "swap_s": float(g("swap_short")), "lev": float(g("leverage")), "shorts": app._bool(g("shorts")),
         "cash": float(p["cash"]) if p.get("cash") not in (None, "") else 10_000.0, "pip": pip}
    k["spread"] = k["spread_pips"] * pip
    if not 1 <= k["lev"] <= 30:
        raise ValueError("Leverage must be 1:1 to 30:1 (ESMA retail limit).")
    if not 0 <= k["spread_pips"] <= 50 or k["comm"] < 0:
        raise ValueError("Spread must be 0 to 50 pips and commission at least 0.")
    if k["cash"] <= 0:
        raise ValueError("Start cash must be above 0.")
    return k


# ==========================================================================
# Execution
# ==========================================================================

class FxBook:
    """Cash account in USD, one position. Prices passed in are the actual fill prices
    (ask for buying, bid for selling); the spread is booked as 'slip' for the statistics."""

    def __init__(self, k):
        self.k, self.cash, self.pos = k, k["cash"], None
        self.fees = self.slip = self.swap = 0.0

    @property
    def side(self):
        return self.pos["side"] if self.pos else 0

    def entry_price(self, raw, side):
        return raw                                        # the spread is already in the raw (ask) price

    def equity(self, bid_close):
        q = self.pos
        if not q:
            return self.cash
        mark = bid_close if q["side"] > 0 else bid_close + self.k["spread"]
        return self.cash + q["side"] * q["qty"] * (mark - q["entry"])

    def open(self, side, px, t, reason, stop, target, p, info=None, bid_now=None):
        k, eq = self.k, self.cash
        qty, clipped = None, False
        if p.get("sizing") in ("risk", "risk_fixed") and stop is not None:
            base = k["cash"] if p["sizing"] == "risk_fixed" else eq
            qty = base * p["risk_pct"] / 100 / abs(px - stop)
            if qty * px > eq * k["lev"]:
                qty, clipped = None, True
        if qty is None:
            qty = eq * k["lev"] / px                      # all-in = equity x leverage
        comm = k["comm"] * qty / 100_000
        spread_cost = qty * k["spread"] if side > 0 else 0.0
        self.cash -= comm
        self.fees += comm
        self.slip += spread_cost
        self.pos = {"side": side, "qty": qty, "entry": px, "raw": px, "t": t, "stop": stop, "target": target,
                    "risk": qty * abs(px - stop) if stop is not None else None, "cash0": eq, "swap": 0.0,
                    "bid_entry": px - k["spread"] if side > 0 else px, "info": dict(info) if info else None,
                    "tight": stop is not None and abs(px - stop) < 2 * k["spread"]}
        return {"t": t, "side": "BUY" if side > 0 else "SHORT", "price": px, "qty": qty, "fee": comm, "slip": spread_cost,
                "equity": eq, "reason": reason, "stop": stop, "target": target, "clipped": clipped,
                "lev": qty * px / eq, "stop_pips": abs(px - stop) / k["pip"] if stop is not None else None, **(info or {})}

    def pay_swap(self):
        q, k = self.pos, self.k
        amt = q["qty"] * k["pip"] * (k["swap_l"] if q["side"] > 0 else k["swap_s"])
        self.cash -= amt
        q["swap"] += amt
        self.swap += amt

    def close(self, px, t, reason, limit=False):
        q, k = self.pos, self.k
        self.pos = None
        comm = k["comm"] * q["qty"] / 100_000
        spread_cost = q["qty"] * k["spread"] if q["side"] < 0 else 0.0
        self.cash += q["side"] * q["qty"] * (px - q["entry"]) - comm
        self.fees += comm
        self.slip += spread_cost
        pnl = self.cash - q["cash0"]
        bid_exit = px if q["side"] > 0 else px - k["spread"]
        d = abs(q["entry"] - q["stop"]) if q["stop"] is not None else None
        r = pnl / q["risk"] if q["risk"] else None
        r_gross = q["side"] * (bid_exit - q["bid_entry"]) / d if d else None
        return {"t": t, "side": "SELL" if q["side"] > 0 else "COVER", "price": px, "qty": q["qty"], "fee": comm,
                "slip": spread_cost, "equity": self.cash, "pnl": pnl, "pnl_pct": pnl / q["cash0"] * 100, "r": r,
                "r_gross": r_gross, "reason": reason, "entry_t": q["t"], "tight": q["tight"], "risk": q["risk"],
                "funding": q["swap"], "pips": q["side"] * (px - q["entry"]) / k["pip"],
                "pips_gross": q["side"] * (bid_exit - q["bid_entry"]) / k["pip"], "stop": q["stop"], "target": q["target"],
                **(q.get("info") or {})}


def ask_candle(c, sp):
    return {"t": c["t"], "o": c["o"] + sp, "h": c["h"] + sp, "l": c["l"] + sp, "c": c["c"] + sp}


def simulate_forex(candles, lines, p, k, start, interval, detail=True):
    """Same bar loop as the other engines: signal on bar i's close -> fill at bar i+1's
    open (ask for buys, bid for sells); working orders and exits inside the candle."""
    cls = app.STRATEGIES[p["kind"]]
    strat = app.make_strategy(p, shorts=bool(k["shorts"] and cls.short_rules))
    sp = k["spread"]
    ref = candles[start]["c"]
    # round trip = spread + 2 commissions, as a fraction of the price (min-stop filters of the strategies)
    strat.fill_costs = {"taker": sp / ref / 2 + k["comm"] / 100_000 / ref, "slip": 0.0}
    book = FxBook(k)
    trades, equity, rets, signals = [], [], [], []
    peak_eq = prev_eq = k["cash"]
    mdd, bars_in, skipped, pending, last_day = 0.0, 0, 0, None, None
    n = len(candles)
    if start > 0:
        strat.on_close(app.values_at(lines, start - 1), candles[start - 1], 0)
        strat.reset_signal()

    def fill_at_open(c, d):
        return c["o"] + sp if d > 0 else c["o"]

    for i in range(start, n):
        c = candles[i]
        day = ny_day(c["t"])
        if book.pos and last_day is not None and day != last_day:
            book.pay_swap()
        last_day = day
        if pending:
            act, pending = pending, None
            if act["action"] in ("BUY", "SHORT"):
                d = 1 if act["action"] == "BUY" else -1
                if book.side == -d:                                          # reversal: close first
                    trades.append(book.close(c["o"] if book.side > 0 else c["o"] + sp, c["t"], act["reason"]))
                    strat.closed()
                if book.side == 0:
                    px = fill_at_open(c, d)
                    plan = strat.plan(px, d, act)
                    if plan is None:
                        skipped += 1
                    else:
                        trades.append(book.open(d, px, c["t"], act["reason"], plan["stop"], plan["target"], p, plan.get("info")))
                        strat.opened(px, d)
                        if act.get("mark"):
                            act["mark"]["taken"] = True
            elif act["action"] in ("SELL", "EXIT") and book.side:
                trades.append(book.close(c["o"] if book.side > 0 else c["o"] + sp, c["t"], act["reason"]))
                strat.closed()
        if book.side == 0:
            fill = strat.order_bar(c)                    # triggered on bid prices; a buy fills at that price + spread
            if fill:
                raw, d, act = fill
                px = raw + sp if d > 0 else raw
                plan = strat.plan(px, d, act)
                if plan is None:
                    skipped += 1
                else:
                    trades.append(book.open(d, px, c["t"], act["reason"], plan["stop"], plan["target"], p, plan.get("info")))
                    strat.opened(px, d)
        if book.pos:
            q = book.pos
            cand = c if q["side"] > 0 else ask_candle(c, sp)
            hit = strat.exit_bar(q, cand)
            if hit:
                px, reason, limit = hit
                if reason == "target" and q["side"] * (cand["o"] - q["target"]) > 0:
                    px = cand["o"]                                           # gapped through the target: fill at the open
                trades.append(book.close(px, c["t"], reason, limit))
                strat.closed()
        eq = book.equity(c["c"])
        if book.pos:
            bars_in += 1
        peak_eq = max(peak_eq, eq)
        mdd = max(mdd, 1 - eq / peak_eq) if peak_eq > 0 else 1.0
        rets.append(eq / prev_eq - 1 if prev_eq else 0.0)
        prev_eq = eq
        equity.append(eq)
        r = strat.on_close(app.values_at(lines, i), c, book.side)
        if detail:
            for s in r["setups"]:
                rec = {"t": c["t"], "pivot_t": s["pivot_t"], "side": s["side"], "taken": False, "label": s.get("label")}
                signals.append(rec)
                if s is r.get("setup"):
                    r["mark"] = rec
        if r["action"]:
            pending = r

    final = book.equity(candles[-1]["c"])
    mean = sum(rets) / len(rets) if rets else 0
    sd = (sum((x - mean) ** 2 for x in rets) / len(rets)) ** 0.5 if rets else 0
    days = max((candles[-1]["t"] - candles[start]["t"]) / 86400, 1)
    exits = [t for t in trades if t["side"] in ("SELL", "COVER")]
    base = app.trade_stats(trades)

    def pip_stats(xs):
        return {"trades": len(xs), "pips": sum(t["pips"] for t in xs), "pips_gross": sum(t["pips_gross"] for t in xs),
                "avg_pips": (sum(t["pips"] for t in xs) / len(xs)) if xs else None}
    stats = {
        "final": final, "return_pct": (final / k["cash"] - 1) * 100, "max_dd_pct": mdd * 100,
        "fees": book.fees, "slippage": book.slip, "funding": book.swap, "costs": book.fees + book.slip + book.swap,
        "exposure_pct": bars_in / max(n - start, 1) * 100,
        "sharpe": (mean / sd * (len(rets) / days * 365) ** 0.5) if sd > 0 else None,
        "open_position": book.side != 0, "skipped": skipped, "skip_reasons": dict(getattr(strat, "skips", {})),
        "liquidations": 0, **base,
        "trades_per_month": len(exits) / (days / 30.4375), "trades_per_day": len(exits) / days,
        "orders": dict(getattr(strat, "order_stats", {}) or {}) or None,
        "pips": pip_stats(exits), "pips_long": pip_stats([t for t in exits if t["side"] == "SELL"]),
        "pips_short": pip_stats([t for t in exits if t["side"] == "COVER"]),
    }
    stats["ret_to_dd"] = stats["return_pct"] / stats["max_dd_pct"] if stats["max_dd_pct"] > 0 else None
    return {"stats": stats, "trades": trades, "equity": equity, "signals": signals, "orders": list(getattr(strat, "order_log", []))}


def yearly(candles, start, equity, trades, cash):
    """Per calendar year (UTC): trades closed in it, win rate, expectancy, pips, equity change."""
    out, eq_start, cur = [], cash, None
    by_year = {}
    for t in trades:
        if t["side"] in ("SELL", "COVER"):
            by_year.setdefault(dt.datetime.fromtimestamp(t["t"], dt.timezone.utc).year, []).append(t)
    last_eq = {}
    for c, e in zip(candles[start:], equity):
        last_eq[dt.datetime.fromtimestamp(c["t"], dt.timezone.utc).year] = e
    for y in sorted(last_eq):
        xs = by_year.get(y, [])
        rs = [t["r"] for t in xs if t["r"] is not None]
        rg = [t["r_gross"] for t in xs if t["r_gross"] is not None]
        w = sum(1 for t in xs if t["pnl"] > 0)
        out.append({"year": y, "trades": len(xs), "wins": w, "losses": len(xs) - w,
                    "win_rate": w / len(xs) * 100 if xs else None,
                    "exp_gross_r": sum(rg) / len(rg) if rg else None, "exp_net_r": sum(rs) / len(rs) if rs else None,
                    "pips": sum(t["pips"] for t in xs), "return_pct": (last_eq[y] / eq_start - 1) * 100})
        eq_start = last_eq[y]
    return out


def _round(d, digits=3):
    if isinstance(d, dict):
        return {k: _round(v, digits) for k, v in d.items()}
    if isinstance(d, list):
        return [_round(v, digits) for v in d]
    return round(d, digits) if isinstance(d, float) else d


def run_forex_backtest(src, p):
    symbol = str(p.get("symbol", "EURUSD")).upper().strip().replace("/", "")
    interval = p.get("interval", "1h")
    if interval not in FX_INTERVALS:
        raise ValueError("Forex candles: 1h, 4h or 1d.")
    k = parse_forex(p, symbol)
    s = app.parse_strategy(p, allow_shorts=True)
    s["shorts"] = bool(k["shorts"] and app.STRATEGIES[s["kind"]].short_rules)
    warm = app.warmup_bars(s)
    fallback = False
    try:
        fsrc = Dukascopy()
        symbol_, interval_, candles, start = app.prepare(fsrc, {**p, "symbol": symbol, "interval": interval}, warm)
        label = f"Dukascopy {symbol} bid candles + {k['spread_pips']:g} pip spread"
    except ValueError as e:
        if symbol != "EURUSD" or "Dukascopy did not answer" not in str(e):
            raise
        fallback = True                       # plan B: a crypto pair that tracks EUR/USD, clearly labelled
        fsrc = app.Binance()
        symbol_, interval_, candles, start = app.prepare(fsrc, {**p, "symbol": "EURUSDT", "interval": interval}, warm)
        label = "Binance EURUSDT — a CRYPTO pair (EUR stablecoin vs USDT), NOT real forex"
    lines = app.strategy_lines(candles, s)
    res = simulate_forex(candles, lines, s, k, start, interval)
    sp = k["spread"]
    units = k["cash"] / (candles[start]["o"] + sp)                 # buy & hold: 1:1 long at the ask
    bh_eq = [units * c["c"] for c in candles[start:]]
    peak, bmdd = k["cash"], 0.0
    for e in bh_eq:
        peak = max(peak, e)
        bmdd = max(bmdd, 1 - e / peak)
    bh = {"final": bh_eq[-1], "return_pct": (bh_eq[-1] / k["cash"] - 1) * 100, "max_dd_pct": bmdd * 100}
    view = candles[start:]
    closes = [c["c"] for c in candles]
    ind = app.chart_indicators(closes, lines)
    cut = lambda a: None if a is None else [None if x is None else round(x, 6) for x in a[start:]]
    return {
        "symbol": symbol, "interval": interval, "strategy": s, "label": app.strategy_label(s), "cash": k["cash"],
        "source": label, "fallback": fallback, "from": view[0]["t"], "to": view[-1]["t"], "n_candles": len(view),
        "forex": {"spread_pips": k["spread_pips"], "commission": k["comm"], "swap_long": k["swap_l"], "swap_short": k["swap_s"],
                  "leverage": k["lev"], "shorts": s["shorts"], "pip": k["pip"]},
        "stats": _round(res["stats"], 4), "bh_stats": app.rnd(bh), "compare": None,
        "yearly": _round(yearly(candles, start, res["equity"], res["trades"], k["cash"])),
        "candles": [[c["t"], round(c["o"], 6), round(c["h"], 6), round(c["l"], 6), round(c["c"], 6)] for c in view],
        "mas": [{**m, "data": cut(m["data"])} for m in app.chart_mas(s, lines)],
        "ind": {key: cut(v) for key, v in ind.items()},
        "equity": [app.r2(x) for x in res["equity"]], "bh": [app.r2(x) for x in bh_eq],
        "trades": [{key: (round(v, 6) if isinstance(v, float) else v) for key, v in t.items()} for t in res["trades"]],
        "signals": [x for x in res["signals"] if x["pivot_t"] >= view[0]["t"]],
        "extra": app.STRATEGIES[s["kind"]].chart(s, lines, candles, start),
        "orders": [o for o in res["orders"] if o["t2"] is None or o["t2"] >= view[0]["t"]],
    }
