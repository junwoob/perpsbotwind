# MyFundedPerps trend martingale bot - spec (owner request 2026-11-29)

Owner's strategy, owner-approved, not backtested: always be in a trade, direction from an EMA trend, martingale sizing
(after a loss double the size, after a win reset to the base size). Markets NAS100 and BTC. Sandbox about 1 day, then the
owner switches to live himself. Fees ignored by the owner.

## Keys (never opened or printed by Claude; both gitignored)
- `mfp_key.txt`  - trading key (fp_test_ for sandbox, fp_live_ for live, "Read And Trade").
- `mfp_data_key.txt` - optional live READ-ONLY key for the market-data WebSocket. Required from
  2026-12-01 17:00 UTC (sandbox keys are refused on that feed).

## Strategy (all values in config.json)
- Trend: EMA(21) of closed 5-minute candles per market. Long if the last closed 5m close > EMA, short if below.
  (2026-12-01: 1-minute EMA(21) during the New York session, see "New York session trend" below.)
- Every trade: market order with attached take-profit and stop-loss at the same distance D from the fill (1:1).
  D default: NAS100 0.25% of price, BTC 0.40%.
- Size = (base_risk_usd x 2^step) / D, rounded DOWN to size_step; must meet min_size and min_notional.
  base_risk_usd default = 0.1% of starting balance per market.
- When a position closes: realized P&L > 0 -> step = 0; <= 0 -> step + 1. Then IMMEDIATELY open the next trade in the
  current EMA direction. On start-up with no open position: open at once (EMA warmed from candle history).
- Always in a trade: a market with no open position and no pending entry gets a new entry at once (re-checked every
  second from the account stream, REST fallback).

## Account-protection rules (the account fails on a touch of the loss limits; the firm prohibits "intentionally
## risking the account's full allowable loss on one or a small number of positions")
- A new position's risk must be <= 50% of the daily loss allowance (3% of starting balance) AND fit inside
  90% of daily_loss_room and 90% of max_drawdown_room minus the risk of the other open position.
- If the next ladder step does not fit: reset to step 0 (default, keeps the bot in a trade) - config "on_ladder_full":
  "reset" | "halt". If even step 0 does not fit: that market stops for the day and says so in the log.

## Daily-loss stop (owner, 2026-11-29)
- Config "daily_stop_buffer_usd" (default 20). The moment daily_loss_room (equity incl. open P&L minus the daily floor)
  is <= the buffer: cancel all working orders, close all positions at market, and stop trading until the next midnight
  America/New_York reset; then resume automatically with step 0. Survives a restart (state file).
- Watch it continuously: compute equity locally from the live price feed + open positions between account GETs, and
  confirm with GET /v1/accounts/{id} at least every 5 s while a position is open (within the GET budget).
- Sizing: a new position's stop-loss must leave at least buffer + a slippage allowance (config, default 0.05% of
  notional) inside daily_loss_room and max_drawdown_room, together with any other open position's stop risk.
- The same stop applies to max_drawdown_room (<= buffer -> flatten and halt until the owner restarts it).

## Owner changes 2026-11-29 (evening)
- Exit distance in POINTS per market (config "distance_points"; overrides the % when set): NAS100 45 points.
  BTC: same relative size as NAS100 (45 / NAS100 price, ~0.17%), i.e. ~100 USD at 58,000; config value.
- Trading hours: Monday-Friday ETH + RTH = CME Globex hours, America/New_York: Sunday 18:00 to Friday 17:00, with no
  new entries during the daily 17:00-18:00 break (open positions keep their TP/SL). At Friday 16:55 ET: close all
  positions and cancel orders, no trading until Sunday 18:00. Outside the window the "always in a trade" rule is off.
- Funded payout cycle (stage == funded only): the moment equity >= starting_balance + payout_target_usd (default 50):
  close all positions, cancel orders, log "PAYOUT READY: request $50", and wait. The owner requests the payout on the
  website. Resume automatically (step 0) once the balance has dropped back below starting_balance + payout_target
  (payout deducted) and no positions are open; check every minute. Persist the wait across restarts.

## Elite 5K simulation on the sandbox (owner, 2026-11-30)
The sandbox account is $100K with evaluation rules. To test the real plan, the bot can run a SIMULATED Elite 5K account
per market ("sim_account" in config; --sim-elite5k flag):
- Each enabled market gets its OWN virtual Elite 5K account (the owner will later run one instrument only):
  starting balance 5,000; daily loss limit 3% = 150 measured from the virtual start-of-day equity (midnight NY);
  max drawdown 5% = 250 static from 5,000 (never locks); profit target 10% = 500; exposure cap $200,000; leverage cap
  per market as the firm's.
- Virtual equity = 5,000 + that market's realized P&L net of fees since the sim began + its open P&L - virtual payouts.
  Built only from the bot's own fills / closed positions on that market.
- ALL bot rules use the virtual account instead of the real one: sizing (base risk 0.1% of 5,000 = $5), 50% single-
  position cap, room rule, the $20 daily-stop buffer, the drawdown stop, trading hours.
- Stage: EVALUATION until virtual equity >= 5,500 -> log + Discord trade channel "🏆 EVAL PASSED (simulated)"; flatten;
  switch to FUNDED with a fresh virtual 5,000 balance, step 0. FUNDED: news guard ON and the payout cycle at +$50:
  flatten, "💰 PAYOUT READY (simulated)" to the payout channel, record a virtual payout of the equity above 5,000 (min 50),
  wait payout_sim_delay_min (default 5), "💵 payout received (simulated)", resume at step 0.
- Virtual breach (equity touches the daily floor or the drawdown floor) -> "💥 SIMULATED ACCOUNT FAILED", that market stops,
  stays failed across restarts until --sim-reset. Its stats are kept.
- State per market persisted; a summary line every hour and a --sim-status command: stage, equity, day P&L, payouts
  total, trades, wins/losses, longest losing streak, max step reached.
- The real sandbox account's own limits are still respected as a second layer.

## Firm limits
- Order requests: >= 0.6 s apart, <= 25 / minute, <= 200 / hour (firm: 0.5 s, 30, 250). Account GETs <= 20/min
  sandbox, 45/min live (firm 30 / 60). Use the account WebSocket for fills/positions.
- Idempotency-Key on every create/close (uuid4), client_order_id per entry.
- Funded accounts only: high-impact USD news - no new entries from 10 min before to 2 min after (firm rule beats
  "always in a trade"). Calendar from the public ForexFactory weekly JSON; if it cannot be read on a funded account,
  no new entries until it can.

## Modes
- `--dry-run` : no orders, prints what it would do (uses public market list + data feed).
- default: sandbox host. `--live` needs `--account <id>` and `--confirm-live`; the owner runs that himself.
- Ctrl+C: leaves positions with their TP/SL; `--flatten-on-exit` closes them.
- State (ladder step per market) in mfp_bot/state/, logs in mfp_bot/logs/.

## Win ladder (owner, 2026-11-30; research E444/E445)
Config "ladder_mode": "win" (live default now; "loss" = the original martingale above), "win_ladder_max_step": 2.
- After a WIN the step climbs (risk 1x -> 2x -> 4x); a win at step 2 (the 3rd win in a row) goes back to step 0.
- After a loss or scratch (P&L <= 0): back to step 0. Same size after a loss.
- Base risk 0.375% of the starting balance = $18.75 on the Elite 5K, so 4x = $75 = the 50% single-position cap.
  If a step does not fit the room rules it resets to step 0 as before.
- Backtest (NQ 2022-26, Elite 5K, weekly starts): eval pass 21.5% (best of six variants tested), median 3.9 days
  to pass and 3.6 days to fail; the EMA side did not beat coin-flip sides; funded accounts all failed within 180 days.

## Breakeven stop (owner, 2026-12-01)
"If it's ever up 0.5R on a trade, it goes breakeven." Config "breakeven_at_r": 0.5 (null or 0 = off).
- While a position is open, the feed mark (the price used for open P&L) is watched. Long: mark >= entry + 0.5 x D;
  short: mark <= entry - 0.5 x D (D = the position's exit distance, 45 points on NAS100). Then the server stop-loss is
  moved to the entry fill price (no offset), once per position. The take-profit is unchanged.
- Same PUT exit-orders "modify" as the re-centre on the fill (order rate limiter; the stop is edited in place, never
  cancelled). Never to a worse price. Refused -> old stop kept, retry at most every 10 s while the condition holds.
- Persisted as be_moved (+ sl / want_sl) in the position notes; a restart does not redo it, and a server stop already
  at/beyond the entry counts as moved.
- Ladder: moved to breakeven and closed at realized P&L <= 0 -> step UNCHANGED ("BREAKEVEN scratch"), both ladder modes,
  evaluation and funded. A take-profit after the move is a normal win. Close alert reason: "breakeven".
- Not backtested.

## Funded stage ladder (owner, 2026-11-30)
Config "funded": {"ladder_mode": "loss", "base_risk_pct": 0.2}. While the account (or, with --sim-elite5k, that
market's virtual account) is FUNDED the bot uses the original loss ladder at 0.2% base ($10 on Elite 5K: 10, 20, 40,
then the 80 step breaks the $75 cap -> reset). Chosen because it had the most payouts in E444/E445: 5.75 payouts and
$286 per funded account on average, median 12.7 days alive (still every funded account failed within 180 days).
Evaluation keeps the win ladder at 0.375%.
- Owner 2026-12-01 (later): breakeven = exactly $0 NET. The stop goes past the entry by both fees:
  long S = E(1+f)/(1-f), short S = E(1-f)/(1+f), f = markets.<key>.fee_pct (NAS100 0.0025%, BTC 0.03% per side),
  rounded to markets.<key>.price_tick (0.1) in the trade's favour -> ~1.35 NAS100 points at 27,000. The server's
  realized P&L includes only the exit fee, so such an exit shows about +1 entry fee: a moved trade that closes at
  <= breakeven_scratch_max_r x R (0.1R, R = size x D) is the breakeven scratch (step unchanged). Stop-market slippage
  can still make a single exit a few cents off $0.

## New York session trend (owner, 2026-12-01)
"In the New York session the 5m EMA(21) lags too much." Config "ny_session_trend": {"enabled": true, "interval": "1m",
"ema_period": 21, "start": "09:30", "end": "16:00"} ("enabled": false = the old 5m-only behaviour).
- 09:30:00 to 15:59:59 America/New_York, Monday-Friday (DST aware): the side of a NEW entry comes from EMA(21) of closed
  1-minute candles (long if the last closed 1m close > EMA, short if below). All other hours: the 5m EMA as before.
- The feed sends a separate candles.history request and a separate subscription per market per interval (5m, 1m), and
  tags every candle with the interval of the request / subscription it arrived on; each interval feeds only its own
  EMA. With the switch on, the 5m EMA also refuses a bar whose openTime is not on the 5-minute grid.
- 1m EMA not warm, or its price stale (subscription quiet) -> side from the 5m EMA, logged once.
- Mark price (open P&L, freshness, daily-loss watch, breakeven) = the freshest of the two feeds' last prices.
- Open positions are never closed or flipped by the switch. DECISION log line at 09:30 and 16:00; 1m bar closes log at
  DEBUG; the ENTER line names the trend source. Not backtested.
- Owner 2026-12-01 (evening): breakeven turned OFF ("breakeven_at_r": null) after research E446-E448: the backtest
  pass rate was 24.6% without it vs 20.7% with it. The code stays; set 0.5 to turn it back on.
- Owner 2026-12-01 (later): a breakeven scratch RESETS the ladder to step 0 (1x), both ladders: config
  "breakeven_scratch_step": "reset" ("unchanged" = the earlier rule). No effect while breakeven_at_r is null (off).

## Trailing stop (owner, 2026-12-01)
"Trail the SL below the most recent low whenever it gets to 0.5 RR, and just count it as a win, and continue trailing
behind current price until it reaches TP or the trailed stop." Config "trail_at_r": 0.5 (null or 0 = off),
"trail_swing_bars": 2, "trail_buffer_points": 1.0, "trail_min_win_usd": 1.0.
- Bars: the last 60 CLOSED 1-minute bars (high, low, openTime) per market, from the 1m candle history at start-up and the
  1m subscription (subscribed whenever the trail is on, even with the New York trend off). Same interval routing and
  closed-bar rule as the EMA trackers; off-grid bars refused.
- Swing low: a closed 1m bar whose low is strictly lower than the lows of the 2 closed bars on each side (a tie is no
  swing), so it is confirmed 2 bars later. Swing high mirrors it.
- Activation: the fresh feed mark is up 0.5 x D (long mark >= entry + 0.5D, short mark <= entry - 0.5D) -> trail_on is
  saved in the position notes.
- While on: wanted stop = newest confirmed swing low - 1 point (long) / swing high + 1 point (short), rounded to the
  price tick away from the price; the newest pivot even if it formed before activation. Sent on activation and on every
  newer swing, only if TIGHTER than the server stop and at least the buffer on the right side of the mark; otherwise that
  swing is skipped and the bot waits for the next. Take-profit unchanged.
- Same PUT exit-orders "modify" as the breakeven (order rate limiter, stop edited in place, never cancelled). Refused ->
  old stop kept, retry at most every 10 s while the move still applies. DECISION log line per move; sl / want_sl /
  trail_last_swing_t saved. The re-centre check never loosens a trailed stop; a restart whose save was lost counts a
  server stop tighter than planned (by more than the re-centre tolerance, exits already verified once) as trailed.
- Ladder (owner 2026-12-02): a position whose trail was on is a WIN only if it made at least $1 (trail_min_win_usd; realized
  P&L minus an entry-fee estimate). Breakeven or any loss is a LOSS (win ladder back to 1x, funded loss ladder climbs),
  including the ORIGINAL stop hit before any swing moved it. Close alert reason "trail" (✅ "(trailed)") or "trail_loss"
  (❌ "(trailed)") for stop exits; a take-profit stays "take_profit". The P&L itself (balance, Elite 5K sim equity) is real.
- Breakeven is ignored while the trail is on (logged once at start). Restarts keep the trail state; adopted positions get
  no trail. Not backtested.
- Owner 2026-12-02 (later): the trail follows the PREVIOUS CLOSED 1-MINUTE CANDLE'S WICK (config "trail_to": "prev_wick"):
  long = that bar's low, short = its high, "trail_buffer_points": 0 (exactly at the wick). Checked every closed 1m bar;
  only tighter; skipped if within "trail_min_gap_points" (0.5) of the price. "trail_to": "swing" = the swing rule above.
