"""
Futures (USDT-margined perpetual swap) backtest: a separate execution layer on
top of app.py. BACKTEST ONLY: nothing here places or simulates live orders.

The strategies are the same classes the spot backtester and the live bot use
(app.STRATEGIES); only the way a trade is executed and charged is different:

  prices     Binance USDT-M perpetual klines (public /fapi/v1/klines, no key),
             cached as data/<SYMBOL>.P_<interval>.json (spot candles are untouched)
  leverage   1x-10x, isolated margin. Margin = notional / leverage.
  liquidation  isolated, maintenance margin rate mmr (default 0.5 %):
               long  liq = entry x (1 - 1/lev) / (1 - mmr)   (none at 1x)
               short liq = entry x (1 + 1/lev) / (1 + mmr)
             Checked on every candle BEFORE the stop: if the candle reaches it,
             the position is liquidated and the whole margin is lost.
  fees       taker on market orders (entries, stops, signal exits), maker on the
             take-profit limit; slippage on market orders only
  funding    Binance's public funding history (/fapi/v1/fundingRate), cached as
             data/<SYMBOL>_funding.json. Every 8 h: payment = position value x rate;
             a long pays when the rate is > 0, a short receives it (and vice versa).
  shorts     on/off; used by strategies that have short rules (short_rules = True).
             MA crossover: death cross -> short, golden cross -> cover (and long).
  sizing     all-in (margin = all cash) or risk % per trade (of current equity, or of
             the start cash = no compounding), position capped at equity x leverage.

Simplifications (documented in CLAUDE.md): the liquidation price ignores fees and
funding; funding is paid from the free balance at the first candle open at/after
the funding time, valued at that open; a funding time that coincides with a
candle open is charged before that open's fills.
"""

import json
import time
import urllib.parse

import app

DEFAULT_FUTURES = {"leverage": 1, "fee_taker": 0.05, "fee_maker": 0.02, "slippage": 0.05, "mmr": 0.5,
                   "funding": True, "shorts": True}
FUNDING_MS = 8 * 3600 * 1000
FAPI = "https://fapi.binance.com"


# ==========================================================================
# Data: perpetual candles and funding history
# ==========================================================================

class PerpSource(app.Binance):
    """Binance USDT-M perpetual klines. Symbols carry a '.P' suffix so their
    cache files never mix with spot candles; it is stripped for the API."""
    name, label = "binance-perp", "Binance USDT-M perpetual prices"
    BASES = [FAPI]

    def _get(self, path, params):
        params = {**params, "symbol": str(params["symbol"]).removesuffix(".P")}
        return super()._get(path.replace("/api/v3/", "/fapi/v1/"), params)


def fetch_funding(symbol, start_ms, end_ms):
    out, cur = [], int(start_ms)
    while cur <= end_ms:
        q = urllib.parse.urlencode({"symbol": symbol, "startTime": cur, "endTime": int(end_ms), "limit": 1000})
        try:
            data = app.http_json(f"{FAPI}/fapi/v1/fundingRate?{q}")
        except Exception as e:
            raise ValueError(f"Could not load funding rates from Binance Futures ({type(e).__name__}: {e}). "
                             f"Turn funding off to run without it.")
        if not data:
            break
        out += [{"t": int(r["fundingTime"]), "rate": float(r["fundingRate"])} for r in data]
        if len(data) < 1000:
            break
        cur = int(data[-1]["fundingTime"]) + 1
        time.sleep(0.05)
    return out


def load_funding(symbol, start_ms, end_ms):
    """Funding events [{'t': ms, 'rate': fraction}] in [start_ms, end_ms]. The cache
    keeps one contiguous covered range, so only the missing edges are downloaded."""
    app.DATA_DIR.mkdir(exist_ok=True)
    f = app.DATA_DIR / f"{symbol}_funding.json"
    try:
        cache = json.loads(f.read_text()) if f.exists() else {}
    except Exception:
        cache = {}
    rows = {r["t"]: r for r in cache.get("rows", [])}
    a, b = cache.get("from"), cache.get("to")
    start_ms, end_ms = int(start_ms), int(min(end_ms, time.time() * 1000))
    if a is None:
        segs = [(start_ms, end_ms)]
    else:
        segs = ([(start_ms, a)] if start_ms < a else []) + ([(b, end_ms)] if end_ms > b else [])
    for s, e in segs:
        for r in fetch_funding(symbol, s, e):
            rows[r["t"]] = r
    if segs:
        cov = (start_ms, end_ms) if a is None else (min(a, start_ms), max(b, end_ms))
        f.write_text(json.dumps({"from": cov[0], "to": cov[1], "rows": [rows[t] for t in sorted(rows)]},
                                separators=(",", ":")))
    return [rows[t] for t in sorted(rows) if start_ms <= t <= end_ms]


def demo_funding(start_ms, end_ms, rate=0.0001):
    """--demo mode: a flat 0.01 % every 8 h (UTC 00/08/16), clearly labelled as simulated."""
    t, out = -(-int(start_ms) // FUNDING_MS) * FUNDING_MS, []
    while t <= end_ms:
        out.append({"t": t, "rate": rate})
        t += FUNDING_MS
    return out


# ==========================================================================
# Parameters
# ==========================================================================

def parse_futures(p):
    g = lambda key: p[key] if p.get(key) not in (None, "") else DEFAULT_FUTURES[key]
    k = {"lev": float(g("leverage")), "taker": float(g("fee_taker")) / 100, "maker": float(g("fee_maker")) / 100,
         "slip": float(g("slippage")) / 100, "mmr": float(g("mmr")) / 100,
         "funding": app._bool(g("funding")), "shorts": app._bool(g("shorts")),
         "cash": float(p["cash"]) if p.get("cash") not in (None, "") else 10_000.0}
    if not 1 <= k["lev"] <= 10:
        raise ValueError("Leverage must be 1x to 10x.")
    if not (0 <= k["taker"] < 0.05 and 0 <= k["maker"] < 0.05 and 0 <= k["slip"] < 0.05):
        raise ValueError("Fees and slippage must be between 0 and 5 %.")
    if not 0 <= k["mmr"] <= 0.05:
        raise ValueError("Maintenance margin must be between 0 and 5 %.")
    if k["cash"] <= 0:
        raise ValueError("Start cash must be above 0.")
    return k


# ==========================================================================
# Execution: isolated-margin account with one position
# ==========================================================================

class FuturesBook:
    def __init__(self, k):
        self.k = k
        self.cash = k["cash"]           # free balance (excludes the position's margin)
        self.pos = None
        self.fees = self.slip = self.funding = 0.0
        self.liquidations = 0

    @property
    def side(self):
        return self.pos["side"] if self.pos else 0

    def entry_price(self, raw, side):
        return raw * (1 + side * self.k["slip"])

    def liq_price(self, entry, side):
        lev, m = self.k["lev"], self.k["mmr"]
        if side > 0:
            p = entry * (1 - 1 / lev) / (1 - m)
            return p if p > 0 else None            # 1x long cannot be liquidated
        return entry * (1 + 1 / lev) / (1 + m)

    def equity(self, price):
        q = self.pos
        if not q:
            return self.cash
        return self.cash + q["margin"] + q["side"] * q["qty"] * (price - q["entry"])

    def open(self, side, raw, t, reason, stop, target, p, info=None):
        k, cash0 = self.k, self.cash
        px = self.entry_price(raw, side)
        n_max = cash0 * k["lev"] / (1 + k["lev"] * k["taker"])     # all-in: margin + entry fee = all cash
        notional, clipped = n_max, False
        frac = (info or {}).get("size_frac")
        if frac is not None and p.get("sizing", "all_in") == "all_in":
            notional = n_max * frac                                 # volatility target: part of the margin
        if p.get("sizing") in ("risk", "risk_fixed") and stop is not None:
            base = k["cash"] if p["sizing"] == "risk_fixed" else cash0         # fixed: % of start cash
            n = base * p["risk_pct"] / 100 / abs(px - stop) * px
            if n > n_max:
                clipped = True                                      # capped at equity x leverage
            else:
                notional = n
        qty, margin, fee = notional / px, notional / k["lev"], notional * k["taker"]
        slip = qty * abs(px - raw)
        self.cash = cash0 - margin - fee
        self.fees += fee
        self.slip += slip
        liq = self.liq_price(px, side)
        self.pos = {"side": side, "qty": qty, "entry": px, "raw": raw, "t": t, "stop": stop, "target": target,
                    "margin": margin, "liq": liq, "cash0": cash0, "funding": 0.0,
                    "risk": qty * abs(px - stop) if stop is not None else None,
                    "tight": stop is not None and abs(px - stop) / px < 2 * (k["taker"] + k["slip"]),
                    "info": dict(info) if info else None}
        return {"t": t, "side": "BUY" if side > 0 else "SHORT", "price": px, "qty": qty, "fee": fee, "slip": slip,
                "equity": self.equity(raw), "reason": reason, "stop": stop, "target": target, "liq": liq,
                "margin": margin, "lev": k["lev"], "clipped": clipped, **(info or {})}

    def pay_funding(self, rate, price):
        q = self.pos
        amt = q["side"] * q["qty"] * price * rate        # > 0 = paid by us
        self.cash -= amt
        q["funding"] += amt
        self.funding += amt

    def _exit(self, t, px, raw, fee, slip, reason):
        q, self.pos = self.pos, None
        pnl = self.cash - q["cash0"]
        r = r_gross = None
        if q["risk"]:
            r = pnl / q["risk"]
            d = abs(q["raw"] - q["stop"])
            r_gross = q["side"] * (raw - q["raw"]) / d if d > 0 else None
        return {"t": t, "side": "SELL" if q["side"] > 0 else "COVER", "price": px, "qty": q["qty"], "fee": fee,
                "slip": slip, "equity": self.cash, "pnl": pnl, "pnl_pct": pnl / q["cash0"] * 100, "r": r,
                "r_gross": r_gross, "reason": reason, "entry_t": q["t"], "tight": q["tight"],
                "funding": q["funding"], "liq": q["liq"], "stop": q["stop"], "target": q["target"],
                "risk": q["risk"], **(q.get("info") or {})}

    def close(self, raw, t, reason, limit=False):
        q, k = self.pos, self.k
        px = raw if limit else raw * (1 - q["side"] * k["slip"])
        fee = q["qty"] * px * (k["maker"] if limit else k["taker"])
        slip = q["qty"] * abs(px - raw)
        self.cash += q["margin"] + q["side"] * q["qty"] * (px - q["entry"]) - fee
        self.fees += fee
        self.slip += slip
        return self._exit(t, px, raw, fee, slip, reason)

    def liquidate(self, t):
        self.liquidations += 1                           # the isolated margin is gone; nothing returns
        return self._exit(t, self.pos["liq"], self.pos["liq"], 0.0, 0.0, "liquidation")


# ==========================================================================
# Backtest engine
# ==========================================================================

def side_stats(xs):
    rs = [t["r"] for t in xs if t["r"] is not None]
    return {"trades": len(xs), "win_rate": (sum(1 for t in xs if t["pnl"] > 0) / len(xs) * 100) if xs else None,
            "pnl": sum(t["pnl"] for t in xs), "expectancy_r": (sum(rs) / len(rs)) if rs else None,
            "funding": sum(t["funding"] for t in xs)}


def simulate_futures(candles, lines, p, k, funding, start, interval, detail=True):
    """Same bar loop as app.simulate: signal on bar i's close, fill at bar i+1's
    open. Per bar: funding due -> pending fills (incl. reversals) -> liquidation
    -> stop / target -> equity -> strategy decision."""
    cls = app.STRATEGIES[p["kind"]]
    strat = app.make_strategy(p, shorts=bool(k["shorts"] and cls.short_rules))
    strat.fill_costs = {"taker": k["taker"], "slip": k["slip"]}
    book = FuturesBook(k)
    trades, equity, rets, signals = [], [], [], []
    peak_eq = prev_eq = k["cash"]
    mdd, bars_in, skipped, pending = 0.0, 0, 0, None
    n, fi = len(candles), 0
    while fi < len(funding) and funding[fi]["t"] < candles[start]["t"] * 1000:
        fi += 1

    if start > 0:
        strat.on_close(app.values_at(lines, start - 1), candles[start - 1], 0)
        strat.reset_signal()

    for i in range(start, n):
        c = candles[i]
        while fi < len(funding) and funding[fi]["t"] <= c["t"] * 1000:
            if book.pos:
                book.pay_funding(funding[fi]["rate"], c["o"])
            fi += 1
        if pending:
            act, pending = pending, None
            if act["action"] in ("BUY", "SHORT"):
                d = 1 if act["action"] == "BUY" else -1
                if book.side == -d:                                   # reversal: close first
                    trades.append(book.close(c["o"], c["t"], act["reason"]))
                    strat.closed()
                if book.side == 0:
                    plan = strat.plan(book.entry_price(c["o"], d), d, act)
                    if plan is None:
                        skipped += 1
                    else:
                        trades.append(book.open(d, c["o"], c["t"], act["reason"], plan["stop"], plan["target"], p,
                                                plan.get("info")))
                        strat.opened(book.pos["entry"], d)
                        if act.get("mark"):
                            act["mark"]["taken"] = True
            elif act["action"] in ("SELL", "EXIT") and book.side:
                trades.append(book.close(c["o"], c["t"], act["reason"]))
                strat.closed()
        if book.side == 0:
            fill = strat.order_bar(c)                     # a working entry order triggered inside this candle
            if fill:
                raw, d, act = fill
                plan = strat.plan(book.entry_price(raw, d), d, act)
                if plan is None:
                    skipped += 1
                else:
                    trades.append(book.open(d, raw, c["t"], act["reason"], plan["stop"], plan["target"], p, plan.get("info")))
                    strat.opened(book.pos["entry"], d)
        if book.pos:
            q = book.pos
            if q["liq"] is not None and (c["l"] <= q["liq"] if q["side"] > 0 else c["h"] >= q["liq"]):
                trades.append(book.liquidate(c["t"]))
                strat.closed()
            else:
                hit = strat.exit_bar(q, c)
                if hit:
                    trades.append(book.close(hit[0], c["t"], hit[1], hit[2]))
                    strat.closed()
        eq = book.equity(c["c"])
        if book.pos:
            bars_in += 1
        peak_eq = max(peak_eq, eq)
        mdd = max(mdd, 1 - eq / peak_eq) if peak_eq > 0 else 1.0
        rets.append(eq / prev_eq - 1 if prev_eq else 0.0)
        prev_eq = eq
        if detail:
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
    per_year = 365 * 86400 / app.INTERVALS[interval]
    exits = [t for t in trades if t["side"] in ("SELL", "COVER")]
    base = app.trade_stats(trades)
    stats = {
        "final": final, "return_pct": (final / k["cash"] - 1) * 100, "max_dd_pct": mdd * 100,
        "fees": book.fees, "slippage": book.slip, "funding": book.funding,
        "costs": book.fees + book.slip + book.funding,
        "exposure_pct": bars_in / max(n - start, 1) * 100,
        "sharpe": (mean / sd * per_year ** 0.5) if sd > 0 else None,
        "open_position": book.side != 0, "skipped": skipped, "skip_reasons": dict(getattr(strat, "skips", {})),
        "liquidations": book.liquidations,
        **base,
        "signal_exits": base["signal_exits"] - book.liquidations,
        "trades_per_month": len(exits) / (max(n - start, 1) * app.INTERVALS[interval] / (30.4375 * 86400)),
        "trades_per_day": len(exits) / (max(n - start, 1) * app.INTERVALS[interval] / 86400),
        "orders": dict(getattr(strat, "order_stats", {}) or {}) or None,
        "long": side_stats([t for t in exits if t["side"] == "SELL"]),
        "short": side_stats([t for t in exits if t["side"] == "COVER"]),
    }
    return {"stats": stats, "trades": trades, "equity": equity, "signals": signals, "orders": list(getattr(strat, "order_log", []))}


def _round(d, digits=3):
    return {key: (_round(v, digits) if isinstance(v, dict) else round(v, digits) if isinstance(v, float) else v)
            for key, v in d.items()}


def run_futures_backtest(src, p):
    k = parse_futures(p)
    s = app.parse_strategy(p, allow_shorts=True)
    s["shorts"] = bool(k["shorts"] and app.STRATEGIES[s["kind"]].short_rules)
    cross = {**s, "kind": "cross", "sizing": "all_in", "shorts": k["shorts"]} if s["kind"] != "cross" else None
    warm = max(app.warmup_bars(s), app.warmup_bars(cross) if cross else 0)
    demo = src.name == "demo"
    base_sym = str(p.get("symbol", "BTCUSDT")).upper().strip().removesuffix(".P")
    psrc = src if demo else PerpSource()
    symbol, interval, candles, start = app.prepare(psrc, {**p, "symbol": base_sym if demo else base_sym + ".P"}, warm)
    t0, t1 = candles[start]["t"] * 1000, candles[-1]["t"] * 1000 + app.INTERVALS[interval] * 1000
    if not k["funding"]:
        funding, fsrc = [], "off"
    elif demo:
        funding, fsrc = demo_funding(t0, t1), "simulated 0.01 % every 8 h (demo)"
    else:
        funding, fsrc = load_funding(base_sym, t0, t1), "Binance USDT-M funding history"
    lines = app.strategy_lines(candles, s)
    res = simulate_futures(candles, lines, s, k, funding, start, interval)
    bh_eq, bh = app.buy_and_hold(candles, {"fee": k["taker"], "slip": k["slip"], "cash": k["cash"]}, start)
    cmp = None
    if cross:
        cr = simulate_futures(candles, app.strategy_lines(candles, cross), cross, k, funding, start, interval)
        cmp = {"label": app.strategy_label(cross) + (" (long/short)" if k["shorts"] else ""),
               "stats": _round(cr["stats"]), "equity": [app.r2(x) for x in cr["equity"]]}
    view = candles[start:]
    closes = [c["c"] for c in candles]
    ind = app.chart_indicators(closes, lines)
    dp = app.price_dp(min(c["c"] for c in view))
    cut = lambda a: None if a is None else [app.r2(x, max(4, dp + 2)) for x in a[start:]]
    rates = [f["rate"] for f in funding]
    return {
        "symbol": symbol, "interval": interval, "strategy": s, "label": app.strategy_label(s), "cash": k["cash"],
        "source": psrc.label, "from": view[0]["t"], "to": view[-1]["t"], "n_candles": len(view),
        "futures": {"leverage": k["lev"], "fee_taker": k["taker"] * 100, "fee_maker": k["maker"] * 100,
                    "slippage": k["slip"] * 100, "mmr": k["mmr"] * 100, "shorts": s["shorts"], "funding": fsrc,
                    "funding_events": len(rates), "funding_avg_pct": (sum(rates) / len(rates) * 100) if rates else None},
        "stats": _round(res["stats"]), "bh_stats": app.rnd(bh), "compare": cmp,
        "price_dp": dp, "base": app.base_asset(symbol),
        "candles": [[c["t"], round(c["o"], dp), round(c["h"], dp), round(c["l"], dp), round(c["c"], dp)] for c in view],
        "mas": [{**m, "data": cut(m["data"])} for m in app.chart_mas(s, lines)],
        "ind": {key: cut(v) for key, v in ind.items()},
        "equity": [app.r2(x) for x in res["equity"]], "bh": [app.r2(x) for x in bh_eq],
        "trades": [{key: (app.r2(v, 4) if key in ("r", "r_gross") else round(v, dp) if key in app.PRICE_KEYS and isinstance(v, float)
                    else app.r2(v) if isinstance(v, float) and key != "qty" else v)
                    for key, v in t.items()} for t in res["trades"]],
        "signals": [x for x in res["signals"] if x["pivot_t"] >= view[0]["t"]],
        "extra": app.STRATEGIES[s["kind"]].chart(s, lines, candles, start),
        "orders": [o for o in res["orders"] if o["t2"] is None or o["t2"] >= view[0]["t"]],
    }
