"""Persistent bot state (ladder steps, halts, open-trade notes) in mfp_bot/state/.

Written atomically (temp file + replace) so a crash mid-write cannot corrupt it.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger("mfp.state")

DEFAULT = {
    "steps": {},            # market key -> ladder step of the current / next trade
    "halt": None,           # {"kind": "daily"|"drawdown", "since", "until", "reason"}
    "market_stops": {},     # market key -> {"until", "reason"}  (step 0 did not fit / ladder halt)
    "processed_closed": [], # closed position ids already applied to the ladder
    "positions": {},        # market key -> notes on our open trade (position_id, distance, step, ...)
    "pending": {},          # market key -> entry in flight (client_order_id, idem_key, ...)
    "payout_wait": None,    # funded payout cycle: {"since", "threshold", "flat_balance"} while waiting
}


class StateStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = json.loads(json.dumps(DEFAULT))
        self.load()

    def load(self) -> None:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                for k, v in DEFAULT.items():
                    self.data[k] = raw.get(k, json.loads(json.dumps(v)))
                log.info("state loaded from %s: steps=%s halt=%s", self.path.name, self.data["steps"],
                         self.data["halt"])
            except (OSError, ValueError) as e:
                log.error("state file unreadable (%s); refusing to guess - fix or delete %s", e, self.path)
                raise

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data["processed_closed"] = self.data["processed_closed"][-300:]
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    # convenience
    def step(self, key: str) -> int:
        return int(self.data["steps"].get(key, 0))

    def set_step(self, key: str, value: int) -> None:
        self.data["steps"][key] = int(value)
        self.save()
