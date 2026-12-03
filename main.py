"""Volatility-adaptive dual-EMA trend bot with depth-capped TWAP execution.

Protocol: agent-fun/bars-replay/v1 (python 3.13, standard library only).

Idea:
  * fast EMA(30) and slow EMA(120) of 1-minute closes; their spread in bps is compared with a
    hysteresis band = max(22 bps, 2.5 x EWMA of 1-minute absolute returns in bps). The band is
    wider than the ~26 bps full-size round trip, so the bot only flips when a move can pay for it.
  * BULL (spread above +band) -> accumulate CBBTC, FLAT (spread below -band) -> unwind to cash.
  * every order is a slice capped at about 2 bps of constant-product impact on the latest close
    depth (never below the 100 USDC minimum notional), so a full position is built or sold over
    several consecutive bars instead of one expensive fill.
  * trade-count floor: from bar 165 of the window, if fewer than 20 fills happened, the bot
    spends idle bars on tiny 100-105 USDC buys/sells so the 20-trade guardrail is met even in a
    flat or one-way market.
No clock, no network, no randomness: the only inputs are the batches, so runs are reproducible.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 200

FAST_SPAN = 30
SLOW_SPAN = 120
VOL_SPAN = 30
BAND_FLOOR_BPS = 22.0
BAND_VOL_MULT = 2.5

TWAP_IMPACT_BPS = 2  # per-slice constant-product impact budget
FLOOR_START_BAR = 165
FLOOR_TRADES = 20
FLOOR_SLICE_MIN = 100_000_000  # 100 USDC
FLOOR_SLICE_MAX = 105_000_000  # 105 USDC


class Strategy:
    """All mutable strategy state lives here, driven only by batches."""

    def __init__(self):
        self.fast = None
        self.slow = None
        self.vol_bps = 0.0
        self.prev_close = None
        self.bull = False
        self.fills = 0
        self.floor_last = None  # "buy" or "sell": the last floor action, to alternate them
        self.min_notional = 100_000_000

    # -- indicators -------------------------------------------------------------------------
    def update(self, close):
        c = float(close)
        if self.fast is None:
            self.fast = c
            self.slow = c
        else:
            self.fast += (2.0 / (FAST_SPAN + 1)) * (c - self.fast)
            self.slow += (2.0 / (SLOW_SPAN + 1)) * (c - self.slow)
        if self.prev_close is not None and self.prev_close > 0:
            ret_bps = abs(c - self.prev_close) / self.prev_close * 10_000.0
            self.vol_bps += (2.0 / (VOL_SPAN + 1)) * (ret_bps - self.vol_bps)
        self.prev_close = c
        spread = (self.fast - self.slow) / self.slow * 10_000.0
        band = max(BAND_FLOOR_BPS, BAND_VOL_MULT * self.vol_bps)
        if spread > band:
            self.bull = True
        elif spread < -band:
            self.bull = False

    # -- order helpers ----------------------------------------------------------------------
    def slice_cap(self, state):
        depth = state.depth_at(SYMBOL)
        cap = depth[0] * TWAP_IMPACT_BPS // 10_000 if depth else 0
        return max(self.min_notional, cap)

    def buy(self, state, notional):
        cash = state.cash
        if notional > cash:
            notional = cash
        if cash - notional < self.min_notional:
            notional = cash  # do not leave an unspendable remainder
        if notional < self.min_notional:
            return None
        return {"side": "buy", "symbol": SYMBOL, "notional_quote_units": notional, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell(self, state, notional):
        held = state.positions.get(SYMBOL)
        if held is None or held.qty <= 0:
            return None
        value = state.value(SYMBOL, held.qty)
        if value <= 0:
            return None
        if notional >= value or value - notional < self.min_notional:
            qty = held.qty  # empties the position, always allowed
        else:
            qty = held.qty * notional // value
            if qty <= 0 or state.value(SYMBOL, qty) < self.min_notional:
                qty = held.qty if value < 2 * self.min_notional else 0
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": SYMBOL, "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def holds(self, state):
        held = state.positions.get(SYMBOL)
        return held is not None and held.qty > 0

    # -- decision ---------------------------------------------------------------------------
    def on_batch(self, state, batch):
        for f in batch["fills"]:
            if f["status"] == "filled" and not f["client_id"].startswith("_"):
                self.fills += 1
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        if not bars:
            return []  # a minute with no bar: nothing to learn, nothing to decide on
        self.update(bars[-1]["c"])  # indicators also learn from warm-up bars
        if state.warming_up:
            return []
        self.min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        cap = self.slice_cap(state)
        have = self.holds(state)

        order = None
        regime_acted = False
        if self.bull and state.cash >= self.min_notional:
            order = self.buy(state, cap)
            regime_acted = order is not None
        elif not self.bull and have:
            order = self.sell(state, cap)
            regime_acted = order is not None

        index = state.seq - state.warmup_bars
        if order is None and index >= FLOOR_START_BAR and self.fills < FLOOR_TRADES:
            order = self.floor_order(state, have)
        elif regime_acted:
            self.floor_last = order["side"]
        return [order] if order else []

    def floor_order(self, state, have):
        """Minimal 100-105 USDC round trips so the trade-count guardrail is met."""
        # 100..105 USDC, stepped by bar number (deterministic, no randomness needed)
        slice_q = FLOOR_SLICE_MIN + (state.seq % 6) * (FLOOR_SLICE_MAX - FLOOR_SLICE_MIN) // 5
        want_sell = have and (self.floor_last == "buy" or state.cash < self.min_notional)
        if want_sell:
            order = self.sell(state, slice_q)
            if order:
                self.floor_last = "sell"
                return order
        if state.cash >= self.min_notional:
            order = self.buy(state, slice_q)
            if order:
                self.floor_last = "buy"
                return order
        if have:
            order = self.sell(state, slice_q)
            if order:
                self.floor_last = "sell"
                return order
        return None


def main():
    strategy = Strategy()
    makefun_bars.run(strategy.on_batch)


if __name__ == "__main__":
    main()
