"""Candle feed (5-minute, plus 1-minute for the New York session trend) and EMA trend.

Protocol checked live on 2026-11-29 against wss://api-stream.myfundedperpetuals.com/v1/market-data:
  * one candle subscription per market (symbols x providers is a cross product; mixing
    XYZ100/composite with BTCUSDT/binance in one subscription is rejected "unknown market");
  * candles.history {"provider","symbol","interval","limit"} returns a list whose LAST candle is
    the current, still-open bar (isFinal false);
  * prices are decimal strings; openTime/closeTime are epoch ms.

The EMA uses closed (isFinal) candles only. If the stream moves on to a new openTime without ever
sending the previous bar as final, the last state seen for that bar is taken as its close.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Callable, Dict, List, Optional

log = logging.getLogger("mfp.feed")

MARKET_WS = "wss://api-stream.myfundedperpetuals.com/v1/market-data"
FATAL_HTTP = {400, 401}
FATAL_CLOSE = {4001, 4002, 4003, 4029}


def interval_ms(interval: str) -> Optional[int]:
    """'1m' -> 60000, '5m' -> 300000, '1h' -> 3600000; None if not understood."""
    units = {"s": 1000, "m": 60000, "h": 3600000, "d": 86400000}
    s = str(interval or "").strip().lower()
    if len(s) < 2 or s[-1] not in units or not s[:-1].isdigit():
        return None
    return int(s[:-1]) * units[s[-1]]


class EmaTracker:
    """EMA(period) of closed candle closes, seeded with the SMA of the first `period` closes.

    `grid_ms` (optional): a candle whose openTime is not a multiple of it is refused (counted in
    `rejected`). With it set to 300000 a 1-minute candle routed here by mistake cannot move a 5-minute EMA.
    """

    def __init__(self, period: int = 21, grid_ms: Optional[int] = None):
        self.period = int(period)
        self.alpha = 2.0 / (self.period + 1.0)
        self.grid_ms = int(grid_ms) if grid_ms else None
        self.rejected = 0
        self.reset()

    def reset(self) -> None:
        self.ema: Optional[float] = None
        self._seed: List[float] = []
        self.last_closed_open_time: Optional[int] = None
        self.last_close: Optional[float] = None
        self._open_bar: Optional[dict] = None   # latest state of the bar still forming
        self.last_price: Optional[float] = None
        self.last_price_at: float = 0.0          # local wall time of the last price update

    @property
    def ready(self) -> bool:
        return self.ema is not None

    def _add_close(self, open_time: int, close: float) -> None:
        if self.last_closed_open_time is not None and open_time <= self.last_closed_open_time:
            return  # already counted (replays, duplicates)
        self.last_closed_open_time = open_time
        self.last_close = close
        if self.ema is None:
            self._seed.append(close)
            if len(self._seed) >= self.period:
                self.ema = sum(self._seed[-self.period:]) / self.period
        else:
            self.ema = self.alpha * close + (1.0 - self.alpha) * self.ema

    def warm(self, candles: List[dict], now: Optional[float] = None) -> None:
        """Rebuild from a history list (oldest first). The trailing non-final bar is kept as open."""
        self.reset()
        for c in sorted(candles, key=lambda c: int(c["openTime"])):
            self.update(c, now)

    def update(self, c: dict, now: Optional[float] = None) -> bool:
        """Apply one candle event. Returns True if a bar closed (EMA moved)."""
        now = time.time() if now is None else now
        ot = int(c["openTime"])
        if self.grid_ms and ot % self.grid_ms != 0:
            self.rejected += 1
            return False  # not a bar of this tracker's interval (e.g. a 1m bar at 09:31 offered to the 5m EMA)
        close = float(c["close"])
        closed = False
        if self.last_closed_open_time is not None and ot <= self.last_closed_open_time:
            return False  # an old bar replayed; ignore
        ob = self._open_bar
        if ob is not None and ot > ob["openTime"]:
            # moved on to a newer bar: the forming one is over even if no final frame came
            self._add_close(ob["openTime"], ob["close"])
            self._open_bar = None
            closed = True
        if c.get("isFinal"):
            self._add_close(ot, close)
            if self._open_bar is not None and self._open_bar["openTime"] == ot:
                self._open_bar = None
            closed = True
        else:
            self._open_bar = {"openTime": ot, "close": close}
        self.last_price = close
        self.last_price_at = now
        return closed

    def direction(self) -> Optional[str]:
        """'long' if the last closed close is above the EMA, 'short' if below, None if equal/not ready."""
        if self.ema is None or self.last_close is None:
            return None
        if self.last_close > self.ema:
            return "long"
        if self.last_close < self.ema:
            return "short"
        return None


class BarHistory:
    """The last `maxlen` CLOSED bars (openTime, high, low) of one interval, for the trailing stop's swing points.

    Same closed-bar rule as EmaTracker: a bar counts once it arrives final (isFinal), or when the stream moves on to a
    newer openTime (the last state seen for the forming bar is then taken as its final state). Replays of a bar already
    closed are ignored; with `grid_ms` a bar whose openTime is off the grid is refused (counted in `rejected`).
    A candle without high/low fields uses its close for both.
    """

    def __init__(self, maxlen: int = 60, grid_ms: Optional[int] = None):
        self.maxlen = int(maxlen)
        self.grid_ms = int(grid_ms) if grid_ms else None
        self.rejected = 0
        self.missing_hl = 0      # candles seen without high/low fields
        self.reset()

    def reset(self) -> None:
        self.bars: List[dict] = []          # closed bars, oldest first: {"t": openTime ms, "h": high, "l": low}
        self._open_bar: Optional[dict] = None

    def _hl(self, c: dict) -> tuple:
        close = float(c["close"])
        h = c.get("high", c.get("h"))
        lo = c.get("low", c.get("l"))
        if h in (None, "") or lo in (None, ""):
            self.missing_hl += 1   # (the engine warns: swings then come from closes only)
        return (float(h) if h not in (None, "") else close), (float(lo) if lo not in (None, "") else close)

    def _add(self, t: int, h: float, lo: float) -> None:
        if self.bars and t <= self.bars[-1]["t"]:
            return  # already counted
        self.bars.append({"t": t, "h": h, "l": lo})
        if len(self.bars) > self.maxlen:
            del self.bars[:len(self.bars) - self.maxlen]

    def warm(self, candles: List[dict]) -> None:
        self.reset()
        for c in sorted(candles, key=lambda c: int(c["openTime"])):
            self.update(c)

    def update(self, c: dict) -> bool:
        """Apply one candle event. Returns True if a bar closed."""
        ot = int(c["openTime"])
        if self.grid_ms and ot % self.grid_ms != 0:
            self.rejected += 1
            return False
        if self.bars and ot <= self.bars[-1]["t"]:
            return False  # an old bar replayed
        h, lo = self._hl(c)
        closed = False
        ob = self._open_bar
        if ob is not None and ot > ob["t"]:
            self._add(ob["t"], ob["h"], ob["l"])
            self._open_bar = None
            closed = True
        if c.get("isFinal"):
            self._add(ot, h, lo)
            if self._open_bar is not None and self._open_bar["t"] == ot:
                self._open_bar = None
            closed = True
        elif self._open_bar is None or ot >= self._open_bar["t"]:
            self._open_bar = {"t": ot, "h": h, "l": lo}
        return closed

    def last_bar(self, side: str) -> Optional[tuple]:
        """The newest CLOSED bar's wick as (openTime, price): its low for side "low", its high for "high"."""
        if not self.bars:
            return None
        b = self.bars[-1]
        return b["t"], (b["l"] if side == "low" else b["h"])

    def last_swing(self, side: str, k: int) -> Optional[tuple]:
        """Newest confirmed swing as (openTime, price), or None.

        side "low": a closed bar whose low is STRICTLY lower than the lows of the k closed bars on each side (a tie is
        no swing, as in the research code's pivots); "high" mirrors it with highs. Confirmed only once its k right-hand
        bars have closed, i.e. k bars after it."""
        k = max(1, int(k))
        b = self.bars
        f = "l" if side == "low" else "h"
        for i in range(len(b) - 1 - k, k - 1, -1):
            v = b[i][f]
            others = [b[j][f] for j in range(i - k, i + k + 1) if j != i]
            if (side == "low" and all(v < o for o in others)) or (side != "low" and all(v > o for o in others)):
                return b[i]["t"], v
        return None


class MarketFeed:
    """Market-data WebSocket client. Emits ("history", key, candles, interval) and ("candle", key, candle, interval).

    `interval` is one interval ("5m") or a list (["5m", "1m"]). Every (market, interval) pair gets its OWN
    candles.history request and its OWN subscription, so a candle's interval is known from the request / subscription
    id it arrives on; the event payload is not trusted for it. An event that names a different interval is dropped.
    """

    def __init__(self, markets: Dict[str, dict], interval, history_limit: int,
                 emit: Callable[[tuple], None], data_key: Optional[str] = None, url: str = MARKET_WS):
        # markets: key -> {"provider":..., "coin":...}
        self.markets = markets
        ivs = [interval] if isinstance(interval, str) else list(interval)
        self.intervals: List[str] = list(dict.fromkeys(ivs))  # de-duplicated, order kept (base interval first)
        self.interval = self.intervals[0]
        self.history_limit = history_limit
        self.emit = emit
        self._data_key = data_key
        self.url = url
        self.stopped = False
        self.fatal = False

    @staticmethod
    def _same_interval(rows, iv: str, key: str) -> list:
        """Drop rows that name an interval other than the one requested on this id (should never happen).

        Only a field that parses as an interval ("1m", "5m") and differs is acted on; an unknown format is ignored."""
        out = []
        want = interval_ms(iv)
        for r in rows or []:
            got = r.get("interval") if isinstance(r, dict) else None
            got_ms = interval_ms(got) if got is not None else None
            if got_ms is not None and want is not None and got_ms != want:
                log.warning("%s: dropped a %s candle that arrived on the %s request/subscription", key, got, iv)
                continue
            out.append(r)
        return out

    async def run(self) -> None:
        import websockets
        backoff = 1.0
        while not self.stopped:
            headers = {"Authorization": "Bearer " + self._data_key} if self._data_key else {}
            try:
                # websockets negotiates permessage-deflate by default (required from 2026-12-01)
                async with websockets.connect(self.url, additional_headers=headers, max_size=2 ** 24,
                                              ping_interval=None) as ws:
                    try:
                        auth_state = ws.response.headers.get("X-Developer-Feed-Auth")
                        if auth_state and auth_state != "authenticated":
                            log.warning("market feed auth state: %s (enforced from 2026-12-01 17:00 UTC; "
                                        "put a live read-only key in mfp_data_key.txt)", auth_state)
                    except Exception:
                        pass
                    backoff = 1.0
                    self.emit(("feed_status", "connected", None))
                    subs = {}
                    rid = 1
                    for key, m in self.markets.items():
                        for iv in self.intervals:
                            await ws.send(json.dumps({"op": "req", "id": rid, "method": "candles.history",
                                                      "payload": {"provider": m["provider"], "symbol": m["coin"],
                                                                  "interval": iv,
                                                                  "limit": self.history_limit}}))
                            subs[rid] = ("hist", key, iv)
                            rid += 1
                            await ws.send(json.dumps({"op": "sub", "id": rid, "channel": "candles",
                                                      "payload": {"symbols": [m["coin"]], "providers": [m["provider"]],
                                                                  "intervals": [iv], "historyLimit": 2}}))
                            subs[rid] = ("sub", key, iv)
                            rid += 1
                    sub_to_key: Dict[str, tuple] = {}   # server sub id -> (market key, interval)
                    first_seen = set()
                    while not self.stopped:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=40)
                        except asyncio.TimeoutError:
                            # quiet market: app-level ping; a dead socket raises on send/recv
                            await ws.send(json.dumps({"op": "req", "id": 999999, "method": "ping"}))
                            continue
                        f = json.loads(raw)
                        op = f.get("op")
                        if op == "res" and f.get("id") in subs and subs[f["id"]][0] == "hist":
                            _, key, iv = subs[f["id"]]
                            self.emit(("history", key, self._same_interval(f.get("result") or [], iv, key), iv))
                        elif op == "err" and f.get("id") in subs:
                            log.error("candle history/subscription failed for %s %s: %s", subs[f["id"]][1],
                                      subs[f["id"]][2], f.get("error"))
                        elif op == "sub_ok" and f.get("id") in subs:
                            sub_to_key[f["sub"]] = subs[f["id"]][1:]
                        elif op == "sub_err":
                            who = subs.get(f.get("id"))
                            log.error("candle subscription rejected%s: %s",
                                      f" ({who[1]} {who[2]})" if who else "", f.get("error"))
                        elif op == "events":
                            route = sub_to_key.get(f.get("sub"))
                            if route:
                                key, iv = route
                                for e in self._same_interval(f.get("events", []), iv, key):
                                    if e.get("type", "candle") == "candle":
                                        if (key, iv) not in first_seen:
                                            first_seen.add((key, iv))
                                            log.info("first live %s %s candle on sub %s: openTime=%s closeTime=%s "
                                                     "interval field=%s", key, iv, f.get("sub"), e.get("openTime"),
                                                     e.get("closeTime"), e.get("interval"))
                                        self.emit(("candle", key, e, iv))
                        elif op in ("end", "draining"):
                            log.warning("market feed %s, reconnecting", op)
                            break
            except Exception as e:  # noqa: BLE001
                from .api import _ws_fail_code
                code = _ws_fail_code(e)
                if code in FATAL_HTTP or code in FATAL_CLOSE:
                    self.fatal = True
                    self.stopped = True
                    log.error("market feed refused (%s). Check mfp_data_key.txt (live read-only key needed from "
                              "2026-12-01 17:00 UTC). Not retrying.", code)
                    self.emit(("feed_status", "fatal", code))
                    return
                log.warning("market feed dropped (%s %s)", type(e).__name__, code or "")
            self.emit(("feed_status", "down", None))
            if self.stopped:
                return
            wait = min(60.0, backoff) + random.uniform(0, 1.0)
            backoff = min(60.0, backoff * 2)
            await asyncio.sleep(wait)
