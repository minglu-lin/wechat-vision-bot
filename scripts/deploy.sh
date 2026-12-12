#!/usr/bin/env bash
# ==============================================================================
# WeChat Vision AI Bot - Linux VPS 一键部署与环境初始化脚本
# 支持系统: Oracle Linux 8/9, CentOS/RHEL 8/9, Ubuntu 22.04/24.04, Debian 11/12
# 架构支持: x86_64, aarch64 (ARM64)
# ==============================================================================

set -euo pipefail
umask 077
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
INSTALL_DIR="${BOT_BASE_DIR:-$HOME/wechat_bot}"
[[ "$INSTALL_DIR" = /* && "$INSTALL_DIR" != "/" ]] || { echo "Choose an absolute installation directory"; exit 1; }
case "${1:-}" in
    --stage) STAGE=1 ;;
    "") STAGE=0 ;;
    *) echo "Usage: bash scripts/deploy.sh [--stage]"; exit 2 ;;
esac
mkdir -p "$INSTALL_DIR"/{plugins,core,web}
PYTHON="${BOT_PYTHON:-python3}"
if [[ "$STAGE" == 0 ]]; then
echo "=== [2/6] 安装 X11 虚拟显示、剪贴板与中文渲染字体 ==="
if command -v apt-get &>/dev/null; then
    sudo apt-get update
    sudo apt-get install -y \
        xvfb \
        xclip \
        x11-utils \
        xdotool \
        python3 \
        python3-pip python3-venv \
        fonts-wqy-zenhei \
        fonts-wqy-microhei \
        fonts-noto-cjk \
        dbus-x11
elif command -v dnf &>/dev/null; then
    sudo dnf install -y epel-release || true
    sudo dnf install -y \
        xorg-x11-server-Xvfb \
        xclip \
        xorg-x11-utils \
        xdotool \
        python3 \
        python3-pip \
        google-noto-sans-cjk-ttc-fonts \
        wqy-zenhei-fonts \
        wqy-microhei-fonts \
        dbus-x11
elif command -v yum &>/dev/null; then
    sudo yum install -y epel-release || true
    sudo yum install -y \
        xorg-x11-server-Xvfb \
        xclip \
        xorg-x11-utils \
        python3 \
        python3-pip \
        wqy-zenhei-fonts \
        wqy-microhei-fonts
fi

# 更新字体缓存确保微信界面中文字体正常加载
sudo fc-cache -fv || true


echo "安装 requirements.txt 中的运行依赖"
"$PYTHON" -c 'import sys; assert sys.version_info >= (3,9), "Python 3.9+ required"'
"$PYTHON" -m venv "$INSTALL_DIR/.venv"
PYTHON="$INSTALL_DIR/.venv/bin/python"
"$PYTHON" -m pip install -r "$ROOT/requirements.txt"
command -v wechat >/dev/null || [[ -x /opt/wechat/wechat ]] || echo "请在启动前安装 Linux 微信客户端"
fi
export BOT_BASE_DIR="$INSTALL_DIR"
export CONFIG_PATH="${CONFIG_PATH:-$INSTALL_DIR/config.json}"
if [[ ! -f "$CONFIG_PATH" ]]; then
    # Never start a new instance with a public example password.
    "$PYTHON" - <<'PY'
import json, os, secrets
from pathlib import Path
cfg = json.loads(Path("config.example.json").read_text(encoding="utf8"))
cfg.update(admin_password=secrets.token_urlsafe(24), auto_reply=False)
with Path(os.environ["CONFIG_PATH"]).open("x", encoding="utf8") as f:
    json.dump(cfg, f, ensure_ascii=False, indent=2)
PY
fi
chmod 600 "$CONFIG_PATH"
install -m 600 bot/bot_daemon.py manage_keys.py requirements.txt bot/selfcheck.py "$INSTALL_DIR/"
install -m 600 bot/core/*.py "$INSTALL_DIR/core/"
install -m 600 bot/plugins/*.py "$INSTALL_DIR/plugins/"
install -m 600 bot/web/*.html "$INSTALL_DIR/web/"
REV="$(git rev-parse HEAD 2>/dev/null || true)"
if [[ -n "$REV" ]] && ! git diff --quiet HEAD -- bot manage_keys.py requirements.txt; then REV=""; fi
"$PYTHON" -B "$INSTALL_DIR/selfcheck.py" --manifest "${BOT_RELEASE:-$REV}"
if [[ "$STAGE" == 1 ]]; then
    echo "Staging complete. No package or service changes."
    exit 0
fi
SERVICE_FILE=/etc/systemd/system/wechat-bot.service
UNIT="$(mktemp)"
trap 'rm -f -- "$UNIT"' EXIT
"$PYTHON" - "$UNIT" <<'PY'
from pathlib import Path
import os, pwd, sys
template = Path("scripts/wechat-bot.service").read_text()
params = {"@USER@": pwd.getpwuid(os.getuid()).pw_name, "@BASE@": os.environ["BOT_BASE_DIR"],
          "@CONFIG@": os.environ["CONFIG_PATH"]}
for marker, value in params.items():
    if any(c in value for c in (chr(10), chr(13), chr(34), "%", "$", chr(92))):
        raise ValueError("Unsupported service path")
    template = template.replace(marker, value)
Path(sys.argv[1]).write_text(template)
PY
sudo install -m 644 "$UNIT" "$SERVICE_FILE"
sudo systemctl daemon-reload
sudo systemctl enable wechat-bot.service
echo "检查 $CONFIG_PATH 的管理员密码、密钥和目标会话后运行 sudo systemctl start wechat-bot.service"
