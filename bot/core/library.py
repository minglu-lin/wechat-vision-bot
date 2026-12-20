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
CREATE TABLE IF NOT EXISTS picture_files(
 cache_id INTEGER, fingerprint TEXT, ts REAL, source TEXT, data BLOB, PRIMARY KEY(cache_id,fingerprint));
CREATE INDEX IF NOT EXISTS picture_lookup ON picture_files(fingerprint);
CREATE TRIGGER IF NOT EXISTS picture_expire AFTER DELETE ON reading_cache BEGIN
 DELETE FROM picture_files WHERE cache_id=OLD.id;
END;
CREATE TABLE IF NOT EXISTS picture_stats(
 ts REAL, source TEXT, result TEXT, clarity INTEGER, ocr TEXT, conflicts INTEGER, zooms INTEGER, parts INTEGER);
CREATE INDEX IF NOT EXISTS picture_time ON picture_stats(ts);
"""
TTL = 7*86400
FIELDS = ("title", "author", "date", "status", "source", "chars", "image_count", "read_images",
          "width", "height", "quality", "parts", "model", "reason", "type", "length",
          "numeric_count", "gpt_matched", "final_matched", "clarity", "ocr", "ocr_confidence", "conflicts", "zooms", "acquisition", "original_size")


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

    def original(self, owner, fingerprint):
        if not self.store or not all(owner):
            return None
        with self.store.db() as db:
            return db.execute("""SELECT f.source,f.data FROM picture_files f JOIN reading_cache c ON f.cache_id=c.id
                               WHERE c.chat=? AND c.sender=? AND c.kind='picture' AND f.fingerprint=?
                               AND f.ts>? ORDER BY f.ts DESC LIMIT 1""", (*owner, fingerprint, time.time()-TTL)).fetchone()

    def save(self, owner, kind, ref, item, expected=None, assets=()):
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
                if item.get("status") == "cleared":
                    db.execute("DELETE FROM picture_files WHERE cache_id=?", (expected[0],))
                return
            db.execute("""INSERT INTO reading_cache(chat,sender,kind,ref,ts,meta,payload) VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(chat,sender,kind,ref) DO UPDATE SET ts=excluded.ts,meta=excluded.meta,
                       payload=excluded.payload""", (*owner, kind, ref, time.time(), meta, payload))
            if assets and kind == "picture":
                ident = db.execute("SELECT id FROM reading_cache WHERE chat=? AND sender=? AND kind=? AND ref=?",
                                   (*owner, kind, ref)).fetchone()[0]
                for fingerprint, source, data in assets:
                    if data and len(data) <= 12*1024*1024:
                        db.execute("INSERT OR REPLACE INTO picture_files VALUES(?,?,?,?,?)",
                                   (ident, fingerprint, time.time(), source, data))
                # Evict oldest pixels independently of cached text and per-chat limits.
                total = 0
                for row in db.execute("SELECT rowid,length(data) FROM picture_files ORDER BY ts DESC").fetchall():
                    total += row[1]
                    if total > 96*1024*1024:
                        db.execute("DELETE FROM picture_files WHERE rowid=?", (row[0],))
            db.execute("""DELETE FROM reading_cache WHERE id IN (SELECT id FROM reading_cache WHERE
                       chat=? AND sender=? AND kind=? ORDER BY ts DESC LIMIT -1 OFFSET 12)""", (*owner, kind))

    def record(self, kind, status, source="", start=None, hit=False, tokens=None):
        if self.store:
            with self.store.db() as db:
                db.execute("INSERT INTO reading_events VALUES(?,?,?,?,?,?,?)",
                           (time.time(), kind, status, source, int((time.monotonic()-start)*1000) if start else 0,
                            int(hit), tokens))

    def diagnostics(self, frames):
        if self.store and frames:
            with self.store.db() as db:
                db.executemany("INSERT INTO picture_stats VALUES(?,?,?,?,?,?,?,?)",
                               [(time.time(), f["source"], f["acquisition"], f["clarity"], f["ocr"],
                                 f["conflicts"], f["zooms"], f["parts"]) for f in frames])

    def snapshot(self, now, hours):
        out = {}
        with self.store.db() as db:
            for kind in ("article", "picture"):
                items = [dict(id=r["id"], ts=r["ts"], chat=r["chat"], sender=r["sender"], **json.loads(r["meta"]))
                         for r in db.execute("""SELECT id,ts,chat,sender,meta FROM reading_cache
                            WHERE kind=? AND ts>? ORDER BY ts DESC LIMIT 100""", (kind, now-TTL))]
                summary = [dict(row) for row in db.execute("""SELECT status,source,count(*) n,sum(hit) hits,
                           sum(elapsed) elapsed,sum(tokens) tokens,count(tokens) reported FROM reading_events
                           WHERE kind=? AND ts>=? AND ts<=? GROUP BY status,source""", (kind, now-hours*3600, now))]
                out[kind] = dict(items=items, summary=summary)
            out["picture"]["detail"] = [dict(row) for row in db.execute("""
                SELECT source,result,ocr,count(*) n, sum(clarity) clarity, sum(clarity<45) low,
                       sum(conflicts) conflicts,sum(zooms) zooms,sum(parts) parts
                FROM picture_stats WHERE ts>=? AND ts<=? GROUP BY source,result,ocr""", (now-hours*3600, now))]
            out["picture"]["saved"] = dict(db.execute("""
                SELECT count(*) n,coalesce(sum(length(data)),0) bytes FROM picture_files WHERE ts>?""",
                (now-TTL,)).fetchone())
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
