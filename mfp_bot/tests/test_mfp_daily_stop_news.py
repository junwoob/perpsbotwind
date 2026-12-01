"""Daily-loss stop (trigger at buffer, flatten, no entries, resume at step 0 after New York midnight,
DST, restart while halted), max-drawdown stop, and the funded-account news window."""
from mfp_testkit import Env, utc

from mfp_bot.news import NewsGuard, parse_events


def started(tmp_path, start=None, **kw):
    e = Env(tmp_path, markets=("NAS100",), start=start, **kw)
    e.start()
    e.warm()
    return e


def test_trigger_from_local_feed_flattens_and_blocks(tmp_path):
    e = started(tmp_path)
    e.api.balance = 97000 + 200          # daily room $200 before the trade
    e.bot.refresh_account(force=True)
    e.tick()
    p = e.pos("NAS100")
    assert p is not None and e.bot.store.step("NAS100") == 0
    e.bot.store.set_step("NAS100", 2)    # mid-ladder, to check the resume resets it
    # price gaps far through the stop; the server has not triggered it yet (no on_price)
    e.set_price("NAS100", p["entry_price"] - 120, trigger=False)   # loss 1.5384*120 = 184.6 -> room 15.4
    h = e.bot.store.data["halt"]
    assert h and h["kind"] == "daily"
    names = [c[0] for c in e.api.calls]
    assert names.index("close_all_positions") < names.index("cancel_all_orders")   # close first, then cancel
    assert not e.api.positions and not e.api.orders
    n = len(e.creates())
    e.tick(60)
    assert len(e.creates()) == n         # no entries while halted
    assert h["until"] == utc(2026, 12, 1, 5, 0)   # next 00:00 New York (EST)


def test_trigger_from_account_get(tmp_path):
    e = started(tmp_path)
    e.tick()
    assert e.pos("NAS100")
    e.api.balance = 97000 + 15           # realized loss elsewhere, seen only via GET /v1/accounts/{id}
    e.tick(6)                             # account confirm every 5 s while a position is open
    assert e.bot.store.data["halt"]["kind"] == "daily"
    assert not e.api.positions


def test_buffer_boundary(tmp_path):
    e = started(tmp_path)
    e.api.balance = 97000 + 20.01
    e.tick(6)
    assert not e.bot.store.data["halt"]
    e.api.balance = 97000 + 20.0         # exactly at the buffer -> stop (<=)
    e.tick(61)
    assert e.bot.store.data["halt"]["kind"] == "daily"


def test_resume_at_step0_after_ny_midnight(tmp_path):
    e = started(tmp_path)
    e.bot.store.set_step("NAS100", 3)
    e.api.balance = 97000 + 10
    e.tick(61)
    assert e.bot.store.data["halt"]
    # 23:59:58 New York: still halted
    e.clock.t = utc(2026, 12, 1, 4, 59, 58)
    e.api.balance = 97000 + 10
    e.tick()
    assert e.bot.store.data["halt"] and not e.api.positions
    # the firm's day rolls: new floor from the new day-start balance
    e.api.new_day()
    e.tick(3)                             # 00:00:01 New York
    assert e.bot.store.data["halt"] is None
    assert e.bot.store.step("NAS100") == 0
    assert e.pos("NAS100") is not None


def test_resume_across_dst_spring(tmp_path):
    # halt on Saturday 2026-03-07 15:00 New York (EST); Sunday midnight is 05:00 UTC
    e = started(tmp_path, start=utc(2026, 3, 7, 20, 0))
    e.api.balance = 97000 + 10
    e.tick(61)
    h = e.bot.store.data["halt"]
    assert h["until"] == utc(2026, 3, 8, 5, 0)
    e.clock.t = utc(2026, 3, 8, 4, 59, 0)   # 23:59 EST
    e.tick()
    assert e.bot.store.data["halt"]
    e.api.balance = 100000.0
    e.api.new_day()
    e.clock.t = utc(2026, 3, 8, 5, 0, 0)
    e.tick()
    assert e.bot.store.data["halt"] is None
    # halt again on Sunday afternoon (now EDT): Monday midnight is 04:00 UTC
    e.clock.t = utc(2026, 3, 8, 18, 0, 0)
    e.api.balance = 97000 + 10
    e.tick(61)
    assert e.bot.store.data["halt"]["until"] == utc(2026, 3, 9, 4, 0)


def test_resume_across_dst_fall(tmp_path):
    e = started(tmp_path, start=utc(2026, 11, 1, 17, 0))  # Sun 2026-11-01 12:00 EST (day DST ended)
    e.api.balance = 97000 + 10
    e.tick(61)
    assert e.bot.store.data["halt"]["until"] == utc(2026, 11, 2, 5, 0)
    e2 = started(tmp_path, start=utc(2026, 10, 31, 17, 0), state_name="s2.json")  # Sat, still EDT
    e2.api.balance = 97000 + 10
    e2.tick(61)
    assert e2.bot.store.data["halt"]["until"] == utc(2026, 11, 1, 4, 0)


def test_restart_while_halted(tmp_path):
    e = started(tmp_path)
    e.tick()
    e.api.balance = 97000 + 15
    e.tick(6)
    assert e.bot.store.data["halt"]["kind"] == "daily"
    # someone opens a position by hand while the bot is down; then the bot restarts
    e.api.balance = 97000 + 500
    e.api.create_order({"market_id": "composite|XYZ100", "side": "buy", "size": 0.1, "leverage": 5,
                        "margin_mode": "cross"}, "manual")
    e.events.clear()
    e2 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock)
    calls_before = len(e.api.calls)
    e2.start()
    e2.warm()
    assert e2.bot.store.data["halt"]["kind"] == "daily"        # survived the restart
    assert ("close_all_positions",) in e.api.calls[calls_before:]
    assert not e.api.positions
    e2.tick(30)
    assert not e.api.positions and not [c for c in e.api.calls[calls_before:] if c[0] == "create_order"]
    e2.api.new_day()
    e2.clock.t = utc(2026, 12, 1, 5, 0, 1)
    e2.tick()
    assert e2.bot.store.data["halt"] is None and e2.pos("NAS100") is not None


def test_max_drawdown_stop_needs_manual_restart(tmp_path):
    e = started(tmp_path)
    e.api.balance = 94000 + 10            # max-drawdown floor 94,000 (6%); daily room irrelevant
    e.api.day_start_balance = 94000 + 3000
    e.tick(61)
    h = e.bot.store.data["halt"]
    assert h["kind"] == "drawdown" and h["until"] is None
    n = len(e.creates())
    e.clock.t = utc(2026, 12, 2, 6, 0)    # past midnight: still halted
    e.api.balance = 97000
    e.tick()
    assert e.bot.store.data["halt"]["kind"] == "drawdown" and len(e.creates()) == n
    # restart without --clear-halt: still halted
    e2 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock)
    e2.start()
    e2.warm()
    e2.tick(3)
    assert e2.bot.store.data["halt"]["kind"] == "drawdown"
    # owner restarts with --clear-halt
    e3 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock, clear_drawdown_halt=True)
    e3.start()
    e3.warm()
    e3.tick()
    assert e3.bot.store.data["halt"] is None and e3.pos("NAS100") is not None


# ---------------------------------------------------------------- news
EVENT_T = utc(2026, 12, 4, 13, 30)  # NFP 08:30 New York
ROWS = [{"title": "Non-Farm Employment Change", "country": "USD", "date": "2026-12-04T08:30:00-05:00",
         "impact": "High"},
        {"title": "German thing", "country": "EUR", "date": "2026-12-04T08:00:00-05:00", "impact": "High"},
        {"title": "Minor USD", "country": "USD", "date": "2026-12-03T10:00:00-05:00", "impact": "Low"}]


def test_news_parse():
    ev = parse_events(ROWS)
    assert len(ev) == 1 and ev[0][0] == EVENT_T


def test_news_window_edges():
    g = NewsGuard(True, 10, 2, fetch=lambda: ROWS)
    assert not g.blocked(EVENT_T - 601)[0]
    assert g.blocked(EVENT_T - 599)[0]
    assert g.blocked(EVENT_T + 119)[0]
    assert not g.blocked(EVENT_T + 121)[0]


def test_news_off_when_not_funded():
    g = NewsGuard(False, 10, 2, fetch=lambda: ROWS)
    assert not g.blocked(EVENT_T)[0]


def test_news_unreadable_blocks_funded():
    def boom():
        raise OSError("down")
    g = NewsGuard(True, 10, 2, fetch=boom)
    b, why = g.blocked(EVENT_T - 86400)
    assert b and "unavailable" in why


def test_funded_account_waits_out_news(tmp_path):
    news = NewsGuard(False, 10, 2, fetch=lambda: ROWS)
    e = Env(tmp_path, markets=("NAS100",), start=EVENT_T - 300, stage="funded", news=news)
    e.start()
    assert news.enabled
    e.warm()
    e.tick(60)
    assert not e.creates()                # inside the window: no entry
    e.clock.t = EVENT_T + 121
    e.tick()
    assert len(e.creates()) == 1


def test_evaluation_account_ignores_news(tmp_path):
    news = NewsGuard(False, 10, 2, fetch=lambda: ROWS)
    e = Env(tmp_path, markets=("NAS100",), start=EVENT_T - 300, stage="evaluation", news=news)
    e.start()
    e.warm()
    e.tick()
    assert not news.enabled and len(e.creates()) == 1
