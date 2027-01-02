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


def full(vid, *people, **extra):
    a = art(vid, *people)
    a.update({"channel": "Show A", "title": "T " + vid, "standfirst": "סטנדפירסט", "en": {"title": "E " + vid, "standfirst": "Standfirst"}}, **extra)
    return a


ITEM = {"slug": "s-v1", "vid": "v1", "channel": "Show A", "released": "2026-12-01 10:00:00", "lang": "he", "kind": "yt", "topics": ["טכנולוגיה"]}


class Episodes(unittest.TestCase):
    def test_index_people_become_mentions_with_roles_and_standfirst(self):
        eps = bf.index_episodes([full("v1", ("Dana Cohen", "דנה כהן", "host"), ("Avi Levi", "", "mentioned"))], {"s-v1": ITEM})
        e = eps["v1"]
        self.assertEqual((e["show"], e["date"], e["title_en"], e["topics"]), ("Show A", "2026-12-01", "E v1", ["טכנולוגיה"]))
        dana, avi = e["mentions"]
        self.assertEqual((dana["role"], dana["sure"], dana["line_en"], dana["line_he"]), ("creator", True, "Standfirst", "סטנדפירסט"))
        self.assertEqual(avi["role"], "mentioned")
        self.assertEqual(pp.shown_line(dana, "en"), "Standfirst")

    def test_private_or_unindexed_article_is_left_out(self):
        bad = [full("v2", ("Dana Cohen", "", "host")), {"vid": "v1", "slug": "s-v1"}, dict(full("v1"), ent={"llm": True, "people": "x"})]
        self.assertEqual(bf.index_episodes(bad, {"s-v1": ITEM}), {})

    def test_mentioned_only_page_has_no_wikidata_links(self):
        eps = bf.index_episodes([full("v1", ("Alice Wang", "", "mentioned"))], {"s-v1": ITEM})
        wd = {"alice wang": {"qid": "Q1", "links": {"web": "https://example.org"}}}
        self.assertEqual(pp.build_people(eps, {"v1"}, wd, {"alice wang": 3})["alice-wang"]["links"], {})


def person(en, he=""):
    return {"x": {"en": en, "he": he, "key": pp.pawed_index._key(en), "keys": [pp.pawed_index._key(en)]}}


class Missed(unittest.TestCase):
    NAMES = {"dana cohen": "dana cohen", "בנימין נתניהו": "benjamin netanyahu", "jd vance": "jd vance", "רון כהן": "ron cohen"}

    def test_full_name_is_found_deep_in_the_article(self):
        text = "x " * 5000 + "ראיון עם Dana Cohen, ולבנימין נתניהו וגם J.D. Vance."
        self.assertEqual(bf.found_names(text, self.NAMES), {"dana cohen", "benjamin netanyahu", "jd vance"})

    def test_single_words_and_partial_words_never_match(self):
        self.assertEqual(bf.found_names("Dana said. Cohenite Danas Cohen. שרון כהן ונתניהו", self.NAMES), set())

    def test_person_already_listed_is_not_added_twice(self):
        eps = bf.index_episodes([full("v1", ("Dana Cohen", "", "host")), full("v2")],
                                {"s-v1": ITEM, "s-v2": dict(ITEM, slug="s-v2", vid="v2")})
        read = lambda slug: {"title": "with Dana Cohen"}
        self.assertEqual(bf.add_missed(eps, person("Dana Cohen"), read, {}), 1)
        self.assertEqual([m["role"] for m in eps["v2"]["mentions"]], ["mentioned"])
        self.assertEqual(len(eps["v1"]["mentions"]), 1)

    def test_articles_are_read_once_until_the_names_are_a_day_old(self):
        reads, seen = [], {}
        make = lambda: bf.index_episodes([full("v1")], {"s-v1": ITEM})
        read = lambda slug: reads.append(slug) or {}
        bf.add_missed(make(), person("Dana Cohen"), read, seen, now=0)
        bf.add_missed(make(), person("Avi Levi"), read, seen, now=3600)
        self.assertEqual(len(reads), 1)
        bf.add_missed(make(), person("Avi Levi"), read, seen, now=90000)
        self.assertEqual(len(reads), 2)
