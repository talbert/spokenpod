#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
spokenpod -- turn Wikimedia Commons "Spoken English Wikipedia" recordings
into a podcast: RSS 2.0 + iTunes tags, self-hosted MP3s, a static episode site
with search, per-episode article imagery, and optional community votes/comments.

Runs on Debian 11-era Python (3.9+). Dependencies: python3-requests, ffmpeg;
optional: python3-mutagen (embeds chapter images in MP3s).

Pipeline (`prepare` is private; `run`/`refresh` publish):
    scan      full category scan on Commons -> upsert catalog rows (SQLite)
    inventory batch Commons duration/size metadata without media downloads
    prepare   enrich + download + transcode archive audio into private storage
    screen    deterministic title/category/text signals pause for human review
    select    all genuinely-new uploads immediately; one daily archive batch
              spends a persistent runtime balance averaging the configured
              number of minutes per accounting-timezone day; archive works
              follow a frozen center-out duration order
    enrich    imageinfo (url/sha1/license/reader) + explicit Commons article
              metadata, globalusage, unambiguous Wikidata P989, a verified
              filename fallback, or the supplementary hand-maintained Spoken
              Articles index -> article; exact oldid/date when supplied,
              otherwise the best upload-time revision proxy; that revision's
              images (Commons-hosted only), resized and self-hosted
    fetch     download original from upload.wikimedia.org, verify SHA-1
    transcode ffmpeg -> normalized mono MP3; ID3 chapters with images (mutagen)
    dedupe    local Chromaprint comparison suppresses verified format-shifted
              copies of the same performance without using the AcoustID service
    publish   mark published; feed/site/chapters are pure functions of the DB
    repair    for 30 days, retry bounded missing article links without touching
              published MP3 bytes, GUIDs, dates, or enclosure URLs
    render    chapters/*.json + feed.xml + paginated listings + permanent
              episode pages + archive search/episodes.json (atomic writes)

Companion: social_api.py (WSGI, mod_wsgi) serves votes + comments; the site
degrades gracefully when it is absent.

Design contracts (HDZ):
  * Episode status is one of {discovered, preparing, prepared, review,
    excluded, duplicate, published, error, gone}; `prepared` audio is private and
    `published` audio exists in the web directory with mp3_file/mp3_bytes/
    duration_s populated.
  * Archive publishing is idempotent: a persistent runtime balance is charged
    once per accounting-timezone day and credited by every published episode.
    `refresh` skips archive selection while still publishing every new upload.
  * feed.xml, chapters JSON, episodes.json, listings, and permanent episode
    pages derive only from database state; a rebuild yields byte-identical output.
  * `assert` is never load-bearing (stripped under -O); require()/ensure()
    always execute.
  * Image enrichment is best-effort: its failure never blocks an episode.

Security notes (CSS):
  * CWE-78: every subprocess call uses argument lists, never shell=True.
  * CWE-22: local names are `<pageid>-<slug>` where slug is [a-z0-9-] only.
  * CWE-918: audio uses upload.wikimedia.org. Commons images may also
    use thumb.wikimedia.org. APIs are pinned to Commons, enwiki, and WDQS.
  * CWE-79/91: RSS/JSON built by construction (ElementTree, json.dumps);
    HTML escapes every interpolated value; site JS renders user content with
    textContent, never innerHTML.
  * Only images hosted on Wikimedia Commons (free licenses) are used; files
    served from enwiki's local (fair-use) store are excluded by URL path.

Efficiency notes (KGF):
  * Full category scan is ~6 API requests; inventory uses batches of 50.
    Backlog transcoding is resumable and low-priority. Publication refreshes
    current article metadata and historical imagery only for today's episodes
    plus a bounded recent-publication repair queue.
  * Search is client-side over one cached episodes.json (~2.6k rows), so the
    server stays static files + one tiny WSGI app.
"""

from __future__ import annotations

import argparse
import spokenpod_qc as qc
import spokenpod_discovery as discovery
import configparser
import hashlib
import html
import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from html.parser import HTMLParser
from logging.handlers import RotatingFileHandler
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qs, quote, unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import requests
except ImportError:  # pragma: no cover
    sys.stderr.write("spokenpod: python3-requests is required (apt install python3-requests)\n")
    raise

try:
    from mutagen.id3 import (APIC, CHAP, CTOC, ID3, TALB, TCON, TIT2, TPE1,
                             TPE2, CTOCFlags, ID3NoHeaderError)
    HAVE_MUTAGEN = True
except ImportError:
    HAVE_MUTAGEN = False

VERSION = "2.15.0"
USER_AGENT_PRODUCT = "spokenpod"

ALLOWED_API_HOSTS = {
    "commons.wikimedia.org", "en.wikipedia.org", "query.wikidata.org"}
ALLOWED_DOWNLOAD_HOSTS = {"upload.wikimedia.org"}

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"
PODCAST_NS = "https://podcastindex.org/namespace/1.0"
PODCAST_GUID_NS = uuid.UUID("ead4c236-bf58-58c6-a2c6-a6b28d128cb6")

ET.register_namespace("itunes", ITUNES_NS)
ET.register_namespace("atom", ATOM_NS)
ET.register_namespace("podcast", PODCAST_NS)

ST_DISCOVERED = "discovered"
ST_PREPARING = "preparing"
ST_PREPARED = "prepared"
ST_PUBLISHED = "published"
ST_ERROR = "error"
ST_GONE = "gone"
ST_REVIEW = "review"
ST_EXCLUDED = "excluded"
ST_DUPLICATE = "duplicate"

FINGERPRINT_VERSION = "chromaprint-algorithm-2-120s-v1"
FINGERPRINT_SECONDS = 120
FINGERPRINT_MATCH_THRESHOLD = 0.95
FINGERPRINT_DURATION_TOLERANCE = 1.0
FINGERPRINT_MAX_ALIGN_OFFSET = 120
FINGERPRINT_MAX_BIT_ERROR = 2
EMPTY_EXTRACT_PARENS = re.compile(r"\(\s*\)")

REVIEW_AUTO_CLEAN = "auto-clean"
REVIEW_PENDING = "pending"
REVIEW_APPROVED_CLEAN = "approved-clean"
REVIEW_APPROVED_EXPLICIT = "approved-explicit"
REVIEW_EXCLUDED = "excluded"
REVIEW_READY = (REVIEW_AUTO_CLEAN, REVIEW_APPROVED_CLEAN,
                REVIEW_APPROVED_EXPLICIT)

AUDIT_CLEAN = "clean"
AUDIT_NEEDS_REVIEW = "needs-review"
AUDIT_COVERED_EXPLICIT = "covered-explicit"
AUDIT_APPROVED_CLEAN = "approved-clean"
AUDIT_APPROVED_EXPLICIT = "approved-explicit"

DEFAULT_CONTENT_CATEGORY_TERMS = (
    "human sexuality", "pornograph*", "sex position*", "sexual act*",
    "sexual practice*", "sexual fetish*", "fetishism", "bdsm",
    "genital*", "nudity", "erotic*", "masturbat*", "sexual slang",
    "profanity", "obscenity", "vulgarity", "rape", "incest",
)
DEFAULT_CONTENT_TITLE_TERMS = (
    "fuck", "sex", "bukkake", "handjob", "pegging", "pornograph*",
    "masturbat*", "cock and ball torture", "breast torture",
    "nipple stimulation", "urethral intercourse", "69 (sex position)",
    "sexual", "fetish", "bdsm", "soggy biscuit",
)
DEFAULT_CONTENT_HARD_TEXT_TERMS = (
    "fuck*", "motherfuck*", "shit", "bullshit", "cunt", "cocksucker*",
    "asshole*", "dickhead*", "bukkake", "handjob*", "pornography",
    "pornographic", "cock and ball torture", "urethral intercourse",
    "anal sex", "oral sex", "group sex", "sex position*",
    "sexual intercourse", "sexual penetration", "sexually explicit",
    "genital torture", "child pornography", "rape pornography",
    "nigger", "faggot", "slut", "whore",
)
DEFAULT_CONTENT_SOFT_TEXT_TERMS = (
    "masturbat*", "ejaculat*", "orgasm*", "semen", "penis", "vagina",
    "dildo*", "vibrator*", "genital*", "nipple*", "nudity", "erotic*",
    "fetish*", "bdsm", "sexual assault", "rape", "incest", "self-harm",
    "suicide", "torture",
)
FLAG_RECORDING_TYPE = "Check recording type: possible non-article audio"
FLAG_NO_ARTICLE = "No verified English Wikipedia article link"
FLAG_ARTICLE_ASSOCIATION = "Article-link evidence needs review"
FLAG_SHORT_ARCHIVE_PREFIX = "Archive duration review"

ASSOCIATION_CLEAN = "clean"
ASSOCIATION_NEEDS_REVIEW = "needs-review"
ASSOCIATION_UNVERIFIED = "unverified"
ASSOCIATION_APPROVED = "approved"

# Wikipedia content-assessment scale, best first. FL is the featured-list
# analogue of FA; A sits between FA and GA per WP:ASSESS.
CLASS_RANK = {"FA": 8, "FL": 7, "A": 6, "GA": 5, "B": 4, "C": 3,
              "START": 2, "STUB": 1, "LIST": 1}

log = logging.getLogger("spokenpod")


# --------------------------------------------------------------------------
# Contracts and small utilities
# --------------------------------------------------------------------------

class ContractViolation(RuntimeError):
    """A require()/ensure() check failed. Always a bug or corrupted state."""


class EpisodeError(RuntimeError):
    """A per-episode failure: recorded, retried on later runs, never fatal."""


class FatalError(RuntimeError):
    """Configuration/environment failure: abort the whole run."""


def require(cond: bool, msg: str) -> None:
    """Precondition. Unlike `assert`, survives python -O."""
    if not cond:
        raise ContractViolation("precondition failed: " + msg)


def ensure(cond: bool, msg: str) -> None:
    """Postcondition. Unlike `assert`, survives python -O."""
    if not cond:
        raise ContractViolation("postcondition failed: " + msg)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    require(dt.tzinfo is not None, "iso() needs an aware datetime")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def rfc2822(dt: datetime) -> str:
    return format_datetime(dt.astimezone(timezone.utc), usegmt=True)


def hms(seconds: float) -> str:
    require(seconds >= 0, "duration must be non-negative")
    s = int(round(seconds))
    return "{:d}:{:02d}:{:02d}".format(s // 3600, (s % 3600) // 60, s % 60)


_SLUG_KEEP = re.compile(r"[^a-z0-9]+")


def slugify(text: str, max_len: int = 60) -> str:
    """ASCII projection safe for filenames/URLs. Never empty, never contains
    path separators or dots (CWE-22: traversal-proof by construction)."""
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = _SLUG_KEEP.sub("-", ascii_text.lower()).strip("-")
    slug = slug[:max_len].strip("-")
    result = slug or "episode"
    ensure(re.fullmatch(r"[a-z0-9-]+", result) is not None, "slug is filename-safe")
    return result


_TAG_RE = re.compile(r"<[^>]*>")
_CREDIT_BREAK_RE = re.compile(
    r"<\s*(?:br\b[^>]*|/p\s*|/div\s*|/li\s*)>", re.IGNORECASE)
_SPEAKER_LABEL_RE = re.compile(r"(?:^|\s)speakers?\s*:\s*(.+)$", re.IGNORECASE)
_ARTICLE_AUTHORS_RE = re.compile(
    r"\s+authors\s+of\s+(?:the\s+)?article\b.*$", re.IGNORECASE)
_LEGACY_UPLOADER_RE = re.compile(
    r"(?:the\s+)?original\s+uploader\s+was\s+(.+?)\s+at\s+"
    r"(?:the\s+)?(?:[a-z][a-z -]*\s+wikipedia|"
    r"[a-z][a-z0-9-]*(?:\.wikipedia(?:\.org)?)?)\s*\.?\s*$",
    re.IGNORECASE)
_LEGACY_WIKIPEDIA_CREDIT_RE = re.compile(
    r"(.+?)\s+at\s+(?:the\s+)?(?:[a-z][a-z -]*\s+wikipedia|"
    r"[a-z][a-z0-9-]*(?:\.wikipedia(?:\.org)?)?)\s*\.?\s*$",
    re.IGNORECASE)
_USER_PAGE_URL_RE = re.compile(
    r"https?://(?:[a-z][a-z0-9-]*\.)?(?:wikipedia|wikimedia)\.org/"
    r"wiki/User:([^?#]+)", re.IGNORECASE)
_USER_NAMESPACE_RE = re.compile(
    r"^(?:(?:w:)?[a-z][a-z0-9-]*:)?(?:w:)?user:\s*", re.IGNORECASE)
_READER_CONTROL_SUFFIX_RE = re.compile(
    r"\s*\(\s*(?:talk|contribs?|uploads?)(?:\s*[·•]\s*"
    r"(?:talk|contribs?|uploads?))*\s*\).*$", re.IGNORECASE)
_TRANSWIKI_TAIL_RE = re.compile(
    r"\s*,?\s*transwiki\s+approved\s+by\s*:.*$", re.IGNORECASE)


def strip_html(text: str, max_len: int = 300) -> str:
    """Commons extmetadata (e.g. Artist) is HTML; reduce to plain text."""
    plain = html.unescape(_TAG_RE.sub(" ", text or ""))
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain[:max_len].strip()


def normalize_reader_name(text: str) -> str:
    """Remove unmistakable Wikimedia user-page syntax from a reader credit."""
    value = strip_html(text)
    value = _TRANSWIKI_TAIL_RE.sub("", value).strip()

    url_match = _USER_PAGE_URL_RE.fullmatch(value)
    if url_match:
        value = unquote(url_match.group(1)).replace("_", " ")

    # Commons transfers contain both valid and malformed wikilinks. For a
    # reader field, the display half after the last pipe is the useful part.
    wiki_markup = value.startswith("[[") or value.endswith("]]" ) or "|" in value
    if wiki_markup:
        value = value.strip().strip("[]")
    if "|" in value:
        value = value.rsplit("|", 1)[1].strip().strip("[]")

    previous = None
    while value != previous:
        previous = value
        value = _USER_NAMESPACE_RE.sub("", value).strip()
    value = re.sub(r"^SpeakThings:\s*", "", value, flags=re.IGNORECASE)
    value = _READER_CONTROL_SUFFIX_RE.sub("", value).strip()
    if value.endswith(")") and "(" not in value:
        value = value[:-1].rstrip()
    value = re.sub(r"\s+", " ", value).strip()
    return value


def reader_from_artist(text: str) -> str:
    """Extract the reader from Commons Artist credits.

    Spoken-article uploads sometimes put both ``Speaker: USER`` and an
    ``Authors of the article`` attribution in Artist. Preserve ordinary Artist
    values, but do not flatten that second credit into the reader's name.
    Legacy transfers may describe the reader as the original uploader; reduce
    that boilerplate to the uploader's username.
    """
    raw = text or ""
    for part in _CREDIT_BREAK_RE.split(raw):
        plain = strip_html(part)
        match = _SPEAKER_LABEL_RE.search(plain)
        if match:
            reader = normalize_reader_name(
                _ARTICLE_AUTHORS_RE.sub("", match.group(1)))
            if reader:
                return reader

    plain = strip_html(raw)
    match = _SPEAKER_LABEL_RE.search(plain)
    if match:
        reader = normalize_reader_name(
            _ARTICLE_AUTHORS_RE.sub("", match.group(1)))
        if reader:
            return reader
    match = _LEGACY_UPLOADER_RE.fullmatch(plain)
    if match:
        return normalize_reader_name(match.group(1))
    match = _LEGACY_WIKIPEDIA_CREDIT_RE.fullmatch(plain)
    if match:
        return normalize_reader_name(match.group(1))
    return normalize_reader_name(plain)


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.")
    return cut + "…"


def fallback_title(commons_title: str) -> str:
    """Best-effort human title from a Commons file name like
    'File:En-Elizabeth Needham-article.oga'."""
    name = re.sub(r"^File:", "", commons_title)
    name = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name)
    name = re.sub(r"^En[-_ ]", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[-_ ]article$", "", name, flags=re.IGNORECASE)
    name = name.replace("_", " ")
    name = re.sub(r"\s+", " ", name).strip()
    return name or commons_title


def normalize_episode_title(title: str) -> str:
    """Turn MediaWiki URL-style underscores into display-title spaces."""
    return re.sub(r"\s+", " ", (title or "").replace("_", " ")).strip()


_PART_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}

# A handful of section-based recordings do not expose an ordinary part number.
# Keep these explicit and reviewable; ordinary multipart names use the parser.
_MULTIPART_OVERRIDES: Dict[str, Tuple[str, int]] = {
    "File:Wikipedia Audio - Cooper Union (Overview & History).wav":
        ("cooper-union-2018", 100),
    "File:Wikipedia Audio - Cooper Union (Financial Support).wav":
        ("cooper-union-2018", 200),
    "File:Wikipedia Audio - Cooper Union (Academics, et al.).wav":
        ("cooper-union-2018", 300),
    "File:OTE99 Intro Section 123.ogg": ("over-the-edge-1999", 100),
    "File:OTE99 Section 45.ogg": ("over-the-edge-1999", 200),
    "File:OTE99 Section 6.ogg": ("over-the-edge-1999", 300),
    "File:OTE99 Section 7.ogg": ("over-the-edge-1999", 400),
    "File:SummerSlam2003 Intro 12 260808.ogg": ("summerslam-2003", 100),
    "File:SummerSlam2003 34 260808.ogg": ("summerslam-2003", 200),
    "File:SummerSlam2003 56 260808.ogg": ("summerslam-2003", 300),
    "File:Declaration of Independence Part 1.ogg":
        ("us-declaration-of-independence", 100),
    "File:United States Declaration of Independence Part 2.ogg":
        ("us-declaration-of-independence", 200),
    "File:En-Søren Kierkegaard-article.ogg":
        ("soren-kierkegaard-2007", 100),
    "File:En-Søren Kierkegaard-article2.ogg":
        ("soren-kierkegaard-2007", 200),
}

# These trailing numbers denote a remaster, alternate recording, or test rather
# than a continuation. Commons' file descriptions make that distinction clear.
_NON_MULTIPART_NUMBERED = {
    "File:CocknBallTorture2.oga",
    "File:En-Hong Kong-article2.ogg",
    "File:Fireworks Music 3.ogg",
    "File:Flame test 2.ogg",
    "File:Lamellibrachia2.ogg",
}


def _commons_stem(commons_title: str) -> str:
    text = re.sub(r"^File:", "", commons_title or "", flags=re.IGNORECASE)
    return re.sub(r"\.[A-Za-z0-9]{1,5}$", "", text).replace("_", " ").strip()


def _series_key(text: str) -> str:
    value = unicodedata.normalize("NFKD", text or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold().replace("_", " ")
    value = re.sub(r"^file\s*:\s*", "", value)
    value = re.sub(r"^en(?:glish)?[\s_-]+", "", value)
    value = re.sub(r"\barticle\b", " ", value)
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _part_order(number: int, letter: str = "") -> int:
    suffix = (ord(letter.casefold()) - ord("a") + 1) if letter else 0
    return number * 100 + suffix


def multipart_marker(commons_title: str) -> Optional[Tuple[str, int]]:
    """Return a normalized series key and sortable part number from a filename."""
    if commons_title in _MULTIPART_OVERRIDES:
        return _MULTIPART_OVERRIDES[commons_title]
    if commons_title in _NON_MULTIPART_NUMBERED:
        return None
    stem = _commons_stem(commons_title)

    match = re.search(
        r"\b(?:part|pt)\s*[-._ ]*(\d+)\s*of\s*\d+\b", stem,
        flags=re.IGNORECASE)
    if match:
        base = stem[:match.start()] + " " + stem[match.end():]
        return _series_key(base), _part_order(int(match.group(1)))

    match = re.search(r"(\d+)\s*of\s*(\d+)", stem, flags=re.IGNORECASE)
    if match:
        base = stem[:match.start()] + " " + stem[match.end():]
        return _series_key(base), _part_order(int(match.group(1)))

    match = re.search(
        r"\b(?:part|pt)\s*[-._ ]*(\d+)([a-z])?\b", stem,
        flags=re.IGNORECASE)
    if match:
        base = stem[:match.start()] + " " + stem[match.end():]
        return (_series_key(base),
                _part_order(int(match.group(1)), match.group(2) or ""))

    match = re.search(
        r"\bpart\s+(one|two|three|four|five|six|seven|eight|nine|ten)\b",
        stem, flags=re.IGNORECASE)
    if match:
        base = stem[:match.start()] + " " + stem[match.end():]
        return _series_key(base), _part_order(_PART_WORDS[match.group(1).casefold()])

    match = re.search(r"(?:^|[\s_-])p\s*(\d+)([a-z])?$", stem,
                      flags=re.IGNORECASE)
    if match:
        base = stem[:match.start()] + " " + stem[match.end():]
        return (_series_key(base),
                _part_order(int(match.group(1)), match.group(2) or ""))

    match = re.search(r"\bsection\s+(\d+)\b", stem, flags=re.IGNORECASE)
    if match:
        return _series_key(stem[:match.start()]), _part_order(int(match.group(1)))

    # Covers names such as African Union2 and CalvinAndHobbes1. It only forms
    # a series when another catalog row supplies the same base key.
    match = re.search(r"(?<![\dv])(\d{1,2})([a-z]?)$", stem,
                      flags=re.IGNORECASE)
    if match:
        return (_series_key(stem[:match.start()]),
                _part_order(int(match.group(1)), match.group(2) or ""))
    return None


def multipart_series_info(rows: Iterable[sqlite3.Row]
                          ) -> Dict[int, Dict[str, Any]]:
    """Identify real multipart groups without grouping ordinary re-recordings."""
    catalog = {int(row["pageid"]): row for row in rows}
    marked: Dict[int, Tuple[str, int]] = {}
    parent: Dict[int, int] = {}
    signatures: Dict[str, List[int]] = {}

    for pid, row in catalog.items():
        marker = multipart_marker(row["commons_title"])
        if not marker or not marker[0]:
            continue
        marked[pid] = marker
        parent[pid] = pid
        signatures.setdefault("file:" + marker[0], []).append(pid)
        article_key = _series_key(row["article_title"] or "")
        if article_key:
            signatures.setdefault("article:" + article_key, []).append(pid)

    def find(pid: int) -> int:
        while parent[pid] != pid:
            parent[pid] = parent[parent[pid]]
            pid = parent[pid]
        return pid

    def union(left: int, right: int) -> None:
        a, b = find(left), find(right)
        if a != b:
            parent[b] = a

    for pids in signatures.values():
        for pid in pids[1:]:
            union(pids[0], pid)

    components: Dict[int, List[int]] = {}
    for pid in marked:
        components.setdefault(find(pid), []).append(pid)

    # An unnumbered file is part 1 only when one established series matches it
    # and that series does not already have a part 1. This picks up Angry Birds,
    # Space Shuttle Challenger, Ottoman Empire, and similar naming conventions.
    attached: Dict[int, int] = {}
    for root, pids in components.items():
        if any(order // 100 == 1 for _, order in (marked[pid] for pid in pids)):
            continue
        file_keys = {marked[pid][0] for pid in pids}
        article_keys = {_series_key(catalog[pid]["article_title"] or "")
                        for pid in pids}
        article_keys.discard("")
        matches = []
        for pid, row in catalog.items():
            if pid in marked or pid in attached:
                continue
            stem_key = _series_key(_commons_stem(row["commons_title"]))
            article_key = _series_key(row["article_title"] or "")
            if stem_key in file_keys or (article_key and article_key in article_keys):
                matches.append(pid)
        if len(matches) == 1:
            pid = matches[0]
            attached[pid] = root
            marked[pid] = (next(iter(file_keys)), 100)
            pids.append(pid)

    info: Dict[int, Dict[str, Any]] = {}
    for root, pids in components.items():
        if len(pids) < 2:
            continue
        group_rank = min(float(catalog[pid]["drip_rank"]) for pid in pids)
        total = max(marked[pid][1] // 100 for pid in pids)
        group_key = min(marked[pid][0] for pid in pids)
        for pid in pids:
            order = marked[pid][1]
            main, suffix = divmod(order, 100)
            part = str(main) + (chr(ord("A") + suffix - 1) if suffix else "")
            info[pid] = {
                "key": group_key, "rank": group_rank, "order": order,
                "part": part, "total": total,
            }
    return info


def multipart_series_base_titles(rows: Iterable[sqlite3.Row],
                                 info: Dict[int, Dict[str, Any]]) -> Dict[str, str]:
    """Pick a stable article title per series (majority, then earliest part)."""
    votes: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for row in rows:
        series = info.get(int(row["pageid"]))
        title = normalize_episode_title(row["article_title"] or "")
        if not series or not title:
            continue
        normalized = _series_key(title)
        choices = votes.setdefault(series["key"], {})
        choice = choices.setdefault(normalized, {
            "count": 0, "order": series["order"], "title": title})
        choice["count"] += 1
        choice["order"] = min(choice["order"], series["order"])
    result = {}
    for key, choices in votes.items():
        winner = sorted(
            choices.values(),
            key=lambda choice: (-choice["count"], choice["order"],
                                choice["title"].casefold()))[0]
        result[key] = winner["title"]
    return result


def multipart_episode_context(
        conn: sqlite3.Connection, pageid: int,
        article_title: Optional[str], commons_title: str
        ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Return this episode's series metadata and the series' article title."""
    catalog = []
    for row in conn.execute(
            "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts"
            " FROM episodes WHERE status<>?", (ST_DUPLICATE,)).fetchall():
        if int(row["pageid"]) == pageid:
            current = dict(row)
            current["article_title"] = article_title
            current["commons_title"] = commons_title
            catalog.append(current)
        else:
            catalog.append(row)
    series_info = multipart_series_info(catalog)
    series = series_info.get(pageid)
    base_title = None
    if series:
        base_title = multipart_series_base_titles(
            catalog, series_info).get(series["key"])
    return series, base_title


def canonical_multipart_article(
        conn: sqlite3.Connection, pageid: int,
        article_title: Optional[str], commons_title: str
        ) -> Tuple[Optional[str], bool]:
    """Use the series consensus when one part has a misleading backlink."""
    series, base_title = multipart_episode_context(
        conn, pageid, article_title, commons_title)
    if series and base_title and _series_key(base_title) != _series_key(
            article_title or ""):
        return base_title, True
    return article_title, False


def episode_title_choice(conn: sqlite3.Connection, pageid: int,
                         article_title: str,
                         commons_title: str) -> Tuple[str, bool]:
    """Choose a canonical title and report whether it belongs to a series."""
    base_title = normalize_episode_title(
        article_title or fallback_title(commons_title))
    series, series_title = multipart_episode_context(
        conn, pageid, article_title, commons_title)
    if series:
        base_title = series_title or base_title
        return ("%s (Part %s of %d)" %
                (base_title, series["part"], series["total"]), True)
    return base_title, False


def choose_episode_title(conn: sqlite3.Connection, pageid: int,
                         article_title: str, commons_title: str) -> str:
    """Prefer the article title while keeping multipart titles explicit."""
    return episode_title_choice(
        conn, pageid, article_title, commons_title)[0]


def normalize_multipart_episode_titles(conn: sqlite3.Connection) -> int:
    """Give every resolved member of an established series a part label."""
    rows = conn.execute(
        "SELECT pageid,commons_title,article_title,episode_title,drip_rank,"
        " first_upload_ts FROM episodes WHERE status<>?",
        (ST_DUPLICATE,)).fetchall()
    info = multipart_series_info(rows)
    base_titles = multipart_series_base_titles(rows, info)
    updates = []
    for row in rows:
        series = info.get(int(row["pageid"]))
        if not series or not (row["article_title"] or "").strip():
            continue
        base_title = base_titles.get(
            series["key"], normalize_episode_title(row["article_title"]))
        desired = "%s (Part %s of %d)" % (
            base_title, series["part"], series["total"])
        if row["episode_title"] != desired:
            updates.append((desired, row["pageid"]))
    if updates:
        with conn:
            conn.executemany(
                "UPDATE episodes SET episode_title=? WHERE pageid=?", updates)
        log.info("labeled %d multipart episode title(s)", len(updates))
    return len(updates)


def normalize_canonical_episode_titles(conn: sqlite3.Connection) -> int:
    """Use canonical article titles even when another recording shares one."""
    rows = conn.execute(
        "SELECT pageid,commons_title,article_title,episode_title,drip_rank,"
        " first_upload_ts FROM episodes WHERE status<>?",
        (ST_DUPLICATE,)).fetchall()
    info = multipart_series_info(rows)
    updates = []
    for row in rows:
        if info.get(int(row["pageid"])) or not (
                row["article_title"] or "").strip():
            continue
        desired = normalize_episode_title(row["article_title"])
        if row["episode_title"] != desired:
            updates.append((desired, row["pageid"]))
    if updates:
        with conn:
            conn.executemany(
                "UPDATE episodes SET episode_title=? WHERE pageid=?", updates)
        log.info("normalized %d episode title(s) to their canonical article",
                 len(updates))
    return len(updates)


def order_archive_rows(conn: sqlite3.Connection,
                       rows: Iterable[sqlite3.Row]) -> List[sqlite3.Row]:
    values = list(rows)
    catalog = conn.execute(
        "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts"
        " FROM episodes WHERE status<>?", (ST_DUPLICATE,)).fetchall()
    info = multipart_series_info(catalog)

    def key(row: sqlite3.Row) -> Tuple[Any, ...]:
        archive_order = row["archive_order"]
        if archive_order is not None:
            return (0, int(archive_order), 0, "", int(row["pageid"]))
        series = info.get(int(row["pageid"]))
        if not series:
            return (1, float(row["drip_rank"]), 0, "", int(row["pageid"]))
        return (1, series["rank"], series["order"],
                row["first_upload_ts"] or "", int(row["pageid"]))
    return sorted(values, key=key)


def sequence_publishable_rows(conn: sqlite3.Connection,
                              rows: Iterable[sqlite3.Row]) -> List[sqlite3.Row]:
    """Order rows and hold continuations whose earlier parts are unavailable."""
    values = order_archive_rows(conn, rows)
    candidate_ids = {int(row["pageid"]) for row in values}
    catalog = conn.execute(
        "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts,status"
        " FROM episodes WHERE status<>?", (ST_DUPLICATE,)).fetchall()
    info = multipart_series_info(catalog)
    members: Dict[str, List[sqlite3.Row]] = {}
    for row in catalog:
        series = info.get(int(row["pageid"]))
        if series:
            members.setdefault(series["key"], []).append(row)

    available = []
    for row in values:
        series = info.get(int(row["pageid"]))
        if not series:
            available.append(row)
            continue
        blocked = any(
            info[int(other["pageid"])]["order"] < series["order"]
            and other["status"] != ST_PUBLISHED
            and int(other["pageid"]) not in candidate_ids
            for other in members[series["key"]]
        )
        if not blocked:
            available.append(row)
    return available


def multipart_batch_dependencies(conn: sqlite3.Connection,
                                 rows: Iterable[sqlite3.Row]) -> Dict[int, set]:
    """Map each candidate to its earlier, still-unpublished series members."""
    values = list(rows)
    catalog = conn.execute(
        "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts,status"
        " FROM episodes WHERE status<>?", (ST_DUPLICATE,)).fetchall()
    info = multipart_series_info(catalog)
    dependencies: Dict[int, set] = {}
    for row in values:
        pid = int(row["pageid"])
        series = info.get(pid)
        if not series:
            continue
        required = {
            int(other["pageid"])
            for other in catalog
            if info.get(int(other["pageid"]), {}).get("key") == series["key"]
            and info[int(other["pageid"])]["order"] < series["order"]
            and other["status"] != ST_PUBLISHED
        }
        if required:
            dependencies[pid] = required
    return dependencies


def archive_review_durations(
        conn: sqlite3.Connection,
        rows: Iterable[sqlite3.Row]) -> Dict[int, float]:
    """Return the duration used by the archive-only short-recording gate.

    Established multipart recordings are judged as a complete work. If any
    member lacks a known duration, defer the decision rather than holding one
    short part prematurely.
    """
    values = list(rows)
    catalog = conn.execute(
        "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts,"
        " duration_s,source_duration_s FROM episodes WHERE status<>?",
        (ST_DUPLICATE,)).fetchall()
    info = multipart_series_info(catalog)
    totals: Dict[str, float] = {}
    incomplete = set()
    for item in catalog:
        series = info.get(int(item["pageid"]))
        if not series:
            continue
        duration = float(item["duration_s"] or item["source_duration_s"] or 0)
        if duration <= 0:
            incomplete.add(series["key"])
        else:
            totals[series["key"]] = totals.get(series["key"], 0.0) + duration

    result: Dict[int, float] = {}
    for row in values:
        pid = int(row["pageid"])
        series = info.get(pid)
        if series:
            result[pid] = (0.0 if series["key"] in incomplete
                           else totals.get(series["key"], 0.0))
        else:
            result[pid] = float(
                row["duration_s"] or row["source_duration_s"] or 0)
    return result


def needs_archive_duration_review(cfg: "Config", row: sqlite3.Row,
                                  review_duration_s: float) -> bool:
    """Whether an archival recording needs a human duration decision."""
    return bool(
        cfg.review_enabled
        and cfg.archive_review_min_seconds > 0
        and not bool(row["is_new_upload"])
        and row["content_review"] not in (
            REVIEW_APPROVED_CLEAN, REVIEW_APPROVED_EXPLICIT)
        and 0 < review_duration_s < cfg.archive_review_min_seconds)


def best_class(assessments: Optional[Dict[str, Any]]) -> str:
    """Highest content-assessment class across WikiProjects (current rating,
    not the rating at recording time -- surfaced as such in the UI)."""
    best, best_rank = "", 0
    for proj in (assessments or {}).values():
        cls = (proj.get("class") or "").strip()
        rank = CLASS_RANK.get(cls.upper(), 0)
        if rank > best_rank:
            best_rank, best = rank, cls
    return best


def atomic_write_bytes(path: str, data: bytes) -> None:
    """Crash-safe replace: readers never observe a partial file."""
    try:
        with open(path, "rb") as existing:
            if existing.read() == data:
                return
    except FileNotFoundError:
        pass
    directory = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".spokenpod-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.chmod(tmp, 0o644)  # mkstemp is 0600
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    ensure(os.path.isfile(path), "atomic write produced " + path)


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

class Config:
    """Loads and validates config.ini. All problems are reported at once."""

    def __init__(self, path: str):
        cp = configparser.ConfigParser(interpolation=None)
        if not cp.read(path, encoding="utf-8"):
            raise FatalError("cannot read config file: " + path)
        problems: List[str] = []

        def get(section: str, key: str, default: Optional[str] = None, req: bool = False) -> str:
            val = cp.get(section, key, fallback=default)
            val = val.strip() if isinstance(val, str) else val
            if req and not val:
                problems.append("[%s] %s is required" % (section, key))
                return ""
            return val or ""

        def getint(section: str, key: str, default: int, lo: int, hi: int) -> int:
            try:
                val = cp.getint(section, key, fallback=default)
            except ValueError:
                problems.append("[%s] %s must be an integer" % (section, key))
                return default
            if not (lo <= val <= hi):
                problems.append("[%s] %s must be between %d and %d" % (section, key, lo, hi))
            return val

        def getbool(section: str, key: str, default: bool) -> bool:
            try:
                return cp.getboolean(section, key, fallback=default)
            except ValueError:
                problems.append("[%s] %s must be true/false" % (section, key))
                return default

        # [show]
        self.title = get("show", "title", req=True)
        self.subtitle = get("show", "subtitle", "")
        self.description = get("show", "description", req=True)
        self.author = get("show", "author", req=True)
        self.maintainer_credit = get("show", "maintainer_credit", "")
        self.verification_email = get("show", "verification_email", "")
        self.language = get("show", "language", "en")
        self.category = get("show", "category", "Society & Culture")
        self.subcategory = get("show", "subcategory", "")
        self.explicit = getbool("show", "explicit", False)
        self.base_url = get("show", "base_url", req=True).rstrip("/")
        self.artwork_file = get("show", "artwork_file", "art/cover.jpg").lstrip("/")
        self.disclaimer = getbool("show", "disclaimer", True)
        self.episode_images = getbool("show", "episode_images", True)
        # Analytics prefix prepended to enclosure URLs (e.g. OP3:
        # "https://op3.dev/e/"). Empty disables.
        self.enclosure_prefix = get("show", "enclosure_prefix", "")

        # [source]
        cats = [c.strip() for c in get("source", "categories",
                                       "Category:Spoken English Wikipedia").splitlines() if c.strip()]
        self.categories = cats
        self.contact = get("source", "contact", req=True)
        self.commons_api = get("source", "commons_api", "https://commons.wikimedia.org/w/api.php")
        self.enwiki_api = get("source", "enwiki_api", "https://en.wikipedia.org/w/api.php")
        self.wikidata_sparql = get(
            "source", "wikidata_sparql",
            "https://query.wikidata.org/sparql")
        self.spoken_articles_page = get(
            "source", "spoken_articles_page", "")
        self.exclude_speech_synthesis = getbool(
            "source", "exclude_speech_synthesis", True)

        # [pipeline]
        self.target_minutes_per_day = getint(
            "pipeline", "target_minutes_per_day", 30, 1, 1440)
        self.accounting_timezone_name = get(
            "pipeline", "accounting_timezone", "UTC")
        try:
            self.accounting_timezone = ZoneInfo(self.accounting_timezone_name)
        except ZoneInfoNotFoundError:
            self.accounting_timezone = ZoneInfo("UTC")
            problems.append("[pipeline] accounting_timezone is not a known "
                            "IANA timezone (e.g. America/Denver or UTC)")
        self.min_episodes_per_day = getint(
            "pipeline", "min_episodes_per_day", 1, 0, 100)
        legacy_max = getint("pipeline", "archive_per_run", 12, 1, 100)
        self.max_archive_per_day = getint(
            "pipeline", "max_archive_per_day", legacy_max, 1, 100)
        self.selection_pool = getint("pipeline", "selection_pool", 40, 1, 200)
        self.archive_duration_center_seconds = getint(
            "pipeline", "archive_duration_center_seconds", 0, 0, 86400)
        self.archive_review_min_seconds = getint(
            "pipeline", "archive_review_min_seconds", 0, 0, 3600)
        self.prepare_min_free_gb = getint(
            "pipeline", "prepare_min_free_gb", 40, 1, 2000)
        self.bitrate_kbps = getint("pipeline", "bitrate_kbps", 96, 32, 320)
        self.mono = getbool("pipeline", "mono", True)
        self.loudnorm = getbool("pipeline", "loudnorm", True)
        self.max_download_mb = getint("pipeline", "max_download_mb", 1000, 1, 5000)
        self.max_attempts = getint("pipeline", "max_attempts", 3, 1, 20)
        self.ffmpeg_timeout = getint("pipeline", "ffmpeg_timeout", 1800, 60, 21600)
        self.repair_window_days = getint(
            "pipeline", "repair_window_days", 30, 0, 365)
        self.repair_per_refresh = getint(
            "pipeline", "repair_per_refresh", 2, 0, 20)
        self.repair_retry_hours = getint(
            "pipeline", "repair_retry_hours", 24, 1, 168)
        self.feed_max_items = getint("pipeline", "feed_max_items", 0, 0, 100000)
        self.keep_originals = getbool("pipeline", "keep_originals", False)
        self.epoch_override = get("pipeline", "epoch", "")

        # [content] -- category/title signals pause publication for a human
        # decision. A match never automatically declares content explicit.
        self.review_enabled = getbool("content", "review_enabled", True)
        self.hold_without_article = getbool(
            "content", "hold_without_article", True)
        self.content_recheck_hours = getint(
            "content", "recheck_without_article_hours", 2, 1, 168)
        self.content_recheck_per_refresh = getint(
            "content", "recheck_without_article_per_refresh", 5, 0, 50)
        self.content_scan_intro = getbool(
            "content", "scan_article_introduction", True)
        self.content_scan_recorded = getbool(
            "content", "scan_recorded_revision", True)
        self.content_scan_commons = getbool(
            "content", "scan_commons_metadata", True)
        self.content_scan_parents = getbool(
            "content", "scan_parent_categories", True)
        self.content_soft_min_distinct = getint(
            "content", "soft_min_distinct_terms", 2, 1, 20)
        self.content_soft_min_occurrences = getint(
            "content", "soft_min_total_occurrences", 3, 1, 100)
        self.content_category_cache_days = getint(
            "content", "category_cache_days", 30, 1, 365)
        self.content_category_terms = [
            line.strip() for line in get(
                "content", "category_terms",
                "\n".join(DEFAULT_CONTENT_CATEGORY_TERMS)).splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
        self.content_title_terms = [
            line.strip() for line in get(
                "content", "title_terms",
                "\n".join(DEFAULT_CONTENT_TITLE_TERMS)).splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
        self.content_hard_text_terms = [
            line.strip() for line in get(
                "content", "hard_text_terms",
                "\n".join(DEFAULT_CONTENT_HARD_TEXT_TERMS)).splitlines()
            if line.strip() and not line.lstrip().startswith("#")]
        self.content_soft_text_terms = [
            line.strip() for line in get(
                "content", "soft_text_terms",
                "\n".join(DEFAULT_CONTENT_SOFT_TEXT_TERMS)).splitlines()
            if line.strip() and not line.lstrip().startswith("#")]

        # [site] -- static listing pagination and permanent episode pages
        self.episodes_per_page = getint(
            "site", "episodes_per_page", 25, 5, 100)

        # [images] -- article imagery from the recorded revision
        self.img_enabled = getbool("images", "enabled", True)
        self.img_max = getint("images", "max_images", 12, 0, 40)
        self.img_width = getint("images", "image_width", 800, 200, 2000)
        self.img_art_size = getint("images", "art_size", 1400, 600, 3000)
        self.img_min_px = getint("images", "min_px", 100, 20, 1000)
        self.embed_id3 = getbool("images", "embed_id3_chapters", True)

        # [social] -- votes + comments (served by social_api.py; parsed
        # leniently here because the pipeline only needs to know whether to
        # render the widgets. social_api.py validates its own needs strictly.)
        self.social_enabled = getbool("social", "enabled", True)
        self.social_api_base = get("social", "api_base", "api").strip("/")
        self.social_moderation = get("social", "moderation", "pre").lower()
        self.social_db = get("social", "db_file", "")
        if self.social_moderation not in ("pre", "post"):
            problems.append("[social] moderation must be 'pre' or 'post'")

        # [paths]
        self.data_dir = get("paths", "data_dir", req=True)
        self.web_dir = get("paths", "web_dir", req=True)

        # [migration]
        self.new_feed_url = get("migration", "new_feed_url", "")

        # Cross-field validation
        if self.base_url and not self.base_url.startswith("https://"):
            problems.append("[show] base_url must start with https:// "
                            "(Apple/Spotify require TLS)")
        if self.enclosure_prefix and not self.enclosure_prefix.startswith("https://"):
            problems.append("[show] enclosure_prefix must start with https://")
        if (self.verification_email and not re.fullmatch(
                r"[^@\s]+@[^@\s]+\.[^@\s]+", self.verification_email)):
            problems.append("[show] verification_email must be a valid email address")
        if not self.categories:
            problems.append("[source] categories must list at least one Commons category")
        for d in (self.data_dir, self.web_dir):
            if d and not os.path.isabs(d):
                problems.append("path is not absolute: " + d)
        if self.epoch_override:
            try:
                parse_iso(self.epoch_override)
            except ValueError:
                problems.append("[pipeline] epoch must be ISO 8601 (e.g. 2026-07-03T00:00:00+00:00)")
        if self.new_feed_url and not self.new_feed_url.startswith("https://"):
            problems.append("[migration] new_feed_url must start with https://")
        if self.min_episodes_per_day > self.max_archive_per_day:
            problems.append("[pipeline] min_episodes_per_day cannot exceed "
                            "max_archive_per_day")
        if self.selection_pool < self.max_archive_per_day:
            problems.append("[pipeline] selection_pool must be at least "
                            "max_archive_per_day")

        if problems:
            raise FatalError("config problems:\n  - " + "\n  - ".join(problems))

        self.feed_url = self.base_url + "/feed.xml"
        self.site_url = self.base_url + "/"
        self.audio_dir = os.path.join(self.web_dir, "audio")
        self.chapters_dir = os.path.join(self.web_dir, "chapters")
        self.chapters_img_dir = os.path.join(self.web_dir, "chapters", "img")
        self.ep_art_dir = os.path.join(self.web_dir, "art", "episodes")
        self.tmp_dir = os.path.join(self.data_dir, "tmp")
        self.originals_dir = os.path.join(self.data_dir, "originals")
        self.prepared_dir = os.path.join(self.data_dir, "prepared")
        self.prepared_audio_dir = os.path.join(self.prepared_dir, "audio")
        self.db_path = os.path.join(self.data_dir, "spokenpod.db")
        self.log_path = os.path.join(self.data_dir, "spokenpod.log")
        self.lock_path = os.path.join(self.data_dir, ".lock")
        self.prepare_lock_path = os.path.join(self.data_dir, "prepare.lock")
        if not self.social_db:
            self.social_db = os.path.join(self.data_dir, "social", "interactions.db")

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.tmp_dir, self.prepared_audio_dir,
                  self.web_dir, self.audio_dir,
                  self.chapters_dir, self.chapters_img_dir, self.ep_art_dir,
                  os.path.join(self.web_dir, os.path.dirname(self.artwork_file) or ".")):
            os.makedirs(d, exist_ok=True)
        if self.keep_originals:
            os.makedirs(self.originals_dir, exist_ok=True)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS episodes (
    pageid          INTEGER PRIMARY KEY,    -- Commons page id (stable, integer)
    commons_title   TEXT    NOT NULL,       -- e.g. 'File:En-Foo-article.ogg'
    cm_timestamp    TEXT,                   -- when the file joined the category
    is_new_upload   INTEGER NOT NULL DEFAULT 0,
    drip_rank       REAL    NOT NULL,       -- stable random order for the drip
    archive_order   INTEGER,                -- frozen center-out archive order
    status          TEXT    NOT NULL DEFAULT 'discovered',
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    -- enrichment
    file_url        TEXT, desc_url TEXT, sha1 TEXT, byte_size INTEGER, mime TEXT,
    source_duration_s REAL,             -- Commons duration from bulk inventory
    upload_ts       TEXT,                   -- latest version's upload time
    first_upload_ts TEXT,                   -- original recording upload time
    uploader        TEXT, artist TEXT,
    license_name    TEXT, license_url TEXT,
    article_title   TEXT, article_url TEXT, summary TEXT,
    recorded_article_title TEXT,          -- title named by source metadata
    article_source  TEXT NOT NULL DEFAULT '',
    article_evidence_json TEXT,
    association_audit TEXT NOT NULL DEFAULT '',
    article_class   TEXT,                   -- current assessment (FA/GA/B/...)
    rev_id          INTEGER,                -- article revision when recorded
    rev_ts          TEXT, rev_url TEXT,
    rev_source      TEXT NOT NULL DEFAULT '',
    recorded_date   TEXT,                   -- YYYY, YYYY-MM, or YYYY-MM-DD
    recorded_date_precision INTEGER,        -- Wikibase 9/10/11
    recorded_date_source TEXT NOT NULL DEFAULT '',
    images_json     TEXT,                   -- [{file,page,img,cap}, ...]
    has_art         INTEGER NOT NULL DEFAULT 0,
    episode_title   TEXT,
    -- listener-safety review (matches pause for a human decision)
    explicit        INTEGER NOT NULL DEFAULT 0,
    content_review  TEXT    NOT NULL DEFAULT '',
    content_flags_json TEXT,
    content_categories_json TEXT,
    commons_categories_json TEXT,
    commons_description TEXT,
    content_evidence_json TEXT,
    content_scan_rev_id INTEGER,
    content_scanned_at TEXT,
    content_audit   TEXT NOT NULL DEFAULT '',
    reviewed_at     TEXT,
    -- output
    mp3_file        TEXT, mp3_bytes INTEGER, duration_s REAL,
    audio_fingerprint TEXT,              -- raw Chromaprint integers as JSON
    fingerprint_version TEXT,
    duplicate_of    INTEGER,              -- canonical Commons pageid
    duplicate_score REAL,
    duplicate_reason TEXT,
    duplicate_detected_at TEXT,
    prepared_at     TEXT, published_at TEXT,
    created_at      TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_episodes_status ON episodes(status);
CREATE INDEX IF NOT EXISTS idx_episodes_pub    ON episodes(published_at);
CREATE TABLE IF NOT EXISTS archive_sources (
    pageid INTEGER PRIMARY KEY REFERENCES episodes(pageid) ON DELETE CASCADE,
    article TEXT NOT NULL, reference_rev INTEGER NOT NULL, linked INTEGER NOT NULL,
    listed INTEGER NOT NULL, sha1 TEXT NOT NULL, license TEXT NOT NULL,
    sampled INTEGER NOT NULL, checked TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS archive_wikidata (
    pageid INTEGER PRIMARY KEY REFERENCES archive_sources(pageid) ON DELETE CASCADE,
    item TEXT NOT NULL, checked TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS content_category_cache (
    wiki        TEXT NOT NULL,
    category    TEXT NOT NULL,
    parents_json TEXT NOT NULL,
    checked_at  TEXT NOT NULL,
    PRIMARY KEY (wiki, category)
);
"""


def normalize_stored_episode_titles(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT pageid,episode_title FROM episodes"
        " WHERE INSTR(COALESCE(episode_title,''),'_')>0").fetchall()
    updates = [
        (normalize_episode_title(row["episode_title"]), row["pageid"])
        for row in rows]
    if updates:
        with conn:
            conn.executemany(
                "UPDATE episodes SET episode_title=? WHERE pageid=?", updates)
        log.info("normalized spaces in %d stored episode title(s)", len(updates))
    return len(updates)


def normalize_stored_reader_credits(conn: sqlite3.Connection) -> int:
    """Apply current Commons credit parsing to legacy stored reader strings."""
    rows = conn.execute(
        "SELECT pageid,artist FROM episodes"
        " WHERE artist IS NOT NULL AND TRIM(artist)<>''").fetchall()
    updates = []
    for row in rows:
        reader = reader_from_artist(row["artist"])
        if reader and reader != row["artist"]:
            updates.append((reader, row["pageid"]))
    if updates:
        with conn:
            conn.executemany(
                "UPDATE episodes SET artist=? WHERE pageid=?", updates)
        log.info("normalized %d stored reader credit(s)", len(updates))
    return len(updates)


def db_connect(cfg: Config) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    qc.store.migrate(conn, cfg.data_dir)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(episodes)")}
    for name, decl in (("source_duration_s", "REAL"),
                       ("archive_order", "INTEGER"),
                       ("prepared_at", "TEXT"),
                       ("explicit", "INTEGER NOT NULL DEFAULT 0"),
                       ("content_review", "TEXT NOT NULL DEFAULT ''"),
                       ("content_flags_json", "TEXT"),
                       ("content_categories_json", "TEXT"),
                       ("commons_categories_json", "TEXT"),
                       ("commons_description", "TEXT"),
                       ("content_evidence_json", "TEXT"),
                       ("content_scan_rev_id", "INTEGER"),
                       ("content_scanned_at", "TEXT"),
                       ("content_audit", "TEXT NOT NULL DEFAULT ''"),
                       ("reviewed_at", "TEXT"),
                       ("recorded_article_title", "TEXT"),
                       ("article_source", "TEXT NOT NULL DEFAULT ''"),
                       ("article_evidence_json", "TEXT"),
                       ("association_audit", "TEXT NOT NULL DEFAULT ''"),
                       ("rev_source", "TEXT NOT NULL DEFAULT ''"),
                       ("recorded_date", "TEXT"),
                       ("recorded_date_precision", "INTEGER"),
                       ("recorded_date_source", "TEXT NOT NULL DEFAULT ''"),
                       ("audio_fingerprint", "TEXT"),
                       ("fingerprint_version", "TEXT"),
                       ("duplicate_of", "INTEGER"),
                       ("duplicate_score", "REAL"),
                       ("duplicate_reason", "TEXT"),
                       ("duplicate_detected_at", "TEXT")):
        if name not in columns:
            conn.execute("ALTER TABLE episodes ADD COLUMN %s %s" % (name, decl))
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_episodes_duplicate"
        " ON episodes(duplicate_of)")
    normalize_stored_episode_titles(conn)
    normalize_stored_reader_credits(conn)
    normalize_multipart_episode_titles(conn)
    normalize_canonical_episode_titles(conn)
    ensure_center_out_archive_order(cfg, conn)
    return conn


def meta_get(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row["v"] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute("INSERT INTO meta(k,v) VALUES(?,?) "
                     "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))


ARCHIVE_ORDER_CENTER_KEY = "archive_order_center_seconds_v1"


def assign_center_out_archive_order(conn: sqlite3.Connection,
                                    center_seconds: int) -> int:
    """Freeze unpublished archive works from the duration center outward.

    Standalone recordings are individual works. Multipart recordings are
    positioned by their combined runtime and their members occupy consecutive
    slots in part order. A series that has already begun stays at the head.
    """
    require(center_seconds > 0, "archive duration center is positive")
    catalog = conn.execute(
        "SELECT * FROM episodes WHERE is_new_upload=0 AND status<>?",
        (ST_DUPLICATE,)).fetchall()
    remaining = [row for row in catalog
                 if row["status"] not in (ST_PUBLISHED, ST_DUPLICATE)]
    series_info = multipart_series_info(catalog)
    full_series: Dict[str, List[sqlite3.Row]] = {}
    for row in catalog:
        series = series_info.get(int(row["pageid"]))
        if series:
            full_series.setdefault(series["key"], []).append(row)

    grouped: Dict[Tuple[str, Any], List[sqlite3.Row]] = {}
    for row in remaining:
        series = series_info.get(int(row["pageid"]))
        key: Tuple[str, Any] = (
            ("series", series["key"]) if series
            else ("episode", int(row["pageid"])))
        grouped.setdefault(key, []).append(row)

    works = []
    for key, members in grouped.items():
        series_key = key[1] if key[0] == "series" else None
        complete_members = full_series.get(series_key, members)
        duration = sum(float(
            row["duration_s"] or row["source_duration_s"] or 0)
            for row in complete_members)
        random_rank = min(float(row["drip_rank"]) for row in complete_members)
        published = [
            row for row in complete_members if row["status"] == ST_PUBLISHED]
        started_at = min(
            (row["published_at"] or "" for row in published), default="")

        def member_key(row: sqlite3.Row) -> Tuple[Any, ...]:
            series = series_info.get(int(row["pageid"]))
            return (
                series["order"] if series else 0,
                row["first_upload_ts"] or "",
                int(row["pageid"]))

        works.append({
            "key": key,
            "members": sorted(members, key=member_key),
            "duration": duration,
            "random_rank": random_rank,
            "ongoing": bool(published),
            "started_at": started_at,
        })

    ongoing = sorted(
        (work for work in works if work["ongoing"]),
        key=lambda work: (
            work["started_at"], work["random_rank"], str(work["key"])))
    available = [work for work in works if not work["ongoing"]]
    known = [work for work in available if work["duration"] > 0]
    unknown = sorted(
        (work for work in available if work["duration"] <= 0),
        key=lambda work: (work["random_rank"], str(work["key"])))
    left = sorted(
        (work for work in known if work["duration"] <= center_seconds),
        key=lambda work: (
            -work["duration"], work["random_rank"], str(work["key"])))
    right = sorted(
        (work for work in known if work["duration"] > center_seconds),
        key=lambda work: (
            work["duration"], work["random_rank"], str(work["key"])))

    ordered = list(ongoing)
    for index in range(max(len(left), len(right))):
        if index < len(left):
            ordered.append(left[index])
        if index < len(right):
            ordered.append(right[index])
    ordered.extend(unknown)

    updates = []
    archive_order = 1
    for work in ordered:
        for row in work["members"]:
            updates.append((archive_order, int(row["pageid"])))
            archive_order += 1

    with conn:
        conn.execute(
            "UPDATE episodes SET archive_order=NULL"
            " WHERE is_new_upload=0 AND status NOT IN (?,?)",
            (ST_PUBLISHED, ST_DUPLICATE))
        conn.executemany(
            "UPDATE episodes SET archive_order=? WHERE pageid=?", updates)
        conn.execute(
            "INSERT INTO meta(k,v) VALUES(?,?)"
            " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (ARCHIVE_ORDER_CENTER_KEY, str(int(center_seconds))))
    log.info(
        "froze center-out archive order for %d recording(s) in %d work(s)"
        " around %s", len(updates), len(ordered), hms(center_seconds))
    return len(updates)


def ensure_center_out_archive_order(cfg: Config,
                                    conn: sqlite3.Connection) -> int:
    center = cfg.archive_duration_center_seconds
    if center <= 0:
        return 0
    stored = meta_get(conn, ARCHIVE_ORDER_CENTER_KEY)
    unranked = conn.execute(
        "SELECT COUNT(*) FROM episodes WHERE is_new_upload=0"
        " AND status NOT IN (?,?) AND archive_order IS NULL",
        (ST_PUBLISHED, ST_DUPLICATE)).fetchone()[0]
    if stored == str(center) and not unranked:
        return 0
    return assign_center_out_archive_order(conn, center)


RUNTIME_CREDIT_KEY = "runtime_credit_seconds_v1"
RUNTIME_CREDIT_DAY_KEY = "runtime_credit_day_v1"


def accounting_day(cfg: Config, when: Optional[datetime] = None) -> date:
    current = when or utcnow()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(cfg.accounting_timezone).date()


def accounting_day_bounds(cfg: Config, day: date) -> Tuple[str, str]:
    start = datetime(day.year, day.month, day.day,
                     tzinfo=cfg.accounting_timezone)
    end = start + timedelta(days=1)
    return iso(start), iso(end)


def published_today_metrics(cfg: Config, conn: sqlite3.Connection,
                            when: Optional[datetime] = None,
                            is_new_upload: Optional[bool] = None
                            ) -> Tuple[int, float]:
    start, end = accounting_day_bounds(cfg, accounting_day(cfg, when))
    query = ("SELECT COUNT(*) n, COALESCE(SUM(duration_s),0) seconds"
             " FROM episodes WHERE status=? AND published_at>=?"
             " AND published_at<?")
    params: List[Any] = [ST_PUBLISHED, start, end]
    if is_new_upload is not None:
        query += " AND is_new_upload=?"
        params.append(int(is_new_upload))
    row = conn.execute(query, params).fetchone()
    return int(row["n"]), float(row["seconds"] or 0)


def archive_published_today(cfg: Config, conn: sqlite3.Connection,
                            when: Optional[datetime] = None) -> int:
    count, _ = published_today_metrics(
        cfg, conn, when=when, is_new_upload=False)
    return count


def runtime_credit_state(conn: sqlite3.Connection
                         ) -> Optional[Tuple[float, date]]:
    raw_balance = meta_get(conn, RUNTIME_CREDIT_KEY)
    raw_day = meta_get(conn, RUNTIME_CREDIT_DAY_KEY)
    if raw_balance is None and raw_day is None:
        return None
    try:
        require(raw_balance is not None and raw_day is not None,
                "runtime credit metadata is complete")
        return float(raw_balance), date.fromisoformat(raw_day)
    except (ValueError, ContractViolation):
        log.error("runtime credit metadata is invalid; rebuilding at next daily run")
        with conn:
            conn.execute("DELETE FROM meta WHERE k IN (?,?)",
                         (RUNTIME_CREDIT_KEY, RUNTIME_CREDIT_DAY_KEY))
        return None


def _write_runtime_credit(conn: sqlite3.Connection, balance: float,
                          through_day: date) -> None:
    conn.execute(
        "INSERT INTO meta(k,v) VALUES(?,?)"
        " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (RUNTIME_CREDIT_KEY, "%.6f" % balance))
    conn.execute(
        "INSERT INTO meta(k,v) VALUES(?,?)"
        " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (RUNTIME_CREDIT_DAY_KEY, through_day.isoformat()))


def credit_published_runtime(conn: sqlite3.Connection, seconds: float) -> None:
    """Credit a release when the ledger exists; initialization scans history."""
    state = runtime_credit_state(conn)
    if state is None:
        return
    balance, through_day = state
    _write_runtime_credit(conn, balance + max(0.0, float(seconds)), through_day)


def debit_removed_runtime(conn: sqlite3.Connection, seconds: float) -> None:
    """Remove credit for an item withdrawn as a duplicate."""
    state = runtime_credit_state(conn)
    if state is None:
        return
    balance, through_day = state
    _write_runtime_credit(conn, balance - max(0.0, float(seconds)), through_day)


def runtime_credit_for_archive_run(
        cfg: Config, conn: sqlite3.Connection,
        when: Optional[datetime] = None) -> float:
    """Charge one daily target and return credit (positive) or deficit.

    The first run migrates existing feed history into the ledger. Later runs
    debit at most once for each distinct accounting date. If the server misses
    days, the next run debits one day rather than publishing a catch-up flood.
    """
    today = accounting_day(cfg, when)
    target = cfg.target_minutes_per_day * 60.0
    state = runtime_credit_state(conn)
    if state is None:
        rows = conn.execute(
            "SELECT duration_s,published_at FROM episodes WHERE status=?"
            " AND published_at IS NOT NULL AND duration_s>0",
            (ST_PUBLISHED,)).fetchall()
        published_seconds = sum(float(row["duration_s"] or 0) for row in rows)
        days = [accounting_day(cfg, parse_iso(row["published_at"]))
                for row in rows]
        first_day = min(days) if days else today
        charged_days = max(1, (today - first_day).days + 1)
        balance = published_seconds - charged_days * target
        with conn:
            _write_runtime_credit(conn, balance, today)
        log.info("runtime credit initialized from %d release(s) over %d day(s): %s%s",
                 len(rows), charged_days, "+" if balance >= 0 else "-",
                 hms(abs(balance)))
        return balance

    balance, through_day = state
    if today > through_day:
        skipped_days = (today - through_day).days - 1
        balance -= target
        with conn:
            _write_runtime_credit(conn, balance, today)
        if skipped_days > 0:
            log.info("runtime credit advanced one day after %d missed scheduler day(s)",
                     skipped_days)
    elif today < through_day:
        log.warning("accounting date %s precedes ledger date %s; no debit applied",
                    today, through_day)
    return balance


def get_epoch(cfg: Config, conn: sqlite3.Connection) -> datetime:
    """Files whose category timestamp postdates the epoch count as genuinely
    new uploads (published promptly); everything else is archive backlog."""
    if cfg.epoch_override:
        return parse_iso(cfg.epoch_override)
    stored = meta_get(conn, "epoch")
    if stored:
        return parse_iso(stored)
    now = utcnow()
    meta_set(conn, "epoch", iso(now))
    log.info("first scan: epoch set to %s (current catalog treated as archive)", iso(now))
    return now


# --------------------------------------------------------------------------
# Wikimedia API client
# --------------------------------------------------------------------------

def build_session(cfg: Config) -> requests.Session:
    s = requests.Session()
    # Wikimedia API etiquette: descriptive UA with a contact address.
    s.headers["User-Agent"] = "%s/%s (%s) python-requests/%s" % (
        USER_AGENT_PRODUCT, VERSION, cfg.contact, requests.__version__)
    return s


def api_get(session: requests.Session, endpoint: str, params: Dict[str, Any],
            max_tries: int = 5) -> Dict[str, Any]:
    host = urlparse(endpoint).hostname or ""
    require(host in ALLOWED_API_HOSTS, "API host not allowlisted: " + host)
    p = dict(params)
    p.setdefault("format", "json")
    p.setdefault("formatversion", "2")
    p.setdefault("maxlag", "5")  # back off when the cluster is lagged
    last = "no attempts made"
    for attempt in range(1, max_tries + 1):
        try:
            r = session.get(endpoint, params=p, timeout=(10, 60))
        except requests.RequestException as exc:
            last = "network error: %s" % exc
            time.sleep(2 * attempt)
            continue
        if r.status_code in (429, 503):
            wait = int(r.headers.get("Retry-After", 2 * attempt) or 2 * attempt)
            last = "HTTP %d" % r.status_code
            time.sleep(min(wait, 60))
            continue
        if r.status_code != 200:
            raise EpisodeError("API HTTP %d from %s" % (r.status_code, endpoint))
        data = r.json()
        err = data.get("error")
        if err:
            if err.get("code") == "maxlag":
                last = "maxlag"
                time.sleep(3 * attempt)
                continue
            raise EpisodeError("API error %s: %s" % (err.get("code"), err.get("info")))
        time.sleep(0.3)  # politeness between calls
        return data
    raise EpisodeError("API retries exhausted (%s): %s" % (last, endpoint))


def sparql_get(session: requests.Session, endpoint: str, query: str,
               max_tries: int = 4) -> Dict[str, Any]:
    """Run a read-only Wikidata query without MediaWiki API parameters."""
    host = urlparse(endpoint).hostname or ""
    require(host == "query.wikidata.org",
            "SPARQL host not allowlisted: " + host)
    last = "no attempts made"
    for attempt in range(1, max_tries + 1):
        try:
            response = session.get(
                endpoint, params={"query": query, "format": "json"},
                timeout=(10, 120))
        except requests.RequestException as exc:
            last = "network error: %s" % exc
            time.sleep(2 * attempt)
            continue
        if response.status_code in (429, 502, 503, 504):
            wait = int(response.headers.get(
                "Retry-After", 3 * attempt) or 3 * attempt)
            last = "HTTP %d" % response.status_code
            time.sleep(min(wait, 60))
            continue
        if response.status_code != 200:
            raise EpisodeError(
                "SPARQL HTTP %d from %s" %
                (response.status_code, endpoint))
        try:
            data = response.json()
        except ValueError as exc:
            raise EpisodeError("invalid SPARQL JSON: %s" % exc)
        time.sleep(0.3)
        return data
    raise EpisodeError(
        "SPARQL retries exhausted (%s): %s" % (last, endpoint))


# --------------------------------------------------------------------------
# Stage 1: scan
# --------------------------------------------------------------------------

def scan_categories(cfg: Config, session: requests.Session,
                    conn: sqlite3.Connection) -> Tuple[int, int]:
    """Scan Commons categories, retaining independent archive discoveries."""
    epoch = get_epoch(cfg, conn)
    now_iso = iso(utcnow())
    seen: List[Tuple[int]] = []
    new_rows = 0

    for cat in cfg.categories:
        cont: Dict[str, str] = {}
        while True:
            params = {"action": "query", "list": "categorymembers", "cmtitle": cat,
                      "cmtype": "file", "cmprop": "ids|title|timestamp", "cmlimit": "500"}
            params.update(cont)
            data = api_get(session, cfg.commons_api, params)
            members = data.get("query", {}).get("categorymembers", [])
            for m in members:
                pid = int(m["pageid"])
                title = m["title"]
                ts = m.get("timestamp", "")
                seen.append((pid,))
                row = conn.execute("SELECT commons_title, status FROM episodes WHERE pageid=?",
                                   (pid,)).fetchone()
                if row is None:
                    is_new = 1 if (ts and parse_iso(ts) > epoch) else 0
                    with conn:
                        conn.execute(
                            "INSERT INTO episodes (pageid, commons_title, cm_timestamp,"
                            " is_new_upload, drip_rank, status, created_at, updated_at)"
                            " VALUES (?,?,?,?,?,?,?,?)",
                            (pid, title, ts, is_new, random.random(),
                             ST_DISCOVERED, now_iso, now_iso))
                    new_rows += 1
                    log.info("discovered %s%s", title, " [new upload]" if is_new else "")
                else:
                    updates = []
                    args: List[Any] = []
                    if row["commons_title"] != title:  # file was renamed on Commons
                        updates.append("commons_title=?")
                        args.append(title)
                    if row["status"] == ST_GONE:       # came back into the category
                        updates.append("status=?")
                        args.append(ST_DISCOVERED)
                    if updates:
                        args += [now_iso, pid]
                        with conn:
                            conn.execute("UPDATE episodes SET " + ", ".join(updates) +
                                         ", updated_at=? WHERE pageid=?", args)
            cont = data.get("continue") or {}
            if not cont:
                break

    # Mark unpublished rows that fell out of every category as gone.
    with conn:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS seen_now (pid INTEGER PRIMARY KEY)")
        conn.execute("DELETE FROM seen_now")
        conn.executemany("INSERT OR IGNORE INTO seen_now(pid) VALUES (?)", seen)
        gone = conn.execute(
            "UPDATE episodes SET status=?, updated_at=? WHERE status IN (?,?) "
            "AND pageid NOT IN (SELECT pid FROM seen_now) "
            "AND pageid NOT IN (SELECT pageid FROM archive_sources)",
            (ST_GONE, now_iso, ST_DISCOVERED, ST_ERROR)).rowcount
    if gone:
        log.info("marked %d unpublished file(s) gone (left the category/deleted)", gone)
    log.info("scan complete: %d file(s) in category set, %d newly discovered",
             len(set(seen)), new_rows)
    return len(set(seen)), new_rows


def apply_inventory_pages(conn: sqlite3.Connection,
                          pages: Iterable[Dict[str, Any]]) -> Tuple[int, int]:
    """Persist Commons timed-media facts. Returns (updated, unavailable)."""
    updated = 0
    unavailable = 0
    now = iso(utcnow())
    with conn:
        for page in pages:
            infos = page.get("videoinfo") or []
            if page.get("missing") or not infos:
                unavailable += 1
                continue
            info = infos[0]
            try:
                duration = float(info.get("duration") or 0)
                size = int(info.get("size") or 0)
            except (TypeError, ValueError):
                unavailable += 1
                continue
            if duration <= 0 or size <= 0:
                unavailable += 1
                continue
            updated += conn.execute(
                "UPDATE episodes SET source_duration_s=?, byte_size=?,"
                " file_url=COALESCE(NULLIF(?,''),file_url),"
                " desc_url=COALESCE(NULLIF(?,''),desc_url),"
                " mime=COALESCE(NULLIF(?,''),mime), updated_at=? WHERE pageid=?",
                (duration, size, info.get("url", ""),
                 info.get("descriptionurl", ""), info.get("mime", ""), now,
                 int(page["pageid"]))).rowcount
    return updated, unavailable


def inventory_media(cfg: Config, session: requests.Session,
                    conn: sqlite3.Connection, refresh_all: bool = False) -> Dict[str, int]:
    """Inventory duration and source bytes without downloading media files."""
    where = "status<>?"
    args: List[Any] = [ST_GONE]
    if not refresh_all:
        where += " AND (source_duration_s IS NULL OR source_duration_s<=0)"
    pageids = [row["pageid"] for row in conn.execute(
        "SELECT pageid FROM episodes WHERE %s ORDER BY pageid" % where, args)]
    stats = {"requested": len(pageids), "updated": 0, "unavailable": 0}
    for start in range(0, len(pageids), 50):
        batch = pageids[start:start + 50]
        data = api_get(session, cfg.commons_api, {
            "action": "query", "pageids": "|".join(str(pid) for pid in batch),
            "prop": "videoinfo", "viprop": "url|size|mime|mediatype"})
        done, unavailable = apply_inventory_pages(
            conn, data.get("query", {}).get("pages", []))
        stats["updated"] += done
        stats["unavailable"] += unavailable
        log.info("inventory: %d/%d requested (%d durations stored)",
                 min(start + len(batch), len(pageids)), len(pageids), stats["updated"])
    return stats


def inventory_totals(cfg: Config, conn: sqlite3.Connection) -> Dict[str, float]:
    row = conn.execute(
        "SELECT COUNT(*) total,"
        " SUM(CASE WHEN source_duration_s>0 THEN 1 ELSE 0 END) known,"
        " COALESCE(SUM(source_duration_s),0) seconds,"
        " COALESCE(SUM(CASE WHEN source_duration_s>0 THEN byte_size ELSE 0 END),0) bytes"
        " FROM episodes WHERE status<>?", (ST_GONE,)).fetchone()
    seconds = float(row["seconds"] or 0)
    return {"total": float(row["total"] or 0), "known": float(row["known"] or 0),
            "seconds": seconds, "source_bytes": float(row["bytes"] or 0),
            "estimated_mp3_bytes": seconds * cfg.bitrate_kbps * 1000.0 / 8.0}


# --------------------------------------------------------------------------
# Stage 2a: the recorded revision and its images
# --------------------------------------------------------------------------

def choose_revision(cfg: Config, session: requests.Session, article: str,
                    ts: str) -> Tuple[Optional[int], Optional[str]]:
    """The article revision that was current when the recording was first
    uploaded to Commons -- our best proxy for 'the version that was read'."""
    if not ts:
        return None, None
    try:
        data = api_get(session, cfg.enwiki_api, {
            "action": "query", "titles": article, "redirects": "1",
            "prop": "revisions", "rvlimit": "1", "rvdir": "older",
            "rvstart": ts.replace("+00:00", "Z"), "rvprop": "ids|timestamp"})
    except EpisodeError as exc:
        log.warning("revision lookup failed for %s: %s", article, exc)
        return None, None
    pages = data.get("query", {}).get("pages", [])
    if pages and not pages[0].get("missing"):
        revs = pages[0].get("revisions") or []
        if revs:
            return int(revs[0]["revid"]), revs[0].get("timestamp")
    return None, None


def verified_recording_revision(cfg, session, page, article, described, uploaded):
    """A Commons permalink must belong to this article, including its namespace."""
    def lookup(rid):
        result = api_get(session, cfg.enwiki_api, {
            "action": "query", "revids": str(rid), "prop": "revisions",
            "rvprop": "ids|timestamp"})
        return result.get("query", {}).get("pages", [])
    try:
        return qc.recording_revision(
            page, article, described, uploaded, lookup,
            lambda stamp: choose_revision(cfg, session, article, stamp))
    except EpisodeError as exc:
        log.warning("recording revision lookup failed for %s: %s", article, exc)
        return None


def revision_cutoff(recorded_date: Optional[str],
                    precision: Optional[int], fallback: str) -> str:
    """A day-precision recording date is safe for revision selection.

    Month/year-only Wikidata dates improve display but are too imprecise to
    claim an exact historical revision, so retain the upload-time proxy.
    """
    if recorded_date and int(precision or 0) == 11:
        return recorded_date[:10] + "T23:59:59Z"
    return fallback


def fetch_rendered(cfg: Config, session: requests.Session, article: str,
                   revid: Optional[int]) -> str:
    """Rendered HTML of the article, pinned to the recorded revision when
    possible (falls back to the current article)."""
    base = {"action": "parse", "prop": "text",
            "disablelimitreport": "1", "disableeditsection": "1"}
    if revid:
        try:
            params = dict(base)
            params["oldid"] = str(revid)
            data = api_get(session, cfg.enwiki_api, params)
            return data["parse"]["text"]
        except (EpisodeError, KeyError) as exc:
            log.warning("parse oldid=%s failed (%s); using current article", revid, exc)
    params = dict(base)
    params["page"] = article
    params["redirects"] = "1"
    data = api_get(session, cfg.enwiki_api, params)
    return data["parse"]["text"]


class ArticleImageExtractor(HTMLParser):
    """Collects the article's images in document order from rendered HTML.

    MediaWiki wraps content images in <a href="/wiki/File:..."> anchors; the
    caption (when there is one) follows in <figcaption>, a legacy
    div.thumbcaption, or a gallery's div.gallerytext. Everything else in the
    page (nav templates, math, external images) has no /wiki/File: anchor and
    is ignored by construction.
    """

    _CAPTION_DIV = ("thumbcaption", "gallerytext")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.cands: List[Dict[str, Any]] = []
        self._a_file: Optional[str] = None
        self._a_depth = 0
        self._cap_open = 0
        self._cap_idx: Optional[int] = None
        self._cap_buf: List[str] = []
        self._last_img: Optional[int] = None

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        if tag == "a":
            href = a.get("href", "")
            if self._a_file is None and href.startswith("/wiki/File:"):
                name = unquote(href[len("/wiki/File:"):]).replace("_", " ")
                self._a_file = "File:" + name
                self._a_depth = 1
            elif self._a_file is not None:
                self._a_depth += 1
        elif tag == "img" and self._a_file is not None:
            def dim(key: str) -> int:
                try:
                    return int(a.get(key, "0"))
                except ValueError:
                    return 0
            self.cands.append({"file": self._a_file, "src": a.get("src", ""),
                               "w": dim("width"), "h": dim("height"), "cap": ""})
            self._last_img = len(self.cands) - 1
        elif self._cap_open > 0 and tag in ("div", "figcaption"):
            self._cap_open += 1
        elif tag == "figcaption" or (
                tag == "div" and any(c in a.get("class", "")
                                     for c in self._CAPTION_DIV)):
            if self._last_img is not None and not self.cands[self._last_img]["cap"]:
                self._cap_open = 1
                self._cap_idx = self._last_img
                self._cap_buf = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._a_file is not None:
            self._a_depth -= 1
            if self._a_depth <= 0:
                self._a_file = None
        elif self._cap_open > 0 and tag in ("div", "figcaption"):
            self._cap_open -= 1
            if self._cap_open == 0 and self._cap_idx is not None:
                text = re.sub(r"\s+", " ", "".join(self._cap_buf)).strip()
                self.cands[self._cap_idx]["cap"] = text
                self._cap_idx = None
                self._cap_buf = []

    def handle_data(self, data: str) -> None:
        if self._cap_open > 0:
            self._cap_buf.append(data)


class ArticleTextExtractor(HTMLParser):
    """Reduce rendered article HTML to readable body text for term scans."""

    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "param", "source", "track", "wbr"}
    _SKIP_TAGS = {"script", "style", "noscript", "sup"}
    _SKIP_CLASSES = {
        "authority-control", "metadata", "mw-editsection", "navbox",
        "noprint", "reflist", "references", "sistersitebox",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._stack: List[bool] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        current_skip = self._stack[-1] if self._stack else False
        values = {k: (v or "") for k, v in attrs}
        classes = set(values.get("class", "").split())
        skip = (current_skip or tag in self._SKIP_TAGS or
                bool(classes & self._SKIP_CLASSES))
        if tag not in self._VOID:
            self._stack.append(skip)
        if not skip and tag in ("p", "div", "li", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag not in self._VOID and self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        if not self._stack or not self._stack[-1]:
            self.parts.append(data)


def rendered_article_text(html_text: str) -> str:
    parser = ArticleTextExtractor()
    try:
        parser.feed(html_text)
    except Exception as exc:  # noqa: BLE001 - malformed remote HTML is non-fatal
        log.warning("article text extraction aborted: %s", exc)
    return re.sub(r"\s+", " ", " ".join(parser.parts)).strip()


def allowed_commons_image_url(url: str) -> bool:
    """Accept only HTTPS Commons images, including Wikimedia's thumbnail CDN."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or ".." in unquote(parsed.path).split("/"):
        return False
    if parsed.netloc == "thumb.wikimedia.org":
        return parsed.path.startswith("/wikipedia/commons/thumb/")
    return (parsed.netloc == "upload.wikimedia.org"
            and parsed.path.startswith("/wikipedia/commons/"))


def extract_article_images(html_text: str, min_px: int,
                           max_n: int) -> List[Dict[str, str]]:
    """Filter + normalize the extractor's candidates. Only Wikimedia Commons
    hosted files survive (path /wikipedia/commons/), which excludes enwiki's
    local fair-use uploads by construction; tiny renders (icons, flags,
    stub markers) fall below min_px."""
    parser = ArticleImageExtractor()
    try:
        parser.feed(html_text)
    except Exception as exc:  # noqa: BLE001 - hostile HTML must not kill runs
        log.warning("image extraction aborted: %s", exc)
    out: List[Dict[str, str]] = []
    seen = set()
    for c in parser.cands:
        src = c["src"]
        if src.startswith("//"):
            src = "https:" + src
        if not allowed_commons_image_url(src):
            continue  # free files only; local enwiki (fair use) excluded
        if c["w"] and c["h"] and min(c["w"], c["h"]) < min_px:
            continue
        if c["file"] in seen:
            continue
        seen.add(c["file"])
        cap = re.sub(r"\[\d+\]", "", c["cap"])
        cap = re.sub(r"\s+", " ", cap).strip()
        out.append({"file": c["file"], "src": src, "cap": cap[:200]})
        if len(out) >= max_n:
            break
    return out


def commons_thumb_map(cfg: Config, session: requests.Session,
                      files: List[str], width: int) -> Dict[str, str]:
    """Quality thumbnail URLs for a batch of Commons file titles."""
    result: Dict[str, str] = {}
    for i in range(0, len(files), 50):
        batch = files[i:i + 50]
        data = api_get(session, cfg.commons_api, {
            "action": "query", "titles": "|".join(batch),
            "prop": "imageinfo", "iiprop": "url", "iiurlwidth": str(width)})
        q = data.get("query", {})
        denorm = {n["to"]: n["from"] for n in q.get("normalized", [])}
        for pg in q.get("pages", []):
            title = pg.get("title", "")
            orig = denorm.get(title, title)
            infos = pg.get("imageinfo") or []
            if not infos:
                continue
            url = infos[0].get("thumburl") or infos[0].get("url")
            if url:
                result[orig] = url
    return result


_NON_ARTICLE_NAMESPACES = {
    "book", "category", "draft", "education program", "file", "help",
    "media", "mediawiki", "module", "portal", "special", "talk",
    "template", "timedtext", "topic", "user", "wikipedia"}


def article_key(title: str) -> str:
    return re.sub(
        r"\s+", " ", (title or "").replace("_", " ")).strip().casefold()


def enwiki_article_url(title: str) -> str:
    return "https://en.wikipedia.org/wiki/" + quote(
        title.replace(" ", "_"))


def enwiki_link_details(url: str
                        ) -> Tuple[Optional[str], Optional[int]]:
    """Extract a main-namespace title and optional oldid from an enwiki URL."""
    parsed = urlparse(html.unescape(url or ""))
    if (parsed.hostname or "").casefold() != "en.wikipedia.org":
        return None, None
    query = parse_qs(parsed.query, keep_blank_values=True)
    title = ""
    if parsed.path.startswith("/wiki/"):
        title = unquote(parsed.path[len("/wiki/"):])
    elif parsed.path == "/w/index.php":
        title = unquote((query.get("title") or [""])[0])
    title = normalize_episode_title(title)
    if ":" in title:
        namespace = title.split(":", 1)[0].strip().casefold()
        if namespace in _NON_ARTICLE_NAMESPACES:
            title = ""
    oldid: Optional[int] = None
    raw_oldid = (query.get("oldid") or [""])[0]
    if "diff" not in query and re.fullmatch(r"[1-9]\d{0,11}", raw_oldid):
        oldid = int(raw_oldid)
    return title or None, oldid


class CommonsRecordingMetadataParser(HTMLParser):
    """Collect enwiki links and machine-readable dates from a file description."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: List[str] = []
        self.dates: List[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "a" and values.get("href"):
            self.links.append(values["href"])
        elif tag == "time" and values.get("datetime"):
            self.dates.append(values["datetime"])


def normalize_recording_date(value: str
                             ) -> Tuple[Optional[str], Optional[int]]:
    """Return an ISO-shaped date plus Wikibase-compatible precision."""
    plain = strip_html(value or "", max_len=200)
    plain = re.sub(r"\s*\([^)]*\)\s*$", "", plain).strip()
    day = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", plain)
    if day:
        try:
            date.fromisoformat(day.group(1))
            return day.group(1), 11
        except ValueError:
            pass
    month = re.search(r"\b(\d{4}-\d{2})\b", plain)
    if month:
        try:
            datetime.strptime(month.group(1), "%Y-%m")
            return month.group(1), 10
        except ValueError:
            pass
    # Both month-first and day-first uploads occur. Never guess a locale.
    numeric = re.fullmatch(r"([0-9]{1,2})-([0-9]{1,2})-([0-9]{4})", plain)
    if numeric:
        first, second, year_number = map(int, numeric.groups())
        candidates = set()
        for m, d in ((first, second), (second, first)):
            try:
                candidates.add(date(year_number, m, d))
            except ValueError:
                continue
        if len(candidates) == 1:
            return candidates.pop().isoformat(), 11
    for fmt in ("%d %B %Y", "%d %b %Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(plain, fmt).strftime("%Y-%m-%d"), 11
        except ValueError:
            pass
    year = re.search(r"\b((?:19|20)\d{2})\b", plain)
    if year:
        return year.group(1), 9
    return None, None


def parse_commons_recording_metadata(
        description_html: str, date_text: str = "") -> Dict[str, Any]:
    """Extract the source article, exact revision, and recording date."""
    parser = CommonsRecordingMetadataParser()
    try:
        parser.feed(description_html or "")
    except Exception as exc:  # noqa: BLE001 - malformed Commons HTML is non-fatal
        log.warning("Commons recording metadata parsing aborted: %s", exc)
    links = []
    for href in parser.links:
        title, oldid = enwiki_link_details(href)
        if title or oldid:
            links.append({"title": title, "rev_id": oldid})
    revision_links = [item for item in links if item["rev_id"]]
    revision_titles = {
        article_key(item["title"]): item["title"] for item in revision_links
        if item["title"]}
    all_titles = {
        article_key(item["title"]): item["title"] for item in links
        if item["title"]}
    selected_titles = revision_titles or all_titles
    title = (next(iter(selected_titles.values()))
             if len(selected_titles) == 1 else None)
    revision_ids = {int(item["rev_id"]) for item in revision_links}
    rev_id = next(iter(revision_ids)) if len(revision_ids) == 1 else None

    recorded_date, precision = normalize_recording_date(date_text)
    if not recorded_date:
        for candidate in parser.dates:
            recorded_date, precision = normalize_recording_date(candidate)
            if recorded_date:
                break
    return {
        "article": title, "rev_id": rev_id,
        "recorded_date": recorded_date, "date_precision": precision,
        "article_ambiguous": len(selected_titles) > 1,
        "revision_ambiguous": len(revision_ids) > 1,
        "articles": sorted(all_titles.values(), key=str.casefold),
    }


def verify_enwiki_article(
        cfg: Config, session: requests.Session, candidate: str
        ) -> Tuple[Optional[str], Optional[str]]:
    if not candidate:
        return None, None
    try:
        data = api_get(session, cfg.enwiki_api, {
            "action": "query", "titles": candidate, "redirects": "1",
            "prop": "info", "inprop": "url"})
    except EpisodeError as exc:
        log.warning("article lookup failed for %s: %s", candidate, exc)
        return None, None
    pages = data.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing") or int(pages[0].get("ns", 0)) != 0:
        return None, None
    title = pages[0].get("title")
    if not title:
        return None, None
    return title, pages[0].get("fullurl") or enwiki_article_url(title)


def wikidata_audio_candidates(
        cfg: Config, session: requests.Session, commons_title: str
        ) -> Optional[List[Dict[str, Any]]]:
    """Return exact P989 English-language mappings for one Commons file."""
    filename = re.sub(
        r"^File:", "", commons_title or "", flags=re.IGNORECASE)
    audio_uri = (
        "http://commons.wikimedia.org/wiki/Special:FilePath/" +
        quote(filename, safe=""))
    query = """
SELECT ?item ?article ?recordingDate ?datePrecision WHERE {
  VALUES ?audio { <%s> }
  ?item p:P989 ?statement.
  ?statement ps:P989 ?audio;
             pq:P407 wd:Q1860.
  OPTIONAL {
    ?article schema:about ?item;
             schema:isPartOf <https://en.wikipedia.org/>.
  }
  OPTIONAL {
    ?statement pqv:P10135 ?dateNode.
    ?dateNode wikibase:timeValue ?recordingDate;
              wikibase:timePrecision ?datePrecision.
  }
}
""" % audio_uri
    try:
        data = sparql_get(session, cfg.wikidata_sparql, query)
    except EpisodeError as exc:
        log.warning("Wikidata lookup failed for %s: %s", commons_title, exc)
        return None
    candidates: List[Dict[str, Any]] = []
    seen = set()
    for binding in data.get("results", {}).get("bindings", []):
        qid = binding.get("item", {}).get("value", "").rsplit("/", 1)[-1]
        article_uri = binding.get("article", {}).get("value", "")
        title, _ = enwiki_link_details(article_uri)
        try:
            precision = int(
                binding.get("datePrecision", {}).get("value", "0") or 0)
        except ValueError:
            precision = 0
        raw_date = binding.get("recordingDate", {}).get("value", "")
        normalized, inferred_precision = normalize_recording_date(raw_date)
        precision = precision or int(inferred_precision or 0)
        if normalized and precision == 9:
            normalized = normalized[:4]
        elif normalized and precision == 10:
            normalized = normalized[:7]
        key = (qid, article_key(title or ""), normalized or "", precision)
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "item": qid, "article": title,
            "recorded_date": normalized, "date_precision": precision})
    return candidates


def _commons_audio_name(uri: str) -> str:
    path = unquote(urlparse(uri or "").path)
    marker = "/Special:FilePath/"
    return path.split(marker, 1)[1] if marker in path else path.rsplit("/", 1)[-1]


def wikidata_audio_catalog(
        cfg: Config, session: requests.Session
        ) -> Dict[str, List[Dict[str, Any]]]:
    """Fetch the English spoken-audio statements once for a catalog audit."""
    query = """
SELECT ?item ?audio ?article ?recordingDate ?datePrecision WHERE {
  ?item p:P989 ?statement.
  FILTER NOT EXISTS { ?statement wikibase:rank wikibase:DeprecatedRank }
  ?statement ps:P989 ?audio;
             pq:P407 wd:Q1860.
  OPTIONAL {
    ?article schema:about ?item;
             schema:isPartOf <https://en.wikipedia.org/>.
  }
  OPTIONAL {
    ?statement pqv:P10135 ?dateNode.
    ?dateNode wikibase:timeValue ?recordingDate;
              wikibase:timePrecision ?datePrecision.
  }
}
"""
    data = sparql_get(session, cfg.wikidata_sparql, query)
    catalog: Dict[str, List[Dict[str, Any]]] = {}
    for binding in data.get("results", {}).get("bindings", []):
        filename = _commons_audio_name(
            binding.get("audio", {}).get("value", ""))
        if not filename:
            continue
        title, _ = enwiki_link_details(
            binding.get("article", {}).get("value", ""))
        try:
            precision = int(
                binding.get("datePrecision", {}).get("value", "0") or 0)
        except ValueError:
            precision = 0
        normalized, inferred_precision = normalize_recording_date(
            binding.get("recordingDate", {}).get("value", ""))
        precision = precision or int(inferred_precision or 0)
        if normalized and precision == 9:
            normalized = normalized[:4]
        elif normalized and precision == 10:
            normalized = normalized[:7]
        item = {
            "file": filename,
            "item": binding.get(
                "item", {}).get("value", "").rsplit("/", 1)[-1],
            "article": title, "recorded_date": normalized,
            "date_precision": precision}
        key = article_key(filename)
        if item not in catalog.setdefault(key, []):
            catalog[key].append(item)
    return catalog


_SPOKEN_ARTICLES_FILE_LINK = re.compile(
    r"\[\[\s*:\s*File\s*:\s*(?P<file>[^\]|]+?)\s*\|"
    r"\s*(?P<label>[^\]]*?)\s*\]\]", re.IGNORECASE)
_SPOKEN_ARTICLES_HEADING = re.compile(
    r"^(?P<marks>={2,6})\s*(?P<title>.*?)\s*(?P=marks)\s*$")
_SPOKEN_ARTICLES_PART_LABEL = re.compile(
    r"^\(?\s*(?:part|pt\.?|intro(?:duction)?)\b", re.IGNORECASE)


def _spoken_articles_text(value: str) -> str:
    """Conservatively reduce simple wikitext labels to an article candidate."""
    text = html.unescape(value or "")
    text = re.sub(r"<!--.*?-->", "", text)
    for _ in range(4):
        reduced = re.sub(r"\{\{[^{}]*\}\}", "", text)
        if reduced == text:
            break
        text = reduced
    text = re.sub(
        r"\[\[\s*([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]",
        lambda match: match.group(1), text)
    text = text.replace("''", "")
    text = strip_html(text)
    text = re.sub(r"^[*#:;]+", "", text).strip(" \t-–—:;")
    return normalize_episode_title(text)


def parse_spoken_articles_catalog(
        wikitext: str) -> Dict[str, List[Dict[str, str]]]:
    """Map exact Commons filenames to article labels in the curated index.

    Ordinary rows use the file link's label. Multipart rows put the article
    before several ``(Part N)`` links, so each part inherits that leading text.
    Ambiguous duplicate entries remain separate evidence for human review.
    """
    catalog: Dict[str, List[Dict[str, str]]] = {}
    section = ""
    for raw_line in (wikitext or "").splitlines():
        heading = _SPOKEN_ARTICLES_HEADING.match(raw_line.strip())
        if heading:
            section = _spoken_articles_text(heading.group("title"))
            continue
        links = list(_SPOKEN_ARTICLES_FILE_LINK.finditer(raw_line))
        if not links:
            continue
        lead = _spoken_articles_text(raw_line[:links[0].start()])
        for link in links:
            filename = normalize_episode_title(link.group("file"))
            label = _spoken_articles_text(link.group("label"))
            article = (lead if label and _SPOKEN_ARTICLES_PART_LABEL.match(label)
                       else label)
            if not filename or not article:
                continue
            key = article_key(filename)
            candidate = {"article": article, "section": section, "file": filename}
            existing = catalog.setdefault(key, [])
            if not any(article_key(item["article"]) == article_key(article)
                       for item in existing):
                existing.append(candidate)
    return catalog


def spoken_articles_catalog(
        cfg: Config, session: requests.Session
        ) -> Optional[Dict[str, List[Dict[str, str]]]]:
    """Fetch the hand-maintained enwiki index once per process.

    This source is supplementary. An unavailable or malformed index must never
    block Commons processing, and callers distinguish that from an empty match.
    """
    if not cfg.spoken_articles_page:
        return None
    cache_name = "_spokenpod_spoken_articles_catalog"
    session_dict = getattr(session, "__dict__", None)
    if isinstance(session_dict, dict) and cache_name in session_dict:
        return session_dict[cache_name]
    try:
        data = api_get(session, cfg.enwiki_api, {
            "action": "parse", "page": cfg.spoken_articles_page,
            "prop": "wikitext", "redirects": "1"})
        raw = (data.get("parse") or {}).get("wikitext", "")
        if isinstance(raw, dict):
            raw = raw.get("*", "")
        if not isinstance(raw, str) or not raw.strip():
            raise EpisodeError(
                "Spoken Articles index returned no parseable wikitext")
        catalog = parse_spoken_articles_catalog(raw)
    except EpisodeError as exc:
        log.warning("Spoken Articles index unavailable: %s", exc)
        catalog = None
    if isinstance(session_dict, dict):
        session_dict[cache_name] = catalog
    return catalog


def spoken_articles_candidates(
        cfg: Config, session: requests.Session, commons_title: str
        ) -> Optional[List[Dict[str, str]]]:
    catalog = spoken_articles_catalog(cfg, session)
    if catalog is None:
        return None
    filename = re.sub(
        r"^File:", "", commons_title or "", flags=re.IGNORECASE)
    return list(catalog.get(article_key(filename), []))


def _unique_titles(values: Iterable[Optional[str]]) -> List[str]:
    result: Dict[str, str] = {}
    for value in values:
        title = normalize_episode_title(value or "")
        if title:
            result.setdefault(article_key(title), title)
    return sorted(result.values(), key=str.casefold)


def resolve_article_evidence(
        cfg: Config, session: requests.Session,
        commons_page: Dict[str, Any], commons_title: str,
        description_html: str = "", date_text: str = "",
        wikidata: Optional[List[Dict[str, Any]]] = None,
        spoken_articles: Optional[List[Dict[str, str]]] = None
        ) -> Dict[str, Any]:
    """Resolve identity from primary evidence plus the supplementary index."""
    commons = parse_commons_recording_metadata(
        description_html, date_text)
    explicit_title, explicit_url = verify_enwiki_article(
        cfg, session, commons["article"] or "")

    usage_pairs = []
    for use in (commons_page.get("globalusage") or []):
        if use.get("wiki") == "en.wikipedia.org":
            title = normalize_episode_title(use.get("title") or "")
            if title:
                usage_pairs.append((
                    title, use.get("url") or enwiki_article_url(title)))
    usage_titles = _unique_titles(title for title, _ in usage_pairs)

    wd_candidates = (
        wikidata_audio_candidates(cfg, session, commons_title)
        if wikidata is None else wikidata)
    wd_available = wd_candidates is not None
    wd_candidates = wd_candidates or []
    wd_items = {item.get("item") for item in wd_candidates if item.get("item")}
    wd_titles = _unique_titles(item.get("article") for item in wd_candidates)
    wd_unambiguous = len(wd_items) == 1 and len(wd_titles) == 1
    wd_title = wd_titles[0] if wd_unambiguous else None

    index_candidates = (
        spoken_articles_candidates(cfg, session, commons_title)
        if spoken_articles is None else spoken_articles)
    index_available = index_candidates is not None
    index_candidates = index_candidates or []
    verified_index: List[Dict[str, str]] = []
    verified_index_urls: Dict[str, str] = {}
    for item in index_candidates:
        candidate, candidate_url = verify_enwiki_article(
            cfg, session, item.get("article", ""))
        if not candidate:
            continue
        key = article_key(candidate)
        if key not in verified_index_urls:
            verified_index.append({
                "article": candidate, "section": item.get("section", "")})
            verified_index_urls[key] = candidate_url or enwiki_article_url(candidate)
    index_titles = _unique_titles(item.get("article") for item in verified_index)
    index_title = index_titles[0] if len(index_titles) == 1 else None
    filename_title: Optional[str] = None
    filename_url: Optional[str] = None
    usage_disagrees_with_wd = bool(
        wd_title and usage_titles and any(
            article_key(title) != article_key(wd_title)
            for title in usage_titles))
    if (not explicit_title
            and (len(usage_titles) != 1 or usage_disagrees_with_wd)):
        filename_title, filename_url = verify_enwiki_article(
            cfg, session, fallback_title(commons_title))

    selected_title: Optional[str] = None
    selected_url: Optional[str] = None
    source = ""
    if explicit_title:
        selected_title, selected_url = explicit_title, explicit_url
        source = "commons-description"
    elif len(usage_titles) == 1:
        selected_title = usage_titles[0]
        selected_url = next(
            (url for title, url in usage_pairs
             if article_key(title) == article_key(selected_title)),
            enwiki_article_url(selected_title))
        source = "commons-globalusage"
        if (wd_title and filename_title
                and article_key(wd_title) == article_key(filename_title)
                and article_key(wd_title) != article_key(selected_title)):
            selected_title, selected_url = (
                wd_title, enwiki_article_url(wd_title))
            source = "wikidata+filename"
    elif wd_title:
        selected_title, selected_url = wd_title, enwiki_article_url(wd_title)
        source = "wikidata"
    elif filename_title:
        selected_title, selected_url = filename_title, filename_url
        source = "filename"
    elif index_title:
        selected_title = index_title
        selected_url = verified_index_urls.get(
            article_key(index_title), enwiki_article_url(index_title))
        source = "spoken-articles-index"

    issues: List[str] = []
    if commons["article_ambiguous"]:
        issues.append("Commons description names multiple articles: " +
                      ", ".join(commons["articles"]))
    if commons["revision_ambiguous"]:
        issues.append("Commons description names multiple recorded revisions")
    if len(usage_titles) > 1:
        issues.append("Commons globalusage names multiple articles: " +
                      ", ".join(usage_titles))
    if len(wd_items) > 1 or len(wd_titles) > 1:
        issues.append("Wikidata maps this audio to multiple items or articles")
    if len(index_titles) > 1:
        issues.append(
            "Spoken Articles index maps this audio to multiple articles: " +
            ", ".join(index_titles))
    if explicit_title and usage_titles and any(
            article_key(title) != article_key(explicit_title)
            for title in usage_titles):
        issues.append(
            "Commons description article %s disagrees with globalusage %s" %
            (explicit_title, ", ".join(usage_titles)))
    if wd_title and usage_titles and any(
            article_key(title) != article_key(wd_title)
            for title in usage_titles):
        issues.append(
            "Wikidata article %s disagrees with globalusage %s" %
            (wd_title, ", ".join(usage_titles)))
    if (wd_title and explicit_title
            and article_key(wd_title) != article_key(explicit_title)):
        issues.append(
            "Wikidata article %s disagrees with Commons description %s" %
            (wd_title, explicit_title))
    if (wd_title and not explicit_title and not usage_titles
            and filename_title
            and article_key(wd_title) != article_key(filename_title)):
        issues.append(
            "Wikidata article %s disagrees with filename-derived %s" %
            (wd_title, filename_title))
    if (index_title and selected_title
            and source != "spoken-articles-index"
            and article_key(index_title) != article_key(selected_title)):
        issues.append(
            "Spoken Articles index article %s disagrees with selected %s" %
            (index_title, selected_title))

    recorded_date = commons["recorded_date"]
    date_precision = commons["date_precision"]
    date_source = "commons-description" if recorded_date else ""
    wd_dates = {
        (item.get("recorded_date"), int(item.get("date_precision") or 0))
        for item in wd_candidates if item.get("recorded_date")}
    if not recorded_date and len(wd_items) == 1 and len(wd_dates) == 1:
        recorded_date, date_precision = next(iter(wd_dates))
        date_source = "wikidata"

    audit = (ASSOCIATION_NEEDS_REVIEW if issues else
             ASSOCIATION_CLEAN if selected_title else ASSOCIATION_UNVERIFIED)
    evidence = {
        "selected": {"title": selected_title, "source": source},
        "commons_description": {
            "article": commons["article"], "rev_id": commons["rev_id"],
            "recorded_date": commons["recorded_date"],
            "articles": commons["articles"]},
        "globalusage": usage_titles,
        "filename": filename_title,
        "wikidata": wd_candidates,
        "wikidata_available": wd_available,
        "spoken_articles": {
            "available": index_available,
            "page": cfg.spoken_articles_page,
            "candidates": verified_index},
        "issues": issues,
    }
    return {
        "article": selected_title, "url": selected_url,
        "recorded_article": commons["article"],
        "rev_id": commons["rev_id"],
        "recorded_date": recorded_date,
        "date_precision": date_precision,
        "date_source": date_source,
        "source": source, "audit": audit,
        "evidence": evidence, "issues": issues,
    }


def resolve_article(cfg: Config, session: requests.Session,
                    commons_page: Dict[str, Any],
                    commons_title: str) -> Tuple[Optional[str], Optional[str]]:
    """Compatibility wrapper for callers that need only current article data."""
    result = resolve_article_evidence(
        cfg, session, commons_page, commons_title,
        wikidata=[], spoken_articles=[])
    return result["article"], result["url"]


def download_small(cfg: Config, session: requests.Session, url: str,
                   dest: str, cap_mb: int = 40) -> None:
    require(allowed_commons_image_url(url), "refusing non-Commons image URL")
    cap = cap_mb * 1024 * 1024
    got = 0
    with open(dest, "wb") as out:
        with session.get(url, stream=True, timeout=(10, 120),
                         allow_redirects=False) as r:
            if r.status_code != 200:
                raise EpisodeError("image HTTP %d for %s" % (r.status_code, url))
            for chunk in r.iter_content(chunk_size=65536):
                got += len(chunk)
                if got > cap:
                    raise EpisodeError("image exceeded %d MB cap" % cap_mb)
                out.write(chunk)
    ensure(got > 0 and os.path.getsize(dest) == got, "image landed on disk")


def _ffimg(cfg: Config, in_args: List[str], dest: str, quality: int) -> None:
    """Run an ffmpeg still-image operation to dest atomically."""
    part = dest + ".part"
    cmd = (["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
           + in_args + ["-frames:v", "1", "-q:v", str(quality), "-f", "image2", part])
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        if os.path.exists(part):
            os.unlink(part)
        raise EpisodeError("ffmpeg image op failed: " + proc.stderr.strip()[:300])
    ensure(os.path.getsize(part) > 0, "image op produced output")
    os.replace(part, dest)


def make_square_art(cfg: Config, src: str, dest: str, size: int) -> None:
    """Letterbox onto a white square canvas (composites alpha correctly)."""
    _ffimg(cfg, ["-f", "lavfi", "-i", "color=white:s=%dx%d" % (size, size),
                 "-i", src, "-filter_complex",
                 "[1]scale=%d:%d:force_original_aspect_ratio=decrease[im];"
                 "[0][im]overlay=(W-w)/2:(H-h)/2:format=auto,format=yuvj420p"
                 % (size, size)],
           dest, quality=3)


def make_fit_image(cfg: Config, src: str, dest: str, width: int) -> None:
    """Downscale to at most `width` wide (never upscale)."""
    _ffimg(cfg, ["-i", src, "-vf",
                 "scale=min(%d\\,iw):-2,format=yuvj420p" % width],
           dest, quality=4)


def process_images(cfg: Config, session: requests.Session, pageid: int,
                   article: str, revid: Optional[int],
                   rendered_html: Optional[str] = None
                   ) -> Tuple[List[Dict[str, str]], int]:
    """Fetch, filter, resize, and self-host the recorded revision's images.
    Returns (images list for images_json, has_art). Best-effort by contract:
    callers treat any failure as 'no images'."""
    html_text = rendered_html if rendered_html is not None else \
        fetch_rendered(cfg, session, article, revid)
    cands = extract_article_images(html_text, cfg.img_min_px, cfg.img_max)
    if not cands:
        return [], 0
    urls = commons_thumb_map(cfg, session, [c["file"] for c in cands],
                             cfg.img_art_size)
    images: List[Dict[str, str]] = []
    has_art = 0
    for idx, c in enumerate(cands):
        url = urls.get(c["file"])
        if not url:
            continue
        tmp = os.path.join(cfg.tmp_dir, "img-%d-%d" % (pageid, idx))
        try:
            download_small(cfg, session, url, tmp)
            rel = "chapters/img/%d-%02d.jpg" % (pageid, idx)
            make_fit_image(cfg, tmp, os.path.join(cfg.web_dir, rel), cfg.img_width)
            if not has_art:
                make_square_art(cfg, tmp,
                                os.path.join(cfg.ep_art_dir, "%d.jpg" % pageid),
                                cfg.img_art_size)
                has_art = 1
            images.append({
                "file": c["file"],
                "page": "https://commons.wikimedia.org/wiki/"
                        + quote(c["file"].replace(" ", "_")),
                "img": rel, "cap": c["cap"]})
        except (EpisodeError, ContractViolation, requests.RequestException,
                subprocess.TimeoutExpired) as exc:
            log.warning("image %s skipped: %s", c["file"], exc)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        time.sleep(0.2)
    return images, has_art


# --------------------------------------------------------------------------
# Stage 2b: enrich
# --------------------------------------------------------------------------

def enrich(cfg: Config, session: requests.Session, conn: sqlite3.Connection,
           pageid: int) -> sqlite3.Row:
    data = api_get(session, cfg.commons_api, {
        "action": "query", "pageids": str(pageid),
        "prop": "imageinfo|globalusage|categories|revisions",
        "rvprop": "content", "rvslots": "main",
        "iiprop": "url|size|sha1|mime|timestamp|user|extmetadata",
        "iiextmetadatafilter":
            "Artist|LicenseShortName|LicenseUrl|UsageTerms|ImageDescription|"
            "DateTimeOriginal",
        "iilimit": "500",  # all versions: the oldest is the recording date
        "guprop": "url|namespace", "gunamespace": "0", "gulimit": "500",
        "clshow": "!hidden", "cllimit": "max",
    })
    pages = data.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        raise EpisodeError("file no longer exists on Commons (pageid %d)" % pageid)
    page = pages[0]
    infos = page.get("imageinfo") or []
    if not infos:
        raise EpisodeError("no imageinfo for pageid %d" % pageid)
    qc.record_speech(cfg, page, pageid)
    ii = infos[0]  # newest version: what we download
    proof = conn.execute("SELECT sha1,license FROM archive_sources WHERE pageid=?", (pageid,)).fetchone()
    if proof and proof["sha1"] != (ii.get("sha1") or "").lower():
        raise EpisodeError("Archive source changed since verification. Review the replacement.")

    file_url = ii.get("url", "")
    host = urlparse(file_url).hostname or ""
    require(host in ALLOWED_DOWNLOAD_HOSTS, "download host not allowlisted: " + host)

    all_ts = [i.get("timestamp") for i in infos if i.get("timestamp")]
    first_ts = min(all_ts) if all_ts else (ii.get("timestamp") or "")

    ext = {k: v.get("value", "") for k, v in (ii.get("extmetadata") or {}).items()}
    artist = reader_from_artist(ext.get("Artist", "")) or \
        ii.get("user", "") or "a Wikipedia volunteer"
    license_name = strip_html(ext.get("LicenseShortName", "")) or \
        strip_html(ext.get("UsageTerms", "")) or "see file page for license"
    if proof and license_name != proof["license"]:
        raise EpisodeError("Archive license changed since verification. Review the source.")
    license_url = ext.get("LicenseUrl", "").strip()
    raw_description = ext.get("ImageDescription", "")
    commons_description = strip_html(raw_description, max_len=5000)
    artist = qc.transfer_reader(strip_html(ext.get("Artist", "")), commons_description,
                                page.get("title", "")) or artist
    commons_categories = sorted({
        cat.get("title", "") for cat in page.get("categories", [])
        if cat.get("title")}, key=str.casefold)

    row = conn.execute("SELECT commons_title FROM episodes WHERE pageid=?",
                       (pageid,)).fetchone()
    require(row is not None, "enrich() called for unknown pageid %d" % pageid)
    resolution = resolve_article_evidence(
        cfg, session, page, row["commons_title"],
        description_html=raw_description,
        date_text=ext.get("DateTimeOriginal", ""))
    if proof:
        artist = discovery.credited_reader(page, commons_description) or artist
        discovery.preserve_reference(sys.modules[__name__], conn, pageid, resolution)
    article_title, article_url = resolution["article"], resolution["url"]
    resolved_article = article_title
    article_title, series_corrected = canonical_multipart_article(
        conn, pageid, article_title, row["commons_title"])
    if series_corrected and article_title:
        article_url = enwiki_article_url(article_title)
        resolution["source"] = "multipart"
        resolution["evidence"]["selected"] = {
            "title": article_title, "source": "multipart"}
        log.info("multipart article corrected %s: %s -> %s",
                 row["commons_title"], resolved_article or "unresolved",
                 article_title)

    summary, article_class = "", ""
    rev_id, rev_ts, rev_url = None, None, None
    rev_source = ""
    if article_title:
        try:
            wdata = api_get(session, cfg.enwiki_api, {
                "action": "query", "titles": article_title, "redirects": "1",
                "prop": "extracts|pageassessments", "exintro": "1",
                "explaintext": "1", "exchars": "1200", "palimit": "max"})
            wpages = wdata.get("query", {}).get("pages", [])
            if wpages and not wpages[0].get("missing"):
                summary = repair_article_extract(
                    cfg, session, article_title,
                    (wpages[0].get("extract") or "").strip())
                article_class = best_class(wpages[0].get("pageassessments"))
        except EpisodeError as exc:
            log.warning("enwiki enrichment failed for %s: %s", article_title, exc)
        exact = verified_recording_revision(
            cfg, session, page, article_title, resolution["rev_id"], ii.get("timestamp"))
        if exact:
            rev_id, rev_ts, rev_source = exact
        else:
            cutoff = min(filter(None, (first_ts, revision_cutoff(
                resolution["recorded_date"], resolution["date_precision"],
                first_ts))), default="")
            original = qc.transfer_cutoff(page, ii.get("size"), cutoff)
            rev_id, rev_ts = choose_revision(cfg, session, article_title, original)
            rev_source = ("upload-time" if original != cutoff or cutoff == first_ts
                          else "recording-date")
        if rev_id:
            rev_url = "https://en.wikipedia.org/w/index.php?oldid=%d" % rev_id

    episode_title = choose_episode_title(
        conn, pageid, article_title, row["commons_title"])

    with conn:
        conn.execute(
            "UPDATE episodes SET file_url=?, desc_url=?, sha1=?, byte_size=?, mime=?,"
            " upload_ts=?, first_upload_ts=?, uploader=?, artist=?,"
            " license_name=?, license_url=?, article_title=?, article_url=?,"
            " recorded_article_title=?,article_source=?,article_evidence_json=?,"
            " association_audit=?,summary=?, article_class=?,"
            " rev_id=?, rev_ts=?, rev_url=?,rev_source=?,"
            " recorded_date=?,recorded_date_precision=?,recorded_date_source=?,"
            " episode_title=?,commons_categories_json=?,commons_description=?,"
            " updated_at=?"
            " WHERE pageid=?",
            (file_url, ii.get("descriptionurl", ""), (ii.get("sha1") or "").lower(),
             int(ii.get("size") or 0), ii.get("mime", ""), ii.get("timestamp", ""),
             first_ts, ii.get("user", ""), artist, license_name, license_url,
             article_title, article_url, resolution["recorded_article"],
             resolution["source"],
             json.dumps(resolution["evidence"], ensure_ascii=False),
             resolution["audit"], summary, article_class,
             rev_id, rev_ts, rev_url, rev_source,
             resolution["recorded_date"], resolution["date_precision"],
             resolution["date_source"], episode_title,
             json.dumps(commons_categories, ensure_ascii=False)
             if commons_categories else None,
             commons_description or None, iso(utcnow()), pageid))
    result = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    ensure(result is not None and result["file_url"], "enrichment persisted for %d" % pageid)
    return result


def refresh_article_association_for_publish(
        cfg: Config, session: requests.Session,
        conn: sqlite3.Connection, pageid: int) -> sqlite3.Row:
    """Recheck article linkage without changing prepared recording metadata.

    The private backlog may wait years before publication. Commons backlinks
    and article redirects can appear in the meantime, while the exact audio,
    reader, license, and source revision must remain frozen from preparation.
    """
    row = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    require(row is not None, "article recheck called for unknown pageid %d" % pageid)
    try:
        data = api_get(session, cfg.commons_api, {
            "action": "query", "pageids": str(pageid),
            "prop": "globalusage|categories|imageinfo|revisions",
            "rvprop": "content", "rvslots": "main",
            "guprop": "url|namespace", "gunamespace": "0", "gulimit": "500",
            "clshow": "!hidden", "cllimit": "max",
            "iiprop": "extmetadata|sha1", "iilimit": "1",
            "iiextmetadatafilter": "Artist|ImageDescription|DateTimeOriginal"})
    except EpisodeError as exc:
        log.warning("article association recheck failed for %s: %s",
                    row["commons_title"], exc)
        return row
    pages = data.get("query", {}).get("pages", [])
    if not pages or pages[0].get("missing"):
        return row
    page = pages[0]
    qc.record_speech(cfg, page, pageid, positive_only=True)
    commons_categories = sorted({
        cat.get("title", "") for cat in page.get("categories", [])
        if cat.get("title")}, key=str.casefold)
    infos = page.get("imageinfo") or []
    ext = ((infos[0].get("extmetadata") or {}) if infos else {})
    raw_description = (
        (ext.get("ImageDescription") or {}).get("value", ""))
    commons_description = strip_html(raw_description, max_len=5000)
    resolution = resolve_article_evidence(
        cfg, session, page, row["commons_title"],
        description_html=raw_description,
        date_text=(ext.get("DateTimeOriginal") or {}).get("value", ""))
    discovery.preserve_reference(sys.modules[__name__], conn, pageid, resolution)
    article, current_article_url = (
        resolution["article"], resolution["url"])
    resolved_article = article
    article, series_corrected = canonical_multipart_article(
        conn, pageid, article, row["commons_title"])
    if series_corrected and article:
        current_article_url = enwiki_article_url(article)
        resolution["source"] = "multipart"
        resolution["evidence"]["selected"] = {
            "title": article, "source": "multipart"}
        log.info("multipart article corrected %s: %s -> %s",
                 row["commons_title"], resolved_article or "unresolved", article)
    preserve_association_approval(row, resolution)
    if not article:
        with conn:
            conn.execute(
                "UPDATE episodes SET commons_categories_json=?,"
                " commons_description=?,recorded_article_title=?,"
                " article_source=?,article_evidence_json=?,association_audit=?,"
                " recorded_date=COALESCE(?,recorded_date),"
                " recorded_date_precision=COALESCE(?,recorded_date_precision),"
                " recorded_date_source=CASE WHEN ? IS NOT NULL THEN ?"
                " ELSE recorded_date_source END,updated_at=? WHERE pageid=?",
                (json.dumps(commons_categories, ensure_ascii=False)
                 if commons_categories else None,
                 commons_description or None,
                 resolution["recorded_article"], resolution["source"],
                 json.dumps(resolution["evidence"], ensure_ascii=False),
                 resolution["audit"], resolution["recorded_date"],
                 resolution["date_precision"], resolution["recorded_date"],
                 resolution["date_source"], iso(utcnow()), pageid))
        result = conn.execute(
            "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
        ensure(result is not None, "Commons metadata persisted for %d" % pageid)
        return result

    old_article = (row["article_title"] or "").replace("_", " ").strip()
    rev_id, rev_ts, rev_url = row["rev_id"], row["rev_ts"], row["rev_url"]
    rev_source = row["rev_source"] or ""
    same_media = bool(infos and row["sha1"] and infos[0].get("sha1") == row["sha1"])
    exact = verified_recording_revision(
        cfg, session, page, article, resolution["rev_id"], row["upload_ts"]
    ) if same_media and row["status"] != ST_PUBLISHED else None
    if exact:
        rev_id, rev_ts, rev_source = exact
        rev_url = "https://en.wikipedia.org/w/index.php?oldid=%d" % rev_id
    elif not rev_id or article_key(article) != article_key(old_article):
        fallback_ts = (
            row["first_upload_ts"] or row["upload_ts"]
            or row["cm_timestamp"] or "")
        cutoff = revision_cutoff(
            resolution["recorded_date"], resolution["date_precision"],
            fallback_ts)
        if fallback_ts and cutoff > fallback_ts:
            cutoff = fallback_ts
        rev_id, rev_ts = choose_revision(
            cfg, session, article, cutoff)
        rev_source = (
            "recording-date" if cutoff != fallback_ts else "upload-time")
        rev_url = ("https://en.wikipedia.org/w/index.php?oldid=%d" % rev_id
                   if rev_id else None)
    current_article_url = (
        current_article_url or enwiki_article_url(article))
    episode_title = row["episode_title"]
    fallback_episode_title = normalize_episode_title(
        fallback_title(row["commons_title"]))
    desired_title, is_multipart = episode_title_choice(
        conn, pageid, article, row["commons_title"])
    inherited_backlink_title = any(
        article_key(episode_title or "") == article_key(candidate)
        and article_key(candidate) != article_key(article)
        for candidate in resolution["evidence"].get("globalusage", []))
    if (not (episode_title or "").strip()
            or normalize_episode_title(episode_title) == fallback_episode_title
            or (old_article and article_key(episode_title or "")
                == article_key(old_article))
            or inherited_backlink_title
            or is_multipart):
        episode_title = desired_title
    with conn:
        conn.execute(
            "UPDATE episodes SET article_title=?,article_url=?,"
            " recorded_article_title=?,article_source=?,article_evidence_json=?,"
            " association_audit=?,rev_id=?,rev_ts=?,rev_url=?,rev_source=?,"
            " recorded_date=COALESCE(?,recorded_date),"
            " recorded_date_precision=COALESCE(?,recorded_date_precision),"
            " recorded_date_source=CASE WHEN ? IS NOT NULL THEN ?"
            " ELSE recorded_date_source END,episode_title=?,"
            " commons_categories_json=?,commons_description=?,"
            " updated_at=? WHERE pageid=?",
            (article, current_article_url, resolution["recorded_article"],
             resolution["source"],
             json.dumps(resolution["evidence"], ensure_ascii=False),
             resolution["audit"], rev_id, rev_ts, rev_url, rev_source,
             resolution["recorded_date"], resolution["date_precision"],
             resolution["recorded_date"], resolution["date_source"],
             episode_title,
             json.dumps(commons_categories, ensure_ascii=False)
             if commons_categories else None,
             commons_description or None, iso(utcnow()), pageid))
    if article != old_article:
        log.info("publication recheck linked %s -> %s", row["commons_title"], article)
    result = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    ensure(result is not None, "article association recheck persisted for %d" % pageid)
    return result


def _content_text(text: str) -> str:
    """Normalize Wikipedia titles/categories for conservative term matching."""
    return re.sub(r"\s+", " ", (text or "").replace("_", " ").casefold()).strip()


def _content_expression(pattern: str) -> str:
    term = _content_text(pattern)
    expression = re.escape(term).replace(r"\*", r"[a-z0-9]*")
    return r"(?<![a-z0-9])" + expression + r"(?![a-z0-9])"


def content_term_matches(text: str, pattern: str) -> bool:
    """Match a whole term; a trailing ``*`` extends the final word."""
    normalized = _content_text(text)
    term = _content_text(pattern)
    if not normalized or not term:
        return False
    return re.search(_content_expression(pattern), normalized) is not None


def content_term_count(text: str, pattern: str) -> int:
    normalized = _content_text(text)
    if not normalized or not _content_text(pattern):
        return 0
    return len(re.findall(_content_expression(pattern), normalized))


def _json_string_list(value: Any) -> List[str]:
    try:
        result = json.loads(value or "[]")
        return [str(item) for item in result if isinstance(item, str)]
    except (TypeError, ValueError):
        return []


def speech_synthesis_source_reason(row: Any) -> str:
    group, reason = qc.speech_signal(row)
    return reason if group == qc.TTS else ""


def non_article_source_reason(row: sqlite3.Row) -> str:
    """Identify non-article recordings from their own metadata."""
    description = _content_text(row["commons_description"] or "")
    if re.match(r"^file:en-audio template-wikipedia \d+\b",
                _content_text(row["commons_title"] or "")):
        return "Wikipedia audio template"
    if re.match(r"^(?:english\s*:\s*)?(?:(?:american|british) english |english )?"
                r"pronunciation of\b", description):
        return "Commons description identifies a pronunciation"
    # Older rows can lack descriptions. A long reading of an article such
    # as "Pronunciation of GIF" must remain eligible.
    seconds = float(row["duration_s"] or row["source_duration_s"] or 0)
    name = _content_text(row["commons_title"] or "")
    if 0 < seconds < 10 and re.search(
            r"\bpronunciation\.(?:ogg|oga|opus|mp3|wav)$", name):
        return "Short recording explicitly named as a pronunciation"
    return ""


def recording_review_signal(row: sqlite3.Row) -> str:
    reason = non_article_source_reason(row)
    if reason:
        return reason
    seconds = float(row["duration_s"] or row["source_duration_s"] or 0)
    if 0 < seconds < 10:
        return "Check whether this %.1f-second recording reads an article" % seconds
    return ""


def exclude_ineligible_source(cfg: Config, conn: sqlite3.Connection,
                              row: sqlite3.Row) -> bool:
    """Apply source policy before a recording can enter the public feed."""
    reason = non_article_source_reason(row)
    if reason:
        flag = reason if reason == "Wikipedia audio template" else "Pronunciation clip: " + reason
    else:
        return False
    now = iso(utcnow())
    with conn:
        conn.execute(
            "UPDATE episodes SET status=?,explicit=0,content_review=?,"
            " content_flags_json=?,reviewed_at=?,attempts=0,last_error=NULL,"
            " archive_order=NULL,updated_at=? WHERE pageid=? AND status<>?",
            (ST_EXCLUDED, REVIEW_EXCLUDED,
             json.dumps([flag], ensure_ascii=False), now, now,
             row["pageid"], ST_PUBLISHED))
    current = conn.execute(
        "SELECT status FROM episodes WHERE pageid=?", (row["pageid"],)).fetchone()
    if current and current["status"] == ST_EXCLUDED:
        log.warning("source-policy exclusion: %s -- %s",
                    row["commons_title"], reason)
        return True
    return False


def _json_evidence(value: Any) -> List[Dict[str, Any]]:
    try:
        result = json.loads(value or "[]")
        return [item for item in result if isinstance(item, dict)]
    except (TypeError, ValueError):
        return []


def speech_review(cfg, conn, row):
    """An unrelated prior approval cannot release newly flagged audio."""
    if not cfg.exclude_speech_synthesis or row["status"] in (ST_PUBLISHED, ST_EXCLUDED, ST_DUPLICATE):
        return None
    cached = conn.execute(
        "SELECT classification,reason FROM speech_detection WHERE pageid=?",
        (row["pageid"],)).fetchone()
    group, reason = qc.combined_speech(row, cached)
    if not group:
        return None
    evidence = dict(source="Speech synthesis", term=group, severity="review",
                    count=1, detail=group + ": " + reason, sha1=row["sha1"])
    if (row["sha1"] and row["content_review"] in (REVIEW_APPROVED_CLEAN, REVIEW_APPROVED_EXPLICIT)
            and evidence in _json_evidence(row["content_evidence_json"])):
        return None
    return evidence


def hold_speech(conn, row, evidence):
    """Keep the private MP3 and its queue position. Preserve unrelated flags."""
    flags = list(dict.fromkeys([evidence["detail"]] + _review_flags(row)))
    items = [evidence] + [x for x in _json_evidence(row["content_evidence_json"])
                          if x.get("source") != "Speech synthesis"]
    now = iso(utcnow())
    with conn:
        return conn.execute(
            "UPDATE episodes SET status=?,content_review=?,content_flags_json=?,"
            " content_evidence_json=?,reviewed_at=?,updated_at=? WHERE pageid=? AND status=?",
            (ST_REVIEW, REVIEW_PENDING, json.dumps(flags), json.dumps(items), now, now,
             row["pageid"], ST_PREPARED)).rowcount


def hold_prepared_speech(cfg, conn):
    """Filter the entire pool before selection, including cached clean decisions."""
    if not cfg.exclude_speech_synthesis:
        return 0
    held = 0
    for row in conn.execute("SELECT * FROM episodes WHERE status=?", (ST_PREPARED,)).fetchall():
        evidence = speech_review(cfg, conn, row)
        if evidence:
            held += hold_speech(conn, row, evidence)
    return held


def _association_issues(row: sqlite3.Row) -> List[str]:
    try:
        evidence = json.loads(row["article_evidence_json"] or "{}")
        return [str(item) for item in evidence.get("issues", [])
                if str(item).strip()]
    except (TypeError, ValueError):
        return []


def preserve_association_approval(
        row: Any, resolution: Dict[str, Any]) -> None:
    """Keep a human decision only while the selected title/issues are stable."""
    if (row["association_audit"] != ASSOCIATION_APPROVED
            or resolution["audit"] != ASSOCIATION_NEEDS_REVIEW):
        return
    try:
        previous = json.loads(row["article_evidence_json"] or "{}")
    except (TypeError, ValueError):
        return
    old_selected = (previous.get("selected") or {}).get("title") or ""
    new_selected = (
        resolution["evidence"].get("selected") or {}).get("title") or ""
    old_issues = sorted(str(item) for item in previous.get("issues", []))
    new_issues = sorted(str(item) for item in resolution["issues"])
    if (article_key(old_selected) == article_key(new_selected)
            and old_issues == new_issues):
        resolution["audit"] = ASSOCIATION_APPROVED


def clean_empty_extract_parentheses(text: str) -> str:
    """Remove punctuation left behind when MediaWiki omits noexcerpt text."""
    lines = []
    for line in (text or "").splitlines():
        missing_closers = max(0, line.count("(") - line.count(")"))

        def replacement(_match) -> str:
            nonlocal missing_closers
            if missing_closers:
                missing_closers -= 1
                return ")"
            return ""

        line = EMPTY_EXTRACT_PARENS.sub(replacement, line)
        line = re.sub(r"[ \t]+\)", ")", line)
        lines.append(re.sub(r"[ \t]{2,}", " ", line).strip())
    return "\n".join(lines).strip()


def merge_clean_lead_summary(extract: str, clean_lead: str) -> str:
    """Replace a damaged first paragraph while retaining longer extract text."""
    paragraphs = (extract or "").splitlines()
    tail = "\n".join(paragraphs[1:]).strip()
    merged = (clean_lead or "").strip()
    if tail:
        merged += ("\n" if merged else "") + tail
    return clean_empty_extract_parentheses(merged)


def repair_article_extract(cfg: Config, session: requests.Session,
                           article: str, extract: str) -> str:
    """Repair the empty parentheses produced by TextExtracts + noexcerpt.

    Wikipedia's REST summary removes an omitted pronunciation and its
    punctuation together. It supplies only the first paragraph, so retain any
    additional TextExtracts paragraphs after replacing that damaged lead.
    """
    if not EMPTY_EXTRACT_PARENS.search(extract or ""):
        return (extract or "").strip()
    url = ("https://en.wikipedia.org/api/rest_v1/page/summary/"
           + quote(article.replace(" ", "_"), safe="()_"))
    require((urlparse(url).hostname or "") in ALLOWED_API_HOSTS,
            "summary repair host is allowlisted")
    try:
        response = session.get(url, timeout=(10, 30))
        if response.status_code != 200:
            raise EpisodeError("summary endpoint returned HTTP %d"
                               % response.status_code)
        clean_lead = response.json().get("extract") or ""
        if clean_lead.strip():
            log.info("repaired omitted pronunciation artifact in %s", article)
            return merge_clean_lead_summary(extract, clean_lead)
    except (EpisodeError, requests.RequestException, ValueError) as exc:
        log.warning("clean summary fallback failed for %s: %s", article, exc)
    return clean_empty_extract_parentheses(extract)


def fetch_article_screen_metadata(
        cfg: Config, session: requests.Session,
        article: str) -> Tuple[List[str], str, str]:
    """Fetch visible categories, introduction, and assessment in one query."""
    categories: List[str] = []
    introduction, article_class = "", ""
    cont: Dict[str, str] = {}
    while True:
        params: Dict[str, Any] = {
            "action": "query", "titles": article, "redirects": "1",
            "prop": "categories|extracts|pageassessments",
            "clshow": "!hidden", "cllimit": "max",
            "exintro": "1", "explaintext": "1", "exchars": "1200",
            "palimit": "max"}
        params.update(cont)
        data = api_get(session, cfg.enwiki_api, params)
        pages = data.get("query", {}).get("pages", [])
        if not pages or pages[0].get("missing"):
            raise EpisodeError("article no longer resolves: " + article)
        page = pages[0]
        categories.extend(
            cat.get("title", "") for cat in page.get("categories", [])
            if cat.get("title"))
        if not introduction:
            introduction = repair_article_extract(
                cfg, session, article,
                (page.get("extract") or "").strip())
            article_class = best_class(page.get("pageassessments"))
        continuation = data.get("continue")
        if not continuation:
            break
        cont = {str(k): str(v) for k, v in continuation.items()}
    return sorted(set(categories), key=str.casefold), introduction, article_class


def fetch_article_categories(cfg: Config, session: requests.Session,
                             article: str) -> List[str]:
    """Compatibility wrapper used by older integrations and tests."""
    categories, _, _ = fetch_article_screen_metadata(cfg, session, article)
    return categories


def fetch_parent_categories(cfg: Config, session: requests.Session,
                            conn: sqlite3.Connection, wiki: str,
                            categories: List[str]) -> Dict[str, List[str]]:
    """Return one parent level, caching each category for a bounded period."""
    if not cfg.content_scan_parents or not categories:
        return {}
    endpoint = cfg.enwiki_api if wiki == "enwiki" else cfg.commons_api
    now = utcnow()
    result: Dict[str, List[str]] = {}
    missing: List[str] = []
    for category in sorted(set(categories), key=str.casefold):
        cached = conn.execute(
            "SELECT parents_json,checked_at FROM content_category_cache"
            " WHERE wiki=? AND category=?", (wiki, category)).fetchone()
        fresh = False
        if cached:
            try:
                fresh = ((now - parse_iso(cached["checked_at"])).total_seconds()
                         < cfg.content_category_cache_days * 86400)
            except (TypeError, ValueError):
                fresh = False
        if fresh:
            result[category] = _json_string_list(cached["parents_json"])
        else:
            missing.append(category)

    for offset in range(0, len(missing), 50):
        batch = missing[offset:offset + 50]
        collected: Dict[str, List[str]] = {category: [] for category in batch}
        normalized: Dict[str, str] = {}
        cont: Dict[str, str] = {}
        while True:
            params: Dict[str, Any] = {
                "action": "query", "titles": "|".join(batch),
                "prop": "categories", "clshow": "!hidden", "cllimit": "max"}
            params.update(cont)
            data = api_get(session, endpoint, params)
            query = data.get("query", {})
            normalized.update({item["from"]: item["to"]
                               for item in query.get("normalized", [])
                               if item.get("from") and item.get("to")})
            by_title = {page.get("title", ""): page
                        for page in query.get("pages", [])}
            for original in batch:
                title = normalized.get(original, original)
                page = by_title.get(title, {})
                collected[original].extend(
                    cat.get("title", "") for cat in page.get("categories", [])
                    if cat.get("title"))
            continuation = data.get("continue")
            if not continuation:
                break
            cont = {str(k): str(v) for k, v in continuation.items()}
        checked = iso(now)
        with conn:
            for category, parents in collected.items():
                parents = sorted(set(parents), key=str.casefold)
                conn.execute(
                    "INSERT INTO content_category_cache"
                    " (wiki,category,parents_json,checked_at) VALUES(?,?,?,?)"
                    " ON CONFLICT(wiki,category) DO UPDATE SET"
                    " parents_json=excluded.parents_json,"
                    " checked_at=excluded.checked_at",
                    (wiki, category,
                     json.dumps(parents, ensure_ascii=False), checked))
                result[category] = parents
    return result


def _evidence(source: str, term: str, severity: str, count: int,
              flag: str, detail: str = "") -> Dict[str, Any]:
    return {"source": source, "term": term, "severity": severity,
            "count": int(count), "flag": flag, "detail": detail}


def scan_text_evidence(cfg: Config, text: str,
                       source: str) -> List[Dict[str, Any]]:
    evidence: List[Dict[str, Any]] = []
    for severity, patterns in (("hard", cfg.content_hard_text_terms),
                               ("soft", cfg.content_soft_text_terms)):
        for pattern in patterns:
            count = content_term_count(text, pattern)
            if count:
                label = "%s: %s (%dx)" % (source, pattern, count)
                evidence.append(_evidence(
                    source, pattern, severity, count, label))
    return evidence


def _dedupe_evidence(evidence: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    result: List[Dict[str, Any]] = []
    seen = set()
    for item in evidence:
        key = (item.get("source"), item.get("term"), item.get("detail"),
               item.get("severity"))
        if key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def _flags_from_evidence(cfg: Config,
                         evidence: List[Dict[str, Any]]) -> List[str]:
    hard = [item for item in evidence if item.get("severity") == "hard"]
    soft = [item for item in evidence if item.get("severity") == "soft"]
    counts: Dict[str, int] = {}
    for item in soft:
        term = str(item.get("term") or "")
        counts[term] = max(counts.get(term, 0), int(item.get("count") or 0))
    soft_triggered = (
        len([term for term in counts if term]) >= cfg.content_soft_min_distinct
        or sum(counts.values()) >= cfg.content_soft_min_occurrences)
    selected = hard + (soft if soft_triggered else [])
    return list(dict.fromkeys(
        str(item.get("flag")) for item in selected if item.get("flag")))


def evaluate_episode_content(
        cfg: Config, session: requests.Session, conn: sqlite3.Connection,
        row: sqlite3.Row, rendered_holder: Optional[Dict[str, str]] = None,
        refresh_recorded: bool = False
        ) -> Dict[str, Any]:
    """Collect deterministic evidence without changing publication state."""
    evidence: List[Dict[str, Any]] = []
    signal = recording_review_signal(row)
    if signal:
        evidence.append(_evidence(
            "Recording type", "non-article audio", "hard", 1,
            FLAG_RECORDING_TYPE, signal))
    article = (row["article_title"] or "").strip()
    categories: List[str] = []
    introduction = row["summary"] or ""
    article_class = row["article_class"] or ""
    if not article:
        if cfg.hold_without_article:
            evidence.append(_evidence(
                "Article link", "missing", "hard", 1, FLAG_NO_ARTICLE))
    else:
        categories, introduction, article_class = \
            fetch_article_screen_metadata(cfg, session, article)

    title_sources = [row["episode_title"] or "", article,
                     fallback_title(row["commons_title"])]
    for pattern in cfg.content_title_terms:
        if any(content_term_matches(title, pattern) for title in title_sources):
            evidence.append(_evidence(
                "Title", pattern, "hard", 1, "Title term: %s" % pattern))

    for category in categories:
        name = category.removeprefix("Category:")
        for pattern in cfg.content_category_terms:
            if content_term_matches(name, pattern):
                evidence.append(_evidence(
                    "Article category", pattern, "hard", 1,
                    "Category: %s (matched %s)" % (name, pattern), name))

    commons_categories = _json_string_list(row["commons_categories_json"])
    if cfg.content_scan_commons:
        for category in commons_categories:
            name = category.removeprefix("Category:")
            for pattern in cfg.content_category_terms:
                if content_term_matches(name, pattern):
                    evidence.append(_evidence(
                        "Commons category", pattern, "hard", 1,
                        "Commons category: %s (matched %s)" % (name, pattern),
                        name))

    if cfg.content_scan_parents and article:
        for source, wiki, direct in (
                ("Article parent category", "enwiki", categories),
                ("Commons parent category", "commons", commons_categories)):
            if wiki == "commons" and not cfg.content_scan_commons:
                continue
            parents = fetch_parent_categories(
                cfg, session, conn, wiki, direct)
            for child, values in parents.items():
                for parent in values:
                    name = parent.removeprefix("Category:")
                    for pattern in cfg.content_category_terms:
                        if content_term_matches(name, pattern):
                            flag = "%s: %s via %s (matched %s)" % (
                                source, name,
                                child.removeprefix("Category:"), pattern)
                            evidence.append(_evidence(
                                source, "parent:" + pattern, "soft", 1,
                                flag, name))

    if cfg.content_scan_commons and row["commons_description"]:
        evidence.extend(scan_text_evidence(
            cfg, row["commons_description"], "Commons description"))
    if cfg.content_scan_intro and introduction:
        evidence.extend(scan_text_evidence(
            cfg, introduction, "Article introduction"))

    rendered_html: Optional[str] = None
    if cfg.content_scan_recorded and article:
        cached = []
        if (not refresh_recorded and row["rev_id"]
                and row["content_scan_rev_id"] == row["rev_id"]):
            cached = [item for item in _json_evidence(row["content_evidence_json"])
                      if item.get("source") == "Recorded article text"]
        if cached:
            evidence.extend(cached)
        else:
            rendered_html = fetch_rendered(
                cfg, session, article, row["rev_id"])
            evidence.extend(scan_text_evidence(
                cfg, rendered_article_text(rendered_html),
                "Recorded article text"))
            if rendered_holder is not None:
                rendered_holder["html"] = rendered_html

    evidence = _dedupe_evidence(evidence)
    return {"flags": _flags_from_evidence(cfg, evidence),
            "evidence": evidence, "categories": categories,
            "summary": introduction, "article_class": article_class,
            "scan_rev_id": row["rev_id"]}


def screen_episode_content(cfg: Config, session: requests.Session,
                           conn: sqlite3.Connection, pageid: int,
                           force: bool = False,
                           rendered_holder: Optional[Dict[str, str]] = None,
                           archive_review_duration_s: Optional[float] = None
                           ) -> sqlite3.Row:
    """Pause a prepared episode when deterministic signals need review."""
    row = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    require(row is not None, "content screen called for unknown pageid %d" % pageid)
    if not cfg.review_enabled:
        speech = speech_review(cfg, conn, row)
        if speech and hold_speech(conn, row, speech):
            return conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
        return row
    row = refresh_article_association_for_publish(cfg, session, conn, pageid)
    # The recheck can supply a description missing from a prepared record.
    if exclude_ineligible_source(cfg, conn, row):
        return conn.execute(
            "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    speech = speech_review(cfg, conn, row)
    if (not speech and row["content_review"] in (REVIEW_APPROVED_CLEAN, REVIEW_APPROVED_EXPLICIT)
            and row["association_audit"] != ASSOCIATION_NEEDS_REVIEW):
        return row
    if (not speech and row["content_review"] == REVIEW_AUTO_CLEAN and not force
            and row["content_scanned_at"]):
        return row

    result = evaluate_episode_content(
        cfg, session, conn, row, rendered_holder=rendered_holder)
    if rendered_holder is not None:
        rendered_holder["metadata_checked"] = "1"
    flags = list(result["flags"])
    if speech:
        flags.insert(0, speech["detail"])
        result["evidence"].append(speech)
    if (archive_review_duration_s is not None
            and needs_archive_duration_review(
                cfg, row, archive_review_duration_s)):
        own_duration = float(row["duration_s"] or 0)
        if abs(archive_review_duration_s - own_duration) > 0.5:
            detail = "multipart series totals %s" % hms(
                archive_review_duration_s)
        else:
            detail = "recording is %s" % hms(archive_review_duration_s)
        flag = "%s: %s, under %s minimum" % (
            FLAG_SHORT_ARCHIVE_PREFIX, detail,
            hms(cfg.archive_review_min_seconds))
        flags.insert(0, flag)
        result["evidence"].append({
            "source": "Archive duration",
            "term": "minimum-duration",
            "severity": "review",
            "count": 1,
            "detail": flag,
        })
    if row["association_audit"] == ASSOCIATION_NEEDS_REVIEW:
        flags.insert(0, FLAG_ARTICLE_ASSOCIATION)
        for issue in _association_issues(row):
            result["evidence"].append({
                "source": "Article association", "term": "conflict",
                "severity": "review", "count": 1, "detail": issue})
    now = iso(utcnow())
    review = REVIEW_PENDING if flags else REVIEW_AUTO_CLEAN
    status = (ST_REVIEW if flags else
              ST_PREPARED if row["status"] == ST_REVIEW else row["status"])
    with conn:
        conn.execute(
            "UPDATE episodes SET status=?,explicit=0,content_review=?,"
            " content_flags_json=?,content_categories_json=?,"
            " content_evidence_json=?,content_scan_rev_id=?,content_scanned_at=?,"
            " summary=?,article_class=?,reviewed_at=?,updated_at=? WHERE pageid=?",
            (status, review,
             json.dumps(flags, ensure_ascii=False) if flags else None,
             json.dumps(result["categories"], ensure_ascii=False)
             if result["categories"] else None,
             json.dumps(result["evidence"], ensure_ascii=False)
             if result["evidence"] else None,
             result["scan_rev_id"], now, result["summary"],
             result["article_class"], now, now, pageid))
    persisted = conn.execute(
        "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    ensure(persisted is not None, "content screen persisted for %d" % pageid)
    if flags:
        log.warning("content review hold: %s -- %s",
                    persisted["episode_title"], "; ".join(flags))
    else:
        log.info("content screen clean: %s", persisted["episode_title"])
    return persisted


def recheck_missing_article_reviews(cfg: Config, session: requests.Session,
                                    conn: sqlite3.Connection) -> Dict[str, Any]:
    """Retry linkage-only holds; mature-content signals remain manual."""
    stats: Dict[str, Any] = {
        "checked": 0, "released": 0, "still_held": 0,
        "failed": 0, "released_new": []}
    if (not cfg.review_enabled or
            cfg.content_recheck_per_refresh <= 0):
        return stats
    now = iso(utcnow())
    rows = conn.execute(
        "SELECT * FROM episodes WHERE status=? AND content_review=?"
        " AND content_flags_json=?"
        " AND (reviewed_at IS NULL OR"
        " (julianday(?) - julianday(reviewed_at))*24 >= ?)"
        " ORDER BY reviewed_at,pageid LIMIT ?",
        (ST_REVIEW, REVIEW_PENDING, json.dumps([FLAG_NO_ARTICLE]),
         now, cfg.content_recheck_hours,
         cfg.content_recheck_per_refresh)).fetchall()
    for before in rows:
        stats["checked"] += 1
        try:
            after = screen_episode_content(
                cfg, session, conn, before["pageid"], force=True)
        except (EpisodeError, ContractViolation, requests.RequestException,
                OSError) as exc:
            with conn:
                conn.execute(
                    "UPDATE episodes SET reviewed_at=?,updated_at=? WHERE pageid=?",
                    (iso(utcnow()), iso(utcnow()), before["pageid"]))
            stats["failed"] += 1
            log.warning("content-link recheck failed for %s: %s",
                        before["commons_title"], exc)
            continue
        if after["status"] == ST_PREPARED:
            stats["released"] += 1
            if after["is_new_upload"]:
                stats["released_new"].append(after["pageid"])
            log.info("content-link hold released: %s -> %s",
                     before["commons_title"], after["article_title"])
        else:
            stats["still_held"] += 1
    return stats


def refresh_article_for_publish(cfg: Config, session: requests.Session,
                                conn: sqlite3.Connection,
                                pageid: int,
                                association_checked: bool = False,
                                metadata_checked: bool = False,
                                allow_images: bool = True,
                                rendered_html: Optional[str] = None
                                ) -> sqlite3.Row:
    """Refresh current article text/rating and build historical imagery.

    Commons recording metadata stays frozen at preparation time so a later
    file replacement cannot silently change the media that was transcoded.
    """
    row = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    require(row is not None, "article refresh called for unknown pageid %d" % pageid)
    if not association_checked:
        row = refresh_article_association_for_publish(
            cfg, session, conn, pageid)
    summary = row["summary"] or ""
    article_class = row["article_class"] or ""
    article = row["article_title"]
    if article and not metadata_checked:
        try:
            data = api_get(session, cfg.enwiki_api, {
                "action": "query", "titles": article, "redirects": "1",
                "prop": "extracts|pageassessments", "exintro": "1",
                "explaintext": "1", "exchars": "1200", "palimit": "max"})
            pages = data.get("query", {}).get("pages", [])
            if pages and not pages[0].get("missing"):
                summary = repair_article_extract(
                    cfg, session, article,
                    (pages[0].get("extract") or summary).strip())
                article_class = best_class(pages[0].get("pageassessments"))
        except EpisodeError as exc:
            log.warning("current article refresh failed for %s: %s", article, exc)

    images: List[Dict[str, str]] = []
    has_art = 0
    if allow_images and cfg.img_enabled and article:
        try:
            images, has_art = process_images(
                cfg, session, pageid, article, row["rev_id"],
                rendered_html=rendered_html)
        except Exception as exc:  # noqa: BLE001 - imagery is optional by contract
            log.warning("image pipeline failed for %s (continuing without): %s",
                        article, exc)
    with conn:
        conn.execute(
            "UPDATE episodes SET summary=?, article_class=?, images_json=?,"
            " has_art=?, updated_at=? WHERE pageid=?",
            (summary, article_class,
             json.dumps(images, ensure_ascii=False) if images else None,
             has_art, iso(utcnow()), pageid))
    result = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    ensure(result is not None, "article refresh persisted for %d" % pageid)
    return result


# --------------------------------------------------------------------------
# Stage 3: fetch audio
# --------------------------------------------------------------------------

def fetch_original(cfg: Config, session: requests.Session, row: sqlite3.Row) -> str:
    url = row["file_url"]
    host = urlparse(url).hostname or ""
    require(host in ALLOWED_DOWNLOAD_HOSTS, "refusing download from " + host)
    expected_size = int(row["byte_size"] or 0)
    expected_sha1 = (row["sha1"] or "").lower()
    cap = cfg.max_download_mb * 1024 * 1024
    if expected_size > cap:
        raise EpisodeError("original is %.1f MB, over max_download_mb=%d"
                           % (expected_size / 1048576.0, cfg.max_download_mb))

    fd, tmp_path = tempfile.mkstemp(prefix="orig-%d-" % row["pageid"], dir=cfg.tmp_dir)
    digest = hashlib.sha1()
    got = 0
    try:
        with os.fdopen(fd, "wb") as out:
            with session.get(url, stream=True, timeout=(10, 600)) as r:
                if r.status_code != 200:
                    raise EpisodeError("download HTTP %d for %s" % (r.status_code, url))
                for chunk in r.iter_content(chunk_size=65536):
                    got += len(chunk)
                    if got > cap:
                        raise EpisodeError("download exceeded size cap")
                    digest.update(chunk)
                    out.write(chunk)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise
    if expected_size and got != expected_size:
        os.unlink(tmp_path)
        raise EpisodeError("size mismatch: expected %d, got %d bytes" % (expected_size, got))
    if expected_sha1 and digest.hexdigest() != expected_sha1:
        os.unlink(tmp_path)
        raise EpisodeError("SHA-1 mismatch on downloaded file (corruption or tampering)")
    ensure(os.path.getsize(tmp_path) == got and got > 0, "download landed on disk intact")
    return tmp_path


# --------------------------------------------------------------------------
# Stage 4: transcode + chapters
# --------------------------------------------------------------------------

def ffprobe_duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise EpisodeError("ffprobe failed: " + out.stderr.strip()[:400])
    try:
        return float(out.stdout.strip())
    except ValueError:
        raise EpisodeError("ffprobe returned no duration for " + path)


def transcode(cfg: Config, pageid: int, title: str, artist: str,
              src: str, dest_dir: Optional[str] = None) -> Tuple[str, int, float]:
    """Ogg/whatever -> normalized MP3 in the requested directory. Returns
    (filename, bytes, duration_seconds)."""
    require(os.path.isfile(src) and os.path.getsize(src) > 0, "source audio exists")
    fname = "%d-%s.mp3" % (pageid, slugify(title))
    output_dir = dest_dir or cfg.audio_dir
    os.makedirs(output_dir, exist_ok=True)
    dest = os.path.join(output_dir, fname)
    part = dest + ".part"

    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
           "-i", src, "-vn"]
    if cfg.mono:
        cmd += ["-ac", "1"]
    cmd += ["-ar", "44100"]
    if cfg.loudnorm:
        cmd += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]  # -16 LUFS: podcast norm
    cmd += ["-codec:a", "libmp3lame", "-b:a", "%dk" % cfg.bitrate_kbps,
            "-f", "mp3",  # output goes to a .part temp name; never infer format
            "-id3v2_version", "3",
            "-metadata", "title=" + title,
            "-metadata", "artist=" + artist,
            "-metadata", "album=" + cfg.title,
            "-metadata", "album_artist=" + cfg.author,
            "-metadata", "genre=Podcast",
            part]
    # CWE-78: list form, no shell; title/artist are data, not code.
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=cfg.ffmpeg_timeout)
    if proc.returncode != 0:
        if os.path.exists(part):
            os.unlink(part)
        raise EpisodeError("ffmpeg failed: " + proc.stderr.strip()[:400])

    duration = ffprobe_duration(part)
    ensure(duration > 0, "transcoded file has positive duration")
    os.replace(part, dest)
    size = os.path.getsize(dest)
    ensure(size > 0, "transcoded file is non-empty")
    return fname, size, duration


def build_chapter_list(cfg: Config, row: sqlite3.Row) -> List[Dict[str, Any]]:
    """Evenly spaced image chapters across the episode. Timing is arbitrary
    by necessity: nothing maps article sections to audio positions without
    speech alignment, so this is a slideshow, not a table of contents."""
    if row["explicit"]:
        return []
    try:
        images = json.loads(row["images_json"] or "[]")
    except (ValueError, TypeError):
        return []
    duration = float(row["duration_s"] or 0)
    if not images or duration <= 0:
        return []
    n = len(images)
    out = []
    for i, im in enumerate(images):
        title = im.get("cap") or re.sub(
            r"^File:|\.[A-Za-z0-9]{1,5}$", "", im.get("file", ""))
        out.append({"start": duration * i / n,
                    "title": truncate(title, 80) or "Image %d" % (i + 1),
                    "img": im.get("img", ""), "page": im.get("page", "")})
    return out


def _set_id3_core_frames(cfg: Config, tags: ID3, row: sqlite3.Row) -> None:
    """Replace listener-facing text frames with current catalog metadata."""
    values = (
        ("TIT2", TIT2, row["episode_title"] or row["commons_title"]),
        ("TPE1", TPE1, row["artist"] or "Wikipedia volunteer"),
        ("TALB", TALB, cfg.title),
        ("TPE2", TPE2, cfg.author),
        ("TCON", TCON, "Podcast"),
    )
    for frame_id, frame_type, value in values:
        tags.delall(frame_id)
        tags.add(frame_type(encoding=3, text=[value]))


def refresh_id3_core_tags(cfg: Config, path: str, row: sqlite3.Row) -> None:
    """Refresh scrobbler-facing ID3 frames while preserving audio and artwork."""
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    _set_id3_core_frames(cfg, tags, row)
    tags.save(path, v2_version=3)


def embed_id3_chapters(cfg: Config, path: str, row: sqlite3.Row) -> None:
    """Refresh core ID3 metadata and optionally embed chapter images.

    Apple Podcasts, Overcast, and Pocket Casts display the chapter frames while
    playing. Never fails the episode: tagging is decoration.
    """
    if not HAVE_MUTAGEN:
        return
    try:
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        _set_id3_core_frames(cfg, tags, row)
        if not cfg.embed_id3:
            tags.save(path, v2_version=3)
            return
        chapters = build_chapter_list(cfg, row)
        tags.delall("CHAP")
        tags.delall("CTOC")
        tags.delall("APIC")
        art_path = os.path.join(cfg.ep_art_dir, "%d.jpg" % row["pageid"])
        if row["has_art"] and os.path.isfile(art_path):
            with open(art_path, "rb") as fh:
                tags.add(APIC(encoding=3, mime="image/jpeg", type=3,
                              desc="cover", data=fh.read()))
        ids: List[str] = []
        duration_ms = int(float(row["duration_s"] or 0) * 1000)
        for i, ch in enumerate(chapters):
            cid = "ch%02d" % i
            ids.append(cid)
            end_ms = (int(chapters[i + 1]["start"] * 1000)
                      if i + 1 < len(chapters) else duration_ms)
            sub = [TIT2(encoding=3, text=[ch["title"]])]
            img_path = os.path.join(cfg.web_dir, ch["img"])
            if os.path.isfile(img_path):
                with open(img_path, "rb") as fh:
                    sub.append(APIC(encoding=3, mime="image/jpeg", type=0,
                                    desc="", data=fh.read()))
            tags.add(CHAP(element_id=cid, start_time=int(ch["start"] * 1000),
                          end_time=end_ms, sub_frames=sub))
        if ids:
            tags.add(CTOC(element_id="toc",
                          flags=CTOCFlags.TOP_LEVEL | CTOCFlags.ORDERED,
                          child_element_ids=ids,
                          sub_frames=[TIT2(encoding=3, text=["Chapters"])]))
        tags.save(path, v2_version=3)
    except Exception as exc:  # noqa: BLE001 - tagging must never block publish
        log.warning("ID3 chapter embed failed for %s: %s", path, exc)


# --------------------------------------------------------------------------
# Stage 5: private preparation + publication
# --------------------------------------------------------------------------

def _media_paths(cfg: Config, row: sqlite3.Row) -> Tuple[str, str]:
    fname = row["mp3_file"] or ""
    return (os.path.join(cfg.prepared_audio_dir, fname),
            os.path.join(cfg.audio_dir, fname))


def find_fpcalc() -> Optional[str]:
    """Find Chromaprint locally; no AcoustID network service is used."""
    bundled = os.path.join(
        os.path.dirname(os.path.realpath(__file__)),
        "vendor", "chromaprint", "usr", "bin", "fpcalc")
    for candidate in (shutil.which("fpcalc"), bundled):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def generate_audio_fingerprint(path: str) -> List[int]:
    """Return a bounded raw Chromaprint fingerprint for a local audio file."""
    tool = find_fpcalc()
    if not tool:
        raise EpisodeError(
            "fpcalc is unavailable (install libchromaprint-tools)")
    proc = subprocess.run(
        [tool, "-raw", "-json", "-algorithm", "2", "-length",
         str(FINGERPRINT_SECONDS), path],
        capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise EpisodeError("fpcalc failed: " + proc.stderr.strip()[:400])
    try:
        values = json.loads(proc.stdout)["fingerprint"]
        require(isinstance(values, list) and len(values) >= 16,
                "fpcalc returned a usable fingerprint")
        return [int(value) & 0xffffffff for value in values]
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise EpisodeError("fpcalc returned malformed JSON") from exc


def fingerprint_similarity(a: List[int], b: List[int]) -> float:
    """Return alignment-tolerant Chromaprint similarity in the range 0..1.

    This follows pyacoustid's local comparison method: count nearly identical
    raw fingerprint words at nearby offsets and use the strongest alignment.
    """
    if not a or not b:
        return 0.0
    counts: Dict[int, int] = {}
    for i, left in enumerate(a):
        jbegin = max(0, i - FINGERPRINT_MAX_ALIGN_OFFSET)
        jend = min(len(b), i + FINGERPRINT_MAX_ALIGN_OFFSET)
        for j in range(jbegin, jend):
            bit_error = bin((left ^ b[j]) & 0xffffffff).count("1")
            if bit_error <= FINGERPRINT_MAX_BIT_ERROR:
                offset = i - j
                counts[offset] = counts.get(offset, 0) + 1
    return max(counts.values(), default=0) / min(len(a), len(b))


def _episode_media_path(cfg: Config, row: sqlite3.Row) -> Optional[str]:
    staged, public = _media_paths(cfg, row)
    for path in (public, staged):
        if row["mp3_file"] and os.path.isfile(path):
            return path
    return None


def episode_fingerprint(cfg: Config, conn: sqlite3.Connection,
                        row: sqlite3.Row) -> List[int]:
    if (row["fingerprint_version"] == FINGERPRINT_VERSION
            and row["audio_fingerprint"]):
        try:
            values = json.loads(row["audio_fingerprint"])
            if isinstance(values, list) and values:
                return [int(value) & 0xffffffff for value in values]
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    path = _episode_media_path(cfg, row)
    require(bool(path), "audio exists before fingerprinting episode %d"
            % row["pageid"])
    values = generate_audio_fingerprint(path or "")
    with conn:
        conn.execute(
            "UPDATE episodes SET audio_fingerprint=?,fingerprint_version=?,"
            " updated_at=? WHERE pageid=?",
            (json.dumps(values, separators=(",", ":")),
             FINGERPRINT_VERSION, iso(utcnow()), row["pageid"]))
    return values


def _identity_key(value: Optional[str]) -> str:
    value = unicodedata.normalize("NFKC", value or "")
    return re.sub(r"\s+", " ", value.replace("_", " ").strip()).casefold()


def _commons_stem(title: str) -> str:
    title = re.sub(r"^File:", "", title or "", flags=re.I)
    title = re.sub(r"\.(?:flac|wav|wave|ogg|oga|mp3|m4a)$", "", title,
                   flags=re.I)
    return _identity_key(title)


def _commons_extension(title: str) -> str:
    match = re.search(r"\.([A-Za-z0-9]+)$", title or "")
    return match.group(1).lower() if match else ""


def duplicate_evidence(left: sqlite3.Row,
                       right: sqlite3.Row) -> Optional[str]:
    """Require descriptive agreement before comparing audio fingerprints."""
    left_duration = float(left["duration_s"] or 0)
    right_duration = float(right["duration_s"] or 0)
    if (not left_duration or not right_duration
            or abs(left_duration - right_duration)
            > FINGERPRINT_DURATION_TOLERANCE):
        return None
    if left["sha1"] and left["sha1"] == right["sha1"]:
        return "identical Commons source hash and duration"
    same_reader = bool(
        _identity_key(left["artist"])
        and _identity_key(left["artist"]) == _identity_key(right["artist"]))
    same_stem = bool(
        _commons_stem(left["commons_title"])
        and _commons_stem(left["commons_title"])
        == _commons_stem(right["commons_title"]))
    different_formats = bool(
        _commons_extension(left["commons_title"])
        and _commons_extension(right["commons_title"])
        and _commons_extension(left["commons_title"])
        != _commons_extension(right["commons_title"]))
    if same_stem and different_formats and same_reader:
        return "same Commons filename stem, reader, duration, and different formats"
    same_article = bool(
        _identity_key(left["article_title"])
        and _identity_key(left["article_title"])
        == _identity_key(right["article_title"]))
    same_date = bool(
        left["recorded_date"] and right["recorded_date"]
        and left["recorded_date"] == right["recorded_date"])
    if same_article and same_reader and same_date:
        return "same article, reader, recorded date, and duration"
    return None


def _source_quality(row: sqlite3.Row) -> int:
    return {"wav": 4, "wave": 4, "flac": 4, "m4a": 3,
            "ogg": 2, "oga": 2, "mp3": 1}.get(
                _commons_extension(row["commons_title"]), 0)


def canonical_duplicate_row(left: sqlite3.Row,
                            right: sqlite3.Row) -> sqlite3.Row:
    published = [row for row in (left, right)
                 if row["status"] == ST_PUBLISHED]
    if published:
        return min(published, key=lambda row: (
            row["published_at"] or "", int(row["pageid"])))
    return min((left, right), key=lambda row: (
        -_source_quality(row), row["first_upload_ts"] or row["upload_ts"] or "",
        int(row["pageid"])))


def _likely_duplicate_pairs(rows: List[sqlite3.Row]) -> List[Tuple[int, int]]:
    groups: Dict[Tuple[Any, ...], List[sqlite3.Row]] = {}
    for row in rows:
        stem = _commons_stem(row["commons_title"])
        if stem:
            groups.setdefault(("stem", stem), []).append(row)
        article = _identity_key(row["article_title"])
        reader = _identity_key(row["artist"])
        recorded = row["recorded_date"] or ""
        if article and reader and recorded:
            groups.setdefault(
                ("article", article, reader, recorded), []).append(row)
        if row["sha1"]:
            groups.setdefault(("sha1", row["sha1"]), []).append(row)
    pairs = set()
    for members in groups.values():
        for index, left in enumerate(members):
            for right in members[index + 1:]:
                pairs.add(tuple(sorted(
                    (int(left["pageid"]), int(right["pageid"])))))
    return sorted(pairs)


def reconcile_format_duplicates(
        cfg: Config, conn: sqlite3.Connection, apply: bool = False,
        only_pageid: int = 0) -> List[Dict[str, Any]]:
    """Find only high-confidence format copies of the same performance."""
    rows = conn.execute(
        "SELECT * FROM episodes WHERE status IN (?,?) AND duration_s>0"
        " AND mp3_file IS NOT NULL", (ST_PREPARED, ST_PUBLISHED)).fetchall()
    matches = []
    for left_id, right_id in _likely_duplicate_pairs(rows):
        if only_pageid and only_pageid not in (left_id, right_id):
            continue
        left = conn.execute(
            "SELECT * FROM episodes WHERE pageid=?", (left_id,)).fetchone()
        right = conn.execute(
            "SELECT * FROM episodes WHERE pageid=?", (right_id,)).fetchone()
        if (not left or not right
                or left["status"] not in (ST_PREPARED, ST_PUBLISHED)
                or right["status"] not in (ST_PREPARED, ST_PUBLISHED)):
            continue
        evidence = duplicate_evidence(left, right)
        if not evidence:
            continue
        try:
            score = fingerprint_similarity(
                episode_fingerprint(cfg, conn, left),
                episode_fingerprint(cfg, conn, right))
        except (EpisodeError, ContractViolation, OSError,
                subprocess.TimeoutExpired) as exc:
            if apply and only_pageid:
                raise
            log.warning("duplicate comparison skipped for %d/%d: %s",
                        left_id, right_id, exc)
            continue
        if score < FINGERPRINT_MATCH_THRESHOLD:
            continue
        canonical = canonical_duplicate_row(left, right)
        duplicate = right if canonical["pageid"] == left["pageid"] else left
        reason = "%s; Chromaprint similarity %.3f" % (evidence, score)
        matches.append({
            "canonical": int(canonical["pageid"]),
            "duplicate": int(duplicate["pageid"]),
            "score": score,
            "reason": reason,
        })
        if not apply:
            continue
        was_published = duplicate["status"] == ST_PUBLISHED
        now = iso(utcnow())
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,duplicate_of=?,duplicate_score=?,"
                " duplicate_reason=?,duplicate_detected_at=?,archive_order=NULL,"
                " attempts=0,last_error=NULL,updated_at=? WHERE pageid=?",
                (ST_DUPLICATE, canonical["pageid"], score, reason, now, now,
                 duplicate["pageid"]))
            if was_published:
                debit_removed_runtime(conn, float(duplicate["duration_s"] or 0))
        log.info("suppressed derivative duplicate %d in favor of %d (%.3f)",
                 duplicate["pageid"], canonical["pageid"], score)
    return matches


def _mark_episode_error(conn: sqlite3.Connection, pageid: int, exc: Exception) -> None:
    now = iso(utcnow())
    with conn:
        conn.execute("UPDATE episodes SET status=?, attempts=attempts+1,"
                     " last_error=?, updated_at=? WHERE pageid=?",
                     (ST_ERROR, str(exc)[:1000], now, pageid))
    log.warning("episode %d failed (will retry): %s", pageid, exc)


def recover_stale_preparing(cfg: Config, conn: sqlite3.Connection) -> int:
    stale_seconds = max(3600, cfg.ffmpeg_timeout * 2)
    cutoff = iso(utcnow().replace(microsecond=0))
    # julianday arithmetic avoids depending on a platform-specific datetime
    # modifier and leaves actively transcoding rows alone.
    with conn:
        n = conn.execute(
            "UPDATE episodes SET status=?, last_error=?, updated_at=?"
            " WHERE status=? AND (julianday(?) - julianday(updated_at))*86400 > ?",
            (ST_ERROR, "recovered after interrupted preparation", cutoff,
             ST_PREPARING, cutoff, stale_seconds)).rowcount
    if n:
        log.warning("recovered %d interrupted preparation(s)", n)
    return n


def recover_missing_prepared(cfg: Config, conn: sqlite3.Connection) -> int:
    missing = []
    for row in conn.execute(
            "SELECT pageid,mp3_file FROM episodes WHERE status=?", (ST_PREPARED,)):
        staged, public = _media_paths(cfg, row)
        if not (row["mp3_file"] and
                (os.path.isfile(staged) or os.path.isfile(public))):
            missing.append(row["pageid"])
    if missing:
        now = iso(utcnow())
        with conn:
            conn.executemany(
                "UPDATE episodes SET status=?,last_error=?,updated_at=? WHERE pageid=?",
                [(ST_ERROR, "prepared MP3 is missing", now, pid) for pid in missing])
        log.warning("returned %d missing prepared file(s) to the retry queue",
                    len(missing))
    return len(missing)


def prepare_episode(cfg: Config, session: requests.Session,
                    conn: sqlite3.Connection, pageid: int) -> bool:
    """Transcode one recording into private storage without publishing it."""
    row = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    require(row is not None, "prepare called for unknown pageid %d" % pageid)
    if row["status"] == ST_PUBLISHED:
        return True
    if exclude_ineligible_source(cfg, conn, row):
        return False

    if row["mp3_file"] and float(row["duration_s"] or 0) > 0:
        staged, public = _media_paths(cfg, row)
        existing = staged if os.path.isfile(staged) else public
        if os.path.isfile(existing):
            with conn:
                conn.execute(
                    "UPDATE episodes SET status=?, mp3_bytes=?, prepared_at=COALESCE("
                    " prepared_at,?), attempts=0, last_error=NULL, updated_at=?"
                    " WHERE pageid=?",
                    (ST_PREPARED, os.path.getsize(existing), iso(utcnow()),
                     iso(utcnow()), pageid))
            return True

    now = iso(utcnow())
    with conn:
        claimed = conn.execute(
            "UPDATE episodes SET status=?, updated_at=? WHERE pageid=?"
            " AND status IN (?,?) AND attempts<?",
            (ST_PREPARING, now, pageid, ST_DISCOVERED, ST_ERROR,
             cfg.max_attempts)).rowcount
    if claimed != 1:
        log.info("prepare skipped: pageid %d was claimed or is ineligible", pageid)
        return False

    try:
        row = enrich(cfg, session, conn, pageid)
        if exclude_ineligible_source(cfg, conn, row):
            return False
        src = fetch_original(cfg, session, row)
        try:
            fname, size, duration = transcode(
                cfg, pageid, row["episode_title"], row["artist"], src,
                dest_dir=cfg.prepared_audio_dir)
        finally:
            if os.path.exists(src):
                if cfg.keep_originals:
                    shutil.move(src, os.path.join(
                        cfg.originals_dir, os.path.basename(src)))
                else:
                    os.unlink(src)
        now = iso(utcnow())
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?, mp3_file=?, mp3_bytes=?, duration_s=?,"
                " source_duration_s=COALESCE(source_duration_s,?), prepared_at=?,"
                " attempts=0, last_error=NULL, updated_at=? WHERE pageid=?",
                (ST_PREPARED, fname, size, duration, duration, now, now, pageid))
        try:
            qc.audio(cfg, pageid, os.path.join(cfg.prepared_audio_dir, fname), duration)
        except Exception as exc:
            log.warning("prepared audio QC pending for %s: %s", pageid, exc)
        log.info("prepared: %s (%s, %.1f MB)", row["episode_title"],
                 hms(duration), size / 1048576.0)
        time.sleep(1.0)  # politeness between full-file downloads
        return True
    except (EpisodeError, ContractViolation, requests.RequestException,
            subprocess.TimeoutExpired, OSError) as exc:
        _mark_episode_error(conn, pageid, exc)
        return False


def publish_prepared(cfg: Config, session: requests.Session,
                     conn: sqlite3.Connection, pageid: int) -> bool:
    """Atomically expose prepared audio and then mark the episode published."""
    try:
        row = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
        require(row is not None, "publish called for unknown pageid %d" % pageid)
        if row["status"] == ST_PUBLISHED:
            return True
        if exclude_ineligible_source(cfg, conn, row):
            return False
        require(bool(row["mp3_file"]), "prepared row records an MP3 filename")
        require(float(row["duration_s"] or 0) > 0, "prepared duration is positive")

        rendered_holder: Dict[str, str] = {}
        row = screen_episode_content(
            cfg, session, conn, pageid, force=True,
            rendered_holder=rendered_holder)
        if row["status"] in (ST_REVIEW, ST_EXCLUDED):
            return False
        row = refresh_article_for_publish(
            cfg, session, conn, pageid, association_checked=True,
            metadata_checked=bool(rendered_holder.get("metadata_checked")),
            allow_images=not bool(row["explicit"]),
            rendered_html=rendered_holder.get("html"))
        reconcile_format_duplicates(
            cfg, conn, apply=True, only_pageid=pageid)
        row = conn.execute(
            "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
        if row["status"] != ST_PREPARED:
            return False
        speech = speech_review(cfg, conn, row)
        if speech:
            hold_speech(conn, row, speech)
            return False
        staged, public = _media_paths(cfg, row)
        if os.path.isfile(staged):
            os.replace(staged, public)
        require(os.path.isfile(public), "prepared MP3 exists before publication")
        embed_id3_chapters(cfg, public, row)
        size = os.path.getsize(public)
        try:
            qc.audio(cfg, pageid, public, row["duration_s"])
        except Exception as exc:
            log.warning("audio QC pending for %s: %s", pageid, exc)
        now = iso(utcnow())
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?, mp3_bytes=?, published_at=?,"
                " attempts=0, last_error=NULL, updated_at=? WHERE pageid=?",
                (ST_PUBLISHED, size, now, now, pageid))
            credit_published_runtime(conn, float(row["duration_s"]))
        log.info("published: %s (%s%s)", row["episode_title"], hms(row["duration_s"]),
                 ", %d image(s)" % len(json.loads(row["images_json"] or "[]"))
                 if row["images_json"] else "")
        return True
    except (EpisodeError, ContractViolation, requests.RequestException,
            subprocess.TimeoutExpired, OSError) as exc:
        _mark_episode_error(conn, pageid, exc)
        return False


def process_episode(cfg: Config, session: requests.Session,
                    conn: sqlite3.Connection, pageid: int) -> bool:
    """Prepare and immediately publish one episode (the new-upload path)."""
    return (prepare_episode(cfg, session, conn, pageid)
            and publish_prepared(cfg, session, conn, pageid))


def pick_new_uploads(cfg: Config, conn: sqlite3.Connection) -> List[int]:
    if cfg.review_enabled:
        placeholders = ",".join("?" for _ in REVIEW_READY)
        rows = conn.execute(
            "SELECT pageid FROM episodes WHERE is_new_upload=1 AND"
            " ((status IN (?,?) AND attempts < ?) OR"
            " (status=? AND content_review IN (%s)))"
            " ORDER BY cm_timestamp ASC" % placeholders,
            (ST_DISCOVERED, ST_ERROR, cfg.max_attempts, ST_PREPARED) +
            REVIEW_READY).fetchall()
    else:
        rows = conn.execute(
            "SELECT pageid FROM episodes WHERE is_new_upload=1 AND"
            " ((status IN (?,?) AND attempts < ?) OR status=?)"
            " ORDER BY cm_timestamp ASC",
            (ST_DISCOVERED, ST_ERROR, cfg.max_attempts,
             ST_PREPARED)).fetchall()
    return [r["pageid"] for r in rows]


def pick_archive_candidates(cfg: Config, conn: sqlite3.Connection,
                            limit: int) -> List[int]:
    rows = conn.execute(
        "SELECT * FROM episodes WHERE is_new_upload=0 AND status IN (?,?)"
        " AND attempts < ?",
        (ST_DISCOVERED, ST_ERROR, cfg.max_attempts)).fetchall()
    return [r["pageid"] for r in order_archive_rows(conn, rows)[:limit]]


def prepared_archive_rows(cfg: Config, conn: sqlite3.Connection) -> List[sqlite3.Row]:
    if not cfg.review_enabled:
        rows = conn.execute(
            "SELECT * FROM episodes WHERE is_new_upload=0 AND status=?"
            " AND duration_s>0", (ST_PREPARED,)).fetchall()
    else:
        placeholders = ",".join("?" for _ in REVIEW_READY)
        rows = conn.execute(
            "SELECT * FROM episodes WHERE is_new_upload=0 AND status=?"
            " AND duration_s>0 AND content_review IN (%s)" % placeholders,
            (ST_PREPARED,) + REVIEW_READY).fetchall()
    return sequence_publishable_rows(conn, rows)[:cfg.selection_pool]


def prepared_archive_preview_rows(cfg: Config,
                                  conn: sqlite3.Connection) -> List[sqlite3.Row]:
    """Include unscreened prepared rows while respecting held predecessors."""
    rows = conn.execute(
        "SELECT * FROM episodes WHERE is_new_upload=0 AND status=?"
        " AND duration_s>0", (ST_PREPARED,)).fetchall()
    return sequence_publishable_rows(conn, rows)[:cfg.selection_pool]


def screen_prepared_archive_pool(cfg: Config, session: requests.Session,
                                 conn: sqlite3.Connection) -> Dict[str, int]:
    """Screen enough early prepared rows to keep the selection pool full."""
    stats = {"clean": 0, "held": 0, "failed": 0}
    if not cfg.review_enabled:
        return stats
    attempted = set()
    while True:
        rows = conn.execute(
            "SELECT * FROM episodes WHERE is_new_upload=0 AND status=?"
            " AND duration_s>0", (ST_PREPARED,)).fetchall()
        rows = sequence_publishable_rows(conn, rows)[:cfg.selection_pool]
        review_durations = archive_review_durations(conn, rows)

        def duration_hold_needed(row: sqlite3.Row) -> bool:
            return needs_archive_duration_review(
                cfg, row, review_durations.get(int(row["pageid"]), 0.0))

        unscreened = [row for row in rows
                      if (not row["content_review"]
                          or (row["content_review"] == REVIEW_AUTO_CLEAN
                              and not row["content_scanned_at"])
                          or duration_hold_needed(row))
                      and row["pageid"] not in attempted]
        if not unscreened:
            break
        for row in unscreened:
            attempted.add(row["pageid"])
            try:
                duration_hold = duration_hold_needed(row)
                result = screen_episode_content(
                    cfg, session, conn, row["pageid"],
                    force=duration_hold,
                    archive_review_duration_s=review_durations.get(
                        int(row["pageid"]), 0.0))
                if result["status"] in (ST_REVIEW, ST_EXCLUDED):
                    stats["held"] += 1
                else:
                    stats["clean"] += 1
            except (EpisodeError, ContractViolation, requests.RequestException,
                    OSError) as exc:
                _mark_episode_error(conn, row["pageid"], exc)
                stats["failed"] += 1
    return stats


def choose_duration_batch(rows: List[sqlite3.Row], target_seconds: float,
                          min_count: int, max_count: int,
                          dependencies: Optional[Dict[int, set]] = None
                          ) -> List[sqlite3.Row]:
    """Consume the frozen archive sequence until its runtime target is met."""
    if target_seconds <= 0 and min_count <= 0:
        return []
    candidates = [r for r in rows if float(r["duration_s"] or 0) > 0]
    if not candidates or max_count <= 0:
        return []
    max_count = max(min_count, max_count)
    dependencies = dependencies or {}
    target = max(0, int(round(target_seconds)))
    chosen: List[sqlite3.Row] = []
    chosen_ids = set()
    actual = 0
    for row in candidates:
        if len(chosen) >= max_count:
            break
        duration = int(round(float(row["duration_s"])))
        required = dependencies.get(int(row["pageid"]), set())
        if required and not required.issubset(chosen_ids):
            break
        chosen.append(row)
        chosen_ids.add(int(row["pageid"]))
        actual += duration
        if len(chosen) >= min_count and actual >= target:
            break
    return chosen if len(chosen) >= min_count else []


def repair_recent_published(cfg: Config, session: requests.Session,
                            conn: sqlite3.Connection) -> Dict[str, int]:
    """Retry delayed article links for recent publications only.

    This intentionally updates database-backed site/feed metadata and image
    files, but never opens or rewrites the already-public MP3. ``updated_at``
    doubles as the last repair-attempt timestamp, avoiding a schema migration
    and preventing every two-hour refresh from retrying the same episode.
    """
    stats = {"checked": 0, "completed": 0, "unresolved": 0, "failed": 0}
    if cfg.repair_window_days <= 0 or cfg.repair_per_refresh <= 0:
        return stats

    now = iso(utcnow())
    rows = conn.execute(
        "SELECT * FROM episodes WHERE status=? AND published_at IS NOT NULL"
        " AND (article_title IS NULL OR TRIM(article_title)=''"
        " OR article_url IS NULL OR TRIM(article_url)='' OR rev_id IS NULL)"
        " AND (julianday(?) - julianday(published_at)) BETWEEN 0 AND ?"
        " AND (julianday(?) - julianday(updated_at))*24 >= ?"
        " ORDER BY julianday(updated_at) ASC, julianday(published_at) ASC, pageid ASC"
        " LIMIT ?",
        (ST_PUBLISHED, now, cfg.repair_window_days, now,
         cfg.repair_retry_hours, cfg.repair_per_refresh)).fetchall()

    for before in rows:
        stats["checked"] += 1
        try:
            after = refresh_article_for_publish(
                cfg, session, conn, before["pageid"],
                allow_images=not bool(before["explicit"]))
        except (EpisodeError, requests.RequestException, OSError) as exc:
            with conn:
                conn.execute(
                    "UPDATE episodes SET updated_at=? WHERE pageid=? AND status=?",
                    (iso(utcnow()), before["pageid"], ST_PUBLISHED))
            stats["failed"] += 1
            log.warning("late article repair failed for %s: %s",
                        before["commons_title"], exc)
            continue

        complete = bool(after["article_title"] and after["article_url"]
                        and after["rev_id"])
        if complete:
            stats["completed"] += 1
            log.info("late article repair completed: %s -> %s",
                     before["commons_title"], after["article_title"])
        else:
            stats["unresolved"] += 1
            log.info("late article repair still unresolved for %s",
                     before["commons_title"])
    return stats


def select_and_publish(cfg: Config, session: requests.Session,
                       conn: sqlite3.Connection,
                       include_archive: bool = True) -> Dict[str, int]:
    stats = {"new_published": 0, "archive_published": 0, "held": 0, "failed": 0,
             "duplicates": 0, "source_excluded": 0,
             "review_checked": 0, "review_released": 0,
             "repair_checked": 0, "repair_completed": 0}
    recover_stale_preparing(cfg, conn)
    recover_missing_prepared(cfg, conn)

    stats["held"] += hold_prepared_speech(cfg, conn)
    for pid in pick_new_uploads(cfg, conn):
        if process_episode(cfg, session, conn, pid):
            stats["new_published"] += 1
        else:
            row = conn.execute(
                "SELECT status FROM episodes WHERE pageid=?", (pid,)).fetchone()
            key = ("held" if row and row["status"] == ST_REVIEW else
                   "duplicates" if row and row["status"] == ST_DUPLICATE else
                   "source_excluded" if row and row["status"] == ST_EXCLUDED else
                   "failed")
            stats[key] += 1

    review_repairs = recheck_missing_article_reviews(cfg, session, conn)
    stats["review_checked"] = review_repairs["checked"]
    stats["review_released"] = review_repairs["released"]
    stats["failed"] += review_repairs["failed"]
    for pid in review_repairs["released_new"]:
        if publish_prepared(cfg, session, conn, pid):
            stats["new_published"] += 1
        else:
            row = conn.execute(
                "SELECT status FROM episodes WHERE pageid=?", (pid,)).fetchone()
            key = ("held" if row and row["status"] == ST_REVIEW else
                   "duplicates" if row and row["status"] == ST_DUPLICATE else
                   "source_excluded" if row and row["status"] == ST_EXCLUDED else
                   "failed")
            stats[key] += 1

    repairs = repair_recent_published(cfg, session, conn)
    stats["repair_checked"] = repairs["checked"]
    stats["repair_completed"] = repairs["completed"]
    stats["failed"] += repairs["failed"]

    if not include_archive:
        return stats

    balance = runtime_credit_for_archive_run(cfg, conn)
    needed_seconds = max(0.0, -balance)
    min_needed = cfg.min_episodes_per_day
    max_remaining = max(
        0, cfg.max_archive_per_day - archive_published_today(cfg, conn))
    if needed_seconds <= 0:
        covered_runs = int(balance // (cfg.target_minutes_per_day * 60.0))
        log.info("archive paused: %s runtime credit covers %d future daily run(s)",
                 hms(balance), covered_runs)
        return stats
    if max_remaining <= 0:
        log.warning("runtime balance short by %s, but archive safety cap is reached",
                    hms(needed_seconds))
        return stats

    tried = set()
    batch: List[sqlite3.Row] = []
    dependencies: Dict[int, set] = {}
    while True:
        screened = screen_prepared_archive_pool(cfg, session, conn)
        stats["held"] += screened["held"]
        stats["failed"] += screened["failed"]
        rows = prepared_archive_rows(cfg, conn)
        dependencies = multipart_batch_dependencies(conn, rows)
        batch = choose_duration_batch(
            rows, needed_seconds, min_needed, max_remaining, dependencies)
        batch_seconds = sum(float(row["duration_s"] or 0) for row in batch)
        sufficient = (len(batch) >= min_needed and batch_seconds >= needed_seconds)
        if sufficient or len(rows) >= min(cfg.selection_pool, max_remaining):
            break
        candidates = [pid for pid in pick_archive_candidates(
            cfg, conn, cfg.selection_pool * 2) if pid not in tried]
        if not candidates:
            break
        pid = candidates[0]
        tried.add(pid)
        if not prepare_episode(cfg, session, conn, pid):
            current = conn.execute(
                "SELECT status FROM episodes WHERE pageid=?", (pid,)).fetchone()
            key = ("source_excluded"
                   if current and current["status"] == ST_EXCLUDED
                   else "failed")
            stats[key] += 1

    planned_seconds = sum(float(row["duration_s"] or 0) for row in batch)
    log.info("runtime balance: -%s; selected %d archive episode(s), %s",
             hms(needed_seconds), len(batch), hms(planned_seconds))
    for row in batch:
        required = dependencies.get(int(row["pageid"]), set())
        if required:
            placeholders = ",".join("?" for _ in required)
            waiting = conn.execute(
                "SELECT COUNT(*) FROM episodes WHERE pageid IN (%s)"
                " AND status<>?" % placeholders,
                tuple(required) + (ST_PUBLISHED,)).fetchone()[0]
            if waiting:
                log.warning("archive deferred: %s is waiting for an earlier part",
                            row["commons_title"])
                continue
        if publish_prepared(cfg, session, conn, row["pageid"]):
            stats["archive_published"] += 1
        else:
            current = conn.execute(
                "SELECT status FROM episodes WHERE pageid=?",
                (row["pageid"],)).fetchone()
            key = ("held" if current and current["status"] == ST_REVIEW else
                   "duplicates" if current and current["status"] == ST_DUPLICATE
                   else "source_excluded"
                   if current and current["status"] == ST_EXCLUDED
                   else "failed")
            stats[key] += 1
    return stats


# --------------------------------------------------------------------------
# Rendering: description, chapters JSON, RSS feed
# --------------------------------------------------------------------------

def recorded_when(cfg: Config, row: sqlite3.Row) -> str:
    """Distinguish a known recording year from the local upload date."""
    recorded = row["recorded_date"] or ""
    if recorded:
        try:
            precision = int(row["recorded_date_precision"] or 0)
            if precision >= 11 and len(recorded) >= 10:
                return datetime.strptime(
                    recorded[:10], "%Y-%m-%d").strftime("%B %-d, %Y")
            if precision == 10 and len(recorded) >= 7:
                return datetime.strptime(
                    recorded[:7], "%Y-%m").strftime("%B %Y")
            if precision == 9 and re.fullmatch(r"[0-9]{4}", recorded):
                upload = row["first_upload_ts"] or row["upload_ts"]
                if upload:
                    try:
                        local = parse_iso(upload).astimezone(cfg.accounting_timezone)
                    except (ValueError, OverflowError):
                        return recorded
                    if local.year == int(recorded):
                        return recorded + " · uploaded to Commons " + local.strftime("%B %-d, %Y")
            if len(recorded) >= 4:
                return recorded[:4]
        except (TypeError, ValueError):
            pass
    ts = row["first_upload_ts"] or row["upload_ts"] or row["cm_timestamp"] or ""
    if not ts:
        return "an unknown date"
    try:
        return parse_iso(ts).strftime("%B %Y")
    except ValueError:
        return "an unknown date"


def episode_description(cfg: Config, row: sqlite3.Row) -> str:
    parts = []
    if row["summary"]:
        parts.append(truncate(row["summary"], 1000))
    credit = ["Read by %s. Recorded %s; the article may have changed since."
              % (row["artist"] or "a Wikipedia volunteer", recorded_when(cfg, row))]
    if row["rev_url"]:
        reference = ("Estimated article revision" if row["rev_source"] in
                     ("talk-timestamp", "recording-date", "upload-time")
                     else "The article as it stood when recorded")
        credit.append("%s: %s" % (reference, row["rev_url"]))
    if row["article_url"]:
        credit.append("Article today: %s" % row["article_url"])
    if row["desc_url"]:
        credit.append("Original recording: %s" % row["desc_url"])
    lic = "License: %s" % (row["license_name"] or "see file page")
    if row["license_url"]:
        lic += " (%s)" % row["license_url"]
    credit.append(lic + ". This episode is a format-shifted (MP3) copy "
                        "redistributed under the same license.")
    if row["images_json"]:
        credit.append("Chapter images come from "
                      "Wikimedia Commons; each chapter links its file page "
                      "for credits.")
    parts.append(" ".join(credit))
    if cfg.disclaimer:
        parts.append("This show is an independent community project, "
                     "not affiliated with or endorsed by the Wikimedia Foundation.")
    return "\n\n".join(parts)


def published_rows(cfg: Config, conn: sqlite3.Connection,
                   limit: int = 0) -> List[sqlite3.Row]:
    q = ("SELECT * FROM episodes WHERE status=? "
         "ORDER BY published_at DESC, pageid DESC")
    args: List[Any] = [ST_PUBLISHED]
    if limit:
        q += " LIMIT ?"
        args.append(limit)
    rows = conn.execute(q, args).fetchall()
    # Invariant: everything we are about to offer the world exists on disk.
    ok = []
    for r in rows:
        if r["mp3_file"] and os.path.isfile(os.path.join(cfg.audio_dir, r["mp3_file"])):
            ok.append(r)
        else:
            log.error("published row %d missing mp3 %r; excluded from output "
                      "(re-run after fixing)", r["pageid"], r["mp3_file"])
    return ok


def render_chapters(cfg: Config, conn: sqlite3.Connection) -> int:
    """Podcasting 2.0 chapters JSON, one file per episode with images.
    Pure function of the database (plus base_url)."""
    count = 0
    for r in published_rows(cfg, conn):
        chapters = build_chapter_list(cfg, r)
        if not chapters:
            continue
        payload = {"version": "1.2.0", "chapters": [
            {"startTime": round(ch["start"], 1), "title": ch["title"],
             "img": cfg.base_url + "/" + ch["img"], "url": ch["page"]}
            for ch in chapters]}
        atomic_write_bytes(
            os.path.join(cfg.chapters_dir, "%d.json" % r["pageid"]),
            json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
        count += 1
    if count:
        log.info("wrote %d chapters file(s)", count)
    return count


def _sub(parent: ET.Element, tag: str, text: Optional[str] = None,
         attrib: Optional[Dict[str, str]] = None) -> ET.Element:
    el = ET.SubElement(parent, tag, attrib or {})
    if text is not None:
        el.text = text
    return el


def render_feed(cfg: Config, conn: sqlite3.Connection) -> str:
    rows = published_rows(cfg, conn, cfg.feed_max_items)
    artwork_url = cfg.base_url + "/" + quote(cfg.artwork_file)

    rss = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(rss, "channel")
    _sub(ch, "title", cfg.title)
    _sub(ch, "link", cfg.site_url)
    _sub(ch, "{%s}link" % ATOM_NS, attrib={
        "href": cfg.feed_url, "rel": "self", "type": "application/rss+xml"})
    _sub(ch, "description", cfg.description +
         ("\n\nThis show is an independent community project, not affiliated "
          "with or endorsed by the Wikimedia Foundation." if cfg.disclaimer else ""))
    _sub(ch, "language", cfg.language)
    _sub(ch, "generator", "spokenpod/%s" % VERSION)
    _sub(ch, "copyright", "Recordings by their credited readers, "
                          "CC BY-SA and similar free licenses; see each episode.")
    if rows:
        _sub(ch, "lastBuildDate", rfc2822(parse_iso(rows[0]["published_at"])))
    _sub(ch, "{%s}author" % ITUNES_NS, cfg.author)
    if cfg.verification_email:
        owner = _sub(ch, "{%s}owner" % ITUNES_NS)
        _sub(owner, "{%s}name" % ITUNES_NS, cfg.author)
        _sub(owner, "{%s}email" % ITUNES_NS, cfg.verification_email)
    _sub(ch, "{%s}image" % ITUNES_NS, attrib={"href": artwork_url})
    img = _sub(ch, "image")
    _sub(img, "url", artwork_url)
    _sub(img, "title", cfg.title)
    _sub(img, "link", cfg.site_url)
    cat = _sub(ch, "{%s}category" % ITUNES_NS, attrib={"text": cfg.category})
    if cfg.subcategory:
        _sub(cat, "{%s}category" % ITUNES_NS, attrib={"text": cfg.subcategory})
    _sub(ch, "{%s}explicit" % ITUNES_NS, "true" if cfg.explicit else "false")
    if cfg.subtitle:
        _sub(ch, "{%s}subtitle" % ITUNES_NS, cfg.subtitle)
    _sub(ch, "{%s}type" % ITUNES_NS, "episodic")
    guid = meta_get(conn, "podcast_guid")
    if not guid:
        guid = str(uuid.uuid5(PODCAST_GUID_NS,
                              re.sub(r"^https?://", "", cfg.feed_url)))
        meta_set(conn, "podcast_guid", guid)
    _sub(ch, "{%s}guid" % PODCAST_NS, guid)
    if cfg.new_feed_url:
        _sub(ch, "{%s}new-feed-url" % ITUNES_NS, cfg.new_feed_url)

    for r in rows:
        item = _sub(ch, "item")
        _sub(item, "title", r["episode_title"] or fallback_title(r["commons_title"]))
        _sub(item, "guid", "spokenpod-commons-%d" % r["pageid"],
             attrib={"isPermaLink": "false"})
        _sub(item, "pubDate", rfc2822(parse_iso(r["published_at"])))
        _sub(item, "link", episode_url(cfg, r["pageid"]))
        _sub(item, "description", episode_description(cfg, r))
        enclosure_url = cfg.base_url + "/audio/" + quote(r["mp3_file"])
        if cfg.enclosure_prefix:  # e.g. OP3 download analytics
            enclosure_url = cfg.enclosure_prefix + enclosure_url
        _sub(item, "enclosure", attrib={
            "url": enclosure_url,
            "length": str(int(r["mp3_bytes"] or 0)),
            "type": "audio/mpeg"})
        _sub(item, "{%s}duration" % ITUNES_NS, hms(float(r["duration_s"] or 0)))
        if r["artist"]:
            _sub(item, "{%s}author" % ITUNES_NS, r["artist"])
        _sub(item, "{%s}explicit" % ITUNES_NS,
             "true" if r["explicit"] else "false")
        _sub(item, "{%s}episodeType" % ITUNES_NS, "full")
        art_path = os.path.join(cfg.ep_art_dir, "%d.jpg" % r["pageid"])
        if (not r["explicit"] and cfg.episode_images and r["has_art"]
                and os.path.isfile(art_path)):
            _sub(item, "{%s}image" % ITUNES_NS, attrib={
                "href": cfg.base_url + "/art/episodes/%d.jpg" % r["pageid"]})
        chapters_path = os.path.join(cfg.chapters_dir, "%d.json" % r["pageid"])
        if not r["explicit"] and os.path.isfile(chapters_path):
            _sub(item, "{%s}chapters" % PODCAST_NS, attrib={
                "url": cfg.base_url + "/chapters/%d.json" % r["pageid"],
                "type": "application/json+chapters"})

    tree = ET.ElementTree(rss)
    if hasattr(ET, "indent"):
        ET.indent(tree)
    buf = ET.tostring(rss, encoding="utf-8", xml_declaration=True)
    out_path = os.path.join(cfg.web_dir, "feed.xml")
    atomic_write_bytes(out_path, buf)
    ET.parse(out_path)  # postcondition: what we published is well-formed XML
    log.info("wrote %s (%d item(s), %.1f KB)", out_path, len(rows), len(buf) / 1024.0)
    return out_path


# --------------------------------------------------------------------------
# Static site: CSS, JS, pages, episodes.json
# --------------------------------------------------------------------------

SITE_CSS = """
:root{--ink:#1b1b1f;--paper:#fffdfa;--muted:#6b6b74;--accent:#8a2015;
--rule:#e6e3dc;--wash:#f6f4ef;
--serif:"Linux Libertine O","Linux Libertine",Georgia,"Times New Roman",serif;
--mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace}
*{box-sizing:border-box}
.sr-only{position:absolute;width:1px;height:1px;padding:0;margin:-1px;
overflow:hidden;clip:rect(0,0,0,0);white-space:nowrap;border:0}
body{margin:0;background:var(--paper);color:var(--ink);font:17px/1.65 var(--serif)}
main{max-width:44rem;margin:0 auto;padding:1.5rem 1.25rem 4rem}
a{color:var(--accent)}a:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
button:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{
outline:2px solid var(--accent);outline-offset:2px}
header.masthead{border-bottom:4px double var(--rule);padding:1.5rem 0 1rem;margin-bottom:.5rem}
h1{font-size:2rem;line-height:1.15;margin:0 0 .35rem;font-weight:700}
.masthead h1 a{color:inherit;text-decoration:none}
.tagline{margin:0;color:var(--muted);font-style:italic}
.feedbox{background:var(--wash);border:1px solid var(--rule);padding:.7rem .9rem;
margin:1.25rem 0 0;font-family:var(--mono);font-size:.8rem;word-break:break-all}
.feedbox b{font-family:var(--serif);font-size:.95rem;display:block;margin-bottom:.25rem}
article.ep{border-bottom:1px solid var(--rule);padding:1.6rem 0}
article.ep h2{font-size:1.35rem;margin:0 0 .2rem;line-height:1.25}
article.ep h2 a{color:inherit;text-decoration:none}
article.ep h2 a:hover{color:var(--accent)}
.entryline{font-family:var(--mono);font-size:.72rem;letter-spacing:.08em;
text-transform:uppercase;color:var(--muted);margin:0 0 .8rem}
.entryline b{color:var(--accent);font-weight:600}
.badge{display:inline-block;border:1px solid var(--accent);color:var(--accent);
padding:0 .35em;margin-right:.5em;font-weight:600}
audio{width:100%;margin:.2rem 0 .8rem}
.ep p{margin:.4rem 0}
.slides{float:right;width:200px;margin:0 0 .6rem 1rem}
.slides img,.thumb{width:200px;height:auto;border:1px solid var(--rule);display:block}
.thumb{float:right;margin:0 0 .6rem 1rem}
.slides figcaption{font-size:.72rem;color:var(--muted);line-height:1.35;padding-top:.25rem}
.srclinks{font-size:.85rem;color:var(--muted);clear:none}
.srclinks a{margin-right:1rem}
.vote{font-family:var(--mono);font-size:.85rem;white-space:nowrap}
.vote button{background:none;border:1px solid var(--rule);color:var(--muted);
cursor:pointer;padding:.05rem .5rem;font-size:.85rem}
.vote button.on{border-color:var(--accent);color:var(--accent)}
.vote .v-n{display:inline-block;min-width:2.2em;text-align:center;font-weight:600}
details.cmts{margin-top:.8rem;font-size:.92rem}
details.cmts summary{cursor:pointer;color:var(--muted);font-family:var(--mono);
font-size:.78rem;letter-spacing:.06em;text-transform:uppercase}
.c-item{border-left:2px solid var(--rule);padding:.2rem 0 .2rem .8rem;margin:.6rem 0}
.c-item b{font-size:.9rem}
.c-at{color:var(--muted);font-family:var(--mono);font-size:.72rem}
.c-item p{margin:.15rem 0 0;white-space:pre-wrap}
.c-form input[type=text],.c-form textarea{width:100%;font:inherit;font-size:.92rem;
border:1px solid var(--rule);background:var(--paper);padding:.4rem;margin:.25rem 0}
.c-form textarea{min-height:4.5em}
.c-form button{font:inherit;font-size:.85rem;border:1px solid var(--accent);
color:var(--accent);background:none;padding:.25rem 1rem;cursor:pointer}
.c-form .hp{position:absolute;left:-6000px;width:1px;height:1px;opacity:0}
.c-msg{font-size:.8rem;color:var(--muted);font-family:var(--mono)}
footer{margin-top:2.5rem;color:var(--muted);font-size:.85rem;
border-top:1px solid var(--rule);padding-top:1rem}
.controls{background:var(--wash);border:1px solid var(--rule);padding:.9rem;
margin:1rem 0;font-size:.85rem;display:grid;gap:.55rem;
grid-template-columns:repeat(auto-fit,minmax(13rem,1fr))}
.controls label{display:block;font-family:var(--mono);font-size:.68rem;
letter-spacing:.06em;text-transform:uppercase;color:var(--muted)}
.controls input,.controls select{font:inherit;font-size:.9rem;width:100%;
border:1px solid var(--rule);background:var(--paper);padding:.25rem .4rem}
.controls .pair{display:flex;gap:.4rem}
.controls .classes{grid-column:1/-1;display:flex;flex-wrap:wrap;gap:.7rem;
font-family:var(--mono);font-size:.78rem}
.controls .classes input{width:auto}
#count{grid-column:1/-1;font-family:var(--mono);font-size:.78rem;color:var(--muted)}
ul.arch{list-style:none;padding:0;margin:0}
ul.arch li{border-bottom:1px solid var(--rule);padding:.55rem 0;display:flex;
gap:.8rem;align-items:baseline;flex-wrap:wrap}
ul.arch .d,ul.arch .t,ul.arch .sc,ul.arch .rd{font-family:var(--mono);
font-size:.75rem;color:var(--muted);white-space:nowrap}
ul.arch .sc{min-width:2.5em}
ul.arch a.tt{flex:1;min-width:12rem;text-decoration:none;color:var(--ink)}
ul.arch a.tt:hover{color:var(--accent)}
.pager{display:flex;align-items:center;justify-content:center;gap:.35rem;
flex-wrap:wrap;margin:1.2rem 0;font-family:var(--mono);font-size:.8rem}
.pager a,.pager .current,.pager .gap{display:inline-flex;align-items:center;justify-content:center;
min-width:2rem;min-height:2rem;border:1px solid var(--rule);padding:.15rem .55rem;
text-decoration:none}.pager a:hover{border-color:var(--accent)}
.pager .current{border-color:var(--accent);color:var(--accent);font-weight:600}
.pager .gap{border-color:transparent;min-width:1rem;padding:.15rem}
.episode-back{font-family:var(--mono);font-size:.8rem;margin:1.2rem 0}
.multipart-nav{border-top:1px solid var(--rule);border-bottom:1px solid var(--rule);
padding:.8rem 0;margin:1rem 0 .2rem}
.multipart-nav p{display:flex;align-items:baseline;justify-content:space-between;
gap:1rem;margin:0 0 .55rem}
.multipart-nav p b{font-size:.95rem}.multipart-nav p span{color:var(--muted);
font-family:var(--mono);font-size:.7rem;text-transform:uppercase}
.multipart-parts{display:flex;flex-wrap:wrap;gap:.45rem;list-style:none;margin:0;padding:0}
.multipart-parts a,.multipart-parts span{display:flex;align-items:center;
min-height:2rem;border:1px solid var(--rule);padding:.2rem .6rem;
font-family:var(--mono);font-size:.75rem;text-decoration:none}
.multipart-parts a:hover{border-color:var(--accent)}
.multipart-parts .current{border-color:var(--accent);color:var(--accent);font-weight:700}
.multipart-parts .pending{color:var(--muted);border-style:dashed}
.multipart-parts small{font:inherit;font-size:.62rem;margin-left:.4rem}
.episode-nav{display:grid;grid-template-columns:1fr 1fr;gap:1rem;margin:1.5rem 0}
.episode-nav a{border-top:1px solid var(--rule);padding-top:.7rem;text-decoration:none}
.episode-nav .older{text-align:right}.episode-detail{border-bottom:0}
@media (max-width:520px){.slides,.thumb{float:none;width:100%}
.slides img,.thumb{width:100%}.episode-nav{grid-template-columns:1fr}
.episode-nav .older{text-align:left}.multipart-nav p{align-items:flex-start;
flex-direction:column;gap:.1rem}}
@media (prefers-reduced-motion:reduce){*{scroll-behavior:auto!important}}
"""

JS_INDEX = """
(function(){
"use strict";
var API=(document.body.getAttribute("data-api")||"api").replace(/\\/$/,"");
var LOAD=Date.now();
function all(sel,el){return Array.prototype.slice.call((el||document).querySelectorAll(sel));}
function fv(f,n){var el=f.querySelector('[name="'+n+'"]');return el?el.value:"";}
function cid(){try{var k="spokenpod_cid",v=localStorage.getItem(k);
 if(!v){v=(window.crypto&&crypto.randomUUID)?crypto.randomUUID():
  String(Math.random()).slice(2)+"-"+Date.now();localStorage.setItem(k,v);}
 return v;}catch(e){return "anon";}}
function myVotes(){try{return JSON.parse(localStorage.getItem("spokenpod_votes")||"{}");}
 catch(e){return {};}}
function setMy(p,v){try{var m=myVotes();m[p]=v;
 localStorage.setItem("spokenpod_votes",JSON.stringify(m));}catch(e){}}
function score(el,u,d){var s=u-d;el.textContent=(s>0?"+":"")+s;}
function mark(w,v){var up=w.querySelector(".v-up"),dn=w.querySelector(".v-dn");
 if(up)up.classList.toggle("on",v===1);if(dn)dn.classList.toggle("on",v===-1);}
function hideSocial(){all(".vote,details.cmts").forEach(function(n){n.style.display="none";});}
function loadCounts(){
 if(!all(".vote").length&&!all("details.cmts").length)return;
 fetch(API+"/votes").then(function(r){if(!r.ok)throw 0;return r.json();})
 .then(function(m){
  all(".vote").forEach(function(w){var c=m[w.getAttribute("data-pid")]||[0,0,0];
   score(w.querySelector(".v-n"),c[0],c[1]);});
  all("details.cmts").forEach(function(w){var c=m[w.getAttribute("data-pid")]||[0,0,0];
   w.querySelector(".c-n").textContent="("+c[2]+")";});
  var mv=myVotes();
  all(".vote").forEach(function(w){mark(w,mv[w.getAttribute("data-pid")]||0);});
 }).catch(hideSocial);}
function vote(w,val){var p=w.getAttribute("data-pid");
 var next=(myVotes()[p]||0)===val?0:val;
 fetch(API+"/vote",{method:"POST",headers:{"Content-Type":"application/json"},
  body:JSON.stringify({pid:+p,client:cid(),value:next})})
 .then(function(r){if(!r.ok)throw 0;return r.json();})
 .then(function(j){setMy(p,next);mark(w,next);
  score(w.querySelector(".v-n"),j.up,j.down);})
 .catch(function(){});}
all(".vote").forEach(function(w){
 w.querySelector(".v-up").addEventListener("click",function(){vote(w,1);});
 w.querySelector(".v-dn").addEventListener("click",function(){vote(w,-1);});});
function renderComments(list,arr){
 list.textContent="";
 if(!arr.length){list.textContent="No comments yet.";return;}
 arr.forEach(function(c){
  var d=document.createElement("div");d.className="c-item";
  var b=document.createElement("b");b.textContent=c.name;
  var s=document.createElement("span");s.className="c-at";
  s.textContent=" "+String(c.at||"").slice(0,10);
  var p=document.createElement("p");p.textContent=c.body;
  d.appendChild(b);d.appendChild(s);d.appendChild(p);list.appendChild(d);});}
all("details.cmts").forEach(function(w){
 var p=w.getAttribute("data-pid"),loaded=false;
 function load(){fetch(API+"/comments/"+p)
  .then(function(r){if(!r.ok)throw 0;return r.json();})
  .then(function(a){renderComments(w.querySelector(".c-list"),a);})
  .catch(function(){});}
 w.addEventListener("toggle",function(){if(w.open&&!loaded){loaded=true;load();}});
 var f=w.querySelector("form");
 if(f)f.addEventListener("submit",function(ev){ev.preventDefault();
  var msg=f.querySelector(".c-msg");msg.textContent="…";
  fetch(API+"/comment",{method:"POST",headers:{"Content-Type":"application/json"},
   body:JSON.stringify({pid:+p,name:fv(f,"name"),body:fv(f,"body"),
    website:fv(f,"website"),t:LOAD})})
  .then(function(r){return r.json().then(function(j){return {ok:r.ok,j:j};});})
  .then(function(x){
   if(!x.ok){msg.textContent=x.j&&x.j.error?x.j.error:"Rejected";return;}
   var vis=x.j.status==="visible";
   msg.textContent=vis?"Posted.":"Held for moderation.";
   f.querySelector('[name="body"]').value="";
   if(vis)load();})
  .catch(function(){msg.textContent="Network error.";});});});
all("article[data-chapters]").forEach(function(art){
 var chs;try{chs=JSON.parse(art.getAttribute("data-chapters"));}catch(e){return;}
 var au=art.querySelector("audio"),img=art.querySelector(".slides img"),
  cap=art.querySelector(".slides figcaption"),ln=art.querySelector(".slides a");
 if(!au||!img||!chs||!chs.length)return;
 var cur=0;
 function show(i){cur=i;img.src=chs[i].s;
  if(cap)cap.textContent=chs[i].c||"";if(ln&&chs[i].p)ln.href=chs[i].p;}
 au.addEventListener("timeupdate",function(){
  var t=au.currentTime,i=0,k;
  for(k=0;k<chs.length;k++){if(chs[k].t<=t)i=k;}
  if(i!==cur)show(i);});});
loadCounts();
})();
"""

JS_ARCHIVE = """
(function(){
"use strict";
var API=(document.body.getAttribute("data-api")||"api").replace(/\\/$/,"");
var SOCIAL=document.body.getAttribute("data-social")==="1";
var EPS=[],VOTES={},CAP=1000;
function $(s){return document.querySelector(s);}
function all(s){return Array.prototype.slice.call(document.querySelectorAll(s));}
function pad(n){return (n<10?"0":"")+n;}
function hmsf(x){x=Math.round(x||0);
 return ((x/3600)|0)+":"+pad(((x%3600)/60)|0)+":"+pad(x%60);}
function sc(id){var v=VOTES[id]||[0,0,0];return v[0]-v[1];}
var CLASSES=["FA","FL","A","GA","B","C","Start","Stub"];
function clsKey(c){return CLASSES.indexOf(c)>=0?c:"?";}
function apply(){
 var q=($("#q").value||"").toLowerCase(),
  rd=($("#reader").value||"").toLowerCase(),
  dmin=(+$("#dmin").value||0)*60,dmax=(+$("#dmax").value||0)*60,
  rmin=+$("#rmin").value||0,rmax=+$("#rmax").value||0,
  pmin=$("#pmin").value,pmax=$("#pmax").value,
  smin=$("#smin").value,sort=$("#sort").value;
 var on={},any=false;
 all(".classes input").forEach(function(c){on[c.value]=c.checked;
  if(c.checked)any=true;});
 var rows=EPS.filter(function(e){
  if(q&&(e.t+" "+e.rd).toLowerCase().indexOf(q)<0)return false;
  if(rd&&e.rd.toLowerCase().indexOf(rd)<0)return false;
  if(any&&!on[clsKey(e.cls||"?")])return false;
  if(dmin&&e.dur<dmin)return false;
  if(dmax&&e.dur>dmax)return false;
  var ry=+String(e.rec||"").slice(0,4);
  if(rmin&&(!ry||ry<rmin))return false;
  if(rmax&&(!ry||ry>rmax))return false;
  if(pmin&&e.pub<pmin)return false;
  if(pmax&&e.pub>pmax)return false;
  if(smin!==""&&sc(e.id)<+smin)return false;
  return true;});
 var cmp={
  "pub-desc":function(a,b){return a.pub<b.pub?1:-1;},
  "pub-asc":function(a,b){return a.pub>b.pub?1:-1;},
  "rec-desc":function(a,b){return (a.rec||"0")<(b.rec||"0")?1:-1;},
  "rec-asc":function(a,b){return (a.rec||"9")>(b.rec||"9")?1:-1;},
  "dur-desc":function(a,b){return b.dur-a.dur;},
  "dur-asc":function(a,b){return a.dur-b.dur;},
  "score-desc":function(a,b){return sc(b.id)-sc(a.id);},
  "title":function(a,b){return a.t.localeCompare(b.t);}}[sort];
 if(cmp)rows.sort(cmp);
 var out=$("#results");out.textContent="";
 rows.slice(0,CAP).forEach(function(e){
  var li=document.createElement("li");
  function span(cls,txt){var s=document.createElement("span");
   s.className=cls;s.textContent=txt;li.appendChild(s);}
  span("d",e.pub);
  var a=document.createElement("a");a.className="tt";a.textContent=e.t;
  a.href=e.url||e.article||e.mp3;a.rel="noopener";li.appendChild(a);
  if(e.cls)span("badge",e.cls);
  if(e.rd)span("rd",e.rd);
  span("t",hmsf(e.dur));
  if(SOCIAL){var s=sc(e.id);span("sc",(s>0?"+":"")+s);}
  var dl=document.createElement("a");dl.textContent="MP3";dl.href=e.mp3;
  li.appendChild(dl);
  out.appendChild(li);});
 $("#count").textContent=rows.length+" episode(s)"+
  (rows.length>CAP?" — showing first "+CAP+", narrow the filters":"");}
var deb;function bump(){clearTimeout(deb);deb=setTimeout(apply,150);}
function wire(){all(".controls input,.controls select").forEach(function(el){
 el.addEventListener("input",bump);el.addEventListener("change",bump);});}
fetch("episodes.json").then(function(r){return r.json();}).then(function(d){
 EPS=d;
 var readers={},dl=$("#readers");
 d.forEach(function(e){if(e.rd)readers[e.rd]=1;});
 Object.keys(readers).sort().forEach(function(r){
  var o=document.createElement("option");o.value=r;dl.appendChild(o);});
 wire();apply();
 if(SOCIAL)fetch(API+"/votes").then(function(r){if(!r.ok)throw 0;return r.json();})
  .then(function(v){VOTES=v;apply();}).catch(function(){});
}).catch(function(){$("#count").textContent="Could not load episodes.json";});
})();
"""


def episode_url(cfg: Config, pageid: int) -> str:
    return "%s/episodes/%d/" % (cfg.base_url, pageid)


def listing_url(cfg: Config, page_number: int) -> str:
    return (cfg.site_url if page_number == 1 else
            "%s/page/%d/" % (cfg.base_url, page_number))


def _page(cfg: Config, title: str, body: str, script: str = "",
          canonical_url: str = "", description: str = "",
          image_url: str = "") -> bytes:
    e = html.escape
    social = "1" if cfg.social_enabled else "0"
    js = ("<script>%s</script>" % script) if script else ""
    canonical = ("<link rel=\"canonical\" href=\"%s\">" %
                 e(canonical_url)) if canonical_url else ""
    sharing = ""
    if canonical_url:
        sharing = ("<meta property=\"og:type\" content=\"website\">"
                   "<meta property=\"og:title\" content=\"%s\">"
                   "<meta property=\"og:url\" content=\"%s\">"
                   % (e(title), e(canonical_url)))
        if description:
            sharing += ("<meta name=\"description\" content=\"%s\">"
                        "<meta property=\"og:description\" content=\"%s\">"
                        % (e(description), e(description)))
        if image_url:
            sharing += "<meta property=\"og:image\" content=\"%s\">" % e(image_url)
    api_url = cfg.base_url + "/" + cfg.social_api_base
    icons = ("<link rel=\"icon\" href=\"%s/favicon.ico\" sizes=\"any\">"
             "<link rel=\"icon\" type=\"image/png\" sizes=\"32x32\" "
             "href=\"%s/art/favicon-32.png\">"
             "<link rel=\"icon\" type=\"image/png\" sizes=\"16x16\" "
             "href=\"%s/art/favicon-16.png\">"
             "<link rel=\"apple-touch-icon\" sizes=\"180x180\" "
             "href=\"%s/art/apple-touch-icon.png\">"
             % (e(cfg.base_url), e(cfg.base_url), e(cfg.base_url),
                e(cfg.base_url)))
    doc = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
           "<title>%s</title>%s%s%s"
           "<link rel=\"alternate\" type=\"application/rss+xml\" title=\"%s\" href=\"%s\">"
           "<style>%s</style></head>"
           "<body data-api=\"%s\" data-social=\"%s\"><main>%s</main>%s</body></html>"
           % (e(title), canonical, sharing, icons, e(cfg.title), e(cfg.feed_url), SITE_CSS,
              e(api_url), social, body, js))
    return doc.encode("utf-8")


def _masthead(cfg: Config, total: int) -> str:
    e = html.escape
    sub = ("<p class=\"tagline\">%s</p>" % e(cfg.subtitle)) if cfg.subtitle else ""
    return ("<header class=\"masthead\"><h1><a href=\"%s\">%s</a></h1>%s"
            "<p>%s</p>"
            "<div class=\"feedbox\"><b>Subscribe: paste this feed into any podcast app</b>"
            "%s</div>"
            "<p class=\"srclinks\"><a href=\"%s/archive.html\">Archive &amp; search "
            "(%d episodes)</a> <a href=\"%s/feed.xml\">RSS</a></p></header>"
            % (e(cfg.site_url), e(cfg.title), sub, e(cfg.description),
               e(cfg.feed_url), e(cfg.base_url), total, e(cfg.base_url)))


def _entry_media(cfg: Config, r: sqlite3.Row, e) -> Tuple[str, str]:
    """Returns (data-chapters attribute, media HTML) for an episode entry."""
    if r["explicit"]:
        return "", ""
    chapters = build_chapter_list(cfg, r)
    if chapters:
        client = [{"t": round(c["start"], 1),
                   "s": e(cfg.base_url + "/" + c["img"]),
                   "c": c["title"], "p": c["page"]} for c in chapters]
        attr = " data-chapters=\"%s\"" % e(json.dumps(client, ensure_ascii=False))
        first = chapters[0]
        media = ("<figure class=\"slides\"><a href=\"%s\" rel=\"noopener\">"
                 "<img src=\"%s\" alt=\"\" loading=\"lazy\"></a>"
                 "<figcaption>%s</figcaption></figure>"
                 % (e(first["page"]),
                    e(cfg.base_url + "/" + first["img"]), e(first["title"])))
        return attr, media
    if r["has_art"]:
        return "", ("<img class=\"thumb\" src=\"%s/art/episodes/%d.jpg\" alt=\"\""
                    " loading=\"lazy\">" % (e(cfg.base_url), r["pageid"]))
    return "", ""


def _site_footer(cfg: Config) -> str:
    e = html.escape
    disclaimer = ("<p>An independent community project, not affiliated with or "
                  "endorsed by the Wikimedia Foundation. Recordings are the work "
                  "of their credited readers, redistributed under their original "
                  "free licenses; article images come from Wikimedia Commons.</p>") \
        if cfg.disclaimer else ""
    maintainer = ("<p>%s</p>" % e(cfg.maintainer_credit)) \
        if cfg.maintainer_credit else ""
    return ("<footer>%s%s<p>Generated by spokenpod/%s.</p></footer>"
            % (disclaimer, maintainer, VERSION))


def _social_widgets(cfg: Config, pageid: int) -> str:
    if not cfg.social_enabled:
        return ""
    return (
        "<p><span class=\"vote\" data-pid=\"%d\">"
        "<button type=\"button\" class=\"v-up\" aria-label=\"Like\">&#9650;</button>"
        "<span class=\"v-n\">·</span>"
        "<button type=\"button\" class=\"v-dn\" aria-label=\"Dislike\">&#9660;</button>"
        "</span></p>"
        "<details class=\"cmts\" data-pid=\"%d\"><summary>Comments "
        "<span class=\"c-n\"></span></summary><div class=\"c-list\"></div>"
        "<form class=\"c-form\">"
        "<input type=\"text\" name=\"name\" maxlength=\"40\" placeholder=\"Name\" required>"
        "<textarea name=\"body\" maxlength=\"2000\" required "
        "placeholder=\"Comment (no links)\"></textarea>"
        "<input class=\"hp\" type=\"text\" name=\"website\" tabindex=\"-1\""
        " autocomplete=\"off\">"
        "<button>Post</button> <span class=\"c-msg\"></span>"
        "</form></details>" % (pageid, pageid))


def _episode_entry(cfg: Config, r: sqlite3.Row, detail: bool = False) -> str:
    e = html.escape
    title = r["episode_title"] or fallback_title(r["commons_title"])
    permalink = episode_url(cfg, r["pageid"])
    audio_href = cfg.base_url + "/audio/" + quote(r["mp3_file"])
    chapters_attr, media = _entry_media(cfg, r, e)
    badges = []
    if r["explicit"]:
        badges.append("<span class=\"badge\">EXPLICIT</span>")
    if r["article_class"]:
        badges.append("<span class=\"badge\">%s</span>" % e(r["article_class"]))
    meta = "%sread by <b>%s</b> · recorded %s · %s · %.1f MB" % (
        "".join(badges), e(r["artist"] or "a volunteer"), e(recorded_when(cfg, r)),
        hms(float(r["duration_s"] or 0)), (r["mp3_bytes"] or 0) / 1048576.0)
    summary_text = r["summary"] or ""
    if not detail:
        summary_text = truncate(summary_text, 420)
    summary = ("<p>%s</p>" % e(summary_text)) if summary_text else ""
    links = []
    if not detail:
        links.append("<a href=\"%s\">Permalink</a>" % e(permalink))
    links.append("<a href=\"%s\">MP3</a>" % e(audio_href))
    if r["rev_url"]:
        label = ("Estimated revision" if r["rev_source"] in ("talk-timestamp", "recording-date", "upload-time")
                 else "Article as recorded")
        links.append('<a href="%s">%s</a>' % (e(r["rev_url"]), label))
    if r["article_url"]:
        links.append("<a href=\"%s\">Article today</a>" % e(r["article_url"]))
    if detail and r["rev_id"]:
        comparison = qc.text_record(cfg, r)
        if comparison.get("current"):
            links.append('<a href="https://en.wikipedia.org/w/index.php?oldid=%d&amp;diff=%d">'
                         'Compare changes</a>' % (r["rev_id"], comparison["current"]))
            match = comparison.get("match")
            if match is not None:
                checked = datetime.fromtimestamp(comparison["checked"], timezone.utc)
                note = "Article text has changed substantially. " if match < 75 else ""
                summary += (
                    '<p class="entryline">%s%.1f%% of five-word phrases overlap '
                    'between the linked revision and the article checked on %s. '
                    '<a href="https://en.wikipedia.org/w/index.php?oldid=%d">'
                    'View that version</a></p>' % (
                        note, match, checked.strftime("%B %d, %Y"), comparison["current"]))
    if r["desc_url"]:
        links.append("<a href=\"%s\">Recording on Commons</a>" % e(r["desc_url"]))
    if r["license_url"]:
        links.append("<a href=\"%s\">%s</a>" %
                     (e(r["license_url"]), e(r["license_name"] or "License")))
    elif r["license_name"]:
        links.append(e(r["license_name"]))
    classes = "ep episode-detail" if detail else "ep"
    return (
        "<article class=\"%s\" id=\"episode-%d\"%s>"
        "<h2><a href=\"%s\">%s</a></h2><p class=\"entryline\">%s</p>%s"
        "<audio controls preload=\"none\" src=\"%s\"></audio>"
        "%s<p class=\"srclinks\">%s</p>%s</article>"
        % (classes, r["pageid"], chapters_attr, e(permalink), e(title), meta,
           media, e(audio_href), summary, " ".join(links),
           _social_widgets(cfg, r["pageid"])))


def _multipart_navigation(
        cfg: Config, row: sqlite3.Row,
        series_info: Dict[int, Dict[str, Any]],
        series_members: Dict[str, List[sqlite3.Row]],
        series_titles: Dict[str, str]) -> str:
    """Link published sibling parts without inventing pages for held parts."""
    current = series_info.get(int(row["pageid"]))
    if not current:
        return ""
    e = html.escape
    members = sorted(
        series_members.get(current["key"], []),
        key=lambda member: series_info[int(member["pageid"])]["order"])
    if len(members) < 2:
        return ""
    base_title = series_titles.get(
        current["key"],
        normalize_episode_title(row["article_title"] or
                                fallback_title(row["commons_title"])))
    parts = []
    for member in members:
        member_id = int(member["pageid"])
        label = "Part %s" % series_info[member_id]["part"]
        if member_id == int(row["pageid"]):
            part = ("<span class=\"current\" aria-current=\"page\">%s</span>" %
                    e(label))
        elif member["status"] == ST_PUBLISHED:
            part = "<a href=\"%s\">%s</a>" % (
                e(episode_url(cfg, member_id)), e(label))
        else:
            part = ("<span class=\"pending\" title=\"Not yet released\">%s"
                    "<small>not yet released</small></span>" % e(label))
        parts.append("<li>%s</li>" % part)
    return (
        "<nav class=\"multipart-nav\" aria-label=\"Navigate parts of %s\">"
        "<p><b>%s</b><span>Part %s of %d</span></p>"
        "<ol class=\"multipart-parts\">%s</ol></nav>"
        % (e(base_title), e(base_title), e(str(current["part"])),
           current["total"], "".join(parts)))


def _pager(cfg: Config, current: int, total: int) -> str:
    if total <= 1:
        return ""
    numbers = sorted({1, total} | {
        n for n in range(current - 2, current + 3) if 1 <= n <= total})
    parts = []
    if current > 1:
        parts.append("<a href=\"%s\" rel=\"prev\">Newer</a>" %
                     html.escape(listing_url(cfg, current - 1)))
    previous = 0
    for number in numbers:
        if previous and number > previous + 1:
            parts.append("<span class=\"gap\" aria-hidden=\"true\">...</span>")
        if number == current:
            parts.append("<span class=\"current\" aria-current=\"page\">%d</span>" %
                         number)
        else:
            parts.append("<a href=\"%s\">%d</a>" %
                         (html.escape(listing_url(cfg, number)), number))
        previous = number
    if current < total:
        parts.append("<a href=\"%s\" rel=\"next\">Older</a>" %
                     html.escape(listing_url(cfg, current + 1)))
    return ("<nav class=\"pager\" aria-label=\"Episode pages\">%s"
            "<span class=\"sr-only\">Page %d of %d</span></nav>" %
            ("".join(parts), current, total))


def render_site(cfg: Config, conn: sqlite3.Connection) -> None:
    e = html.escape
    all_rows = published_rows(cfg, conn)
    footer = _site_footer(cfg)
    page_size = cfg.episodes_per_page
    total_pages = max(1, (len(all_rows) + page_size - 1) // page_size)
    page_root = os.path.join(cfg.web_dir, "page")
    os.makedirs(page_root, exist_ok=True)
    cover_url = cfg.base_url + "/" + quote(cfg.artwork_file)

    for page_number in range(1, total_pages + 1):
        start = (page_number - 1) * page_size
        rows = all_rows[start:start + page_size]
        pager = _pager(cfg, page_number, total_pages)
        body = (_masthead(cfg, len(all_rows)) + pager
                + "".join(_episode_entry(cfg, row) for row in rows)
                + pager + footer)
        page_title = (cfg.title if page_number == 1 else
                      "%s - page %d" % (cfg.title, page_number))
        if page_number == 1:
            path = os.path.join(cfg.web_dir, "index.html")
        else:
            directory = os.path.join(page_root, str(page_number))
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(directory, "index.html")
        atomic_write_bytes(
            path, _page(cfg, page_title, body, JS_INDEX,
                        canonical_url=listing_url(cfg, page_number),
                        description=cfg.description, image_url=cover_url))

    # Page directories are generated output; remove only obsolete numeric
    # directories after a page-size reduction or a deliberate unpublication.
    for name in os.listdir(page_root):
        path = os.path.join(page_root, name)
        if (name.isdigit() and os.path.isdir(path)
                and int(name) > total_pages):
            shutil.rmtree(path)

    episodes_root = os.path.join(cfg.web_dir, "episodes")
    os.makedirs(episodes_root, exist_ok=True)
    published_ids = {str(row["pageid"]) for row in all_rows}
    multipart_catalog = conn.execute(
        "SELECT pageid,commons_title,article_title,episode_title,drip_rank,"
        " first_upload_ts,status FROM episodes WHERE status<>?",
        (ST_DUPLICATE,)).fetchall()
    site_series_info = multipart_series_info(multipart_catalog)
    site_series_titles = multipart_series_base_titles(
        multipart_catalog, site_series_info)
    site_series_members: Dict[str, List[sqlite3.Row]] = {}
    for member in multipart_catalog:
        member_series = site_series_info.get(int(member["pageid"]))
        if member_series:
            site_series_members.setdefault(
                member_series["key"], []).append(member)
    for index, row in enumerate(all_rows):
        pageid = row["pageid"]
        title = row["episode_title"] or fallback_title(row["commons_title"])
        permalink = episode_url(cfg, pageid)
        directory = os.path.join(episodes_root, str(pageid))
        os.makedirs(directory, exist_ok=True)
        nav_parts = []
        if index > 0:
            newer = all_rows[index - 1]
            newer_title = newer["episode_title"] or fallback_title(newer["commons_title"])
            nav_parts.append(
                "<a class=\"newer\" href=\"%s\">&larr; Newer: %s</a>" %
                (e(episode_url(cfg, newer["pageid"])), e(newer_title)))
        else:
            nav_parts.append("<span></span>")
        if index + 1 < len(all_rows):
            older = all_rows[index + 1]
            older_title = older["episode_title"] or fallback_title(older["commons_title"])
            nav_parts.append(
                "<a class=\"older\" href=\"%s\">Older: %s &rarr;</a>" %
                (e(episode_url(cfg, older["pageid"])), e(older_title)))
        episode_nav = ("<nav class=\"episode-nav\" aria-label=\"Adjacent episodes\">"
                       + "".join(nav_parts) + "</nav>")
        back = ("<p class=\"episode-back\"><a href=\"%s\">All episodes</a> "
                "&middot; <a href=\"%s/archive.html\">Archive &amp; search</a></p>"
                % (e(cfg.site_url), e(cfg.base_url)))
        multipart_nav = _multipart_navigation(
            cfg, row, site_series_info, site_series_members,
            site_series_titles)
        body = (_masthead(cfg, len(all_rows)) + back
                + multipart_nav + _episode_entry(cfg, row, detail=True)
                + episode_nav + footer)
        art_path = os.path.join(cfg.ep_art_dir, "%d.jpg" % pageid)
        image_url = ("%s/art/episodes/%d.jpg" % (cfg.base_url, pageid)
                     if not row["explicit"] and row["has_art"]
                     and os.path.isfile(art_path) else cover_url)
        description = truncate(row["summary"] or cfg.description, 220)
        atomic_write_bytes(
            os.path.join(directory, "index.html"),
            _page(cfg, "%s - %s" % (title, cfg.title), body, JS_INDEX,
                  canonical_url=permalink, description=description,
                  image_url=image_url))
    duplicate_aliases = conn.execute(
        "SELECT d.pageid,d.episode_title,d.commons_title,d.duplicate_of,"
        " p.episode_title canonical_episode_title,"
        " p.commons_title canonical_commons_title"
        " FROM episodes d JOIN episodes p ON p.pageid=d.duplicate_of"
        " WHERE d.status=? AND p.status=? ORDER BY d.pageid",
        (ST_DUPLICATE, ST_PUBLISHED)).fetchall()
    visible_ids = set(published_ids)
    for duplicate in duplicate_aliases:
        pageid = int(duplicate["pageid"])
        canonical_id = int(duplicate["duplicate_of"])
        visible_ids.add(str(pageid))
        title = (duplicate["episode_title"]
                 or fallback_title(duplicate["commons_title"]))
        canonical_title = (
            duplicate["canonical_episode_title"]
            or fallback_title(duplicate["canonical_commons_title"]))
        target = episode_url(cfg, canonical_id)
        directory = os.path.join(episodes_root, str(pageid))
        os.makedirs(directory, exist_ok=True)
        body = (
            _masthead(cfg, len(all_rows))
            + "<main><h1>%s</h1><p>This file was another encoding of the same "
              "recording, so it is not a separate podcast episode.</p>"
              "<p><a href=\"%s\">Continue to %s</a></p></main>" % (
                  e(title), e(target), e(canonical_title))
            + footer)
        atomic_write_bytes(
            os.path.join(directory, "index.html"),
            _page(cfg, "%s - %s" % (title, cfg.title), body, JS_INDEX,
                  canonical_url=target, description=(
                      "This duplicate source encoding points to %s."
                      % canonical_title), image_url=cover_url))
    for name in os.listdir(episodes_root):
        path = os.path.join(episodes_root, name)
        if (name.isdigit() and os.path.isdir(path)
                and name not in visible_ids):
            shutil.rmtree(path)

    controls = (
        "<div class=\"controls\">"
        "<span><label for=\"q\">Search</label>"
        "<input id=\"q\" type=\"search\" placeholder=\"Title or reader\"></span>"
        "<span><label for=\"reader\">Reader</label>"
        "<input id=\"reader\" list=\"readers\" placeholder=\"Any\">"
        "<datalist id=\"readers\"></datalist></span>"
        "<span><label>Length (minutes)</label><span class=\"pair\">"
        "<input id=\"dmin\" type=\"number\" min=\"0\" placeholder=\"min\">"
        "<input id=\"dmax\" type=\"number\" min=\"0\" placeholder=\"max\"></span></span>"
        "<span><label>Recorded (year)</label><span class=\"pair\">"
        "<input id=\"rmin\" type=\"number\" placeholder=\"2004\">"
        "<input id=\"rmax\" type=\"number\" placeholder=\"2026\"></span></span>"
        "<span><label>Published</label><span class=\"pair\">"
        "<input id=\"pmin\" type=\"date\"><input id=\"pmax\" type=\"date\"></span></span>"
        "<span><label for=\"smin\">Min score</label>"
        "<input id=\"smin\" type=\"number\" placeholder=\"any\"></span>"
        "<span><label for=\"sort\">Sort</label><select id=\"sort\">"
        "<option value=\"pub-desc\">Newest published</option>"
        "<option value=\"pub-asc\">Oldest published</option>"
        "<option value=\"rec-desc\">Newest recording</option>"
        "<option value=\"rec-asc\">Oldest recording</option>"
        "<option value=\"dur-desc\">Longest</option>"
        "<option value=\"dur-asc\">Shortest</option>"
        "<option value=\"score-desc\">Highest score</option>"
        "<option value=\"title\">Title A–Z</option></select></span>"
        "<span class=\"classes\"><label>Article rating (current)</label>"
        + "".join("<label><input type=\"checkbox\" value=\"%s\"> %s</label>"
                  % (c, c) for c in
                  ["FA", "FL", "A", "GA", "B", "C", "Start", "Stub", "?"])
        + "</span><span id=\"count\">Loading…</span></div>")
    arch_body = (_masthead(cfg, len(all_rows)) + controls
                 + "<noscript><p>The search page needs JavaScript; the RSS feed"
                   " and index carry everything.</p></noscript>"
                 + "<ul class=\"arch\" id=\"results\"></ul>" + footer)
    atomic_write_bytes(os.path.join(cfg.web_dir, "archive.html"),
                       _page(cfg, cfg.title + " — archive & search",
                             arch_body, JS_ARCHIVE,
                             canonical_url=cfg.base_url + "/archive.html",
                             description="Search and filter every published episode.",
                             image_url=cover_url))

    episodes = []
    for r in all_rows:
        try:
            imgs = json.loads(r["images_json"] or "[]")
        except (ValueError, TypeError):
            imgs = []
        episodes.append({
            "id": r["pageid"],
            "t": r["episode_title"] or fallback_title(r["commons_title"]),
            "rd": r["artist"] or "",
            "cls": r["article_class"] or "",
            "dur": int(float(r["duration_s"] or 0)),
            "rec": (r["recorded_date"] or r["first_upload_ts"]
                    or r["upload_ts"] or "")[:10],
            "pub": (r["published_at"] or "")[:10],
            "mp3": "audio/" + quote(r["mp3_file"]),
            "url": "episodes/%d/" % r["pageid"],
            "explicit": int(bool(r["explicit"])),
            "art": int(bool(r["has_art"])) if not r["explicit"] else 0,
            "img": imgs[0]["img"] if imgs and not r["explicit"] else "",
            "ni": len(imgs) if not r["explicit"] else 0,
            "article": r["article_url"] or "",
            "rev": r["rev_url"] or "",
            "sum": truncate(r["summary"] or "", 180)})
    atomic_write_bytes(os.path.join(cfg.web_dir, "episodes.json"),
                       json.dumps(episodes, ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
    log.info("wrote %d listing page(s), %d episode page(s), %d duplicate alias(es),"
             " archive + episodes.json",
             total_pages, len(all_rows), len(duplicate_aliases))


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def setup_logging(cfg: Optional[Config], verbose: bool) -> None:
    log.setLevel(logging.DEBUG)
    stream = logging.StreamHandler()
    stream.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    log.addHandler(stream)
    if cfg is not None:
        os.makedirs(cfg.data_dir, exist_ok=True)
        fileh = RotatingFileHandler(cfg.log_path, maxBytes=1_000_000, backupCount=3)
        fileh.setLevel(logging.INFO)
        formatter = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
        formatter.converter = time.gmtime
        fileh.setFormatter(formatter)
        log.addHandler(fileh)


def acquire_file_lock(path: str):
    import fcntl
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise FatalError("another spokenpod run holds the lock (%s)" % path)
    return fh  # keep the handle alive for the process lifetime


def acquire_lock(cfg: Config):
    return acquire_file_lock(cfg.lock_path)


def check_environment(cfg: Config) -> None:
    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise FatalError("missing tools: %s (apt install ffmpeg)" % ", ".join(missing))
    if cfg.img_enabled and cfg.embed_id3 and not HAVE_MUTAGEN:
        log.warning("python3-mutagen not installed: chapter images will appear on "
                    "the site and in chapters JSON, but will not be embedded in "
                    "the MP3s (apt install python3-mutagen)")
    if not find_fpcalc():
        log.warning("libchromaprint-tools is not installed: derivative-format "
                    "duplicate detection is unavailable")
    artwork = os.path.join(cfg.web_dir, cfg.artwork_file)
    if not os.path.isfile(artwork):
        log.warning("cover art not found at %s -- the feed will reference it anyway; "
                    "Apple/Spotify require square art 1400-3000 px before submission",
                    artwork)


def cmd_init(cfg: Config) -> int:
    cfg.ensure_dirs()
    conn = db_connect(cfg)
    get_epoch(cfg, conn)
    log.info("initialized: db=%s web=%s", cfg.db_path, cfg.web_dir)
    log.info("next: put square cover art at %s, then run `spokenpod.py run`",
             os.path.join(cfg.web_dir, cfg.artwork_file))
    return 0


def cmd_scan(cfg: Config) -> int:
    cfg.ensure_dirs()
    conn = db_connect(cfg)
    session = build_session(cfg)
    scan_categories(cfg, session, conn)
    return 0


def cmd_inventory(cfg: Config) -> int:
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841
    conn = db_connect(cfg)
    session = build_session(cfg)
    scan_categories(cfg, session, conn)
    stats = inventory_media(cfg, session, conn, refresh_all=True)
    totals = inventory_totals(cfg, conn)
    log.info("inventory complete: %d updated, %d unavailable",
             stats["updated"], stats["unavailable"])
    print("inventory: %d/%d durations known" %
          (int(totals["known"]), int(totals["total"])))
    print("  total audio: %.1f hours" % (totals["seconds"] / 3600.0))
    print("  source downloads: %.1f GiB" %
          (totals["source_bytes"] / 1073741824.0))
    print("  estimated %d kbps staging: %.1f GiB" %
          (cfg.bitrate_kbps, totals["estimated_mp3_bytes"] / 1073741824.0))
    return 0


def prepare_archive_backlog(cfg: Config, session: requests.Session,
                            conn: sqlite3.Connection, limit: int = 0) -> Dict[str, int]:
    recover_stale_preparing(cfg, conn)
    recover_missing_prepared(cfg, conn)
    stats = {"prepared": 0, "failed": 0, "skipped": 0}
    seen = set()
    while not limit or len(seen) < limit:
        recover_stale_preparing(cfg, conn)
        candidates = [pid for pid in pick_archive_candidates(
            cfg, conn, limit or 1000000) if pid not in seen]
        if not candidates:
            break
        for pid in candidates:
            if limit and len(seen) >= limit:
                break
            seen.add(pid)
            free_gb = shutil.disk_usage(cfg.data_dir).free / 1073741824.0
            if free_gb < cfg.prepare_min_free_gb:
                log.warning("preparation paused: %.1f GiB free is below %d GiB floor",
                            free_gb, cfg.prepare_min_free_gb)
                return stats
            if prepare_episode(cfg, session, conn, pid):
                stats["prepared"] += 1
            else:
                row = conn.execute("SELECT status FROM episodes WHERE pageid=?",
                                   (pid,)).fetchone()
                if row and row["status"] == ST_ERROR:
                    stats["failed"] += 1
                else:
                    stats["skipped"] += 1
    return stats


def cmd_prepare(cfg: Config, limit: int = 0) -> int:
    cfg.ensure_dirs()
    lock = acquire_file_lock(cfg.prepare_lock_path)  # noqa: F841
    check_environment(cfg)
    conn = db_connect(cfg)
    session = build_session(cfg)
    stats = prepare_archive_backlog(cfg, session, conn, limit)
    log.info("prepare complete: %d prepared, %d failed, %d skipped",
             stats["prepared"], stats["failed"], stats["skipped"])
    return 0


def cmd_run(cfg: Config) -> int:
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841 (held until exit)
    check_environment(cfg)
    conn = db_connect(cfg)
    session = build_session(cfg)
    scan_categories(cfg, session, conn)
    stats = select_and_publish(cfg, session, conn)
    render_chapters(cfg, conn)
    render_feed(cfg, conn)
    render_site(cfg, conn)
    log.info("run complete: %d new-upload, %d archive published, %d held, "
             "%d source-policy exclusion(s), %d derivative duplicate(s) suppressed, "
             "%d/%d link holds released, %d/%d late repairs completed, %d failed",
             stats["new_published"], stats["archive_published"],
             stats["held"], stats["source_excluded"], stats["duplicates"],
             stats["review_released"], stats["review_checked"],
             stats["repair_completed"], stats["repair_checked"], stats["failed"])
    return 0


def cmd_refresh(cfg: Config) -> int:
    """Publish genuinely new uploads promptly without advancing the archive."""
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841 (held until exit)
    check_environment(cfg)
    conn = db_connect(cfg)
    session = build_session(cfg)
    scan_categories(cfg, session, conn)
    stats = select_and_publish(cfg, session, conn, include_archive=False)
    render_chapters(cfg, conn)
    render_feed(cfg, conn)
    try:
        qc.refresh(sys.modules[__name__], cfg, session, conn)
        stats["held"] += hold_prepared_speech(cfg, conn)
    except Exception as exc:
        log.warning("quality checks deferred: %s", exc)
    try:
        discovery.refresh(sys.modules[__name__], cfg, session, conn)
    except Exception as exc:
        log.warning("archive discovery deferred: %s", exc)
    try:
        discovery.wikidata_refresh(sys.modules[__name__], cfg, session, conn)
    except Exception as exc:
        log.warning("Wikidata discovery deferred: %s", exc)
    render_site(cfg, conn)
    # Keep private archive preparation moving even between bulk runs.
    if conn.execute(
            "SELECT 1 FROM archive_sources JOIN episodes USING(pageid)"
            " WHERE status IN (?,?) AND attempts<? LIMIT 1",
            (ST_DISCOVERED, ST_ERROR, cfg.max_attempts)).fetchone():
        try:
            prep_lock = acquire_file_lock(cfg.prepare_lock_path)
        except FatalError:
            log.info("archive preparation already active")
        else:
            with prep_lock:
                prepare_archive_backlog(cfg, session, conn, limit=1)
    log.info("refresh complete: %d new-upload published, %d held, "
             "%d source-policy exclusion(s), %d derivative duplicate(s) suppressed, "
             "%d/%d link holds released, %d/%d late repairs completed, %d failed",
             stats["new_published"], stats["held"], stats["source_excluded"],
             stats["duplicates"],
             stats["review_released"], stats["review_checked"],
             stats["repair_completed"], stats["repair_checked"], stats["failed"])
    return 0


def cmd_rebuild(cfg: Config) -> int:
    cfg.ensure_dirs()
    conn = db_connect(cfg)
    render_chapters(cfg, conn)
    render_feed(cfg, conn)
    render_site(cfg, conn)
    return 0


def cmd_duplicates(cfg: Config, action: str) -> int:
    """Audit or suppress verified alternate encodings of one performance."""
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841 (held until exit)
    check_environment(cfg)
    conn = db_connect(cfg)
    apply = action == "reconcile"
    matches = reconcile_format_duplicates(cfg, conn, apply=apply)
    if not matches:
        print("No high-confidence derivative-format duplicates found.")
        return 0
    for match in matches:
        print("#%(duplicate)d -> #%(canonical)d  score %(score).3f  %(reason)s"
              % match)
    if apply:
        render_chapters(cfg, conn)
        render_feed(cfg, conn)
        render_site(cfg, conn)
        print("Suppressed %d duplicate(s); feed and site rebuilt." % len(matches))
    else:
        print("Audit only; no episode status or public output was changed.")
    return 0


def cmd_retag(cfg: Config) -> int:
    """Refresh ID3 text frames in every prepared and published MP3."""
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841 (held until exit)
    prepare_lock = acquire_file_lock(cfg.prepare_lock_path)  # noqa: F841
    if not HAVE_MUTAGEN:
        raise FatalError("python3-mutagen is required to refresh ID3 tags")
    conn = db_connect(cfg)
    rows = conn.execute(
        "SELECT * FROM episodes WHERE mp3_file IS NOT NULL"
        " ORDER BY CASE WHEN status=? THEN 1 ELSE 0 END, pageid",
        (ST_PUBLISHED,)).fetchall()
    updated = 0
    missing = 0
    failed = 0
    for row in rows:
        staged, public = _media_paths(cfg, row)
        path = public if row["status"] == ST_PUBLISHED else staged
        if not os.path.isfile(path):
            alternate = staged if path == public else public
            path = alternate if os.path.isfile(alternate) else path
        if not os.path.isfile(path):
            missing += 1
            log.warning("ID3 retag skipped missing file for episode %d", row["pageid"])
            continue
        tmp = ""
        try:
            if row["status"] == ST_PUBLISHED:
                tmp = path + ".retag"
                shutil.copy2(path, tmp)
                refresh_id3_core_tags(cfg, tmp, row)
                os.replace(tmp, path)
            else:
                refresh_id3_core_tags(cfg, path, row)
            size = os.path.getsize(path)
            with conn:
                conn.execute(
                    "UPDATE episodes SET mp3_bytes=? WHERE pageid=?",
                    (size, row["pageid"]))
            updated += 1
            if updated % 250 == 0:
                log.info("refreshed ID3 metadata in %d MP3s", updated)
        except (OSError, ValueError) as exc:
            failed += 1
            log.warning("ID3 retag failed for episode %d: %s", row["pageid"], exc)
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
    render_feed(cfg, conn)
    render_site(cfg, conn)
    log.info("ID3 retag complete: %d updated, %d missing, %d failed",
             updated, missing, failed)
    return 1 if failed or missing else 0


def _review_flags(row: sqlite3.Row) -> List[str]:
    try:
        return list(json.loads(row["content_flags_json"] or "[]"))
    except (TypeError, ValueError):
        return []


def audit_article_associations(
        cfg: Config, session: requests.Session,
        conn: sqlite3.Connection) -> Dict[str, int]:
    """Compare stored associations to Wikidata without changing any links."""
    catalog = wikidata_audio_catalog(cfg, session)
    stats = {
        "catalog": len(catalog), "overlap": 0, "matches": 0,
        "mismatches": 0, "missing": 0, "ambiguous": 0}
    rows = conn.execute(
        "SELECT * FROM episodes WHERE status<>? ORDER BY pageid",
        (ST_GONE,)).fetchall()
    now = iso(utcnow())
    with conn:
        for row in rows:
            filename = re.sub(
                r"^File:", "", row["commons_title"], flags=re.IGNORECASE)
            candidates = catalog.get(article_key(filename), [])
            if not candidates:
                continue
            stats["overlap"] += 1
            wd_items = {
                item.get("item") for item in candidates if item.get("item")}
            wd_titles = _unique_titles(
                item.get("article") for item in candidates)
            if len(wd_items) > 1 or len(wd_titles) > 1:
                stats["ambiguous"] += 1
                continue
            if len(wd_items) != 1 or len(wd_titles) != 1:
                continue
            wd_title = wd_titles[0]
            stored = normalize_episode_title(row["article_title"] or "")
            if not stored:
                stats["missing"] += 1
                continue
            if article_key(stored) == article_key(wd_title):
                stats["matches"] += 1
                try:
                    previous = json.loads(
                        row["article_evidence_json"] or "{}")
                except (TypeError, ValueError):
                    previous = {}
                if (row["association_audit"] == ASSOCIATION_NEEDS_REVIEW
                        and previous.get("audit_kind") ==
                        "wikidata-catalog"):
                    previous["issues"] = []
                    previous["wikidata"] = candidates
                    conn.execute(
                        "UPDATE episodes SET association_audit=?,"
                        " article_evidence_json=?,updated_at=? WHERE pageid=?",
                        (ASSOCIATION_CLEAN,
                         json.dumps(previous, ensure_ascii=False),
                         now, row["pageid"]))
                continue
            stats["mismatches"] += 1
            issue = (
                "Stored article %s disagrees with unambiguous Wikidata article %s"
                % (stored, wd_title))
            try:
                evidence = json.loads(
                    row["article_evidence_json"] or "{}")
            except (TypeError, ValueError):
                evidence = {}
            evidence.update({
                "audit_kind": "wikidata-catalog",
                "selected": {
                    "title": stored,
                    "source": row["article_source"] or "stored"},
                "wikidata": candidates,
                "issues": [issue]})
            conn.execute(
                "UPDATE episodes SET association_audit=?,"
                " article_evidence_json=?,updated_at=? WHERE pageid=?",
                (ASSOCIATION_NEEDS_REVIEW,
                 json.dumps(evidence, ensure_ascii=False),
                 now, row["pageid"]))
        conn.execute(
            "INSERT INTO meta(k,v) VALUES('association_audit_last',?)"
            " ON CONFLICT(k) DO UPDATE SET v=excluded.v", (now,))
    return stats


def print_association_findings(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT * FROM episodes WHERE association_audit=?"
        " ORDER BY CASE status WHEN 'published' THEN 0 WHEN 'review' THEN 1"
        " ELSE 2 END,published_at,pageid",
        (ASSOCIATION_NEEDS_REVIEW,)).fetchall()
    if not rows:
        print("No article-link disagreements need review.")
        return 0
    for row in rows:
        print("#%d  %s [%s]" % (
            row["pageid"],
            row["episode_title"] or fallback_title(row["commons_title"]),
            row["status"]))
        for issue in _association_issues(row):
            print("    " + issue)
        try:
            evidence = json.loads(row["article_evidence_json"] or "{}")
        except (TypeError, ValueError):
            evidence = {}
        selected = evidence.get("selected") or {}
        if selected.get("title"):
            print("    Selected: %s (%s)" % (
                selected["title"], selected.get("source") or "unknown source"))
        if row["desc_url"]:
            print("    " + row["desc_url"])
    return len(rows)


def cmd_association(cfg: Config, action: str) -> int:
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841
    conn = db_connect(cfg)
    if action == "pending":
        print_association_findings(conn)
        return 0
    if action == "audit":
        stats = audit_article_associations(
            cfg, build_session(cfg), conn)
        print("Article-link audit: %(overlap)d overlapping recordings,"
              " %(matches)d matches, %(mismatches)d disagreements,"
              " %(missing)d Wikidata opportunities, %(ambiguous)d ambiguous"
              " Wikidata mappings." % stats)
        print("No article links, revisions, publication dates, or audio "
              "files were changed.")
        print_association_findings(conn)
        return 0
    raise FatalError("unknown association action: " + action)


def audit_published_content(cfg: Config, session: requests.Session,
                            conn: sqlite3.Connection,
                            force: bool = False) -> Dict[str, int]:
    """Screen public episodes without changing their publication state.

    Findings are administrative records only. This pass never unpublishes an
    episode, changes its explicit rating, or opens the public MP3.
    """
    stats = {"scanned": 0, "needs_review": 0, "covered_explicit": 0,
             "clean": 0, "failed": 0}
    query = "SELECT * FROM episodes WHERE status=?"
    args: List[Any] = [ST_PUBLISHED]
    if not force:
        query += " AND (content_audit='' OR content_audit='audit-error')"
    query += " ORDER BY published_at,pageid"
    for before in conn.execute(query, args).fetchall():
        try:
            row = refresh_article_association_for_publish(
                cfg, session, conn, before["pageid"])
            association_changed = (
                row["article_title"] != before["article_title"]
                or row["article_url"] != before["article_url"]
                or row["rev_id"] != before["rev_id"])
            if row["article_title"] and (
                    association_changed or not (row["summary"] or "").strip()):
                # Finish an ordinary late-link metadata/artwork repair. This
                # still never opens or rewrites the already-public MP3.
                row = refresh_article_for_publish(
                    cfg, session, conn, before["pageid"],
                    association_checked=True,
                    allow_images=not bool(row["explicit"]))
            result = evaluate_episode_content(
                cfg, session, conn, row, refresh_recorded=force)
            flags = result["flags"]
            # An explicit label cannot resolve a wrong recording.
            if flags and row["explicit"] and FLAG_RECORDING_TYPE not in flags:
                audit = AUDIT_COVERED_EXPLICIT
                stats["covered_explicit"] += 1
            elif flags:
                audit = AUDIT_NEEDS_REVIEW
                stats["needs_review"] += 1
            else:
                audit = AUDIT_CLEAN
                stats["clean"] += 1
            scanned_at = iso(utcnow())
            with conn:
                conn.execute(
                    "UPDATE episodes SET content_flags_json=?,"
                    " content_categories_json=?,content_evidence_json=?,"
                    " content_scan_rev_id=?,content_scanned_at=?,content_audit=?"
                    " WHERE pageid=? AND status=?",
                    (json.dumps(flags, ensure_ascii=False) if flags else None,
                     json.dumps(result["categories"], ensure_ascii=False)
                     if result["categories"] else None,
                     json.dumps(result["evidence"], ensure_ascii=False)
                     if result["evidence"] else None,
                     result["scan_rev_id"], scanned_at, audit,
                     row["pageid"], ST_PUBLISHED))
            stats["scanned"] += 1
            if flags:
                log.warning("published content audit: %s -- %s",
                            row["episode_title"], "; ".join(flags))
            else:
                log.info("published content audit clean: %s",
                         row["episode_title"])
        except (EpisodeError, ContractViolation, requests.RequestException,
                OSError) as exc:
            with conn:
                conn.execute(
                    "UPDATE episodes SET content_audit='audit-error'"
                    " WHERE pageid=? AND status=?",
                    (before["pageid"], ST_PUBLISHED))
            stats["failed"] += 1
            log.warning("published content audit failed for %s: %s",
                        before["commons_title"], exc)
    return stats


def print_published_audit_findings(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT * FROM episodes WHERE status=? AND content_audit=?"
        " ORDER BY published_at,pageid",
        (ST_PUBLISHED, AUDIT_NEEDS_REVIEW)).fetchall()
    if not rows:
        print("No published episodes need a content decision.")
        return 0
    for row in rows:
        print("#%d  %s" % (
            row["pageid"],
            row["episode_title"] or fallback_title(row["commons_title"])))
        if row["article_url"]:
            print("    " + row["article_url"])
        for flag in _review_flags(row):
            print("    " + flag)
    return len(rows)


def print_pending_reviews(conn: sqlite3.Connection) -> int:
    rows = conn.execute(
        "SELECT * FROM episodes WHERE status=? ORDER BY reviewed_at,pageid",
        (ST_REVIEW,)).fetchall()
    if not rows:
        print("No episodes are awaiting content review.")
        return 0
    for row in rows:
        duration = ("  " + hms(float(row["duration_s"]))) \
            if row["duration_s"] else ""
        print("#%d%s  %s" % (
            row["pageid"], duration,
            row["episode_title"] or fallback_title(row["commons_title"])))
        if row["article_url"]:
            print("    " + row["article_url"])
        for flag in _review_flags(row):
            print("    " + flag)
    return len(rows)


def cmd_review(cfg: Config, action: str, pageid: int = 0,
               explicit: Optional[bool] = None,
               force: bool = False) -> int:
    cfg.ensure_dirs()
    lock = acquire_lock(cfg)  # noqa: F841
    conn = db_connect(cfg)
    if action == "pending":
        print_pending_reviews(conn)
        return 0
    if action == "scan":
        stats = screen_prepared_archive_pool(
            cfg, build_session(cfg), conn)
        print("Content screen: %d clean, %d held, %d failed." %
              (stats["clean"], stats["held"], stats["failed"]))
        print_pending_reviews(conn)
        return 1 if stats["failed"] else 0
    if action == "audit-published":
        stats = audit_published_content(
            cfg, build_session(cfg), conn, force=force)
        print("Published audit: %(scanned)d scanned, %(clean)d clean, "
              "%(needs_review)d need review, %(covered_explicit)d already "
              "explicit, %(failed)d failed." % stats)
        print_published_audit_findings(conn)
        return 1 if stats["failed"] else 0
    if action == "audit-pending":
        print_published_audit_findings(conn)
        return 0

    row = conn.execute("SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()
    if not row:
        raise FatalError("unknown episode pageid: %d" % pageid)
    if action == "approve":
        if row["status"] != ST_REVIEW:
            raise FatalError("episode %d is not awaiting review" % pageid)
        # A catalog sweep may have held the audio before the regular content screen.
        # Never let a speech decision silently approve unrelated content findings.
        if (cfg.review_enabled and not row["content_scanned_at"]
                and any(x.get("source") == "Speech synthesis"
                        for x in _json_evidence(row["content_evidence_json"]))):
            old_flags = _review_flags(row)
            try:
                row = screen_episode_content(
                    cfg, build_session(cfg), conn, pageid, force=True,
                    archive_review_duration_s=archive_review_durations(conn, [row]).get(pageid))
            except (EpisodeError, requests.RequestException, OSError) as exc:
                raise FatalError("Speech review remains pending: %s" % exc) from exc
            if row["status"] != ST_REVIEW or set(_review_flags(row)) - set(old_flags):
                print("Screening updated the recording. Review its current status and findings.")
                return 1
        require(explicit is not None, "approval needs an explicit/clean choice")
        review = (REVIEW_APPROVED_EXPLICIT if explicit
                  else REVIEW_APPROVED_CLEAN)
        now = iso(utcnow())
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,explicit=?,content_review=?,"
                " association_audit=CASE WHEN association_audit=? THEN ?"
                " ELSE association_audit END,"
                " reviewed_at=?,last_error=NULL,updated_at=? WHERE pageid=?",
                (ST_PREPARED, int(explicit), review,
                 ASSOCIATION_NEEDS_REVIEW, ASSOCIATION_APPROVED,
                 now, now, pageid))
        print("Approved #%d as %s; it is eligible for the next publication run." %
              (pageid, "explicit" if explicit else "clean"))
        return 0
    if action == "exclude":
        if row["status"] not in (ST_REVIEW, ST_PREPARED):
            raise FatalError("episode %d cannot be excluded from status %s" %
                             (pageid, row["status"]))
        now = iso(utcnow())
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,explicit=0,content_review=?,"
                " reviewed_at=?,updated_at=? WHERE pageid=?",
                (ST_EXCLUDED, REVIEW_EXCLUDED, now, now, pageid))
        print("Excluded #%d from publication; its private MP3 was retained." % pageid)
        return 0
    if action == "rescan":
        if row["status"] not in (ST_REVIEW, ST_EXCLUDED, ST_PREPARED):
            raise FatalError("episode %d cannot be rescanned from status %s" %
                             (pageid, row["status"]))
        now = iso(utcnow())
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,explicit=0,content_review='',"
                " content_flags_json=NULL,content_categories_json=NULL,"
                " content_evidence_json=NULL,content_scan_rev_id=NULL,"
                " content_scanned_at=NULL,association_audit='',"
                " reviewed_at=NULL,updated_at=?"
                " WHERE pageid=?",
                (ST_PREPARED, now, pageid))
        review_duration = archive_review_durations(
            conn, [row]).get(pageid, 0.0)
        result = screen_episode_content(
            cfg, build_session(cfg), conn, pageid, force=True,
            archive_review_duration_s=review_duration)
        print("Rescan #%d: %s" % (pageid, result["content_review"]))
        if result["status"] == ST_REVIEW:
            print_pending_reviews(conn)
        return 0
    if action == "audit-approve":
        if row["status"] != ST_PUBLISHED or row["content_audit"] != AUDIT_NEEDS_REVIEW:
            raise FatalError("published episode %d is not awaiting an audit decision" %
                             pageid)
        require(explicit is not None, "audit approval needs an explicit/clean choice")
        now = iso(utcnow())
        review = (REVIEW_APPROVED_EXPLICIT if explicit
                  else REVIEW_APPROVED_CLEAN)
        audit = (AUDIT_APPROVED_EXPLICIT if explicit
                 else AUDIT_APPROVED_CLEAN)
        with conn:
            conn.execute(
                "UPDATE episodes SET explicit=?,content_review=?,content_audit=?,"
                " reviewed_at=?,updated_at=? WHERE pageid=? AND status=?",
                (int(explicit), review, audit, now, now, pageid, ST_PUBLISHED))
        render_chapters(cfg, conn)
        render_feed(cfg, conn)
        render_site(cfg, conn)
        print("Recorded #%d as %s. Public feed/site metadata was rebuilt; "
              "the MP3 was not changed." %
              (pageid, "explicit" if explicit else "clean"))
        return 0
    raise FatalError("unknown review action: " + action)


def cmd_status(cfg: Config) -> int:
    conn = db_connect(cfg)
    print("spokenpod status")
    for row in conn.execute("SELECT status, COUNT(*) n FROM episodes GROUP BY status"):
        print("  %-11s %5d" % (row["status"], row["n"]))
    with_images = conn.execute(
        "SELECT COUNT(*) n FROM episodes WHERE status=? AND images_json IS NOT NULL",
        (ST_PUBLISHED,)).fetchone()["n"]
    if with_images:
        print("  published with images: %d" % with_images)
    audit_findings = conn.execute(
        "SELECT COUNT(*) n FROM episodes WHERE status=? AND content_audit=?",
        (ST_PUBLISHED, AUDIT_NEEDS_REVIEW)).fetchone()["n"]
    if audit_findings:
        print("  published content decisions: %d" % audit_findings)
    association_findings = conn.execute(
        "SELECT COUNT(*) n FROM episodes WHERE association_audit=?",
        (ASSOCIATION_NEEDS_REVIEW,)).fetchone()["n"]
    if association_findings:
        print("  article-link decisions: %d" % association_findings)
    pend = conn.execute(
        "SELECT COUNT(*) n FROM episodes WHERE status IN (?,?,?,?,?)"
        " AND is_new_upload=0",
        (ST_DISCOVERED, ST_PREPARING, ST_PREPARED, ST_ERROR,
         ST_REVIEW)).fetchone()["n"]
    totals = inventory_totals(cfg, conn)
    if pend:
        backlog_seconds = float(conn.execute(
            "SELECT COALESCE(SUM(COALESCE(duration_s,source_duration_s,0)),0) seconds"
            " FROM episodes WHERE is_new_upload=0 AND status IN (?,?,?,?,?)",
            (ST_DISCOVERED, ST_PREPARING, ST_PREPARED, ST_ERROR, ST_REVIEW)
        ).fetchone()["seconds"] or 0)
        known_days = backlog_seconds / max(60.0, cfg.target_minutes_per_day * 60.0)
        print("  archive backlog: %d (~%.1f years of inventoried audio at %d min/day)"
              % (pend, known_days / 365.25, cfg.target_minutes_per_day))
    print("  runtime target: %d minutes/day in %s; archive batch min %d, cap %d"
          % (cfg.target_minutes_per_day, cfg.accounting_timezone_name,
             cfg.min_episodes_per_day, cfg.max_archive_per_day))
    if cfg.archive_duration_center_seconds:
        print("  archive order: frozen center-out at %s; below/above alternation"
              % hms(cfg.archive_duration_center_seconds))
    if cfg.archive_review_min_seconds:
        print("  archive duration review: under %s held as they reach the queue;"
              " new uploads exempt" % hms(cfg.archive_review_min_seconds))
    credit = runtime_credit_state(conn)
    if credit is None:
        print("  archive runtime balance: initializes from feed history at next run")
    else:
        balance, through_day = credit
        label = "credit" if balance >= 0 else "deficit"
        covered = int(max(0.0, balance) //
                      (cfg.target_minutes_per_day * 60.0))
        print("  archive runtime balance: %s %s through %s (%d daily run(s) covered)"
              % (label, hms(abs(balance)), through_day, covered))
    today_count, today_seconds = published_today_metrics(cfg, conn)
    new_today, _ = published_today_metrics(
        cfg, conn, is_new_upload=True)
    archive_today = archive_published_today(cfg, conn)
    print("  published today (%s): %d episode(s), %s (%d archive + %d new)" % (
        cfg.accounting_timezone_name, today_count, hms(today_seconds),
        archive_today, new_today))
    print("  inventory: %d/%d durations, %.1f hours, %.1f GiB source,"
          " %.1f GiB estimated staging" % (
              int(totals["known"]), int(totals["total"]),
              totals["seconds"] / 3600.0,
              totals["source_bytes"] / 1073741824.0,
              totals["estimated_mp3_bytes"] / 1073741824.0))
    prepared = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(duration_s),0) seconds,"
        " COALESCE(SUM(mp3_bytes),0) bytes FROM episodes WHERE status=?",
        (ST_PREPARED,)).fetchone()
    print("  prepared privately: %d episode(s), %s, %.1f GiB; disk free %.1f GiB" % (
        prepared["n"], hms(float(prepared["seconds"] or 0)),
        float(prepared["bytes"] or 0) / 1073741824.0,
        shutil.disk_usage(cfg.data_dir).free / 1073741824.0))
    series_info = multipart_series_info(conn.execute(
        "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts"
        " FROM episodes WHERE status<>?", (ST_DUPLICATE,)).fetchall())
    series_count = len({item["key"] for item in series_info.values()})
    print("  multipart sequencing: %d series, %d recording(s) kept in order" % (
        series_count, len(series_info)))
    print("\n  next 5 in the archive sequence:")
    for row in prepared_archive_preview_rows(cfg, conn)[:5]:
        value = row["duration_s"] or row["source_duration_s"]
        duration = " (%s)" % hms(float(value)) if value else ""
        series = series_info.get(int(row["pageid"]))
        part = (", part %s/%d" % (series["part"], series["total"])) if series else ""
        print("    %s [%s%s]%s" % (
            row["commons_title"], row["status"], part, duration))
    errs = conn.execute(
        "SELECT commons_title, last_error FROM episodes WHERE status=? AND"
        " attempts >= ? LIMIT 5", (ST_ERROR, cfg.max_attempts)).fetchall()
    if errs:
        print("\n  exhausted retries:")
        for row in errs:
            print("    %s -- %s" % (row["commons_title"], (row["last_error"] or "")[:80]))
    return 0


# --------------------------------------------------------------------------
# Self-test (offline; run on latrian after install as a smoke check)
# --------------------------------------------------------------------------

FIXTURE_HTML = """
<figure typeof="mw:File/Thumb"><a href="/wiki/File:Lead_photo.jpg"><img
 src="//upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Lead_photo.jpg/220px-Lead_photo.jpg"
 width="220" height="165"></a><figcaption>The lead image<sup>[1]</sup></figcaption></figure>
<td><a href="/wiki/File:Infobox%20pic.png" class="mw-file-description"><img
 src="//upload.wikimedia.org/wikipedia/commons/thumb/c/cd/Infobox_pic.png/250px-Infobox_pic.png"
 width="250" height="300"></a></td>
<span><a href="/wiki/File:Tiny_icon.svg"><img
 src="//upload.wikimedia.org/wikipedia/commons/thumb/x/xx/Tiny_icon.svg/20px-Tiny_icon.svg.png"
 width="20" height="20"></a></span>
<a href="/wiki/File:Fair_use_cover.jpg"><img
 src="//upload.wikimedia.org/wikipedia/en/thumb/f/ff/Fair_use_cover.jpg/220px-Fair_use_cover.jpg"
 width="220" height="220"></a>
<div class="thumb tright"><div class="thumbinner"><a href="/wiki/File:Legacy_thumb.jpg"
 class="image"><img
 src="//upload.wikimedia.org/wikipedia/commons/thumb/l/ll/Legacy_thumb.jpg/180px-Legacy_thumb.jpg"
 width="180" height="120"></a><div class="thumbcaption"><div class="magnify"></div>
 Old-style caption</div></div></div>
<a href="/wiki/File:Lead_photo.jpg"><img
 src="//upload.wikimedia.org/wikipedia/commons/thumb/a/ab/Lead_photo.jpg/120px-Lead_photo.jpg"
 width="120" height="90"></a>
"""


def _selftest_config(tmp: str) -> "Config":
    path = os.path.join(tmp, "config.ini")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(
            "[show]\ntitle = Selftest Show\ndescription = d\nauthor = a\n"
            "maintainer_credit = Curated & maintained by Test Person.\n"
            "verification_email = verify@example.test\n"
            "base_url = https://example.test/podcast\n"
            "category = Society & Culture\n"
            "[source]\ncontact = a@example.test\n"
            "[pipeline]\ntarget_minutes_per_day = 30\n"
            "accounting_timezone = America/Denver\n"
            "min_episodes_per_day = 1\nmax_archive_per_day = 12\n"
            "selection_pool = 40\narchive_duration_center_seconds = 0\n"
            "archive_review_min_seconds = 90\n"
            "prepare_min_free_gb = 1\n"
            "[content]\nscan_recorded_revision = false\n"
            "scan_commons_metadata = false\nscan_parent_categories = false\n"
            "[paths]\ndata_dir = %s\nweb_dir = %s\n"
            % (os.path.join(tmp, "data"), os.path.join(tmp, "web")))
    return Config(path)


_JPEG_STUB = (b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x00" * 64 + b"\xff\xd9")


def _fake_episode(conn: sqlite3.Connection, cfg: "Config", pid: int, title: str,
                  published: bool, with_file: bool, images: int = 0,
                  **kw: Any) -> None:
    now = iso(utcnow())
    mp3 = None
    if with_file:
        mp3 = "%d-%s.mp3" % (pid, slugify(title))
        with open(os.path.join(cfg.audio_dir, mp3), "wb") as fh:
            fh.write(b"\x00" * 128)
    imgs_json = None
    has_art = 0
    if images:
        imgs = []
        for i in range(images):
            rel = "chapters/img/%d-%02d.jpg" % (pid, i)
            with open(os.path.join(cfg.web_dir, rel), "wb") as fh:
                fh.write(_JPEG_STUB)
            imgs.append({"file": "File:Img %d %d.jpg" % (pid, i),
                         "page": "https://commons.wikimedia.org/wiki/File:Img_%d_%d.jpg"
                                 % (pid, i),
                         "img": rel, "cap": "Cap one" if i == 0 else ""})
        with open(os.path.join(cfg.ep_art_dir, "%d.jpg" % pid), "wb") as fh:
            fh.write(_JPEG_STUB)
        imgs_json = json.dumps(imgs)
        has_art = 1
    with conn:
        conn.execute(
            "INSERT INTO episodes (pageid, commons_title, cm_timestamp, is_new_upload,"
            " drip_rank, status, episode_title, artist, license_name, summary,"
            " article_class, first_upload_ts, images_json, has_art,explicit,"
            " content_review,mp3_file,mp3_bytes,duration_s,published_at,"
            " created_at,updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pid, "File:%s.ogg" % title, now, kw.get("is_new", 0),
             kw.get("rank", random.random()),
             ST_PUBLISHED if published else ST_DISCOVERED,
             title, kw.get("artist", "Reader"), "CC BY-SA 4.0",
             kw.get("summary", "A summary."), kw.get("cls", ""),
             now, imgs_json, has_art, int(bool(kw.get("explicit", 0))),
             kw.get("content_review", ""),
             mp3, 128 if with_file else None,
             61.0 if with_file else None, now if published else None, now, now))


def cmd_selftest() -> int:
    results: List[Tuple[str, Optional[str]]] = []

    def check(name: str, fn) -> None:
        try:
            fn()
            results.append((name, None))
        except Exception as exc:  # noqa: BLE001 - report everything
            results.append((name, "%s: %s" % (type(exc).__name__, exc)))

    tmp = tempfile.mkdtemp(prefix="spokenpod-selftest-")
    have_ffmpeg = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

    def t_slugify():
        ensure(slugify("Elizabeth Needham") == "elizabeth-needham", "basic slug")
        ensure(slugify("../../etc/passwd") == "etc-passwd", "traversal neutralized")
        ensure("/" not in slugify("a/b\\c..d") and ".." not in slugify("a/b\\c..d"),
               "no separators survive")
        ensure(slugify("Ĉu vi paròlas Ésperanton?") == "cu-vi-parolas-esperanton",
               "unicode folded")
        ensure(slugify("💿💿💿") == "episode", "non-ascii-only falls back")

    def t_text_helpers():
        ensure(hms(3671) == "1:01:11", "hms")
        ensure(strip_html("<a href='x'>Jane &amp; Joe</a>") == "Jane & Joe", "strip_html")
        compound_credit = (
            '<p><b>Speaker:</b> <a href="/wiki/User:TheFugeni">TheFugeni</a><br>'
            '</p><b><a href="https://example.test/authors">Authors of the article</a></b>')
        ensure(reader_from_artist(compound_credit) == "TheFugeni",
               "compound Commons credit yields only the speaker")
        ensure(reader_from_artist("Speaker: Clay2004 Authors of the article")
               == "Clay2004", "flattened compound credit yields only the speaker")
        ensure(reader_from_artist(
            "The original uploader was Mangst at English Wikipedia .") == "Mangst",
            "legacy English Wikipedia transfer yields the uploader")
        ensure(reader_from_artist(
            "Original uploader was <a href='x'>Reader42</a> at the "
            "English-language Wikipedia.") == "Reader42",
            "linked legacy transfer yields the uploader")
        ensure(reader_from_artist(
            "The original uploader was OldReader at en.wikipedia.org.")
               == "OldReader", "legacy en.wikipedia transfer yields the uploader")
        ensure(reader_from_artist(
            '<a href="https://en.wikipedia.org/wiki/User:M4th5">M4th5</a> '
            'at <a href="https://en.wikipedia.org/wiki/">English Wikipedia</a>')
               == "M4th5",
               "direct legacy English Wikipedia credit yields only the user")
        ensure(reader_from_artist(
            "The original uploader was Xhienne at French Wikipedia .")
               == "Xhienne",
               "legacy non-English Wikipedia transfer yields only the user")
        ensure(reader_from_artist("en:User:UltraCobson") == "UltraCobson",
               "language-prefixed user namespace is removed")
        ensure(reader_from_artist("w:en:User:Babij") == "Babij",
               "interwiki user namespace is removed")
        ensure(reader_from_artist("User:LauraHale") == "LauraHale",
               "plain user namespace is removed")
        ensure(reader_from_artist(
            "https://en.wikipedia.org/wiki/User:Dylan_Smithson")
               == "Dylan Smithson", "Wikipedia user-page URL is normalized")
        ensure(reader_from_artist(
            "https://commons.wikimedia.org/wiki/User:TahnDom%C3%ADn")
               == "TahnDomín", "Commons user-page URL is decoded")
        ensure(reader_from_artist(
            "[[User: User:Akaase | User:Akaase ]]") == "Akaase",
               "legacy wikilink display name is normalized")
        ensure(reader_from_artist("Alexkillby ( talk )") == "Alexkillby",
               "talk control suffix is removed")
        ensure(reader_from_artist("Rubýñ ( talk · contribs )") == "Rubýñ",
               "talk and contribution controls are removed")
        ensure(reader_from_artist(
            "w:en:User:NicholasTurnbull, Transwiki approved by: "
            "w:en:User:Dmcdevit") == "NicholasTurnbull",
               "transwiki approval tail is not treated as a second reader")
        ensure(reader_from_artist("User:SpeakThings:Mellerbeck") == "Mellerbeck",
               "SpeakThings wrapper is removed")
        ensure(reader_from_artist("<a href='x'>Jane &amp; Joe</a>") == "Jane & Joe",
               "ordinary Commons Artist credit is preserved")
        synthetic = {
            "artist": "WikiTTS - TTSReader Text To Speech",
            "commons_title": "File:WikiTTS New Zealand Wikipedia article.ogg",
            "commons_categories_json": json.dumps(
                ["Category:Spoken English Wikipedia"]),
        }
        ensure(speech_synthesis_source_reason(synthetic)
               == "Artist credits WikiTTS",
               "explicit WikiTTS artist metadata is excluded")
        human = {
            "artist": "Arsia Mons",
            "commons_title": "File:En-Oberon (moon)-article.ogg",
            "commons_categories_json": json.dumps(
                ["Category:Spoken English Wikipedia"]),
        }
        ensure(not speech_synthesis_source_reason(human),
               "ordinary volunteer narration remains eligible")
        ensure(fallback_title("File:En-Elizabeth Needham-article.oga")
               == "Elizabeth Needham", "fallback title")
        ensure(normalize_episode_title("The_Cat__in_the_Hat")
               == "The Cat in the Hat", "stored title underscores become spaces")
        ensure(clean_empty_extract_parentheses("Oberon ( ) is a moon.")
               == "Oberon is a moon.",
               "empty noexcerpt punctuation is removed")
        ensure(clean_empty_extract_parentheses(
            "Sleight of hand (also called legerdemain () comprises skill.")
               == "Sleight of hand (also called legerdemain) comprises skill.",
               "omitted nested pronunciation restores the outer close")
        ensure(merge_clean_lead_summary(
            "Oberon () is a moon.\nA second paragraph.",
            "Oberon is a moon.")
               == "Oberon is a moon.\nA second paragraph.",
               "clean lead replacement retains later extract paragraphs")
        ensure(truncate("word " * 100, 30).endswith("…"), "truncate marks cuts")

    def t_contracts():
        try:
            require(False, "boom")
            raise AssertionError("require did not raise")
        except ContractViolation:
            pass

    def t_fingerprint_helpers():
        base = [(index * 2654435761) & 0xffffffff for index in range(200)]
        lightly_changed = [value ^ 1 for value in base]
        shifted = [0xffffffff] * 5 + base
        unrelated = [(~value) & 0xffffffff for value in base]
        ensure(fingerprint_similarity(base, lightly_changed) == 1.0,
               "small codec bit differences align")
        ensure(fingerprint_similarity(base, shifted) == 1.0,
               "short timing offsets align")
        ensure(fingerprint_similarity(base, unrelated) < 0.05,
               "unrelated fingerprints stay separate")
        ensure(_commons_stem("File:Example reading.FLAC")
               == _commons_stem("File:example_reading.ogg"),
               "source stem ignores format, case, and spaces")
        ensure(_commons_extension("File:Example.ogg") == "ogg",
               "source format is retained separately")

    def t_duplicate_reconciliation():
        root = os.path.join(tmp, "duplicates")
        os.makedirs(root)
        cfg = _selftest_config(root)
        cfg.ensure_dirs()
        conn = db_connect(cfg)
        _fake_episode(conn, cfg, 801, "Example reading", True, True,
                      artist="Reader")
        _fake_episode(conn, cfg, 802, "Example reading", True, True,
                      artist="Reader")
        values = [(index * 2654435761) & 0xffffffff for index in range(200)]
        encoded = json.dumps(values, separators=(",", ":"))
        with conn:
            conn.execute(
                "UPDATE episodes SET commons_title=?,article_title='Example',"
                " recorded_date='2026-01-02',duration_s=180,sha1='left',"
                " audio_fingerprint=?,fingerprint_version=? WHERE pageid=801",
                ("File:Example reading.flac", encoded, FINGERPRINT_VERSION))
            conn.execute(
                "UPDATE episodes SET commons_title=?,article_title='Example',"
                " recorded_date='2026-01-02',duration_s=180,sha1='right',"
                " audio_fingerprint=?,fingerprint_version=? WHERE pageid=802",
                ("File:Example reading.ogg", encoded, FINGERPRINT_VERSION))
            _write_runtime_credit(conn, 500.0, accounting_day(cfg))
        matches = reconcile_format_duplicates(cfg, conn, apply=True)
        duplicate = conn.execute(
            "SELECT * FROM episodes WHERE pageid=802").fetchone()
        ensure(len(matches) == 1 and matches[0]["canonical"] == 801,
               "one format pair resolves to the first public episode")
        ensure(duplicate["status"] == ST_DUPLICATE
               and duplicate["duplicate_of"] == 801,
               "duplicate records its canonical episode")
        ensure(abs(runtime_credit_state(conn)[0] - 320.0) < 0.01,
               "withdrawn duplicate runtime is removed from the ledger")
        feed_path = render_feed(cfg, conn)
        ensure(len(ET.parse(feed_path).findall("./channel/item")) == 1,
               "duplicate is absent from the feed")
        render_site(cfg, conn)
        alias = open(os.path.join(
            cfg.web_dir, "episodes", "802", "index.html"),
            encoding="utf-8").read()
        ensure("episodes/801/" in alias and "another encoding" in alias,
               "old episode link points to the canonical release")
        conn.close()

    def t_class_rank():
        ensure(best_class({"MILHIST": {"class": "GA"}, "Bio": {"class": "FA"}}) == "FA",
               "FA outranks GA")
        ensure(best_class({"A": {"class": "Start"}, "B": {"class": "B"}}) == "B",
               "B outranks Start")
        ensure(best_class({}) == "" and best_class(None) == "", "empty is empty")

    def t_extractor():
        out = extract_article_images(FIXTURE_HTML, min_px=100, max_n=12)
        files = [o["file"] for o in out]
        ensure(files == ["File:Lead photo.jpg", "File:Infobox pic.png",
                         "File:Legacy thumb.jpg"],
               "order + filters (icons, fair-use, dupes): got %r" % files)
        ensure(out[0]["cap"] == "The lead image", "figcaption text, footnote stripped")
        ensure(out[2]["cap"] == "Old-style caption", "legacy thumbcaption text")
        ensure(all(o["src"].startswith("https://upload.wikimedia.org/wikipedia/commons/")
                   for o in out), "commons-only sources")
        ensure(extract_article_images(FIXTURE_HTML, 100, 2)[1]["file"]
               == "File:Infobox pic.png", "max_n cap respected")

    def t_commons_thumbnails():
        from unittest.mock import MagicMock

        cfg = _selftest_config(tmp)
        modern = FIXTURE_HTML.replace("upload.wikimedia.org", "thumb.wikimedia.org")
        before = extract_article_images(FIXTURE_HTML, 100, 12)
        after = extract_article_images(modern, 100, 12)
        ensure(after == [dict(c, src=c["src"].replace("upload.", "thumb."))
                         for c in before], "same Commons picks on both hosts")
        url = ("https://thumb.wikimedia.org/wikipedia/commons/thumb/6/63/"
               "BakerLibrary.jpg/1920px-BakerLibrary.jpg?utm_source=commons.wikimedia.org")
        ensure("thumb.wikimedia.org" not in ALLOWED_DOWNLOAD_HOSTS, "audio unchanged")
        session = MagicMock()
        dest = os.path.join(tmp, "thumbnail.jpg")
        for bad in (url.replace("https:", "http:"), url.replace("/commons/", "/en/"),
                    url.replace(".org/", ".org.example/"), url.replace("/6/", "/../"),
                    "https://upload.wikimedia.org/?path=/wikipedia/commons/"):
            try:
                download_small(cfg, session, bad, dest)
            except ContractViolation:
                continue
            raise AssertionError("accepted non-Commons image URL")
        session.get.assert_not_called()
        response = session.get.return_value.__enter__.return_value
        response.status_code = 200
        response.iter_content.return_value = [_JPEG_STUB]
        download_small(cfg, session, url, dest)
        ensure(session.get.call_args.kwargs.get("allow_redirects") is False,
               "redirects cannot bypass the image host check")

    def t_config_validation():
        bad = os.path.join(tmp, "bad.ini")
        with open(bad, "w") as fh:
            fh.write("[show]\ntitle=t\ndescription=d\nauthor=a\n"
                     "base_url=http://insecure\n"
                     "verification_email=not-an-email\n"
                     "enclosure_prefix=ftp://x\n"
                     "[source]\ncontact=\n"
                     "[pipeline]\naccounting_timezone=Mars/Olympus\n"
                     "[social]\nmoderation=maybe\n"
                     "[paths]\ndata_dir=rel\nweb_dir=/w\n")
        try:
            Config(bad)
            raise AssertionError("bad config accepted")
        except FatalError as exc:
            for needle in ("https://", "contact", "absolute",
                           "enclosure_prefix", "verification_email",
                           "accounting_timezone",
                           "moderation"):
                ensure(needle in str(exc), "reports problem: " + needle)

    def t_article_resolution():
        cfg = cfg_holder["cfg"]
        calls = []
        original_api_get = globals()["api_get"]

        def fake_api_get(session, endpoint, params):
            calls.append((endpoint, params))
            return {"query": {"pages": [{
                "pageid": 123, "ns": 0, "title": "Super Pac-Man",
                "fullurl": "https://en.wikipedia.org/wiki/Super_Pac-Man"}]}}

        globals()["api_get"] = fake_api_get
        try:
            title, url = resolve_article(
                cfg, object(), {"globalusage": []},
                "File:En-Super_Pac-Man-article.ogg")
            ensure((title, url) == (
                "Super Pac-Man", "https://en.wikipedia.org/wiki/Super_Pac-Man"),
                "verified filename fallback resolves article")
            ensure(calls and calls[0][1]["titles"] == "Super Pac-Man",
                   "fallback verifies the derived title through enwiki")
            calls.clear()
            linked = {"globalusage": [{
                "wiki": "en.wikipedia.org", "title": "Linked_Article",
                "url": "https://en.wikipedia.org/wiki/Linked_Article"}]}
            ensure(resolve_article(cfg, object(), linked, "File:Anything.ogg") == (
                "Linked Article", "https://en.wikipedia.org/wiki/Linked_Article"),
                "Commons globalusage remains authoritative")
            ensure(not calls, "globalusage avoids the fallback API request")
        finally:
            globals()["api_get"] = original_api_get

    def t_spoken_articles_index():
        sample = """
== Geography ==
* {{icon|FA}} [[:File:En-Minneapolis.ogg|Minneapolis]] (2005)
* {{icon|FA}} Manchester [[:File:Manchester (Part 1).ogg|(''Part 1'')]] [[:File:Manchester (Part 2).ogg|(''Part 2'')]] (2008)
== Arts ==
* [[:File:The Astronomer.ogg|''The Astronomer'' (Vermeer)]] (2019)
"""
        catalog = parse_spoken_articles_catalog(sample)
        ensure(catalog[article_key("En-Minneapolis.ogg")][0] == {
            "article": "Minneapolis", "section": "Geography", "file": "En-Minneapolis.ogg"},
            "ordinary index rows retain article and section")
        ensure(catalog[article_key("Manchester (Part 1).ogg")][0]["article"]
               == "Manchester"
               and catalog[article_key("Manchester (Part 2).ogg")][0]["article"]
               == "Manchester",
               "multipart index rows inherit their leading article title")
        ensure(catalog[article_key("The Astronomer.ogg")][0]["article"]
               == "The Astronomer (Vermeer)",
               "simple display formatting is removed from index labels")

        cfg = cfg_holder["cfg"]
        original_api_get = globals()["api_get"]

        def fake_api_get(session, endpoint, params):
            candidate = params.get("titles", "")
            if candidate == "Opaque recording":
                return {"query": {"pages": [{
                    "ns": 0, "title": candidate, "missing": True}]}}
            return {"query": {"pages": [{
                "pageid": 123, "ns": 0, "title": candidate,
                "fullurl": enwiki_article_url(candidate)}]}}

        globals()["api_get"] = fake_api_get
        try:
            filled = resolve_article_evidence(
                cfg, object(), {"globalusage": []},
                "File:Opaque recording.ogg", wikidata=[],
                spoken_articles=[{
                    "article": "J. Robert Oppenheimer", "section": "People"}])
            ensure(filled["article"] == "J. Robert Oppenheimer"
                   and filled["source"] == "spoken-articles-index"
                   and filled["audit"] == ASSOCIATION_CLEAN,
                   "the index fills a gap only after primary fallbacks fail")

            stronger = resolve_article_evidence(
                cfg, object(), {"globalusage": [{
                    "wiki": "en.wikipedia.org", "title": "Correct Article",
                    "url": enwiki_article_url("Correct Article")}]},
                "File:Anything.ogg", wikidata=[],
                spoken_articles=[{
                    "article": "Other Article", "section": "History"}])
            ensure(stronger["article"] == "Correct Article"
                   and stronger["source"] == "commons-globalusage",
                   "the supplementary index never replaces stronger evidence")
            ensure(stronger["audit"] == ASSOCIATION_NEEDS_REVIEW
                   and any("Spoken Articles index" in issue
                           for issue in stronger["issues"]),
                   "an index disagreement is retained for human review")
        finally:
            globals()["api_get"] = original_api_get

    def t_layered_article_evidence():
        for raw, expected in (
                ("12-13-2026", ("2026-12-13", 11)),
                ("13-12-2026", ("2026-12-13", 11)),
                ("12-12-2026", ("2026-12-12", 11)),
                ("2-29-2024", ("2024-02-29", 11)),
                ("03-04-2026", ("2026", 9)),
                ("02-29-2025", ("2025", 9)),
                ("2026-12-13", ("2026-12-13", 11))):
            ensure(normalize_recording_date(raw) == expected,
                   "use precise numeric recording dates only when unambiguous")

        cfg = cfg_holder["cfg"]
        echidna = (
            "<p>Spoken word version of "
            "<a href=\"https://en.wikipedia.org/wiki/"
            "Short-beaked_Echidna?oldid=59005877\">"
            "Short-beaked Echidna</a></p>")
        parsed = parse_commons_recording_metadata(
            echidna, "2006-06-26")
        ensure(parsed["article"] == "Short-beaked Echidna"
               and parsed["rev_id"] == 59005877,
               "Commons description supplies article and exact oldid")
        ensure(parsed["recorded_date"] == "2006-06-26"
               and parsed["date_precision"] == 11,
               "Commons description supplies the true recording date")
        pandora = parse_commons_recording_metadata(
            "<time datetime=\"2010-01-10\">10 January 2010</time>", "")
        ensure(pandora["recorded_date"] == "2010-01-10",
               "machine-readable Commons dates survive legacy transfers")

        original_api_get = globals()["api_get"]

        def fake_api_get(session, endpoint, params):
            candidate = params.get("titles", "")
            return {"query": {"pages": [{
                "pageid": 123, "ns": 0, "title": candidate,
                "fullurl": enwiki_article_url(candidate)}]}}

        globals()["api_get"] = fake_api_get
        try:
            result = resolve_article_evidence(
                cfg, object(), {"globalusage": [{
                    "wiki": "en.wikipedia.org", "title": "Casper_Caveman",
                    "url": enwiki_article_url("Casper Caveman")}]},
                "File:Short-beaked Echidna.ogg",
                description_html=echidna, date_text="2006-06-26",
                wikidata=[{
                    "item": "Q193182", "article": "Short-beaked Echidna",
                    "recorded_date": "2006", "date_precision": 9}])
            ensure(result["article"] == "Short-beaked Echidna"
                   and result["source"] == "commons-description",
                   "explicit Commons metadata beats an unrelated backlink")
            ensure(result["rev_id"] == 59005877
                   and result["audit"] == ASSOCIATION_NEEDS_REVIEW,
                   "the exact revision is kept and disagreement is reviewable")
            approved = {
                "association_audit": ASSOCIATION_APPROVED,
                "article_evidence_json": json.dumps(result["evidence"])}
            preserve_association_approval(approved, result)
            ensure(result["audit"] == ASSOCIATION_APPROVED,
                   "an unchanged human association decision remains approved")
            result["audit"] = ASSOCIATION_NEEDS_REVIEW
            result["issues"] = result["issues"] + ["New evidence"]
            preserve_association_approval(approved, result)
            ensure(result["audit"] == ASSOCIATION_NEEDS_REVIEW,
                   "changed evidence returns an approval to review")

            def missing_api_get(session, endpoint, params):
                return {"query": {"pages": [{
                    "ns": 0, "title": params.get("titles", ""),
                    "missing": True}]}}

            globals()["api_get"] = missing_api_get
            fallback = resolve_article_evidence(
                cfg, object(), {"globalusage": []},
                "File:Unhelpful recording name.ogg",
                wikidata=[{
                    "item": "Q42", "article": "Douglas Adams",
                    "recorded_date": "2008", "date_precision": 9}])
            ensure(fallback["article"] == "Douglas Adams"
                   and fallback["source"] == "wikidata",
                   "one exact Wikidata item is a safe fallback")
            ensure(fallback["recorded_date"] == "2008"
                   and fallback["date_source"] == "wikidata",
                   "year-only Wikidata dates improve display metadata")
        finally:
            globals()["api_get"] = original_api_get

    def t_publish_article_recheck():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        with conn:
            conn.execute(
                "UPDATE episodes SET first_upload_ts=?,"
                " article_title='Wrong Backlink',"
                " article_url='https://en.wikipedia.org/wiki/Wrong_Backlink',"
                " episode_title='Wrong Backlink',"
                " rev_id=NULL,rev_ts=NULL,rev_url=NULL"
                " WHERE pageid=99", ("2026-01-02T03:04:05Z",))
        original_api_get = globals()["api_get"]
        original_wikidata = globals()["wikidata_audio_candidates"]

        def fake_api_get(session, endpoint, params):
            if endpoint == cfg.commons_api:
                return {"query": {"pages": [{"pageid": 99, "globalusage": [{
                    "wiki": "en.wikipedia.org", "title": "Fresh_Upload_Article",
                    "url": "https://en.wikipedia.org/wiki/Fresh_Upload_Article"}]}]}}
            ensure(params.get("prop") == "revisions",
                   "publication recheck only requests the recorded revision")
            return {"query": {"pages": [{"pageid": 999, "revisions": [{
                "revid": 7654321, "timestamp": "2026-01-01T12:00:00Z"}]}]}}

        globals()["api_get"] = fake_api_get
        globals()["wikidata_audio_candidates"] = (
            lambda cfg_arg, session, title: [])
        try:
            row = refresh_article_association_for_publish(
                cfg, object(), conn, 99)
            ensure(row["article_title"] == "Fresh Upload Article"
                   and row["article_url"].endswith("/Fresh_Upload_Article"),
                   "publication recheck picks up a delayed Commons backlink")
            ensure(row["rev_id"] == 7654321
                   and row["rev_url"].endswith("oldid=7654321"),
                   "publication recheck pins the recorded article revision")
            ensure(row["episode_title"] == "Fresh Upload Article",
                   "publication recheck replaces a title inherited from a bad link")
            ensure(row["status"] == ST_DISCOVERED,
                   "article recheck does not publish or re-transcode audio")
        finally:
            globals()["api_get"] = original_api_get
            globals()["wikidata_audio_candidates"] = original_wikidata

    def t_recent_published_repair_queue():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        now = utcnow()
        recent_pub = iso(now - timedelta(days=2))
        old_pub = iso(now - timedelta(days=31))
        retry_ready = iso(now - timedelta(hours=25))
        retry_fresh = iso(now - timedelta(hours=1))
        for pid in range(501, 506):
            _fake_episode(conn, cfg, pid, "Repair %d" % pid,
                          published=True, with_file=True)
        with conn:
            conn.executemany(
                "UPDATE episodes SET article_title=NULL,article_url=NULL,"
                " rev_id=NULL,rev_ts=NULL,rev_url=NULL,published_at=?,updated_at=?"
                " WHERE pageid=?",
                [(recent_pub, retry_ready, 501),
                 (recent_pub, retry_ready, 502),
                 (recent_pub, retry_ready, 503),
                 (old_pub, retry_ready, 504),
                 (recent_pub, retry_fresh, 505)])

        before = {}
        for pid in (501, 502):
            row = conn.execute(
                "SELECT mp3_file,mp3_bytes,published_at FROM episodes WHERE pageid=?",
                (pid,)).fetchone()
            path = os.path.join(cfg.audio_dir, row["mp3_file"])
            before[pid] = (row["mp3_file"], row["mp3_bytes"],
                           row["published_at"], open(path, "rb").read())

        calls = []
        original_refresh = globals()["refresh_article_for_publish"]

        def fake_refresh(cfg_arg, session, conn_arg, pageid, **kwargs):
            calls.append(pageid)
            with conn_arg:
                if pageid == 501:
                    conn_arg.execute(
                        "UPDATE episodes SET article_title=?,article_url=?,rev_id=?,"
                        " rev_url=?,updated_at=? WHERE pageid=?",
                        ("Repaired Article", "https://en.wikipedia.org/wiki/Repaired_Article",
                         123456, "https://en.wikipedia.org/w/index.php?oldid=123456",
                         iso(utcnow()), pageid))
                else:
                    conn_arg.execute(
                        "UPDATE episodes SET updated_at=? WHERE pageid=?",
                        (iso(utcnow()), pageid))
            return conn_arg.execute(
                "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()

        globals()["refresh_article_for_publish"] = fake_refresh
        try:
            stats = repair_recent_published(cfg, object(), conn)
            ensure(calls == [501, 502],
                   "repair queue is oldest-first and bounded to two")
            ensure(stats == {"checked": 2, "completed": 1,
                             "unresolved": 1, "failed": 0},
                   "repair queue reports completed and unresolved attempts")
            calls.clear()
            repair_recent_published(cfg, object(), conn)
            ensure(calls == [503],
                   "daily throttle skips the just-attempted unresolved row")
        finally:
            globals()["refresh_article_for_publish"] = original_refresh

        for pid in (501, 502):
            row = conn.execute(
                "SELECT mp3_file,mp3_bytes,published_at FROM episodes WHERE pageid=?",
                (pid,)).fetchone()
            path = os.path.join(cfg.audio_dir, row["mp3_file"])
            after = (row["mp3_file"], row["mp3_bytes"],
                     row["published_at"], open(path, "rb").read())
            ensure(after == before[pid],
                   "late repair leaves public MP3 and publication identity unchanged")
        ensure(conn.execute(
            "SELECT article_title FROM episodes WHERE pageid=504").fetchone()[0] is None,
            "episodes outside the 30-day window are ignored")
        ensure(conn.execute(
            "SELECT article_title FROM episodes WHERE pageid=505").fetchone()[0] is None,
            "recently attempted episodes are throttled")

    cfg_holder: Dict[str, Any] = {}

    def t_db_and_drip():
        cfg = _selftest_config(tmp)
        cfg.ensure_dirs()
        cfg_holder["cfg"] = cfg
        conn = db_connect(cfg)
        cfg_holder["conn"] = conn
        for i, (title, rank) in enumerate(zip(
                ("Archive Alpha", "Archive Bravo", "Archive Charlie", "Archive Delta"),
                (0.4, 0.1, 0.9, 0.2)), start=1):
            _fake_episode(conn, cfg, i, title, published=False,
                          with_file=False, rank=rank)
        _fake_episode(conn, cfg, 99, "Fresh Upload", published=False,
                      with_file=False, is_new=1)
        with conn:
            conn.execute(
                "UPDATE episodes SET artist=? WHERE pageid=1",
                ("M4th5 at English Wikipedia",))
        ensure(normalize_stored_reader_credits(conn) == 1
               and conn.execute(
                   "SELECT artist FROM episodes WHERE pageid=1"
               ).fetchone()[0] == "M4th5",
               "stored legacy reader credits are repaired")
        ensure(pick_new_uploads(cfg, conn) == [99], "new upload selected first")
        ensure(pick_archive_candidates(cfg, conn, 2) == [2, 4],
               "drip follows stable random rank")

        done, unavailable = apply_inventory_pages(conn, [{
            "pageid": 1, "videoinfo": [{"duration": 321.5, "size": 4567,
                "url": "https://upload.wikimedia.org/test.ogg",
                "descriptionurl": "https://commons.wikimedia.org/wiki/File:Test.ogg",
                "mime": "application/ogg"}]}])
        ensure((done, unavailable) == (1, 0), "inventory result counted")
        inv = conn.execute("SELECT source_duration_s,byte_size FROM episodes"
                           " WHERE pageid=1").fetchone()
        ensure(inv["source_duration_s"] == 321.5 and inv["byte_size"] == 4567,
               "inventory facts persisted")

        with conn:
            for pid, duration in ((2, 300.0), (4, 1140.0),
                                  (1, 900.0), (3, 600.0)):
                conn.execute(
                    "UPDATE episodes SET status=?,duration_s=?,content_review=?"
                    " WHERE pageid=?",
                    (ST_PREPARED, duration, REVIEW_AUTO_CLEAN, pid))
        rows = prepared_archive_rows(cfg, conn)
        chosen = choose_duration_batch(rows, 1800, 1, 12)
        ensure([row["pageid"] for row in chosen] == [2, 4, 1],
               "sequential batch stops after crossing the runtime target")
        with conn:
            conn.execute("UPDATE episodes SET duration_s=2400 WHERE pageid=2")
        chosen = choose_duration_batch(prepared_archive_rows(cfg, conn), 1800, 1, 12)
        ensure([row["pageid"] for row in chosen] == [2],
               "one long first episode satisfies the target")

        with conn:
            conn.execute("UPDATE episodes SET status=?,duration_s=?,published_at=?"
                         " WHERE pageid=2", (ST_PUBLISHED, 600.0, iso(utcnow())))
        ensure(archive_published_today(cfg, conn) == 1,
               "today's archive publishes counted")
        ensure(published_today_metrics(cfg, conn) == (1, 600.0),
               "accounting-timezone duration metrics")
        with conn:  # pageid 2 has no mp3 file; put it back so later tests are clean
            conn.execute("UPDATE episodes SET status=?, published_at=NULL"
                         " WHERE pageid=2", (ST_DISCOVERED,))
        _fake_episode(conn, cfg, 98, "Stored_Title_(example)",
                      published=False, with_file=False)
        ensure(normalize_stored_episode_titles(conn) == 1, "one legacy title migrated")
        migrated = conn.execute(
            "SELECT episode_title FROM episodes WHERE pageid=98").fetchone()[0]
        ensure(migrated == "Stored Title (example)",
               "database migration stores the human-readable title")
        with conn:
            conn.execute("DELETE FROM episodes WHERE pageid=98")

    def t_runtime_credit_ledger():
        ledger_tmp = os.path.join(tmp, "runtime-ledger")
        os.makedirs(ledger_tmp, exist_ok=True)
        cfg = _selftest_config(ledger_tmp)
        cfg.ensure_dirs()
        conn = db_connect(cfg)
        today = accounting_day(cfg)
        with conn:
            _write_runtime_credit(conn, 0.0, today - timedelta(days=1))
        for pid in (801, 802):
            _fake_episode(conn, cfg, pid, "Immediate %d" % pid,
                          published=False, with_file=False, is_new=1)
            with conn:
                conn.execute("UPDATE episodes SET duration_s=? WHERE pageid=?",
                             (45 * 60.0, pid))
        _fake_episode(conn, cfg, 803, "Archive waiting",
                      published=False, with_file=False)

        original_process = globals()["process_episode"]
        original_repair = globals()["repair_recent_published"]

        def fake_process(cfg_arg, session, conn_arg, pageid):
            row = conn_arg.execute(
                "SELECT duration_s FROM episodes WHERE pageid=?", (pageid,)
            ).fetchone()
            now = iso(utcnow())
            with conn_arg:
                conn_arg.execute(
                    "UPDATE episodes SET status=?,published_at=?,updated_at=?"
                    " WHERE pageid=?",
                    (ST_PUBLISHED, now, now, pageid))
                credit_published_runtime(conn_arg, float(row["duration_s"]))
            return True

        def no_repairs(cfg_arg, session, conn_arg):
            return {"checked": 0, "completed": 0,
                    "unresolved": 0, "failed": 0}

        globals()["process_episode"] = fake_process
        globals()["repair_recent_published"] = no_repairs
        try:
            stats = select_and_publish(cfg, object(), conn)
        finally:
            globals()["process_episode"] = original_process
            globals()["repair_recent_published"] = original_repair

        state = runtime_credit_state(conn)
        ensure(stats["new_published"] == 2,
               "every immediate upload publishes before archive selection")
        ensure(stats["archive_published"] == 0,
               "immediate runtime credit pauses the archive")
        ensure(state is not None and state[0] == 60 * 60.0
               and state[1] == today,
               "two 45-minute uploads leave two days of runtime credit")
        ensure(conn.execute(
            "SELECT status FROM episodes WHERE pageid=803").fetchone()[0]
            == ST_DISCOVERED, "archive episode remains queued while credit exists")

        noon = datetime(today.year, today.month, today.day, 12,
                        tzinfo=cfg.accounting_timezone)
        ensure(runtime_credit_for_archive_run(
            cfg, conn, noon + timedelta(days=1)) == 30 * 60.0,
            "first waiting day spends half the credit")
        ensure(runtime_credit_for_archive_run(
            cfg, conn, noon + timedelta(days=2)) == 0.0,
            "second waiting day spends the remaining credit")
        ensure(runtime_credit_for_archive_run(
            cfg, conn, noon + timedelta(days=3)) == -30 * 60.0,
            "archive becomes due on the third following day")
        ensure(runtime_credit_for_archive_run(
            cfg, conn, noon + timedelta(days=3)) == -30 * 60.0,
            "repeated same-day runs do not double-charge the target")

        migration_tmp = os.path.join(tmp, "runtime-ledger-migration")
        os.makedirs(migration_tmp, exist_ok=True)
        migration_cfg = _selftest_config(migration_tmp)
        migration_cfg.ensure_dirs()
        migration_conn = db_connect(migration_cfg)
        for pid in (811, 812):
            _fake_episode(migration_conn, migration_cfg, pid,
                          "Existing %d" % pid, published=True, with_file=False,
                          is_new=1)
            with migration_conn:
                migration_conn.execute(
                    "UPDATE episodes SET duration_s=? WHERE pageid=?",
                    (45 * 60.0, pid))
        ensure(runtime_credit_for_archive_run(
            migration_cfg, migration_conn) == 60 * 60.0,
            "first run initializes credit from existing feed history")

    def t_content_review_gate():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        for pid, title in ((701, "A Plain Article"),
                           (702, "A Category Signal"),
                           (703, "Fuck: A Book Title"),
                           (706, "Introduction Signal")):
            _fake_episode(conn, cfg, pid, title, published=False,
                          with_file=False, rank=0.95 + pid / 100000.0)
            with conn:
                conn.execute(
                    "UPDATE episodes SET status=?,duration_s=600,article_title=?,"
                    " article_url=? WHERE pageid=?",
                    (ST_PREPARED, title,
                     "https://en.wikipedia.org/wiki/" + quote(title.replace(" ", "_")),
                     pid))
        _fake_episode(conn, cfg, 704, "Delayed Link", published=False,
                      with_file=False, is_new=1)
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,duration_s=600,content_review=?,"
                " content_flags_json=?,reviewed_at=? WHERE pageid=704",
                (ST_REVIEW, REVIEW_PENDING, json.dumps([FLAG_NO_ARTICLE]),
                 iso(utcnow() - timedelta(hours=3))))

        original_association = globals()["refresh_article_association_for_publish"]
        original_metadata = globals()["fetch_article_screen_metadata"]

        def fake_association(cfg_arg, session, conn_arg, pageid):
            if pageid == 704:
                with conn_arg:
                    conn_arg.execute(
                        "UPDATE episodes SET article_title=?,article_url=?"
                        " WHERE pageid=704",
                        ("Delayed Link", "https://en.wikipedia.org/wiki/Delayed_Link"))
            return conn_arg.execute(
                "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()

        def fake_metadata(cfg_arg, session, article):
            categories = (["Category:Human sexuality"]
                          if article == "A Category Signal"
                          else ["Category:Physics"])
            intro = ("This introduction contains fuck."
                     if article == "Introduction Signal"
                     else "An ordinary introduction.")
            return categories, intro, "B"

        globals()["refresh_article_association_for_publish"] = fake_association
        globals()["fetch_article_screen_metadata"] = fake_metadata
        try:
            clean = screen_episode_content(cfg, object(), conn, 701)
            with conn:
                conn.execute(
                    "UPDATE episodes SET content_scanned_at=NULL WHERE pageid=701")
            stale_clean = screen_episode_content(cfg, object(), conn, 701)
            category_hold = screen_episode_content(cfg, object(), conn, 702)
            title_hold = screen_episode_content(cfg, object(), conn, 703)
            intro_hold = screen_episode_content(cfg, object(), conn, 706)
            repaired = recheck_missing_article_reviews(cfg, object(), conn)
        finally:
            globals()["refresh_article_association_for_publish"] = original_association
            globals()["fetch_article_screen_metadata"] = original_metadata
        ensure(clean["content_review"] == REVIEW_AUTO_CLEAN
               and clean["status"] == ST_PREPARED,
               "ordinary categories remain eligible")
        ensure(stale_clean["content_scanned_at"],
               "legacy auto-clean decisions receive the expanded screen")
        ensure(category_hold["status"] == ST_REVIEW
               and "Human sexuality" in category_hold["content_flags_json"],
               "category signals pause instead of auto-classifying")
        ensure(title_hold["status"] == ST_REVIEW
               and "Title term: fuck" in title_hold["content_flags_json"],
               "title signals catch mature items outside a special category")
        ensure(intro_hold["status"] == ST_REVIEW
               and "Article introduction: fuck*" in
               (intro_hold["content_flags_json"] or ""),
               "article introduction text participates in screening")
        ensure(content_term_matches("The Year of the Sex Olympics", "sex")
               and not content_term_matches("Sussex", "sex"),
               "whole-word title terms avoid substring false positives")
        released = conn.execute(
            "SELECT status,content_review FROM episodes WHERE pageid=704").fetchone()
        ensure(repaired["released_new"] == [704]
               and released["status"] == ST_PREPARED
               and released["content_review"] == REVIEW_AUTO_CLEAN
               and 704 in pick_new_uploads(cfg, conn),
               "linkage-only holds self-release and new uploads become publishable")
        ready_ids = [row["pageid"] for row in prepared_archive_rows(cfg, conn)]
        ensure(701 in ready_ids and 702 not in ready_ids and 703 not in ready_ids
               and 706 not in ready_ids,
               "held episodes are absent from the daily selection pool")

    def t_pronunciation_review():
        from unittest.mock import patch
        root = os.path.join(tmp, "pronunciation-review")
        os.makedirs(root)
        cfg = _selftest_config(root)
        cfg.ensure_dirs()
        conn = db_connect(cfg)
        try:
            for pid, name, seconds, description in (
                (204070916, "En-us-Avril Lavigne", 1.9,
                 'English: Pronunciation of "Avril Lavigne" in American English'),
                (10504070, "Avril Lavigne Wikipedia Article Read By Jules Ismail",
                 1687.3, "Audio Recording of the Wikipedia article on Avril Lavigne"),
                (301, "En-Pronunciation of GIF-article", 1070.8,
                 "Spoken version of the article Pronunciation of GIF"),
                (302, "South African Motto Pronunciation", 3.7, None),
                (303, "En-zw-Glenres", 2.0, None),
                (304, "Ordinary short reading", 8.0, None),
                (305, "Unmarked file", 12.0, "Pronunciation of a name"),
                (306, "Short article", 10.0, None),
                (307, "En-audio template-Wikipedia 03 cc-by-sa", 23, None),
            ):
                _fake_episode(conn, cfg, pid, name, False, False, is_new=1)
                with conn:
                    conn.execute(
                        "UPDATE episodes SET status=?,duration_s=?,mp3_file=?,"
                        " commons_description=?,article_title=?,content_review=?"
                        " WHERE pageid=?",
                        (ST_PREPARED, seconds, "%d.mp3" % pid, description,
                         "Avril Lavigne" if pid > 1000 else name, REVIEW_AUTO_CLEAN, pid))

            def current(cfg, session, conn, pageid):
                return conn.execute(
                    "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()

            with patch.dict(globals(), {
                    "refresh_article_association_for_publish": current,
                    "fetch_article_screen_metadata": lambda *a: ([], "Article.", "B")}):
                cfg.exclude_speech_synthesis = False
                cfg.review_enabled = False
                ensure(not publish_prepared(cfg, None, conn, 204070916),
                       "new pronunciation clip cannot publish")
                cfg.review_enabled = True
                clip = current(cfg, None, conn, 204070916)
                ensure(clip["status"] == ST_EXCLUDED and not clip["published_at"]
                       and "Pronunciation clip" in clip["content_flags_json"]
                       and 204070916 not in pick_new_uploads(cfg, conn),
                       "confirmed clip stays out of the feed and retry queue")
                for pid in (10504070, 301, 302, 303, 304, 305, 306, 307):
                    row = screen_episode_content(cfg, None, conn, pid, force=True)
                    expected = (ST_EXCLUDED if pid in (302, 305, 307) else
                                ST_REVIEW if pid in (303, 304) else ST_PREPARED)
                    ensure(row["status"] == expected, "source review for %d" % pid)
                with conn:
                    conn.execute("UPDATE episodes SET status=?,explicit=1 WHERE pageid=302",
                                 (ST_PUBLISHED,))
                audit = audit_published_content(cfg, None, conn, force=True)
                ensure(audit["needs_review"] == 1
                       and current(cfg, None, conn, 302)["status"] == ST_PUBLISHED,
                       "audit flags even explicit clips without unpublishing")
        finally:
            conn.close()

    def t_deterministic_content_scanner():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        html_text = (
            "<main><p>The body mentions a penis once.</p>"
            "<ol class='references'><li>A source says fuck.</li></ol>"
            "<div class='navbox'>rape rape rape</div></main>")
        reduced = rendered_article_text(html_text)
        ensure("penis" in reduced and "source says" not in reduced
               and "rape rape" not in reduced,
               "recorded-text extraction skips references and navigation")
        hard = scan_text_evidence(cfg, "A quoted fuck appears.", "Test")
        ensure(_flags_from_evidence(cfg, hard),
               "a hard term creates a review flag")
        one_soft = scan_text_evidence(cfg, "The penis is described.", "Test")
        ensure(not _flags_from_evidence(cfg, one_soft),
               "one soft mention does not create a review flag")
        repeated_soft = scan_text_evidence(
            cfg, "The penis is described; penis and penis recur.", "Test")
        ensure(_flags_from_evidence(cfg, repeated_soft),
               "repeated soft evidence reaches the review threshold")
        ensure(content_term_count("Sussex sex sexual", "sex") == 1,
               "text terms preserve whole-word matching")

        _fake_episode(conn, cfg, 705, "Published Audit", published=True,
                      with_file=True)
        with conn:
            conn.execute(
                "UPDATE episodes SET article_title=?,article_url=?,rev_id=?"
                " WHERE pageid=705",
                ("Published Audit",
                 "https://en.wikipedia.org/wiki/Published_Audit", 123))
        before = conn.execute(
            "SELECT status,mp3_file,mp3_bytes,published_at FROM episodes"
            " WHERE pageid=705").fetchone()
        original_association = globals()["refresh_article_association_for_publish"]
        original_evaluate = globals()["evaluate_episode_content"]

        def fake_association(cfg_arg, session, conn_arg, pageid):
            return conn_arg.execute(
                "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()

        def fake_evaluate(cfg_arg, session, conn_arg, row, **kwargs):
            evidence = [_evidence(
                "Recorded article text", "fuck*", "hard", 1,
                "Recorded article text: fuck* (1x)")]
            return {"flags": _flags_from_evidence(cfg_arg, evidence),
                    "evidence": evidence, "categories": [],
                    "summary": row["summary"],
                    "article_class": row["article_class"],
                    "scan_rev_id": row["rev_id"]}

        globals()["refresh_article_association_for_publish"] = fake_association
        globals()["evaluate_episode_content"] = fake_evaluate
        try:
            stats = audit_published_content(cfg, object(), conn)
        finally:
            globals()["refresh_article_association_for_publish"] = original_association
            globals()["evaluate_episode_content"] = original_evaluate
        after = conn.execute(
            "SELECT status,mp3_file,mp3_bytes,published_at,content_audit"
            " FROM episodes WHERE pageid=705").fetchone()
        ensure(stats["needs_review"] == 1
               and after["content_audit"] == AUDIT_NEEDS_REVIEW,
               "published audit records a finding")
        ensure(tuple(before) == tuple(after)[:4],
               "published audit preserves media and publication identity")
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,published_at=NULL WHERE pageid=705",
                (ST_DISCOVERED,))

    def t_transcode_roundtrip():
        cfg = cfg_holder["cfg"]
        tone = os.path.join(tmp, "tone.ogg")
        subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                        "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        "-ac", "1", tone], check=True, timeout=120)
        fname, size, dur = transcode(cfg, 4242, "Tone; `$(echo pwned)` — test",
                                     "Reader", tone, cfg.prepared_audio_dir)
        ensure(os.path.isfile(os.path.join(cfg.prepared_audio_dir, fname)),
               "prepared MP3 written privately")
        ensure(not os.path.exists(os.path.join(cfg.audio_dir, fname)),
               "prepared MP3 is not public")
        ensure(1.5 <= dur <= 3.5, "duration ~2s, got %.2f" % dur)
        ensure(size > 1000, "mp3 non-trivial")
        ensure(re.fullmatch(r"4242-[a-z0-9-]+\.mp3", fname), "hostile title sanitized")
        if HAVE_MUTAGEN:
            tags = ID3(os.path.join(cfg.prepared_audio_dir, fname))
            ensure(str(tags.get("TIT2")) == "Tone; `$(echo pwned)` — test",
                   "prepared MP3 carries its episode title")
            ensure(str(tags.get("TPE1")) == "Reader",
                   "prepared MP3 carries its reader")
            ensure(str(tags.get("TALB")) == cfg.title,
                   "prepared MP3 carries the show title")
            ensure(str(tags.get("TPE2")) == cfg.author,
                   "prepared MP3 carries the project album artist")
            ensure(str(tags.get("TCON")) == "Podcast",
                   "prepared MP3 identifies the genre")
        cfg_holder["tone_mp3"] = os.path.join(cfg.prepared_audio_dir, fname)

    def _dims(path: str) -> Tuple[int, int]:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=60)
        w, h = out.stdout.strip().split(",")
        return int(w), int(h)

    def t_image_ops():
        cfg = cfg_holder["cfg"]
        alpha_png = os.path.join(tmp, "alpha.png")
        subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                        "-y", "-f", "lavfi", "-i",
                        "color=c=red@0.5:s=300x200,format=rgba",
                        "-frames:v", "1", alpha_png], check=True, timeout=120)
        sq = os.path.join(tmp, "sq.jpg")
        make_square_art(cfg, alpha_png, sq, 640)
        ensure(_dims(sq) == (640, 640), "square art letterboxed to size")
        fit = os.path.join(tmp, "fit.jpg")
        make_fit_image(cfg, alpha_png, fit, 800)
        ensure(_dims(fit)[0] == 300, "fit never upscales")
        wide_png = os.path.join(tmp, "wide.png")
        subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                        "-y", "-f", "lavfi", "-i", "color=c=blue:s=1600x400",
                        "-frames:v", "1", wide_png], check=True, timeout=120)
        fit2 = os.path.join(tmp, "fit2.jpg")
        make_fit_image(cfg, wide_png, fit2, 800)
        ensure(_dims(fit2)[0] == 800, "fit downscales to width")

    def t_chapters():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        _fake_episode(conn, cfg, 301, "Charts", published=True, with_file=True,
                      images=3, cls="GA")
        row = conn.execute("SELECT * FROM episodes WHERE pageid=301").fetchone()
        chapters = build_chapter_list(cfg, row)
        ensure(len(chapters) == 3, "one chapter per image")
        starts = [c["start"] for c in chapters]
        ensure(starts[0] == 0 and starts == sorted(starts) and starts[2] < 61,
               "monotonic starts within duration")
        ensure(chapters[0]["title"] == "Cap one", "caption becomes chapter title")
        render_chapters(cfg, conn)
        path = os.path.join(cfg.chapters_dir, "301.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        ensure(data.get("version") == "1.2.0" and len(data["chapters"]) == 3,
               "chapters JSON shape")
        ensure(data["chapters"][0]["img"].startswith(
            "https://example.test/podcast/chapters/img/301-"), "absolute image URLs")

    def t_id3_embed():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        mp3 = cfg_holder.get("tone_mp3")
        require(bool(mp3), "transcode test must run first")
        with conn:
            conn.execute(
                "INSERT INTO episodes (pageid, commons_title, drip_rank, status,"
                " episode_title, artist, images_json, has_art, duration_s,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (4242, "File:Tone.ogg", 0.5, ST_DISCOVERED, "Tone", "New Reader",
                 conn.execute("SELECT images_json FROM episodes WHERE pageid=301"
                              ).fetchone()["images_json"],
                 0, 2.0, iso(utcnow()), iso(utcnow())))
        row = conn.execute("SELECT * FROM episodes WHERE pageid=4242").fetchone()
        embed_id3_chapters(cfg, mp3, row)
        tags = ID3(mp3)
        chaps = tags.getall("CHAP")
        ensure(len(chaps) == 3, "3 CHAP frames embedded, got %d" % len(chaps))
        ensure(len(tags.getall("CTOC")) == 1, "one CTOC frame")
        ensure(tags.get("TALB") is not None
               and str(tags.get("TALB")) == cfg.title,
               "publication refreshes the prepared MP3 album title")
        ensure(str(tags.get("TIT2")) == "Tone",
               "publication refreshes the prepared MP3 episode title")
        ensure(str(tags.get("TPE1")) == "New Reader",
               "publication refreshes the prepared MP3 reader")
        ensure(str(tags.get("TPE2")) == cfg.author,
               "publication writes the project album artist")
        ensure(str(tags.get("TCON")) == "Podcast",
               "publication identifies the MP3 genre")
        ensure(any(f.FrameID == "APIC" for f in chaps[0].sub_frames.values()),
               "chapter carries an image")

    def t_render_outputs():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        dates = dict(recorded_date="2005", recorded_date_precision=9,
                     first_upload_ts="2007-09-14T05:30:00Z",
                     upload_ts="2026-11-29T10:00:00Z", cm_timestamp=None)
        ensure(recorded_when(cfg, dates) == "2005",
               "omit later Commons transfers for older recordings")
        dates.update(recorded_date="2007")
        ensure(recorded_when(cfg, dates) == "2007 · uploaded to Commons September 13, 2007",
               "prefer first upload and use local daylight time")
        dates.update(recorded_date="2026", first_upload_ts=None, upload_ts="2027-01-01T06:30:00Z")
        ensure(recorded_when(cfg, dates) == "2026 · uploaded to Commons December 31, 2026",
               "compare years after converting to local time")
        dates.update(recorded_date="2005", upload_ts="2005-12-14T06:30:00Z")
        ensure(recorded_when(cfg, dates) == "2005 · uploaded to Commons December 13, 2005",
               "use upload timestamp in local standard time")
        for missing in (None, "bad"):
            dates.update(upload_ts=missing, cm_timestamp="2026-12-14T06:30:00Z")
            ensure(recorded_when(cfg, dates) == "2005",
                   "never present a category date as the upload date")
        dates.update(upload_ts="2026-11-29T10:00:00Z",
                     recorded_date="2005-01", recorded_date_precision=10)
        ensure(recorded_when(cfg, dates) == "January 2005", "keep month precision")
        dates.update(recorded_date="2005-01-02", recorded_date_precision=11)
        ensure(recorded_when(cfg, dates) == "January 2, 2005", "keep exact dates")
        _fake_episode(conn, cfg, 201, "<script>alert(1)</script> Injection",
                      published=True, with_file=True, summary="Sum & <b>mary</b>.")
        _fake_episode(conn, cfg, 202, "Ghost Episode", published=True,
                      with_file=False)  # published row w/o file must be excluded
        _fake_episode(conn, cfg, 203, "Explicit Example", published=True,
                      with_file=True, images=2, explicit=1)
        for pid, title in (
                (901, "Test Series-pt1"),
                (902, "Test Series-pt2"),
                (903, "Test Series-pt3")):
            _fake_episode(conn, cfg, pid, title, published=True, with_file=True)
        _fake_episode(conn, cfg, 904, "Test Series-pt4",
                      published=False, with_file=False)
        for pid in range(800, 826):
            _fake_episode(conn, cfg, pid, "Older Episode %d" % pid,
                          published=True, with_file=True)
        with conn:
            conn.execute(
                "UPDATE episodes SET recorded_date='2026',recorded_date_precision=9,"
                " first_upload_ts='2026-12-13T02:45:00Z',"
                " desc_url=?,license_url=? WHERE pageid=201",
                ("https://commons.wikimedia.org/wiki/File:Test.ogg",
                 "https://creativecommons.org/licenses/by-sa/4.0/"))
            conn.execute(
                "UPDATE episodes SET published_at='2000-01-01T00:00:00+00:00'"
                " WHERE pageid BETWEEN 800 AND 825")
            conn.execute(
                "UPDATE episodes SET article_title='Test Series'"
                " WHERE pageid BETWEEN 901 AND 904")
            conn.execute(
                "UPDATE episodes SET status=?,duration_s=61,"
                " content_review=? WHERE pageid=904",
                (ST_PREPARED, REVIEW_AUTO_CLEAN))
        ensure(normalize_multipart_episode_titles(conn) == 4,
               "render fixture receives stable multipart labels")
        render_chapters(cfg, conn)
        feed_path = render_feed(cfg, conn)
        tree = ET.parse(feed_path)
        chan = tree.getroot().find("channel")
        ensure(chan is not None and chan.findtext("title") == "Selftest Show",
               "channel title present")
        ensure(chan.findtext("{%s}author" % ITUNES_NS) == "a",
               "channel uses the configured public byline")
        owner = chan.find("{%s}owner" % ITUNES_NS)
        ensure(owner is not None
               and owner.findtext("{%s}name" % ITUNES_NS) == "a"
               and owner.findtext("{%s}email" % ITUNES_NS)
               == "verify@example.test",
               "optional public owner block exposes the verification mailbox")
        items = chan.findall("item")
        titles = [i.findtext("title") for i in items]
        ensure(all(t != "Ghost Episode" for t in titles),
               "fileless published row excluded from feed")
        inj = [i for i in items if "Injection" in (i.findtext("title") or "")]
        ensure(len(inj) == 1, "injection episode present exactly once")
        year_label = "2026 · uploaded to Commons December 12, 2026"
        ensure("Recorded " + year_label in (inj[0].findtext("description") or ""),
               "feed distinguishes recording year and local upload day")
        enc = inj[0].find("enclosure")
        ensure(enc is not None and enc.get("type") == "audio/mpeg"
               and enc.get("url", "").startswith("https://example.test/podcast/audio/")
               and int(enc.get("length", "0")) > 0, "enclosure well-formed")
        ensure(inj[0].findtext("{%s}duration" % ITUNES_NS) == "0:01:01",
               "itunes:duration formatted")
        ensure(inj[0].findtext("{%s}author" % ITUNES_NS) == "Reader",
               "episode retains its credited reader")
        ensure(inj[0].findtext("{%s}explicit" % ITUNES_NS) == "false",
               "clean episode carries an item-level clean rating")
        ensure(inj[0].findtext("link") ==
               "https://example.test/podcast/episodes/201/",
               "feed item links to the stable episode page")
        description = inj[0].findtext("description") or ""
        ensure("Original recording: https://commons.wikimedia.org/" in description
               and "License: CC BY-SA 4.0" in description,
               "episode retains Commons source and license attribution")
        charts = [i for i in items if i.findtext("title") == "Charts"]
        ensure(len(charts) == 1, "image episode present")
        art = charts[0].find("{%s}image" % ITUNES_NS)
        ensure(art is not None and art.get("href", "").endswith("/art/episodes/301.jpg"),
               "per-episode itunes:image")
        chel = charts[0].find("{%s}chapters" % PODCAST_NS)
        ensure(chel is not None and chel.get("type") == "application/json+chapters",
               "podcast:chapters element")
        explicit_item = [i for i in items if i.findtext("title") == "Explicit Example"]
        ensure(len(explicit_item) == 1
               and explicit_item[0].findtext("{%s}explicit" % ITUNES_NS) == "true",
               "explicit episode carries an item-level explicit rating")
        ensure(explicit_item[0].find("{%s}image" % ITUNES_NS) is None
               and explicit_item[0].find("{%s}chapters" % PODCAST_NS) is None,
               "explicit episode uses neutral show artwork and no image chapters")
        raw = open(feed_path, "rb").read().decode("utf-8")
        ensure("<script>" not in raw, "feed XML escaped by construction")
        render_site(cfg, conn)
        idx = open(os.path.join(cfg.web_dir, "index.html"), encoding="utf-8").read()
        ensure("recorded " + year_label in idx,
               "website distinguishes recording year and local upload day")
        ensure("/favicon.ico" in idx and "/art/favicon-32.png" in idx
               and "/art/apple-touch-icon.png" in idx,
               "all generated pages advertise the favicon family")
        ensure("&lt;script&gt;" in idx and "<script>alert" not in idx,
               "HTML output escapes hostile titles")
        ensure("preload=\"none\"" in idx, "audio never preloads (bandwidth)")
        ensure("data-chapters=\"" in idx and "&quot;t&quot;" in idx,
               "slideshow data attribute escaped")
        ensure("class=\"vote\"" in idx and "class=\"cmts\"" in idx,
               "social widgets rendered")
        ensure("data-api=\"https://example.test/podcast/api\"" in idx,
               "absolute API base works from nested pages")
        ensure("Curated &amp; maintained by Test Person." in idx,
               "maintainer credit rendered and escaped")
        ensure("Recording on Commons" in idx and "CC BY-SA 4.0" in idx,
               "site retains Commons source and license links")
        ensure("EXPLICIT" in idx, "site labels explicit episodes")
        ensure(idx.count("<article class=\"ep\"") == 25,
               "first listing page is capped at 25 episodes")
        ensure("Page 1 of 2" in idx and
               "https://example.test/podcast/page/2/" in idx,
               "first listing page links to numbered pagination")
        page_two_path = os.path.join(cfg.web_dir, "page", "2", "index.html")
        ensure(os.path.isfile(page_two_path), "second listing page generated")
        page_two = open(page_two_path, encoding="utf-8").read()
        ensure(page_two.count("<article class=\"ep\"") == 12
               and "Page 2 of 2" in page_two
               and "https://example.test/podcast/" in page_two,
               "second listing page contains the remaining episodes and navigation")
        episode_path = os.path.join(
            cfg.web_dir, "episodes", "201", "index.html")
        ensure(os.path.isfile(episode_path), "stable episode page generated")
        episode_page = open(episode_path, encoding="utf-8").read()
        ensure("rel=\"canonical\" href=\"https://example.test/podcast/episodes/201/\""
               in episode_page and "id=\"episode-201\"" in episode_page,
               "episode page carries its canonical URL and anchor")
        ensure("Recording on Commons" in episode_page
               and "class=\"vote\"" in episode_page
               and "preload=\"none\"" in episode_page,
               "episode page retains sources, social controls, and lazy audio")
        series_page = open(
            os.path.join(cfg.web_dir, "episodes", "902", "index.html"),
            encoding="utf-8").read()
        ensure("aria-label=\"Navigate parts of Test Series\"" in series_page
               and "Part 2 of 4" in series_page
               and "aria-current=\"page\">Part 2</span>" in series_page,
               "multipart page identifies its series and current part")
        ensure("href=\"https://example.test/podcast/episodes/901/\">Part 1</a>"
               in series_page
               and "href=\"https://example.test/podcast/episodes/903/\">Part 3</a>"
               in series_page,
               "multipart page links every published sibling")
        ensure("class=\"pending\" title=\"Not yet released\">Part 4"
               in series_page
               and "episodes/904/" not in series_page,
               "multipart page labels an unreleased sibling without a broken link")
        for pid in (901, 903):
            sibling_page = open(
                os.path.join(cfg.web_dir, "episodes", str(pid), "index.html"),
                encoding="utf-8").read()
            ensure("href=\"https://example.test/podcast/episodes/902/\">Part 2</a>"
                   in sibling_page,
                   "published siblings link back to the middle part")
        arch = open(os.path.join(cfg.web_dir, "archive.html"), encoding="utf-8").read()
        ensure("Curated &amp; maintained by Test Person." in arch,
               "maintainer credit rendered in archive footer")
        for marker in ("id=\"results\"", "id=\"sort\"", "id=\"readers\"",
                       "id=\"q\"", "value=\"FA\""):
            ensure(marker in arch, "archive control present: " + marker)
        ensure("a.href=e.url||e.article||e.mp3" in arch
               and '(e.t+" "+e.rd)' in arch,
               "archive search keeps its filters and uses episode permalinks")
        eps = json.loads(open(os.path.join(cfg.web_dir, "episodes.json"),
                              encoding="utf-8").read())
        by_id = {ep["id"]: ep for ep in eps}
        ensure(201 in by_id and 301 in by_id and 202 not in by_id,
               "episodes.json mirrors the on-disk invariant")
        ensure(by_id[301]["cls"] == "GA" and by_id[301]["ni"] == 3
               and by_id[301]["img"].startswith("chapters/img/301-"),
               "episodes.json carries rating and imagery")
        ensure(by_id[203]["explicit"] == 1 and by_id[203]["ni"] == 0,
               "episodes.json exposes the rating while suppressing imagery")
        ensure(by_id[201]["url"] == "episodes/201/",
               "episodes.json exposes a stable result URL")
        for key in ("id", "t", "rd", "cls", "dur", "rec", "pub", "mp3",
                    "url", "explicit", "sum"):
            ensure(key in by_id[201], "episodes.json key " + key)

    def t_rebuild_deterministic():
        cfg = cfg_holder["cfg"]
        conn = cfg_holder["conn"]
        p = os.path.join(cfg.web_dir, "feed.xml")
        cj = os.path.join(cfg.chapters_dir, "301.json")
        idx = os.path.join(cfg.web_dir, "index.html")
        ep = os.path.join(cfg.web_dir, "episodes", "201", "index.html")
        render_chapters(cfg, conn)
        render_feed(cfg, conn)
        render_site(cfg, conn)
        first = (open(p, "rb").read(), open(cj, "rb").read(),
                 open(idx, "rb").read(), open(ep, "rb").read())
        render_chapters(cfg, conn)
        render_feed(cfg, conn)
        render_site(cfg, conn)
        second = (open(p, "rb").read(), open(cj, "rb").read(),
                  open(idx, "rb").read(), open(ep, "rb").read())
        ensure(second == first,
               "feed, chapters, listings, and episode pages are deterministic")

    def t_multipart_ordering():
        series_tmp = os.path.join(tmp, "multipart-ordering")
        os.makedirs(series_tmp, exist_ok=True)
        cfg = _selftest_config(series_tmp)
        cfg.ensure_dirs()
        conn = db_connect(cfg)
        for pid, title, rank in (
                (201, "Jcaesar-pt1", 0.80),
                (202, "Jcaesar-pt2", 0.01),
                (203, "Jcaesar-pt3", 0.90),
                (204, "Unrelated", 0.02),
                (205, "Angry Birds", 0.70),
                (206, "Angry Birds 2of2-article", 0.50)):
            _fake_episode(conn, cfg, pid, title, published=False,
                          with_file=False, rank=rank)
        ensure(pick_archive_candidates(cfg, conn, 6)
               == [201, 202, 203, 204, 205, 206],
               "multipart groups occupy their earliest random slot in part order")
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,duration_s=?,content_review=?",
                (ST_PREPARED, 300.0, REVIEW_AUTO_CLEAN))
        rows = prepared_archive_rows(cfg, conn)
        ensure([row["pageid"] for row in rows]
               == [201, 202, 203, 204, 205, 206],
               "prepared multipart rows use the same stable ordering")
        info = multipart_series_info(conn.execute(
            "SELECT pageid,commons_title,article_title,drip_rank,first_upload_ts"
            " FROM episodes").fetchall())
        ensure(info[201]["part"] == "1" and info[203]["total"] == 3,
               "pt filenames expose useful part labels")
        ensure(info[205]["part"] == "1" and info[206]["part"] == "2",
               "an unnumbered first file joins a numbered continuation")
        with conn:
            conn.execute(
                "UPDATE episodes SET article_title='Julius Caesar'"
                " WHERE pageid BETWEEN 201 AND 203")
            conn.execute(
                "UPDATE episodes SET article_title='Angry Birds'"
                " WHERE pageid=205")
            conn.execute(
                "UPDATE episodes SET article_title='Wrong Backlink'"
                " WHERE pageid=206")
        ensure(normalize_multipart_episode_titles(conn) == 5,
               "existing multipart titles are normalized")
        ensure(conn.execute(
            "SELECT episode_title FROM episodes WHERE pageid=202"
        ).fetchone()[0] == "Julius Caesar (Part 2 of 3)",
            "multipart titles expose the part and total")
        ensure(choose_episode_title(
            conn, 203, "Julius Caesar", "File:Jcaesar-pt3.ogg")
            == "Julius Caesar (Part 3 of 3)",
            "new multipart titles use the same display convention")
        ensure(conn.execute(
            "SELECT episode_title FROM episodes WHERE pageid=206"
        ).fetchone()[0] == "Angry Birds (Part 2 of 2)",
            "the earliest part breaks a tied conflicting article backlink")
        ensure(canonical_multipart_article(
            conn, 206, "Wrong Backlink", "File:Angry Birds 2of2-article.ogg")
            == ("Angry Birds", True),
            "multipart consensus corrects a misleading article backlink")
        ensure(multipart_marker("File:Narration - Bukkake v2.ogg") is None,
               "version numbers do not form multipart series")
        ensure(multipart_marker("File:Lamellibrachia2.ogg") is None,
               "reviewed remasters do not form multipart series")
        with conn:
            for pid, duration in ((201, 100.0), (202, 1000.0),
                                  (203, 500.0), (204, 500.0)):
                conn.execute("UPDATE episodes SET duration_s=? WHERE pageid=?",
                             (duration, pid))
        rows = prepared_archive_rows(cfg, conn)
        chosen = choose_duration_batch(
            rows, 600, 1, 12, multipart_batch_dependencies(conn, rows))
        ensure([row["pageid"] for row in chosen] == [201, 202],
               "sequential selection keeps the next multipart part contiguous")
        with conn:
            conn.execute("UPDATE episodes SET content_review='' WHERE pageid=201")
        ready = prepared_archive_rows(cfg, conn)
        ensure([row["pageid"] for row in ready]
               == [204, 205, 206],
               "a screened continuation waits for its unscreened first part")
        preview = prepared_archive_preview_rows(cfg, conn)
        ensure([row["pageid"] for row in preview]
               == [201, 202, 203, 204, 205, 206],
               "the queue preview still leads with the unscreened first part")
        with conn:
            conn.execute("UPDATE episodes SET status=? WHERE pageid=201",
                         (ST_REVIEW,))
        preview = prepared_archive_preview_rows(cfg, conn)
        ensure([row["pageid"] for row in preview]
               == [204, 205, 206],
               "a held first part also holds its continuations")
        _fake_episode(conn, cfg, 207, "First reading", published=False,
                      with_file=False, rank=0.95)
        _fake_episode(conn, cfg, 208, "Second reading", published=False,
                      with_file=False, rank=0.96)
        with conn:
            conn.execute(
                "UPDATE episodes SET article_title='Shared Article',"
                " episode_title='Shared Article' WHERE pageid=207")
            conn.execute(
                "UPDATE episodes SET article_title='Shared Article',"
                " episode_title='Shared Article (Second reading)'"
                " WHERE pageid=208")
        ensure(choose_episode_title(
            conn, 208, "Shared Article", "File:Second reading.ogg")
            == "Shared Article",
            "duplicate article recordings may share a canonical title")
        ensure(normalize_canonical_episode_titles(conn) == 1
               and conn.execute(
                   "SELECT episode_title FROM episodes WHERE pageid=208"
               ).fetchone()[0] == "Shared Article",
               "legacy filename collision suffixes are removed")
        conn.close()

    def t_center_out_archive_ordering():
        order_tmp = os.path.join(tmp, "center-out-ordering")
        os.makedirs(order_tmp, exist_ok=True)
        cfg = _selftest_config(order_tmp)
        cfg.ensure_dirs()
        conn = db_connect(cfg)
        episodes = (
            (401, "Center left near", 890.0, False),
            (402, "Center right near", 910.0, False),
            (403, "Center left far", 600.0, False),
            (404, "Center right far", 1200.0, False),
            (405, "Combined work-pt1", 400.0, False),
            (406, "Combined work-pt2", 450.0, False),
            (407, "Ongoing work-pt1", 300.0, True),
            (408, "Ongoing work-pt2", 400.0, False),
        )
        for pid, title, duration, published in episodes:
            _fake_episode(
                conn, cfg, pid, title, published=published,
                with_file=False, rank=float(pid))
            if not published:
                with conn:
                    conn.execute(
                        "UPDATE episodes SET status=?,duration_s=?,"
                        " source_duration_s=?,content_review=? WHERE pageid=?",
                        (ST_PREPARED, duration, duration,
                         REVIEW_AUTO_CLEAN, pid))
            else:
                with conn:
                    conn.execute(
                        "UPDATE episodes SET duration_s=?,source_duration_s=?"
                        " WHERE pageid=?", (duration, duration, pid))
        ensure(assign_center_out_archive_order(conn, 900) == 7,
               "center-out migration ranks every remaining archive recording")
        rows = prepared_archive_rows(cfg, conn)
        ensure([row["pageid"] for row in rows] ==
               [408, 401, 402, 405, 406, 404, 403],
               "ongoing series leads, then works alternate left/right"
               " with multipart members contiguous")
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,published_at=? WHERE pageid=?",
                (ST_PUBLISHED, iso(utcnow()), 408))
        rows = prepared_archive_rows(cfg, conn)
        chosen = choose_duration_batch(
            rows, 1800, 1, 12, multipart_batch_dependencies(conn, rows))
        ensure([row["pageid"] for row in chosen] == [401, 402],
               "nearest below/above pair crosses the daily runtime target")
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,published_at=? WHERE pageid=?",
                (ST_PUBLISHED, iso(utcnow()), 401))
        ensure(prepared_archive_rows(cfg, conn)[0]["pageid"] == 402,
               "the next day resumes on the right instead of resetting left")
        conn.close()

    def t_archive_duration_review():
        duration_tmp = os.path.join(tmp, "archive-duration-review")
        os.makedirs(duration_tmp, exist_ok=True)
        cfg = _selftest_config(duration_tmp)
        cfg.ensure_dirs()
        conn = db_connect(cfg)
        episodes = (
            (301, "Short standalone", 80.0, 0),
            (302, "At threshold", 90.0, 0),
            (303, "New short upload", 30.0, 1),
            (304, "Combined work-pt1", 40.0, 0),
            (305, "Combined work-pt2", 55.0, 0),
            (306, "Tiny work-pt1", 30.0, 0),
            (307, "Tiny work-pt2", 40.0, 0),
        )
        for pid, title, duration, is_new in episodes:
            _fake_episode(
                conn, cfg, pid, title, published=False, with_file=False,
                is_new=is_new, rank=float(pid))
            with conn:
                conn.execute(
                    "UPDATE episodes SET status=?,duration_s=?,"
                    " source_duration_s=?,content_review=?,content_scanned_at=?"
                    " WHERE pageid=?",
                    (ST_PREPARED, duration, duration, REVIEW_AUTO_CLEAN,
                     iso(utcnow()), pid))
        rows = conn.execute(
            "SELECT * FROM episodes ORDER BY pageid").fetchall()
        durations = archive_review_durations(conn, rows)
        ensure(durations[301] == 80.0, "standalone uses its own duration")
        ensure(durations[304] == 95.0 and durations[305] == 95.0,
               "multipart work uses combined duration")
        ensure(durations[306] == 70.0 and durations[307] == 70.0,
               "short multipart work remains reviewable")
        by_id = {int(row["pageid"]): row for row in rows}
        ensure(needs_archive_duration_review(cfg, by_id[301], durations[301]),
               "short archive recording is held")
        ensure(not needs_archive_duration_review(
            cfg, by_id[302], durations[302]),
            "recording at the boundary is eligible")
        ensure(not needs_archive_duration_review(
            cfg, by_id[303], durations[303]),
            "new uploads bypass the duration gate")
        ensure(not needs_archive_duration_review(
            cfg, by_id[304], durations[304]),
            "combined multipart work clears the boundary")
        ensure(needs_archive_duration_review(
            cfg, by_id[306], durations[306]),
            "short multipart work is held by combined duration")
        with conn:
            conn.execute(
                "UPDATE episodes SET article_title=episode_title,"
                " article_url='https://en.wikipedia.org/wiki/Test'"
                " WHERE pageid IN (301,303)")
        original_association = globals()[
            "refresh_article_association_for_publish"]
        original_metadata = globals()["fetch_article_screen_metadata"]

        def fake_association(cfg_arg, session, conn_arg, pageid):
            return conn_arg.execute(
                "SELECT * FROM episodes WHERE pageid=?", (pageid,)).fetchone()

        def fake_metadata(cfg_arg, session, article):
            return [], "A short test article.", ""

        globals()["refresh_article_association_for_publish"] = fake_association
        globals()["fetch_article_screen_metadata"] = fake_metadata
        try:
            held = screen_episode_content(
                cfg, object(), conn, 301, force=True,
                archive_review_duration_s=durations[301])
            new_clean = screen_episode_content(
                cfg, object(), conn, 303, force=True,
                archive_review_duration_s=durations[303])
        finally:
            globals()["refresh_article_association_for_publish"] = (
                original_association)
            globals()["fetch_article_screen_metadata"] = original_metadata
        ensure(held["status"] == ST_REVIEW
               and FLAG_SHORT_ARCHIVE_PREFIX in held["content_flags_json"],
               "archive screen records an explained duration hold")
        ensure(new_clean["status"] == ST_PREPARED
               and FLAG_SHORT_ARCHIVE_PREFIX not in (
                   new_clean["content_flags_json"] or ""),
               "new upload stays eligible through the real content screen")
        with conn:
            conn.execute(
                "UPDATE episodes SET status=?,content_review=? WHERE pageid=?",
                (ST_PREPARED, REVIEW_APPROVED_CLEAN, 301))
        approved = conn.execute(
            "SELECT * FROM episodes WHERE pageid=301").fetchone()
        ensure(not needs_archive_duration_review(
            cfg, approved, durations[301]),
            "human approval releases a short archive recording")
        conn.close()

    check("pronunciation clip review", t_pronunciation_review)
    check("slugify safety", t_slugify)
    check("text helpers", t_text_helpers)
    check("contract helpers", t_contracts)
    check("local fingerprint helpers", t_fingerprint_helpers)
    check("derivative duplicate reconciliation", t_duplicate_reconciliation)
    check("class ranking", t_class_rank)
    check("article image extractor", t_extractor)
    check("Commons thumbnail host and download", t_commons_thumbnails)
    check("config validation", t_config_validation)
    check("db + inventory + duration target", t_db_and_drip)
    check("multipart archive sequencing", t_multipart_ordering)
    check("frozen center-out archive ordering", t_center_out_archive_ordering)
    check("archive duration review gate", t_archive_duration_review)
    check("persistent runtime credit ledger", t_runtime_credit_ledger)
    check("content review gate", t_content_review_gate)
    check("deterministic content scanner + published audit",
          t_deterministic_content_scanner)
    check("article association fallback", t_article_resolution)
    check("supplementary Spoken Articles index", t_spoken_articles_index)
    check("Commons/Wikidata layered article evidence",
          t_layered_article_evidence)
    check("publication article recheck", t_publish_article_recheck)
    check("30-day published repair queue", t_recent_published_repair_queue)
    if have_ffmpeg:
        check("ffmpeg transcode roundtrip", t_transcode_roundtrip)
        check("ffmpeg image ops", t_image_ops)
    else:
        results.append(("ffmpeg transcode roundtrip", "SKIPPED: ffmpeg not installed"))
        results.append(("ffmpeg image ops", "SKIPPED: ffmpeg not installed"))
    check("chapter building + JSON", t_chapters)
    if HAVE_MUTAGEN and have_ffmpeg:
        check("ID3 chapter embedding", t_id3_embed)
    else:
        results.append(("ID3 chapter embedding",
                        "SKIPPED: python3-mutagen not installed"
                        if not HAVE_MUTAGEN else "SKIPPED: ffmpeg not installed"))
    check("feed + site rendering", t_render_outputs)
    check("deterministic rebuild", t_rebuild_deterministic)

    failed = 0
    for name, err in results:
        if err is None:
            print("PASS  %s" % name)
        elif err.startswith("SKIPPED"):
            print("SKIP  %s (%s)" % (name, err))
        else:
            print("FAIL  %s -- %s" % (name, err))
            failed += 1
    shutil.rmtree(tmp, ignore_errors=True)
    print("%d/%d passed" % (len(results) - failed, len(results)))
    return 1 if failed else 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    os.umask(0o022)
    parser = argparse.ArgumentParser(
        prog="spokenpod",
        description="Spoken Wikipedia -> podcast feed + site generator")
    parser.add_argument("--version", action="version", version="spokenpod " + VERSION)
    parser.add_argument("-c", "--config", default="config.ini",
                        help="path to config.ini (default: ./config.ini)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, hlp in [
            ("init", "create directories, database, and the drip epoch"),
            ("scan", "scan Commons categories into the catalog (no publishing)"),
            ("inventory", "store Commons durations and source sizes without downloading"),
            ("refresh", "scan + publish new uploads only + render everything"),
            ("run", "refresh + publish one scheduled archive batch"),
            ("rebuild", "re-render chapters/feed/site/episodes.json from the DB"),
            ("retag", "refresh ID3 metadata in prepared and published MP3s"),
            ("status", "show catalog counts and the upcoming drip"),
            ("selftest", "offline smoke test (no network, uses a temp dir)")]:
        sub.add_parser(name, help=hlp)
    wd = sub.add_parser("import-reviewed", help="queue a listened-to English Wikidata recording")
    wd.add_argument("pageid", type=int, help="Commons file ID")
    wd.add_argument("item", help="Wikidata QID")
    wd.add_argument("sha1", help="SHA-1 of the exact reviewed audio file")
    prep = sub.add_parser("prepare", help="privately transcode archive recordings")
    prep.add_argument("--limit", type=int, default=0,
                      help="maximum recordings this invocation (0 = all)")
    duplicates = sub.add_parser(
        "duplicates", help="audit alternate encodings of the same recording")
    duplicates_sub = duplicates.add_subparsers(
        dest="duplicates_action", required=True)
    duplicates_sub.add_parser(
        "audit", help="report high-confidence matches without suppressing them")
    duplicates_sub.add_parser(
        "reconcile", help="suppress matches and rebuild public outputs")
    review = sub.add_parser(
        "review", help="screen and decide episodes held for mature content")
    review_sub = review.add_subparsers(dest="review_action", required=True)
    review_sub.add_parser("scan", help="screen the upcoming archive pool")
    review_sub.add_parser("pending", help="list episodes awaiting a decision")
    audit = review_sub.add_parser(
        "audit-published", help="report on already-published episodes")
    audit.add_argument(
        "--force", action="store_true", help="rescan previously audited episodes")
    review_sub.add_parser(
        "audit-pending", help="list published episodes awaiting a decision")
    approve = review_sub.add_parser("approve", help="approve a held episode")
    approve.add_argument("pageid", type=int, help="Commons page id shown by pending")
    rating = approve.add_mutually_exclusive_group(required=True)
    rating.add_argument("--explicit", action="store_true",
                        help="publish with an explicit rating and neutral artwork")
    rating.add_argument("--clean", action="store_true",
                        help="publish without an explicit rating")
    exclude = review_sub.add_parser("exclude", help="keep an episode unpublished")
    exclude.add_argument("pageid", type=int)
    rescan = review_sub.add_parser("rescan", help="discard a decision and screen again")
    rescan.add_argument("pageid", type=int)
    audit_approve = review_sub.add_parser(
        "audit-approve", help="record a decision for a published episode")
    audit_approve.add_argument("pageid", type=int)
    audit_rating = audit_approve.add_mutually_exclusive_group(required=True)
    audit_rating.add_argument(
        "--explicit", action="store_true",
        help="rate the feed item explicit and use neutral artwork")
    audit_rating.add_argument(
        "--clean", action="store_true", help="acknowledge the item as clean")
    association = sub.add_parser(
        "association",
        help="audit Commons/Wikidata article-link evidence")
    association_sub = association.add_subparsers(
        dest="association_action", required=True)
    association_sub.add_parser(
        "audit", help="compare stored article links to Wikidata")
    association_sub.add_parser(
        "pending", help="list article-link disagreements")
    args = parser.parse_args(argv)

    if args.command == "selftest":
        setup_logging(None, args.verbose)
        return cmd_selftest()

    try:
        cfg = Config(args.config)
    except FatalError as exc:
        sys.stderr.write("spokenpod: %s\n" % exc)
        return 2
    setup_logging(cfg, args.verbose)
    try:
        if args.command == "import-reviewed":
            lock = acquire_lock(cfg)
            conn = db_connect(cfg)
            app = sys.modules[__name__]
            try:
                item = discovery.reviewed_wikidata(
                    app, cfg, build_session(cfg), conn, args.pageid, args.item, args.sha1)
            except EpisodeError as exc:
                raise FatalError(str(exc)) from exc
            if not discovery.enroll(app, cfg, conn, [item], sampled=True):
                raise FatalError("Recording is already represented or ineligible")
            print("Queued archive recording #%d" % args.pageid)
            return 0
        if args.command == "prepare":
            if args.limit < 0:
                raise FatalError("prepare --limit must be zero or positive")
            return cmd_prepare(cfg, args.limit)
        if args.command == "review":
            rating_value = (True if getattr(args, "explicit", False) else
                            False if getattr(args, "clean", False) else None)
            return cmd_review(cfg, args.review_action,
                              getattr(args, "pageid", 0), rating_value,
                              getattr(args, "force", False))
        if args.command == "association":
            return cmd_association(cfg, args.association_action)
        if args.command == "duplicates":
            return cmd_duplicates(cfg, args.duplicates_action)
        return {"init": cmd_init, "scan": cmd_scan, "refresh": cmd_refresh,
                "inventory": cmd_inventory, "run": cmd_run,
                "rebuild": cmd_rebuild, "retag": cmd_retag,
                "status": cmd_status}[args.command](cfg)
    except FatalError as exc:
        log.error("%s", exc)
        return 2
    except ContractViolation as exc:
        log.error("internal invariant broken -- please report: %s", exc)
        return 3


if __name__ == "__main__":
    sys.exit(main())
