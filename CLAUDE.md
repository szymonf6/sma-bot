# SMA Crossover Bot — project notes for Claude Code

The owner (Szymon) talks in Polish — reply in Polish. Code, comments and UI text stay in English.

## What this is
A Bitcoin trading bot for **backtesting and paper trading only**. It never places real orders.
The goal right now is to find out, with honest backtests, whether any strategy beats buy & hold after costs.

## Run
```bash
python app.py          # real Binance prices (public API, no key)
python app.py --demo   # simulated prices, offline
```
Dashboard: http://localhost:8000. Python 3.9+, standard library only — keep it that way unless there is a strong reason.

## Files
- `app.py` — everything server-side:
  - Data sources: `Binance` (public klines, falls back to `data-api.binance.vision`), `Demo` (deterministic random walk anchored at today's UTC midnight so the same candle always has the same price).
  - `load_history` caches candles in `data/<SYMBOL>_<interval>.json` and downloads only the stretches missing inside the requested range (the cache can hold several separate periods without gaps).
  - Indicators: `sma`, `ema` (SMA-seeded), `rsi` (Wilder), `macd`, `bollinger`, `fractals` (reported on the bar where they become known), `stoch_rsi_k`, `sfp` (swing failure patterns, flagged on the SFP candle).
  - `strategy_lines(candles, p)` builds every series a strategy reads; `values_at(lines, i)` is what it sees at bar i's close.
  - Six strategies, selected by `p["kind"]`, same interface (`on_close`, `plan`, `exit_levels`, `exit_bar` / `exit_tick`), used by backtest AND live:
    - `Strategy` (`cross`): zones bull/bear with optional gap %, golden cross "arms" an entry that fires once filters pass (trend SMA, RSI max), death cross exits, stop-loss and trailing stop.
    - `FractalStrategy` (`fractal`): EMA ribbon + Williams fractal, see below.
    - `SfpDivergenceStrategy` (`sfp`): SFP + Stoch RSI divergence + EMA 200 (TradePro), see below.
    - `StochResetSfpStrategy` (`sreset`): EMA 50 trend + Stoch RSI reset + SFP (TradePro #3), see below.
    - `HoffmanIrbStrategy` (`irb`): Rob Hoffman Inventory Retracement Bar (TradePro #14), see below. Uses `StopTargetBE` exits (no BE).
    - `EmaStochAtrStrategy` (`ema3k`): 3 EMA + Stoch RSI K/D cross + ATR exits (TradePro #34), see below.
  - Working entry orders: a strategy may hold an order (`order_bar(c)` in backtests, `order_tick(price, t)` live) that the engines check every candle while flat, BEFORE the exit check, so entry and stop/target can share a candle (worst case). Fill = `book.open(raw)` → taker fee + slippage. Stats: `orders` {placed, filled, cancelled{reason}}, results carry `orders` (log for the chart), `trades_per_day`.
    - Both SFP strategies inherit `StopTargetBE` (fixed stop / target, break-even move, worst-case exits, `_stop_too_tight` minimum-stop filter, `_be_stop`, skip counting) and use the shared SFP detector `sfp(candles, n, swings, tap_kills, src)`.
  - `Book` — cash + one position, fills and costs, shared by `simulate` and `LiveBot`. Market orders (entries, stops, signal exits) pay `fee` + `slippage`; the take-profit is a limit order: `fee_maker`, no slippage. Sizing `all_in`, `risk` (risk_pct of current equity at the stop) or `risk_fixed` (risk_pct of the **start cash** = no compounding); risk sizes are capped at 1× equity, capped trades flagged `clipped`. Trades carry `r` (net R), `r_gross` (raw prices), exits also `risk` ($). `plan()` may return `info` (dict): stored on the position as `pos["info"]` and copied onto the entry and exit records (used for break-even levels).
  - Exits go through the strategy: `exit_bar(pos, candle)` (backtests) and `exit_tick(pos, price, t)` (live). Defaults = the old `exit_hit_bar` / `exit_hit_price` on `exit_levels()`; override only for exits that move during a trade. `strat.fill_costs = {taker, slip}` is set by every execution layer (needed for "break-even + costs").
  - `simulate()` — backtest engine. Signal on bar i close → fill at bar i+1 open. Stops fill intrabar at the stop price or the open if gapped; targets fill at the target; stop wins when a candle touches both.
  - `run_backtest` (for non-crossover kinds it also runs the crossover on the same candles/costs as `compare`), `run_sweep` (crossover fast/slow grid), `buy_and_hold`, `trade_stats` (win rate, R stats, streaks, tight stops, clipped, and `detail` = `outcome_stats`: wins / break-even / losses, avg win R, top 5 wins, streaks per outcome, expectancy before/after costs, `ret_1pct` = Σ net R × 1 % (fixed 1 % risk of start cash, no compounding, **no size cap**), costs in R; for all / long / short). `run_backtest` and the futures backtest also return `extra` = `cls.chart(...)` (strategy oscillator pane + markers; None for older strategies).
  - Backtest params: `days`, or `start`/`end` (UTC dates, end inclusive). Max 200,000 candles.
  - `LiveBot` — polls Binance, evaluates on each closed candle, checks stop/target on every poll, persists to `paper_state.json` (account incl. open position with stop/target). Live is long only (`shorts` forced off).
  - Strategy registry: `STRATEGIES` (kind → class), filled by the `@register` decorator; `strategy_lines`, `chart_mas`, `warmup_bars`, `strategy_label`, `make_strategy` just dispatch to the class. `strategy_registry()` describes every strategy (label, PARAMS, help, short_rules…) for the dashboard.
  - Coins: any Binance USDT pair works in the backtest, futures and live tabs; the Symbol fields suggest BTC, ETH, SOL, XRP, BNB (`SYMBOLS`, `<datalist id="symbols">`). Prices sent to the dashboard are rounded with `price_dp` (2 decimals ≥ 100 USD, 4 ≥ 1 USD, else 6 — XRP) and results carry `price_dp` / `base` (e.g. "XRP") for the chart, trade table and live labels. Live: switching the symbol (flat only) re-bases buy & hold on the new coin and clears the equity history.
  - HTTP API: `GET /api/state | /api/strategies`, `POST /api/backtest | /api/sweep | /api/settings | /api/pause | /api/reset | /api/futures/backtest`.
- `forex.py` — forex backtest (EUR/USD and other USD-quoted majors), a separate execution layer like `futures.py`; see "Forex backtest" below. `app.py` routes `/api/forex/backtest` to it (lazy import). Dashboard tab "Forex backtest".
- `futures.py` — futures (USDT-M perpetual) backtest, a separate execution layer; see "Futures backtest" below. `app.py` only routes `/api/futures/backtest` to it (lazy import).
- `research/rules_experiment.py` — standalone rule-mining experiment (search / 200 shuffled searches / validation / final test, BTCUSDT 30m–1W, own kline cache with volume in `data/research/`); results in `RANKING.md`.
- `dashboard.html` — single-file UI. Lower pane mode "Strategy" draws `extra.osc` (K 0–100, pivot dots, divergence segments: coloured = became a setup, grey = rejected; one line series per side, a segment takes the colour of the point it STARTS on). Price chart: SFP dots, stop line steps to the break-even stop at `be_t`, dotted break-even trigger line; outcome rows in the stats table come from `stats.detail`.
  Rest of the UI: TradingView lightweight-charts 4.1.3 from jsDelivr. Tabs: Backtest and Live paper. Light/dark theme via CSS tokens on `:root` / `[data-theme="dark"]`. Strategy picker, fractal fields generated from `FR_SPEC` for both the backtest form and the live settings dialog (`FIELD_MAP` maps params ↔ inputs). Chart: MAs/EMAs, fill markers, fractal arrows on the pivot candle ("F" = traded, grey = ignored while in a trade), per-trade stop/target lines. Note: in lightweight-charts 4.1 whitespace does not break a line, so the stop/target lines use transparent lead-in/out points; `minBarSpacing` is lowered so long backtests aren't clipped.

## Rules that must not break
- **No look-ahead.** A signal may only use data up to the close of the bar it fires on; fills happen on a later bar. Any new indicator that "confirms later" (e.g. Williams fractals confirm 2 bars after the pivot) must be acted on at the bar where it becomes known.
- Costs are always on: default fee 0.1% + slippage 0.05% per fill.
- Always show results next to buy & hold for the same period and costs.
- Backtest and live must share the same strategy code path.
- Spot only: long-only for now. Shorts, if added, are backtest-only and must be labelled as such.
- Futures (`futures.py`) is backtest-only and must stay separate: it may reuse the strategy classes, but must not change spot execution, costs or results.

## Status
- Plain SMA crossover on 5m candles loses to buy & hold (fees + whipsaws). Filters/stops were added to test improvements.
- 2026-11-07: verified with real Binance data. Backtest candles match raw klines; crossover results match an independent re-implementation (BTCUSDT 1h, 365 d: −28.6% vs B&H −25.1%). Live path connects and trades.
- 2026-11-07: "SFP + Stoch RSI divergence + EMA 200" implemented and verified (section below). Also fixed: `Demo.history` crashed (KeyError) when the requested range started after today's UTC midnight (e.g. live 1m in demo); demo prices are unchanged.
- 2026-11-07: "EMA ribbon + Williams fractal" implemented (below). Verified: trade-by-trade identical to an independent re-implementation (8 configs: 1h/5m, long/long+short, with/without costs) and a look-ahead test (cutting the data never changes earlier trades). Crossover numbers unchanged by the refactor.

## Adding a strategy (without touching the existing ones)
1. In `app.py`, subclass `BaseStrategy` and decorate it with `@register`.
2. Set `kind` (unique id), `label`, optional `title_text` / `subtitle` / `HELP` (HTML lines), `default_sizing`, `short_rules` (has mirrored short rules → used by futures when shorts are on), `spot_backtest_shorts` (spot backtester may run them, labelled backtest only).
3. `PARAMS = [P(key, label, "int"|"float"|"bool"|"choice", default, min=, max=, step=, options=[(value, text)])]`. Keys must be unique across all strategies (`register` refuses duplicates); defaults are added to `DEFAULT_STRATEGY`, request values are parsed by `coerce_param`. Extra cross-field checks go in `validate(cls, s)` (raise `ValueError`).
4. Optional: `exit_bar` / `exit_tick` for exits that move during a trade, `chart(s, lines, candles, start)` for an own oscillator pane / markers, `info` in `plan()` for per-trade data.
5. Implement `lines(candles, p)` (series aligned with candles, **no look-ahead**; include `"rsi"` and `"trend"` keys for the chart panes), `mas(s, lines)` (up to 3 lines, keys `fast`/`slow`/`ma3`), `warmup(s)`, `title(s)`, and the bar logic `on_close(v, bar, side)` / `plan(px, side, act)` (and `exit_levels(pos)` if the default "stop/target from the position" is not right). Respect the `shorts` constructor argument.
6. Nothing else: the spot backtest, live bot, futures backtest and every dashboard form (generated from `/api/strategies`) pick it up. Spot backtests of a non-crossover strategy are compared with the crossover automatically. Live is long only; unknown kinds get a generic live panel and log messages (`LiveBot._on_generic`).

## Forex backtest (`forex.py`, tab "Forex backtest") — backtest only
- Data: Dukascopy BID candles read directly from the public datafeed (`datafeed.dukascopy.com/datafeed/<SYM>/<YYYY>/<MM-1>/BID_candles_hour_1.bi5`: LZMA, 24-byte big-endian records time/open/close/low/high (int, price × 10⁵) + float volume) with the standard library — the same files the npm package `dukascopy-node` downloads. Verified 2026-11-07: 240/240 1h candles identical to `dukascopy-node` 1.51.1. Zero-volume candles (weekend / holidays) are dropped. The feed answers 503 when asked too fast: `Dukascopy._get` retries with back-off; a full year of 1h takes minutes the first time. Finished months are cached in `data/dukascopy/<SYM>/h1_<YYYY-MM>.json` (`own_cache`: `load_history` does not gap-fill these, weekends are not "missing"). 4h = UTC-aligned 1h aggregates; 1d = New York 17:00 close (US DST rule in `us_dst`, no tz database needed). Pairs: EURUSD, GBPUSD, AUDUSD, NZDUSD (USD quote → P&L in USD), pip 0.0001. Fallback if Dukascopy does not answer: Binance EURUSDT, flagged `fallback` and shown in red as a crypto pair, not forex.
- Execution (`simulate_forex`, same bar loop as the others): ask = bid + spread [0.8 pip]. Buys fill at the ask, sells at the bid; a long's stop / target are checked on bid candles, a short's on ask candles. A stop or target the market opens beyond (weekend gap) fills at the open (stop worse, target better). Working orders trigger on bid prices, a buy fills at that + spread. Commission [0] $ per 100k lot per side; swap [0 / 0] pips per night, charged once per New York day boundary crossed while in a trade (no triple Wednesday). Leverage max 30:1 (ESMA); risk sizing units = equity × risk % / stop distance, capped at equity × leverage (`clipped`); all-in = equity × leverage. `fill_costs` for the min-stop filters: round trip = spread + 2 commissions.
- Results: R (net, and gross = bid-to-bid), %, pips (net / gross) overall and per side, return / max DD, yearly table (`yearly`: trades by exit year, return from the equity curve). Buy & hold = 1:1 long bought at the ask.
- Verified 2026-11-07: the execution layer matches an independent re-implementation (bid/ask, gaps, sizing, commission, swap, pips; 2 cost sets, ~300 trades each, to the cent); US DST rule checked on the switch dates 2020/2024/2025.

## Futures backtest (`futures.py`, tab "Futures backtest") — backtest only
- Same strategy classes as spot (`app.make_strategy(p, shorts=…)`); only execution and costs differ. Same bar loop as `app.simulate`: signal on close → fill next open. Per bar: funding due → pending fills (a BUY while short / SHORT while long closes and reverses at the same open) → liquidation → stop/target (stop first) → strategy decision.
- Prices: Binance USDT-M perpetual klines via `PerpSource` (`/fapi/v1/klines`), cached as `data/<SYMBOL>.P_<interval>.json` (separate from spot caches). `--demo` uses the demo random walk.
- Costs: taker (default 0.05%) on entries, stops and signal exits; maker (0.02%) on the take-profit; slippage 0.05% on market orders only. All editable in the tab.
- Leverage 1–10× (default 1×), isolated margin: margin = notional ÷ leverage. Liquidation price (fees and funding ignored): long `entry·(1−1/lev)/(1−mmr)` (none at 1×), short `entry·(1+1/lev)/(1+mmr)`, mmr default 0.5%. Checked every candle **before** the stop; touching it = the whole margin is lost (also if the stop sits before it — conservative).
- Funding: `/fapi/v1/fundingRate` (public), cached in `data/<SYMBOL>_funding.json` as one contiguous covered range. Each payment = position value × rate (long pays a positive rate, short receives), charged at the first candle open at/after the funding time, before that open's fills, valued at that open. `--demo`: flat 0.01%/8 h, labelled simulated. Can be switched off.
- Shorts (default on) for strategies with `short_rules`. Crossover in futures: death cross → short, golden cross → cover/long (`Strategy._on_close_long_short`; entry filters mirrored for shorts; stop/trailing mirrored). Spot never passes `shorts`, so the spot crossover is the unchanged long-only path.
- Sizing: all-in (margin + entry fee = all cash) or risk % of equity at the stop, position capped at equity × leverage (`clipped`).
- Stats: everything from `app.trade_stats` plus per side (`long`/`short`: trades, win rate, P&L, expectancy, funding), total funding, fees, liquidations; trades carry `liq`, `margin`, `funding`. Buy & hold = 1× long paying the taker fee, no funding. Non-crossover strategies are also compared with the long/short crossover under the same futures settings. Chart: stop, target and (dashed) liquidation lines per trade.
- Status 2026-11-07: futures backtests run on real perpetual data + funding (crossover, fractal, sfp). The SFP strategy's futures trades match an independent re-implementation (zero costs, 1×); the futures cost / funding / liquidation layer itself has not been independently re-implemented.

## Done: "EMA ribbon + Williams fractal" (`kind: "fractal"`)
Decisions on the points the video leaves open (all configurable, defaults in brackets):
- Trend is checked at the close of the candle that confirms the fractal (= decision time).
- Fractal: strict, `frac_n` [2] candles each side; known only at pivot + n → signal on that close, entry at the next open.
- Pullback [`wick`]: the pivot candle's low reaches EMA1; `close`: its close does.
- Stop: EMA2, or EMA3 if the pivot low went below EMA2 — EMA value at the confirming candle (last value known before entry), minus `stop_buf` [0] %. `skip_deep` [on]: skip pivots that pierced EMA3. Entry skipped if it opens beyond the stop.
- Target `rr` [1.5] × risk, risk measured from the actual fill (incl. slippage). `trend_exit` [off]: exit at next open if the EMA order breaks.
- Shorts [off]: mirrored, backtest only, labelled futures/backtest only. Costs default to OKX spot: taker 0.10%, maker 0.08% (TP), slippage 0.05% on market orders.

Results 2026-11-07 (BTCUSDT, risk 1%/trade, 1× cap; B&H and crossover on the same candles and costs):
| Test | Trades | Win % | R before costs | Expectancy after costs | Return | Crossover | B&H |
|---|---|---|---|---|---|---|---|
| Video period 1m 2021-03-26…04-04, no costs | 189 | 40.2 | +0.01 | +0.01 | −1.6% | +3.7% | +13.5% |
| Same, OKX costs | 154 | 26.6 | +0.01 | −1.45 | −35.9% | −37.3% | +13.3% |
| 1m, last 90 d, costs | 954 | 17.3 | +0.04 | −2.17 | −93.1% | −99.1% | +17.3% |
| 15m, 365 d, costs | 353 | 33.4 | −0.00 | −0.65 | −66.8% | −71.8% | −24.7% |
| 1h, 365 d, costs | 81 | 40.7 | +0.10 | −0.23 | −18.3% | −28.6% | −24.7% |
| 4h, 365 d, costs | 21 | 33.3 | −0.14 | −0.31 | −5.8% | −21.1% | −24.3% |
- Video claimed 100 trades, 50% win, +25% on that period; we get 189 trades, 40% win, ≈0 R before costs. Even without the 1× cap (true 1% risk = ~5× leverage on 1m) the no-cost return is −0.4%.
- On 1m the median stop is ~0.15–0.23% from entry, so round-trip costs (~0.3%) exceed 1 R on most trades. No timeframe has a positive expectancy after costs; "beating" B&H in the down year only comes from being in cash ~80% of the time.

## Done: "SFP + Stoch RSI divergence + EMA 200" (`kind: "sfp"`, TradePro #1)
Rules (params in brackets, all in the strategy form):
- Indicators: EMA [`sfp_ema` 200] of closes; Stoch RSI K = sma(stoch(RSI), smooth) with RSI [`sfp_rsi` 14], stoch [`sfp_stoch` 14], K smoothing [`sfp_smooth` 3], source close. Window with zero RSI range → K = None (like TradingView's na).
- SFP, two detectors OR-ed [`sfp_len1` 5 ≈ LuxAlgo, `sfp_len2` 21 ≈ EmreKB; 0 = off]: swing = strict pivot with N candles each side (`fractals`), usable from the candle AFTER the confirming one. Bullish SFP candle: low < swing low and close > swing low. **Interpretations:** only the most recent swing per detector is tracked (a newly confirmed swing replaces it); a swing is used up by its first SFP; a candle closing beyond the swing drops it.
- K pivot up at t: K[t-2] > K[t-1] < K[t] (trough at t-1, known at t's close); shallow pivots count. **Differences below `K_EPS` = 1e-9 count as equal** — when Stoch RSI is pinned at 0/100 the "flat" K values differ only by float noise, which otherwise decided pivots at random.
- Long at t: K pivot up confirmed, compared with the previous K trough a: K[t-1] > K[a]; lowest close (option [`sfp_price` close / wick = lows]) in a+1…t < lowest one in a-2…a+2; ≥ 1 bullish SFP in a…t (inclusive); close[t] > EMA[t] (**"close above the EMA on the entry candle" = the signal candle t**, the entry candle's close is not known at entry). Entry at t+1 open.
- Stop = low of the SFP candle; several SFPs → lowest low [`sfp_stop_pick` extreme] or latest. Skip if the entry opens at/below the stop (counted in "skipped").
- Target [`sfp_target` ema_cross]: highest high from the last close-cross above the EMA (close[c] > EMA, close[c-1] ≤ EMA; the cross candle included) to t; alternative: highest high of the last [`sfp_lookback` 100] candles incl. t. If target < entry + [`sfp_min_rr` 2] R → target = entry + 2 R and **no break-even**. R measured from the actual fill (incl. slippage).
- Break-even: when price reaches entry + [`sfp_be_r` 2; 0 = off] R the stop moves to the entry fill [`sfp_be_mode` entry] or to entry + round-trip costs (the market exit at that stop nets ≈ 0 after taker fees + slippage on both fills; funding not included). Only if the target lies beyond the trigger. Exit reason "break-even" (counted with stops).
- Same candle, worst case: stop first; if the candle reaches the BE trigger and also the BE stop → exit at the BE stop (even if it also touched the target); target only after that.
- Short = mirror (K peak, lower K high, higher close/high, bearish SFP, close < EMA, stop = SFP high, target = lowest low since the last close-cross below the EMA). `short_rules = True`, `spot_backtest_shorts = False`: shorts only in the futures backtest; live is long only.
- Costs: project defaults (spot OKX 0.10 % taker / 0.08 % maker TP, futures OKX 0.05 % / 0.02 %, slippage 0.05 % on market orders).
- Verified 2026-11-07: (1) existing strategies unchanged after the hooks were added (spot + futures, trade-by-trade, 9 configs); (2) trade-by-trade identical (entry time/price, stop, target, BE trigger, exit time/reason/price) to an independent re-implementation, 48 configs: 5m/15m/1h/4h × 6 option variants × spot long / futures long+short, zero costs; (3) look-ahead test: lines and closed trades on truncated data equal the full-data ones at 12 random cuts.

Results 2026-11-07 (BTCUSDT, risk 1 %/trade with 1× cap, project default costs; "1 % fixed" = Σ net R × 1 %, no cap/compounding; futures 1×, real funding, shorts on):
| Test | Trades W/BE/L | Exp. R before → after costs | Costs R/trade | 1 % fixed | Return (capped) | Crossover | B&H |
|---|---|---|---|---|---|---|---|
| Spot 1m, 90 d | 87: 17/0/70 | +0.43 → −2.60 | 2.70 | −226 % | −22.0 % | −99.1 % | +16.6 % |
| Futures 1m, 90 d | 277: 45/4/228 | +0.08 → −2.53 | | −701 % | −42.1 % | −99.8 % | +16.7 % |
| Spot 15m, 365 d | 59: 13/2/44 | −0.01 → −2.09 | 2.10 | −123 % | −14.7 % | −72.4 % | −25.3 % |
| Futures 15m, 365 d | 116: 25/7/84 | +0.02 → −0.82 | | −95 % | −17.7 % | −78.6 % | −25.2 % |
| Spot 1h, 365 d | 22: 6/3/13 | +0.12 → −0.38 | 0.47 | −8.3 % | −5.2 % | −28.6 % | −25.3 % |
| Futures 1h, 365 d | 32: 4/3/25 | −0.49 → −0.81 | | −25.8 % | −14.5 % | −26.2 % | −25.2 % |
| Spot 4h, 3 y | 11: 4/0/7 | +0.39 → +0.11 | 0.28 | +1.2 % | +2.8 % | +20.9 % | +116.1 % |
| Futures 4h, 3 y | 17: 6/1/10 | +0.33 → +0.16 | | +2.6 % | +4.3 % | −37.9 % | +116.0 % |
- Stops are tight (SFP wick): on 1m–15m costs are 2–3 R per trade, so nothing survives costs. Only 4h is positive after costs, on 11–17 trades in 3 years — far too few to mean anything, and far behind buy & hold. Most trades are `clipped` (1× cap), so the capped return is much smaller than the "1 % fixed" figure.

### Diagnostics vs. the TradePro video (2026-11-07)
Config: BTCUSDT 15m futures 2024-08-01…2025-03-15, no fees/slippage/funding, 5×, risk 1 %, stop at the latest SFP.
- Bot (default reading): 82 trades, W/BE/L 22/12/48 (27/15/59 %), reached +2R 41 %, avg win +3.09 R, expectancy +0.24 R. Author: 31/30/39 %, 61 % reached 2R.
- "Reached +2R" = wins + BE by construction (min target 2R, BE trigger 2R); tracked as `mfe_r` on the position (`reach_2r_pct`). Generic stats now treat "break-even" exits as their own class (`breakevens`; avg loss and streaks exclude BE). Earlier the "Avg loss" / streak rows counted BE as losses.
- Author trade #5 (short, BE, 13.7R without BE) is reproduced exactly by the bot's rules for stop (latest SFP, 02-23 22:45) and target (lowest low since the EMA cross): 13.67R. So the stop/target reading matches. The bot skipped it because K made no lower high vs the IMMEDIATELY previous K peak (it does vs older peaks) and the SFP sat 1 candle before the older peak.
- Same trade as the author: #6 (3.08R vs 3R, same exit candle), #8 (10.16R vs 9.4R, same target and exit; author entered ~1 h later with another stop), #10 (loss on 03-11), probably #2 (same hour; bot's target < 2R → 2R win instead of BE) and #3.
- Fingerprints (exact R + outcome) for #1 (4.73R: signal 2025-02-18 02:00 UTC, stop = high of 02-17 21:45) and several others put the author's stop on candles that are NOT SFPs in our detector (lengths 5/21) → the author's SFP marking differs. LuxAlgo / EmreKB Pine source could not be fetched (TradingView loads it client-side); paste it to settle the detector.
- Note: in February New York time is UTC-5 (DST from 2025-03-09); if the video used NY time, add 5 h before 03-09.
- Interpretation options added (defaults = original reading): `sfp_pair` prev / recent (+`sfp_pair_bars`), `sfp_window` pivots / pad (from pivot−2) / bars (+`sfp_window_bars`), `sfp_swings` latest / all unbroken. Results on that config (W/BE/L %, reached 2R, avg win, expectancy): all unbroken swings 25/18/57, 43 %, +3.53, +0.32 R (best); pair with any pivot ≤ 30 bars 29/12/59, 41 %, +2.56, +0.17; SFP swings 2/5 22/17/61, 39 %, +3.45, +0.14. No variant gets near 61 % reaching 2R; only 3–5 losses per variant are ambiguous candles (stop and 2R in one candle), so the worst-case rule does not explain the gap.

### LuxAlgo SFP port, minimum stop, out-of-sample test (2026-11-07)
- `sfp_detector`: `fractal` (own, default) / `lux` / `lux_conf`. `sfp_lux()` ports "Swing Failure Pattern [LuxAlgo]" (volume validation None): swing = `ta.pivothigh/low(len, 1)` (len left, 1 right, strict), replaces the previous swing, never used up or dropped; bearish SFP: high > swing, open < swing, close < swing. `lux` = known on the SFP candle (as the live label). `lux_conf` = known only at the confirmation close (beyond the extreme between swing and SFP; unconfirmed labels are deleted by the script when replaced or when the swing is closed through — a chart viewed in hindsight shows only survivors, i.e. look-ahead; `lux_conf` is the honest version of that). Verified: identical events to a line-by-line transcription of the Pine script (len 2/5/21); tie convention of `ta.pivothigh` (unknown) changes nothing measurable; look-ahead truncation test OK. SFP events are stored per bar as lists of SFP candles that became known on that bar (`sfp_bull` / `sfp_bear`).
- Minimum stop (plan): `sfp_min_stop_pct` [0.15] % of price and `sfp_min_stop_cost` [3] × round-trip costs (2 × (taker + slippage)); 0 = off. **On by default** → default results differ from the tables above (those were without it). Skips are counted per reason in `stats.skip_reasons`.
- In-sample (author config, zero costs, filter off): own 82 tr, 27/15/59 %, 2R 41 %, exp +0.24 R; all unbroken 107, +0.32; LuxAlgo 145, 24/14/61 %, 2R 39 %, avg win +4.05 R, exp +0.36 R (matches author #6, #7 +9.58R, #8, #9b, #9e +8.36R, #10); LuxAlgo confirmed 38, exp −0.03. LuxAlgo misses author #1–#4 because it holds one short 2025-02-07 → 02-24 (stop 2.8 %).
- Out-of-sample 2025-03-16 → 2026-11-07, OKX futures costs (0.05/0.02 %, slippage 0.02 %, real funding), 5×, risk 1 %, min stop on. Expectancy after costs: 15m own −0.24 R (79 tr), all unbroken −0.26 (104), LuxAlgo −0.27 (129); 1h own −0.24 (37), all unbroken −0.07 (41), LuxAlgo −0.23 (73). Before costs −0.08 … +0.09 R. Returns −3.5 % … −30 % vs B&H −10 %. **No variant has a positive expectancy after costs on new data.**

## Done: "EMA 50 trend + Stoch RSI reset + SFP" (`kind: "sreset"`, TradePro #3)
Rules (short; long mirrored; params in brackets):
- EMA [`sr_ema` 50] of closes; Stoch RSI K [`sr_rsi` 14, `sr_stoch` 14, `sr_smooth` 3] (D unused); levels [`sr_hi` 80 / `sr_lo` 20].
- Swing high: 3-candle strict pivot [`sr_swing` 1 = one candle each side], known at the close of the candle after it. Untapped: shared `sfp(..., swings="all", tap_kills=True)` — any wick above uses it up, a close above kills it; so each swing gives at most one SFP. SFP candle s: high > untapped swing high > close.
- Reset / L: K <= lo, then K reaches >= hi at bar r (first time since the last reset) → L = lowest low from the LAST bar with K <= lo to r [`sr_L` kzone] or of the N candles before r [`lookback`, `sr_L_bars` 50]. Known at r; only SFPs at s >= r count (= "K reached 80 at the SFP candle or earlier"). **Interpretation:** the correction stays active until the next L (it does not end when K drops again); ties: first bar of the extreme.
- Conditions on s: high[s] > every high from L to s-1; close[L] < EMA[L]; closes above the EMA from L to the entry candle <= 1 and the entry candle itself not above (= "the candle right after the one close above must close below"; if the confirming candle is that one close above, the setup is rejected — it cannot be checked before entry). Two closes above → burned until the next L.
- Colour: red s → entry candle s; green (or doji) s → entry candle s+1 if red and high[s+1] <= high[s], else void. Fill at the next open.
- Stop = high[s] × (1 + [`sr_stop_buf` 0] %). Target = low[L]; if L is closer than [`sr_min_rr` 2] R → target = entry − 2R. Break-even [`sr_be` on, `sr_be_mode` entry/costs] when price reaches the closer of (entry − 2R, low L), i.e. BE at 2R when the target is L, BE at L when the target is 2R. If L is not below the entry: target 2R, no BE. R from the actual fill.
- Minimum stop [`sr_min_stop_pct` 0.15 %, `sr_min_stop_cost` 3 × round trip], one position at a time, worst-case exits — shared with `sfp`. Several SFPs in one correction may each trade (after the previous one closed). Long and short on the same bar: long first.
- Rejections counted (only while flat, in `stats.skip_reasons`): "trend at L", "one-close rule", "colour rule" — every SFP candidate that makes a new correction extreme and fails, so the counts are large. `stats.trades_per_month` (spot and futures).
- Verified 2026-11-07: trade-by-trade identical to an independent scan-back re-implementation (30 configs: 15m/1h/4h × 5 option sets × spot long / futures long+short, zero costs, filter off); look-ahead truncation test OK; other strategies unchanged (regression + `sfp` independent check after moving its exits into `StopTargetBE`).

Results 2026-11-07 (Binance USDT-M perpetual, 5×, risk 1 %, min stop on; costs = OKX 0.05/0.02 %, slippage 0.02 %, real funding):
| Test | Trades | W / BE / L | Avg win | Exp. R before → after costs | Return | Max DD | B&H |
|---|---|---|---|---|---|---|---|
| Author period 2024-05…09, 15m, no costs | 125 | 21 / 28 / 51 % | +2.87 | +0.09 → +0.09 | +10.0 % | 13.8 % | +4.4 % |
| Same, with costs | 50 | 22 / 34 / 44 % | +2.33 | +0.15 → −0.08 | −4.2 % | 12.3 % | +4.3 % |
| Out of sample 2024-10…2026-11, 15m | 203 | 16 / 25 / 59 % | +2.07 | −0.21 → −0.42 | −57.7 % | 58.9 % | +19.9 % |
| Out of sample, 1h | 149 | 17 / 19 / 63 % | +2.44 | −0.16 → −0.34 | −40.9 % | 44.2 % | +19.9 % |
- Author: 45 / 17 / 38 %, avg win +2.99 R. Not reproduced: the rules give far fewer wins. Negative expectancy after costs out of sample on both timeframes, longs and shorts alike.

## Done: "Hoffman IRB" (`kind: "irb"`, TradePro #14)
Rules (long; short mirrored, futures only; params in brackets):
- EMA [`irb_ema` 20] of the chart interval and EMA 20 of a higher timeframe [`irb_htf_mult` 4 × the chart interval: 15m → 1h, 1h → 4h], rebuilt from the chart candles, UTC-aligned, **closed higher-timeframe candles only** (`htf_ema_closed`: a 1h candle counts from the close of its last 15m bar; a period missing its last bar counts one bar late). Verified against real Binance 1h klines: identical closes, EMA difference after warm-up ≤ 0.003 USD.
- IRB (UCSgears): range = high − low (0 → not an IRB); bullish: open and close both ≤ high − z × range [`irb_z` 0.45]; bearish: both ≥ low + z × range.
- Slope = (EMA[t] − EMA[t−5]) / (5 × ATR14[t]) [`irb_slope_bars` 5, `irb_atr` 14, Wilder ATR]. Long needs slope ≥ [`irb_slope` **0.1**], short ≤ −0.1.
- Signal at t's close: bullish IRB, EMA > higher-TF EMA, slope ok, flat. Buy stop at high[t] + tick [`irb_tick` 0.1], stop loss low[t] − tick, target fill + [`irb_rr` 1.5] R (R from the actual fill incl. slippage), no break-even. Min-stop filter [`irb_min_stop_pct` 0.15, `irb_min_stop_cost` 3] is applied when the order is PLACED (level − stop); rejected IRBs are counted in `skip_reasons`.
- Order waits from t+1. Cancelled: (a) [`irb_cancel_break`] the candle opens below low[t], or trades below it without reaching the level; (b) [`irb_replace`] a newer valid IRB replaces it; (c) [`irb_expiry` 20] at the close of candle t+N; (d) [`irb_cancel_trend`] the trend conditions (EMA vs higher-TF EMA, slope) fail at a close. Fill: high ≥ level → max(open, level) + slippage, taker fee.
- **Interpretations:** if one candle both trades below low[t] and reaches the level, the order counts as filled (worst case; the stop / target are then checked in that candle, stop first). No orders while in a position; an IRB that formed during a trade is not used later. The order is not persisted in `paper_state.json` (live restart drops it).
- Calibration of the slope threshold (2023-06-01…09-30, BTCUSDT perp 15m / 1h, no costs, no min-stop filter = the author's setting), trades per day / win rate / expectancy: 0 → 4.26 / 33 % / −0.17 R; **0.1 → 1.61 / 36 % / −0.11 R**; 0.2 → 0.47 / 39 % / −0.04; 0.3 → 0.12 / 47 % / +0.17 (15 trades); 0.5 and 0.75 → no trades. 0.1 is closest to the author's ~2.5 / day (100 trades in 40 days) → frozen as default. Author: 62 W / 38 L, +55 %; not reproduced (36 % win rate).
- Verified 2026-11-07: trade-by-trade identical to an independent re-implementation (30 configs: 15m / 1h / 5m × 5 option sets × spot long / futures long+short, zero costs, filter off); look-ahead truncation test OK (incl. the higher-TF EMA); other strategies unchanged.

Out of sample 2023-10-01 → 2026-11-07 (perp, 5×, risk 1 %, min stop on, OKX 0.05 / 0.02 %, slippage 0.02 %, real funding):
| Variant | TF | Trades | W / L | Win % | Exp. R before → after | Return | Max DD | B&H |
|---|---|---|---|---|---|---|---|---|
| slope ≥ 0.1 | 15m (1h) | 635 | 225 / 410 | 35.4 | −0.09 → −0.28 | −83.8 % | 84.7 % | +181.4 % |
| slope 0 | 15m (1h) | 979 | 346 / 633 | 35.3 | −0.09 → −0.28 | −94.3 % | 94.5 % | +181.4 % |
| slope ≥ 0.1 | 1h (4h) | 425 | 159 / 266 | 37.4 | −0.04 → −0.21 | −60.1 % | 64.0 % | +181.3 % |
| slope 0 | 1h (4h) | 744 | 278 / 466 | 37.4 | −0.04 → −0.21 | −80.8 % | 81.8 % | +181.3 % |
- Longs / shorts after costs: 15m −0.20 / −0.34 R, 1h −0.21 / −0.20 R. The slope rule halves the number of trades but does not change the expectancy per trade. Break-even win rate at 1.5 R is 40 % before costs; the strategy wins 35–37 %.

## Done: "3 EMA + Stoch RSI + ATR" (`kind: "ema3k"`, TradePro #34, claimed 76 % winners)
Rules (long; short mirrored, futures / forex only; params in brackets):
- EMA [`ek_e1` 8, `ek_e2` 14, `ek_e3` 50] of closes; long only if EMA8 > EMA14 > EMA50 on the signal candle.
- Stoch RSI K [`ek_rsi` 14, `ek_stoch` 14, `ek_k` 3], D = SMA(K, [`ek_d` 3]) (`sma_opt`). Signal at t's close: K[t−1] ≤ D[t−1] and K[t] > D[t]. Optional zone [`ek_zone` off]: K[t−1] ≤ [`ek_lo` 20] (short: ≥ [`ek_hi` 80]).
- Entry at t+1's open. ATR [`ek_atr` 14, Wilder / RMA, `atr()`] of bar t; target = fill + [`ek_tp` 2] × ATR, stop = fill − [`ek_sl` 3] × ATR; no break-even (`StopTargetBE` exits, worst case in one candle). Min-stop filter [`ek_min_stop_pct` 0.15, `ek_min_stop_cost` 3]. One position; signals during a trade are ignored. Break-even win rate = 3 / (2 + 3) = 60 % before costs.
- Verified 2026-11-07: trade-by-trade identical to an independent re-implementation (24 configs: 1h / 15m / 4h × 4 option sets × spot / futures, zero costs); other strategies unchanged.

Results 2026-11-07 (EUR/USD 1h, Dukascopy, forex layer, risk 1 % per trade, max 30:1, min stop on):
| Test | Trades | W / L | Win % | Exp. R before → after | Return | Max DD | Return / DD | Pips | B&H |
|---|---|---|---|---|---|---|---|---|---|
| Author period 2020-07-01…2021-01-31, no costs | 154 | 87 / 67 | 56.5 | −0.06 → −0.06 | −9.1 % | 11.7 % | −0.78 | −326 | +7.9 % |
| Same, spread 0.8 pip | 153 | 85 / 68 | 55.6 | −0.06 → −0.07 | −11.2 % | 13.8 % | −0.81 | −412 | +7.9 % |
| Out of sample 2021-02-01…2026-11-07, spread 0.8 | 1322 | 740 / 582 | 56.0 | −0.05 → −0.07 | −60.4 % | 64.5 % | −0.94 | −4107 | −8.0 % |
- Author: 76 W / 24 L, +40 %. Not reproduced: 56 % in sample, below the 60 % break-even. Out of sample longs 54.0 % (−0.10 R), shorts 57.8 % (−0.03 R). Year by year (win %, net R, return): 2021 57.5 / −0.04 / −9.1 %; 2022 54.6 / −0.09 / −18.9 %; 2023 56.6 / −0.06 / −13.5 %; 2024 51.3 / −0.14 / −28.7 %; 2025 60.9 / +0.02 / +3.5 %; 2026 (to 11-07) 54.5 / −0.10 / −15.9 %. One year of six above break-even.
- Seen but NOT adopted (picked after looking at the author period = data snooping): the 20/80 zone option gave 63.5 % / +0.06 R in sample.

## Crossover improvement study (2026-11-07) — EMA 9/21, 1d, BTCUSDT spot, all-in, fee 0.1 %, slippage 0.02 %
New crossover options (all off by default; spot long-only path): `x_trend_exit` (sell on a close below the trend SMA, needs `trend_len`; re-armed, so it re-buys on a close back above while fast > slow), `x_atr_mult` / `x_atr_len` (chandelier: sell at the next open after a close < best close since entry − N × ATR; then waits for a fresh golden cross, like the stops), `x_vol_target` / `x_vol_len` (each entry buys min(1, target ÷ annualised vol of the last N candles) of the cash, `realized_vol`, 365-day year; passed as `info.size_frac` to `Book.open` / `FuturesBook.open`, no rebalancing during a trade). Existing: `trend_len` (entry filter), `gap`, `trail` (intrabar stop at best close × (1 − x %)).
- Baseline reproduced exactly: 2018-11-30 → 2026-11-07 +2595.6 % vs B&H +1663.5 %, DD 61.2 % vs 76.6 %, 55 trades, 38.2 % W.
- Period A (2018-11-30…2022-12-31) Calmar: base 0.99; SMA200 entry 1.21; SMA200 entry+exit 1.14; gap 1 % 0.84; **gap 2 % 1.68 (best → picked)**; trailing 20 % 1.02; trailing 30 % 0.99 (never triggers); chandelier 3×ATR14 0.60; vol target 60 % 0.91; combos: SMA200+trail20 1.29, gap2+trail20 1.46, SMA200+gap2 1.21, all three 1.00. B&H 0.51.
- Period B (2023-01-01…2026-11-07) Calmar: base 1.54, gap 2 % **0.30**, SMA200 1.08, B&H 0.92. The variant picked in A failed in B.
- Grid (40 combos, EMA/SMA): base beats B&H by return 37/40 in A, 1/40 in B; by Calmar 37/40 / 17/40. Gap 2 %: 0/40 in B by return, 2/40 by Calmar. SMA200: 0/40, 14/40.
- Start dates (quarterly 2018-10…2023-10, to today): base beats B&H by return 16/21, by Calmar 20/21; gap 2 %: 3/21, 11/21.
- Year by year (base vs B&H): 2019 86 / 94 %, 2020 292 / 302 %, 2021 105 / 60 %, 2022 −54 / −64 %, 2023 99 / 156 %, 2024 83 / 121 %, 2025 −4 / −6 %, 2026 11 / −14 %. Longest time without a new equity high: 840 days (B&H 846).
- Other coins since listing (base / B&H return): ETH +8050 / +643 %, SOL +14402 / +3059 %, BNB +16510 / +46089 %, XRP +54 / +136 %, BTC (from 2017-08) +3753 / +1678 %.
- Concentration: the 3 best trades are 80 % of the base's profit; without them +313 % instead of +2596 %.
- Conclusion: keep the base; no variant is a robust improvement. The edge vs B&H is lower drawdown in bear markets, not higher return: it lags B&H in strong bull years.

## Original spec of the fractal task (kept for reference)
Add it as a second selectable strategy in the backtester, compared 1:1 with the crossover and buy & hold.
- Trend: long when EMA20 > EMA50 > EMA100 (short: reverse order, optional, backtest-only).
- Pullback: price pulls back into the EMAs.
- Entry: Williams fractal (5-bar; bullish = low lower than 2 bars before and 2 after) in trend direction. Confirmed 2 bars after the pivot → enter at next bar's open after confirmation.
- Stop: below the EMA price reached on the pullback — touched EMA20 but not EMA50 → stop below EMA50; went below EMA50 → stop below EMA100.
- Target: 1.5 × risk (make the multiple configurable). One position at a time; ignore signals while in a trade.
- Ambiguous in the video — decide explicitly and make configurable: what counts as "pulled back into the EMAs" (wick touches EMA20? close between EMAs?), stop buffer below the EMA, whether the fractal pivot must sit inside the EMA zone, and whether a trade is invalidated if trend order breaks.
- The video author warns 1m candles cannot survive fees; test on 1m and on 15m / 1h / 4h.
- Add per-strategy stats: win rate, average R, expectancy in R, count of trades where the stop was smaller than round-trip costs.
