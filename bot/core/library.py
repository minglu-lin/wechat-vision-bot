"""Scoped, expiring reading cache. Dashboard queries never expose bodies or image bytes."""
import hashlib
import json
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS reading_cache(
 id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT, sender TEXT, kind TEXT, ref TEXT,
 ts REAL, meta TEXT, payload TEXT, UNIQUE(chat,sender,kind,ref));
CREATE INDEX IF NOT EXISTS reading_owner ON reading_cache(chat,sender,kind,ts);
CREATE TABLE IF NOT EXISTS reading_events(
 ts REAL, kind TEXT, status TEXT, source TEXT, elapsed INTEGER, hit INTEGER, tokens INTEGER);
CREATE INDEX IF NOT EXISTS reading_ts ON reading_events(ts);
"""
TTL = 7*86400
FIELDS = ("title", "author", "date", "status", "source", "chars", "image_count", "read_images",
          "width", "height", "quality", "parts", "model", "reason", "type", "length")


def reference(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


class Library:
    def __init__(self, store):
        self.store = store

    def recent(self, owner, kind, ref=None, age=TTL):
        if not self.store or not all(owner):
            return []
        with self.store.db() as db:
            rows = db.execute("""SELECT payload FROM reading_cache WHERE chat=? AND sender=? AND kind=?
                              AND ts>? AND (? IS NULL OR ref=?) ORDER BY ts DESC LIMIT 8""",
                              (*owner, kind, time.time()-age, ref, ref))
            return [json.loads(r[0]) for r in rows if r[0]]

    def save(self, owner, kind, ref, item, expected=None):
        if not self.store or not all(owner):
            return
        payload = json.dumps(item, ensure_ascii=False)
        meta = json.dumps(dict(reloadable=bool(item.get("url")), **{k: item[k] for k in FIELDS if k in item}),
                          ensure_ascii=False)
        with self.store.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if expected:
                if not db.execute("UPDATE reading_cache SET ts=?,meta=?,payload=? WHERE id=? AND ts=?",
                                  (time.time(), meta, payload, *expected)).rowcount:
                    raise ValueError("记录已变化")
                return
            db.execute("""INSERT INTO reading_cache(chat,sender,kind,ref,ts,meta,payload) VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(chat,sender,kind,ref) DO UPDATE SET ts=excluded.ts,meta=excluded.meta,
                       payload=excluded.payload""", (*owner, kind, ref, time.time(), meta, payload))
            db.execute("""DELETE FROM reading_cache WHERE id IN (SELECT id FROM reading_cache WHERE
                       chat=? AND sender=? AND kind=? ORDER BY ts DESC LIMIT -1 OFFSET 12)""", (*owner, kind))

    def record(self, kind, status, source="", start=None, hit=False, tokens=None):
        if self.store:
            with self.store.db() as db:
                db.execute("INSERT INTO reading_events VALUES(?,?,?,?,?,?,?)",
                           (time.time(), kind, status, source, int((time.monotonic()-start)*1000) if start else 0,
                            int(hit), tokens))

    def snapshot(self, now, hours):
        out = {}
        with self.store.db() as db:
            for kind in ("article", "picture"):
                items = [dict(id=r["id"], ts=r["ts"], chat=r["chat"], sender=r["sender"], **json.loads(r["meta"]))
                         for r in db.execute("""SELECT id,ts,chat,sender,meta FROM reading_cache
                            WHERE kind=? AND ts>? ORDER BY ts DESC LIMIT 100""", (kind, now-TTL))]
                summary = [dict(row) for row in db.execute("""SELECT status,source,count(*) n,sum(hit) hits,
                           sum(elapsed) elapsed,sum(tokens) tokens,count(tokens) reported FROM reading_events
                           WHERE kind=? AND ts>=? AND ts<? GROUP BY status,source""", (kind, now-hours*3600, now))]
                out[kind] = dict(items=items, summary=summary)
        return out

    def manage(self, action, ident, ts):
        with self.store.db() as db:
            row = db.execute("SELECT * FROM reading_cache WHERE id=? AND ts=?", (ident, ts)).fetchone()
            if not row:
                raise ValueError("记录不存在")
            if action == "reading_delete":
                if not db.execute("DELETE FROM reading_cache WHERE id=? AND ts=?", (ident, ts)).rowcount:
                    raise ValueError("记录已变化")
                return
        item = json.loads(row["payload"])
        owner = row["chat"], row["sender"]
        if action == "reading_clear":
            item = {k: item[k] for k in ("title", "author", "date", "url", "width", "height", "type", "source") if k in item}
            item["status"] = "cleared"
        elif action == "reading_reload" and row["kind"] == "article" and item.get("url"):
            from .articles import fetch, matches, official_page
            start = time.monotonic()
            publisher = item.get("source") == "publisher"
            fresh = (official_page(dict(title=item["title"], source="财联社"), item["url"])
                     if publisher else fetch(item["url"], timeout=6))
            if not fresh or not fresh["success"] or (item.get("title") and not matches({"title": item["title"], "source": item.get("author")}, fresh)):
                raise ValueError("未能核实原文")
            item = dict(fresh, chars=len(fresh["body"]), source="publisher" if publisher else "reload", read_images=0)
            self.record("article", item["status"], "reload", start)
        else:
            raise ValueError("不支持此操作")
        self.save(owner, row["kind"], row["ref"], item, expected=(ident, ts))
