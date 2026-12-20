# WeChat Vision AI Bot

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![WeChat Linux 4.x](https://img.shields.io/badge/WeChat-Linux%204.x-green.svg)](https://linux.weixin.qq.com/)
[中文](README.md)

The bot runs the official Linux WeChat 4.x client on a headless x86_64 or ARM64 host. It reads chat windows through Xvfb and X11, then sends replies using the clipboard and keyboard.

## Models and tools

The [router](bot/bot_daemon.py) selects a model for each task based on key availability and cooldowns. The identifiers below reflect this revision. Your provider and account determine which models are available.

| Task | Routing | Configuration |
|---|---|---|
| Window OCR | Use `gpt-6.1-terra` first. Sol reviews errors and conflicting fields. The panel also offers Sol alone. Each frame has a shared 60 s budget and at most 3 HTTP attempts. | `ocr_model` |
| Chat, image understanding and reasoning | When an OpenAI key is available, `gpt-6.3-astra` handles routine tasks at low effort and complex tasks at medium effort | `gpt_think_model` |
| Image verification | GPT-6.2 Sol reviews unclear images, numeric discrepancies or failed reads after the initial GPT-6.3 Astra pass. | `reading_fallback` |
| Failover | Only OpenAI can receive inference requests. Ordinary turns can move to Sol under load. Deep and visual tasks start on Astra. Retired model commands receive a local notice. | `adaptive_routing` |
| Image generation and editing | Use the latest generated image for the same sender and conversation for up to one hour. Explicit resends reuse the PNG. | image_model |

The generation panel separates provider results, outgoing thumbnail confirmation and text replies. Local confirmation cannot establish receipt by another device. Token estimates use standard prices unless overridden and exclude image tool charges and cache discounts.

The daemon and plugins share `BOT_BASE_DIR`, `CONFIG_PATH`, `WECHAT_FILES_DIR` and `BOT_XCLIP`. New installations start with a random administrator password and automatic replies paused.

Changing `model` alone does not override the task routes. Screenshots, chat content and image prompts may reach external providers, including fallbacks. Inform participants and review how each provider handles data before enabling the bot.

## Chat features

- 📌 **WeChat Quote & Image OCR Recognition**  
  Understands native WeChat quotations (`「User: ...」`) and extracts referenced search results, code errors, charts, and photos using AI vision OCR.
- 🔗 **Automatic Web Link Fetching & Text Parsing (Link Reader)**  
  Automatically extracts HTTP/HTTPS URLs from messages or quotes, strips HTML noise/scripts, and parses article titles and full text (up to 3,500 characters) directly into the LLM context for in-depth analysis and summarization.
- **Article cards and web search**
  The bot can combine card titles and links from chat history with `web_search` results and read page text through `read_webpage`.
- ⏱️ **30-Second Follow-Up Window & Anti-Spam Gate**  
  Supports natural multi-turn conversations without repeatedly typing `@bot` (e.g. "look up X again", "why is that?"). Features strict anti-spam filtering: trivial reactions (👍, ?, "ok", "got it") and 3rd-person chatter ("no need to add bot") are silently memorized without spamming replies; batching guarantees at most one single reply per frame update.
- **16 tools and two ways to call them**
  Simple calculations and dice rolls can go straight to a plugin. For more complex requests the model can call tools for weather, currency, markets, search, maps and images. Register new tools in [PluginManager](bot/plugins/__init__.py).
- **Financial charts and sources**
  The [chart plugin](bot/plugins/market_chart.py) renders historical data as a single chart, separate charts or an overlay of two to five assets. Recent tool arguments and result summaries stay in memory for follow-up questions about data sources.
- 🧹 **Plain-Text & LaTeX Sanitizer**  
  WeChat does not render Markdown or LaTeX math formulas. The built-in pipeline converts LaTeX formulas into clean, readable text (`\frac{a}{b} -> a/b`, `\sqrt{x} -> √(x)`, `\approx -> ≈`) and strips Markdown bold/header artifacts.
- 🧠 **Persistent SQLite Dialogue Memory**  
  Stores local conversation history in `chat_memory.db` to maintain multi-turn coherence and accurately resolve pronouns (e.g. "what does this mean?", "he just said").
- 🎛️ **Full Remote CLI Tool (`wechat_ctl.py`)**  
  Inspect bot status, fetch login QR codes, capture virtual screen, manually send messages, and dynamically update prompts and trigger keywords remotely.
- 🚀 **Systemd 24/7 Daemon**  
  Pre-configured with systemd service for auto-restart, auto-recovery, and headless display lifecycle management.

---

## Operations dashboard

The authenticated home page shows the capture, target check, OCR, inference and local send stages, queue and recent API requests. The original desktop remains at `/console`. Set per-model prices in USD per million tokens for estimates. Unknown usage stays unpriced. The dashboard also manages key priority, routing thresholds, retention and one-shot reminders. Available key counts reflect local cooldowns and exhaustion signals.

Preferences, local extracts of five recent answers and document indexes are scoped by conversation and sender. Preferences expire within 90 days. Up to eight documents expire within seven days. Send `bot 记住我的偏好：回答简短` to update a preference or `bot 清除我的记忆` to clear personal notes. Removing an index leaves chat history and original files intact.

Only the authenticated operator can create reminders for a configured target. Each rule waits up to one hour for the correct verified desktop. Price rules check recent closing prices about every 15 minutes, reject observations older than five calendar days, and expire after 30 days. Uncertain submissions are never replayed.

### Image and article reading

The Pictures and Articles tabs expose scoped metadata, cache controls and reading settings. Up to four images or two articles can be compared per turn. For a clearer source, send an image file or paste the public link. When the original cannot be matched, the bot uses a verified viewer or the chat crop. If several quoted pictures fit, it requests clarification. Captchas, title-only pages, excerpts and search snippets have distinct labels. Long text uses section summaries and relevant passages. The reader can inspect up to four numbered figures per turn.

The image panel reports received files, copied images, viewer screenshots and chat previews separately. With high-resolution lookup and desktop access enabled, the bot can request a full image in a verified viewer, copy pixels via the desktop clipboard and check for a newly downloaded file. Copies may be compressed by WeChat. The scoped image cache is limited to 96 MiB overall and can be cleared from the panel.

Optional local Tesseract OCR uses the eng and chi_sim language packs. Run `python3 -B scripts/test_image_ocr.py` for a synthetic receipt and number verification test. The model response in this test is simulated. Smart tiling, OCR, targeted zoom, original lookup, guarded desktop interactions, figures, caching and model fallback are on by default. Additional model requests may incur costs. Cache entries are scoped by chat and sender for up to seven days, with up to 12 entries per type. Article text is reused for up to six hours. Disabling knowledge indexing also disables automatic reading cache access. The panel can refresh an article without sending a message, clear derived content or delete an index entry. These operations leave original messages and files intact. Reading event statistics are retained for 30 days.

Run `python -B scripts/test_offline.py` for network-blocked regression tests. The optional `bot/test_plugins_live.py --live` can incur charges. To rehearse using installed dependencies, set a disposable absolute `BOT_BASE_DIR` and run `bash scripts/deploy.sh --stage`. Use the installed Python interpreter to run `selfcheck.py`. The release manifest records the Git revision and SHA-256 digests. Back up configuration and SQLite before an upgrade.

## 🚀 Quick Start

### 1. VPS Installation (Ubuntu / Debian / Oracle Linux / CentOS)

Clone the repository and run the automated installation script:

```bash
git clone https://github.com/minglu-lin/wechat-vision-bot.git
cd wechat-vision-bot
chmod +x scripts/deploy.sh
./scripts/deploy.sh
```

Install official Linux WeChat 4.x package:
- **Ubuntu/Debian**: `sudo dpkg -i wechat-linux-*.deb`
- **RHEL/CentOS/Oracle Linux**: `sudo rpm -ivh wechat-linux-*.rpm`

### 2. Configure credentials and chat settings

On first installation the deploy script creates `~/wechat_bot/config.json` from [config.example.json](config.example.json). It preserves existing settings. Edit the file as the service user.

The daemon and plugins share `BOT_BASE_DIR`, `CONFIG_PATH`, `WECHAT_FILES_DIR` and `BOT_XCLIP`. New installations start with a random administrator password and automatic replies paused.

```bash
chmod 600 ~/wechat_bot/config.json
nano ~/wechat_bot/config.json
```

1. Replace `admin_password` and set `focus_chat`, `admin_users`, `bot_names` and `system_prompt`. If `auto_switch_private` is enabled, an empty admin list disables private replies.
2. Set `openai_api_key` or configure the ordered pool below. A distinct `OPENAI_API_KEY` environment value is a final candidate and stays out of the configuration file. Remove obsolete provider environment variables.
3. For multiple OpenAI keys, list them in priority order under `openai_api_keys`. Entries can be strings or objects with `key`, `label` and `reset_day`. Start with an empty single-key field to avoid prepending an old key. The [pool](bot/plugins/openai_pool.py) writes the primary key and reset state back to the file. Rate limits cause a short cooldown. Exhausted keys become eligible at midnight UTC+8 on their monthly reset day.
4. Set `serper_api_key` or `serper_api_keys` for search and `amap_api_key` for maps. The template disables `box_sync_sensitive`. Keep real credentials, chat databases, screenshots and logs out of Git.

### OpenAI-only migration

Back up the running version, database and settings, then stop the bot at an idle point. Run `python3 -B scripts/migrate_openai.py /path/to/config.json` to preview field names, then repeat with `--apply`. The migration preserves independent integration settings and price overrides. Do not restore the original credentials when rolling back. Select Sol alone from Models and Usage to disable Terra, or pause replies if the destination is unclear. Only the official OpenAI endpoints accept model traffic. The bot will not follow model redirects.

Each frame is counted once. HTTP attempts include key changes and model reviews. The panel separates total frame success, successful request P95, blocked routes, actual legacy calls and estimated charges. Historical rows retain their original model and have no inferred key IDs. The observation target requires at least 24 hours and 200 frames, 99% frame success, P95 at most six seconds and zero legacy calls. Check sender and mention accuracy separately.

#### Conversation checks and retention

- The bot checks the local chat heading, focus, clipboard and editor before sending. It does not replay uncertain submissions. A UI confirmation cannot prove recipient delivery.
- Private chats require `auto_switch_private` and unique, exact contact remarks in `admin_users`. Heading matching depends on the Linux WeChat light layout and installed fonts. Use unique remarks or turn off private automation if names collide. Font, scale or layout changes may pause recognition.
- Upgrading adds `session_key` to SQLite. Legacy messages stay in the database and are excluded from prompts. New messages expire after 90 days by default. Set `history_retention_days` to 0 to disable pruning. Received image crops expire after 7 days and outgoing files after 24 hours. The console retains 80 redacted events. Host journal settings govern system logs.
- FileCodeBox sharing is off by default. Enabling it requires `box_sync_sensitive`, an exact group in `box_allowed_groups`, HTTPS and guest credentials. Verify that the server supports individual 10-minute text shares before enabling. Private chats are excluded.
- Run `python -B -m unittest discover -s tests` from the repository root for offline tests without live credentials or WeChat.

### 3. Start Service & QR Code Login

Start the daemon:
```bash
sudo systemctl start wechat-bot.service
```

The CLI uses SSH to access `127.0.0.1:18890` on the server. The remote process reads `BOT_ADMIN_PASSWORD` first, then reads the remote configuration. Set `WECHAT_REMOTE_CONFIG` locally for custom paths.

```bash
export WECHAT_SSH_HOST=your-ssh-alias
python ctl/wechat_ctl.py status
python ctl/wechat_ctl.py qr
```
Open `wechat_latest.png` and scan the QR code with WeChat on your phone. The `logged_in` flag is inferred from window dimensions. Check the window if the session looks stale.

---

## 🛠️ CLI Remote Control (`wechat_ctl.py`)

```bash
python ctl/wechat_ctl.py status              # Check daemon status & logs
python ctl/wechat_ctl.py qr [path]           # Fetch latest login QR code
python ctl/wechat_ctl.py screen [path]       # Capture full 1280x800 desktop
python ctl/wechat_ctl.py read                # Check status and recent messages
python ctl/wechat_ctl.py send "Hello world"  # Type & send text
python ctl/wechat_ctl.py name "bot,assistant" # Update trigger names
python ctl/wechat_ctl.py prompt "New prompt" # Update System Prompt
python ctl/wechat_ctl.py history             # View SQLite chat memory
```

---

## 📄 License

MIT License. See [LICENSE](LICENSE) for details.
