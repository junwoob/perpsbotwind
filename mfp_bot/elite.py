"""Simulated Elite 5K accounts on the sandbox (owner, 2026-11-30).

Each enabled market gets its own virtual account:
  start 5,000; daily loss 3% = 150 from the virtual start-of-day equity (midnight New York);
  max drawdown 5% = 250 static from 5,000; profit target 10% = 500 (evaluation); exposure cap $200,000.
Virtual equity = start + realized P&L net of fees on that market since the stage began + open P&L - payouts.
Only the bot's own trades on that market count (positions it adopted from before are ignored).

Life cycle per market:
  EVALUATION --(equity >= 5,500)--> flatten -> FUNDED (fresh 5,000, step 0)
  FUNDED --(equity >= 5,050)--> flatten -> virtual payout of (equity - 5,000, min 50) -> wait N min -> resume step 0
  any stage --(equity touches the daily floor or the drawdown floor)--> FAILED (kept until --sim-reset)
  $20 above a floor: daily -> that market waits for New York midnight; drawdown -> waits for --clear-halt.

The engine asks `check()` every tick / price update and carries out the actions it returns
(close that market's position, reset its ladder step).
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Callable, Optional

from . import strategy as S

log = logging.getLogger("mfp.elite")

DEFAULTS = {"enabled": False, "starting_balance": 5000.0, "daily_loss_pct": 3.0, "max_drawdown_pct": 5.0,
            "profit_target_pct": 10.0, "exposure_cap_usd": 200000.0, "base_risk_pct": 0.1,
            "payout_target_usd": 50.0, "payout_min_usd": 50.0, "payout_sim_delay_min": 5.0,
            "summary_every_min": 60.0}

GOLD, GREEN, RED, ORANGE = 0xF1C40F, 0x2ECC71, 0xE74C3C, 0xE67E22


def sim_cfg(cfg: dict) -> dict:
    return dict(DEFAULTS, **(cfg.get("sim_account") or {}))


class EliteSim:
    def __init__(self, cfg: dict, markets, path: Path, clock: Callable[[], float], notify=None,
                 buffer_usd: float = 20.0):
        self.c = sim_cfg(cfg)
        self.path = Path(path)
        self.clock = clock
        self.notify = notify
        self.buffer = float(buffer_usd)
        self.fresh = False
        self.last_close_try = {}
        self.last_summary = 0.0
        self.data = None
        if self.path.exists():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        if not self.data:
            self.fresh = True
            self.data = {"started_at": clock(), "markets": {}}
        for k in markets:
            if k not in self.data["markets"]:
                self.data["markets"][k] = self._new_account(k, stage="evaluation")
        self.save()
        log.info("SIM Elite 5K %s: %s", "started fresh" if self.fresh else "resumed from " + self.path.name,
                 {k: (m["stage"], m["status"]) for k, m in self.data["markets"].items()})

    # ---------------------------------------------------------------- state
    def _new_account(self, key: str, stage: str, keep: Optional[dict] = None) -> dict:
        start = float(self.c["starting_balance"])
        now = self.clock()
        acc = {"stage": stage, "status": "active", "start_balance": start, "realized": 0.0, "fees": 0.0,
               "payouts": 0.0, "sod_equity": start, "day": S.ny_day(now), "until": None, "reason": "",
               "stage_since": now, "wait_until": None, "payout_amount": None}
        stats = (keep or {}).get("stats") or {"trades": 0, "wins": 0, "losses": 0, "losing_streak": 0,
                                               "longest_losing_streak": 0, "max_step": 0, "payouts_total": 0.0,
                                               "payout_count": 0, "evals_passed": 0, "realized_total": 0.0,
                                               "fees_total": 0.0}
        acc["stats"] = stats
        return acc

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def acc(self, key: str) -> dict:
        return self.data["markets"][key]

    def stage(self, key: str) -> str:
        return self.acc(key)["stage"]

    # ---------------------------------------------------------------- maths
    def equity(self, key: str, open_pnl: float = 0.0) -> float:
        a = self.acc(key)
        return a["start_balance"] + a["realized"] - a["fees"] - a["payouts"] + (open_pnl or 0.0)

    def floors(self, key: str) -> tuple:
        a = self.acc(key)
        start = a["start_balance"]
        daily = a["sod_equity"] - start * float(self.c["daily_loss_pct"]) / 100.0
        dd = start * (1.0 - float(self.c["max_drawdown_pct"]) / 100.0)
        return daily, dd

    def rooms(self, key: str, open_pnl: float = 0.0) -> tuple:
        eq = self.equity(key, open_pnl)
        daily, dd = self.floors(key)
        return eq - daily, eq - dd

    def room_for_sizing(self, key: str) -> S.Room:
        d, m = self.rooms(key, 0.0)  # sizing happens with no position open on this market
        return S.Room(self.acc(key)["start_balance"], float(self.c["daily_loss_pct"]), d, m, None)

    def base_risk_usd(self, key: str, pct: Optional[float] = None) -> float:
        """pct overrides the sim's base_risk_pct (the engine passes the funded-stage value)."""
        return self.acc(key)["start_balance"] * float(self.c["base_risk_pct"] if pct is None else pct) / 100.0

    def exposure_cap(self) -> float:
        return float(self.c["exposure_cap_usd"])

    # ---------------------------------------------------------------- gates
    def blocked(self, key: str, now: Optional[float] = None) -> tuple:
        a = self.acc(key)
        st = a["status"]
        if st == "active":
            return False, ""
        if a["stage"] == "failed" or st == "failed":
            return True, f"SIM account FAILED ({a.get('reason')}); --sim-reset to start again"
        names = {"pass_pending": "SIM eval passed, switching to funded",
                 "payout_pending": "SIM payout: going flat",
                 "payout_wait": "SIM payout: waiting for the simulated payout",
                 "daily_stop": "SIM daily-loss stop until New York midnight",
                 "dd_stop": "SIM drawdown stop until restarted with --clear-halt"}
        return True, names.get(st, st)

    # ---------------------------------------------------------------- events from the engine
    def on_entry(self, key: str, step: int) -> None:
        s = self.acc(key)["stats"]
        if step > s["max_step"]:
            s["max_step"] = step
            self.save()

    def on_close(self, key: str, pnl: float, fees: float, counted: bool) -> None:
        if not counted:
            log.info("SIM %s: close of a position opened before the simulation - not counted", key)
            return
        a = self.acc(key)
        a["realized"] += float(pnl)
        a["fees"] += float(fees or 0.0)
        s = a["stats"]
        s["trades"] += 1
        s["realized_total"] += float(pnl)
        s["fees_total"] += float(fees or 0.0)
        if pnl > 0:
            s["wins"] += 1
            s["losing_streak"] = 0
        else:
            s["losses"] += 1
            s["losing_streak"] += 1
            s["longest_losing_streak"] = max(s["longest_losing_streak"], s["losing_streak"])
        self.save()
        log.info("SIM %s [%s] close pnl=%.2f fees=%.2f -> virtual equity %.2f", key, a["stage"], pnl, fees or 0,
                 self.equity(key))

    def clear_dd_stops(self) -> None:
        for k, a in self.data["markets"].items():
            if a["status"] == "dd_stop":
                a["status"], a["reason"] = "active", ""
                log.warning("DECISION SIM %s: drawdown stop cleared (--clear-halt)", k)
        self.save()

    # ---------------------------------------------------------------- the rules
    def check(self, key: str, open_pnl: Optional[float], busy: bool) -> list:
        """Apply the virtual rules for one market. `busy` = a position or entry is open on it.

        Returns actions for the engine: ("close", reason) and/or ("step0", reason).
        """
        if open_pnl is None:
            return []  # no price yet
        now = self.clock()
        a = self.acc(key)
        acts = []
        # New York midnight: new virtual day (start-of-day equity includes open P&L)
        day = S.ny_day(now)
        if day != a["day"]:
            a["day"] = day
            a["sod_equity"] = self.equity(key, open_pnl)
            if a["status"] == "daily_stop":
                a["status"], a["until"], a["reason"] = "active", None, ""
                acts.append(("step0", "SIM daily stop over"))
                log.warning("DECISION SIM %s: New York midnight, daily stop over, step 0", key)
            self.save()
        st = a["status"]
        if a["stage"] == "failed":
            return acts + ([("close", "SIM account failed")] if busy else [])
        eq = self.equity(key, open_pnl)
        dfl, mfl = self.floors(key)
        # breach: touching a floor fails the virtual account
        if eq <= dfl or eq <= mfl:
            which, floor = ("daily loss floor", dfl) if eq <= dfl else ("max drawdown floor", mfl)
            a["stage"], a["status"] = "failed", "failed"
            a["reason"] = f"equity {eq:.2f} touched the {which} {floor:.2f}"
            self.save()
            log.error("DECISION 💥 SIMULATED ACCOUNT FAILED %s: %s", key, a["reason"])
            self._alert("trade", f"💥 SIMULATED ACCOUNT FAILED {key}", RED,
                        [("Market", key), ("Why", a["reason"]), ("Trades", a["stats"]["trades"])])
            return acts + ([("close", "SIM account failed")] if busy else [])
        # stage / payout transitions waiting for the market to be flat
        if st == "pass_pending":
            if busy:
                return acts + [("close", "SIM eval passed")]
            stats = a["stats"]
            stats["evals_passed"] += 1
            self.data["markets"][key] = self._new_account(key, "funded", keep=a)
            self.save()
            log.warning("DECISION SIM %s: now FUNDED with a fresh virtual %.0f, step 0", key,
                        float(self.c["starting_balance"]))
            return acts + [("step0", "SIM funded")]
        if st == "payout_pending":
            if busy:
                return acts + [("close", "SIM payout")]
            amount = max(float(self.c["payout_min_usd"]), eq - a["start_balance"])
            a["payouts"] += amount
            a["stats"]["payouts_total"] += amount
            a["stats"]["payout_count"] += 1
            a["payout_amount"] = amount
            a["status"] = "payout_wait"
            a["wait_until"] = now + float(self.c["payout_sim_delay_min"]) * 60.0
            self.save()
            log.warning("DECISION 💰 PAYOUT READY (simulated) %s: virtual payout $%.2f, equity was %.2f; waiting %s min",
                        key, amount, eq, self.c["payout_sim_delay_min"])
            self._alert("payout", f"💰 PAYOUT READY (simulated) {key}", GOLD,
                        [("Market", key), ("Payout", f"${amount:,.2f}"), ("Equity before", f"${eq:,.2f}"),
                         ("Balance after", f"${self.equity(key):,.2f}"),
                         ("Payouts so far", f"{a['stats']['payout_count']} / ${a['stats']['payouts_total']:,.2f}")])
            return acts
        if st == "payout_wait":
            if now >= float(a["wait_until"] or 0):
                a["status"], a["wait_until"] = "active", None
                self.save()
                log.warning("DECISION 💵 payout received (simulated) %s: resuming at step 0", key)
                self._alert("payout", f"💵 payout received (simulated) {key}", GREEN,
                            [("Market", key), ("Payout", f"${float(a.get('payout_amount') or 0):,.2f}"),
                             ("Balance", f"${self.equity(key):,.2f}")])
                return acts + [("step0", "SIM payout received")]
            return acts + ([("close", "SIM payout wait")] if busy else [])
        if st in ("daily_stop", "dd_stop"):
            return acts + ([("close", "SIM stop")] if busy else [])
        # active: targets
        start = a["start_balance"]
        if a["stage"] == "evaluation" and eq >= start * (1 + float(self.c["profit_target_pct"]) / 100.0):
            a["status"] = "pass_pending"
            self.save()
            log.warning("DECISION 🏆 EVAL PASSED (simulated) %s: equity %.2f; flatten and switch to funded", key, eq)
            self._alert("trade", f"🏆 EVAL PASSED (simulated) {key}", GOLD,
                        [("Market", key), ("Equity", f"${eq:,.2f}"), ("Trades", a["stats"]["trades"]),
                         ("Max step", a["stats"]["max_step"])])
            return acts + self.check(key, open_pnl, busy)
        if a["stage"] == "funded" and eq >= start + float(self.c["payout_target_usd"]):
            a["status"] = "payout_pending"
            self.save()
            log.warning("DECISION SIM %s funded equity %.2f >= %.2f: flatten for the payout", key, eq,
                        start + float(self.c["payout_target_usd"]))
            return acts + self.check(key, open_pnl, busy)
        # the $20 buffer stops
        if eq - mfl <= self.buffer:
            a["status"], a["reason"] = "dd_stop", f"drawdown room {eq - mfl:.2f} <= buffer {self.buffer:.2f}"
            self.save()
            log.error("DECISION SIM %s drawdown stop: %s (until --clear-halt)", key, a["reason"])
            self._alert("trade", f"🛑 SIM drawdown stop {key}", RED, [("Why", a["reason"])])
            return acts + ([("close", "SIM drawdown stop")] if busy else [])
        if eq - dfl <= self.buffer:
            a["status"], a["reason"] = "daily_stop", f"daily room {eq - dfl:.2f} <= buffer {self.buffer:.2f}"
            a["until"] = S.next_ny_midnight(now)
            self.save()
            log.error("DECISION SIM %s daily-loss stop: %s (until New York midnight)", key, a["reason"])
            self._alert("trade", f"🛑 SIM daily-loss stop {key}", RED, [("Why", a["reason"])])
            return acts + ([("close", "SIM daily-loss stop")] if busy else [])
        return acts

    def should_try_close(self, key: str, every: float = 10.0) -> bool:
        now = self.clock()
        if now - self.last_close_try.get(key, -1e18) >= every:
            self.last_close_try[key] = now
            return True
        return False

    # ---------------------------------------------------------------- reporting
    def _alert(self, channel, title, color, fields):
        if self.notify is None:
            return
        try:
            self.notify.send(channel, title, color, [(n, v, True) for n, v in fields])
        except Exception as e:  # noqa: BLE001
            log.warning("SIM alert not sent (%s)", type(e).__name__)

    def status_lines(self, open_pnl: Optional[dict] = None) -> list:
        return status_lines(self.data, open_pnl)

    def maybe_summary(self, open_pnl: dict) -> None:
        now = self.clock()
        if now - self.last_summary >= float(self.c["summary_every_min"]) * 60.0:
            self.last_summary = now
            for line in self.status_lines(open_pnl):
                log.info("SIM summary %s", line)


def status_lines(data: dict, open_pnl: Optional[dict] = None) -> list:
    out = []
    for k, a in data.get("markets", {}).items():
        op = (open_pnl or {}).get(k) or 0.0
        eq = a["start_balance"] + a["realized"] - a["fees"] - a["payouts"] + op
        s = a["stats"]
        out.append(f"{k}: stage={a['stage'].upper()} status={a['status']} equity={eq:.2f} "
                   f"day_pnl={eq - a['sod_equity']:+.2f} payouts={s['payout_count']}/${s['payouts_total']:.2f} "
                   f"trades={s['trades']} wins={s['wins']} losses={s['losses']} "
                   f"longest_losing_streak={s['longest_losing_streak']} max_step={s['max_step']} "
                   f"evals_passed={s['evals_passed']}" + (f" reason={a['reason']}" if a.get("reason") else ""))
    return out
