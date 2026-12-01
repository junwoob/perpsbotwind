"""Rate limiter, idempotent retry in the REST client, auth errors, key redaction."""
import logging

from mfp_testkit import Clock  # noqa: F401

from mfp_bot.api import ApiError, AuthError, MfpApi, NetworkError, redact
from mfp_bot.ratelimit import RateLimiter


# ---------------------------------------------------------------- rate limiter
def test_min_interval():
    c = Clock(1000.0)
    rl = RateLimiter("o", min_interval=0.6, clock=c)
    assert rl.try_acquire()
    assert not rl.try_acquire()
    c.advance(0.59)
    assert not rl.try_acquire()
    c.advance(0.02)
    assert rl.try_acquire()


def test_per_minute_and_per_hour():
    c = Clock(0.0)
    rl = RateLimiter("o", min_interval=0.6, per_minute=25, per_hour=200, clock=c)
    n = 0
    for _ in range(200):          # one try per second for 200 s
        if rl.try_acquire():
            n += 1
        c.advance(1.0)
    assert n <= 25 * 4            # never more than 25 in any minute
    c2 = Clock(0.0)
    rl2 = RateLimiter("o", min_interval=0.6, per_minute=25, per_hour=200, clock=c2)
    got = 0
    for _ in range(4000):         # 4000 s > 1 h: hour cap must hold
        if rl2.try_acquire():
            got += 1
        c2.advance(0.9)
    times = list(rl2._stamps)
    for i in range(len(times)):
        window = [t for t in times if times[i] <= t < times[i] + 3600]
        assert len(window) <= 200
    for i in range(len(times)):
        window = [t for t in times if times[i] <= t < times[i] + 60]
        assert len(window) <= 25


def test_penalize_retry_after():
    c = Clock(0.0)
    rl = RateLimiter("g", per_minute=20, clock=c)
    rl.penalize(7)
    assert not rl.try_acquire()
    c.advance(7.01)
    assert rl.try_acquire()


def test_acquire_blocks_until_free():
    c = Clock(0.0)
    slept = []

    def sleep(s):
        slept.append(s)
        c.advance(s)
    rl = RateLimiter("o", min_interval=0.6, clock=c, sleep=sleep)
    rl.acquire()
    rl.acquire()
    assert abs(c() - 0.6) < 1e-6 and slept


# ---------------------------------------------------------------- REST client
class Resp:
    def __init__(self, status, body, headers=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self.content = b"x"

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "json": json, "headers": dict(headers or {})})
        nxt = self.script.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def mk(session):
    c = Clock(0.0)
    return MfpApi("https://sandbox.example", "fp_test_SECRETSECRET", RateLimiter("o", clock=c),
                  RateLimiter("g", clock=c), session=session, sleep=lambda s: c.advance(s))


def test_idempotent_retry_reuses_key_and_accepts_replay():
    order = {"id": "o1", "status": "filled", "fill_price": 100}
    s = FakeSession([TimeoutError("read timeout"), Resp(200, {"data": order})])
    api = mk(s)
    status, got = api.create_order({"account_id": "a", "market_id": "m", "side": "buy", "size": 1,
                                    "leverage": 2, "margin_mode": "cross"}, "idem-123")
    assert status == 200 and got["id"] == "o1"
    assert len(s.calls) == 2
    assert s.calls[0]["headers"]["Idempotency-Key"] == s.calls[1]["headers"]["Idempotency-Key"] == "idem-123"
    assert s.calls[0]["json"] == s.calls[1]["json"]


def test_retry_after_429_then_ok():
    s = FakeSession([Resp(429, {"error": {"code": "rate_limited"}}, {"Retry-After": "3"}),
                     Resp(201, {"data": {"id": "o2", "status": "pending"}})])
    api = mk(s)
    status, got = api.create_order({}, "k")
    assert status == 201 and got["id"] == "o2" and len(s.calls) == 2


def test_422_rule_reject_not_retried():
    s = FakeSession([Resp(422, {"error": {"code": "rule_violation", "message": "no", "rule_id": "x"}})])
    api = mk(s)
    try:
        api.create_order({}, "k")
        assert False
    except ApiError as e:
        assert e.status == 422 and e.code == "rule_violation"
    assert len(s.calls) == 1


def test_auth_error_never_retried():
    for st in (401, 403):
        s = FakeSession([Resp(st, {"error": {"code": "invalid_api_key"}})])
        api = mk(s)
        try:
            api.get_account("a")
            assert False
        except AuthError as e:
            assert e.status == st
        assert len(s.calls) == 1


def test_network_error_gives_up_as_unknown():
    s = FakeSession([ConnectionError("x")] * 10)
    api = mk(s)
    try:
        api.create_order({}, "k")
        assert False
    except NetworkError:
        pass
    assert all(c["headers"]["Idempotency-Key"] == "k" for c in s.calls)


def test_bulk_close_repeats_202_with_same_key():
    s = FakeSession([Resp(202, {"data": {"status": "running"}}, {"Retry-After": "1"}),
                     Resp(200, {"data": {"status": "completed", "total_count": 2, "succeeded_count": 2}})])
    api = mk(s)
    res = api.close_all_positions("acc", "bulk-1")
    assert res["status"] == "completed"
    assert [c["headers"]["Idempotency-Key"] for c in s.calls] == ["bulk-1", "bulk-1"]


def test_public_markets_sends_no_auth_header():
    s = FakeSession([Resp(200, {"data": []})])
    api = MfpApi("https://x", None, RateLimiter("o"), RateLimiter("g"), session=s)
    api.list_markets()
    assert "Authorization" not in s.calls[0]["headers"]


def test_key_never_logged():
    records = []

    class H(logging.Handler):
        def emit(self, r):
            records.append(r.getMessage())
    from mfp_bot.api import install_redaction
    lg = logging.getLogger("mfp")
    h = H()
    lg.addHandler(h)
    old_level = lg.level
    lg.setLevel(logging.INFO)
    install_redaction(lg)
    try:
        s = FakeSession([TimeoutError("t"), Resp(500, {"error": {"code": "x"}}),
                         Resp(201, {"data": {"id": "o"}})])
        mk(s).create_order({}, "k")
        logging.getLogger("mfp.test").info("header was Bearer fp_test_SECRETSECRET")
    finally:
        lg.removeHandler(h)
        lg.setLevel(old_level)
    assert records and not any("SECRETSECRET" in r for r in records)
    assert redact("Authorization: Bearer abc.def") == "Authorization: Bearer <redacted>"
    assert "fp_live_" not in redact("key fp_live_abc123")
