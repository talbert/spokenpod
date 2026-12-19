"""Verify recordings outside the Commons categories and enroll archive works."""
import random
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
        action="query", prop="revisions", rvprop="content|ids", rvslots="main",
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
        if not linked and not listed:
            continue
        info = page["imageinfo"][0]
        ext = info.get("extmetadata") or {}

        def plain(key):
            return sp.strip_html(ext.get(key, {}).get("value", ""), max_len=5000)

        yield dict(pid=page["pageid"], file=page["title"], article=article["title"],
                   revision=revision["revid"], listed=listed, linked=linked,
                   multiple=len(names) > 1, sha=(info.get("sha1") or "").lower(),
                   duration=info.get("duration", 0), size=info.get("size", 0),
                   mime=info.get("mime", ""), uploaded=info.get("timestamp"),
                   license=plain("LicenseShortName"), artist=plain("Artist"),
                   description=plain("ImageDescription"), signal=qc.commons_speech(page))


def eligible(sp, item, sampled=False):
    """Automatic enrollment needs independent corroboration. Samples can confirm index-only leads."""
    if not (item["linked"] or item["listed"]) or item["signal"][0] or item["multiple"]:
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
    if sampled:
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
