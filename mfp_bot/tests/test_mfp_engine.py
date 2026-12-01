"""Engine against the fake API: always-in loop, ladder persistence, reconcile, exits, idempotency."""
from mfp_testkit import Env, utc

from mfp_bot.api import ApiError
from mfp_bot.engine import Bot
from mfp_bot.state import StateStore


def nas_only(tmp_path, **kw):
    e = Env(tmp_path, markets=("NAS100",), **kw)
    e.start()
    e.warm()
    return e


def test_opens_at_once_on_start(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    assert len(e.creates()) == 1
    p = e.pos("NAS100")
    assert p and p["side"] == "long"
    ex = e.exits("NAS100")
    d = 26000 * 0.25 / 100
    assert abs(ex["take_profit"]["trigger_price"] - (26000 + d)) < 1e-6
    assert abs(ex["stop_loss"]["trigger_price"] - (26000 - d)) < 1e-6
    # 0.1% of 100k = $100 risk / D 65 = 1.5384 (floored)
    assert p["size"] == 1.5384


def test_always_in_loop_win_and_loss(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    d = 65.0
    e.set_price("NAS100", 26000 + d + 1)            # TP hit -> win -> step 0, re-enter at once
    assert e.bot.store.step("NAS100") == 0
    assert len(e.creates()) == 2
    p = e.pos("NAS100")
    entry = p["entry_price"]
    e.set_price("NAS100", entry - entry * 0.0025 - 1)  # SL hit -> loss -> step 1, re-enter doubled
    assert e.bot.store.step("NAS100") == 1
    assert len(e.creates()) == 3
    p2 = e.pos("NAS100")
    assert abs(p2["size"] * p2["entry_price"] * 0.0025 - 200) < 1.0   # risk doubled to ~$200
    entry2 = p2["entry_price"]
    e.set_price("NAS100", entry2 - entry2 * 0.0025 - 1)  # another loss -> step 2
    assert e.bot.store.step("NAS100") == 2
    p3 = e.pos("NAS100")
    e.set_price("NAS100", p3["entry_price"] * 1.0026)    # win -> back to step 0
    assert e.bot.store.step("NAS100") == 0
    assert len(e.api.positions) == 1


def test_entry_follows_ema_direction(tmp_path):
    e = Env(tmp_path, markets=("BTC",), trend="short")
    e.start()
    e.warm()
    e.tick()
    assert e.pos("BTC")["side"] == "short"


def test_never_two_positions_per_market(tmp_path):
    e = nas_only(tmp_path)
    e.tick(20)
    assert len(e.creates()) == 1
    assert len(e.api.positions) == 1


def test_ladder_step_persists(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] * 0.997)  # loss
    assert e.bot.store.step("NAS100") == 1
    again = StateStore(e.store_path)
    assert again.step("NAS100") == 1


def test_restart_adopts_open_position(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    assert len(e.creates()) == 1
    # new bot process, same server and state
    e2 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock)
    e2.start()
    e2.warm()
    e2.tick(10)
    assert len(e2.creates()) == 1            # nothing new was sent
    assert "NAS100" in e2.bot.positions


def test_adopts_foreign_position_without_state(tmp_path):
    e = Env(tmp_path, markets=("NAS100",))
    # a position already on the server (opened elsewhere), with exits
    e.api.create_order({"market_id": "composite|XYZ100", "side": "sell", "size": 0.5, "leverage": 5,
                        "margin_mode": "cross", "take_profit_price": 25900, "stop_loss_price": 26100}, "pre")
    e.events.clear()
    e.api.calls.clear()
    e.start()
    e.warm()
    e.tick(5)
    assert not e.creates()
    assert e.bot.positions["NAS100"]["side"] == "short"
    assert not [c for c in e.api.calls if c[0] == "put_exit_orders"]   # adopted exits left alone


def test_restart_counts_close_that_happened_offline(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    # bot is "off": the stop fills while nobody listens
    e.prices["composite|XYZ100"] = p["entry_price"] * 0.997
    e.api.on_price("composite|XYZ100", p["entry_price"] * 0.997)
    e.events.clear()
    e2 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock)
    e2.start()
    assert e2.bot.store.step("NAS100") == 1


def test_exits_missing_are_placed(tmp_path):
    e = nas_only(tmp_path)
    e.api.attach_exits = False
    e.tick()
    assert not e.exits("NAS100")
    e.tick(4)                                 # past exit_grace_sec
    puts = [c for c in e.api.calls if c[0] == "put_exit_orders"]
    assert len(puts) == 1
    ops = puts[0][1]["operations"]
    assert {o["group"] for o in ops} == {"tp", "sl"}
    assert ops[0]["oco_pair_with_operation_index"] == 1 and ops[1]["oco_pair_with_operation_index"] == 0
    ex = e.exits("NAS100")
    assert set(ex) == {"take_profit", "stop_loss"}


def test_exits_cannot_be_placed_closes_position(tmp_path):
    e = nas_only(tmp_path)
    e.api.attach_exits = False
    e.api.fail_exit_put = True
    e.tick()
    first = e.creates()[0]
    e.tick(4)
    assert [c for c in e.api.calls if c[0] == "close_position"]
    assert first in e.creates()


def test_exits_recentred_on_actual_fill(tmp_path):
    e = nas_only(tmp_path)
    # the server fills 10 points worse than the feed price the exits were computed from
    orig = e.api.price_fn
    e.api.price_fn = lambda mid: orig(mid) + 10
    e.tick()
    e.api.price_fn = orig
    e.tick(4)
    puts = [c for c in e.api.calls if c[0] == "put_exit_orders"]
    assert puts and all(o["kind"] == "modify" for o in puts[0][1]["operations"])
    ex = e.exits("NAS100")
    fill = e.pos("NAS100")["entry_price"]
    d = 26000 * 0.0025
    assert abs(ex["take_profit"]["trigger_price"] - (fill + d)) < 1e-6
    assert abs(ex["stop_loss"]["trigger_price"] - (fill - d)) < 1e-6


def test_lost_response_is_looked_up_not_duplicated(tmp_path):
    e = nas_only(tmp_path)
    e.api.network_fail_next = 1
    e.api.network_fail_lands = True           # order landed, response lost
    e.bot.stream_ok = False                    # and no stream to tell us
    e.tick()
    e.tick(20)
    assert len({c[1] for c in e.creates()}) == 1     # only one idempotency key ever used
    assert len(e.api.positions) == 1


def test_request_that_never_landed_is_resent_with_same_key(tmp_path):
    e = nas_only(tmp_path)
    e.api.network_fail_next = 1
    e.api.network_fail_lands = False
    e.tick()
    assert not e.api.positions
    e.tick(16)                                  # pending_timeout_sec 15
    keys = [c[1] for c in e.creates()]
    assert len(keys) == 2 and keys[0] == keys[1]
    assert len(e.api.positions) == 1


def test_rejected_entry_backs_off(tmp_path):
    e = nas_only(tmp_path)
    e.api.reject_next = ApiError(422, "rule_violation", "market closed")
    e.tick()
    assert not e.api.positions and len(e.creates()) == 1
    e.tick(2)
    assert len(e.creates()) == 1               # still backing off
    e.tick(5)
    assert len(e.api.positions) == 1


def test_step0_not_fitting_stops_market_for_day(tmp_path):
    e = nas_only(tmp_path)
    e.api.balance = 97000 + 130                # room 130 < 100 + 20 slip + 20 buffer
    e.bot.refresh_account(force=True)
    e.tick(6)
    assert not e.creates()
    assert "NAS100" in e.bot.store.data["market_stops"]
    until = e.bot.store.data["market_stops"]["NAS100"]["until"]
    assert until == utc(2026, 12, 1, 5, 0)


def test_ladder_full_reset(tmp_path):
    e = nas_only(tmp_path)
    e.bot.store.set_step("NAS100", 5)          # $3,200 > 50% of $3,000 allowance
    e.tick()
    assert e.bot.store.step("NAS100") == 0
    assert e.pos("NAS100")["size"] == 1.5384


def test_ladder_full_halt_mode(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg={"on_ladder_full": "halt"})
    e.start()
    e.warm()
    e.bot.store.set_step("NAS100", 5)
    e.tick()
    assert not e.creates()
    assert "NAS100" in e.bot.store.data["market_stops"]


def test_second_market_counts_first_market_stop_risk(tmp_path):
    e = Env(tmp_path)
    e.start()
    e.warm()
    e.api.balance = 97000 + 250
    e.bot.refresh_account(force=True)
    e.tick()
    # NAS opens first: $100 risk + $20 slippage. BTC alone would fit (100 + 12.5 + 20 <= 250) but with
    # NAS's $120 stop risk it needs 252.5 > 250 -> it must not open
    assert e.pos("NAS100") is not None
    assert e.pos("BTC") is None
    assert "BTC" in e.bot.store.data["market_stops"]


def test_bot_class_used(tmp_path):
    assert isinstance(nas_only(tmp_path).bot, Bot)
