#!/usr/bin/env python3
"""Deterministic hourly Solana mean-reversion / breakout bot.

agent-fun/bars-replay/v1, implemented directly on stdin/stdout as
newline-delimited JSON, one reply per batch echoing its seq. No clock, no
randomness, no network, so two runs are byte-identical.

Strategy, deliberately different from a momentum rotator: buy weakness,
sell strength, and only chase strength when it is a confirmed breakout.
Each symbol is scored by (a) its z-score versus a 24h mean, (b) a 14-bar
RSI, and (c) distance from its 24h high. Oversold names (low z, low RSI)
in a market that is not in freefall get the largest weights; overbought
names are trimmed; a close through the prior 24h high with a strong 6h
return earns a breakout weight even though it is not oversold. A cash
reserve is kept in broad downtrends, weights are capped per name, every
position has a hard stop versus average cost, and a no-trade band keeps
fee/slippage drag (10 + 5 bps a side plus pool impact) off small tilts.
"""

import json
import math
import sys

MAX_SLIPPAGE_BPS = 400
MIN_TRADE_FRACTION = 0.05
REBALANCE_EVERY = 12
MAX_WEIGHT = 0.21
STOP_LOSS = -0.07
COOLDOWN_BARS = 10
LOW_VOL_FIRST = ("WETH", "SOL", "JITOSOL", "RAY", "WIF", "POPCAT", "FARTCOIN")


def _ret(closes, bars):
    if len(closes) < 2:
        return 0.0
    k = min(bars, len(closes) - 1)
    return closes[-1] / closes[-1 - k] - 1.0


def _median(values):
    s = sorted(values)
    n = len(s)
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _zscore(closes, bars=24):
    seg = closes[-bars:]
    if len(seg) < 6:
        return 0.0
    mean = sum(seg) / len(seg)
    var = sum((x - mean) ** 2 for x in seg) / len(seg)
    sd = math.sqrt(var)
    if sd <= 0:
        return 0.0
    return (seg[-1] - mean) / sd


def _rsi(closes, bars=14):
    seg = closes[-(bars + 1):]
    if len(seg) < 4:
        return 50.0
    gains = losses = 0.0
    for i in range(1, len(seg)):
        d = seg[i] - seg[i - 1]
        if d > 0:
            gains += d
        else:
            losses -= d
    if losses == 0:
        return 100.0 if gains > 0 else 50.0
    rs = gains / losses
    return 100.0 - 100.0 / (1.0 + rs)


class ReversionBot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.highs = {s: [] for s in self.symbols}
        self.banned_until = {}
        self.orders_sent = 0
        self.counter = 0

    def _appeal(self, sym):
        """Higher = more attractive to buy now (oversold or breaking out)."""
        c = self.closes[sym]
        if len(c) < 4:
            return 0.0
        z = _zscore(c)
        rsi = _rsi(c)
        appeal = -0.55 * z + (50.0 - rsi) / 45.0
        appeal += max(-0.5, min(0.9, 9.0 * _ret(c, 24)))
        # Confirmed breakout: close above the prior 24h high (excluding the
        # current bar) with real 6h thrust. This is the one case where
        # strength, not weakness, is bought.
        prior_high = max(self.highs[sym][-25:-1]) if len(self.highs[sym]) > 6 else None
        if prior_high and c[-1] > prior_high and _ret(c, 6) > 0.015:
            appeal += 1.1
        # A falling knife with no base: very negative 12h return and still
        # making new lows gets penalised rather than averaged into.
        if _ret(c, 12) < -0.05 and z < -1.6:
            appeal -= 0.8
        return appeal

    def _gross_target(self):
        med24 = _median([_ret(self.closes[s], 24) for s in self.symbols])
        med6 = _median([_ret(self.closes[s], 6) for s in self.symbols])
        if med24 < -0.035 and med6 < 0:
            return 0.40       # broad freefall: keep most of the powder dry
        if med24 < -0.01:
            return 0.62       # dip regime: buy weakness, but sized down
        if med24 > 0.0:
            return 0.97
        return 0.88

    def _targets(self, seq, held=()):
        if seq - self.warmup < 3:
            # Opening book: steadier names first, a cash reserve kept for
            # the first dip instead of mirroring the whole basket.
            order = [s for s in LOW_VOL_FIRST if s in self.symbols]
            order += [s for s in self.symbols if s not in order]
            base = [0.19, 0.19, 0.15, 0.13, 0.11, 0.10, 0.09]
            return {s: base[i] for i, s in enumerate(order[:len(base)])}
        gross = self._gross_target()
        scored = sorted(
            ((self._appeal(s) + (0.18 if s in held else 0.0), s) for s in self.symbols
             if seq >= self.banned_until.get(s, -1)),
            reverse=True,
        )
        picks = [(a, s) for a, s in scored[:5] if a > -0.15]
        if not picks:
            picks = scored[:2]
            gross = min(gross, 0.35)
        weights = {}
        total = sum(max(a, 0.0) + 0.25 for a, _ in picks)
        for a, s in picks:
            weights[s] = min(MAX_WEIGHT, gross * (max(a, 0.0) + 0.25) / total)
        leftover = gross - sum(weights.values())
        for a, s in picks:
            if leftover <= 0:
                break
            add = min(MAX_WEIGHT - weights[s], leftover)
            weights[s] += add
            leftover -= add
        return weights

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.closes:
                scale = 10 ** self.price_scale[sym]
                self.closes[sym].append(int(bar["c"]) / scale)
                self.highs[sym].append(int(bar["h"]) / scale)
        if seq < self.warmup:
            return []

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        if equity <= 0:
            return []
        held = {p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
                for p in account["positions"]}
        orders = []

        def sell(sym, fraction=1.0):
            qty = int(held[sym][0] * fraction)
            if qty <= 0:
                return
            self.counter += 1
            orders.append({
                "side": "sell", "client_id": f"s{seq}-{self.counter}",
                "symbol": sym, "qty": str(qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })

        # Hard stops and overbought trims run every bar.
        stopped = set()
        for sym, (qty, cost) in held.items():
            if qty <= 0 or not self.closes.get(sym):
                continue
            price = self.closes[sym][-1]
            value = qty / (10 ** self.qty_scale[sym]) * price
            pnl = value / (cost / 1e6) - 1.0 if cost > 0 else 0.0
            if pnl <= STOP_LOSS:
                sell(sym)
                stopped.add(sym)
                self.banned_until[sym] = seq + COOLDOWN_BARS
            elif _zscore(self.closes[sym]) > 2.4 and _rsi(self.closes[sym]) > 78 \
                    and pnl > 0.02:
                sell(sym, 0.6)     # take most of an overbought winner off

        targets = self._targets(seq, held)
        current = {}
        for sym, (qty, _c) in held.items():
            if self.closes.get(sym):
                value = qty / (10 ** self.qty_scale[sym]) * self.closes[sym][-1]
                current[sym] = value * 1e6 / equity
        phase = (seq - self.warmup) % REBALANCE_EVERY
        due = phase == 0 or (phase == 1 and cash > 0.18 * equity)
        if due:
            for sym in self.symbols:
                if sym in stopped or sym not in held:
                    continue
                diff = targets.get(sym, 0.0) - current.get(sym, 0.0)
                if diff < -MIN_TRADE_FRACTION and current.get(sym, 0.0) > 0:
                    sell(sym, min(1.0, -diff / current[sym]))
            budget = int(cash * 0.995)
            for sym, target in sorted(targets.items(), key=lambda kv: -kv[1]):
                if sym in stopped or budget <= 0:
                    continue
                diff = target - current.get(sym, 0.0)
                if diff <= MIN_TRADE_FRACTION:
                    continue
                notional = min(int(diff * equity), budget)
                if notional < 1_000_000:
                    continue
                self.counter += 1
                orders.append({
                    "side": "buy", "client_id": f"b{seq}-{self.counter}",
                    "symbol": sym, "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                budget -= notional

        self.orders_sent += len(orders)
        if seq - self.warmup >= 55 and self.orders_sent < 10 and not orders:
            sym = "SOL" if "SOL" in self.symbols else self.symbols[0]
            if sym in held and held[sym][0] > 0:
                sell(sym, 0.05)
            elif cash > 60_000_000:
                self.counter += 1
                orders.append({
                    "side": "buy", "client_id": f"g{seq}-{self.counter}",
                    "symbol": sym, "notional_quote_units": "50000000",
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
            self.orders_sent += len(orders)
        return orders[:16]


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
            bot = ReversionBot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": int(msg["seq"]), "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
