"""Discord alerts through two webhooks (trade channel, payout channel).

The webhook URLs are read from their files at start-up and never printed or logged (a webhook URL
is a secret: anyone holding it can post to the channel). Messages are queued and sent by one
background thread, at most one per second, honouring Discord's 429 `retry_after`. Nothing here can
raise into, or block, the trading loop: a Discord failure is logged (status code only) and dropped.
"""
from __future__ import annotations

import logging
import queue
import threading
import time
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("mfp.notify")

GREEN, RED, ORANGE, BLUE, GOLD, GREY = 0x2ECC71, 0xE74C3C, 0xE67E22, 0x3498DB, 0xF1C40F, 0x95A5A6


def read_webhook(path: Path) -> Optional[str]:
    try:
        url = Path(path).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        log.warning("cannot read webhook file %s (%s)", Path(path).name, type(e).__name__)
        return None
    return url or None


def _money(x) -> str:
    if x is None:
        return "n/a"
    x = float(x)
    return f"-${abs(x):,.2f}" if x < 0 else f"${x:,.2f}"


def _num(x) -> str:
    if x is None:
        return "n/a"
    return f"{float(x):,.6g}" if abs(float(x)) < 1e5 else f"{float(x):,.2f}"


class Notifier:
    """Background Discord sender. `post(url, json, timeout)` is injectable for tests."""

    def __init__(self, trade_url: Optional[str], payout_url: Optional[str], enabled: bool = True,
                 post: Optional[Callable] = None, min_interval: float = 1.0, label: str = "",
                 sleep: Callable[[float], None] = time.sleep, start_thread: bool = True):
        self.urls = {"trade": trade_url, "payout": payout_url}
        self.enabled = enabled
        self.label = label
        self.min_interval = min_interval
        self.sleep = sleep
        self._post = post
        self.q: "queue.Queue[tuple]" = queue.Queue(maxsize=500)
        self.sent = 0
        self.dropped = 0
        self._last = 0.0
        self._prefix = ""  # "TEST - " while samples() queues, so no sample can be taken for a real alert
        self._thread = None
        if enabled and start_thread and any(self.urls.values()):
            self._thread = threading.Thread(target=self._run, name="discord", daemon=True)
            self._thread.start()

    @classmethod
    def from_files(cls, trade_file: Path, payout_file: Path, enabled: bool = True, label: str = "", **kw):
        if not enabled:
            log.info("Discord alerts off (discord_enabled false, or a dry run)")
            return cls(None, None, enabled=False, label=label, **kw)
        t, p = read_webhook(trade_file), read_webhook(payout_file)
        if t is None:
            log.warning("Discord trade alerts skipped: %s not found", Path(trade_file).name)
        if p is None:
            log.warning("Discord payout alerts skipped: %s not found", Path(payout_file).name)
        return cls(t, p, enabled=True, label=label, **kw)

    # ---------------------------------------------------------------- queueing (never raises)
    def send(self, channel: str, title: str, color: int, fields: list, description: str = "") -> None:
        """Compact box (owner 2026-12-01: "make the messages simpler"): a title line plus at most one short line.
        Any fields are folded into that line as "Name value · Name value"; no timestamp (Discord shows the time)."""
        try:
            if not self.enabled or not self.urls.get(channel):
                return
            parts = [description] if description else []
            parts += [f"{n} {v}" for n, v, _ in fields]
            embed = {"title": (self._prefix + title)[:256], "color": color}
            if parts:
                embed["description"] = " · ".join(str(x) for x in parts)[:500]
            self.q.put_nowait((channel, {"embeds": [embed]}))
        except queue.Full:
            self.dropped += 1
        except Exception as e:  # noqa: BLE001
            log.warning("Discord alert not queued (%s)", type(e).__name__)

    def _run(self) -> None:
        while True:
            channel, body = self.q.get()
            try:
                self._deliver(channel, body)
            except Exception as e:  # noqa: BLE001
                log.warning("Discord send failed (%s)", type(e).__name__)
            finally:
                self.q.task_done()

    def _deliver(self, channel: str, body: dict) -> bool:
        url = self.urls.get(channel)
        if not url:
            return False
        post = self._post
        if post is None:
            import requests
            post = requests.post
        for attempt in range(4):
            wait = self._last + self.min_interval - time.monotonic()
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            try:
                r = post(url, json=body, timeout=10)
            except Exception as e:  # noqa: BLE001  (message may contain the URL: log the type only)
                log.warning("Discord %s alert: network error (%s)", channel, type(e).__name__)
                self.sleep(2.0 * (attempt + 1))
                continue
            status = int(getattr(r, "status_code", 0))
            if 200 <= status < 300:
                self.sent += 1
                return True
            if status == 429:
                retry = 1.0
                try:
                    retry = float((r.json() or {}).get("retry_after", 1.0))
                except Exception:  # noqa: BLE001
                    try:
                        retry = float(r.headers.get("Retry-After", 1.0))
                    except Exception:  # noqa: BLE001
                        pass
                log.warning("Discord %s alert rate-limited, retrying in %.1fs", channel, retry)
                self.sleep(min(max(retry, 0.5), 60.0))
                continue
            if status >= 500:
                self.sleep(2.0 * (attempt + 1))
                continue
            log.warning("Discord %s alert refused: HTTP %s", channel, status)
            return False
        self.dropped += 1
        return False

    def flush(self, timeout: float = 30.0) -> bool:
        """Wait (up to timeout) until the queue is empty. Used by --test-discord and at shutdown."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.q.unfinished_tasks == 0:
                return True
            time.sleep(0.1)
        return False

    # ---------------------------------------------------------------- alert types (one short box each)
    def entry(self, market, side, size, entry, tp, sl, step, risk_usd):
        mult = 2 ** int(step or 0)
        self.send("trade", f"🟢 {market} {str(side).upper()} @ {_num(entry)}", GREEN, [],
                  f"TP {_num(tp)} · SL {_num(sl)} · risk {_money(risk_usd)} ({mult}x)")

    def close(self, market, side, entry, exit_price, pnl, fees, next_step, equity, reason=""):
        be = str(reason) == "breakeven"
        trail = str(reason) in ("trail", "trail_loss")   # trailed stop exit: "trail" = win ($1+), "trail_loss" = loss
        win = str(reason) == "trail" or (str(reason) != "trail_loss" and pnl is not None and float(pnl) > 0)
        icon, color = ("⚖️", GREY) if be else (("✅", GREEN) if win else ("❌", RED))
        what = "breakeven" if be else _money(pnl) + (" (trailed)" if trail else "")
        self.send("trade", f"{icon} {market} {what}", color, [],
                  f"{_num(entry)} → {_num(exit_price)} · equity {_money(equity)}")

    def daily_stop(self, kind, reason, until_text):
        title = "🛑 Daily-loss stop" if kind == "daily" else "🛑 Max-drawdown stop"
        self.send("trade", title, RED, [], f"All closed · back {until_text}")

    def friday_close(self, reason):
        self.send("trade", "⏸️ Friday close", BLUE, [], "All closed · back Sunday 18:00 NY")

    def error(self, text):
        self.send("trade", "⚠️ Trading stopped", ORANGE, [], str(text)[:300])

    def payout_ready(self, target, equity, balance):
        self.send("payout", f"💰 PAYOUT READY: request ${float(target):,.0f}", GOLD, [],
                  f"Equity {_money(equity)} · request it on the website")

    def payout_resumed(self, balance):
        self.send("payout", "💵 Payout received, trading resumed", GREEN, [], f"Balance {_money(balance)}")

    def samples(self) -> None:
        """One example of every alert (for --test-discord), each title marked TEST."""
        self._prefix = "TEST - "
        try:
            self._samples()
        finally:
            self._prefix = ""

    def _samples(self) -> None:
        self.entry("NAS100", "long", 2.2222, 26000.0, 26045.0, 25955.0, 0, 100.0)
        self.close("NAS100", "long", 26000.0, 26045.0, 100.0, 1.2, 0, 100098.8, "take_profit")
        self.close("BTC", "short", 58000.0, 58100.0, -100.0, 1.1, 1, 99898.9, "stop_loss")
        self.close("NAS100", "long", 26000.0, 26001.4, 0.07, 1.3, 1, 99898.97, "breakeven")
        self.daily_stop("daily", "TEST - daily_loss_room 18.50 <= buffer 20.00", "next midnight New York")
        self.friday_close("TEST - Friday 16:55 New York: flat for the weekend")
        self.error("TEST - example of an error that stops trading")
        self.payout_ready(50, 100050.77, 100050.77)
        self.payout_resumed(100000.0)


class NullNotifier(Notifier):
    def __init__(self):
        super().__init__(None, None, enabled=False, start_thread=False)
