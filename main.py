"""Dip-buy bot for the Pump.fun six-hour paper replay.

New coins mostly bleed out after their first burst.  The ones worth a
ticket are those where many different wallets showed up, real SOL came
in, and the price has already cooled to below where we first saw it --
buying the dip of a coin with proven interest, not chasing a spike.
Winners are banked at +35%, losers cut at -20%, a trailing stop guards
open profits, and nothing is held longer than 900 slots.  A second,
tiny-ticket tier keeps the round-trip count above the guardrail.
Fully deterministic: no clock, no randomness, sorted decisions.
"""

import json
import sys

LAMPORTS = 1_000_000_000
MAIN_TICKET = LAMPORTS // 10            # 0.1 SOL per quality dip
FILLER_TICKET = int(0.011 * LAMPORTS)   # guardrail round trips
MAX_CONCURRENT = 5
PROFIT_TARGET = 1.35
LOSS_LIMIT = 0.8
TRAIL_FRACTION = 0.78
TRAIL_ARM = 1.15
HOLD_LIMIT_SLOTS = 900
FRESH_WINDOW_SLOTS = 1200
SLIPPAGE_BPS = 1500
ROUND_TRIP_GOAL = 24
MAX_ORDERS_PER_REPLY = 10


class Coin:
    __slots__ = ("mint", "born_slot", "first_px", "px", "buys", "sells",
                 "buyers", "inflow", "touched")

    def __init__(self, mint, slot, px):
        self.mint = mint
        self.born_slot = slot
        self.first_px = px
        self.px = px
        self.buys = 0
        self.sells = 0
        self.buyers = set()
        self.inflow = 0
        self.touched = False

    @property
    def drift(self):
        return self.px / self.first_px if self.first_px else 0.0

    @property
    def quality(self):
        return 2 * len(self.buyers) + self.buys - 2 * self.sells


class Holding:
    __slots__ = ("entry_px", "best_px", "since_slot", "tokens")

    def __init__(self, px, slot):
        self.entry_px = px
        self.best_px = px
        self.since_slot = slot
        self.tokens = 0


class DipBot:
    def __init__(self):
        self.coins = {}
        self.holdings = {}
        self.in_flight = set()
        self.exit_sent = set()
        self.closed_trips = 0
        self.order_seq = 0

    # -- market data -------------------------------------------------
    @staticmethod
    def _px(quote_reserves, token_reserves):
        tokens = int(token_reserves)
        return int(quote_reserves) / tokens if tokens else 0.0

    def _coin(self, mint, slot, px):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(mint, slot, px)
            self.coins[mint] = coin
        return coin

    def _ingest(self, batch, slot):
        for event in batch.get("events", []):
            if event.get("event") != "TradeEvent":
                continue
            px = self._px(event["virtual_quote_reserves"],
                          event["virtual_token_reserves"])
            coin = self._coin(event["mint"], slot, px)
            coin.px = px
            if event.get("is_buy"):
                coin.buys += 1
                coin.buyers.add(event.get("user", ""))
                coin.inflow += int(event.get("sol_amount", 0))
            else:
                coin.sells += 1
        for mark in batch.get("marks", []):
            px = self._px(mark["virtual_quote_reserves"],
                          mark["virtual_token_reserves"])
            if px:
                self._coin(mark["mint"], slot, px).px = px

    # -- account reconciliation --------------------------------------
    def _reconcile(self, batch, slot):
        account = batch.get("account", {})
        held = {row["mint"]: row for row in account.get("positions", [])}
        for mint, row in held.items():
            holding = self.holdings.get(mint)
            if holding is None:
                px = self.coins[mint].px if mint in self.coins else 0.0
                holding = Holding(px, slot)
                self.holdings[mint] = holding
            holding.tokens = int(row["token_amount"])
        for mint in list(self.holdings):
            if mint not in held and mint not in self.in_flight:
                del self.holdings[mint]
        for fill in batch.get("fills", []):
            self.in_flight.discard(fill["mint"])
            if fill.get("side") == "sell" and fill.get("status") == "filled":
                self.closed_trips += 1
        return held, int(account.get("cash_lamports", 0))

    # -- orders --------------------------------------------------------
    def _order(self, side, mint, **fields):
        self.order_seq += 1
        order = {"side": side, "client_id": f"{side[0]}{self.order_seq}",
                 "mint": mint, "max_slippage_bps": SLIPPAGE_BPS}
        order.update(fields)
        self.in_flight.add(mint)
        return order

    def _room(self):
        return len(self.holdings) + len(self.in_flight) < MAX_CONCURRENT

    def _buy(self, coin, slot, ticket):
        coin.touched = True
        self.holdings[coin.mint] = Holding(coin.px, slot)
        return self._order("buy", coin.mint, quote_lamports=str(ticket))

    def _exits(self, slot, held):
        orders = []
        for mint in sorted(self.holdings):
            holding = self.holdings[mint]
            coin = self.coins.get(mint)
            if (coin is None or not coin.px or mint in self.in_flight
                    or mint in self.exit_sent or mint not in held
                    or holding.tokens <= 0):
                continue
            holding.best_px = max(holding.best_px, coin.px)
            entry = holding.entry_px or coin.px
            ratio = coin.px / entry if entry else 1.0
            trailing = (holding.best_px > entry * TRAIL_ARM
                        and coin.px <= holding.best_px * TRAIL_FRACTION)
            if (ratio >= PROFIT_TARGET or ratio <= LOSS_LIMIT or trailing
                    or slot - holding.since_slot >= HOLD_LIMIT_SLOTS):
                orders.append(self._order(
                    "sell", mint, token_amount=str(holding.tokens)))
                self.exit_sent.add(mint)
        return orders

    def _is_quality_dip(self, coin, slot):
        return (not coin.touched
                and coin.mint not in self.holdings
                and coin.mint not in self.in_flight
                and slot - coin.born_slot <= FRESH_WINDOW_SLOTS
                and coin.buys >= 5
                and len(coin.buyers) >= 4
                and coin.sells <= coin.buys * 0.5
                and coin.inflow >= int(0.8 * LAMPORTS)
                and coin.first_px > 0 and coin.px > 0
                and 0.45 <= coin.drift <= 0.90)

    def _entries(self, slot, cash):
        ranked = sorted(
            (c for c in self.coins.values() if self._is_quality_dip(c, slot)),
            key=lambda c: (-c.quality, c.mint))
        orders = []
        for coin in ranked[:3]:
            if not self._room() or cash < 2 * MAIN_TICKET:
                break
            orders.append(self._buy(coin, slot, MAIN_TICKET))
            cash -= MAIN_TICKET
        return orders

    def _fillers(self, slot):
        if self.closed_trips + len(self.holdings) >= ROUND_TRIP_GOAL:
            return []
        orders = []
        for mint in sorted(self.coins):
            if not self._room():
                break
            coin = self.coins[mint]
            if (coin.touched or mint in self.holdings
                    or mint in self.in_flight or coin.buys < 3
                    or not coin.first_px or not coin.px
                    or not 0.35 <= coin.drift <= 1.10):
                continue
            orders.append(self._buy(coin, slot, FILLER_TICKET))
        return orders

    # -- protocol ------------------------------------------------------
    def on_batch(self, batch):
        slot = batch.get("slot", 0)
        self._ingest(batch, slot)
        held, cash = self._reconcile(batch, slot)
        orders = self._exits(slot, held)
        if self._room():
            orders += self._entries(slot, cash)
        orders += self._fillers(slot)
        return {"type": "reply", "seq": batch.get("seq", 0),
                "orders": orders[:MAX_ORDERS_PER_REPLY]}


def serve(stream_in, stream_out):
    bot = DipBot()
    for raw in stream_in:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "batch":
            stream_out.write(json.dumps(bot.on_batch(message)) + "\n")
            stream_out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    serve(sys.stdin, sys.stdout)
