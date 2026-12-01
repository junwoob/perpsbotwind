# MyFundedPerps trend martingale bot

The bot trades NAS100 and BTC on a MyFundedPerps account. It is always in a trade on each market.

- **Direction:** the 5-minute EMA(21). Long when the last closed bar is above the EMA, short when it is below. In the New York session (09:30-16:00 New York, Monday-Friday) it uses the 1-minute EMA(21) instead (owner 2026-12-01); if the 1-minute EMA is not ready it falls back to the 5-minute one. The side only applies to new entries; open trades keep their TP/SL.
- **Exits:** every trade gets a take-profit and a stop-loss at the same distance from the fill: 45 points on NAS100, 100 USD on BTC.
- **Hours:** it trades Sunday 18:00 to Friday 17:00 New York time. It opens nothing new in the daily 17:00-18:00 break, and it is flat from Friday 16:55 until Sunday 18:00.
- **Sizing (evaluation: win ladder, owner 2026-11-30):** after a win the size doubles (1x, 2x, 4x); after the third win in a row, or any loss, it goes back to the base size. Base risk is 0.375% of the starting balance ($18.75 on the Elite 5K). Set `"ladder_mode": "loss"` in config.json for the original loss-doubling ladder.
- **Sizing (funded):** once the account is funded it switches to the loss ladder at 0.2% base ($10 on Elite 5K): after a loss the size doubles, after a win it goes back to the base. Set in config.json under `"funded"`.
- **Safety rules:** the account-protection and daily-loss rules below can stop it.

The full spec is in `docs\mfp\MFP_BOT_SPEC.md`.

All commands below are typed in a terminal opened in the bot folder.

---

## 1. Put the keys in place

You make both keys yourself on the MyFundedPerps site, under Settings > API Keys. Paste each key into a plain text file, with nothing else in the file. Both files are already ignored by git, so they are never committed.

| File | What goes in it | When it is needed |
|---|---|---|
| `mfp_key.txt` | Your trading key. For sandbox it is a **Test (Sandbox)** key starting `fp_test_`. For live it is a **live** "Read And Trade" key starting `fp_live_`. | Always (except dry-run) |
| `mfp_data_key.txt` | A **live read-only** key (starts `fp_live_`) for the price feed | From **1 Dec 2026 17:00 UTC**. Before that the price feed works without a key. Sandbox keys are refused by the price feed. |

Keys are read only by the bot while it runs, and they are never written to the screen or the logs. The bot refuses to start if the key does not match the mode: a `fp_live_` key in sandbox mode, or a `fp_test_` key in live mode.

### Discord alerts (optional)

The bot can post alerts to two Discord channels. In each channel, open Edit Channel > Integrations > Webhooks > New Webhook, copy the webhook URL, and paste it alone into a text file:

| File | Channel | What it gets |
|---|---|---|
| `mfp_trade_webhook.txt` | Trades | Short one-line boxes: 🟢 entry, ✅ win / ❌ loss / ⚖️ breakeven / ✅ ... (trailed) for a trailing-stop exit, 🛑 Daily-loss stop, ⏸️ Friday close, ⚠️ errors that stop trading |
| `mfp_payout_webhook.txt` | Payouts | 💰 PAYOUT READY: request $50, 💵 Payout received, trading resumed |

- Both files are ignored by git. Treat a webhook URL like a password: anyone who has it can post to your channel. The bot never prints or logs it.
- If a file is missing, that channel is skipped, with one warning in the log.
- Alerts are sent in the background, at most one per second. If Discord is down or slow, trading carries on.
- A dry run sends no alerts.

To check both channels, run this. It sends one sample of every alert, marked TEST, and exits; it trades nothing:

```
.venv\Scripts\python.exe mfp_bot\main.py --test-discord
```

## 2. Dry run (no key, no orders)

```
.venv\Scripts\python.exe mfp_bot\main.py --dry-run
```

A dry run uses the real price feed and a pretend $100,000 account that lives only in memory. It prints every decision the bot would make, so you can watch the logic without any risk. Stop it with Ctrl+C.

## 3. Sandbox (test key, paper account)

1. First, list the accounts your test key can see:
   ```
   .venv\Scripts\python.exe mfp_bot\main.py --accounts
   ```
2. Then start the bot. If the key has exactly one active sandbox account, the bot picks it on its own:
   ```
   .venv\Scripts\python.exe mfp_bot\main.py
   ```
   If the key has more than one active account, choose one:
   ```
   .venv\Scripts\python.exe mfp_bot\main.py --account <account id>
   ```

### Simulated Elite 5K on the sandbox

The sandbox account is $100K. To test the real Elite 5K plan, add `--sim-elite5k`:

```
.venv\Scripts\python.exe mfp_bot\main.py --sim-elite5k
```

Each market (NAS100, BTC) then gets its own pretend Elite 5K account, built only from the bot's own trades on that market.

- **Account rules:** it starts with $5,000. The daily loss limit is $150, measured from the pretend account's equity at midnight New York. The maximum drawdown is $250 below $5,000 (4,750) and never moves. The profit target is $500.
- **Sizing:** every rule uses the pretend account. Base risk is $18.75 (0.375% of $5,000), which is 0.4166 NAS100 at 45 points or 0.187 BTC at 100 USD. The $20 buffer stops work the same way. The real sandbox account's limits are still checked as well.
- **Evaluation:** when equity reaches $5,500, the bot logs and alerts 🏆 EVAL PASSED (simulated), closes that market, and starts it FUNDED with a fresh $5,000 at step 0.
- **Funded:** the news rule is on. At +$50 it closes that market and books a pretend payout of the profit (at least $50), alerting 💰 PAYOUT READY (simulated). After `payout_sim_delay_min` (5 minutes) it alerts 💵 payout received (simulated) and trades again at step 0.
- **Failed:** if equity touches the daily or drawdown floor, the bot alerts 💥 SIMULATED ACCOUNT FAILED and that market stops. The other market keeps going. A failed market stays failed after restarts until you reset it, and its numbers are kept.
- **First start:** every market starts at step 0, and earlier sandbox ladder steps are dropped. A summary line is logged every hour.

Commands (you can run these while the bot is stopped):

```
.venv\Scripts\python.exe mfp_bot\main.py --sim-status
.venv\Scripts\python.exe mfp_bot\main.py --sim-reset
```

- `--sim-status` shows each pretend account: stage, equity, today's P&L, payouts, trades, wins and losses, the longest losing streak, and the highest step reached.
- `--sim-reset` deletes the pretend accounts, so the next `--sim-elite5k` start is fresh. **Stop the bot first**: a running bot would write its accounts back. Add `--account <id>` to either command to pick one account.
- A pretend drawdown stop (within $20 of the 4,750 floor) waits for a restart with `--clear-halt`, like the real one.

## 4. Live (you run this yourself)

```
.venv\Scripts\python.exe mfp_bot\main.py --live --account <account id> --confirm-live
```

If `--account` or `--confirm-live` is missing, nothing starts. Put the live key in `mfp_key.txt` first, and use `--accounts --live --account x --confirm-live` if you need to see your account ids.

## 5. Stopping

- **Ctrl+C:** the bot stops. Open positions stay on the server with their take-profit and stop-loss.
- **Ctrl+C with `--flatten-on-exit` added to the start command:** the bot closes its positions at market when you stop it.

## 6. When it stops trading on its own

| What happened | What the bot does | How it comes back |
|---|---|---|
| Friday 16:55 New York | Closes all positions at market, then cancels the orders left | On its own at Sunday 18:00 New York. If the bot is started at the weekend with a position open, it closes it. |
| Daily break, 17:00-18:00 New York (Monday to Thursday) | Opens no new trades. Open positions keep their take-profit and stop-loss. | On its own at 18:00 |
| **Funded accounts only:** equity reaches the starting balance + `payout_target_usd` ($50) | Closes all positions, then cancels the orders, and logs **PAYOUT READY: request $50**. You then request the payout on the website. | Checks every minute. It starts again at step 0 once the balance is back below the starting balance + $50 (the payout was taken off) and nothing is open. This wait survives a restart. |
| Daily loss room is at or below `daily_stop_buffer_usd` ($20) | Cancels all orders and closes all positions at market | On its own at the next **midnight New York time**, at step 0. This survives a restart. |
| Max drawdown room is at or below the buffer | Cancels all orders and closes all positions at market | Only when you restart it with `--clear-halt` added. A plain restart stays halted. |
| Even the base size does not fit the account room | That market only stops for the day | Next midnight New York |
| Funded account, high-impact USD news | No new entries from 10 minutes before to 2 minutes after the news | When the window ends |
| Funded account, and the news calendar cannot be read | No new entries | When the calendar loads again |
| The key is refused (wrong, revoked, or sandbox access lapsed) | Stops and says so. It does not retry over and over. | Fix the key, then start the bot again |

## 7. Where things are kept

- `mfp_bot\logs\`: one log file per mode per day. Every decision is a line containing `DECISION`.
- `mfp_bot\state\`: the ladder step for each market, any halt, and notes on open trades. These files are what lets a restart carry on where it left off.
  - Do not edit them while the bot runs.
  - Deleting a market's step in the state file resets that market to step 0.

## 8. What each setting in `config.json` does

| Setting | Default | Meaning |
|---|---|---|
| `markets.<name>.market_id` | `composite\|XYZ100`, `binance\|BTCUSDT` | The firm's market id. NAS100 is listed by the firm as XYZ100 on the Composite venue. |
| `markets.<name>.provider`, `coin` | | Used to find the price feed for that market |
| `markets.<name>.distance_points` | 45 (NAS100), 100 (BTC) | Distance D from the entry to both the take-profit and the stop-loss, in price points (USD for BTC). When it is set, it is used instead of `distance_pct`. The BTC value is the same relative size as 45 NAS100 points (about 0.17%). |
| `markets.<name>.distance_pct` | 0.25 (NAS100), 0.40 (BTC) | D as % of price. Only used if `distance_points` is empty (`null`). |
| `markets.<name>.leverage` | 10 | Leverage sent with each order. It is capped at the market's maximum (NAS100 12, BTC 10). Leverage only changes the margin used, not the risk. |
| `ema_period` | 21 | Length of the EMA |
| `candle_interval` | 5m | Bar size the EMA is computed on |
| `history_candles` | 200 | Bars loaded at start-up to warm the EMA (for each interval) |
| `ny_session_trend` | `{"enabled": true, "interval": "1m", "ema_period": 21, "start": "09:30", "end": "16:00"}` | Entry side from the EMA of closed 1-minute bars between `start` and `end` New York time, Monday-Friday. The feed then also subscribes to 1-minute candles. `"enabled": false` = the 5-minute EMA all day (the old behaviour). |
| `base_risk_pct` | 0.1 | Base risk per trade, as % of the starting balance ($100 on a $100k account) |
| `base_risk_usd` | null | A fixed dollar base risk. If set, it overrides `base_risk_pct`. |
| `on_ladder_full` | reset | What happens when the next doubled size does not fit: `reset` goes back to step 0, `halt` stops that market for the day |
| `daily_loss_pct` | 3.0 | The daily loss allowance, as % of the starting balance. If the account reports a smaller value, the smaller one is used. |
| `allowance_share` | 0.5 | One trade may risk at most this share of the daily allowance (50% of 3% = 1.5%) |
| `room_fraction` | 0.9 | A new trade plus the other open trade's stop risk must fit in 90% of the daily loss room and 90% of the max drawdown room |
| `daily_stop_buffer_usd` | 20 | When either room is at or below this amount: flatten and halt. Every new stop-loss must also leave this much room. |
| `slippage_allowance_pct` | 0.05 | Extra room kept for a stop filling worse than its price, as % of the trade's value |
| `margin_mode` | cross | `cross` or `isolated` |
| `slippage_tolerance_bps` | null | Maximum slippage on the entry order. `null` uses the firm's default. |
| `recenter_tolerance_frac` | 0.1 | If the fill is more than 10% of D away from the price the exits were set from, the exits are moved to sit exactly D from the fill |
| `breakeven_at_r` | null (off) | Breakeven stop (owner 2026-12-01; turned off the same day after the backtest showed a lower pass rate with it; 0.5 turns it back on): once the price is up this many D from the entry (0.5 x 45 = 22.5 NAS100 points), the stop-loss moves to the entry price plus both fees (exactly $0 net, about 1.35 NAS100 points past the entry), once per trade; the take-profit stays. A trade that then closes at no more than 0.1R (`breakeven_scratch_max_r`) is a "breakeven scratch": the ladder goes back to 1x (`breakeven_scratch_step`: "reset"; "unchanged" keeps the step). Fees and price tick per market: `fee_pct`, `price_tick`. `null` or `0` turns it off. |
| `trail_at_r`, `trail_swing_bars`, `trail_buffer_points`, `trail_min_win_usd` | 0.5, 2, 1.0, 1.0 | Trailing stop (owner 2026-12-01, not backtested): once the price is up `trail_at_r` x D from the entry (0.5 x 45 = 22.5 NAS100 points) the trail is on. The stop-loss then follows the previous closed 1-minute candle's wick: its low for a long, its high for a short (`trail_to`: "prev_wick"; "swing" = the newest confirmed swing low minus `trail_buffer_points`). A swing low is a closed 1m bar whose low is lower than the lows of the 2 closed bars on each side, so it is known 2 bars later. The stop only ever moves tighter, never to within 1 point of the price, and the take-profit stays. A trade whose trail was on counts as a WIN on the ladder only if it made at least $1 (`trail_min_win_usd`); breakeven or a loss counts as a LOSS. The bot also subscribes to 1-minute candles while this is on. While it is on, `breakeven_at_r` is ignored. `null` or `0` turns it off. |
| `limits.order_min_interval_sec`, `orders_per_minute`, `orders_per_hour` | 0.6, 25, 200 | Pacing for order requests. These are set below the firm's limits of 0.5 s, 30 and 250. |
| `limits.gets_per_minute_sandbox` / `_live` | 20 / 45 | Most account reads per minute. These are set below the firm's limits of 30 and 60. |
| `account_poll_open_sec` | 5 | How often the account is re-read from the server while a position is open. Between reads, equity is computed from the price feed. |
| `account_poll_flat_sec` | 60 | How often the account is re-read while flat |
| `rest_fallback_sec` | 10 | How often positions and orders are re-read when the live account stream is down |
| `pending_timeout_sec` | 15 | After this many seconds with no answer for an entry, the bot looks the entry up by its id. It never sends a second entry. |
| `exit_grace_sec` | 3 | Seconds after a fill before checking that the take-profit and stop-loss exist. If they are missing they are placed, and if that fails the position is closed. |
| `price_stale_sec` | 120 | No new entry if the price feed has been quiet for this long |
| `entry_backoff_max_sec` | 300 | Longest wait after a rejected entry. The wait grows 5 s, 10 s, 20 s and so on up to this. |
| `trading_hours.enabled` | true | `false` turns the trading-hours rules off (it then trades 7 days a week) |
| `trading_hours.break_start`, `break_end` | 17:00, 18:00 | The daily break, New York time. The week opens Sunday at `break_end` and closes Friday at `break_start`. |
| `trading_hours.friday_flatten` | 16:55 | Friday time (New York) at which everything is closed for the weekend |
| `payout_target_usd` | 50 | Funded accounts only: profit over the starting balance at which the bot goes flat and waits for you to take the payout |
| `payout_check_sec` | 60 | How often, in seconds, the bot checks during the payout wait whether the payout has been taken off |
| `payout_resume_needs_deduction` | true | If closing at the target fills a little below it, the balance is already under the threshold before any payout. With `true`, the bot still waits until the balance actually drops (the payout was taken). With `false`, it starts again as soon as the balance is under the threshold. |
| `news.before_min`, `news.after_min` | 10, 2 | The news window, applied on funded accounts only |
| `key_file`, `data_key_file` | `../mfp_key.txt`, `../mfp_data_key.txt` | Where the keys are read from |
| `dry_run_balance` | 100000 | Size of the pretend account used in a dry run |
| `sim_account.enabled` | false | `true` is the same as always starting with `--sim-elite5k` |
| `sim_account.starting_balance` | 5000 | Pretend account size |
| `sim_account.daily_loss_pct`, `max_drawdown_pct`, `profit_target_pct` | 3, 5, 10 | Pretend Elite 5K limits: daily loss from the start-of-day equity, a fixed drawdown floor, and the evaluation target |
| `sim_account.exposure_cap_usd` | 200000 | Largest position value on a pretend account |
| `sim_account.base_risk_pct` | 0.1 | Base risk as % of the pretend balance ($5) |
| `sim_account.payout_target_usd`, `payout_min_usd` | 50, 50 | Funded profit at which a pretend payout is booked, and its minimum |
| `sim_account.payout_sim_delay_min` | 5 | Minutes between 💰 PAYOUT READY and 💵 payout received (simulated) |
| `sim_account.summary_every_min` | 60 | How often a summary line is written to the log |
| `discord_enabled` | true | `false` turns all Discord alerts off |
| `discord_trade_webhook_file`, `discord_payout_webhook_file` | `../mfp_trade_webhook.txt`, `../mfp_payout_webhook.txt` | Where the two webhook URLs are read from |

## 9. Tests

```
.venv\Scripts\python.exe mfp_bot\tests\run_tests.py
```

If pytest is installed, `.venv\Scripts\python.exe -m pytest mfp_bot\tests` runs the same tests. pytest is not installed now; it is listed in `requirements.txt`. The tests use a fake exchange and never touch the network.
