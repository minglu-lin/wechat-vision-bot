"""Run the regression suite with no desktop, credentials or external network."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def main():
    attempts = []

    def block(event, args):
        if event in {"socket.connect", "socket.getaddrinfo", "urllib.Request"}:
            attempts.append(event)
            raise AssertionError("Network access in offline tests")

    sys.addaudithook(block)
    for key in list(os.environ):
        if key.endswith(("_API_KEY", "_API_KEYS")) or key in ("DISPLAY", "BOT_ADMIN_PASSWORD"):
            os.environ.pop(key)
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.update(BOT_BASE_DIR=tmp, CONFIG_PATH=str(Path(tmp)/"config.json"), BOT_DISABLE_HEADLESS="1")
        sys.path.insert(0, str(ROOT / "bot"))
        loader = unittest.TestLoader()
        suite = loader.discover(str(ROOT / "tests"))
        import test_clean
        suite.addTests(loader.loadTestsFromModule(test_clean))
        result = unittest.TextTestRunner().run(suite)
        print("Network attempts:", len(attempts))
        return int(not result.wasSuccessful() or bool(attempts))


if __name__ == "__main__":
    raise SystemExit(main())
