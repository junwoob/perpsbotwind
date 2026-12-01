"""Independent review 2026-11-30 of the owner's evening changes: regression tests for the bugs found."""
from mfp_testkit import Env, utc

from mfp_bot.api import NetworkError
from mfp_bot.news import NewsGuard


def funded(tmp_path, **kw):
    news = NewsGuard(False, 10, 2, fetch=lambda: [])
    e = Env(tmp_path, markets=("NAS100",), stage="funded", news=news, **kw)
    e.start()
    e.warm()
    return e


def test_win_that_reaches_payout_target_opens_no_new_trade(tmp_path):
    # A take-profit pushes the realized balance over starting balance + $50. The close triggers the next
    # entry, whose account refresh is what notices the payout target: that entry must not be sent.
    e = funded(tmp_path)
    e.tick()
    p = e.pos("NAS100")
    assert p is not None
    creates = len(e.creates())
    tp = next(o["trigger_price"] for o in e.api.orders.values() if o.get("bracket_role") == "take_profit")
    e.set_price("NAS100", tp + 1)                    # TP fills: +$100 realized -> balance 100,100
    assert e.bot.store.data["payout_wait"]
    assert len(e.creates()) == creates and not e.api.positions
    e.tick(120)
    assert len(e.creates()) == creates and not e.api.positions


def test_account_refresh_in_try_entry_rechecks_all_entry_blocks(tmp_path):
    # Same path, other block: the refresh inside try_entry sees the account is no longer active.
    e = Env(tmp_path, markets=("NAS100",))
    e.start()
    e.warm()
    real = e.api.account

    def inactive():
        a = real()
        a["status"] = "suspended"
        return a
    e.bot.account_at = -1e9                          # force the refresh inside try_entry
    e.api.account = inactive
    assert e.bot.try_entry("NAS100") is False
    assert not e.creates()


def test_unlanded_entry_is_not_resent_in_the_daily_break(tmp_path):
    # Entry sent at 16:59:55 New York times out before reaching the server; the look-up runs after 17:00
    # (daily break). It must be dropped, not re-sent into the break.
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 11, 30, 21, 59, 50))
    e.start()
    e.warm()
    e.api.network_fail_next = 1
    e.api.network_fail_lands = False
    e.tick(5)                                        # 16:59:55: entry attempted, outcome unknown
    assert e.bot.store.data["pending"].get("NAS100")
    n = len(e.creates())
    e.tick(30)                                       # 17:00:25: pending look-up in the break
    assert len(e.creates()) == n and not e.api.positions
    assert not e.bot.store.data["pending"]
    e.clock.t = utc(2026, 11, 30, 23, 0)             # 18:00: trading again
    e.tick()
    assert e.pos("NAS100") is not None


def test_test_discord_samples_are_marked_test_and_real_alerts_are_not():
    # README promises the samples are marked TEST: a sample "PAYOUT READY: request $50" in the payout
    # channel must not look like a real one.
    from mfp_bot.notify import Notifier
    n = Notifier("https://discord.com/api/webhooks/1/A", "https://discord.com/api/webhooks/2/B",
                 start_thread=False)
    n.samples()
    got = []
    while not n.q.empty():
        got.append(n.q.get()[1]["embeds"][0]["title"])
    assert len(got) == 9 and all(t.startswith("TEST - ") for t in got)
    n.payout_ready(50, 100050, 100050)
    assert n.q.get()[1]["embeds"][0]["title"] == "💰 PAYOUT READY: request $50"


def test_unlanded_entry_found_at_weekend_restart_is_not_resent(tmp_path):
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 12, 4, 21, 54, 40))   # Fri 16:54:40
    e.start()
    e.warm()
    e.api.network_fail_next = 1
    e.api.network_fail_lands = False
    e.tick(5)
    assert e.bot.store.data["pending"].get("NAS100")
    # crash; restart 30 s later in the Friday flatten window
    e.clock.t = utc(2026, 12, 4, 21, 55, 15)
    e2 = Env(tmp_path, markets=("NAS100",), api=e.api, clock=e.clock)
    n = len(e.creates())
    e2.start()
    e2.warm()
    e2.tick(5)
    assert len(e2.creates()) == n and not e.api.positions
