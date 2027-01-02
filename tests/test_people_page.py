import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people_page as page
import vidsum_articles as va

APP = {"vid": "abcdefghijk", "slug": "ep-one", "show": "Show A", "date": "2026-12-01", "title": "פרק", "title_en": "Episode one", "topics": ["טכנולוגיה"],
       "role": "guest", "line_en": "Said things", "line_he": "אמר דברים"}
P = {"slug": "dana-cohen", "key": "dana cohen", "en": "Dana Cohen", "he": "דנה כהן", "qid": None, "image": "", "image_credit": "", "links": {},
     "apps": [APP], "with": {}, "with_names": {}}


class Render(unittest.TestCase):
    def test_empty_sections_hidden_and_text_escaped(self):
        h = page.render_person(dict(P, en="<script>x</script>"), quotes=[], reels=[], lang="en")
        self.assertNotIn("<script>x", h)
        for heading in ("In their words", "Best moments", "Appears with"):
            self.assertNotIn(heading, h)
        self.assertIn("Appearances", h)

    def test_hebrew_is_rtl_and_page_is_noindex(self):
        h = page.render_person(P, quotes=[], reels=[], lang="he")
        self.assertIn('dir="rtl"', h)
        self.assertIn('content="noindex', h)
        self.assertIn("דנה כהן", h)

    def test_quote_plays_from_its_second_and_shows_translation(self):
        q = {"key": "dana cohen", "text_en": "a quote", "text_he": "ציטוט", "ts": "1:05", "vid": "abcdefghijk", "slug": "ep-one", "show": "Show A", "kind": "yt"}
        h = page.render_person(P, quotes=[q], reels=[], lang="he")
        self.assertIn("watch?v=abcdefghijk&amp;t=65s", h)
        self.assertIn("ציטוט", h)
        self.assertIn("/vidsum/article/ep-one", page.render_person(P, quotes=[dict(q, kind="rss")], reels=[], lang="en"))


class Handler:
    def __init__(self):
        self.status, self.body, self.headers = None, b"", {}
        self.wfile = self

    def send_response(self, code):
        self.status = code

    def send_header(self, *a):
        pass

    def end_headers(self):
        pass

    def write(self, b):
        self.body += b

    def _json(self, obj, code=200):
        self.status, self.obj = code, obj


class Routes(unittest.TestCase):
    def test_non_admin_gets_nothing(self):
        with mock.patch.object(va, "current_user", lambda h: None):
            for path in ("/person/dana-cohen", "/vidsum/people"):
                h = Handler()
                self.assertTrue(va.handle_get(h, path, {}))
                self.assertEqual(h.status, 404)
            h = Handler()
            self.assertTrue(va.handle_post(h, "/api/vidsum/admin/people/pilot", {}))
            self.assertEqual(h.status, 403)

    def test_admin_sees_the_list_and_can_start_the_pilot(self):
        import pawed_people as pp
        with mock.patch.object(va, "current_user", lambda h: {"id": "a", "admin": True}), mock.patch.object(pp, "run_pilot") as run:
            h = Handler()
            va.handle_get(h, "/vidsum/people", {})
            self.assertEqual(h.status, 200)
            h = Handler()
            va.handle_post(h, "/api/vidsum/admin/people/pilot", {})
            self.assertEqual(h.obj, {"ok": True})
            h = Handler()
            va.handle_get(h, "/person/nobody", {})
            self.assertEqual(h.status, 404)
