import io
import json
import os
import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people as pp
import vidsum_articles as va
from test_people import feed


class Passes(unittest.TestCase):
    def setUp(self):
        if os.path.exists(pp.STORE_PATH):
            os.remove(pp.STORE_PATH)
        self.items = feed("en", shows=1, eps=2)
        for d in (va.ART_DIR, va.TR_DIR):
            os.makedirs(d, exist_ok=True)
        for i in self.items:
            with open(os.path.join(va.ART_DIR, i["slug"] + ".json"), "w") as f:
                json.dump({"slug": i["slug"], "vid": i["vid"], "title": "T", "channel": "Show"}, f)
            with open(os.path.join(va.TR_DIR, i["vid"] + ".json"), "w") as f:
                json.dump({"transcript": "[0:00] hello"}, f)
        self.calls = []

    def run_with(self, quotes):
        def mentions(article, description="", feed_author=""):
            self.calls.append("names")
            return pp.parse_mentions({"people": [{"en": "Dana Cohen", "role": "creator", "sure": True}]})

        with mock.patch.object(va, "public_items", lambda: self.items), mock.patch.object(va, "_article_index", lambda: []), \
                mock.patch.object(pp, "extract_mentions", mentions), mock.patch.object(pp, "extract_quotes", quotes), \
                mock.patch.object(pp, "wikidata_match", lambda n: None):
            pp.run_pilot()
        return pp.load_store()

    def test_all_names_come_before_any_quotes(self):
        store = self.run_with(lambda *a: self.calls.append("quotes") or [])
        self.assertEqual(self.calls, ["names", "names", "quotes", "quotes"])
        self.assertEqual(pp.report(store)["quotes_done"], 2)

    def test_a_failed_quote_call_keeps_the_episode_and_is_retried_alone(self):
        def broken(*a):
            raise RuntimeError("luna unreachable")

        store = self.run_with(broken)
        self.assertEqual((len(store["episodes"]), len(store["quotes"]), pp.report(store)["errors"]), (2, 0, 2))
        store = self.run_with(lambda *a: [])
        self.assertEqual((self.calls.count("names"), len(store["quotes"]), pp.report(store)["errors"]), (2, 2, 0))

    def test_transcript_goes_in_small_pieces(self):
        asked = []
        with mock.patch.object(pp, "_ask", lambda *a: asked.append(a) or {}):
            pp.extract_quotes("v", "[0:00] word " * 2500, [{"en": "Dana Cohen", "role": "creator", "sure": True}])
        self.assertEqual(len(asked), 3)

    def test_people_calls_have_a_shorter_time_limit(self):
        seen = []

        def reply(req, timeout=None):
            seen.append(timeout)
            return io.BytesIO(b'{"content":[{"type":"text","text":"{}"}],"usage":{}}')

        with mock.patch.object(va, "secret", lambda n: "k"), mock.patch.object(va.urllib.request, "urlopen", reply):
            with va.tok_ctx("people-quotes", "v"):
                va._luna("p")
            va._luna("p")
        self.assertEqual(seen, [600, 1800])

    def test_people_calls_log_when_they_get_a_model_slot(self):
        lines = []
        reply = lambda *a, **k: io.BytesIO(b'{"content":[{"type":"text","text":"{}"}],"usage":{}}')
        with mock.patch.object(va, "secret", lambda n: "k"), mock.patch.object(va.urllib.request, "urlopen", reply), \
                mock.patch.object(va, "log", lines.append):
            with va.tok_ctx("people", "v1"):
                va._luna("p")
            va._luna("p")
        self.assertEqual(lines, ["people v1: got a model slot after 0s"])


class NeutralOnAir(unittest.TestCase):
    def test_creator_and_guest_lines_with_accusations_are_neutral_too(self):
        m = {"role": "creator", "sensitive": True, "line_en": "Accused the unit of spin", "line_he": "האשים", "context_en": "home robots",
             "context_he": "רובוטים ביתיים"}
        self.assertEqual(pp.shown_line(m, "en"), "Talked about home robots")
        self.assertEqual(pp.shown_line(dict(m, role="guest"), "he"), "דיבר/ה על רובוטים ביתיים")
        self.assertEqual(pp.shown_line(dict(m, context_en=""), "en"), "Took part in this episode")
        self.assertEqual(pp.shown_line(dict(m, sensitive=False), "en"), "Accused the unit of spin")

    def test_model_is_told_to_flag_accusations_the_person_makes(self):
        self.assertIn("made by them or about them", pp._prompt({}, "", ""))


class Redo(Passes):
    def test_episodes_read_under_an_older_rule_are_read_again(self):
        store = self.run_with(lambda *a: [])
        for e in store["episodes"].values():
            e.pop("v")
        pp._save_store(store)
        self.run_with(lambda *a: self.calls.append("quotes") or [])
        self.assertEqual((self.calls.count("names"), self.calls.count("quotes")), (4, 0))
        self.run_with(lambda *a: [])
        self.assertEqual(self.calls.count("names"), 4)


# Redo reuses the fixture only; Passes' own tests must not run twice
for _name in [n for n in dir(Passes) if n.startswith("test_")]:
    setattr(Redo, _name, None)
