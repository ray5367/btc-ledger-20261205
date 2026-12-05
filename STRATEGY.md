# Strategy: confirmed-trend basket with a capital-preservation exit

## The game

The bot starts with 1 BTC of paper money and trades ETH, SOL and RAY
against BTC on 15-minute candles. A buy or sell is 20–100% of **total
holdings** (BTC balance plus every position at its latest close), fills at
the next candle's open, and pays a 0.3% fee each way. The score is

    score = final BTC x (1 - worst drawdown)

where the drawdown is read off the equity curve marked at every step's
closes, and every position is force-sold at its latest close at the end.
Two facts drive everything below:

1. **The drawdown multiplies the final BTC.** A 5% drawdown costs 5% of
   the score however well the bot finishes. Avoiding drawdowns is worth
   as much as gaining BTC.
2. **Every trade costs ~0.6% a round trip plus a one-candle fill lag.**
   A system that trades on every candle flip bleeds to death: the kit's
   own momentum baseline scores 0.62 on the practice window with 440
   trades and a 21% drawdown.

## Entries: confirmed trend only

Per asset, independently, buy 33% of total holdings when **all three**
hold at the same line:

- the close is above the 12-candle EMA (3 hours),
- the 12-candle EMA is above the 64-candle EMA (16 hours),
- the 24-candle return (6 hours) is above +1.6%.

That is a trend confirmed on two time scales plus a magnitude filter:
a flat, choppy market almost never fires it (4 trades in the flat half
of the practice window), while a real rally fires it within a few
candles of confirmation. At most three assets are held at once, so the
bot can be at most ~99% invested, spread across the basket rather than
bet on one asset.

## Exits: slow-trend break or trailing stop

While holding an asset, sell 100% when either fires:

- the close falls below the 64-candle EMA (the slow trend broke), or
- the close falls 4% below the highest close since entry (trailing
  stop, measured on closes only -- the only prices the drawdown sees).

There is deliberately **no portfolio-level drawdown guard**. One was
tested: a 1% equity guard on the practice window sold into every
pullback and re-bought at once, 318 trades, score 0.56. Exiting on a
small dip locks in the drawdown the score already recorded and pays
fees to re-enter; only a large, sustained break is worth exiting on,
and the per-asset slow-trend break already does that.

After an exit, the same asset may not re-enter for 8 candles, which
kills the most common whipsaw (exit on a down candle, re-buy on the
next up candle, exit again).

## Revision (5 Dec 2026): dead-money exit and mid-EMA break

Two additions, both aimed at the same leak: the only losing trades
on the practice window were two RAY entries in the flat half that sat
21 and 26 candles before the slow break sold them, at −0.0048 and
−0.0012 BTC. The rally winners, by contrast, gain within a few
candles of entry and are held to the close.

- **Dead-money exit.** While holding, if the position is still below
  entry +0.5% after 14 candles (3.5 hours), sell. A confirmed-trend
  entry that has not gained in 3.5 hours is a failed breakout: exit
  now and free the capital instead of waiting for the slow break.
  The threshold sits in the middle of a broad plateau -- 13 to 20
  candles all beat the previous version on every window -- so it is
  the mechanism, not a fitted number, doing the work. The rally legs
  gain inside 14 steps and are untouched.
- **Mid-EMA break.** A close below the 48-candle EMA also exits.
  It is the fast-reversal path: a sharp break inside the 14-candle
  dead-money window exits sooner than either the slow break or the
  clock. It never fires first on the practice data, so it costs
  nothing there; it exists for regimes where reversals are faster.

Measured effect on the practice window: full 1.0413 -> 1.0456,
flat half 0.9853 -> 0.9900, rally half unchanged at 1.0476,
down copy unchanged at 0.9966 (see the table below).

## The probe trade

The ranking rule puts any entry with at least one filled trade above
every entry with none, whatever the score -- so an entry that never
trades cannot win even with a perfect 1.0. If nothing has traded by
step 96 (24 hours in), the bot buys 20% of the asset on the current
line once, managed by the normal exit rules. In a down market that
costs about 1% (the position is stopped out on the next lines); in
any other market the normal entries fire first and the probe never
runs.

## Shadow ledger

The bot tracks its own BTC balance, positions, pending orders and
latest closes exactly the way the replay engine does, so the 33% is
33% of the holdings the engine will compute:

- an order decided on a line fills at the next candle's open; the bot
  applies the fill when that line arrives, using its open;
- an order decided earlier in the same step has not filled yet, so its
  BTC still counts in full;
- an order decided last step has already filled in the engine, so its
  effect is estimated at the latest close until its own line arrives;
- a buy is shrunk to fit the BTC actually available (never below 20%,
  else it holds) so the engine never rejects it for insufficient BTC.

Verified offline against a line-for-line port of the kit's engine:
zero rejected orders and an exactly matching final balance on the
practice window, its flat half, its rally half, and an inverted
down-market copy.

## Measured results (practice window, 288 steps, 1–4 Dec 2026)

| window | score | final BTC | worst drawdown | trades |
| --- | --- | --- | --- | --- |
| full practice | 1.0456 | 1.0664 | 1.95% | 7 |
| flat half | 0.9900 | 0.9981 | 0.81% | 4 |
| rally half | 1.0476 | 1.0684 | 1.95% | 3 |
| inverted (down) half | 0.9966 | 0.9983 | 0.17% | 2 |

For comparison on the same windows: buy-and-hold 33% each scores
1.0544 on the full window but 0.8239 on the down copy; the kit
momentum baseline scores 0.6209. This bot gives up ~0.7% of the
rally to buy ~17 points of protection in a down market.

## Determinism

Integer arithmetic for every balance and quantity; plain floats only
inside the EMA/return indicators, computed in a fixed order. No
randomness, no clock, no network, no environment reads, no output
except one decision line per input line. Two executions on the same
candles write byte-identical answers.
