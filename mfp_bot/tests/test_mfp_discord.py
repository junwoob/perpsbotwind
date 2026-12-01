"""Discord alerts: embeds, channels, 429 retry_after, 1 message/second, never raises or blocks, URL never
logged, missing files skipped. All HTTP posts are mocked - nothing is sent to Discord."""
import logging
import time

from mfp_testkit import Env, utc

from mfp_bot.news import NewsGuard
from mfp_bot.notify import Notifier

TRADE = "https://discord.com/api/webhooks/111/TRADESECRET"
PAYOUT = "https://discord.com/api/webhooks/222/PAYOUTSECRET"


class Resp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._b = body or {}
        self.headers = {}

    def json(self):
        return self._b


class Recorder(Notifier):
    """Keeps every alert instead of posting it."""

    def __init__(self):
        super().__init__(TRADE, PAYOUT, start_thread=False)
        self.out = []

    def send(self, channel, title, color, fields, description=""):
        self.out.append((channel, title, description))


def titles(rec, channel=None):
    return [t for c, t, _ in rec.out if channel is None or c == channel]


# ---------------------------------------------------------------- sender
def test_embed_shape_and_channels():
    posted = []
    n = Notifier(TRADE, PAYOUT, post=lambda url, json, timeout: posted.append((url, json)) or Resp(204),
                 start_thread=False, sleep=lambda s: None)
    n.entry("NAS100", "long", 2.2222, 26000, 26045, 25955, 0, 100)
    n.payout_ready(50, 100050.77, 100050.77)
    while not n.q.empty():
        n._deliver(*n.q.get())
    (u1, b1), (u2, b2) = posted
    assert u1 == TRADE and u2 == PAYOUT
    e1 = b1["embeds"][0]
    # compact box (owner 2026-12-01): title + one short line, no fields, no timestamp
    assert e1["title"] == "🟢 NAS100 LONG @ 26,000" and isinstance(e1["color"], int)
    assert "fields" not in e1 and "timestamp" not in e1 and "footer" not in e1
    assert e1["description"] == "TP 26,045 · SL 25,955 · risk $100.00 (1x)"
    assert b2["embeds"][0]["title"] == "💰 PAYOUT READY: request $50"


def test_429_retry_after_is_respected():
    script = [Resp(429, {"retry_after": 2.5}), Resp(204)]
    slept = []
    n = Notifier(TRADE, None, post=lambda url, json, timeout: script.pop(0), start_thread=False,
                 sleep=slept.append, min_interval=0)
    assert n._deliver("trade", {"embeds": []})
    assert 2.5 in slept and n.sent == 1


def test_at_most_one_message_per_second():
    stamps = []

    def post(url, json, timeout):
        stamps.append(time.monotonic())
        return Resp(204)
    n = Notifier(TRADE, PAYOUT, post=post)          # real background thread, real sleep
    for i in range(3):
        n.error(f"e{i}")
    assert n.flush(10)
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) == 3 and all(g >= 0.95 for g in gaps)


def test_send_never_blocks_the_caller():
    def slow(url, json, timeout):
        time.sleep(0.5)
        return Resp(204)
    n = Notifier(TRADE, PAYOUT, post=slow)
    t0 = time.monotonic()
    for _ in range(5):
        n.error("x")
    assert time.monotonic() - t0 < 0.1


def test_errors_never_raise_and_url_never_logged():
    lines = []

    class H(logging.Handler):
        def emit(self, r):
            lines.append(r.getMessage())
    lg = logging.getLogger("mfp.notify")
    h, old = H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        def boom(url, json, timeout):
            raise ConnectionError(f"failed to reach {url}")
        n = Notifier(TRADE, PAYOUT, post=boom, start_thread=False, sleep=lambda s: None)
        assert n._deliver("trade", {"embeds": []}) is False          # gave up quietly
        n2 = Notifier(TRADE, PAYOUT, post=lambda url, json, timeout: Resp(400), start_thread=False,
                      sleep=lambda s: None)
        assert n2._deliver("payout", {"embeds": []}) is False
        n3 = Notifier(TRADE, PAYOUT, post=boom)                      # background thread survives too
        n3.error("x")
        n3.flush(15)
    finally:
        lg.removeHandler(h)
        lg.setLevel(old)
    assert lines and not any("SECRET" in x or "webhooks" in x for x in lines)


def test_redaction_covers_webhook_urls():
    from mfp_bot.api import redact
    assert "SECRET" not in redact(f"posting to {TRADE} failed")


def test_missing_files_skip_channel_with_one_warning(tmp_path):
    lines = []

    class H(logging.Handler):
        def emit(self, r):
            lines.append((r.levelno, r.getMessage()))
    lg = logging.getLogger("mfp.notify")
    h, old = H(), lg.level
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        (tmp_path / "trade.txt").write_text(TRADE + "\n", encoding="utf-8")
        n = Notifier.from_files(tmp_path / "trade.txt", tmp_path / "missing_payout.txt", start_thread=False)
    finally:
        lg.removeHandler(h)
        lg.setLevel(old)
    assert n.urls["trade"] == TRADE and n.urls["payout"] is None
    warns = [m for lv, m in lines if lv == logging.WARNING]
    assert len(warns) == 1 and "payout" in warns[0] and "SECRET" not in warns[0]
    n.payout_ready(50, 1, 1)
    assert n.q.empty()                                               # payout channel skipped
    n.error("x")
    assert n.q.qsize() == 1


def test_disabled_sends_nothing(tmp_path):
    (tmp_path / "t.txt").write_text(TRADE, encoding="utf-8")
    n = Notifier.from_files(tmp_path / "t.txt", tmp_path / "t.txt", enabled=False)
    n.error("x")
    assert n.q.empty() and n._thread is None


def test_samples_cover_every_alert():
    r = Recorder()
    r.samples()
    t = titles(r)
    for want in ("🟢 NAS100 LONG", "✅ NAS100 $", "❌ BTC -$", "⚖️ NAS100 breakeven", "🛑 Daily-loss stop",
                 "⏸️ Friday close", "⚠️ Trading stopped",
                 "💰 PAYOUT READY: request $50", "💵 Payout received, trading resumed"):
        assert any(x.startswith(want) for x in t), want
    assert set(titles(r, "payout")) == {"💰 PAYOUT READY: request $50", "💵 Payout received, trading resumed"}


# ---------------------------------------------------------------- engine hooks
def test_engine_entry_win_loss_alerts(tmp_path):
    rec = Recorder()
    e = Env(tmp_path, markets=("NAS100",), notifier=rec)
    e.start()
    e.warm()
    e.tick()
    ch, title, f = rec.out[0]
    assert ch == "trade" and title.startswith("🟢 NAS100 LONG @") and f.endswith("risk $100.00 (1x)")
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 66)                       # TP
    win = [x for x in rec.out if x[1].startswith("✅ NAS100 $")]
    assert win and "→" in win[0][2] and "equity $" in win[0][2]
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] - 66)                       # SL
    loss = [x for x in rec.out if x[1].startswith("❌ NAS100 -$")]
    assert loss
    entries = [x for x in rec.out if x[1].startswith("🟢")]
    assert entries[-1][2].endswith("(2x)")                             # next entry after the loss: 2x


def test_engine_daily_stop_alert(tmp_path):
    rec = Recorder()
    e = Env(tmp_path, markets=("NAS100",), notifier=rec)
    e.start()
    e.warm()
    e.api.balance = 97000 + 10
    e.tick(61)
    assert any(c == "trade" and t == "🛑 Daily-loss stop" for c, t, _ in rec.out)


def test_engine_friday_close_alert_once(tmp_path):
    rec = Recorder()
    e = Env(tmp_path, markets=("NAS100",), start=utc(2026, 12, 4, 21, 50), notifier=rec)
    e.start()
    e.warm()
    e.tick()
    e.clock.t = utc(2026, 12, 4, 21, 55)
    e.tick(60)
    assert titles(rec).count("⏸️ Friday close") == 1


def test_engine_payout_alerts_on_payout_channel(tmp_path):
    rec = Recorder()
    e = Env(tmp_path, markets=("NAS100",), stage="funded", news=NewsGuard(False, 10, 2, fetch=lambda: []),
            notifier=rec)
    e.start()
    e.warm()
    e.tick()
    p = e.pos("NAS100")
    e.set_price("NAS100", p["entry_price"] + 40, trigger=False)
    ready = [x for x in rec.out if x[1].startswith("💰")]
    assert ready and ready[0][0] == "payout" and "Equity" in ready[0][2]
    e.api.balance = 100000.0
    e.tick(61)
    assert any(c == "payout" and t.startswith("💵 Payout received") for c, t, _ in rec.out)


def test_alert_failure_does_not_break_trading(tmp_path):
    class Broken(Notifier):
        def __init__(self):
            super().__init__(TRADE, PAYOUT, start_thread=False)

        def send(self, *a, **k):
            raise RuntimeError("discord exploded")
    e = Env(tmp_path, markets=("NAS100",), notifier=Broken())
    e.start()
    e.warm()
    e.tick()                                       # entry alert explodes: trading carries on
    p = e.pos("NAS100")
    assert p is not None
    e.set_price("NAS100", p["entry_price"] - 66)   # close alert explodes: ladder still moves, re-entry happens
    assert e.bot.store.step("NAS100") == 1 and e.pos("NAS100") is not None
