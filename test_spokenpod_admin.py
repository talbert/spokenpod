"""Offline tests of the SSH listening review. Never invoke the live importer."""
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import spokenpod_admin as admin
import spokenpod_qc as qc


class ListeningReview(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_dir = temp.name
        config = Path(temp.name) / "config.ini"
        config.write_text("[paths]\ndata_dir = %s\nweb_dir = %s\n" % (temp.name, temp.name))
        self.app = admin.Admin(str(config))
        with closing(sqlite3.connect(self.app.paths["catalog"])) as db:
            db.execute("CREATE TABLE episodes(pageid INTEGER PRIMARY KEY)")
        self.lead = dict(pid=33, wikidata="Q51", sha="f"*40, article="Example",
                         file="File:Example.ogg", artist="Reader", duration=131,
                         description="Spoken article", license="CC0")
        self.refresh()

    def refresh(self):
        qc.save(self, "wikidata-leads", dict(results={"33": self.lead}))

    def act(self, keys, result=0):
        with patch.object(admin, "ask", side_effect=keys), patch.object(admin, "pause"), \
                patch.object(self.app, "podcast_command", return_value=result) as command, \
                redirect_stdout(StringIO()):
            self.app.wikidata_menu()
            return command

    def test_defer_reject_restore_and_new_audio(self):
        self.act(["1", "d", "0"]).assert_not_called()
        self.refresh()
        self.assertEqual(self.app.wikidata_items()[0]["decision"], "Deferred")
        self.act(["d", "1", "r", "y", "0"]).assert_not_called()
        self.assertEqual(self.app.wikidata_items()[0]["decision"], "Rejected")
        self.act(["r", "1", "u", "0"])
        self.assertEqual(self.app.wikidata_items()[0]["decision"], "Pending")
        self.act(["1", "r", "y", "0"])
        self.lead["sha"] = "a"*40
        self.refresh()
        self.assertEqual(self.app.wikidata_items()[0]["decision"], "Pending")

    def test_approval_confirmation_and_failure(self):
        self.act(["1", "a", "n", "r", "n", "0", "0"]).assert_not_called()
        command = self.act(["/", "Q51", "1", "a", "yes", "0"], result=2)
        command.assert_called_once_with("import-reviewed", "33", "Q51", "f"*40)
        self.assertEqual(self.app.wikidata_items()[0]["decision"], "Pending")
        with closing(sqlite3.connect(self.app.paths["catalog"])) as db:
            db.execute("INSERT INTO episodes VALUES (33)")
            db.commit()
        self.assertEqual(self.app.wikidata_items(), [])

    def test_playback_validates_source_and_hash(self):
        url = "https://upload.wikimedia.org/wikipedia/commons/Example.ogg"
        info = dict(sha1="f"*40, url=url+"?tracking=1", derivatives=[
            dict(type="audio/mpeg", src=url+".mp3"),
            dict(type="audio/mpeg", src="https://example.org/example.mp3")])
        response = dict(query=dict(pages=[dict(pageid=33, videoinfo=[info])]))
        self.assertEqual(admin.playback_links(response, self.lead),
                         [("MP3", url+".mp3"), ("Original", url)])
        info["sha1"] = "a"*40
        self.assertEqual(admin.playback_links(response, self.lead), [])
