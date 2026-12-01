"""Ladder, sizing (rounding + minimums), room rule (reset vs halt), New York day boundary, EMA."""
from mfp_testkit import utc  # noqa: F401  (puts the project on sys.path)

from mfp_bot import strategy as S
from mfp_bot.feed import EmaTracker

NAS = {"size_step": 0.0001, "min_size": 0.0001, "min_notional": 10}
BTC = {"size_step": 0.001, "min_size": 0.001, "min_notional": 10}


# ---------------------------------------------------------------- ladder
def test_ladder_win_resets_loss_climbs():
    assert S.ladder_after_close(0, 12.5) == 0
    assert S.ladder_after_close(4, 0.01) == 0
    assert S.ladder_after_close(0, -3) == 1
    assert S.ladder_after_close(2, -50) == 3
    assert S.ladder_after_close(3, 0.0) == 4          # scratch (<= 0) counts as a loss


def test_risk_doubles_per_step():
    assert [S.risk_for_step(100, s) for s in range(4)] == [100, 200, 400, 800]


# ---------------------------------------------------------------- sizing
def test_size_rounds_down_to_step():
    d = 26000 * 0.25 / 100          # 65.0
    r = S.size_for(100, d, 26000, **NAS)
    assert r.ok and r.size == 1.5384  # 1.538461.. floored to 0.0001
    r = S.size_for(100, 240.0, 60000, **BTC)
    assert r.ok and r.size == 0.416   # 0.41666.. floored to 0.001


def test_size_float_noise_does_not_lose_a_step():
    assert S.floor_to_step(0.3 / 0.1, 1) == 3
    assert S.floor_to_step(1.0009999, 0.001) == 1.0
    assert S.floor_to_step(0.12345, 0.001) == 0.123


def test_size_minimums():
    r = S.size_for(0.05, 240.0, 60000, **BTC)        # 0.0002 BTC -> floors to 0 < min_size
    assert not r.ok and "min_size" in r.reason
    r = S.size_for(1, 240.0, 60000, size_step=0.0001, min_size=0.0001, min_notional=10)  # 0.0041 BTC = $246 ok
    assert r.ok
    r = S.size_for(0.01, 0.5, 2.0, size_step=0.01, min_size=0.01, min_notional=10)   # 0.02 units x $2 = $0.04
    assert not r.ok and "min_notional" in r.reason


# ---------------------------------------------------------------- room rule
def room(d=3000, m=6000, avail=100000):
    return S.Room(100000, 3.0, d, m, avail)


def test_room_rule_half_allowance():
    assert S.check_fit(1500, 1000, room(), 0, 20, 0.05).ok
    f = S.check_fit(1501, 1000, room(), 0, 20, 0.05)
    assert not f.ok and "daily allowance" in f.reason


def test_room_rule_ninety_percent_with_other_position():
    # 0.9 x 1000 = 900: 500 + 400 fits, 500 + 401 does not
    assert S.check_fit(500, 0, room(d=1000), 400, 0, 0).ok
    f = S.check_fit(500, 0, room(d=1000), 401, 0, 0)
    assert not f.ok and "90% of daily_loss_room" in f.reason
    f = S.check_fit(500, 0, room(d=5000, m=1000), 401, 0, 0)
    assert not f.ok and "max_drawdown_room" in f.reason


def test_room_rule_buffer_and_slippage():
    # risk 100 + slippage 0.05% of 40,000 (=20) + other 0 + buffer 20 = 140 must fit in the room
    assert S.check_fit(100, 40000, room(d=140, m=6000), 0, 20, 0.05).ok          # exactly fits
    f = S.check_fit(100, 40000, room(d=139, m=6000), 0, 20, 0.05)
    assert not f.ok and "buffer" in f.reason
    f = S.check_fit(100, 40000, room(d=6000, m=139), 0, 20, 0.05)                # same rule on max drawdown
    assert not f.ok and "max_drawdown_room" in f.reason
    # the other position's stop risk is counted too
    assert not S.check_fit(100, 40000, room(d=200, m=6000), 61, 20, 0.05).ok


def test_room_rule_unknown_room_refuses():
    assert not S.check_fit(10, 100, S.Room(100000, 3, None, 5000), 0, 20, 0.05).ok


def test_plan_reset_when_ladder_full():
    # step 3 = $800 risk does not fit a $500 room; step 0 = $100 does -> reset
    p = S.plan_entry(3, 100, 26000, 0.25, NAS, room(d=500), 0, 20, 0.05, "reset", leverage=10)
    assert p.ok and p.step == 0 and p.reset_to_zero
    assert abs(p.risk_usd - 100) < 0.1


def test_plan_halt_when_ladder_full_and_halt_mode():
    p = S.plan_entry(3, 100, 26000, 0.25, NAS, room(d=500), 0, 20, 0.05, "halt", leverage=10)
    assert not p.ok and p.stop_market_for_day and not p.reset_to_zero


def test_plan_stops_market_when_step0_does_not_fit():
    p = S.plan_entry(2, 100, 26000, 0.25, NAS, room(d=120), 0, 20, 0.05, "reset", leverage=10)
    assert not p.ok and p.stop_market_for_day and p.reset_to_zero
    p = S.plan_entry(0, 100, 26000, 0.25, NAS, room(d=120), 0, 20, 0.05, "reset", leverage=10)
    assert not p.ok and p.stop_market_for_day


def test_plan_counts_other_position_risk():
    alone = S.plan_entry(0, 100, 60000, 0.4, BTC, room(d=300), 0, 20, 0.05, leverage=10)
    assert alone.ok
    with_other = S.plan_entry(0, 100, 60000, 0.4, BTC, room(d=300), 170, 20, 0.05, leverage=10)
    assert not with_other.ok


def test_plan_margin_must_fit():
    p = S.plan_entry(0, 100, 26000, 0.25, NAS, room(avail=1000), 0, 20, 0.05, leverage=10)  # $40k / 10 = 4k
    assert not p.ok and "margin" in p.reason


def test_exit_prices_one_to_one():
    assert S.exit_prices("long", 100.0, 2.0) == (102.0, 98.0)
    assert S.exit_prices("short", 100.0, 2.0) == (98.0, 102.0)


def test_position_stop_risk_from_mark():
    # long 2 units, mark 105, stop 98: 14 at risk + 0.05% x 210 slippage
    r = S.position_stop_risk("long", 2, 105, 98, 5, 0.05)
    assert abs(r - (14 + 0.105)) < 1e-9
    assert S.position_stop_risk("short", 1, 100, None, 3, 0) == 3


# ---------------------------------------------------------------- New York midnight
def test_next_ny_midnight_standard_and_dst():
    # winter (EST, UTC-5)
    assert S.next_ny_midnight(utc(2026, 11, 30, 15, 0)) == utc(2026, 12, 1, 5, 0)
    # summer (EDT, UTC-4)
    assert S.next_ny_midnight(utc(2026, 7, 1, 15, 0)) == utc(2026, 7, 2, 4, 0)
    # spring forward: Sat 2026-03-07 (EST) -> midnight Sun 03-08 is still EST (05:00 UTC)
    assert S.next_ny_midnight(utc(2026, 3, 7, 20, 0)) == utc(2026, 3, 8, 5, 0)
    # Sun 2026-03-08 after the 02:00 jump -> Mon midnight is EDT (04:00 UTC)
    assert S.next_ny_midnight(utc(2026, 3, 8, 16, 0)) == utc(2026, 3, 9, 4, 0)
    # fall back: Sat 2026-10-31 (EDT) -> Sun 11-01 midnight EDT (04:00 UTC); Sun -> Mon EST (05:00 UTC)
    assert S.next_ny_midnight(utc(2026, 10, 31, 20, 0)) == utc(2026, 11, 1, 4, 0)
    assert S.next_ny_midnight(utc(2026, 11, 1, 16, 0)) == utc(2026, 11, 2, 5, 0)
    # 23:30 New York is still "today"
    assert S.next_ny_midnight(utc(2026, 12, 1, 4, 30)) == utc(2026, 12, 1, 5, 0)


# ---------------------------------------------------------------- EMA
def test_ema_closed_bars_only_and_direction():
    e = EmaTracker(3)
    for i, c in enumerate([10, 11, 12]):
        e.update({"openTime": i, "close": str(c), "isFinal": True}, 0)
    assert e.ready and abs(e.ema - 11.0) < 1e-12 and e.direction() == "long"
    e.update({"openTime": 3, "close": "5", "isFinal": False}, 0)   # forming bar does not move the EMA
    assert abs(e.ema - 11.0) < 1e-12 and e.last_price == 5.0
    e.update({"openTime": 4, "close": "6", "isFinal": False}, 0)   # new bar: bar 3 closed at 5 implicitly
    assert abs(e.ema - (0.5 * 5 + 0.5 * 11)) < 1e-12 and e.direction() == "short"
    e.update({"openTime": 3, "close": "99", "isFinal": True}, 0)   # stale replay ignored
    assert abs(e.ema - 8.0) < 1e-12


def test_ema_warm_from_history():
    e = EmaTracker(21)
    hist = [{"openTime": i, "close": str(100 + i), "isFinal": True} for i in range(25)]
    hist.append({"openTime": 25, "close": "90", "isFinal": False})
    e.warm(hist, 0)
    assert e.ready and e.last_close == 124 and e.direction() == "long" and e.last_price == 90
