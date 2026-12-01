"""MyFundedPerps trend-martingale bot - command line.

  python mfp_bot/main.py --dry-run                      no orders; simulated account on the real price feed
  python mfp_bot/main.py                                sandbox (fp_test_ key in mfp_key.txt)
  python mfp_bot/main.py --accounts                     list the accounts the key can see
  python mfp_bot/main.py --live --account ID --confirm-live     LIVE (owner only)

See README.md.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import queue
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

from mfp_bot import strategy as S  # noqa: E402
from mfp_bot.api import (LIVE_ACCOUNT_WS, LIVE_REST, SANDBOX_ACCOUNT_WS, SANDBOX_REST, AccountStream,  # noqa: E402
                         ApiError, AuthError, MfpApi, install_redaction, read_key)
from mfp_bot.engine import Bot, FatalStop  # noqa: E402
from mfp_bot.feed import MarketFeed  # noqa: E402
from mfp_bot.news import NewsGuard  # noqa: E402
from mfp_bot.notify import Notifier  # noqa: E402
from mfp_bot.elite import EliteSim, sim_cfg, status_lines  # noqa: E402
from mfp_bot.ratelimit import RateLimiter  # noqa: E402
from mfp_bot.sim import SimApi  # noqa: E402
from mfp_bot.state import StateStore  # noqa: E402

FEED_AUTH_FROM = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc).timestamp()
log = logging.getLogger("mfp")


def setup_logging(log_dir: Path, tag: str) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"mfp_bot_{tag}_{datetime.now().strftime('%Y%m%d')}.log"
    root = logging.getLogger("mfp")
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    for h in (logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler(sys.stdout)):
        h.setFormatter(fmt)
        root.addHandler(h)
    install_redaction(root)
    return path


def resolve_markets(cfg: dict, server_markets: list) -> dict:
    """Map config markets to the server's real market rows (ids, steps, minimums)."""
    out = {}
    for key, mc in cfg["markets"].items():
        row = next((m for m in server_markets if m.get("market_id") == mc.get("market_id")), None)
        if row is None:
            row = next((m for m in server_markets if m.get("provider") == mc.get("provider")
                        and m.get("coin") == mc.get("coin")), None)
        if row is None:
            raise SystemExit(f"market {key} ({mc.get('market_id')}) not found in /v1/markets - check config.json")
        if row.get("trading_enabled") is False or row.get("reduce_only"):
            log.warning("%s: market %s is not open for new positions right now", key, row["market_id"])
        m = dict(row)
        m.update({"distance_pct": mc.get("distance_pct"), "distance_points": mc.get("distance_points"),
                  "leverage": min(float(mc.get("leverage", 1)), float(row["max_leverage"]))})
        if not m["distance_points"] and not m["distance_pct"]:
            raise SystemExit(f"market {key}: set distance_points or distance_pct in config.json")
        out[key] = m
        dtxt = f"{m['distance_points']} points" if m["distance_points"] else f"{m['distance_pct']}%"
        log.info("%s -> %s coin=%s provider=%s size_step=%s min_size=%s min_notional=%s max_leverage=%s D=%s", key,
                 m["market_id"], m["coin"], m["provider"], m["size_step"], m["min_size"], m["min_notional"],
                 m["max_leverage"], dtxt)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="MyFundedPerps trend martingale bot")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--dry-run", action="store_true", help="no orders: simulated account on the live price feed")
    ap.add_argument("--live", action="store_true", help="LIVE host (needs --account and --confirm-live)")
    ap.add_argument("--account", help="account id to trade")
    ap.add_argument("--confirm-live", action="store_true")
    ap.add_argument("--accounts", action="store_true", help="list the key's accounts and exit")
    ap.add_argument("--flatten-on-exit", action="store_true", help="close the bot's positions on Ctrl+C")
    ap.add_argument("--clear-halt", action="store_true", help="clear a max-drawdown halt (owner decision)")
    ap.add_argument("--test-discord", action="store_true", help="send one sample of every Discord alert and exit")
    ap.add_argument("--sim-elite5k", action="store_true", help="run a simulated Elite 5K account per market")
    ap.add_argument("--sim-status", action="store_true", help="print the simulated Elite 5K accounts and exit")
    ap.add_argument("--sim-reset", action="store_true", help="delete the simulated Elite 5K accounts and exit "
                                                              "(bot must be stopped)")
    ap.add_argument("--market", choices=["NAS100", "BTC"], help="trade only this market (owner: one instrument live)")
    args = ap.parse_args(argv)

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    if args.market:
        if args.market not in cfg["markets"]:
            print(f"--market {args.market} is not in config.json markets")
            return 2
        cfg["markets"] = {args.market: cfg["markets"][args.market]}
    env = "dry" if args.dry_run else ("live" if args.live else "sandbox")
    if args.live and args.dry_run:
        print("choose either --live or --dry-run")
        return 2
    if args.live and not (args.account and args.confirm_live):
        print("--live needs --account <id> AND --confirm-live. Nothing was started.")
        return 2
    if args.sim_status or args.sim_reset:
        pattern = f"elite5k_{env}_{re.sub(r'[^A-Za-z0-9_-]', '_', args.account)}.json" if args.account \
            else f"elite5k_{env}_*.json"
        files = sorted((HERE / "state").glob(pattern))
        if not files:
            print(f"no simulated Elite 5K accounts found ({pattern})")
            return 0
        for f in files:
            if args.sim_reset:
                f.unlink()
                print(f"reset: {f.name} deleted - the next --sim-elite5k start begins fresh at step 0")
            else:
                print(f"== {f.name}")
                for line in status_lines(json.loads(f.read_text(encoding="utf-8"))):
                    print("  " + line)
                print("  (equity without open P&L)")
        return 0
    logpath = setup_logging(HERE / "logs", "discord_test" if args.test_discord else env)
    log.info("==== mfp bot start: mode=%s log=%s", "TEST-DISCORD" if args.test_discord else env.upper(), logpath)
    notifier = Notifier.from_files((HERE / cfg.get("discord_trade_webhook_file", "../mfp_trade_webhook.txt")).resolve(),
                                   (HERE / cfg.get("discord_payout_webhook_file", "../mfp_payout_webhook.txt")).resolve(),
                                   # owner 2026-11-30: only LIVE trading posts to Discord (never sandbox / dry-run)
                                   enabled=bool(cfg.get("discord_enabled", True)) and args.live
                                   or args.test_discord, label=f"mfp bot {env}")
    if args.test_discord:
        if not any(notifier.urls.values()):
            log.error("no webhook files found; nothing sent")
            return 2
        notifier.samples()
        ok = notifier.flush(60)
        log.info("Discord test: %d sent, %d dropped%s", notifier.sent, notifier.dropped, "" if ok else " (timed out)")
        return 0 if ok and not notifier.dropped else 1

    lim = cfg["limits"]
    order_lim = RateLimiter("orders", lim["order_min_interval_sec"], lim["orders_per_minute"], lim["orders_per_hour"])
    get_lim = RateLimiter("gets", 0, lim["gets_per_minute_live"] if args.live else lim["gets_per_minute_sandbox"])
    rest = LIVE_REST if (args.live or args.dry_run) else SANDBOX_REST

    # ---- public market list (no key)
    public = MfpApi(rest, None, order_lim, get_lim)
    markets = resolve_markets(cfg, public.list_markets())

    # ---- keys (read at runtime, never printed)
    data_key = read_key((HERE / cfg["data_key_file"]).resolve())
    if data_key is None and time.time() >= FEED_AUTH_FROM:
        log.error("mfp_data_key.txt is missing: from 2026-12-01 17:00 UTC the price feed needs a LIVE read-only key")
    q: "queue.Queue[tuple]" = queue.Queue()
    now = time.time
    clear = args.clear_halt

    if args.dry_run:
        bot_holder = {}

        def price_fn(mid):
            b = bot_holder.get("bot")
            return b.mark(b.by_market_id[mid]) if b and mid in b.by_market_id else None

        api = SimApi(starting_balance=float(cfg["dry_run_balance"]), daily_loss_pct=float(cfg["daily_loss_pct"]),
                     price_fn=price_fn, emit=q.put, clock=now)
        account_id = api.account_id
        key = None
    else:
        kf = cfg.get("live_key_file", "../mfp_live_key.txt") if args.live else cfg["key_file"]
        key = read_key((HERE / kf).resolve())
        if not key:
            log.error("no trading key: put it in %s (see README)", (HERE / kf).resolve())
            return 2
        want = "fp_live_" if args.live else "fp_test_"
        if not key.startswith(want):
            log.error("the key file is not a %s... key, but this is %s mode. Nothing was started.",
                      want, env)
            return 2
        api = MfpApi(rest, key, order_lim, get_lim)
        if args.live and data_key is None:
            data_key = key   # live mode with no separate data key: the live trading key opens the price feed
            log.info("no mfp_data_key.txt: the price feed uses the live trading key")
        try:
            accounts = api.list_accounts()
        except AuthError as e:
            log.error("key refused by %s: HTTP %s %s %s", rest, e.status, e.code, e.message)
            return 2
        if args.accounts:
            for a in accounts:
                print(f"{a.get('id')}  #{a.get('account_number')}  {a.get('display_name')}  stage={a.get('stage')} "
                      f"status={a.get('status')}  start={a.get('starting_balance')}  balance={a.get('balance')}")
            return 0
        if args.account:
            account_id = args.account
            if not any(a.get("id") == account_id for a in accounts):
                log.error("account %s is not visible to this key", account_id)
                return 2
        else:
            active = [a for a in accounts if a.get("status") == "active"]
            if len(active) != 1:
                log.error("%d active accounts - choose one with --account (see --accounts)", len(active))
                return 2
            account_id = active[0]["id"]
    if args.accounts:
        print("--accounts needs a key (not --dry-run)")
        return 0

    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", account_id)
    state_path = HERE / "state" / f"state_{env}_{safe_id}.json"
    if args.dry_run and state_path.exists():
        state_path.unlink()  # the simulated account starts fresh every dry run
    store = StateStore(state_path)
    news = NewsGuard(False, cfg["news"]["before_min"], cfg["news"]["after_min"])
    elite = None
    if args.sim_elite5k or sim_cfg(cfg).get("enabled"):
        elite_path = HERE / "state" / f"elite5k_{env}_{safe_id}.json"
        if args.dry_run and elite_path.exists():
            elite_path.unlink()  # dry runs always start a fresh simulated account
        elite = EliteSim(cfg, markets, elite_path, now,
                         buffer_usd=float(cfg["daily_stop_buffer_usd"]))
        for line in elite.status_lines():
            log.info("SIM %s", line)
    bot = Bot(cfg, api, account_id, markets, store, news=news, clock=now, clear_drawdown_halt=clear,
              dry_run=args.dry_run, notifier=notifier, elite=elite)
    if args.dry_run:
        bot_holder["bot"] = bot

    # ---- streams in a background asyncio thread
    # 5m always; plus 1m when the New York session trend ("ny_session_trend") or the trailing stop ("trail_at_r")
    # is on (owner 2026-12-01)
    intervals = bot.feed_intervals()
    log.info("candle intervals: %s", ", ".join(intervals))
    feed = MarketFeed({k: {"provider": m["provider"], "coin": m["coin"]} for k, m in markets.items()},
                      intervals, cfg["history_candles"], q.put, data_key=data_key)
    stream = None
    if not args.dry_run:
        stream = AccountStream(LIVE_ACCOUNT_WS if args.live else SANDBOX_ACCOUNT_WS, key,
                               on_frame=lambda f: q.put(("account_frame", f)),
                               on_status=lambda s, d: q.put(("stream_status", s, d)))
    loop = asyncio.new_event_loop()

    def run_streams():
        asyncio.set_event_loop(loop)
        tasks = [loop.create_task(feed.run())] + ([loop.create_task(stream.run())] if stream else [])
        try:
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        except RuntimeError:
            pass

    th = threading.Thread(target=run_streams, name="streams", daemon=True)
    th.start()

    code = 0
    try:
        bot.start()
        last_tick = 0.0
        day = S.ny_day(now())
        errors = []  # times of unexpected errors: one bad frame must not kill the daily-loss watch
        while True:
            try:
                try:
                    ev = q.get(timeout=0.25)
                    bot.handle(ev)
                    if args.dry_run and ev[0] == "candle":
                        api.on_price(markets[ev[1]]["market_id"], float(ev[2]["close"]))
                except queue.Empty:
                    pass
                if now() - last_tick >= 1.0:
                    last_tick = now()
                    if args.dry_run and S.ny_day(now()) != day:
                        day = S.ny_day(now())
                        api.new_day()
                    bot.tick()
            except (FatalStop, AuthError):
                raise
            except Exception as e:  # noqa: BLE001
                errors = [t for t in errors if now() - t < 120] + [now()]
                log.exception("unexpected error in the main loop (%d in 2 min): %s", len(errors), e)
                if len(errors) >= 20:
                    log.error("too many errors; stopping (open positions keep their TP/SL on the server)")
                    notifier.error(f"too many errors in 2 minutes, bot stopped (last: {type(e).__name__}). "
                                   "Open positions keep their TP/SL.")
                    code = 1
                    break
                time.sleep(1.0)
            if feed.fatal and not any(bot.positions):
                log.error("price feed refused permanently; stopping (open positions keep their TP/SL)")
                notifier.error("price feed refused permanently (check mfp_data_key.txt); bot stopped")
                code = 2
                break
    except KeyboardInterrupt:
        log.info("Ctrl+C")
        bot.shutdown(flatten=args.flatten_on_exit)
    except (FatalStop, AuthError) as e:
        log.error("FATAL: %s", e)
        notifier.error(f"bot stopped: {type(e).__name__}: {str(e)[:300]}")
        code = 2
    except ApiError as e:
        log.exception("unexpected API error: %s", e)
        notifier.error(f"bot stopped: unexpected API error HTTP {e.status} {e.code}")
        code = 1
    finally:
        feed.stopped = True
        if stream:
            stream.stopped = True
        try:
            loop.call_soon_threadsafe(lambda: [t.cancel() for t in asyncio.all_tasks(loop)])
        except RuntimeError:
            pass
        notifier.flush(5)
        log.info("==== mfp bot stopped (code %d)", code)
    return code


if __name__ == "__main__":
    sys.exit(main())
