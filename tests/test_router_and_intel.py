"""Offline unit tests for 3-stage quota router, Sol->Astra escalation, prompt caching,
online PDF / SPA reading, SQLite web TTL cache, and zero-quota live intelligence feeds."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bot"))

import bot_daemon as bot
from core import articles, vision
from core.metrics import monitor
from core.policy import ASTRA, SOL
from core.router import ESCALATE_TOOL_NAME, TaskRouter
from core.storage import Store
from plugins.live_intel import LiveIntelPlugin
from plugins.network import ReadWebpagePlugin, WebSearchPlugin
from plugins.runtime import _sessions, chat, reply_task


def _make_sample_pdf_bytes(lines):
    """Build a minimal valid single-page PDF in memory without external assets."""
    # Escape PDF literal string parens/backslashes
    ops = ["BT", "/F1 12 Tf", "40 750 Td"]
    for idx, ln in enumerate(lines):
        esc = ln.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if idx > 0:
            ops.append("0 -18 Td")
        ops.append(f"({esc}) Tj")
    ops.append("ET")
    stream_data = "\n".join(ops).encode("latin1", errors="replace")

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>\nendobj\n"
        ),
        f"4 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii") + stream_data + b"\nendstream\nendobj\n",
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(buf.tell())
        buf.write(obj)
    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        buf.write(f"{off:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


class RouterAndIntelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg_path = self.root / "config.json"
        self.cfg = {
            "focus_chat": "Team",
            "auto_reply": True,
            "auto_switch_private": False,
            "adaptive_routing": True,
            "openai_api_keys": ["offline-test-key-alpha", "offline-test-key-beta"],
            "system_prompt": "你是群聊助手 bot。",
        }
        self.cfg_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.store = Store(str(self.root / "cache_test.db"))
        for name, p in (
            ("env", patch.dict(os.environ, CONFIG_PATH=str(self.cfg_path), BOT_BASE_DIR=str(self.root), OPENAI_API_KEY="")),
            ("sessions", patch.dict(_sessions, {}, clear=True)),
            ("store", patch.object(monitor, "store", self.store)),
            ("urllib", patch("urllib.request.urlopen", side_effect=AssertionError("unexpected external HTTP"))),
            ("api", patch("core.metrics.open_model")),
        ):
            target = p.start()
            self.addCleanup(p.stop)
            if name == "api":
                self.api = target
        self.api.side_effect = AssertionError("unexpected outbound HTTP call")

    def test_vision_piggyback_triage_validation(self):
        raw = json.dumps({
            "messages": [
                {
                    "sender": "Alice",
                    "content": "@bot 周一不想上班",
                    "is_incoming": True,
                    "is_mentioned": True,
                    "task_kind": "banter",
                    "difficulty": "low",
                },
                {
                    "sender": "Bob",
                    "content": "@bot 分析一下财报",
                    "is_incoming": True,
                    "is_mentioned": True,
                    "task_kind": "INVALID_ENUM",
                    "difficulty": "HIGH",
                },
            ]
        })
        msgs = vision.decode_messages(raw)
        self.assertEqual(msgs[0]["task_kind"], "banter")
        self.assertEqual(msgs[0]["difficulty"], "low")
        # Invalid enum dropped gracefully without crashing frame; valid case-insensitive enum normalized
        self.assertNotIn("task_kind", msgs[1])
        self.assertEqual(msgs[1]["difficulty"], "high")

    def test_three_tier_router_decisions(self):
        keys_fn = lambda model=None: ["k1", "k2"]

        # L1: Casual banter -> Sol, 0 tools
        r1 = TaskRouter.route("@bot 周一真不想上班啊", cfg=self.cfg, get_keys_fn=keys_fn)
        self.assertEqual((r1["model"], r1["tier"], r1["use_tools"]), (SOL, "L1_BANTER", False))

        # L2: Standard factual/news search -> Sol + tools + escalate skill enabled
        r2 = TaskRouter.route("@bot 今天A股盘中出了什么最新消息？", cfg=self.cfg, get_keys_fn=keys_fn)
        self.assertEqual((r2["model"], r2["tier"], r2["use_tools"], r2["allow_escalate"]),
                         (SOL, "L2_INVESTIGATOR", True, True))
        self.assertEqual(r2["max_tool_rounds"], 3)

        # L3 via Vision OCR piggyback tag (e.g., short deictic prompt "展开推演一下" on complex screenshot/card)
        r3 = TaskRouter.route(
            "@bot 展开推演一下",
            cfg=self.cfg,
            triage_info={"task_kind": "reasoning", "difficulty": "high"},
            get_keys_fn=keys_fn,
        )
        self.assertEqual((r3["model"], r3["tier"], r3["reasoning_effort"], r3["max_tool_rounds"]),
                         (ASTRA, "L3_DEEP", "medium", 4))

        # L3 via code/math pattern
        r4 = TaskRouter.route("@bot 手写一个红黑树插入算法并证明旋转复杂度", cfg=self.cfg, get_keys_fn=keys_fn)
        self.assertEqual((r4["model"], r4["tier"], r4["reasoning_effort"]), (ASTRA, "L3_DEEP", "medium"))

        # Operator override adaptive_routing=False forces Astra even on banter
        r_fixed = TaskRouter.route("hi", cfg=dict(self.cfg, adaptive_routing=False), get_keys_fn=keys_fn)
        self.assertEqual(r_fixed["model"], ASTRA)

    def test_prompt_cache_static_prefix_invariance_and_no_blind_presearch(self):
        hist_a = [{"time": "10:01", "sender": "Alice", "content": "早上好"}]
        hist_b = [
            {"time": "18:45", "sender": "Bob", "content": "今天纳指波动好大"},
            {"time": "18:46", "sender": "Charlie", "content": "确实很猛"},
        ]
        p_a, _ = bot._prompt_for_chat("Alice", "@bot 查下新闻", hist_a, None, None, "固定人设", "2026年12月28日 10:01")
        p_b, _ = bot._prompt_for_chat("Bob", "@bot 怎么看降息？", hist_b, None, None, "固定人设", "2026年12月28日 18:47")
        # At least the first 2,800 characters must be 100% byte-identical so OpenAI Prompt Cache hits!
        self.assertGreater(len(p_a), 3000)
        self.assertEqual(p_a[:2800], p_b[:2800])

        # Lite mode for L1 banter is compact (< 1600 chars) and excludes bulky tool manuals
        p_lite, _ = bot._prompt_for_chat("Alice", "哈哈太逗了", hist_a, None, None, "固定人设", "2026年12月28日 10:02", lite_mode=True)
        self.assertLess(len(p_lite), 1600)
        self.assertNotIn("generate_financial_chart", p_lite)

        # Conceptual "为什么" question must NOT trigger wasteful blind pre-search before calling LLM
        with chat("group:Team"), patch.object(bot, "load_config", return_value=self.cfg), \
             patch.object(bot, "log_msg"), \
             patch.object(bot.plugin_manager, "execute_tool") as exec_tool, \
             patch.object(bot, "_complete_turn", return_value="GIL 是全局解释器锁"):
            ans = bot.generate_reply_with_search("Alice", "@bot 为什么 Python 的 GIL 会限制多线程？", self.cfg, [])
            self.assertIn("GIL", ans)
            exec_tool.assert_not_called()

    def test_sol_to_astra_escalation_and_multi_round_native_tool_loop(self):
        tools = [bot.plugin_manager.plugins["query_live_intel"].to_openai_tool(),
                 bot.plugin_manager.plugins["read_webpage"].to_openai_tool()]

        def resp_json(items):
            return io.BytesIO(json.dumps({
                "output": items,
                "usage": {"input_tokens": 120, "output_tokens": 25},
            }).encode("utf-8"))

        self.api.side_effect = [
            # Round 1 on Sol: calls query_live_intel
            resp_json([{
                "type": "function_call",
                "call_id": "call_r1",
                "name": "query_live_intel",
                "arguments": '{"source":"polymarket","query":"Fed"}',
            }]),
            # Round 2 on Sol: sees complex macro conflict -> invokes escalate_to_astra skill!
            resp_json([{
                "type": "function_call",
                "call_id": "call_esc",
                "name": ESCALATE_TOOL_NAME,
                "arguments": '{"reason":"赔率与点阵图预期背离，需深度宏观推演","focus":"核对降息基点分歧"}',
            }]),
            # Round 3 on Astra: reads primary webpage for confirmation
            resp_json([{
                "type": "function_call",
                "call_id": "call_r3",
                "name": "read_webpage",
                "arguments": '{"url":"https://example.org/fomc","focus_keyword":"rate"}',
            }]),
            # Round 4 on Astra: delivers final plain-text synthesis
            resp_json([{
                "type": "message",
                "content": [{"type": "output_text", "text": "综合预测市场与纪要，不降息概率占优。"}],
            }]),
        ]

        def fake_tool(name, args):
            if name == "query_live_intel":
                return {"source": "polymarket", "count": 1, "items": [{"title": "Fed Cut", "probabilities": ["No: 78%"]}]}
            if name == "read_webpage":
                return {"url": "https://example.org/fomc", "title": "FOMC", "content": "Policy rate held steady."}
            raise AssertionError(f"unexpected tool {name}")

        with reply_task("group:Team", {}), patch.object(bot, "load_config", return_value=self.cfg), \
             patch.object(bot, "log_msg"), \
             patch.object(bot.plugin_manager, "execute_tool", side_effect=fake_tool):
            out = bot._complete_turn(
                "Alice", "美联储下月降息怎么看", None, "系统规则", "Alice: 美联储下月降息怎么看",
                "openai", SOL, tools, "L2 先锋调查员", "low",
                max_tool_rounds=3, allow_escalate=True,
            )

        self.assertIn("不降息概率占优", out)
        payloads = [json.loads(c.args[0].data.decode("utf-8")) for c in self.api.call_args_list]
        self.assertEqual([p["model"] for p in payloads], [SOL, SOL, ASTRA, ASTRA])
        self.assertEqual(payloads[2]["reasoning"]["effort"], "medium")
        # Verify native Responses incremental function_call + function_call_output structure
        input_types_r4 = [item.get("type") or item.get("role") for item in payloads[3]["input"]]
        self.assertIn("function_call", input_types_r4)
        self.assertIn("function_call_output", input_types_r4)
        # Verify tools prefix stayed identical across all 4 requests for Prompt Cache continuity
        self.assertEqual(payloads[0]["tools"], payloads[3]["tools"])

    def test_online_pdf_spa_hydration_and_sqlite_ttl_cache(self):
        pdf_bytes = _make_sample_pdf_bytes([
            "2026 Semiconductor Quarterly Report",
            "HBM4 revenue surged 142 percent year over year.",
        ])
        reader_plugin = ReadWebpagePlugin()

        with patch("plugins.network.safe_http_get_bytes",
                   return_value=(pdf_bytes, "application/pdf", "https://example.org/hbm4.pdf")) as http_get:
            res1 = reader_plugin.execute(url="https://example.org/hbm4.pdf", focus_keyword="HBM4")
            self.assertEqual(res1.get("doc_type"), "pdf")
            self.assertIn("142 percent", res1.get("content", ""))
            self.assertFalse(res1.get("cached", False))

            # Second read hits SQLite 30-min web_cache with 0 network calls!
            res2 = reader_plugin.execute(url="https://example.org/hbm4.pdf", focus_keyword="Semiconductor")
            self.assertTrue(res2.get("cached"))
            self.assertIn("Semiconductor", res2.get("content", ""))
            self.assertEqual(http_get.call_count, 1)

        # Direct group-chat link reader (`articles.fetch`) also supports online PDF links now
        with reply_task("group:Team", {}, 30), \
             patch("plugins.base.safe_http_get_bytes",
                   return_value=(pdf_bytes, "application/pdf", "https://example.org/paper.pdf")):
            art = articles.fetch("https://example.org/paper.pdf")
            self.assertTrue(art["success"])
            self.assertIn("HBM4 revenue", art["body"])

        # Next.js empty DOM shell rescued via __NEXT_DATA__ hydration JSON
        spa_html = (
            '<html><head><title>Astra Pricing</title></head>'
            '<body><div id="__next"></div>'
            '<script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"pageProps":{"article":{"body":"GPT-6.3 Astra official API pricing is $8 input and $40 output per 1M tokens."}}}}'
            '</script></body></html>'
        )
        with patch("plugins.network.safe_http_get_bytes",
                   return_value=(spa_html.encode("utf-8"), "text/html; charset=utf-8", "https://example.org/pricing")):
            spa_res = reader_plugin.execute(url="https://example.org/pricing")
            self.assertEqual(spa_res["title"], "Astra Pricing")
            self.assertIn("$8 input and $40 output", spa_res["content"])

        # WebSearchPlugin SQLite 30-min TTL cache prevents duplicate Serper calls on hot group topics
        search_plugin = WebSearchPlugin()
        fake_hits = [
            {"title": "Official Docs", "snippet": "Detailed specs", "url": "https://example.org/docs"},
            {"title": "Pricing Guide", "snippet": "Prompt cache 50% discount", "url": "https://example.org/pricing"},
        ]
        with patch.object(WebSearchPlugin, "_serper_single_fetch", return_value=fake_hits) as serper:
            s1 = search_plugin.execute(query="OpenAI Responses caching")
            s2 = search_plugin.execute(query="OpenAI Responses caching")
            self.assertEqual(s1["count"], 2)
            self.assertTrue(s2.get("cached"))
            self.assertEqual(serper.call_count, 1)

    def test_zero_quota_live_intel_sources_and_cache(self):
        intel = LiveIntelPlugin()

        # 1. CLS Telegraph
        cls_html = (
            '<html><body><script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"initialState":{"roll_data":['
            '{"id":991234,"ctime":1798450000,"level":"A","title":"央行宣布降准","content":"【央行宣布降准】下调存款准备金率0.5个百分点。"}'
            ']}}}</script></body></html>'
        ).encode("utf-8")
        with patch("plugins.live_intel.safe_http_get_bytes",
                   return_value=(cls_html, "text/html", "https://m.cls.cn/telegraph")) as fetch_cls:
            r_cls1 = intel.execute(source="cls_telegraph", query="降准")
            r_cls2 = intel.execute(source="cls_telegraph", query="降准")
            self.assertEqual(r_cls1["count"], 1)
            self.assertIn("0.5个百分点", r_cls1["items"][0]["content"])
            self.assertTrue(r_cls2.get("cached"))
            self.assertEqual(fetch_cls.call_count, 1)

        # 2. Polymarket probabilities
        poly_json = json.dumps({
            "events": [{
                "title": "Fed Decision in January",
                "slug": "fed-decision-january",
                "volume": 12500000,
                "endDate": "2027-01-29T00:00:00Z",
                "markets": [{
                    "groupItemTitle": "No change",
                    "outcomes": '["Yes", "No"]',
                    "outcomePrices": '["0.825", "0.175"]',
                }],
            }]
        }).encode("utf-8")
        with patch("plugins.live_intel.safe_http_get_bytes",
                   return_value=(poly_json, "application/json", "https://gamma-api.polymarket.com")):
            r_poly = intel.execute(source="polymarket", query="Fed")
            self.assertEqual(r_poly["count"], 1)
            self.assertIn("Yes: 82.5%", r_poly["items"][0]["probabilities"][0])
            self.assertIn("https://polymarket.com/event/fed-decision-january", r_poly["items"][0]["url"])

        # Verify dual-track sensitivity flow: WeChat gets desensitized text + Box gets full untouched original + link!
        raw_swallow_sample = (
            "Polymarket 上，美联储下次议息不降息的隐含概率约 99%；目前盘口押得最多的是加息 25 个基点，约 87.5%。\n"
            "这是实时盘口，不是官方预测。\n"
            "https://polymarket.com/event/fed-decision-in-january-20260729233815502"
        )
        cleaned_msg = bot.clean_bot_reply(raw_swallow_sample)
        is_sens, is_high, reason = bot.detect_reply_sensitivity("看下 Polymarket 概率", raw_swallow_sample, cleaned_msg)
        self.assertTrue(is_sens)
        self.assertFalse(is_high)
        self.assertEqual(reason, "shadowbanned_external_url")
        self.assertNotIn("polymarket.com", cleaned_msg)
        self.assertNotIn("盘口", cleaned_msg)
        self.assertNotIn("押得最多", cleaned_msg)
        self.assertIn("87.5%", cleaned_msg)

        # Verify post_sensitive_reply_to_box works with gate_enabled=false & HTTP 405 fallback to /api/channel/<CODE>/text
        import urllib.error
        box_cfg = dict(
            self.cfg,
            box_sync_sensitive=True,
            box_allowed_groups=["Team"],
            box_base_url="https://box.example.invalid",
            box_channel_code="666",
            box_guest_password="",
        )
        posted_bodies = []

        def fake_urlopen(req, timeout=8):
            u = req.full_url
            if u.endswith("/api/guest/status"):
                return io.BytesIO(b'{"ok":true,"gate_enabled":false}')
            if u.endswith("/share/text/"):
                raise urllib.error.HTTPError(u, 405, "Method Not Allowed", {}, io.BytesIO(b""))
            if "/api/channel/" in u and u.endswith("/text"):
                posted_bodies.append((u, json.loads(req.data.decode("utf-8"))))
                return io.BytesIO(b'{"ok":true,"id":99}')
            raise AssertionError(f"Unexpected URL {u}")

        with chat("group:Team"), patch.object(bot, "_box_cached_token", ""), \
             patch.object(bot, "_box_cached_origin", ""), \
             patch.object(bot, "_box_channel_api_origins", set()), \
             patch("urllib.request.urlopen", side_effect=fake_urlopen):
            link = bot.post_sensitive_reply_to_box("Alice", "看下概率", raw_swallow_sample, box_cfg)
            self.assertIsNotNone(link)
            self.assertTrue(link.startswith("https://box.example.invalid/?code="))
            self.assertNotEqual(link.split("code=")[-1], "666")
            self.assertEqual(len(posted_bodies), 1)
            # Full untouched original URL & wording preserved inside Box note!
            self.assertIn("https://polymarket.com/event/fed-decision-in-january", posted_bodies[0][1]["text"])
            self.assertIn("实时盘口", posted_bodies[0][1]["text"])

        # 3. arXiv Atom XML
        arxiv_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            '<entry><id>http://arxiv.org/abs/2612.00001v1</id>'
            '<published>2026-12-20T00:00:00Z</published>'
            '<title>Efficient Agent Routing</title>'
            '<summary>Zero-overhead routing reduces token cost by 70%.</summary>'
            '<author><name>Alex Chen</name></author>'
            '<link title="pdf" href="http://arxiv.org/pdf/2612.00001v1" type="application/pdf"/>'
            '</entry></feed>'
        ).encode("utf-8")
        with patch("plugins.live_intel.safe_http_get_bytes",
                   return_value=(arxiv_xml, "application/atom+xml", "https://export.arxiv.org")):
            r_ax = intel.execute(source="arxiv", query="2612.00001")
            self.assertEqual(r_ax["count"], 1)
            self.assertEqual(r_ax["items"][0]["title"], "Efficient Agent Routing")
            self.assertIn("/pdf/2612.00001", r_ax["items"][0]["pdf_url"])


if __name__ == "__main__":
    unittest.main()
