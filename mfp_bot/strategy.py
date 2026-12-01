"""Pure strategy rules: martingale ladder, position sizing, account-room rule, New York day.

Everything here is side-effect free so the tests can check it directly.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


# ------------------------------------------------------------------ New York trading day
def ny_day(ts: float) -> str:
    return datetime.fromtimestamp(ts, NY).strftime("%Y-%m-%d")


def next_ny_midnight(ts: float) -> float:
    """Epoch seconds of the next 00:00 America/New_York after `ts` (DST aware)."""
    local = datetime.fromtimestamp(ts, NY)
    nxt = (local + timedelta(days=1)).date()
    midnight = datetime(nxt.year, nxt.month, nxt.day, 0, 0, tzinfo=NY)
    return midnight.astimezone(timezone.utc).timestamp()


# ------------------------------------------------------------------ trading hours (CME Globex week)
def _hm(text: str) -> tuple:
    h, m = str(text).split(":")
    return int(h), int(m)


def session(ts: float, break_start: str = "17:00", break_end: str = "18:00", friday_flatten: str = "16:55") -> tuple:
    """Trading-hours state at `ts` in America/New_York (DST aware).

    The week runs Sunday `break_end` (18:00) to Friday `break_start` (17:00), with a daily break
    `break_start`-`break_end` Monday to Thursday. Returns (state, reason) where state is:
      "open"    - entries allowed;
      "break"   - daily break: no new entries, open positions keep their TP/SL;
      "flatten" - Friday from `friday_flatten` to the week's close: close everything, no entries;
      "closed"  - weekend (Friday close to Sunday open): stay flat, no entries.
    """
    t = datetime.fromtimestamp(ts, NY)
    wd = t.weekday()  # Monday 0 ... Sunday 6
    now = (t.hour, t.minute)
    bs, be, ff = _hm(break_start), _hm(break_end), _hm(friday_flatten)
    if wd == 5:
        return "closed", "weekend (Saturday)"
    if wd == 6:
        return ("open", "") if now >= be else ("closed", f"weekend (opens Sunday {break_end} New York)")
    if wd == 4:
        if now >= bs:
            return "closed", f"weekend (closed Friday {break_start} New York)"
        if now >= ff:
            return "flatten", f"Friday {friday_flatten} New York: flat for the weekend"
        return "open", ""
    if bs <= now < be:
        return "break", f"daily break {break_start}-{break_end} New York"
    return "open", ""


def in_ny_window(ts: float, start: str = "09:30", end: str = "16:00") -> bool:
    """True Monday-Friday from `start` (inclusive) to `end` (exclusive), America/New_York local time (DST aware).

    09:29:59 -> False, 09:30:00 -> True, 15:59:59 -> True, 16:00:00 -> False. Weekends -> False."""
    t = datetime.fromtimestamp(ts, NY)
    if t.weekday() >= 5:
        return False
    sh, sm = _hm(start)
    eh, em = _hm(end)
    secs = t.hour * 3600 + t.minute * 60 + t.second
    return sh * 3600 + sm * 60 <= secs < eh * 3600 + em * 60


# ------------------------------------------------------------------ ladder
def ladder_after_close(step: int, realized_pnl: float, mode: str = "loss", win_max_step: int = 2) -> int:
    """mode "loss" (martingale): win (P&L > 0) resets to 0; a loss or scratch (<= 0) climbs one step.
    mode "win" (reverse, owner 2026-11-30, E444/E445): a win climbs one step (1x, 2x, 4x) and a win at
    win_max_step (the 3rd win in a row) resets to 0; a loss or scratch resets to 0."""
    if mode == "win":
        if realized_pnl > 0:
            return 0 if step >= win_max_step else step + 1
        return 0
    return 0 if realized_pnl > 0 else step + 1


def risk_for_step(base_risk_usd: float, step: int) -> float:
    return base_risk_usd * (2 ** step)


# ------------------------------------------------------------------ sizing
def floor_to_step(x: float, step: float) -> float:
    """Round DOWN to a multiple of step, robust to float noise (0.3/0.1 -> 3, not 2)."""
    if step <= 0:
        return x
    n = math.floor(x / step + 1e-9)
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(n * step, decimals + 2)


@dataclass
class SizeResult:
    size: float
    ok: bool
    reason: str = ""


def size_for(risk_usd: float, distance: float, price: float, size_step: float, min_size: float,
             min_notional: float) -> SizeResult:
    """Size = risk / D rounded down to size_step; must meet min_size and min_notional."""
    if distance <= 0 or price <= 0:
        return SizeResult(0.0, False, "no price")
    size = floor_to_step(risk_usd / distance, size_step)
    if size <= 0 or size + 1e-12 < min_size:
        return SizeResult(size, False, f"size {size} below min_size {min_size}")
    if size * price + 1e-9 < min_notional:
        return SizeResult(size, False, f"notional {size * price:.2f} below min_notional {min_notional}")
    return SizeResult(size, True)


# ------------------------------------------------------------------ room rule
@dataclass
class Room:
    starting_balance: float
    daily_loss_pct: float          # daily loss allowance, % of starting balance (spec: 3)
    daily_loss_room: Optional[float]
    max_drawdown_room: Optional[float]
    available_balance: Optional[float] = None


@dataclass
class FitResult:
    ok: bool
    reason: str = ""


def check_fit(risk_usd: float, notional: float, room: Room, other_risk_usd: float, buffer_usd: float,
              slippage_pct: float, room_fraction: float = 0.9, allowance_share: float = 0.5,
              leverage: float = 1.0, max_position_value_usd: Optional[float] = None) -> FitResult:
    """All account-protection rules for one new position.

    1. risk <= allowance_share x daily allowance (50% of 3% of starting balance);
    2. risk + other open stop risk <= room_fraction x daily_loss_room and x max_drawdown_room;
    3. risk + slippage allowance + other open stop risk + buffer <= daily_loss_room and max_drawdown_room
       (daily-loss stop sizing rule; the caller includes the other position's slippage allowance in
       other_risk_usd).
    Plus: margin must fit available balance and notional must fit the account's max position value.
    """
    allowance = room.starting_balance * room.daily_loss_pct / 100.0
    if risk_usd > allowance_share * allowance + 1e-9:
        return FitResult(False, f"risk {risk_usd:.2f} > {allowance_share:.0%} of daily allowance {allowance:.2f}")
    if room.daily_loss_room is None or room.max_drawdown_room is None:
        return FitResult(False, "room unknown (account marks incomplete)")
    slip = notional * slippage_pct / 100.0
    for name, r in (("daily_loss_room", room.daily_loss_room), ("max_drawdown_room", room.max_drawdown_room)):
        if risk_usd + other_risk_usd > room_fraction * r + 1e-9:
            return FitResult(False, f"risk {risk_usd:.2f} + other {other_risk_usd:.2f} > "
                                    f"{room_fraction:.0%} of {name} {r:.2f}")
        need = risk_usd + slip + other_risk_usd + buffer_usd
        if need > r + 1e-9:
            return FitResult(False, f"risk {risk_usd:.2f} + slippage {slip:.2f} + other {other_risk_usd:.2f} + "
                                    f"buffer {buffer_usd:.2f} = {need:.2f} > {name} {r:.2f}")
    if room.available_balance is not None and leverage > 0:
        margin = notional / leverage
        if margin > room.available_balance + 1e-9:
            return FitResult(False, f"margin {margin:.2f} > available balance {room.available_balance:.2f}")
    if max_position_value_usd and notional > max_position_value_usd + 1e-9:
        return FitResult(False, f"notional {notional:.2f} > max position value {max_position_value_usd:.2f}")
    return FitResult(True)


def position_stop_risk(side: str, size: float, mark: float, stop_price: Optional[float],
                       fallback_distance: float, slippage_pct: float) -> float:
    """USD still at risk on an open position if its stop fills, plus the slippage allowance.

    Measured from the current mark (room already contains open P&L). If the stop is unknown the
    full planned distance is assumed.
    """
    if stop_price:
        dist = (mark - stop_price) if side == "long" else (stop_price - mark)
        dist = max(0.0, dist)
    else:
        dist = fallback_distance
    return size * dist + size * mark * slippage_pct / 100.0


# ------------------------------------------------------------------ choose step
@dataclass
class EntryPlan:
    ok: bool
    step: int
    size: float = 0.0
    risk_usd: float = 0.0
    distance: float = 0.0
    reason: str = ""
    reset_to_zero: bool = False
    stop_market_for_day: bool = False
    notes: list = field(default_factory=list)


def plan_entry(step: int, base_risk_usd: float, price: float, distance_pct: float, market: dict, room: Room,
               other_risk_usd: float, buffer_usd: float, slippage_pct: float, on_ladder_full: str = "reset",
               leverage: float = 1.0, max_position_value_usd: Optional[float] = None,
               room_fraction: float = 0.9, allowance_share: float = 0.5,
               distance_points: Optional[float] = None) -> EntryPlan:
    """Pick the size for the next entry, applying the ladder-full rule.

    D is `distance_points` (price units) when given, else `distance_pct` of the price.
    Ladder step does not fit -> on_ladder_full "reset": try step 0 (and report reset_to_zero);
    "halt": stop this market for the day. Step 0 does not fit -> stop this market for the day.
    """
    distance = float(distance_points) if distance_points else price * distance_pct / 100.0
    notes = []

    def attempt(s: int):
        risk = risk_for_step(base_risk_usd, s)
        sr = size_for(risk, distance, price, market["size_step"], market["min_size"], market["min_notional"])
        if not sr.ok:
            return None, sr.reason
        actual_risk = sr.size * distance
        fr = check_fit(actual_risk, sr.size * price, room, other_risk_usd, buffer_usd, slippage_pct,
                       room_fraction, allowance_share, leverage, max_position_value_usd)
        if not fr.ok:
            return None, fr.reason
        return (sr.size, actual_risk), ""

    got, why = attempt(step)
    if got:
        return EntryPlan(True, step, got[0], got[1], distance)
    notes.append(f"step {step} does not fit: {why}")
    if step > 0:
        if on_ladder_full == "halt":
            return EntryPlan(False, step, distance=distance, reason=f"step {step} does not fit ({why}); "
                             "on_ladder_full=halt", stop_market_for_day=True, notes=notes)
        got0, why0 = attempt(0)
        if got0:
            return EntryPlan(True, 0, got0[0], got0[1], distance, reason=f"ladder full at step {step}: {why}; reset to 0",
                             reset_to_zero=True, notes=notes)
        notes.append(f"step 0 does not fit: {why0}")
        return EntryPlan(False, step, distance=distance, reason=f"even step 0 does not fit ({why0})",
                         reset_to_zero=True, stop_market_for_day=True, notes=notes)
    return EntryPlan(False, 0, distance=distance, reason=f"step 0 does not fit ({why})",
                     stop_market_for_day=True, notes=notes)


def exit_prices(side: str, fill_price: float, distance: float) -> tuple:
    """(take_profit, stop_loss) at the same distance D from the fill (1:1)."""
    if side == "long":
        return fill_price + distance, fill_price - distance
    return fill_price - distance, fill_price + distance
