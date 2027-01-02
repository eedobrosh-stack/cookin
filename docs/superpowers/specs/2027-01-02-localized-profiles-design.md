# Localized creator profiles

Approved 2027-01-02.

- People list: English only; links open each profile in its default language.
- Default language: the language of most episodes the person created; else of episodes they were on; else of all. Outside the site's 14 UI languages: English. Only Hebrew is right to left.
- Translated: labels, topics, episode cards (the article's translated headline and summary), quotes. Anything missing falls back to English. The summary-line privacy rules are unchanged.
- One switch: native language and English.
- Name: original spelling plus English (once when identical). Japanese, Korean, Chinese: only from Wikidata labels or the article edition; never transliterated by us.
- "Appears with" names stay English.
- Quotes: from the article's edition in that language; else translated in the background with the free model (LunaRoute only), saved. Creators ahead of time, others when their page is opened.
- Approaches for quotes: translate and save (chosen) vs. show English (no cost, not localized).
- Pages stay admin only.

## Plan (native)
1. `pawed_people_i18n.py` labels + `profile_lang`; `render_person(..., native, native_name)`; `_people_get` default/toggle.
2. `pawed_quote_tr.py`: store, `apply(quotes, lang)`, queue, worker; `highlights(..., lang)` reads edition blocks.
3. Fresh review.
