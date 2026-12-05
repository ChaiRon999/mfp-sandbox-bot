# MFP Sandbox Bot

Bollinger reversal on NAS100 (15m), 1 micro, trading only a MyFundedPerps **sandbox** account.

- Runs every 5 minutes on GitHub Actions (`.github/workflows/bot.yml`).
- Needs the repository secret `MFP_TEST_KEY` (an `fp_test_` sandbox key). Real keys are refused.
- Starts in dry-run. Set the repository variable `DRY_RUN` to `false` to place sandbox orders.
- Optional variable `WINDOWS_ONLY` = `true` to trade only 18:30–23:00 and 01:00–03:30 Israel time.

Each run's log is in the **Actions** tab.

© Chai.Ron_999
