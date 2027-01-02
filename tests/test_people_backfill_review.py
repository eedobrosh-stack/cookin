import json
import os
import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people as pp
import pawed_people_backfill as bf
import vidsum_articles as va
from test_people import fake_wikidata, human
from test_people_backfill import ITEM, full
from test_people_cache import Base


class Review(Base):
    def test_one_malformed_article_does_not_stop_the_build(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        self.add("v2", blocks=["a string"], en="text")
        self.add("v3", ent={"llm": True, "people": "x"})
        self.add("v4", ent="x")
        self.add("v5", ent={"llm": True, "people": ["x", {"en": 5}]})
        self.assertEqual(sorted(self.build()["people"]), ["dana-cohen"])

    def test_a_taken_down_episode_leaves_the_page_and_its_quotes_at_once(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        self.add("v2", ("Dana Cohen", "", "host"))
        self.build()
        store = pp.empty_store()
        store["quotes"]["v2"] = [{"key": "dana cohen", "text": "SECRETQUOTE", "ts": "0:01", "he": ""}]
        pp._save_store(store)
        del self.items[1]
        status, body = self.request("/person/dana-cohen")
        self.assertEqual(status, 200)
        self.assertNotIn("SECRETQUOTE", body)
        self.assertNotIn("T v2", body)
        del self.items[0]
        self.assertEqual(self.request("/person/dana-cohen")[0], 404)

    def test_a_wikidata_error_reply_is_not_cached_as_no_match(self):
        self.add("v1", ("Dana Cohen", "", "host"))
        self.build()
        self.assertEqual(bf.lookup_some(5, fetch=lambda url: {"error": {"code": "ratelimited"}}, pause=0), 0)
        self.assertEqual(bf.load_wd(), {})

    def test_an_odd_failure_keeps_the_answers_already_fetched(self):
        self.add("v1", ("Avi Levi", "", "host"), ("Dana Cohen", "", "host"))
        self.build()
        good = fake_wikidata(human("Q1", "Avi Levi"))

        def fetch(url):
            if "Dana" in url:
                raise KeyError("odd")
            return good(url)

        self.assertEqual(bf.lookup_some(5, fetch=fetch, pause=0), 1)
        self.assertEqual(list(bf.load_wd()), ["avi levi"])

    def test_a_guest_from_the_index_gets_no_summary_line(self):
        eps = bf.index_episodes([full("v1", ("Dana Cohen", "", "guest"), ("Avi Levi", "", "host"))], {"s-v1": ITEM})
        guest, host = eps["v1"]["mentions"]
        self.assertEqual(pp.shown_line(guest, "en"), "Took part in this episode")
        self.assertEqual(pp.shown_line(host, "en"), "Standfirst")

    def test_text_search_alone_never_makes_a_page(self):
        for i in range(3):
            self.add("v%d" % i, ("Dana Cohen", "", "host"))
        self.add("v9", channel="Show B", blocks=[{"text": "we quote Dana Cohen here"}])
        self.items[-1] = dict(self.items[-1], channel="Show B")
        with open(bf.WD_PATH, "w") as f:
            json.dump({"dana cohen": {"qid": "Q1"}}, f)
        self.assertEqual(sorted(self.build()["people"]), ["dana-cohen"])
