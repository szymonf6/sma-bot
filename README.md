# SMA Crossover Bot

Backtester and live paper-trading bot for a moving-average crossover strategy on Bitcoin.

- Fast SMA crosses **above** slow SMA → BUY (all-in)
- Fast SMA crosses **below** slow SMA → SELL (all to cash)
- Prices come from **Binance public market data**. No API key and no account needed.
- Paper trading only. Nothing is ever sent to an exchange.

## Run

Needs Python 3.9+, no extra packages.

```bash
python app.py          # real Binance prices
python app.py --demo   # simulated prices, works offline
```

Open http://localhost:8000

## Backtest tab

1. Pick the symbol (e.g. `BTCUSDT`, `ETHUSDT`), candle size, period, SMA lengths, fee and slippage.
2. **Run backtest** shows the price chart with buy/sell markers, equity vs. buy & hold, drawdown, win rate, fees and every trade.
3. **Compare settings** tests many fast/slow pairs on the same period. Click a row to load it.

How fills work: the signal is taken on a candle's close, the trade is filled at the **next candle's open** plus slippage and fee. This avoids look-ahead bias.

Downloaded history is cached in the `data/` folder, so the next run on the same symbol and candle size only fetches new candles. Limit: 200,000 candles per run (about 4.5 months of 1m candles or years of 1h).

**Avoid overfitting:** the best row in "Compare settings" is the best on that past period, not necessarily in the future. Find a setting on one period (e.g. 90 days ago to 30 days ago), then check it on a different one.

## Indicators & exits

All indicators are calculated locally from the candles. Nothing extra is downloaded.

| option | what it does | try |
|---|---|---|
| Average type | SMA or EMA for the fast/slow pair. EMA reacts faster. | EMA 9/21 |
| Min gap % | A cross only counts once the averages are this far apart. Fewer back-and-forth trades. | 0.1–0.5 |
| Trend filter SMA | Buy only when price is above this long SMA. Skips buys in downtrends. | 200 |
| RSI length / Buy only if RSI < | Skip buys while RSI is above the limit (overbought). | 14 / 70 |
| Stop-loss % | Sell if price falls this far below the buy price. | 2–5 |
| Trailing stop % | Sell if price falls this far below the highest close since buying. | 3–8 |

0 turns an option off. If a filter blocks a buy at the golden cross, the bot keeps waiting
and buys once the filter passes, as long as the fast average is still above the slow one.
After a stop-loss it waits for a fresh golden cross.

Chart extras (display only): Bollinger Bands (20, 2), RSI and MACD (12, 26, 9) in the lower panel.

## Live paper tab

- Checks the price every 10 s, evaluates the crossover once per closed candle.
- **Pause trading**: no new buys. Sells (cross, stop-loss, trailing stop) still run.
- **Settings**: indicators and exits (or "Copy from backtest"), SMA lengths, candle size, fee, slippage, check interval, account reset.
- The paper account, trades and activity are saved in `paper_state.json` and survive a restart.

## Notes

- Prices are in USDT, which tracks USD within a fraction of a percent.
- If `api.binance.com` is unreachable, the bot automatically uses Binance's market-data mirror `data-api.binance.vision`.
- The chart library and fonts load from the internet the first time the page opens.
