"""Solana 1H bars bot: probe, then regime-timed cross-sectional reversal.

Design (validated on the kit dev window, its mirror image, and a longer
external hourly sample; see README):
  * Bar 0: a 49% equal-weight probe across the whole universe, so the bot
    participates from the start without committing to a direction it has
    not seen yet.
  * Rebalances at tradable bars 6, 30 and 54 (then every 24): rank symbols
    by a multi-horizon reversal score (recent losers first -- at the hourly
    scale cross-sectional momentum whipsawed in every sample we tested,
    while reversal plus low turnover did not), keep the top 5 with a
    hysteresis bonus for incumbents so rotation only happens on a clear
    signal, and size exposure by the market regime (median + SOL 12h
    return): 98% invested in an up regime, 60% in a mild down regime,
    20% in a hard down regime. Beating buy-and-hold over 72h is mostly
    about not riding a downtrend at full weight and not churning fees.
  * Rotations are staged over two bars (sells first, buys next bar)
    because sell proceeds do not fund buys in the same reply.
  * Small deltas (<2% of equity) are ignored to keep fee/impact drag low.
Deterministic, standard library only.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

PROBE_EXPOSURE = 0.49
TOP_K = 5
FIRST_REBALANCE = 6
REBALANCE_EVERY = 24
HYSTERESIS = 0.02
MIN_DELTA_FRAC = 0.02
MAX_SLIPPAGE_BPS = 800
# (lookback hours, weight) for the reversal score; score negates returns.
SCORE_WINDOWS = ((3, 0.5), (6, 1.0), (12, 1.0), (24, 0.5))


class Bot:
    def __init__(self):
        self.closes = {}          # symbol -> [close prices as floats]
        self.pending_target = None  # weights to buy toward on the next bar
        self.held = []            # symbols chosen at the last rebalance
        self.last_rebalance = -10 ** 9
        self.probed = False

    # -- helpers ---------------------------------------------------------
    def _record(self, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))

    def _ret(self, symbol, hours):
        c = self.closes.get(symbol, [])
        if len(c) < 2:
            return 0.0
        k = min(hours, len(c) - 1)
        return c[-1] / c[-1 - k] - 1.0

    def _symbols(self, state):
        return sorted(state.symbols.keys())

    def _values(self, state):
        """Current position values in quote units, by symbol."""
        out = {}
        for symbol, holding in state.positions.items():
            out[symbol] = state.value(symbol, holding.qty)
        return out

    def _orders_toward(self, state, target, side):
        """Orders of one side moving positions toward target weights."""
        equity = max(state.equity, 1)
        values = self._values(state)
        min_delta = int(MIN_DELTA_FRAC * equity)
        orders = []
        cash_left = state.cash
        for symbol in self._symbols(state):
            want = int(target.get(symbol, 0.0) * equity)
            have = values.get(symbol, 0)
            if side == "sell" and have - want > min_delta and have > 0:
                holding = state.positions[symbol]
                if want <= min_delta:
                    qty = holding.qty
                else:
                    qty = holding.qty * (have - want) // have
                if qty > 0:
                    orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
            elif side == "buy" and want - have > min_delta:
                spend = min(want - have, cash_left * 99 // 100,
                            state.weight_room(symbol))
                if spend > min_delta:
                    orders.append({"side": "buy", "symbol": symbol,
                                   "notional_quote_units": spend,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    cash_left -= spend
        return orders

    # -- strategy --------------------------------------------------------
    def _target_weights(self, state):
        symbols = self._symbols(state)
        scores = {}
        for symbol in symbols:
            score = -sum(w * self._ret(symbol, h) for h, w in SCORE_WINDOWS)
            if symbol in self.held:
                score += HYSTERESIS
            scores[symbol] = score
        ranked = sorted(symbols, key=lambda s: (-scores[s], s))
        top = ranked[:TOP_K]

        regime_returns = [self._ret(s, 12) for s in symbols]
        regime = 0.5 * statistics.median(regime_returns)
        if "SOL" in symbols:
            regime += 0.5 * self._ret("SOL", 12)
        else:
            regime *= 2.0
        if regime > 0.0:
            exposure = 0.98
        elif regime > -0.02:
            exposure = 0.60
        else:
            exposure = 0.20

        self.held = top
        weight = min(0.245, exposure / len(top)) if top else 0.0
        return {symbol: weight for symbol in top}

    def on_batch(self, state, batch):
        self._record(batch)
        if state.warming_up:
            return []
        t = state.seq - state.warmup_bars

        # Second stage of a rotation: buys toward last bar's target.
        if self.pending_target is not None:
            target, self.pending_target = self.pending_target, None
            return self._orders_toward(state, target, "buy")

        # With a long warm-up we already have history: allocate in full.
        if not self.probed and state.warmup_bars >= 12:
            self.probed = True
            self.last_rebalance = t
            target = self._target_weights(state)
            sells = self._orders_toward(state, target, "sell")
            if sells:
                self.pending_target = target
                return sells
            return self._orders_toward(state, target, "buy")

        if not self.probed:
            self.probed = True
            symbols = self._symbols(state)
            target = {s: PROBE_EXPOSURE / len(symbols) for s in symbols}
            return self._orders_toward(state, target, "buy")

        if t >= FIRST_REBALANCE and t - self.last_rebalance >= REBALANCE_EVERY:
            self.last_rebalance = t
            target = self._target_weights(state)
            sells = self._orders_toward(state, target, "sell")
            buys_needed = any(
                target.get(s, 0.0) * state.equity
                - self._values(state).get(s, 0) > MIN_DELTA_FRAC * state.equity
                for s in self._symbols(state))
            if sells and buys_needed:
                self.pending_target = target
                return sells
            if sells:
                return sells
            return self._orders_toward(state, target, "buy")

        return []


_bot = Bot()
makefun_bars.run(_bot.on_batch)
