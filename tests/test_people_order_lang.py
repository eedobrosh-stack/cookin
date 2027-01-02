import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people_page as page
import vidsum_articles as va


def person(name, on_air, mentioned):
    apps = [{"role": "guest", "vid": "g%d" % i, "slug": "s"} for i in range(on_air)]
    apps += [{"role": "mentioned", "vid": "m%d" % i, "slug": "s"} for i in range(mentioned)]
    return {"en": name, "he": "", "apps": apps, "pilot": False}


class Order(unittest.TestCase):
    def test_people_rank_by_episodes_they_were_on_not_by_mentions(self):
        h = page.render_list({"often": person("Mostly Mentioned", 1, 50), "regular": person("Regular Guest", 5, 0), "named": person("Only Named", 0, 90)})
        self.assertLess(h.index("Regular Guest"), h.index("Mostly Mentioned"))
        self.assertLess(h.index("Mostly Mentioned"), h.index("Only Named"))


class SourceLanguage(unittest.TestCase):
    def test_a_youtube_source_is_not_assumed_to_be_hebrew(self):
        for url in ("https://www.youtube.com/@SomeShow", ""):       # "" = name only, and no podcast feed found for it
            with mock.patch("vidsum_feeds.itunes_find", return_value=""), self.assertRaisesRegex(ValueError, "language"):
                va.add_source({"url": url, "name": "Some Show"}, {"admin": True})

    def test_the_add_form_starts_with_no_language_chosen(self):
        with open("assets/vidsum_sources.html", encoding="utf-8") as f:
            self.assertNotIn("opts(D.languages,'he')", f.read())


if __name__ == "__main__":
    unittest.main()
