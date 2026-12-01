"""Trailing stop, owner 2026-12-01: "trail the SL below the most recent low whenever it gets to 0.5 RR, and just count it
as a win, and continue trailing behind current price until it reaches TP or the trailed stop."

Config trail_at_r (0.5): once the feed mark is up 0.5 x D the trail is ON; the server stop-loss then follows the newest
confirmed 1m swing low - trail_buffer_points (long; short = swing high + buffer), only ever tighter, never past the mark.
A trailed trade is a WIN only if it made >= $1 (trail_min_win_usd); breakeven or a loss is a LOSS (owner 2026-12-02). Fake SimApi and a recording notifier only.
"""
import logging
from pathlib import Path

from mfp_testkit import LIVE_CFG, Clock, Env, utc

from mfp_bot.feed import BarHistory
from mfp_bot.notify import Notifier

D = 45.0
TRAIL = {"trail_at_r": 0.5, "trail_to": "swing", "trail_swing_bars": 2, "trail_buffer_points": 1.0,
         "trail_min_gap_points": 1.0, "trail_min_win_usd": 1.0}   # swing mode (the original rule); prev_wick tests below
WIN = {"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375}
FUNDED = {"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375,
          "funded": {"ladder_mode": "loss", "base_risk_pct": 0.2}}


class Rec:
    def __init__(self):
        self.closes = []

    def close(self, market, side, entry, exit_price, pnl, fees, next_step, equity, reason=""):
        self.closes.append({"market": market, "pnl": pnl, "next_step": next_step, "reason": reason})

    def __getattr__(self, name):
        return lambda *a, **k: None


class _Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, r):
        self.lines.append(r.getMessage())

    def __enter__(self):
        self.lg = logging.getLogger("mfp")
        self.old = self.lg.level
        self.lg.setLevel(logging.DEBUG)
        self.lg.addHandler(self)
        return self

    def __exit__(self, *a):
        self.lg.removeHandler(self)
        self.lg.setLevel(self.old)


def candle(t, h, lo, final=True):
    return {"openTime": t, "open": str((h + lo) / 2), "high": str(h), "low": str(lo), "close": str((h + lo) / 2),
            "isFinal": final}


def history_1m(e, level=None):
    """20 flat closed 1m bars (equal lows and highs: no swing) plus the forming bar."""
    level = 26000.0 if level is None else level
    t0 = int(e.clock() // 60) * 60000 - 20 * 60000
    rows = [candle(t0 + i * 60000, level + 3, level - 3) for i in range(20)]
    rows.append(candle(t0 + 20 * 60000, level + 3, level - 3, final=False))
    e.bot.handle(("history", "NAS100", rows, "1m"))
    e.t1m = t0 + 20 * 60000


def push(e, lows=None, highs=None, spread=3.0):
    """Closed 1m bars with the given lows (highs = low + spread) or highs (lows = high - spread)."""
    vals = lows if lows is not None else highs
    for v in vals:
        h, lo = (v + spread, v) if lows is not None else (v, v - spread)
        e.bot.handle(("candle", "NAS100", candle(e.t1m, h, lo), "1m"))
        e.t1m += 60000
    # the next (forming) bar: closes the last one and is not itself a bar yet
    e.bot.handle(("candle", "NAS100", candle(e.t1m, h, lo, final=False), "1m"))


def env(tmp_path, cfg=None, trend="long", stage="evaluation", **kw):
    """One NAS100 position open (D = 45 points), exits verified, 1m bar history loaded (no swing yet)."""
    c = dict(TRAIL)
    c.update(cfg or {})
    rec = kw.pop("notifier", None) or Rec()
    e = Env(tmp_path, markets=("NAS100",), cfg=c, trend=trend, stage=stage, notifier=rec, **kw)
    e.markets["NAS100"]["distance_points"] = D
    e.rec = rec
    e.start()
    e.warm()
    history_1m(e)
    e.tick()
    e.tick(4)
    assert e.pos("NAS100") is not None and e.bot.exit_checked.get("NAS100")
    return e


def puts(e):
    return [c for c in e.api.calls if c[0] == "put_exit_orders"]


def sl(e):
    return e.exits("NAS100")["stop_loss"]["trigger_price"]


def tp(e):
    return e.exits("NAS100")["take_profit"]["trigger_price"]


def notes(e):
    return e.bot.store.data["positions"]["NAS100"]


def activate(e):
    p = e.pos("NAS100")
    sgn = 1 if p["side"] == "long" else -1
    e.set_price("NAS100", p["entry_price"] + sgn * 0.5 * D)
    e.tick()
    assert notes(e).get("trail_on") is True
    return p


def fresh_position(e):
    e.tick(11)
    assert e.pos("NAS100") is not None and e.bot.exit_checked.get("NAS100")
    return e.pos("NAS100")


# ---------------------------------------------------------------- config
def test_live_config_has_trail_on():
    assert LIVE_CFG["trail_at_r"] == 0.5 and LIVE_CFG["trail_swing_bars"] == 2
    assert LIVE_CFG["trail_to"] == "prev_wick" and LIVE_CFG["trail_buffer_points"] == 0.0
    assert LIVE_CFG["trail_min_gap_points"] == 0.5 and LIVE_CFG["trail_min_win_usd"] == 1.0
    assert "trail_counts_as_win" not in LIVE_CFG


def test_testkit_default_is_off(tmp_path):
    e = Env(tmp_path, markets=("NAS100",))
    assert e.bot.trail_r() == 0.0 and e.bot.bars == {}


# ---------------------------------------------------------------- swing definition
def test_swing_low_needs_k_closed_bars_each_side_and_strict():
    b = BarHistory(60, 60000)
    lows = [10, 9, 7, 8, 9]
    for i, lo in enumerate(lows[:4]):
        b.update(candle(i * 60000, lo + 3, lo))
    assert b.last_swing("low", 2) is None                  # only 1 closed bar after the 7: not confirmed
    b.update(candle(4 * 60000, 12, 9))
    assert b.last_swing("low", 2) == (2 * 60000, 7.0)      # confirmed 2 bars later
    b2 = BarHistory(60, 60000)
    for i, lo in enumerate([10, 7, 7, 8, 9, 10]):          # a tie with a neighbour is no swing
        b2.update(candle(i * 60000, lo + 3, lo))
    assert b2.last_swing("low", 2) is None


def test_swing_high_mirror_and_newest_wins():
    b = BarHistory(60, 60000)
    for i, h in enumerate([1, 2, 5, 3, 2, 4, 6, 4, 3]):
        b.update(candle(i * 60000, h, h - 3))
    assert b.last_swing("high", 2) == (6 * 60000, 6.0)     # newest of the two swing highs (5 and 6)


def test_bar_history_closed_bars_only_and_grid():
    b = BarHistory(3, 60000)
    b.update(candle(0, 5, 1, final=False))
    assert b.bars == []                                    # forming: not a bar yet
    b.update(candle(0, 6, 0, final=False))
    b.update(candle(60000, 4, 2, final=False))             # moved on: the last state of bar 0 is its close
    assert b.bars == [{"t": 0, "h": 6.0, "l": 0.0}]
    b.update(candle(30000, 9, 9))                          # off the 1m grid
    assert b.rejected == 1 and len(b.bars) == 1
    for i in range(1, 6):
        b.update(candle(i * 60000, 5, 1))
    assert len(b.bars) == 3                                # keeps the last maxlen
    b.update(candle(60000, 99, -99))                       # old bar replayed
    assert all(x["h"] != 99 for x in b.bars)


# ---------------------------------------------------------------- subscription / routing
def test_1m_subscribed_when_ny_trend_off_but_trail_on(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg=TRAIL)
    assert not e.bot.ny_on and e.bot.feed_intervals() == ["5m", "1m"]
    on = Env(tmp_path, markets=("NAS100",), cfg=dict(TRAIL, ny_session_trend=dict(LIVE_CFG["ny_session_trend"],
                                                                                  enabled=True)), state_name="b.json")
    assert on.bot.feed_intervals() == ["5m", "1m"]         # not twice
    off = Env(tmp_path, markets=("NAS100",), state_name="c.json")
    assert off.bot.feed_intervals() == ["5m"]              # both off: the old subscription
    src = (Path(__file__).resolve().parents[1] / "main.py").read_text(encoding="utf-8")
    assert "intervals = bot.feed_intervals()" in src


def test_1m_candles_fill_bars_not_the_5m_ema(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg=TRAIL)
    e.warm()
    b5 = e.bot.ema["NAS100"]
    s5 = (b5.ema, b5.last_close, b5.last_closed_open_time)
    history_1m(e)
    assert len(e.bot.bars["NAS100"].bars) == 20
    push(e, lows=[25990, 25980, 25985])
    assert len(e.bot.bars["NAS100"].bars) == 23
    assert (b5.ema, b5.last_close, b5.last_closed_open_time) == s5


# ---------------------------------------------------------------- activation
def test_long_activation_edge(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    entry = p["entry_price"]
    e.set_price("NAS100", entry + 0.5 * D - 0.01)
    e.tick(3)
    assert not notes(e).get("trail_on") and not puts(e)
    e.set_price("NAS100", entry + 0.5 * D)
    e.tick()
    assert notes(e)["trail_on"] is True
    assert not puts(e)                                   # no confirmed swing yet: the stop stays
    assert abs(sl(e) - (entry - D)) < 1e-9


def test_short_activation_edge(tmp_path):
    e = env(tmp_path, trend="short")
    p = e.pos("NAS100")
    entry = p["entry_price"]
    assert p["side"] == "short"
    e.set_price("NAS100", entry - 0.5 * D + 0.01)
    e.tick(3)
    assert not notes(e).get("trail_on")
    e.set_price("NAS100", entry - 0.5 * D)
    e.tick()
    assert notes(e)["trail_on"] is True


def test_activation_persisted_in_state_file(tmp_path):
    import json
    e = env(tmp_path)
    activate(e)
    raw = json.loads(e.store_path.read_text(encoding="utf-8"))
    assert raw["positions"]["NAS100"]["trail_on"] is True


# ---------------------------------------------------------------- trailing
def test_moves_to_newest_swing_low_minus_buffer(tmp_path):
    with _Logs() as L:
        e = env(tmp_path)
        p = activate(e)
        E = p["entry_price"]
        push(e, lows=[E - 20, E - 22, E - 25, E - 21, E - 19, E + 5, E + 3, E + 1, E + 4, E + 6])
        e.tick()
    ps = puts(e)
    assert len(ps) == 1
    stop_id = e.exits("NAS100")["stop_loss"]["id"]
    assert ps[0][1]["operations"] == [{"kind": "modify", "order_id": stop_id, "price": E}]   # swing E+1 - 1
    assert {o["order_id"] for o in ps[0][1]["expected_orders"]} == {o["id"] for o in e.exits("NAS100").values()}
    assert sl(e) == E and abs(tp(e) - (E + D)) < 1e-9      # TP unchanged
    n = notes(e)
    assert n["sl"] == E and n["want_sl"] == E and n["trail_last_swing_t"] == e.t1m - 3 * 60000
    assert len([m for m in L.lines if "DECISION" in m and "TRAIL:" in m]) == 1
    e.tick(20)
    assert len(puts(e)) == 1                               # same swing: no second move


def test_short_moves_to_newest_swing_high_plus_buffer(tmp_path):
    e = env(tmp_path, trend="short")
    p = activate(e)
    E = p["entry_price"]
    push(e, highs=[E - 5, E - 3, E - 1, E - 4, E - 6])
    e.tick()
    assert len(puts(e)) == 1 and sl(e) == E                # swing high E-1 + 1
    assert abs(tp(e) - (E - D)) < 1e-9


def test_swing_before_activation_is_used(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    E = p["entry_price"]
    push(e, lows=[E - 5, E - 7, E - 10, E - 8, E - 6])     # swing confirmed before the trail is on
    e.tick(3)
    assert not puts(e)
    activate(e)
    assert len(puts(e)) == 1 and sl(e) == E - 11


def test_never_loosens(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    assert sl(e) == E and len(puts(e)) == 1
    push(e, lows=[E + 2, E - 3, E - 5, E - 2, E + 2])      # newer swing low E-5: stop E-6 would be looser
    e.tick(5)
    assert len(puts(e)) == 1 and sl(e) == E
    assert notes(e)["trail_last_swing_t"] == e.t1m - 3 * 60000   # skipped, not retried


def test_never_crosses_the_mark(tmp_path):
    e = env(tmp_path)
    p = activate(e)                                        # mark E + 22.5
    E = p["entry_price"]
    push(e, lows=[E + 26, E + 24, E + 22.8, E + 25, E + 27])   # stop E+21.8 > mark - buffer (E+21.5)
    e.tick(5)
    assert not puts(e) and abs(sl(e) - (E - D)) < 1e-9
    push(e, lows=[E + 26, E + 24, E + 21, E + 25, E + 27])     # newer swing: stop E+20 is 2.5 below the mark
    e.tick()
    assert len(puts(e)) == 1 and sl(e) == E + 20


def test_newer_swing_tightens_again(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    assert sl(e) == E
    e.set_price("NAS100", E + 30)
    push(e, lows=[E + 14, E + 12, E + 10, E + 13, E + 15])
    e.tick()
    assert len(puts(e)) == 2 and sl(e) == E + 9
    assert notes(e)["sl"] == E + 9 and notes(e)["trail_moves"] == 2
    assert e.pos("NAS100")["id"] == p["id"]


def test_refused_move_keeps_old_stop_and_retries(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    e.api.fail_exit_put = True
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    assert len(puts(e)) == 1 and abs(sl(e) - (E - D)) < 1e-9
    assert notes(e).get("trail_last_swing_t") is None
    e.tick(9)
    assert len(puts(e)) == 1                               # not before 10 s
    e.tick()
    assert len(puts(e)) == 2                               # retried at 10 s
    e.api.fail_exit_put = False
    e.tick(10)
    assert len(puts(e)) == 3 and sl(e) == E
    e.tick(20)
    assert len(puts(e)) == 3


def test_refused_move_not_retried_once_it_no_longer_applies(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    e.api.fail_exit_put = True
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    assert len(puts(e)) == 1
    e.set_price("NAS100", E + 0.5, trigger=False)           # the mark fell to within the buffer of the stop
    e.tick(30)
    assert len(puts(e)) == 1 and abs(sl(e) - (E - D)) < 1e-9


def test_verify_exits_never_drags_a_trailed_stop_back(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    n0 = len(puts(e))
    notes(e)["want_sl"] = E - D                            # a stale plan must not win over the trailed stop
    e.bot.exit_checked["NAS100"] = False
    e.tick(15)
    assert len(puts(e)) == n0 and sl(e) == E


# ---------------------------------------------------------------- ladder
def test_trailed_exit_below_entry_is_a_loss_on_win_ladder(tmp_path):
    with _Logs() as L:
        e = env(tmp_path, cfg=WIN)
        p = activate(e)
        E = p["entry_price"]
        push(e, lows=[E - 5, E - 7, E - 10, E - 8, E - 6])
        e.tick()
        assert sl(e) == E - 11
        e.set_price("NAS100", E - 11)                      # the trailed stop fills below the entry
    assert p["id"] in e.api.closed and e.api.closed[p["id"]]["realized_pnl"] < 0
    assert e.bot.store.step("NAS100") == 0                 # lost money: a LOSS, back to 1x
    assert e.rec.closes[-1]["reason"] == "trail_loss" and e.rec.closes[-1]["next_step"] == 0
    assert any("TRAIL exit: counted as LOSS" in m for m in L.lines)
    assert abs(e.pos("NAS100")["size"] * D - 375) < 1.0       # next trade at 1x


def test_trailed_exit_below_entry_climbs_funded_loss_ladder(tmp_path):
    e = env(tmp_path, cfg=FUNDED, stage="funded")
    assert e.bot.ladder_settings("NAS100")[0] == "loss"
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] - D)            # a plain loss: loss ladder climbs to 1
    assert e.bot.store.step("NAS100") == 1
    p2 = fresh_position(e)
    activate(e)
    E = p2["entry_price"]
    push(e, lows=[E - 5, E - 7, E - 10, E - 8, E - 6])
    e.tick()
    assert sl(e) == E - 11
    e.set_price("NAS100", E - 11)
    assert p2["id"] in e.api.closed and e.api.closed[p2["id"]]["realized_pnl"] < 0
    assert e.bot.store.step("NAS100") == 2                 # a LOSS: the loss ladder climbs to 2
    assert e.rec.closes[-1]["reason"] == "trail_loss"


def test_tp_after_trailing_is_a_win(tmp_path):
    e = env(tmp_path, cfg=WIN)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    e.set_price("NAS100", E + D)
    assert p["id"] in e.api.closed and e.api.closed[p["id"]]["realized_pnl"] > 0
    assert e.bot.store.step("NAS100") == 1
    assert e.rec.closes[-1]["reason"] == "take_profit"


def test_trail_on_original_stop_is_a_loss(tmp_path):
    """Owner 2026-12-02: trail on but the original stop hit -> lost money -> LOSS."""
    e = env(tmp_path, cfg=WIN)
    p = activate(e)
    e.set_price("NAS100", p["entry_price"] - D)
    assert e.bot.store.step("NAS100") == 0 and e.rec.closes[-1]["reason"] == "trail_loss"


def test_trailed_exit_with_profit_of_1_dollar_or_more_is_a_win(tmp_path):
    e = env(tmp_path, cfg=WIN)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])     # newest swing low E+1 -> stop E+0 ... use a higher one
    push(e, lows=[E + 15, E + 13, E + 11, E + 14, E + 16])
    e.tick()
    assert sl(e) == E + 10
    e.set_price("NAS100", E + 10)
    assert e.api.closed[p["id"]]["realized_pnl"] >= 1.0
    assert e.bot.store.step("NAS100") == 1 and e.rec.closes[-1]["reason"] == "trail"


def test_trailed_exit_at_breakeven_is_a_loss(tmp_path):
    e = env(tmp_path, cfg=WIN)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])     # newest swing low E+1 -> stop at the entry
    e.tick()
    assert sl(e) == E
    e.set_price("NAS100", E)
    assert abs(e.api.closed[p["id"]]["realized_pnl"]) < 1.0
    assert e.bot.store.step("NAS100") == 0 and e.rec.closes[-1]["reason"] == "trail_loss"


def test_not_activated_follows_the_old_rule(tmp_path):
    e = env(tmp_path, cfg=WIN)
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 0.4 * D)
    e.tick()
    e.set_price("NAS100", p["entry_price"] - D)
    assert e.bot.store.step("NAS100") == 0 and e.rec.closes[-1]["reason"] == "stop_loss"


def test_higher_min_win_threshold(tmp_path):
    e = env(tmp_path, cfg=dict(WIN, trail_min_win_usd=1000.0))
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E - 5, E - 7, E - 10, E - 8, E - 6])
    e.tick()
    e.set_price("NAS100", E - 11)
    assert e.bot.store.step("NAS100") == 0                 # a loss on the win ladder


# ---------------------------------------------------------------- restart
def test_restart_keeps_trail_state(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    n0 = len(puts(e))
    e2 = Env(tmp_path, markets=("NAS100",), cfg=TRAIL, api=e.api, clock=e.clock)
    e2.markets["NAS100"]["distance_points"] = D
    n = e2.bot.store.data["positions"]["NAS100"]
    assert n["trail_on"] is True and n["sl"] == E and n["trail_last_swing_t"] is not None
    e2.start()
    e2.warm()
    e2.t1m = e.t1m
    rows = [candle(t["t"], t["h"], t["l"]) for t in e.bot.bars["NAS100"].bars]
    e2.bot.handle(("history", "NAS100", rows, "1m"))
    e2.set_price("NAS100", E + 25)
    e2.tick(20)
    assert len(puts(e2)) == n0 and sl(e2) == E             # no drag back, no repeat of the same swing
    push(e2, lows=[E + 14, E + 12, E + 10, E + 13, E + 15])
    e2.tick()
    assert len(puts(e2)) == n0 + 1 and sl(e2) == E + 9     # trails on after the restart


def test_restart_with_lost_save_keeps_server_trail_stop(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    n0 = len(puts(e))
    n = notes(e)                                           # the process died before the trail save
    for k in ("trail_on", "trail_at", "trail_last_swing_t", "trail_moves"):
        n.pop(k, None)
    n.update({"want_sl": E - D, "sl": E - D})
    e.bot.store.save()
    e2 = Env(tmp_path, markets=("NAS100",), cfg=TRAIL, api=e.api, clock=e.clock)
    e2.markets["NAS100"]["distance_points"] = D
    e2.start()
    e2.warm()
    e2.set_price("NAS100", E + 25)
    e2.tick(20)
    assert len(puts(e2)) == n0 and sl(e2) == E             # never dragged back to entry - D
    n2 = e2.bot.store.data["positions"]["NAS100"]
    assert n2["trail_on"] is True and n2["want_sl"] == E


def test_adopted_position_gets_no_trail(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    e.bot.store.data["positions"] = {}                     # no notes: the next start adopts it
    e.bot.store.save()
    e2 = Env(tmp_path, markets=("NAS100",), cfg=TRAIL, api=e.api, clock=e.clock)
    e2.markets["NAS100"]["distance_points"] = D
    e2.start()
    e2.warm()
    history_1m(e2)
    assert e2.bot.store.data["positions"]["NAS100"]["adopted"] is True
    e2.set_price("NAS100", p["entry_price"] + 0.6 * D)
    E = p["entry_price"]
    push(e2, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e2.tick(15)
    assert not e2.bot.store.data["positions"]["NAS100"].get("trail_on")
    assert not puts(e2)


# ---------------------------------------------------------------- off switch / breakeven precedence
def test_null_or_zero_is_old_behaviour(tmp_path):
    for i, val in enumerate((None, 0)):
        e = env(tmp_path / f"r{i}", cfg={"trail_at_r": val})
        assert e.bot.bars == {} and e.bot.feed_intervals() == ["5m"]
        p = e.pos("NAS100")
        E = p["entry_price"]
        e.set_price("NAS100", E + 0.9 * D)
        push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
        e.tick(15)
        assert not puts(e) and not notes(e).get("trail_on")
        e.set_price("NAS100", E - D)                       # a plain loss: the loss ladder climbs
        assert e.bot.store.step("NAS100") == 1
        assert e.rec.closes[-1]["reason"] == "stop_loss"


def test_breakeven_ignored_while_trail_on(tmp_path):
    with _Logs() as L:
        e = env(tmp_path, cfg={"breakeven_at_r": 0.5})
        assert e.bot.breakeven_r() == 0.0
        p = activate(e)                                    # +0.5R: would be the breakeven trigger
    assert not puts(e) and not notes(e).get("be_moved")
    assert abs(sl(e) - (p["entry_price"] - D)) < 1e-9
    assert len([m for m in L.lines if "breakeven_at_r" in m and "ignored" in m]) == 1
    e2 = env(tmp_path / "off", cfg={"breakeven_at_r": 0.5, "trail_at_r": None})
    assert e2.bot.breakeven_r() == 0.5                     # trail off: breakeven as before


# ---------------------------------------------------------------- room / risk
def test_stop_risk_follows_the_trailed_stop(tmp_path):
    e = env(tmp_path)
    p = activate(e)
    E, size = p["entry_price"], p["size"]
    mark = E + 22.5
    slip = size * mark * float(e.cfg["slippage_allowance_pct"]) / 100.0
    assert abs(e.bot.other_risk("BTC") - (size * (mark - (E - D)) + slip)) < 1e-6
    push(e, lows=[E + 5, E + 3, E + 1, E + 4, E + 6])
    e.tick()
    assert sl(e) == E
    assert abs(e.bot.other_risk("BTC") - (size * (mark - E) + slip)) < 1e-6


# ---------------------------------------------------------------- Discord
def test_close_alert_trail_is_a_win_visually():
    n = Notifier("http://x", None, enabled=True, start_thread=False)
    n.close("NAS100", "long", 26000.0, 26011.0, 24.4, 1.2, 1, 100025.0, "trail")
    n.close("NAS100", "long", 26000.0, 25955.0, -100.0, 1.2, 0, 99900.0, "stop_loss")
    a = n.q.get_nowait()[1]["embeds"][0]
    b = n.q.get_nowait()[1]["embeds"][0]
    assert a["title"].startswith("✅") and "(trailed)" in a["title"] and a["color"] == 0x2ECC71
    assert b["title"].startswith("❌") and "(trailed)" not in b["title"]


# ---------------------------------------------------------------- owner 2026-12-02: trail to the previous 1m wick
WICK = {"trail_to": "prev_wick", "trail_buffer_points": 0.0, "trail_min_gap_points": 0.5}


def test_prev_wick_long_follows_each_closed_bar_low(tmp_path):
    e = env(tmp_path, cfg=WICK)
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 3])                    # previous closed 1m bar low E+3 -> stop E+3 (no swing needed)
    e.tick()
    assert sl(e) == E + 3
    push(e, lows=[E + 8])                    # next bar's low is higher -> stop follows to E+8
    e.tick()
    assert sl(e) == E + 8
    push(e, lows=[E + 5])                    # a lower wick never loosens it
    e.tick()
    assert sl(e) == E + 8


def test_prev_wick_short_follows_each_closed_bar_high(tmp_path):
    e = env(tmp_path, cfg=WICK, trend="short")
    p = activate(e)
    E = p["entry_price"]
    push(e, highs=[E - 4])
    e.tick()
    assert sl(e) == E - 4
    push(e, highs=[E - 9])
    e.tick()
    assert sl(e) == E - 9


def test_prev_wick_never_within_min_gap_of_the_price(tmp_path):
    e = env(tmp_path, cfg=WICK)
    p = activate(e)
    E = p["entry_price"]
    mark = e.bot.mark("NAS100")
    n0 = len(puts(e))
    push(e, lows=[mark - 0.25])              # wick 0.25 below the price: under the 0.5 gap -> skipped
    e.tick()
    assert len(puts(e)) == n0
    push(e, lows=[E + 6])
    e.tick()
    assert sl(e) == E + 6


def test_prev_wick_exit_with_profit_is_a_win(tmp_path):
    e = env(tmp_path, cfg=dict(WIN, **WICK))
    p = activate(e)
    E = p["entry_price"]
    push(e, lows=[E + 12])
    e.tick()
    assert sl(e) == E + 12
    e.set_price("NAS100", E + 12)
    assert e.api.closed[p["id"]]["realized_pnl"] >= 1.0
    assert e.bot.store.step("NAS100") == 1 and e.rec.closes[-1]["reason"] == "trail"
