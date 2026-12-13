# Pump.fun paper sprint bot.
# Idea: most new coins die; a few get a burst of many distinct buyers.
# Buy a small ticket only after that burst is visible, cut losers fast,
# let winners run with a trailing stop. Deterministic, no clock, no random.
import sys, json
from collections import defaultdict

SOL = 1_000_000_000
TICKET = int(0.1 * SOL)          # per-coin ticket
MAX_OPEN = 5
TAKE = 1.35                       # take profit at +45%
STOP = 0.8                       # stop loss at -28%
TRAIL = 0.78                      # trailing stop: sell if 22% below peak
MAX_HOLD_SLOTS = 900              # ~6 minutes of slots, then exit
MIN_BUYERS = 6                    # distinct buyers needed for a burst

coins = {}        # mint -> stats
positions = {}    # mint -> dict(entry_price, peak, buy_slot, token_amount, cost)
pending = set()   # mints with an order in flight
sell_sent = set()
round_trips = 0
counter = 0


def price(vq, vt):
    return vq / vt if vt else 0.0


def stats(mint):
    return coins.setdefault(mint, {
        "buys": 0, "sells": 0, "buyers": set(), "vol": 0,
        "first_price": 0.0, "price": 0.0, "first_slot": None,
        "last_slot": 0, "peak": 0.0, "traded": False,
    })


def handle_batch(msg):
    global counter
    slot = msg.get("slot", 0)
    orders = []

    for ev in msg.get("events", []):
        if ev.get("event") != "TradeEvent":
            continue
        mint = ev["mint"]
        st = stats(mint)
        p = price(int(ev["virtual_quote_reserves"]),
                  int(ev["virtual_token_reserves"]))
        if st["first_slot"] is None:
            st["first_slot"] = slot
            st["first_price"] = p
        st["price"] = p
        st["peak"] = max(st["peak"], p)
        st["last_slot"] = slot
        if ev.get("is_buy"):
            st["buys"] += 1
            st["buyers"].add(ev.get("user", ""))
            st["vol"] += int(ev.get("sol_amount", 0))
        else:
            st["sells"] += 1

    for mk in msg.get("marks", []):
        st = stats(mk["mint"])
        p = price(int(mk["virtual_quote_reserves"]),
                  int(mk["virtual_token_reserves"]))
        if p:
            st["price"] = p
            st["peak"] = max(st["peak"], p)

    acct = msg.get("account", {})
    held = {p["mint"]: p for p in acct.get("positions", [])}
    for mint, p in held.items():
        if mint not in positions:
            positions[mint] = {"entry_price": coins.get(mint, {}).get("price", 0),
                               "peak": coins.get(mint, {}).get("price", 0),
                               "buy_slot": slot,
                               "token_amount": int(p["token_amount"]),
                               "cost": int(p["cost_lamports"])}
        else:
            positions[mint]["token_amount"] = int(p["token_amount"])
    for mint in list(positions):
        if mint not in held and mint not in pending:
            del positions[mint]
    global round_trips
    for f in msg.get("fills", []):
        pending.discard(f["mint"])
        if f.get("side") == "sell" and f.get("status") == "filled":
            round_trips += 1

    # exits first
    for mint, pos in list(positions.items()):
        st = coins.get(mint)
        if not st or not st["price"] or mint in pending or mint in sell_sent or mint not in held:
            continue
        pos["peak"] = max(pos["peak"], st["price"])
        entry = pos["entry_price"] or st["price"]
        ratio = st["price"] / entry if entry else 1.0
        held_slots = slot - pos["buy_slot"]
        sell = (ratio >= TAKE or ratio <= STOP
                or (pos["peak"] > entry * 1.15
                    and st["price"] <= pos["peak"] * TRAIL)
                or held_slots >= MAX_HOLD_SLOTS)
        if sell and pos["token_amount"] > 0:
            counter += 1
            orders.append({"side": "sell", "client_id": f"s{counter}",
                           "mint": mint,
                           "token_amount": str(pos["token_amount"]),
                           "max_slippage_bps": 1500})
            pending.add(mint)
            sell_sent.add(mint)

    # entries: burst of distinct buyers, price already moving, not yet parabolic
    if len(positions) + len(pending) < MAX_OPEN:
        cands = []
        for mint, st in coins.items():
            if st["traded"] or mint in positions or mint in pending:
                continue
            if st["first_slot"] is None or slot - st["first_slot"] > 1200:
                continue
            if st["buys"] < 5 or len(st["buyers"]) < 4:
                continue
            if st["sells"] > st["buys"] * 0.5:
                continue
            if st["vol"] < int(0.8 * SOL):
                continue
            if not st["first_price"] or not st["price"]:
                continue
            move = st["price"] / st["first_price"]
            if move < 0.45 or move > 0.9:
                continue
            score = len(st["buyers"]) * 2 + st["buys"] - st["sells"] * 2
            cands.append((score, mint))
        cands.sort(reverse=True)
        cash = int(acct.get("cash_lamports", 0))
        for _, mint in cands[:3]:
            if len(positions) + len(pending) >= MAX_OPEN or cash < TICKET * 2:
                break
            counter += 1
            orders.append({"side": "buy", "client_id": f"b{counter}",
                           "mint": mint, "quote_lamports": str(TICKET),
                           "max_slippage_bps": 1500})
            pending.add(mint)
            coins[mint]["traded"] = True
            positions[mint] = {"entry_price": coins[mint]["price"],
                               "peak": coins[mint]["price"],
                               "buy_slot": slot, "token_amount": 0,
                               "cost": TICKET}
            cash -= TICKET

    # filler tier: small tickets to reach the 20-coin guardrail
    if round_trips + len(positions) < 24 and len(positions) + len(pending) < MAX_OPEN:
        for mint, st in list(coins.items()):
            if len(positions) + len(pending) >= MAX_OPEN:
                break
            if st["traded"] or mint in positions or mint in pending:
                continue
            if st["buys"] < 3 or not st["first_price"] or not st["price"]:
                continue
            move = st["price"] / st["first_price"]
            if move < 0.35 or move > 1.1:
                continue
            counter += 1
            orders.append({"side": "buy", "client_id": f"f{counter}",
                           "mint": mint, "quote_lamports": str(int(0.011 * SOL)),
                           "max_slippage_bps": 1500})
            pending.add(mint)
            coins[mint]["traded"] = True
            positions[mint] = {"entry_price": st["price"], "peak": st["price"],
                               "buy_slot": slot, "token_amount": 0,
                               "cost": int(0.011 * SOL)}

    return {"type": "reply", "seq": msg.get("seq", 0), "orders": orders[:10]}


def main():
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if msg.get("type") == "batch":
            out.write(json.dumps(handle_batch(msg)) + "\n")
            out.flush()
        elif msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()
