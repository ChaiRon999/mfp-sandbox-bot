# MFP Sandbox Bot - Momentum Sequence
(c) Chai.Ron_999

Trades the Momentum Sequence setup (5m, 5 candles, target 1.5R, long + short) on NAS100, S&P 500, BTC and Gold (Gold: 3 candles)
in the MyFundedPerps **sandbox** account "API Sandbox 2". Runs on GitHub Actions.

Repo variables (Settings -> Secrets and variables -> Actions -> Variables), all optional:
- `DRY_RUN` = `false` to send orders (default `true`, log only)
- `MARKETS` = e.g. `NAS100,SP500,GOLD` (choices: NAS100, SP500, GOLD, SILVER, BTC)
- `RISK_USD` = dollars lost if the stop is hit (default 100)
- `TP_R` = target in R (default 1.5), `FOLLOWING_CANDLES` = 2-5 (default 5)
- `LOCK_AT_R` / `LOCK_R` = at +1R move the stop to lock +0.5R (defaults 1.0 / 0.5)
- `MAX_LOSSES` = bot losses per day before it stops (default 2)

Secret: `MFP_TEST_KEY` (an `fp_test_` sandbox key).
Strategy logic adapted from "Momentum Sequence Strategy [Herman]" (MPL 2.0).
