"""SQLite quality records. Preserve full evidence and expose searchable columns."""
import json
from pathlib import Path
import re
import sqlite3
import time

# One row per recording. Keep the supporting evidence (including future fields)
# in the same row as its indexed, SQL-queryable attributes.
FIELDS = {
    "audio_quality": "lufs REAL, peak REAL, lra REAL, silence_s REAL, flags TEXT, error TEXT",
    "article_comparisons": "baseline INTEGER, current INTEGER, match REAL, title TEXT, candidates INTEGER, error TEXT",
    "revision_audits": "revision INTEGER, reason TEXT",
    "discovery_reviews": "decision TEXT, wikidata TEXT, sha TEXT",
}
PREFIX = {"audio": "audio_quality", "text": "article_comparisons",
          "audit": "revision_audits", "review": "revision_audits",
          "wd-review": "discovery_reviews"}


def schema(db):
    for table, spec in FIELDS.items():
        columns = []
        for field in (spec + ", checked INTEGER").split(", "):
            name, kind = field.split()
            columns.append(f"{name} {kind} AS (json_extract(evidence,'$.{name}'))")
        db.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            record_key TEXT PRIMARY KEY, pageid INTEGER NOT NULL,
            evidence TEXT NOT NULL CHECK(json_valid(evidence)), {','.join(columns)})""")
        db.execute(f"CREATE INDEX IF NOT EXISTS {table}_pid ON {table}(pageid)")
    db.execute("""CREATE TABLE IF NOT EXISTS speech_detection (
        pageid INTEGER PRIMARY KEY, evidence TEXT NOT NULL CHECK(json_valid(evidence)),
        checked REAL AS (json_extract(evidence,'$.at')),
        classification TEXT AS (json_extract(evidence,'$.signal[0]')),
        reason TEXT AS (json_extract(evidence,'$.signal[1]')))""")
    db.execute("CREATE INDEX IF NOT EXISTS speech_class ON speech_detection(classification)")
    db.execute("""CREATE TABLE IF NOT EXISTS discovery_candidates (
        source TEXT NOT NULL, pageid INTEGER NOT NULL,
        evidence TEXT NOT NULL CHECK(json_valid(evidence)),
        article TEXT AS (json_extract(evidence,'$.article')),
        filename TEXT AS (json_extract(evidence,'$.file')),
        wikidata TEXT AS (json_extract(evidence,'$.wikidata')),
        sha TEXT AS (json_extract(evidence,'$.sha')),
        classification TEXT AS (json_extract(evidence,'$.signal[0]')),
        reason TEXT AS (json_extract(evidence,'$.signal[1]')),
        PRIMARY KEY(source,pageid))""")
    db.execute("""CREATE TABLE IF NOT EXISTS quality_state (
        record_key TEXT PRIMARY KEY, data TEXT NOT NULL CHECK(json_valid(data)))""")


def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def location(key):
    m = re.fullmatch(r"(audio|text|audit|review|wd-review)-(\d+)(?:-.*)?", key)
    return (PREFIX[m[1]], int(m[2])) if m else (None, None)


def _write(db, key, data):
    table, pid = location(key)
    if table:
        db.execute(f"INSERT OR REPLACE INTO {table}(record_key,pageid,evidence) VALUES(?,?,?)",
                   (key, pid, encode(data)))
        return
    state = dict(data)
    if "results" in state:
        results = state["results"]
        state["results"] = {}
        if key == "speech":
            db.executemany("""INSERT INTO speech_detection(pageid,evidence) VALUES(?,?)
                ON CONFLICT(pageid) DO UPDATE SET evidence=excluded.evidence
                WHERE evidence<>excluded.evidence""",
                           ((int(k), encode(v)) for k, v in results.items()))
        else:
            db.execute("DELETE FROM discovery_candidates WHERE source=?", (key,))
            db.executemany("INSERT INTO discovery_candidates(source,pageid,evidence) VALUES(?,?,?)",
                           ((key, int(k), encode(v)) for k, v in results.items()))
    db.execute("INSERT OR REPLACE INTO quality_state VALUES(?,?)", (key, encode(state)))


def _read(db, key):
    table, _ = location(key)
    if table:
        row = db.execute(f"SELECT evidence FROM {table} WHERE record_key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}
    row = db.execute("SELECT data FROM quality_state WHERE record_key=?", (key,)).fetchone()
    data = json.loads(row[0]) if row else {}
    if "results" in data:
        if key == "speech":
            rows = db.execute("SELECT pageid,evidence FROM speech_detection")
        else:
            rows = db.execute("SELECT pageid,evidence FROM discovery_candidates WHERE source=?", (key,))
        data["results"] = {str(pid): json.loads(value) for pid, value in rows}
    return data


def migrate(db, directory):
    """Import once under a write lock. Any corrupt or lossy record aborts the whole import."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='quality_state'").fetchone():
        if db.execute("SELECT 1 FROM quality_state WHERE record_key='migration-v1'").fetchone():
            return
    with db:
        db.execute("BEGIN IMMEDIATE")
        schema(db)
        if db.execute("SELECT 1 FROM quality_state WHERE record_key='migration-v1'").fetchone():
            return
        paths = sorted((Path(directory) / "quality").glob("*.json"))
        for path in paths:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Invalid quality record " + path.name)
            _write(db, path.stem, data)
            if _read(db, path.stem) != data:
                raise ValueError("Quality import mismatch " + path.name)
        _write(db, "migration-v1", dict(checked=int(time.time()), files=len(paths)))


def connection(cfg):
    # Reuse one connection per command, especially for the dashboard and site render.
    path = str(getattr(cfg, "db_path", None) or Path(cfg.data_dir) / "spokenpod.db")
    cached = getattr(cfg, "_quality_connection", None)
    if cached and cached[0] == path:
        return cached[1]
    db = sqlite3.connect(path, timeout=30)
    try:
        migrate(db, cfg.data_dir)
    except Exception:
        db.close()
        raise
    cfg._quality_connection = (path, db)
    return db


def read(cfg, key):
    db = connection(cfg)
    with db:
        db.execute("BEGIN")
        return _read(db, key)


def save(cfg, key, data):
    db = connection(cfg)
    with db:
        _write(db, key, dict(data, checked=int(time.time())))


def remove(cfg, key):
    db = connection(cfg)
    with db:
        db.execute("DELETE FROM quality_state WHERE record_key=?", (key,))
        db.execute("DELETE FROM discovery_candidates WHERE source=?", (key,))
