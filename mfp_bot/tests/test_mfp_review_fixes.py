"""Regression tests for the bugs found in the 2026-11-29 independent review (one test per fix)."""
import io
import logging

from mfp_testkit import Env, utc

from mfp_bot.api import ApiError, RedactFilter
from mfp_bot.ratelimit import RateLimiter

NAS_MID = "composite|XYZ100"


def nas_only(tmp_path, **kw):
    e = Env(tmp_path, markets=("NAS100",), **kw)
    e.start()
    e.warm()
    return e


def frame(e, ev, pos):
    return ("account_frame", {"type": "position", "event": ev, "account_id": e.api.account_id, "position": pos})


# A. the doubled step must be sized on an account view taken after the loss, not before it
def test_next_step_sized_on_balance_after_the_close(tmp_path):
    e = nas_only(tmp_path)
    e.api.balance = 97000 + 330
    e.bot.refresh_account(force=True)
    e.tick()                                   # step 0 opens, account view is 1 s old
    assert e.pos("NAS100")["size"] == 1.5384
    e.set_price("NAS100", 25900)               # stop fills at 25935: -$100, real room now $230
    # step 1 ($200 + $40 slippage + $20 buffer = $260) does not fit $230 -> reset to step 0
    p = e.pos("NAS100")
    assert p is not None
    assert e.bot.store.step("NAS100") == 0
    assert abs(p["size"] * p["entry_price"] * 0.0025 - 100) < 1.0


# B. replayed / out-of-order events of an old position must not remove the open one
def test_replayed_old_position_events_keep_the_open_position(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    old = e.pos("NAS100")
    e.set_price("NAS100", old["entry_price"] * 0.997)   # loss -> closed -> next trade opens
    new = e.pos("NAS100")
    assert new and new["id"] != old["id"]
    n = len(e.creates())
    closed = dict(e.api.closed[old["id"]])
    e.bot.handle(frame(e, "opened", dict(closed, status="open")))   # stream replay after a reconnect
    e.bot.handle(frame(e, "closed", closed))
    assert e.bot.positions["NAS100"]["id"] == new["id"]
    e.tick(10)
    assert len(e.creates()) == n
    assert len(e.api.positions) == 1


# C. a full view that leaves out an open position must not be read as "closed" (-> second entry)
def test_incomplete_snapshot_does_not_open_a_second_position(tmp_path):
    e = nas_only(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    e.bot.handle(("account_frame", {"type": "snapshot", "account_id": e.api.account_id,
                                    "account": {"id": e.api.account_id, "balance": e.api.balance},
                                    "orders": list(e.api.orders.values()), "positions": []}))
    e.pump()
    assert e.bot.positions["NAS100"]["id"] == p["id"]
    assert e.bot.store.step("NAS100") == 0     # not counted as a loss
    e.tick(40)                                 # includes the 30 s REST re-check
    assert len(e.creates()) == 1
    assert e.bot.store.step("NAS100") == 0


# D. a 5xx after the order was created is an unknown outcome, not a rejection
def test_5xx_after_landing_is_looked_up_not_resent(tmp_path):
    e = nas_only(tmp_path)
    orig = e.api.create_order
    seen = {"n": 0}

    def flaky(body, key):
        seen["n"] += 1
        if seen["n"] == 1:
            orig(body, key)
            e.events.clear()                   # the stream frames were lost too
            raise ApiError(502, "bad_gateway", "upstream timeout")
        return orig(body, key)

    e.api.create_order = flaky
    e.tick(25)
    assert len({c[1] for c in e.creates()}) == 1
    assert len(e.api.positions) == 1
    assert "NAS100" in e.bot.positions


# E. exits that cannot be fixed (and a close that fails) must not retry every second
def test_failing_exit_fix_is_throttled(tmp_path):
    e = nas_only(tmp_path)
    e.api.attach_exits = False
    e.api.fail_exit_put = True

    def boom(*a, **k):
        raise ApiError(503, "unavailable", "try later")

    e.api.close_position = boom
    e.api.close_all_positions = boom
    e.tick(25)
    puts = [c for c in e.api.calls if c[0] == "put_exit_orders"]
    assert 1 <= len(puts) <= 3


# G. a doubled size refused for margin is a full ladder, not something to retry forever
def test_margin_refusal_of_doubled_step_resets_ladder(tmp_path):
    e = nas_only(tmp_path)
    e.bot.store.set_step("NAS100", 2)
    e.api.reject_next = ApiError(422, "insufficient_margin", "insufficient margin for this order")
    e.tick()
    assert not e.api.positions
    assert e.bot.store.step("NAS100") == 0
    e.tick(6)
    assert e.pos("NAS100")["size"] == 1.5384


def test_non_size_refusal_keeps_the_step(tmp_path):
    e = nas_only(tmp_path)
    e.bot.store.set_step("NAS100", 2)
    e.api.reject_next = ApiError(422, "market_closed", "market closed")
    e.tick()
    assert e.bot.store.step("NAS100") == 2


def test_account_total_notional_counts_the_other_position(tmp_path):
    e = Env(tmp_path)
    e.start()
    e.warm()
    e.bot.policy = {"limits": {}, "maximum_total_notional_usd": 60000}
    e.tick()
    assert e.pos("NAS100") is not None          # ~$40k
    assert e.pos("BTC") is None                 # ~$25k more would exceed $60k


def test_stale_available_margin_counts_the_other_position(tmp_path):
    e = Env(tmp_path)
    e.start()
    e.warm()
    e.bot.markets["NAS100"]["leverage"] = 1     # NAS step 0 uses ~$40k of margin
    e.bot.markets["BTC"]["leverage"] = 1        # BTC needs ~$25k
    e.api.balance = 60000                       # $60k of cash; daily room $3,000, drawdown rule off
    e.api.day_start_balance = 60000
    e.api.max_dd_pct = 50
    e.bot.refresh_account(force=True)
    e.tick()
    assert e.pos("NAS100") is not None
    assert e.pos("BTC") is None                 # $25k margin > $60k - $40k left


# H. an entry that never reached the server is not re-sent minutes later with stale prices
def test_old_unsent_pending_is_replanned_not_resent(tmp_path):
    e = nas_only(tmp_path)
    e.api.network_fail_next = 1
    e.api.network_fail_lands = False
    e.tick()
    assert not e.api.positions
    e.clock.advance(120)                        # e.g. the bot was restarted 2 minutes later
    e.tick()
    keys = [c[1] for c in e.creates()]
    assert len(keys) == 2 and keys[0] != keys[1]
    assert len(e.api.positions) == 1


# I. on_ladder_full = "halt": the market comes back next day at step 0 instead of never again
def test_halt_mode_market_restarts_at_step0_next_day(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), cfg={"on_ladder_full": "halt"})
    e.start()
    e.warm()
    e.bot.store.set_step("NAS100", 5)
    e.tick()
    assert "NAS100" in e.bot.store.data["market_stops"]
    e.clock.t = utc(2026, 12, 1, 5, 0, 1)
    e.tick()
    assert e.bot.store.step("NAS100") == 0
    assert e.pos("NAS100")["size"] == 1.5384


# M. New York midnight before the firm's own reset: wait for it, do not halt a second day
def test_midnight_waits_for_the_firm_reset_instead_of_a_second_halt(tmp_path):
    e = nas_only(tmp_path)
    e.api.balance = 97000 + 10
    e.tick(61)
    assert e.bot.store.data["halt"]["kind"] == "daily"
    e.clock.t = utc(2026, 12, 1, 5, 0, 1)      # 00:00:01 New York, firm floor not reset yet
    e.tick()
    h = e.bot.store.data["halt"]
    assert h and h["until"] < utc(2026, 12, 1, 5, 5)
    e.api.new_day()                             # the firm rolls a little later
    e.tick(61)
    assert e.bot.store.data["halt"] is None
    assert e.pos("NAS100") is not None


# L. entries leave order requests for exits and the daily-loss flatten
def test_entries_keep_an_order_budget_reserve(tmp_path):
    e = nas_only(tmp_path)
    lim = RateLimiter("orders", 0.6, 25, 200, clock=e.clock)
    lim._stamps.extend([e.clock() - 100.0] * 190)
    e.api.order_limiter = lim
    e.tick(3)
    assert not e.creates()


# J. tracebacks are scrubbed too (log.exception formats them after the message filter)
def test_traceback_with_key_is_redacted():
    buf = io.StringIO()
    lg = logging.getLogger("redact_review_test")
    lg.propagate = False
    lg.setLevel(logging.DEBUG)
    h = logging.StreamHandler(buf)
    h.addFilter(RedactFilter())
    lg.addHandler(h)
    try:
        raise ValueError("header value 'Bearer fp_test_SECRET123'")
    except ValueError:
        lg.exception("boom")
    lg.removeHandler(h)
    out = buf.getvalue()
    assert "boom" in out and "SECRET123" not in out
