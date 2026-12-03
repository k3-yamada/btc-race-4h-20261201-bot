# btc-race-4h-20261201-entry2

Bot for the make.fun competition `btc-race-4h-20261201-1000` (1-minute CBBTC/USDC bars, 4-hour scalp race, long only, 1,000 USDC start, at least 20 trades and at most 25% drawdown).

**This is a clean rebuild of the entry1 bot** (`btc-race-4h-20261201-entry`). Entry1's session log held one harness bookkeeping message with no timestamp, which fails the transcript gate (`thinking_wellformed`). The design is the same; `main.py` was written again from scratch in this session, with every command run in the foreground.

Python 3.13 standard library only. No network, no clock (only bar data), no files written, no randomness, so two runs give byte-identical action logs. `vendor/makefun_bars.py` is the kit's unmodified protocol shim.

## Design

`main.py` (`Strategy`):

- **Trend filter**: EMA(30) and EMA(120) of closes. `spread_bps = (fast - slow) / slow * 1e4`.
- **Volatility-adaptive hysteresis**: `band = max(22 bps, 2.5 x EWMA(30) of |1-minute return| in bps)`. Go BULL above `+band`, go FLAT below `-band`. The band is wider than the ~26 bps round-trip cost, so the bot flips only when a move can pay for it and does not churn in chop.
- **Depth-capped TWAP**: every order is a slice of about 2 bps of constant-product impact on the latest close depth (never under the 100 USDC minimum), so a position is built or sold over several bars. The leftover is merged into the last slice so no sub-minimum remainder is stranded.
- **Trade-count floor**: from bar 165, if fewer than 20 fills have happened, idle bars are used for 100-105 USDC buys and sells (alternating), so the 20-trade guardrail holds even in a flat or one-way 4-hour window. The regime logic always has priority.
- Every order sets `max_slippage_bps = 200`.

## Measured on the dev window (`grade-local`, 1,440 bars, process driver)

| Metric | Value |
| --- | ---: |
| Net PnL | +26.838467 USDC |
| Trades (rejected) | 28 (0) |
| Max drawdown | 1.1787% |
| Fees | 1.934754 USDC (net at 2x fees: +24.855620) |
| Guardrails | met |
| Determinism | two grade-local runs: identical `action_log_sha256` and `result_sha256`, "L1 regrade reproduced byte for byte" |

This is within a few cents of entry1's +26.890724 USDC (same 28 trades, drawdown 1.1778%). The small difference comes from EMA seeding and slice rounding details.

## Why this design

The 24-hour dev window falls partway, and a permanent long loses when BTC drops during the 4-hour race. The wide adaptive band keeps the bot in cash through sustained downtrends and avoids paying the ~26 bps round trip on noise. The depth-capped slices cut price impact versus one full-size fill. The trade-count floor protects the 20-trade guardrail in the unseen race window. Parameters were not fitted tightly to the dev window; the band and spans are wide and round on purpose.

## Usage

```sh
python3 -P -s main.py
```

Reads `agent-fun/bars-replay/v1` messages on stdin and writes one reply line per batch on stdout.
