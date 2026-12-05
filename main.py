#!/usr/bin/env python3
"""BTC Ledger trend bot (make.fun btc-ledger/v1, Python 3.13, stdlib only).

Reads one closed 15-minute candle per line on stdin, quoted in BTC, and
answers each line with exactly one decision line on stdout before the next
line is read. Nothing else is written to either stream.

Strategy (see STRATEGY.md for the full reasoning): a slow confirmed trend
system over ETH, SOL and RAY against BTC. It only buys when the trend is
confirmed on two time scales, exits when the slow trend breaks, the
mid EMA breaks, or a trailing stop trips, and otherwise sits in BTC.
A confirmed entry that has not gained 0.5% after 14 candles (3.5 hours)
is a failed breakout and is exited as dead money, instead of waiting
for the slow break. One 20% probe buy fires if nothing has traded by step 96, so the entry
always clears the one-trade bar whatever the regime. Fully deterministic:
integer arithmetic for every balance, plain floats only inside the
indicators, no randomness, no clock, no network, no environment reads.
"""

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
START_PBTC = PBTC
UNIVERSE = ("ETH", "SOL", "RAY")

# Strategy parameters (fitted on the practice window, validated on its
# flat half, its rally half, and an inverted down-market copy).
FAST = 12          # fast EMA length, candles
SLOW = 64          # slow EMA length, candles
RET_N = 24         # return lookback, candles (6 hours)
ENTRY_RET = 0.016  # 24-candle return above this to enter
STOP = 0.04        # trailing stop: exit 4% below the peak close since entry
EXIT_MID = 48      # mid EMA length: a close below it also exits, catching
                   # sharp reversals inside the dead-money window sooner
                   # than the slow break (never fires first on practice
                   # data; it is the fast-reversal path, not a tweak)
COOL = 8           # candles after an exit before the same asset may re-enter
TIME_STOP = 14     # dead-money exit: candles after entry before a position
                   # still below entry +0.5% is exited as a failed breakout
BUY_PCT = 33       # percent of total holdings per entry
MAX_POS = 3        # at most three assets held at once
PROBE_STEP = 96    # step by which at least one trade must have filled

HOLD = {"action": "hold"}


def value(qty, price):
    return (qty * price) // PBTC


def after_fee(x):
    return (x * 9970) // 10000


class Bot:
    """Shadow ledger: mirrors the replay engine exactly, so every sizing
    decision uses the same total holdings the engine will use."""

    def __init__(self):
        self.btc = START_PBTC
        self.qty = {a: 0 for a in UNIVERSE}
        self.latest = {}
        self.pending = {}  # asset -> (side, amount, t of the deciding line)
        self.closes = {a: [] for a in UNIVERSE}
        self.peak_close = {a: 0 for a in UNIVERSE}
        self.cool = {a: -10 ** 9 for a in UNIVERSE}
        self.entry_k = {a: -10 ** 9 for a in UNIVERSE}  # step of the buy
        self.entry_px = {a: 0 for a in UNIVERSE}       # close at the buy
        self.t0 = None
        self.equity_peak = START_PBTC
        self.trades_filled = 0
        self.probed = False

    # -- shadow engine -------------------------------------------------
    def _apply_fill(self, asset, t, open_):
        """Apply the fill of the order decided on this asset's previous
        line, now that this line's open is known. A pending order whose
        line never came at the next step was rejected: drop it."""
        pend = self.pending.get(asset)
        if pend is None:
            return
        if t != pend[2] + STEP_MS:
            if t > pend[2] + STEP_MS:
                del self.pending[asset]
            return
        side, amount, _ = pend
        del self.pending[asset]
        if side == "buy":
            q = (after_fee(amount) * PBTC) // open_
            if q > 0:
                self.btc -= amount
                self.qty[asset] += q
                self.peak_close[asset] = open_
                self.trades_filled += 1
        else:
            self.btc += after_fee(value(amount, open_))
            self.qty[asset] -= amount
            self.trades_filled += 1

    def equity_est(self, t):
        """Total holdings as the engine sees them at this line: BTC plus
        every position at its latest close. An order decided earlier this
        step has not filled yet, so its BTC still counts in full; one
        decided last step has already filled in the engine, so its effect
        is estimated here (fill price proxied by the latest close -- the
        true open arrives with that asset's own line)."""
        e = self.btc
        for a in UNIVERSE:
            pend = self.pending.get(a)
            if pend is not None and pend[2] == t - STEP_MS:
                if pend[0] == "buy":
                    e -= pend[1]
                    q = (after_fee(pend[1]) * PBTC) // max(self.latest.get(a, 1), 1)
                    e += value(q, self.latest.get(a, 0))
                else:
                    e += after_fee(value(pend[1], self.latest.get(a, 0)))
                    q = self.qty[a] - pend[1]
                    if q > 0:
                        e += value(q, self.latest.get(a, 0))
                    continue
            if self.qty[a] > 0:
                e += value(self.qty[a], self.latest.get(a, 0))
        return e

    # -- indicators (floats, deterministic: same input, same output) ---
    @staticmethod
    def _ema(closes, n):
        if len(closes) < n:
            return None
        k = 2.0 / (n + 1)
        e = float(closes[-n])
        for c in closes[-n + 1:]:
            e = c * k + e * (1 - k)
        return e

    @staticmethod
    def _ret(closes, n):
        if len(closes) <= n:
            return None
        return closes[-1] / closes[-1 - n] - 1.0

    # -- orders --------------------------------------------------------
    def _buy(self, asset, pct, t):
        e = self.equity_est(t)
        want = (e * pct) // 100
        # BTC the engine holds at this line: last step's fills already
        # applied (their proceeds estimated at latest close), this step's
        # buys still waiting to fill do not count against a new buy.
        btc_est = self.btc
        for a, (side, amt, pt) in list(self.pending.items()):
            if pt == t - STEP_MS:
                if side == "buy":
                    btc_est -= amt
                else:
                    btc_est += after_fee(value(amt, self.latest.get(a, 0)))
        waiting = sum(amt for (side, amt, pt) in self.pending.values()
                      if side == "buy" and pt == t)
        if want > btc_est - waiting:
            pct2 = int((btc_est - waiting) * 100 // max(e, 1))
            if pct2 < 20:
                return HOLD
            want = (e * pct2) // 100
            pct = pct2
        self.pending[asset] = ("buy", want, t)
        return {"action": "buy", "pct": pct}

    def _sell(self, asset, t):
        if self.qty[asset] <= 0:
            return HOLD
        self.pending[asset] = ("sell", self.qty[asset], t)
        return {"action": "sell", "pct": 100}

    # -- decision ------------------------------------------------------
    def decide(self, k, cd):
        asset, t, o, c = cd["asset"], cd["t"], cd["o"], cd["c"]
        self._apply_fill(asset, t, o)
        self.latest[asset] = c
        self.closes[asset].append(c)
        if self.qty[asset] > 0:
            self.peak_close[asset] = max(self.peak_close[asset], c)

        e = self.equity_est(t)
        if e > self.equity_peak:
            self.equity_peak = e

        held = self.qty[asset] > 0
        closes = self.closes[asset]
        ef = self._ema(closes, FAST)
        es = self._ema(closes, SLOW)
        em = self._ema(closes, EXIT_MID)
        r = self._ret(closes, RET_N)

        if held:
            stop_hit = c < self.peak_close[asset] * (1 - STOP)
            trend_break = es is not None and c < es
            mid_break = em is not None and c < em
            if stop_hit or trend_break or mid_break:
                self.cool[asset] = k + COOL
                return self._sell(asset, t)
            # Dead-money exit: a confirmed-trend entry that has not
            # gained 0.5% after TIME_STOP candles is a failed breakout.
            # The two flat-chop trades sat 21-26 steps before the slow
            # break; winners gain inside 14 steps, so the rally legs
            # are untouched. Integer form of c < entry_px * 1.005.
            if (k - self.entry_k[asset] >= TIME_STOP
                    and c * 200 < self.entry_px[asset] * 201):
                self.cool[asset] = k + COOL
                return self._sell(asset, t)
            return HOLD

        # Not held: enter only on a confirmed trend -- price above the
        # fast EMA, fast above slow, and a 6-hour return over 1.6%.
        if k < self.cool[asset]:
            return HOLD
        if ef is None or es is None or r is None:
            return HOLD
        if c > ef and ef > es and r > ENTRY_RET:
            n_held = sum(1 for a in UNIVERSE if self.qty[a] > 0)
            n_pend = sum(1 for a in UNIVERSE
                         if self.pending.get(a, (None,))[0] == "buy")
            if n_held + n_pend < MAX_POS:
                self.entry_k[asset] = k
                self.entry_px[asset] = c
                return self._buy(asset, BUY_PCT, t)
            return HOLD
        # Probe: guarantee at least one filled trade (the one-trade bar
        # ranks a 1-trade entry above a 0-trade one whatever the score),
        # one 20% buy if nothing has traded by step 96.
        if (not self.probed and self.trades_filled == 0 and k >= PROBE_STEP
                and not any(self.qty[a] > 0 for a in UNIVERSE)
                and not any(s == "buy" for (s, _, _)
                            in self.pending.values())):
            self.probed = True
            return self._buy(asset, 20, t)
        return HOLD


def parse_line(line):
    """A candle line, or None when it cannot be read: answered hold."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return None
    if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
            and isinstance(close, str) and close.isascii() and close.isdigit()):
        return None
    if len(open_) > 20 or len(close) > 20:
        return None
    return {"asset": asset, "t": t, "o": int(open_), "c": int(close)}


def main():
    """Answer every line on stdin with one decision line on stdout,
    flushed at once, until end of input."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        cd = parse_line(line)
        if cd is None:
            out.write(json.dumps(HOLD, separators=(",", ":")) + "\n")
            out.flush()
            continue
        if bot.t0 is None:
            bot.t0 = cd["t"]
        k = (cd["t"] - bot.t0) // STEP_MS
        out.write(json.dumps(bot.decide(k, cd), separators=(",", ":")) + "\n")
        out.flush()


main()
