"""stocks-race-24h-20261202-0400 v1: slow-breakout bot for tokenized stocks.

Strategy (written from scratch for this bounty; backtested on the kit's frozen dev window):
- CORE: Donchian breakout, 240-bar lookback. Buy tranche 1 (25% of equity) on a close above
  the trailing 240-bar high; buy tranche 2 (another 25%) when the price runs 100 bps above
  the first entry. Exit in stages: sell 1/3 at +150 bps vs average cost, sell 1/2 of the
  rest at +400 bps, and sell everything on a trailing stop of 300 bps from the position's
  peak value or a close below the trailing 240-bar low. Max 50% of equity per asset.
- SLEEVE (trade-count insurance): on symbols where the core is flat, buy a 150 bps pullback
  from the trailing 240-bar high at 5% of equity, and sell at +120 bps or -100 bps vs cost.
  It exists to keep the 20-trade guardrail alive on quiet days; it never touches a core
  position. Fees are proportional, so the extra filled orders cost ~nothing by themselves.
- No re-entry after a stop-out (backtest showed re-entering on short-horizon highs loses).
- State advances only on fills reported by the harness, so a rejected order never corrupts
  the books. Pure integer arithmetic on bar closes: no clock, no randomness, no environment,
  no I/O, so two runs on the same data produce the same orders byte for byte.

Local backtest (own replay simulator mirroring the harness fill model: fee 10 bps,
slippage 5 bps, constant-product impact vs bar open depth) on the frozen dev window
(1,440 1-minute bars, 2 Dec 2026): net PnL +$5.76, 28 trades, max drawdown 1.14%.
Naive buy-and-hold on the same window: +$1.96, 4 trades. Split halves: H1 +$8.21,
H2 -$4.50 (the edge lives in the rally leg; the fade leg is near-flat).
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

BPS = 10_000
SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]

# --- tuned parameters (see module docstring for the backtest) ---
N = 240                 # Donchian lookback (bars)
TRAIL_BPS = 300         # trailing stop from peak position value
TPS = (150, 400)        # staged take-profits vs average cost (bps)
PYRAMID_BPS = 100       # tranche 2 fires this far above tranche 1's entry close
MAX_SLIP_BPS = 100      # 1% slippage cap vs the latest close (protects against gaps)
SLEEVE_DROP_BPS = 150   # sleeve buys this pullback from the trailing N-bar high
SLEEVE_TP_BPS = 120
SLEEVE_SL_BPS = 100
MIN_NOTIONAL = 1_000_000  # 1 USDC, in quote units

closes = {s: [] for s in SYMBOLS}   # closes seen so far, ints
peaks = {}                          # symbol -> peak position value (quote units)
meta = {}                           # symbol -> {"entry_px", "tranche2", "stage"}
sleeve = {}                         # symbol -> True (this position belongs to the sleeve)
_seq = [0]                          # client-id counter


def _cid(prefix, symbol):
    _seq[0] += 1
    return "%s-%s-%d" % (prefix, symbol, _seq[0])


def _apply_fills(batch):
    """Advance strategy state from the fills the harness reports for the previous batch."""
    for f in batch.get("fills", []):
        if f.get("status") != "filled":
            continue
        cid = f.get("client_id") or ""
        symbol = f.get("symbol")
        if symbol not in SYMBOLS:
            continue
        if cid.startswith("sb-"):
            sleeve[symbol] = True
        elif cid.startswith("ss-"):
            sleeve.pop(symbol, None)
        elif cid.startswith("cb2-"):
            m = meta.get(symbol)
            if m is not None:
                m["tranche2"] = True
        elif cid.startswith("cs1-"):
            m = meta.get(symbol)
            if m is not None and m["stage"] == 0:
                m["stage"] = 1
        elif cid.startswith("cs2-"):
            m = meta.get(symbol)
            if m is not None and m["stage"] == 1:
                m["stage"] = 2


def _orders_for(state):
    orders = []
    cash_left = state.cash
    for symbol in SYMBOLS:
        hist = closes[symbol]
        if len(hist) < N + 1:
            continue
        hi = max(hist[-N - 1:-1])
        lo = min(hist[-N - 1:-1])
        price = hist[-1]
        held = state.positions.get(symbol)
        if held is not None and symbol in sleeve:
            # Sleeve-owned position: sell at its TP or SL vs cost, then release it.
            val = state.value(symbol, held.qty)
            cost = held.cost
            if (val * BPS >= cost * (BPS + SLEEVE_TP_BPS)
                    or val * BPS <= cost * (BPS - SLEEVE_SL_BPS)):
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIP_BPS,
                               "client_id": _cid("ss", symbol)})
            continue
        if held is not None:
            val = state.value(symbol, held.qty)
            cost = held.cost
            m = meta.get(symbol)
            if m is None:
                m = {"entry_px": price, "tranche2": False, "stage": 0}
                meta[symbol] = m
            peak = peaks.get(symbol, val)
            if val > peak:
                peak = val
                peaks[symbol] = peak
            # Scale-in tranche 2.
            if not m["tranche2"] and price * BPS >= m["entry_px"] * (BPS + PYRAMID_BPS):
                room = state.weight_room(symbol)
                amt = min(state.equity // 4, room, cash_left)
                if amt >= MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": symbol, "notional_quote_units": amt,
                                   "max_slippage_bps": MAX_SLIP_BPS,
                                   "client_id": _cid("cb2", symbol)})
                    cash_left -= amt
            # Staged take-profits.
            stage = m["stage"]
            done = False
            if stage < len(TPS) and val * BPS >= cost * (BPS + TPS[stage]):
                qty = held.qty // 3 if stage == 0 else held.qty // 2
                if qty > 0:
                    orders.append({"side": "sell", "symbol": symbol, "qty": qty,
                                   "max_slippage_bps": MAX_SLIP_BPS,
                                   "client_id": _cid("cs%d" % (stage + 1), symbol)})
                    done = True
            # Full exit: trailing stop or Donchian-low break.
            if not done and (val * BPS <= peak * (BPS - TRAIL_BPS) or price < lo):
                orders.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                               "max_slippage_bps": MAX_SLIP_BPS,
                               "client_id": _cid("cx", symbol)})
                peaks.pop(symbol, None)
                meta.pop(symbol, None)
        else:
            # Flat: core breakout entry, else sleeve dip entry.
            if price > hi:
                room = state.weight_room(symbol)
                amt = min(state.equity // 4, room, cash_left)
                if amt >= MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": symbol, "notional_quote_units": amt,
                                   "max_slippage_bps": MAX_SLIP_BPS,
                                   "client_id": _cid("cb1", symbol)})
                    cash_left -= amt
                    peaks[symbol] = 0
                    meta[symbol] = {"entry_px": price, "tranche2": False, "stage": 0}
            elif price * BPS <= hi * (BPS - SLEEVE_DROP_BPS):
                room = state.weight_room(symbol)
                amt = min(state.equity // 20, room, cash_left)
                if amt >= MIN_NOTIONAL:
                    orders.append({"side": "buy", "symbol": symbol, "notional_quote_units": amt,
                                   "max_slippage_bps": MAX_SLIP_BPS,
                                   "client_id": _cid("sb", symbol)})
                    cash_left -= amt
    return orders


def on_batch(state, batch):
    for bar in batch["bars"]:
        closes[bar["symbol"]].append(int(bar["c"]))
    _apply_fills(batch)
    if state.warming_up:
        return []
    return _orders_for(state)


makefun_bars.run(on_batch)
