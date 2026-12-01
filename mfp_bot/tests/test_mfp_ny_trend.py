"""New York session trend (owner 2026-12-01): 09:30-16:00 New York Mon-Fri the entry side comes from EMA(21) of closed
1-minute candles; all other hours from EMA(21) of closed 5-minute candles. Open positions are never touched."""
import asyncio
import json
import logging
import sys
import types

from mfp_testkit import BASE_PRICE, LIVE_CFG, Env, utc

from mfp_bot import strategy as S
from mfp_bot.feed import EmaTracker, MarketFeed

NY_ON = {"ny_session_trend": dict(LIVE_CFG["ny_session_trend"], enabled=True)}
NY_OFF = {"ny_session_trend": dict(LIVE_CFG["ny_session_trend"], enabled=False)}

# Monday 2026-11-30 is EST (UTC-5); Monday 2026-06-15 is EDT (UTC-4)
EST_0930 = utc(2026, 11, 30, 14, 30)
EST_1600 = utc(2026, 11, 30, 21, 0)
EDT_0930 = utc(2026, 6, 15, 13, 30)
EDT_1600 = utc(2026, 6, 15, 20, 0)


def bars(now, step_s, trend, n=40, base=26000.0, label=None):
    """n closed bars on the step grid ending before `now`, then the forming bar. Last close is `base`."""
    sgn = 1 if trend == "long" else -1
    cur = int(now // step_s) * step_s
    out = []
    for i in range(n):
        ot = cur - (n - i) * step_s
        c = {"openTime": int(ot * 1000), "close": str(base * (1 + sgn * 0.0005 * (i - (n - 1)))), "isFinal": True}
        if label:
            c["interval"] = label
        out.append(c)
    out.append({"openTime": int(cur * 1000), "close": str(base), "isFinal": False})
    return out


def warm(e, t5="long", t1="short", with_1m=True):
    for k in e.markets:
        e.bot.handle(("history", k, bars(e.clock(), 300, t5, base=BASE_PRICE[k]), "5m"))
        if with_1m:
            e.bot.handle(("history", k, bars(e.clock(), 60, t1, base=BASE_PRICE[k]), "1m"))
    e.pump()


def env(tmp_path, start, cfg=NY_ON, **kw):
    e = Env(tmp_path, start=start, cfg=cfg, markets=("NAS100",), **kw)
    e.start()
    return e


def tick(e, n=1):
    """Like Env.tick, but keeps BOTH trackers' prices fresh."""
    for _ in range(n):
        e.clock.advance(1.0)
        for k in e.markets:
            e.bot.ema[k].last_price_at = e.clock()
            if k in e.bot.ema_ny:
                e.bot.ema_ny[k].last_price_at = e.clock()
        e.bot.tick()
        e.pump()


class _Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, r):
        self.lines.append((r.levelno, r.getMessage()))

    def __enter__(self):
        self.lg = logging.getLogger("mfp")
        self.old = self.lg.level
        self.lg.setLevel(logging.DEBUG)
        self.lg.addHandler(self)
        return self

    def __exit__(self, *a):
        self.lg.removeHandler(self)
        self.lg.setLevel(self.old)


# ------------------------------------------------------------------ window
def test_window_edges_est_and_edt():
    for open_, close_ in ((EST_0930, EST_1600), (EDT_0930, EDT_1600)):
        assert not S.in_ny_window(open_ - 1)      # 09:29:59
        assert not S.in_ny_window(open_ - 0.5)    # 09:29:59.5
        assert S.in_ny_window(open_)              # 09:30:00
        assert S.in_ny_window(close_ - 1)         # 15:59:59
        assert not S.in_ny_window(close_)         # 16:00:00


def test_weekends_are_outside_the_window():
    assert not S.in_ny_window(utc(2026, 11, 28, 15, 0))   # Saturday 10:00 EST
    assert not S.in_ny_window(utc(2026, 11, 29, 15, 0))   # Sunday 10:00 EST
    assert not S.in_ny_window(utc(2026, 6, 14, 14, 0))    # Sunday 10:00 EDT
    assert S.in_ny_window(utc(2026, 12, 4, 15, 0))        # Friday 10:00 EST


# ------------------------------------------------------------------ side selection
def test_inside_window_follows_1m_even_when_5m_disagrees(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))           # Monday 10:00 EST
    warm(e, t5="long", t1="short")
    assert e.bot.ema["NAS100"].direction() == "long" and e.bot.ema_ny["NAS100"].direction() == "short"
    tick(e)
    assert len(e.creates()) == 1 and e.pos("NAS100")["side"] == "short"


def test_outside_window_follows_5m(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 13, 0))           # Monday 08:00 EST
    warm(e, t5="long", t1="short")
    tick(e)
    assert e.pos("NAS100")["side"] == "long"
    e2 = env(tmp_path, utc(2026, 11, 30, 23, 30), state_name="s2.json")   # Monday 18:30 EST (after the break)
    warm(e2, t5="short", t1="long")
    tick(e2)
    assert e2.pos("NAS100")["side"] == "short"


def _side_at(tmp_path, name, t_entry):
    """Entry side with the clock at exactly t_entry (5m says long, 1m says short)."""
    e = env(tmp_path, t_entry - 1, state_name=name)
    warm(e, t5="long", t1="short")
    tick(e)                                               # clock -> t_entry, then the entry
    assert e.clock() == t_entry
    return e.pos("NAS100")["side"]


def test_engine_window_edges_est_and_edt(tmp_path):
    for i, (open_, close_) in enumerate(((EST_0930, EST_1600), (EDT_0930, EDT_1600))):
        assert _side_at(tmp_path, f"a{i}.json", open_ - 1) == "long"     # 09:29:59 -> 5m
        assert _side_at(tmp_path, f"b{i}.json", open_) == "short"        # 09:30:00 -> 1m
        assert _side_at(tmp_path, f"c{i}.json", close_ - 1) == "short"   # 15:59:59 -> 1m
        assert _side_at(tmp_path, f"d{i}.json", close_) == "long"        # 16:00:00 -> 5m


def test_weekend_sunday_evening_uses_5m(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 0, 0))            # Sunday 19:00 EST: market open, not the NY session
    warm(e, t5="short", t1="long")
    tick(e)
    assert e.bot.trend_source() == "base"
    assert e.pos("NAS100")["side"] == "short"
    e.clock.t = utc(2026, 11, 29, 15, 0)                  # Sunday 10:00 EST
    assert e.bot.trend_source() == "base"


def test_fallback_to_5m_when_1m_not_warm_logged_once(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))
    with _Logs() as L:
        warm(e, t5="long", with_1m=False)
        assert not e.bot.ema_ny["NAS100"].ready
        tick(e)
        assert e.pos("NAS100")["side"] == "long"          # from the 5m EMA
        e.bot.trend_tracker("NAS100")
        e.bot.trend_tracker("NAS100")
    fb = [m for _, m in L.lines if "not warm yet" in m]
    assert len(fb) == 1, fb
    ent = [m for _, m in L.lines if "ENTER" in m]
    assert ent and "5m EMA(21) (fallback)" in ent[0]


def test_fallback_when_1m_warm_but_too_few_bars(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))
    warm(e, t5="short", with_1m=False)
    e.bot.handle(("history", "NAS100", bars(e.clock(), 60, "long", n=10), "1m"))   # 10 < 21 bars: not ready
    tick(e)
    assert e.pos("NAS100")["side"] == "short"


def test_fallback_when_1m_price_stale(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))
    warm(e, t5="long", t1="short")
    e.bot.ema_ny["NAS100"].last_price_at = e.clock() - 10 * float(e.cfg["price_stale_sec"])
    _, src = e.bot.trend_tracker("NAS100")
    assert "fallback" in src
    e.clock.advance(1)
    e.bot.ema["NAS100"].last_price_at = e.clock()
    e.bot.tick()
    e.pump()
    assert e.pos("NAS100")["side"] == "long"


def test_entry_log_names_the_trend_source(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))
    with _Logs() as L:
        warm(e, t5="long", t1="short")
        tick(e)
    ent = [m for _, m in L.lines if "ENTER" in m]
    assert ent and "trend 1m EMA(21)" in ent[0] and "fallback" not in ent[0]


# ------------------------------------------------------------------ routing
def test_1m_candle_never_moves_5m_ema_and_reverse(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 2, 30))
    warm(e)
    b5, b1 = e.bot.ema["NAS100"], e.bot.ema_ny["NAS100"]
    s5 = (b5.ema, b5.last_close, b5.last_closed_open_time)
    s1 = (b1.ema, b1.last_close, b1.last_closed_open_time)
    t = int(e.clock() // 60) * 60
    # 1m candles (final, then the next bar) -> only the 1m tracker moves
    e.bot.handle(("candle", "NAS100", {"openTime": t * 1000, "close": "26100", "isFinal": True}, "1m"))
    e.bot.handle(("candle", "NAS100", {"openTime": (t + 60) * 1000, "close": "26101", "isFinal": False}, "1m"))
    assert (b5.ema, b5.last_close, b5.last_closed_open_time) == s5
    assert b1.ema != s1[0] and b1.last_close == 26100.0
    s1 = (b1.ema, b1.last_close, b1.last_closed_open_time)
    # a 5m candle -> only the 5m tracker moves
    t5 = int(e.clock() // 300) * 300
    e.bot.handle(("candle", "NAS100", {"openTime": t5 * 1000, "close": "25000", "isFinal": True}, "5m"))
    assert (b1.ema, b1.last_close, b1.last_closed_open_time) == s1
    assert b5.last_close == 25000.0 and b5.ema != s5[0]


def test_mislabelled_1m_candle_refused_by_5m_grid(tmp_path):
    """Belt and braces: even if a 1m bar (openTime off the 5-minute grid) were routed as 5m it cannot move the EMA."""
    e = env(tmp_path, utc(2026, 11, 30, 15, 2, 30))
    warm(e)
    b5 = e.bot.ema["NAS100"]
    s5 = (b5.ema, b5.last_close, b5.last_closed_open_time, b5.last_price)
    t = int(e.clock() // 300) * 300 + 120                 # 10:02, a 1m bar open time
    e.bot.handle(("candle", "NAS100", {"openTime": t * 1000, "close": "1", "isFinal": True}, "5m"))
    assert (b5.ema, b5.last_close, b5.last_closed_open_time, b5.last_price) == s5
    assert b5.rejected == 1


def test_unknown_interval_feeds_nothing(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))
    warm(e)
    s = (e.bot.ema["NAS100"].ema, e.bot.ema_ny["NAS100"].ema)
    e.bot.handle(("candle", "NAS100", {"openTime": 0, "close": "1", "isFinal": True}, "15m"))
    assert (e.bot.ema["NAS100"].ema, e.bot.ema_ny["NAS100"].ema) == s


def test_three_tuple_events_go_to_5m(tmp_path):
    """Old-style events without an interval are the base 5m interval."""
    e = env(tmp_path, utc(2026, 11, 30, 15, 0))
    e.bot.handle(("history", "NAS100", bars(e.clock(), 300, "long")))
    assert e.bot.ema["NAS100"].ready and not e.bot.ema_ny["NAS100"].ready


class _FakeWs:
    """Answers every history request and subscription; then pushes one 5m and one 1m event per market."""

    def __init__(self, feed, now):
        self.feed, self.now, self.sent, self.out = feed, now, [], []
        self.response = types.SimpleNamespace(headers={"X-Developer-Feed-Auth": "authenticated"})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send(self, raw):
        m = json.loads(raw)
        self.sent.append(m)
        if m.get("method") == "candles.history":
            step = 300 if m["payload"]["interval"] == "5m" else 60
            self.out.append({"op": "res", "id": m["id"], "result": bars(self.now, step, "long")})
        elif m.get("op") == "sub":
            iv = m["payload"]["intervals"][0]
            self.out.append({"op": "sub_ok", "id": m["id"], "sub": f"S{m['id']}"})
            t = int(self.now // 300) * 300 + (120 if iv == "1m" else 0)
            self.out.append({"op": "events", "sub": f"S{m['id']}", "events": [
                {"type": "candle", "openTime": t * 1000, "close": "123" if iv == "1m" else "555",
                 "isFinal": False}]})

    async def recv(self):
        if self.out:
            return json.dumps(self.out.pop(0))
        self.feed.stopped = True
        return json.dumps({"op": "end"})


def test_feed_subscribes_both_intervals_and_tags_each_event():
    now = utc(2026, 11, 30, 15, 2, 30)
    got = []
    feed = MarketFeed({"NAS100": {"provider": "composite", "coin": "XYZ100"},
                       "BTC": {"provider": "binance", "coin": "BTCUSDT"}}, ["5m", "1m"], 200, got.append)
    holder = {}

    def connect(url, **kw):
        holder["ws"] = _FakeWs(feed, now)
        return holder["ws"]

    fake = types.ModuleType("websockets")
    fake.connect = connect
    old = sys.modules.get("websockets")
    sys.modules["websockets"] = fake
    try:
        asyncio.run(feed.run())
    finally:
        if old is not None:
            sys.modules["websockets"] = old
        else:
            sys.modules.pop("websockets", None)
    ws = holder["ws"]
    hist = [(m["payload"]["symbol"], m["payload"]["interval"], m["payload"]["limit"]) for m in ws.sent
            if m.get("method") == "candles.history"]
    subs = [(m["payload"]["symbols"][0], m["payload"]["intervals"]) for m in ws.sent if m.get("op") == "sub"]
    assert sorted(hist) == sorted([("XYZ100", "5m", 200), ("XYZ100", "1m", 200),
                                   ("BTCUSDT", "5m", 200), ("BTCUSDT", "1m", 200)])
    assert sorted(subs) == sorted([("XYZ100", ["5m"]), ("XYZ100", ["1m"]), ("BTCUSDT", ["5m"]), ("BTCUSDT", ["1m"])])
    hev = sorted((ev[1], ev[3]) for ev in got if ev[0] == "history")
    assert hev == [("BTC", "1m"), ("BTC", "5m"), ("NAS100", "1m"), ("NAS100", "5m")]
    cev = [ev for ev in got if ev[0] == "candle"]
    assert len(cev) == 4
    for ev in cev:   # each candle tagged with the interval of the subscription it came on
        assert ev[2]["close"] == ("123" if ev[3] == "1m" else "555")


def test_feed_drops_event_naming_another_interval():
    rows = [{"openTime": 0, "close": "1", "interval": "1m"}, {"openTime": 0, "close": "2", "interval": "5m"},
            {"openTime": 0, "close": "3"}, {"openTime": 0, "close": "4", "interval": "weird"}]
    kept = MarketFeed._same_interval(rows, "5m", "NAS100")
    assert [r["close"] for r in kept] == ["2", "3", "4"]


def test_feed_single_interval_is_old_subscription():
    feed = MarketFeed({"NAS100": {"provider": "composite", "coin": "XYZ100"}}, "5m", 200, lambda ev: None)
    assert feed.intervals == ["5m"] and feed.interval == "5m"
    feed2 = MarketFeed({}, ["5m", "1m", "5m"], 200, lambda ev: None)
    assert feed2.intervals == ["5m", "1m"]


# ------------------------------------------------------------------ mark price
def test_mark_uses_freshest_tracker_and_stays_fresh(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 2, 30))
    warm(e)
    b5, b1 = e.bot.ema["NAS100"], e.bot.ema_ny["NAS100"]
    assert e.bot.mark("NAS100") == b5.last_price          # tie -> the 5m tracker
    e.clock.advance(5)
    t = int(e.clock() // 60) * 60
    e.bot.handle(("candle", "NAS100", {"openTime": t * 1000, "close": "26010", "isFinal": False}, "1m"))
    assert e.bot.mark("NAS100") == 26010.0 and e.bot.price_fresh("NAS100")
    e.clock.advance(5)
    t5 = int(e.clock() // 300) * 300
    e.bot.handle(("candle", "NAS100", {"openTime": t5 * 1000, "close": "26011", "isFinal": False}, "5m"))
    assert e.bot.mark("NAS100") == 26011.0 and e.bot.price_fresh("NAS100")
    # the 5m subscription goes quiet; 1m keeps coming -> still fresh
    e.clock.advance(float(e.cfg["price_stale_sec"]) + 10)
    t = int(e.clock() // 60) * 60
    e.bot.handle(("candle", "NAS100", {"openTime": t * 1000, "close": "26012", "isFinal": False}, "1m"))
    assert e.bot.mark("NAS100") == 26012.0 and e.bot.price_fresh("NAS100")


# ------------------------------------------------------------------ switch: logs only, positions untouched
def test_switch_at_0930_and_1600_logs_and_keeps_open_position(tmp_path):
    e = env(tmp_path, EST_0930 - 2)
    with _Logs() as L:
        warm(e, t5="long", t1="short")
        tick(e)                                           # 09:29:59 -> long from 5m
        p = e.pos("NAS100")
        assert p["side"] == "long" and len(e.creates()) == 1
        tick(e)                                           # 09:30:00 -> 1m says short
        assert e.pos("NAS100")["id"] == p["id"] and e.pos("NAS100")["side"] == "long"
        assert len(e.creates()) == 1
        assert not [c for c in e.api.calls if c[0] in ("close_position", "close_all_positions")]
        sw = [m for lv, m in L.lines if "DECISION trend source" in m]
        assert len(sw) == 1 and "1m EMA(21)" in sw[0]
        tick(e, 5)
        assert len([m for _, m in L.lines if "DECISION trend source" in m]) == 1   # logged once
        # the trade closes at its TP -> the NEXT entry follows the 1m EMA
        e.set_price("NAS100", p["entry_price"] + 66)
        assert e.pos("NAS100")["side"] == "short" and len(e.creates()) == 2
        # 16:00 -> back to 5m, logged; the open short is kept
        e.clock.t = EST_1600 - 1
        q = e.pos("NAS100")
        tick(e)
        assert e.pos("NAS100")["id"] == q["id"]
        sw = [m for _, m in L.lines if "DECISION trend source" in m]
        assert len(sw) == 2 and "5m EMA(21)" in sw[1] and "ended at 16:00" in sw[1]


def test_1m_bar_closes_log_at_debug_5m_at_info(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 2, 30))
    with _Logs() as L:
        warm(e)
        t = int(e.clock() // 60) * 60
        for i in range(3):
            e.bot.handle(("candle", "NAS100", {"openTime": (t + 60 * i) * 1000, "close": "26000",
                                               "isFinal": True}, "1m"))
        t5 = int(e.clock() // 300) * 300
        e.bot.handle(("candle", "NAS100", {"openTime": t5 * 1000, "close": "26000", "isFinal": True}, "5m"))
    one = [lv for lv, m in L.lines if "1m bar closed" in m]
    five = [lv for lv, m in L.lines if "5m bar closed" in m]
    assert one == [logging.INFO, logging.DEBUG, logging.DEBUG]
    assert five == [logging.INFO]


# ------------------------------------------------------------------ disabled = old behaviour
def test_disabled_is_old_behaviour(tmp_path):
    e = env(tmp_path, utc(2026, 11, 30, 15, 0), cfg=NY_OFF)    # inside the NY window
    assert not e.bot.ny_on and e.bot.ema_ny == {}
    assert e.bot.ema["NAS100"].grid_ms is None                 # no openTime grid check either
    with _Logs() as L:
        warm(e, t5="long", t1="short")                         # the 1m history is ignored
        tick(e, 3)
    assert e.pos("NAS100")["side"] == "long"
    assert not [m for _, m in L.lines if "trend source" in m]
    assert e.bot.trend_source() == "base"


def test_missing_config_key_is_off(tmp_path):
    cfg = {k: v for k, v in NY_ON.items()}
    e = Env(tmp_path, start=utc(2026, 11, 30, 15, 0), cfg=cfg, markets=("NAS100",))
    del e.bot.cfg["ny_session_trend"]
    assert e.bot.ny_trend_cfg()["enabled"] is False


def test_live_config_has_ny_trend_on():
    ny = LIVE_CFG["ny_session_trend"]
    assert ny == {"enabled": True, "interval": "1m", "ema_period": 21, "start": "09:30", "end": "16:00"}
    assert LIVE_CFG["candle_interval"] == "5m" and LIVE_CFG["history_candles"] >= 3 * ny["ema_period"]


def test_ema_tracker_grid():
    t = EmaTracker(3, 300000)
    t.update({"openTime": 60000, "close": "1", "isFinal": True}, 0)
    assert t.rejected == 1 and t.last_close is None and t.last_price is None
    t.update({"openTime": 300000, "close": "2", "isFinal": True}, 0)
    assert t.last_close == 2.0
