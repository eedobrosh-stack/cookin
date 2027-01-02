import unittest

import helpers  # noqa: F401
import pawed_people_backfill as bf
import pawed_people_page as page


def q(text, speaker, ts="15:56"):
    return {"type": "quote", "text": text, "speaker": speaker, "ts": ts}


ART = {"slug": "ep", "vid": "abcdefghijk", "url": "https://www.youtube.com/watch?v=abcdefghijk",
       "blocks": [{"type": "p", "text": "x"}, q("בלי בגידות העולם משעמם", "דניאלה לונדון דקל, על בגידות"), q("משפט של אחר", "ירון לונדון, על אגו")],
       "en": {"blocks": [q("Without affairs the world is dull", "Daniela London Dekel, on affairs"), q("Other line", "Yaron London, on ego")]}}


def person(role="guest"):
    return {"en": "Daniela London Dekel", "he": "דניאלה לונדון דקל", "image": "", "links": {}, "with": {}, "keys": [],
            "apps": [{"role": role, "vid": "v1", "slug": "ep", "show": "Show", "title": "כותרת הפרק", "title_en": "Episode title", "date": "2026-12-30"}]}


class Highlights(unittest.TestCase):
    def test_the_articles_highlighted_statement_goes_to_its_speaker_in_both_languages(self):
        got = bf.highlights(person(), lambda slug: ART)
        self.assertEqual([(x["text_he"], x["text_en"], x["ts"]) for x in got], [("בלי בגידות העולם משעמם", "Without affairs the world is dull", "15:56")])

    def test_a_shared_surname_or_a_single_name_is_not_the_speaker(self):
        art = {"blocks": [q("a", "לונדון, על משהו"), q("b", "דקל"), q("c", "")]}
        self.assertEqual(bf.highlights(person(), lambda slug: art), [])

    def test_someone_only_talked_about_gets_no_quotes_and_a_bad_article_is_skipped(self):
        self.assertEqual(bf.highlights(person("mentioned"), lambda slug: ART), [])

        def gone(slug):
            raise OSError("gone")
        self.assertEqual(bf.highlights(person(), gone), [])
        self.assertEqual(bf.highlights(person(), lambda slug: {"blocks": ["junk", None, {"type": "quote"}], "en": "junk"}), [])

    def test_the_box_carries_the_episode_title_and_release_date(self):
        got = bf.highlights(person(), lambda slug: ART)
        h = page.render_person(person(), got, [], "en")
        self.assertIn('<blockquote class="pull">', h)
        self.assertIn("Without affairs the world is dull", h)
        box = h.split('<blockquote class="pull">')[1].split("</blockquote>")[0]
        self.assertIn("Episode title", box)
        self.assertIn("2026-12-30", box)
        self.assertIn("t=956s", box)
        self.assertNotIn("Get quotes", h)
        self.assertIn("בלי בגידות", page.render_person(person(), got, [], "he"))


if __name__ == "__main__":
    unittest.main()
