"""Verify recordings outside the Commons categories and enroll archive works."""
import random
import time
import re
from urllib.parse import unquote

import spokenpod_qc as qc


def template_files(raw):
    """Only filenames explicitly attached to a spoken article template count."""
    raw = re.sub(r"<!--.*?-->|<(nowiki|pre|syntaxhighlight)\b[^>]*>.*?</\1>", "",
                 raw, flags=re.S | re.I)
    for block in re.findall(r"{{\s*spoken[ _]*(?:wikipedia|article)\s*\|([^{}]+)}}", raw, re.I):
        for arg in block.split("|"):
            name = unquote(arg.split("=", 1)[-1].strip()).replace("_", " ")
            name = re.sub(r"^file:", "", name, flags=re.I)
            if re.search(r"\.(?:ogg|oga|opus|flac|mp3|wav)$", name, re.I):
                yield name[:1].upper() + name[1:]


def resolved(query, title):
    aliases = {x["from"]: x["to"] for kind in ("normalized", "redirects")
               for x in query.get(kind, [])}
    for _ in range(8):
        if title not in aliases:
            break
        title = aliases[title]
    return next((p for p in query.get("pages", []) if p["title"] == title), {})


def verify(sp, cfg, session, batch, catalog):
    """Query both wikis. Keep the reference revision separate from the recording date."""
    if not batch:
        return
    articles = sp.api_get(session, cfg.enwiki_api, dict(
        action="query", prop="revisions|pageprops", ppprop="wikibase_item", rvprop="content|ids", rvslots="main",
        redirects="1", titles="|".join(dict.fromkeys(i["article"] for i in batch))))["query"]
    files = sp.api_get(session, cfg.commons_api, dict(
        action="query", prop="imageinfo|categories", cllimit="max", redirects="1",
        iiprop="size|url|mime|sha1|timestamp|extmetadata", iilimit="1",
        iiextmetadatafilter="LicenseShortName|Artist|ImageDescription",
        titles="|".join("File:" + i["file"] for i in batch)))["query"]
    for item in batch:
        name, title = item["file"], item["article"]
        page = resolved(files, "File:" + name)
        article = resolved(articles, title)
        if not page.get("imageinfo") or not page.get("pageid") or not article.get("revisions") or article.get("ns") != 0:
            continue
        revision = article["revisions"][0]
        names = list(template_files(revision["slots"]["main"]["content"]))
        index = catalog.get(sp.article_key(name), [])
        listed = len(index) == 1 and sp.article_key(index[0]["article"]) == sp.article_key(title)
        linked = (name[:1].upper() + name[1:]).replace("_", " ") in names
        qid = item.get("wikidata")
        if qid and (article.get("pageprops", {}).get("wikibase_item") != qid
                    or page["title"] != "File:" + name.replace("_", " ")):
            continue
        if not linked and not listed and not qid:
            continue
        info = page["imageinfo"][0]
        ext = info.get("extmetadata") or {}

        def plain(key):
            return sp.strip_html(ext.get(key, {}).get("value", ""), max_len=5000)

        yield dict(pid=page["pageid"], wikidata=qid, file=page["title"], article=article["title"],
                   revision=revision["revid"], listed=listed, linked=linked,
                   multiple=len(names) > 1, sha=(info.get("sha1") or "").lower(),
                   duration=info.get("duration", 0), size=info.get("size", 0),
                   mime=info.get("mime", ""), uploaded=info.get("timestamp"),
                   license=plain("LicenseShortName"), artist=plain("Artist"),
                   description=plain("ImageDescription"), signal=qc.commons_speech(page))


def eligible(sp, item, sampled=False):
    """A Wikidata statement alone never qualifies an automatic import."""
    if item.get("wikidata") and not sampled:
        return False
    return media_checks(sp, item, sampled)


def media_checks(sp, item, manual=False):
    """Check source facts without treating a review lead as already listened to."""
    if item.get("wikidata") and not wikidata_prose(sp, item):
        return False
    if not (item["linked"] or item["listed"] or item.get("wikidata")) or item["signal"][0] or item["multiple"]:
        return False
    if not (re.fullmatch(r"[a-f0-9]{40}", item["sha"]) and item["size"] > 0
            and item["mime"].startswith(("audio/", "application/ogg"))
            and 10 <= item["duration"] <= 86400
            and re.fullmatch(r"CC BY(?:-SA)? [1-4]\.0|CC0|Public domain", item["license"])):
        return False
    description = item["description"]
    if re.search(r"\b(?:pronunciation|excerpt|lead section|introduction only|part \d+|"
                 r"summary only|trailer|sample clip)\b", item["file"] + " " + description, re.I):
        return False
    if manual:
        return True
    return bool(item["linked"] and item["listed"] and item["artist"]
                and item["duration"] >= 90 and "wikipedia" in description.casefold()
                and sp.article_key(item["article"]) in sp.article_key(description)
                and re.search(r"\b(?:spoken|reading|narration|read by)\b", description, re.I))


def work_key(sp, title):
    """Recognize older filename-derived titles with common narration labels."""
    key = sp.article_key(title)
    key = re.sub(r"^file:|\.(?:ogg|oga|mp3|opus|wav|flac)$", "", key)
    key = re.sub(r"^(?:en[- ]|spoken (?:wikipedia|version of)[: -]+)", "", key)
    return re.sub(r"[- ,(]+(?:spoken(?: version| article| wikipedia)?|article|audio version)\)?$", "", key)


def enroll(sp, cfg, conn, records, sampled=False):
    """Insert only new works. Commit evidence in the same transaction as the archive entry."""
    known = set()
    works = set()
    for row in conn.execute("SELECT pageid,sha1,commons_title,episode_title,article_title,"
                            "recorded_article_title FROM episodes"):
        known.update(sp.article_key(str(v)) for v in row if v)
        works.update(work_key(sp, v) for v in tuple(row)[2:] if v)
    now = sp.iso(sp.utcnow())
    added = []
    with conn:
        for item in records:
            if not eligible(sp, item, sampled):
                continue
            keys = {str(item["pid"]), item["sha"], sp.article_key(item["file"]),
                    sp.article_key(item["article"])}
            work = work_key(sp, item["article"])
            if keys & known or work in works or work_key(sp, item["file"]) in works:
                continue
            conn.execute(
                "INSERT INTO episodes(pageid,commons_title,is_new_upload,drip_rank,status,"
                "source_duration_s,byte_size,mime,sha1,article_title,created_at,updated_at)"
                " VALUES (?,?,0,?,?,?,?,?,?,?,?,?)",
                (item["pid"], item["file"], random.random(), sp.ST_DISCOVERED,
                 item["duration"], item["size"], item["mime"], item["sha"], item["article"], now, now))
            conn.execute(
                "INSERT INTO archive_sources(pageid,article,reference_rev,linked,listed,"
                "sha1,license,sampled,checked) VALUES(?,?,?,?,?,?,?,?,?)",
                (item["pid"], item["article"], item["revision"], item["linked"], item["listed"],
                 item["sha"], item["license"], sampled, now))
            if item.get("wikidata"):
                conn.execute("INSERT INTO archive_wikidata(pageid,item,checked) VALUES(?,?,?)",
                             (item["pid"], item["wikidata"], now))
            known.update(keys)
            works.update((work, work_key(sp, item["file"])))
            added.append(item["pid"])
    if added:
        sp.ensure_center_out_archive_order(cfg, conn)
    return added


def refresh(sp, cfg, session, conn, budget=3):
    """Walk the union of both indexes in bounded batches, including small and oddly named files."""
    category = qc.read(cfg, "category")
    inventory = qc.read(cfg, "inventory")
    if not category or not inventory:
        return
    state = qc.read(cfg, "archive-discovery")
    if state.get("cycle") != category["checked"]:
        pairs = set(category["missing"].items())
        pairs.update((x["file"], x["article"]) for x in inventory["missing"])
        state = dict(cycle=category["checked"], offset=0, queue=[
            dict(file=name, article=title) for name, title in sorted(pairs)
            if name and title and "|" not in name + title and len(title) < 256])
    if state["offset"] >= len(state["queue"]):
        return
    catalog = sp.spoken_articles_catalog(cfg, session)
    if not catalog:
        return
    for _ in range(budget):
        batch = state["queue"][state["offset"]:state["offset"] + 10]
        if not batch:
            break
        evidence = list(verify(sp, cfg, session, batch, catalog))
        added = enroll(sp, cfg, conn, evidence)
        if added:
            sp.log.info("verified archive discoveries: %s", added)
        state["offset"] += len(batch)
        qc.save(cfg, "archive-discovery", state)


def credited_reader(page, description):
    """Prefer explicit narration credits to generic uploader names on recovered files."""
    names = re.findall(r"\bread aloud by ([\w '’-]{2,65})\.?\s*$", description, re.I)
    if len(names) == 1:
        return names[0].strip()
    users = re.findall(r"^Read Aloud by:\s*\[\[:?(?:w:)?User:([^|\]]+)[|\]]",
                       qc.raw_file(page), re.I | re.M)
    return users[0] if len(users) == 1 else None


def preserve_reference(sp, conn, pageid, resolution):
    """Keep verified historical links if current usage disappears. Surface disagreements."""
    proof = conn.execute("SELECT article,reference_rev FROM archive_sources WHERE pageid=?",
                         (pageid,)).fetchone()
    if not proof:
        return
    title = proof["article"]
    evidence = resolution["evidence"]
    evidence["archive_reference"] = dict(article=title, revision=proof["reference_rev"])
    if not resolution["article"]:
        resolution.update(article=title, url=sp.enwiki_article_url(title), source="archive-reference")
        evidence["selected"] = dict(title=title, source="archive-reference")
    elif sp.article_key(resolution["article"]) != sp.article_key(title):
        evidence["issues"].append("Archive reference names " + title)
        resolution["audit"] = sp.ASSOCIATION_NEEDS_REVIEW


def wikidata_prose(sp, item):
    """P989 also describes poems, books, speeches and pronunciation files."""
    description = sp.article_key(unquote(item["description"]))
    return bool(re.fullmatch(r"Q[1-9][0-9]*", item["wikidata"])
                and item["artist"] and "wikipedia" in description
                and sp.article_key(item["article"]) in description
                and re.search(r"\b(?:reading|recorded audio|spoken|narration|read by|audio recording)\b",
                              description)
                and not re.search(r"\b(?:simple english|simple en|audiobook|librivox|"
                                  r"generated with|generated by|synthetic voice|tts|ai voice)\b",
                                  description + " " + sp.article_key(item["file"])))


def wikidata_queue(sp, cfg, session, conn):
    catalog = sp.wikidata_audio_catalog(cfg, session)
    if not catalog:
        raise sp.EpisodeError("Empty Wikidata audio catalog")
    known = {sp.article_key(r[0].removeprefix("File:"))
             for r in conn.execute("SELECT commons_title FROM episodes")}
    queue = []
    for key, candidates in sorted(catalog.items()):
        if key in known:
            continue
        mappings = {(r["file"], r["article"], r["item"]) for r in candidates}
        if len(mappings) != 1:
            continue
        name, title, qid = mappings.pop()
        if (name and title and re.fullmatch(r"Q[1-9][0-9]*", qid)
                and "|" not in name + title and len(title) < 256):
            queue.append(dict(file=name, article=title, wikidata=qid))
    return queue


def wikidata_refresh(sp, cfg, session, conn, budget=2):
    """Check English P989 weekly, keeping the previous lead list until a pass completes."""
    if time.time() - qc.read(cfg, "wikidata-leads").get("checked", 0) < 7 * 86400:
        return
    pending = qc.read(cfg, "wikidata-pending")
    if not pending or pending["offset"] >= len(pending["queue"]):
        pending = dict(queue=wikidata_queue(sp, cfg, session, conn), offset=0, results={})
    hashes = {r[0] for r in conn.execute("SELECT sha1 FROM episodes WHERE sha1 IS NOT NULL")}
    works = {work_key(sp, v) for row in conn.execute(
        "SELECT commons_title,episode_title,article_title,recorded_article_title FROM episodes")
        for v in row if v}
    for _ in range(budget):
        batch = pending["queue"][pending["offset"]:pending["offset"] + 10]
        if batch:
            for entry in verify(sp, cfg, session, batch, {}):
                if (entry["sha"] not in hashes and work_key(sp, entry["article"]) not in works
                        and work_key(sp, entry["file"]) not in works
                        and media_checks(sp, entry, manual=True)):
                    pending["results"][str(entry["pid"])] = entry
            pending["offset"] += len(batch)
            qc.save(cfg, "wikidata-pending", pending)
        if pending["offset"] >= len(pending["queue"]):
            qc.save(cfg, "wikidata-leads", dict(results=pending["results"], scanned=pending["offset"]))
            return


def reviewed_wikidata(sp, cfg, session, conn, pageid, qid, sha):
    """Revalidate a listened-to recording against the current catalog and reviewed bytes."""
    candidates = [x for x in wikidata_queue(sp, cfg, session, conn) if x["wikidata"] == qid]
    for i in range(0, len(candidates), 10):
        for item in verify(sp, cfg, session, candidates[i:i+10], {}):
            if item["pid"] == pageid and item["sha"] == sha and eligible(sp, item, sampled=True):
                return item
    raise sp.EpisodeError("No matching reviewed Wikidata recording")
