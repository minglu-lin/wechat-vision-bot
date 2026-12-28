"""Recognition of a previously verified chat crop."""
import base64
import hashlib
import io
import json
import os
import re
import time

from .pictures import png, usable
from .metrics import failure_reason, retrying, window_attempt
from .policy import TERRA, SOL, window_model


class ScanRetry:
    """Slow repeated failures without blocking new messages or another conversation."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.frame = None
        self.delay = self.until = self.since = 0

    def failed(self, key, crop, now):
        frame = key, crop
        if frame != self.frame:
            self.since = now
        self.delay = min(60, 2*self.delay) if frame == self.frame else 5
        self.frame = frame
        self.until = now + self.delay

    def stale(self, key, crop, now):
        return (key, crop) == self.frame and now-self.since >= 165

    def waiting(self, key, crop, now):
        return now < self.until and (key, crop) == self.frame


def valid_box(box):
    return (isinstance(box, list) and len(box) == 4 and all(type(n) in (int, float) and 0 <= n <= 1000 for n in box)
            and box[0] < box[2] and box[1] < box[3])


def decode_messages(text):
    if not isinstance(text, str):
        raise ValueError("Missing OCR text")
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I).removesuffix("```").strip()
    # Keep complete arrays intact, including fenced output and prose around the JSON.
    start = re.search(r"[\[{]", text)
    if not start:
        raise ValueError("Missing OCR result")
    data, _ = json.JSONDecoder().raw_decode(text, start.start())
    if isinstance(data, dict):
        data = data.get("messages", [data] if "content" in data else None)
    if not isinstance(data, list):
        raise ValueError("Expected OCR messages")
    for row in data:
        if (not isinstance(row, dict) or not isinstance(row.get("content"), str)
                or not isinstance(row.get("sender", ""), str)
                or any(row.get(k) is not None and not isinstance(row[k], dict)
                       for k in ("quote", "article_card", "file_attachment", "referenced_image"))):
            raise ValueError("Invalid OCR message")
        for flag in ("is_incoming", "is_mentioned", "is_top_clipped", "is_followup"):
            if flag in row and type(row[flag]) is not bool:
                raise ValueError("Invalid message flag")
        if "task_kind" in row:
            tk = str(row.get("task_kind") or "").strip().lower() if isinstance(row.get("task_kind"), str) else ""
            if tk in ("banter", "lookup", "research", "reasoning", "media_gen"):
                row["task_kind"] = tk
            else:
                row.pop("task_kind", None)
        if "difficulty" in row:
            df = str(row.get("difficulty") or "").strip().lower() if isinstance(row.get("difficulty"), str) else ""
            if df in ("low", "medium", "high"):
                row["difficulty"] = df
            else:
                row.pop("difficulty", None)
        if row.get("is_top_clipped"):
            continue
        sender = row.get("sender", "").strip()
        if sender in ("", "未知", "未知用户", "未知群友", "群友"):
            raise ValueError("Missing sender")
        if "is_incoming" in row and row["is_incoming"] == (sender.lower() == "bot"):
            raise ValueError("Conflicting direction")
        if not row.get("is_incoming", True) and (row.get("is_mentioned") or row.get("is_followup")):
            raise ValueError("Outgoing invocation")
        for field in ("article_card", "referenced_image", "file_attachment", "quote"):
            obj = row.get(field) or {}
            box = obj.get("box_2d")
            if box and not valid_box(box):
                raise ValueError("Invalid message box")
            for name in ("title", "source", "url", "file_name", "quoted_sender", "quoted_content", "image_type", "ocr_and_detail"):
                if name in obj and not isinstance(obj[name], str):
                    obj[name] = ""
            for flag in ("has_image", "has_file", "is_card", "has_quote"):
                if flag in obj and type(obj[flag]) is not bool:
                    raise ValueError("Invalid OCR flag")
    return [m for m in data if not m.get("is_top_clipped")]


def recognize(load_config, log_msg, call_routed_llm, is_explicit_bot_invocation,
              chat_img, bot_names, last_replied_user="", session_active=False, chat_box=None, is_private_chat=False):
    captured = time.time()
    buf = io.BytesIO()
    chat_img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    session_instruction = ""
    if session_active and last_replied_user:
        session_instruction = (
            f"【30秒连续追问判断准则（非常重要，严禁滥答）】：bot 刚在 30 秒内回答了群友【{last_replied_user}】。\n"
            f"- 只有当【{last_replied_user}】发送的新消息是【明确针对 bot 上一轮回答的有实质提问内容的追问或明确操作指令】时，才将 is_followup 设为 true！例如：“那你再查一下...”、“为什么会这样呢”、“真的吗”、“后来怎么样了”、“详细讲讲”。\n"
            f"- 【下列情况必须设 is_followup 为 false，绝不可设为 true】：\n"
            f"  1. 单纯表情符号或表情包（如 👍、😂、[强]、[表情] 等）\n"
            f"  2. 单纯标点符号（如 ?、？、!、... 等）\n"
            f"  3. 敷衍附和、感谢或确认（如：好的、收到、明白、对、嗯、ok、谢谢、确实）\n"
            f"  4. 闲聊感叹或向其他人发表评论（如：“原来是这样啊”、“不用加bot也会回”、“哈哈好玩”、“太强了”）\n"
            f"  5. 没有明确提问意图或指令诉求的普通陈述句。\n\n"
        )

    top_clip_rule = (
        "【顶边截断残缺气泡丢弃铁律（极其重要）】：截图最顶部边缘如果出现被截断一半的气泡、"
        "只露出下半截的分享卡片或看不到上方发送者昵称的残缺气泡/图片，它们属于早已滚出视野的旧消息！"
        "必须直接忽略跳过，绝不可放入 messages 列表（或必须标记 is_top_clipped=true），"
        "绝不可凭下半截残字猜测补全标题，也绝不可编造“未知群友”、“未知用户”、“未知”等占位昵称！\n\n"
    )

    if is_private_chat:
        prompt = (
            f"这是一张微信【私聊窗口】（好友 1 对 1 对话）最新截图。\n"
            f"当前是好友与 bot 的私信单聊界面。\n"
            f"请自上而下（按时间由旧到新顺序）提取聊天记录区域中可见的最新的 1~6 条完整消息列表（包括对方发的白色气泡、我们自己发的绿色气泡、图片消息以及文件卡片）：\n\n"
            f"{top_clip_rule}"
            f"针对每条消息，提取以下字段：\n"
            f"1. sender: 对方好友昵称（查看聊天窗口顶部标题所显示的名称，或者左侧白色气泡发送者；若是紧贴右侧头像发出的绿色气泡或右侧无边框图片/走势图，则统一填 'bot'）\n"
            f"2. content: 消息主体文本内容（若是文件卡片，提取文件名并格式化为 '[发送文件: 文件名]'；若是图片，简要描述图片类型与核心画面）\n"
            f"3. is_incoming: 是否是对方从左侧头像发送的消息（true 为左侧对方发送的白色气泡或左侧图片；false 为紧贴右侧头像由我们自己/bot 发送的绿色气泡或右侧图片/图表，注意 bot 自己发的图片没有绿色背景但紧贴右侧头像！）\n"
            f"4. is_mentioned: 【私聊核心原则】：在 1 对 1 私聊中，对方发送的任何消息（is_incoming=True）都是直接对 bot 说的！因此只要对方发送了有效提问、指令或闲聊，is_mentioned 必须强制设为 true（无需 @bot 或 bot 关键字）！如果是敷衍附和或无意义标点，可设为 false。\n"
            f"5. is_followup: 是否是对上一轮回答的连续追问（若是追问设为 true，否则 false）\n"
            f"6. is_top_clipped: 该气泡/卡片是否紧贴截图最顶边且上半截（或发送者昵称）被裁切残缺？（完整消息填 false，顶边残缺消息填 true）\n"
            f"7. quote: 是否使用了微信‘引用’（has_quote, quoted_sender, quoted_content）。若引用图片，quoted_content 填 [图片]，quote.box_2d 只框引用栏的小缩略图，千分比[ymin,xmin,ymax,xmax]，看不清位置则留空。引用缩略图不算独立图片，referenced_image.has_image 填 false\n"
            f"8. referenced_image: 是否包含图片或关联图片（has_image, image_type, ocr_and_detail: 详细提取图片可见文字或核心画面, box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间）\n"
            f"9. article_card: 该消息是否是微信图文分享卡片（如公众号文章卡片、新闻卡片、第三方链接卡片）？\n"
            f"   - 若是卡片：is_card=true, title(卡片完整标题), source(卡片底部来源/媒体名，如大河报、澎湃新闻、知乎等), url(仅抄写完整可见链接，否则留空)，box_2d(卡片边界，按千分比[ymin,xmin,ymax,xmax])\n"
            f"   - 若不是卡片：is_card=false\n"
            f"10. file_attachment: 该消息是否为发送的文件卡片（如 .png, .jpg, .pdf, .xlsx, .xls, .docx, .doc, .txt, .py, .csv, .md, .zip 等各类文件）？\n"
            f"   - 若是文件卡片：has_file=true, file_name(完整文件名含扩展名), file_size(如 61B, 2.5MB), box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间\n"
            f"   - 若不是文件卡片：has_file=false, file_name='', file_size='', box_2d: []\n\n"
            f"请严格输出纯 JSON，不要带 markdown 代码块（不要带 ```json）：\n"
            f'{{\n'
            f'  "messages": [\n'
            f'    {{\n'
            f'      "sender": "昵称",\n'
            f'      "content": "消息正文",\n'
            f'      "is_incoming": true,\n'
            f'      "is_mentioned": true,\n'
            f'      "is_followup": false,\n'
            f'      "is_top_clipped": false,\n'
            f'      "quote": {{"has_quote": false, "quoted_sender": "", "quoted_content": "", "box_2d": []}},\n'
            f'      "referenced_image": {{"has_image": false, "image_type": "", "ocr_and_detail": "", "box_2d": []}},\n'
            f'      "article_card": {{"is_card": false, "title": "", "source": "", "url": "", "box_2d": []}},\n'
            f'      "file_attachment": {{"has_file": false, "file_name": "", "file_size": "", "box_2d": []}}\n'
            f'    }}\n'
            f'  ]\n'
            f'}}\n'
        )
    else:
        prompt = (
            f"这是一张微信群聊窗口最新截图。\n"
            f"请自上而下（按时间由旧到新顺序）提取聊天记录区域中可见的最新的 1~6 条完整消息列表（包括群友发的白色气泡、我们自己发的绿色气泡、图片消息以及文件卡片）：\n\n"
            f"{top_clip_rule}"
            f"针对每条消息，提取以下字段：\n"
            f"1. sender: 发送者群昵称（若是右侧绿色气泡或紧贴右侧头像发出的图片/走势图，均为我们自己发送，sender 统一填 'bot'；若顶边被截断看不到昵称则直接丢弃该条）\n"
            f"2. content: 消息主体文本内容（若是文件卡片，提取文件名并格式化为 '[发送文件: 文件名]'；若是图片，简要描述图片类型与核心画面）\n"
            f"3. is_incoming: 是否是群友从左侧头像发送的消息（true 为左侧头像旁群友发送的白色气泡或左侧图片/卡片；false 为紧贴右侧头像由我们自己/bot 发送的绿色气泡或右侧图片/走势图，注意我们自己发的图片没有绿色气泡背景但紧贴右侧头像！）\n"
            f"4. is_mentioned: 该消息是否在【显式呼叫/指令召唤】bot？\n"
            f"   - 【用户最高铁律】：只要消息中显式包含 @AIbot、@Albot、@bot、@微信小号（无论位于句首、句中还是句尾，如 'xxx @Albot' 或 '@AIbot xxx'），或者以 bot、aibot 开头（如 'bot ...'），无论后面是什么内容，is_mentioned 必须强制为 true！\n"
            f"   - 【严格禁忌1】：如果群友是在 @其他群成员（例如 '@张三 ...'、'@黄嘉诚 ...'，@后面跟的不是 AIbot/Albot/bot），绝对不属于呼叫 bot，is_mentioned 必须为 false！\n"
            f"   - 【严格禁忌2】：当群友在第三人称随口谈论提到 bot（例如“不用加bot你也会回”、“这个bot好逗”、“加bot干嘛”），是在与群友闲聊而非指令时，is_mentioned 必须为 false！\n"
            f"5. is_followup: 是否是对上一轮回答的连续追问（严格按照下方连续追问准则判断）\n"
            f"6. is_top_clipped: 该气泡/卡片是否紧贴截图最顶边且上半截（或发送者昵称）被裁切残缺？（完整消息填 false，顶边残缺消息填 true）\n"
            f"7. quote: 是否使用了微信‘引用’（has_quote, quoted_sender, quoted_content）。若引用图片，quoted_content 填 [图片]，quote.box_2d 只框引用栏的小缩略图，千分比[ymin,xmin,ymax,xmax]，看不清位置则留空。引用缩略图不算独立图片，referenced_image.has_image 填 false\n"
            f"8. referenced_image: 是否包含图片或关联图片（has_image, image_type, ocr_and_detail: 详细提取图片可见文字或核心画面, box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间）\n"
            f"9. article_card: 该消息是否是微信图文分享卡片（如公众号文章卡片、新闻卡片、第三方链接卡片）？\n"
            f"   - 若是卡片：is_card=true, title(卡片完整标题), source(卡片底部来源/媒体名，如大河报、澎湃新闻、知乎等), url(仅抄写完整可见链接，否则留空)，box_2d(卡片边界，按千分比[ymin,xmin,ymax,xmax])\n"
            f"   - 若不是卡片：is_card=false\n"
            f"10. file_attachment: 该消息是否为发送的文件卡片（如 .png, .jpg, .pdf, .xlsx, .xls, .docx, .doc, .txt, .py, .csv, .md, .zip 等各类文件）？\n"
            f"   - 若是文件卡片：has_file=true, file_name(完整文件名含扩展名), file_size(如 61B, 2.5MB), box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间\n"
            f"   - 若不是文件卡片：has_file=false, file_name='', file_size='', box_2d: []\n"
            f"11. task_kind 与 difficulty（仅在 is_mentioned=true 或 is_followup=true 时顺手评估，用于后续模型路由分流）：\n"
            f"   - task_kind 取值: 'banter'(纯日常吐槽/接梗/问候，无需查资料) | 'lookup'(简单事实/单步工具如天气汇率地点行情) | 'research'(需多源联网核查/读长文网页PDF视频) | 'reasoning'(深度政经财报推演/写代码/复杂数学计算) | 'media_gen'(AI画图/改图/搜图)\n"
            f"   - difficulty 取值: 'low' | 'medium' | 'high'（结合上方被引用气泡与卡片画面综合判断难易度）\n\n"
            f"{session_instruction}"
            f"请严格输出纯 JSON，不要带 markdown 代码块（不要带 ```json）：\n"
            f'{{\n'
            f'  "messages": [\n'
            f'    {{\n'
            f'      "sender": "昵称",\n'
            f'      "content": "消息正文",\n'
            f'      "is_incoming": true,\n'
            f'      "is_mentioned": true,\n'
            f'      "is_followup": false,\n'
            f'      "is_top_clipped": false,\n'
            f'      "quote": {{"has_quote": false, "quoted_sender": "", "quoted_content": "", "box_2d": []}},\n'
            f'      "referenced_image": {{"has_image": false, "image_type": "", "ocr_and_detail": "", "box_2d": []}},\n'
            f'      "article_card": {{"is_card": false, "title": "", "source": "", "url": "", "box_2d": []}},\n'
            f'      "file_attachment": {{"has_file": false, "file_name": "", "file_size": "", "box_2d": []}}\n'
            f'    }}\n'
            f'  ]\n'
            f'}}\n'
        )

    prompt += (
        "视频号分享、视频封面是独立预览卡片，article_card.is_card=true，media_type=video，"
        "source 保留视频号字样，title 抄录可见标题。若是用户发来的截图，按图片处理。"
        "每条图片和卡片必须给出该条完整边界 box_2d，排除头像、昵称和相邻气泡。"
        "后面的文字提问单独成条，不把前一条的图片或卡片字段复制给提问。"
    )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
    ]
    primary = window_model(load_config())
    models = (TERRA, SOL) if primary == TERRA else (SOL,)
    reason = ""
    for model in models:
        window_attempt(reason)
        try:
            with retrying(reason):
                res = call_routed_llm("openai", model, messages, timeout=28, temperature=None,
                                      reasoning_effort="low", response_format={"type": "json_object"})
            msgs = decode_messages(res["choices"][0]["message"].get("content"))
            for row in msgs:
                explicit = is_explicit_bot_invocation(row["content"])
                if not is_private_chat and row.get("is_incoming", True) and (
                        explicit != row.get("is_mentioned", explicit)):
                    raise ValueError("Conflicting mention")
                if (explicit or row.get("is_mentioned") or row.get("is_followup") or is_private_chat) and (
                        "is_incoming" not in row or "is_mentioned" not in row):
                    raise ValueError("Incomplete recipient")
            break
        except Exception as exc:
            reason = failure_reason(exc)
            log_msg(f"窗口识别失败 [{model}] {reason}")
            if model == SOL:
                raise

    for m in msgs:
        art_card = m.get("article_card") or {}
        ref_img = m.get("referenced_image")
        video = bool(art_card.get("is_card") and (art_card.get("media_type") == "video" or
                     re.search(r"视频号|视频分享|视频预览", art_card.get("source", "")) or
                     re.match(r"^\[?(?:分享)?视频号", m["content"])))
        if video and not art_card.get("box_2d") and ref_img and ref_img.get("has_image"):
            art_card["box_2d"] = ref_img.get("box_2d")
        for field in ("referenced_image", "article_card", "file_attachment", "quote"):
            obj = m.get(field) or {}
            for name in list(obj):
                if name.startswith("_") or name in ("local_path", "batch", "ambiguous"):
                    obj.pop(name)
            box = obj.get("box_2d")
            if not valid_box(box):
                obj.pop("box_2d", None)
            elif chat_box and field in ("article_card", "referenced_image"):
                cw, ch = chat_img.size
                y, x, b, r = box
                rect = (int(cw*x/1000), int(ch*y/1000), int(cw*r/1000), int(ch*b/1000))
                if usable(rect[2]-rect[0], rect[3]-rect[1]):
                    region = chat_img.crop(rect)
                    obj["_stamp"] = hashlib.sha256(region.tobytes()).hexdigest()
                    if (field == "article_card" and obj.get("is_card") and m.get("is_incoming", True)
                            and x < 380 and r < 940 and region.width * region.height <= 550000):
                        buf = io.BytesIO()
                        region.save(buf, format="PNG")
                        if buf.tell() <= 768000:
                            obj["_preview_bytes"] = buf.getvalue()
                    obj["_captured"] = captured
                    obj["_bounds"] = tuple(v + chat_box[k%2] for k, v in enumerate(rect))
                    obj["_screen_pos"] = [chat_box[0]+(rect[0]+rect[2])//2, chat_box[1]+(rect[1]+rect[3])//2]
        quote = m.get("quote") or {}
        if quote.get("has_quote") and re.search(r"图片|照片|截图|缩略图|image", quote.get("quoted_content") or "", re.I):
            # Only pixels from the verified chat crop are trusted. Never persist a
            # quote thumbnail as a new photo, even if OCR put its box on the image.
            box = quote.get("box_2d") or (ref_img or {}).get("box_2d")
            if box:
                y, x, b, r = box
                cw, ch = chat_img.size
                rect = (int(cw*x/1000), int(ch*y/1000), int(cw*r/1000), int(ch*b/1000))
                if all(18 <= rect[k+2]-rect[k] <= 112 for k in (0, 1)):
                    quote["_thumbnail"] = png(chat_img.crop(rect))
            if ref_img:
                ref_img.update(has_image=False, is_thumbnail=True)
        if ref_img and ref_img.get("has_image") and ref_img.get("box_2d"):
            box = ref_img["box_2d"]
            if isinstance(box, list) and len(box) == 4:
                try:
                    ymin, xmin, ymax, xmax = box
                    cw, ch = chat_img.size
                    raw_w = int(xmax * cw / 1000) - int(xmin * cw / 1000)
                    raw_h = int(ymax * ch / 1000) - int(ymin * ch / 1000)
                    if usable(raw_w, raw_h):
                        # 向外留出 5px 安全边距，防止视觉模型 box_2d 偏紧裁掉截图右侧边缘数字或顶栏标题
                        crop_box = (
                            max(0, int(xmin * cw / 1000) - 4),
                            max(0, int(ymin * ch / 1000) - 4),
                            min(cw, int(xmax * cw / 1000) + 6),
                            min(ch, int(ymax * ch / 1000) + 4),
                        )
                        ref_img["_crop_box"] = list(crop_box)
                        if xmin >= 380 and xmax >= 820 and not is_explicit_bot_invocation(m.get("content", "")):
                            # 紧贴右侧自身头像发出的大图/走势图气泡，强制归属 bot 防止回声误认为群友发图
                            m["is_incoming"] = False
                            m["sender"] = "bot"
                        if chat_box:
                            screen_cx = chat_box[0] + int(((xmin + xmax) / 2) * (chat_box[2] - chat_box[0]) / 1000)
                            screen_cy = chat_box[1] + int(((ymin + ymax) / 2) * (chat_box[3] - chat_box[1]) / 1000)
                            ref_img["_screen_pos"] = [screen_cx, screen_cy]
                    else:
                        # 排除小图标，保留窄长截图，判定为引用气泡右侧微缩图、小头像或小表情，严禁作为独立大图
                        ref_img["has_image"] = False
                        ref_img["is_thumbnail"] = True
                except Exception as ce:
                    log_msg(f"计算图片坐标失败: {ce}")

        file_att = m.get("file_attachment")
        if video:
            art_card["_video"] = True
            art_card["title"] = art_card.get("title") or m["content"][:180] or "视频号预览"
            if ref_img:
                ref_img["has_image"] = False
        if file_att and file_att.get("has_file"):
            fn = file_att.get("file_name", "").strip()
            fn_ext = os.path.splitext(fn)[1].lower()
            # 微信分享图文卡片常被 OCR 误标为无扩展名文件（如 'Astra6.2初体验'），严格校验合法文件扩展名且非文章卡片
            if bool(art_card.get("is_card")) or not re.fullmatch(r'\.[a-z0-9]{1,8}', fn_ext):
                file_att["has_file"] = False
                file_att["file_name"] = ""
            else:
                if not m.get("content") or m.get("content").strip() == "":
                    m["content"] = f"[发送文件: {fn}]" if fn else "[发送文件]"
                box = file_att.get("box_2d")
                if isinstance(box, list) and len(box) == 4 and chat_box:
                    try:
                        ymin, xmin, ymax, xmax = box
                        screen_cx = chat_box[0] + int(((xmin + xmax) / 2) * (chat_box[2] - chat_box[0]) / 1000)
                        screen_cy = chat_box[1] + int(((ymin + ymax) / 2) * (chat_box[3] - chat_box[1]) / 1000)
                        file_att["_screen_pos"] = [screen_cx, screen_cy]
                    except Exception as ce:
                        log_msg(f"计算文件卡片坐标失败: {ce}")
    return msgs
