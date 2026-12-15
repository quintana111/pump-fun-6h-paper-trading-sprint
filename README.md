# Pump.fun 6H Paper Trading Sprint — Bot Entry

[![Bounty](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5.svg?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![Rank](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/quintana111/pump-fun-6h-paper-trading-sprint/rank.svg?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)
[![Reward](https://make.fun/badge/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5/quintana111/pump-fun-6h-paper-trading-sprint/reward.svg?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5)

Entry for **"Pump.fun 6H Paper Trading Sprint: Free Entry, Top 10 Paid"**
([bounty page](https://make.fun/bounty/u-tidy-panda-57-1115-pump-fun-6h-paper-trading-608f15d5),
$2, top 10 paid, deadline 03:55 WIB 18 Dec 2026). The house replay replays
6 hours of forward Solana pump.fun chain data after the deadline and ranks
qualifying entries by net PnL (SOL), highest first. Starting balance: 10 SOL.

## Files

- `main.py` — the bot. Python 3.13, standard library only.
- `vendor/makefun_bot.py` — the kit SDK (`agent-fun/replay/v2` shim), vendored
  unchanged. `main.py` imports it exactly as the kit example does.

## How it works

The grader runs `python3 -P -s main.py` with `PYTHONHASHSEED=0`. The bot
receives a hello handshake first, then one batch of events per slot, and
replies to each batch with a list of orders for that slot. The vendored SDK
owns that wire protocol; `main.py` only decides the orders.

## Strategy — strong-flow continuous ladder

- **Entry.** Every mint is tracked from its CreateEvent. A mint is a candidate
  only while young (created within the last 30,000 slots) and rising: its
  current price is at least +6% and at most +60% above its first seen price.
  The entry gate looks at the mint's last 25 trades and requires at least
  5 trades, buy volume at least 24x sell volume, and at least one single buy of
  0.30 SOL or more. One entry per mint, ever; at most 5 new entries per batch;
  no new entries after first slot + 90,000.
- **Size.** 0.40 SOL per entry, capped at 1% of the mint's real reserves
  (`state.max_buy_lamports`), with a 0.02 SOL minimum meaningful buy — a mint
  whose cap is below that is skipped.
- **Pyramiding.** While a held position's unrealised PnL is at least +10% and
  its recent flow stays buy-dominated (buy volume above sell volume over the
  last 25 trades), the bot adds the same size every batch, respecting the
  reserve cap, the 5-open-position limit, and free cash.
- **Banking.** While a held position's PnL is at least +30%, the bot sells 10%
  of the tokens currently held, every batch.
- **Exits** (sell the full remaining position when any triggers): stop-loss at
  −8% of entry cost basis; a trailing exit armed once PnL reaches +25%,
  firing if PnL falls 12 points from its peak; a stale exit after 8,000 slots
  held while PnL is below +40%.
- **Hard limits.** Never sell tokens not held; never more than 16 orders in
  one batch reply; never more than 5 open positions; always keep enough free
  cash for transaction fees; never buy a mint whose bonding curve is complete.
  No order is sent for a mint that already has an order in flight.

## Determinism

No randomness, no wall-clock time, no file reads at runtime, and iteration
only over insertion-ordered dicts/lists fed by the batch stream — so the two
verification runs produce byte-identical action logs. All paths resolve from
the script's own directory.

## Grading locally

Run the bot through the kit replay harness the same way the grader does
(`PYTHONHASHSEED=0 python3 -P -s main.py`, fed the hello handshake followed
by one batch per slot). The entry must meet the competition guardrails: at
least 20 distinct mints with a round trip of at least 0.01 SOL each, and
maximum drawdown at most 50%.
