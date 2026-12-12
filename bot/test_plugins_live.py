"""Optional provider smoke test. Import and discovery never issue requests."""
import argparse
from pathlib import Path
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Allow real requests, which may incur fees")
    args = parser.parse_args()
    if not args.live:
        parser.error("explicit --live required")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from bot_daemon import generate_reply_with_search, load_config
    from plugins import image_tools
    image_tools.register_image_sender(None)
    for question in ("bot 北京王府井附近的烤鸭店", "bot 从北京南站坐地铁到颐和园怎么走"):
        result = generate_reply_with_search("live-check", question, load_config())
        if not isinstance(result, str) or not result.strip():
            raise RuntimeError("Empty model result")
    print("Provider smoke test completed")


if __name__ == "__main__":
    main()
