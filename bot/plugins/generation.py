"""Image request intent, short-lived owner-scoped references and per-stage telemetry."""
import os
from pathlib import Path
import re
import time

from core.metrics import monitor
from .runtime import current_chat, current_task, private_dir, reference_photo

RESEND = re.compile(r"^(?:请|麻烦|帮我)*(?:重发|再发|重新发|再传)(?:一下|一次|一遍|给我)?(?:刚[刚才]|上次|上一张|之前|那张|这张|你|生成|画|的|张|一|个|原|图|片|照片|来|吧|下|遍|发|我|给|\s)*[。！!]*$")
REGENERATE = re.compile(r"^(?:请|帮我|麻烦)*(?:重新生成|重新画|重新生图|再生成|再画|再来|重画)(?:一下|一[张幅个次]|张|幅)?")
REMIX = re.compile(r"重制(?:一下)?(?:这|那|图|照片)|垫图|(?:参考|仿照|按照|照着|基于|根据|用)(?:一下)?(?:我发的|刚才的|上面[的这张]*|这张|那张|上一张|原)(?:图片?|照片|图像|画)|(?:参考图|原图|这张图|这张照片).{0,10}(?:重绘|重画|再画|生成|画一)")
EDIT = re.compile(r"改图|修图|局部修改|(?:改|修|修改|调整)(?:一下|下)?(?:这张|上一张|照片|图片|原图)|(?:把|将)?.{0,12}(?:背景|颜色|衣服|头发|发型|人物|表情|姿势|画面|图中|图里|图上|照片里|上一张|这张图|刚才的图).{0,18}(?:改|换|变|去掉|删除|加上|调整|亮|暗|浅|深|大一点|小一点)|^(?:请|再|帮我)*(?:把|将).{1,20}(?:换成|改成|变成|去掉|移除|加上)|^(?:再|稍微)?(?:亮|暗|浅|深|大|小|清晰|自然|真实|好看|可爱)(?:一?点|一些)")
FOLLOWUP = re.compile(r"^(?:再|请|帮我|麻烦)*(?:改一下|修改一下|改成|换成|换个背景|换个颜色|调亮|调暗|保留原|把它|给它)")
NEW = re.compile(r"^(?:请|帮我)*(?:画|生成|来一张|创作|制作|做一张)")
NO_REF = re.compile(r"不要(?:用|参考)(?:上|原|图)|不用(?:上|原|参考)|从头画|纯文生图")
BOT_QUOTE = {"bot", "aibot", "albot", "微信小号", "我们自己"}


def owner():
    target = (current_task() or {}).get("target", {})
    sender = (target.get("sender") or "").strip()
    clean = re.sub(r"\(.*?\)|\s+", "", sender).lower()
    if not clean or clean.startswith("未知") or clean in {"群友", "群成员", "匿名", "unknown", "user", "对方"}:
        return "", ""
    return current_chat(), sender


def latest():
    if monitor.store:
        try:
            return monitor.store.last_generated(*owner())
        except Exception:
            monitor.failures += 1


def saved_path(row):
    if not row or not re.fullmatch(r"wechat_ai_gen_[a-f0-9]{24}\.png", row["filename"]):
        return None
    folder = Path(private_dir())
    path = folder / row["filename"]
    if not folder.is_symlink() and not path.is_symlink() and path.is_file() and path.resolve().parent == folder.resolve():
        return str(path)


def intent(text, requested=False):
    if RESEND.fullmatch(text) and re.search("图|照片|张", text):
        return "resend"
    if NO_REF.search(text):
        return "new"
    if REMIX.search(text):
        return "remix"
    if REGENERATE.match(text):
        return "regenerate"
    if NEW.match(text) and not re.search("图里|图中|上一张|这张图|这张照片|原图", text):
        return "new"
    if EDIT.search(text) or (FOLLOWUP.match(text) and (reference_photo() or latest())):
        return "edit"
    return "remix" if requested else "new"


def direct(text):
    """Only intercept unambiguous drawing commands, never general discussion of an image."""
    if not text or re.search("怎么|如何|为什么|能否|提取|识别|分析|总结|翻译|代码|报错|[?？]", text):
        return False
    mode = intent(text)
    if mode == "resend":
        return True
    if mode == "regenerate":
        return bool(re.search("画|生图|张|幅|图片", text) or (REGENERATE.fullmatch(text) and latest()))
    if mode == "remix":
        return bool(re.search("画|重制|重绘|生成|垫图|做一张|改成|变成", text))
    if mode == "edit":
        if re.search("图片?|照片|重绘", text):
            return True
        visual = re.search("背景|颜色|衣服|头发|发型|人物|表情|姿势|画面|上一张|海报|头像|风格|调亮|调暗|水印|滤镜|构图|换装|水彩|卡通|动漫|写实", text)
        brief = re.fullmatch(r"(?:再|请|帮我|稍微)*(?:改一下|修改一下|亮|暗|浅|深|大|小|清晰|自然|真实|好看|可爱)(?:一?点|一些)?[吧。！!]*", text)
        return bool((visual or brief) and (reference_photo() or latest()))
    return False


def resolve(mode, text, prompt, ratio, explicit_path=None):
    """Never use a model-supplied path or an unrelated group member's latest image."""
    if mode == "new":
        return prompt, ratio, None
    target = (current_task() or {}).get("target", {})
    image = target.get("image") or {}
    quote = target.get("quote") or {}
    quoted = bool(quote.get("has_quote"))
    bot_quote = quoted and (quote.get("quoted_sender") or "").lower() in BOT_QUOTE
    previous = latest() if not quoted or bot_quote else None
    if mode == "regenerate":
        new_prompt = REGENERATE.sub("", text).strip(" ：:，,。.！!").strip()
        if new_prompt in ("", "图", "图片", "吧", "试试", "看看"):
            return (previous["prompt"], previous["ratio"], None) if previous else ("", ratio, None)
        return new_prompt, ratio, None
    if mode == "resend":
        return prompt, ratio, saved_path(previous)
    path = reference_photo() if current_task() else explicit_path
    if (image.get("has_image") or image.get("_preview")) and not path:
        return prompt, ratio, None
    if not quoted and previous and not re.search("第[一二三四1-4]张|我发的|我上传", text):
        if not image.get("ambiguous") or "上一张" in text:
            prefer_output = re.search("你(?:刚才|刚刚|刚)?(?:画|生成)|上一张生成", text)
            if prefer_output or not path or (image.get("ts") or time.time()) < previous["ts"]:
                path = saved_path(previous)
    elif bot_quote and not path:
        path = saved_path(previous)
    if not path or not os.path.isfile(path) or os.path.islink(path):
        return prompt, ratio, None
    if ratio == "1:1" and not re.search("方形|1:1|正方", text):
        from PIL import Image
        with Image.open(path) as im:
            ratio = "16:9" if im.width > 1.22*im.height else "9:16" if im.height > 1.22*im.width else ratio
    return prompt, ratio, path


def update(job, **changes):
    job.update(changes)
    if monitor.store:
        try:
            job["id"] = monitor.store.save_job(job)
        except Exception:
            monitor.failures += 1  # A metrics failure must never repeat or prevent a send.


def start(mode, model):
    task = current_task()
    existing = (task or {}).get("image_job")
    chat, sender = owner()
    job = dict(id=existing["id"] if existing else None, ts=time.time(), mode=mode, model=model,
               generation="running", delivery="skipped", reply="skipped", reason="", reply_reason="",
               attempts=0, send_attempts=0, chat=chat, sender=sender, filename="", prompt="", ratio="")
    if task:
        task["image_job"] = job
    update(job)
    return job


BEFORE_PASTE = {"clipboard", "desktop unavailable"}
BLOCKED = BEFORE_PASTE | {"inactive", "no window or payload", "unverified chat", "target changed",
                          "draft", "no sender", "File not found"}


def delivery_result(ok, reason):
    if ok:
        return "confirmed", ""
    if reason in BLOCKED:
        return "failed", reason
    known = {"paste unconfirmed", "paste interrupted", "thumbnail missing", "editor not cleared",
             "chat changed after enter", "outgoing missing"}
    return "uncertain", reason if reason in known else "unconfirmed"
