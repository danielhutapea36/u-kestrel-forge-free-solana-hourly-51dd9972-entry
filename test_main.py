"""Tests for main.py: protocol, determinism and PnL on synthetic hourly bars.

Runs the real entrypoint (python3 -P -s main.py) as a subprocess and plays
the bars-replay/v1 protocol at it: hello, one batch per bar, done. Fills
follow the harness model: orders decided on bar k fill at bar k+1's open,
4 bps fee, 2 bps modelled slippage, constant-product impact against the
bar's open depth. Standard library only; run with:

    python3 -m unittest test_main -v
"""

import json
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MAIN = os.path.join(HERE, "main.py")

START_PRICE = 150_000_000  # $150.00 at price_scale 6
CAPITAL = 1_000_000_000  # 1,000 USDC in quote units
MIN_NOTIONAL = 100_000_000  # 100 USDC in quote units
DEPTH = 20_000_000_000_000  # 20,000,000 USDC of pool depth per hop
FEE_BPS = 4
SLIP_BPS = 2


def make_hello(warmup_bars=0):
    hello = {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "1",
        "symbols": [
            {
                "symbol": "SOL",
                "mint": "So11111111111111111111111111111111111111112",
                "price_scale": 6,
                "qty_scale": 9,
            }
        ],
        "capital": {"quote": "USDC", "quote_scale": 6, "quote_units": str(CAPITAL)},
        "bar_interval": "1h",
        "first_close_ms": 1765852800000,
        "caps": {
            "max_open_positions": 1,
            "max_orders_per_bar": 16,
            "max_weight_bps": 10000,
            "shorts": False,
            "leverage": False,
        },
        "fees": {
            "fee_bps": FEE_BPS,
            "slippage_bps": SLIP_BPS,
            "min_notional_quote_units": str(MIN_NOTIONAL),
        },
        "latency_bars": 1,
    }
    if warmup_bars:
        hello["warmup_bars"] = warmup_bars
    return hello


def make_bars(kind, n=72):
    """Deterministic synthetic hourly bars: dicts with int o/h/l/c."""
    bars = []
    price = START_PRICE
    for i in range(n):
        o = price
        if kind == "up":
            c = o * 1008 // 1000
            if i % 2:
                c = c * 999 // 1000
        elif kind == "down":
            c = o * 992 // 1000
            if i % 2:
                c = c * 1001 // 1000
        elif kind == "chop":
            c = o * 1015 // 1000 if i % 2 == 0 else o * 985 // 1000
        else:  # flat
            c = o * 10005 // 10000 if i % 2 == 0 else o * 9995 // 10000
        h = max(o, c) * 1001 // 1000
        low = min(o, c) * 999 // 1000
        bars.append({"symbol": "SOL", "t": 1765852800000 + i * 3600000,
                     "o": o, "h": h, "l": low, "c": c,
                     "o_depth": [DEPTH], "c_depth": [DEPTH]})
        price = c
    return bars


class Simulator:
    """A small bars-replay/v1 harness: drives main.py, applies fills."""

    def __init__(self, bars, hello=None):
        self.bars = bars
        self.hello = hello or make_hello()
        self.cash = CAPITAL
        self.qty = 0
        self.cost = 0
        self.replies = []
        self.trades = 0
        self.peak_equity = CAPITAL
        self.max_dd_bps = 0

    def value_at(self, qty, price):
        return qty * price // 10**9

    def fill_buy(self, notional, open_price):
        fee = notional * FEE_BPS // 10_000
        spend = notional - fee
        fill_price = open_price * (10_000 + SLIP_BPS) // 10_000
        fill_price = fill_price * (DEPTH + spend) // DEPTH
        qty = spend * 10**9 // fill_price
        return qty, fill_price

    def fill_sell(self, qty, open_price):
        worth = self.value_at(qty, open_price)
        fill_price = open_price * 10_000 // (10_000 + SLIP_BPS)
        fill_price = fill_price * DEPTH // (DEPTH + worth)
        gross = self.value_at(qty, fill_price)
        fee = gross * FEE_BPS // 10_000
        return gross - fee, fill_price

    def account(self, price):
        value = self.value_at(self.qty, price)
        positions = []
        if self.qty:
            positions.append({"symbol": "SOL", "qty": str(self.qty),
                              "cost_quote_units": str(self.cost)})
        return {"cash_quote_units": str(self.cash),
                "positions": positions,
                "equity_quote_units": str(self.cash + value)}

    def run(self):
        env = dict(os.environ, PYTHONHASHSEED="0")
        proc = subprocess.Popen(
            [sys.executable, "-P", "-s", MAIN],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=HERE, env=env)
        try:
            proc.stdin.write(json.dumps(self.hello) + "\n")
            proc.stdin.flush()
            pending = []  # orders decided on the previous batch
            last_price = self.bars[0]["o"]
            for i, bar in enumerate(self.bars):
                fills = []
                if pending and i > 0:
                    for order in pending:
                        if order["side"] == "buy":
                            qty, _ = self.fill_buy(
                                int(order["notional_quote_units"]), bar["o"])
                            self.cash -= int(order["notional_quote_units"])
                            self.qty += qty
                            self.cost += int(order["notional_quote_units"])
                            self.trades += 1
                            fills.append({"client_id": order["client_id"],
                                        "symbol": "SOL", "side": "buy",
                                        "status": "filled"})
                        else:
                            proceeds, _ = self.fill_sell(
                                int(order["qty"]), bar["o"])
                            self.cash += proceeds
                            self.qty = 0
                            self.cost = 0
                            self.trades += 1
                            fills.append({"client_id": order["client_id"],
                                        "symbol": "SOL", "side": "sell",
                                        "status": "filled"})
                batch = {"type": "batch", "seq": i, "t": bar["t"],
                         "bars": [bar], "fills": fills,
                         "account": self.account(bar["c"])}
                proc.stdin.write(json.dumps(batch) + "\n")
                proc.stdin.flush()
                line = proc.stdout.readline()
                reply = json.loads(line)
                self.replies.append(reply)
                pending = reply["orders"]
                last_price = bar["c"]
                equity = self.cash + self.value_at(self.qty, last_price)
                self.peak_equity = max(self.peak_equity, equity)
                dd = (self.peak_equity - equity) * 10_000 // self.peak_equity
                self.max_dd_bps = max(self.max_dd_bps, dd)
            # Flatten at the last close, as the harness does.
            if self.qty:
                proceeds, _ = self.fill_sell(self.qty, last_price)
                self.cash += proceeds
                self.qty = 0
                self.cost = 0
            done = {"type": "done", "seq": len(self.bars),
                    "account": self.account(last_price)}
            proc.stdin.write(json.dumps(done) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            err = proc.stderr.read()
            rc = proc.wait(timeout=30)
            assert rc == 0, f"bot exited {rc}: {err[-2000:]}"
            assert err == "", f"bot wrote to stderr: {err[-2000:]}"
        finally:
            if proc.poll() is None:
                proc.kill()
        return self

    @property
    def pnl_usdc(self):
        return (self.cash - CAPITAL) / 1_000_000


def run_sim(kind, n=72, hello=None):
    return Simulator(make_bars(kind, n), hello).run()


class TestBot(unittest.TestCase):
    def test_deterministic(self):
        a = run_sim("up")
        b = run_sim("up")
        self.assertEqual(a.replies, b.replies)
        self.assertEqual(a.cash, b.cash)

    def test_warmup_sends_no_orders(self):
        sim = run_sim("up", hello=make_hello(warmup_bars=6))
        for reply in sim.replies[:6]:
            self.assertEqual(reply["orders"], [])

    def test_replies_echo_seq_and_are_valid(self):
        sim = run_sim("chop")
        for i, reply in enumerate(sim.replies):
            self.assertEqual(reply["type"], "reply")
            self.assertEqual(reply["seq"], i)
            self.assertLessEqual(len(reply["orders"]), 16)
            for order in reply["orders"]:
                self.assertIn(order["side"], ("buy", "sell"))
                self.assertEqual(order["symbol"], "SOL")
                self.assertFalse(order["client_id"].startswith("_"))
                if order["side"] == "buy":
                    self.assertGreaterEqual(
                        int(order["notional_quote_units"]), MIN_NOTIONAL)

    def test_uptrend_is_profitable(self):
        sim = run_sim("up")
        self.assertGreater(sim.pnl_usdc, 0, f"PnL {sim.pnl_usdc}")
        self.assertGreaterEqual(sim.trades, 2)

    def test_downtrend_limits_loss(self):
        sim = run_sim("down")
        self.assertGreater(sim.pnl_usdc, -100, f"PnL {sim.pnl_usdc}")
        self.assertLessEqual(sim.max_dd_bps, 2500)

    def test_flat_market_stays_near_zero(self):
        sim = run_sim("flat")
        self.assertLess(abs(sim.pnl_usdc), 15, f"PnL {sim.pnl_usdc}")

    def test_chop_does_not_blow_up(self):
        sim = run_sim("chop")
        self.assertGreater(sim.pnl_usdc, -100, f"PnL {sim.pnl_usdc}")
        self.assertLessEqual(sim.max_dd_bps, 2500)

    def test_missing_bar_sends_no_orders(self):
        bars = make_bars("up", 10)
        sim = Simulator(bars)
        # Drive manually: replace one batch's bars with an empty list.
        env = dict(os.environ, PYTHONHASHSEED="0")
        proc = subprocess.Popen(
            [sys.executable, "-P", "-s", MAIN],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=HERE, env=env)
        try:
            proc.stdin.write(json.dumps(make_hello()) + "\n")
            proc.stdin.flush()
            replies = []
            for i, bar in enumerate(bars):
                batch = {"type": "batch", "seq": i, "t": bar["t"],
                         "bars": [] if i == 5 else [bar], "fills": [],
                         "account": {"cash_quote_units": str(CAPITAL),
                                     "positions": [],
                                     "equity_quote_units": str(CAPITAL)}}
                proc.stdin.write(json.dumps(batch) + "\n")
                proc.stdin.flush()
                replies.append(json.loads(proc.stdout.readline()))
            proc.stdin.write(json.dumps(
                {"type": "done", "seq": len(bars),
                 "account": {"cash_quote_units": str(CAPITAL), "positions": [],
                             "equity_quote_units": str(CAPITAL)}}) + "\n")
            proc.stdin.flush()
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=30), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(replies[5]["orders"], [])

    def test_exits_fire_after_a_peak(self):
        # Sharp rise then a sharp fall: the bot must sell on the way down.
        bars = make_bars("up", 20) + make_bars("down", 20)
        # Rebase the down leg to continue from the up leg's last close.
        last = bars[19]["c"]
        for bar in bars[20:]:
            scale = last / bar["o"]
            for k in ("o", "h", "l", "c"):
                bar[k] = int(bar[k] * scale)
        sim = Simulator(bars).run()
        sells = [o for r in sim.replies for o in r["orders"]
                 if o["side"] == "sell"]
        self.assertGreaterEqual(len(sells), 1)


if __name__ == "__main__":
    for kind in ("up", "down", "chop", "flat"):
        sim = run_sim(kind)
        print(f"{kind:5s} PnL {sim.pnl_usdc:+8.2f} USDC  "
              f"trades {sim.trades:3d}  maxDD {sim.max_dd_bps/100:5.2f}%  "
              f"final cash {sim.cash/1e6:9.2f} USDC")
    unittest.main(verbosity=2)
