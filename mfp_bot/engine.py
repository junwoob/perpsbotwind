"""The bot engine: always-in-a-trade loop, martingale ladder, exits check, daily-loss stop.

Single-threaded by design. Streams (market candles, account events) push events into a queue;
the main loop calls `handle(event)` for each and `tick()` once a second. All REST calls are made
from here, one at a time, so there are no races between "position closed" and "open next trade".

Events:
  ("history", key, [candles]) / ("candle", key, candle) / ("feed_status", state, code)
  ("account_frame", frame) / ("stream_status", state, detail)
"""
from __future__ import annotations

import logging
import math
import re
import time
import uuid
from typing import Callable, Dict, List, Optional

from . import strategy as S
from .api import ApiError, AuthError, NetworkError, new_idem_key
from .feed import BarHistory, EmaTracker, interval_ms
from .news import NewsGuard
from .notify import NullNotifier
from .state import StateStore

log = logging.getLogger("mfp.bot")


class FatalStop(Exception):
    """Stop the bot: bad key, account not active, etc."""


class Bot:
    def __init__(self, cfg: dict, api, account_id: str, markets: Dict[str, dict], store: StateStore,
                 news: Optional[NewsGuard] = None, clock: Callable[[], float] = time.time,
                 clear_drawdown_halt: bool = False, dry_run: bool = False, notifier=None, elite=None):
        self.cfg = cfg
        self.api = api
        self.account_id = account_id
        self.markets = markets              # key -> resolved market (market_id, provider, coin, steps, ...)
        self.by_market_id = {m["market_id"]: k for k, m in markets.items()}
        self.store = store
        self.news = news or NewsGuard(False)
        self.clock = clock
        self.dry_run = dry_run
        self.notify = _SafeNotify(notifier or NullNotifier())
        self._weekend_alerted = False
        # trend trackers: self.ema = the base interval (5m); self.ema_ny = the New York session trend (1m) when on
        self.base_interval = str(cfg.get("candle_interval", "5m"))
        ny = self.ny_trend_cfg()
        self.ny_on = bool(ny["enabled"])
        self.ny_interval = str(ny["interval"])
        if self.ny_on and self.ny_interval == self.base_interval:
            log.warning("ny_session_trend interval equals candle_interval (%s): New York trend switch off",
                        self.base_interval)
            self.ny_on = False
        # the openTime grid check (a 1m bar can never move the 5m EMA) is only used with the NY trend on, so
        # "enabled": false is exactly the old behaviour
        self.ema = {k: EmaTracker(cfg["ema_period"], interval_ms(self.base_interval) if self.ny_on else None)
                    for k in markets}
        self.ema_ny = {k: EmaTracker(int(ny["ema_period"]), interval_ms(self.ny_interval)) for k in markets} \
            if self.ny_on else {}
        self._trend_src: Optional[str] = None       # "ny" / "base": last source logged
        self._ny_fallback: Dict[str, bool] = {}     # key -> True while the NY tracker is not usable (logged once)
        self._ny_close_said: Dict[str, bool] = {}   # key -> first 1m bar close logged at INFO
        self._rejected_seen: Dict[str, int] = {}
        # trailing stop (owner 2026-12-01): closed 1m bars per market for its swing points; the 1m candles are
        # subscribed whenever the trail is on, even with the New York trend off (see feed_intervals)
        self.trail_interval = "1m"
        self.bars = {k: BarHistory(60, interval_ms(self.trail_interval)) for k in markets} \
            if self.trail_r() > 0 else {}
        self.trail_retry_at: Dict[str, float] = {}  # key -> not before (throttles a refused trail move)
        if self.trail_r() > 0:
            log.info("trailing stop ON: at +%gR, stop to the newest confirmed %s swing (%d bars each side) "
                     "-/+ %g points; a trailed trade counts as a %s", self.trail_r(), self.trail_interval,
                     self.trail_swing_bars(), self.trail_buffer(),
                     "WIN on the ladder only if it nets >= $%g (else a LOSS)" % self.trail_min_win())
            raw_be = _num_or_zero(cfg.get("breakeven_at_r"))
            if raw_be > 0:
                log.warning("DECISION breakeven_at_r %g is ignored: the trailing stop (trail_at_r %g) takes precedence",
                            raw_be, self.trail_r())
        self.positions: Dict[str, dict] = {}      # key -> server position object (open)
        self.orders: Dict[str, dict] = {}         # order_id -> working order (our account)
        self.blocked_markets: Dict[str, str] = {} # key -> reason (e.g. position on another venue)
        self.account: dict = {}
        self.account_at = 0.0
        self.balance: Optional[float] = None
        self.policy: dict = {}
        self.stream_ok = dry_run
        self.feed_ok = False
        self.last_rest_sync = 0.0
        self.last_flatten_try = 0.0
        self.entry_backoff: Dict[str, float] = {}  # key -> not before (epoch)
        self.backoff_len: Dict[str, float] = {}
        self.exit_checked: Dict[str, bool] = {}
        self.exit_retry_at: Dict[str, float] = {}  # key -> not before (throttles failing exit fixes)
        self.be_retry_at: Dict[str, float] = {}    # key -> not before (throttles a refused breakeven move)
        self.closes = 0                            # closes applied to the ladder so far
        self.account_closes = 0                    # ... of which the last account GET already reflects
        self.recheck_at = 0.0                      # REST re-check of a position the views disagree on
        self.trading_stopped_reason: Optional[str] = None
        self.payout_check_at = 0.0
        self._session_state = None
        self._said: Dict[str, float] = {}          # throttle repeated log lines
        if clear_drawdown_halt and (self.store.data.get("halt") or {}).get("kind") == "drawdown":
            log.warning("DECISION clear the max-drawdown halt (--clear-halt given by the owner)")
            self.store.data["halt"] = None
            self.store.save()
        # simulated Elite 5K accounts (one per market); see elite.py
        self.elite = elite
        if elite is not None:
            elite.notify = self.notify
            if elite.fresh:
                log.warning("DECISION SIM Elite 5K starts fresh: every market at step 0 (old ladder steps dropped)")
                self.store.data["steps"] = {k: 0 for k in markets}
                self.store.data["market_stops"] = {}
                self.store.save()
            if clear_drawdown_halt:
                elite.clear_dd_stops()

    # ================================================================ helpers
    def say(self, tag: str, msg: str, every: float = 60.0, level=logging.INFO) -> None:
        now = self.clock()
        if now - self._said.get(tag, -1e18) >= every:
            self._said[tag] = now
            log.log(level, msg)

    @property
    def halt(self) -> Optional[dict]:
        return self.store.data.get("halt")

    def risk_obj(self) -> dict:
        return self.account.get("risk") or {}

    def starting_balance(self) -> float:
        return float(self.account.get("starting_balance") or self.cfg.get("dry_run_balance", 100000))

    def stage_of(self, key: Optional[str] = None) -> Optional[str]:
        """The stage that sets the ladder: the market's virtual Elite 5K stage when simulating, else the account's."""
        if self.elite is not None and key is not None:
            return self.elite.stage(key)
        return self.account.get("stage")

    def ladder_settings(self, key: Optional[str] = None) -> tuple:
        """(ladder_mode, base_risk_pct). Owner 2026-11-30: evaluation runs the top-level settings (win ladder,
        0.375%); funded runs cfg["funded"] (loss ladder, 0.2% = the most payouts in research E444/E445)."""
        mode, pct = self.cfg.get("ladder_mode", "loss"), float(self.cfg["base_risk_pct"])
        if self.stage_of(key) == "funded":
            f = self.cfg.get("funded") or {}
            mode, pct = f.get("ladder_mode", mode), float(f.get("base_risk_pct", pct))
        return mode, pct

    def base_risk_usd(self, key: Optional[str] = None) -> float:
        if self.cfg.get("base_risk_usd"):
            return float(self.cfg["base_risk_usd"])
        return self.starting_balance() * self.ladder_settings(key)[1] / 100.0

    def daily_loss_pct(self) -> float:
        pct = float(self.cfg["daily_loss_pct"])
        req = (self.risk_obj().get("requirements") or {}).get("daily_loss_pct")
        if req is not None and float(req) < pct:
            self.say("dlpct", f"account daily_loss_pct {req}% is below config {pct}%; using the account's")
            return float(req)
        return pct

    def _price_tracker(self, key: str) -> EmaTracker:
        """The tracker holding the freshest price: the 5m one unless the 1m one was updated later (a tie keeps
        the 5m one). Both come from the same socket, so this only matters if one subscription goes quiet."""
        base = self.ema[key]
        ny = self.ema_ny.get(key)
        if ny is not None and ny.last_price is not None and ny.last_price_at > base.last_price_at:
            return ny
        return base

    def mark(self, key: str) -> Optional[float]:
        return self._price_tracker(key).last_price

    def price_fresh(self, key: str) -> bool:
        t = self._price_tracker(key).last_price_at
        return t > 0 and self.clock() - t <= float(self.cfg["price_stale_sec"])

    # ---------------------------------------------------------------- trend source (owner 2026-12-01)
    def ny_trend_cfg(self) -> dict:
        """Config "ny_session_trend". Missing -> off (old behaviour: 5m EMA all day)."""
        return dict({"enabled": False, "interval": "1m", "ema_period": 21, "start": "09:30", "end": "16:00"},
                    **(self.cfg.get("ny_session_trend") or {}))

    def in_ny_trend_window(self) -> bool:
        if not self.ny_on:
            return False
        ny = self.ny_trend_cfg()
        return S.in_ny_window(self.clock(), ny["start"], ny["end"])

    def trend_label(self, src: str) -> str:
        if src == "ny":
            return f"{self.ny_interval} EMA({int(self.ny_trend_cfg()['ema_period'])})"
        return f"{self.base_interval} EMA({int(self.cfg['ema_period'])})"

    def trend_source(self) -> str:
        """"ny" inside the New York session window (NY trend on), else "base". Logs a DECISION line on a switch."""
        src = "ny" if self.in_ny_trend_window() else "base"
        if src != self._trend_src:
            ny = self.ny_trend_cfg()
            if not self.ny_on:
                pass  # off: always the base EMA, nothing to announce
            elif self._trend_src is None:
                log.info("trend source at start: %s (%s)", self.trend_label(src),
                         f"New York session {ny['start']}-{ny['end']}" if src == "ny" else "outside the New York session")
            else:
                log.warning("DECISION trend source -> %s (%s). New entries only; open positions keep their TP/SL.",
                            self.trend_label(src), f"New York session {ny['start']}-{ny['end']} started"
                            if src == "ny" else f"New York session ended at {ny['end']}")
            self._trend_src = src
        return src

    def trend_tracker(self, key: str) -> tuple:
        """(tracker, source label) that sets the side of a NEW entry on `key`.

        Inside the New York window: the 1m tracker, unless it is not warm or its price is stale (its subscription went
        quiet); then the 5m tracker, logged once per episode."""
        if self.trend_source() != "ny":
            return self.ema[key], self.trend_label("base")
        t = self.ema_ny[key]
        stale = t.last_price_at <= 0 or self.clock() - t.last_price_at > float(self.cfg["price_stale_sec"])
        if t.ready and not stale:
            if self._ny_fallback.pop(key, None):
                log.warning("DECISION %s %s usable again: entry side from it", key, self.trend_label("ny"))
            return t, self.trend_label("ny")
        if not self._ny_fallback.get(key) and self.ema[key].ready:  # (both cold at start-up: nothing to say yet)
            self._ny_fallback[key] = True
            log.warning("DECISION %s %s %s: entry side from the %s instead", key, self.trend_label("ny"),
                        "not warm yet" if not t.ready else "price stale", self.trend_label("base"))
        return self.ema[key], self.trend_label("base") + " (fallback)"

    def trend_side(self, key: str) -> Optional[str]:
        """'long' / 'short' / None for a NEW entry on `key` (see trend_tracker)."""
        return self.trend_tracker(key)[0].direction()

    def leverage(self, key: str) -> float:
        m = self.markets[key]
        return float(min(m.get("leverage", 1), m.get("max_leverage", m.get("leverage", 1))))

    def distance_for(self, key: str, price: float) -> float:
        """Exit distance D in price units: distance_points when set, else distance_pct of the price."""
        m = self.markets[key]
        if m.get("distance_points"):
            return float(m["distance_points"])
        return price * float(m["distance_pct"]) / 100.0

    # ---------------------------------------------------------------- trading hours / payout
    def hours_cfg(self) -> dict:
        return dict({"enabled": True, "break_start": "17:00", "break_end": "18:00", "friday_flatten": "16:55"},
                    **(self.cfg.get("trading_hours") or {}))

    def session(self) -> tuple:
        h = self.hours_cfg()
        if not h.get("enabled", True):
            return "open", ""
        return S.session(self.clock(), h["break_start"], h["break_end"], h["friday_flatten"])

    @property
    def payout_wait(self) -> Optional[dict]:
        return self.store.data.get("payout_wait")

    def is_funded(self) -> bool:
        return self.account.get("stage") == "funded"

    def payout_threshold(self) -> float:
        return self.starting_balance() + float(self.cfg.get("payout_target_usd", 50))

    def equity_estimates(self) -> list:
        """Equity from realized balance + open P&L at feed prices, and the server's (if < 5 s old)."""
        out = []
        if self.balance is not None:
            eq = self.balance
            for key, pos in self.positions.items():
                u = self.unrealized(key, pos)
                if u is None:
                    eq = None
                    break
                eq += u
            if eq is not None:
                out.append(eq)
        srv = self.risk_obj().get("equity")
        if srv is not None and self.clock() - self.account_at <= 5.0:
            out.append(float(srv))
        return out

    def check_payout(self, source: str = "local") -> None:
        """Funded payout cycle: equity >= starting balance + payout_target_usd -> flatten and wait."""
        if not self.is_funded() or self.payout_wait or self.halt:
            return
        thr = self.payout_threshold()
        eqs = self.equity_estimates()
        if eqs and max(eqs) >= thr:
            self.trigger_payout_wait(max(eqs), thr, source)

    def trigger_payout_wait(self, equity: float, thr: float, source: str) -> None:
        target = float(self.cfg.get("payout_target_usd", 50))
        self.store.data["payout_wait"] = {"since": self.clock(), "threshold": thr, "equity": equity,
                                          "flat_balance": None}
        self.store.data["pending"] = {}
        self.store.save()
        log.warning("DECISION PAYOUT READY: request $%s (equity %.2f >= starting balance + %s = %.2f, %s). "
                    "Closing all positions, then cancelling orders; no trading until the payout is deducted.",
                    _money(target), equity, _money(target), thr, source)
        self.flatten("payout target reached")
        self.notify.payout_ready(target, equity, self.balance)
        self.payout_check_at = 0.0

    def _payout_tick(self, now: float) -> None:
        w = self.payout_wait
        if (self.positions or self._has_working()) and now - self.last_flatten_try >= 10:
            self.flatten("payout wait and not flat")
        if now - self.payout_check_at < float(self.cfg.get("payout_check_sec", 60)):
            return
        self.payout_check_at = now
        self.refresh_account(force=True)
        if self.positions or self.balance is None:
            return
        bal = self.balance
        thr = float(w["threshold"])
        if w.get("flat_balance") is None:
            w["flat_balance"] = bal
            self.store.save()
            log.info("payout wait: flat, balance %.2f (resume once it is below %.2f after the payout)", bal, thr)
        need_deduction = bool(self.cfg.get("payout_resume_needs_deduction", True))
        # "deducted": the balance went flat at/above the threshold (any drop below it is the payout), or it fell
        # since it went flat, or it sits more than half the target under the threshold (a close that merely
        # slipped stays just under it; a payout takes the balance back near the starting balance)
        target = float(self.cfg.get("payout_target_usd", 50))
        flat = float(w["flat_balance"])
        deducted = flat >= thr or bal <= flat - 1.0 or bal <= thr - 0.5 * target
        if bal < thr and (deducted or not need_deduction):
            self.store.data["payout_wait"] = None
            self.store.data["steps"] = {k: 0 for k in self.markets}
            self.store.save()
            log.warning("DECISION payout deducted (balance %.2f < %.2f): resuming at step 0", bal, thr)
            self.notify.payout_resumed(bal)
        else:
            self.say("payout_wait", f"PAYOUT READY: waiting for the payout (balance {bal:.2f}, resume below "
                                    f"{thr:.2f})", 1800, logging.WARNING)

    def _notes(self, key: str) -> dict:
        return self.store.data["positions"].setdefault(key, {})

    # ================================================================ start-up reconcile
    def start(self) -> None:
        """Read the server, adopt what is there, never open a second position."""
        self.refresh_account(force=True)
        acct = self.account
        log.info("account %s stage=%s status=%s starting_balance=%s balance=%s", self.account_id,
                 acct.get("stage"), acct.get("status"), acct.get("starting_balance"), acct.get("balance"))
        if acct.get("status") not in (None, "active"):
            raise FatalStop(f"account status is {acct.get('status')}; not trading")
        if self.is_funded():
            log.info("funded payout cycle ON: flatten and wait at equity >= %.2f", self.payout_threshold())
        self.news.enabled = acct.get("stage") == "funded"
        log.info("news guard %s (stage %s)", "ON" if self.news.enabled else "off", acct.get("stage"))
        try:
            self.policy = self.api.get_trading_policy(self.account_id) or {}
            lim = self.policy.get("limits") or {}
            log.info("trading policy: trades/min=%s trades/hour=%s trades/day=%s cooldown_ms=%s max_open=%s "
                     "max_position_value=%s min_notional=%s halt=%s blocked=%s", lim.get("trades_per_minute"),
                     lim.get("trades_per_hour"), lim.get("trades_per_day"), lim.get("order_cooldown_ms"),
                     lim.get("max_open_positions"), lim.get("max_position_value_usd"),
                     lim.get("min_order_notional_usd"), self.policy.get("trading_halt"),
                     self.policy.get("manual_trading_blocked"))
        except (ApiError, NetworkError) as e:
            if isinstance(e, AuthError):
                raise
            log.warning("trading policy unavailable (%s); continuing with config limits", e)
        self.sync_rest(initial=True)
        self._resolve_stored_pending()
        if self.halt:
            log.warning("starting HALTED: %s", self.halt)
            if self.positions:
                self.flatten("restart while halted: positions still open")
        elif self.payout_wait:
            log.warning("starting in PAYOUT WAIT: %s", self.payout_wait)
            if self.positions:
                self.flatten("restart in payout wait: positions still open")

    # ================================================================ account / room
    def refresh_account(self, force: bool = False) -> bool:
        lim = getattr(self.api, "get_limiter", None)
        if not force and lim is not None and lim.wait_time() > 0:
            return False
        try:
            a = self.api.get_account(self.account_id)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            self.say("acct_err", f"account GET failed: {e}", 30, logging.WARNING)
            return False
        self.account = a or {}
        self.account_at = self.clock()
        self.account_closes = self.closes
        if a.get("balance") is not None:
            self.balance = float(a["balance"])
        st = a.get("status")
        if st and st != "active" and not self.trading_stopped_reason:
            self.trading_stopped_reason = f"account status {st}"
            log.error("DECISION stop trading: account status is now %s", st)
            self.notify.error(f"account status is now {st}; the bot stopped trading")
        self.check_stops(source="account GET")
        return True

    def unrealized(self, key: str, pos: dict) -> Optional[float]:
        m = self.mark(key)
        if m is None:
            return None
        sgn = 1.0 if pos["side"] == "long" else -1.0
        return sgn * float(pos["size"]) * (m - float(pos["entry_price"]))

    def local_rooms(self) -> tuple:
        """(daily_loss_room, max_drawdown_room) from realized balance + open P&L at feed prices.

        None if a floor or a mark is unknown.
        """
        r = self.risk_obj()
        dfl, mfl = r.get("daily_loss_floor"), r.get("max_drawdown_floor")
        if self.balance is None:
            return None, None
        eq = self.balance
        for key, pos in self.positions.items():
            u = self.unrealized(key, pos)
            if u is None:
                return None, None
            eq += u
        return (eq - float(dfl) if dfl is not None else None, eq - float(mfl) if mfl is not None else None)

    def current_rooms(self) -> tuple:
        """Most pessimistic of local estimate and last server snapshot (server snapshot only if < 5 s old)."""
        ld, lm = self.local_rooms()
        r = self.risk_obj()
        fresh = self.clock() - self.account_at <= 5.0
        sd = r.get("daily_loss_room") if fresh else None
        sm = r.get("max_drawdown_room") if fresh else None
        d = min([x for x in (ld, sd) if x is not None], default=None)
        m = min([x for x in (lm, sm) if x is not None], default=None)
        if d is None:
            d = r.get("daily_loss_room")
        if m is None:
            m = r.get("max_drawdown_room")
        return d, m

    def check_stops(self, source: str = "local") -> None:
        """Daily-loss stop and max-drawdown stop at the buffer."""
        if self.halt and self.halt.get("kind") == "drawdown":
            return
        buf = float(self.cfg["daily_stop_buffer_usd"])
        d, m = self.current_rooms()
        if m is not None and m <= buf:
            self.trigger_halt("drawdown", f"max_drawdown_room {m:.2f} <= buffer {buf:.2f} ({source})")
            return
        if d is not None and d <= buf and not (self.halt and self.halt.get("kind") == "daily"):
            self.trigger_halt("daily", f"daily_loss_room {d:.2f} <= buffer {buf:.2f} ({source})")
            return
        self.check_payout(source)
        if self.elite is not None:
            self.check_elite()

    def _elite_open_pnl(self, key: str) -> Optional[float]:
        pos = self.positions.get(key)
        if not pos:
            return 0.0
        notes = self.store.data["positions"].get(key) or {}
        if notes.get("adopted"):
            return 0.0  # not the bot's own trade: not part of the virtual account
        return self.unrealized(key, pos)

    def check_elite(self) -> None:
        """Virtual Elite 5K rules per market: breach, eval pass, payout cycle, $20 buffer stops."""
        for key in self.markets:
            busy = key in self.positions or key in self.store.data["pending"]
            for act, why in self.elite.check(key, self._elite_open_pnl(key), busy):
                if act == "step0":
                    self.store.data["steps"][key] = 0
                    self.store.save()
                elif act == "close" and key in self.positions and self.elite.should_try_close(key):
                    self.close_position(key, why)
                elif act == "close" and key in self.store.data["pending"]:
                    pass  # the entry in flight becomes a position and is closed on the next check

    def trigger_halt(self, kind: str, reason: str) -> None:
        now = self.clock()
        until = S.next_ny_midnight(now) if kind == "daily" else None
        self.store.data["halt"] = {"kind": kind, "since": now, "until": until, "reason": reason}
        self.store.data["pending"] = {}
        self.store.save()
        if kind == "daily":
            log.error("DECISION DAILY-LOSS STOP: %s. Cancel all orders, close all positions, no trading until "
                      "%s New York midnight.", reason, S.ny_day(until))
        else:
            log.error("DECISION MAX-DRAWDOWN STOP: %s. Cancel all orders, close all positions, halted until the "
                      "owner restarts with --clear-halt.", reason)
        self.notify.daily_stop(kind, reason, f"{S.ny_day(until)} 00:00 New York" if until else
                               "only after the owner restarts with --clear-halt")
        self.flatten(reason)

    def flatten(self, reason: str) -> bool:
        self.last_flatten_try = self.clock()
        ok = True
        # Close FIRST (owner safety, 2026-11-29): positions keep their stop-losses until they are closed; leftover
        # TP/SL orders are cancelled afterwards.
        try:
            res = self.api.close_all_positions(self.account_id, new_idem_key())
            log.info("close-all-positions: %s/%s submitted, %s failed (%s)", res.get("succeeded_count"),
                     res.get("total_count"), res.get("failed_count"), reason)
            if res.get("failed_count"):
                ok = False
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            ok = False
            log.error("close-all-positions failed: %s (will retry)", e)
        try:
            res = self.api.cancel_all_orders(self.account_id, new_idem_key())
            log.info("cancel-all-orders: %s/%s canceled", res.get("succeeded_count"), res.get("total_count"))
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            ok = False
            log.error("cancel-all-orders failed: %s (will retry)", e)
        if not self.stream_ok:
            self.sync_rest()
        return ok

    def other_risk(self, key: str) -> float:
        slip = float(self.cfg["slippage_allowance_pct"])
        total = 0.0
        for k, pos in self.positions.items():
            if k == key:
                continue
            mark = self.mark(k) or float(pos["entry_price"])
            sl = self._notes(k).get("sl") or self._exit_price(k, "sl")
            fallback = self._notes(k).get("distance") or self.distance_for(k, float(pos["entry_price"]))
            total += S.position_stop_risk(pos["side"], float(pos["size"]), mark, sl, fallback, slip)
        # entries in flight (sent, filled or not, but not yet seen as a position) count in full
        for k, pend in self.store.data["pending"].items():
            if k != key and k not in self.positions:
                total += float(pend.get("risk_usd", 0)) + float(pend.get("notional", 0)) * slip / 100.0
        return total

    def _local_caps(self, key: str) -> tuple:
        """(available margin, max notional) for a new position on `key`.

        The server's available_balance comes from the last account GET and may predate the other
        market's newest position or an entry in flight, so a local figure (balance minus every open /
        pending position's margin) is used when it is lower. The account's maximum_total_notional_usd
        (trading policy) is shared by all positions, so the others' notional is taken off it.
        """
        avail = self.risk_obj().get("available_balance")
        used, other_notional = 0.0, 0.0
        for k, pos in self.positions.items():
            if k == key:
                continue
            n = float(pos["size"]) * float(pos["entry_price"])
            other_notional += n
            used += n / float(pos.get("leverage") or self.leverage(k))
        for k, pend in self.store.data["pending"].items():
            if k != key and k not in self.positions:
                n = float(pend.get("notional", 0))
                other_notional += n
                used += n / self.leverage(k)
        if self.balance is not None:
            local = max(0.0, self.balance - used)
            avail = local if avail is None else min(float(avail), local)
        max_val = (self.policy.get("limits") or {}).get("max_position_value_usd")
        total = self.policy.get("maximum_total_notional_usd")
        if total:
            left = max(0.01, float(total) - other_notional)  # 0 would read as "no limit"
            max_val = left if not max_val else min(float(max_val), left)
        return avail, max_val

    # ================================================================ events
    def handle(self, ev: tuple) -> None:
        kind = ev[0]
        if kind == "history":
            key, candles = ev[1], ev[2]
            iv = ev[3] if len(ev) > 3 else self.base_interval  # (older 3-tuple events = the base interval)
            routed = self._trackers_for(key, iv)
            bh = self._bars_for(key, iv)
            if bh is not None:
                bh.warm(candles)
                lb = bh.bars[-1] if bh.bars else {}
                log.info("%s %s bar history for the trailing stop: %d closed bars (last: high=%s low=%s)", key, iv,
                         len(bh.bars), lb.get("h"), lb.get("l"))
            if not routed and bh is None:
                self.say("hist_iv" + str(iv), f"{key}: ignoring {iv} candle history (no tracker for that interval)",
                         300, logging.WARNING)
            for src, tr in routed:
                tr.warm(candles, self.clock())
                log.info("%s %s EMA(%d) warmed from %d candles: ema=%s last_close=%s direction=%s", key, iv,
                         tr.period, len(candles), _f(tr.ema), tr.last_close, tr.direction())
                self._note_rejected(key, iv, tr)
        elif kind == "candle":
            key, c = ev[1], ev[2]
            iv = ev[3] if len(ev) > 3 else self.base_interval
            routed = self._trackers_for(key, iv)
            bh = self._bars_for(key, iv)
            if bh is not None:
                bh.update(c)
            if bh is not None and bh.missing_hl:
                self.say("hl_" + key, f"{key}: {iv} candles without high/low fields ({bh.missing_hl}); the trailing "
                                      "stop's swings use closes", 3600, logging.WARNING)
            if not routed and bh is None:
                self.say("cdl_iv" + str(iv), f"{key}: ignoring {iv} candles (no tracker for that interval)",
                         300, logging.WARNING)
            for src, tr in routed:
                if tr.update(c, self.clock()):
                    if src == "base":
                        log.info("%s %s bar closed: close=%s ema=%s direction=%s", key, iv, tr.last_close,
                                 _f(tr.ema), tr.direction())
                    else:
                        # 1m closes at DEBUG (5x the 5m lines); the first one per market at INFO to show it flows
                        lvl = logging.DEBUG if self._ny_close_said.get(key) else logging.INFO
                        self._ny_close_said[key] = True
                        log.log(lvl, "%s %s bar closed: close=%s ema=%s direction=%s%s", key, iv, tr.last_close,
                                _f(tr.ema), tr.direction(),
                                "" if lvl == logging.DEBUG else " (further 1m closes at DEBUG)")
                self._note_rejected(key, iv, tr)
            if self.positions:
                self.check_stops()
        elif kind == "feed_status":
            self.feed_ok = ev[1] == "connected"
            log.info("market feed %s", ev[1])
        elif kind == "stream_status":
            was = self.stream_ok
            self.stream_ok = ev[1] == "connected" or self.dry_run
            if ev[1] == "fatal":
                raise FatalStop(f"account stream refused the key ({ev[2]})")
            if was and not self.stream_ok:
                log.warning("account stream down: REST fallback every %ss", self.cfg["rest_fallback_sec"])
        elif kind == "account_frame":
            self.on_frame(ev[1])

    def _trackers_for(self, key: str, iv: str) -> list:
        """[(source, tracker)] a candle of interval `iv` on `key` feeds: the 5m tracker for 5m candles, the 1m
        tracker for 1m candles, nothing else. A candle never feeds both."""
        if iv == self.base_interval:
            return [("base", self.ema[key])]
        if self.ny_on and iv == self.ny_interval:
            return [("ny", self.ema_ny[key])]
        return []

    def _bars_for(self, key: str, iv: str) -> Optional[BarHistory]:
        """The trailing stop's 1m bar history a candle of interval `iv` on `key` feeds (None: not that interval, or
        the trail is off). Same routing as the EMA trackers: the interval of the request / subscription it came on."""
        if iv == self.trail_interval:
            return self.bars.get(key)
        return None

    def feed_intervals(self) -> list:
        """Candle intervals to subscribe: the base (5m) always; 1m when the New York trend OR the trailing stop is on."""
        ivs = [self.base_interval]
        if self.ny_on:
            ivs.append(self.ny_interval)
        if self.trail_r() > 0:
            ivs.append(self.trail_interval)
        return list(dict.fromkeys(ivs))

    def _note_rejected(self, key: str, iv: str, tr: EmaTracker) -> None:
        tag = f"{key}|{iv}"
        if tr.rejected > self._rejected_seen.get(tag, 0):
            self._rejected_seen[tag] = tr.rejected
            self.say("rej" + tag, f"{key}: refused {tr.rejected} candle(s) off the {iv} grid on the {iv} EMA "
                                  "(wrong interval?)", 300, logging.WARNING)

    def on_frame(self, f: dict) -> None:
        t = f.get("type")
        if t in ("heartbeat", "hello", "pong", "notice", "snapshot_end"):
            if t == "snapshot_end":
                self.stream_ok = True
            return
        if t == "snapshot":
            acct = f.get("account") or {}
            if (f.get("account_id") or acct.get("id")) != self.account_id:
                return
            if acct.get("balance") is not None:
                self.balance = float(acct["balance"])
            orders = f.get("orders", f.get("working_orders", [])) or []
            positions = f.get("positions", f.get("open_positions", [])) or []
            self.orders = {o["id"]: o for o in orders}
            self._replace_positions(positions, source="stream snapshot")
            return
        if f.get("account_id") and f.get("account_id") != self.account_id:
            return
        ev = f.get("event")
        if t == "account":
            a = f.get("account") or {}
            if a.get("balance") is not None:
                self.balance = float(a["balance"])
            if a.get("status") and a.get("status") != "active" and not self.trading_stopped_reason:
                self.trading_stopped_reason = f"account status {a.get('status')}"
                log.error("DECISION stop trading: account status is now %s", a.get("status"))
                self.notify.error(f"account status is now {a.get('status')}; the bot stopped trading")
            if self.positions:
                self.check_stops("account event")
        elif t == "order":
            self.on_order(ev, f.get("order") or {})
        elif t == "fill":
            fl = f.get("fill") or {}
            log.info("fill %s %s %s @ %s pnl=%s fee=%s -> %s %s", fl.get("symbol"), fl.get("side"), fl.get("size"),
                     fl.get("price"), fl.get("realized_pnl"), fl.get("fee"), fl.get("position_side_after"),
                     fl.get("position_size_after"))
        elif t == "position":
            pos = f.get("position") or {}
            key = self.by_market_id.get(pos.get("market_id"))
            if key is None:
                return
            # match by position id: replayed / out-of-order events of an older position must never
            # replace or remove the position that is open now (that would allow a second entry)
            cur = self.positions.get(key)
            if ev in ("opened", "changed") and pos.get("status", "open") == "open":
                if pos.get("id") in self.store.data["processed_closed"]:
                    return  # stale event of a position already closed
                new = cur is None or cur.get("id") != pos.get("id")
                if cur is not None and new:
                    self.positions.pop(key, None)
                    self.on_position_closed(key, cur, need_lookup=True, enter=False)
                self.positions[key] = pos
                if new:
                    self.on_position_opened(key, pos)
            elif ev == "closed" or pos.get("status") == "closed":
                if cur is None or cur.get("id") == pos.get("id"):
                    self.positions.pop(key, None)
                    self.on_position_closed(key, pos)
                else:
                    self.on_position_closed(key, pos, enter=False)  # an older position; keep the open one

    def on_order(self, ev: str, o: dict) -> None:
        oid = o.get("id")
        if not oid:
            return
        if ev in ("filled", "canceled", "rejected", "expired") or o.get("status") in ("filled", "canceled",
                                                                                     "rejected", "expired"):
            self.orders.pop(oid, None)
        else:
            self.orders[oid] = o
        key = self.by_market_id.get(o.get("market_id"))
        if key is None:
            return
        pend = self.store.data["pending"].get(key)
        if pend and o.get("client_order_id") == pend.get("client_order_id"):
            pend["order_id"] = oid
            if ev == "filled" or o.get("status") == "filled":
                pend["fill_price"] = o.get("fill_price")
                log.info("%s entry filled %s %s @ %s (client_order_id %s)", key, o.get("side"), o.get("size"),
                         o.get("fill_price"), pend["client_order_id"])
                self.store.save()
            elif ev in ("rejected", "canceled", "expired") or o.get("status") in ("rejected", "canceled", "expired"):
                log.warning("DECISION %s entry %s: %s %s - will retry after backoff", key, ev,
                            o.get("reject_reason") or o.get("cancel_reason") or "", o.get("reject_rule_id") or "")
                self.store.data["pending"].pop(key, None)
                self.store.save()
                self._backoff(key, f"{o.get('reject_reason') or ''} {o.get('reject_rule_id') or ''}")
        if o.get("bracket_role") and ev == "created":
            log.info("%s exit placed: %s %s trigger=%s size=%s", key, o.get("bracket_role"), o.get("type"),
                     o.get("trigger_price"), o.get("size"))

    # ================================================================ positions
    def _replace_positions(self, rows: List[dict], source: str) -> None:
        """Replace open positions with a full server view; detect closes and opens."""
        seen = {}
        self.blocked_markets = {}
        for p in rows:
            key = self.by_market_id.get(p.get("market_id"))
            if key is None:
                for k, m in self.markets.items():
                    if p.get("symbol") == m.get("symbol") or p.get("coin") == m.get("coin"):
                        self.blocked_markets[k] = f"position on another venue {p.get('market_id')}"
                        self.say("blk" + k, f"{k}: open position on another venue ({p.get('market_id')}); "
                                            "not trading this market until it is closed", 300, logging.WARNING)
                continue
            if p.get("status", "open") != "open":
                continue
            if key in seen:
                log.error("%s: more than one open position on the server (%s)", key, source)
            seen[key] = p
        closed_keys = []
        for key in list(self.positions):
            if key not in seen or seen[key].get("id") != self.positions[key].get("id"):
                old = self.positions.pop(key)
                if self.on_position_closed(key, old, need_lookup=True, enter=False):
                    closed_keys.append(key)
                elif key not in seen:
                    self.positions[key] = old  # the server still has it open: the view was incomplete
        # trades that closed while we were away (we hold notes but that position is gone)
        for key, notes in list(self.store.data["positions"].items()):
            pid = notes.get("position_id")
            if pid and (key not in seen or seen[key].get("id") != pid):
                if key in self.positions and self.positions[key].get("id") == pid:
                    continue  # just restored above: still open
                still = self._apply_missed_close(key, notes)
                if still is None:
                    closed_keys.append(key)
                elif key not in seen:
                    self.positions[key] = still
        for key, p in seen.items():
            new = key not in self.positions or self.positions[key].get("id") != p.get("id")
            self.positions[key] = p
            if new:
                self.on_position_opened(key, p, adopted=(source != "stream event"))
        if not self.halt:
            for key in dict.fromkeys(closed_keys):
                if key not in self.positions:
                    self.try_entry(key, reason="previous trade closed")

    def on_position_opened(self, key: str, pos: dict, adopted: bool = False) -> None:
        notes = self._notes(key)
        pend = self.store.data["pending"].pop(key, None)
        if notes.get("position_id") != pos.get("id"):
            entry = float(pos["entry_price"])
            dist = (pend or {}).get("distance") or self.distance_for(key, entry)
            notes.clear()
            notes.update({"position_id": pos.get("id"), "side": pos["side"], "entry": entry, "distance": dist,
                          "size": float(pos.get("size") or 0.0),
                          "step": self.store.step(key), "opened_seen": self.clock(), "adopted": adopted and not pend})
            tp, sl = S.exit_prices(pos["side"], entry, dist)
            notes.update({"want_tp": tp, "want_sl": sl})
        self.store.save()
        self.exit_checked[key] = False
        log.info("%s position %s: %s %s @ %s step=%s D=%s want TP=%s SL=%s", key,
                 "ADOPTED" if notes.get("adopted") else "opened", pos["side"], pos["size"], pos["entry_price"],
                 notes["step"], _f(notes["distance"]), _f(notes["want_tp"]), _f(notes["want_sl"]))

    def on_position_closed(self, key: str, pos: dict, need_lookup: bool = False, enter: bool = True) -> bool:
        """Apply a close to the ladder. Returns False (nothing applied) if an inferred close turns out
        to be a position the server still reports open."""
        pid = pos.get("id")
        if pid in self.store.data["processed_closed"]:
            return True
        pnl = pos.get("realized_pnl")
        if (pnl is None or need_lookup) and pid:
            info = self._closed_position_info(pid)
            if info and need_lookup and info.get("status") == "open":
                log.error("%s position %s missing from the server view but GET says it is still open; "
                          "keeping it (no new entry)", key, pid)
                self.recheck_at = self.clock() + 30.0
                return False
            if info:
                pos = info
                pnl = info.get("realized_pnl")
        if pnl is None:
            log.error("%s position %s closed but realized P&L unknown; treating as a loss (step +1)", key, pid)
            pnl = 0.0
        self._apply_close(key, pid, float(pnl), pos.get("close_reason"), pos)
        if enter and not self.halt:
            self.try_entry(key, reason="previous trade closed")
        return True

    def _apply_close(self, key: str, pid: str, pnl: float, reason, pos: Optional[dict] = None) -> None:
        if self.elite is not None:
            notes = self.store.data["positions"].get(key) or {}
            counted = bool(notes) and not notes.get("adopted") and \
                float(notes.get("opened_seen", 0)) >= float(self.elite.data["started_at"]) - 5.0
            self.elite.on_close(key, pnl, float((pos or {}).get("fees") or 0.0), counted)
        self.closes += 1  # the account balance seen so far predates this P&L
        old = self.store.step(key)
        mode = self.ladder_settings(key)[0]
        # breakeven stop (owner 2026-12-01): a trade whose stop went to breakeven and then closed near $0 is a
        # scratch that leaves the step UNCHANGED (both ladder modes, evaluation and funded). The stop sits at
        # entry + both fees, and the server's realized P&L includes only the exit fee, so a breakeven exit reports
        # about +1 entry fee: "near $0" = at most breakeven_scratch_max_r x R (default 0.1R; R = size x D).
        # Only this position's own notes count (a late close of an older position must not use the open one's flag).
        cur_notes = self.store.data["positions"].get(key) or {}
        own = cur_notes.get("position_id") == pid
        # trailing stop (owner 2026-12-02): a position whose trail was active is a WIN only if it made >= $1
        # (trail_min_win_usd, net of the entry fee estimate); breakeven or a loss is a LOSS. Precedence over breakeven.
        trailed = own and bool(cur_notes.get("trail_on"))
        net = pnl - self._entry_fee_est(key, cur_notes)
        trail_win = trailed and net >= self.trail_min_win()
        trail_loss = trailed and not trail_win
        be_moved = bool(cur_notes.get("be_moved")) and own and not trailed
        be_scratch = be_moved and pnl <= self._be_scratch_tolerance(key, cur_notes)
        if trail_win:
            new = S.ladder_after_close(old, max(pnl, 1.0), mode, int(self.cfg.get("win_ladder_max_step", 2)))
        elif trail_loss:
            new = S.ladder_after_close(old, -1.0, mode, int(self.cfg.get("win_ladder_max_step", 2)))
        elif be_scratch:
            # owner 2026-12-01 (later): "if we hit breakeven on a trade, it should reset to 1x" ->
            # config "breakeven_scratch_step": "reset" (step 0) | "unchanged" (keep the step)
            new = 0 if self.cfg.get("breakeven_scratch_step", "reset") == "reset" else old
        else:
            new = S.ladder_after_close(old, pnl, mode, int(self.cfg.get("win_ladder_max_step", 2)))
        self.store.data["processed_closed"].append(pid)
        self.store.data["steps"][key] = new
        if cur_notes.get("position_id") in (None, pid):
            # (a late close of an older position must not wipe the open position's notes / exit check)
            self.store.data["positions"].pop(key, None)
            self.exit_checked.pop(key, None)
            self.be_retry_at.pop(key, None)
            self.trail_retry_at.pop(key, None)
        self.store.save()
        if trailed:
            log.info("DECISION %s position %s closed (%s) realized_pnl=%.2f net~%.2f -> TRAIL exit: counted as %s "
                     "(win needs >= $%g), step %d -> %d", key, pid, reason, pnl, net, "WIN" if trail_win else "LOSS",
                     self.trail_min_win(), old, new)
        elif be_scratch:
            log.info("DECISION %s position %s closed (%s) realized_pnl=%.2f -> BREAKEVEN scratch: step %s (%d -> %d)",
                     key, pid, reason, pnl, "reset to 1x" if new != old or new == 0 else "unchanged", old, new)
        else:
            log.info("DECISION %s position %s closed (%s) realized_pnl=%.2f -> %s, step %d -> %d", key, pid, reason,
                     pnl, ("WIN" if pnl > 0 else "LOSS/scratch") + (" climb" if new > old else " reset"), old, new)
        if trailed and "stop" in str(reason or "").lower():
            reason = "trail" if trail_win else "trail_loss"   # the (trailed) stop-loss closed it
        elif be_scratch or (be_moved and "stop" in str(reason or "").lower()):
            reason = "breakeven"
        try:
            pos = pos or {}
            eqs = self.equity_estimates()
            equity = eqs[0] if eqs else self.balance  # last seen; may predate this close by a moment
            self.notify.close(key, pos.get("side"), pos.get("entry_price", pos.get("entry")), pos.get("exit_price"),
                              pnl, pos.get("fees"), new, equity, reason or "")
        except Exception as e:  # noqa: BLE001  an alert must never break the ladder
            log.warning("close alert not sent (%s)", type(e).__name__)

    def _apply_missed_close(self, key: str, notes: dict) -> Optional[dict]:
        """Returns None when the close was applied, or the position if the server says it is still open."""
        pid = notes["position_id"]
        if pid in self.store.data["processed_closed"]:
            self.store.data["positions"].pop(key, None)
            self.store.save()
            return None
        info = self._closed_position_info(pid)
        if info and info.get("status") == "open":
            log.error("%s position %s missing from the server view but GET says it is still open; keeping it",
                      key, pid)
            self.recheck_at = self.clock() + 30.0
            return info
        pnl = (info or {}).get("realized_pnl")
        if pnl is None:
            log.error("%s position %s closed while the bot was off; P&L unknown, treating as a loss", key, pid)
            pnl = 0.0
        self._apply_close(key, pid, float(pnl), (info or {}).get("close_reason", "while offline"), info or notes)

    def _closed_position_info(self, pid: str) -> Optional[dict]:
        try:
            getp = getattr(self.api, "get_position", None)
            if getp:
                return getp(pid)
            for p in self.api.list_positions(self.account_id, status="closed"):
                if p.get("id") == pid:
                    return p
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            log.warning("closed position %s lookup failed: %s", pid, e)
        return None

    def sync_rest(self, initial: bool = False) -> None:
        """Full REST view of positions and working orders (start-up and stream-down fallback)."""
        try:
            positions = self.api.list_positions(self.account_id, status="open")
            orders = self.api.list_working_orders(self.account_id)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            log.warning("REST sync failed: %s", e)
            return
        self.last_rest_sync = self.clock()
        self.orders = {o["id"]: o for o in orders}
        self._replace_positions(positions, source="REST start-up" if initial else "REST fallback")

    def _resolve_stored_pending(self) -> None:
        for key, pend in list(self.store.data["pending"].items()):
            if key in self.positions:
                self.store.data["pending"].pop(key, None)
                continue
            self._resolve_pending(key, pend)
        self.store.save()

    def _resolve_pending(self, key: str, pend: dict) -> None:
        """Entry outcome unknown: look it up by client_order_id before doing anything else."""
        try:
            o = self.api.find_order_by_client_id(pend["client_order_id"], self.account_id)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            log.warning("%s pending entry lookup failed: %s", key, e)
            return
        st = (o or {}).get("status")
        if o is None:
            blocked = self._entries_blocked(key)
            if blocked:
                # never landed, and entries are not allowed now (break, weekend, halt, payout wait, news):
                # re-sending it would open a trade there
                log.warning("DECISION %s pending entry %s never reached the server; dropping it (%s)", key,
                            pend["client_order_id"], blocked)
                self.store.data["pending"].pop(key, None)
                self.store.save()
                return
            if self.clock() - float(pend.get("sent_at", 0)) > 60.0:
                # never landed and old (e.g. found at a restart): its size, room check and TP/SL prices
                # are stale, so drop it and let a fresh entry be planned
                log.warning("DECISION %s pending entry %s never reached the server and is %.0fs old; dropping it "
                            "(a fresh entry will be sized now)", key, pend["client_order_id"],
                            self.clock() - float(pend.get("sent_at", 0)))
                self.store.data["pending"].pop(key, None)
                self.store.save()
                return
            # the request never landed: the same idempotency key is safe to resend
            log.warning("%s pending entry %s not found on the server; re-sending with the same Idempotency-Key",
                        key, pend["client_order_id"])
            self._send_entry(key, pend)
            return
        if st in ("pending", "resting"):
            pend["checked"] = self.clock()
            return
        if st == "filled":
            log.info("%s pending entry %s is filled; syncing positions", key, pend["client_order_id"])
            pend["fill_price"] = o.get("fill_price")
            self.store.save()
            self.sync_rest()
            if key not in self.positions:
                self.store.data["pending"].pop(key, None)  # filled and already closed
                self.store.save()
            return
        log.warning("DECISION %s pending entry %s ended %s (%s)", key, pend["client_order_id"], st,
                    o.get("reject_reason") or o.get("cancel_reason") or "")
        self.store.data["pending"].pop(key, None)
        self.store.save()
        self._backoff(key, f"{o.get('reject_reason') or ''} {o.get('reject_rule_id') or ''}")

    # ================================================================ exits
    def _exit_orders(self, key: str) -> dict:
        mid = self.markets[key]["market_id"]
        out = {}
        for o in self.orders.values():
            if o.get("market_id") != mid or not o.get("reduce_only", True):
                continue
            role = o.get("bracket_role")
            if not role:
                if o.get("type") in ("take_profit", "take_market", "take_limit"):
                    role = "take_profit"
                elif o.get("type") in ("stop_market", "stop_limit"):
                    role = "stop_loss"
            if role == "take_profit":
                out["tp"] = o
            elif role == "stop_loss":
                out["sl"] = o
        return out

    def _exit_price(self, key: str, leg: str) -> Optional[float]:
        o = self._exit_orders(key).get(leg)
        return float(o["trigger_price"]) if o and o.get("trigger_price") else None

    def verify_exits(self, key: str) -> None:
        """Make sure an open position has both TP and SL at D from the fill; else place them or close."""
        pos = self.positions.get(key)
        if not pos:
            return
        notes = self._notes(key)
        if not self.stream_ok:
            self.sync_rest()
            pos = self.positions.get(key)
            if not pos:
                return
        ex = self._exit_orders(key)
        # a stop already at/beyond the entry (moved before a restart whose state save was lost) counts as moved,
        # so the re-centre below never drags it back to entry - D
        self._be_sync_from_server(key, pos, notes, ex)
        # same for a trailed stop (trailing stop, owner 2026-12-01)
        self._trail_sync_from_server(key, pos, notes, ex)
        size = float(pos["size"])
        want_tp, want_sl, dist = notes.get("want_tp"), notes.get("want_sl"), notes.get("distance")
        tol = float(self.cfg["recenter_tolerance_frac"]) * dist
        ops, expected = [], []
        for leg, want in (("tp", want_tp), ("sl", want_sl)):
            o = ex.get(leg)
            if o:
                expected.append({"order_id": o["id"], "execution_type": "market",
                                 "price": float(o.get("trigger_price")), "size": float(o.get("size"))})
                if abs(float(o.get("trigger_price")) - want) > tol and not notes.get("adopted"):
                    if leg == "sl" and (notes.get("be_moved") or notes.get("trail_on")) and \
                            _worse_stop(pos["side"], want, float(o.get("trigger_price"))):
                        continue  # never move a breakeven / trailed stop to a worse price
                    if leg == "sl" and notes.get("trail_on"):
                        m = self.mark(key)
                        if m is not None and ((want >= m) if pos["side"] == "long" else (want <= m)):
                            continue  # never put a trailed stop on the wrong side of the price
                    ops.append({"kind": "modify", "order_id": o["id"], "price": _r(want)})
        missing = [leg for leg in ("tp", "sl") if leg not in ex]
        if not missing and not ops:
            self.exit_checked[key] = True
            notes["sl"] = float(ex["sl"]["trigger_price"])
            notes["exits_verified"] = True
            self.store.save()
            log.info("%s exits OK: TP=%s SL=%s", key, ex["tp"].get("trigger_price"), ex["sl"].get("trigger_price"))
            return
        mark = self.mark(key) or float(pos["entry_price"])
        if missing:
            log.warning("DECISION %s position has no %s: placing it", key, "/".join(missing).upper())
            # a missing leg whose level the price already crossed cannot be placed: close instead
            for leg in missing:
                want = want_tp if leg == "tp" else want_sl
                crossed = (mark >= want) if (leg == "tp") == (pos["side"] == "long") else (mark <= want)
                if crossed:
                    log.error("DECISION %s %s level %s already crossed (mark %s): closing the position", key,
                              leg.upper(), _f(want), mark)
                    self.close_position(key, "exit level already crossed")
                    return
            base = len(ops)
            for i, leg in enumerate(missing):
                op = {"kind": "place", "group": leg, "execution_type": "market",
                      "price": _r(want_tp if leg == "tp" else want_sl), "size": size}
                if len(missing) == 2:
                    op["oco_pair_with_operation_index"] = base + (1 - i)
                ops.append(op)
        else:
            log.info("DECISION %s re-centre exits on the fill %s: TP->%s SL->%s", key, pos["entry_price"],
                     _f(want_tp), _f(want_sl))
        body = {"expected_position_size": size, "expected_orders": expected, "operations": ops}
        try:
            self.api.put_exit_orders(pos["id"], body)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            if missing:
                log.error("DECISION %s placing exits failed (%s): closing the position", key, e)
                self.close_position(key, "could not place exits")
            else:
                log.warning("%s re-centre failed (%s); keeping the attached exits", key, e)
                self.exit_checked[key] = True
            return
        if self.dry_run or not self.stream_ok:
            self.sync_rest()
        self.exit_checked[key] = True
        sl_sent = "sl" in missing or any(op.get("order_id") == (ex.get("sl") or {}).get("id") for op in ops)
        # (a breakeven / trailed stop the guard above kept stays the stop of record)
        notes["sl"] = want_sl if sl_sent or not ex.get("sl") else float(ex["sl"]["trigger_price"])
        notes["exits_verified"] = True
        self.store.save()

    # ---------------------------------------------------------------- breakeven stop (owner 2026-12-01)
    def breakeven_r(self) -> float:
        """Config "breakeven_at_r" (0.5 = move the stop to the entry once the trade is up 0.5 x D); null/0 = off.
        Off whenever the trailing stop is on (owner 2026-12-01: the trail takes precedence)."""
        if self.trail_r() > 0:
            return 0.0
        return _num_or_zero(self.cfg.get("breakeven_at_r"))

    # ---------------------------------------------------------------- trailing stop config (owner 2026-12-01)
    def trail_r(self) -> float:
        """Config "trail_at_r" (0.5 = the trail starts once the trade is up 0.5 x D); null/0/missing = off."""
        return _num_or_zero(self.cfg.get("trail_at_r"))

    def trail_swing_bars(self) -> int:
        return max(1, int(_num_or_zero(self.cfg.get("trail_swing_bars", 2)) or 2))

    def trail_buffer(self) -> float:
        return _num_or_zero(self.cfg.get("trail_buffer_points", 1.0))

    def trail_min_win(self) -> float:
        """Owner 2026-12-02: a trailed trade is a WIN only if it made at least this many dollars (net of the entry fee
        estimate; the server's realized P&L already holds the exit fee). Breakeven or a loss = LOSS."""
        return _num_or_zero(self.cfg.get("trail_min_win_usd", 1.0))

    def _entry_fee_est(self, key: str, notes: dict) -> float:
        mc = (self.cfg.get("markets") or {}).get(key) or {}
        f = float(mc.get("fee_pct") or 0.0) / 100.0
        return float(notes.get("size") or 0.0) * float(notes.get("entry") or 0.0) * f

    def _be_scratch_tolerance(self, key: str, notes: dict) -> float:
        """Largest realized P&L that still counts as a breakeven scratch: breakeven_scratch_max_r x R."""
        frac = float(self.cfg.get("breakeven_scratch_max_r", 0.1))
        size, dist = float(notes.get("size") or 0.0), float(notes.get("distance") or 0.0)
        if size > 0 and dist > 0:
            return frac * size * dist
        # older notes without the size: R from the ladder step's planned risk
        return frac * self.base_risk_usd(key) * (2 ** int(notes.get("step") or 0))

    def breakeven_price(self, key: str, side: str, entry: float) -> float:
        """The stop price where the trade nets $0 after BOTH fees (owner 2026-12-01: "put the BE at exactly $0").
        Fee = fee_pct of notional per side (config markets.<key>.fee_pct): long size*(S-E) = f*size*(E+S)
        -> S = E(1+f)/(1-f); short S = E(1-f)/(1+f). Rounded to price_tick in the trade's favour (never below $0)."""
        mc = (self.cfg.get("markets") or {}).get(key) or {}
        f = float(mc.get("fee_pct") or 0.0) / 100.0
        tick = float(mc.get("price_tick") or 0.0)
        if side == "long":
            px = entry * (1 + f) / (1 - f)
            return _r(math.ceil(px / tick - 1e-9) * tick) if tick > 0 else px
        px = entry * (1 - f) / (1 + f)
        return _r(math.floor(px / tick + 1e-9) * tick) if tick > 0 else px

    def _be_sync_from_server(self, key: str, pos: dict, notes: dict, ex: Optional[dict] = None) -> bool:
        """If the server's stop already sits at or beyond the entry, record the breakeven move as done.

        Covers a restart after the move whose state save was lost, and adopted positions."""
        if notes.get("be_moved") or self.breakeven_r() <= 0:
            return bool(notes.get("be_moved"))
        o = (ex if ex is not None else self._exit_orders(key)).get("sl")
        if not o or not o.get("trigger_price"):
            return False
        sl, entry = float(o["trigger_price"]), float(pos["entry_price"])
        if _worse_stop(pos["side"], sl, self.breakeven_price(key, pos["side"], entry)):
            return False
        notes.update({"be_moved": True, "sl": sl, "want_sl": sl})
        self.store.save()
        log.warning("DECISION %s server stop %s already at/beyond the entry %s: breakeven counted as done", key,
                    _f(sl), _f(entry))
        return True

    def check_breakeven(self, key: str) -> None:
        """Once per position: when the mark is up breakeven_at_r x D from the entry, move the server stop-loss to
        the entry price (no offset). Same PUT exit-orders "modify" the re-centre uses: the stop order is edited in
        place (never cancelled), so the position is never without a stop. A refused move keeps the old stop and is
        retried at most every 10 s while the condition still holds."""
        r = self.breakeven_r()
        pos = self.positions.get(key)
        if r <= 0 or not pos:
            return
        notes = self._notes(key)
        if notes.get("position_id") != pos.get("id") or notes.get("be_moved"):
            return
        ex = self._exit_orders(key)
        if self._be_sync_from_server(key, pos, notes, ex):
            return
        if notes.get("adopted") or not self.exit_checked.get(key):
            return  # adopted exits are left alone; a new position's exits are verified first
        now = self.clock()
        if now < self.be_retry_at.get(key, 0.0):
            return
        mark = self.mark(key)
        if mark is None or not self.price_fresh(key):
            return
        entry = float(pos["entry_price"])
        be_px = self.breakeven_price(key, pos["side"], entry)
        dist = float(notes.get("distance") or self.distance_for(key, entry))
        long = pos["side"] == "long"
        trig = entry + r * dist if long else entry - r * dist
        if not ((mark >= trig - 1e-9) if long else (mark <= trig + 1e-9)):
            return
        o = ex.get("sl")
        if not o or not o.get("trigger_price"):
            return  # no stop known here: verify_exits places the missing leg
        cur = float(o["trigger_price"])
        if not _worse_stop(pos["side"], cur, be_px):
            return  # (handled by the sync above)
        expected = [{"order_id": x["id"], "execution_type": "market", "price": float(x.get("trigger_price")),
                     "size": float(x.get("size"))} for x in ex.values()]
        body = {"expected_position_size": float(pos["size"]), "expected_orders": expected,
                "operations": [{"kind": "modify", "order_id": o["id"], "price": _r(be_px)}]}
        try:
            self.api.put_exit_orders(pos["id"], body)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            self.be_retry_at[key] = now + 10.0
            log.warning("%s breakeven move refused (%s); keeping the stop at %s, retry in 10 s while the trade is "
                        "still up %.2gR", key, e, _f(cur), r)
            return
        self.be_retry_at.pop(key, None)
        notes.update({"be_moved": True, "sl": be_px, "want_sl": be_px, "be_at": now})
        self.store.save()
        log.warning("DECISION %s BREAKEVEN: mark %s is up %.2gR (D=%s) from the entry %s: stop %s -> %s (entry + fees = $0 net; TP stays %s)",
                    key, mark, r, _f(dist), _f(entry), _f(cur), _f(be_px),
                    _f(float(ex["tp"]["trigger_price"])) if ex.get("tp") else "None")
        if self.dry_run or not self.stream_ok:
            self.sync_rest()

    # ---------------------------------------------------------------- trailing stop (owner 2026-12-01)
    def _trail_round(self, key: str, side: str, px: float) -> float:
        """Round a trail stop to the market's price_tick AWAY from the price (long down, short up), so the stop stays
        at least the buffer beyond the swing."""
        tick = float(((self.cfg.get("markets") or {}).get(key) or {}).get("price_tick") or 0.0)
        if tick <= 0:
            return _r(px)
        if side == "long":
            return _r(math.floor(px / tick + 1e-9) * tick)
        return _r(math.ceil(px / tick - 1e-9) * tick)

    def trail_target(self, key: str, side: str) -> Optional[tuple]:
        """(swing openTime, swing price, wanted stop) from the newest confirmed 1m swing: long = swing low - buffer, short = swing
        high + buffer. None if there is no confirmed swing yet."""
        bh = self.bars.get(key)
        if bh is None:
            return None
        # owner 2026-12-02: "trail the stops to the previous 1 minute wick" (config trail_to "prev_wick", default);
        # "swing" = the newest confirmed swing low/high as before
        if str(self.cfg.get("trail_to", "prev_wick")) == "swing":
            sw = bh.last_swing("low" if side == "long" else "high", self.trail_swing_bars())
        else:
            sw = bh.last_bar("low" if side == "long" else "high")
        if sw is None:
            return None
        t, px = sw
        buf = self.trail_buffer()
        return t, px, self._trail_round(key, side, px - buf if side == "long" else px + buf)

    def _trail_sync_from_server(self, key: str, pos: dict, notes: dict, ex: dict) -> bool:
        """A restart after a trail move whose state save was lost: the server stop is tighter than the stop the notes
        want by more than the re-centre tolerance, and this position's exits were already verified once (so it is not
        the fill re-centre of a new position). Record the trail as on and keep the server stop."""
        if notes.get("trail_on") or self.trail_r() <= 0 or notes.get("adopted") or not notes.get("exits_verified"):
            return bool(notes.get("trail_on"))
        o = ex.get("sl")
        want = notes.get("want_sl")
        if not o or not o.get("trigger_price") or want is None:
            return False
        cur = float(o["trigger_price"])
        tol = float(self.cfg["recenter_tolerance_frac"]) * float(notes.get("distance") or 0.0)
        if not _worse_stop(pos["side"], float(want), cur) or abs(cur - float(want)) <= tol:
            return False
        notes.update({"trail_on": True, "sl": cur, "want_sl": cur})
        self.store.save()
        log.warning("DECISION %s server stop %s is tighter than the planned %s: trailing stop counted as ON", key,
                    _f(cur), _f(float(want)))
        return True

    def check_trail(self, key: str) -> None:
        """Owner 2026-12-01: "trail the SL below the most recent low whenever it gets to 0.5 RR, and just count it as a
        win, and continue trailing behind current price until it reaches TP or the trailed stop."

        Activation: the fresh feed mark is up trail_at_r x D from the entry (long mark >= entry + r x D, short mark <=
        entry - r x D) -> notes trail_on. While on, the wanted stop is the newest confirmed 1m swing low - buffer (long)
        / swing high + buffer (short). It is sent on activation and on every newer swing, only if it is TIGHTER than the
        server stop and at least the buffer away from the mark on the right side; otherwise that swing is skipped. Same
        PUT exit-orders "modify" as the breakeven (stop edited in place, never cancelled; TP unchanged). A refused move
        keeps the old stop and is retried at most every 10 s while it still applies."""
        r = self.trail_r()
        pos = self.positions.get(key)
        if r <= 0 or not pos:
            return
        notes = self._notes(key)
        if notes.get("position_id") != pos.get("id") or notes.get("adopted") or not self.exit_checked.get(key):
            return  # adopted positions get no trail; a new position's exits are verified first
        now = self.clock()
        mark = self.mark(key)
        if mark is None or not self.price_fresh(key):
            return
        side = pos["side"]
        long = side == "long"
        entry = float(pos["entry_price"])
        dist = float(notes.get("distance") or self.distance_for(key, entry))
        if not notes.get("trail_on"):
            trig = entry + r * dist if long else entry - r * dist
            if not ((mark >= trig - 1e-9) if long else (mark <= trig + 1e-9)):
                return
            notes.update({"trail_on": True, "trail_at": now})
            self.store.save()
            log.warning("DECISION %s TRAIL ON: mark %s is up %.2gR (D=%s) from the entry %s; the stop now trails the "
                        "newest confirmed %s swing %s %g points. Counted as a %s when it closes.", key, mark, r,
                        _f(dist), _f(entry), self.trail_interval, "low -" if long else "high +", self.trail_buffer(),
                        "WIN if it nets >= $%g, else a LOSS" % self.trail_min_win())
        if now < self.trail_retry_at.get(key, 0.0):
            return
        tgt = self.trail_target(key, side)
        if tgt is None:
            return
        swing_t, swing_px, want = tgt
        last_t = notes.get("trail_last_swing_t")
        if last_t is not None and swing_t <= int(last_t):
            return  # this swing was already used (or skipped); wait for a newer one
        ex = self._exit_orders(key)
        o = ex.get("sl")
        if not o or not o.get("trigger_price"):
            return  # no stop known here: verify_exits places the missing leg
        cur = float(o["trigger_price"])
        buf = max(self.trail_buffer(), float(self.cfg.get("trail_min_gap_points", 0.5)))
        why = ""
        if not _worse_stop(side, cur, want):
            why = f"not tighter than the stop {_f(cur)}"
        elif (want > mark - buf + 1e-9) if long else (want < mark + buf - 1e-9):
            why = f"not at least {buf:g} points {'below' if long else 'above'} the mark {mark}"
        if why:
            self.trail_retry_at.pop(key, None)
            notes["trail_last_swing_t"] = int(swing_t)
            self.store.save()
            log.info("%s trail: swing at %s -> stop %s skipped (%s); waiting for the next swing", key,
                     _ms_text(swing_t), _f(want), why)
            return
        expected = [{"order_id": x["id"], "execution_type": "market", "price": float(x.get("trigger_price")),
                     "size": float(x.get("size"))} for x in ex.values()]
        body = {"expected_position_size": float(pos["size"]), "expected_orders": expected,
                "operations": [{"kind": "modify", "order_id": o["id"], "price": _r(want)}]}
        try:
            self.api.put_exit_orders(pos["id"], body)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            self.trail_retry_at[key] = now + 10.0
            log.warning("%s trail move refused (%s); keeping the stop at %s, retry in 10 s while the move still "
                        "applies", key, e, _f(cur))
            return
        self.trail_retry_at.pop(key, None)
        notes.update({"sl": want, "want_sl": want, "trail_last_swing_t": int(swing_t),
                      "trail_moves": int(notes.get("trail_moves") or 0) + 1})
        self.store.save()
        log.warning("DECISION %s TRAIL: newest confirmed %s swing %s %s (bar %s) -> stop %s -> %s (mark %s; TP stays %s)",
                    key, self.trail_interval, "low" if long else "high", _f(swing_px),
                    _ms_text(swing_t), _f(cur), _f(want), mark,
                    _f(float(ex["tp"]["trigger_price"])) if ex.get("tp") else "None")
        if self.dry_run or not self.stream_ok:
            self.sync_rest()

    def close_position(self, key: str, reason: str) -> None:
        pos = self.positions.get(key)
        if not pos:
            return
        try:
            self.api.close_position(pos["id"], new_idem_key(), client_order_id=f"mfpbot-close-{uuid.uuid4().hex[:12]}")
            log.warning("DECISION %s close position %s at market: %s", key, pos["id"], reason)
        except AuthError:
            raise
        except (ApiError, NetworkError) as e:
            log.error("%s close failed (%s); retrying via close-all", key, e)
            try:
                self.api.close_all_positions(self.account_id, new_idem_key())
            except (ApiError, NetworkError) as e2:
                log.error("close-all failed too: %s", e2)
        if not self.stream_ok:
            self.sync_rest()

    # ================================================================ entries
    def _backoff(self, key: str, why: str = "") -> None:
        n = min(float(self.cfg["entry_backoff_max_sec"]), max(5.0, self.backoff_len.get(key, 2.5) * 2))
        self.backoff_len[key] = n
        self.entry_backoff[key] = self.clock() + n
        # a doubled size refused for margin / exposure / notional will be refused again and again:
        # that step does not fit, so apply the ladder-full rule instead of retrying it forever
        step = self.store.step(key)
        if step > 0 and _SIZE_REJECT.search(why or ""):
            if self.cfg["on_ladder_full"] == "halt":
                until = S.next_ny_midnight(self.clock())
                self.store.data["market_stops"][key] = {"until": until, "reason": f"step {step} refused: {why}"}
                log.error("DECISION %s STOPS FOR THE DAY: step %d refused by the server (%s)", key, step, why)
            else:
                self.store.data["steps"][key] = 0
                log.warning("DECISION %s step %d refused by the server (%s): ladder full, reset to step 0",
                            key, step, why)
            self.store.save()

    def _entries_blocked(self, key: str) -> str:
        """Reason no new entry may be sent on `key` now, whatever its own state ("" if allowed)."""
        if self.trading_stopped_reason:
            return self.trading_stopped_reason
        if self.halt:
            return f"halted ({self.halt['kind']})"
        if self.payout_wait:
            return "PAYOUT READY: waiting for the payout"
        sess, why = self.session()
        if sess != "open":
            return why
        if getattr(self, "elite", None) is not None:
            eb, ewhy = self.elite.blocked(key)
            if eb:
                return ewhy
        blocked, why = self.news.blocked(self.clock())
        return why if blocked else ""

    def can_enter(self, key: str) -> tuple:
        now = self.clock()
        if self.trading_stopped_reason:
            return False, self.trading_stopped_reason
        if self.halt:
            return False, f"halted ({self.halt['kind']})"
        if self.payout_wait:
            return False, "PAYOUT READY: waiting for the payout"
        sess, why = self.session()
        if sess != "open":
            return False, why
        if self.elite is not None:
            eb, ewhy = self.elite.blocked(key)
            if eb:
                return False, ewhy
            if self.elite.stage(key) == "funded":
                nb, nwhy = self.news.blocked(now, force=True)
                if nb:
                    return False, "SIM funded: " + nwhy
        stop = self.store.data["market_stops"].get(key)
        if stop:
            return False, f"stopped for the day: {stop['reason']}"
        if key in self.positions:
            return False, "position open"
        if key in self.store.data["pending"]:
            return False, "entry in flight"
        if key in self.blocked_markets:
            return False, self.blocked_markets[key]
        if now < self.entry_backoff.get(key, 0):
            return False, "backing off after a rejected entry"
        trend, _src = self.trend_tracker(key)  # 1m EMA in the New York session (if on), else the 5m EMA
        if not trend.ready:
            return False, "EMA warming up"
        if not self.price_fresh(key):
            return False, "price feed stale"
        if trend.direction() is None:
            return False, "close equals EMA (no direction)"
        blocked, why = self.news.blocked(now)
        if blocked:
            return False, why
        maxpos = (self.policy.get("limits") or {}).get("max_open_positions")
        if maxpos and len(self.positions) >= maxpos:
            return False, f"account max_open_positions {maxpos} reached"
        return True, ""

    def try_entry(self, key: str, reason: str = "") -> bool:
        ok, why = self.can_enter(key)
        if not ok:
            if why not in ("position open", "entry in flight"):
                self.say("no_" + key + why[:20], f"{key}: no entry - {why}", 60)
            return False
        if not self.stream_ok and not self.dry_run and self.clock() - self.last_rest_sync > 2.0:
            self.sync_rest()  # one-position rule: confirm with the server when the stream is down
            ok, why = self.can_enter(key)
            if not ok:
                return False
        lim = getattr(self.api, "order_limiter", None)
        if lim is not None and not _order_headroom(lim):
            self.say("budget_" + key, f"{key}: no entry - order budget nearly used; keeping room for exits and "
                                      "the daily-loss flatten", 60)
            return False
        # the room must come from an account view taken AFTER the last close: before that the balance
        # does not yet hold the realized loss and the next (doubled) step would be sized on stale room
        if self.clock() - self.account_at > 5.0 or self.account_closes < self.closes:
            self.refresh_account(force=True)
            # the refresh runs the stop / payout checks and reads the account status: any of them may have
            # just blocked entries (halt, PAYOUT READY flatten, account no longer active)
            ok, why = self.can_enter(key)
            if not ok:
                return False
            if self.account_closes < self.closes:
                self.say("stale_" + key, f"{key}: no entry - account view not refreshed since the last close", 30)
                return False
        m = self.markets[key]
        price = self.mark(key)
        trend, trend_src = self.trend_tracker(key)
        side = trend.direction()
        if side is None:
            return False  # (can_enter checked this; the same tracker is used, so this is only a guard)
        d_room, m_room = self.current_rooms()
        avail, max_val = self._local_caps(key)
        room = S.Room(self.starting_balance(), self.daily_loss_pct(), d_room, m_room, avail)
        step = self.store.step(key)
        real_room, real_other, real_max = room, self.other_risk(key), max_val
        base_risk, other = self.base_risk_usd(key), real_other
        if self.elite is not None:
            # every rule sizes on this market's own virtual Elite 5K account (no other position in it)
            room = self.elite.room_for_sizing(key)
            room.available_balance = avail
            base_risk = self.elite.base_risk_usd(key, self.ladder_settings(key)[1]
                                                 if self.stage_of(key) == "funded" else None)
            other = 0.0
            cap = self.elite.exposure_cap()
            max_val = cap if not max_val else min(float(max_val), cap)
        plan = S.plan_entry(step, base_risk, price, float(m.get("distance_pct") or 0), m, room,
                            other, float(self.cfg["daily_stop_buffer_usd"]),
                            float(self.cfg["slippage_allowance_pct"]), self.cfg["on_ladder_full"],
                            self.leverage(key), max_val,
                            float(self.cfg.get("room_fraction", 0.9)), float(self.cfg.get("allowance_share", 0.5)),
                            m.get("distance_points"))
        if plan.ok and self.elite is not None:
            # second layer: the real sandbox account's own limits
            real = S.check_fit(plan.risk_usd, plan.size * price, real_room, real_other,
                               float(self.cfg["daily_stop_buffer_usd"]), float(self.cfg["slippage_allowance_pct"]),
                               float(self.cfg.get("room_fraction", 0.9)), float(self.cfg.get("allowance_share", 0.5)),
                               self.leverage(key), real_max)
            if not real.ok:
                self.say("real_" + key, f"{key}: no entry - real account limit: {real.reason}", 60, logging.WARNING)
                return False
        for n in plan.notes:
            log.info("%s sizing: %s", key, n)
        if plan.reset_to_zero:
            log.warning("DECISION %s ladder full at step %d: reset to step 0", key, step)
            self.store.data["steps"][key] = 0
            self.store.save()
        if not plan.ok:
            if plan.stop_market_for_day:
                until = S.next_ny_midnight(self.clock())
                self.store.data["market_stops"][key] = {"until": until, "reason": plan.reason}
                self.store.save()
                log.error("DECISION %s STOPS FOR THE DAY (until %s 00:00 New York): %s", key, S.ny_day(until),
                          plan.reason)
            return False
        tp, sl = S.exit_prices(side, price, plan.distance)
        cid = f"mfpbot-{key}-{uuid.uuid4().hex[:16]}"
        body = {"type": "market", "client_order_id": cid, "account_id": self.account_id, "market_id": m["market_id"],
                "side": "buy" if side == "long" else "sell", "size": plan.size, "leverage": self.leverage(key),
                "margin_mode": self.cfg["margin_mode"], "expected_price": _r(price),
                "take_profit_price": _r(tp), "stop_loss_price": _r(sl)}
        if self.cfg.get("slippage_tolerance_bps"):
            body["slippage_tolerance_bps"] = float(self.cfg["slippage_tolerance_bps"])
        pend = {"client_order_id": cid, "idem_key": new_idem_key(), "body": body, "sent_at": self.clock(),
                "distance": plan.distance, "step": plan.step, "side": side, "risk_usd": plan.risk_usd,
                "notional": plan.size * price}
        self.store.data["pending"][key] = pend
        self.store.save()
        if self.elite is not None:
            self.elite.on_entry(key, plan.step)
        log.info("DECISION %s ENTER %s size=%s @~%s step=%d risk=$%.2f D=%s TP=%s SL=%s (trend %s: close=%s "
                 "ema=%s, %s)", key, side.upper(), plan.size, price, plan.step, plan.risk_usd, _f(plan.distance),
                 _f(tp), _f(sl), trend_src, trend.last_close, _f(trend.ema), reason or "always in a trade")
        return self._send_entry(key, pend)

    def _send_entry(self, key: str, pend: dict) -> bool:
        try:
            status, order = self.api.create_order(pend["body"], pend["idem_key"])
        except AuthError:
            raise
        except NetworkError as e:
            log.warning("%s entry outcome unknown (%s); will look it up by client_order_id", key, e)
            pend["checked"] = self.clock()
            return False
        except ApiError as e:
            if e.status >= 500 or e.status in (0, 408, 409):
                # 5xx after the retries (or a concurrent-request conflict): the order may have been
                # created, so look it up by client_order_id instead of sending a second one
                log.warning("%s entry outcome unknown (HTTP %s %s); will look it up by client_order_id", key,
                            e.status, e.code)
                pend["checked"] = self.clock()
                self.store.save()
                return False
            rule = (e.body.get("error") or {}).get("rule_id", "")
            log.warning("DECISION %s entry rejected HTTP %s %s: %s %s", key, e.status, e.code, e.message, rule)
            self.store.data["pending"].pop(key, None)
            self.store.save()
            self._backoff(key, f"{e.code} {e.message} {rule}")
            return False
        pend["order_id"] = order.get("id")
        st = order.get("status")
        log.info("%s entry accepted (HTTP %s%s) order %s status %s fill %s", key, status,
                 " idempotent replay" if status == 200 else "", order.get("id"), st, order.get("fill_price"))
        if st in ("rejected", "canceled", "expired"):
            log.warning("DECISION %s entry %s: %s", key, st, order.get("reject_reason") or order.get("cancel_reason"))
            self.store.data["pending"].pop(key, None)
            self._backoff(key, f"{order.get('reject_reason') or ''} {order.get('reject_rule_id') or ''}")
        elif st == "filled":
            pend["fill_price"] = order.get("fill_price")
            self.backoff_len.pop(key, None)
        self.store.save()
        if st not in ("rejected", "canceled", "expired") and not pend.get("alerted"):
            b = pend["body"]
            pend["alerted"] = True
            self.notify.entry(key, pend.get("side"), b.get("size"), order.get("fill_price") or b.get("expected_price"),
                              b.get("take_profit_price"), b.get("stop_loss_price"), pend.get("step"),
                              pend.get("risk_usd"))
        if st == "filled" and (not self.stream_ok or self.dry_run):
            self.sync_rest()
        return st not in ("rejected", "canceled", "expired")

    # ================================================================ tick
    def tick(self) -> None:
        now = self.clock()
        self.trend_source()  # logs the 09:30 / 16:00 New York switch of the entry-side EMA (side only, no orders)
        if self.elite is not None:
            self.check_elite()
            self.elite.maybe_summary({k: self._elite_open_pnl(k) for k in self.markets})
        # 1. daily halt ends at New York midnight -> resume at step 0
        h = self.halt
        if h and h.get("kind") == "daily" and h.get("until") and now >= h["until"]:
            # confirm the firm's day has rolled too: if the room is still at the buffer (floor not reset
            # yet), wait and look again in a minute instead of re-halting for a whole day
            self.refresh_account(force=True)
            d, _ = self.current_rooms()
            if self.halt is h and d is not None and d <= float(self.cfg["daily_stop_buffer_usd"]):
                h["until"] = now + 60.0
                self.store.save()
                self.say("dayroll", f"New York midnight passed but daily_loss_room is still {d:.2f}; "
                                    "waiting for the firm's daily reset", 600, logging.WARNING)
            elif self.halt is h:
                self.store.data["halt"] = None
                self.store.data["steps"] = {k: 0 for k in self.markets}
                self.store.data["market_stops"] = {}
                self.store.save()
                log.warning("DECISION New York midnight: daily-loss stop over, resuming at step 0")
        # 2. per-market day stops expire (the market restarts at step 0, else a "halt" ladder never ends)
        for k, st in list(self.store.data["market_stops"].items()):
            if now >= st["until"]:
                self.store.data["market_stops"].pop(k)
                self.store.data["steps"][k] = 0
                self.store.save()
                log.info("DECISION %s day stop over (New York midnight); trading again", k)
        # 3. account confirm: every 5 s with a position open, every 60 s flat
        every = float(self.cfg["account_poll_open_sec"]) if self.positions else float(self.cfg["account_poll_flat_sec"])
        if now - self.account_at >= every:
            self.refresh_account()
        # 4. local equity watch
        if self.positions:
            self.check_stops()
        if self.trading_stopped_reason:
            return
        # 5. halted: stay flat
        if self.halt:
            if (self.positions or self._has_working()) and now - self.last_flatten_try >= 10:
                self.flatten("still halted and not flat")
            if not self.stream_ok and now - self.last_rest_sync >= float(self.cfg["rest_fallback_sec"]):
                self.sync_rest()
            return
        # 5b. funded payout cycle: stay flat until the payout is deducted
        if self.payout_wait:
            self._payout_tick(now)
            if not self.stream_ok and now - self.last_rest_sync >= float(self.cfg["rest_fallback_sec"]):
                self.sync_rest()
            if self.payout_wait:
                return
        # 5c. trading hours: Friday 16:55 New York -> flat for the weekend
        sess, why = self.session()
        if sess != self._session_state:
            if self._session_state is not None or sess != "open":
                log.warning("DECISION trading hours: %s%s", sess.upper(), f" - {why}" if why else "")
            self._session_state = sess
        if sess in ("flatten", "closed") and (self.positions or self._has_working() or self.store.data["pending"]) \
                and now - self.last_flatten_try >= 10:
            log.warning("DECISION %s: closing all positions, then cancelling orders", why)
            self.store.data["pending"] = {}
            self.store.save()
            self.flatten(why)
            if not self._weekend_alerted:
                self._weekend_alerted = True
                self.notify.friday_close(why)
        if sess == "open":
            self._weekend_alerted = False
        # 6. REST fallback while the account stream is down (or a disputed position needs a re-check)
        if not self.stream_ok and now - self.last_rest_sync >= float(self.cfg["rest_fallback_sec"]):
            self.sync_rest()
        elif self.recheck_at and now >= self.recheck_at:
            self.recheck_at = 0.0
            self.sync_rest()
        # 7. entries whose outcome we never heard
        for key, pend in list(self.store.data["pending"].items()):
            if now - max(pend.get("sent_at", 0), pend.get("checked", 0)) >= float(self.cfg["pending_timeout_sec"]):
                self._resolve_pending(key, pend)
        # 8. exits on every open position
        for key, pos in list(self.positions.items()):
            notes = self._notes(key)
            if not self.exit_checked.get(key) and now - notes.get("opened_seen", now) >= float(self.cfg["exit_grace_sec"]) \
                    and now >= self.exit_retry_at.get(key, 0.0):
                self.exit_retry_at[key] = now + 10.0  # a failing fix/close must not burn the order budget
                self.verify_exits(key)
            if key in self.positions:
                self.check_breakeven(key)   # (off while the trailing stop is on)
            if key in self.positions:
                self.check_trail(key)
        # 9. always in a trade
        for key in self.markets:
            self.try_entry(key)

    def _has_working(self) -> bool:
        return any(o.get("market_id") in self.by_market_id for o in self.orders.values())

    # ================================================================ shutdown
    def shutdown(self, flatten: bool) -> None:
        if not flatten:
            log.info("stopping: open positions keep their TP/SL on the server: %s",
                     {k: (p["side"], p["size"]) for k, p in self.positions.items()} or "none")
            return
        for key in list(self.positions):
            self.close_position(key, "--flatten-on-exit")


_SIZE_REJECT = re.compile(r"margin|collateral|exposure|notional|insufficient|position.?value", re.I)


def _order_headroom(lim, minute_reserve: int = 3, hour_reserve: int = 15) -> bool:
    """True if a new entry still leaves order requests for exits, closes and the daily-loss flatten."""
    now = lim.clock()
    if lim.per_minute and lim.count_last_minute(now) >= lim.per_minute - minute_reserve:
        return False
    if lim.per_hour and sum(1 for t in lim._stamps if now - t < 3600.0) >= lim.per_hour - hour_reserve:
        return False
    return True


class _SafeNotify:
    """Every alert call is fire-and-forget: an alert problem must never stop or delay trading."""

    def __init__(self, inner):
        self.inner = inner

    def __getattr__(self, name):
        fn = getattr(self.inner, name)
        if not callable(fn):
            return fn

        def call(*a, **k):
            try:
                return fn(*a, **k)
            except Exception as e:  # noqa: BLE001
                log.warning("alert %s not sent (%s)", name, type(e).__name__)
        return call


def _num_or_zero(x) -> float:
    """A non-negative float from a config value; null / missing / not a number -> 0 (= off)."""
    try:
        return max(0.0, float(x or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _worse_stop(side: str, a: float, b: float) -> bool:
    """True if stop price `a` is worse (more risk) than `b`: lower for a long, higher for a short."""
    return a < b - 1e-9 if side == "long" else a > b + 1e-9


def _ms_text(ms) -> str:
    """Epoch ms -> 'HH:MM New York' for log lines."""
    try:
        return S.datetime.fromtimestamp(int(ms) / 1000.0, S.NY).strftime("%H:%M New York")
    except (TypeError, ValueError, OverflowError, OSError):
        return str(ms)


def _money(x: float) -> str:
    return f"{x:.0f}" if float(x).is_integer() else f"{x:.2f}"


def _f(x) -> str:
    return "None" if x is None else f"{x:.6g}" if abs(x) < 1e6 else f"{x:.2f}"


def _r(x: float) -> float:
    return float(f"{x:.6f}")
