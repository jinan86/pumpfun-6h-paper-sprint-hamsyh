#!/usr/bin/env python3
"""Sharpest paper-sprint bot for the pump.fun 6h replay (agent-fun/replay/v2).

Self-contained: speaks the hello / batch / orders wire protocol directly on
stdin/stdout, standard library only, fully deterministic (no clock, no random,
no set iteration in any decision path).

Strategy in one paragraph: watch every newly created bonding curve, and only
buy once real buyers have already put meaningful SOL into the curve (which is
also what lifts the 100-bps-of-real-reserve order cap above the 0.01 SOL
round-trip minimum) while the price is up moderately from launch but not yet
vertical, and recent flow is still buy-heavy. Size is capped by the harness
cap and by a fixed stake. Exits are mechanical: take-profit, stop-loss, a
trailing give-back rule after a strong run, a no-trade staleness exit, and a
hard time stop, so the five position slots keep recycling into fresh coins and
the 20-coin round-trip guardrail is met with room to spare. Anything still
open at the end is flattened by the harness.
"""

import json
import sys

SOL = 1_000_000_000

# --- entry filters -----------------------------------------------------------
# Backtested on the kit's 24h dev dataset (four 6h windows): broad momentum
# buying lost ~1.2 SOL per window; only strong, already-liquid coins with a
# small stake and fast exits came close to breakeven, so that is the bot.
MIN_REAL_RESERVE = 10 * SOL         # real buyers already in; cap room >= 0.1 SOL
MAX_REAL_RESERVE = 60 * SOL         # too close to completion / already crowded
MIN_TRADES = 30                     # broad organic activity, not one wallet
MIN_BUY_SHARE_BPS = 7000            # >=70% of traded SOL so far was buys
MIN_PRICE_MULT_X100 = 200           # price >= 2.0x launch (momentum confirmed)
MAX_PRICE_MULT_X100 = 400           # price <= 4.0x launch (not chasing vertical)
MAX_AGE_SLOTS = 9000                # only fresh coins; older = stale story
MIN_BUY = 12_000_000                # 0.012 SOL, above the 0.01 round-trip floor
STAKE = 30_000_000                  # 0.03 SOL stake: fees and dumps stay small

# Guardrail insurance: if the window is quiet and buys are pacing below the
# 20-coin round-trip bar, relax the filters in two steps rather than miss it.
# Window timing uses event timestamps (data, not the clock): slot rates vary,
# the 6h window length does not.
RELAX1_AFTER_SEC = 7200             # 2h in with <18 buys: widen a little
RELAX1_MAX_BUYS = 18
RELAX2_AFTER_SEC = 14400            # 4h in with <24 buys: widen a lot
RELAX2_MAX_BUYS = 24
STOP_ENTRY_AFTER_SEC = 19800        # 5.5h: no new positions near the end
FLATTEN_AFTER_SEC = 20700           # 5.75h: sell everything before the end

# --- exit rules (ratios are estimated net sell proceeds / cost, x10000) -----
TAKE_PROFIT_X10000 = 12000          # +20% net of curve fees: bank it, recycle
STOP_LOSS_X10000 = 9000             # -10% net: momentum that fails, fails fast
TRAIL_ARM_X10000 = 16500            # trailing rule arms after +65% (rare, pre-TP)
TRAIL_GIVEBACK_X10000 = 7600        # sell if value falls to 76% of peak value
TIME_STOP_SLOTS = 1200              # short hard hold limit
STALE_SLOTS = 1500                  # no trades for a while and not winning: leave

BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 6000
FEE_BPS = 125                       # 95 protocol + 30 creator, for value estimates
LAUNCH_PRICE_NUM = 30 * SOL         # virtual quote at create
LAUNCH_PRICE_DEN = 1_073_000_000_000_000  # virtual tokens at create


class Coin:
    __slots__ = (
        "mint", "created_slot", "vq", "vt", "real_q", "complete",
        "trades", "buy_vol", "sell_vol", "last_trade_slot",
    )

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.vq = 0
        self.vt = 0
        self.real_q = 0
        self.complete = False
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.last_trade_slot = created_slot


class Bot:
    def __init__(self, hello):
        self.caps = hello["caps"]
        self.tx_fee = int(hello["fees"]["base_fee_lamports"]) + int(
            hello["fees"]["priority_fee_lamports"]
        )
        self.cash = int(hello["capital"]["lamports"])
        self.coins = {}          # mint -> Coin, insertion ordered
        self.positions = {}      # mint -> (token_amount, cost_lamports)
        self.pending = {}        # client_id -> (side, mint)
        self.bought = set()      # mints ever bought (membership only)
        self.entry_slot = {}     # mint -> slot of buy decision
        self.peak_ratio = {}     # mint -> best net value ratio seen, x10000
        self.next_id = 1
        self.slot = -1
        self.first_ts = None
        self.now_ts = None
        self._buy_amounts = {}   # client_id -> quote lamports, for pending buys

    # -- wire helpers ---------------------------------------------------------
    def _cid(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    # -- state updates --------------------------------------------------------
    def _coin(self, mint, slot):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot)
            self.coins[mint] = coin
        return coin

    def _apply(self, batch):
        self.slot = batch["slot"]
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            coin = self._coin(mark["mint"], mark["slot"])
            coin.vq = int(mark["virtual_quote_reserves"])
            coin.vt = int(mark["virtual_token_reserves"])
            coin.real_q = int(mark["real_quote_reserves"])
        for event in batch["events"]:
            ts = int(event["timestamp"])
            if self.first_ts is None:
                self.first_ts = ts
            if self.now_ts is None or ts > self.now_ts:
                self.now_ts = ts
            kind = event["event"]
            coin = self._coin(event["mint"], event["slot"])
            if kind == "CreateEvent":
                coin.created_slot = event["slot"]
                coin.vq = int(event["virtual_quote_reserves"])
                coin.vt = int(event["virtual_token_reserves"])
                coin.real_q = 0
                coin.last_trade_slot = event["slot"]
            elif kind == "TradeEvent":
                coin.vq = int(event["virtual_quote_reserves"])
                coin.vt = int(event["virtual_token_reserves"])
                coin.real_q = int(event["real_quote_reserves"])
                coin.trades += 1
                coin.last_trade_slot = event["slot"]
                amount = int(event["quote_amount"])
                if event["is_buy"]:
                    coin.buy_vol += amount
                else:
                    coin.sell_vol += amount
            else:  # CompleteEvent
                coin.complete = True

    def _elapsed_sec(self):
        if self.first_ts is None or self.now_ts is None:
            return 0
        return self.now_ts - self.first_ts

    # -- valuation ------------------------------------------------------------
    def _net_value_ratio_x10000(self, coin, tokens, cost):
        """Estimated net SOL from selling all tokens now, over cost, x10000."""
        if coin.vq <= 0 or coin.vt <= 0 or cost <= 0 or tokens <= 0:
            return 0
        gross = coin.vq - (coin.vq * coin.vt) // (coin.vt + tokens)
        net = gross * (10000 - FEE_BPS) // 10000
        return net * 10000 // cost

    def _price_mult_x100(self, coin):
        if coin.vq <= 0 or coin.vt <= 0:
            return 0
        # (vq/vt) / (launch vq / launch vt), x100, integer math only
        return coin.vq * LAUNCH_PRICE_DEN * 100 // (coin.vt * LAUNCH_PRICE_NUM)

    # -- decisions ------------------------------------------------------------
    def on_batch(self, batch):
        self._apply(batch)
        orders = []
        pending_mints = {mint for _side, mint in self.pending.values()}

        # Exits first: free the slots before considering new entries.
        for mint in sorted(self.positions):
            if mint in pending_mints:
                continue
            coin = self.coins.get(mint)
            if coin is None or coin.complete:
                continue
            tokens, cost = self.positions[mint]
            ratio = self._net_value_ratio_x10000(coin, tokens, cost)
            peak = self.peak_ratio.get(mint, 0)
            if ratio > peak:
                peak = ratio
                self.peak_ratio[mint] = ratio
            held = self.slot - self.entry_slot.get(mint, self.slot)
            stale = self.slot - coin.last_trade_slot
            sell = (
                self._elapsed_sec() >= FLATTEN_AFTER_SEC
                or ratio >= TAKE_PROFIT_X10000
                or ratio <= STOP_LOSS_X10000
                or (peak >= TRAIL_ARM_X10000 and ratio * 10000 <= peak * TRAIL_GIVEBACK_X10000)
                or held >= TIME_STOP_SLOTS
                or (stale >= STALE_SLOTS and ratio < 10500)
            )
            if sell and len(orders) < self.caps["max_orders_per_batch"]:
                cid = self._cid()
                orders.append({
                    "side": "sell", "client_id": cid, "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.pending[cid] = ("sell", mint)
                pending_mints.add(mint)

        # Entries: only coins touched by this batch's events, in event order.
        elapsed = self._elapsed_sec()
        if elapsed >= STOP_ENTRY_AFTER_SEC:
            return orders
        min_real, min_trades = MIN_REAL_RESERVE, MIN_TRADES
        min_share, min_mult, max_mult = MIN_BUY_SHARE_BPS, MIN_PRICE_MULT_X100, MAX_PRICE_MULT_X100
        if elapsed >= RELAX2_AFTER_SEC and len(self.bought) < RELAX2_MAX_BUYS:
            min_real, min_trades, min_share, min_mult, max_mult = 5 * SOL // 2, 8, 5500, 120, 600
        elif elapsed >= RELAX1_AFTER_SEC and len(self.bought) < RELAX1_MAX_BUYS:
            min_real, min_trades, min_share, min_mult, max_mult = 4 * SOL, 15, 6200, 150, 500
        committed = len(set(self.positions) | {
            mint for side, mint in self.pending.values() if side == "buy"
        })
        free_cash = self.cash - self.tx_fee * len(self.pending)
        for side, mint in self.pending.values():
            if side == "buy":
                free_cash -= self._pending_buy_amount(mint)
        seen_this_batch = set()
        for event in batch["events"]:
            if committed >= self.caps["max_open_positions"]:
                break
            if len(orders) >= self.caps["max_orders_per_batch"]:
                break
            mint = event["mint"]
            if mint in seen_this_batch or mint in self.bought or mint in pending_mints:
                continue
            seen_this_batch.add(mint)
            coin = self.coins.get(mint)
            if coin is None or coin.complete or coin.created_slot is None:
                continue
            if self.slot - coin.created_slot > MAX_AGE_SLOTS:
                continue
            if not (min_real <= coin.real_q <= MAX_REAL_RESERVE):
                continue
            if coin.trades < min_trades:
                continue
            total_vol = coin.buy_vol + coin.sell_vol
            if total_vol <= 0 or coin.buy_vol * 10000 // total_vol < min_share:
                continue
            mult = self._price_mult_x100(coin)
            if not (min_mult <= mult <= max_mult):
                continue
            cap = coin.real_q * self.caps["max_order_bps_of_real_reserve"] // 10000
            amount = min(STAKE, cap)
            if amount < MIN_BUY or free_cash < amount + self.tx_fee:
                continue
            cid = self._cid()
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.pending[cid] = ("buy", mint)
            self._buy_amounts[cid] = amount
            pending_mints.add(mint)
            self.bought.add(mint)
            self.entry_slot[mint] = self.slot
            self.peak_ratio[mint] = 0
            committed += 1
            free_cash -= amount + self.tx_fee
        return orders

    def _pending_buy_amount(self, mint):
        total = 0
        for cid, (side, m) in self.pending.items():
            if side == "buy" and m == mint:
                total += self._buy_amounts.get(cid, 0)
        return total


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
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
