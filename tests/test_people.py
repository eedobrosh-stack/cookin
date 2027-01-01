import unittest

import helpers  # noqa: F401
import pawed_people as pp


class Mentions(unittest.TestCase):
    def test_host_becomes_creator_and_unknown_role_becomes_mentioned(self):
        out = pp.parse_mentions({"people": [{"en": "Dana Cohen", "role": "host"}, {"en": "Avi Levi", "role": "boss"}, {"role": "guest"}, "junk"]})
        self.assertEqual([(m["en"], m["role"]) for m in out], [("Dana Cohen", "creator"), ("Avi Levi", "mentioned")])

    def test_garbage_reply_is_empty_not_a_crash(self):
        for res in (None, [], {}, {"people": "x"}):
            self.assertEqual(pp.parse_mentions(res), [])

    def test_mentioned_line_is_neutral_unless_cleared(self):
        m = {"role": "mentioned", "line_en": "Accused of fraud", "context_en": "the election"}
        self.assertEqual(pp.shown_line(dict(m, sensitive=True), "en"), "Discussed in the context of the election")
        self.assertEqual(pp.shown_line(m, "en"), "Discussed in the context of the election")
        self.assertEqual(pp.shown_line(dict(m, sensitive=False, line_en="Announced a new chip"), "en"), "Announced a new chip")
        self.assertEqual(pp.shown_line({"role": "mentioned", "context_he": ""}, "he"), "הוזכר בפרק")

    def test_prompt_carries_the_whole_article(self):
        a = {"title": "T", "channel": "Show", "blocks": [{"text": "x" * 9000}, {"text": "THE-END"}]}
        self.assertIn("THE-END", pp._prompt(a, "desc", "author"))


if __name__ == "__main__":
    unittest.main()


class Priority(unittest.TestCase):
    def test_people_work_waits_behind_articles_and_translation(self):
        import vidsum_articles as va
        self.assertLess(va._http_rank("article"), va._http_rank("reels"))
        self.assertLess(va._http_rank("reels"), va._http_rank("people-quotes"))
        self.assertLess(va._http_rank(None), va._http_rank("people"))
