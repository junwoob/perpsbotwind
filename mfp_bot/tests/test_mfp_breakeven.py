"""Breakeven stop, owner 2026-12-01: "if it's ever up 0.5R on a trade, it goes breakeven".

Config breakeven_at_r (0.5): once the feed mark is up 0.5 x D from the entry, the server stop-loss is moved to the entry
price (PUT exit-orders modify, same path as the re-centre), once per position. A trade that then closes at P&L <= 0 is
a BREAKEVEN scratch: ladder step unchanged. All tests use the fake SimApi and a recording notifier (no Discord).
"""
import logging

from mfp_testkit import LIVE_CFG, Clock, Env, utc

D = 45.0
WIN = {"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375}
FUNDED = {"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375,
          "funded": {"ladder_mode": "loss", "base_risk_pct": 0.2}}


class Rec:
    """Fake notifier: records close alerts, ignores the rest."""

    def __init__(self):
        self.closes = []

    def close(self, market, side, entry, exit_price, pnl, fees, next_step, equity, reason=""):
        self.closes.append({"market": market, "pnl": pnl, "next_step": next_step, "reason": reason})

    def __getattr__(self, name):
        return lambda *a, **k: None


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


def env(tmp_path, cfg=None, trend="long", stage="evaluation", **kw):
    """One NAS100 position open (D = 45 points), its exits verified."""
    c = {"breakeven_at_r": 0.5}
    c.update(cfg or {})
    rec = kw.pop("notifier", None) or Rec()
    e = Env(tmp_path, markets=("NAS100",), cfg=c, trend=trend, stage=stage, notifier=rec, **kw)
    e.markets["NAS100"]["distance_points"] = D
    e.rec = rec
    e.start()
    e.warm()
    e.tick()        # entry
    e.tick(4)       # past exit_grace_sec: exits verified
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


def fresh_position(e):
    """After a close the bot re-enters at once; let the new position's exits be verified."""
    e.tick(11)      # exit_grace_sec, and the 10 s exit-check throttle is per market (not reset per position)
    assert e.pos("NAS100") is not None and e.bot.exit_checked.get("NAS100")
    return e.pos("NAS100")


def move_to_be(e):
    p = e.pos("NAS100")
    sgn = 1 if p["side"] == "long" else -1
    e.set_price("NAS100", p["entry_price"] + sgn * 0.5 * D)
    e.tick()
    assert notes(e).get("be_moved"), "breakeven move expected"
    return p


# ---------------------------------------------------------------- config
def test_live_config_has_breakeven_off():
    # owner 2026-12-01: turned off after the backtest/audit (E448): pass rate 24.6% without vs 20.7% with
    assert LIVE_CFG["breakeven_at_r"] is None


# ---------------------------------------------------------------- trigger edge
def test_long_trigger_edge(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    entry = p["entry_price"]
    assert p["side"] == "long" and not puts(e)
    assert abs(sl(e) - (entry - D)) < 1e-9 and abs(tp(e) - (entry + D)) < 1e-9
    e.set_price("NAS100", entry + 0.5 * D - 0.01)     # just below 0.5D
    e.tick(3)
    assert not puts(e) and not notes(e).get("be_moved")
    assert abs(sl(e) - (entry - D)) < 1e-9
    e.set_price("NAS100", entry + 0.5 * D)            # exactly 0.5D
    e.tick()
    ps = puts(e)
    assert len(ps) == 1
    ops = ps[0][1]["operations"]
    assert ops == [{"kind": "modify", "order_id": e.exits("NAS100")["stop_loss"]["id"], "price": entry}]
    assert ps[0][1]["expected_position_size"] == p["size"]
    assert {o["order_id"] for o in ps[0][1]["expected_orders"]} == {o["id"] for o in e.exits("NAS100").values()}
    assert sl(e) == entry                              # stop at the entry fill, no offset
    assert abs(tp(e) - (entry + D)) < 1e-9             # TP unchanged
    n = notes(e)
    assert n["be_moved"] is True and n["sl"] == entry and n["want_sl"] == entry


def test_short_trigger_edge(tmp_path):
    e = env(tmp_path, trend="short")
    p = e.pos("NAS100")
    entry = p["entry_price"]
    assert p["side"] == "short"
    assert abs(sl(e) - (entry + D)) < 1e-9
    e.set_price("NAS100", entry - 0.5 * D + 0.01)     # just short of 0.5D
    e.tick(3)
    assert not puts(e) and not notes(e).get("be_moved")
    e.set_price("NAS100", entry - 0.5 * D)
    e.tick()
    assert len(puts(e)) == 1
    assert sl(e) == entry and abs(tp(e) - (entry - D)) < 1e-9
    assert notes(e)["be_moved"] is True


def test_moves_only_once_and_logs_decision(tmp_path):
    lg, h, old = capture()
    try:
        e = env(tmp_path)
        p = move_to_be(e)
        e.tick(15)
        e.set_price("NAS100", p["entry_price"] + 0.9 * D)   # further up, still below the TP
        e.tick(15)
        e.set_price("NAS100", p["entry_price"] + 0.5 * D)
        e.tick(15)
    finally:
        release(lg, h, old)
    assert len(puts(e)) == 1
    assert sl(e) == p["entry_price"]
    assert len([m for m in h.lines if "DECISION" in m and "BREAKEVEN" in m]) == 1


def test_stale_feed_does_not_move(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 0.6 * D)
    e.bot.ema["NAS100"].last_price_at = e.clock() - 10 * float(e.cfg["price_stale_sec"])
    e.bot.tick()
    assert not puts(e)


# ---------------------------------------------------------------- refused move
def test_rejected_move_keeps_old_stop_and_retries_every_10s(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    entry = p["entry_price"]
    e.api.fail_exit_put = True
    e.set_price("NAS100", entry + 0.6 * D)
    e.tick()
    assert len(puts(e)) == 1
    assert abs(sl(e) - (entry - D)) < 1e-9 and not notes(e).get("be_moved")
    assert e.pos("NAS100") is not None                 # still open, with its old stop
    e.tick(9)
    assert len(puts(e)) == 1                           # not before 10 s
    e.tick()
    assert len(puts(e)) == 2                           # retried at 10 s
    e.api.fail_exit_put = False
    e.tick(10)
    assert len(puts(e)) == 3
    assert sl(e) == entry and notes(e)["be_moved"] is True
    e.tick(20)
    assert len(puts(e)) == 3


def test_rejected_move_not_retried_once_condition_gone(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    entry = p["entry_price"]
    e.api.fail_exit_put = True
    e.set_price("NAS100", entry + 0.6 * D)
    e.tick()
    assert len(puts(e)) == 1
    e.set_price("NAS100", entry + 0.1 * D)             # back under the trigger
    e.tick(30)
    assert len(puts(e)) == 1
    assert abs(sl(e) - (entry - D)) < 1e-9 and not notes(e).get("be_moved")


# ---------------------------------------------------------------- ladder
def test_be_scratch_keeps_step_on_win_ladder(tmp_path):
    lg, h, old = capture()
    try:
        e = env(tmp_path, cfg=WIN)
        p = e.pos("NAS100")
        e.set_price("NAS100", p["entry_price"] + D)    # TP: win -> step 1
        assert e.bot.store.step("NAS100") == 1
        p2 = fresh_position(e)
        move_to_be(e)
        e.set_price("NAS100", p2["entry_price"])       # back to the entry: the BE stop fills
        assert p2["id"] in e.api.closed and abs(e.api.closed[p2["id"]]["realized_pnl"]) < 1e-9
    finally:
        release(lg, h, old)
    assert e.bot.store.step("NAS100") == 1             # unchanged (a normal scratch would reset to 0)
    assert any("BREAKEVEN scratch: step unchanged" in m for m in h.lines)
    assert e.rec.closes[-1]["reason"] == "breakeven" and e.rec.closes[-1]["next_step"] == 1
    p3 = e.pos("NAS100")                               # next trade at the 2x step
    assert abs(p3["size"] * D - 2 * 375) < 1.0


def test_be_scratch_keeps_step_on_funded_loss_ladder(tmp_path):
    e = env(tmp_path, cfg=FUNDED, stage="funded")
    assert e.bot.ladder_settings("NAS100")[0] == "loss"
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] - D)        # SL: loss -> loss ladder climbs to 1
    assert e.bot.store.step("NAS100") == 1
    p2 = fresh_position(e)
    move_to_be(e)
    e.set_price("NAS100", p2["entry_price"])
    assert p2["id"] in e.api.closed
    assert e.bot.store.step("NAS100") == 1             # unchanged (a normal scratch would climb to 2)
    assert e.rec.closes[-1]["reason"] == "breakeven"


def test_scratch_without_move_follows_the_old_rule(tmp_path):
    e = env(tmp_path, cfg=WIN)
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + D)        # win -> step 1
    fresh_position(e)
    e.set_price("NAS100", e.pos("NAS100")["entry_price"] - D)   # no BE move: a plain loss resets
    assert e.bot.store.step("NAS100") == 0


def test_tp_after_move_is_a_normal_win(tmp_path):
    e = env(tmp_path, cfg=WIN)
    p = move_to_be(e)
    e.set_price("NAS100", p["entry_price"] + D)
    assert p["id"] in e.api.closed and e.api.closed[p["id"]]["realized_pnl"] > 0
    assert e.bot.store.step("NAS100") == 1             # win climbs
    assert e.rec.closes[-1]["reason"] == "take_profit"


# ---------------------------------------------------------------- restart
def test_restart_after_move_does_not_move_again(tmp_path):
    e = env(tmp_path)
    p = move_to_be(e)
    n0 = len(puts(e))
    e2 = Env(tmp_path, markets=("NAS100",), cfg={"breakeven_at_r": 0.5}, api=e.api, clock=e.clock)
    e2.markets["NAS100"]["distance_points"] = D
    assert e2.bot.store.data["positions"]["NAS100"]["be_moved"] is True   # persisted
    e2.start()
    e2.warm()
    e2.set_price("NAS100", p["entry_price"] + 0.7 * D)
    e2.tick(20)
    assert len(puts(e2)) == n0                         # no re-centre back, no second move
    assert sl(e2) == p["entry_price"]
    assert e2.bot.store.data["positions"]["NAS100"]["be_moved"] is True


def test_restart_with_lost_save_adopts_server_be_stop(tmp_path):
    e = env(tmp_path)
    p = move_to_be(e)
    n0 = len(puts(e))
    # the process died after the server accepted the move but before the state file was written
    n = notes(e)
    n.update({"be_moved": False, "want_sl": p["entry_price"] - D, "sl": p["entry_price"] - D})
    e.bot.store.save()
    e2 = Env(tmp_path, markets=("NAS100",), cfg={"breakeven_at_r": 0.5}, api=e.api, clock=e.clock)
    e2.markets["NAS100"]["distance_points"] = D
    e2.start()
    e2.warm()
    e2.set_price("NAS100", p["entry_price"] + 0.7 * D)
    e2.tick(20)
    assert len(puts(e2)) == n0                         # never dragged back to entry - D
    assert sl(e2) == p["entry_price"]
    n2 = e2.bot.store.data["positions"]["NAS100"]
    assert n2["be_moved"] is True and n2["want_sl"] == p["entry_price"]


# ---------------------------------------------------------------- off switch
def test_null_or_zero_disables(tmp_path):
    for i, val in enumerate((None, 0)):
        e = env(tmp_path / f"r{i}", cfg={"breakeven_at_r": val})
        p = e.pos("NAS100")
        e.set_price("NAS100", p["entry_price"] + 0.9 * D)
        e.tick(15)
        assert not puts(e) and not notes(e).get("be_moved")
        assert abs(sl(e) - (p["entry_price"] - D)) < 1e-9
        e.set_price("NAS100", p["entry_price"] - D)    # stop: plain loss, loss ladder climbs
        assert e.bot.store.step("NAS100") == 1


def test_testkit_default_is_off(tmp_path):
    e = Env(tmp_path, markets=("NAS100",))
    assert e.bot.breakeven_r() == 0.0


# ---------------------------------------------------------------- room / risk
def test_stop_risk_after_move_is_only_the_open_profit(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    entry, size = p["entry_price"], p["size"]
    mark = entry + 0.5 * D
    slip = size * mark * float(e.cfg["slippage_allowance_pct"]) / 100.0
    e.set_price("NAS100", mark)
    before = e.bot.other_risk("BTC")                   # the NAS100 position seen from another market
    assert abs(before - (size * 1.5 * D + slip)) < 1e-6
    e.tick()
    assert notes(e)["be_moved"]
    after = e.bot.other_risk("BTC")
    assert abs(after - (size * 0.5 * D + slip)) < 1e-6
    # the room already holds the open profit: room minus stop risk = the realized-balance room minus slippage
    d_room, _ = e.bot.local_rooms()
    flat_room = e.bot.balance - float(e.bot.risk_obj()["daily_loss_floor"])
    assert abs((d_room - after) - (flat_room - slip)) < 1e-6


# ---------------------------------------------------------------- Elite 5K simulation
def test_elite_sim_equity_after_be_scratch(tmp_path):
    from mfp_bot.elite import EliteSim
    kc = Clock(utc(2026, 11, 30, 15, 0))
    cfg = dict(WIN, breakeven_at_r=0.5, sim_account=dict(LIVE_CFG["sim_account"], enabled=True))
    elite = EliteSim(dict(LIVE_CFG, **cfg), ("NAS100",), tmp_path / "elite.json", kc, buffer_usd=20)
    e = env(tmp_path, cfg=cfg, clock=kc, elite=elite)
    p = move_to_be(e)
    e.set_price("NAS100", p["entry_price"])
    assert p["id"] in e.api.closed
    assert abs(elite.equity("NAS100") - 5000.0) < 1e-9   # a zero-P&L scratch: virtual equity unchanged
    assert e.bot.store.step("NAS100") == 0


# ---------------------------------------------------------------- owner 2026-12-01 (later): breakeven -> 1x
def test_live_config_breakeven_scratch_resets_to_1x():
    assert LIVE_CFG["breakeven_scratch_step"] == "reset"


def test_be_scratch_resets_win_ladder_to_1x(tmp_path):
    e = env(tmp_path, cfg=dict(WIN, breakeven_scratch_step="reset"))
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + D)    # TP: win -> step 1 (2x)
    assert e.bot.store.step("NAS100") == 1
    p2 = fresh_position(e)
    move_to_be(e)
    e.set_price("NAS100", p2["entry_price"])       # the breakeven stop fills
    assert p2["id"] in e.api.closed
    assert e.bot.store.step("NAS100") == 0         # back to 1x
    assert e.rec.closes[-1]["reason"] == "breakeven" and e.rec.closes[-1]["next_step"] == 0
    assert abs(e.pos("NAS100")["size"] * D - 375) < 1.0


def test_be_scratch_resets_funded_loss_ladder_to_1x(tmp_path):
    e = env(tmp_path, cfg=dict(FUNDED, breakeven_scratch_step="reset"), stage="funded")
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] - D)    # SL: loss ladder climbs to 1
    assert e.bot.store.step("NAS100") == 1
    p2 = fresh_position(e)
    move_to_be(e)
    e.set_price("NAS100", p2["entry_price"])
    assert e.bot.store.step("NAS100") == 0         # back to 1x (not 2x, not 4x)
