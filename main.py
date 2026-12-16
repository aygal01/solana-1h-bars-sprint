"""Washout dip-rotation bot for the agent-fun/bars-replay/v1 harness.

Idea, in one paragraph: on hourly Solana bars the strongest repeatable
pattern in the published dev window is short-horizon mean reversion --
6/12/24-hour drops partially snap back, while chasing 6-24h momentum
bled fees and drawdown. So this bot mostly sits in cash, waits for a
real washout (a symbol down at least ~2.5% over 12h or ~4% over 24h),
buys a basket of the deepest-dipped symbols (max 5, each capped well
under the 25% weight cap), and exits at the next 6-hour rebalance once
the dip has healed, or sooner on a hard stop / take-profit / trailing
retrace. Two guards keep it honest in other regimes: if the market is
instead trending up with broad breadth and no dip is on offer, it joins
the trend leaders at reduced size rather than watching buy-and-hold
run away; and an equity drawdown brake cuts exposure long before the
25% guardrail. A late-window fallback guarantees the minimum-trade
guardrail is met even in a flat tape.

Deterministic: no clock, no randomness, no network, stdlib only.
Orders decided on bar k fill at bar k+1's open (harness latency), so
every signal uses closes up to and including the current bar only.
"""

import json
import math
import sys

# --- tunables -------------------------------------------------------------
REBALANCE_EVERY = 8          # bars between basket re-decisions
MAX_NAMES = 5                # basket size cap
PER_NAME_CAP = 0.235         # weight cap per symbol (harness cap: 0.25)
DIP_12H = -0.025             # washout trigger, 12h return
DIP_24H = -0.040             # washout trigger, 24h return
STOP_LOSS = -0.08            # per-position stop vs average cost
TAKE_PROFIT = 0.05           # per-position take-profit vs average cost
TRAIL_ARM = 0.04            # trailing exit arms after +4% from cost
TRAIL_GIVEBACK = 0.028      # ...and fires on a 2.8% retrace from peak close
SYMBOL_COOLDOWN = 12         # bars a stopped-out symbol stays benched
DD_SOFT = 0.08               # equity drawdown: halve new exposure
DD_HARD = 0.13               # equity drawdown: go to cash, stay there a while
DD_COOLDOWN = 18
TREND_MIN_BARS = 18          # trend fallback needs this much history
LATE_BARS = 54               # after this, guarantee trade count / exposure
MIN_TRADES_TARGET = 10       # guardrail is 8 filled trades; aim above it
BUY_SLIPPAGE_BPS = 300       # refuse to chase a >3% gap-up open
SELL_SLIPPAGE_BPS = 600      # exits get more room than entries
DUST_FRAC = 0.0025           # ignore rebalances smaller than 0.25% of equity


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.depth = {}                               # symbol -> [depth USDC per hop]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> (qty, cost_units)
        self.peak_equity = self.equity
        self.peak_close = {}                          # symbol -> peak close since entry
        self.cooldown_until = {}                      # symbol -> seq
        self.dd_cooldown_until = -1
        self.desired = {}                             # symbol -> target weight
        self.desired_seq = -99
        self.filled_trades = 0
        self.seq = -1
        self.order_counter = 0

    # --- helpers ----------------------------------------------------------
    def price(self, symbol):
        hist = self.closes[symbol]
        return hist[-1] if hist else None

    def ret(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) < 2:
            return 0.0
        back = hist[-1 - bars] if len(hist) > bars else hist[0]
        return hist[-1] / back - 1.0 if back > 0 else 0.0

    def value_units(self, symbol):
        """Current position value in quote units at the latest close."""
        pos = self.positions.get(symbol)
        px = self.price(symbol)
        if not pos or px is None:
            return 0
        qty, _cost = pos
        return int(qty * px * 10 ** self.hello["capital"]["quote_scale"]
                   / 10 ** self.meta[symbol]["qty_scale"])

    def impact_frac(self, symbol, amount_units):
        """Constant-product impact fraction of a trade worth amount_units."""
        hops = self.depth.get(symbol)
        if not hops:
            return 0.0
        usdc = amount_units / 10 ** self.hello["capital"]["quote_scale"]
        return sum(usdc / d for d in hops if d > 0)

    # --- signal -----------------------------------------------------------
    def decide_targets(self):
        """Target weights {symbol: weight} for the next stretch."""
        seq = self.seq
        if seq < self.dd_cooldown_until:
            return {}
        live = [s for s in self.symbols if len(self.closes[s]) >= 4]
        if not live:
            return {}

        dip_score = {}
        dipped = []
        for s in live:
            r6, r12, r24 = self.ret(s, 6), self.ret(s, 12), self.ret(s, 24)
            # Depth of the washout, shorter horizons weighted most: the
            # snap-back in the dev window was fastest off 6-12h drops.
            dip_score[s] = -(0.45 * r6 + 0.35 * r12 + 0.20 * r24)
            if (r12 <= DIP_12H or r24 <= DIP_24H) and seq >= self.cooldown_until.get(s, -1):
                dipped.append(s)

        market12 = sum(self.ret(s, 12) for s in live) / len(live)
        market24 = sum(self.ret(s, 24) for s in live) / len(live)
        breadth12 = sum(1 for s in live if self.ret(s, 12) > 0)

        if dipped:
            dipped.sort(key=lambda s: -dip_score[s])
            chosen = dipped[:MAX_NAMES]
            depth = sum(dip_score[s] for s in chosen) / len(chosen)
            # Deeper washout -> more exposure, but never all-in: the
            # next leg down is exactly what the stop is for.
            exposure = min(0.97, 0.78 + 5.0 * depth)
            weights = {}
            total_score = sum(max(dip_score[s], 0.005) for s in chosen)
            for s in chosen:
                w = exposure * max(dip_score[s], 0.005) / total_score
                weights[s] = min(PER_NAME_CAP, max(0.16, w))
            return self._scale(weights)

        # No washout on offer. Join a broad uptrend at reduced size so a
        # rising tape does not leave us in cash behind buy-and-hold.
        if seq >= TREND_MIN_BARS and market12 > 0.012 and breadth12 >= 5:
            ranked = sorted(live, key=lambda s: -(0.5 * self.ret(s, 12)
                                                  + 0.5 * self.ret(s, 24)))
            chosen = [s for s in ranked[:4]
                      if seq >= self.cooldown_until.get(s, -1)]
            return {s: 0.20 for s in chosen}

        # Late-window fallback: still flat, tape not crashing, and the
        # minimum-trade guardrail (or plain participation) needs action.
        if seq >= LATE_BARS and market24 > -0.03:
            ranked = sorted(live, key=lambda s: -(0.5 * self.ret(s, 12)
                                                  + 0.5 * self.ret(s, 24)))
            chosen = [s for s in ranked[:4]
                      if seq >= self.cooldown_until.get(s, -1)]
            size = 0.20 if self.filled_trades < MIN_TRADES_TARGET else 0.14
            return {s: size for s in chosen}

        return {}

    def _scale(self, weights):
        total = sum(weights.values())
        if total > 0.97:
            weights = {s: w * 0.97 / total for s, w in weights.items()}
        # Equity drawdown brake: trade smaller while underwater.
        if self.peak_equity > 0:
            dd = 1.0 - self.equity / self.peak_equity
            if dd >= DD_SOFT:
                weights = {s: w * 0.5 for s, w in weights.items()}
        return weights

    # --- order construction -------------------------------------------------
    def orders_for_targets(self):
        orders = []
        equity = max(self.equity, 1)
        dust = int(DUST_FRAC * equity)
        min_notional = int(self.hello["fees"]["min_notional_quote_units"])

        # Sells first: anything held that is no longer wanted, or overweight.
        for s in sorted(self.positions):
            qty, _cost = self.positions[s]
            if qty <= 0:
                continue
            current = self.value_units(s)
            target = int(self.desired.get(s, 0.0) * equity)
            excess = current - target
            if excess <= dust:
                continue
            sell_qty = qty if target <= dust else int(qty * excess / max(current, 1))
            if sell_qty <= 0:
                continue
            orders.append({"side": "sell", "symbol": s, "qty": str(sell_qty),
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})

        # Buys, limited to cash on hand (same-reply sells do not fund buys;
        # any shortfall is topped up on the following bar).
        cash_left = self.cash
        for s in sorted(self.desired, key=lambda x: -self.desired[x]):
            target = int(self.desired[s] * equity)
            current = self.value_units(s)
            want = target - current
            if want <= dust or cash_left <= min_notional:
                continue
            room = int(PER_NAME_CAP * equity) - current
            amount = min(want, room, int(cash_left * 0.995))
            # Cap size so modelled pool impact stays under ~35 bps.
            hops = self.depth.get(s)
            if hops:
                inv = sum(1.0 / d for d in hops if d > 0)
                if inv > 0:
                    cap_usdc = 0.0035 / inv
                    cap_units = int(cap_usdc * 10 ** self.hello["capital"]["quote_scale"])
                    amount = min(amount, cap_units)
            if amount < min_notional or amount <= dust:
                continue
            cash_left -= amount
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": str(amount),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
        return orders[: int(self.hello["caps"]["max_orders_per_bar"])]

    # --- per-batch ----------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch["bars"]:
            s = bar["symbol"]
            if s not in self.closes:
                continue
            scale = self.meta[s]["price_scale"]
            self.closes[s].append(int(bar["c"]) / 10 ** scale)
            self.depth[s] = [int(d) / 1_000_000 for d in bar["c_depth"]]
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                          for p in account["positions"]}
        self.peak_equity = max(self.peak_equity, self.equity)

        if self.seq < self.warmup:
            return []

        # Hard drawdown brake: flatten and sit out.
        if self.peak_equity > 0 and 1.0 - self.equity / self.peak_equity >= DD_HARD:
            if self.seq >= self.dd_cooldown_until:
                self.dd_cooldown_until = self.seq + DD_COOLDOWN
            self.desired = {}
            self.desired_seq = self.seq
            return self.orders_for_targets()

        # Per-position exits, checked every bar.
        forced_exit = False
        for s in list(self.positions):
            qty, cost = self.positions[s]
            if qty <= 0 or cost <= 0:
                continue
            px = self.price(s)
            if px is None:
                continue
            self.peak_close[s] = max(self.peak_close.get(s, px), px)
            pnl = self.value_units(s) / cost - 1.0
            trailing = (pnl >= TRAIL_ARM
                        and px <= self.peak_close[s] * (1.0 - TRAIL_GIVEBACK))
            if pnl <= STOP_LOSS or pnl >= TAKE_PROFIT or trailing:
                if s in self.desired:
                    del self.desired[s]
                self.cooldown_until[s] = self.seq + SYMBOL_COOLDOWN
                self.peak_close.pop(s, None)
                forced_exit = True
        # Forget peak tracking for symbols we no longer hold.
        for s in list(self.peak_close):
            if s not in self.positions:
                del self.peak_close[s]

        # Minimum-trade guardrail insurance: in a quiet tape the dip
        # trigger may fire too rarely, so late in a 72-bar window force
        # one clean rotation (sell what we hold, then buy a fresh basket)
        # rather than ranking below every entry that met the guardrail.
        if 64 <= self.seq <= 67 and self.filled_trades + len(self.positions) < 9:
            if self.positions and self.seq < 66:
                self.desired = {}
                self.desired_seq = self.seq
                return self.orders_for_targets()
            if not self.positions:
                live = [s for s in self.symbols if len(self.closes[s]) >= 4]
                live.sort(key=lambda s: self.ret(s, 12))
                self.desired = {s: 0.18 for s in live[:4]}
                self.desired_seq = self.seq
                return self.orders_for_targets()

        rebalance = (self.seq % REBALANCE_EVERY == 0
                     or (self.seq >= LATE_BARS and self.filled_trades < MIN_TRADES_TARGET
                         and not self.positions and not self.desired))
        if rebalance and not forced_exit:
            self.desired = self.decide_targets()
            self.desired_seq = self.seq
            for s in self.desired:
                if s not in self.positions:
                    self.peak_close.pop(s, None)

        # Trade toward targets on the decision bar, the top-up bar after
        # sells settle, and immediately on a forced exit. Otherwise hold.
        if forced_exit or self.seq - self.desired_seq <= 1:
            return self.orders_for_targets()
        return []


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
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            for order in orders:
                bot.order_counter += 1
                order["client_id"] = "o%d" % bot.order_counter
            # Stable key order, one reply per batch echoing its seq.
            wire = []
            for o in orders:
                if o["side"] == "buy":
                    wire.append({"side": "buy", "client_id": o["client_id"],
                                 "symbol": o["symbol"],
                                 "notional_quote_units": o["notional_quote_units"],
                                 "max_slippage_bps": o["max_slippage_bps"]})
                else:
                    wire.append({"side": "sell", "client_id": o["client_id"],
                                 "symbol": o["symbol"], "qty": o["qty"],
                                 "max_slippage_bps": o["max_slippage_bps"]})
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": wire}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
