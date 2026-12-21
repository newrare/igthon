# `open_basket` — the 10:00 basket of three unrelated markets

Once a day, from 10:00 Paris, open the three markets whose morning moved the most
and the most cleanly, one per asset class as far as the day allows, each sized to
the same euro risk; protect them with a far stop; close the **whole book** as soon
as it is one quarter-hour ATR green. If the book is still open at 11:00 the dashboard asks you to decide
for the day, and at 17:30 it alerts you again: nothing is closed by the clock.

It is a full profile made of three parts, each selected in `.env`:

```bash
OPEN_STRATEGY=open_basket
STOP_STRATEGY=stop_far
CLOSE_ZONESTART=basket
CLOSE_ZONEMARGE=hold
CLOSE_ZONESECURE=hold
CLOSE_ZONEPROFIT=basket
OPEN_MODE=auto      # notify = the bot proposes the three, you open them
```

## Measured — not an edge

Daily-basket replay, 2026-10-23, archive W24–W42 (54 usable days: the bot was not
recording at 10:00 on the others). Unit: one ATR of 15-minute bars per position,
net of the spread.

- No selection rule beats a coin flip on the same three markets: best
  z = +1.61 over 96 variants (4 selections × 3 stops × 8 exits).
- The book goes green at some point on 93 % of days (median 10:09) — but a coin
  flip does too (87 %): that is the random walk, not the selection.
- Closing at the first positive sum loses (−0.42 ATR15 per day): 50 small wins
  (+0.35) against 4 days that never recover (−10.1 on average, worst −19.2).
- The frozen variant (this profile: target +1 ATR15, stop 8 ATR15) made
  +0.14 ATR15 per day, z = +1.53 — not significant.
- With a daily standard deviation of ~7.5 ATR15, ~220 days are needed to confirm
  +1 ATR15 per day, ~900 for +0.5. Only forward trading can tell.

## Entry — `open_basket`

[`src/entry/open_basket.py`](../../src/entry/open_basket.py), a cross-epic ranker
(`cross_epic_selection`), two-sided.

The basket is a **ranking, not a pass/fail test on the move**: as long as three
markets can be scored, three are opened. Variety comes first, then cost, then
score. The one hard refusal is the cost: a market whose spread is above
1 × ATR15 is not a candidate (see [Cost](#cost--no-market-above-one-atr15-of-spread)).

| Step       | Rule                                                                                                   |
| ---------- | ------------------------------------------------------------------------------------------------------ |
| Window     | from 10:00 to 11:00 Paris (a late start still opens the day's basket); every epic stays flat otherwise |
| Live       | only a market that printed a candle in the last 10 minutes is ranked                                   |
| History    | at least 60 one-minute candles since 08:00 Paris                                                       |
| Score      | `ER(morning) × abs(move) / ATR15`, the move measured from the 08:00 open to now                        |
| Side       | the side of the move: a rising morning is bought, a falling one sold                                   |
| Settle     | nothing is chosen while the newest candidate candle is the first of the window (10:00)                 |
| Cost       | markets with spread ≤ 0.25 × ATR15 are considered before the others, in each pass                      |
| Too dear   | a market with spread > 1 × ATR15 is not scored: never in the basket, not even as a spare               |
| Weight     | each leg is sized to 400 € at its far stop; a market above 600 € at the minimum size is left out       |
| Same bet   | never together: a shared currency, two indices, two metals, two energies, two listings of one market   |
| Pass 1     | a market unrelated to those taken, morning \|corr\| ≤ 0.3                                              |
| Pass 2     | if none: a *linked* market allowed (index + metal, gold or silver + a dollar pair), \|corr\| ≤ 0.3     |
| Pass 3     | if none: same, \|corr\| ≤ 0.6                                                                          |
| Pass 4–5   | if none: a second currency pair (no shared currency) or agricultural market, \|corr\| ≤ 0.3 then 0.6   |
| Basket     | one market at a time, the passes re-read after each order: a refused order is replaced                 |
| Once a day | `one_series_per_day`: once anything has been opened today, the selector opens nothing more             |

### Variety — what counts as the same bet

The relation between two markets is read from the epics
([exposure.py](../../src/core/exposure.py)), not from one morning's curves. On
2026-10-26 the first live basket was DAX + EUR/JPY + EUR/GBP, both pairs bought:
one bet on the euro, which two hours of one-minute returns had not caught.

The grades come from a measurement (2026-11-20): same-day five-minute returns,
10:00–17:30 Paris, archive W24–W46, mean absolute correlation per kind of pair.
Two unrelated markets sit at 0.11–0.25.

| Pair                                                   | Mean \|r\| | Pairs | Grade     |
| ------------------------------------------------------ | ---------- | ----- | --------- |
| two listings of one underlying                         | 0.97–1.00  | 160   | same      |
| two metals (gold and silver)                           | 0.80       | 36    | same      |
| two indices of one region                              | 0.67       | 966   | same      |
| two indices of two regions                             | 0.52       | 2679  | same      |
| two currency pairs sharing a currency                  | 0.50       | 8639  | same      |
| two energies (crude + heating oil 0.78, + natgas 0.33) | 0.41       | 261   | same      |
| an index and a metal                                   | 0.42       | 1114  | linked    |
| gold or silver and a pair carrying the dollar          | 0.40       | 896   | linked    |
| a US index and a pair carrying the dollar              | 0.30       | 621   | unrelated |
| two agricultural commodities                           | 0.29       | 437   | alike     |
| two currency pairs with no common currency             | 0.26       | 12810 | alike     |
| a Japanese index and a yen pair                        | 0.22       | 2070  | unrelated |
| a European index and a euro pair                       | 0.20       | 1888  | unrelated |

Two indices of different regions co-move as much as two pairs sharing a currency:
the region tag alone let the Dow sit beside the DAX. An asset class in
`ONE_BET_CLASSES` (index, metal, energy) now counts as one bet. The morning
correlation is kept on top (the absolute value: a hedge is refused as well as a
duplicate), because it catches what the epic cannot say.

### Cost — no market above one ATR15 of spread

The 0.25 × ATR15 ceiling only orders the ranking, and variety is read before
cost: a dear market unrelated to the legs already taken comes before a cheap one
that is linked to them. On 2026-12-14 the sixteen cheap markets were all the same
bet as USD/JPY and crude oil, or linked or correlated to them, and the third leg
was the dearest of the 36 candidates: Crypto 10, spread 80 points = 2.62 ATR15.
It was sold, the market fell 21 points (+20 €), and the leg was closed with the
book at −55 €: the spread cost 74 €. The book closes around one ATR15 of gain, so
a leg that starts more than one ATR15 under water cannot pay.

`evaluate` now returns nothing for a market whose spread is above
`max_candidate_spread_atr` (1 × ATR15): it is neither ranked nor kept as a spare.
On 2026-12-14 that leaves out 5 of the 36 candidates (SEK/JPY 1.19, ZAR/JPY 1.45,
Hong Kong 1.69, Hang Seng Tech 1.96, Crypto 10 2.62).

Live basket legs, 2026-10-23 → 12-14, by spread as a share of the opening stop
distance (the stop sits 8 × ATR15 away, plus the spread on a sold leg, so
1 × ATR15 of spread is 11 to 12.5 %):

| Spread ÷ stop distance | Legs | Winners | Result   |
| ---------------------- | ---- | ------- | -------- |
| under 2.5 %            | 62   | 42      | +1 504 € |
| 2.5 to 5 %             | 10   | 8       | −40 €    |
| 10 % and above         | 3    | 0       | −144 €   |

The three legs of the last line are Crypto 10 (24.8 %), corn on 2026-10-27
(18.7 %) and Hong Kong on 2026-11-13 (12.6 %). Three legs prove nothing by
themselves; the rule rests on the arithmetic above, not on this table.

### Three markets — the spare

Until 2026-11-20 the ranking was cut to three before the first order, so an order
the broker refused left a hole: on 2026-11-18 GBP/USD was bounced and the basket
stayed at two. The scheduler now asks the strategy before each order
(`next_pick`), with what was really opened: a refused market is replaced by the
best one that fits the others — a pair sharing the dollar with GBP/USD is
acceptable again once GBP/USD is known not to be in the book.

A basket of fewer than three is still possible when the day has fewer than three
markets that can stand together, or when the broker refuses the spares too.

### Weight — the same euro risk on each leg

Each leg used to be dealt at IG's minimum size, whatever that size is worth: on
2026-11-20 the basket carried 367 € on EUR/USD beside 68 € on the TOPIX, on
2026-11-04 872 € on CHF/JPY beside 113 € on gold. On the archive the heaviest leg
weighed 4.2 times the lightest on a median day, 16 times on one day in ten.

`filter_by_risk` now prices every candidate — its far stop (8 × ATR15) times the
euro value of a point at the minimum size — and sets the whole multiple of the
minimum size that brings the leg closest to `leg_risk_eur` (400 €). A market
already above 1.5 times that at the minimum size (600 €: the Nikkei future, most
yen crosses on a lively morning) is left out, because a leg can only be scaled
up. Every leg therefore ends between 267 and 600 €; on the archive the heaviest
weighs 1.4 times the lightest on a median day, 2.0 times at worst.

400 € is what the live three-leg baskets carried per leg on average at the
minimum size (1 174 € per basket, 2026-10-23 → 11-20). The basket's risk at its
stops stays where it was (median 1 253 € against 1 119 €), with a ceiling it did
not have (1 575 € against 4 209 €). To change the stake, change `leg_risk_eur`
in [open_basket.py](../../src/entry/open_basket.py): the book target follows
(mean `euro_stop` ÷ 8, about 50 €).

Three guards stand behind the multiplier:

- a market that would need more than 12 minimum sizes is left out — an estimate
  that small is not one to multiply on;
- the order itself is refused above 800 € of worst-case risk
  (`max_position_risk_eur`, twice the target), measured by the execution layer on
  the live contract value, the quantity and the broker stop — the multiplier comes
  from an estimate, this check does not;
- a market whose order was refused is not tried again that day.

In `OPEN_MODE=notify` the signal carries the size: the dashboard open that
answers it deals the same multiple.

### Timing — 10:00, not before, on today's candles

- **Settle** (2026-10-29): the 30-second selection tick at 10:01:00 ran while the
  10:00 candles were still arriving. Only the Nikkei held its in-window candle, so
  the basket opened with one market. The basket is now chosen once a candidate
  holds the 10:01 candle (about 10:02).
- **Yesterday's buffer** (2026-11-05, -17, -19): the basket opened at 08:00. The
  window is read on the candle clock, and the buffers read were yesterday's: after
  a basket closed in profit between 10:00 and 11:00 the risk tier moved up and the
  watched list changed; at 08:00 the next day the tier moved back, the same
  markets returned with the buffer they had left — ending inside the 10:00–11:00
  window — and were ranked before a single new candle had arrived. The orders were
  priced on the previous day's levels and most were refused. The scheduler now
  empties a buffer older than its own window and ranks only markets that printed
  in the last ten minutes ([DATAFLOW.md](../DATAFLOW.md#6-load-bearing-invariants)).
- **Feed scale** (2026-11-06 → 11-20): IG's feed started quoting every
  `CS.D.*.CFD.IP` pair in points (GBP/USD at 13098.7). The stops computed from
  those candles were sent 100 to 10 000 times too far and every such order was
  refused (`ATTACHED_ORDER_LEVEL_ERROR`): no `.CFD.IP` pair was opened in those
  two weeks, which is why most baskets had one or two legs. Candles are now
  brought back to the dealing scale as they arrive
  ([DATAFLOW.md](../DATAFLOW.md#2-ingestion--what-ig-sends-and-what-we-keep)),
  and an order whose buffer price is a power of ten away from IG's own is not
  sent. The rows stored in the meantime are rewritten by `make rescale`.

Each selection logs one `Basket ranking:` line (candidates, how many are cheap),
one `Basket: skipping …` line per market left out for its weight, and for each
order a `Basket pick n/3:` line (side, class, score, multiplier) preceded by the
better-ranked markets it passed over, with the reason.

### Measured — the new selection against the previous one

Replay of 2026-11-20: both selections on the same archived mornings (W24–W47,
candles brought back to the dealing scale), the production exit run minute by
minute, legs still open marked at 17:30, days with a feed outage over an hour left
out. Euros are estimates (contract table × quantity).

| Per day, exit `basket`                  | Previous        | New             | New − previous, paired |
| --------------------------------------- | --------------- | --------------- | ---------------------- |
| ATR15 units, equal weights (81 days)    | −0.57 (sd 4.52) | +0.06 (sd 3.57) | +0.63, t = +1.75       |
| Estimated € (73 / 81 days)              | −52 € (sd 319)  | +7 € (sd 167)   | +56 €, t = +1.69       |
| Worst day, €                            | −1 614 €        | −688 €          |                        |
| Heaviest ÷ lightest leg, median / worst | 4.2 / 33        | 1.4 / 2.0       |                        |
| Days with two markets of one class      | 7 of 101        | 1 of 101        |                        |

- **No regression, and no edge.** The difference is positive under both exits
  (`basketlock`: +0.62 ATR15, t = +1.73; +54 €, t = +1.65) and never reaches
  t = 2. The variety rules alone, at the minimum size, give +0.27 ATR15 per day
  (t = +1.08). The warning at the top of this page stands.
- **What does change is the shape of the day.** Equal legs halve the day-to-day
  spread in euros and the worst day, because no single leg carries the book any
  more.
- Eight days are missing from the previous selection's euro line: one of its legs
  was priced above 3 000 € at the minimum size, which the replay discards as
  unreliable. The new selection never takes such a market.

## Stop — `stop_far`

[`src/stops/stop_far.py`](../../src/stops/stop_far.py): the initial stop sits
8 × ATR15 from the entry. It is a catastrophe stop, not a management stop; on the
replay it fired on 8 of 162 legs. The quantity does not shrink with the stop, so
the euro risk per position (`euro_stop`) is several times what the usual
2.5 × ATR(1 min) stop carries: about 400 € a leg, by construction (see
[Weight](#weight--the-same-euro-risk-on-each-leg)).

ATR15 is `estimated_timeframe_atr` ([indicators.py](../../src/core/indicators.py)),
shared by the entry and the stop. The buffer only holds today's candles (cleared
and rehydrated each morning), so after a late start there are few quarter-hour
bars at 10:00: on 2026-10-26 the bot came up at 08:26 and every market had six
bars, which the first version (8 true ranges required) read as "no ATR" — no
market was scored. ATR15 is now measured on as few as five bars, and below that
the one-minute ATR × √15 stands in. Both were checked against the full 14-bar
measure on 575 archived mornings: median ratio 1.01 (five bars) and 1.03 (scaled
one-minute ATR).

## Close — `basket`

[`src/exit/zones/basket.py`](../../src/exit/zones/basket.py), selected in zone 1. It
makes the close profile group-aware: one decision per monitor tick for the whole
book, applied to every position whatever its zone.

| When                       | Decision                                                           |
| -------------------------- | ------------------------------------------------------------------ |
| book > target              | close every position (`basket_win`)                                |
| 11:00 or later, still open | one review notification per day; the automatic close keeps running |
| 17:30 or later, still open | one close alert per day; nothing is closed, the target still runs  |
| otherwise                  | hold — no stop ever moves                                          |

- **Book** = the open positions valued at their live close-out price (the spread is
  already paid) + what the day has already banked, so a leg stopped out earlier
  still counts against the other two. Each figure is shaved by 2 % for the gap
  between our euro arithmetic and IG's.
- **Target** = one ATR15 of an average leg in euros: the mean `euro_stop` of the
  open positions ÷ 8 (the `stop_far` multiple). If one position has no `euro_stop`
  the target is unknown and the book only closes by its stops or by hand.
- **Manual target**: the dashboard OPEN tile shows the target with a ✎ button to
  type another figure (e.g. `+10` to take a small gain, `-50` to cap the day's
  loss) and a ↺ button back to the automatic one (`POST /api/basket/target`,
  body `{"euro": 10}` or `{"euro": null}`). It is written on every open leg
  (`position.basket_target_euro`), so it survives a restart and ends with the
  series. `basketlock` uses the same target for its lock instant.
- `CLOSE_ZONEPROFIT=basket` is a plain hold, so a leg running far into profit is
  not trailed out of the basket on its own.

The review reaches the dashboard through the entry-signal channel (desktop
notification, chime, tab badge, a REVIEW card in the signals section — also in
`OPEN_MODE=auto`). Its epic is the worst leg: clicking it opens that chart. You
then close by hand, or let the basket run to its target. The 17:30 close alert
uses the same channel; the basket is then carried overnight unless you close it.

## Close — `basketlock` (variant)

[`src/exit/zones/basketlock.py`](../../src/exit/zones/basketlock.py), selected with
`CLOSE_ZONESTART=basketlock` (keep `CLOSE_ZONEPROFIT=basket`). Same book, same
target, same instant as `basket`; what changes is what happens at that instant.
Instead of closing every leg, it keeps what the book has earned behind stops.

| At the lock instant (book > target)   | Decision                                                      |
| ------------------------------------- | ------------------------------------------------------------- |
| a leg is losing — **bank** mode       | close every winner (`basket_bank`); tight stop on every loser |
| every leg is winning — **trail** mode | close nothing; tight stop on every leg                        |
| the stops cannot keep the day green   | close every position, as `basket` does (`basket_win`)         |

| After the lock | Decision                                                                                |
| -------------- | --------------------------------------------------------------------------------------- |
| bank mode      | a loser is closed as soon as it is positive (`basket_recover`); its stop is placed once |
| trail mode     | every stop keeps following its market, each leg runs until its own stop is hit (`stop`) |

- **Tight stop** = the live close-out price minus one adverse-noise band of the
  market (2 σ of its last 20 one-minute adverse steps), never closer than IG's
  minimum stop distance. The broker order rests one spread plus its usual cushion
  beyond it.
- **Floor** = what the day books if every stop is then hit: the day's banked
  result + the legs closed now + every other leg at its stop. A stop is valued
  where it would really fill (half the gap to the broker order further), shaved
  by 2 %, and a leg that loses there counts 1.5 times: the banked figures are
  IG's, the open legs are an estimate that runs short of what IG books. The lock
  is only taken while the floor is strictly positive.
- **No memory.** The mode is read back each tick from what survives a restart: a
  `basket_bank` / `basket_recover` close recorded today means bank mode, a floor
  already positive at the resting stops means trail mode.
- The 11:00 review is skipped once the book is locked; the 17:30 alert still
  fires while a leg is open. The dashboard's "at planned stops" line shows the
  floor once the book is locked.
- In bank mode the loser's stop does not follow the price: a stop trailed one
  noise band behind a leg is hit long before that leg climbs back to zero.

### Measured — no better than `basket`

Replay of 2026-11-20: the production close profile run minute by minute on the
same legs, once with `basket`, once with `basketlock`; legs still open are marked
at 17:30, days with a feed outage over an hour are left out. The decisions are
taken on minute closes, as the live monitor does; a resting broker order fills
inside the minute.

| Sample                                           | Days | Lock taken | `basketlock` − `basket`      | t     |
| ------------------------------------------------ | ---- | ---------- | ---------------------------- | ----- |
| Live baskets 10-23 → 11-19, real legs, est. €    | 18   | 15 of 16   | −77 € (−4.3 € per day)       | −0.40 |
| Archive W24–W47, ranker's basket, 1 unit = ATR15 | 81   | 13 of 64   | +0.95 ATR15 (+0.012 per day) | +0.53 |
| Same, IG minimum size, est. €                    | 54   | 19 of 42   | +122 € (+2.3 € per day)      | +1.21 |

- The signs disagree and no sample reaches t = 2: the lock neither helps nor
  hurts in a measurable way. The basket's own day-to-day spread (145 € live,
  4.5 ATR15 on the archive) is twenty times the difference between the two exits.
- **The lock is rarely affordable at equal weights.** A tight stop costs a median
  0.67 ATR15 per leg (IG's minimum distance plus the fill; 60 legs, W36–W39)
  against a book target of 1 ATR15, so on the archive four lock instants in five
  fall back to closing everything. Live it is taken far more often because the
  legs are not equal in euros: one large leg carries the book.
- **Bank mode is a coin flip.** Locked losers closed back in profit versus
  stopped: 2 against 8 on the live baskets, 7 against 4 and 10 against 9 on the
  archive.
- **Trail mode is rare and uneven.** Seven days in all; on the live baskets five
  of six did worse than closing (a trailed leg is stopped within minutes) and one
  did +150 € better (2026-11-04, the Dow kept running).
- Stops hit during a feed hole are not seen by the replay, which favours
  `basketlock` slightly.

## Close — `basketguard` (13:00 risk limiter)

[`src/exit/zones/basketguard.py`](../../src/exit/zones/basketguard.py), selected with
`CLOSE_ZONESTART=basketguard` (keep `CLOSE_ZONEPROFIT=basket`). It is `basketlock`
until 13:00 Paris. A book that has not locked by then is judged **leg by leg,
once**, to bound what the afternoon can still cost. The book target stays in
force afterwards: a book that turns green enough still locks as `basketlock` does.

| Leg at 13:00, in ATR15 of its market                                     | Decision (`position.basket_guard`)                            |
| ------------------------------------------------------------------------ | ------------------------------------------------------------- |
| positive or flat: value ≥ −0.5                                           | `stop` — stop moved 0.25 ATR15 under the leg's low since open |
| coming back: below −0.5, more than a third of its range above its low    | `stop` — same                                                 |
| only losing (below −0.5, bottom third of its range), 5-day trend against | `cut` — closed at once (`reason_close` = `basket_guard`)      |
| only losing, 5-day trend with the position                               | `keep` — stays on its far stop                                |
| only losing, 5-day trend unknown                                         | `unknown` — stays on its far stop                             |

- **Value, low, range** = the leg's close-out P&L now, and its lowest and highest
  since the open (`position.euro_min` / `euro_max`, refreshed every 20 s by the
  position sync), divided by one ATR15 of the leg (opening stop distance ÷ 8).
- **Five-day trend** = mid price at 10:00 Paris today against 10:00 seven calendar
  days earlier (eight, then nine, when the bot recorded nothing that day), each
  read from the last candle closed in the half hour before (`candle` table, then
  the weekly archive in `dumps/`). It is against a BUY when the market fell,
  against a SELL when it rose. A missing price, or a move above 50 % (a
  price-scale fault in the stored candles), reads as unknown.
- **The stop is fixed**, not trailed: its level is frozen when the leg is judged
  (`position.basket_guard_stop`) and re-sent on later ticks only until the stop
  rests on it. When the market is closer to it than IG's minimum stop distance,
  the stop is placed at that distance and follows the market up to the frozen
  level, never beyond.
- **Judged once.** The decision is written on the leg before anything is sent to
  the broker, so a restart does not judge it again; if that write fails, the pass
  is abandoned and the leg is judged on the next one. A leg opened at or after
  13:00 is never judged, nor is a position adopted from the broker (its stop is
  not eight ATR15). A `cut` whose close the broker refused is retried on every
  tick.
- **The lock ignores the limiter's stops.** `basketlock` reads "already locked,
  trail mode" from a floor that is positive at the resting stops. A leg still on
  the stop the limiter gave it is shown to it on its opening stop, so a gain
  banked earlier cannot turn a book that never reached its target into a
  trailed one. A stop a lock moved further is read as it is.
- **Switch hour**: `BASKET_GUARD_SWITCH` in `.env` (`HH:MM`, Paris), 13:00 by
  default.
- Every decision is logged (`Basket guard: <epic> <side> -> <decision>`), and the
  trend that was read (`Basket guard trend <epic>: …`).

### Measured — the first exit rule with a consistent sign, not a proven edge

Replay of 2026-12-03: the production 10:00 basket, 400 € legs, 73 days, minute
paths, legs still open marked at 17:30, against the plain `basket` exit
(−20.3 € per day on that sample). "Drift-free" averages the eight buy/sell
patterns of the three legs.

| Rule from 13:00                                   | € per day | vs `basket` | t     | Drift-free     |
| ------------------------------------------------- | --------- | ----------- | ----- | -------------- |
| stop under the low only                           | −6.2      | +14.1       | 2.28  | +7.7 (t 1.49)  |
| cut only-losing legs, 1-day trend against         | −18.8     | +1.6        | 0.33  | +7.7 (t 1.93)  |
| cut only-losing legs, 5-day trend against         | −7.6      | +12.7       | 1.75  | +15.0 (t 3.58) |
| placebo: cut when the 5-day trend is with the leg | −27.0     | −6.6        | −0.93 | 0.0 (t 0.01)   |
| cut every only-losing leg                         | −17.0     | +3.3        | 0.26  | +14.5 (t 2.18) |
| **stop under the low + 5-day trend against**      | **+4.5**  | **+24.8**   | 2.85  | +20.7 (t 3.07) |

- Days below −300 €: 8 → 6. Seventeen days change: 13 better, 4 worse (the worst
  by 60 €), three days carry +912 € of the +1 814 €.
- **13:00 is the best of five hours tried.** Switching at 11:00, 12:00, 14:00 or
  15:00 gives +1.1, +7.8, +5.3 and +12.2 € per day (t ≤ 1.2). Marked at 21:30
  instead of 17:30: +9.2 € per day (t 1.08). Expect that order of size.
- **About 150 variants were tested**: the corrected bar is near t = 3.5 and the
  actual-side figure does not reach it. The rule is live to be judged forward.
- **Measured over `basket`, not over `basketlock`.** The two exits are not
  distinguishable on the archive (see above), but the limiter was not replayed on
  top of the lock.
- The one-day trend carries nothing; the five-day trend does, and the placebo
  confirms it is the trend, not the cut, that helps.

## Limits

- **The day counts as a whole.** The book includes everything closed today and
  `one_series_per_day` counts every opening of the day, manual ones included. Run
  this profile alone.
- **Legs are equal to within the rounding.** A leg is a whole multiple of IG's
  minimum size, so it lands between 2/3 and 3/2 of the 400 € target, not on it.
- **The heavy markets are out.** A market above 600 € at the minimum size (the
  Nikkei future, yen crosses on a lively morning) is never in the basket: about
  one candidate in six on the archive.
- **A thin morning can still give a smaller basket.** Fewer than three markets
  that can stand together, or a broker refusing the spares, and the basket opens
  with two (or one) and does not top up later in the day. The spread ceiling
  makes this more likely: the dear markets it removes were the last spares.
- **The dear markets are out.** A market whose spread is above 1 × ATR15 at
  10:00 (Crypto 10, the Hong Kong indices, the thin yen crosses on a quiet
  morning) is never in the basket.
- **Not backtestable.** `basket` is in `UNTESTABLE_NAMES`: the replay engine has no
  group pre-pass. The measurement above comes from a dedicated replay script, not
  from `make backtest`.
- **No end-of-day close.** A basket still open at 17:30 is only alerted on (once a
  day; after a restart, within the 15-minute signal TTL of the 11:00 review on the
  same epic). It is carried overnight unless closed by hand, its target or its
  stops; `basket_eod` rows are history from before 2026-10-28.
