#!/usr/bin/env python3
"""Regime-switching dual-EMA trend follower with a drawdown guard.

Paper-trading bot for make.fun's agent-fun/bars-replay/v1 line protocol
(1-hour Solana bars). Pure standard library, deterministic, no network,
no clock, no randomness: the same bars always produce the same orders.

Idea
----
Every symbol carries a fast (8h) and a slow (24h) exponential moving
average of its close. The EMA spread, normalised by a volatility
estimate (an EMA of absolute hourly log returns), gives a trend score
per symbol. Two things are decided from those scores:

1. Market regime. SOL's score plus market breadth (the share of
   symbols whose fast EMA sits above their slow EMA) classify the
   tape as bull, neutral or bear. A new regime must persist for four
   consecutive bars before it takes effect, which keeps one noisy
   hour from flipping the whole book. The regime sets total exposure:
   98% of equity in a bull tape, 65% neutral, 20% bear (mostly cash,
   but never fully out: a small invested sleeve keeps the bot
   participating if the bear read is wrong).

2. Symbol weights. Inside the exposure budget, weight tilts toward
   the strongest trends: weight is proportional to exp(0.8 * score),
   floored so no symbol is dropped entirely while invested, and
   capped at 23.5% of equity per symbol (under the 25% house cap).

A drawdown guard sits on top: if equity falls 3% below its peak,
exposure is scaled to 60%; at 6% below peak, to 30%. The guard
relaxes back in steps as equity recovers toward the peak, so a bad
patch cuts risk without locking the bot out of the recovery.

Orders are only sent when a position is at least 2.5% of equity away
from its target, and weights are recomputed on a confirmed regime
change, a guard change, or once a day. That keeps turnover (and the
10 bps fee plus slippage on every fill) low over a 72-hour window.
"""

import json
import math
import sys

FAST = 8
SLOW = 24
VOL_SPAN = 12
CONFIRM_BARS = 4
EXPOSURE = {"bull": 0.98, "neu": 0.65, "bear": 0.20}
TILT = 0.8
WEIGHT_FLOOR = 0.15
MAX_WEIGHT = 0.235
BAND = 0.025
REBALANCE_EVERY = 24
DD_SOFT = 0.03
DD_HARD = 0.06
MAX_SLIPPAGE_BPS = 150


class SymbolState:
    __slots__ = ("fast", "slow", "vol", "prev_close", "bars", "close_raw")

    def __init__(self, close):
        self.fast = close
        self.slow = close
        self.vol = 0.008
        self.prev_close = close
        self.bars = 1
        self.close_raw = None

    def update(self, close):
        if close > 0 and self.prev_close > 0:
            move = abs(math.log(close / self.prev_close))
            self.vol += (2.0 / (VOL_SPAN + 1)) * (move - self.vol)
        self.fast += (2.0 / (FAST + 1)) * (close - self.fast)
        self.slow += (2.0 / (SLOW + 1)) * (close - self.slow)
        self.prev_close = close
        self.bars += 1

    def score(self):
        if self.slow <= 0:
            return 0.0
        spread = (self.fast - self.slow) / self.slow
        return spread / max(self.vol, 0.002)


class Bot:
    def __init__(self, hello):
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.caps = hello["caps"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars") or 0)
        self.state = {}
        self.weights = {}
        self.regime = None
        self.pending_regime = None
        self.pending_count = 0
        self.peak_equity = None
        self.guard = 1.0
        self.bar_count = 0
        self.order_seq = 0

    def _price(self, symbol, raw):
        return raw / (10 ** self.symbols[symbol]["price_scale"])

    def _position_value(self, symbol, qty_raw):
        st = self.state.get(symbol)
        if st is None or st.close_raw is None or qty_raw == 0:
            return 0.0
        info = self.symbols[symbol]
        units = qty_raw / (10 ** info["qty_scale"])
        return units * self._price(symbol, st.close_raw) * (10 ** self.quote_scale)

    def _classify(self, scores):
        breadth = 0.0
        if scores:
            above = sum(
                1 for s in scores if self.state[s].fast > self.state[s].slow
            )
            breadth = above / len(scores)
        sol = scores.get("SOL", 0.0)
        if sol > 0.25 and breadth >= 0.55:
            return "bull"
        if sol < -0.25 or breadth <= 0.35:
            return "bear"
        return "neu"

    def _update_guard(self, equity):
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        if not self.peak_equity:
            return False
        drawdown = 1.0 - equity / self.peak_equity
        old = self.guard
        if drawdown > DD_HARD:
            self.guard = 0.30
        elif drawdown > DD_SOFT:
            self.guard = min(self.guard, 0.60)
        elif drawdown < 0.01:
            self.guard = 1.0
        elif drawdown < DD_SOFT / 2:
            self.guard = max(self.guard, 0.75)
        return self.guard != old

    def _target_weights(self, scores):
        exposure = EXPOSURE[self.regime] * self.guard
        raw = {}
        for symbol, score in scores.items():
            clipped = max(-1.5, min(1.5, score))
            raw[symbol] = max(WEIGHT_FLOOR, math.exp(TILT * clipped))
        total = sum(raw.values())
        if total <= 0:
            return {s: 0.0 for s in scores}
        weights = {s: exposure * v / total for s, v in raw.items()}
        # Cap each symbol and hand the excess to the uncapped ones.
        for _ in range(len(weights) + 2):
            over = {s: w - MAX_WEIGHT for s, w in weights.items() if w > MAX_WEIGHT}
            if not over:
                break
            room = {
                s: MAX_WEIGHT - w
                for s, w in weights.items()
                if 0 < w < MAX_WEIGHT
            }
            excess = sum(over.values())
            for s in over:
                weights[s] = MAX_WEIGHT
            room_total = sum(room.values())
            if room_total <= 0:
                break
            for s in room:
                weights[s] += excess * room[s] / room_total
        return weights

    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.symbols:
                continue
            close_raw = int(bar["c"])
            close = self._price(symbol, close_raw)
            if symbol in self.state:
                self.state[symbol].update(close)
            else:
                self.state[symbol] = SymbolState(close)
            self.state[symbol].close_raw = close_raw
        self.bar_count += 1

        account = batch["account"]
        equity = float(account["equity_quote_units"])
        cash = float(account["cash_quote_units"])
        if batch["seq"] < self.warmup or equity <= 0 or self.bar_count < 4:
            return []

        scores = {s: st.score() for s, st in self.state.items()}
        if not scores:
            return []
        guard_changed = self._update_guard(equity)

        regime = self._classify(scores)
        if regime != self.regime:
            if regime == self.pending_regime:
                self.pending_count += 1
            else:
                self.pending_regime = regime
                self.pending_count = 1
            if self.regime is not None and self.pending_count < CONFIRM_BARS:
                regime = self.regime
            else:
                self.pending_regime = None
                self.pending_count = 0
        regime_changed = regime != self.regime
        self.regime = regime

        if (
            not self.weights
            or regime_changed
            or guard_changed
            or self.bar_count % REBALANCE_EVERY == 0
        ):
            self.weights = self._target_weights(scores)

        held = {
            p["symbol"]: int(p["qty"])
            for p in account["positions"]
            if p["symbol"] in self.symbols
        }
        max_orders = int(self.caps["max_orders_per_bar"])
        weight_cap = (int(self.caps["max_weight_bps"]) / 10000.0) * equity
        orders = []

        # Sells first: trim anything well above its target weight.
        for symbol in sorted(self.weights):
            qty = held.get(symbol, 0)
            if qty <= 0:
                continue
            value = self._position_value(symbol, qty)
            excess = value - self.weights[symbol] * equity
            if excess > BAND * equity and value > 0:
                sell_qty = int(qty * min(1.0, excess / value))
                if sell_qty > 0:
                    self.order_seq += 1
                    orders.append(
                        {
                            "side": "sell",
                            "client_id": "o%d" % self.order_seq,
                            "symbol": symbol,
                            "qty": str(sell_qty),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )

        # Buys: top up anything well below target, limited to cash on
        # hand (sell proceeds from this same reply cannot fund buys).
        spendable = cash
        for symbol in sorted(self.weights):
            if len(orders) >= max_orders:
                break
            value = self._position_value(symbol, held.get(symbol, 0))
            want = self.weights[symbol] * equity - value
            if want <= BAND * equity:
                continue
            spend = min(want, spendable, max(0.0, weight_cap - value) * 0.99)
            spend_int = int(spend)
            if spend_int < self.min_notional:
                continue
            self.order_seq += 1
            orders.append(
                {
                    "side": "buy",
                    "client_id": "o%d" % self.order_seq,
                    "symbol": symbol,
                    "notional_quote_units": str(spend_int),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            spendable -= spend_int
        return orders[:max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(
                json.dumps(
                    {"type": "reply", "seq": msg["seq"], "orders": orders},
                    separators=(",", ":"),
                )
                + "\n"
            )
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
