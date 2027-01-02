import unittest

import helpers  # noqa: F401
import pawed_people as pp
import pawed_people_backfill as bf
import pawed_people_page as page


def pilot(vid, *people):
    return vid, {"mentions": pp.parse_mentions({"people": [{"en": en, "he": he, "role": role, "sure": True} for en, he, role in people]})}


def art(vid, *people, llm=True):
    return {"vid": vid, "slug": "s-" + vid, "ent": {"llm": llm, "people": [{"en": en, "he": he, "role": role} for en, he, role in people]}}


class Compare(unittest.TestCase):
    def test_compare_counts_missed_and_wrongly_promoted(self):
        store = {"episodes": dict([pilot("v1", ("Dana Cohen", "", "creator"), ("Avi Levi", "", "guest"))])}
        index = [art("v1", ("Dana Cohen", "", "host"), ("Avi Levi", "", "mentioned"), ("Noa Bar", "", "guest"))]
        self.assertEqual(bf.compare(store, index), {"episodes": 1, "pilot_on_air": 2, "found_pct": 50, "index_on_air": 2, "wrong_pct": 50})

    def test_compare_matches_by_hebrew_name_and_skips_unindexed_articles(self):
        store = {"episodes": dict([pilot("v1", ("Gili Biman", "גילי בימן", "creator")), pilot("v2", ("Dana Cohen", "", "creator"))])}
        index = [art("v1", ("Gili Byman", "גילי בימן", "host")), art("v2", llm=False)]
        self.assertEqual(bf.compare(store, index), {"episodes": 1, "pilot_on_air": 1, "found_pct": 100, "index_on_air": 1, "wrong_pct": 0})

    def test_list_shows_the_index_check(self):
        check = {"episodes": 70, "pilot_on_air": 120, "found_pct": 93, "index_on_air": 118, "wrong_pct": 4}
        out = page.render_list({}, {"done": 70}, check)
        self.assertIn("Index check", out)
        for value in ("70", "120", "93", "118", "4"):
            self.assertIn("<td>%s</td>" % value, out)
