# WeChat Vision AI Bot (微信多模态视觉群聊机器人)

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![WeChat Linux 4.x](https://img.shields.io/badge/WeChat-Linux%204.x-green.svg)](https://linux.weixin.qq.com/)
[English](README_EN.md)

在 Linux VPS 上运行官方微信 4.x 客户端。机器人通过 Xvfb 和 X11 截取聊天窗口，识别消息、图片和引用，用键鼠与剪贴板发送回复。支持 x86_64 和 ARM64。

## 模型与工具

[消息路由](bot/bot_daemon.py)根据任务、可用密钥和冷却状态选择模型。下表列出这一版使用的模型标识，实际可用性取决于接入的服务和账号。

| 任务 | 模型与行为 | 配置字段 |
|---|---|---|
| 屏幕识别 | Gemini `gemini-3.1-flash-lite`，失败时可重试 `gemini-4-hydrogen` | `ocr_provider`、`ocr_model` |
| 日常对话、看图、复杂推理 | 有可用 OpenAI 密钥时优先用 `gpt-6.3-astra`。日常任务用 low，复杂任务用 medium | `gpt_think_model` |
| 指定模型或故障切换 | 可点名 `gemini-4-argon` 或 `gemini-4-hydrogen`。OpenAI 不可用时优先尝试 Argon，Argon 冷却时转 Hydrogen。部分异常还会触发 `kimi-for-coding-highspeed` | `gemini_api_key`、`kimi_api_key` |
| 生图、改图 | [图片插件](bot/plugins/image_tools.py)默认用 `gpt-6.3-astra`，失败后可尝试 Gemini 图片模型和 Pollinations | `image_model` |

只改通用字段 `model` 无法切换全部任务。截图、聊天内容和图片提示词可能发给相应服务，包括备用服务。启用前请确认聊天参与者知情，并核对各服务的数据处理方式。

## 群聊功能

- 📌 **微信原生“引用”与图文溯源**  
  支持识别微信的“引用”功能（`「某人: ...」`），准确抽取被引用的历史对话；遇到群友发送或引用的网页截图、搜索结果、代码报错等，自动进行 OCR 提取与画面解析，结合图文证据针对性解答。
- 🔗 **网页链接自动抓取与正文解析（Link Reader）**  
  自动捕获消息或引用中的 HTTP/HTTPS 链接，深度解析并自动剔除脚本和页面噪音，提取网页标题与完整纯文本正文（最多提取 3500 字），直接注入上下文供大模型深度总结、评价与答疑。
- **新闻卡片与网页检索**
  识别分享卡片后，可结合标题、历史链接和 `web_search` 的搜索结果回答追问，用 `read_webpage` 读取网页正文。
- ⏱️ **30 秒智能连续追问机制与严格防滥答引擎**  
  同一群友提问后开启 30 秒免 @ 追问窗口（如“那你再查一下”、“为什么呢”、“后来呢”）。内置严格防滥答过滤器：单纯表情（`👍`）、单纯标点（`?`）、敷衍确认（`好的`、`收到`）及第三人称讨论（“不用加bot”）自动静默入库绝不滥回；单次截帧合并去重，杜绝快刷并发连发两条回复。
- **16 个工具与两种调用方式**
  简单计算、掷骰子等命令可直接匹配插件。复杂请求由模型选择工具，涵盖天气、汇率、行情、搜索、地图和图片等。新增工具需在 [PluginManager](bot/plugins/__init__.py) 中注册。
- **行情图表与数据来源**
  [图表插件](bot/plugins/market_chart.py)用历史数据绘制单标的、同图对比或分图。对比图支持 2 至 5 个标的。机器人会在内存中保留近期工具参数和结果摘要，供追问数据来源时使用。
- 🧹 **微信纯文本与排版净化引擎**  
  微信移动端和桌面端均不支持 Markdown 和 LaTeX 渲染。内置两道清洗管道：指令级约束 + 正则转换管道，将 LaTeX 公式转化为自然字符（如 `\frac{a}{b} -> a/b`, `\sqrt{x} -> √(x)`, `\approx -> ≈`），去除星号粗体，呈现与真人微信打字无异的清爽纯文本。
- 🧠 **本地 SQLite 持久化多轮记忆**  
  自带轻量级本地数据库（`chat_memory.db`），自动记录群聊上下文，精准理解“这句话是什么意思”、“他刚刚说的”等复杂指代和上下文脉络。
- 🎛️ **远程运维 CLI 工具箱 (`wechat_ctl.py`)**  
  提供远程管理工具，支持一键拉取登录二维码、查看状态、截屏巡检、读取会话、手动发送、点击坐标、动态热重载人设和触发词。
- 🚀 **Systemd 7x24 小时守护进程**  
  支持开机自启、崩溃自动重启、自动拉起 Xvfb 虚拟桌面与微信客户端。

---

## 🏗️ 架构原理解析

```
+-----------------------------------------------------------------------------------+
| Linux VPS (Oracle Cloud / Ubuntu / Debian / CentOS / ARM64 or x86_64)            |
|                                                                                   |
|  +-----------------------------------------------------------------------------+  |
|  | Xvfb (虚拟 X11 显示环境 :99)                                                 |  |
|  |   +-----------------------------------------------------------------------+ |  |
|  |   | 官方原生 Linux 微信 4.x (Tencent Official Client)                      | |  |
|  |   | [ 目标群聊窗口 ]      [ 左侧会话红点 ]   [ 输入框 ]                    | |  |
|  |   +-----------------------------------------------------------------------+ |  |
|  +-----------------------------------------^-----------------------------------+  |
|                                            |                                      |
|                                     X11 截图 / 模拟键鼠                           |
|                                            |                                      |
|  +-----------------------------------------v-----------------------------------+  |
|  | bot_daemon.py (后台常驻守护核心)                                            |  |
|  |                                                                             |  |
|  |  [1. 像素差分检测] ----> [2. 截取聊天区域] ----> [3. 视觉模型多模态解析]    |  |
|  |                                                      |                      |  |
|  |  +--------------------------------------------------+                      |  |
|  |  | 识别要素: 发送者 / 消息正文 / 是否呼叫 / 微信引用 / 关联图片与OCR识别   |  |
|  |  +--------------------------------------------------+                      |  |
|  |                                                      |                      |  |
|  |  [4. 读取 SQLite 记忆] <--> [5. 模型路由与工具调用] <------------------+  |  |
|  |                                                      |                  |  |
|  |  [6. 纯文本与 LaTeX 清洗] ---> [7. xclip 注入剪贴板] ---> [8. 发送回复] |  |
|  +-----------------------------------------------------------------------------+  |
+-----------------------------------------------------------------------------------+
                                         ^
                                         | SSH / HTTP 控制 API (:18890)
+----------------------------------------v------------------------------------------+
| 本地开发机 / 运维终端 (wechat_ctl.py)                                             |
|   - 扫码登录 (qr)          - 状态监控 (status)      - 调整人设 (prompt)           |
|   - 查看历史 (history)     - 近期消息 (read)        - 模拟发信 (send)             |
+-----------------------------------------------------------------------------------+
```

---

## 📦 目录结构

```
wechat-vision-bot/
├── .gitignore               # 忽略密钥与本地数据库
├── LICENSE                  # MIT 开源协议
├── README.md                # 中文使用文档
├── README_EN.md             # 英文文档
├── requirements.txt         # Python 依赖
├── config.example.json      # 配置文件模板 (请勿提交真实密钥)
├── bot/
│   ├── bot_daemon.py        # 消息识别、模型路由、记忆与控制台
│   └── plugins/             # 工具、行情图表、图片处理与密钥池
├── ctl/
│   └── wechat_ctl.py        # 远程运维控制 CLI 工具
└── scripts/
    ├── deploy.sh            # Linux VPS 一键部署与环境安装脚本
    ├── wechat-bot.service   # Systemd 服务单元文件
    └── test_clean.py        # 纯文本清洗与格式转换验证脚本
```

---

## 🚀 快速上手部署指南

### 管理面板与升级验证

登录现有站点后，首页展示采集、会话校验、OCR、模型推理、客户端发送确认五个环节。点击「远程控制」进入原有桌面和配置页面。可用密钥数表示本地已知可调用的密钥数量，不能直接换算为账户余额。

- 「模型与用量」可设置每百万输入和输出 Token 的美元单价、慢响应阈值和复杂任务保留密钥数。费用按当前单价估算，仅纳入用量完整的请求。每次服务启动重置环节计数，API 调用量存储 90 天。模型调用和附件处理不需要额外的监控 API。
- 「记忆与文件」按会话和已识别发言人隔离。发送「bot 记住我的偏好：请用中文」或「bot 清除我的记忆」。本地摘要保留最近五条问答摘录，偏好和摘要最长 90 天。每人每会话最多保留八份附件索引，最长七天。删除索引保留聊天记录和微信原件。通过文件名或“上述文档”等继续追问。
- 文件解析上限为 20 MB、10 秒和 35,000 字符。表格最多读取五张表，每张取表头及 100 行、100 列，PDF 最多 50 页。无法提取文字的扫描件需要另行转换。
- 「主动提醒」仅由登录后的管理员添加，目标限主群和启用自动私聊的唯一白名单联系人。价格条件使用最近收盘价，每条约 15 分钟检查一次，超过五个日历日的数据不触发。定时任务和行情触发后最多等待目标窗口一小时，不自动组装搜索或切换到陌生联系人。已发送或结果不确定均不重放。已结束的记录保留 30 天。
- 「行情分析」按共同起止日比较标的，展示来源、期间收益、最大回撤和单期波动率。历史摘要保留 30 天。

### 微信读图与文章阅读

- 可发送「比较刚才两张图」「看第一张的金额」或「对比这两篇文章」。每轮最多四张图、两篇文章，长图按顺序重叠切片。引用缺少唯一线索时会要求澄清。同版式图片即使感知哈希相同，也要核对发送人和像素。
- 优先使用可正常解码且与当前气泡相符的近期文件。无法匹配时，仅对会话、焦点、位置和画面仍一致的气泡尝试查看器或卡片的复制链接菜单。无法确认就回退到聊天气泡或卡片标题。可以直接发送 PNG/JPEG 文件提高小字识别质量，不读取加密数据。
- 阅读按当前链接、卡片或引用、同人历史记录的顺序选择来源。验证页、只有标题、纯配图和搜索摘要会单独标注。每篇最多保留 8 万字，超过单篇 1.9 万字或对比时每篇 1.2 万字的材料会分段概括并按问题选取片段，每篇最多四次概括，明确标为节选。每轮最多取四张配图，按图号关联上下文。读取不代表已经核实作者观点。
- 首页「图片识别」可管理高清匹配、桌面操作、原图获取、本地 OCR、智能分区、放大复读、配图、缓存和备用模型。以上默认开启，可单独关闭。读图、识别不清时的备用模型和长文分段可能增加用量。「图片识别」仅统计专用视觉提取请求返回的 Token，最终回答和分段概括见「模型与用量」。图片来源按单张统计，排除卡片预览和文章配图。接收文件、从查看器复制的大图、查看器截图和聊天缩略图分别计数。
- 请求读图时先匹配接收文件。打开大图后再检查微信是否下载了新文件。仅当窗口身份、焦点和画面均已核验，才尝试查看器中独立的「查看原图」按钮和复制操作。复制会更新机器人桌面的剪贴板，无法核实的内容会被丢弃。复制的大图可能已经过微信压缩。
- 开启缓存时，匹配文件与复制大图可按会话、发送者和图片标识复用。单张最多缓存 1200 万像素、12 MiB 的 PNG，所有高清副本合计最多 96 MiB。清缓存、删除记录、遗忘和过期清理会移除相应副本。
- 本地 Tesseract 对普通聊天图片独立识别中文和英文，数字未对应时可放大局部复核。清晰度按像素、对比度和边缘估算，低于 45 分会触发进一步检查。长图分区保留重叠部分，优先沿留白分隔。面板只展示运行指标，不展示识别文本或图片。
- 在 Oracle Linux 9 可通过 `sudo dnf install tesseract tesseract-langpack-chi_sim tesseract-langpack-eng` 安装本地 OCR。用 `tesseract --list-langs` 核对语言包，运行 `python3 -B scripts/test_image_ocr.py` 验证合成样图和模拟模型的数字复核。缺少引擎时保留视觉模型读图能力。
- 「文章阅读」可重读公开正文，不会主动投递。缓存按会话和用户隔离，每类最多 12 条、最长 7 天，正文复用窗口 6 小时。关闭知识索引或阅读缓存后不再自动读写缓存。面板只展示元数据，清缓存保留索引，删除移除该阅读记录。两项操作均保留原聊天与微信原件。发送「清除我的记忆」可清除个人阅读缓存和原有笔记。匿名汇总记录保留 30 天。

在仓库根目录运行 `python -B scripts/test_offline.py`。实网探测需要显式运行 `python bot/test_plugins_live.py --live`，可能产生费用。依赖已安装时，用 `BOT_BASE_DIR=/独立目录 bash scripts/deploy.sh --stage` 演练部署，不修改系统服务。在安装目录使用服务的 Python 运行 `python -B selfcheck.py` 核对环境、插件和发布文件 SHA-256。`release.json` 记录部署版本，未提交的工作区不标记为干净提交。更新前备份配置、部署目录及 SQLite 数据库，回滚时保留新消息和新增表。

### 第一步：准备服务器与配置环境

推荐使用任何主流 Linux 服务器（例如 Oracle Cloud、阿里云、腾讯云、AWS 等），系统支持 **Ubuntu 22.04+ / Debian 11+ / Oracle Linux 8+ / CentOS 8+**，内存推荐 **2GB 及以上**。

1. **克隆本仓库到 VPS**：
   ```bash
   git clone https://github.com/minglu-lin/wechat-vision-bot.git
   cd wechat-vision-bot
   ```

2. **执行一键安装脚本**：
   ```bash
   chmod +x scripts/deploy.sh
   ./scripts/deploy.sh
   ```
   脚本将自动安装：
   - Xvfb 虚拟显示服务器与 X11 交互工具 (`xclip`, `xdotool`, `x11-utils`)
   - 中文字体包 (`fonts-wqy-zenhei`, `fonts-noto-cjk`，彻底杜绝微信中文字体方块乱码)
   - Python 3.9+ 虚拟环境和 [完整运行依赖](requirements.txt)

3. **下载安装官方原生 Linux 微信 4.x**：
   根据系统架构前往腾讯官网或下载安装包：
   - [微信官方 Linux 版下载地址](https://linux.weixin.qq.com/)
   - Ubuntu/Debian (`x86_64` 或 `arm64`):
     ```bash
     sudo dpkg -i wechat-linux-*.deb
     ```
   - RHEL / CentOS / Oracle Linux:
     ```bash
     sudo rpm -ivh wechat-linux-*.rpm
     ```

---

### 第二步：配置模型、密钥与群聊

部署脚本在首次安装时从 [config.example.json](config.example.json) 创建 `~/wechat_bot/config.json`，保留已有配置。用运行服务的账号编辑该文件。

安装目录默认为 `~/wechat_bot`。所有插件和主程序统一使用 `BOT_BASE_DIR`、`CONFIG_PATH`、`WECHAT_FILES_DIR` 与 `BOT_XCLIP`。首次安装随机生成管理密码并暂停自动回复，完成设置后可在面板开启。

```bash
chmod 600 ~/wechat_bot/config.json
nano ~/wechat_bot/config.json
```

1. 更换 `admin_password`，设置 `focus_chat`、`admin_users`、`bot_names` 和 `system_prompt`。开启 `auto_switch_private` 时请填写管理员昵称，空列表会允许所有私聊发送者。
2. 在 `gemini_api_key` 填写截图识别用的密钥，在 `openai_api_key` 填写对话和生图用的密钥。Kimi 备用通道使用独立的 `kimi_api_key`。旧字段 `api_key` 会被 Gemini 和 Kimi 共用，新配置请使用各自的专用字段。
3. 多个 OpenAI 密钥可按优先顺序填入 `openai_api_keys`，每项可写成密钥字符串或含 `key`、`label`、`reset_day` 的对象。使用列表时将单密钥字段留空，避免旧密钥被优先插入。[密钥池](bot/plugins/openai_pool.py)会回写可用主密钥和恢复时间。短期限流触发临时冷却，额度耗尽按每月指定日期的 UTC+8 零点恢复。
4. 搜索插件支持 `serper_api_key` 或 `serper_api_keys`，地图插件使用 `amap_api_key`。模板默认关闭 `box_sync_sensitive`。请勿提交真实配置、聊天数据库、截图或日志。

#### 会话验证和数据保留

- 发送前，机器人在本机核对微信标题、窗口焦点、剪贴板和输入框。未确认的发送不会自动重放。界面变化只表示客户端响应，不能证明对方已读。
- 私聊需要开启 `auto_switch_private`，并在 `admin_users` 配置唯一、完整的联系人备注。标题识别依赖 Linux 微信的浅色布局和本机中文字体。如果有重名，请使用唯一备注或关闭自动私聊。字体、缩放或布局变化可能使识别暂停。
- 首次升级会给 SQLite 消息表增加 `session_key`。旧消息保留在库中，不进入会话上下文。新消息默认保留 90 天，`history_retention_days` 设为 0 可关闭定期清理。接收的图片切片保留 7 天，待发送文件保留 24 小时。控制台只缓存最近 80 条脱敏事件，系统日志遵循主机的 journal 配置。
- 默认关闭 FileCodeBox 转存。只有显式打开 `box_sync_sensitive`、将目标群完整名称加入 `box_allowed_groups` 并配置 HTTPS 服务和访客口令时，才会申请 10 分钟的独立分享。私聊不转存。启用前请确认服务端支持限时文本分享。
- 离线回归测试在仓库根目录运行 `python -B -m unittest discover -s tests`，不需要真实密钥或微信登录。

### 第三步：启动服务与首次扫码登录

1. **启动微信守护服务**：
   ```bash
   sudo systemctl start wechat-bot.service
   sudo systemctl status wechat-bot.service
   ```

2. **在本地电脑拉取登录二维码**：
   CLI 通过 SSH 访问服务器的 `127.0.0.1:18890`。远端优先读取环境变量 `BOT_ADMIN_PASSWORD`，否则读取远端配置。自定义路径可在本地设置 `WECHAT_REMOTE_CONFIG`。

   ```powershell
   $env:WECHAT_SSH_HOST="your-ssh-alias"
   python ctl/wechat_ctl.py status

   # 拉取微信二维码至本地:
   python ctl/wechat_ctl.py qr
   ```
   本地目录下将生成 `wechat_latest.png`，打开图片使用手机微信扫码，在手机上确认登录即可！

3. **进入群聊开始互动**：
   登录成功后，确保微信窗口保持在目标群聊界面中（如需切换群聊，可用 `python ctl/wechat_ctl.py click <x> <y>` 或在 VNC 中切换）。
   在群里发送：
   > `@bot 今天北京天气如何？`  
   > `bot 谷歌能搜到关于xxx的信息吗`  
   > （引用某条消息或图片）`bot 帮我看看这个报错怎么解决`

---

## 🛠️ 运维管理工具箱 (`wechat_ctl.py`)

在本地主机或运维脚本中，可直接使用 `ctl/wechat_ctl.py` 遥控远端机器人：

| 命令 | 说明 | 示例 |
|---|---|---|
| `status` | 查询当前微信登录状态、窗口尺寸与最新日志 | `python ctl/wechat_ctl.py status` |
| `qr` | 拉取远端微信窗口最新画面（用于扫码登录） | `python ctl/wechat_ctl.py qr login.png` |
| `screen` | 获取 Xvfb 完整桌面 1280x800 截图 | `python ctl/wechat_ctl.py screen screen.png` |
| `read` | 查看登录状态和近期记录 | `python ctl/wechat_ctl.py read` |
| `send` | 手动在群内模拟键盘打字并发送消息 | `python ctl/wechat_ctl.py send "测试消息"` |
| `click` | 模拟鼠标左键点击指定坐标 `(x, y)` | `python ctl/wechat_ctl.py click 220 180` |
| `name` | 热更新群内唤醒机器人的关键词列表 | `python ctl/wechat_ctl.py name "bot,小助手,AI"` |
| `prompt` | 热更新 System Prompt（即刻生效，无需重启） | `python ctl/wechat_ctl.py prompt "你是专业的金融分析师"` |
| `history` | 查阅本地 SQLite 对话记忆库最近存储的群聊记录 | `python ctl/wechat_ctl.py history` |

---

## ❓ 常见问题排查 (FAQ)

### Q1: 二维码过期或没有弹出怎么办？
微信登录二维码每几分钟会刷新一次。如果二维码过期，执行：
```bash
python ctl/wechat_ctl.py click 640 400
python ctl/wechat_ctl.py qr
```
点击二维码中心刷新后重新拉取即可。

### Q2: 微信界面中文显示为方块豆腐块？
这通常是因为 Linux 服务器缺少中文字体支持。运行部署脚本 `scripts/deploy.sh` 会自动安装 `fonts-wqy-zenhei` 和 `fonts-noto-cjk`。安装后执行：
```bash
sudo fc-cache -fv
sudo systemctl restart wechat-bot.service
```

### Q3: 为什么微信里不能用 Markdown 和 LaTeX？
微信客户端不会将 `**加粗**` 渲染为粗体，而是原样显示丑陋的双星号；对于 LaTeX 公式（如 `$x^2$` 或 `\frac{a}{b}`）同样无法渲染。本项目在底层 `clean_bot_reply` 中实现了专业的纯文本清洗管道，不仅会自动剔除语法标记，还会将数学公式智能转写为符合普通人阅读习惯的纯文本（如 `a/b`, `√(x)`, `≈`）。

### Q4: 进程运行时，怎样确认微信仍可用？

`systemd` 和守护进程负责进程恢复。`status` 中的 `logged_in` 根据窗口尺寸推断，无法证明消息已经送达。必要时用 `qr` 检查窗口，确认微信登录状态和当前会话。

---

## 📄 开源许可证

本项目基于 [MIT License](LICENSE) 开源。欢迎 Star、Fork 以及提交 Issue 与 Pull Request！
