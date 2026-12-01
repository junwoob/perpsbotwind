"""Win (reverse) ladder, owner 2026-11-30 (research E444/E445): a win climbs 1x -> 2x -> 4x, a win at 4x (the 3rd win
in a row) or any loss/scratch goes back to 1x. Live config: base 0.375% (= $18.75 on Elite 5K, 4x = $75)."""
from mfp_testkit import LIVE_CFG, Env

from mfp_bot import strategy as S

NAS = {"size_step": 0.0001, "min_size": 0.0001, "min_notional": 10}
WIN = {"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375}


def test_live_config_runs_the_win_ladder():
    assert LIVE_CFG["ladder_mode"] == "win" and LIVE_CFG["win_ladder_max_step"] == 2
    assert LIVE_CFG["base_risk_pct"] == 0.375 and LIVE_CFG["sim_account"]["base_risk_pct"] == 0.375


def test_win_ladder_rules():
    f = lambda s, p: S.ladder_after_close(s, p, "win", 2)  # noqa: E731
    assert f(0, 5) == 1 and f(1, 5) == 2
    assert f(2, 5) == 0                    # 3rd win in a row -> back to 1x
    assert f(0, -5) == 0 and f(1, -5) == 0 and f(2, -5) == 0
    assert f(1, 0.0) == 0                  # scratch counts as a loss
    assert S.ladder_after_close(1, -5) == 2  # default is still the loss ladder


def test_elite5k_sizes_fit_at_day_start():
    room = S.Room(5000, 3.0, 150, 250, 5000)
    base = 5000 * 0.375 / 100
    assert base == 18.75
    for step, want in ((0, 18.75), (1, 37.5), (2, 75.0)):
        p = S.plan_entry(step, base, 26900, 0, NAS, room, 0, 20, 0.05, "reset", leverage=10, distance_points=45)
        assert p.ok and p.step == step and not p.reset_to_zero
        assert want - 0.01 <= p.risk_usd <= want + 1e-9    # size floored to 0.0001
    # after losses the day room is smaller: 4x no longer fits -> back to 1x
    small = S.Room(5000, 3.0, 110, 250, 5000)
    p = S.plan_entry(2, base, 26900, 0, NAS, small, 0, 20, 0.05, "reset", leverage=10, distance_points=45)
    assert p.ok and p.step == 0 and p.reset_to_zero


def test_engine_win_win_win_then_loss(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg=WIN)
    e.start()
    e.warm()
    e.tick()

    def risk():                            # test markets use D = 0.25% of the fill price
        p = e.pos("NAS100")
        return p["size"] * p["entry_price"] * 0.0025

    base = 100000 * 0.375 / 100            # sandbox $100K in this test kit -> $375
    risks = [risk()]
    for want_step in (1, 2, 0):            # three wins: 1x -> 2x -> 4x -> back to 1x
        p = e.pos("NAS100")
        e.set_price("NAS100", p["entry_price"] * 1.0026)
        assert e.bot.store.step("NAS100") == want_step
        risks.append(risk())
    for r, mult in zip(risks, (1, 2, 4, 1)):
        assert abs(r - base * mult) < 1.0, (risks, mult)
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] * 1.0026)   # win -> step 1
    assert e.bot.store.step("NAS100") == 1
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] * 0.997)    # loss at 2x -> back to 1x
    assert e.bot.store.step("NAS100") == 0
    assert abs(risk() - base) < 1.0
    assert len(e.api.positions) == 1


# ---------------------------------------------------------------- funded stage (owner 2026-11-30)
# Evaluation: win ladder at 0.375%. Funded: loss ladder at 0.2% ($10 on Elite 5K) = most payouts in E444/E445.
LIVE_LIKE = {"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375,
             "funded": {"ladder_mode": "loss", "base_risk_pct": 0.2}}


def _risk(e):
    p = e.pos("NAS100")
    return p["size"] * p["entry_price"] * 0.0025


def test_live_config_funded_settings():
    assert LIVE_CFG["funded"] == {"ladder_mode": "loss", "base_risk_pct": 0.2}


def test_funded_account_uses_loss_ladder_at_0_2pct(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg=LIVE_LIKE, stage="funded")
    e.start()
    e.warm()
    e.tick()
    assert abs(_risk(e) - 200) < 1.0               # 0.2% of the $100K test account
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] * 0.997)   # loss -> loss ladder climbs, risk doubles
    assert e.bot.store.step("NAS100") == 1
    assert abs(_risk(e) - 400) < 2.0
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] * 1.0026)  # win -> back to base
    assert e.bot.store.step("NAS100") == 0
    # the account is now +$200, past the +$50 payout trigger: flat, waiting for the payout
    assert e.pos("NAS100") is None and e.bot.payout_wait


def test_evaluation_account_uses_win_ladder(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg=LIVE_LIKE, stage="evaluation")
    e.start()
    e.warm()
    e.tick()
    assert abs(_risk(e) - 375) < 1.0
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] * 0.997)   # loss -> stays at base
    assert e.bot.store.step("NAS100") == 0


def test_elite_sim_stage_picks_the_ladder(tmp_path):
    from mfp_bot.elite import EliteSim
    from mfp_testkit import Clock
    cfg = dict(LIVE_LIKE, sim_account={"enabled": True, "base_risk_pct": 0.375})
    clock = Clock(1796036400.0)
    elite = EliteSim(cfg, ("NAS100",), tmp_path / "elite.json", clock, buffer_usd=20)
    e = Env(tmp_path, markets=("NAS100",), cfg=cfg, clock=clock, elite=elite)
    e.start()
    e.warm()
    assert e.bot.ladder_settings("NAS100") == ("win", 0.375)
    assert elite.base_risk_usd("NAS100") == 18.75
    elite.acc("NAS100")["stage"] = "funded"
    assert e.bot.ladder_settings("NAS100") == ("loss", 0.2)
    assert elite.base_risk_usd("NAS100", e.bot.ladder_settings("NAS100")[1]) == 10.0
