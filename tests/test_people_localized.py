import unittest
from unittest import mock

import helpers  # noqa: F401
import pawed_people_backfill as bf
import pawed_people_i18n as pi
import pawed_people_page as page
import pawed_quote_tr as qt
import vidsum_articles as va
from test_people import build, ep


def person(role="creator", he=""):
    return {"slug": "kim", "en": "Kim Minji", "he": he, "image": "", "links": {}, "keys": ["kim minji"], "qid": "", "with": {"x": 2},
            "with_names": {"x": {"en": "Other Person", "he": "אדם אחר"}},
            "apps": [{"role": role, "vid": "v1", "slug": "ep", "show": "Show", "title": "כותרת", "title_en": "English title", "date": "2026-12-30",
                      "summary": True, "line_en": "English standfirst", "line_he": "תקציר", "topics": ["ספורט"]}]}


CARDS = {"v1": {"vid": "v1", "lang": "ko", "tr": {"ko": ["한국어 제목", "한국어 요약"]}}}
EN = {"blocks": [{"type": "quote", "text": "We ship", "speaker": "Kim Minji, on work", "ts": "1:00"}]}
ART = {"blocks": [{"type": "quote", "text": "אנחנו", "speaker": "קים מינג׳י, על עבודה", "ts": "1:00"}], "en": EN}
KO = dict(ART, tr={"ko": {"blocks": [{"type": "quote", "text": "우리는 출시한다", "speaker": "김민지, 일에 대해", "ts": "1:00"}]}})


class Language(unittest.TestCase):
    def test_the_default_is_the_creators_show_language(self):
        self.assertEqual(pi.profile_lang(person(), CARDS), "ko")
        self.assertEqual(pi.profile_lang(person(), {"v1": {"lang": "ru"}}), "en")
        self.assertEqual(pi.profile_lang(person(), {"v1": {"lang": "iw"}}), "he")
        self.assertEqual(pi.profile_lang(person(), {}), "en")

    def test_every_ui_language_has_every_label(self):
        for lang in ("he", "en", "de", "fr", "it", "es", "pt", "nl", "ja", "zh", "ko", "sv", "no", "fi"):
            self.assertEqual(set(pi.T[lang]), set(pi.T["en"]), lang)


class Page(unittest.TestCase):
    def test_a_korean_page_is_korean_with_both_names_and_one_switch(self):
        h = page.render_person(person(), [], [], "ko", cards=CARDS, native="ko", native_name="김민지")
        for want in ('dir="ltr" lang="ko"', pi.T["ko"]["apps"], pi.T["ko"]["creator"], "한국어 제목", "한국어 요약", "김민지", "Kim Minji",
                     'href="?lang=en">English</a>', 'href="/vidsum/article/ep?lang=ko"', "Other Person"):
            self.assertIn(want, h)
        self.assertNotIn("Appearances", h)

    def test_the_english_view_offers_the_way_back_and_hebrew_is_right_to_left(self):
        h = page.render_person(person(), [], [], "en", cards=CARDS, native="ko", slug="kim")
        self.assertIn('href="/person/kim">한국어</a>', h)
        self.assertIn('href="/person/x?lang=en"', h)
        h = page.render_person(person(he="קים מינג׳י"), [], [], "he", cards=CARDS, native="he", native_name="קים מינג׳י")
        self.assertIn('dir="rtl" lang="he"', h)
        self.assertIn("Kim Minji", h)

    def test_a_missing_translation_falls_back_to_english(self):
        h = page.render_person(person(), [], [], "fi", cards=CARDS, native="fi")
        self.assertIn("English title", h)
        self.assertIn("English standfirst", h)
        self.assertNotIn("תקציר", h)

    def test_the_server_opens_the_native_language_unless_english_is_asked(self):
        built = {"people": {"kim": person()}, "store": {"wikidata": {}, "quotes": {}, "reels": {}, "episodes": {}}}
        for qs, want in (({}, 'lang="ko"'), ({"lang": ["en"]}, 'lang="en"'), ({"lang": ["fr"]}, 'lang="ko"')):
            h = mock.MagicMock()
            with mock.patch.object(va, "current_user", return_value={"admin": True}), mock.patch.object(bf, "cached", return_value=built), \
                    mock.patch.object(va, "public_items", return_value=list(CARDS.values())), mock.patch.object(bf, "fill_with", return_value=built["people"]["kim"]):
                va._people_get(h, "/person/kim", qs)
            self.assertIn("<html dir=\"ltr\" " + want, h.wfile.write.call_args[0][0].decode(), qs)


class Quotes(unittest.TestCase):
    def setUp(self):
        qt.save({})
        qt.WAITING.clear()

    def test_the_article_edition_is_used_when_there_is_one(self):
        got = bf.highlights(person(), lambda s: KO, lang="ko")
        self.assertEqual((got[0]["text_ko"], got[0]["speaker_ko"]), ("우리는 출시한다", "김민지, 일에 대해"))
        self.assertEqual(pi.native_name(person(), "ko", got, {}), "김민지")
        self.assertEqual(qt.apply(got, "ko")[0]["text_ko"], "우리는 출시한다")
        self.assertEqual(qt.WAITING, {})

    def test_a_missing_one_is_queued_translated_once_and_then_shown(self):
        got = qt.apply(bf.highlights(person(), lambda s: ART, lang="ko"), "ko")
        self.assertNotIn("text_ko", got[0])
        asked = []

        def model(prompt):
            asked.append(prompt)
            key = next(iter(qt.WAITING))
            return {"items": [{"id": key, "q": "우리는 만든다", "who": "Kim Minji, 일에 대해"}, {"id": "nope", "q": "x", "who": ""}, "junk"]}
        self.assertEqual(qt.translate_waiting(model), 1)
        self.assertIn("We ship", asked[0])
        self.assertEqual(qt.apply(bf.highlights(person(), lambda s: ART, lang="ko"), "ko")[0]["text_ko"], "우리는 만든다")
        self.assertEqual((qt.translate_waiting(model), len(asked)), (0, 1))

    def test_english_and_hebrew_need_no_translation_and_a_bad_reply_saves_nothing(self):
        qt.apply(bf.highlights(person(), lambda s: ART, lang="en"), "en")
        self.assertEqual(qt.WAITING, {})
        qt.apply(bf.highlights(person(), lambda s: ART, lang="fr"), "fr")
        self.assertEqual(qt.translate_waiting(lambda p: {"items": "no"}), 0)
        self.assertEqual(qt.load(), {})


def qb(text, speaker, ts):
    return {"type": "quote", "text": text, "speaker": speaker, "ts": ts}


class Safety(unittest.TestCase):
    def setUp(self):
        qt.save({})
        qt.WAITING.clear()
        qt.TRIES.clear()

    def test_another_speakers_quote_is_never_taken_by_its_position(self):
        art = dict(ART, tr={"ko": {"native": True, "blocks": [qb("손님의 말", "박지성, 손님", "30:00")]}})
        got = bf.highlights(person(), lambda s: art, lang="ko")
        self.assertNotIn("text_ko", got[0])
        self.assertEqual(pi.native_name(person(), "ko", got, {}), "")
        art = dict(ART, tr={"ko": {"blocks": [qb("다른 말", "Lee Sumin, 손님", "1:00")]}})
        self.assertNotIn("text_ko", bf.highlights(person(), lambda s: art, lang="ko")[0])

    def test_hebrew_and_english_quotes_each_need_their_own_speaker(self):
        art = {"blocks": [qb("של אחר", "דנה לוי, אורחת", "1:00")], "en": {"blocks": [qb("We ship", "Kim Minji, on work", "1:00")]}}
        got = bf.highlights(person(he="קים מינג׳י"), lambda s: art)
        self.assertEqual([(x["text_he"], x["text_en"]) for x in got], [("", "We ship")])

    def test_only_the_articles_summary_is_swapped_for_its_translation(self):
        p = person()
        p["apps"][0].update(line_en="Talked about the lawsuit", summary=False)
        h = page.render_person(p, [], [], "ko", cards=CARDS, native="ko")
        self.assertNotIn("한국어 요약", h)
        self.assertIn("Talked about the lawsuit", h)

    def test_the_build_marks_which_lines_are_the_articles_summary(self):
        for sensitive, want in ((False, True), (True, False)):
            item = ep("A", ("Dana Cohen", "creator"))
            item[1]["mentions"][0].update(line_en="Standfirst", summary=True, sensitive=sensitive)
            self.assertEqual([a["summary"] for p in build(item).values() for a in p["apps"]], [want])

    def test_a_batch_that_keeps_failing_makes_way_and_is_dropped(self):
        qt.WAITING.update({"a": ("fr", "one", "Kim Minji, x"), "b": ("de", "two", "Kim Minji, y")})

        def broken(prompt):
            raise ValueError("bad JSON")
        with self.assertRaises(ValueError):
            qt.translate_waiting(broken)
        self.assertEqual(list(qt.WAITING), ["b", "a"])
        for _ in range(5):
            with self.assertRaises(ValueError):
                qt.translate_waiting(broken)
            if not qt.WAITING:
                break
        self.assertEqual(qt.WAITING, {})

    def test_a_reply_must_name_its_quote_and_keep_the_speaker(self):
        qt.WAITING.update({"a": ("fr", "one", "Kim Minji, x"), "b": ("fr", "two", "Lee Sumin, y")})
        reply = {"items": [{"id": "a", "q": "un", "who": "Lee Sumin, x"}, {"id": 1, "q": "deux", "who": "Lee Sumin, y"},
                           {"i": True, "q": "deux", "who": "Lee Sumin, y"}]}
        self.assertEqual(qt.translate_waiting(lambda p: reply), 0)
        self.assertEqual(qt.load(), {})

    def test_filipino_is_not_finnish(self):
        self.assertEqual(pi.profile_lang(person(), {"v1": {"lang": "fil"}}), "en")
        self.assertEqual(pi.profile_lang(person(), {"v1": {"lang": "pt-BR"}}), "pt")

    def test_a_creator_is_read_again_only_when_there_is_something_new(self):
        read = []
        built = {"people": {"kim": person()}}
        qt.save_seen({})
        with mock.patch.object(bf, "cached", return_value=built), mock.patch.object(va, "public_items", return_value=list(CARDS.values())), \
                mock.patch.object(bf, "highlights", side_effect=lambda *a, **k: read.append(1) or []):
            self.assertTrue(qt._walk())
            self.assertFalse(qt._walk())
            built["people"]["kim"]["apps"].append(dict(built["people"]["kim"]["apps"][0], date="2027-01-01"))
            self.assertTrue(qt._walk())
        self.assertEqual(len(read), 2)


if __name__ == "__main__":
    unittest.main()
