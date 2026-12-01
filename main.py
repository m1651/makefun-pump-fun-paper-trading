"""Launch-surge scalper for the six-hour pump.fun paper-trading sprint
(agent-fun/replay/v2, Python stdlib only).

Strategy (my own, written from scratch in this session, tuned on the kit's
dev window with the local replay engine): buy a coin in the one or two slots
after its launch, but only when the launch itself shows real demand -- the
creator bought size and has not sold, several distinct non-creator buyers
are already in, net SOL is flowing in, and the price has stepped up from
its create price without going vertical. Then get out fast: take profit at
+15%, stop out at -10%, or flatten after 12 slots no matter what, plus
immediate exits when the creator sells, when a single big sell lands, or
when recent flow turns negative.

Why this shape: on the dev window almost every coin bleeds to zero within
minutes, so holding is what loses money -- the kit's momentum pilot loses
-9.4 SOL and the reversion pilot -4.0 SOL by holding, and even the sniper
pilot (-0.5 SOL) bleeds by holding 10 slots with a 0.10 SOL stake. The
early tape is where the money is: the median coin is up ~12% five slots
after creation, but the move happens inside the create slot itself, so the
tradeable edge is catching the coins that keep drawing buyers in the slot
right after launch and flipping them inside a dozen slots. Longer holds,
trailing stops and a mature-breakout mode were all tried on the dev window
and all lost money, so they are not in this bot. One exception, kept because
the backtest shows it pays: a single pyramid add, only while a position is
already up and flow is still positive, so winners get size before their
+15% exit and losers never get averaged down.

Risk limits: at most 5 open positions, at most 3 SOL of cost at once, every
buy at least 0.01 SOL (the guardrail's round-trip floor) and capped by the
harness's 1%-of-real-reserve size cap, sells at wide-open slippage. A
guardrail probe (0.01 SOL round trip on the most liquid traded coin) fires
only if the bot's own fills or coins ever lag the pace the guardrails need.

No clock, no randomness, no I/O: iteration is over insertion-ordered dicts
fed by the batch stream, so two runs produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = 1_000_000_000
# Curve + creator fees charged on a sale (95 + 30 bps), as a keep-fraction.
SELL_KEEP = 1.0 - 0.0125

PARAMS = {
    # --- launch surge: buy only 1-2 slots after the CreateEvent ---
    "launch_min_age": 1,        # slots since CreateEvent before a buy may be decided
    "launch_max_age": 2,        # oldest age at which a first buy may be decided
    "launch_min_buyers": 4,     # distinct non-creator buyers seen before entry
    "launch_min_dev_buy_sol": 0.20,   # creator's own buys since create, at least
    "launch_min_net_sol": 0.30,       # net SOL bought since create, at least
    "launch_min_up": 0.02,      # price now over create price, at least
    "launch_max_up": 0.80,      # ... and at most (a vertical spike is a dump setup)
    "launch_min_rq_sol": 0.5,   # real SOL reserve window at decision time
    "launch_max_rq_sol": 50.0,
    "launch_min_recent_buys": 3,  # buys in the last launch_flow_window slots
    "launch_flow_window": 20,
    # --- sizing ---
    "stake_sol": 0.08,          # SOL for the first buy per coin
    "add_sol": 0.20,            # one pyramid add, only while the position is up
    "add_flow_window": 90,      # net SOL over this window must stay non-negative to add
    "min_buy_sol": 0.01,        # smallest buy worth sending (guardrail round-trip floor)
    "max_exposure_sol": 3.0,    # most SOL at cost across all positions at once
    "buy_slip_bps": 1500,
    # --- exits: fast, hard, no exceptions ---
    "stop_loss": 0.10,          # sell all when value < cost * (1 - stop_loss)
    "take_profit": 0.15,        # sell all when value >= cost * (1 + take_profit)
    "max_hold": 12,             # slots; a hard flatten, winners included
    "big_sell_sol": 3.0,        # exit on any single recorded sell of at least this
    "fade_window": 40,          # exit when net SOL over this window < -fade_net_sol
    "fade_net_sol": 2.0,
    "cooldown": 200,            # slots to wait after an exit before re-buying the coin
    "max_entries": 2,           # most entries per coin over the run
    # --- guardrail pacing (only fires when fills/coins lag the pace) ---
    "target_coins": 25,
    "target_fills": 60,
    "pace_secs": 14_400,
    "probe_sol": 0.01,
    "max_probes": 1,
}


class Tape:
    """Per-mint trade tape: create slot, creator, and recent trades."""

    __slots__ = ("created", "creator", "create_price", "trades", "entries", "last_exit", "last_trade_slot")

    def __init__(self):
        self.created = None
        self.creator = None
        self.create_price = 0.0
        self.trades = []  # (slot, is_buy, sol, user, price), oldest first
        self.entries = 0
        self.last_exit = -10 ** 12
        self.last_trade_slot = -1


class Held:
    """A live position as the bot tracks it."""

    __slots__ = ("opened", "invested", "filled", "exiting", "last_add_price", "last_value")

    def __init__(self, opened, invested, price):
        self.opened = opened
        self.invested = invested  # SOL sent in buys (quote + curve fees, excl. tx fee)
        self.filled = False
        self.exiting = False
        self.last_add_price = price
        self.last_value = 0


P = PARAMS
tapes = {}
held = {}
probes = {}  # mint -> selling flag (False while buying, True once selling)
my_fills = 0
my_coins = set()
first_time = None
last_time = None


def tape_of(mint):
    t = tapes.get(mint)
    if t is None:
        t = Tape()
        tapes[mint] = t
    return t


def price_of(vq, vt):
    return vq / vt if vt > 0 else 0.0


def position_value_lamports(tokens, vq, vt, tx_fee):
    """What a sell of `tokens` would net, lamports (curve fees + one tx fee)."""
    if vt + tokens <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return int(q * SELL_KEEP) - tx_fee


def flow_over(trades, now, window):
    """Net SOL (buys minus sells) over the last `window` slots."""
    net = 0.0
    for slot, is_buy, sol, _user, _price in reversed(trades):
        if slot <= now - window:
            break
        net += sol if is_buy else -sol
    return net


def launch_signal(t, now, rq_sol):
    """A young coin whose creator bought size, has not sold, and keeps
    drawing in distinct buyers with net SOL flowing in."""
    if rq_sol < P["launch_min_rq_sol"] or rq_sol > P["launch_max_rq_sol"]:
        return False
    if t.created is None:
        return False
    age = now - t.created
    if age < P["launch_min_age"] or age > P["launch_max_age"]:
        return False
    if t.create_price <= 0:
        return False
    dev_buy = 0.0
    dev_sold = False
    net = 0.0
    buyers = set()
    recent_buys = 0
    last_price = 0.0
    for slot, is_buy, sol, user, price in t.trades:
        last_price = price
        if user == t.creator:
            if is_buy:
                dev_buy += sol
            else:
                dev_sold = True
        elif is_buy:
            buyers.add(user)
        net += sol if is_buy else -sol
        if is_buy and slot > now - P["launch_flow_window"]:
            recent_buys += 1
    if dev_sold or dev_buy < P["launch_min_dev_buy_sol"]:
        return False
    if len(buyers) < P["launch_min_buyers"]:
        return False
    if net < P["launch_min_net_sol"]:
        return False
    if recent_buys < P["launch_min_recent_buys"]:
        return False
    up = last_price / t.create_price - 1.0
    if up < P["launch_min_up"] or up > P["launch_max_up"]:
        return False
    return True


def on_batch(state, batch):
    global first_time, last_time, my_fills
    now = batch["slot"]
    tx = state.tx_fee_lamports()
    big_sell = set()
    # Insertion-ordered, never a set: the order mints are first seen in this
    # batch decides who gets a slot when several qualify, and that order must
    # not depend on string hashing.
    traded = {}
    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_fills += 1
            my_coins.add(f["mint"])
    for e in batch["events"]:
        if e.get("block_time") is not None:
            if first_time is None:
                first_time = e["block_time"]
            if last_time is None or e["block_time"] > last_time:
                last_time = e["block_time"]
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            t = tape_of(mint)
            t.created = e["slot"]
            t.creator = e.get("creator")
            t.create_price = price_of(int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]))
        elif e["event"] == "TradeEvent":
            t = tape_of(mint)
            sol = int(e["sol_amount"]) / LAMPORTS
            t.trades.append((
                e["slot"],
                bool(e["is_buy"]),
                sol,
                e["user"],
                price_of(int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"])),
            ))
            t.last_trade_slot = e["slot"]
            traded[mint] = True
            if not e["is_buy"] and sol >= P["big_sell_sol"]:
                big_sell.add(mint)
    # Prune tapes to the longest window any rule needs.
    keep = max(P["fade_window"], P["launch_flow_window"]) + 10
    for mint in traded:
        t = tapes[mint]
        cut = 0
        while cut < len(t.trades) and t.trades[cut][0] <= now - keep:
            cut += 1
        if cut:
            del t.trades[:cut]

    marks = {m["mint"]: m for m in batch["marks"]}
    pending_by_mint = {}
    pending_sell = set()
    for po in state.pending.values():
        pending_by_mint[po.order["mint"]] = pending_by_mint.get(po.order["mint"], 0) + 1
        if po.order["side"] == "sell":
            pending_sell.add(po.order["mint"])

    orders = []
    cap_orders = state.hello["caps"]["max_orders_per_batch"]

    # --- exits first ---
    for mint, h in list(held.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                held.pop(mint)
                t = tape_of(mint)
                if h.filled:
                    t.last_exit = now
                else:
                    t.entries -= 1
            continue
        h.filled = True
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint)
        vq = int(mk["virtual_quote_reserves"]) if mk else curve.virtual_quote_reserves
        vt = int(mk["virtual_token_reserves"]) if mk else curve.virtual_token_reserves
        tokens = pos.token_amount
        value = position_value_lamports(tokens, vq, vt, tx)
        cost = pos.cost_lamports
        h.last_value = value
        t = tape_of(mint)
        exit_now = h.exiting
        if not exit_now and value < cost * (1.0 - P["stop_loss"]):
            exit_now = True
        if not exit_now and value >= cost * (1.0 + P["take_profit"]):
            exit_now = True
        if not exit_now and now - h.opened > P["max_hold"]:
            exit_now = True
        if not exit_now and mint in big_sell:
            exit_now = True
        if not exit_now and t.creator is not None:
            for slot, is_buy, _sol, user, _price in reversed(t.trades):
                if slot <= now - P["fade_window"]:
                    break
                if user == t.creator and not is_buy:
                    exit_now = True
                    break
        if not exit_now and flow_over(t.trades, now, P["fade_window"]) < -P["fade_net_sol"]:
            exit_now = True
        if not exit_now:
            continue
        h.exiting = True
        if mint in pending_sell:
            continue
        if len(orders) >= cap_orders:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10_000})

    # --- probe round trips: sell the whole probe as soon as its buy has landed ---
    for mint, selling in list(probes.items()):
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_by_mint:
                probes.pop(mint)
            continue
        if curve is None or curve.complete or mint in pending_by_mint:
            continue
        if len(orders) >= cap_orders:
            break
        orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount, "max_slippage_bps": 10_000})
        if not selling:
            probes[mint] = True

    # --- entries and one winner-only pyramid add ---
    # First buys: one small buy per coin, 1-2 slots after launch. Adds: a
    # single add, only while the position is already up, the price has
    # stepped up from the last buy, and net SOL still flows in -- adds never
    # chase a loser down, they only size up a winner before its +15% exit.
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    exposure = 0
    for mint, h in held.items():
        pos = state.positions.get(mint)
        exposure += max(h.invested, (pos.cost_lamports if pos else 0) / LAMPORTS)
    for mint in traded:
        if len(orders) >= cap_orders:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_by_mint or mint in probes:
            continue
        t = tapes[mint]
        h = held.get(mint)
        price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves)
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if h is None:
            if slots_left <= 0:
                continue
            if t.entries >= P["max_entries"] or now - t.last_exit < P["cooldown"]:
                continue
            if not launch_signal(t, now, rq_sol):
                continue
            want = P["stake_sol"]
        else:
            if h.exiting or not h.filled or h.invested >= P["stake_sol"] + P["add_sol"] - P["min_buy_sol"]:
                continue
            pos = state.positions.get(mint)
            if pos is None:
                continue
            if price < h.last_add_price:
                continue
            if h.last_value < pos.cost_lamports:
                continue
            if flow_over(t.trades, now, P["add_flow_window"]) < 0:
                continue
            if rq_sol > P["launch_max_rq_sol"]:
                continue
            want = min(P["add_sol"], P["stake_sol"] + P["add_sol"] - h.invested)
        cap_sol = state.max_buy_lamports(mint) / LAMPORTS
        amount = min(cap_sol, want, P["max_exposure_sol"] - exposure)
        if amount > (free - tx) / LAMPORTS:
            amount = (free - tx) / LAMPORTS
        if amount < P["min_buy_sol"]:
            continue
        lamports = int(amount * LAMPORTS)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": lamports, "max_slippage_bps": P["buy_slip_bps"]})
        free -= lamports + tx
        exposure += amount
        if h is None:
            held[mint] = Held(now, amount, price)
            t.entries += 1
            slots_left -= 1
        else:
            h.invested += amount
            h.last_add_price = price

    # --- guardrail pacing: open a probe when fills or coins lag the pace ---
    if len(probes) < P["max_probes"] and slots_left > 0 and first_time is not None and last_time is not None:
        pace = min(1.0, (last_time - first_time) / P["pace_secs"])
        need_coins = len(my_coins) < int(P["target_coins"] * pace + 0.999)
        need_fills = my_fills < int(P["target_fills"] * pace + 0.999)
        if need_coins or need_fills:
            min_rq = P["probe_sol"] * 10_000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
            for mint in traded:
                if len(orders) >= cap_orders or len(probes) >= P["max_probes"]:
                    break
                if mint in held or mint in probes or mint in pending_by_mint or mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < min_rq * 1.5:
                    continue
                if free < int(P["probe_sol"] * LAMPORTS) + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint, "quote_lamports": int(P["probe_sol"] * LAMPORTS), "max_slippage_bps": P["buy_slip_bps"]})
                probes[mint] = False
                free -= int(P["probe_sol"] * LAMPORTS) + tx
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
