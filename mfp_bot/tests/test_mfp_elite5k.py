"""Simulated Elite 5K accounts per market: equity maths (fees, open P&L, payouts), New York day floor,
eval pass at +500, funded payout cycle with its delay, breach -> failed (persists), $5 base sizing,
min notional, one market failing while the other keeps trading, fresh start drops old ladder steps."""
import json

from mfp_testkit import Env, utc

from mfp_bot import strategy as S
from mfp_bot.elite import EliteSim
from mfp_bot.news import NewsGuard

CFG = {"sim_account": {"enabled": True}}


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


class Rec:
    def __init__(self):
        self.out = []

    def send(self, channel, title, color, fields, description=""):
        self.out.append((channel, title))


def sim(tmp_path, t=None, name="e.json", markets=("NAS100", "BTC")):
    c = Clock(t or utc(2026, 11, 30, 15, 0))
    e = EliteSim(CFG, markets, tmp_path / name, c, notify=Rec())
    return e, c


def env(tmp_path, markets=("NAS100",), points=True, **kw):
    clock = Clock(utc(2026, 11, 30, 15, 0))
    from mfp_testkit import Clock as KClock
    kc = KClock(clock.t)
    elite = EliteSim(CFG, markets, tmp_path / "elite.json", kc, buffer_usd=20)
    e = Env(tmp_path, markets=markets, clock=kc, elite=elite, **kw)
    if points:
        e.markets.get("NAS100", {}).update(distance_points=45) if "NAS100" in e.markets else None
        e.markets.get("BTC", {}).update(distance_points=100) if "BTC" in e.markets else None
    e.start()
    e.warm()
    return e, elite


# ---------------------------------------------------------------- maths
def test_virtual_equity_fees_open_pnl_payouts(tmp_path):
    e, _ = sim(tmp_path)
    assert e.equity("NAS100") == 5000
    e.on_close("NAS100", 30.0, 2.0, counted=True)
    e.on_close("NAS100", -10.0, 1.5, counted=True)
    assert abs(e.equity("NAS100") - (5000 + 20 - 3.5)) < 1e-9
    assert abs(e.equity("NAS100", open_pnl=12.25) - (5016.5 + 12.25)) < 1e-9
    e.acc("NAS100")["payouts"] = 16.5
    assert abs(e.equity("NAS100") - 5000) < 1e-9
    assert e.equity("BTC") == 5000                        # separate account per market
    e.on_close("BTC", 99.0, 1.0, counted=False)           # a trade from before the simulation
    assert e.equity("BTC") == 5000
    s = e.acc("NAS100")["stats"]
    assert (s["trades"], s["wins"], s["losses"]) == (2, 1, 1)


def test_floors_and_rooms(tmp_path):
    e, _ = sim(tmp_path)
    daily, dd = e.floors("NAS100")
    assert daily == 4850 and dd == 4750                    # 3% of 5,000 from day start; 5% static
    assert e.rooms("NAS100") == (150, 250)
    e.acc("NAS100")["sod_equity"] = 5300                   # a good day: daily floor follows, drawdown does not
    assert e.floors("NAS100") == (5150, 4750)


def test_daily_floor_resets_at_new_york_midnight_with_open_pnl(tmp_path):
    e, c = sim(tmp_path)
    e.on_close("NAS100", -60, 0, counted=True)             # equity 4,940
    e.check("NAS100", 0.0, False)
    assert e.floors("NAS100")[0] == 4850
    c.t = utc(2026, 12, 1, 4, 59, 59)                      # 23:59:59 New York: same day
    e.check("NAS100", 0.0, False)
    assert e.acc("NAS100")["sod_equity"] == 5000
    c.t = utc(2026, 12, 1, 5, 0, 1)                        # 00:00:01: new virtual day, open P&L counted
    e.check("NAS100", 10.0, True)
    assert e.acc("NAS100")["sod_equity"] == 4950 and e.floors("NAS100")[0] == 4800
    # summer time: midnight is 04:00 UTC
    e2, c2 = sim(tmp_path, t=utc(2026, 7, 1, 15, 0), name="s.json")
    e2.on_close("NAS100", 40, 0, counted=True)
    c2.t = utc(2026, 7, 2, 4, 0, 1)
    e2.check("NAS100", 0.0, False)
    assert e2.acc("NAS100")["sod_equity"] == 5040


def test_base_size_from_5_dollar_risk_and_min_notional(tmp_path):
    e, _ = sim(tmp_path)
    assert e.base_risk_usd("NAS100") == 5.0
    nas = {"size_step": 0.0001, "min_size": 0.0001, "min_notional": 10}
    btc = {"size_step": 0.001, "min_size": 0.001, "min_notional": 10}
    p = S.plan_entry(0, 5.0, 26000, 0.25, nas, e.room_for_sizing("NAS100"), 0, 20, 0.05, distance_points=45)
    assert p.ok and p.size == 0.1111 and p.size * 26000 >= 10
    p = S.plan_entry(0, 5.0, 58000, 0.4, btc, e.room_for_sizing("BTC"), 0, 20, 0.05, distance_points=100)
    assert p.ok and p.size == 0.05 and p.size * 58000 >= 10
    # a market where $5 of risk would be under $10 of notional is refused, not rounded up
    tiny = S.plan_entry(0, 5.0, 1.5, 0, {"size_step": 1, "min_size": 1, "min_notional": 10},
                        e.room_for_sizing("BTC"), 0, 20, 0.05, distance_points=1.0)
    assert not tiny.ok and "min_notional" in tiny.reason


def test_ladder_cap_on_the_virtual_account(tmp_path):
    e, _ = sim(tmp_path)
    nas = {"size_step": 0.0001, "min_size": 0.0001, "min_notional": 10}
    room = e.room_for_sizing("NAS100")
    assert S.plan_entry(3, 5.0, 26000, 0, nas, room, 0, 20, 0.05, distance_points=45).ok   # $40
    p = S.plan_entry(4, 5.0, 26000, 0, nas, room, 0, 20, 0.05, distance_points=45)          # $80 > 50% of 150
    assert p.ok and p.reset_to_zero and p.step == 0


# ---------------------------------------------------------------- stage switch
def test_eval_pass_at_plus_500_switches_to_fresh_funded(tmp_path):
    e, _ = sim(tmp_path)
    e.on_close("NAS100", 480, 2, counted=True)             # 5,478
    assert e.check("NAS100", 21.0, True) == []             # 5,499: not yet
    acts = e.check("NAS100", 22.5, True)                   # 5,500.5
    assert ("close", "SIM eval passed") in acts and e.acc("NAS100")["status"] == "pass_pending"
    assert any(t.startswith("🏆 EVAL PASSED (simulated)") and c == "trade" for c, t in e.notify.out)
    e.on_close("NAS100", 22.5, 0.5, counted=True)          # flattened
    acts = e.check("NAS100", 0.0, False)
    assert ("step0", "SIM funded") in acts
    a = e.acc("NAS100")
    assert a["stage"] == "funded" and a["status"] == "active" and e.equity("NAS100") == 5000
    assert a["stats"]["evals_passed"] == 1 and a["stats"]["trades"] == 2   # stats kept
    assert e.acc("BTC")["stage"] == "evaluation"


def test_engine_eval_pass_then_funded_trades_again(tmp_path):
    e, elite = env(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    assert p["size"] == 0.1111
    e.set_price("NAS100", p["entry_price"] + 4600, trigger=False)   # +$511 open
    e.tick(3)
    assert elite.stage("NAS100") == "funded" and elite.equity("NAS100") == 5000
    assert e.bot.store.step("NAS100") == 0
    assert e.pos("NAS100") is not None                               # new trade on the funded account


# ---------------------------------------------------------------- payout cycle
def test_funded_payout_cycle_with_delay(tmp_path):
    e, c = sim(tmp_path)
    e.data["markets"]["NAS100"] = e._new_account("NAS100", "funded")
    e.on_close("NAS100", 40, 1, counted=True)              # 5,039
    assert e.check("NAS100", 10.0, True) == []             # 5,049
    acts = e.check("NAS100", 12.0, True)                   # 5,051 -> flatten
    assert ("close", "SIM payout") in acts
    e.on_close("NAS100", 12.0, 0.4, counted=True)          # flat at 5,050.6
    e.check("NAS100", 0.0, False)
    a = e.acc("NAS100")
    assert a["status"] == "payout_wait" and abs(a["payout_amount"] - 50.6) < 1e-9
    assert abs(e.equity("NAS100") - 5000) < 1e-9
    assert ("payout", "💰 PAYOUT READY (simulated) NAS100") in e.notify.out
    assert e.blocked("NAS100")[0]
    c.t += 299
    assert e.check("NAS100", 0.0, False) == [] and e.blocked("NAS100")[0]
    c.t += 2                                               # 5 minutes passed
    assert ("step0", "SIM payout received") in e.check("NAS100", 0.0, False)
    assert ("payout", "💵 payout received (simulated) NAS100") in e.notify.out
    assert not e.blocked("NAS100")[0]
    assert a["stats"]["payout_count"] == 1


def test_payout_minimum_50(tmp_path):
    e, _ = sim(tmp_path)
    e.data["markets"]["NAS100"] = e._new_account("NAS100", "funded")
    e.on_close("NAS100", 55, 0, counted=True)
    e.check("NAS100", 0.0, False)                          # 5,055 -> payout_pending -> flat -> payout
    e.check("NAS100", 0.0, False)
    assert e.acc("NAS100")["payout_amount"] == 55
    e2, _ = sim(tmp_path, name="m.json")
    e2.data["markets"]["NAS100"] = e2._new_account("NAS100", "funded")
    e2.on_close("NAS100", 60, 0, counted=True)
    e2.check("NAS100", -9.0, True)                         # 5,051 open -> pending
    e2.on_close("NAS100", -15, 0, counted=True)            # closes at 5,045: still pays the minimum 50
    e2.check("NAS100", 0.0, False)
    assert e2.acc("NAS100")["payout_amount"] == 50


def test_funded_market_uses_news_guard(tmp_path):
    rows = [{"title": "NFP", "country": "USD", "date": "2026-11-30T10:05:00-05:00", "impact": "High"}]
    news = NewsGuard(False, 10, 2, fetch=lambda: rows)
    e, elite = env(tmp_path, news=news)
    elite.data["markets"]["NAS100"] = elite._new_account("NAS100", "funded")
    e.tick()
    assert not e.creates()                                 # 10:00 New York, NFP-like event at 10:05
    elite.data["markets"]["NAS100"] = elite._new_account("NAS100", "evaluation")
    e.tick()
    assert len(e.creates()) == 1                           # evaluation stage: news ignored


# ---------------------------------------------------------------- breach / failed
def test_breach_fails_and_persists_until_reset(tmp_path):
    e, c = sim(tmp_path)
    acts = e.check("NAS100", -150.0, True)                 # touches the daily floor 4,850
    assert ("close", "SIM account failed") in acts
    a = e.acc("NAS100")
    assert a["stage"] == "failed" and "daily loss floor" in a["reason"]
    assert any(t.startswith("💥 SIMULATED ACCOUNT FAILED") for _, t in e.notify.out)
    e.on_close("NAS100", -150, 1, counted=True)
    # restart: still failed, stats kept
    again = EliteSim(CFG, ("NAS100", "BTC"), tmp_path / "e.json", c)
    assert again.stage("NAS100") == "failed" and again.blocked("NAS100")[0]
    assert again.acc("NAS100")["stats"]["trades"] == 1 and not again.fresh
    c.t = utc(2026, 12, 3, 15, 0)                          # days later: still failed
    again.check("NAS100", 0.0, False)
    assert again.stage("NAS100") == "failed"
    # --sim-reset deletes the file -> fresh
    (tmp_path / "e.json").unlink()
    fresh = EliteSim(CFG, ("NAS100", "BTC"), tmp_path / "e.json", c)
    assert fresh.fresh and fresh.stage("NAS100") == "evaluation"


def test_drawdown_floor_breach(tmp_path):
    e, _ = sim(tmp_path)
    e.acc("NAS100")["sod_equity"] = 5400                   # daily floor 5,250 is above the drawdown floor here
    e.acc("NAS100")["realized"] = -200
    e.check("NAS100", -60.0, True)                         # 4,740 <= 4,750 drawdown floor (also below daily)
    assert e.stage("NAS100") == "failed"


def test_buffer_stops(tmp_path):
    e, c = sim(tmp_path)
    acts = e.check("NAS100", -131.0, True)                 # daily room 19 <= 20
    assert ("close", "SIM daily-loss stop") in acts and e.acc("NAS100")["status"] == "daily_stop"
    e.on_close("NAS100", -131, 0, counted=True)
    c.t = utc(2026, 12, 1, 5, 0, 1)                        # New York midnight
    assert ("step0", "SIM daily stop over") in e.check("NAS100", 0.0, False)
    assert e.acc("NAS100")["status"] == "active"


def test_one_market_failing_does_not_stop_the_other(tmp_path):
    e, elite = env(tmp_path, markets=("NAS100", "BTC"))
    e.tick()
    nas, btc = e.pos("NAS100"), e.pos("BTC")
    assert nas and btc and btc["size"] == 0.05
    e.set_price("NAS100", nas["entry_price"] - 1400, trigger=False)   # -$155 on NAS only: breach
    e.tick(3)
    assert elite.stage("NAS100") == "failed" and e.pos("NAS100") is None
    assert elite.stage("BTC") == "evaluation" and e.pos("BTC") is not None
    n = len(e.creates())
    e.tick(30)
    assert not [c for c in e.creates()[n:] if "NAS100" in (c[2] or "")]
    b = e.pos("BTC")
    e.set_price("BTC", b["entry_price"] + 101)                         # BTC TP: closes and re-enters
    assert e.pos("BTC") is not None and len(e.creates()) > n


def test_fresh_sim_drops_old_ladder_steps(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"steps": {"BTC": 2, "NAS100": 1}}), encoding="utf-8")
    e, elite = env(tmp_path, markets=("NAS100", "BTC"))
    assert elite.fresh and e.bot.store.step("BTC") == 0 and e.bot.store.step("NAS100") == 0
    e.tick()
    assert e.pos("NAS100")["size"] == 0.1111 and e.pos("BTC")["size"] == 0.05
    # restart with the same sim file: not fresh, steps kept
    e.bot.store.set_step("BTC", 3)
    elite2 = EliteSim(CFG, ("NAS100", "BTC"), tmp_path / "elite.json", e.clock)
    assert not elite2.fresh


def test_status_lines(tmp_path):
    e, _ = sim(tmp_path)
    e.on_close("NAS100", -5, 0.1, counted=True)
    e.on_close("NAS100", -10, 0.1, counted=True)
    e.on_entry("NAS100", 2)
    line = [x for x in e.status_lines() if x.startswith("NAS100")][0]
    for part in ("stage=EVALUATION", "equity=4984.80", "day_pnl=-15.20", "trades=2", "wins=0", "losses=2",
                 "longest_losing_streak=2", "max_step=2", "payouts=0/$0.00"):
        assert part in line, part
