"""One-shot, administrator-created rules. Price means the last observed close."""
from datetime import datetime, timedelta, timezone
import math
import re
import threading
import time


def targets(cfg):
    from plugins.runtime import allowed_peer
    names = ["group:" + cfg["focus_chat"]] if cfg.get("focus_chat") else []
    return names + ["private:" + n for n in (cfg.get("admin_users") or []) if allowed_peer(cfg, n)]


def last_quote(symbol):
    from plugins.market_chart import MarketChartDataEngine
    expected, _ = MarketChartDataEngine.resolve_symbol(symbol)
    result = MarketChartDataEngine.resolve_and_fetch(expected, "1mo")
    if (not result or result.get("is_macro") or not result.get("bars")
            or result.get("symbol") != expected):
        raise ValueError("no quote")
    bar = result["bars"][-1]
    return float(bar["close"]), bar["date"][:10], str(result.get("source", ""))[:90]


class Alerts:
    def __init__(self, store, config, send, quote=last_quote):
        self.store, self.config, self.send, self.quote = store, config, send, quote

    def list(self):
        with self.store.db() as db:
            return [dict(row) for row in db.execute("""SELECT * FROM alerts
                ORDER BY (state IN ('armed','pending','sending')) DESC, id DESC LIMIT 80""")]

    def add(self, body):
        chat = body.get("chat")
        if chat not in targets(self.config()):
            raise ValueError("会话未授权")
        kind = body.get("kind")
        now = time.time()
        text = str(body.get("text") or "").strip()
        symbol, threshold, direction = "", None, ""
        if kind == "time":
            due = float(body.get("due") or 0)
            if not (now < due <= now+366*86400 and 1 <= len(text) <= 300):
                raise ValueError("请输入未来一年内的时间和 1 至 300 字的提醒")
        elif kind == "price":
            from .finance import canonical
            symbol = canonical(body.get("symbol"))
            threshold = float(body.get("threshold") or 0)
            direction = body.get("direction")
            if not (re.fullmatch(r"[A-Z0-9^][A-Z0-9.^=-]{0,15}", symbol)
                    and direction in ("above", "below") and 0 < threshold <= 1e12):
                raise ValueError("请核对行情代码、方向和价格")
            due, text = now, ""
        else:
            raise ValueError("未知提醒类型")
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT count(*) FROM alerts WHERE state IN ('armed','pending')").fetchone()[0] >= 30:
                raise ValueError("最多同时启用 30 条提醒")
            db.execute("""INSERT INTO alerts(chat,kind,due,text,symbol,threshold,direction,state,changed,created)
                        VALUES(?,?,?,?,?,?,?,'armed',?,?)""",
                       (chat, kind, due, text, symbol, threshold, direction, now, now))

    def cancel(self, ident):
        with self.store.db() as db:
            if not db.execute("""UPDATE alerts SET state='cancelled',changed=?
                         WHERE id=? AND state IN ('armed','pending')""", (time.time(), int(ident))).rowcount:
                raise ValueError("提醒已处理或不在等待中")

    def check(self, now):
        cfg = self.config()
        with self.store.db() as db:
            db.execute("""UPDATE alerts SET state='expired',changed=? WHERE
                (state='pending' AND changed<?) OR (state='armed' AND
                ((kind='time' AND due<?) OR (kind='price' AND created<?)))""",
                       (now, now-3600, now-3600, now-30*86400))
            db.execute("""UPDATE alerts SET state='pending',changed=due WHERE state='armed'
                       AND kind='time' AND due<=?""", (now,))
            if not cfg.get("auto_reply"):
                return
            row = db.execute("""SELECT * FROM alerts WHERE kind='price' AND state='armed'
                              AND checked<=? ORDER BY checked,id LIMIT 1""", (now-900,)).fetchone()
            if not row:
                return
            db.execute("UPDATE alerts SET checked=? WHERE id=?", (now, row["id"]))
        if row["chat"] not in targets(cfg):
            return
        try:
            value, asof, source = self.quote(row["symbol"])
            dt = datetime.strptime(asof, "%Y-%m-%d").date()
            today = datetime.fromtimestamp(now, timezone(timedelta(hours=8))).date()
            if not math.isfinite(value) or value <= 0 or not 0 <= (today-dt).days <= 5:
                raise ValueError("stale")
            hit = value >= row["threshold"] if row["direction"] == "above" else value <= row["threshold"]
            with self.store.db() as db:
                db.execute("""UPDATE alerts SET price=?,asof=?,source=?,state=?,changed=?
                             WHERE id=? AND state='armed'""",
                           (value, asof, source, "pending" if hit else "armed", now, row["id"]))
        except Exception:
            with self.store.db() as db:
                db.execute("UPDATE alerts SET source='行情暂不可用',price=NULL,asof=NULL WHERE id=? AND state='armed'",
                           (row["id"],))

    def deliver(self, chat, now):
        from plugins.runtime import reply_task
        cfg = self.config()
        if cfg.get("auto_reply") is not True or chat not in targets(cfg):
            return
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM alerts WHERE chat=? AND state='pending' AND changed>=?
                             ORDER BY changed,id LIMIT 1""", (chat, now-3600)).fetchone()
            if not row:
                return
            db.execute("UPDATE alerts SET state='sending',changed=? WHERE id=?", (now, row["id"]))
        message = "提醒 · " + row["text"]
        if row["kind"] == "price":
            message = (f"行情提醒 · {row['symbol']} 截至 {row['asof']} 收盘价 {row['price']:g}"
                       f"（{'≥' if row['direction']=='above' else '≤'} {row['threshold']:g}），来源 {row['source']}")
        result = "uncertain"
        try:
            with reply_task(chat, {"alert": row["id"]}, budget=15):
                ok, reason = self.send(message)
                if ok:
                    result = "confirmed"
                elif reason in ("target changed", "draft", "clipboard", "unverified chat", "no window or payload"):
                    result = "pending"
        finally:
            with self.store.db() as db:
                db.execute("UPDATE alerts SET state=?,changed=? WHERE id=?",
                           (result, row["changed"] if result == "pending" else now, row["id"]))
        return result

    def start(self, log):
        with self.store.db() as db:
            db.execute("UPDATE alerts SET state='uncertain',changed=? WHERE state='sending'", (time.time(),))

        def loop():
            while True:
                try:
                    self.check(time.time())
                except Exception:
                    log("提醒检查异常")
                time.sleep(15)
        threading.Thread(target=loop, name="wechat-alerts", daemon=True).start()
