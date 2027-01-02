import io
import json
import os
import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people as pp
import pawed_people_backfill as bf
import pawed_people_page as page
import vidsum_articles as va
from test_people import fake_wikidata, human
from test_people_backfill import ITEM, full


class Handler:
    def __init__(self):
        self.wfile, self.status, self.sent = io.BytesIO(), None, None

    def send_response(self, s):
        self.status = s

    def send_header(self, *a):
        pass

    def end_headers(self):
        pass

    def _json(self, body, status=200):
        self.sent = (status, body)


class Base(unittest.TestCase):
    def setUp(self):
        for path in (pp.STORE_PATH, bf.WD_PATH):
            if os.path.exists(path):
                os.remove(path)
        bf._CACHE = None
        bf._SEEN.clear()
        self.arts, self.items = [], []
        for d in (va.ART_DIR, va.TR_DIR):
            os.makedirs(d, exist_ok=True)

    def add(self, vid, *people, **art):
        a = full(vid, *people, **art)
        self.arts.append(a)
        self.items.append(dict(ITEM, slug=a["slug"], vid=vid))
        for d, name, body in ((va.ART_DIR, a["slug"], a), (va.TR_DIR, vid, {"transcript": "[0:00] hello"})):
            with open(os.path.join(d, name + ".json"), "w") as f:
                json.dump(body, f)

    def patched(self):
        return (mock.patch.object(va, "public_items", lambda: self.items), mock.patch.object(va, "_article_index", lambda: self.arts))

    def build(self):
        a, b = self.patched()
        with a, b:
            bf.build()
        return bf.cached()


    def request(self, path):
        h = Handler()
        a, b = self.patched()
        with a, b, mock.patch.object(va, "current_user", lambda x: {"admin": True}):
            va._people_get(h, path, {})
        return h.status, h.wfile.getvalue().decode()


class Build(Base):
    def test_pilot_episode_wins_over_index_episode(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        store = pp.empty_store()
        store["episodes"]["v1"] = {"slug": "s-v1", "show": "Show A", "mentions": pp.parse_mentions({"people": [{"en": "Avi Levi", "role": "guest", "sure": True}]})}
        pp._save_store(store)
        self.assertEqual(sorted(self.build()["people"]), ["avi-levi"])

    def test_appears_with_is_worked_out_for_the_page_being_shown(self):
        self.add("v1", ("Dana Cohen", "", "host"), ("Avi Levi", "", "guest"))
        self.build()
        self.assertEqual(bf.fill_with("dana-cohen")["with"], {"avi-levi": 1})
        self.assertEqual(bf.cached()["people"]["dana-cohen"]["with"], {})

    def test_network_error_is_not_cached(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        self.build()

        def broken(url):
            raise OSError("429")

        self.assertEqual(bf.lookup_some(5, fetch=broken, pause=0), 0)
        self.assertEqual(bf.load_wd(), {})

    def test_name_is_looked_up_once(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        self.build()
        fetch = fake_wikidata(human("Q1", "Dana Cohen"))
        self.assertEqual((bf.lookup_some(5, fetch=fetch, pause=0), bf.lookup_some(5, fetch=fetch, pause=0)), (1, 0))

    def test_request_before_first_build_says_building(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        for path in ("/vidsum/people", "/person/dana-cohen"):
            status, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertIn("building", body)
        self.assertIsNone(bf.cached())

    def test_built_pages_are_served(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        self.build()
        status, body = self.request("/person/dana-cohen")
        self.assertEqual(status, 200)
        self.assertNotIn("/api/vidsum/admin/people/quotes", body)   # quotes come from the articles now

    def test_list_shows_on_air_first_and_at_most_500_rows_with_a_name_filter(self):
        mk = lambda n, role: {"slug": n, "en": n, "he": "", "apps": [{"role": role}]}
        people = {"m%d" % i: mk("m%d" % i, "mentioned") for i in range(600)}
        people["zed"] = mk("zed", "guest")
        out = page.render_list(people)
        self.assertEqual(out.count('href="/person/'), 500)
        self.assertLess(out.index('/person/zed'), out.index('/person/m0'))
        self.assertEqual(page.render_list(people, q="ZE").count('href="/person/'), 1)

    def test_a_very_popular_person_page_stays_short(self):
        app = {"vid": "abcdefghijk", "slug": "e", "show": "S", "date": "", "title": "T", "title_en": "", "topics": [], "role": "mentioned",
               "line_en": "", "line_he": ""}
        p = {"en": "Dana Cohen", "he": "", "image": "", "links": {}, "apps": [app] * 300, "with": {"p%d" % i: 1 for i in range(90)}, "with_names": {}}
        out = page.render_person(p, [], [], "en")
        self.assertEqual((out.count('data-role="mentioned"'), out.count('href="/person/')), (100, 30))
        self.assertIn("Mentioned 300", out)


class Quotes(Base):
    def quotes(self, slug):
        a, b = self.patched()
        with a, b:
            bf.quotes_for_person(slug)

    def test_quotes_are_made_only_for_this_persons_episodes_up_to_ten(self):
        for i in range(12):
            self.add("v%02d" % i, ("Dana Cohen", "", "host"))
        self.add("vxx", ("Avi Levi", "", "guest"))
        self.build()
        asked = []
        with mock.patch.object(pp, "extract_quotes", lambda vid, *a: asked.append(vid) or []):
            self.quotes("dana-cohen")
        self.assertEqual(len(asked), 10)
        self.assertNotIn("vxx", asked)
        self.assertEqual(len(pp.load_store()["quotes"]), 10)
        self.assertFalse(pp._RUNNING.locked())

    def test_one_failed_episode_does_not_stop_the_rest(self):
        for i in range(3):
            self.add("v%02d" % i, ("Dana Cohen", "", "host"))
        self.build()

        def flaky(vid, *a):
            if vid == "v01":
                raise RuntimeError("no model")
            return []

        with mock.patch.object(pp, "extract_quotes", flaky):
            self.quotes("dana-cohen")
        self.assertEqual(sorted(pp.load_store()["quotes"]), ["v00", "v02"])

    def test_anonymous_post_is_403(self):
        h = Handler()
        with mock.patch.object(va, "current_user", lambda x: None):
            va.handle_post(h, "/api/vidsum/admin/people/quotes", {"slug": "dana-cohen"})
        self.assertEqual(h.sent[0], 403)
