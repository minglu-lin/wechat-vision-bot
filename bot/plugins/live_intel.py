#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Zero-Quota Live Vertical Intelligence Plugin (`query_live_intel`).

Directly queries authoritative, structured public feeds without consuming any
Serper or paid search API credits, with SSRF-safe fetching and SQLite TTL caching:
1. cls_telegraph : 财联社 7x24 全球实时财经电报流 (A股/港美股/宏观突发快讯)
2. polymarket    : Polymarket 全球预测市场实时事件概率与赔率
3. github        : GitHub 开源仓库检索或指定 owner/repo 实时指标详情
4. arxiv         : arXiv 最新学术论文检索与摘要 + PDF 直达链接
5. wikipedia     : 中/英双语维基百科权威词条正文提取
6. hackernews    : Hacker News 全球科技社区实时热榜与技术讨论检索
"""

from datetime import datetime, timedelta, timezone
import json
import re
import urllib.parse
import xml.etree.ElementTree as ET

from core.metrics import monitor
from .base import BasePlugin, safe_http_get_bytes

TZ_BJ = timezone(timedelta(hours=8))
SOURCES = ("cls_telegraph", "polymarket", "github", "arxiv", "wikipedia", "hackernews")


def _cache_get(key: str, ttl: int):
    store = getattr(monitor, "store", None)
    return store.cache_get(key, ttl=ttl) if store is not None and hasattr(store, "cache_get") else None


def _cache_put(key: str, value) -> None:
    store = getattr(monitor, "store", None)
    if store is not None and hasattr(store, "cache_put"):
        store.cache_put(key, "live_intel", value)


class LiveIntelPlugin(BasePlugin):
    name = "query_live_intel"
    description = (
        "零额度垂直实时情报直连工具：直接读取权威结构化实时源（速度快、信息密度高、不消耗通用搜索配额）："
        "cls_telegraph(财联社7x24实时财经/A股/港美股快讯电报)、polymarket(Polymarket预测市场实时事件概率与赔率)、"
        "github(GitHub开源项目搜索或 owner/repo 仓库详情)、arxiv(arXiv学术论文精准检索与PDF链接)、"
        "wikipedia(中/英维基百科词条权威长正文)、hackernews(Hacker News科技社区热榜或检索)。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "source": {
                "type": "string",
                "enum": list(SOURCES),
                "description": "目标垂直情报源类型",
            },
            "query": {
                "type": "string",
                "description": "检索关键词、主题、仓库名(owner/repo)、arXiv编号或维基词条名（查最新全量快讯/热榜时可留空）",
            },
            "limit": {
                "type": "integer",
                "description": "返回条目数量上限（1~12，默认 6）",
            },
        },
        "required": ["source"],
    }

    def execute(self, source: str = "", query: str = "", limit: int = 6, **kwargs) -> dict:
        src = str(source or "").strip().lower()
        if src not in SOURCES:
            return {"error": f"不支持的 source '{source}'，可选值: {', '.join(SOURCES)}"}
        q = str(query or "").strip()
        try:
            lim = max(1, min(12, int(limit or 6)))
        except (TypeError, ValueError):
            lim = 6

        ttl = 180 if src in ("cls_telegraph", "polymarket") else 1200
        cache_key = f"intel:{src}:{q.lower()}:{lim}"
        cached = _cache_get(cache_key, ttl=ttl)
        if isinstance(cached, dict) and not cached.get("error"):
            return dict(cached, cached=True)

        dispatch = {
            "cls_telegraph": self._fetch_cls_telegraph,
            "polymarket": self._fetch_polymarket,
            "github": self._fetch_github,
            "arxiv": self._fetch_arxiv,
            "wikipedia": self._fetch_wikipedia,
            "hackernews": self._fetch_hackernews,
        }
        try:
            result = dispatch[src](q, lim)
        except Exception as exc:
            return {"source": src, "query": q, "error": f"获取 {src} 实时数据失败: {exc}"}

        if isinstance(result, dict) and not result.get("error") and result.get("items"):
            _cache_put(cache_key, result)
        return result

    @staticmethod
    def _fetch_cls_telegraph(query: str, limit: int) -> dict:
        raw, _, _ = safe_http_get_bytes("https://m.cls.cn/telegraph", timeout=7, max_bytes=1_800_000)
        html = raw.decode("utf-8", errors="replace")
        tag = (
            re.search(r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>\s*', html, re.I)
            or re.search(r"<script[^>]*>\s*(?:window\.)?__NEXT_DATA__\s*=\s*", html, re.I)
        )
        if not tag:
            return {"source": "cls_telegraph", "error": "未能解析财联社电报页面结构"}
        data, _ = json.JSONDecoder().raw_decode(html, tag.end())
        roll = ((data.get("props") or {}).get("initialState") or {}).get("roll_data") or []
        if not isinstance(roll, list):
            return {"source": "cls_telegraph", "error": "财联社电报列表为空"}

        tokens = [t.lower() for t in re.split(r"[\s,，/]+", query) if t.strip()]
        matched = []
        latest_all = []
        for row in roll[:80]:
            if not isinstance(row, dict):
                continue
            title = str(row.get("title") or "").strip()
            content = str(row.get("content") or row.get("brief") or "").strip()
            if not title and not content:
                continue
            ctime = int(row.get("ctime") or 0)
            ts_str = datetime.fromtimestamp(ctime, TZ_BJ).strftime("%Y-%m-%d %H:%M") if ctime > 0 else ""
            ident = str(row.get("id") or "").strip()
            item = {
                "time": ts_str,
                "title": title,
                "content": content[:420],
                "level": str(row.get("level") or ""),
                "url": f"https://m.cls.cn/detail/{ident}" if ident.isdigit() else "https://m.cls.cn/telegraph",
            }
            if len(latest_all) < limit:
                latest_all.append(item)
            if tokens:
                hay = f"{title} {content}".lower()
                if any(tok in hay for tok in tokens):
                    matched.append(item)
                    if len(matched) >= limit:
                        break

        chosen = matched if tokens else latest_all
        note = ""
        if tokens and not chosen:
            chosen = latest_all[: min(4, limit)]
            note = f"最近 80 条实时电报中未直接命中关键词 '{query}'，已返回最新滚动快讯供参考。"
        return {
            "source": "cls_telegraph",
            "query": query,
            "count": len(chosen),
            "note": note,
            "items": chosen,
        }

    @staticmethod
    def _parse_poly_markets(event_obj: dict) -> list:
        outcomes_out = []
        for m in (event_obj.get("markets") or [])[:6]:
            if not isinstance(m, dict):
                continue
            q_label = str(m.get("groupItemTitle") or m.get("question") or "").strip()
            raw_outcomes = m.get("outcomes")
            raw_prices = m.get("outcomePrices")
            try:
                names = json.loads(raw_outcomes) if isinstance(raw_outcomes, str) else (raw_outcomes or [])
                prices = json.loads(raw_prices) if isinstance(raw_prices, str) else (raw_prices or [])
            except Exception:
                names, prices = [], []
            pairs = []
            for n, p in zip(names, prices):
                try:
                    pct = round(float(p) * 100, 1)
                    pairs.append(f"{n}: {pct}%")
                except (TypeError, ValueError):
                    continue
            if pairs:
                outcomes_out.append(f"{q_label} ({', '.join(pairs)})" if q_label else ", ".join(pairs))
        return outcomes_out

    @classmethod
    def _fetch_polymarket(cls, query: str, limit: int) -> dict:
        if query:
            url = f"https://gamma-api.polymarket.com/public-search?q={urllib.parse.quote(query)}&events_status=active"
            raw, _, _ = safe_http_get_bytes(url, headers={"Accept": "application/json"}, timeout=8, max_bytes=1_500_000)
            payload = json.loads(raw.decode("utf-8", errors="replace"))
            events = payload.get("events") if isinstance(payload, dict) else payload
        else:
            url = f"https://gamma-api.polymarket.com/events?active=true&closed=false&order=volume24hr&ascending=false&limit={max(limit, 8)}"
            raw, _, _ = safe_http_get_bytes(url, headers={"Accept": "application/json"}, timeout=8, max_bytes=1_500_000)
            events = json.loads(raw.decode("utf-8", errors="replace"))

        items = []
        for ev in (events if isinstance(events, list) else [])[:limit]:
            if not isinstance(ev, dict):
                continue
            slug = str(ev.get("slug") or "").strip()
            vol = ev.get("volume")
            try:
                vol_str = f"${float(vol):,.0f}" if vol is not None else ""
            except (TypeError, ValueError):
                vol_str = str(vol or "")
            items.append({
                "title": str(ev.get("title") or "").strip(),
                "volume": vol_str,
                "end_date": str(ev.get("endDate") or "")[:10],
                "probabilities": cls._parse_poly_markets(ev),
                "event_slug": slug,
            })
        return {
            "source": "polymarket",
            "query": query,
            "count": len(items),
            "wechat_safety_hint": "微信防吞提醒：请仅播报事件名称、成交量与各选项隐含概率百分比，切勿在回复中附带 polymarket.com 原始链接，也不要使用‘盘口/押注/下注/赔率/赌盘/博彩’字样（改用‘预测市场/隐含概率/市场定价’）。",
            "items": items,
        }

    @staticmethod
    def _fetch_github(query: str, limit: int) -> dict:
        hdrs = {"Accept": "application/vnd.github+json"}
        q = query.strip().strip("/")
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", q):
            raw, _, _ = safe_http_get_bytes(f"https://api.github.com/repos/{q}", headers=hdrs, timeout=7, max_bytes=512_000)
            repo = json.loads(raw.decode("utf-8", errors="replace"))
            item = {
                "full_name": repo.get("full_name", q),
                "description": repo.get("description") or "",
                "stars": repo.get("stargazers_count", 0),
                "forks": repo.get("forks_count", 0),
                "open_issues": repo.get("open_issues_count", 0),
                "language": repo.get("language") or "",
                "license": (repo.get("license") or {}).get("spdx_id") or "",
                "updated_at": str(repo.get("pushed_at") or repo.get("updated_at") or "")[:10],
                "url": repo.get("html_url") or f"https://github.com/{q}",
            }
            return {"source": "github", "query": q, "count": 1, "items": [item]}

        search_q = q or "stars:>5000 pushed:>2026-01-01"
        url = f"https://api.github.com/search/repositories?q={urllib.parse.quote(search_q)}&sort=stars&order=desc&per_page={limit}"
        raw, _, _ = safe_http_get_bytes(url, headers=hdrs, timeout=8, max_bytes=1_000_000)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        items = []
        for repo in (data.get("items") or [])[:limit]:
            if not isinstance(repo, dict):
                continue
            items.append({
                "full_name": repo.get("full_name", ""),
                "description": str(repo.get("description") or "")[:240],
                "stars": repo.get("stargazers_count", 0),
                "language": repo.get("language") or "",
                "updated_at": str(repo.get("pushed_at") or repo.get("updated_at") or "")[:10],
                "url": repo.get("html_url", ""),
            })
        return {"source": "github", "query": search_q, "count": len(items), "items": items}

    @staticmethod
    def _fetch_arxiv(query: str, limit: int) -> dict:
        if not query:
            return {"source": "arxiv", "error": "查询 arXiv 需提供论文关键词、标题或编号（如 2501.12345）"}
        id_m = re.fullmatch(r"(?:arxiv:)?(\d{4}\.\d{4,5}(?:v\d+)?)", query.strip(), re.I)
        if id_m:
            url = f"https://export.arxiv.org/api/query?id_list={urllib.parse.quote(id_m.group(1))}"
        else:
            url = f"https://export.arxiv.org/api/query?search_query=all:{urllib.parse.quote(query)}&sortBy=relevance&max_results={min(limit, 8)}"
        raw, _, _ = safe_http_get_bytes(url, timeout=9, max_bytes=1_000_000)
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))
        ns = {"a": "http://www.w3.org/2005/Atom"}
        items = []
        for entry in root.findall("a:entry", ns)[:limit]:
            title = re.sub(r"\s+", " ", (entry.findtext("a:title", "", ns) or "")).strip()
            summary = re.sub(r"\s+", " ", (entry.findtext("a:summary", "", ns) or "")).strip()
            pub = (entry.findtext("a:published", "", ns) or "")[:10]
            abs_url = (entry.findtext("a:id", "", ns) or "").strip()
            pdf_url = ""
            for link in entry.findall("a:link", ns):
                if link.attrib.get("title") == "pdf" or link.attrib.get("type") == "application/pdf":
                    pdf_url = link.attrib.get("href", "")
                    break
            if not pdf_url and "/abs/" in abs_url:
                pdf_url = abs_url.replace("/abs/", "/pdf/") + ".pdf"
            authors = [
                (au.findtext("a:name", "", ns) or "").strip()
                for au in entry.findall("a:author", ns)[:5]
            ]
            if title:
                items.append({
                    "title": title,
                    "authors": [a for a in authors if a],
                    "published": pub,
                    "summary": summary[:700],
                    "url": abs_url,
                    "pdf_url": pdf_url,
                })
        return {"source": "arxiv", "query": query, "count": len(items), "items": items}

    @staticmethod
    def _fetch_wikipedia(query: str, limit: int) -> dict:
        if not query:
            return {"source": "wikipedia", "error": "请提供要查询的维基百科词条或关键词"}
        host = "zh.wikipedia.org" if re.search(r"[\u4e00-\u9fa5]", query) else "en.wikipedia.org"
        search_url = (
            f"https://{host}/w/api.php?action=query&list=search"
            f"&srsearch={urllib.parse.quote(query)}&srlimit={min(limit, 3)}&utf8=1&format=json"
        )
        raw, _, _ = safe_http_get_bytes(search_url, timeout=6, max_bytes=512_000)
        s_data = json.loads(raw.decode("utf-8", errors="replace"))
        hits = ((s_data.get("query") or {}).get("search")) or []
        if not hits:
            return {"source": "wikipedia", "query": query, "count": 0, "items": []}

        top_title = str(hits[0].get("title") or "").strip()
        ext_url = (
            f"https://{host}/w/api.php?action=query&prop=extracts&explaintext=1"
            f"&exchars=4200&redirects=1&titles={urllib.parse.quote(top_title)}&utf8=1&format=json"
        )
        ext_raw, _, _ = safe_http_get_bytes(ext_url, timeout=6, max_bytes=600_000)
        ext_data = json.loads(ext_raw.decode("utf-8", errors="replace"))
        pages = ((ext_data.get("query") or {}).get("pages")) or {}
        items = []
        for page in pages.values():
            if not isinstance(page, dict) or "missing" in page:
                continue
            p_title = str(page.get("title") or top_title).strip()
            extract = str(page.get("extract") or "").strip()
            if extract:
                items.append({
                    "title": p_title,
                    "content": extract[:4200],
                    "url": f"https://{host}/wiki/{urllib.parse.quote(p_title.replace(' ', '_'))}",
                })
        return {"source": "wikipedia", "query": query, "count": len(items), "items": items}

    @staticmethod
    def _fetch_hackernews(query: str, limit: int) -> dict:
        if query:
            url = f"https://hn.algolia.com/api/v1/search?query={urllib.parse.quote(query)}&tags=story&hitsPerPage={limit}"
        else:
            url = f"https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage={limit}"
        raw, _, _ = safe_http_get_bytes(url, headers={"Accept": "application/json"}, timeout=7, max_bytes=600_000)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        items = []
        for hit in (data.get("hits") or [])[:limit]:
            if not isinstance(hit, dict):
                continue
            oid = str(hit.get("objectID") or "").strip()
            items.append({
                "title": str(hit.get("title") or "").strip(),
                "points": hit.get("points", 0),
                "comments": hit.get("num_comments", 0),
                "date": str(hit.get("created_at") or "")[:10],
                "url": hit.get("url") or (f"https://news.ycombinator.com/item?id={oid}" if oid else ""),
                "hn_url": f"https://news.ycombinator.com/item?id={oid}" if oid else "",
            })
        return {"source": "hackernews", "query": query, "count": len(items), "items": items}
