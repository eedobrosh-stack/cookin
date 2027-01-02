import json
import os
import unittest

import helpers  # noqa: F401
import pawed_people as pp
import pawed_people_backfill as bf
import pawed_people_page as page
import vidsum_articles as va
from test_people import build, ep
from test_people_cache import Base
from test_people_page import APP, P

ITEM = {"vid": "abcdefghijk", "slug": "ep-one", "title": "כותרת", "title_en": "Episode one", "lead": "סוד", "lead_en": "SECRETLEAD", "lang": "he",
        "topic": "טכנולוגיה", "released": "2026-12-01 10:00:00", "image": "https://img.example/a.jpg", "kind": "yt", "channel": "Show A"}


class Merge(unittest.TestCase):
    def test_one_full_name_on_two_shows_is_one_page(self):
        out = build(ep("A", ("Dana Cohen", "creator")), ep("B", ("Dana Cohen", "guest")))
        self.assertEqual([len(p["apps"]) for p in out.values()], [2])

    def test_mentions_matched_on_wikidata_join_the_on_air_page_without_giving_it_a_face(self):
        wd = {"dana cohen": {"qid": "Q1", "image": "https://upload.wikimedia.org/x.jpg"}}
        out = build(ep("A", ("Dana Cohen", "guest")), ep("B", ("Dana Cohen", "mentioned")), wd=wd, counts={"dana cohen": 3})
        self.assertEqual([(len(p["apps"]), p["image"], p["qid"]) for p in out.values()], [(2, "", None)])


class Look(unittest.TestCase):
    def test_appearance_is_a_site_card_with_the_picture_and_no_summary_the_page_may_not_show(self):
        app = dict(APP, line_en="Took part in this episode")
        h = page.render_person(dict(P, apps=[app]), [], [], "en", cards={"abcdefghijk": ITEM})
        self.assertIn('class="ep" data-role="guest" href="/vidsum/article/ep-one?lang=en"', h)
        self.assertIn('src="https://img.example/a.jpg"', h)
        self.assertIn("\U0001F1EE\U0001F1F1", h)
        self.assertNotIn("SECRETLEAD", h)

    def test_youtube_episode_without_a_picture_uses_its_thumbnail(self):
        h = page.render_person(P, [], [], "en", cards={"abcdefghijk": dict(ITEM, image="")})
        self.assertIn('src="https://i.ytimg.com/vi/abcdefghijk/mqdefault.jpg"', h)

    def test_pages_are_yellowish_in_dark_mode_too(self):
        h = page.render_person(P, [], [], "en")
        self.assertGreater(h.rindex("--bg:#fdf6dd"), h.index("prefers-color-scheme:dark"))

    def test_creator_has_the_show_country_flag_on_the_list_and_others_do_not(self):
        mk = lambda slug, role: {"slug": slug, "en": slug, "he": "", "apps": [dict(APP, role=role)]}
        h = page.render_list({"cr": mk("cr", "creator"), "gu": mk("gu", "guest")}, {}, cards={"abcdefghijk": dict(ITEM, lang="en", afc="GB")})
        self.assertIn("\U0001F1EC\U0001F1E7 cr</a>", h)
        self.assertIn(">gu</a>", h)


class Reels(Base):
    def test_creator_gets_the_reels_of_their_own_moments_only(self):
        gems = [{"r": "host", "cs": 30, "t": "רגע", "te": "Host moment"}, {"r": "guest", "cs": 60, "te": "Guest moment"}]
        self.add("abcdefghijk", ("Dana Cohen", "", "host"), ("Avi Levi", "", "guest"))
        store = pp.empty_store()
        store["reels"]["abcdefghijk"] = []                     # an episode the pilot read and found nothing in
        with open(os.path.join(va.ART_DIR, "s-abcdefghijk.json"), "w") as f:
            json.dump(dict(self.arts[0], reels=gems, kind="yt", vid="abcdefghijk"), f)
        pp._save_store(store)
        self.build()
        status, body = self.request("/person/dana-cohen")
        self.assertIn("רגע", body)
        self.assertIn("t=30s", body)
        self.assertNotIn("t=60s", self.request("/person/avi-levi")[1])
