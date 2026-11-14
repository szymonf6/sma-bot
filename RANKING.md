# Strategy ranking — honest backtests

Ranked by **expectancy per trade after costs, out of sample** (data not used to pick rules or parameters).
Every row: costs on, compared with buy & hold over the same period. Details and rules in `CLAUDE.md`.
TradePro # = the strategy's row in TradePro's ranking video.

| Rank | Strategy (TradePro #) | Market / TF | Out-of-sample period | Trades | Win % (break-even) | Exp. R before → after costs | Return | Max DD | Buy & hold | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 3 EMA + Stoch RSI + ATR (#34, claimed 76 % W) | EUR/USD 1h (Dukascopy), spread 0.8 pip | 2021-02-01 → 2026-11-07 | 1322 | 56.0 % (60 %) | −0.05 → **−0.07** | −60.4 % | 64.5 % | −8.0 % | negative before costs; 1 of 6 years above break-even |
| 2 | SFP + Stoch RSI divergence + EMA 200 (#1), "all unbroken swings" variant | BTCUSDT perp 1h | 2025-03-16 → 2026-11-07 | 41 | 29 % | +0.09 → **−0.07** | −3.5 % | 11.6 % | −10.0 % | negative after costs; too few trades |
| 3 | Hoffman IRB, slope ≥ 0.1 (#14) | BTCUSDT perp 1h (4h EMA) | 2023-10-01 → 2026-11-07 | 425 | 37.4 % (40 %) | −0.04 → **−0.21** | −60.1 % | 64.0 % | +181.3 % | negative before costs |
| 4 | SFP + Stoch RSI divergence + EMA 200 (#1), default | BTCUSDT perp 15m / 1h | 2025-03-16 → 2026-11-07 | 79 / 37 | 29 % / 27 % | −0.06 / −0.08 → **−0.24 / −0.24** | −18.0 / −8.9 % | 23.6 / 16.4 % | −10.0 % | negative |
| 5 | Hoffman IRB, slope ≥ 0.1 (#14) | BTCUSDT perp 15m (1h EMA) | 2023-10-01 → 2026-11-07 | 635 | 35.4 % (40 %) | −0.09 → **−0.28** | −83.8 % | 84.7 % | +181.4 % | negative before costs |
| 6 | EMA 50 + Stoch RSI reset + SFP (#3) | BTCUSDT perp 1h | 2024-10-01 → 2026-11-07 | 149 | 17 % W / 19 % BE | −0.16 → **−0.34** | −40.9 % | 44.2 % | +19.9 % | negative before costs |
| 7 | EMA 50 + Stoch RSI reset + SFP (#3) | BTCUSDT perp 15m | 2024-10-01 → 2026-11-07 | 203 | 16 % W / 25 % BE | −0.21 → **−0.42** | −57.7 % | 58.9 % | +19.9 % | negative before costs |

Not out of sample (single period, kept for reference):
| Strategy | Market / TF | Period | Trades | Win % | Exp. R before → after | Return | Buy & hold |
|---|---|---|---|---|---|---|---|
| EMA ribbon + Williams fractal | BTCUSDT spot 1h | 365 d to 2026-11-07 | 81 | 40.7 % | +0.10 → −0.23 | −18.3 % | −24.7 % |
| SMA 20/50 crossover (all-in, no stop) | BTCUSDT spot 1h | 365 d to 2026-11-07 | 95 | – | – | −28.6 % | −25.1 % |

Summary: no setup strategy (stop / target, measured in R) tested so far has a positive expectancy after costs out of sample.

## Daily trend following (spot BTCUSDT, long only, all-in; fee 0.1 %, slippage 0.02 %)
Measured by Calmar = CAGR / max drawdown. Variant chosen on period A (2018-11-30 → 2022-12-31) only; period B (2023-01-01 → 2026-11-07) is the check.
Caveat: EMA 9/21 itself was picked by the user on the whole period, so B is not fully out of sample for the base either.

| Variant | Period A: CAGR / max DD / Calmar | Period B: CAGR / max DD / Calmar | Full 2018-11-30 → 2026-11-07 | Verdict |
|---|---|---|---|---|
| EMA 9/21 crossover (base) | 60.7 % / 61.2 % / 0.99 | 42.2 % / 27.4 % / **1.54** | +2596 %, CAGR 51.4 %, DD 61.2 %, Calmar 0.84, 55 trades, 38 % W | beats B&H on Calmar in B, not on return |
| + min gap 2 % (best in A) | 77.0 % / 45.8 % / **1.68** | 14.0 % / 46.2 % / 0.30 | +1739 %, DD 46.2 %, Calmar 0.96 | picked in A, failed in B (overfit: 11 trades, gap 1 % worse than base) |
| + SMA 200 entry filter | 56.9 % / 47.1 % / 1.21 | 31.0 % / 28.6 % / 1.08 | +1680 %, DD 47.1 %, Calmar 0.93 | lower drawdown, lower return |
| Buy & hold | 39.0 % / 76.6 % / 0.51 | 48.5 % / 53.0 % / 0.92 | +1663 %, CAGR 43.5 %, DD 76.6 %, Calmar 0.57 | |

Robustness of the base: parameter grid (fast 5/9/10/15/20 × slow 21/30/50/100, EMA and SMA) beats B&H on return in 37/40 combos in A but only 1/40 in B; on Calmar 37/40 in A, 17/40 in B. 3 best trades = 80 % of the profit. Other coins (since listing): better than B&H on ETH, SOL, BTC, worse on BNB and XRP.

## Rule-mining experiment with overfitting safeguards (2026-11-08) — BTCUSDT spot, long / cash
Script: `research/rules_experiment.py` (phases `fetch`, `search`, `validate`, `test`, each run separately; raw results in `research/results/`). Data: Binance spot klines with volume, own cache `data/research/` (a few exchange outages in 2017–2018 leave gaps of up to 34 h in 30m/1h).
- Rule space: one or two conditions (from different families) out of RSI(14) < 20 / < 30 / > 70 / > 80, close vs EMA 20 / 50 / 200, return of the last 5 / 20 / 60 candles > 0 / < 0, ATR(14)/price above / below its 100-candle median, volume above / below its 20-candle average, day of week (1d only). Exit after 5 / 10 / 20 candles or when the condition stops holding. **784 rules per interval (1372 on 1d).** Many pairs are redundant (e.g. `RSI>80 & close>EMA200` = `RSI>80`), so a top 10 holds only 4–5 distinct trade sets on 30m / 1h; the protocol was not changed for that.
- Execution: signal at the close → fill at the next open; time exit at the open N candles after entry, next signal from the exit candle's close. Fee 0.1 % per side, no slippage. Calmar = CAGR / max drawdown, equity marked at every open. ≥ 30 trades in the search period.
- Periods: search 2018-01-01…2022-12-31, validation 2023-01-01…2024-12-31, final test 2025-01-01…2026-11-08 (not looked at until the validation was done). ETH not tested (owner's choice).
- Random test: the same search repeated 200× per interval on data where the order of the candles was shuffled (each candle keeps its gap, high / low / close relative to the open and its volume; times stay, so the weekday effect is destroyed too). Percentile = share of the 200 random searches whose k-th best rule is worse than our k-th best.

| Interval | Rules ≥ 30 trades | Best Calmar in search (rule) | Random best: median / p95 | Percentile of our #1 (#10) | Passed validation | Final test |
|---|---|---|---|---|---|---|
| 30m | 708 | 0.99 (RSI>80 & ATR%>med → 20 bars) | 0.28 / 0.80 | **98 % (100 %)** | 0 / 10 | – |
| 1h | 702 | 1.71 (RSI>80 & ATR%>med → 10 bars) | 0.54 / 1.17 | **99 % (100 %)** | 0 / 10 | – |
| 4h | 649 | 1.33 (close>EMA200 & ret20>0 → until false) | 1.12 / 1.99 | 67 % (45 %) | 1 / 10 | 1 / 1 |
| 1d | 980 | 1.77 (RSI>70 & volume>avg → 5 bars, 35 tr) | 1.85 / 2.81 | 46 % (49 %) | 0 / 10 | – |
| 1W | 5 (EMA 200 never available, 261 candles) | 0.60 (volume<avg → 5 bars) | 0.94 / 1.93 | 13 % (–) | 1 / 5 | 0 / 1 |

Benchmarks on the same candles and costs (Calmar; EMA 9/21 = long while EMA9 > EMA21, sell at the next open after it flips):
| Period | Buy & hold | EMA 9/21 30m | 1h | 4h | 1d | 1W |
|---|---|---|---|---|---|---|
| Search 2018–2022 | 0.05 | −0.51 | −0.23 | 0.51 | 0.46 | −0.08 |
| Validation 2023–2024 (B&H +465 %, DD 26–32 %) | 4.2–5.3 (1W 6.2) | −0.32 | 0.63 | 3.41 | 3.59 | 2.73 |
| Final test 2025-01 → 2026-11-08 (B&H −19 %, DD 53 %) | −0.20 | −0.69 | −0.59 | −0.52 | **+0.15** | −0.48 |

Survivors of validation (Calmar > 0 and > B&H), then final test:
| Rule | Search | Validation | Final test | Verdict |
|---|---|---|---|---|
| 4h `RSI>70 & ret60>0` → exit after 10 candles | Calmar 0.62, #9 of 10, random percentile 44 % | 6.26 (B&H 4.58), 71 tr | **+9.1 %, DD 15.6 %, Calmar 0.31, 45 tr, 11 % in market** (B&H −19 %) | passed, but its search score was no better than chance; 1 survivor out of 50 candidates is what luck alone gives; beats B&H in the test mostly by being in cash 89 % of a falling market |
| 1W `volume<avg20` → exit after 5 candles | 0.60 (30 tr), random percentile 13 % | 6.91 (B&H 6.16), 16 tr | −7.0 %, Calmar −0.10, 15 tr | failed; too few trades to mean anything |

Outside the protocol (did not pass validation, but these were the only rules better than chance; chosen before the final test was opened):
| Rule | Search | Validation | Final test |
|---|---|---|---|
| 1h `RSI>80` → exit after 20 candles (same trades with any trend filter) | +147 %, DD 14.6 %, Calmar 1.36, 107 tr, 56 % W, 5 % in market | +63 %, DD 10.6 %, Calmar 2.60, 50 tr, 62 % W | +12.9 %, DD 9.6 %, Calmar 0.70, 28 tr, 46 % W |
| 30m `RSI>80` → exit after 20 candles | +114 %, DD 20.2 %, Calmar 0.81, 182 tr | +37 %, DD 13.7 %, Calmar 1.24, 83 tr | −8.6 %, DD 20.0 %, Calmar −0.24, 57 tr |

Conclusion: of 50 top rules (10 per interval) 2 passed validation and 1 passed the final test — consistent with luck. The only dependence clearly better than chance is short-term momentum on 30m / 1h (buy after RSI(14) > 80, hold ~10 hours on 30m / ~20 hours on 1h). On 1h it stayed positive in all three periods, but it is in the market only ~3–5 % of the time, so it trails B&H by far in bull markets, it failed on 30m in the final test, and 28 test trades are too few to rely on. The random test also destroys volatility clustering, so "better than shuffled" is not proof of a tradable edge on its own. EMA 9/21 on 1d was the only benchmark with a positive Calmar in the final test (+0.15).
