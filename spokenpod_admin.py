#!/usr/bin/env python3
"""Small SSH-friendly administration console for SpokenPod."""

from __future__ import annotations

import argparse
from contextlib import closing
from types import SimpleNamespace
from urllib.parse import quote, urlsplit
import configparser
import gzip
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


ROOT = Path(__file__).resolve().parent
SPOKENPOD = ROOT / "spokenpod.py"
SOCIAL_API = ROOT / "social_api.py"
DEFAULT_CONFIG = "/etc/spokenpod/config.ini"
APACHE_LOG_DIR = Path("/var/log/apache2")
WIDTH = 76
PODCAST_REQUEST = re.compile(
    r'"(?:GET|HEAD|POST|PUT|DELETE|OPTIONS|PATCH) /podcast(?:[/ ?]|$)')


def clear() -> None:
    if sys.stdout.isatty() and os.environ.get("TERM", "") != "dumb":
        print("\033[2J\033[H", end="")


def rule(char: str = "-") -> None:
    print(char * min(WIDTH, shutil.get_terminal_size((WIDTH, 24)).columns))


def pause() -> None:
    try:
        input("\nPress Enter to continue...")
    except (EOFError, KeyboardInterrupt):
        pass


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        return "0"


def confirm(prompt: str) -> bool:
    return ask(prompt + " [y/N] ").lower() in ("y", "yes")


def config_paths(config_path: str) -> Dict[str, str]:
    cp = configparser.ConfigParser(interpolation=None)
    if not cp.read(config_path, encoding="utf-8"):
        raise RuntimeError("Cannot read " + config_path)
    data_dir = (cp.get("paths", "data_dir", fallback="") or "").strip()
    web_dir = (cp.get("paths", "web_dir", fallback="") or "").strip()
    if not data_dir or not web_dir:
        raise RuntimeError("The podcast data and web paths are not configured.")
    social_db = (cp.get("social", "db_file", fallback="") or "").strip()
    return {
        "title": (cp.get("show", "title",
                         fallback="Spoken Wikipedia Podcast") or "").strip(),
        "data": data_dir,
        "web": web_dir,
        "catalog": os.path.join(data_dir, "spokenpod.db"),
        "social": social_db or os.path.join(
            data_dir, "social", "interactions.db"),
        "log": os.path.join(data_dir, "spokenpod.log"),
    }


def readonly_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def catalog_summary(path: str) -> Dict[str, Any]:
    conn = readonly_db(path)
    try:
        counts = {row["status"]: int(row["n"]) for row in conn.execute(
            "SELECT status,COUNT(*) n FROM episodes GROUP BY status")}
        latest = conn.execute(
            "SELECT episode_title,published_at FROM episodes WHERE status='published'"
            " ORDER BY published_at DESC,pageid DESC LIMIT 1").fetchone()
        audit_findings = int(conn.execute(
            "SELECT COUNT(*) n FROM episodes WHERE status='published'"
            " AND content_audit='needs-review'").fetchone()["n"])
        association_findings = int(conn.execute(
            "SELECT COUNT(*) n FROM episodes"
            " WHERE association_audit='needs-review'").fetchone()["n"])
        return {"counts": counts, "latest": dict(latest) if latest else None,
                "audit_findings": audit_findings,
                "association_findings": association_findings}
    finally:
        conn.close()


def content_reviews(path: str) -> List[Dict[str, Any]]:
    conn = readonly_db(path)
    try:
        rows = conn.execute(
            "SELECT pageid,episode_title,commons_title,duration_s,article_url,"
            " desc_url,content_flags_json,content_evidence_json,reviewed_at"
            " FROM episodes"
            " WHERE status='review' ORDER BY reviewed_at,pageid").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def published_audit_findings(path: str) -> List[Dict[str, Any]]:
    conn = readonly_db(path)
    try:
        rows = conn.execute(
            "SELECT pageid,episode_title,commons_title,duration_s,article_url,"
            " desc_url,content_flags_json,content_evidence_json,published_at"
            " FROM episodes WHERE status='published'"
            " AND content_audit='needs-review'"
            " ORDER BY published_at,pageid").fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def duration(value: Any) -> str:
    total = max(0, int(round(float(value or 0))))
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    return "%d:%02d:%02d" % (hours, minutes, seconds)


def flags(row: Dict[str, Any]) -> List[str]:
    try:
        value = json.loads(row.get("content_flags_json") or "[]")
        return [str(item) for item in value]
    except (TypeError, ValueError):
        return ["Review reason unavailable"]


def evidence_lines(row: Dict[str, Any]) -> List[str]:
    try:
        items = json.loads(row.get("content_evidence_json") or "[]")
    except (TypeError, ValueError):
        return []
    lines = []
    for item in items:
        if not isinstance(item, dict):
            continue
        source = str(item.get("source") or "Source")
        term = str(item.get("term") or "signal")
        severity = str(item.get("severity") or "signal")
        count = int(item.get("count") or 0)
        detail = str(item.get("detail") or "")
        line = "%s: %s [%s" % (source, term, severity)
        if count:
            line += ", %dx" % count
        line += "]"
        if detail and detail.casefold() not in line.casefold():
            line += " - " + detail
        lines.append(line)
    return lines


def parse_ids(value: str) -> Optional[List[str]]:
    parts = value.replace(",", " ").split()
    if not parts or any(not part.isdigit() or int(part) <= 0 for part in parts):
        return None
    return list(dict.fromkeys(parts))


def apache_access_logs(log_dir: Path = APACHE_LOG_DIR) -> List[Path]:
    """Return Apache access logs from oldest to newest."""
    paths = list(log_dir.glob("access.log*"))
    return sorted(paths, key=lambda path: path.stat().st_mtime)


def merge_access_logs(paths: Sequence[Path], output: Any,
                      podcast_only: bool) -> int:
    """Merge plain and compressed rotations into one GoAccess input."""
    written = 0
    for path in paths:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if podcast_only and not PODCAST_REQUEST.search(line):
                    continue
                output.write(line)
                written += 1
    return written


def printable(value):
    return "".join(ch if ch.isprintable() else " " for ch in str(value))


def playback_links(data, item):
    """Offer Commons MP3 and original only for the reviewed version."""
    links = []
    for page in data.get("query", {}).get("pages", []):
        if page.get("pageid") != item["pid"]:
            continue
        for info in page.get("videoinfo", []):
            if info.get("sha1") != item["sha"]:
                continue
            urls = [("MP3", d.get("src")) for d in info.get("derivatives", [])
                    if d.get("type", "").startswith(("audio/mpeg", "audio/mp3"))]
            urls.append(("Original", info.get("url")))
            for label, url in urls:
                if not url or not url.isprintable():
                    continue
                parts = urlsplit(url)
                if (parts.scheme == "https" and parts.netloc == "upload.wikimedia.org"
                        and parts.path.startswith("/wikipedia/commons/")):
                    links.append((label, parts._replace(query="", fragment="").geturl()))
    return links


class Admin:
    def __init__(self, config_path: str):
        self.config = config_path
        self.paths = config_paths(config_path)
        self.social_ready = False

    def podcast_command(self, *args: str) -> int:
        cmd = [sys.executable, str(SPOKENPOD), "-c", self.config]
        cmd.extend(args)
        try:
            return subprocess.run(cmd, check=False).returncode
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    def social_command(self, *args: str) -> int:
        if self.social_ready:
            probe = subprocess.run(
                ["sudo", "-n", "-v"], stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, check=False)
            self.social_ready = probe.returncode == 0
        if not self.social_ready:
            print("\nComment moderation needs your sudo password.")
            try:
                result = subprocess.run(["sudo", "-v"], check=False)
            except KeyboardInterrupt:
                print("\nCancelled.")
                return 130
            if result.returncode:
                print("Sudo authentication failed; comments were not changed.")
                return result.returncode
            self.social_ready = True
        cmd = ["sudo", "-n", "-u", "www-data", sys.executable,
               str(SOCIAL_API), "-c", self.config]
        cmd.extend(args)
        try:
            return subprocess.run(cmd, check=False).returncode
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    def traffic_command(self, podcast_only: bool) -> int:
        executable = shutil.which("goaccess")
        if not executable:
            print("GoAccess is not installed.")
            return 1
        try:
            paths = apache_access_logs()
            if not paths:
                print("No Apache access logs were found.")
                return 1
            with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", prefix="spokenpod-traffic-",
                    suffix=".log") as merged:
                requests = merge_access_logs(paths, merged, podcast_only)
                merged.flush()
                if not requests:
                    print("No matching requests were found in the retained logs.")
                    return 0
                cmd = [
                    executable, merged.name,
                    "--no-global-config",
                    "--log-format=COMBINED",
                    "--date-format=%d/%b/%Y",
                    "--time-format=%T",
                    "--agent-list",
                    "--http-method=yes",
                    "--http-protocol=yes",
                    "--no-query-string",
                    "--static-file=.mp3",
                ]
                return subprocess.run(cmd, check=False).returncode
        except PermissionError:
            print("Apache's traffic logs are not readable by this account.")
            print("Run once: sudo usermod -aG adm talbert")
            print("Then sign out of Latrian and reconnect.")
            return 1
        except (OSError, gzip.BadGzipFile) as exc:
            print("Could not prepare the traffic report: %s" % exc)
            return 1
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    def header(self, subtitle: str = "Admin") -> None:
        clear()
        print((self.paths["title"] or "Spoken Wikipedia Podcast").upper())
        print(subtitle)
        rule("=")

    def dashboard(self) -> None:
        while True:
            self.header()
            try:
                summary = catalog_summary(self.paths["catalog"])
                counts = summary["counts"]
                print("Published: %-5d  Prepared: %-5d  Needs review: %-5d" % (
                    counts.get("published", 0), counts.get("prepared", 0),
                    counts.get("review", 0)))
                print("Errors:    %-5d  Excluded: %-5d  Duplicates: %-5d" % (
                    counts.get("error", 0), counts.get("excluded", 0),
                    counts.get("duplicate", 0)))
                if summary["audit_findings"]:
                    print("Published episodes needing a decision: %d" %
                          summary["audit_findings"])
                if summary["association_findings"]:
                    print("Article links needing review: %d" %
                          summary["association_findings"])
                if summary["latest"]:
                    print("Latest: %s" % summary["latest"]["episode_title"])
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                print("Podcast status unavailable: %s" % exc)
            rule()
            print("1. Content moderation")
            print("2. Moderate comments")
            print("3. Full podcast status")
            print("4. Traffic reports")
            print("5. Maintenance")
            print("6. Quality control")
            print("0. Exit")
            choice = ask("\nChoose: ")
            if choice == "1":
                self.moderation_menu()
            elif choice == "2":
                self.comments_menu()
            elif choice == "3":
                self.header("Podcast status")
                self.podcast_command("status")
                pause()
            elif choice == "4":
                self.traffic_menu()
            elif choice == "5":
                self.maintenance_menu()
            elif choice == "6":
                self.quality_menu()
            elif choice in ("0", "q", "quit", "exit"):
                clear()
                return

    def quality_menu(self) -> None:
        import spokenpod_qc as qc

        while True:
            with closing(readonly_db(self.paths["catalog"])) as conn:
                rows = conn.execute("SELECT * FROM episodes ORDER BY published_at DESC").fetchall()
            summary, groups = qc.dashboard(SimpleNamespace(data_dir=self.paths["data"]), rows)
            self.header("Quality control")
            print(summary)
            print("Wikidata decisions affect the archive queue. Other reports are read-only.")
            groups["Wikidata listening review"] = [
                x for x in self.wikidata_items() if x["decision"] == "Pending"]
            names = sorted(groups)
            for index, name in enumerate(names, 1):
                print("%2d. %-28s %4d" % (index, name, len(groups[name])))
            choice = ask("Select a group or 0 to return: ")
            if choice in ("", "0", "b", "back"):
                return
            if not choice.isdecimal() or not 1 <= int(choice) <= len(names):
                continue
            name = names[int(choice) - 1]
            if name == "Wikidata listening review":
                self.wikidata_menu()
                continue
            query = ask("Filter by name or ID (Enter for all): ").casefold()
            lines = [line for line in groups[name] if query in line.casefold()]
            for start in range(0, len(lines), 15):
                self.header(name)
                for line in lines[start:start+15]:
                    print("".join(ch if ch.isprintable() else " " for ch in line))
                if start + 15 < len(lines) and ask("Enter for more or b to stop: "):
                    break
            else:
                print("%d results" % len(lines))
                pause()

    def wikidata_items(self):
        """Keep decisions outside the replaceable weekly report."""
        import spokenpod_qc as qc

        cfg = SimpleNamespace(data_dir=self.paths["data"])
        with closing(readonly_db(self.paths["catalog"])) as conn:
            known = {r[0] for r in conn.execute("SELECT pageid FROM episodes")}
        items = []
        for pid, lead in qc.read(cfg, "wikidata-leads").get("results", {}).items():
            if (not pid.isdecimal() or int(pid) in known or lead.get("pid") != int(pid)
                    or not re.fullmatch(r"Q[1-9][0-9]*", lead.get("wikidata", ""))
                    or not re.fullmatch("[0-9a-f]{40}", lead.get("sha", ""))):
                continue
            key = "wd-review-%s-%s-%s" % (pid, lead["wikidata"], lead["sha"])
            decision = qc.read(cfg, key).get("decision", "Pending")
            items.append(dict(lead, key=key, decision=decision))
        return sorted(items, key=lambda item: item["article"].casefold())

    def listen(self, item):
        """Send a browser-playable Wikimedia link to the SSH client."""
        import spokenpod as sp

        cfg = sp.Config(self.config)
        try:
            with sp.build_session(cfg) as session:
                data = sp.api_get(session, cfg.commons_api, dict(
                    action="query", prop="videoinfo", viprop="url|sha1|derivatives",
                    pageids=str(item["pid"])), max_tries=2)
            links = playback_links(data, item)
        except (sp.EpisodeError, OSError, ValueError) as exc:
            print("Could not verify playback. " + printable(exc))
            return
        if not links:
            print("Recording unavailable or changed. Refresh the discovery report before approval.")
            return
        print("\nOpen a link in your browser to listen. On Mac, Command-click the URL.")
        for label, url in links:
            print(label)
            print(url)

    def wikidata_detail(self, item):
        import spokenpod_qc as qc

        pid = str(item["pid"])
        while True:
            self.header("Wikidata listening review")
            print("#%s  %s  [%s]" % (pid, printable(item["article"]), item["decision"]))
            print("%s  |  %s  |  %s" % (duration(item["duration"]), printable(item["artist"]),
                                         printable(item["license"])))
            print(printable(item["file"]))
            print(textwrap.fill(printable(item["description"])[:550], WIDTH))
            print("\nhttps://commons.wikimedia.org/?curid=" + pid)
            print("https://www.wikidata.org/wiki/" + item["wikidata"])
            print("https://en.wikipedia.org/wiki/" + quote(item["article"].replace(" ", "_")))
            print("SHA-1  " + item["sha"])
            rule()
            print("[L] Listen   [A] Approve   [R] Reject   [D] Defer   [0] Back")
            if item["decision"] != "Pending":
                print("[U] Return to pending")
            choice = ask("Choose: ").casefold()
            if choice in ("0", "b", "back", ""):
                return
            if choice in ("l", "listen"):
                self.listen(item)
                pause()
                continue
            action = {"a": "Approve", "approve": "Approve", "r": "Rejected", "reject": "Rejected",
                      "d": "Deferred", "defer": "Deferred", "u": "Pending", "undo": "Pending"}.get(choice)
            if not action:
                continue
            if action == item["decision"]:
                continue
            if action == "Approve":
                if not confirm("Listened in full and verified the article, reader and license? Queue for archive"):
                    continue
            elif action == "Rejected" and not confirm("Move this recording to Rejected"):
                continue
            if not any(x["key"] == item["key"] and x["decision"] == item["decision"]
                       for x in self.wikidata_items()):
                print("This review has changed. Reloading the list.")
                pause()
                return
            if action == "Approve":
                if self.podcast_command("import-reviewed", pid, item["wikidata"], item["sha"]):
                    print("Import did not complete. Check the message above before retrying.")
                else:
                    print("Queued for normal archive screening. Nothing was published.")
                pause()
            else:
                cfg = SimpleNamespace(data_dir=self.paths["data"])
                qc.save(cfg, item["key"], dict(decision=action, pageid=item["pid"],
                                               wikidata=item["wikidata"], sha=item["sha"]))
            return

    def wikidata_menu(self):
        view, query = "Pending", ""
        while True:
            items = self.wikidata_items()
            self.header("Wikidata listening review")
            tabs = {"p": "Pending", "d": "Deferred", "r": "Rejected"}
            print("   ".join("[%s] %s (%d)" % (key.upper(), tab, sum(
                x["decision"] == tab for x in items)) for key, tab in tabs.items()))
            print("\n" + view + (" matching " + printable(query) if query else ""))
            visible = [x for x in items if x["decision"] == view and query in
                       ("%s %s %s" % (x["article"], x["pid"], x["wikidata"])).casefold()]
            for n, item in enumerate(visible, 1):
                print("%3d. %s  #%s  %s" % (n, duration(item["duration"]), item["pid"],
                                            printable(item["article"])))
            if not visible:
                print("No recordings here.")
            choice = ask("\nRecording number, list letter, / to filter or 0 to return: ").casefold()
            if choice in ("0", "b", "back", ""):
                return
            if choice in tabs:
                view, query = tabs[choice], ""
            elif choice == "/":
                query = ask("Title or ID (Enter to clear): ").casefold()
            elif choice.isdecimal() and len(choice) < 9 and 1 <= int(choice) <= len(visible):
                self.wikidata_detail(visible[int(choice) - 1])

    def traffic_menu(self) -> None:
        while True:
            self.header("Traffic reports")
            print("1. Podcast traffic")
            print("2. All web traffic")
            print("0. Back")
            choice = ask("\nChoose: ")
            if choice == "1":
                self.traffic_command(podcast_only=True)
                pause()
            elif choice == "2":
                self.traffic_command(podcast_only=False)
                pause()
            elif choice in ("0", "b", "back"):
                return

    def moderation_menu(self) -> None:
        while True:
            self.header("Content moderation")
            try:
                held = len(content_reviews(self.paths["catalog"]))
                published = len(published_audit_findings(
                    self.paths["catalog"]))
                summary = catalog_summary(self.paths["catalog"])
                print("Held before publication: %-4d  Published findings: %d" %
                      (held, published))
                print("Article-link disagreements: %d" %
                      summary["association_findings"])
            except (OSError, sqlite3.Error) as exc:
                print("Moderation status unavailable: %s" % exc)
            rule()
            print("1. Review held recordings")
            print("2. Review published findings")
            print("3. Show article-link disagreements")
            print("4. Run the article-link audit")
            print("5. Audit newly added published episodes")
            print("6. Repeat the full published audit")
            print("0. Back")
            choice = ask("\nChoose: ")
            if choice == "1":
                self.review_menu()
            elif choice == "2":
                self.published_audit_menu()
            elif choice == "3":
                self.header("Article-link disagreements")
                self.podcast_command("association", "pending")
                pause()
            elif choice == "4" and confirm(
                    "Compare the catalog with Wikidata now? "
                    "Podcast links and audio will not change."):
                self.header("Article-link audit")
                self.podcast_command("association", "audit")
                pause()
            elif choice == "5" and confirm(
                    "Run the report-only audit now? Public audio will not change."):
                self.podcast_command("review", "audit-published")
                pause()
            elif choice == "6" and confirm(
                    "Rescan every published episode? Public audio will not change."):
                self.podcast_command("review", "audit-published", "--force")
                pause()
            elif choice in ("0", "b", "back"):
                return

    def review_menu(self) -> None:
        while True:
            self.header("Held recordings")
            try:
                rows = content_reviews(self.paths["catalog"])
            except (OSError, sqlite3.Error) as exc:
                print("Could not read the review queue: %s" % exc)
                pause()
                return
            if not rows:
                print("Nothing needs review.")
                pause()
                return
            for index, row in enumerate(rows, start=1):
                title = row.get("episode_title") or row.get("commons_title")
                reason = "; ".join(flags(row))
                print("%2d. %-45s %s" % (
                    index, str(title)[:45], duration(row.get("duration_s"))))
                print("    " + textwrap.shorten(reason, width=WIDTH - 4,
                                                placeholder="..."))
            print(" 0. Back")
            value = ask("\nOpen recording: ")
            if value in ("0", "b", "back"):
                return
            if not value.isdigit() or not (1 <= int(value) <= len(rows)):
                continue
            self.review_item(rows[int(value) - 1])

    def review_item(self, row: Dict[str, Any]) -> None:
        self.header("Review recording")
        title = row.get("episode_title") or row.get("commons_title")
        print(str(title))
        print("Length: " + duration(row.get("duration_s")))
        for reason in flags(row):
            print("Reason: " + reason)
        for item in evidence_lines(row):
            print("Evidence: " + textwrap.shorten(
                item, width=WIDTH - 10, placeholder="..."))
        if row.get("article_url"):
            print("Article: " + str(row["article_url"]))
        if row.get("desc_url"):
            print("Source:  " + str(row["desc_url"]))
        rule()
        print("1. Approve as clean")
        print("2. Approve as explicit")
        print("3. Exclude from the podcast")
        print("4. Check Wikipedia again")
        print("0. Back")
        choice = ask("\nDecision: ")
        pid = str(row["pageid"])
        if choice == "1" and confirm("Approve this recording as clean?"):
            self.podcast_command("review", "approve", pid, "--clean")
            pause()
        elif choice == "2" and confirm(
                "Mark this recording explicit and make it publishable?"):
            self.podcast_command("review", "approve", pid, "--explicit")
            pause()
        elif choice == "3" and confirm(
                "Exclude this recording? Its private audio will be retained."):
            self.podcast_command("review", "exclude", pid)
            pause()
        elif choice == "4":
            self.podcast_command("review", "rescan", pid)
            pause()

    def published_audit_menu(self) -> None:
        while True:
            self.header("Published findings")
            try:
                rows = published_audit_findings(self.paths["catalog"])
            except (OSError, sqlite3.Error) as exc:
                print("Could not read the published findings: %s" % exc)
                pause()
                return
            if not rows:
                print("No published episodes need a decision.")
                pause()
                return
            for index, row in enumerate(rows, start=1):
                title = row.get("episode_title") or row.get("commons_title")
                reason = "; ".join(flags(row))
                print("%2d. %-45s %s" % (
                    index, str(title)[:45], duration(row.get("duration_s"))))
                print("    " + textwrap.shorten(
                    reason, width=WIDTH - 4, placeholder="..."))
            print(" 0. Back")
            value = ask("\nOpen finding: ")
            if value in ("0", "b", "back"):
                return
            if not value.isdigit() or not (1 <= int(value) <= len(rows)):
                continue
            self.published_audit_item(rows[int(value) - 1])

    def published_audit_item(self, row: Dict[str, Any]) -> None:
        self.header("Published content finding")
        title = row.get("episode_title") or row.get("commons_title")
        print(str(title))
        print("Length: " + duration(row.get("duration_s")))
        for reason in flags(row):
            print("Reason: " + reason)
        for item in evidence_lines(row):
            print("Evidence: " + textwrap.shorten(
                item, width=WIDTH - 10, placeholder="..."))
        if row.get("article_url"):
            print("Article: " + str(row["article_url"]))
        if row.get("desc_url"):
            print("Source:  " + str(row["desc_url"]))
        rule()
        print("1. Acknowledge as clean")
        print("2. Mark the feed item explicit")
        print("0. Back")
        choice = ask("\nDecision: ")
        pid = str(row["pageid"])
        if choice == "1" and confirm("Acknowledge this episode as clean?"):
            self.podcast_command(
                "review", "audit-approve", pid, "--clean")
            pause()
        elif choice == "2" and confirm(
                "Mark this feed item explicit? Its public MP3 will not change."):
            self.podcast_command(
                "review", "audit-approve", pid, "--explicit")
            pause()

    def comments_menu(self) -> None:
        if not self.social_ready:
            self.header("Comment moderation")
            if self.social_command("pending"):
                pause()
                return
            pause()
        while True:
            self.header("Comment moderation")
            print("1. Show pending comments")
            print("2. Approve comment(s)")
            print("3. Reject comment(s)")
            print("4. Permanently delete comment(s)")
            print("5. Show comments for an episode")
            print("6. Votes and comment totals")
            print("0. Back")
            choice = ask("\nChoose: ")
            if choice == "1":
                self.header("Pending comments")
                self.social_command("pending")
                pause()
            elif choice in ("2", "3", "4"):
                action = {"2": "approve", "3": "reject", "4": "delete"}[choice]
                ids = parse_ids(ask("Comment number(s), separated by spaces: "))
                if not ids:
                    print("Enter one or more comment numbers, such as 1 2 3.")
                    pause()
                    continue
                prompt = {
                    "approve": "Approve the selected comment(s)?",
                    "reject": "Reject the selected comment(s)?",
                    "delete": "Permanently delete the selected comment(s)?",
                }[action]
                if confirm(prompt):
                    self.social_command(action, *ids)
                    pause()
            elif choice == "5":
                pid = ask("Episode number: ")
                if pid.isdigit() and int(pid) > 0:
                    self.social_command("comments", pid)
                else:
                    print("Enter the episode number shown with the comment.")
                pause()
            elif choice == "6":
                self.header("Votes and comments")
                self.social_command("stats")
                pause()
            elif choice in ("0", "b", "back"):
                return

    def maintenance_menu(self) -> None:
        while True:
            self.header("Maintenance")
            print("1. Rescreen upcoming recordings")
            print("2. Check for new recordings now")
            print("3. Publish today's archive batch now")
            print("4. Rebuild public pages and feed")
            print("5. Run diagnostics")
            print("6. Show recent activity")
            print("0. Back")
            choice = ask("\nChoose: ")
            if choice == "1":
                self.podcast_command("review", "scan")
                pause()
            elif choice == "2" and confirm(
                    "Check now? Newly uploaded recordings may publish."):
                self.podcast_command("refresh")
                pause()
            elif choice == "3" and confirm(
                    "Run today's archive publication now?"):
                self.podcast_command("run")
                pause()
            elif choice == "4" and confirm(
                    "Rebuild the public pages and podcast feed?"):
                self.podcast_command("rebuild")
                pause()
            elif choice == "5":
                self.header("Diagnostics")
                print("Podcast pipeline:")
                self.podcast_command("selftest")
                print("\nComments service:")
                try:
                    subprocess.run(
                        [sys.executable, str(SOCIAL_API), "selftest"], check=False)
                except KeyboardInterrupt:
                    print("\nCancelled.")
                pause()
            elif choice == "6":
                self.header("Recent activity")
                try:
                    with open(self.paths["log"], encoding="utf-8",
                              errors="replace") as handle:
                        lines = handle.readlines()[-50:]
                    print("".join(lines).rstrip() or "No activity recorded yet.")
                except OSError as exc:
                    print("Could not read the activity log: %s" % exc)
                pause()
            elif choice in ("0", "b", "back"):
                return


def selftest() -> int:
    failures: List[str] = []

    def check(name: str, condition: bool) -> None:
        if condition:
            print("PASS  " + name)
        else:
            failures.append(name)
            print("FAIL  " + name)

    temp = tempfile.mkdtemp(prefix="spokenpod-admin-test-")
    try:
        data = os.path.join(temp, "data")
        web = os.path.join(temp, "web")
        os.makedirs(data)
        os.makedirs(web)
        config = os.path.join(temp, "config.ini")
        with open(config, "w", encoding="utf-8") as handle:
            handle.write("[paths]\ndata_dir=%s\nweb_dir=%s\n" % (data, web))
        db = sqlite3.connect(os.path.join(data, "spokenpod.db"))
        db.executescript(
            "CREATE TABLE episodes(pageid INTEGER,episode_title TEXT,"
            "commons_title TEXT,duration_s REAL,article_url TEXT,desc_url TEXT,"
            "content_flags_json TEXT,content_evidence_json TEXT,reviewed_at TEXT,"
            "status TEXT,published_at TEXT,content_audit TEXT,"
            "association_audit TEXT);"
            "INSERT INTO episodes VALUES(1,'Held','File:Held.ogg',90,NULL,NULL,"
            "'[\"Title term: sex\"]',NULL,'2026-01-01','review',NULL,'','');"
            "INSERT INTO episodes VALUES(2,'Live','File:Live.ogg',60,NULL,NULL,"
            "'[\"Recorded article text: sex (1x)\"]',NULL,NULL,'published',"
            "'2026-01-02','needs-review','needs-review');")
        db.execute(
            "UPDATE episodes SET content_evidence_json=? WHERE pageid=2",
            (json.dumps([{"source": "Recorded article text", "term": "sex",
                          "severity": "hard", "count": 1,
                          "detail": ""}]),))
        db.commit()
        db.close()
        paths = config_paths(config)
        summary = catalog_summary(paths["catalog"])
        reviews = content_reviews(paths["catalog"])
        published = published_audit_findings(paths["catalog"])
        check("configuration paths", paths["web"] == web)
        check("catalog summary", summary["counts"] == {
            "published": 1, "review": 1} and summary["audit_findings"] == 1
            and summary["association_findings"] == 1)
        check("review queue", len(reviews) == 1 and reviews[0]["pageid"] == 1)
        check("published findings", len(published) == 1
              and published[0]["pageid"] == 2)
        check("review reasons", flags(reviews[0]) == ["Title term: sex"])
        check("evidence display", evidence_lines(published[0]) == [
            "Recorded article text: sex [hard, 1x]"])
        check("duration formatting", duration(3671) == "1:01:11")
        check("comment id parsing", parse_ids("3, 2 3") == ["3", "2"])
        check("invalid ids", parse_ids("1 nope") is None)
        log_dir = Path(temp) / "logs"
        log_dir.mkdir()
        old_log = log_dir / "access.log.1.gz"
        current_log = log_dir / "access.log"
        with gzip.open(old_log, "wt", encoding="utf-8") as handle:
            handle.write('1.2.3.4 - - [01/Jan/2026:00:00:00 -0700] '
                         '"GET /podcast/feed.xml HTTP/1.1" 200 10 "-" "App"\n')
        with open(current_log, "w", encoding="utf-8") as handle:
            handle.write('1.2.3.4 - - [02/Jan/2026:00:00:00 -0700] '
                         '"GET / HTTP/1.1" 200 10 "-" "Browser"\n')
        os.utime(old_log, (1, 1))
        os.utime(current_log, (2, 2))
        check("access log ordering", apache_access_logs(log_dir) == [
            old_log, current_log])
        with tempfile.TemporaryFile(mode="w+") as merged:
            count = merge_access_logs(
                apache_access_logs(log_dir), merged, podcast_only=True)
            merged.seek(0)
            check("podcast traffic filtering", count == 1
                  and "/podcast/feed.xml" in merged.read())
    finally:
        shutil.rmtree(temp, ignore_errors=True)
    print("%d check(s) failed" % len(failures) if failures
          else "All admin console checks passed.")
    return 1 if failures else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="spokenpod-admin", description="SpokenPod administration console")
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if not sys.stdin.isatty():
        sys.stderr.write("spokenpod-admin needs an interactive terminal.\n")
        return 2
    try:
        Admin(args.config).dashboard()
        return 0
    except (RuntimeError, sqlite3.Error, OSError) as exc:
        sys.stderr.write("spokenpod-admin: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
