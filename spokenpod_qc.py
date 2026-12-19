"""SpokenPod quality checks. Private, replaceable records keyed to the media or revision."""
import collections
from datetime import datetime
from urllib.parse import parse_qs, urlparse
import html
import json
import math
import os
from pathlib import Path
import re
import subprocess
import spokenpod_store as store
from spokenpod_store import read, save
import time


def audio_metrics(stderr, duration):
    summary = stderr.rsplit("Summary:", 1)[-1]
    def value(label):
        return float(re.findall(label + r":\s+(-inf|[-+]?\d+(?:\.\d+)?)", summary)[-1])
    loudness, peak, spread = value(r"\bI"), value("Peak"), value("LRA")
    gaps = [float(x) for x in re.findall(r"silence_duration: ([\d.]+)", stderr)]
    flags = []
    if loudness < -23 or loudness > -12:
        flags.append("check loudness")
    if peak >= -0.2:
        flags.append("near full scale")
    if max(gaps, default=0) >= 10 or sum(gaps) > duration * .2:
        flags.append("long silence")
    if duration < 10:
        flags.append("very short")
    return dict(lufs=loudness if math.isfinite(loudness) else None,
                peak=peak if math.isfinite(peak) else None, lra=spread,
                silence_s=round(sum(gaps), 2), flags=flags)


def audio(cfg, pid, path, duration):
    stat = os.stat(path)
    key = "audio-%s" % pid
    signature = [stat.st_size, stat.st_mtime_ns]
    if read(cfg, key).get("signature") == signature:
        return
    result = subprocess.run([
        "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-xerror", "-i", str(path),
        "-map", "0:a:0", "-af", "silencedetect=n=-50dB:d=3,ebur128=peak=true:framelog=verbose",
        "-f", "null", "-"], capture_output=True, text=True, timeout=cfg.ffmpeg_timeout,
        check=True)
    save(cfg, key, dict(audio_metrics(result.stderr, duration), signature=signature))


def template_ids(raw):
    """Only trust a revision field inside the recording template."""
    raw = re.sub(r"<!--.*?-->|<nowiki\b[^>]*>.*?</nowiki>", "", raw, flags=re.S | re.I)
    ids = set()
    for match in re.finditer(r"\{\{\s*(?:english[ _]+)?spoken[ _]+article\s*\|", raw, re.I):
        # Blank nested parameter values rather than reading their oldid.
        depth, pos, parts = 1, match.end(), []
        for token in re.finditer(r"\{\{|\}\}", raw[pos:]):
            at = match.end() + token.start()
            if depth == 1:
                parts.append(raw[pos:at])
            depth += 1 if token.group() == "{{" else -1
            pos = at + 2
            if not depth:
                for field in "".join(parts).split("|"):
                    m = re.fullmatch(r"\s*oldid\s*=\s*([1-9]\d{0,11})\s*", field, re.I)
                    if m:
                        ids.add(int(m[1]))
                    if re.match(r"\s*(?:date|link[ _]to[ _]recorded[ _]version)\s*=", field, re.I):
                        for url in re.findall(r"https?://en\.wikipedia\.org/[^\s\]]+", html.unescape(field)):
                            args = parse_qs(urlparse(url).query)
                            if "diff" in args:
                                continue
                            ids.update(int(v) for v in args.get("oldid", []) if re.fullmatch(r"[1-9]\d{0,11}", v))
                break
    return ids


def raw_file(page):
    revs = page.get("revisions") or [{}]
    return revs[0].get("slots", {}).get("main", {}).get("content", "")


def title_key(title):
    text = " ".join((title or "").replace("_", " ").split())
    return text[:1].upper() + text[1:]


def transfer_cutoff(page, size, fallback):
    """Use a unique original upload log entry matching this exact file size."""
    raw = raw_file(page)
    log = re.split(r"\{\{original upload log\}\}", raw, flags=re.I)
    if len(log) != 2 or not size:
        return fallback
    dates = set()
    for line in log[1].splitlines():
        if not re.search(r"(?<!\d)%s bytes\b" % re.escape(str(size)), line):
            continue
        for pattern, fmt in ((r"^[*|] (\d{4}-\d{2}-\d{2} \d{2}:\d{2}) ", "%Y-%m-%d %H:%M"),
                             (r"^\| (\d{2}:\d{2}, \d{1,2} [A-Za-z]+ \d{4}) \|\|", "%H:%M, %d %B %Y")):
            match = re.match(pattern, line)
            if match:
                try:
                    dates.add(datetime.strptime(match[1], fmt).strftime("%Y-%m-%dT%H:%M:00Z"))
                except ValueError:
                    continue
    return min(fallback, dates.pop()) if fallback and len(dates) == 1 else fallback


def transfer_reader(artist, description, filename):
    """Require the same unambiguous reader in both description and filename."""
    if not re.search(r"original uploader", artist, re.I):
        return None
    match = re.search(r"\bread (?:aloud )?by ([^.,;()\n]{2,70})[.]?$", description, re.I)
    if match:
        name = match[1].strip()
        stem = filename.replace("_", " ").rsplit(".", 1)[0].casefold()
        if stem.endswith("read by " + name.casefold()):
            return name
    return None


def confirm_revision(title, page, rev, uploaded):
    return bool(title and page.get("ns") == 0 and
                title_key(title) == title_key(page.get("title")) and
                rev.get("timestamp") and
                (not uploaded or rev["timestamp"] <= uploaded))


def recording_revision(page, article, described, uploaded, lookup, at_time=None):
    raw = raw_file(page)
    ids = template_ids(raw)
    if described:
        ids.add(int(described))
    if len(ids) != 1:
        return None
    rid = ids.pop()
    for target in lookup(rid):
        for rev in target.get("revisions", []):
            if (at_time and rev["revid"] == rid and target.get("ns") == 1
                    and target.get("title") == "Talk:" + title_key(article)
                    and rev.get("timestamp") and (not uploaded or rev["timestamp"] <= uploaded)):
                article_rev, stamp = at_time(rev["timestamp"])
                if article_rev and stamp:
                    return article_rev, stamp, "talk-timestamp"
            if rev["revid"] == rid and confirm_revision(article, target, rev, uploaded):
                return rid, rev["timestamp"], ("commons-template" if not described
                                               else "commons-description")
    return None


def prose(sp, source):
    class Body(sp.ArticleTextExtractor):
        _SKIP_TAGS = sp.ArticleTextExtractor._SKIP_TAGS | {"table", "figure", "aside"}
        _SKIP_CLASSES = sp.ArticleTextExtractor._SKIP_CLASSES | {"thumb", "toc", "mw-references-wrap"}
    parser = Body()
    parser.feed(source)
    return re.findall(r"\w+", " ".join(parser.parts).casefold())


def overlap(left, right):
    """Multiset Dice coefficient on consecutive five-word phrases."""
    def counts(words):
        return collections.Counter(zip(*(words[i:] for i in range(5))))
    if min(len(left), len(right)) < 40:
        return None
    a, b = counts(left), counts(right)
    return round(200 * sum((a & b).values()) / (len(left) + len(right) - 8), 1)


def compare(sp, cfg, row, base, latest):
    if base["revid"] != row["rev_id"] or not base.get("pageid") or base["pageid"] != latest.get("pageid"):
        raise ValueError("Different article identities")
    old, now = prose(sp, base["text"]), prose(sp, latest["text"])
    candidates = sp.extract_article_images(base["text"], cfg.img_min_px, cfg.img_max)
    previous = {title_key(x["file"]) for x in json.loads(row["images_json"] or "[]")}
    available = {title_key(x["file"]) for x in candidates}
    all_images = sp.extract_article_images(base["text"], 0, 10000) if previous else []
    linked = {title_key(x["file"]) for x in all_images}
    save(cfg, "text-%d" % row["pageid"], dict(
        baseline=base["revid"], current=latest["revid"], match=overlap(old, now),
        title=row["article_title"], candidates=len(available),
        unmatched=sorted(previous - linked)))


def parse_revision(sp, cfg, session, **args):
    params = dict(action="parse", prop="text|revid", disablelimitreport="1",
                  disableeditsection="1", **args)
    return sp.api_get(session, cfg.enwiki_api, params)["parse"]


def compare_batch(sp, cfg, session, rows, limit=5):
    todo = []
    for row in rows:
        if row["status"] != "published" or not row["rev_id"] or not row["article_title"]:
            continue
        item = read(cfg, "text-%d" % row["pageid"])
        age = time.time() - item.get("checked", 0)
        if item.get("baseline") != row["rev_id"] or age > (86400 if item.get("error") else 14 * 86400):
            todo.append((item.get("checked", 0), row))
    for _, r in sorted(todo, key=lambda x: x[0])[:limit]:
        try:
            base = parse_revision(sp, cfg, session, oldid=r["rev_id"])
            latest = parse_revision(sp, cfg, session, page=r["article_title"], redirects="1")
            compare(sp, cfg, r, base, latest)
        except (sp.EpisodeError, KeyError, ValueError) as exc:
            if not isinstance(exc, sp.EpisodeError) or not text_record(cfg, r):
                save(cfg, "text-%d" % r["pageid"], dict(baseline=r["rev_id"], error=str(exc)))


def text_record(cfg, row):
    data = read(cfg, "text-%d" % row["pageid"])
    if data.get("baseline") == row["rev_id"] and data.get("title") == row["article_title"]:
        return data
    return {}


def discover(sp, cfg, session, rows):
    """Index-only files are review leads. They never enter the release queue here."""
    catalog = sp.spoken_articles_catalog(cfg, session)
    if not catalog:
        return
    known = {sp.article_key(r["commons_title"].split(":", 1)[-1]) for r in rows}
    missing = [{"file": entry.get("file", name), "article": entry["article"]}
               for name, entries in catalog.items() if name not in known
               for entry in entries if name.endswith((".ogg", ".oga", ".opus", ".mp3", ".wav", ".flac"))]
    save(cfg, "inventory", dict(indexed=len(catalog), missing=missing))


def refresh(sp, cfg, session, conn):
    rows = conn.execute("SELECT * FROM episodes ORDER BY published_at DESC").fetchall()
    if time.time() - read(cfg, "inventory").get("checked", 0) > 86400:
        discover(sp, cfg, session, rows)
    compare_batch(sp, cfg, session, rows)
    revision_audit(sp, cfg, session, rows)
    category_batch(sp, cfg, session, rows)
    check_leads(sp, cfg, session, rows)
    speech_batch(sp, cfg, session, rows)
    for r in rows:
        if r["status"] == "published":
            path = Path(cfg.audio_dir) / r["mp3_file"]
            stat = path.stat()
            sig = [stat.st_size, stat.st_mtime_ns]
            key = "audio-%d" % r["pageid"]
            previous = read(cfg, key)
            if previous.get("signature") != sig:
                if previous.get("error") and time.time() - previous.get("checked", 0) < 86400:
                    continue
                try:
                    audio(cfg, r["pageid"], path, r["duration_s"])
                except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
                    save(cfg, key, dict(error=str(exc)))
                    sp.log.warning("Audio analysis deferred for %s: %s", r["pageid"], exc)
                break


TTS = "Text-to-speech"
MAYBE_TTS = "Possible text-to-speech"


def speech_signal(row):
    """Return review group and source evidence. Both levels require listening review."""
    data = dict(row)

    def clean(value):
        return re.sub(r"[\W_]+", " ", (value or "").casefold()).strip()

    artist = clean(data.get("artist"))
    filename = clean((data.get("commons_title") or "").removeprefix("File:"))
    if re.match(r"wikitts\b", artist):
        return TTS, "Artist credits WikiTTS"
    if artist.startswith("ttsreader text to speech"):
        return TTS, "Artist credits TTSReader Text To Speech"
    if re.match(r"(?:speaker )?elevenlabs text to speech generator\b", artist):
        return TTS, "Artist credits ElevenLabs text-to-speech generator"
    if filename.startswith("wikitts "):
        return TTS, "Commons filename identifies WikiTTS"
    cats = data.get("commons_categories_json") or []
    if isinstance(cats, str):
        try:
            cats = json.loads(cats)
        except ValueError:
            cats = []
    for cat in cats if isinstance(cats, list) else []:
        if isinstance(cat, str) and re.search(
                r"^(?:category )?(?:(?:spoken .* using (?:english language )?)?"
                r"(?:speech synthesis|text to speech)(?: sounds| audio files)?|ai generated voices?)$", clean(cat)):
            return TTS, "Commons category " + cat.removeprefix("Category:")
    description = clean(data.get("commons_description"))
    if not re.search(r"\b(?:not|never|without|isn t|wasn t)\b", description):
        for pattern, label in (
                (r"\bconverted with text2audio\b", "text2audio conversion"),
                (r"\bautomatic transcription .{0,100}\bfestival\b.{0,90}\bvoice\b", "Festival voice"),
                (r"\baccent (?:infofield )?microsoft speech synthesis engine\b", "Microsoft Speech Synthesis Engine"),
                (r"^(?:english )?text to speech of\b", "text-to-speech recording")):
            if re.search(pattern, description):
                return TTS, "Description identifies " + label
    engine = (r"(?:ai (?:generated )?(?:voice|narration)|synthe(?:tic|sized|sised) voice|"
              r"piper tts|elevenlabs|amazon polly|sonitranslate|dectalk|wikitts|ttsreader|text to speech|speech synthesis|tts)\b")
    credit = re.compile(r"\b(?:read|narrated|spoken|voiced|generated|recorded|created) "
                        r"(?:by|with|using|via) (?:an? |the )?" + engine)
    for field, value in (("Artist", artist), ("Description", description),
                         ("Filename", filename)):
        match = credit.search(value)
        if match and not re.search(r"\b(?:not|never|without|isn t|wasn t)\b", value):
            return TTS, field + " credits " + match.group()
    if re.search(r"\bgenerated with wikisiniar using (?:the )?microsoft \w+ voice\b", description):
        return TTS, "Description identifies Wikisiniar and Microsoft synthetic voice"
    if re.search(r"\b(?:tts|text to speech|speech synthesis|elevenlabs|wikitts)\b", artist):
        return MAYBE_TTS, "Check synthesis reference in artist credit"
    if re.search(r"texttospeech|text to speech of |\b(?:tts|ai voice|piper tts|dectalk|sonitranslate)\b", filename):
        return MAYBE_TTS, "Filename suggests synthesis, verify by listening"
    return "", ""


def commons_speech(page):
    info = (page.get("imageinfo") or [{}])[0].get("extmetadata") or {}

    def plain(key):
        return html.unescape(re.sub(r"<[^>]*>", " ", info.get(key, {}).get("value", "")))

    return speech_signal(dict(commons_title=page["title"], artist=plain("Artist"),
                              commons_description=plain("ImageDescription"),
                              commons_categories_json=[c["title"] for c in page.get("categories", [])]))


def record_speech(cfg, page, pageid, positive_only=False):
    """Inspect raw credits before reader cleanup. Partial rechecks cannot clear prior evidence."""
    if not page.get("imageinfo") or not page.get("title"):
        return
    signal = commons_speech(page)
    if signal[0] or not positive_only:
        save(cfg, "speech", dict(results={str(pageid): dict(at=time.time(), signal=signal)}))


def speech_batch(sp, cfg, session, rows):
    """Revisit older catalog rows, including those with incomplete stored credits."""
    now = time.time()
    fresh = {r[0] for r in store.connection(cfg).execute(
        "SELECT pageid FROM speech_detection WHERE checked>=?", (now - 30 * 86400,))}
    due = [str(r["pageid"]) for r in rows if r["pageid"] not in fresh]
    if due:
        data = sp.api_get(session, cfg.commons_api, dict(
            action="query", prop="imageinfo|categories", cllimit="max", iiprop="extmetadata",
            iiextmetadatafilter="Artist|ImageDescription", pageids="|".join(due[:25])))
        updates = {str(page["pageid"]): dict(at=now, signal=commons_speech(page))
                   for page in data["query"]["pages"] if page.get("pageid") and not page.get("missing")}
        save(cfg, "speech", dict(results=updates))


def combined_speech(row, cached):
    group, reason = speech_signal(row)
    if cached and (cached[0] == TTS or not group):
        return tuple(cached)
    return group, reason


def dashboard(cfg, rows):
    """Group evidence for manual review. Never change a release here."""
    groups = collections.defaultdict(list)
    peer = collections.defaultdict(list)
    public = [r for r in rows if r["status"] == "published"]
    evidence = read(cfg, "speech").get("results", {})
    for r in rows:
        cached = evidence.get(str(r["pageid"]), {}).get("signal")
        group, reason = combined_speech(r, cached)
        if group:
            groups[group].append("#%s [%s] %s | %s" % (
                r["pageid"], r["status"], r["commons_title"], reason))
        if r["article_title"] and r["status"] in ("prepared", "published"):
            peer[title_key(r["article_title"])].append(r)
        if r["status"] == "prepared":
            check = read(cfg, "audio-%d" % r["pageid"])
            if check.get("flags"):
                groups["Prepared audio"].append("#%s %s | %s" % (
                    r["pageid"], r["episode_title"], ", ".join(check["flags"])))
        if r["status"] == "review" and 0 < (r["duration_s"] or 0) < 10:
            groups["Recording type"].append("#%s %s (%.1fs)" % (
                r["pageid"], r["commons_title"], r["duration_s"]))
    measured = scored = 0
    for r in public:
        pid = r["pageid"]
        label = "#%d %s" % (pid, r["episode_title"])
        if not r["rev_id"]:
            groups["Historical revision"].append(label + " | absent")
        if not r["artist"] or r["artist"].casefold() in ("a wikipedia volunteer", "unknown") or (
                r["artist"] == r["uploader"] and re.search(
                    r"\bread (?:aloud )?by\b", r["commons_description"] or "", re.I)):
            groups["Reader credit"].append(label + " | " + (r["artist"] or "unknown"))
        if (r["duration_s"] or 0) < 10 or re.search(
                r"^(?:English: )?Pronunciation of ", r["commons_description"] or "", re.I):
            groups["Recording type"].append(label)
        check = read(cfg, "audio-%d" % pid)
        if check.get("signature", [0])[0] == r["mp3_bytes"] and "flags" in check:
            measured += 1
            if check["flags"]:
                groups["Audio"].append("%s | %s | %s LUFS, %s dBTP, %s LU range, %ss silence" %
                                       (label, ", ".join(check["flags"]), check["lufs"],
                                        check["peak"], check["lra"], check["silence_s"]))
        else:
            groups["Audio pending"].append(label + (" | check decoder" if check.get("error") else ""))
        item = read(cfg, "text-%d" % pid)
        note = read(cfg, "review-%d" % pid)
        audit = read(cfg, "audit-%d" % pid)
        if audit.get("revision") == r["rev_id"] and audit.get("reason"):
            note = audit
        if note.get("revision") == r["rev_id"] and note.get("reason"):
            groups["Historical revision"].append(label + " | " + note["reason"])
        if item.get("error") and item.get("baseline") == r["rev_id"]:
            groups["Historical revision"].append(label + " | " + item["error"])
        data = text_record(cfg, r)
        if data.get("match") is not None:
            scored += 1
            if data["match"] < 75:
                groups["Article changes"].append("%s | %.1f%% phrase overlap" % (label, data["match"]))
        if not r["explicit"] and not r["has_art"] and data.get("candidates"):
            groups["Possible artwork"].append(label + " | %d candidates" % data["candidates"])
        if data.get("unmatched"):
            groups["Artwork to check"].append(label + " | %d absent from historical image list" % len(data["unmatched"]))
        for other in peer[title_key(r["article_title"])]:
            if (other["recorded_date"] and r["recorded_date"] and
                    other["recorded_date"][:4] > r["recorded_date"][:4] and
                    not re.search(r"\b(?:part|pt)\b", str(other["episode_title"]), re.I)):
                groups["Possible newer reading"].append(label + " | see #%d (%s)" %
                                                       (other["pageid"], other["recorded_date"]))
    inv = read(cfg, "inventory")
    known = {r["pageid"] for r in rows}
    for pid, lead in read(cfg, "wikidata-leads").get("results", {}).items():
        if int(pid) not in known:
            groups["Wikidata listening review"].append("#%s %s | %s | %s" % (
                pid, lead["article"], lead["wikidata"], lead["file"] + " | " + lead["sha"]))
    for pid, lead in read(cfg, "leads").get("results", {}).items():
        if int(pid) not in known:
            section = "Two-source leads" if lead["listed"] else "Article audio leads"
            group, reason = lead.get("signal", ("", ""))
            groups[group or section].append("#%s [discovery] %s | %s" % (
                pid, lead["article"], lead["file"] + (" | " + reason if reason else "")))
    seen = {title_key(name).casefold() for name in read(cfg, "category").get("missing", {})}
    catalog_names = {r["commons_title"].split(":", 1)[-1].casefold() for r in rows}
    for lead in inv.get("missing", []):
        if lead["file"].casefold() not in seen and lead["file"].casefold() not in catalog_names:
            groups["Unverified index leads"].append("%s | %s" % (lead["article"], lead["file"]))
    return ("%d published | %d audio checks | %d text comparisons | %s indexed files" %
            (len(public), measured, scored, inv.get("indexed", "unknown")), dict(groups))


def category_batch(sp, cfg, session, rows, budget=4):
    """Walk enwiki's article-side media links without a replica account."""
    state = read(cfg, "category-pending")
    if not state and time.time() - read(cfg, "category").get("checked", 0) < 7 * 86400:
        return
    files = state.get("files", {})
    cursor = state.get("cursor", {})
    for _ in range(budget):
        response = sp.api_get(session, cfg.enwiki_api, dict(
            action="query", generator="categorymembers", gcmtitle="Category:Spoken articles",
            gcmnamespace="0", gcmlimit="50", prop="images", imlimit="500", **cursor))
        for page in response.get("query", {}).get("pages", []):
            for image in page.get("images", []):
                name = image["title"].split(":", 1)[-1]
                if name.lower().endswith((".ogg", ".oga", ".opus", ".wav", ".flac", ".mp3")):
                    files.setdefault(name, page["title"])
        cursor = response.get("continue")
        if not cursor:
            if files:
                known = {sp.article_key(r["commons_title"].split(":", 1)[-1]) for r in rows}
                missing = {k: v for k, v in files.items() if sp.article_key(k) not in known}
                save(cfg, "category", dict(total=len(files), missing=missing))
            store.remove(cfg, "category-pending")
            return
        save(cfg, "category-pending", dict(cursor=cursor, files=files))


def check_leads(sp, cfg, session, rows, budget=2):
    """Resolve redirects, remove known page IDs and rank remaining audio for review."""
    article = read(cfg, "category")
    index = read(cfg, "inventory")
    if not article or not index:
        return
    cycle = [article.get("checked"), 2]
    if read(cfg, "leads").get("cycle") == cycle:
        return
    pending = read(cfg, "leads-pending")
    if pending.get("cycle") != cycle:
        pending = dict(cycle=cycle, offset=0, results={})
    known = {r["pageid"] for r in rows}
    curated = {sp.article_key(r["file"]) for r in index["missing"]}
    source = list(article["missing"].items())
    for _ in range(budget):
        batch = source[pending["offset"]:pending["offset"] + 30]
        if not batch:
            save(cfg, "leads", pending)
            return
        data = sp.api_get(session, cfg.commons_api, dict(
            action="query", prop="imageinfo|categories", cllimit="max", iilimit="1",
            iiprop="size|mime|url|extmetadata", iiextmetadatafilter="Artist|ImageDescription",
            redirects="1", titles="|".join("File:" + k for k, _ in batch)))["query"]
        redirects = {d["from"]: d["to"] for d in data.get("redirects", [])}
        pages = {p["title"]: p for p in data.get("pages", [])}
        for name, title in batch:
            key = "File:" + name
            record = pages.get(redirects.get(key, key), {})
            pid = record.get("pageid")
            if not pid or pid in known or not record.get("imageinfo"):
                continue
            info = record["imageinfo"][0]
            if not info.get("mime", "").startswith(("audio/", "application/ogg")):
                continue
            listed = sp.article_key(name) in curated
            signal = commons_speech(record)
            if not signal[0] and not listed and (info.get("size", 0) < 500000 or not (
                    re.search(r"article|spoken|wiki|^en-", name, re.I) or
                    sp.article_key(title) in sp.article_key(name))):
                continue
            pending["results"][str(pid)] = dict(file=record["title"], article=title,
                                               listed=listed, signal=signal, size=info.get("size", 0))
        pending["offset"] += len(batch)
        save(cfg, "leads-pending", pending)


def revision_audit(sp, cfg, session, rows, limit=10):
    """Periodically compare published links to current recording metadata, read-only."""
    due = []
    for row in rows:
        if row["status"] == "published":
            state = read(cfg, "audit-%s" % row["pageid"])
            if state.get("revision") != row["rev_id"] or time.time() - state.get("checked", 0) > 30 * 86400:
                due.append((state.get("checked", 0), row))
    batch = [item[1] for item in sorted(due, key=lambda pair: pair[0])[:limit]]
    if not batch:
        return
    data = sp.api_get(session, cfg.commons_api, dict(action="query", prop="revisions",
        rvprop="content", rvslots="main", pageids="|".join(str(r["pageid"]) for r in batch)))
    pages = {p["pageid"]: p for p in data["query"]["pages"] if "pageid" in p}
    for r in batch:
        pid = r["pageid"]
        raw = raw_file(pages.get(pid, {}))
        ids = template_ids(raw)
        reason = ""
        if ids and ids != {r["rev_id"]} and r["rev_source"] != "talk-timestamp":
            reason = "Check Commons recording revision " + ", ".join(map(str, sorted(ids)))
        if not raw:
            reason = "Commons file metadata unavailable"
        save(cfg, "audit-%s" % pid, dict(revision=r["rev_id"], reason=reason))
