"""Confirmed-momentum let-run ladder bot for agent-fun/replay/v2.

Protocol terms handled here: hello, batch, orders, slot. The bot reads one
JSON line per batch on stdin and answers with one JSON line of orders.
Deterministic: no clock, no environment, no unseeded randomness.
"""
import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000

DEFAULTS = dict(
    min_age=3, max_age=900,
    rq_lo=1.5, rq_hi=20.0,
    buyers=4, vel=1.75, vel_span=80,
    stake_frac=0.08, add_frac=0.5,
    add_step=1.0, max_adds=20,
    stop=0.80, trail_arm=1.2, trail=0.055,
    tp_mult=1.8, tp_frac=0.7,
    hold_max=1000, rq_drop=0.70,
    brake_dd=0.35, floor_eq=5.5,
    slip=300, sell_cool=6, sell_bps=70,
    mode="trough", max_cost_rq=10.0, add_cool=2, add_above_avg=0.0,
    smart_need=2, smart_rq=35.0,
)


class Coin:
    __slots__ = ("born", "rq", "price", "peak_rq", "peak_price", "buyers",
                 "trades", "hist", "creator", "creator_sold", "complete",
                 "last_slot", "buy_vol", "sell_vol", "early", "maxbuy",
                 "firstbuy")

    def __init__(self, slot):
        self.born = slot
        self.rq = 0.0
        self.price = 0.0
        self.peak_rq = 0.0
        self.peak_price = 0.0
        self.buyers = set()
        self.trades = 0
        self.hist = deque()
        self.creator = None
        self.creator_sold = False
        self.complete = False
        self.last_slot = slot
        self.buy_vol = 0.0
        self.sell_vol = 0.0
        self.early = []
        self.maxbuy = 0.0
        self.firstbuy = None


class Pos:
    __slots__ = ("slot", "peak", "adds", "last_add_price", "tp_done", "avg",
                 "last_add_slot")

    def __init__(self, slot, price):
        self.slot = slot
        self.peak = price
        self.adds = 0
        self.last_add_price = price
        self.tp_done = False
        self.avg = price
        self.last_add_slot = slot


class Bot:
    def __init__(self, params=None):
        self.p = dict(DEFAULTS)
        if params:
            self.p.update(params)
        self.coins = {}
        self.pos = {}
        self.cash = 10.0
        self.holdings = {}
        self.pending_buy = {}
        self.pending_sell = {}
        self.traded = set()
        self.last_sell = {}
        self.smart = {}
        self.credited = set()
        self.peak_eq = 10.0
        self.start_slot = None
        self.seq = 0
        self.oid = 0

    def on_hello(self, msg):
        cap = msg.get("capital", {}).get("lamports", "10000000000")
        self.cash = int(cap) / LAMPORTS
        self.peak_eq = self.cash

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(slot)
            self.coins[mint] = c
        return c

    def ingest(self, ev, slot):
        mint = ev.get("mint")
        if not mint:
            return
        kind = ev.get("event")
        c = self.coin(mint, slot)
        c.last_slot = slot
        if kind == "CreateEvent":
            c.born = slot
            c.creator = ev.get("creator") or ev.get("user")
            rq = int(ev.get("real_quote_reserves") or 0) / LAMPORTS
            vs = int(ev.get("virtual_quote_reserves") or 0) / LAMPORTS
            vt = int(ev.get("virtual_token_reserves") or 0)
            if vt:
                c.price = vs / vt * LAMPORTS
            c.rq = rq
        elif kind == "TradeEvent":
            rq = int(ev.get("real_quote_reserves") or ev.get("real_sol_reserves") or 0) / LAMPORTS
            vs = int(ev.get("virtual_quote_reserves") or ev.get("virtual_sol_reserves") or 0) / LAMPORTS
            vt = int(ev.get("virtual_token_reserves") or 0)
            c.rq = rq
            if vt:
                c.price = vs / vt * LAMPORTS
            c.trades += 1
            amt = int(ev.get("quote_amount") or ev.get("sol_amount") or 0) / LAMPORTS
            if ev.get("is_buy"):
                c.buyers.add(ev.get("user"))
                c.buy_vol += amt
                if amt > c.maxbuy:
                    c.maxbuy = amt
                if c.firstbuy is None:
                    c.firstbuy = amt
                if rq < 12.0 and ev.get("user") not in c.early:
                    c.early.append(ev.get("user"))
            else:
                c.sell_vol += amt
                if c.creator and ev.get("user") == c.creator:
                    c.creator_sold = True
            if not c.hist or slot - c.hist[-1][0] >= 8:
                c.hist.append((slot, rq))
                while c.hist and slot - c.hist[0][0] > 4000:
                    c.hist.popleft()
        elif kind == "CompleteEvent":
            c.complete = True
        if c.rq >= self.p["smart_rq"] and mint not in self.credited:
            self.credited.add(mint)
            for w in c.early:
                if w:
                    self.smart[w] = self.smart.get(w, 0) + 1
        if c.rq > c.peak_rq:
            c.peak_rq = c.rq
        if c.price > c.peak_price:
            c.peak_price = c.price

    def rq_ago(self, c, slot, span):
        target = slot - span
        best = None
        for s, rq in c.hist:
            if s <= target:
                best = rq
            else:
                break
        return best

    def equity(self):
        eq = self.cash
        for mint, (toks, cost) in self.holdings.items():
            c = self.coins.get(mint)
            if c and c.price:
                eq += toks * c.price / LAMPORTS
            else:
                eq += cost
        return eq

    def signal(self, c, slot, loose=False):
        p = self.p
        age = slot - c.born
        if c.complete or c.price <= 0:
            return False
        if age < p["min_age"] or age > p["max_age"] * (14 if loose else 1):
            return False
        rq_lo = p["rq_lo"] * (0.55 if loose else 1.0)
        if c.rq < rq_lo or c.rq > p["rq_hi"] * (3.0 if loose else 1.0):
            return False
        need_buyers = max(8, int(p["buyers"] * (0.55 if loose else 1.0)))
        if len(c.buyers) < need_buyers:
            return False
        ago = self.rq_ago(c, slot, p["vel_span"])
        if ago is None or ago <= 0:
            if p["mode"] != "cross":
                return False
        else:
            vel = c.rq / ago
            if vel < p["vel"] * (0.82 if loose else 1.0):
                return False
        if p["mode"] != "trough" and c.peak_rq > 0 and c.rq < c.peak_rq * 0.82:
            return False
        if c.sell_vol > c.buy_vol * 1.0:
            return False
        mode = p["mode"]
        if mode == "trough":
            # dipped well below peak reserve, now recovering with velocity
            if c.peak_rq <= 0 or c.rq > c.peak_rq * 0.72:
                return False
        elif mode == "cto":
            if not c.creator_sold:
                return False
        elif mode == "grad":
            if c.rq < 42.0:
                return False
        elif mode == "smart":
            hits = sum(1 for w in c.buyers if self.smart.get(w, 0) >= 1)
            if hits < p["smart_need"]:
                return False
        elif mode == "cross":
            lim = 4.5 if loose else 2.2
            if c.maxbuy > lim or c.firstbuy is None:
                return False
            if c.firstbuy < (0.15 if loose else 0.4) or c.firstbuy > lim:
                return False
            if len(c.buyers) > (34 if loose else 16):
                return False
        return True

    def next_id(self):
        self.oid += 1
        return "o%d" % self.oid

    def buy(self, mint, sol):
        return {"side": "buy", "client_id": self.next_id(), "mint": mint,
                "quote_lamports": str(int(sol * LAMPORTS)),
                "max_slippage_bps": self.p["slip"]}

    def sell(self, mint, toks):
        return {"side": "sell", "client_id": self.next_id(), "mint": mint,
                "token_amount": str(int(toks)),
                "max_slippage_bps": self.p["slip"]}

    def sell_chunk(self, mint, c, toks):
        # one batch sells at most ~0.9% of real reserve in value
        if c.price <= 0:
            return toks
        cap_sol = c.rq * self.p["sell_bps"] / 10000.0
        cap_toks = cap_sol * LAMPORTS / c.price
        return min(toks, cap_toks)

    def on_batch(self, msg):
        slot = msg.get("slot", 0)
        if self.start_slot is None:
            self.start_slot = slot
        for f in msg.get("fills", []) or []:
            cid = f.get("client_id")
            self.pending_buy.pop(cid, None)
            self.pending_sell.pop(cid, None)
        acct = msg.get("account", {}) or {}
        if "cash_lamports" in acct:
            self.cash = int(acct["cash_lamports"]) / LAMPORTS
        self.holdings = {}
        for h in acct.get("positions", []) or []:
            toks = int(h.get("token_amount", 0))
            if toks > 0:
                self.holdings[h["mint"]] = (toks, int(h.get("cost_lamports", 0)) / LAMPORTS)
        touched = []
        seen_touched = set()
        for ev in msg.get("events", []) or []:
            self.ingest(ev, slot)
            m = ev.get("mint")
            if m and m not in seen_touched:
                seen_touched.add(m)
                touched.append(m)
        # prune stale pending (latency 2 slots, fills arrive soon after)
        for store in (self.pending_buy, self.pending_sell):
            for cid in [k for k, v in store.items() if slot - v[0] > 12]:
                del store[cid]
        eq = self.equity()
        if eq > self.peak_eq:
            self.peak_eq = eq
        dd = 1.0 - eq / self.peak_eq if self.peak_eq else 0.0
        p = self.p
        orders = []
        pending_mints = set()
        # exits first: free seats and cash
        for mint, (toks, cost) in list(self.holdings.items()):
            c = self.coins.get(mint)
            if c is None or c.price <= 0 or c.complete:
                continue
            avg = cost * LAMPORTS / toks if toks else c.price
            pos = self.pos.get(mint)
            if pos is None:
                pos = Pos(slot, avg)
                self.pos[mint] = pos
            pos.avg = avg
            if c.price > pos.peak:
                pos.peak = c.price
            if any(v[1] == mint for v in self.pending_sell.values()):
                continue
            if slot - self.last_sell.get(mint, -10**9) < p["sell_cool"]:
                continue
            reason = None
            frac = 1.0
            if c.price <= avg * p["stop"]:
                reason = "stop"
            elif pos.peak >= avg * p["trail_arm"] and c.price <= pos.peak * (1.0 - p["trail"]):
                reason = "trail"
            elif c.peak_rq > 0 and c.rq < c.peak_rq * p["rq_drop"] and c.price < pos.peak * 0.82:
                reason = "rqdecay"
            elif slot - pos.slot > p["hold_max"] and c.price < avg * 1.25:
                reason = "stale"
            elif not pos.tp_done and c.price >= avg * p["tp_mult"]:
                reason = "tp"
                frac = p["tp_frac"]
                pos.tp_done = True
            if reason and c.rq < 0.6:
                continue  # dust curve: chunking would bleed tx fees for hours
            if reason and len(orders) < 16:
                chunk = self.sell_chunk(mint, c, toks * frac)
                if chunk >= 1:
                    o = self.sell(mint, chunk)
                    orders.append(o)
                    self.pending_sell[o["client_id"]] = (slot, mint)
                    self.last_sell[mint] = slot
                    pending_mints.add(mint)
        # adds into proven winners (ladder)
        if dd < p["brake_dd"] and eq >= p["floor_eq"]:
            for mint, (toks, cost) in list(self.holdings.items()):
                if len(orders) >= 16:
                    break
                c = self.coins.get(mint)
                pos = self.pos.get(mint)
                if c is None or pos is None or c.complete or c.price <= 0:
                    continue
                if pos.adds >= p["max_adds"]:
                    continue
                if cost > c.rq * p["max_cost_rq"]:
                    continue
                if c.price < pos.last_add_price * p["add_step"]:
                    continue
                if slot - pos.last_add_slot < p["add_cool"]:
                    continue
                if p["add_above_avg"] and pos.avg and c.price < pos.avg * p["add_above_avg"]:
                    continue
                if c.peak_rq > 0 and c.rq < c.peak_rq * 0.92:
                    continue
                if c.rq < p["rq_lo"] or c.rq > 88.0:
                    continue
                if any(v[1] == mint for v in self.pending_buy.values()):
                    continue
                cap = c.rq * 0.0099
                sol = min(cap, eq * p["add_frac"], max(0.0, self.cash - 0.05))
                if sol < 0.02:
                    continue
                o = self.buy(mint, sol)
                orders.append(o)
                self.pending_buy[o["client_id"]] = (slot, mint)
                pos.adds += 1
                pos.last_add_price = c.price
                pos.last_add_slot = slot
        # fresh entries
        committed = len(set(self.holdings) | {v[1] for v in self.pending_buy.values()})
        loose = len(self.traded) < 30 and slot - self.start_slot > 6000
        if dd < p["brake_dd"] and eq >= p["floor_eq"] and committed < 5:
            cands = []
            for mint in touched:
                c = self.coins.get(mint)
                if c is None:
                    continue
                if mint in self.holdings or mint in {v[1] for v in self.pending_buy.values()}:
                    continue
                if slot - c.last_slot > 400:
                    continue
                if self.signal(c, slot, loose=loose):
                    ago = self.rq_ago(c, slot, p["vel_span"]) or c.rq
                    score = (c.rq / ago) * min(3.0, len(c.buyers) / 30.0)
                    cands.append((score, mint))
            cands.sort(reverse=True)
            for score, mint in cands:
                if len(orders) >= 16 or committed >= 5:
                    break
                c = self.coins[mint]
                cap = c.rq * 0.0099
                sol = min(cap, eq * p["stake_frac"], max(0.0, self.cash - 0.05))
                if sol < 0.02:
                    continue
                o = self.buy(mint, sol)
                orders.append(o)
                self.pending_buy[o["client_id"]] = (slot, mint)
                self.traded.add(mint)
                if mint not in self.pos:
                    self.pos[mint] = Pos(slot, c.price)
                committed += 1
        return orders


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg.get("seq", 0),
                                  "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
