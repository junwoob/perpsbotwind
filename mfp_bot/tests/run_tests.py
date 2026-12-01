"""Run the tests without pytest:  python mfp_bot\\tests\\run_tests.py

(With pytest installed, `python -m pytest mfp_bot\\tests` runs the same files.)
"""
import importlib
import inspect
import logging
import sys
import tempfile
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def main() -> int:
    logging.getLogger("mfp").setLevel(logging.CRITICAL)
    passed, failed = 0, []
    for f in sorted(HERE.glob("test_*.py")):
        mod = importlib.import_module(f.stem)
        for name, fn in inspect.getmembers(mod, inspect.isfunction):
            if not name.startswith("test_") or fn.__module__ != mod.__name__:
                continue
            kwargs = {}
            tmp = None
            if "tmp_path" in inspect.signature(fn).parameters:
                tmp = tempfile.TemporaryDirectory()
                kwargs["tmp_path"] = Path(tmp.name)
            try:
                fn(**kwargs)
                passed += 1
                print(f"PASS {f.stem}::{name}")
            except Exception:
                failed.append(f"{f.stem}::{name}")
                print(f"FAIL {f.stem}::{name}")
                traceback.print_exc()
            finally:
                if tmp:
                    tmp.cleanup()
    print(f"\n{passed} passed, {len(failed)} failed")
    for n in failed:
        print("  failed:", n)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
