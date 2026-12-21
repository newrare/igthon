# `open_morningline` — the straightest morning lines, at 09:45

Source: [src/entry/open_morningline.py](../../src/entry/open_morningline.py),
[src/stops/stop_day.py](../../src/stops/stop_day.py),
[src/exit/zones/daytrail.py](../../src/exit/zones/daytrail.py).

A day trade built on "quality over quantity": once a day, at 09:45 Paris, open
the few markets whose morning traced a straight line, follow each with a fixed
trailing stop and no target, and close what is left at 20:00 UTC.

> **Not a proven edge.** This selection exists to measure the rule on new data,
> in demo. See [What was measured](#what-was-measured).

## The rule

| Step   | Rule                                                                                         |
| ------ | -------------------------------------------------------------------------------------------- |
| When   | Once a day, on the candles stamped 09:44–09:46 Paris; the orders go out at about 09:46       |
| Line   | Least-squares line through the mid closes of the last 105 minutes (08:00 → 09:45), R² ≥ 0.6  |
| Side   | The slope of the line: BUY a rising line, SELL a falling one                                 |
| Cost   | Spread ≤ 0.25 ATR of 15-minute bars (hard gate)                                              |
| Which  | The three straightest lines (highest R²); fewer when fewer qualify, none on a day without    |
| Weight | Each trade is brought to 200 € of risk at its stop, by whole multiples of the minimum size   |
| Stop   | `stop_day`: 2 ATR15 from the close-out price (under the bid for a BUY, above the offer)      |
| Exit   | `daytrail`: the stop follows the best price at that same distance, frozen at open; no target |
| Clock  | `daytrail` closes the position at 20:00 UTC on the day it opened                             |

One decision a day (`one_series_per_day`): once anything has been opened, the
selector stays shut until the next day. A market whose euro risk is unknown,
above 300 € at the minimum size, or below 10 € is left out.

## Configuration

```ini
OPEN_STRATEGY=open_morningline
STOP_STRATEGY=stop_day
CLOSE_ZONESTART=daytrail
CLOSE_ZONEMARGE=daytrail
CLOSE_ZONESECURE=daytrail
CLOSE_ZONEPROFIT=daytrail
ALLOW_SAME_DAY_REOPEN=false
ALLOW_RECOVERY_REVERT=false
```

`ALLOW_RECOVERY_REVERT` must be `false`: reversing a stopped trade was measured
at −0.19 ATR15 per reversal (t −3.0) on the same archive.

The bot must be running, with its candle buffers filled, from 08:00 Paris at the
latest: a market with less than 61 candles in the 105-minute window is skipped,
and the day is skipped when fewer than 10 markets are ready.

## Stop — `stop_day`

`StopFar` at a quarter of its distance: 2 ATRs of 15-minute bars
(`estimated_timeframe_atr`), measured from the close-out price so the spread is
not part of the distance on either side.

## Close — `daytrail`

Registered in the **four** zone registries: the rule does not depend on where
the price sits relative to break-even.

- The stop is `best close-out price since the open − opening distance` (highest
  bid for a BUY, lowest offer for a SELL). The distance is the one the position
  opened with (`StopContext.open_stop_distance`), never the live ATR.
- The stop is pushed in steps of 5 % of that distance (0.1 ATR15).
- At 20:00 UTC the position is closed with `reason_close = day_end`. The clock
  is the feed's: the candle stamped 19:59 completes at 20:00.
- A position whose opening stop is unknown (adopted, legacy) trails at 2 live
  ATR15.

## Risk

| Figure                             | Value                                    |
| ---------------------------------- | ---------------------------------------- |
| Trades a day                       | 0 to 3 — 1.2 on average, none on 1 day/2 |
| Planned risk per trade             | 200 € (133 € to 300 € after rounding)    |
| Planned risk of a full day         | 600 € (900 € at the rounding ceiling)    |
| Hard ceiling per order             | 400 € (`max_position_risk_eur`)          |
| Worst replayed day                 | −2.75 R (about −550 €)                   |
| Largest replayed drawdown          | −7.6 R (about −1 500 €)                  |
| Trades stopped at the opening stop | 2 % — the trailing stop exits the others |

A real stop-out costs 1.3 to 1.5 times the planned figure (spread, broker
cushion, contract value estimate): see `euro_stop` in
[close_zoneprofit.md](close_zoneprofit.md).

## What was measured

Archive W24–W48 (2026-06-11 → 2026-11-24, 119 business days), research engine,
2026-12-02. R = the opening risk of the trade, spread included.

| Variant                                                        | Trades | Per trade | t    |
| -------------------------------------------------------------- | ------ | --------- | ---- |
| Research rule: 09:45, every qualifying market, afternoon known | 161    | +0.149 R  | 1.44 |
| Without the hindsight filter (days with a short afternoon)     | 213    | +0.084 R  | 0.90 |
| Same, entry at 09:46 and stop pushed in steps of 0.1 ATR15     | 234    | +0.042 R  | 0.50 |
| **Same, three straightest lines only (this module)**           | 143    | +0.112 R  | 1.23 |
| This module replayed by the project backtester (17:00 UTC end) | 165    | +0.073 R  | —    |

- The first line is the figure the idea was found on; it dropped ten days whose
  afternoon was not fully recorded (52 trades, −6.2 R). The bot cannot know that
  at 09:45, so the lines below it are the ones that count.
- The result moves with the minute: the three-line cap gives +0.155 R at 09:45,
  +0.112 R at 09:46, +0.148 R at 09:47. The straighter the line the better
  (cap 2: +0.29 R at 09:45), which is why the cap ranks on R².
- Two days (2026-11-03 and 11-04) carry 9 of the 16 R of the capped variant.
- With a **random side** the same stop and exit lose 0.04 R per trade (972
  market days): the exit shapes the day (small losses, a few large gains), the
  selection alone has to pay for the cost.
- Trailing on the live ATR instead of the frozen distance halves the result
  (+0.065 R against +0.149 R on the first line).
- The same line rule at 10:45 … 15:45 gives −0.11 to +0.04 R: nothing shows
  that 09:45 is more than the best of seven tries.

About 280 new trades (close to a year at 1.2 trades a day) are needed to tell
+0.1 R from zero.
