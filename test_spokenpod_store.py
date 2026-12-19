"""Offline quality migration and publication policy checks."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import spokenpod as sp
import spokenpod_qc as qc
import spokenpod_store as store


class CatalogChecks(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = sp._selftest_config(folder.name)
        self.cfg.ensure_dirs()
        self.directory = Path(self.cfg.data_dir) / "quality"
        self.directory.mkdir()
        self.cfg.review_enabled = True
        self.cfg.exclude_speech_synthesis = True

    def connect(self):
        self.db = sp.db_connect(self.cfg)
        self.addCleanup(self.db.close)
        self.addCleanup(store.connection(self.cfg).close)

    def test_lossless_import_and_no_stale_overwrite(self):
        key = "wd-review-5-Q42-" + "b"*40
        records = {
            "audio-5": {"lufs": -17.2, "signature": [1, 123456789123456789]},
            "text-5": {"title": "Éire", "match": 17.1},
            "audit-5": {"revision": 25, "reason": "check"},
            "review-5": {"revision": 26, "reason": "manual"},
            "speech": {"results": {"5": {"at": 123, "signal": [qc.TTS, "test"]}}},
            "leads": {"results": {"6": {"article": "One", "file": "A.ogg"}}},
            "wikidata-leads": {"results": {"6": {"article": "Two", "file": "B.ogg"}}},
            "category-pending": {"cursor": {"continue": "-||"}, "files": {"A": "B"}},
            key: {"decision": "Deferred", "wikidata": "Q42", "sha": "b"*40},
        }
        for name, record in records.items():
            (self.directory / (name + ".json")).write_text(json.dumps(record))
        self.connect()
        for name, record in records.items():
            self.assertEqual(qc.read(self.cfg, name), record)
        self.assertEqual(self.db.execute("SELECT count(*) FROM discovery_candidates").fetchone()[0], 2)
        qc.save(self.cfg, key, {"decision": "Rejected", "sha": "b"*40, "wikidata": "Q42"})
        qc.save(self.cfg, "leads", {"results": {}})
        qc.save(self.cfg, "speech", {"results": {"7": {"signal": ["", ""]}}})
        store.remove(self.cfg, "category-pending")
        store.migrate(self.db, self.cfg.data_dir)
        self.assertEqual(qc.read(self.cfg, "category-pending"), {})
        self.assertEqual(self.db.execute("SELECT count(*) FROM discovery_candidates").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT decision FROM discovery_reviews").fetchone()[0], "Rejected")
        self.assertEqual(set(qc.read(self.cfg, "speech")["results"]), {"5", "7"})

    def test_bad_import_rolls_back(self):
        (self.directory / "audio-3.json").write_text('{"peak": 0}')
        broken = self.directory / "text-2.json"
        broken.write_text("[")
        with closing(sqlite3.connect(self.cfg.db_path)) as db:
            with self.assertRaises(ValueError):
                store.migrate(db, self.cfg.data_dir)
            self.assertFalse(db.execute("SELECT name FROM sqlite_master WHERE name='audio_quality'").fetchone())
            broken.write_text("{}")
            store.migrate(db, self.cfg.data_dir)
            self.assertEqual(db.execute("SELECT peak FROM audio_quality").fetchone()[0], 0)

    def prepared(self, pid, artist="Reader", new=0):
        sp._fake_episode(self.db, self.cfg, pid, "Example " + chr(65 + pid), False, False,
                         artist=artist, is_new=new, content_review=sp.REVIEW_AUTO_CLEAN)
        with self.db:
            self.db.execute("UPDATE episodes SET status=?,archive_order=?,sha1=?,duration_s=120,"
                            "mp3_file=? WHERE pageid=?", (sp.ST_PREPARED, pid, "c"*40, str(pid)+".mp3", pid))

    def get(self, pid):
        return self.db.execute("SELECT * FROM episodes WHERE pageid=?", (pid,)).fetchone()

    def test_preselection_hold_and_override(self):
        self.connect()
        self.prepared(5)
        self.prepared(6, "WikiTTS", new=1)
        self.prepared(7)
        sp._fake_episode(self.db, self.cfg, 8, "Public", True, False, artist="WikiTTS")
        qc.save(self.cfg, "speech", {"results": {"5": {"signal": [qc.MAYBE_TTS, "Check voice"]}}})
        with self.db:
            self.db.execute("UPDATE episodes SET content_review=? WHERE pageid=5", (sp.REVIEW_APPROVED_CLEAN,))
        self.assertEqual(sp.hold_prepared_speech(self.cfg, self.db), 2)
        self.assertEqual(sp.hold_prepared_speech(self.cfg, self.db), 0)
        self.assertFalse(sp.pick_new_uploads(self.cfg, self.db))
        self.assertEqual(self.get(5)["archive_order"], 5)
        self.assertIn("Check voice", self.get(5)["content_flags_json"])
        self.assertEqual(self.get(6)["status"], sp.ST_REVIEW)
        self.assertEqual(self.get(7)["status"], sp.ST_PREPARED)
        self.assertEqual(self.get(8)["status"], sp.ST_PUBLISHED)
        with self.db:
            self.db.execute("UPDATE episodes SET content_scanned_at='2026-12-18' WHERE pageid=5")
        with patch.object(sp, "acquire_lock"):
            sp.cmd_review(self.cfg, "approve", 5, explicit=False)
        self.assertEqual(sp.hold_prepared_speech(self.cfg, self.db), 0)
        with self.db:
            self.db.execute("UPDATE episodes SET sha1=? WHERE pageid=5", ("d"*40,))
        self.assertEqual(sp.hold_prepared_speech(self.cfg, self.db), 1)

    def test_daily_batch_skips_speech_and_fills_runtime(self):
        self.connect()
        self.prepared(10, "WikiTTS")
        self.prepared(11)
        self.prepared(12, "WikiTTS", new=1)
        self.cfg.target_minutes_per_day = 2
        with self.db:
            self.db.execute("UPDATE episodes SET content_scanned_at='2026-12-18'")
        for pid in (10, 11, 12):
            (Path(self.cfg.prepared_audio_dir) / (str(pid) + ".mp3")).write_bytes(b"test")
        with patch.object(sp, "runtime_credit_for_archive_run", return_value=-120), \
                patch.object(sp, "publish_prepared", return_value=True) as publish, \
                patch.object(sp, "process_episode") as immediate:
            stats = sp.select_and_publish(self.cfg, None, self.db)
        immediate.assert_not_called()
        publish.assert_called_once_with(self.cfg, None, self.db, 11)
        self.assertEqual((stats["held"], stats["archive_published"]), (2, 1))
        self.assertEqual(self.get(10)["status"], sp.ST_REVIEW)
        self.assertEqual(self.get(12)["status"], sp.ST_REVIEW)

    def test_approval_keeps_new_findings(self):
        self.connect()
        self.prepared(14, "WikiTTS")
        self.assertEqual(sp.hold_prepared_speech(self.cfg, self.db), 1)
        result = dict(flags=["Other issue"], evidence=[], categories=[], scan_rev_id=None, summary="", article_class="")
        with patch.object(sp, "acquire_lock"), patch.object(
                sp, "refresh_article_association_for_publish", return_value=self.get(14)), \
                patch.object(sp, "evaluate_episode_content", return_value=result):
            self.assertEqual(sp.cmd_review(self.cfg, "approve", 14, explicit=False), 1)
        self.assertEqual(self.get(14)["status"], sp.ST_REVIEW)
        self.assertIn("Other issue", sp._review_flags(self.get(14)))

    def test_last_minute_signal(self):
        self.connect()
        self.prepared(9, new=1)
        def refreshed(cfg, session, conn, pid):
            with conn:
                conn.execute("UPDATE episodes SET commons_description='Narrated by DECtalk' WHERE pageid=?", (pid,))
            return self.get(pid)
        result = dict(flags=["Other issue"], evidence=[], categories=[], scan_rev_id=None, summary="", article_class="")
        with patch.object(sp, "refresh_article_association_for_publish", refreshed), \
             patch.object(sp, "evaluate_episode_content", return_value=result), \
             patch.object(sp, "refresh_article_for_publish") as publish:
            self.assertFalse(sp.publish_prepared(self.cfg, None, self.db, 9))
            publish.assert_not_called()
        self.assertEqual(self.get(9)["status"], sp.ST_REVIEW)
        self.assertEqual(len(sp._review_flags(self.get(9))), 2)
        self.assertFalse(self.get(9)["published_at"])
