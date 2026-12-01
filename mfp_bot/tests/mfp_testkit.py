"""Shared test fixtures: a hand-driven clock, a fake API (SimApi with failure hooks) and a bot."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.append(str(ROOT))

from mfp_bot.engine import Bot  # noqa: E402
from mfp_bot.news import NewsGuard  # noqa: E402
from mfp_bot.sim import SimApi  # noqa: E402
from mfp_bot.state import StateStore  # noqa: E402

LIVE_CFG = json.loads((ROOT / "mfp_bot" / "config.json").read_text(encoding="utf-8"))
# The older tests were written for the loss ladder at 0.1% base; keep them on it (the live config now runs the
# win ladder at 0.375%, covered by test_mfp_win_ladder.py with cfg overrides).
# Breakeven stop (owner 2026-12-01) is off here so the older tests keep testing the old behaviour;
# test_mfp_breakeven.py switches it on.
CFG = dict(LIVE_CFG, ladder_mode="loss", base_risk_pct=0.1, funded={"ladder_mode": "loss", "base_risk_pct": 0.1},
           sim_account=dict(LIVE_CFG["sim_account"], base_risk_pct=0.1), breakeven_at_r=None, breakeven_scratch_step="unchanged",
           # fee offset of the breakeven stop off here (stop = entry); test_mfp_breakeven_fees.py tests it with fees
           markets={k: dict(v, fee_pct=0.0) for k, v in LIVE_CFG["markets"].items()},
           # New York session 1m trend (owner 2026-12-01) off here so the older tests keep the 5m-only behaviour;
           # test_mfp_ny_trend.py switches it on.
           ny_session_trend=dict(LIVE_CFG["ny_session_trend"], enabled=False),
           # trailing stop (owner 2026-12-01) off here so the older tests keep their behaviour;
           # test_mfp_trail.py switches it on.
           trail_at_r=None)

MARKETS = {
    "NAS100": {"market_id": "composite|XYZ100", "provider": "composite", "coin": "XYZ100", "symbol": "XYZ100",
               "size_step": 0.0001, "min_size": 0.0001, "min_notional": 10, "max_leverage": 12,
               "distance_pct": 0.25, "leverage": 10},
    "BTC": {"market_id": "binance|BTCUSDT", "provider": "binance", "coin": "BTCUSDT", "symbol": "BTC",
            "size_step": 0.001, "min_size": 0.001, "min_notional": 10, "max_leverage": 10,
            "distance_pct": 0.40, "leverage": 10},
}
BASE_PRICE = {"NAS100": 26000.0, "BTC": 60000.0}


def utc(*a) -> float:
    return datetime(*a, tzinfo=timezone.utc).timestamp()


class Clock:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class Env:
    """A bot wired to a fake API. Frames the fake server emits are queued and delivered by pump()."""

    def __init__(self, tmp_path, start=None, cfg=None, markets=("NAS100", "BTC"), trend="long",
                 stage="evaluation", news=None, state_name="state.json", api=None, clock=None, **bot_kw):
        self.clock = clock or Clock(start or utc(2026, 11, 30, 15, 0))  # 10:00 New York
        self.cfg = dict(CFG, **(cfg or {}))
        self.markets = {k: dict(MARKETS[k]) for k in markets}
        self.events = []
        self.prices = {self.markets[k]["market_id"]: BASE_PRICE[k] for k in self.markets}
        self.api = api or SimApi(stage=stage, price_fn=lambda mid: self.prices.get(mid), emit=self.events.append,
                                 clock=self.clock)
        if api is not None:
            api.price_fn = lambda mid: self.prices.get(mid)
            api.emit = self.events.append
            api.clock = self.clock
        self.store_path = Path(tmp_path) / state_name
        self.bot = Bot(self.cfg, self.api, self.api.account_id, self.markets, StateStore(self.store_path),
                       news=news or NewsGuard(False, fetch=lambda: []), clock=self.clock, **bot_kw)
        self.bot.stream_ok = True
        self.trend = trend

    def warm(self, trend=None):
        trend = trend or self.trend
        for k in self.markets:
            base = BASE_PRICE[k]
            sgn = 1 if trend == "long" else -1
            candles = []
            t0 = int((self.clock() - 30 * 300) * 1000)
            for i in range(30):
                c = base * (1 + sgn * 0.0005 * (i - 29))
                candles.append({"openTime": t0 + i * 300000, "close": str(c), "isFinal": True})
            candles.append({"openTime": t0 + 30 * 300000, "close": str(base), "isFinal": False})
            self.bot.handle(("history", k, candles))
        self.pump()

    def pump(self):
        while self.events:
            self.bot.handle(self.events.pop(0))

    def start(self):
        self.bot.start()
        self.pump()

    def tick(self, n=1, step=1.0):
        for _ in range(n):
            self.clock.advance(step)
            for k in self.markets:  # keep the feed fresh
                self.bot.ema[k].last_price_at = self.clock()
            self.bot.tick()
            self.pump()

    def set_price(self, key, px, trigger=True):
        mid = self.markets[key]["market_id"]
        self.prices[mid] = px
        self.bot.ema[key].last_price = px
        self.bot.ema[key].last_price_at = self.clock()
        if trigger:
            self.api.on_price(mid, px)
        self.pump()
        self.bot.check_stops()
        self.pump()

    def creates(self):
        return [c for c in self.api.calls if c[0] == "create_order"]

    def pos(self, key):
        mid = self.markets[key]["market_id"]
        return next((p for p in self.api.positions.values() if p["market_id"] == mid), None)

    def exits(self, key):
        p = self.pos(key)
        return {o["bracket_role"]: o for o in self.api.orders.values() if p and o.get("target_position_id") == p["id"]}
