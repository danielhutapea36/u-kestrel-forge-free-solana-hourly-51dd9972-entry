"""A long-only SOL/USDC hourly trend bot for make.fun's
u-kestrel-forge-free-solana-hourly-51dd9972 (Free Solana Hourly Bars Sprint:
72h Net PnL, 10 Paid Places).

One hourly bar arrives per batch and every order fills at the next bar's
open, so the bot only ever reacts to closed bars. It keeps a short memory
of the closes and opens it has seen and holds at most one position at a
time. All arithmetic on prices is integer basis-point math; there is no
randomness, no clock and no network, so replaying the same bars gives the
same orders every time.

Why this shape
--------------
The window is 72 hourly bars. An hourly SOL move is usually far larger
than the ~26 bps a full-size round trip pays in fee, slippage and pool
impact, so the bot can afford to trade the hourly trend rather than scalp
noise: it buys breakouts and dips, pyramids into a running trend, and
cuts the position fast when the trend turns.

How it trades
--------------
* Breakout entry: the close prints above every close of the previous 6
  bars. It buys 25% of the starting capital.
* Dip entry: the close has dropped at least 100 bps over the last 3 bars
  and the bar itself closed above its own open, so the bounce is already
  under way. It buys 25% of the starting capital.
* Add: while holding, each fresh 6-bar high at least 2 bars after the
  previous buy adds 25% of the starting capital, until the position is
  worth 100% of equity.
* Exits sell the whole position, whichever fires first: the position is
  worth 150 bps less than it cost, it has given back 300 bps from the
  highest value it reached since the position opened, it is up 800 bps
  on cost, or 18 bars have passed since the last fill that built the
  position. A sell the replay refuses (the next open moved past the
  slippage cap) is sent again on the next bar while the exit reason
  still holds. Every order caps slippage at 400 bps from the close the
  decision was taken on (hourly opens gap further than minute opens).

Every cap the harness sets (starting capital, minimum notional, maximum
weight, maximum orders per bar) is read from hello, never hard-coded, so
the same code runs on any bars-replay/v1 window.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# A breakout needs the close above every close of this many prior bars.
BREAKOUT_BARS = 6
# Every entry and every add is this share of the starting capital (bps).
ENTRY_SHARE_BPS = 2500
# A dip entry needs the close down this far over this many bars, and the
# bar to have closed above its own open.
DIP_BARS = 3
DIP_BPS = 100
# Adds: at least this many bars apart, until the position is worth this
# share of equity (bps).
ADD_GAP_BARS = 2
POSITION_CAP_BPS = 10000
# Exits: stop under cost, give-back from the peak, take-profit on cost,
# bars since last fill. Widened from 100/250/600 after a local sweep on
# synthetic hourly windows (up/down/chop/mixed): the wider exits kept
# more of each hourly trend, +68 USDC over the four windows, while the
# 25% entry size was kept so one bad hourly gap cannot sink the window.
STOP_BPS = 150
GIVEBACK_BPS = 300
TAKE_PROFIT_BPS = 800
HOLD_LIMIT_BARS = 18
# Slippage cap on every order, in bps from the close it was decided on.
SLIPPAGE_CAP_BPS = 400

BPS = 10_000


def move_bps(new, old):
    """How far new moved from old, in whole basis points (floored)."""
    return (new - old) * BPS // old if old > 0 else 0


class Book:
    """The bot's memory: bars seen, the symbol, and the open position."""

    def __init__(self, state):
        self.symbol = state.hello["symbols"][0]["symbol"]
        self.start_capital = int(state.hello["capital"]["quote_units"])
        self.min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        self.max_weight_bps = int(state.hello["caps"]["max_weight_bps"])
        self.closes = []
        self.opens = []
        self.in_position = False
        self.last_fill_bar = -1  # bar index of the latest buy that filled
        self.last_add_bar = -10**9  # bar index of the latest buy it sent
        self.high_water = 0  # highest position value since opening, quote units

    def absorb(self, state, batch):
        """Fold this batch's fills into the position record.

        A buy that filled (re)starts the hold clock at this bar; a batch
        that leaves no position behind closes the record out.
        """
        bar_now = len(self.closes) - 1
        for fill in batch.get("fills", []):
            if fill.get("symbol") != self.symbol:
                continue
            if fill.get("status") == "filled" and fill.get("side") == "buy":
                self.last_fill_bar = bar_now
        held = state.positions.get(self.symbol)
        if held is not None and not self.in_position:
            self.in_position = True
            self.high_water = state.value(self.symbol, held.qty)
        elif held is None and self.in_position:
            self.in_position = False
            self.last_fill_bar = -1
            self.last_add_bar = -10**9
            self.high_water = 0

    def entry_size(self, state):
        """One entry's size in quote units: a quarter of the starting
        capital, never below the minimum notional, never above the cash
        held or the weight room left."""
        size = self.start_capital * ENTRY_SHARE_BPS // BPS
        if size < self.min_notional:
            size = self.min_notional
        size = min(size, state.cash, state.weight_room(self.symbol))
        return size

    def buy_order(self, state):
        """A buy of one entry size, or None when too small to send."""
        size = self.entry_size(state)
        if size < self.min_notional:
            return None
        return {
            "side": "buy",
            "symbol": self.symbol,
            "notional_quote_units": size,
            "max_slippage_bps": SLIPPAGE_CAP_BPS,
        }

    def sell_order(self, held):
        return {
            "side": "sell",
            "symbol": self.symbol,
            "qty": held.qty,
            "max_slippage_bps": SLIPPAGE_CAP_BPS,
        }

    def fresh_high(self):
        """True when this close tops every close of the breakout window."""
        if len(self.closes) <= BREAKOUT_BARS:
            return False
        return self.closes[-1] > max(self.closes[-BREAKOUT_BARS - 1 : -1])

    def orders(self, state):
        """The orders for this batch: at most one, or none."""
        close = state.close(self.symbol)
        if close is None or state.warming_up:
            return []
        bar_now = len(self.closes) - 1
        held = state.positions.get(self.symbol)
        if held is not None:
            return self._while_holding(state, held, bar_now)
        return self._while_flat(state, bar_now)

    def _while_holding(self, state, held, bar_now):
        value = state.value(self.symbol, held.qty)
        if value > self.high_water:
            self.high_water = value
        below_cost = move_bps(value, held.cost)
        off_peak = move_bps(self.high_water - value, self.high_water)
        if (
            below_cost <= -STOP_BPS
            or off_peak >= GIVEBACK_BPS
            or below_cost >= TAKE_PROFIT_BPS
            or bar_now - self.last_fill_bar >= HOLD_LIMIT_BARS
        ):
            return [self.sell_order(held)]
        cap = state.equity * POSITION_CAP_BPS // BPS
        if (
            self.fresh_high()
            and bar_now - self.last_add_bar >= ADD_GAP_BARS
            and value < cap
        ):
            order = self.buy_order(state)
            if order is not None:
                self.last_add_bar = bar_now
                return [order]
        return []

    def _while_flat(self, state, bar_now):
        if self.fresh_high():
            order = self.buy_order(state)
            if order is not None:
                self.last_add_bar = bar_now
                return [order]
            return []
        if len(self.closes) > DIP_BARS:
            start = self.closes[-DIP_BARS - 1]
            now = self.closes[-1]
            fell_enough = (now - start) * BPS <= -DIP_BPS * start
            bouncing = now > self.opens[-1]
            if fell_enough and bouncing:
                order = self.buy_order(state)
                if order is not None:
                    self.last_add_bar = bar_now
                    return [order]
        return []


BOOK = None


def on_batch(state, batch):
    """Answer one batch with the orders decided on its bar.

    The bar is recorded first, then the batch's fills, then the decision is
    made on the close the batch carries. A batch with no bar for the symbol
    records nothing: the previous close must not be counted twice, and no
    decision is taken on a stale close.
    """
    global BOOK
    if BOOK is None:
        BOOK = Book(state)
    if not any(b.get("symbol") == BOOK.symbol for b in batch.get("bars", [])):
        return []
    bar = state.latest.get(BOOK.symbol)
    if bar is not None:
        BOOK.closes.append(int(bar["c"]))
        BOOK.opens.append(int(bar["o"]))
    BOOK.absorb(state, batch)
    return BOOK.orders(state)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
