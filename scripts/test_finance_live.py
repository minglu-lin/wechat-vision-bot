"""Opt-in public-data smoke test. No user config, chat access, model calls or desktop delivery."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-quotes", required=True, action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not __debug__:
        raise RuntimeError("Tests require assertions")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cfg = dict(auto_reply=True, focus_chat="Demo", memory_enabled=False)
        config = root / "config.json"
        config.write_text(json.dumps(cfg))
        for k in list(os.environ):
            if k.endswith(("_API_KEY", "_API_KEYS")) or k in ("DISPLAY", "BOT_ADMIN_PASSWORD"):
                del os.environ[k]
        os.environ.update(BOT_BASE_DIR=tmp, CONFIG_PATH=str(config), WECHAT_FILES_DIR=str(root / "files"))
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
        import bot_daemon as bot
        from core.metrics import monitor
        from core.storage import Store
        from plugins.runtime import reply_task, current_task
        from plugins.stock import StockQuantPlugin
        from plugins import market_chart

        get_json = market_chart._http_get_json

        def quotes(url, **kw):
            assert urlsplit(url).hostname in ("query1.finance.yahoo.com", "web.ifzq.gtimg.cn")
            return get_json(url, **kw)

        monitor.store = Store(str(root / "sample.db"))

        def capture(path):
            assert Path(path).is_file()
            return True, "isolated"

        def turn(text, name=None):
            with reply_task("group:Demo", dict(sender="tester", content=text)):
                reply = bot.generate_reply_with_search("tester", text, cfg, [])
                result = current_task()["actions"]["generate_financial_chart"]
                if not name:
                    assert result["status"] == "blocked", reply
                    return
                assert result.get("image_sent_to_wechat"), reply
                assert result["symbol"] == "2723.HK" and result["source"] == "Yahoo Finance"
                assert (
                    result["date_range"] in reply
                    and result["max_drawdown_pct"] == result["risk"]["drawdown"]
                )
                assert result["max_drawdown_pct"] > -90, reply
                print(
                    name,
                    result["date_range"],
                    result["bar_count"],
                    result["start_value"],
                    result["latest_value"],
                    result["period_high"]["value"],
                    result["period_low"]["value"],
                    result["max_drawdown_pct"],
                    result["adjustment"],
                )
                if args.output and name != "repeat":
                    args.output.mkdir(parents=True, exist_ok=True)
                    with (args.output / ("deepzero-" + name + ".png")).open("xb") as dest:
                        with open(result["image_path"], "rb") as image:
                            shutil.copyfileobj(image, dest)
                return result

        with patch.object(bot, "load_config", return_value=cfg), patch.object(
            bot, "_complete_turn", side_effect=AssertionError("unexpected model routing")
        ), patch.object(market_chart, "_http_get_json", side_effect=quotes), patch(
            "plugins.image_tools._IMAGE_SENDER", side_effect=capture
        ) as send:
            ipo = turn("@Albot 深演智能（02723.HK）绘制一下他的股价图，从ipo后开始", "ipo")
            assert ipo["date_range"].startswith("2026-05-27") and ipo["start_value"] == 20.3
            assert dict(date="2026-10-16", ratio=10) in ipo["splits"]
            repeat = turn("我他妈让你画图 @Albot", "repeat")
            assert repeat["date_range"] == ipo["date_range"]
            assert repeat["captured"] == ipo["captured"]
            post = turn("@Albot 他拆股过了，只画拆股后的", "post")
            assert post["date_range"].startswith("2026-10-16") and post["bar_count"] < ipo["bar_count"]
            assert ipo["latest_value"] == post["latest_value"] and ipo["captured"] == post["captured"]
            print("shared snapshot UTC+8", post["captured"])
            custom = turn("画02723.HK 2026-06-01到2026-09-30的股价图", "custom")
            assert custom["date_range"] == "2026-06-01 ~ 2026-09-30"
            analysis = StockQuantPlugin().execute(
                symbol="深演智能", start_date="2026-06-01", end_date="2026-09-30"
            )
            assert analysis["risk"] == custom["risk"]
            turn("画02723.HK 2026-10-16至2026-09-30的股价图")
            stats = monitor.store.chart_stats(24)
            assert send.call_count == stats["sent"] == 4 and stats["blocked"] == 1
            print(
                "isolated captures",
                stats["sent"],
                "blocked",
                stats["blocked"],
                "event",
                stats["recent"][-1]["event"],
                "boundary",
                stats["recent"][-1]["boundary"],
            )


if __name__ == "__main__":
    main()
