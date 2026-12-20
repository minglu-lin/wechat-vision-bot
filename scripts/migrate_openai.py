"""Preview renamed/removed fields. Apply only to a backed-up, stopped installation."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
from core.policy import migrate
from plugins.base import atomic_write_json
from plugins.runtime import config_lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = args.path.resolve(strict=True)
    with config_lock(path):
        original = json.loads(path.read_text(encoding="utf8"))
        updated = migrate(original)
        changes = sorted(k for k in set(original) | set(updated)
                         if k not in updated or k not in original or original[k] != updated[k])
        print(json.dumps({"fields": changes, "apply": args.apply}))
        if changes and args.apply:
            atomic_write_json(str(path), updated)


if __name__ == "__main__":
    main()
