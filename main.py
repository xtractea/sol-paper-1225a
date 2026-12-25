"""Breakout trend-following paper bot for hourly Solana bars (72h window).

Where a rotation bot spreads weight across the whole basket, this bot
concentrates: at most three positions, and only in symbols that are
proving a trend right now -- closing through their recent hourly high
range, or riding a fast-over-slow EMA stack with positive six-hour
drift.  Entries are refused when market breadth is poor (few symbols
above their slow EMA), because breakouts in a falling tape are mostly
traps; in that regime the bot sits in cash, which is how it tries to
beat buy-and-hold over a hostile 72 hours.  Position size shrinks as
a symbol's hourly volatility rises, so a wild meme name cannot take
the same budget as SOL.

Exits run every bar, independent of the entry clock: a hard stop, an
ATR-scaled trailing stop from the peak close, an EMA-stack breakdown,
and a dead-money exit for positions that have gone nowhere for a day
and a half.  After any exit the symbol cools down for eight bars so
the bot cannot immediately re-buy the breakdown it just sold.  A
late-window catch-up guarantees the minimum-trades guardrail with
small, trend-aligned orders rather than desperate ones.

Deterministic and offline: no clock, no environment, no randomness;
symbols are always iterated in sorted order.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

MAX_SLOTS = 3               # concentrate; cash is the fourth position
MIN_HISTORY = 10            # closes needed before any entry logic
BUDGET = 0.85               # max fraction of equity deployed
CASH_FLOOR = 0.10
WEIGHT_CEIL = 0.24          # stay under the venue weight cap with margin
BREAKOUT_SPAN = 18          # hourly highs a close must clear
RSI_CEIL = 74               # do not chase an exhausted spike
MIN_BREADTH = 0.40          # fraction of symbols above slow EMA to trade
HARD_STOP = 0.94            # value/cost floor per position
TRAIL_FLOOR = 0.035         # tightest trailing giveback
TRAIL_ATR_MULT = 2.2
DEAD_MONEY_BARS = 36
COOLDOWN_BARS = 8
ENTRY_SLIP_BPS = 200
EXIT_SLIP_BPS = 300
CATCHUP_FROM = 34           # guardrail is >=8 trades; start nudging here
CATCHUP_TARGET = 9
CORRELATED = (frozenset(("SOL", "JITOSOL")),)


class Tape:
    def __init__(self):
        self.closes = {}
        self.highs = {}
        self.entry_seq = {}
        self.peak = {}
        self.cooldown_until = {}
        self.pending_buy = {}
        self.pending_sell = {}
        self.took_partial = set()   # symbols already trimmed at +12%
        self.orders_sent = 0

    def record(self, state, batch):
        for bar in sorted(batch["bars"], key=lambda b: b["symbol"]):
            meta = state.symbols[bar["symbol"]]
            scale = 10 ** meta["price_scale"]
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]) / scale)
            self.highs.setdefault(bar["symbol"], []).append(int(bar["h"]) / scale)


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def atr_frac(closes, span=14):
    """Mean absolute hourly move as a fraction of price (close-only ATR)."""
    if len(closes) < 3:
        return 0.01
    moves = [abs(closes[i] / closes[i - 1] - 1.0)
             for i in range(max(1, len(closes) - span), len(closes))
             if closes[i - 1] > 0]
    return max(sum(moves) / len(moves), 0.002) if moves else 0.01


def rsi(closes, span=14):
    if len(closes) <= span:
        return 50.0
    gain = loss = 0.0
    for i in range(len(closes) - span, len(closes)):
        d = closes[i] - closes[i - 1]
        if d > 0:
            gain += d
        else:
            loss -= d
    if loss == 0:
        return 100.0 if gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + gain / loss)


def drift(closes, span):
    if len(closes) <= span or closes[-span - 1] <= 0:
        return None
    return closes[-1] / closes[-span - 1] - 1.0


def decide(state, batch, tape):
    seq = batch["seq"]
    tape.record(state, batch)
    if state.warming_up:
        return []
    symbols = sorted(state.symbols)
    held = dict(state.positions)

    for symbol in list(tape.entry_seq):
        if symbol not in held:
            del tape.entry_seq[symbol]
            tape.peak.pop(symbol, None)
            tape.took_partial.discard(symbol)
    for symbol in held:
        tape.pending_buy.pop(symbol, None)
        closes = tape.closes.get(symbol, [])
        if symbol not in tape.entry_seq:
            tape.entry_seq[symbol] = seq
            tape.peak[symbol] = closes[-1] if closes else 0.0
        elif closes:
            tape.peak[symbol] = max(tape.peak.get(symbol, 0.0), closes[-1])
    for pending in (tape.pending_buy, tape.pending_sell):
        for symbol in list(pending):
            if seq - pending[symbol] > 2:
                del pending[symbol]

    def trend_ok(symbol):
        closes = tape.closes.get(symbol, [])
        if len(closes) < MIN_HISTORY:
            return False
        fast, slow = ema(closes, 8), ema(closes, 21)
        return fast is not None and slow is not None and fast > slow and closes[-1] > slow

    breadth = (sum(1 for s in symbols if trend_ok(s)) / len(symbols)) if symbols else 0.0
    orders = []

    # --- exits every bar ---------------------------------------------------
    for symbol in sorted(held):
        if symbol in tape.pending_sell:
            continue
        closes = tape.closes.get(symbol, [])
        if not closes:
            continue
        pos = held[symbol]
        gain = state.value(symbol, pos.qty) / pos.cost - 1.0 if pos.cost > 0 else 0.0
        peak = tape.peak.get(symbol, closes[-1])
        giveback = 1.0 - closes[-1] / peak if peak > 0 else 0.0
        trail = max(TRAIL_FLOOR, TRAIL_ATR_MULT * atr_frac(closes))
        fast, slow = ema(closes, 8), ema(closes, 21)
        age = seq - tape.entry_seq.get(symbol, seq)
        # Bank half of a +12% trend move once; the rest rides the trail.
        # A 72h window rewards locking in a real gain over hoping the
        # final flatten happens to catch the top.
        if gain >= 0.12 and symbol not in tape.took_partial and pos.qty // 2 > 0:
            orders.append({"side": "sell", "symbol": symbol, "qty": pos.qty // 2,
                           "max_slippage_bps": EXIT_SLIP_BPS})
            tape.took_partial.add(symbol)
            tape.pending_sell[symbol] = seq
            continue
        reason = (
            gain <= HARD_STOP - 1.0
            or (gain > 0 and giveback >= trail)
            or (age >= 6 and fast is not None and slow is not None
                and fast < slow and closes[-1] < slow)
            or (age >= DEAD_MONEY_BARS and gain < 0.01)
        )
        if reason:
            orders.append({"side": "sell", "symbol": symbol, "qty": pos.qty,
                           "max_slippage_bps": EXIT_SLIP_BPS})
            tape.pending_sell[symbol] = seq
            tape.cooldown_until[symbol] = seq + COOLDOWN_BARS
    if orders:
        tape.orders_sent += len(orders)
        return orders

    # --- entries -------------------------------------------------------------
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    weight_cap = state.hello["caps"]["max_weight_bps"] / 10000.0
    cash_left = state.cash - int(state.equity * CASH_FLOOR)
    slots_free = MAX_SLOTS - len(held) - len(tape.pending_buy)
    catchup = seq >= CATCHUP_FROM and tape.orders_sent < CATCHUP_TARGET

    ranked = []
    for symbol in symbols:
        closes = tape.closes.get(symbol, [])
        highs = tape.highs.get(symbol, [])
        if symbol in held or symbol in tape.pending_buy:
            continue
        if seq < tape.cooldown_until.get(symbol, -1):
            continue
        if len(closes) < MIN_HISTORY:
            continue
        fast, slow = ema(closes, 8), ema(closes, 21)
        if fast is None or slow is None:
            continue
        prior_high = max(highs[-BREAKOUT_SPAN - 1:-1]) if len(highs) > BREAKOUT_SPAN else None
        breakout = prior_high is not None and closes[-1] > prior_high
        stack = fast > slow and closes[-1] > slow and (drift(closes, 6) or 0) > 0.01
        early = (len(closes) < 22 and closes[-1] > sum(closes[-10:]) / 10.0
                 and (drift(closes, 6) or 0) > 0.008)
        qualifies = (breakout or stack or early) and rsi(closes) < RSI_CEIL
        if qualifies and breadth >= MIN_BREADTH:
            strength = (drift(closes, 12) or 0.0) + (0.02 if breakout else 0.0)
            ranked.append((strength, symbol, False))
        elif catchup and trend_ok(symbol):
            ranked.append(((drift(closes, 12) or 0.0), symbol, True))
    ranked.sort(key=lambda item: (-item[0], item[1]))

    chosen = []
    for strength, symbol, is_catchup in ranked:
        if slots_free <= 0:
            break
        blocked = any(symbol in pair and (pair & (set(held) | set(chosen))) - {symbol}
                      for pair in CORRELATED)
        if blocked:
            continue
        closes = tape.closes[symbol]
        if is_catchup:
            weight = 0.06
        else:
            # Breadth scales the budget: full size only when most of
            # the basket trends with us, two-thirds in a mixed tape.
            budget = BUDGET if breadth >= 0.60 else BUDGET * 0.66
            tilt = 0.010 / max(atr_frac(closes), 0.004)
            tilt = min(max(tilt, 0.6), 1.3)
            weight = (budget / MAX_SLOTS) * tilt
        weight = min(weight, weight_cap - 0.01, WEIGHT_CEIL)
        notional = min(int(state.equity * weight), cash_left,
                       state.weight_room(symbol))
        if notional < max(min_notional, 1):
            continue
        orders.append({"side": "buy", "symbol": symbol,
                       "notional_quote_units": notional,
                       "max_slippage_bps": ENTRY_SLIP_BPS})
        tape.pending_buy[symbol] = seq
        chosen.append(symbol)
        slots_free -= 1
        cash_left -= notional

    # Guardrail insurance: if entries never came, bank trades by closing
    # the weakest holding late rather than failing the trade count.
    if (not orders and seq >= 56 and tape.orders_sent < CATCHUP_TARGET and held):
        weakest = min(sorted(held),
                      key=lambda s: (drift(tape.closes.get(s, []), 12) or 0.0, s))
        if weakest not in tape.pending_sell:
            orders.append({"side": "sell", "symbol": weakest,
                           "qty": held[weakest].qty,
                           "max_slippage_bps": EXIT_SLIP_BPS})
            tape.pending_sell[weakest] = seq
            tape.cooldown_until[weakest] = seq + COOLDOWN_BARS

    tape.orders_sent += len(orders)
    return orders


def main():
    tape = Tape()
    makefun_bars.run(lambda state, batch: decide(state, batch, tape))


if __name__ == "__main__":
    main()
