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
    because sell proceeds do not fund buys in the same reply; the
    staging, ranking, regime and order-sizing steps are separate
    helpers below so each decision can be audited on its own.
  * Small deltas (<2% of equity) are ignored to keep fee/impact drag low.
Selection (what to hold) and exposure (how much to invest) are kept
apart throughout: conflating them was what made momentum variants
churn in validation. Deterministic, standard library only.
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
# Incumbents get this score bonus: rotation must clear a clear-signal bar,
# which kept turnover (and therefore fee/impact drag) low in validation.
HYSTERESIS = 0.02
MIN_DELTA_FRAC = 0.02
MAX_SLIPPAGE_BPS = 800
MAX_WEIGHT = 0.245
REGIME_LOOKBACK = 12
# (lookback hours, weight) for the reversal score; score negates returns,
# so recent losers rank first. 6h/12h carry the signal; 3h/24h only tilt it.
SCORE_WINDOWS = ((3, 0.5), (6, 1.0), (12, 1.0), (24, 0.5))
# (regime-return floor, invested fraction), checked best-regime first.
# The 20% hard-down tier is the main defence versus buy-and-hold.
EXPOSURE_TIERS = ((0.0, 0.98), (-0.02, 0.60))
HARD_DOWN_EXPOSURE = 0.20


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
        """Return over the last `hours` bars (shorter if history is short)."""
        closes = self.closes.get(symbol, [])
        if len(closes) < 2:
            return 0.0
        span = min(hours, len(closes) - 1)
        return closes[-1] / closes[-1 - span] - 1.0

    def _symbols(self, state):
        return sorted(state.symbols.keys())

    def _values(self, state):
        """Current position values in quote units, by symbol."""
        return {symbol: state.value(symbol, holding.qty)
                for symbol, holding in state.positions.items()}

    def _reversal_score(self, symbol):
        """Weighted multi-horizon reversal score; higher = fell more."""
        weighted = sum(weight * self._ret(symbol, hours)
                       for hours, weight in SCORE_WINDOWS)
        bonus = HYSTERESIS if symbol in self.held else 0.0
        return bonus - weighted

    def _ranked(self, symbols):
        """Symbols best-first by reversal score, name breaking ties."""
        scores = {symbol: self._reversal_score(symbol) for symbol in symbols}
        return sorted(symbols, key=lambda s: (-scores[s], s))

    def _regime_return(self, symbols):
        """Market regime: half the median 12h return, half SOL's."""
        median = statistics.median(
            [self._ret(s, REGIME_LOOKBACK) for s in symbols])
        if "SOL" not in symbols:
            return median
        return 0.5 * median + 0.5 * self._ret("SOL", REGIME_LOOKBACK)

    @staticmethod
    def _exposure(regime):
        for floor, invested in EXPOSURE_TIERS:
            if regime > floor:
                return invested
        return HARD_DOWN_EXPOSURE

    def _sell_order(self, state, symbol, want, have, min_delta):
        """Sell down to `want` (fully when the remainder is dust)."""
        if have <= 0 or have - want <= min_delta:
            return None
        holding = state.positions[symbol]
        if want <= min_delta:
            qty = holding.qty
        else:
            qty = holding.qty * (have - want) // have
        if qty <= 0:
            return None
        return {"side": "sell", "symbol": symbol, "qty": qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _buy_order(self, state, symbol, want, have, min_delta, cash_left):
        """Buy up to `want`, capped by cash on hand and the weight room."""
        if want - have <= min_delta:
            return None, cash_left
        spend = min(want - have, cash_left * 99 // 100,
                    state.weight_room(symbol))
        if spend <= min_delta:
            return None, cash_left
        order = {"side": "buy", "symbol": symbol,
                 "notional_quote_units": spend,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}
        return order, cash_left - spend

    def _orders_toward(self, state, target, side):
        """Orders of one side moving positions toward target weights.

        Only one side is emitted per bar: sell proceeds do not fund buys
        in the same reply, so rotations stage sells first, buys next bar.
        Deltas under MIN_DELTA_FRAC of equity are skipped as fee drag.
        """
        equity = max(state.equity, 1)
        values = self._values(state)
        min_delta = int(MIN_DELTA_FRAC * equity)
        orders = []
        cash_left = state.cash
        for symbol in self._symbols(state):
            want = int(target.get(symbol, 0.0) * equity)
            have = values.get(symbol, 0)
            if side == "sell":
                order = self._sell_order(state, symbol, want, have, min_delta)
            else:
                order, cash_left = self._buy_order(
                    state, symbol, want, have, min_delta, cash_left)
            if order is not None:
                orders.append(order)
        return orders

    def _buys_needed(self, state, target):
        """True if any target weight is materially above what is held."""
        values = self._values(state)
        threshold = MIN_DELTA_FRAC * state.equity
        return any(target.get(s, 0.0) * state.equity - values.get(s, 0)
                   > threshold for s in self._symbols(state))

    # -- strategy --------------------------------------------------------
    def _target_weights(self, state):
        """Equal weights for the top reversal names, regime-scaled.

        Selection and sizing are deliberately separate decisions: the
        ranking picks *what* to hold (top TOP_K losers, incumbents
        protected by hysteresis), the regime picks *how much* of the
        equity is invested at all. Each name is capped at MAX_WEIGHT
        so a small universe cannot concentrate the whole book.
        """
        symbols = self._symbols(state)
        top = self._ranked(symbols)[:TOP_K]
        exposure = self._exposure(self._regime_return(symbols))
        self.held = top
        if not top:
            return {}
        weight = min(MAX_WEIGHT, exposure / len(top))
        return {symbol: weight for symbol in top}

    def _begin_rotation(self, state, target, stage_always=False):
        """Start moving toward `target`, staging sells before buys.

        Buys are deferred to the next bar (via pending_target) whenever
        sells must settle first; with nothing to sell, buys go now.
        `stage_always` is used for the first full allocation, where the
        buy stage runs next bar even if no buy looks needed yet.
        """
        sells = self._orders_toward(state, target, "sell")
        if not sells:
            return self._orders_toward(state, target, "buy")
        if stage_always or self._buys_needed(state, target):
            self.pending_target = target
        return sells

    def _probe_target(self, state):
        """Bar-0 probe: equal weight across the whole universe."""
        symbols = self._symbols(state)
        return {s: PROBE_EXPOSURE / len(symbols) for s in symbols}

    def _rebalance_due(self, t):
        return (t >= FIRST_REBALANCE
                and t - self.last_rebalance >= REBALANCE_EVERY)

    def on_batch(self, state, batch):
        self._record(batch)
        if state.warming_up:
            return []
        t = state.seq - state.warmup_bars

        # Second stage of a rotation: buys toward last bar's target.
        if self.pending_target is not None:
            target, self.pending_target = self.pending_target, None
            return self._orders_toward(state, target, "buy")

        if not self.probed:
            self.probed = True
            # Long warm-up means history already exists: skip the probe
            # and allocate in full; otherwise probe at half weight.
            if state.warmup_bars >= REGIME_LOOKBACK:
                self.last_rebalance = t
                return self._begin_rotation(
                    state, self._target_weights(state), stage_always=True)
            return self._orders_toward(state, self._probe_target(state), "buy")

        if self._rebalance_due(t):
            self.last_rebalance = t
            return self._begin_rotation(state, self._target_weights(state))

        return []


_bot = Bot()
makefun_bars.run(_bot.on_batch)
