"""Breakeven stop at exactly $0 net (owner 2026-12-01): the stop goes past the entry by both fees, so a breakeven
exit nets ~$0 after the entry AND exit fee, rounded to the price tick in the trade's favour (never below $0)."""
from mfp_testkit import LIVE_CFG, Env

D = 45.0
LIVE_MARKETS = LIVE_CFG["markets"]


def env(tmp_path, cfg=None, trend="long"):
    c = {"breakeven_at_r": 0.5, "markets": LIVE_MARKETS}   # real fees (NAS100 0.0025% per side, tick 0.1)
    c.update(cfg or {})
    e = Env(tmp_path, markets=("NAS100",), cfg=c, trend=trend)
    e.markets["NAS100"]["distance_points"] = D
    e.start()
    e.warm()
    e.tick()
    e.tick(4)
    assert e.pos("NAS100") is not None and e.bot.exit_checked.get("NAS100")
    return e


def net_at(side, entry, stop, size, fee):
    """Net P&L after both fees if the stop fills at `stop` (fees per side on that side's notional)."""
    gross = size * ((stop - entry) if side == "long" else (entry - stop))
    return gross - fee * size * entry - fee * size * stop


def test_live_config_fees_and_ticks():
    assert LIVE_MARKETS["NAS100"]["fee_pct"] == 0.0025 and LIVE_MARKETS["NAS100"]["price_tick"] == 0.1
    assert LIVE_MARKETS["BTC"]["fee_pct"] == 0.03
    assert LIVE_CFG["breakeven_scratch_max_r"] == 0.1


def test_breakeven_price_nets_zero_long_and_short(tmp_path):
    e = env(tmp_path)
    b = e.bot
    f = 0.0025 / 100
    for entry in (26922.7, 26968.2, 27094.2):
        for side in ("long", "short"):
            s = b.breakeven_price("NAS100", side, entry)
            n = net_at(side, entry, s, 1.0, f)
            assert n >= -1e-9                     # never below $0 net
            assert n < 0.1 + 1e-9                 # at most one 0.1 tick (per unit) above $0
            assert abs(round(s * 10) - s * 10) < 1e-6   # on the 0.1 tick
            off = (s - entry) if side == "long" else (entry - s)
            assert 1.2 < off < 1.5                # ~1.35 points at ~27,000
    # BTC: 0.03% per side -> ~0.06% of price
    s = b.breakeven_price("BTC", "long", 58000.0)
    assert net_at("long", 58000.0, s, 1.0, 0.03 / 100) >= -1e-9 and 34.0 < s - 58000.0 < 35.0


def test_engine_moves_stop_to_fee_breakeven(tmp_path):
    e = env(tmp_path)
    p = e.pos("NAS100")
    entry = p["entry_price"]
    want = e.bot.breakeven_price("NAS100", "long", entry)
    assert want > entry
    e.set_price("NAS100", entry + 0.5 * D)
    e.tick()
    n = e.bot.store.data["positions"]["NAS100"]
    assert n["be_moved"] and n["sl"] == want and n["want_sl"] == want
    assert e.exits("NAS100")["stop_loss"]["trigger_price"] == want


def test_short_moves_stop_below_entry(tmp_path):
    e = env(tmp_path, trend="short")
    p = e.pos("NAS100")
    entry = p["entry_price"]
    want = e.bot.breakeven_price("NAS100", "short", entry)
    assert want < entry
    e.set_price("NAS100", entry - 0.5 * D)
    e.tick()
    assert e.exits("NAS100")["stop_loss"]["trigger_price"] == want


def test_fee_breakeven_exit_is_a_scratch_not_a_win(tmp_path):
    # the server reports realized P&L incl. the exit fee only, so a fee-breakeven exit shows ~ +1 entry fee;
    # anything up to 0.1R after a breakeven move is still a scratch (step unchanged)
    e = env(tmp_path, cfg={"ladder_mode": "win", "win_ladder_max_step": 2, "base_risk_pct": 0.375})
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 0.5 * D)
    e.tick()
    be = e.bot.store.data["positions"]["NAS100"]["sl"]
    e.set_price("NAS100", be)                    # the breakeven stop fills
    assert p["id"] in e.api.closed and e.api.closed[p["id"]]["realized_pnl"] > 0   # (fake API: no fees)
    assert e.bot.store.step("NAS100") == 0       # unchanged, NOT a win climb to 1


def test_scratch_tolerance_is_a_tenth_of_r(tmp_path):
    e = env(tmp_path)
    n = e.bot.store.data["positions"]["NAS100"]
    assert abs(e.bot._be_scratch_tolerance("NAS100", n) - 0.1 * n["size"] * D) < 1e-9
    # old notes without a size: falls back to the step's planned risk
    assert abs(e.bot._be_scratch_tolerance("NAS100", {"step": 2}) - 0.1 * e.bot.base_risk_usd("NAS100") * 4) < 1e-9
