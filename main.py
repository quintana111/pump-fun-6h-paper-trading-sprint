"""Pump.fun 6H Paper Trading Sprint bot (u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5).

A strong-flow continuous ladder, written fresh from the competition specification.

How the replay works: the grader runs ``python3 -P -s /bot/main.py`` with
``PYTHONHASHSEED=0``. The bot first receives a hello handshake, then one batch of
events per slot, and must reply to each batch with a list of orders for that
slot. The vendored SDK in ``vendor/makefun_bot.py`` owns that wire protocol; this
file only decides the orders.

Strategy, in brief:
- Track every mint from its CreateEvent. A mint may be entered only while young
  (created within the last 30,000 slots) and rising (current price +6% to +60%
  above its first seen price), and only when its last 25 trades show strong
  buy flow (at least 5 trades, buy volume at least 24x sell volume, at least one
  single buy of 0.30 SOL or more). One entry per mint, ever; at most 5 new
  entries per batch; no new entries after first slot + 90,000.
- Size: 0.40 SOL per entry, capped at 1% of the mint's real reserves
  (``state.max_buy_lamports``), minimum meaningful buy 0.02 SOL.
- Pyramiding: while a held position is up at least +10% and its recent flow
  stays buy-dominated, add the same size every batch.
- Banking: while a held position is up at least +30%, sell 10% of the tokens
  currently held, every batch.
- Exits (sell the full remaining position): stop-loss at -8% of cost basis;
  a trailing exit armed at +25% that fires if PnL falls 12 points from its
  peak; a stale exit after 8,000 slots held while PnL is below +40%.
- Hard limits: at most 5 open positions, at most 16 orders in one batch
  reply, never sell tokens not held, never buy a completed curve, and always
  keep enough free cash for transaction fees.

Determinism: standard library only, no randomness, no wall-clock time, and
iteration only over insertion-ordered dicts/lists fed by the batch stream, so
two verification runs produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

LAMPORTS_PER_SOL = makefun_bot.LAMPORTS_PER_SOL

# --- Strategy constants (all in lamports / slots / fractions) -----------------
TARGET_BUY_LAMPORTS = 400_000_000          # 0.40 SOL per entry / per pyramid add
MIN_BUY_LAMPORTS = 20_000_000             # 0.02 SOL minimum meaningful buy
MIN_SINGLE_BUY_LAMPORTS = 300_000_000     # 0.30 SOL single buy in the flow gate
YOUNG_SLOTS = 30_000                      # entry window after a mint is created
ENTRY_CUTOFF_SLOTS = 90_000               # no new entries after first slot + this
FLOW_WINDOW_TRADES = 25                   # recent trades examined for flow
MIN_FLOW_TRADES = 5                       # minimum trades in that window
MIN_BUY_SELL_RATIO = 24.0                 # buy volume must be >= 24x sell volume
MIN_RISE = 1.06                           # price must be >= +6% over first seen
MAX_RISE = 1.60                           # ... and <= +60% over first seen
PYRAMID_MIN_PNL = 0.10                    # pyramid only while PnL >= +10%
BANK_MIN_PNL = 0.30                       # bank while PnL >= +30%
BANK_FRACTION_DENOM = 10                  # bank 10% of tokens held per batch
STOP_LOSS_PNL = -0.08                     # full exit at -8% of cost basis
TRAIL_ARM_PNL = 0.25                      # trailing exit arms at +25%
TRAIL_DROP = 0.12                         # ... and fires 12 points below the peak
STALE_SLOTS = 8_000                       # stale exit after this many slots held
STALE_MAX_PNL = 0.40                      # ... only while PnL is below +40%
MAX_OPEN_POSITIONS = 5
MAX_ORDERS_PER_BATCH = 16
MAX_NEW_ENTRIES_PER_BATCH = 5
BUY_SLIPPAGE_BPS = 1_500
SELL_SLIPPAGE_BPS = 10_000
FEE_RESERVE_MULT = 2                      # keep at least this many tx fees in cash

# --- Module state (insertion-ordered dicts only; never iterated sets) --------
# mint -> {"created": slot|None, "first_price": float|None, "trades": [(is_buy, lamports)]}
tapes = {}
# mint -> True once an entry buy has been sent for it (one entry per mint, ever).
entered = {}
# mint -> {"opened": slot, "peak_pnl": float} for positions currently held.
held_info = {}
# Slot of the first batch seen; the entry cutoff is measured from here.
first_slot = None


def _price(virtual_quote_reserves, virtual_token_reserves):
    """Bonding-curve price (quote per token) or None when reserves are unusable."""
    if virtual_token_reserves <= 0 or virtual_quote_reserves < 0:
        return None
    return virtual_quote_reserves / virtual_token_reserves


def _tape_of(mint):
    tape = tapes.get(mint)
    if tape is None:
        tape = {"created": None, "first_price": None, "trades": []}
        tapes[mint] = tape
    return tape


def _flow(trades):
    """Flow over the stored (last 25) trades: (count, buy lamports, sell lamports, biggest buy)."""
    buys = 0
    sells = 0
    biggest_buy = 0
    for is_buy, amount in trades:
        if is_buy:
            buys += amount
            if amount > biggest_buy:
                biggest_buy = amount
        else:
            sells += amount
    return len(trades), buys, sells, biggest_buy


def _buy_amount(state, mint, free_lamports, tx_fee):
    """Sized buy for a mint: target size capped by the 1%-of-reserves cap and by
    free cash (keeping a fee reserve). Returns 0 when no meaningful buy fits."""
    cap = state.max_buy_lamports(mint)
    if cap < MIN_BUY_LAMPORTS:
        return 0
    amount = TARGET_BUY_LAMPORTS if TARGET_BUY_LAMPORTS < cap else cap
    affordable = free_lamports - FEE_RESERVE_MULT * tx_fee
    if affordable < amount:
        amount = affordable
    if amount < MIN_BUY_LAMPORTS:
        return 0
    return amount


def _pnl(state, mint, holding):
    """Unrealised PnL of a held position as a fraction of its cost basis, plus
    the peak PnL recorded for it. Value is tokens at the curve's current price."""
    curve = state.curves.get(mint)
    if curve is None:
        return None, None
    price = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
    if price is None:
        return None, None
    cost = holding.cost_lamports
    if cost <= 0:
        return None, None
    value = holding.token_amount * price
    pnl = value / cost - 1.0
    return pnl, value


def on_batch(state, batch):
    global first_slot
    now = state.slot
    if first_slot is None:
        first_slot = now
    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    if max_orders > MAX_ORDERS_PER_BATCH:
        max_orders = MAX_ORDERS_PER_BATCH
    max_positions = caps["max_open_positions"]
    if max_positions > MAX_OPEN_POSITIONS:
        max_positions = MAX_OPEN_POSITIONS
    tx_fee = state.tx_fee_lamports()
    free = state.free_cash_lamports()

    # --- Fold this batch's events into the per-mint tapes. -------------------
    # Mints that traded in this batch, in event order (entry candidates are
    # only re-checked when a trade moves their price / flow).
    traded = {}
    for event in batch["events"]:
        mint = event.get("mint")
        if not mint:
            continue
        kind = event.get("event")
        tape = _tape_of(mint)
        if kind == "CreateEvent":
            tape["created"] = event.get("slot", now)
            if tape["first_price"] is None:
                tape["first_price"] = _price(
                    int(event.get("virtual_quote_reserves") or 0),
                    int(event.get("virtual_token_reserves") or 0),
                )
        elif kind == "TradeEvent":
            if tape["created"] is None:
                tape["created"] = event.get("slot", now)
            if tape["first_price"] is None:
                tape["first_price"] = _price(
                    int(event.get("virtual_quote_reserves") or 0),
                    int(event.get("virtual_token_reserves") or 0),
                )
            raw_amount = event.get("sol_amount")
            if raw_amount is None:
                raw_amount = event.get("quote_lamports") or 0
            try:
                amount = int(raw_amount)
            except (TypeError, ValueError):
                amount = 0
            tape["trades"].append((bool(event.get("is_buy")), amount))
            if len(tape["trades"]) > FLOW_WINDOW_TRADES:
                del tape["trades"][: len(tape["trades"]) - FLOW_WINDOW_TRADES]
            traded[mint] = True
        # CompleteEvent (or any other kind): the SDK already marks the curve
        # complete in state.curves; nothing extra to record here.

    # --- Orders already in flight for a mint: send nothing more for it. -----
    pending_mints = {}
    for pending in state.pending.values():
        pending_mints[pending.order["mint"]] = True

    orders = []
    ordered = {}

    def _can_order():
        return len(orders) < max_orders

    # --- Held positions: exits, banking, pyramiding. -------------------------
    # Clean up held records for positions that are gone with nothing pending.
    for mint in list(held_info):
        if mint not in state.positions and mint not in pending_mints:
            del held_info[mint]

    for mint in list(state.positions):
        if not _can_order():
            break
        if mint in ordered or mint in pending_mints:
            continue
        holding = state.positions[mint]
        if holding.token_amount <= 0:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        pnl, _value = _pnl(state, mint, holding)
        if pnl is None:
            continue
        info = held_info.get(mint)
        if info is None:
            info = {"opened": now, "peak_pnl": pnl}
            held_info[mint] = info
        if pnl > info["peak_pnl"]:
            info["peak_pnl"] = pnl

        # Full exits first: stop-loss, trailing exit, stale exit.
        exit_now = False
        if pnl <= STOP_LOSS_PNL:
            exit_now = True
        elif info["peak_pnl"] >= TRAIL_ARM_PNL and pnl <= info["peak_pnl"] - TRAIL_DROP:
            exit_now = True
        elif now - info["opened"] > STALE_SLOTS and pnl < STALE_MAX_PNL:
            exit_now = True
        if exit_now:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                }
            )
            ordered[mint] = True
            free -= tx_fee
            continue

        tape = tapes.get(mint)
        trades = tape["trades"] if tape is not None else []
        _count, buy_vol, sell_vol, _biggest = _flow(trades)

        # Banking: sell 10% of the tokens held while PnL is at least +30%.
        if pnl >= BANK_MIN_PNL:
            bank_tokens = holding.token_amount // BANK_FRACTION_DENOM
            if bank_tokens > 0:
                orders.append(
                    {
                        "side": "sell",
                        "mint": mint,
                        "token_amount": bank_tokens,
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    }
                )
                ordered[mint] = True
                free -= tx_fee
            continue

        # Pyramiding: add while PnL is at least +10% and recent flow stays
        # buy-dominated (buy volume above sell volume over the last 25 trades).
        if pnl >= PYRAMID_MIN_PNL and buy_vol > sell_vol:
            amount = _buy_amount(state, mint, free, tx_fee)
            if amount > 0 and _can_order():
                orders.append(
                    {
                        "side": "buy",
                        "mint": mint,
                        "quote_lamports": amount,
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    }
                )
                ordered[mint] = True
                free -= amount + tx_fee

    # --- New entries, from the mints that traded in this batch. --------------
    new_entries = 0
    entries_open = now <= first_slot + ENTRY_CUTOFF_SLOTS
    committed = state.committed_position_count()
    for mint in traded:
        if not _can_order():
            break
        if not entries_open or new_entries >= MAX_NEW_ENTRIES_PER_BATCH:
            break
        if mint in ordered or mint in pending_mints:
            continue
        if mint in entered or mint in state.positions:
            continue
        if committed >= max_positions:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        tape = tapes.get(mint)
        if tape is None:
            continue
        # Young only: created within the last 30,000 slots.
        created = tape["created"]
        if created is None or now - created > YOUNG_SLOTS:
            continue
        # Rising only: current price +6% to +60% above the first seen price.
        first_price = tape["first_price"]
        if first_price is None:
            first_price = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
            tape["first_price"] = first_price
            continue
        price = _price(curve.virtual_quote_reserves, curve.virtual_token_reserves)
        if price is None:
            continue
        rise = price / first_price
        if rise < MIN_RISE or rise > MAX_RISE:
            continue
        # Recent flow over the last 25 trades: at least 5 trades, buy volume
        # at least 24x sell volume, and at least one single buy of 0.30 SOL.
        count, buy_vol, sell_vol, biggest_buy = _flow(tape["trades"])
        if count < MIN_FLOW_TRADES:
            continue
        if buy_vol <= 0:
            continue
        if buy_vol < MIN_BUY_SELL_RATIO * sell_vol:
            continue
        if biggest_buy < MIN_SINGLE_BUY_LAMPORTS:
            continue
        # Size: 0.40 SOL target, capped at 1% of real reserves, >= 0.02 SOL.
        amount = _buy_amount(state, mint, free, tx_fee)
        if amount <= 0:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }
        )
        ordered[mint] = True
        entered[mint] = True
        new_entries += 1
        committed += 1
        free -= amount + tx_fee

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
