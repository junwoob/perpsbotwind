"""Owner changes 2026-11-29 (evening): exit distance in points, trading hours (Sunday 18:00 - Friday 17:00
New York, daily break, Friday 16:55 flatten, DST edges), funded payout cycle (flatten at +$50, wait,
resume at step 0 once the payout is deducted, survives a restart)."""
import logging

from mfp_testkit import CFG, Env, utc

from mfp_bot import strategy as S
from mfp_bot.news import NewsGuard


def calls(e, since=0):
    return [c[0] for c in e.api.calls[since:]]


class Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, r):
        self.lines.append(r.getMessage())


def capture():
    lg = logging.getLogger("mfp.bot")
    h = Capture()
    old = lg.level
    lg.setLevel(logging.INFO)
    lg.addHandler(h)
    return lg, h, old


def release(lg, h, old):
    lg.removeHandler(h)
    lg.setLevel(old)


# ================================================================ 1. distance in points
def test_config_has_owner_distances():
    assert CFG["markets"]["NAS100"]["distance_points"] == 45
    assert CFG["markets"]["BTC"]["distance_points"] == 100


def test_plan_uses_points_over_percent():
    nas = {"size_step": 0.0001, "min_size": 0.0001, "min_notional": 10}
    room = S.Room(100000, 3.0, 3000, 6000, 100000)
    p = S.plan_entry(0, 100, 26000, 0.25, nas, room, 0, 20, 0.05, leverage=10, distance_points=45)
    assert p.ok and p.distance == 45 and p.size == 2.2222        # 100 / 45 floored to 0.0001
    p = S.plan_entry(0, 100, 26000, 0.25, nas, room, 0, 20, 0.05, leverage=10)
    assert p.distance == 65.0                                    # no points -> % still works


def test_engine_exits_at_45_points_and_btc_100(tmp_path):
    e = Env(tmp_path)
    e.markets["NAS100"]["distance_points"] = 45
    e.markets["BTC"]["distance_points"] = 100
    e.start()
    e.warm()
    e.tick()
    ex = e.exits("NAS100")
    assert abs(ex["take_profit"]["trigger_price"] - 26045) < 1e-6
    assert abs(ex["stop_loss"]["trigger_price"] - 25955) < 1e-6
    assert e.pos("NAS100")["size"] == 2.2222
    bx = e.exits("BTC")
    assert abs(bx["take_profit"]["trigger_price"] - 60100) < 1e-6 and abs(bx["stop_loss"]["trigger_price"] - 59900) < 1e-6
    assert e.pos("BTC")["size"] == 1.0                           # $100 / 100 points
    assert e.bot._notes("NAS100")["distance"] == 45


def test_resolve_markets_passes_points():
    from mfp_bot.main import resolve_markets
    rows = [{"market_id": "composite|XYZ100", "provider": "composite", "coin": "XYZ100", "size_step": 0.0001,
             "min_size": 0.0001, "min_notional": 10, "max_leverage": 12},
            {"market_id": "binance|BTCUSDT", "provider": "binance", "coin": "BTCUSDT", "size_step": 0.001,
             "min_size": 0.001, "min_notional": 10, "max_leverage": 10}]
    m = resolve_markets(CFG, rows)
    assert m["NAS100"]["distance_points"] == 45 and m["BTC"]["distance_points"] == 100


# ================================================================ 2. trading hours
def st(ts):
    return S.session(ts)[0]


def test_session_week_shape():
    # week of Mon 2026-11-30 (EST, UTC-5)
    assert st(utc(2026, 11, 30, 15, 0)) == "open"      # Mon 10:00
    assert st(utc(2026, 11, 30, 21, 59)) == "open"     # Mon 16:59
    assert st(utc(2026, 11, 30, 22, 0)) == "break"     # Mon 17:00
    assert st(utc(2026, 11, 30, 22, 59)) == "break"    # Mon 17:59
    assert st(utc(2026, 11, 30, 23, 0)) == "open"      # Mon 18:00
    assert st(utc(2026, 12, 3, 22, 30)) == "break"     # Thu 17:30
    assert st(utc(2026, 12, 4, 21, 54)) == "open"      # Fri 16:54
    assert st(utc(2026, 12, 4, 21, 55)) == "flatten"   # Fri 16:55
    assert st(utc(2026, 12, 4, 22, 0)) == "closed"     # Fri 17:00
    assert st(utc(2026, 12, 4, 23, 30)) == "closed"    # Fri 18:30 - no Friday evening session
    assert st(utc(2026, 12, 5, 15, 0)) == "closed"     # Saturday
    assert st(utc(2026, 12, 6, 22, 59)) == "closed"    # Sun 17:59
    assert st(utc(2026, 12, 6, 23, 0)) == "open"       # Sun 18:00
    assert st(utc(2026, 12, 7, 4, 0)) == "open"        # Sun 23:00 -> Mon


def test_session_dst_edges():
    # Sun 2026-03-08: clocks jump at 02:00, the week opens 18:00 EDT = 22:00 UTC (not 23:00)
    assert st(utc(2026, 3, 8, 21, 59)) == "closed"
    assert st(utc(2026, 3, 8, 22, 0)) == "open"
    # Fri 2026-03-06 is still EST: 16:55 = 21:55 UTC
    assert st(utc(2026, 3, 6, 21, 54)) == "open"
    assert st(utc(2026, 3, 6, 21, 55)) == "flatten"
    # Mon 2026-03-09 (EDT): daily break 17:00-18:00 = 21:00-22:00 UTC
    assert st(utc(2026, 3, 9, 20, 59)) == "open"
    assert st(utc(2026, 3, 9, 21, 0)) == "break"
    assert st(utc(2026, 3, 9, 22, 0)) == "open"
    # Fri 2026-10-30 (EDT): 16:55 = 20:55 UTC, 17:00 = 21:00 UTC
    assert st(utc(2026, 10, 30, 20, 54)) == "open"
    assert st(utc(2026, 10, 30, 20, 55)) == "flatten"
    assert st(utc(2026, 10, 30, 21, 0)) == "closed"
    # Sun 2026-11-01: clocks fall back at 02:00, the week opens 18:00 EST = 23:00 UTC (not 22:00)
    assert st(utc(2026, 11, 1, 22, 0)) == "closed"
    assert st(utc(2026, 11, 1, 22, 59)) == "closed"
    assert st(utc(2026, 11, 1, 23, 0)) == "open"


def test_friday_flatten_close_first_then_weekend_then_sunday_open(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 12, 4, 21, 50))   # Fri 16:50 New York
    e.start()
    e.warm()
    e.tick()
    assert e.pos("NAS100") is not None
    n = len(e.api.calls)
    e.clock.t = utc(2026, 12, 4, 21, 55)                                      # 16:55
    e.tick()
    names = calls(e, n)
    assert "close_all_positions" in names and "cancel_all_orders" in names
    assert names.index("close_all_positions") < names.index("cancel_all_orders")
    assert not e.api.positions and not e.api.orders
    creates = len(e.creates())
    e.tick(240)                                                               # to 16:59
    e.clock.t = utc(2026, 12, 5, 15, 0)                                       # Saturday
    e.tick(30)
    e.clock.t = utc(2026, 12, 6, 22, 59)                                      # Sun 17:59
    e.tick(30)
    assert len(e.creates()) == creates and not e.api.positions
    e.clock.t = utc(2026, 12, 6, 23, 0)                                       # Sun 18:00
    e.tick()
    assert e.pos("NAS100") is not None and len(e.creates()) == creates + 1


def test_daily_break_keeps_position_and_blocks_new_entries(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 11, 30, 21, 58))  # Mon 16:58 New York
    e.start()
    e.warm()
    e.tick()
    p = e.pos("NAS100")
    assert p is not None
    n = len(e.api.calls)
    e.clock.t = utc(2026, 11, 30, 22, 0, 5)                                  # 17:00:05, break
    e.tick(10)
    assert e.pos("NAS100") is not None                                       # kept, with its TP/SL
    assert "close_all_positions" not in calls(e, n) and "close_position" not in calls(e, n)
    assert set(e.exits("NAS100")) == {"take_profit", "stop_loss"}
    e.set_price("NAS100", p["entry_price"] + 66)                             # TP fills during the break
    assert e.pos("NAS100") is None
    creates = len(e.creates())
    e.tick(60)
    assert len(e.creates()) == creates                                       # no re-entry in the break
    e.clock.t = utc(2026, 11, 30, 23, 0)                                      # 18:00
    e.tick()
    assert len(e.creates()) == creates + 1 and e.pos("NAS100") is not None


def test_restart_on_weekend_with_open_position_flattens(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 12, 5, 15, 0))     # Saturday
    e.api.create_order({"market_id": "composite|XYZ100", "side": "buy", "size": 0.1, "leverage": 5,
                        "margin_mode": "cross"}, "manual")
    e.events.clear()
    e.start()
    e.warm()
    e.tick()
    assert not e.api.positions and not e.creates()[1:]


def test_hours_can_be_switched_off(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 12, 5, 15, 0), cfg={"trading_hours": {"enabled": False}})
    e.start()
    e.warm()
    e.tick()
    assert e.pos("NAS100") is not None


# ================================================================ 3. funded payout cycle
def funded(tmp_path, **kw):
    news = NewsGuard(False, 10, 2, fetch=lambda: [])
    e = Env(tmp_path, markets=("NAS100",), stage="funded", news=news, **kw)
    e.start()
    e.warm()
    return e


def test_payout_ready_flattens_and_waits_then_resumes_at_step0(tmp_path):
    lg, h, old = capture()
    try:
        e = funded(tmp_path)
        e.tick()
        p = e.pos("NAS100")
        assert p is not None
        e.bot.store.set_step("NAS100", 2)
        n = len(e.api.calls)
        e.set_price("NAS100", p["entry_price"] + 33, trigger=False)   # +1.5384*33 = +50.77 -> equity 100,050.77
        w = e.bot.store.data["payout_wait"]
        assert w and abs(w["threshold"] - 100050) < 1e-9
        names = calls(e, n)
        assert names.index("close_all_positions") < names.index("cancel_all_orders")
        assert not e.api.positions
        assert any("PAYOUT READY: request $50" in line for line in h.lines)
        creates = len(e.creates())
        e.tick(180)                                                    # waits: balance still above threshold
        assert len(e.creates()) == creates and e.bot.store.data["payout_wait"]
        e.api.balance -= 50.77                                         # the owner's payout is deducted
        e.tick(61)
        assert e.bot.store.data["payout_wait"] is None
        assert e.bot.store.step("NAS100") == 0
        assert e.pos("NAS100") is not None and len(e.creates()) == creates + 1
    finally:
        release(lg, h, old)


def test_payout_wait_survives_restart(tmp_path):
    e = funded(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 40, trigger=False)
    assert e.bot.store.data["payout_wait"]
    # owner opens something by hand; the bot restarts while waiting
    e.api.create_order({"market_id": "composite|XYZ100", "side": "buy", "size": 0.1, "leverage": 5,
                        "margin_mode": "cross"}, "manual")
    e.events.clear()
    news = NewsGuard(False, 10, 2, fetch=lambda: [])
    e2 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock, news=news)
    n = len(e.api.calls)
    e2.start()
    e2.warm()
    assert e2.bot.store.data["payout_wait"]                         # loaded from the state file
    assert "close_all_positions" in calls(e2, n) and not e.api.positions
    e2.tick(120)
    assert not [c for c in calls(e2, n) if c == "create_order"]
    e.api.balance = 100000.0                                         # payout deducted
    e2.tick(61)
    assert e2.bot.store.data["payout_wait"] is None and e2.pos("NAS100") is not None


def test_payout_close_slipped_below_threshold_still_waits_for_deduction(tmp_path):
    e = funded(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    e.prices["composite|XYZ100"] = p["entry_price"] + 33            # local equity crosses +$50 ...
    e.bot.ema["NAS100"].last_price = p["entry_price"] + 33
    e.prices["composite|XYZ100"] = p["entry_price"] + 30            # ... but the close fills at +$46
    e.bot.check_stops()
    e.pump()
    assert e.bot.store.data["payout_wait"] and e.api.balance < 100050
    e.tick(130)
    assert e.bot.store.data["payout_wait"] is not None              # nothing deducted yet: keep waiting
    e.api.balance -= 46.0
    e.tick(61)
    assert e.bot.store.data["payout_wait"] is None


def test_payout_cycle_off_on_evaluation(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), stage="evaluation")
    e.start()
    e.warm()
    e.tick()
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 40, trigger=False)
    assert e.bot.store.data["payout_wait"] is None and e.pos("NAS100") is not None
