"""Offline regression checks for the private quality dashboard and revision rules."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import spokenpod as sp
import spokenpod_qc as qc


class Quality(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = SimpleNamespace(data_dir=folder.name)

    def test_template_scope(self):
        raw = ("{{English spoken article|oldid=99110986|date=2007-01-10}}"
               "<nowiki>{{English spoken article|oldid=3456}}</nowiki>"
               "original upload log ?oldid=123456")
        self.assertEqual(qc.template_ids(raw), {99110986})
        self.assertFalse(qc.template_ids("{{Information|oldid=2345}}"))
        self.assertFalse(qc.template_ids("{{Spoken article|date={{other|oldid=42}}}}"))

    def test_permalink(self):
        url = "https://en.wikipedia.org/w/index.php?title=Example&oldid=65432"
        self.assertEqual(qc.template_ids("{{Spoken article|link_to_recorded_version=" +
                                         url + "}}"), {65432})
        self.assertFalse(qc.template_ids("{{Spoken article|date=[" + url + "&diff=31 date]}}"))
        self.assertIsNone(sp.enwiki_link_details(url + "&diff=31")[1])

    def test_conflict_and_wrong_page(self):
        page = dict(revisions=[dict(slots=dict(main=dict(
            content="{{English spoken article|oldid=1234}}")))])
        target = dict(ns=0, title="Song thrush", revisions=[
            dict(revid=1234, timestamp="2018-01-01T01:00:00Z")])
        def check(described=None, uploaded="2019-01-01"):
            return qc.recording_revision(page, "Song_thrush", described, uploaded,
                                         lambda rid: [target])
        self.assertEqual(check()[0], 1234)
        self.assertIsNone(check(6789))
        self.assertIsNone(check(uploaded="2017-01-01"))
        target["ns"] = 1
        self.assertIsNone(check())
        target.update(ns=0, title="Unrelated")
        self.assertIsNone(check())

    def test_transfer(self):
        raw = "{{original upload log}}\n* 2010-05-16 10:23 Author (18660437 bytes)"
        page = dict(revisions=[dict(slots=dict(main=dict(content=raw)))])
        cutoff = "2010-05-16T23:59:59Z"
        self.assertEqual(qc.transfer_cutoff(page, 18660437, cutoff), "2010-05-16T10:23:00Z")
        self.assertEqual(qc.transfer_cutoff(page, 12, cutoff), cutoff)
        desc = "Audio, read aloud by Jules Ismail."
        self.assertEqual(qc.transfer_reader("The original uploader was User", desc,
                                            "File:Article_Read_By_Jules_Ismail.ogg"), "Jules Ismail")
        self.assertIsNone(qc.transfer_reader("Reader", desc, "File:Article.ogg"))

    def test_talk_time(self):
        page = dict(revisions=[dict(slots=dict(main=dict(
            content="{{English spoken article|oldid=42}}")))])
        talk = dict(ns=1, title="Talk:Bird", revisions=[dict(revid=42, timestamp="2019-01-05")])
        def resolve(title):
            return qc.recording_revision(page, title, None, "2020-01-05", lambda rid: [talk],
                                         lambda stamp: (41, "2019-01-04"))
        self.assertEqual(resolve("Bird"), (41, "2019-01-04", "talk-timestamp"))
        self.assertIsNone(resolve("Other"))

    def test_audio(self):
        log = "silence_duration: 11.5\nSummary:\n I: -36.3 LUFS\n LRA: 5.2 LU\n Peak: 1.3 dBFS"
        result = qc.audio_metrics(log, 90)
        self.assertEqual(len(result["flags"]), 3)
        self.assertEqual(result["silence_s"], 11.5)
        self.assertRaises(IndexError, qc.audio_metrics, "no measurement", 9)
        quiet = qc.audio_metrics(log.replace("-36.3", "-inf"), 9)
        self.assertIsNone(quiet["lufs"])
        self.assertIn("very short", quiet["flags"])

    def test_compare(self):
        words = "a b c d e ".split() * 20
        self.assertEqual(qc.overlap(words, words), 100)
        self.assertEqual(qc.overlap(words, ["z"] * 100), 0)
        self.assertIsNone(qc.overlap(words, words[:4]))
        self.assertEqual(qc.prose(sp, "<p>One two</p><table><tr><td>omit</td></tr></table>"
                                      "<sup>23</sup><p>three</p>"), ["one", "two", "three"])
        with self.assertRaises(ValueError):
            qc.compare(sp, self.cfg, {"rev_id": 1}, {"revid": 1, "pageid": 7}, {"pageid": 9})

    def test_cache(self):
        r = dict(pageid=3, rev_id=4, article_title="Article")
        qc.save(self.cfg, "text-3", dict(baseline=4, title="Article", match=63))
        self.assertEqual(qc.text_record(self.cfg, r)["match"], 63)
        r["rev_id"] = 5
        self.assertFalse(qc.text_record(self.cfg, r))
        self.assertFalse((Path(self.cfg.data_dir) / "quality/text-3.json").exists())
        self.assertEqual(qc.read(self.cfg, "text-3")["match"], 63)

    def test_synthesis_evidence(self):
        for row in [
            dict(artist="Speaker: ElevenLabs Text-to-Speech Generator"),
            dict(commons_description="Narrated by DECtalk"),
            dict(commons_description="Dialect/Accent InfoField Microsoft Speech Synthesis Engine"),
            dict(commons_description="article converted with text2audio script"),
            dict(commons_description="Automatic transcription with Festival using a male voice"),
            dict(commons_title="File:Title (spoken by AI voice).mp3"),
            dict(commons_categories_json='["Category:Text-to-speech audio files"]'),
            dict(commons_categories_json=["Category:Spoken Wikipedia articles using English-language speech synthesis"]),
        ]:
            self.assertTrue(sp.speech_synthesis_source_reason(row), row)

    def test_subject_and_negation(self):
        for row in [
            dict(commons_categories_json=["Category:Festival Speech Synthesis System"]),
            dict(commons_description="This is NOT generated by AI voice."),
            dict(commons_title="File:Text-to-speech.ogg", artist="Jo"),
            dict(commons_description="A human reads the article on speech synthesis."),
        ]:
            self.assertEqual(qc.speech_signal(row), ("", ""))
        row = dict(commons_title="File:Alivetexttospeech.ogg")
        self.assertEqual(qc.speech_signal(row)[0], qc.MAYBE_TTS)
        self.assertFalse(sp.speech_synthesis_source_reason(row))
        self.assertEqual(qc.commons_speech(dict(title="x", imageinfo=[dict(extmetadata=[])])), ("", ""))

    def test_speech_queue(self):
        self.cfg.commons_api = ""
        row = dict(pageid=1, status="prepared", commons_title="File:Old.ogg", article_title="")
        def query(*args):
            return dict(query=dict(pages=[
                dict(pageid=1, title="File:Old.ogg", categories=[dict(title="Category:AI-generated voice")]),
                dict(pageid=2, title="File:New.ogg", imageinfo=[dict(mime="audio/ogg", size=800000,
                     extmetadata=dict(ImageDescription=dict(value="Narrated by <b>Piper TTS</b>")))])]))
        app = SimpleNamespace(api_get=query, article_key=sp.article_key)
        qc.save(self.cfg, "category", dict(missing={"New.ogg": "New"}))
        qc.save(self.cfg, "inventory", dict(missing=[]))
        qc.speech_batch(app, self.cfg, None, [row])
        qc.check_leads(app, self.cfg, None, [row])
        _, groups = qc.dashboard(self.cfg, [row])
        self.assertEqual(len(groups[qc.TTS]), 2)
        self.assertNotIn("Article audio leads", groups)
        self.assertEqual(row["status"], "prepared")

    def test_discovery(self):
        qc.save(self.cfg, "category", dict(missing={
            "En-Clip.ogg": "Clip", "Known.ogg": "Known", "New article.ogg": "New"}))
        qc.save(self.cfg, "inventory", dict(missing=[]))
        def query(*args):
            return {"query": {"pages": [
                dict(title="File:"+name, pageid=pid,
                     imageinfo=[dict(mime="audio/ogg", size=size)])
                for pid, name, size in [(1, "En-Clip.ogg", 900), (2, "Known.ogg", 900000),
                                        (3, "New article.ogg", 800000)]]}}
        app = SimpleNamespace(api_get=query, article_key=sp.article_key)
        self.cfg.commons_api = ""
        qc.check_leads(app, self.cfg, None, [dict(pageid=2)])
        self.assertEqual(list(qc.read(self.cfg, "leads")["results"]), ["3"])


if __name__ == "__main__":
    unittest.main()
