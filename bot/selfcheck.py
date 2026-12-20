"""Local installation diagnostics. Never open a model connection or operate the desktop."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", metavar="GIT_REVISION", help="Record file digests during deployment")
    options = parser.parse_args()
    root = Path(__file__).resolve().parent
    os.umask(0o077)
    if options.manifest is not None:
        rev = options.manifest
        if rev and not re.fullmatch("[0-9a-f]{40}", rev):
            raise ValueError("Full Git commit required")
        files = {f.relative_to(root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                 for pattern in ("bot_daemon.py", "manage_keys.py", "requirements.txt", "selfcheck.py",
                                 "plugins/*.py", "core/*.py", "web/*.html") for f in root.glob(pattern)}
        with tempfile.NamedTemporaryFile("w", dir=root, delete=False) as tmp:
            json.dump({"commit": rev, "sha256": files}, tmp)
        os.replace(tmp.name, root / "release.json")
    from core.operations import selfcheck
    from core.paths import config_path
    from core.policy import migrate
    from plugins import plugin_manager
    report = selfcheck()
    checks = report["checks"]
    checks["models"] = len(plugin_manager.plugins) == 16
    if checks["config"]:
        with open(config_path(), encoding="utf8") as f:
            cfg = json.load(f)
        checks["openai_only"] = cfg == migrate(cfg) and not any(os.environ.get(k) for k in (
            "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY"))
        checks["fields"] = all(cfg.get(k) for k in ("admin_password", "focus_chat"))
    print(json.dumps(report))
    if not all(checks.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
