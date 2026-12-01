# perpsbotwind: MyFundedPerps bot for Windows

This is a trend bot for MyFundedPerps. It trades NAS100 or BTC and is always in a trade:
- **Side:** from an EMA.
- **Exits:** fixed 45-point take-profit and stop-loss.
- **Sizing:** a size ladder, with a trailing stop once a trade is up 0.5R.

The full rules are in `docs/MFP_BOT_SPEC.md`. Every setting is described in `mfp_bot/README.md`.

> **Read first**
> - **It is high risk.** In backtests it passed an Elite 5K evaluation only about 1 time in 4, funded accounts did not last, and it showed no real edge. Only use money you are fine losing.
> - **Check MyFundedPerps' rules** before running it. Some prop firms do not allow several people to run the same bot or copy trades between accounts.
> - **Run it for one account on one computer at a time.** Two copies on the same account would both trade.

## One-time setup

1. **Install Python 3.12** from https://www.python.org/downloads/ and tick **"Add python.exe to PATH"** during the install.
2. **Put this folder somewhere,** for example `C:\perpsbotwind`. To get it, use Code → Download ZIP on GitHub and unzip it.
3. **Make your key file.** On the MyFundedPerps site, open Settings → API Keys and create a **live "Read And Trade"** key. It starts with `fp_live_`. Paste the key, with nothing else, into a text file named **`mfp_live_key.txt`** in this folder, next to `run_live.bat`.
   - In Notepad, choose "Save as type: All files" so the file is not saved as `mfp_live_key.txt.txt`.
   - **Never share this file.**
4. **Optional files:**

   | File | What goes in it |
   |---|---|
   | `mfp_trade_webhook.txt` | a Discord channel webhook URL, for trade alerts |
   | `mfp_payout_webhook.txt` | a Discord channel webhook URL, for payout alerts |
   | `mfp_data_key.txt` | a live read-only key for the price feed. Without it, the bot uses your live key for the feed. |

All of these files, and `account_id.txt` (step 3 of the next section), are ignored by git, so they are never uploaded.

## Running it

Double-click **`run_live.bat`**.
1. The first time, it builds the Python environment. This takes about a minute.
2. It checks for `mfp_live_key.txt`.
3. The first time only, it lists your accounts and asks you to paste the account ID to trade. It saves the ID in `account_id.txt`. To switch accounts, delete that file.
4. It starts the bot.

**While it runs:**
- Keep the window open. The PC is kept awake for as long as the bot runs. Plug a laptop in.
- If the bot crashes, it restarts after 60 seconds, up to 20 times.
- A key, account or price-feed problem stops it, and the reason is printed in the window.
- To stop it, press **Ctrl+C** (answer `Y` to "Terminate batch job") or close the window. Open positions keep their take-profit and stop-loss on the server.
- Logs are in `mfp_bot\logs\`.

**To change things:**
- **Market:** the `set "MARKET=NAS100"` line at the top of `run_live.bat` (NAS100 or BTC).
- **Trading rules:** `mfp_bot\config.json`. That covers sizing, the ladder, the trailing stop and trading hours.

## Running it by hand (optional)

In PowerShell, from this folder:
```
.venv\Scripts\python.exe run_windows.py --live --account YOUR_ACCOUNT_ID --confirm-live --market NAS100
```

## Tests (optional)

```
.venv\Scripts\python.exe mfp_bot\tests\run_tests.py
```
