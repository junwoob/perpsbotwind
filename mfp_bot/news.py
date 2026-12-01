"""High-impact USD news guard (funded accounts only).

Calendar: the public ForexFactory weekly JSON (nfs.faireconomy.media/ff_calendar_thisweek.json),
format checked 2026-11-29: a list of {"title","country","date" (ISO with offset),"impact"
("High"/"Medium"/"Low"),"forecast","previous"}.

Rule: no NEW entries from `before_min` minutes before to `after_min` minutes after a high-impact
USD event. If the calendar cannot be read on a funded account, no new entries until it can.
The feed asks clients not to poll often, so it is refreshed at most every `refresh_sec`.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Callable, List, Optional, Tuple

log = logging.getLogger("mfp.news")

FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def parse_events(rows: list, currency: str = "USD", impact: str = "High") -> List[Tuple[float, str]]:
    out = []
    for r in rows or []:
        if str(r.get("country", "")).upper() != currency or str(r.get("impact", "")).lower() != impact.lower():
            continue
        try:
            ts = datetime.fromisoformat(str(r["date"])).timestamp()
        except (KeyError, ValueError):
            continue
        out.append((ts, str(r.get("title", ""))))
    return sorted(out)


class NewsGuard:
    def __init__(self, enabled: bool, before_min: float = 10, after_min: float = 2,
                 fetch: Optional[Callable[[], list]] = None, refresh_sec: float = 3600,
                 retry_sec: float = 300, clock: Callable[[], float] = time.time):
        self.enabled = enabled
        self.before = before_min * 60.0
        self.after = after_min * 60.0
        self.fetch = fetch or _http_fetch
        self.refresh_sec = refresh_sec
        self.retry_sec = retry_sec
        self.clock = clock
        self.events: List[Tuple[float, str]] = []
        self.loaded_at: Optional[float] = None
        self.last_try: Optional[float] = None
        self.last_ok = False

    def _refresh(self, now: float) -> None:
        due = self.loaded_at is None or now - self.loaded_at >= self.refresh_sec
        if not due:
            return
        if self.last_try is not None and not self.last_ok and now - self.last_try < self.retry_sec:
            return
        self.last_try = now
        try:
            rows = self.fetch()
            if not isinstance(rows, list):
                raise ValueError("calendar is not a list")
            self.events = parse_events(rows)
            self.loaded_at = now
            self.last_ok = True
            log.info("news calendar loaded: %d high-impact USD events this week", len(self.events))
        except Exception as e:  # noqa: BLE001
            self.last_ok = False
            log.warning("news calendar could not be read (%s)", type(e).__name__)

    def calendar_usable(self, now: float) -> bool:
        # a calendar loaded this week stays usable for up to a day if refreshes fail
        return self.loaded_at is not None and now - self.loaded_at < 86400

    def blocked(self, now: Optional[float] = None, force: bool = False) -> Tuple[bool, str]:
        """(blocked, reason). Only blocks when enabled (funded account) or forced (a simulated funded account)."""
        if not (self.enabled or force):
            return False, ""
        now = self.clock() if now is None else now
        self._refresh(now)
        if not self.calendar_usable(now):
            return True, "news calendar unavailable (funded account: no new entries until it can be read)"
        for ts, title in self.events:
            if ts - self.before <= now <= ts + self.after:
                return True, f"high-impact USD news window: {title} at {datetime.fromtimestamp(ts).isoformat()}"
        return False, ""


def _http_fetch() -> list:
    import requests
    r = requests.get(FF_URL, timeout=10, headers={"User-Agent": "mfp-bot/1.0"})
    r.raise_for_status()
    return r.json()
