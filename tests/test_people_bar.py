"""The five failures the 2026-01-02 sample review found."""
import unittest

import helpers  # noqa: F401
import pawed_people as pp
import pawed_people_page as page
from test_people import build


def ep(vid, show, *people):
    return (vid, {"slug": "s-" + vid, "show": show, "date": "2026-12-01", "title": "T " + vid, "topics": ["פוליטיקה"],
                  "mentions": pp.parse_mentions({"people": [dict({"en": en, "he": he, "role": role, "sure": True}, **extra)
                                                            for en, he, role, extra in people]})})


WD = {"alice wang": {"qid": "Q1", "image": "https://upload.wikimedia.org/x.jpg", "image_credit": "A, CC", "links": {}}}


def mentioned_only():
    return build(ep("v1", "A", ("Alice Wang", "אליס וואנג", "mentioned", {"context_en": "a security inquiry", "sensitive": False,
                                                                           "line_en": "Under suspicion"})), wd=WD, counts={"alice wang": 3})


class Bar(unittest.TestCase):
    def test_mentioned_line_says_only_that_the_person_was_mentioned(self):
        a = mentioned_only()["alice-wang"]["apps"][0]
        self.assertEqual((a["line_en"], a["line_he"]), ("Mentioned in this episode", "הוזכר בפרק"))

    def test_mentioned_only_page_has_no_photo_and_does_not_say_they_talk(self):
        p = mentioned_only()["alice-wang"]
        self.assertEqual(p["image"], "")
        for lang, good, bad in (("en", "Comes up in", "Talks "), ("he", "עולה בנושאים", "מדברים על")):
            out = page.render_person(p, [], [], lang)
            self.assertIn(good, out)
            self.assertNotIn(bad, out)

    def test_spellings_with_one_hebrew_name_are_one_page_within_a_show(self):
        out = build(ep("v1", "A", ("Gili Biman", "גילי בימן", "creator", {})), ep("v2", "A", ("Gili Byman", "גילי בימן", "creator", {})))
        self.assertEqual(len(out), 1)
        p = next(iter(out.values()))
        self.assertEqual((len(p["apps"]), p["keys"]), (2, ["gili biman", "gili byman"]))
        store = dict(pp.empty_store(), quotes={"v2": [{"key": "gili byman", "text": "q", "ts": "0:01"}]})
        self.assertEqual(len(pp.person_media(p, store)[0]), 1)

    def test_one_hebrew_name_on_two_shows_stays_two_pages(self):
        out = build(ep("v1", "A", ("Gili Biman", "גילי בימן", "creator", {})), ep("v2", "B", ("Gili Byman", "גילי בימן", "creator", {})))
        self.assertEqual(len(out), 2)

    def test_two_spellings_in_one_episode_are_one_appearance(self):
        out = build(ep("v1", "A", ("Gili Biman", "גילי בימן", "mentioned", {}), ("Gili Byman", "גילי בימן", "creator", {})))
        self.assertEqual([a["role"] for p in out.values() for a in p["apps"]], ["creator"])

    def test_one_wikidata_person_under_two_spellings_is_one_page(self):
        wd = {k: {"qid": "Q9"} for k in ("avigdor lieberman", "avigdor liberman")}
        out = build(ep("v1", "A", ("Avigdor Lieberman", "", "mentioned", {})), ep("v2", "B", ("Avigdor Liberman", "", "mentioned", {})),
                    wd=wd, counts={"avigdor lieberman": 5})
        self.assertEqual([len(p["apps"]) for p in out.values()], [2])

    def test_model_is_told_an_absent_host_did_not_appear(self):
        self.assertIn("absent from this episode", pp._prompt({}, "", ""))
