"""The index and the cache: one SQLite file in WAL mode, and a content-addressed folder of blobs.

Tables:
  gifs      every GIF ever found: where it came from, its renditions, title, tags, the judges' caption and best score,
            its perceptual hash and how often it was picked.
  gifs_fts  FTS5 over title, tags, caption and the queries that found or picked it: the `cache` provider searches it.
  hits      (query, gif) -> the judges' score for that query, and picks.
  results   a ranked result list per (query, providers, mode, smart), with a TTL: a repeated search is one lookup.
  plans     the planner's phrasings per query.
  blobs     key -> sha256 of a file under blobs/; source media, judge strips, previews and built GIFs. The least
            recently used are evicted past --cache-size.
  searches  search_id -> query, so /v1/picked can find the query.
"""

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS gifs (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    source_id TEXT NOT NULL,
    page_url TEXT,
    title TEXT,
    tags TEXT,
    caption TEXT,
    media TEXT,
    width INTEGER,
    height INTEGER,
    duration REAL,
    phash INTEGER,
    judged REAL,
    picks INTEGER NOT NULL DEFAULT 0,
    added REAL,
    used REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS gifs_fts USING fts5(title, tags, caption, queries, tokenize='porter unicode61');
CREATE TABLE IF NOT EXISTS hits (
    query TEXT NOT NULL,
    gif TEXT NOT NULL,
    score REAL,
    picks INTEGER NOT NULL DEFAULT 0,
    ts REAL,
    PRIMARY KEY (query, gif)
);
CREATE INDEX IF NOT EXISTS hits_gif ON hits(gif);
CREATE TABLE IF NOT EXISTS results (
    key TEXT PRIMARY KEY,
    query TEXT,
    created REAL,
    plan TEXT,
    ids TEXT,
    scores TEXT,
    warnings TEXT,
    state TEXT
);
CREATE TABLE IF NOT EXISTS plans (query TEXT PRIMARY KEY, plan TEXT, created REAL);
CREATE TABLE IF NOT EXISTS blobs (key TEXT PRIMARY KEY, sha TEXT NOT NULL, bytes INTEGER NOT NULL, used REAL);
CREATE INDEX IF NOT EXISTS blobs_used ON blobs(used);
CREATE INDEX IF NOT EXISTS blobs_sha ON blobs(sha);
CREATE TABLE IF NOT EXISTS searches (id TEXT PRIMARY KEY, query TEXT, ts REAL);
"""

GIF_COLUMNS = ("id", "provider", "source_id", "page_url", "title", "tags", "caption", "media", "width", "height",
               "duration", "phash", "judged", "picks", "added", "used")


def fts_query(text: str, any_word=False) -> str:
    """FTS5 MATCH text for free text: each word quoted (so nothing in it is FTS syntax), all of them required."""
    words = [w for w in re.findall(r"\w+", text.lower()) if len(w) > 1 or w.isdigit()][:8]
    if not words:
        return ""
    joiner = " OR " if any_word else " "
    return joiner.join(f'"{w}"' for w in words)


class Store:
    def __init__(self, data_dir, cache_bytes=2 * 1024**3, results_ttl=3 * 86400):
        self.dir = Path(data_dir).expanduser()
        self.blob_dir = self.dir / "blobs"
        self.blob_dir.mkdir(parents=True, exist_ok=True)
        self.cache_bytes = cache_bytes
        self.results_ttl = results_ttl
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(self.dir / "index.sqlite3"), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        row = self.db.execute("SELECT COALESCE(SUM(bytes), 0) FROM (SELECT DISTINCT sha, bytes FROM blobs)").fetchone()
        self.blob_total = row[0]
        self._evicting = False

    def close(self):
        with self.lock:
            self.db.close()

    def _tx(self, fn):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                result = fn(self.db)
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")
            return result

    # -- gifs

    def count(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM gifs").fetchone()[0]

    def get(self, gif_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM gifs WHERE id = ?", (gif_id,)).fetchone()
        return _gif(row) if row else None

    def get_many(self, ids) -> dict:
        ids = list(ids)
        if not ids:
            return {}
        with self.lock:
            rows = self.db.execute(f"SELECT * FROM gifs WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
        return {row["id"]: _gif(row) for row in rows}

    def upsert(self, gif: dict):
        """Adds a GIF or refreshes what a source says about it; keeps captions, scores and picks already known."""
        def run(db):
            now = time.time()
            old = db.execute("SELECT rowid, * FROM gifs WHERE id = ?", (gif["id"],)).fetchone()
            if old is None:
                values = {c: gif.get(c) for c in GIF_COLUMNS}
                values["media"] = json.dumps(gif.get("media") or {})
                values["tags"] = _tags_text(gif.get("tags"))
                values["picks"] = 0
                values["added"] = values["used"] = now
                db.execute(f"INSERT INTO gifs ({','.join(GIF_COLUMNS)}) VALUES ({','.join('?' * len(GIF_COLUMNS))})",
                           [values[c] for c in GIF_COLUMNS])
            else:
                db.execute("""UPDATE gifs SET page_url = COALESCE(?, page_url), title = COALESCE(NULLIF(?, ''), title),
                              tags = COALESCE(NULLIF(?, ''), tags), media = ?, width = COALESCE(?, width),
                              height = COALESCE(?, height), duration = COALESCE(?, duration),
                              phash = COALESCE(?, phash), caption = COALESCE(?, caption), used = ? WHERE id = ?""",
                           (gif.get("page_url"), gif.get("title"), _tags_text(gif.get("tags")),
                            json.dumps(_merge_media(json.loads(old["media"] or "{}"), gif.get("media") or {})),
                            gif.get("width"), gif.get("height"), gif.get("duration"), gif.get("phash"),
                            gif.get("caption"), now, gif["id"]))
            self._reindex(db, gif["id"])
        self._tx(run)

    def note(self, gif_id, query=None, score=None, caption=None, picked=False):
        """Records what the judges said about a GIF for a query, or that it was picked."""
        def run(db):
            now = time.time()
            if caption:
                db.execute("UPDATE gifs SET caption = ? WHERE id = ?", (caption[:200], gif_id))
            if score is not None:
                db.execute("UPDATE gifs SET judged = MAX(COALESCE(judged, 0), ?) WHERE id = ?", (score, gif_id))
            if picked:
                db.execute("UPDATE gifs SET picks = picks + 1, used = ? WHERE id = ?", (now, gif_id))
            if query:
                db.execute("""INSERT INTO hits (query, gif, score, picks, ts) VALUES (?, ?, ?, ?, ?)
                              ON CONFLICT(query, gif) DO UPDATE SET score = COALESCE(excluded.score, hits.score),
                              picks = hits.picks + excluded.picks, ts = excluded.ts""",
                           (query, gif_id, score, 1 if picked else 0, now))
            self._reindex(db, gif_id)
        self._tx(run)

    def note_many(self, notes):
        """[(gif_id, query, score, caption)] in one transaction."""
        def run(db):
            now = time.time()
            for gif_id, query, score, caption in notes:
                if not db.execute("SELECT 1 FROM gifs WHERE id = ?", (gif_id,)).fetchone():
                    continue
                if caption:
                    db.execute("UPDATE gifs SET caption = ? WHERE id = ?", (caption[:200], gif_id))
                if score is not None:
                    db.execute("UPDATE gifs SET judged = MAX(COALESCE(judged, 0), ?) WHERE id = ?", (score, gif_id))
                if query:
                    db.execute("""INSERT INTO hits (query, gif, score, picks, ts) VALUES (?, ?, ?, 0, ?)
                                  ON CONFLICT(query, gif) DO UPDATE SET score = COALESCE(excluded.score, hits.score),
                                  ts = excluded.ts""", (query, gif_id, score, now))
                self._reindex(db, gif_id)
        self._tx(run)

    def _reindex(self, db, gif_id):
        row = db.execute("SELECT rowid, title, tags, caption FROM gifs WHERE id = ?", (gif_id,)).fetchone()
        if row is None:
            return
        queries = " ".join(r[0] for r in db.execute(
            "SELECT query FROM hits WHERE gif = ? AND (picks > 0 OR score >= 0.6) ORDER BY picks DESC, score DESC "
            "LIMIT 20", (gif_id,)))
        db.execute("DELETE FROM gifs_fts WHERE rowid = ?", (row["rowid"],))
        db.execute("INSERT INTO gifs_fts (rowid, title, tags, caption, queries) VALUES (?, ?, ?, ?, ?)",
                   (row["rowid"], row["title"] or "", row["tags"] or "", row["caption"] or "", queries))

    def hits_for(self, query, ids) -> dict:
        """gif id -> (score, picks) for one query."""
        ids = list(ids)
        if not ids:
            return {}
        with self.lock:
            rows = self.db.execute(f"SELECT gif, score, picks FROM hits WHERE query = ? AND gif IN "
                                   f"({','.join('?' * len(ids))})", [query] + ids).fetchall()
        return {r["gif"]: (r["score"], r["picks"]) for r in rows}

    def search_index(self, text, limit=24, offset=0):
        """GIFs whose title, tags, caption or past queries contain every word of `text`, best first."""
        match = fts_query(text)
        if not match:
            return []
        with self.lock:
            rows = self.db.execute(
                """SELECT g.*, bm25(gifs_fts, 1.0, 1.0, 1.5, 2.5) AS rank FROM gifs_fts
                   JOIN gifs g ON g.rowid = gifs_fts.rowid
                   WHERE gifs_fts MATCH ? ORDER BY rank - 0.3 * g.picks - 2.0 * COALESCE(g.judged, 0)
                   LIMIT ? OFFSET ?""", (match, limit, offset)).fetchall()
        return [_gif(row) for row in rows]

    def top_tags(self, limit=50, exclude=()):
        """The commonest tags in the index, for crawling outward from what is already there."""
        counts = {}
        with self.lock:
            for (tags,) in self.db.execute("SELECT tags FROM gifs WHERE tags IS NOT NULL AND tags != ''"):
                for tag in tags.split(","):
                    tag = tag.strip().lower()
                    if 2 < len(tag) < 40 and tag not in exclude:
                        counts[tag] = counts.get(tag, 0) + 1
        return [t for t, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]

    # -- result lists

    def get_results(self, key):
        with self.lock:
            row = self.db.execute("SELECT * FROM results WHERE key = ?", (key,)).fetchone()
        if row is None or time.time() - row["created"] > self.results_ttl:
            return None
        return {"key": key, "query": row["query"], "created": row["created"], "plan": json.loads(row["plan"]),
                "ids": json.loads(row["ids"]), "scores": json.loads(row["scores"]),
                "warnings": json.loads(row["warnings"]), "state": json.loads(row["state"])}

    def put_results(self, entry):
        with self.lock:
            self.db.execute("""INSERT OR REPLACE INTO results (key, query, created, plan, ids, scores, warnings, state)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (entry["key"], entry["query"], entry.get("created") or time.time(),
                             json.dumps(entry["plan"]), json.dumps(entry["ids"]), json.dumps(entry["scores"]),
                             json.dumps(entry.get("warnings") or []), json.dumps(entry.get("state") or {})))

    def results_for_query(self, query):
        with self.lock:
            keys = [r[0] for r in self.db.execute("SELECT key FROM results WHERE query = ?", (query,))]
        return [e for e in (self.get_results(k) for k in keys) if e]

    def prune(self):
        cutoff = time.time() - self.results_ttl
        with self.lock:
            self.db.execute("DELETE FROM results WHERE created < ?", (cutoff,))
            self.db.execute("DELETE FROM searches WHERE ts < ?", (time.time() - 7 * 86400,))

    # -- plans and searches

    def get_plan(self, query, ttl=30 * 86400):
        with self.lock:
            row = self.db.execute("SELECT plan, created FROM plans WHERE query = ?", (query,)).fetchone()
        if row and time.time() - row["created"] < ttl:
            return json.loads(row["plan"])
        return None

    def put_plan(self, query, plan):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO plans (query, plan, created) VALUES (?, ?, ?)",
                            (query, json.dumps(plan), time.time()))

    def put_search(self, search_id, query):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO searches (id, query, ts) VALUES (?, ?, ?)",
                            (search_id, query, time.time()))

    def search_query(self, search_id):
        with self.lock:
            row = self.db.execute("SELECT query FROM searches WHERE id = ?", (search_id,)).fetchone()
        return row[0] if row else None

    # -- blobs

    def _blob_path(self, sha) -> Path:
        return self.blob_dir / sha[:2] / sha

    def blob_path(self, key):
        """The file for a key, or None. Marks it used."""
        with self.lock:
            row = self.db.execute("SELECT sha FROM blobs WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            path = self._blob_path(row["sha"])
            if not path.exists():
                self.db.execute("DELETE FROM blobs WHERE key = ?", (key,))
                return None
            self.db.execute("UPDATE blobs SET used = ? WHERE key = ?", (time.time(), key))
        return path

    def blob_sha(self, key):
        with self.lock:
            row = self.db.execute("SELECT sha FROM blobs WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def get_blob(self, key):
        path = self.blob_path(key)
        if path is None:
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def has_blobs(self, keys) -> set:
        keys = list(keys)
        if not keys:
            return set()
        with self.lock:
            rows = self.db.execute(f"SELECT key FROM blobs WHERE key IN ({','.join('?' * len(keys))})", keys)
            return {r[0] for r in rows}

    def put_blob(self, key, data: bytes) -> Path:
        sha = hashlib.sha256(data).hexdigest()
        path = self._blob_path(sha)
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
            os.replace(tmp, path)
        with self.lock:
            known = self.db.execute("SELECT 1 FROM blobs WHERE sha = ? LIMIT 1", (sha,)).fetchone()
            old = self.db.execute("SELECT sha, bytes FROM blobs WHERE key = ?", (key,)).fetchone()
            self.db.execute("INSERT OR REPLACE INTO blobs (key, sha, bytes, used) VALUES (?, ?, ?, ?)",
                            (key, sha, len(data), time.time()))
            if not known:
                self.blob_total += len(data)
            if old and old["sha"] != sha:
                self._drop_if_orphan(old["sha"], old["bytes"])
        if self.blob_total > self.cache_bytes:
            self.evict()
        return path

    def put_blob_file(self, key, path) -> Path:
        return self.put_blob(key, Path(path).read_bytes())

    def _drop_if_orphan(self, sha, size):
        still = self.db.execute("SELECT 1 FROM blobs WHERE sha = ? LIMIT 1", (sha,)).fetchone()
        if not still:
            self._blob_path(sha).unlink(missing_ok=True)
            self.blob_total -= size

    def evict(self, target=None):
        """Drops the least recently used blobs until the store is under 90% of its size."""
        target = target if target is not None else int(self.cache_bytes * 0.9)
        with self.lock:
            if self._evicting:
                return
            self._evicting = True
            try:
                while self.blob_total > target:
                    rows = self.db.execute("SELECT key, sha, bytes FROM blobs ORDER BY used LIMIT 200").fetchall()
                    if not rows:
                        break
                    for row in rows:
                        self.db.execute("DELETE FROM blobs WHERE key = ?", (row["key"],))
                        self._drop_if_orphan(row["sha"], row["bytes"])
                        if self.blob_total <= target:
                            break
            finally:
                self._evicting = False


def _tags_text(tags) -> str:
    if not tags:
        return ""
    if isinstance(tags, str):
        return tags
    seen, out = set(), []
    for tag in tags:
        tag = str(tag).strip().lstrip("#")
        if tag and tag.lower() not in seen:
            seen.add(tag.lower())
            out.append(tag[:60])
    return ", ".join(out[:30])


def _merge_media(old: dict, new: dict) -> dict:
    merged = dict(old)
    merged.update({k: v for k, v in new.items() if v})
    return merged


def _gif(row) -> dict:
    gif = {c: row[c] for c in GIF_COLUMNS}
    gif["media"] = json.loads(gif["media"] or "{}")
    gif["tags"] = [t.strip() for t in (gif["tags"] or "").split(",") if t.strip()]
    return gif
