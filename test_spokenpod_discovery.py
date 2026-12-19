"""Offline checks for independent archive discovery."""
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import spokenpod as sp
import spokenpod_discovery as d


class Discovery(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(sp.SCHEMA)
        self.addCleanup(self.conn.close)
        self.cfg = SimpleNamespace(archive_duration_center_seconds=954,
                                   epoch_override="2026-01-01T00:00:00Z",
                                   categories=["Category:Example"], commons_api="commons",
                                   enwiki_api="wiki")
        self.item = dict(pid=3, file="File:Foo.ogg", article="Foo", revision=777,
                         linked=True, listed=True, multiple=False, sha="f"*40, size=400000,
                         duration=940, mime="audio/ogg", license="CC BY-SA 4.0",
                         artist="Jo", description="A spoken Wikipedia reading of Foo", signal=["", ""])

    def test_retained_after_scan(self):
        sp.meta_set(self.conn, sp.RUNTIME_CREDIT_KEY, "45")
        self.assertEqual(d.enroll(sp, self.cfg, self.conn, [self.item]), [3])
        with patch.object(sp, "api_get", return_value={"query": {"categorymembers": []}}):
            sp.scan_categories(self.cfg, None, self.conn)
        row = self.conn.execute("SELECT * FROM episodes").fetchone()
        self.assertEqual((row["status"], row["archive_order"], row["is_new_upload"]),
                         (sp.ST_DISCOVERED, 1, 0))
        self.assertEqual(sp.meta_get(self.conn, sp.RUNTIME_CREDIT_KEY), "45")
        other = dict(self.item, pid=4, article="Another", file="File:other.ogg")
        self.assertEqual(d.enroll(sp, self.cfg, self.conn, [self.item, other]), [])
        self.assertEqual(d.enroll(sp, self.cfg, self.conn, [dict(other, sha="a"*40, article="FOO")]), [])
        result = dict(article=None, evidence=dict(issues=[]))
        d.preserve_reference(sp, self.conn, 3, result)
        self.assertEqual(result["article"], "Foo")
        result["article"] = "Other"
        d.preserve_reference(sp, self.conn, 3, result)
        self.assertEqual(result["audit"], sp.ASSOCIATION_NEEDS_REVIEW)

    def test_legacy_title(self):
        self.assertEqual(d.work_key(sp, "File:Pope Linus Spoken Version.ogg"), "pope linus")
        self.assertEqual(d.work_key(sp, "En-Pope Linus-article.ogg"), "pope linus")
        self.assertEqual(d.work_key(sp, "Pope_Linus"), "pope linus")

    def test_gates(self):
        for changes in [dict(duration=3), dict(signal=["Possible text-to-speech", "Clue"]),
                        dict(description="Pronunciation of Foo"), dict(license="unknown"),
                        dict(multiple=True), dict(sha=""), dict(linked=False, listed=False)]:
            self.assertFalse(d.eligible(sp, dict(self.item, **changes), sampled=True))
        for changes in [dict(linked=False), dict(listed=False), dict(duration=40)]:
            item = dict(self.item, **changes)
            self.assertFalse(d.eligible(sp, item))
            self.assertTrue(d.eligible(sp, item, sampled=True))

    def test_source_verification(self):
        raw = "<!--{{Spoken Wikipedia|Wrong.ogg}}-->{{Spoken Wikipedia|1=foo.ogg|date=2020}}"
        self.assertEqual(list(d.template_files(raw)), ["Foo.ogg"])
        cat = sp.parse_spoken_articles_catalog("* [[:File:Foo.ogg|Foo]]")
        self.assertEqual(cat["foo.ogg"][0]["file"], "Foo.ogg")
        article = dict(title="Foo", ns=0, revisions=[dict(revid=21, slots=dict(main=dict(content=raw)))])
        page = dict(title="File:Foo.ogg", pageid=3, imageinfo=[dict(duration=55)])
        with patch.object(sp, "api_get", side_effect=[dict(query=dict(pages=[p])) for p in (article, page)]):
            result, = d.verify(sp, self.cfg, None, [dict(file="Foo.ogg", article="Foo")], cat)
        self.assertTrue(result["linked"] and result["listed"])
        self.assertEqual(result["revision"], 21)

    def test_credit(self):
        self.assertEqual(d.credited_reader({}, "Article read aloud by Jules Ismail."), "Jules Ismail")
        self.assertIsNone(d.credited_reader({}, "The article was uploaded by Someone."))


if __name__ == "__main__":
    unittest.main()
