"""Chart contracts. Synthetic bars only, no network and no real desktop."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
from plugins.market_chart import FinancialChartPlugin as Chart, MarketChartDataEngine as Engine
from plugins.runtime import reply_task, _sessions
from core.metrics import monitor
from core.storage import Store
import bot_daemon as bot

FIRST = "@Albot 深演智能（02723.HK）绘制一下他的股价图，从ipo后开始"
JAC = "@Albot 画一下江淮汽车今年的股价走势"
FOLLOW = "@Albot 他拆股过了，只画拆股后的"
TICKER = "2723.HK"


def candles(prices, dates=("2026-10-05", "2026-10-06", "2026-10-15", "2026-10-16", "2026-10-20")):
    return [dict(date=d, open=x, close=x, high=x, low=x, volume=100) for d, x in zip(dates, prices)]


def sample():
    return dict(
        symbol=TICKER,
        name="DEEPZERO",
        currency="HKD",
        source="Yahoo Finance",
        bars=candles([72, 70, 52.3, 52.6, 60]),
        listing="2026-10-05",
        splits=[dict(date="2026-10-16", ratio=10.0)],
        adjustment="verified",
    )


class Finance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "config.json"
        self.cfg = dict(auto_reply=True, focus_chat="Team", memory_enabled=False)
        self.path.write_text(json.dumps(self.cfg))
        self.store = Store(str(root / "test.db"))
        self.fetcher = patch.object(Engine, "fetch_yahoo_chart", side_effect=lambda *a, **k: sample())
        for p in (
            patch.dict(os.environ, BOT_BASE_DIR=tmp.name, CONFIG_PATH=str(self.path)),
            patch.dict(_sessions, {}, clear=True),
            patch.object(monitor, "store", self.store),
            self.fetcher,
            patch("plugins.image_tools._IMAGE_SENDER", return_value=(True, "ok")),
        ):
            self.send = p.start()
            self.addCleanup(p.stop)

    def test_draw_trend_without_chart_suffix(self):
        from core.finance import MarketError

        for q, name, period in (
            (JAC, "江淮汽车", "今年"),
            ("@AIbot\u2005画一下600418.SH今年的股价走势", "600418.SH", "今年"),
            ("画一下600418.SS今年的股价走势", "600418.SS", "今年"),
            ("帮我画一下某某科技今年的股价走势", "某某科技", "今年"),
            ("绘制一下比亚迪最近三个月的走势", "比亚迪", "最近三个月"),
            ("画出蔚来今年的股价", "蔚来", "今年"),
            ("生成一张江淮汽车年内K线", "江淮汽车", "年内"),
            ("画一下AAPL今年的走势", "AAPL", "今年"),
        ):
            with self.subTest(q=q):
                self.assertEqual(Chart.extract_chart_intent(q), dict(symbol=name, period=period))
        for q in (
            "江淮汽车今年的股价走势如何", "分析江淮汽车今年的股价走势", "不用画江淮汽车的股价走势",
            "生成一份江淮汽车今年的股价走势分析报告", "帮我生成江淮汽车的股价点评文案",
            "画一张江淮汽车的海报", "画一张600418.SH的宣传海报", "画一下今年的气温走势", "画一辆汽车",
        ):
            self.assertIsNone(Chart.turn_intent(q, "me", [], None, self.cfg), q)
        with self.assertRaises(MarketError):
            Chart.turn_intent("画一下今年的股价走势", "me", [], None, self.cfg)

    def test_jac_real_chart_route_and_source_failure(self):
        def run():
            with reply_task("group:Team", dict(sender="tester", content=JAC)):
                return bot.generate_reply_with_search("tester", JAC, self.cfg, [])

        data = dict(sample(), symbol="600418.SS", name="江淮汽车", currency="CNY", splits=[])
        with patch.object(bot, "load_config", return_value=self.cfg), patch.object(
            bot, "_complete_turn", side_effect=AssertionError("no text model")
        ), patch.object(bot.plugin_manager.plugins["generate_ai_image"], "execute", return_value={}) as art:
            with patch.object(Engine, "fetch_yahoo_chart", return_value=data) as quotes:
                reply = run()
                art.assert_not_called()
                self.assertIn("600418.SS", reply)
                self.assertEqual(quotes.call_args.args[0], "600418.SS")
                self.assertEqual(self.store.chart_stats(24)["sent"], 1)
            with patch.object(Engine, "resolve_and_fetch", return_value={"error": "行情数据不可用"}):
                self.assertIn("未发图", run())
            self.send.assert_called_once()
            art.assert_not_called()

    def test_financial_plot_cannot_be_sent_to_image_model(self):
        manager = bot.plugin_manager
        with patch.object(manager.plugins["generate_ai_image"], "execute", return_value={}) as art:
            for content, prompt in ((JAC, "生成提示卡"), ("请帮忙", "一下江淮汽车今年的股价走势")):
                with reply_task("group:Team", dict(sender="tester", content=content)):
                    result = manager.execute_tool("generate_ai_image", {"prompt": prompt})
                    self.assertIn("行情", result.get("error", ""))
            art.assert_not_called()
            with reply_task("group:Team", dict(sender="tester", content="画一张江淮汽车的海报")):
                manager.execute_tool("generate_ai_image", {"prompt": "江淮汽车的海报"})
                art.assert_called_once()
            with reply_task("group:Team", dict(sender="tester", content="画一堆金币")):
                manager.execute_tool("generate_ai_image", {"prompt": "一堆金币，标价50000元"})
                self.assertEqual(art.call_count, 2)

    def test_parse(self):
        from core.finance import parse_window

        self.assertEqual(Chart.extract_chart_intent(FIRST), dict(symbol=TICKER, period="max"))
        self.assertEqual(
            parse_window("从10月16日至12月21日", today="2026-12-21")[1],
            dict(start_date="2026-10-16", end_date="2026-12-21"),
        )
        self.assertEqual(
            parse_window("2026/10/16 到 2026-11-06")[1], dict(start_date="2026-10-16", end_date="2026-11-06")
        )
        self.assertEqual(parse_window("2026年10月16日之后")[1], dict(start_date="2026-10-16"))
        self.assertEqual(parse_window("只画拆股后的")[1], dict(after_split=True))
        self.assertEqual(parse_window("近10个月")[1], {})
        self.assertEqual(parse_window("近10月")[1], {})
        with self.assertRaises(ValueError):
            parse_window("从2026-02-30开始")

    def test_split_normalization(self):
        from core.finance import adjust

        event = sample()["splits"]
        for xs in ([720, 700, 523, 52.6, 60], [72, 70, 52.3, 52.6, 60]):
            data = adjust(candles(xs), event)
            self.assertEqual([round(b["close"], 3) for b in data["bars"]], [72, 70, 52.3, 52.6, 60])
        raw = {"2026-10-05": 720, "2026-10-06": 700, "2026-10-15": 523, "2026-10-16": 52.6}
        data = adjust(candles([720, 70, 52.3, 52.6, 60]), event, lambda: raw)
        self.assertEqual(data["bars"][0]["close"], 72)
        self.assertEqual(data["bars"][0]["volume"], 1000)
        self.assertEqual(data["bars"][1]["close"], 70)
        self.assertEqual(data["bars"][1]["volume"], 100)
        self.assertEqual(data["adjustment"], "repaired")
        with self.assertRaises(ValueError):
            adjust(candles([720, 70, 52.3, 52.6, 60]), event, lambda: {})
        with self.assertRaises(ValueError):
            adjust(candles([720, 70, 52.3, 52.6, 60]), [])

    def test_date_and_split_filter(self):
        d = Engine.resolve_and_fetch("02723.HK", "max", after_split=True)
        self.assertEqual([x["date"] for x in d["bars"]], ["2026-10-16", "2026-10-20"])
        d = Engine.resolve_and_fetch(TICKER, "1y", start_date="2026-10-06", end_date="2026-10-15")
        self.assertEqual([x["date"] for x in d["bars"]], ["2026-10-06", "2026-10-15"])

    def test_wrong_data_never_sent(self):
        for patch_data in (
            dict(symbol="0700.HK"),
            dict(splits=[]),
            dict(bars=candles([100, 98, 0, 100, 105])),
        ):
            with patch.object(Engine, "fetch_yahoo_chart", return_value={**sample(), **patch_data}):
                result = Chart().execute(symbol=TICKER, after_split=True)
                self.assertTrue(result.get("error"))
        for options in [
            dict(start_date="invalid"),
            dict(start_date="2026-10-20", end_date="2026-10-06"),
            dict(start_date="2026-10-20"),
            dict(period="invalid duration"),
        ]:
            self.assertTrue(Chart().execute(symbol=TICKER, **options).get("error"))
        self.send.assert_not_called()
        self.assertGreaterEqual(self.store.chart_stats(24)["blocked"], 7)

    def test_three_turns_without_model(self):
        def run(q, sender="user", chat="group:Team"):
            with reply_task(chat, dict(sender=sender, content=q)):
                return bot.generate_reply_with_search(sender, q, self.cfg, [])

        with patch.object(bot, "load_config", return_value=self.cfg), patch.object(
            bot, "_complete_turn", side_effect=AssertionError("must not route to text")
        ):
            self.assertIn("2026-10-05", run(FIRST))
            self.assertIn("2026-10-05", run("我他妈让你画图 @Albot"))
            self.assertIn("2026-10-16", run(FOLLOW))
            for who, group in (("other", "group:Team"), ("user", "group:Elsewhere")):
                self.assertIn("代码", run(FOLLOW, who, group))
            self.assertEqual(self.send.call_count, 3)
            stats = self.store.chart_stats(24)
            self.assertEqual(stats["sent"], 3)
            self.assertNotIn("group:Team", json.dumps(stats))

    def test_calendar_followups_expiry_and_negation(self):
        import time
        from core.finance import parse_window, MarketError
        from plugins.runtime import session

        def turn(q):
            return Chart.turn_intent(q, "me", [], None, self.cfg)

        for question in ["画出 AAPL 从 IPO 以来的走势", "画AAPL上市以来的股价图"]:
            self.assertEqual(turn(question), dict(symbol="AAPL", period="max"))
        self.assertEqual(turn("画对比图 AAPL 和 00700.HK")["symbols"], ["AAPL", "0700.HK"])
        self.assertEqual(
            parse_window("2026年6月到9月")[1], dict(start_date="2026-06-01", end_date="2026-09-30")
        )
        self.assertEqual(parse_window("截至2026年9月30日")[1], dict(end_date="2026-09-30"))
        self.assertEqual(
            parse_window("2025-12-31 至 1月6日")[1], dict(start_date="2025-12-31", end_date="2026-01-06")
        )
        self.assertEqual(
            parse_window("从2026.06.01至2026.09.30")[1], dict(start_date="2026-06-01", end_date="2026-09-30")
        )
        session().charts["me"] = time.monotonic(), dict(symbol=TICKER, period="max")
        self.assertEqual(turn("那就从2026年10月16日开始")["start_date"], "2026-10-16")
        for q in (
            "为什么没只画拆股后的？",
            "不要重画，只看拆股后的数据",
            "上张图的数据源是哪？",
            "分析一下深演智能（02723.HK）走势",
            "画一只猫",
            "把猫换成白色",
            "别画02723.HK走势图",
        ):
            self.assertIsNone(turn(q), q)
        session().charts["me"] = time.monotonic() - 901, dict(symbol=TICKER)
        with self.assertRaises(MarketError):
            turn(FOLLOW)

    def test_yahoo_timestamp_and_actions(self):
        from core.finance import yahoo_series, adjust
        from datetime import datetime

        def stamp(day):
            return datetime.fromisoformat(day + "T09:30:00+09:00").timestamp()

        bars = candles([720, 700, 523, 52.6, 60])
        split = dict(date=stamp("2026-10-16"), numerator=10, denominator=1)
        result = dict(
            meta=dict(
                symbol=TICKER,
                exchangeTimezoneName="Asia/Hong_Kong",
                gmtoffset=8 * 3600,
                firstTradeDate=stamp(bars[0]["date"]),
            ),
            timestamp=[stamp(b["date"]) for b in bars],
            indicators=dict(
                quote=[{k: [b[k] for b in bars] for k in ("high", "low", "open", "close", "volume")}],
                adjclose=[dict(adjclose=[1] * 5)],
            ),
            events=dict(splits={"s": split}),
        )
        series = yahoo_series("02723.HK", result)
        self.assertEqual(series["adjustment"], "adjusted")
        self.assertEqual(series["bars"][0]["high"], 72)
        self.assertEqual(series["bars"][0]["volume"], 1000)
        self.assertEqual(series["bars"][-1]["volume"], 100)
        reverse = adjust(candles([10, 10, 10, 100, 101]), [dict(date="2026-10-16", ratio=0.1)])
        self.assertEqual(reverse["bars"][0]["close"], 100)
        multi = adjust(
            candles([100, 100, 50, 5, 5]),
            [dict(date="2026-10-15", ratio=2), dict(date="2026-10-16", ratio=10)],
        )
        self.assertEqual([b["close"] for b in multi["bars"]], [5] * 5)
        with self.assertRaises(ValueError):
            yahoo_series("0700.HK", result)
        split["denominator"] = 0
        with self.assertRaises(ValueError):
            yahoo_series(TICKER, result)

    def test_strict_preflight_and_no_retry(self):
        from plugins.market_chart import BuffettChartRenderer

        with reply_task("group:Demo", dict(sender="me", content=FOLLOW)):
            self.assertEqual(Chart().execute(symbol=TICKER)["reason"], "dates")
        with reply_task("group:Demo", dict(sender="me", content="画深演智能（0700.HK）的股价图")):
            self.assertEqual(Chart().execute(symbol=TICKER)["reason"], "symbol")
        with patch.object(Engine, "resolve_and_fetch", return_value=sample()):
            self.assertEqual(Chart().execute(symbol=TICKER, start_date="2026-10-16")["reason"], "dates")
        with patch.object(BuffettChartRenderer, "render", return_value={}):
            self.assertEqual(Chart().execute(symbol=TICKER)["reason"], "render")

        def broken(d, path):
            Path(path).write_bytes(b"invalid")
            return BuffettChartRenderer._compute_stats(d["bars"])

        with patch.object(BuffettChartRenderer, "render", side_effect=broken):
            self.assertEqual(Chart().execute(symbol=TICKER)["reason"], "render")
        self.send.assert_not_called()
        with reply_task("group:Demo", dict(sender="me", content=FIRST)):
            self.send.side_effect = TimeoutError
            for _ in range(2):
                result = bot.plugin_manager.execute_tool(
                    "generate_financial_chart", dict(symbol=TICKER, period="max")
                )
                self.assertEqual(result["status"], "unconfirmed")
            self.send.assert_called_once()
            self.assertNotIn("me", _sessions["group:Demo"].charts)
            self.assertEqual(self.store.chart_stats(24)["uncertain"], 1)

    def test_panel_policy_and_aggregates(self):
        from core.alerts import Alerts, last_quote
        from core.operations import Operations
        from core.paths import settings
        from core.metrics import Monitor

        m = Monitor()
        m.store = self.store
        ops = Operations(m, settings, Alerts(self.store, settings, lambda _: None), lambda _: 0)
        self.assertTrue(ops.snapshot(24)["finance_policy"]["finance_charts"])

        def save(flag, minutes):
            return ops.command(
                dict(action="finance_policy", finance_charts=flag, finance_context_minutes=minutes)
            )

        for flag, minutes in [("false", 15), (True, 0), (True, 61), (True, 1.5)]:
            with self.assertRaises(ValueError):
                save(flag, minutes)
        save(False, "7")
        self.assertEqual(Chart().execute(symbol=TICKER)["reason"], "disabled")
        self.send.assert_not_called()
        self.assertTrue(settings()["auto_reply"])
        save(True, 8)
        self.assertEqual(last_quote("02723.HK"), (60, "2026-10-20", "Yahoo Finance"))
        Chart().execute(symbol=TICKER, after_split=True)
        stats = ops.snapshot(24)
        self.assertEqual(stats["finance_policy"]["finance_context_minutes"], 8)
        recent = stats["charting"]["recent"]
        self.assertEqual(recent[0]["actual"], "2026-10-16 ~ 2026-10-20")
        self.assertEqual(recent[0]["event"], "2026-10-16 ×10")
        self.assertEqual(stats["charting"]["adjusted"], 1)
        self.assertEqual(stats["charting"]["blocked"], 1)
        self.assertEqual(stats["charting"]["total"], 2)
        self.assertEqual(stats["markets"][0]["legacy"], 0)
        self.assertEqual(self.store.chart_stats(24, now=recent[0]["ts"])["total"], 1)
        self.assertEqual(self.store.chart_stats(24, now=recent[0]["ts"] + 86401)["total"], 0)

    def test_comparison_alignment_and_missing_member(self):
        def fetch(t, **kw):
            data = sample()
            data["symbol"] = t
            if t == "0700.HK":
                data["bars"] = data["bars"][1:]
            return data

        args = dict(symbols=[TICKER, "0700.HK"])
        result = Chart().execute(**args)
        self.assertIn("error", result)
        self.send.assert_not_called()
        with patch.object(Engine, "fetch_yahoo_chart", side_effect=fetch):
            result = Chart().execute(**args)
        self.assertEqual(result["status"], "success", result)
        self.assertEqual(result["common_date_range"], "2026-10-06 ~ 2026-10-20")
        self.send.assert_called_once()

    def test_snapshot_isolation_coverage_and_expiry(self):
        # Bypass the fixture's mock of the public method, retain a synthetic provider.
        self.fetcher.stop()
        with patch.dict(Engine._snapshots, {}, clear=True), patch.object(
            Engine, "_download_daily", side_effect=lambda *a: sample()
        ) as network, patch("time.monotonic", return_value=1) as clock:
            first = Engine.fetch_yahoo_chart(TICKER, since=100)
            first["bars"][0]["close"] = 0
            self.assertEqual(Engine.fetch_yahoo_chart(TICKER, since=101)["bars"][0]["close"], 72)
            self.assertEqual(network.call_count, 1)
            Engine.fetch_yahoo_chart(TICKER, since=0)
            self.assertEqual(network.call_count, 2)
            clock.return_value = 62
            Engine.fetch_yahoo_chart(TICKER, since=0)
            self.assertEqual(network.call_count, 3)

    @staticmethod
    def equity_sample():
        from datetime import datetime

        data = sample()
        data.update(instrument="EQUITY", exchange="HKG", market_offset=28800, latest_day="2026-10-20")
        last = datetime.fromisoformat("2026-10-20T16:00:00+08:00").timestamp()
        quote = dict(
            price=dict(
                symbol=TICKER,
                quoteType="EQUITY",
                exchange="HKG",
                currency="HKD",
                regularMarketTime=last,
                regularMarketPrice={"raw": 60},
                marketCap={"raw": 6_000_000_000},
            ),
            summaryDetail=dict(trailingPE={"raw": 20.25}, forwardPE={"raw": 10}),
            defaultKeyStatistics=dict(
                floatShares={"raw": 45_000_000},
                impliedSharesOutstanding={"raw": 100_000_000},
                trailingEps={"raw": 2.96},
                priceToBook={"raw": 4.6},
            ),
        )
        return data, quote

    def test_public_statistics_only_for_requested_equity(self):
        from core import equity

        data, quote = self.equity_sample()

        def script(symbol):
            row = dict(quote, price=dict(quote["price"], symbol=symbol))
            payload = json.dumps({"body": json.dumps({"quoteSummary": {"result": [row]}}), "status": 200})
            return '<script type="application/json" data-sveltekit-fetched>' + payload + "</script>"

        result = equity.parse_summary(script("OTHER") + script(TICKER), TICKER)
        self.assertEqual(result["price"]["symbol"], TICKER)
        metrics = equity.normalize(data, result)
        self.assertEqual(metrics["market_cap"], 6e9)
        self.assertEqual(metrics["float_cap"], 2.7e9)
        self.assertEqual(metrics["pe_ttm"], 20.25)
        self.assertEqual(metrics["pb"], 4.6)
        self.assertEqual(metrics["shares"], 1e8)
        quote["defaultKeyStatistics"]["trailingEps"] = {"raw": -0.06}
        quote["summaryDetail"].pop("trailingPE")
        metrics = equity.normalize(data, quote)
        self.assertTrue(metrics["loss"])
        self.assertIsNone(metrics["pe_ttm"])
        self.assertIsNone(equity.parse_summary(script("OTHER"), TICKER))

    def test_stock_fields_not_mixed_across_dates_or_currencies(self):
        from core import equity

        data, quote = self.equity_sample()
        for key, value in (
            ("currency", "USD"),
            ("symbol", "NIO"),
            ("quoteType", "ETF"),
            ("exchange", "NYQ"),
            ("regularMarketTime", 0),
            ("regularMarketPrice", 6),
        ):
            with self.subTest(key=key):
                self.assertIsNone(
                    equity.normalize(data, dict(quote, price=dict(quote["price"], **{key: value})))
                )
        quote["defaultKeyStatistics"].update(
            floatShares={"raw": 120_000_000}, priceToBook={"raw": float("nan")}
        )
        quote["summaryDetail"].pop("trailingPE")
        quote["defaultKeyStatistics"].pop("trailingEps")
        metrics = equity.normalize(data, quote)
        self.assertIsNone(metrics["float_cap"])
        self.assertIsNone(metrics["pb"])
        self.assertIsNone(metrics["pe_ttm"])
        self.assertFalse(metrics["loss"])

    def test_chart_fundamentals_and_optional_data_failure(self):
        from PIL import Image
        from core import equity

        data, quote = self.equity_sample()
        with patch.object(
            Engine, "fetch_yahoo_chart", side_effect=lambda *a, **kw: dict(data)
        ), patch.object(equity, "public_summary", return_value=quote) as fetch:
            result = Chart().execute(symbol=TICKER, period="max")
            self.assertEqual(result["fundamentals"]["float_cap"], 2.7e9)
            self.assertTrue(result["image_sent_to_wechat"])
            with Image.open(result["image_path"]) as img:
                full_height = img.height
                self.assertGreater(full_height, 760)
            fetch.reset_mock()
            historical = Chart().execute(symbol=TICKER, start_date="2026-10-05", end_date="2026-10-15")
            fetch.assert_not_called()
            self.assertTrue(historical["image_sent_to_wechat"])
            self.assertFalse(historical.get("fundamentals"))
            fetch.side_effect = TimeoutError
            limited = Chart().execute(symbol=TICKER, period="max")
            self.assertTrue(limited["image_sent_to_wechat"])
            self.assertFalse(limited.get("fundamentals"))
            self.assertEqual(limited["risk"], result["risk"])
            with Image.open(limited["image_path"]) as img:
                self.assertLess(img.height, full_height)
            data["instrument"] = "INDEX"
            fetch.reset_mock()
            index = Chart().execute(symbol=TICKER, period="1y")
            fetch.assert_not_called()
            self.assertTrue(index["image_sent_to_wechat"])
            with Image.open(index["image_path"]) as img:
                self.assertEqual(img.size, (1280, 760))
