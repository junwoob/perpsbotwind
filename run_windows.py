"""Windows wrapper for the live bot: keeps the PC awake while the bot runs, then runs mfp_bot/main.py.

Started by run_live.bat. It passes its arguments straight on to the bot and returns the bot's exit code
(0 = stopped by you, 1 = crashed, 2 = key/account/feed problem).
"""
import ctypes
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def keep_awake(on: bool) -> None:
    """Ask Windows not to sleep while this process runs (no system setting is changed; ends with the process)."""
    try:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if on else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:  # noqa: BLE001  (not Windows, or the call is unavailable: run anyway)
        pass


def run() -> int:
    from mfp_bot import main as bot_main
    sys.argv = [str(HERE / "mfp_bot" / "main.py")] + sys.argv[1:]
    keep_awake(True)
    try:
        return int(bot_main.main() or 0)
    except KeyboardInterrupt:
        return 0
    finally:
        keep_awake(False)


if __name__ == "__main__":
    sys.exit(run())
