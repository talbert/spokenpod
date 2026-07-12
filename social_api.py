#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
social_api.py -- votes and comments for spokenpod, as a tiny WSGI app.

Runs under Apache mod_wsgi (libapache2-mod-wsgi-py3) next to the static site.
Owns its own SQLite database; never touches the pipeline's catalog except for
read-only "is this a published episode?" checks. The static site works fine
without this service (its JS hides the widgets when the API is absent).

Auth model (deliberate):
  * No accounts. Votes are deduplicated per browser via a client-generated
    localStorage token (UNIQUE(pageid, client_id)); clearing storage lets a
    person vote again. This is honor-system scoring for a small community,
    not a ballot box, and the README says so.
  * Comments are pre-moderated by default: nothing appears publicly until
    `social_api.py approve` (run as www-data). Set moderation=post to flip.
  * Spam gates: a honeypot field (silently accepted and dropped), a minimum
    form age, per-IP-hash hourly rate limits, and a no-links rule.
  * Privacy: raw IPs are never stored; only sha256(salt + ip) truncated to
    24 hex chars, enough to rate-limit and bulk-delete a spammer.

Security notes (CSS):
  * CWE-89: every query is parameterized.
  * CWE-79: comment bodies are stored raw and returned as JSON; the site
    renders them with textContent. This API never emits HTML.
  * CWE-352: POSTs with an Origin header must match the request Host.
  * CWE-400: request bodies are capped at 16 KB; list responses are capped.

Endpoints (mounted at, e.g., /podcast/api via WSGIScriptAlias):
  GET  /votes            -> {"<pid>": [up, down, approved_comments], ...}
  GET  /votes/<pid>      -> {"up": n, "down": n, "comments": n}
  POST /vote             {"pid": int, "client": str, "value": 1|-1|0}
                         -> {"up": n, "down": n, "mine": v}   (0 retracts)
  GET  /comments/<pid>   -> [{"name": str, "body": str, "at": iso}, ...]
  POST /comment          {"pid", "name", "body", "website", "t"}
                         -> {"status": "pending"|"visible"}

CLI (run as the database owner, normally: sudo -u www-data python3
social_api.py -c /etc/spokenpod/config.ini <command>):
  init | pending | approve ID.. | reject ID.. | delete ID.. |
  comments PID | stats | selftest
"""

from __future__ import annotations

import argparse
import configparser
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

MAX_BODY_BYTES = 16 * 1024
LIST_CAP = 500
MIN_FORM_AGE_MS = 4000
MAX_FORM_AGE_MS = 7 * 24 * 3600 * 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS votes (
    pageid     INTEGER NOT NULL,
    client_id  TEXT    NOT NULL,
    value      INTEGER NOT NULL CHECK (value IN (1, -1)),
    created_at INTEGER NOT NULL,           -- unix epoch seconds
    ip_hash    TEXT    NOT NULL,
    UNIQUE (pageid, client_id)
);
CREATE INDEX IF NOT EXISTS idx_votes_page ON votes(pageid);
CREATE INDEX IF NOT EXISTS idx_votes_ip   ON votes(ip_hash, created_at);
CREATE TABLE IF NOT EXISTS comments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pageid     INTEGER NOT NULL,
    name       TEXT    NOT NULL,
    body       TEXT    NOT NULL,
    created_at INTEGER NOT NULL,
    ip_hash    TEXT    NOT NULL,
    status     TEXT    NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'approved', 'deleted'))
);
CREATE INDEX IF NOT EXISTS idx_comments_page ON comments(pageid, status);
CREATE INDEX IF NOT EXISTS idx_comments_ip   ON comments(ip_hash, created_at);
"""

_LINK_RE = re.compile(r"(https?://|www\.)", re.IGNORECASE)


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class State:
    """Configuration + database paths, loaded once per process."""

    def __init__(self, config_path: str):
        cp = configparser.ConfigParser(interpolation=None)
        if not cp.read(config_path, encoding="utf-8"):
            raise RuntimeError("cannot read config file: " + config_path)
        data_dir = (cp.get("paths", "data_dir", fallback="") or "").strip()
        if not data_dir:
            raise RuntimeError("[paths] data_dir missing in " + config_path)

        self.enabled = cp.getboolean("social", "enabled", fallback=True)
        self.salt = (cp.get("social", "salt", fallback="") or "").strip()
        if not self.salt or self.salt == "CHANGE_ME":
            raise RuntimeError("[social] salt must be set to a random string "
                               "(it protects stored IP hashes)")
        self.moderation = (cp.get("social", "moderation", fallback="pre")
                           or "pre").strip().lower()
        if self.moderation not in ("pre", "post"):
            raise RuntimeError("[social] moderation must be 'pre' or 'post'")
        self.allow_links = cp.getboolean("social", "allow_links", fallback=False)
        self.name_max = cp.getint("social", "name_max_len", fallback=40)
        self.body_max = cp.getint("social", "comment_max_len", fallback=2000)
        self.rate_comments = cp.getint("social", "rate_comments_per_hour", fallback=6)
        self.rate_votes = cp.getint("social", "rate_votes_per_hour", fallback=120)
        self.db_path = (cp.get("social", "db_file", fallback="") or "").strip() \
            or os.path.join(data_dir, "social", "interactions.db")
        self.catalog_path = os.path.join(data_dir, "spokenpod.db")

    def db(self) -> sqlite3.Connection:
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.executescript(SCHEMA)
        return conn

    def episode_is_published(self, pageid: int) -> bool:
        try:
            # The pipeline owns a persistent WAL database. Apache's www-data
            # user must not write beside it, so bypass WAL shared-memory setup
            # for this short-lived, read-only publication check.
            cat = sqlite3.connect("file:%s?mode=ro&immutable=1" % self.catalog_path,
                                  uri=True, timeout=5)
        except sqlite3.Error:
            raise ApiError(503, "episode catalog unavailable")
        try:
            row = cat.execute(
                "SELECT 1 FROM episodes WHERE pageid=? AND status='published'",
                (pageid,)).fetchone()
            return row is not None
        except sqlite3.Error:
            raise ApiError(503, "episode catalog unavailable")
        finally:
            cat.close()

    def ip_hash(self, environ: Dict[str, Any]) -> str:
        addr = environ.get("REMOTE_ADDR", "") or "unknown"
        return hashlib.sha256((self.salt + addr).encode("utf-8")).hexdigest()[:24]


_STATE: Optional[State] = None
_STATE_ERROR: Optional[str] = None


def _get_state() -> State:
    global _STATE, _STATE_ERROR
    if _STATE is not None:
        return _STATE
    if _STATE_ERROR is not None:
        raise ApiError(500, _STATE_ERROR)
    path = os.environ.get("SPOKENPOD_CONFIG", "/etc/spokenpod/config.ini")
    try:
        _STATE = State(path)
    except Exception as exc:  # noqa: BLE001 - surface config problems as 500s
        _STATE_ERROR = "social_api misconfigured: %s" % exc
        raise ApiError(500, _STATE_ERROR)
    return _STATE


# --------------------------------------------------------------------------
# Request plumbing
# --------------------------------------------------------------------------

def _read_json(environ: Dict[str, Any]) -> Dict[str, Any]:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    if length > MAX_BODY_BYTES:
        raise ApiError(413, "request body too large")
    raw = environ["wsgi.input"].read(length) if length else b""
    if not raw:
        raise ApiError(400, "empty request body")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "request body is not valid JSON")
    if not isinstance(data, dict):
        raise ApiError(400, "request body must be a JSON object")
    return data


def _check_origin(environ: Dict[str, Any]) -> None:
    """Same-origin gate for state-changing requests (CWE-352). Requests
    without an Origin header (curl, some old clients) are allowed."""
    origin = environ.get("HTTP_ORIGIN", "")
    if not origin:
        return
    host = (environ.get("HTTP_HOST") or "").lower()
    origin_host = (urlparse(origin).netloc or "").lower()
    if not host or origin_host != host:
        raise ApiError(403, "cross-origin request refused")


def _pid_of(data: Dict[str, Any], key: str = "pid") -> int:
    try:
        pid = int(data.get(key))
    except (TypeError, ValueError):
        raise ApiError(400, "pid must be an integer")
    if pid <= 0:
        raise ApiError(400, "pid must be positive")
    return pid


def _rate_limit(conn: sqlite3.Connection, table: str, ip_hash: str,
                per_hour: int) -> None:
    cutoff = int(time.time()) - 3600
    n = conn.execute(
        "SELECT COUNT(*) FROM %s WHERE ip_hash=? AND created_at>?" % table,
        (ip_hash, cutoff)).fetchone()[0]
    if n >= per_hour:
        raise ApiError(429, "rate limit reached; try again later")


# --------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------

def _aggregate(conn: sqlite3.Connection,
               pageid: Optional[int] = None) -> Dict[str, List[int]]:
    where = " WHERE pageid=?" if pageid is not None else ""
    args: Tuple = (pageid,) if pageid is not None else ()
    out: Dict[str, List[int]] = {}
    for row in conn.execute(
            "SELECT pageid, SUM(value=1) up, SUM(value=-1) down "
            "FROM votes%s GROUP BY pageid" % where, args):
        out[str(row["pageid"])] = [int(row["up"] or 0), int(row["down"] or 0), 0]
    for row in conn.execute(
            "SELECT pageid, COUNT(*) n FROM comments "
            "WHERE status='approved'%s GROUP BY pageid"
            % (" AND pageid=?" if pageid is not None else ""), args):
        key = str(row["pageid"])
        out.setdefault(key, [0, 0, 0])[2] = int(row["n"])
    return out


def _handle_get_votes(state: State, pid: Optional[int]) -> Tuple[int, Any]:
    conn = state.db()
    try:
        agg = _aggregate(conn, pid)
    finally:
        conn.close()
    if pid is None:
        return 200, agg
    up, down, n = agg.get(str(pid), [0, 0, 0])
    return 200, {"up": up, "down": down, "comments": n}


def _handle_post_vote(state: State, environ: Dict[str, Any]) -> Tuple[int, Any]:
    _check_origin(environ)
    data = _read_json(environ)
    pid = _pid_of(data)
    client = str(data.get("client") or "").strip()
    if not (1 <= len(client) <= 80):
        raise ApiError(400, "client token missing or too long")
    try:
        value = int(data.get("value"))
    except (TypeError, ValueError):
        raise ApiError(400, "value must be 1, -1, or 0")
    if value not in (1, -1, 0):
        raise ApiError(400, "value must be 1, -1, or 0")
    if not state.episode_is_published(pid):
        raise ApiError(404, "no such episode")
    conn = state.db()
    try:
        ip = state.ip_hash(environ)
        _rate_limit(conn, "votes", ip, state.rate_votes)
        with conn:
            if value == 0:
                conn.execute("DELETE FROM votes WHERE pageid=? AND client_id=?",
                             (pid, client))
            else:
                conn.execute(
                    "INSERT INTO votes (pageid, client_id, value, created_at, ip_hash)"
                    " VALUES (?,?,?,?,?) ON CONFLICT(pageid, client_id) DO UPDATE SET"
                    " value=excluded.value, created_at=excluded.created_at,"
                    " ip_hash=excluded.ip_hash",
                    (pid, client, value, int(time.time()), ip))
        up, down, _ = _aggregate(conn, pid).get(str(pid), [0, 0, 0])
    finally:
        conn.close()
    return 200, {"up": up, "down": down, "mine": value}


def _handle_get_comments(state: State, pid: int) -> Tuple[int, Any]:
    conn = state.db()
    try:
        rows = conn.execute(
            "SELECT name, body, created_at FROM comments "
            "WHERE pageid=? AND status='approved' ORDER BY id ASC LIMIT ?",
            (pid, LIST_CAP)).fetchall()
    finally:
        conn.close()
    return 200, [{"name": r["name"], "body": r["body"],
                  "at": datetime.fromtimestamp(r["created_at"], timezone.utc)
                  .isoformat(timespec="seconds")} for r in rows]


def _handle_post_comment(state: State, environ: Dict[str, Any]) -> Tuple[int, Any]:
    _check_origin(environ)
    data = _read_json(environ)
    pid = _pid_of(data)
    ok_status = "visible" if state.moderation == "post" else "pending"

    # Honeypot: bots fill every field. Pretend success, store nothing.
    if str(data.get("website") or "").strip():
        return 200, {"status": ok_status}

    name = re.sub(r"\s+", " ", str(data.get("name") or "")).strip()
    body = str(data.get("body") or "").replace("\r\n", "\n").strip()
    if not name or len(name) > state.name_max:
        raise ApiError(400, "name is required (max %d chars)" % state.name_max)
    if not body or len(body) > state.body_max:
        raise ApiError(400, "comment is required (max %d chars)" % state.body_max)
    if not state.allow_links and _LINK_RE.search(body + " " + name):
        raise ApiError(400, "links are not allowed in comments")
    try:
        t = int(data.get("t"))
    except (TypeError, ValueError):
        raise ApiError(400, "form token missing")
    age = int(time.time() * 1000) - t
    if age < MIN_FORM_AGE_MS or age > MAX_FORM_AGE_MS:
        raise ApiError(400, "form submitted too quickly; please try again")
    if not state.episode_is_published(pid):
        raise ApiError(404, "no such episode")

    conn = state.db()
    try:
        ip = state.ip_hash(environ)
        _rate_limit(conn, "comments", ip, state.rate_comments)
        status = "approved" if state.moderation == "post" else "pending"
        with conn:
            conn.execute(
                "INSERT INTO comments (pageid, name, body, created_at, ip_hash, status)"
                " VALUES (?,?,?,?,?,?)",
                (pid, name, body, int(time.time()), ip, status))
    finally:
        conn.close()
    return 200, {"status": ok_status}


# --------------------------------------------------------------------------
# WSGI entry point
# --------------------------------------------------------------------------

_ROUTES = [
    ("GET", re.compile(r"^/votes$"), lambda s, e, m: _handle_get_votes(s, None)),
    ("GET", re.compile(r"^/votes/(\d+)$"),
     lambda s, e, m: _handle_get_votes(s, int(m.group(1)))),
    ("POST", re.compile(r"^/vote$"), lambda s, e, m: _handle_post_vote(s, e)),
    ("GET", re.compile(r"^/comments/(\d+)$"),
     lambda s, e, m: _handle_get_comments(s, int(m.group(1)))),
    ("POST", re.compile(r"^/comment$"), lambda s, e, m: _handle_post_comment(s, e)),
]


def application(environ, start_response):
    method = environ.get("REQUEST_METHOD", "GET").upper()
    path = environ.get("PATH_INFO") or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    try:
        state = _get_state()
        if not state.enabled:
            raise ApiError(404, "social features are disabled")
        matched_path = False
        for m_method, m_re, handler in _ROUTES:
            match = m_re.match(path)
            if match:
                matched_path = True
                if m_method == method:
                    status, payload = handler(state, environ, match)
                    return _respond(start_response, status, payload)
        if matched_path:
            raise ApiError(405, "method not allowed")
        raise ApiError(404, "not found")
    except ApiError as exc:
        return _respond(start_response, exc.status, {"error": exc.message})
    except Exception as exc:  # noqa: BLE001 - never leak tracebacks to clients
        return _respond(start_response, 500, {"error": "internal error"})


_STATUS_TEXT = {200: "200 OK", 400: "400 Bad Request", 403: "403 Forbidden",
                404: "404 Not Found", 405: "405 Method Not Allowed",
                413: "413 Payload Too Large", 429: "429 Too Many Requests",
                500: "500 Internal Server Error", 503: "503 Service Unavailable"}


def _respond(start_response, status: int, payload: Any):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    start_response(_STATUS_TEXT.get(status, "500 Internal Server Error"), [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
        ("X-Content-Type-Options", "nosniff")])
    return [body]


# --------------------------------------------------------------------------
# CLI (moderation + maintenance)
# --------------------------------------------------------------------------

def _cli_state(config: str) -> State:
    os.environ["SPOKENPOD_CONFIG"] = config
    return State(config)


def _fmt_epoch(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M")


def cli_pending(state: State) -> int:
    conn = state.db()
    rows = conn.execute("SELECT id, pageid, name, body, created_at FROM comments"
                        " WHERE status='pending' ORDER BY id ASC").fetchall()
    if not rows:
        print("no pending comments")
    for r in rows:
        print("#%d  ep %d  %s  %s\n    %s" % (
            r["id"], r["pageid"], _fmt_epoch(r["created_at"]), r["name"],
            r["body"][:200].replace("\n", " ")))
    conn.close()
    return 0


def _set_status(state: State, ids: List[int], status: str) -> int:
    conn = state.db()
    with conn:
        n = conn.execute(
            "UPDATE comments SET status=? WHERE id IN (%s)"
            % ",".join("?" * len(ids)), [status] + ids).rowcount
    conn.close()
    print("%d comment(s) -> %s" % (n, status))
    return 0


def cli_delete(state: State, ids: List[int]) -> int:
    conn = state.db()
    with conn:
        n = conn.execute("DELETE FROM comments WHERE id IN (%s)"
                         % ",".join("?" * len(ids)), ids).rowcount
    conn.close()
    print("%d comment(s) deleted" % n)
    return 0


def cli_comments(state: State, pid: int) -> int:
    conn = state.db()
    for r in conn.execute("SELECT id, status, name, created_at, body FROM comments"
                          " WHERE pageid=? ORDER BY id ASC", (pid,)):
        print("#%d [%s] %s %s\n    %s" % (r["id"], r["status"], r["name"],
                                          _fmt_epoch(r["created_at"]),
                                          r["body"][:200]))
    conn.close()
    return 0


def cli_stats(state: State) -> int:
    conn = state.db()
    votes = conn.execute("SELECT COUNT(*) n, COUNT(DISTINCT pageid) p FROM votes"
                         ).fetchone()
    print("votes: %d across %d episode(s)" % (votes["n"], votes["p"]))
    for r in conn.execute("SELECT status, COUNT(*) n FROM comments GROUP BY status"):
        print("comments %-9s %d" % (r["status"], r["n"]))
    print("top episodes by score:")
    for r in conn.execute(
            "SELECT pageid, SUM(value) s, COUNT(*) n FROM votes GROUP BY pageid"
            " ORDER BY s DESC LIMIT 10"):
        print("  ep %-10d %+d (%d vote(s))" % (r["pageid"], r["s"], r["n"]))
    conn.close()
    return 0


# --------------------------------------------------------------------------
# Self-test: drives application() directly with crafted WSGI environs
# --------------------------------------------------------------------------

def _call(env: Dict[str, Any]) -> Tuple[int, Any]:
    captured: Dict[str, Any] = {}

    def sr(status, headers):
        captured["status"] = int(status.split()[0])
    body = b"".join(application(env, sr))
    return captured["status"], json.loads(body.decode("utf-8"))


def _env(method: str, path: str, payload: Optional[Dict[str, Any]] = None,
         addr: str = "203.0.113.5", origin: Optional[str] = None) -> Dict[str, Any]:
    raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
    env = {"REQUEST_METHOD": method, "PATH_INFO": path, "REMOTE_ADDR": addr,
           "HTTP_HOST": "example.test",
           "wsgi.input": io.BytesIO(raw), "CONTENT_LENGTH": str(len(raw))}
    if origin:
        env["HTTP_ORIGIN"] = origin
    return env


def cli_selftest() -> int:
    import tempfile
    import shutil as _shutil
    global _STATE, _STATE_ERROR
    tmp = tempfile.mkdtemp(prefix="socialapi-selftest-")
    failures: List[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        if cond:
            print("PASS  " + name)
        else:
            print("FAIL  %s %s" % (name, detail))
            failures.append(name)

    try:
        data_dir = os.path.join(tmp, "data")
        os.makedirs(data_dir)
        catalog = sqlite3.connect(os.path.join(data_dir, "spokenpod.db"))
        catalog.execute("CREATE TABLE episodes (pageid INTEGER PRIMARY KEY,"
                        " status TEXT)")
        with catalog:
            for pid in range(101, 111):
                catalog.execute("INSERT INTO episodes VALUES (?, 'published')", (pid,))
            catalog.execute("INSERT INTO episodes VALUES (999, 'discovered')")
        catalog.close()
        cfg_path = os.path.join(tmp, "config.ini")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            fh.write("[paths]\ndata_dir = %s\nweb_dir = %s\n"
                     "[social]\nsalt = selftest-salt\nmoderation = pre\n"
                     "rate_comments_per_hour = 3\nrate_votes_per_hour = 5\n"
                     % (data_dir, os.path.join(tmp, "web")))
        os.environ["SPOKENPOD_CONFIG"] = cfg_path
        _STATE, _STATE_ERROR = None, None

        good_t = int(time.time() * 1000) - 10000  # form loaded 10s ago

        st, body = _call(_env("GET", "/votes"))
        check("empty aggregates", st == 200 and body == {}, repr((st, body)))

        st, body = _call(_env("POST", "/vote",
                              {"pid": 101, "client": "alice", "value": 1}))
        check("vote up", st == 200 and body["up"] == 1 and body["down"] == 0,
              repr((st, body)))
        st, body = _call(_env("POST", "/vote",
                              {"pid": 101, "client": "alice", "value": -1}))
        check("vote switch replaces", st == 200 and body["up"] == 0
              and body["down"] == 1, repr((st, body)))
        st, body = _call(_env("POST", "/vote",
                              {"pid": 101, "client": "alice", "value": 0}))
        check("vote retract", st == 200 and body["up"] == 0 and body["down"] == 0,
              repr((st, body)))
        st, body = _call(_env("POST", "/vote",
                              {"pid": 999, "client": "alice", "value": 1}))
        check("unpublished pid rejected", st == 404, repr((st, body)))
        st, body = _call(_env("POST", "/vote",
                              {"pid": 101, "client": "alice", "value": 7}))
        check("bad vote value rejected", st == 400, repr((st, body)))
        st, body = _call(_env("POST", "/vote",
                              {"pid": 101, "client": "eve", "value": 1},
                              origin="https://evil.example"))
        check("cross-origin POST refused", st == 403, repr((st, body)))
        st, body = _call(_env("GET", "/vote"))
        check("wrong method is 405", st == 405, repr((st, body)))

        # Vote rate limit: 5/hour configured; distinct pids create distinct rows.
        limited = None
        for i, pid in enumerate(range(102, 109)):
            st, body = _call(_env("POST", "/vote",
                                  {"pid": pid, "client": "carol", "value": 1},
                                  addr="203.0.113.9"))
            if st == 429:
                limited = i
                break
        check("vote rate limit trips", limited is not None, repr(limited))

        # Comments: pre-moderation flow.
        st, body = _call(_env("POST", "/comment",
                              {"pid": 101, "name": "Bob", "body": "Nice reading!",
                               "website": "", "t": good_t}))
        check("comment accepted as pending", st == 200
              and body["status"] == "pending", repr((st, body)))
        st, body = _call(_env("GET", "/comments/101"))
        check("pending comment invisible", st == 200 and body == [],
              repr((st, body)))
        state = _get_state()
        conn = state.db()
        cid = conn.execute("SELECT id FROM comments").fetchone()["id"]
        conn.close()
        _set_status(state, [cid], "approved")
        st, body = _call(_env("GET", "/comments/101"))
        check("approved comment visible verbatim", st == 200 and len(body) == 1
              and body[0]["name"] == "Bob" and body[0]["body"] == "Nice reading!",
              repr((st, body)))
        st, body = _call(_env("GET", "/votes/101"))
        check("single aggregate includes comments", st == 200
              and body["comments"] == 1, repr((st, body)))

        st, body = _call(_env("POST", "/comment",
                              {"pid": 101, "name": "Bot", "body": "spam",
                               "website": "http://spam.example", "t": good_t}))
        conn = state.db()
        n = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
        conn.close()
        check("honeypot: fake success, nothing stored",
              st == 200 and body["status"] == "pending" and n == 1,
              repr((st, body, n)))

        st, body = _call(_env("POST", "/comment",
                              {"pid": 101, "name": "Speedy", "body": "hi",
                               "website": "", "t": int(time.time() * 1000)}))
        check("too-fast submission rejected", st == 400, repr((st, body)))
        st, body = _call(_env("POST", "/comment",
                              {"pid": 101, "name": "Linker",
                               "body": "see https://x.example", "website": "",
                               "t": good_t}))
        check("links rejected by default", st == 400, repr((st, body)))

        xss = "<script>alert(1)</script> & <b>bold</b>"
        st, body = _call(_env("POST", "/comment",
                              {"pid": 102, "name": "Mallory", "body": xss,
                               "website": "", "t": good_t}, addr="203.0.113.7"))
        state2 = _get_state()
        conn = state2.db()
        stored = conn.execute("SELECT body FROM comments WHERE pageid=102"
                              ).fetchone()["body"]
        conn.close()
        check("markup stored raw (client renders textContent)",
              st == 200 and stored == xss, repr(stored))

        limited = None
        for i in range(5):
            st, body = _call(_env("POST", "/comment",
                                  {"pid": 103, "name": "Chatty",
                                   "body": "msg %d" % i, "website": "",
                                   "t": good_t}, addr="203.0.113.42"))
            if st == 429:
                limited = i
                break
        check("comment rate limit trips at 3/hour", limited == 3, repr(limited))

        st, body = _call(_env("POST", "/comment", None))
        check("empty body is 400", st == 400, repr((st, body)))
        st, body = _call(_env("GET", "/nope"))
        check("unknown route is 404", st == 404, repr((st, body)))

        big = _env("POST", "/comment")
        big["CONTENT_LENGTH"] = str(MAX_BODY_BYTES + 1)
        st, body = _call(big)
        check("oversized body is 413", st == 413, repr((st, body)))
    finally:
        _shutil.rmtree(tmp, ignore_errors=True)

    print("%d checks failed" % len(failures) if failures
          else "all social_api checks passed")
    return 1 if failures else 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="social_api",
                                description="spokenpod votes+comments service")
    p.add_argument("-c", "--config", default="/etc/spokenpod/config.ini")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="create the interactions database")
    sub.add_parser("pending", help="list comments awaiting moderation")
    for name in ("approve", "reject", "delete"):
        sp = sub.add_parser(name, help="%s comment(s) by id" % name)
        sp.add_argument("ids", nargs="+", type=int)
    sp = sub.add_parser("comments", help="list all comments for an episode")
    sp.add_argument("pid", type=int)
    sub.add_parser("stats", help="vote/comment totals")
    sub.add_parser("selftest", help="offline smoke test (temp dirs only)")
    args = p.parse_args(argv)

    if args.command == "selftest":
        return cli_selftest()
    try:
        state = _cli_state(args.config)
    except RuntimeError as exc:
        sys.stderr.write("social_api: %s\n" % exc)
        return 2
    if args.command == "init":
        state.db().close()
        print("initialized " + state.db_path)
        return 0
    if args.command == "pending":
        return cli_pending(state)
    if args.command == "approve":
        return _set_status(state, args.ids, "approved")
    if args.command == "reject":
        return _set_status(state, args.ids, "deleted")
    if args.command == "delete":
        return cli_delete(state, args.ids)
    if args.command == "comments":
        return cli_comments(state, args.pid)
    if args.command == "stats":
        return cli_stats(state)
    return 2


if __name__ == "__main__":
    sys.exit(main())
