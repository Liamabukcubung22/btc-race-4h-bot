"""Pullback Trend Pyramid: cbBTC 1-minute scalp bot for make.fun btc-race-4h-20261129-1500.

Long-only pyramid. Each buy is a $100 slice (at most 10 open slices, at most
one buy per bar, at least 2 bars since the last buy). A slice is bought on a
pullback to the fast EMA inside an uptrend:

  - EMA8 > EMA21 (uptrend), and
  - close >= EMA200 * (1 - 0.002) (not far below the slow trend), and
  - 60-bar return >= -0.1% (no sharp 1-hour slide), and
  - close <= EMA8 * (1 + 0.0005) (pulled back to the fast EMA).

Each slice is sold whole when any of these hits, exits decided before entries
on every bar:

  - gain >= +0.6% (take profit), or
  - gain <= -0.2% (stop loss), or
  - trailing: peak gain >= +0.1% and close <= peak * (1 - 0.002), or
  - trend flip: EMA8 <= EMA21 (sell every slice), or
  - held >= 720 bars.

All slices exiting on one bar leave in a single sell order for their summed
quantity: the replay refuses a sell worth under $100 at the latest close
unless it empties the position, so one order per exiting slice would strand
every slice that slipped under $100, while a single order for all of them
(or for the whole position on a flip) clears the bar.

EMAs are standard (alpha = 2 / (n + 1)), seeded with the first close.
Orders decided on a bar fill at the next bar's open; fills reported in the
next batch open slices (buys) and close them (sells). No clock, no network,
no randomness: the same bars always give the same orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BUY_NOTIONAL = 100_000_000  # $100 in quote units (USDC, 6 decimals)
MAX_SLIPPAGE_BPS = 100
MAX_SLICES = 10
MIN_BUY_GAP_BARS = 2
MAX_HOLD_BARS = 720
TP_GAIN = 0.006
SL_GAIN = -0.002
TRAIL_PEAK_GAIN = 0.001
TRAIL_GIVEBACK = 0.002
EMA200_TOL = 0.002
PULLBACK_TOL = 0.0005
RET60_MIN = -0.001


class Slice:
    """One open buy fill: its quantity, fill price, fill bar and peak since entry."""

    __slots__ = ("buy_cid", "sell_cid", "qty", "entry", "entry_seq", "peak")

    def __init__(self, buy_cid, qty, entry, entry_seq):
        self.buy_cid = buy_cid
        self.sell_cid = None
        self.qty = qty
        self.entry = entry
        self.entry_seq = entry_seq
        self.peak = entry


class Bot:
    def __init__(self):
        self.closes = []
        self.ema8 = None
        self.ema21 = None
        self.ema200 = None
        self.slices = []
        self.last_buy_seq = -10 ** 9

    @staticmethod
    def _ema(prev, close, n):
        alpha = 2.0 / (n + 1)
        return close if prev is None else alpha * close + (1.0 - alpha) * prev

    def on_batch(self, state, batch):
        # Fold in this batch's fills first: buys open slices, sells close them.
        # A rejected order leaves its slice open; it is re-decided below.
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                self.slices.append(
                    Slice(fill.get("client_id"), int(fill["qty"]),
                          int(fill["price"]), state.seq)
                )
            elif fill.get("side") == "sell":
                cid = fill.get("client_id")
                self.slices = [s for s in self.slices if s.sell_cid != cid]

        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        self.ema8 = self._ema(self.ema8, close, 8)
        self.ema21 = self._ema(self.ema21, close, 21)
        self.ema200 = self._ema(self.ema200, close, 200)

        for s in self.slices:
            if close > s.peak:
                s.peak = close

        # Warm-up bars build history only; any order decided on one is rejected.
        if state.warming_up:
            return []

        orders = []

        # 1. Exits first, per slice; a trend flip sells every slice.
        flip = self.ema8 <= self.ema21
        exiting = []
        for s in self.slices:
            gain = (close - s.entry) / s.entry
            peak_gain = (s.peak - s.entry) / s.entry
            if (
                gain >= TP_GAIN
                or gain <= SL_GAIN
                or (peak_gain >= TRAIL_PEAK_GAIN and close <= s.peak * (1.0 - TRAIL_GIVEBACK))
                or flip
                or state.seq - s.entry_seq >= MAX_HOLD_BARS
            ):
                exiting.append(s)
        exiting_ids = {id(s) for s in exiting}
        if exiting:
            # One sell order for every slice leaving on this bar (their summed
            # quantity); a sell that empties the position is exempt from the
            # $100 minimum notional, and a combined order clears it otherwise.
            cid = state.client_id()
            for s in exiting:
                s.sell_cid = cid
            orders.append(
                {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": sum(s.qty for s in exiting),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": cid,
                }
            )

        # 2. Entry: pullback to the fast EMA inside an uptrend, at most one buy.
        open_slices = len([s for s in self.slices if id(s) not in exiting_ids])
        if (
            open_slices < MAX_SLICES
            and state.cash >= BUY_NOTIONAL
            and state.seq - self.last_buy_seq >= MIN_BUY_GAP_BARS
        ):
            ret60 = None
            if len(self.closes) >= 61:
                ret60 = (close - self.closes[-61]) / self.closes[-61]
            if (
                self.ema8 > self.ema21
                and close >= self.ema200 * (1.0 - EMA200_TOL)
                and ret60 is not None
                and ret60 >= RET60_MIN
                and close <= self.ema8 * (1.0 + PULLBACK_TOL)
            ):
                cid = state.client_id()
                orders.append(
                    {
                        "side": "buy",
                        "symbol": SYMBOL,
                        "notional_quote_units": BUY_NOTIONAL,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": cid,
                    }
                )
                self.last_buy_seq = state.seq

        return orders


def main():
    makefun_bars.run(Bot().on_batch)


if __name__ == "__main__":
    main()
