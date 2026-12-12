"""All runtime paths resolve relative to the installation, never to another account."""
import json
import os
from pathlib import Path
import shutil


def base_dir():
    return Path(os.environ.get("BOT_BASE_DIR") or Path(__file__).resolve().parents[1]).expanduser().resolve()


def config_path():
    return str(Path(os.environ.get("CONFIG_PATH") or base_dir() / "config.json").expanduser().resolve())


def settings():
    try:
        return json.loads(Path(config_path()).read_text(encoding="utf8"))
    except (OSError, ValueError):
        return {}


def received_dir():
    return Path(os.environ.get("WECHAT_FILES_DIR") or Path.home() / "xwechat_files").expanduser().resolve()


def clipboard():
    return shutil.which(os.environ.get("BOT_XCLIP") or "xclip",
                        path=os.pathsep.join([os.environ.get("PATH", os.defpath), "/usr/local/bin"]))
