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



class Priority(unittest.TestCase):
    def test_names_queue_with_article_writing_and_quotes_behind_it(self):
        import vidsum_articles as va
        self.assertEqual(va._http_rank("people"), va._http_rank("article"))
        self.assertLess(va._http_rank("article"), va._http_rank("people-quotes"))
        self.assertEqual(va._http_rank("people-quotes"), va._http_rank("reels"))


def ep(show, *people, vid=None):
    ep.n = getattr(ep, "n", 0) + 1
    v = vid or f"vid{ep.n:04d}"
    return (v, {"slug": "s-" + v, "show": show, "date": "2026-12-01", "title": "T " + v,
                "mentions": pp.parse_mentions({"people": [{"en": n, "role": r, "sure": True} for n, r in people]})})


def build(*eps, wd=None, counts=None, visible=None):
    episodes = dict(eps)
    return pp.build_people(episodes, set(episodes) if visible is None else visible, wd or {}, counts or {})


class Identity(unittest.TestCase):
    def test_same_name_unrelated_shows_is_two_pages(self):
        out = build(ep("A", ("Dana Cohen", "guest")), ep("B", ("Dana Cohen", "guest")))
        self.assertEqual(sorted(out), ["dana-cohen", "dana-cohen-2"])

    def test_same_show_is_one_page_with_both_episodes_and_links_to_cohosts(self):
        out = build(ep("A", ("Dana Cohen", "creator"), ("Avi Levi", "creator")), ep("A", ("Dana Cohen", "creator")))
        self.assertEqual(len(out["dana-cohen"]["apps"]), 2)
        self.assertEqual(out["dana-cohen"]["with"], {"avi-levi": 1})

    def test_wikidata_match_merges_mentions_across_shows(self):
        out = build(ep("A", ("Dana Cohen", "mentioned")), ep("B", ("Dana Cohen", "mentioned")), wd={"dana cohen": {"qid": "Q1"}},
                    counts={"dana cohen": 3})
        self.assertEqual(len(out), 1)

    def test_single_word_name_has_no_page(self):
        self.assertEqual(build(ep("A", ("Dana", "guest"))), {})

    def test_show_or_organisation_is_not_a_person(self):
        self.assertEqual(build(ep("SER Podcast", ("SER Podcast", "creator"))), {})
        self.assertEqual(build(ep("A", ("Institute for Government", "guest"))), {})

    def test_unsure_mention_is_ignored(self):
        v, e = ep("A", ("Dana Cohen", "guest"))
        e["mentions"][0]["sure"] = False
        self.assertEqual(build((v, e)), {})

    def test_mentioned_only_needs_wikidata_and_three_episodes(self):
        e = ep("A", ("Elon Musk", "mentioned"))
        self.assertEqual(build(e, wd={"elon musk": {"qid": "Q2"}}, counts={"elon musk": 2}), {})
        self.assertEqual(build(e, counts={"elon musk": 9}), {})
        self.assertEqual(len(build(e, wd={"elon musk": {"qid": "Q2"}}, counts={"elon musk": 3})), 1)

    def test_invisible_episode_is_left_out(self):
        self.assertEqual(build(ep("A", ("Dana Cohen", "guest")), visible=set()), {})


def fake_wikidata(*entities):
    def fetch(url):
        if "wbsearchentities" in url:
            return {"search": [{"id": e["id"]} for e in entities]}
        if "wbgetentities" in url:
            return {"entities": {e["id"]: e for e in entities}}
        return {"query": {"pages": {"1": {"imageinfo": [{"thumburl": "https://upload.wikimedia.org/x.jpg",
                "extmetadata": {"Artist": {"value": "<a>Jo</a>"}, "LicenseShortName": {"value": "CC BY 4.0"}}}]}}}}
    return fetch


def human(qid, label, **claims):
    c = {"P31": [{"mainsnak": {"datavalue": {"value": {"id": "Q5"}}}}]}
    for k, v in claims.items():
        c[k] = [{"mainsnak": {"datavalue": {"value": v}}}]
    return {"id": qid, "sitelinks": {str(i): {} for i in range(9)}, "labels": {"en": {"value": label}}, "aliases": {}, "claims": c}


class Wikidata(unittest.TestCase):
    def test_needs_exactly_one_human_with_that_name(self):
        two = fake_wikidata(human("Q1", "Dana Cohen"), human("Q2", "Dana Cohen"))
        self.assertIsNone(pp.wikidata_match("Dana Cohen", fetch=two))
        self.assertIsNone(pp.wikidata_match("Dana Cohen", fetch=fake_wikidata(human("Q1", "Dana Levi"))))

    def test_licensed_image_and_links(self):
        m = pp.wikidata_match("Dana Cohen", fetch=fake_wikidata(human("Q1", "Dana Cohen", P18="x.jpg", P2002="danac")))
        self.assertEqual((m["qid"], m["image"], m["image_credit"], m["links"]), ("Q1", "https://upload.wikimedia.org/x.jpg", "Jo, CC BY 4.0", {"x": "https://x.com/danac"}))


class Quotes(unittest.TestCase):
    TR = "[0:10] we did not cut the role we cut\n[0:14] the boring half of it\n[9:00] something else entirely"
    Q = {"speaker": "Dana Cohen", "text": "we did not cut the role we cut the boring half of it", "ts": "0:10", "sure": True, "he": "לא חתכנו"}

    def test_quote_found_across_lines_near_timestamp(self):
        self.assertTrue(pp.find_quote(self.TR, "We did not cut the role, we cut the boring half of it.", "0:10"))

    def test_invented_or_far_quote_rejected(self):
        self.assertFalse(pp.find_quote(self.TR, "We fired the whole team last week", "0:10"))
        self.assertFalse(pp.find_quote(self.TR, "the boring half of it", "9:00"))
        self.assertFalse(pp.find_quote(self.TR, "the boring half of it", "soon"))

    def test_only_sure_known_speakers(self):
        res = {"quotes": [dict(self.Q, sure=False), dict(self.Q, speaker="Someone Else"), self.Q, {"sure": True}, "junk"]}
        out = pp.parse_quotes(res, self.TR, {"dana cohen"})
        self.assertEqual([(q["key"], q["ts"], q["he"]) for q in out], [("dana cohen", "0:10", "לא חתכנו")])

    def test_no_model_call_without_creator_or_guest(self):
        self.assertEqual(pp.extract_quotes("v", self.TR, [{"en": "Elon Musk", "role": "mentioned", "sure": True}]), [])

    def test_reel_owner_needs_a_single_candidate(self):
        solo = [{"en": "Dana Cohen", "role": "creator", "sure": True}]
        two = solo + [{"en": "Avi Levi", "role": "creator", "sure": True}]
        self.assertEqual(pp.reel_owner(solo, "host"), "dana cohen")
        self.assertIsNone(pp.reel_owner(two, "host"))
        self.assertIsNone(pp.reel_owner(solo, "unknown"))
        self.assertIsNone(pp.reel_owner(solo, "guest"))

    def test_description_link_must_match_the_name(self):
        d = "Follow https://x.com/danacohen and https://x.com/some_sponsor and https://www.linkedin.com/in/dana-cohen-12/."
        self.assertEqual(pp.links_from_description(d, "Dana Cohen"), {"x": "https://x.com/danacohen", "linkedin": "https://www.linkedin.com/in/dana-cohen-12"})


def feed(lang, shows=12, eps=15):
    return [{"slug": f"{lang}-{s}-{e}", "vid": f"{lang}{s:02d}{e:02d}", "source_id": f"{lang}{s}", "channel": f"{lang}{s}", "lang": lang,
             "released": f"2026-12-{e + 1:02d} 10:00:00"} for s in range(shows) for e in range(eps)]


class Pilot(unittest.TestCase):
    def test_pick_takes_repeat_shows_in_both_languages_with_transcripts(self):
        items = feed("he") + feed("en")
        skip = {"he0014"}
        slugs = pp.pick_pilot(items, has_transcript=lambda v: v not in skip)
        self.assertEqual(len(slugs), 200)
        self.assertEqual(sum(s.startswith("he-") for s in slugs), 100)
        self.assertEqual(len({s.rsplit("-", 1)[0] for s in slugs}), 20)
        self.assertNotIn("he-0-14", slugs)

    def test_report_yield_counts_only_creator_and_guest_pages(self):
        v, e = ep("A", ("Dana Cohen", "guest"), ("Avi Levi", "guest"), ("Elon Musk", "mentioned"), vid="r1")
        store = dict(pp.empty_store(), episodes={v: e}, quotes={v: [{"key": "dana cohen", "text": "q", "ts": "0:01", "he": ""}]},
                     wikidata={"elon musk": {"qid": "Q2"}}, counts={"elon musk": 3})
        r = pp.report(store)
        self.assertEqual((r["pages"], r["creator_guest"], r["with_quote_or_reel"], r["yield_pct"]), (3, 2, 1, 50))

    def test_one_failing_episode_does_not_stop_the_run(self):
        import json
        import os
        from unittest import mock
        import vidsum_articles as va
        items = feed("en", shows=1, eps=2)
        for d in (va.ART_DIR, va.TR_DIR):
            os.makedirs(d, exist_ok=True)
        for i in items:
            with open(os.path.join(va.ART_DIR, i["slug"] + ".json"), "w") as f:
                json.dump({"slug": i["slug"], "vid": i["vid"], "title": "T", "channel": "Show", "gems": [{"r": "host", "cs": 5, "ce": 40, "t": "כ", "te": "k"}]}, f)
            with open(os.path.join(va.TR_DIR, i["vid"] + ".json"), "w") as f:
                json.dump({"transcript": "[0:00] hello", "description": ""}, f)
        calls = []

        picked = []

        def mentions(article, description="", feed_author=""):
            picked.append(len(pp.load_store()["run"].get("slugs") or []))
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("luna 500")
            return pp.parse_mentions({"people": [{"en": "Dana Cohen", "role": "creator", "sure": True}]})

        with mock.patch.object(va, "public_items", lambda: items), mock.patch.object(va, "_article_index", lambda: []), \
                mock.patch.object(pp, "extract_mentions", mentions), mock.patch.object(pp, "extract_quotes", lambda *a: []), \
                mock.patch.object(pp, "wikidata_match", lambda n: None):
            pp.run_pilot()
            store = pp.load_store()
            rep = pp.report(store)
            self.assertEqual((rep["done"], rep["errors"]), (1, 1))
            self.assertEqual(picked[0], 2)      # the picked list is saved before the first model call
            self.assertEqual([r["key"] for rs in store["reels"].values() for r in rs], ["dana cohen"])
            pp.run_pilot()                      # a rerun retries only the failed one
            self.assertEqual((pp.report(pp.load_store())["done"], len(calls)), (2, 3))
