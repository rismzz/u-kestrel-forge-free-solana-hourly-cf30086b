"""Sprint II hourly-bars bot: staged entry, half-day trend gate.

Fresh design for this sprint, derived from my own backtests on the kit dev
window plus its sign-flipped mirror, a muted (x0.3) variant, 72h sub-windows
and joint-return bootstrap tapes, so the parameters are not tuned to the
dev direction alone:

* The prize bar is equal-weight buy-and-hold over a 72h forward window with
  no warm-up. The only durable edge found was exposure timing at the 12h
  scale: faster rotation (3-8 bar checks) whipsawed and paid the ~25bps
  round trip too often, in both directions.
* Entry is staged: 75% invested on bar 0, because the first 12h carry no
  signal yet and a full-size blind entry was the worst case in down tapes
  while costing little in up tapes once the first gate check tops up.
* Every 12 bars the equal-weight index's trailing 12h momentum sets total
  exposure: 98.5% when flat/up, 45% when soft (0 to -1.5%), 15% in a clear
  downtrend (below -1.5%). Weak 6h breadth (<=2 of 7 rising) caps exposure
  at 45% even if the 12h number has not rolled over yet.
* Inside the exposure, weights tilt gently (x0.6..x1.5) toward 12h relative
  strength; a name in freefall (24h momentum under -12% and lagging the
  index by 8%+) is dropped entirely. A 2%-of-equity drift band keeps small
  tilts from churning.
* A >9% equity drawdown from peak forces a one-off halving between checks
  (at most once per 24 bars) as a circuit breaker.
* Sell proceeds cannot fund buys in the same reply, so the bar after a
  selling rebalance runs a buy-only top-up toward the same target.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

USDC = 1_000_000
MAX_SLIP_BPS = 250
GATE_EVERY = 12          # half-day trend-gate checks
LOOKBACK = 12            # index momentum window, hours
STAGED_ENTRY = 0.75      # bar-0 exposure before any signal exists
EXPO_UP = 0.985          # flat/up tape; 1.5% cash buffer for fees/fills
EXPO_SOFT = 0.45
EXPO_DOWN = 0.15
SOFT_EDGE = 0.0          # index 12h momentum at/below this = soft tape
DOWN_EDGE = -0.015       # below this = clear downtrend
BREADTH_CAP = 0.45
CAP_WEIGHT = 0.235       # safely under the 25% max_weight cap
DRIFT_BAND = 0.02        # trade a name only if >2% of equity off target
MIN_TRADE = 150 * USDC
TILT = 1.5
DD_CUT = 0.09

history = {}             # symbol -> [close, ...]
peak_equity = 0
last_cut = -100
queued_target = None     # target $ per symbol awaiting a buy-only top-up


def change(series, lag):
    if len(series) <= lag or series[-1 - lag] <= 0:
        return None
    return series[-1] / series[-1 - lag] - 1.0


def desired_targets(state, symbols):
    """Map symbol -> target value in quote units for this gate check."""
    moves = {s: change(history[s], LOOKBACK) for s in symbols}
    seen = [m for m in moves.values() if m is not None]
    index_move = sum(seen) / len(seen) if seen else 0.0
    bars_seen = max(len(history[s]) for s in symbols)

    if bars_seen <= LOOKBACK:
        exposure = STAGED_ENTRY
    elif index_move > SOFT_EDGE:
        exposure = EXPO_UP
    elif index_move > DOWN_EDGE:
        exposure = EXPO_SOFT
    else:
        exposure = EXPO_DOWN
    if bars_seen > 6 and index_move < 0:
        rising = sum(1 for s in symbols if (change(history[s], 6) or 0) > 0)
        if rising * 7 <= 2 * len(symbols):
            exposure = min(exposure, BREADTH_CAP)

    raw = {}
    for s in symbols:
        rel = moves[s] - index_move if moves[s] is not None else 0.0
        w = max(0.6, min(1.5, 1.0 + TILT * rel))
        day = change(history[s], 24)
        if day is not None and day < -0.12 and rel < -0.08:
            w = 0.0                     # freefalling laggard: drop it
        raw[s] = w
    total = sum(raw.values()) or 1.0
    return {s: min(exposure * raw[s] / total, CAP_WEIGHT) * state.equity
            for s in symbols}


def held_value(state, symbol):
    pos = state.positions.get(symbol)
    return state.value(symbol, pos.qty) if pos and pos.qty > 0 else 0


def buy_side(state, symbols, target):
    orders, cash = [], state.cash
    floor = max(MIN_TRADE, int(state.hello["fees"]["min_notional_quote_units"]))
    band = max(DRIFT_BAND * state.equity, MIN_TRADE)
    for s in symbols:
        gap = target.get(s, 0) - held_value(state, s)
        if gap <= band:
            continue
        spend = int(min(gap, cash * 0.995, state.weight_room(s)))
        if spend >= floor:
            orders.append({"side": "buy", "symbol": s,
                           "notional_quote_units": spend,
                           "max_slippage_bps": MAX_SLIP_BPS})
            cash -= spend
    return orders


def on_batch(state, batch):
    global peak_equity, last_cut, queued_target
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    symbols = [s["symbol"] for s in state.hello["symbols"]
               if state.close(s["symbol"]) is not None and history.get(s["symbol"])]
    if not symbols or state.equity <= 0:
        return []
    peak_equity = max(peak_equity, state.equity)
    seq = state.seq

    # Buy-only top-up the bar after a selling rebalance (proceeds landed).
    if queued_target is not None and seq % GATE_EVERY != 0:
        target, queued_target = queued_target, None
        return buy_side(state, symbols, target)

    # Circuit breaker: halve everything on a deep drawdown, once a day max.
    invested = sum(state.value(s, p.qty) for s, p in state.positions.items())
    if (peak_equity and state.equity < peak_equity * (1 - DD_CUT)
            and invested > 0.4 * state.equity and seq - last_cut >= 24
            and seq % GATE_EVERY != 0):
        last_cut = seq
        return [{"side": "sell", "symbol": s, "qty": p.qty // 2,
                 "max_slippage_bps": MAX_SLIP_BPS}
                for s, p in sorted(state.positions.items()) if p.qty // 2 > 0]

    if seq % GATE_EVERY != 0:
        return []

    target = desired_targets(state, symbols)
    orders = []
    band = max(DRIFT_BAND * state.equity, MIN_TRADE)
    for s in symbols:
        pos = state.positions.get(s)
        if not pos or pos.qty <= 0:
            continue
        value = state.value(s, pos.qty)
        excess = value - target.get(s, 0)
        if excess > band and value > 0:
            frac = min(1.0, excess / value)
            qty = pos.qty if frac > 0.92 else int(pos.qty * frac)
            if qty > 0:
                orders.append({"side": "sell", "symbol": s, "qty": qty,
                               "max_slippage_bps": MAX_SLIP_BPS})
    buys = buy_side(state, symbols, target)
    if orders:
        queued_target = target          # deploy the proceeds next bar
    return (orders + buys)[: state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
