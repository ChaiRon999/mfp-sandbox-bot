# MFP Sandbox Bot - Momentum Sequence
(c) Chai.Ron_999

Trades the Momentum Sequence setup (5m, 5 candles, target 1.5R, long + short) on NAS100, BTC, Gold and Silver (Gold: 3 candles)
in the MyFundedPerps **sandbox** account "API Sandbox 2". Runs on GitHub Actions.

Repo variables (Settings -> Secrets and variables -> Actions -> Variables), all optional:
- `DRY_RUN` = `false` to send orders (default `true`, log only)
- `MARKETS` = e.g. `NAS100,SP500,GOLD` (choices: NAS100, SP500, GOLD, SILVER, BTC)
- `RISK_USD` = dollars lost if the stop is hit (default 100)
- `TP_R` = target in R (default 1.5), `FOLLOWING_CANDLES` = 2-5 (default 5)
- NAS100 and Gold: half closed at +60 NAS points (0.2247%), then stop to entry
- Gold: only setups with sequence volume >= 1.5x the 20-candle average
- `LOCK_AT_R` / `LOCK_R` = BTC and Silver: at +1R move the stop to lock +0.5R (defaults 1.0 / 0.5)
- `NEAR_MISS` = close if price got this share of the way to the target and missed (default 0.9; 1 = off)
- `NEWS_BEFORE` / `NEWS_AFTER` = minutes around red-folder news with no trading (default 2 / 2, plus 1 minute margin); `NEWS_CURRENCIES` (default USD)
- `MAX_LOSSES` = bot losses per day before it stops (default 2)

Secret: `MFP_TEST_KEY` (an `fp_test_` sandbox key).
Strategy logic adapted from "Momentum Sequence Strategy [Herman]" (MPL 2.0).

## Trend bot (API Sandbox 3, FP-24778958) - `trend_bot.py`
Trend continuation on NAS100, 1-minute chart: pullback that touches EMA50, takes out the 20-minute
low/high and closes back with the trend. Stop 50 / target 150 points, max hold 240 minutes.
Skips trades against the 15m trend, in quiet markets and at 04:00-06:00 Israel time.
Strong setups (15m trend with the trade, or price far from the 15m EMA20) risk 2x.
Second signal: Wyckoff upthrust SHORT in a down trend after a correction (1x, same 50/150 exits).
Workflow: `.github/workflows/trend.yml`. Repo variables (optional): `TC_DRY_RUN`, `TC_ACCOUNT_ID`,
`TC_RISK_USD` (default 100), `TC_STRONG_MULT` (default 2), `TC_MAX_LOSSES` (default 0 = no daily limit).
(c) Chai.Ron_999
