"""SQLite-backed, per-person data and de-identified request measurements."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from .library import SCHEMA


class Store:
    def __init__(self, path):
        self.path = path
        with self.db() as db:
            db.executescript(SCHEMA + """
                CREATE TABLE IF NOT EXISTS api_usage (
                    ts REAL, model TEXT, stage TEXT, elapsed INTEGER, ok INTEGER,
                    input INTEGER, output INTEGER, category TEXT);
                CREATE INDEX IF NOT EXISTS usage_ts ON api_usage(ts);
                CREATE TABLE IF NOT EXISTS ai_events (
                    ts REAL, kind TEXT, model TEXT, task_id TEXT, reason TEXT, attempts INTEGER,
                    error TEXT, elapsed INTEGER);
                CREATE INDEX IF NOT EXISTS ai_ts ON ai_events(ts);
                CREATE TABLE IF NOT EXISTS ai_rollout (id INTEGER PRIMARY KEY, started REAL);
                CREATE TABLE IF NOT EXISTS image_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, mode TEXT, model TEXT, generation TEXT,
                    delivery TEXT, reply TEXT, reason TEXT, reply_reason TEXT,
                    attempts INTEGER, send_attempts INTEGER, chat TEXT, sender TEXT,
                    filename TEXT, prompt TEXT, ratio TEXT);
                CREATE INDEX IF NOT EXISTS image_job_ts ON image_jobs(ts);
                CREATE TABLE IF NOT EXISTS notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT, sender TEXT, kind TEXT, title TEXT, body TEXT, ts REAL,
                    UNIQUE(chat,sender,kind,title));
                CREATE INDEX IF NOT EXISTS owner_notes ON notes(chat,sender,ts);
                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT, kind TEXT, due REAL, text TEXT, symbol TEXT,
                    threshold REAL, direction TEXT, state TEXT, changed REAL, checked REAL DEFAULT 0,
                    price REAL, asof TEXT, source TEXT, created REAL);
                CREATE TABLE IF NOT EXISTS chart_jobs (
                    ts REAL, symbol TEXT, requested TEXT, actual TEXT, source TEXT, adjustment TEXT,
                    event TEXT, boundary TEXT, points INTEGER, status TEXT, reason TEXT, elapsed INTEGER);
                CREATE INDEX IF NOT EXISTS chart_ts ON chart_jobs(ts);
                CREATE TABLE IF NOT EXISTS finance_rollout (id INTEGER PRIMARY KEY, started REAL);
                CREATE TABLE IF NOT EXISTS finance_history (
                    ts REAL, asset TEXT, start TEXT, end TEXT, source TEXT, change REAL, drawdown REAL, volatility REAL);
                CREATE TABLE IF NOT EXISTS web_cache (
                    cache_key TEXT PRIMARY KEY, kind TEXT, payload TEXT, ts REAL);
                CREATE INDEX IF NOT EXISTS web_cache_ts ON web_cache(ts);
            """)
            db.execute("INSERT OR IGNORE INTO ai_rollout VALUES(1,?)", (time.time(),))
            db.execute("INSERT OR IGNORE INTO finance_rollout VALUES(1,?)", (time.time(),))
            columns = {row["name"] for row in db.execute("PRAGMA table_info(api_usage)")}
            for col in ("provider", "key_id", "task_id", "retry"):
                if col not in columns:
                    db.execute("ALTER TABLE api_usage ADD COLUMN "+col+" TEXT")
        if os.name == "posix":
            os.chmod(self.path, 0o600)

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.path, timeout=4)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def audit(self, kind, model=None, task_id=None, reason="", attempts=0, error="", elapsed=0):
        with self.db() as db:
            db.execute("INSERT INTO ai_events VALUES(?,?,?,?,?,?,?,?)",
                       (time.time(), kind, model, task_id, reason, attempts, error, elapsed))

    def usage(self, model, stage, elapsed, ok, usage, category="", *,
              provider=None, key_id=None, task_id=None, retry=None):
        def tokens(*names):
            for name in names:
                value = usage.get(name)
                if type(value) is int and 0 <= value < 10**12:
                    return value
        inp = tokens("input_tokens", "prompt_tokens", "promptTokenCount")
        out = tokens("output_tokens", "completion_tokens", "candidatesTokenCount")
        with self.db() as db:
            db.execute("""INSERT INTO api_usage(ts,model,stage,elapsed,ok,input,output,category,provider,key_id,task_id,retry)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (time.time(), model[:100], stage, int(elapsed), int(ok), inp, out, category, provider, key_id, task_id, retry))

    def stats(self, hours, prices, now=None):
        with self.db() as db:
            db.execute("BEGIN")
            end = time.time() if now is None else now
            start = end - hours * 3600
            if now is None:
                end = math.nextafter(end, math.inf)
            rows = db.execute("""SELECT model,COUNT(*) calls,SUM(ok) success,ROUND(AVG(elapsed)) latency,
                SUM(input) input,SUM(output) output,COUNT(input+output) known,
                SUM(CASE WHEN output IS NOT NULL THEN input END) bill_in,
                SUM(CASE WHEN input IS NOT NULL THEN output END) bill_out, MAX(ts) last
                FROM api_usage WHERE ts>=? AND ts<? GROUP BY model ORDER BY calls DESC""", (start, end))
            models = []
            for row in rows:
                item = dict(row)
                rates = prices.get(item["model"])
                item.update(cost=None, cost_in=None, cost_out=None, average=None)
                if rates and item["known"]:
                    item["cost_in"] = rates[0]*item["bill_in"]/1e6
                    item["cost_out"] = rates[1]*item["bill_out"]/1e6
                    item["cost"] = item["cost_in"] + item["cost_out"]
                    item["average"] = item["cost"]/item["known"]
                models.append(item)
            trend = [dict(r) for r in db.execute("""SELECT MIN(23,CAST((ts-?)/? AS INTEGER)) bucket,
                count(*) calls,sum(ok) success FROM api_usage WHERE ts>=? AND ts<? GROUP BY bucket ORDER BY bucket""",
                                                (start, hours*150, start, end))]
            failures = [dict(r) for r in db.execute("""SELECT category, COUNT(*) n FROM api_usage
                WHERE ts>=? AND ts<? AND ok=0 GROUP BY category ORDER BY n DESC""", (start, end))]
            recent = [dict(r) for r in db.execute("""SELECT ts,model,stage,elapsed,ok,category,provider,key_id,task_id,retry FROM api_usage
                WHERE ts>=? AND ts<? ORDER BY ts DESC,rowid DESC LIMIT 12""", (start, end))]
            return dict(models=models, trend=trend, errors=failures, recent=recent)

    def routing(self, hours, prices, now=None):
        end = math.nextafter(time.time(), math.inf) if now is None else now
        with self.db() as db:
            db.execute("BEGIN")
            started = db.execute("SELECT started FROM ai_rollout WHERE id=1").fetchone()[0]
            bounds = (max(started, end-hours*3600), end)
            rollout = (started, end)

            def window(span):
                counts = dict(db.execute("""SELECT count(*) frames, count(CASE WHEN error='' THEN 1 END) success,
                    count(CASE WHEN reason<>'' THEN 1 END) reviews FROM ai_events
                    WHERE kind='frame' AND ts>=? AND ts<?""", span).fetchone())
                def count(sql):
                    return db.execute("SELECT count(*) FROM "+sql+" AND ts>=? AND ts<?", span).fetchone()[0]
                times = [r[0] for r in db.execute("""SELECT elapsed FROM api_usage WHERE stage='ocr'
                    AND ok=1 AND ts>=? AND ts<? ORDER BY elapsed""", span)]
                return dict(counts, p95=times[math.ceil(.95*len(times))-1] if times else None,
                            requests=count("api_usage WHERE stage='ocr'"),
                            blocked=count("ai_events WHERE kind='blocked'"),
                            gemini=count("api_usage WHERE (provider='gemini' OR model LIKE 'gemini%')"))

            selected = window(bounds)
            observation = window(rollout) if bounds != rollout else selected.copy()
            observation.update(start=started, ready=end-started >= 86400 and observation["frames"] >= 200)
            recent = [dict(r) for r in db.execute("""SELECT ts,model,task_id,reason,attempts,error,elapsed
                FROM ai_events WHERE kind='frame' AND ts>=? AND ts<? ORDER BY ts DESC,rowid DESC LIMIT 12""", bounds)]
            outcomes = [dict(r) for r in db.execute("""SELECT model,reason,error,count(*) n
                FROM ai_events WHERE kind='frame' AND ts>=? AND ts<? GROUP BY model,reason,error ORDER BY n DESC""", bounds)]
            requests = []
            for row in db.execute("""SELECT key_id,model,stage,count(*) n,sum(ok) success,count(input+output) known,
                    sum(CASE WHEN output IS NOT NULL THEN input END) inp,
                    sum(CASE WHEN input IS NOT NULL THEN output END) out, round(avg(elapsed)) ms
                    FROM api_usage WHERE ts>=? AND ts<? GROUP BY key_id,model,stage ORDER BY n DESC""", bounds):
                rates = prices.get(row["model"])
                cost = (rates[0]*row["inp"]+rates[1]*row["out"])/1e6 if rates and row["known"] else None
                requests.append(dict(row, cost=cost))
            return dict(selected, recent=recent, outcomes=outcomes, breakdown=requests, observation=observation)

    def save_job(self, job):
        with self.db() as db:
            if job["id"] is not None:
                db.execute("""UPDATE image_jobs SET ts=:ts,mode=:mode,model=:model,generation=:generation,
                    delivery=:delivery,reply=:reply,reason=:reason,reply_reason=:reply_reason,attempts=:attempts,
                    send_attempts=:send_attempts,filename=:filename,prompt=:prompt,ratio=:ratio WHERE id=:id""", job)
                return job["id"]
            cursor = db.execute("""INSERT INTO image_jobs
                (id,ts,mode,model,generation,delivery,reply,reason,reply_reason,attempts,send_attempts,
                 chat,sender,filename,prompt,ratio)
                VALUES (:id,:ts,:mode,:model,:generation,:delivery,:reply,:reason,:reply_reason,
                        :attempts,:send_attempts,:chat,:sender,:filename,:prompt,:ratio)""", job)
            return cursor.lastrowid

    def last_generated(self, chat, sender):
        if not chat or not sender:
            return None
        now = time.time()
        with self.db() as db:
            return db.execute("""SELECT ts,filename,prompt,ratio,model FROM image_jobs
                WHERE chat=? AND sender=? AND generation='ok' AND ts BETWEEN ? AND ?
                ORDER BY ts DESC,id DESC LIMIT 1""", (chat, sender, now-3600, now)).fetchone()

    def generations(self, hours, now=None):
        end = math.nextafter(time.time(), math.inf) if now is None else now
        bounds = (end-hours*3600, end)
        with self.db() as db:
            db.execute("BEGIN")
            totals = db.execute("""SELECT count(*) total, count(CASE WHEN generation='ok' THEN 1 END) generated,
                count(CASE WHEN generation IN ('ok','failed','uncertain') THEN 1 END) completed,
                count(CASE WHEN delivery='confirmed' THEN 1 END) confirmed,
                count(CASE WHEN delivery IN ('confirmed','uncertain','failed') THEN 1 END) sent,
                count(CASE WHEN delivery='uncertain' THEN 1 END) uncertain
                FROM image_jobs WHERE ts>=? AND ts<?""", bounds).fetchone()
            recent = db.execute("""SELECT ts,mode,model,generation,delivery,reply,reason,reply_reason,
                attempts,send_attempts FROM image_jobs WHERE ts>=? AND ts<? ORDER BY ts DESC,id DESC LIMIT 40""", bounds)
            requests = db.execute("""SELECT ts,model,elapsed,ok,category FROM api_usage
                WHERE stage='image' AND ts>=? AND ts<? ORDER BY ts DESC LIMIT 40""", bounds)
            return dict(totals, recent=[dict(r) for r in recent], requests=[dict(r) for r in requests])

    def congested(self, model, slow_ms):
        with self.db() as db:
            rows = db.execute("""SELECT elapsed, ok FROM api_usage WHERE model=? AND stage='model'
                AND ts>? ORDER BY ts DESC LIMIT 5""", (model, time.time()-300)).fetchall()
        return len(rows) >= 3 and sum(not r["ok"] or r["elapsed"] >= slow_ms for r in rows) >= 3

    def _put(self, chat, sender, kind, title, body):
        if not chat or not sender or not body.strip():
            return
        with self.db() as db:
            db.execute("""INSERT INTO notes(chat,sender,kind,title,body,ts) VALUES(?,?,?,?,?,?)
                       ON CONFLICT(chat,sender,kind,title) DO UPDATE SET body=excluded.body,ts=excluded.ts""",
                       (chat, sender, kind, title, body, time.time()))
            db.execute("""DELETE FROM notes WHERE id IN (SELECT id FROM notes WHERE chat=? AND sender=?
                       AND kind=? ORDER BY ts DESC LIMIT -1 OFFSET 8)""", (chat, sender, kind))

    def preference(self, chat, sender, text):
        self._put(chat, sender, "preference", "偏好", text[:500])

    def summarize(self, chat, sender, question, answer):
        # Local extractive summary, with no extra provider call.
        if not answer or not question or re.search(r"密码|验证码|密钥|sk-|https?://|[0-9]{9,}", question+answer):
            return
        brief = re.split(r"[。！？\n]", answer.strip())[0][:120]
        if not brief:
            return
        with self.db() as db:
            prev = db.execute("SELECT body FROM notes WHERE chat=? AND sender=? AND kind='summary'",
                              (chat, sender)).fetchone()
        lines = (prev[0].splitlines() if prev else []) + [question.replace("\n", " ")[:60]+" → "+brief]
        self._put(chat, sender, "summary", "最近主题", "\n".join(lines[-5:]))

    def recall(self, chat, sender):
        with self.db() as db:
            rows = db.execute("""SELECT title,body FROM notes WHERE chat=? AND sender=? AND kind!='file'
                AND ts>? ORDER BY kind""", (chat, sender, time.time()-90*86400))
            return "\n".join(r[0]+" · "+r[1] for r in rows)[:1600]

    def document(self, chat, sender, name, body):
        if not body or body.startswith("[错误"):
            return
        self._put(chat, sender, "file", os.path.basename(name)[:180], body[:35000])

    def has_document(self, chat, sender, name, min_ts=0.0):
        if not chat or not sender or not name:
            return False
        title = os.path.basename(name)[:180]
        cutoff = max(float(min_ts or 0.0), time.time() - 7 * 86400)
        with self.db() as db:
            row = db.execute("""SELECT 1 FROM notes WHERE chat=? AND sender=? AND kind='file'
                             AND title=? AND ts>=? LIMIT 1""", (chat, sender, title, cutoff)).fetchone()
        return row is not None

    def lookup(self, chat, sender, question, title=None):
        with self.db() as db:
            rows = db.execute("""SELECT * FROM notes WHERE chat=? AND sender=? AND kind='file'
                           AND ts>? ORDER BY ts DESC LIMIT 8""", (chat, sender, time.time()-7*86400)).fetchall()
        if not rows:
            return None
        target_title = os.path.basename(title)[:180] if title else None
        selected = (next((r for r in rows if r["title"] == target_title), None) if target_title
                    else next((r for r in rows if r["title"] in question), None))
        if selected is None and not target_title:
            explicit = re.search(r"文件|附件|文档|报告|表格|论文|研报|合同|上文|第.{1,5}[页章节行列条]|pdf|excel|word|xlsx|xls|docx|csv|刚才的|继续分析", question, re.I)
            continuation = (time.time() - rows[0]["ts"] <= 1800
                            and re.search(r"继续|上一份|这份|这篇|这篇文章|其中|上面|刚才|接着|再总结|再分析|干了啥|讲了啥|写了啥|说了啥|总结|分析|解读", question))
            if not (explicit or continuation):
                return None
            selected = rows[0]
        if selected is None:
            return None
        body = selected["body"]
        if len(body) > 16000:
            terms = {question[i:i+2].lower() for i in range(len(question)-1) if question[i:i+2].strip()} | set(re.findall(r"[a-z0-9]{2,}", question.lower()))
            spans = [body[i:i+1450] for i in range(0, len(body), 1300)]
            scores = [sum(t in spans[i].lower() for t in terms) for i in range(len(spans))]
            chosen = {0, min(1, len(spans)-1), len(spans)-1}
            if max(scores, default=0) > 0:
                for idx in sorted(range(len(spans)), key=lambda i: (-scores[i], i)):
                    if len(chosen) >= 10:
                        break
                    chosen.add(idx)
            else:
                # Cross-lingual summary (e.g. Chinese query on an English PDF): sample front, middle, and conclusion evenly.
                chosen.add(min(2, len(spans)-1))
                step = max(1, len(spans) // 7)
                for idx in range(0, len(spans), step):
                    if len(chosen) >= 10:
                        break
                    chosen.add(idx)
            body = "\n…\n".join(spans[i] for i in sorted(chosen))
        return dict(has_file=True, file_content=body, file_name=selected["title"], ts=selected["ts"])

    def forget(self, chat, sender):
        with self.db() as db:
            db.execute("DELETE FROM image_jobs WHERE chat=? AND sender=?", (chat, sender))
            db.execute("DELETE FROM notes WHERE chat=? AND sender=?", (chat, sender))
            db.execute("DELETE FROM reading_cache WHERE chat=? AND sender=?", (chat, sender))

    def inventory(self):
        with self.db() as db:
            return [dict(row) for row in db.execute("""SELECT id,chat,sender,kind,title,length(body) size,ts
                          FROM notes ORDER BY ts DESC LIMIT 200""")]

    def cleanup(self, days):
        now = time.time()
        with self.db() as db:
            db.execute("DELETE FROM image_jobs WHERE ts<?", (now-30*86400,))
            db.execute("""UPDATE image_jobs SET chat='',sender='',filename='',prompt=''
                          WHERE ts<? AND chat!=''""", (now-3600,))
            db.execute("DELETE FROM ai_events WHERE ts<?", (now-90*86400,))
            db.execute("DELETE FROM api_usage WHERE ts<?", (now-90*86400,))
            db.execute("DELETE FROM reading_events WHERE ts<?", (now-30*86400,))
            db.execute("DELETE FROM picture_stats WHERE ts<?", (now-30*86400,))
            db.execute("DELETE FROM picture_files WHERE ts<?", (now-min(7, days or 7)*86400,))
            db.execute("DELETE FROM reading_cache WHERE ts<?", (now-min(7, days or 7)*86400,))
            db.execute("DELETE FROM chart_jobs WHERE ts<?", (now-30*86400,))
            db.execute("DELETE FROM finance_history WHERE ts<?", (now-30*86400,))
            db.execute("DELETE FROM alerts WHERE state IN ('confirmed','cancelled','expired','uncertain') AND changed<?",
                       (now-30*86400,))
            db.execute("DELETE FROM notes WHERE ts<? OR (kind='file' AND ts<?)",
                       (now-min(days or 90, 90)*86400, now-7*86400))
            db.execute("DELETE FROM web_cache WHERE ts<?", (now-86400,))

    def cache_get(self, key: str, ttl: int = 1800):
        if not key or ttl <= 0:
            return None
        digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:32]
        cutoff = time.time() - ttl
        try:
            with self.db() as db:
                row = db.execute(
                    "SELECT payload FROM web_cache WHERE cache_key=? AND ts>=?",
                    (digest, cutoff),
                ).fetchone()
            return json.loads(row["payload"]) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def cache_put(self, key: str, kind: str, value) -> None:
        if not key or value is None:
            return
        try:
            raw = json.dumps(value, ensure_ascii=False)
            if len(raw) > 250_000:
                return
            digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:32]
            now = time.time()
            with self.db() as db:
                db.execute(
                    "INSERT OR REPLACE INTO web_cache(cache_key, kind, payload, ts) VALUES(?,?,?,?)",
                    (digest, str(kind or "web")[:24], raw, now),
                )
                db.execute(
                    "DELETE FROM web_cache WHERE cache_key IN ("
                    "SELECT cache_key FROM web_cache ORDER BY ts DESC LIMIT -1 OFFSET 400)"
                )
        except (sqlite3.Error, ValueError, TypeError):
            pass

    def finance(self, data):
        with self.db() as db:
            db.execute("INSERT INTO finance_history VALUES(?,?,?,?,?,?,?,?)",
                       (time.time(), data["symbol"][:32], data["start"], data["end"], data["source"][:96],
                        data["change"], data["drawdown"], data["volatility"]))

    def markets(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("""
                SELECT *,ts < (SELECT started FROM finance_rollout WHERE id=1) AS legacy
                FROM finance_history ORDER BY ts DESC LIMIT 16""")]

    def save_chart(self, **job):
        fields = ("symbol", "requested", "actual", "source", "adjustment", "event", "boundary",
                  "points", "status", "reason", "elapsed")
        with self.db() as db:
            db.execute("INSERT INTO chart_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (time.time(), *(job.get(k, 0 if k in ("points", "elapsed") else "") for k in fields)))

    def chart_stats(self, hours, now=None):
        now = time.time() if now is None else now
        interval = (now-hours*3600, now)
        with self.db() as db:
            stats = dict(db.execute("""
                SELECT count(*) AS total, count(CASE WHEN status='sent' THEN 1 END) AS sent,
                    count(CASE WHEN status='blocked' THEN 1 END) AS blocked,
                    count(CASE WHEN status='unconfirmed' THEN 1 END) AS uncertain,
                    count(CASE WHEN adjustment IN ('verified','adjusted','repaired') THEN 1 END) AS adjusted
                FROM chart_jobs WHERE ts>=? AND ts<?""", interval).fetchone())
            stats["recent"] = [dict(r) for r in db.execute("""
                SELECT * FROM chart_jobs WHERE ts>=? AND ts<? ORDER BY ts DESC,rowid DESC LIMIT 30""", interval)]
        return stats
