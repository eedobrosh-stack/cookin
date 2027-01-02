import json
import socket
import time
import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people_page as page
import pawed_show_profiles as sp

HOME = ('<a href="https://www.linkedin.com/in/scottgalloway/">me</a><a href="https://twitter.com/profgmedia">show</a>'
        '<a href="https://twitter.com/somefriend">friend</a><a href="https://www.instagram.com/reel/DhCfLC/">reel</a>'
        '<a href="https://twitter.com/share?url=x">share</a>')
FEED = ('<?xml version="1.0"?><rss xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"><channel><title>Prof G Pod</title>'
        '<link>https://profgmedia.com/</link><description>Follow https://www.instagram.com/profgpod.</description>'
        '<itunes:image href="https://img.example/art.jpg"/><itunes:owner><itunes:email>a@b.co</itunes:email></itunes:owner></channel></rss>')
CH = {"id": "rss:1", "kind": "rss", "feed_url": "https://feeds.example/p.xml", "name": "Prof G Pod"}


def pages(url):
    return {"https://feeds.example/p.xml": FEED, "https://profgmedia.com/": HOME}[url]


def person(name="Scott Galloway", role="creator"):
    return {"en": name, "he": "", "image": "", "links": {}, "keys": [name.lower()], "with": {},
            "apps": [{"role": role, "vid": "v1", "slug": "s", "show": "Prof G Pod", "title": "Ep", "date": ""}]}


person_ = person


def data():
    with mock.patch("pawed_show_profiles.public_url", return_value=True):
        return {"rss:1": sp.collect(CH, fetch=pages)}


class Profiles(unittest.TestCase):
    def test_only_profile_addresses_count(self):
        self.assertEqual(sp.profile("https://www.instagram.com/profgpod./")[:2], ("instagram", "profgpod"))
        for bad in ("https://www.instagram.com/reel/DhCfLC/", "https://twitter.com/share?url=x", "https://www.tiktok.com/embed.js",
                    "https://youtube.com/watch?v=abc", "https://linkedin.com/company/x", "javascript:alert(1)"):
            self.assertIsNone(sp.profile(bad), bad)
        self.assertEqual(sp.profile("https://youtube.com/c/TheDailyBeast")[:2], ("youtube", "TheDailyBeast"))

    def test_private_and_odd_addresses_are_never_fetched(self):
        for bad in ("http://127.0.0.1/x", "http://169.254.169.254/latest", "http://10.0.0.5/", "file:///etc/passwd", "http://localhost/", "http://[::1]/"):
            self.assertFalse(sp.public_url(bad), bad)

    def test_a_feed_gives_art_and_accounts_and_the_friends_links_are_dropped(self):
        got = sp.for_person(person(), ["rss:1"], {"rss:1": CH}, data(), {})
        self.assertEqual((got["image"], got["caption"], got["email"]), ("https://img.example/art.jpg", "Prof G Pod", "a@b.co"))
        labels = dict((u, l) for l, u in got["links"])
        self.assertEqual(labels["https://www.linkedin.com/in/scottgalloway"], "LinkedIn")
        self.assertEqual(labels["https://x.com/profgmedia"], "X (Prof G Pod)")
        self.assertEqual(labels["https://www.instagram.com/profgpod"], "Instagram (Prof G Pod)")
        self.assertEqual(labels["https://profgmedia.com/"], "Web (Prof G Pod)")
        self.assertNotIn("somefriend", json.dumps(got))

    def test_a_guest_never_gets_the_shows_art_or_accounts(self):
        got = sp.for_person(person(role="guest"), ["rss:1"], {"rss:1": CH}, data(), {})
        self.assertEqual((got["image"], got["links"], got["email"]), ("", [], ""))

    def test_a_wikidata_photo_needs_the_show_to_confirm_it(self):
        wd = {"scott galloway": {"qid": "Q1", "image": "https://upload.wikimedia.org/s.jpg", "image_credit": "A, CC", "links": {"linkedin": "https://www.linkedin.com/in/scottgalloway"}}}
        got = sp.for_person(person(), ["rss:1"], {"rss:1": CH}, data(), wd)
        self.assertEqual((got["image"], got["credit"]), ("https://upload.wikimedia.org/s.jpg", "A, CC"))
        wd["scott galloway"]["links"] = {"x": "https://x.com/namesake"}
        self.assertEqual(sp.for_person(person(), ["rss:1"], {"rss:1": CH}, data(), wd)["image"], "https://img.example/art.jpg")

    def test_a_youtube_channel_gives_its_avatar(self):
        yt = lambda what, **kw: {"items": [{"snippet": {"description": "https://x.com/profgmedia", "thumbnails": {"medium": {"url": "https://yt3.example/a.jpg"}}}}]}
        got = sp.collect({"id": "UC123", "name": "Prof G Pod"}, yt=yt)
        self.assertEqual((got["avatar"], got["urls"]), ("https://yt3.example/a.jpg", ["https://x.com/profgmedia"]))

    def test_a_failed_read_keeps_what_was_there(self):
        def boom(url):
            raise OSError("down")
        sp.save({"rss:1": {"art": "https://img.example/old.jpg", "fetched": 0}})
        with mock.patch("pawed_show_profiles.public_url", return_value=True):
            self.assertEqual(sp.refresh_some(5, [CH], fetch=boom, pause=0), 1)
            self.assertEqual(sp.load()["rss:1"]["art"], "https://img.example/old.jpg")
            self.assertEqual(sp.refresh_some(5, [CH], fetch=boom, pause=0), 0)      # tried: not again right away


def feed(link="", desc=""):
    return "<rss><channel><link>%s</link><description>%s</description></channel></rss>" % (link, desc)


class Hostile(unittest.TestCase):
    def collect(self, pages):
        with mock.patch("pawed_show_profiles.public_url", return_value=True):
            return sp.collect(CH, fetch=lambda u: pages[u])

    def test_a_feed_full_of_unclosed_tags_is_read_in_no_time(self):
        head = "<rss><channel>" + "<link>" * 15000 + "<itunes:image " * 15000
        began = time.time()
        self.collect({"https://feeds.example/p.xml": head})
        self.assertLess(time.time() - began, 2)

    def test_a_website_that_fails_keeps_the_links_it_gave_before(self):
        def only_feed(url):
            if url == CH["feed_url"]:
                return feed("https://nighttalk.example/", "https://x.com/fresh")
            raise OSError("down")
        sp.save({"rss:1": {"urls": ["https://x.com/old"], "site": "https://nighttalk.example/", "tried": 0}})
        with mock.patch("pawed_show_profiles.public_url", return_value=True):
            sp.refresh_some(1, [CH], fetch=only_feed, pause=0)
        got = sp.load()["rss:1"]
        self.assertEqual((sorted(got["urls"]), got["site"]), (["https://x.com/fresh", "https://x.com/old"], "https://nighttalk.example/"))
        self.assertLess(got["tried"], time.time() - 5 * 86400)       # tried again in a day, not in a week

    def test_one_broken_address_does_not_lose_the_others(self):
        got = self.collect({"https://feeds.example/p.xml": feed("https://nighttalk.example/", "see https://[a-z"),
                            "https://nighttalk.example/": 'var r="https://[a-z]+";<a href="https://x.com/nighttalk">x</a>'})
        self.assertEqual(got["urls"], ["https://x.com/nighttalk"])

    def test_a_shared_surname_is_not_the_same_person(self):
        for handle, name in (("SamHarrisOrg", "Dana Harris"), ("smithsonian", "Will Smith"), ("bigjohnson", "Boris Johnson")):
            self.assertIsNone(sp._owner(handle, name, "Night Talk", ""), handle)
        for handle in ("scottgalloway", "galloway_scott", "sgalloway"):
            self.assertEqual(sp._owner(handle, "Scott Galloway", "Night Talk", ""), "person", handle)

    def test_a_platforms_own_account_or_a_generic_word_is_not_the_shows(self):
        for host in ("patreon", "iheart", "art19", "audioboom"):
            self.assertIsNone(sp._owner(host, "Dana Cohen", "Night Talk", "https://www.%s.com/nighttalk" % host), host)
        self.assertIsNone(sp._owner("science", "Dana Cohen", "Science Vs", ""))
        self.assertIsNone(sp._owner("business", "Dana Cohen", "Business Wars", ""))
        self.assertEqual(sp._owner("nighttalkfm", "Dana Cohen", "Night Talk", ""), "show")

    def test_a_networks_accounts_are_not_the_shows(self):
        def links(show, site, handle, person="Megyn Kelly", extra=()):
            store = {"rss:1": {"site": site, "urls": ["https://x.com/" + handle]}}
            store.update({k: {"site": site, "urls": []} for k in extra})
            return [u for _, u in sp.for_person(dict(person_(person), keys=[]), ["rss:1"], {"rss:1": {"name": show}}, store, {})["links"]]
        self.assertEqual(links("The Megyn Kelly Show", "https://www.siriusxm.com", "siriusxm"), [])
        self.assertEqual(links("Les Grosses Têtes", "https://www.rtl.fr/emission/les-grosses-tetes", "RTL", "Laurent Ruquier"), [])
        self.assertEqual(len(links("The Daily Beast Podcast", "https://www.thedailybeast.com/", "thedailybeast", "Joanna Coles")), 2)
        self.assertEqual(len(links("The Prof G Pod with Scott Galloway", "https://profgmedia.com/", "profgmedia", "Scott Galloway")), 2)
        # a show named in Hebrew cannot be compared with a Latin address: kept unless other shows use the same website
        self.assertEqual(len(links("עושים היסטוריה", "https://www.osimhistoria.com/x", "osimhistoria", "Ran Levi")), 2)
        self.assertEqual(links("עושים היסטוריה", "https://www.kan.org.il/x", "kan", "Ran Levi", extra=("rss:2",)), [])

    def test_an_address_that_turns_private_after_the_check_is_refused_at_connect(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        with mock.patch("pawed_show_profiles.public_url", return_value=True), self.assertRaisesRegex(OSError, "non-public"):
            sp._fetch("http://127.0.0.1:%d/" % server.getsockname()[1])


class Pages(unittest.TestCase):
    def test_the_page_shows_the_show_art_with_its_name_and_the_list_counts_coverage(self):
        face = sp.for_person(person(), ["rss:1"], {"rss:1": CH}, data(), {})
        h = page.render_person(person(), [], [], "en", face=face)
        self.assertIn('<img class="face" src="https://img.example/art.jpg"', h)
        self.assertIn("Image: Prof G Pod", h)
        self.assertIn(">X (Prof G Pod)</a>", h)
        self.assertNotIn("a@b.co", page.render_person(person(), [], [], "en"))
        lst = page.render_list({"sg": person()}, faces={"sg": face})
        self.assertIn('src="https://img.example/art.jpg"', lst)
        self.assertIn("1 of 1 creators have an image, 1 a link", lst)

    def test_the_admin_pages_carry_the_show_image_through_the_server(self):
        import pawed_people_backfill as bf
        import vidsum_articles as va
        sp.save({"rss:1": {"art": "https://img.example/art.jpg", "urls": [], "site": "", "tried": 0}})
        built = {"people": {"sg": dict(person(), slug="sg", **{"with": {}})}, "by_vid": {}, "stats": {}, "store": {"wikidata": {}, "quotes": {}, "reels": {}, "episodes": {}}}
        cards = [{"vid": "v1", "slug": "s", "source_id": "rss:1", "lang": "en"}]
        for path in ("/vidsum/people", "/person/sg"):
            h = mock.MagicMock()
            with mock.patch.object(va, "current_user", return_value={"admin": True}), mock.patch.object(bf, "cached", return_value=built), \
                    mock.patch.object(va, "public_items", return_value=cards), mock.patch.object(va, "_load_ch", return_value={"channels": [CH]}), \
                    mock.patch.object(bf, "fill_with", return_value=built["people"]["sg"]):
                va._people_get(h, path, {"lang": ["en"]})
            self.assertIn("https://img.example/art.jpg", h.wfile.write.call_args[0][0].decode(), path)


if __name__ == "__main__":
    unittest.main()
