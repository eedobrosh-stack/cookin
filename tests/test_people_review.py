import os
import tempfile
import threading
import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people as pp
import vidsum_articles as va
from test_people import build, ep, fake_wikidata, feed, human

WD = {"dana cohen": {"qid": "Q1", "image": "https://upload.wikimedia.org/x.jpg", "image_credit": "Jo, CC", "links": {"x": "https://x.com/danac"}}}


class Review(unittest.TestCase):
    def test_c1_name_only_wikidata_match_never_merges_or_decorates_people_on_air(self):
        out = build(ep("A", ("Dana Cohen", "guest")), ep("B", ("Dana Cohen", "guest")), wd=WD)
        self.assertEqual(len(out), 2)
        self.assertEqual([(p["qid"], p["image"], p["links"]) for p in out.values()], [(None, "", {})] * 2)

    def test_c1_a_matching_link_in_the_description_corroborates(self):
        a, b = ep("A", ("Dana Cohen", "guest")), ep("B", ("Dana Cohen", "guest"))
        for _, e in (a, b):
            e["mentions"][0]["links"] = {"x": "https://x.com/DanaC"}
        out = build(a, b, wd=WD)
        self.assertEqual([(p["qid"], len(p["apps"])) for p in out.values()], [("Q1", 2)])

    def test_c1_obscure_namesake_is_not_a_match(self):
        e = human("Q1", "Dana Cohen")
        e["sitelinks"] = {"enwiki": {}}
        self.assertIsNone(pp.wikidata_match("Dana Cohen", fetch=fake_wikidata(e)))

    def test_i1_unsure_second_host_blocks_reel_ownership(self):
        m = [{"en": "Dana Cohen", "role": "creator", "sure": True}, {"en": "Avi Levi", "role": "creator", "sure": False}]
        self.assertIsNone(pp.reel_owner(m, "host"))

    def test_i2_someone_elses_handle_is_not_attached(self):
        self.assertEqual(pp.links_from_description("https://x.com/jordancohen", "Dan Cohen"), {})
        self.assertEqual(pp.links_from_description("https://x.com/nationalinstitute", "Li Na"), {})

    def test_i3_a_show_named_after_its_creator_keeps_the_page(self):
        v, e = ep("Lex Fridman", ("Lex Fridman", "creator"))
        e["mentions"][0]["kind"] = "person"
        self.assertEqual(list(build((v, e))), ["lex-fridman"])

    def test_i4_title_or_initial_does_not_make_a_full_name(self):
        for name in ("Rabbi Dana", "Professor Avi", "Dana C.", "ד״ר דנה", "הרב יוסף"):
            self.assertEqual(build(ep("A", (name, "guest"))), {}, name)

    def test_i5_non_persons_are_dropped(self):
        out = pp.parse_mentions({"people": [{"en": "Goldman Sachs", "role": "guest", "kind": "other"}, {"en": "Dana Cohen", "kind": "person"}]})
        self.assertEqual([m["en"] for m in out], ["Dana Cohen"])
        self.assertEqual(build(ep("A", ("The Daily", "creator"))), {})
        self.assertIn('"kind"', pp._prompt({}, "", ""))

    def test_i7_time_is_active_time_and_hidden_episodes_are_not_counted(self):
        v, e = ep("A", ("Dana Cohen", "guest"))
        store = dict(pp.empty_store(), episodes={v: e}, run={"seconds": 40, "started": 1.0, "finished": 100000.0})
        self.assertEqual((pp.report(store, set())["pages"], pp.report(store)["seconds"]), (0, 40))

    def test_i7_a_crash_outside_an_episode_is_recorded(self):
        with mock.patch.object(va, "public_items", side_effect=OSError("disk full")):
            pp.run_pilot()
        self.assertIn("disk full", pp.load_store()["run"]["failed"])
        self.assertFalse(pp.report(pp.load_store())["running"])

    def test_people_call_runs_while_the_three_article_writers_are_busy(self):
        import io
        gate, done = va._WriteGate(4), threading.Event()
        for _ in range(3):
            gate.acquire(0)

        def call():
            with va.tok_ctx("people", "v"):
                va._luna("p")
            done.set()

        reply = lambda *a, **k: io.BytesIO(b'{"content":[{"type":"text","text":"{}"}],"usage":{}}')
        with mock.patch.object(va, "LUNA_HTTP", gate), mock.patch.object(va, "secret", lambda n: "k"), \
                mock.patch.object(va.urllib.request, "urlopen", reply):
            threading.Thread(target=call, daemon=True).start()
            self.assertTrue(done.wait(2))

    def test_i9_mention_counts_use_public_episodes_only(self):
        arts = [{"vid": v, "ent": {"people": [{"en": "Elon Musk"}]}} for v in ("pub", "priv1", "priv2")]
        with mock.patch.object(va, "_article_index", lambda: arts):
            self.assertEqual(pp.archive_counts({"pub"}), {"elon musk": 1})

    def test_risky_reel_is_not_put_on_a_persons_page(self):
        m = [{"en": "Dana Cohen", "role": "creator", "sure": True}]
        gems = [{"r": "host", "cs": 5, "t": "a", "risk": "accusation"}, {"r": "host", "cs": 9, "t": "b"}]
        self.assertEqual([r["start"] for r in pp.reels_for(gems, m)], [9])


if __name__ == "__main__":
    unittest.main()
