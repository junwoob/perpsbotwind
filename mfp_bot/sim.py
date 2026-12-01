"""In-memory stand-in for the MFP API, used by --dry-run and by the tests.

It never talks to the network. Market orders fill at the price the bot's feed reports; attached
TP/SL become reduce-only exit orders; `on_price()` triggers them and emits the same account
stream frames the real server sends (position closed with realized_pnl, etc.).
Room figures follow an evaluation account: daily floor = day-start balance - daily_loss_pct of the
starting balance, max-drawdown floor = starting balance - max_dd_pct.
"""
from __future__ import annotations

import itertools
import logging
from typing import Callable, Dict, List, Optional

from .api import ApiError, NetworkError
from .ratelimit import RateLimiter

log = logging.getLogger("mfp.sim")


class SimApi:
    def __init__(self, account_id: str = "SIM-ACCOUNT", starting_balance: float = 100000.0,
                 daily_loss_pct: float = 3.0, max_dd_pct: float = 6.0, stage: str = "evaluation",
                 price_fn: Callable[[str], Optional[float]] = lambda mid: None,
                 emit: Callable[[tuple], None] = lambda ev: None, clock: Callable[[], float] = lambda: 0.0):
        self.account_id = account_id
        self.starting_balance = starting_balance
        self.balance = starting_balance
        self.day_start_balance = starting_balance
        self.daily_loss_pct = daily_loss_pct
        self.max_dd_pct = max_dd_pct
        self.stage = stage
        self.price_fn = price_fn
        self.emit = emit
        self.clock = clock
        self.get_limiter = RateLimiter("sim-get")
        self.order_limiter = RateLimiter("sim-order")
        self.positions: Dict[str, dict] = {}     # position id -> open position
        self.closed: Dict[str, dict] = {}
        self.orders: Dict[str, dict] = {}        # working orders
        self.all_orders: Dict[str, dict] = {}
        self.by_idem: Dict[str, dict] = {}
        self._ids = itertools.count(1)
        self.calls: List[tuple] = []
        # test hooks
        self.attach_exits = True
        self.fail_exit_put = False
        self.reject_next: Optional[ApiError] = None
        self.network_fail_next = 0       # create_order raises NetworkError after (or before) landing
        self.network_fail_lands = True   # True: the order was created before the "timeout"

    # ---------------------------------------------------------------- helpers
    def _id(self, p: str) -> str:
        return f"{p}{next(self._ids)}"

    def _unreal(self) -> float:
        tot = 0.0
        for p in self.positions.values():
            px = self.price_fn(p["market_id"]) or p["entry_price"]
            sgn = 1 if p["side"] == "long" else -1
            tot += sgn * p["size"] * (px - p["entry_price"])
        return tot

    def account(self) -> dict:
        eq = self.balance + self._unreal()
        dfl = self.day_start_balance - self.starting_balance * self.daily_loss_pct / 100
        mfl = self.starting_balance * (1 - self.max_dd_pct / 100)
        used = sum(p["size"] * p["entry_price"] / p["leverage"] for p in self.positions.values())
        return {"id": self.account_id, "stage": self.stage, "status": "active",
                "starting_balance": self.starting_balance, "balance": self.balance,
                "risk": {"equity": eq, "daily_loss_floor": dfl, "max_drawdown_floor": mfl,
                         "daily_loss_room": eq - dfl, "max_drawdown_room": eq - mfl,
                         "available_balance": max(0.0, self.balance - used),
                         "requirements": {"daily_loss_pct": self.daily_loss_pct}}}

    def _frame(self, f: dict) -> None:
        f.setdefault("account_id", self.account_id)
        self.emit(("account_frame", f))

    # ---------------------------------------------------------------- reads
    def get_account(self, account_id: str) -> dict:
        self.calls.append(("get_account",))
        return self.account()

    def get_trading_policy(self, account_id: str) -> dict:
        return {"stage": self.stage, "limits": {"max_open_positions": 10, "max_position_value_usd": 5_000_000}}

    def list_positions(self, account_id: str, status: str = "open") -> List[dict]:
        self.calls.append(("list_positions", status))
        src = self.positions if status == "open" else self.closed
        return [dict(p) for p in src.values()]

    def get_position(self, pid: str) -> dict:
        return dict(self.positions.get(pid) or self.closed.get(pid) or {})

    def list_working_orders(self, account_id: str) -> List[dict]:
        return [dict(o) for o in self.orders.values()]

    def find_order_by_client_id(self, cid: str, account_id: Optional[str] = None) -> Optional[dict]:
        for o in self.all_orders.values():
            if o.get("client_order_id") == cid:
                return dict(o)
        return None

    # ---------------------------------------------------------------- writes
    def create_order(self, body: dict, idem_key: str) -> tuple:
        self.calls.append(("create_order", idem_key, body.get("client_order_id")))
        if idem_key in self.by_idem:
            return 200, dict(self.by_idem[idem_key])
        if self.network_fail_next and not self.network_fail_lands:
            self.network_fail_next -= 1
            raise NetworkError("simulated timeout before landing")
        if self.reject_next is not None:
            e, self.reject_next = self.reject_next, None
            raise e
        mid = body["market_id"]
        if any(p["market_id"] == mid for p in self.positions.values()):
            raise ApiError(422, "rule_violation", "sim: would add to an existing position")
        px = self.price_fn(mid) or body.get("expected_price")
        oid = self._id("ord")
        side = "long" if body["side"] == "buy" else "short"
        pos = {"id": self._id("pos"), "account_id": self.account_id, "market_id": mid, "side": side,
               "size": body["size"], "entry_price": px, "leverage": body["leverage"],
               "margin_mode": body["margin_mode"], "status": "open", "opened_at": self.clock() * 1000}
        order = {"id": oid, "client_order_id": body.get("client_order_id"), "market_id": mid, "side": body["side"],
                 "size": body["size"], "type": "market", "status": "filled", "fill_price": px, "reduce_only": False}
        self.positions[pos["id"]] = pos
        self.all_orders[oid] = order
        self.by_idem[idem_key] = order
        self._frame({"type": "order", "event": "filled", "order": dict(order)})
        self._frame({"type": "position", "event": "opened", "position": dict(pos)})
        if self.attach_exits:
            for role, key in (("take_profit", "take_profit_price"), ("stop_loss", "stop_loss_price")):
                if body.get(key):
                    self._place_exit(pos, role, body[key], parent=oid)
        if self.network_fail_next and self.network_fail_lands:
            self.network_fail_next -= 1
            raise NetworkError("simulated timeout after landing")
        return 201, dict(order)

    def _place_exit(self, pos: dict, role: str, price: float, parent: Optional[str] = None) -> dict:
        oid = self._id("ord")
        o = {"id": oid, "market_id": pos["market_id"], "side": "sell" if pos["side"] == "long" else "buy",
             "size": pos["size"], "type": "take_profit" if role == "take_profit" else "stop_market",
             "trigger_price": price, "reduce_only": True, "status": "resting", "bracket_role": role,
             "parent_order_id": parent, "target_position_id": pos["id"]}
        self.orders[oid] = o
        self.all_orders[oid] = o
        self._frame({"type": "order", "event": "created", "order": dict(o)})
        return o

    def put_exit_orders(self, position_id: str, body: dict) -> dict:
        self.calls.append(("put_exit_orders", body))
        if self.fail_exit_put:
            raise ApiError(422, "rule_violation", "sim: exit placement refused")
        pos = self.positions[position_id]
        for op in body["operations"]:
            if op["kind"] == "place":
                self._place_exit(pos, "take_profit" if op["group"] == "tp" else "stop_loss", op["price"])
            elif op["kind"] == "modify":
                self.orders[op["order_id"]]["trigger_price"] = op["price"]
                self._frame({"type": "order", "event": "edited", "order": dict(self.orders[op["order_id"]])})
            elif op["kind"] == "cancel":
                self.orders.pop(op["order_id"], None)
        return dict(pos)

    def close_position(self, position_id: str, idem_key: str, client_order_id: Optional[str] = None) -> dict:
        self.calls.append(("close_position", position_id))
        pos = self.positions.get(position_id)
        if not pos:
            raise ApiError(404, "not_found", "no such open position")
        px = self.price_fn(pos["market_id"]) or pos["entry_price"]
        self._close(pos, px, "user")
        return {"id": self._id("ord"), "status": "filled"}

    def cancel_order(self, order_id: str) -> dict:
        self.orders.pop(order_id, None)
        return {"id": order_id, "canceled": True}

    def cancel_all_orders(self, account_id: str, idem_key: str) -> dict:
        self.calls.append(("cancel_all_orders",))
        n = len(self.orders)
        for oid in list(self.orders):
            o = self.orders.pop(oid)
            self._frame({"type": "order", "event": "canceled", "order": dict(o, status="canceled")})
        return {"status": "completed", "total_count": n, "succeeded_count": n, "failed_count": 0}

    def close_all_positions(self, account_id: str, idem_key: str) -> dict:
        self.calls.append(("close_all_positions",))
        n = len(self.positions)
        for pos in list(self.positions.values()):
            self._close(pos, self.price_fn(pos["market_id"]) or pos["entry_price"], "user")
        return {"status": "completed", "total_count": n, "succeeded_count": n, "failed_count": 0}

    # ---------------------------------------------------------------- engine
    def _close(self, pos: dict, px: float, reason: str) -> None:
        sgn = 1 if pos["side"] == "long" else -1
        pnl = sgn * pos["size"] * (px - pos["entry_price"])
        self.balance += pnl
        self.positions.pop(pos["id"], None)
        for oid in [o for o, v in self.orders.items() if v.get("target_position_id") == pos["id"]]:
            o = self.orders.pop(oid)
            self._frame({"type": "order", "event": "canceled", "order": dict(o, status="canceled")})
        closed = dict(pos, status="closed", exit_price=px, realized_pnl=pnl, close_reason=reason,
                      closed_at=self.clock() * 1000)
        self.closed[pos["id"]] = closed
        self._frame({"type": "position", "event": "closed", "position": dict(closed)})
        log.info("[sim] %s %s closed @ %s (%s) pnl=%.2f balance=%.2f", pos["market_id"], pos["side"], px, reason,
                 pnl, self.balance)

    def on_price(self, market_id: str, px: float) -> None:
        """Trigger TP/SL for that market at the new price."""
        for pos in [p for p in self.positions.values() if p["market_id"] == market_id]:
            for o in [o for o in self.orders.values() if o.get("target_position_id") == pos["id"]]:
                trig = o["trigger_price"]
                long = pos["side"] == "long"
                hit_tp = o["bracket_role"] == "take_profit" and ((px >= trig) if long else (px <= trig))
                hit_sl = o["bracket_role"] == "stop_loss" and ((px <= trig) if long else (px >= trig))
                if hit_tp or hit_sl:
                    self._close(pos, trig, o["bracket_role"])
                    break

    def new_day(self) -> None:
        self.day_start_balance = self.balance
