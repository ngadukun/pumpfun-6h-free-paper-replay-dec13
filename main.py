#!/usr/bin/env python3
"""Survival-first momentum scalper for the pump.fun 6h paper replay.

Protocol (agent-fun/replay/v2): the harness sends newline-delimited JSON on
stdin -- one "hello", then "batch" messages (each with a seq, a slot, chain
events, marks, our fills and our account), then "done".  We answer every
batch with exactly one "reply" line echoing its seq and carrying our orders.

Design notes
------------
Most freshly launched bonding-curve tokens die, and the round-trip cost
(protocol + creator fees on both sides plus a fixed transaction fee per
order) eats any small edge.  So this bot trades rarely and small:

* It only buys when broad, sustained buy pressure is visible in the trade
  flow (many distinct buyers, no single wallet dominating, sells small
  relative to buys) while the price is rising but not parabolic and the
  real SOL reserve is deep enough that our order sits well under the
  harness cap of 1% of the real reserve.
* Position size is a fraction of a percent of the 10 SOL bankroll, scaled
  by signal quality and reserve depth, and shrunk after losing streaks or
  once a good profit has been banked.
* Exits are mechanical and fast: a hard stop, a partial take-profit, a
  trailing give-back exit, a flow-reversal exit and a time stop.  Nothing
  is held into the end of the window.
* A pacing rule watches the guardrail that needs round trips on at least
  20 distinct mints: if the count falls behind the clock, thresholds relax
  modestly and minimum-size "insurance" trades in deep, still-bid mints
  keep the count moving.  It never forces a late bad trade just for count.

Everything is deterministic: no randomness, no wall clock.  Elapsed time is
derived from event timestamps / slots inside the replay itself.
Stdlib only.
"""

import json
import sys
from collections import deque

LAMPORTS = 1_000_000_000
WINDOW_SECONDS = 6 * 3600          # the final replay is six hours
NO_ENTRY_AFTER = WINDOW_SECONDS - 25 * 60
FLATTEN_AFTER = WINDOW_SECONDS - 10 * 60
DISTINCT_TARGET = 20               # guardrail: round trips on >= 20 mints
MIN_ROUND_TRIP = 10_000_000        # 0.01 SOL minimum buy that counts
MAX_POSITIONS = 5                  # harness cap, also read from hello
ORDER_CAP_BPS = 100                # harness cap: 1% of real reserve
SAFE_CAP_BPS = 78                  # we stay well under that cap
MAX_ORDERS = 16                    # harness cap per batch


def as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Mint:
    """Rolling view of one bonding curve."""

    __slots__ = (
        "first_slot", "last_slot", "last_trade_slot", "price",
        "real_sol", "virtual_sol", "history", "trades", "complete",
        "created_slot", "seen_trades",
    )

    def __init__(self, slot):
        self.first_slot = slot
        self.last_slot = slot
        self.last_trade_slot = -1
        self.price = 0.0            # lamports per token unit
        self.real_sol = 0           # real SOL reserve, lamports
        self.virtual_sol = 0
        self.history = deque(maxlen=260)   # (slot, price)
        self.trades = deque(maxlen=420)    # (slot, is_buy, sol, user)
        self.complete = False
        self.created_slot = -1
        self.seen_trades = 0

    def note_price(self, slot, virtual_sol, virtual_token, real_sol):
        if virtual_sol > 0 and virtual_token > 0:
            self.price = virtual_sol / virtual_token
            if self.history and self.history[-1][0] == slot:
                self.history[-1] = (slot, self.price)
            else:
                self.history.append((slot, self.price))
        if real_sol >= 0:
            self.real_sol = real_sol
        if virtual_sol > 0:
            self.virtual_sol = virtual_sol
        self.last_slot = max(self.last_slot, slot)

    def price_ago(self, slot, delta):
        """Latest sampled price at or before slot-delta, or None."""
        target = slot - delta
        best = None
        for s, p in self.history:
            if s <= target:
                best = p
            else:
                break
        return best

    def peak_since(self, slot, delta):
        target = slot - delta
        peak = 0.0
        for s, p in self.history:
            if s >= target and p > peak:
                peak = p
        return peak

    def flow(self, slot, window):
        """Buy/sell flow over the last `window` slots."""
        cutoff = slot - window
        buy_sol = sell_sol = 0
        buy_n = sell_n = 0
        buyers = {}
        last_sell_slot = -1
        biggest_sell = 0
        for s, is_buy, sol, user in self.trades:
            if s < cutoff:
                continue
            if is_buy:
                buy_sol += sol
                buy_n += 1
                buyers[user] = buyers.get(user, 0) + sol
            else:
                sell_sol += sol
                sell_n += 1
                last_sell_slot = s
                if sol > biggest_sell:
                    biggest_sell = sol
        largest_share = 0.0
        if buy_sol > 0 and buyers:
            largest_share = max(buyers.values()) / buy_sol
        return {
            "buy_sol": buy_sol, "sell_sol": sell_sol,
            "buy_n": buy_n, "sell_n": sell_n,
            "buyers": len(buyers), "largest_share": largest_share,
            "last_sell_slot": last_sell_slot, "biggest_sell": biggest_sell,
        }

    def prune_trades(self, slot):
        cutoff = slot - 220
        while self.trades and self.trades[0][0] < cutoff:
            self.trades.popleft()


class Position:
    __slots__ = ("entry_slot", "peak_ret", "partial_done", "cost_basis",
                 "tokens", "insurance")

    def __init__(self, slot, insurance=False):
        self.entry_slot = slot
        self.peak_ret = 0.0
        self.partial_done = False
        self.cost_basis = 0         # lamports paid incl. fees (our ledger)
        self.tokens = 0
        self.insurance = insurance


class Bot:
    def __init__(self):
        self.capital = 10 * LAMPORTS
        self.cash = self.capital
        self.max_positions = MAX_POSITIONS
        self.order_cap_bps = ORDER_CAP_BPS
        self.max_orders = MAX_ORDERS
        self.mints = {}
        self.positions = {}         # mint -> Position (our metadata)
        self.account_pos = {}       # mint -> (tokens, cost) from harness
        self.pending = {}           # client_id -> dict(order info)
        self.pending_buy_mints = set()
        self.pending_sell_until = {}  # mint -> slot after which re-issue ok
        self.bought_mints = set()   # distinct mints with a filled buy
        self.attempted = {}         # mint -> buy attempts
        self.cooldown_until = {}    # mint -> slot
        self.counter = 0
        self.first_ts = None
        self.first_slot = None
        self.elapsed = 0.0          # seconds into the window (from data)
        self.realized = 0           # lamports, our ledger
        self.lose_streak = 0
        self.pause_entries_until = -1
        self.peak_equity = float(self.capital)
        self.batch_no = 0

    # ---------- protocol plumbing ----------

    def on_hello(self, msg):
        cap = msg.get("capital") or {}
        lamports = as_int(cap.get("lamports"), 0)
        if lamports > 0:
            self.capital = lamports
            self.cash = lamports
            self.peak_equity = float(lamports)
        caps = msg.get("caps") or {}
        mp = as_int(caps.get("max_open_positions"), 0)
        if mp > 0:
            self.max_positions = mp
        oc = as_int(caps.get("max_order_bps_of_real_reserve"), 0)
        if oc > 0:
            self.order_cap_bps = oc
        mo = as_int(caps.get("max_orders_per_batch"), 0)
        if mo > 0:
            self.max_orders = mo

    def next_id(self, prefix):
        self.counter += 1
        return "%s%d" % (prefix, self.counter)

    def mint_state(self, mint, slot):
        st = self.mints.get(mint)
        if st is None:
            st = Mint(slot)
            self.mints[mint] = st
        return st

    def update_clock(self, slot, events):
        if self.first_slot is None:
            self.first_slot = slot
        ts = None
        for ev in events:
            t = as_int(ev.get("timestamp"), 0)
            if t > 0:
                ts = t
                break
        if ts is not None:
            if self.first_ts is None:
                self.first_ts = ts
            self.elapsed = max(self.elapsed, float(ts - self.first_ts))
        else:
            # ~0.4s per slot; only a fallback when timestamps are absent.
            slot_elapsed = (slot - self.first_slot) * 0.4
            self.elapsed = max(self.elapsed, slot_elapsed)

    # ---------- ingest ----------

    def ingest_events(self, slot, events):
        traded = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            kind = ev.get("event")
            mint = ev.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            st = self.mint_state(mint, slot)
            ev_slot = as_int(ev.get("slot"), slot)
            if kind == "CreateEvent":
                st.created_slot = ev_slot
                st.note_price(ev_slot,
                              as_int(ev.get("virtual_sol_reserves")),
                              as_int(ev.get("virtual_token_reserves")),
                              0)
            elif kind == "TradeEvent":
                sol = as_int(ev.get("sol_amount"))
                is_buy = bool(ev.get("is_buy"))
                user = ev.get("user")
                if not isinstance(user, str):
                    user = ""
                st.trades.append((ev_slot, is_buy, sol, user))
                st.seen_trades += 1
                st.last_trade_slot = ev_slot
                st.note_price(ev_slot,
                              as_int(ev.get("virtual_sol_reserves")),
                              as_int(ev.get("virtual_token_reserves")),
                              as_int(ev.get("real_sol_reserves"), -1))
                traded.append(mint)
            elif kind == "CompleteEvent":
                st.complete = True
                st.last_slot = max(st.last_slot, ev_slot)
        return traded

    def ingest_marks(self, slot, marks):
        for mk in marks:
            if not isinstance(mk, dict):
                continue
            mint = mk.get("mint")
            if not isinstance(mint, str) or not mint:
                continue
            # Marks matter most for held mints; still record light state.
            st = self.mint_state(mint, slot)
            st.note_price(as_int(mk.get("slot"), slot),
                          as_int(mk.get("virtual_quote_reserves")),
                          as_int(mk.get("virtual_token_reserves")),
                          as_int(mk.get("real_quote_reserves"), -1))

    def ingest_fills(self, slot, fills):
        for fill in fills:
            if not isinstance(fill, dict):
                continue
            cid = fill.get("client_id")
            mint = fill.get("mint")
            side = fill.get("side")
            status = fill.get("status")
            info = self.pending.pop(cid, None) if isinstance(cid, str) else None
            if not isinstance(mint, str):
                continue
            quote = as_int(fill.get("quote_lamports"))
            tokens = as_int(fill.get("token_amount"))
            fees = as_int(fill.get("fee_lamports")) + as_int(
                fill.get("tx_fee_lamports"))
            if side == "buy":
                self.pending_buy_mints.discard(mint)
                if status == "filled" and tokens > 0:
                    if quote >= MIN_ROUND_TRIP:
                        self.bought_mints.add(mint)
                    pos = self.positions.get(mint)
                    if pos is None:
                        pos = Position(slot, bool(info and info.get("insurance")))
                        self.positions[mint] = pos
                    pos.cost_basis += quote + fees
                    pos.tokens += tokens
                else:
                    # Rejected/failed: brief cooldown, may retry once later.
                    self.cooldown_until[mint] = slot + 140
            elif side == "sell":
                self.pending_sell_until.pop(mint, None)
                if status == "filled" and tokens > 0:
                    self.book_sell(mint, quote, tokens, fees)
                else:
                    self.pending_sell_until[mint] = slot + 25

    def book_sell(self, mint, quote, tokens, fees):
        pos = self.positions.get(mint)
        proceeds = quote - fees
        if pos is not None and pos.tokens > 0 and pos.cost_basis > 0:
            share = min(1.0, tokens / pos.tokens)
            cost_out = pos.cost_basis * share
            pnl = proceeds - cost_out
            self.realized += int(pnl)
            pos.cost_basis -= int(cost_out)
            pos.tokens -= tokens
            if pos.tokens <= 0:
                pos.tokens = 0
                pos.cost_basis = 0
            # Streaks are judged on meaningful closes, not dust partials.
            if cost_out >= MIN_ROUND_TRIP // 2:
                if pnl < 0:
                    self.lose_streak += 1
                else:
                    self.lose_streak = 0
        else:
            self.realized += proceeds

    def ingest_account(self, account):
        if not isinstance(account, dict):
            return
        cash = as_int(account.get("cash_lamports"), -1)
        if cash >= 0:
            self.cash = cash
        self.account_pos = {}
        for p in account.get("positions") or []:
            if not isinstance(p, dict):
                continue
            mint = p.get("mint")
            tokens = as_int(p.get("token_amount"))
            if isinstance(mint, str) and tokens > 0:
                self.account_pos[mint] = (tokens, as_int(p.get("cost_lamports")))
        # Drop metadata for positions the harness no longer shows and that
        # have no pending buy (flattened / completed / written off).
        for mint in list(self.positions):
            if mint not in self.account_pos and mint not in self.pending_buy_mints:
                del self.positions[mint]

    # ---------- risk posture ----------

    def equity(self):
        total = float(self.cash)
        for mint, (tokens, _cost) in self.account_pos.items():
            st = self.mints.get(mint)
            if st is not None and st.price > 0:
                total += tokens * st.price
        return total

    def size_factor(self):
        """Shrink after losses; bank and protect after a good run."""
        factor = 1.0
        if self.lose_streak >= 3:
            factor *= 0.6
        if self.lose_streak >= 5:
            factor *= 0.7
        if self.realized > int(0.25 * LAMPORTS):
            factor *= 0.65
        if self.realized > int(0.60 * LAMPORTS):
            factor *= 0.6
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        if eq < 0.93 * self.capital:
            factor *= 0.55
        if eq < 0.88 * self.capital:
            factor *= 0.6
        return factor

    def pace_pressure(self):
        """0 = on pace for the 20-mint guardrail, 1 = badly behind."""
        done = len(self.bought_mints) + len(self.pending_buy_mints)
        if done >= DISTINCT_TARGET:
            return 0.0
        # Aim to have the count done by ~4.75h, leaving the last stretch
        # purely for quality trades and flattening.
        frac = clamp(self.elapsed / (4.75 * 3600), 0.0, 1.0)
        expected = DISTINCT_TARGET * frac
        shortfall = expected - done
        if shortfall <= 0:
            return 0.0
        return clamp(shortfall / 6.0, 0.0, 1.0)

    # ---------- entries ----------

    def score_candidate(self, mint, slot, pressure):
        """Return (score, size_lamports, insurance) or None to pass."""
        st = self.mints.get(mint)
        if st is None or st.complete or st.price <= 0:
            return None
        if mint in self.account_pos or mint in self.pending_buy_mints:
            return None
        if mint in self.bought_mints:
            return None  # never re-enter: distinct count and no revenge
        if self.attempted.get(mint, 0) >= 2:
            return None
        if slot < self.cooldown_until.get(mint, -1):
            return None
        relaxed = pressure > 0.35
        min_real = int(1.6 * LAMPORTS) if relaxed else int(3.0 * LAMPORTS)
        if st.real_sol < min_real:
            return None
        # Need enough observed life to judge flow, not a first-print snipe.
        age = slot - (st.created_slot if st.created_slot >= 0
                      else st.first_slot)
        if st.seen_trades < (6 if relaxed else 9) or age < (12 if relaxed else 22):
            return None
        st.prune_trades(slot)
        flow = st.flow(slot, 95)
        recent = st.flow(slot, 28)
        buy_sol = flow["buy_sol"]
        sell_sol = flow["sell_sol"]
        min_buy_flow = int(0.35 * LAMPORTS) if relaxed else int(0.8 * LAMPORTS)
        if buy_sol < min_buy_flow or flow["buy_n"] < (5 if relaxed else 8):
            return None
        min_buyers = 4 if relaxed else 6
        if flow["buyers"] < min_buyers:
            return None
        if flow["largest_share"] > (0.55 if relaxed else 0.45):
            return None
        sell_ratio = sell_sol / buy_sol if buy_sol else 9.0
        if sell_ratio > (0.55 if relaxed else 0.38):
            return None
        # The last few seconds must still be bid, not already rolling over.
        if recent["buy_sol"] <= 0:
            return None
        if recent["sell_sol"] > recent["buy_sol"] * (0.9 if relaxed else 0.65):
            return None
        if slot - flow["last_sell_slot"] <= 6 and \
                flow["biggest_sell"] > 0.30 * buy_sol:
            return None
        # Momentum: rising over ~1 minute, but not a vertical blow-off,
        # and not already well off the local peak.
        past = st.price_ago(slot, 110) or st.price_ago(slot, 55)
        if past is None or past <= 0:
            return None
        momentum = st.price / past - 1.0
        lo = -0.06 if relaxed else -0.02
        hi = 0.65 if relaxed else 0.28
        if momentum < lo or momentum > hi:
            return None
        peak = st.peak_since(slot, 90)
        if peak > 0 and not relaxed:
            # Prefer a pullback off the local peak over chasing the print:
            # still in an uptrend on the minute, but bought at a discount.
            if st.price > peak * 0.985 or st.price < peak * 0.80:
                return None
        elif peak > 0 and st.price < peak * 0.88:
            return None
        # Score: breadth and imbalance first, momentum in its sweet spot,
        # depth as a tie-breaker.  Fees demand a real edge, so the bar is
        # deliberately above "some buys happened".
        breadth = clamp(flow["buyers"] / 14.0, 0.0, 1.0)
        imbalance = clamp(1.0 - sell_ratio, 0.0, 1.0)
        flow_rel = clamp((buy_sol / max(st.real_sol, 1)) / 0.35, 0.0, 1.0)
        if momentum <= 0.22:
            mom_score = clamp(momentum / 0.22, 0.0, 1.0)
        else:
            mom_score = clamp(1.0 - (momentum - 0.22) / 0.35, 0.0, 1.0)
        depth = clamp(st.real_sol / (25.0 * LAMPORTS), 0.0, 1.0)
        concentration = clamp(1.0 - flow["largest_share"], 0.0, 1.0)
        score = (2.2 * breadth + 2.0 * imbalance + 1.6 * mom_score
                 + 1.2 * flow_rel + 0.8 * depth + 1.2 * concentration)
        threshold = 5.8 - 1.6 * pressure
        if len(self.bought_mints) >= DISTINCT_TARGET + 4:
            threshold += 0.5  # count secured: only the best setups
        if self.realized > int(0.60 * LAMPORTS):
            threshold += 0.4  # protect a banked run
        if score < threshold:
            return None
        # Size: small, scaled by score and depth, hard-capped well under
        # the harness limit of 1% of the real reserve.
        cap = st.real_sol * min(SAFE_CAP_BPS, self.order_cap_bps) // 10000
        base = 0.075 + 0.030 * (score - threshold)
        base = clamp(base, 0.075, 0.150)
        if st.real_sol >= 30 * LAMPORTS:
            base *= 1.25
        size = int(base * LAMPORTS * self.size_factor())
        size = min(size, cap, int(0.15 * LAMPORTS))
        insurance = pressure > 0.35 and score < 5.8
        floor = int(0.016 * LAMPORTS) if insurance else int(0.020 * LAMPORTS)
        if size < floor:
            # Only top up to the floor when the reserve cap allows it
            # comfortably; otherwise the mint is too thin to bother with.
            if cap >= int(floor * 1.15):
                size = floor
            else:
                return None
        if size < MIN_ROUND_TRIP + 2_000_000:
            return None
        return score, size, insurance

    def entry_orders(self, slot, traded, budget):
        orders = []
        if budget <= 0 or self.elapsed > NO_ENTRY_AFTER:
            return orders
        pressure = self.pace_pressure()
        if slot < self.pause_entries_until and pressure < 0.8:
            return orders
        eq = self.equity()
        if eq < 0.82 * self.capital and pressure < 0.8:
            return orders  # capital preservation beats new risk
        open_count = len(self.account_pos) + len(self.pending_buy_mints)
        room = self.max_positions - open_count
        if room <= 0:
            return orders
        candidates = []
        seen = set()
        for mint in traded:
            if mint in seen:
                continue
            seen.add(mint)
            got = self.score_candidate(mint, slot, pressure)
            if got is not None:
                candidates.append((got[0], mint, got[1], got[2]))
        candidates.sort(key=lambda c: (-c[0], c[1]))
        # At most two fresh entries per batch: diversify entry timing.
        for _score, mint, size, insurance in candidates[:2]:
            if len(orders) >= min(budget, room):
                break
            if size > self.cash - int(0.20 * LAMPORTS):
                continue  # always keep a cash buffer for fees/exits
            cid = self.next_id("b")
            orders.append({
                "side": "buy", "client_id": cid, "mint": mint,
                "quote_lamports": str(size), "max_slippage_bps": 600,
            })
            self.pending[cid] = {"mint": mint, "side": "buy",
                                 "insurance": insurance, "slot": slot}
            self.pending_buy_mints.add(mint)
            self.attempted[mint] = self.attempted.get(mint, 0) + 1
            self.cash -= size
        return orders

    # ---------- exits ----------

    def exit_orders(self, slot, budget):
        orders = []
        flatten = self.elapsed > FLATTEN_AFTER
        for mint in sorted(self.account_pos):
            if len(orders) >= budget:
                break
            tokens, cost = self.account_pos[mint]
            st = self.mints.get(mint)
            if st is None or st.complete:
                continue  # harness closes completed curves itself
            if slot < self.pending_sell_until.get(mint, -1):
                continue
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(slot)
                self.positions[mint] = pos
            if st.price <= 0 or cost <= 0 or tokens <= 0:
                continue
            value = tokens * st.price
            ret = value / cost - 1.0
            if ret > pos.peak_ret:
                pos.peak_ret = ret
            held = slot - pos.entry_slot
            st.prune_trades(slot)
            recent = st.flow(slot, 30)
            sell_frac = 0.0
            slippage = 1000
            if flatten:
                sell_frac, slippage = 1.0, 2500
            elif ret <= -0.11:
                sell_frac, slippage = 1.0, 1600       # hard stop
            elif pos.peak_ret >= 0.30 and ret <= pos.peak_ret * 0.45:
                sell_frac = 1.0                        # trailing give-back
            elif ret >= 1.40:
                sell_frac = 1.0                        # take the whole win
            elif ret >= 0.55 and not pos.partial_done:
                sell_frac = 0.5                        # partial take-profit
            elif recent["sell_sol"] > int(0.30 * LAMPORTS) and \
                    recent["sell_sol"] > recent["buy_sol"] * 1.8 and \
                    held >= 20:
                sell_frac, slippage = 1.0, 1400        # flow reversal
            elif held >= 650 and ret < 0.04:
                sell_frac = 1.0                        # stale: time stop
            elif held >= 1900 and ret < 0.45:
                sell_frac = 1.0                        # max hold
            elif held >= 3200:
                sell_frac = 1.0
            elif st.last_trade_slot >= 0 and \
                    slot - st.last_trade_slot > 320 and ret < 0.10:
                sell_frac = 1.0                        # liquidity died
            if sell_frac <= 0:
                continue
            amount = tokens if sell_frac >= 1.0 else max(1, tokens // 2)
            # Respect the order cap on the way out too: split is handled
            # across batches by re-issuing for whatever remains.
            cap_value = st.real_sol * min(SAFE_CAP_BPS,
                                          self.order_cap_bps) // 10000
            if cap_value > 0 and amount * st.price > cap_value:
                amount = max(1, int(cap_value / st.price))
            if amount <= 0:
                continue
            cid = self.next_id("s")
            orders.append({
                "side": "sell", "client_id": cid, "mint": mint,
                "token_amount": str(amount),
                "max_slippage_bps": slippage,
            })
            self.pending[cid] = {"mint": mint, "side": "sell", "slot": slot}
            self.pending_sell_until[mint] = slot + 9
            if sell_frac < 1.0:
                pos.partial_done = True
        return orders

    # ---------- batch handling ----------

    def prune_mints(self, slot):
        if len(self.mints) < 4000:
            return
        for mint in list(self.mints):
            st = self.mints[mint]
            if mint in self.account_pos or mint in self.pending_buy_mints:
                continue
            if slot - st.last_slot > 4500:
                del self.mints[mint]

    def on_batch(self, msg):
        seq = as_int(msg.get("seq"), 0)
        slot = as_int(msg.get("slot"), 0)
        events = msg.get("events") or []
        if not isinstance(events, list):
            events = []
        self.batch_no += 1
        orders = []
        try:
            self.update_clock(slot, events)
            traded = self.ingest_events(slot, events)
            marks = msg.get("marks") or []
            if isinstance(marks, list):
                self.ingest_marks(slot, marks)
            fills = msg.get("fills") or []
            if isinstance(fills, list):
                self.ingest_fills(slot, fills)
            self.ingest_account(msg.get("account"))
            if self.lose_streak >= 5 and self.pause_entries_until < slot:
                self.pause_entries_until = slot + 700
            # Exits first: freeing a slot and banking PnL beats new risk.
            orders.extend(self.exit_orders(slot, self.max_orders))
            budget = self.max_orders - len(orders)
            if budget > 0:
                orders.extend(self.entry_orders(slot, traded, budget))
            if self.batch_no % 400 == 0:
                self.prune_mints(slot)
        except Exception:
            orders = orders[: self.max_orders]
        return {"type": "reply", "seq": seq, "orders": orders[: self.max_orders]}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        try:
            if kind == "hello":
                bot.on_hello(msg)
            elif kind == "batch":
                reply = bot.on_batch(msg)
                out.write(json.dumps(reply, separators=(",", ":")) + "\n")
                out.flush()
            elif kind == "done":
                break
        except Exception:
            # Never crash mid-replay: a missed reply is worse than an
            # empty one, so answer the batch with no orders.
            if kind == "batch":
                try:
                    out.write(json.dumps(
                        {"type": "reply", "seq": as_int(msg.get("seq"), 0),
                         "orders": []}, separators=(",", ":")) + "\n")
                    out.flush()
                except Exception:
                    pass


if __name__ == "__main__":
    main()
