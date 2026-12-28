"""Public articles. Keep original text, excerpts and secondary reports distinct."""
from difflib import SequenceMatcher
from html import unescape
from html.parser import HTMLParser
import io
from itertools import islice
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlsplit

from plugins import base
from plugins.runtime import remaining_timeout

MP = "mp.weixin.qq.com"
LABELS = dict(full="正文已完整提取", partial="仅部分正文", blocked="原文访问受限", title="仅标题",
              search="仅搜索摘要", empty="正文为空", failed="读取失败", images="仅配图", mismatch="原文身份未核实")
_DOC_NOUN = r"(?:论文|文件|文档|附件|表格|研报|合同|代码|\s*(?:pdf|docx?|xlsx?|xls|csv|pptx?)\b)"
FOLLOW = re.compile(
    rf"(?:这篇|这两篇|上篇|上一篇|上面那篇|前两篇)(?!{_DOC_NOUN})"
    r"|刚才.{0,3}(?:文章|链接)|继续.{0,5}(?:读|分析|总结|解读)|文中|原文|第.{1,4}[段章节]|文章里|这条链接|公众号",
    re.I,
)
COMPARE = re.compile(r"两篇|多篇|对比|比较|区别|异同")
FILE_TERMS = re.compile(r"论文|附件|文件|文档|表格|研报|合同|\b(?:pdf|excel|word|xlsx|xls|docx|csv|ppt|pptx)\b", re.I)
WEB_TERMS = re.compile(r"公众号|推文|网页|网站|链接|网址|文章卡片")


def is_file_query(text):
    s = str(text or "")
    return bool(FILE_TERMS.search(s) and not WEB_TERMS.search(s) and not urls(s))


def valid_url(url):
    try:
        p = urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            return False
        if p.hostname != MP:
            return p.hostname != "box.lmlu.de"
        if p.path in ("/s", "/s/"):
            qs = parse_qs(p.query)
            return "__biz" in qs and bool({"mid", "sn"} & qs.keys())
        return bool(re.fullmatch(r"/s/[A-Za-z0-9_-]{8,128}/?", p.path)) and not p.path.endswith("/undefined")
    except (ValueError, TypeError):
        return False


def urls(text):
    out = []
    for value in re.findall(r"""https?://[^\s<>"'，。；、！？【】《》“”）\]]+""", unescape(text or "")):
        value = value.rstrip(".,;!?:)").split("#", 1)[0]
        if len(value) <= 2500 and valid_url(value) and value not in out:
            out.append(value)
    return out


def _normal(text):
    return re.sub(r"[\W_]+", "", str(text or "").lower())


def matches(card, page):
    title, actual = (_normal(v.get("title")) for v in (card, page))
    source, author = _normal(card.get("source")), _normal(page.get("author"))
    if source and author and source != author:
        return False
    numbers = re.findall(r"\d+", title)
    if numbers and numbers != re.findall(r"\d+", actual) and not actual.startswith(title):
        return False
    return bool(title and actual and (title == actual or (len(title) >= 8 and
                (actual.startswith(title) or SequenceMatcher(None, title[:180], actual[:180]).ratio() >= .9))))


def publisher_url(url):
    """Only public 财联社 detail pages, never a publisher-wide search or redirect."""
    p = urlsplit(url)
    if (p.hostname in ("www.cls.cn", "m.cls.cn", "cls.cn") and p.scheme in ("http", "https")
            and not p.username and not p.password and re.fullmatch(r"/detail/\d{4,12}/?", p.path)):
        return "https://m.cls.cn"+p.path.rstrip("/")
    return ""


def official_page(card, url):
    publisher = _normal(card.get("source"))
    mobile = publisher_url(url) if publisher == "财联社" else ""
    if not mobile and urlsplit(url).hostname != MP:
        return None
    page = fetch(mobile or url, timeout=5)
    if not page.get("success") or (card.get("date") and card["date"] != page.get("date")):
        return None
    if mobile:
        if (publisher_url(page.get("url", "")) != mobile or not page.get("publisher_body")
                or _normal(page.get("title")) != _normal(card["title"])):
            return None
        page.update(source="publisher", author="财联社")
    else:
        if not matches(card, page) or (publisher and not page.get("author")):
            return None
        page.update(source="verified_search")
    return page


def latest_bulletin(card):
    """Resolve recent unindexed bulletins from the public feed, without sending chat text."""
    title = _normal(card.get("title"))
    if card.get("source") != "财联社" or len(title) < 8:
        return None
    feed = "https://m.cls.cn/telegraph"
    try:
        raw, mime, final = base.safe_http_get_bytes(feed, timeout=remaining_timeout(6), max_bytes=1500000)
        if final != feed or not mime.startswith("text/html"):
            return None
        html = raw.decode("utf-8")
        tag = re.search(r"<script[^>]*>\s*(?:window\.)?__NEXT_DATA__\s*=\s*", html)
        if not tag:
            return None
        data, _ = json.JSONDecoder().raw_decode(html, tag.end())
        items = data["props"]["initialState"]["roll_data"]
        if not isinstance(items, list):
            return None
        candidates = {str(r["id"]): r for r in items[:100] if isinstance(r, dict) and
                      _normal(r.get("title")) == title and re.fullmatch(r"[0-9]{4,12}", str(r.get("id", "")))}
        if len(candidates) != 1:
            return None
        ident, row = next(iter(candidates.items()))
        date = str(datetime.fromtimestamp(int(row["ctime"]), timezone(timedelta(hours=8))).date())
        if card.get("date") and card["date"] != date:
            return None
        url = "https://m.cls.cn/detail/"+ident
        page = official_page(card, url)
        if page:
            page["date"] = page.get("date") or date
            return page
        # The feed text can be shorter than the detail page. Never label it as full.
        content = row.get("content")
        heading = re.match(r"【(.+?)】", content) if isinstance(content, str) else None
        if heading and _normal(heading[1]) == title and content[heading.end():].strip():
            return dict(status="partial", source="publisher", success=True, title=row["title"], date=date,
                        author="财联社", body=content[:5000], url=url, pictures=[], images=[], image_count=0)
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None


def from_text(text):
    m = re.search(r"\[分享文章卡片:\s*《(.*?)》(?: 来源: (.*?))?(?: 链接: ([^\]]+))?\]", text)
    if m and "视频号" not in (m[2] or ""):
        return dict(title=m[1], source=m[2] or "", url=m[3] or "")
    return {}


def select(question, sender, quote, card, history):
    """Never mix an explicit source with incidental links from the rest of the chat."""
    explicit = urls(question)
    if explicit:
        return [dict(url=u) for u in explicit[:2]]
    if card and (card.get("url") or card.get("title")):
        return [card]
    if quote and quote.get("has_quote"):
        body = quote.get("quoted_content", "")
        quoted = from_text(body)
        if quoted:
            return [quoted]
        if urls(body):
            return [dict(url=u) for u in urls(body)[:2]]
        title = re.search(r"《(.+?)》|🔗\s*(.+)", body)
        if not title:
            return []
        sender = quote.get("quoted_sender", "")
        card = {"title": (title[1] or title[2]).strip()}
    else:
        card = from_text(question)
        title = re.search(r"《([^》]+)》", question)
        if not card and title and re.search("文章|公众号|原文|推文", question):
            card = {"title": title[1]}
    if is_file_query(question) and not card:
        return []
    follow = FOLLOW.search(question) or COMPARE.search(question)
    if not sender or (not card and not follow and question and not re.search(r"总结|解读|分析|看下|看看|锐评|评价", question)):
        return [card] if card else []
    found = []
    for row in reversed(history or []):
        if row.get("is_bot") or row.get("sender") != sender or time.time()-float(row.get("ts") or 0) > (1800 if follow or card else 120):
            continue
        item = from_text(row["content"])
        if card and not matches(card, item):
            continue
        if not item and urls(row["content"]):
            item = dict(url=urls(row["content"])[0])
        if item and item not in found:
            found.append(item)
            if not COMPARE.search(question) or len(found) == 2:
                break
    return list(reversed(found)) or ([card] if card else [])


class ArticleParser(HTMLParser):
    void = set("img meta link br hr input area base col embed param source track wbr".split())
    breaks = set("p section article div h1 h2 h3 h4 li tr blockquote br hr".split())

    def __init__(self, url):
        super().__init__()
        self.url = url
        self.stack = []
        self.data = {k: [] for k in ("title", "author", "date", "body", "main")}
        self.meta = {}
        self.pictures = []
        self.closed = self.has_main = self.publisher_body = False
        self.publisher = bool(publisher_url(url))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        ident = a.get("id")
        region = self.stack[-1][1] if self.stack else "body"
        publisher_main = self.publisher and tag == "div" and a.get("class") == "content" and region == "body"
        if tag == "meta":
            self.meta[a.get("property") or a.get("name")] = a.get("content") or ""
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "iframe", "template") or region == "skip":
            region = "skip"
        elif publisher_main or ident == "js_content" or (tag == "article" and urlsplit(self.url).hostname != MP):
            self.publisher_body |= publisher_main
            region = "main"
            self.has_main = True
        elif ident in ("activity-name", "js_name", "publish_time"):
            region = {"activity-name": "title", "js_name": "author", "publish_time": "date"}[ident]
        elif tag == "title":
            region = "title"
        elif tag == "img" and region in ("main", "body") and len(self.pictures) < 100:
            src = next((a[k] for k in ("data-src", "data-original", "data-actualsrc", "src")
                        if a.get(k) and not a[k].startswith("data:")), "")
            if src and not re.search(r"avatar|logo|icon|qrcode|二维码|广告|banner|spacer|\.svg|\.gif", src+" "+(a.get("alt") or ""), re.I):
                image = urljoin(self.url, src)
                if valid_url(image):
                    self.pictures.append(dict(url=image, region=region, pos=len(self.data[region]),
                                              caption=(a.get("alt") or a.get("title") or "")[:100]))
        if tag in self.breaks and region in self.data:
            self.data[region].append("\n")
        if tag not in self.void:
            if len(self.stack) >= 256:
                raise ValueError("HTML too deeply nested")
            self.stack.append((tag, region, region == "main" and (publisher_main or ident == "js_content" or tag == "article")))

    def handle_endtag(self, tag):
        for i in range(len(self.stack)-1, -1, -1):
            name, region, main = self.stack[i]
            if name == tag:
                del self.stack[i:]
                if main:
                    self.closed = True
                if tag in self.breaks and region in self.data:
                    self.data[region].append("\n")
                if tag in ("th", "td") and region in self.data:
                    self.data[region].append(" | ")
                break

    def handle_data(self, text):
        region = self.stack[-1][1] if self.stack else "body"
        if region in self.data:
            self.data[region].append(text)

    def result(self):
        def field(name, *keys):
            return next((self.meta[k] for k in keys if self.meta.get(k)), "".join(self.data[name])).strip()[:180]
        key = "main" if self.has_main else "body"
        chunks = self.data[key]
        body = "\n".join(" ".join(line.split()) for line in "".join(chunks).splitlines() if line.strip())
        title = field("title", "og:title")
        blocked = re.search(r"环境异常|访问过于频繁|访问受限|完成验证|安全验证|该内容已被|内容已删除|已停止访问|captcha|access denied|验证后继续", title+" "+body[:350], re.I)
        if (blocked and not self.has_main) or "wappoc_appmsgcaptcha" in self.url:
            return dict(status="blocked", success=False, images=[], body="", title="", url=self.url)
        pics = []
        seen = set()
        for p in self.pictures:
            if not self.has_main and urlsplit(self.url).hostname == MP:
                continue
            if p["region"] != key or p["url"] in seen:
                continue
            seen.add(p["url"])
            idx = p["pos"]
            nearby = "".join(chunks[max(idx-5, 0):idx])[-100:]+" / "+"".join(chunks[idx:idx+5])[:100]
            pics.append(dict(url=p["url"], caption=(p["caption"]+" "+nearby).strip(), index=len(pics)+1))
        if not body or (not self.has_main and (len(body) < 120 or urlsplit(self.url).hostname == MP)):
            status = "images" if pics else "title" if title else "empty"
            body = ""
        else:
            status = "full" if self.closed and len(body) <= 80000 and not blocked else "partial"
        return dict(status=status, success=bool(body), title=title, body=body[:80000], publisher_body=self.publisher_body,
                    author=field("author", "og:article:author", "author"), date=field("date", "article:published_time"),
                    url=self.url, pictures=pics[:30], images=[p["url"] for p in pics[:30]], image_count=len(pics))


def extract_pdf_bytes(raw_bytes: bytes, max_pages: int = 40, max_chars: int = 80000) -> tuple:
    """Safely extract title and bounded text from an in-memory PDF byte stream."""
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(raw_bytes), strict=False)
    title = ""
    try:
        meta = reader.metadata
        if meta and getattr(meta, "title", None):
            t_cand = str(meta.title).strip()
            if t_cand and t_cand.lower() not in ("untitled", "none"):
                title = t_cand[:180]
    except Exception:
        pass
    chunks = []
    used = 0
    total_pages = len(reader.pages)
    limit_pages = min(total_pages, max_pages)
    for idx, page in enumerate(islice(reader.pages, limit_pages), 1):
        try:
            txt = (page.extract_text() or "").strip()
        except Exception:
            txt = ""
        if not txt:
            continue
        clean = "\n".join(" ".join(ln.split()) for ln in txt.splitlines() if ln.strip())
        if not clean:
            continue
        if not title and idx == 1:
            first_ln = clean.splitlines()[0].strip()
            if 4 <= len(first_ln) <= 140:
                title = first_ln
        block = f"[第 {idx}/{total_pages} 页]\n{clean}"
        chunks.append(block)
        used += len(block) + 1
        if used >= max_chars:
            break
    body = "\n\n".join(chunks)
    partial = (total_pages > limit_pages) or (len(body) > max_chars)
    return title, body[:max_chars], partial


def fetch(url, timeout=8, max_chars=80000):
    try:
        if not valid_url(url):
            raise ValueError("invalid article URL")
        from .media_extract import extract_video_context, is_video_url
        if is_video_url(url):
            vid = extract_video_context(url)
            if not vid.get("ok") or not vid.get("text"):
                return dict(status="failed", success=False, images=[], body="", title=vid.get("title") or "", url=url)
            v_body = vid["text"][:max_chars]
            return dict(
                status="full" if vid.get("has_transcript") else "partial",
                success=True,
                title=vid.get("title") or "视频详情",
                body=v_body,
                publisher_body=False,
                author=vid.get("author") or "",
                date=vid.get("date") or "",
                url=vid.get("url") or url,
                pictures=[],
                images=[],
                image_count=0,
            )
        url = publisher_url(url) or url
        looks_pdf = bool(re.search(r"\.pdf(?:$|[?#])|/pdf/", url, re.I))
        cap = 12 * 1024 * 1024 if looks_pdf else 4 * 1024 * 1024
        raw, mime, final = base.safe_http_get_bytes(url, headers={"Accept-Language": "zh-CN,zh;q=0.9"},
                                                    timeout=remaining_timeout(timeout), max_bytes=cap)
        mime_low = (mime or "").lower()
        if "application/pdf" in mime_low or raw[:5] == b"%PDF-":
            title, body, partial = extract_pdf_bytes(raw, max_pages=40, max_chars=max_chars)
            if not body:
                return dict(status="empty", success=False, images=[], body="", title=title or "PDF 文档", url=final)
            return dict(status="partial" if partial else "full", success=True, title=title or "PDF 文档",
                        body=body, publisher_body=False, author="", date="", url=final,
                        pictures=[], images=[], image_count=0)
        if not mime_low.startswith(("text/", "application/xhtml")):
            raise ValueError("not HTML")
        if publisher_url(url) and publisher_url(final) != url:
            return dict(status="mismatch", success=False, images=[], body="", title="", url=url)
        if urlsplit(url).hostname == MP and (urlsplit(final).hostname != MP or not valid_url(final)):
            return dict(status="blocked", success=False, images=[], body="", title="", url=url)
        m = re.search(r"charset=[\"']?([-\w]+)", mime, re.I)
        parser = ArticleParser(final)
        html = raw.decode(m[1] if m else "utf-8", "replace")
        parser.feed(html)
        parser.close()
        result = parser.result()
        if urlsplit(final).hostname == MP and not result.get("date"):
            stamp = re.search(r"var\s+ct\s*=\s*[^0-9]{0,3}([0-9]{10})\b", html)
            if stamp:
                result["date"] = str(datetime.fromtimestamp(int(stamp[1]), timezone(timedelta(hours=8))).date())
        if len(result["body"]) > max_chars:
            result.update(status="partial", body=result["body"][:max_chars])
        return result
    except Exception as exc:
        status = "blocked" if getattr(exc, "code", 0) in (401, 403, 429) else "failed"
        return dict(status=status, success=False, images=[], body="", title="", url=url)


def excerpt(body, question, limit):
    if len(body) <= limit:
        return body, False
    sections = [body[i:i+1050] for i in range(0, len(body), 1000)]
    terms = set(re.findall(r"[a-z0-9]{2,}", question.lower()))
    terms.update(question[i:i+2] for i in range(len(question)-1) if question[i:i+2].isalnum())
    rank = sorted(range(len(sections)), key=lambda i: -sum(t in sections[i].lower() for t in terms))
    focus = re.search(r"第(\d+)段", question)
    picked = {0, len(sections)-1}
    if focus and int(focus[1]) > 0:
        picked.add(min(len(sections)-1, len("\n".join(body.splitlines()[:int(focus[1])-1]))//1000))
    for i in rank:
        if len(picked) >= limit//1100:
            break
        picked.add(i)
    return "\n".join("〔片段%d〕%s" % (i+1, sections[i]) for i in sorted(picked))[:limit], True
