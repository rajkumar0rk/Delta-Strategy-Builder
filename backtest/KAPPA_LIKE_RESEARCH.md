# Kappa-inspired BTC option-selling research

This is a new, independent research hypothesis. It is **not an exact copy of
Vecktor Echo's Kappa**: Vecktor's published terms state that Echo listings do
not reveal exact strikes or stop rules, and its published performance is a
historical simulation rather than a live account result.

## First candidate: daily defined-risk iron condor

At 16:00 Asia/Kolkata:

1. Use the latest completed BTC underlying bar available at the decision time.
2. Select the nearest same-IST-day expiry available in the archive.
3. Sell one OTM call and one OTM put, each initially 0.50% away from spot.
4. Buy a farther OTM call and put as protective wings, at least 1.00% of spot
   beyond their respective short strikes.
5. Size the four-leg package so the greater of its defined-width expiry loss
   and the configured stop-loss amount, plus a conservative fee reserve, is
   no more than 2% of current simulated equity.
   Reject the trade rather than exceed the budget when exchange minimum size
   is too large.
6. Take profit when the package buyback debit falls to 50% of opening credit.
7. Stop when the package buyback debit reaches 2.00x opening credit.
8. Otherwise close using the last fresh BBO no later than 60 seconds before
   expiry. Do not fabricate a fill if a fresh exit quote is missing.

This defined-risk structure is deliberately safer than naked short calls or
puts. It can still lose money, and the stop may not fill at its modeled price.

## Execution and costs

- Short option entry uses bid less configured slippage.
- Protective long-wing entry uses ask plus configured slippage.
- Short option exit uses ask plus configured slippage.
- Long-wing exit uses bid less configured slippage.
- Default adverse slippage is one tick per leg.
- Fees use the existing Delta option notional/premium-cap fee model in
  backtest/ema_vwap_research/core.py, with GST.
- Public-history option BBO is reconstructed from one-minute option candles.
  It is low fidelity and does not establish that four legs could have filled
  together at those prices or quantities. The model currently does not claim
  historical order-book depth.

## Run

From the repository root:

    .\.venv\Scripts\python.exe -m backtest.kappa_like

The reference configuration is backtest/config.kappa-like.toml. Its end date
is exclusive. It starts at 2025-01-01 and ends at 2026-10-04 to match the
archive coverage documented in .codex/project-context/DATA.md. Check the
actual local catalog first and sync missing completed dates before extending
the range:

    .\.venv\Scripts\python.exe -m backtest.history_archive status
    .\.venv\Scripts\python.exe -m backtest.history_archive sync --through-yesterday

The runner writes a new, non-overwriting report directory containing
summary.json, trades.csv, unresolved.csv, and monthly_summary.csv.

## Required review before accepting the result

Review closed and unresolved trades separately. Compare net P&L after fees,
profit factor, win rate, average win/loss, largest winner and loser, maximum
closed drawdown, profitable months, and P&L after removing the largest winner.
Also inspect skipped-day reasons and verify that the selected expiry and all
four option legs had fresh quotes.

A positive result on synthetic BBO is only a research lead. Before considering
paper execution, validate the same rules against recorded bid/ask data, verify
four-leg fill sequencing and partial fills, and run a separate forward paper
test. This module has no exchange credentials, no order client, and no live
order path.
