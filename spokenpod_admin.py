#!/usr/bin/env python3
"""Small SSH-friendly administration console for SpokenPod."""

from __future__ import annotations

import argparse
import configparser
import json
import os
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
WIDTH = 76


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
        return {"counts": counts, "latest": dict(latest) if latest else None}
    finally:
        conn.close()


def content_reviews(path: str) -> List[Dict[str, Any]]:
    conn = readonly_db(path)
    try:
        rows = conn.execute(
            "SELECT pageid,episode_title,commons_title,duration_s,article_url,"
            " desc_url,content_flags_json,reviewed_at FROM episodes"
            " WHERE status='review' ORDER BY reviewed_at,pageid").fetchall()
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


def parse_ids(value: str) -> Optional[List[str]]:
    parts = value.replace(",", " ").split()
    if not parts or any(not part.isdigit() or int(part) <= 0 for part in parts):
        return None
    return list(dict.fromkeys(parts))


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

    def header(self, subtitle: str = "Admin") -> None:
        clear()
        print("SPOKEN WIKIPEDIA DAILY")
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
                print("Errors:    %-5d  Excluded: %-5d" % (
                    counts.get("error", 0), counts.get("excluded", 0)))
                if summary["latest"]:
                    print("Latest: %s" % summary["latest"]["episode_title"])
            except (OSError, sqlite3.Error, RuntimeError) as exc:
                print("Podcast status unavailable: %s" % exc)
            rule()
            print("1. Review held recordings")
            print("2. Moderate comments")
            print("3. Full podcast status")
            print("4. Maintenance")
            print("0. Exit")
            choice = ask("\nChoose: ")
            if choice == "1":
                self.review_menu()
            elif choice == "2":
                self.comments_menu()
            elif choice == "3":
                self.header("Podcast status")
                self.podcast_command("status")
                pause()
            elif choice == "4":
                self.maintenance_menu()
            elif choice in ("0", "q", "quit", "exit"):
                clear()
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
            "content_flags_json TEXT,reviewed_at TEXT,status TEXT,published_at TEXT);"
            "INSERT INTO episodes VALUES(1,'Held','File:Held.ogg',90,NULL,NULL,"
            "'[\"Title term: sex\"]','2026-01-01','review',NULL);"
            "INSERT INTO episodes VALUES(2,'Live','File:Live.ogg',60,NULL,NULL,"
            "NULL,NULL,'published','2026-01-02');")
        db.commit()
        db.close()
        paths = config_paths(config)
        summary = catalog_summary(paths["catalog"])
        reviews = content_reviews(paths["catalog"])
        check("configuration paths", paths["web"] == web)
        check("catalog summary", summary["counts"] == {
            "published": 1, "review": 1})
        check("review queue", len(reviews) == 1 and reviews[0]["pageid"] == 1)
        check("review reasons", flags(reviews[0]) == ["Title term: sex"])
        check("duration formatting", duration(3671) == "1:01:11")
        check("comment id parsing", parse_ids("3, 2 3") == ["3", "2"])
        check("invalid ids", parse_ids("1 nope") is None)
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
