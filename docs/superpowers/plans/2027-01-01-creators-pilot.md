# Creators Pilot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Admin-only person pages built from about 200 episodes, plus a report of quality, yield and cost.

**Architecture:** A new module `pawed_people.py` extracts per-episode mentions and quotes with LunaRoute and stores them in one JSON file on the data disk; person pages are assembled from it at read time. `pawed_people_page.py` renders them. `vidsum_articles.py` only wires routes and model priority.

**Tech Stack:** Python 3.9 compatible, standard library only, `unittest`, LunaRoute via `vidsum_articles._luna`, Wikidata and Commons public APIs.

**Spec:** `docs/superpowers/specs/2027-01-01-creators-profiles-design.md`

## Global Constraints
- Roles are exactly `creator`, `guest`, `mentioned`.
- No new paid services. People work runs behind article writing and other model work.
- Only public episodes (`vidsum_articles.public_items()`).
- Person pages and APIs require `current_user(handler)["admin"]`; otherwise 404 for pages, 403 for APIs. Nothing in sitemap, nav or article pages.
- No AI portraits. Social links only from episode descriptions and Wikidata.
- A Mentioned line never repeats accusations, insults or rumours.
- A quote is shown only if found in the transcript within 90 s of its timestamp and the speaker is clear.
- Profile text in Hebrew and English; Hebrew pages are right to left.
- Commit locally after each task. **Do not push: a push deploys to production.** Push and the pilot run each need the user's yes.
- Tests run with: `python3 -m unittest discover -s tests -v` (set `DATA_DIR` to a temp directory in `setUp` code before importing).

## Review Focus
1. Two different people with one name on unrelated shows: two pages (Task 2).
2. A first name only ("Dana"): no page (Task 2).
3. A show or organisation extracted as a person ("SER Podcast"): no page (Task 2).
4. Model output with a bad role, missing fields or an invented quote: dropped, no crash (Tasks 1, 3).
5. An episode that became private or was deleted: disappears from pages (Task 2).

---

### Task 1: Mention extraction

**Files:** Create `pawed_people.py`, `tests/test_people.py`. Modify `vidsum_articles.py` (`_luna` slot rank).

**Interfaces (produces):**
- `Mention = {"en","he","role","sure": bool,"line_en","line_he","context_en","context_he","sensitive": bool}`
- `parse_mentions(res: dict) -> list[Mention]`
- `shown_line(m: Mention, lang: str) -> str`
- `extract_mentions(article: dict, description: str, feed_author: str) -> list[Mention]`

- [ ] **Step 1: Failing tests**
```python
class Mentions(unittest.TestCase):
    def test_host_becomes_creator_and_unknown_role_becomes_mentioned(self):
        out = pp.parse_mentions({"people": [{"en": "Dana Cohen", "role": "host"}, {"en": "Avi Levi", "role": "boss"}, {"role": "guest"}, "junk"]})
        self.assertEqual([(m["en"], m["role"]) for m in out], [("Dana Cohen", "creator"), ("Avi Levi", "mentioned")])

    def test_mentioned_line_is_neutral_unless_cleared(self):
        m = {"role": "mentioned", "line_en": "Accused of fraud", "context_en": "the election"}
        self.assertEqual(pp.shown_line(dict(m, sensitive=True), "en"), "Discussed in the context of the election")
        self.assertEqual(pp.shown_line(m, "en"), "Discussed in the context of the election")   # no flag = not cleared
        self.assertEqual(pp.shown_line(dict(m, sensitive=False, line_en="Announced a new chip"), "en"), "Announced a new chip")
```
Hebrew neutral form: `נידון בהקשר של {context_he}`; with empty context: `הוזכר בפרק` / `Mentioned in this episode`.
- [ ] **Step 2:** Run tests. Expected: FAIL, no module `pawed_people`.
- [ ] **Step 3:** Implement. The prompt sends the whole article body (use the `en` edition too when present), title, description and feed author; allows 30 people; asks for the fields above; states that `sensitive` is true for any accusation, insult, rumour or allegation, and that creator means a regular host or owner of the show. Call inside `va.tok_ctx("people", vid)` with `max_tokens=12000`. In `_luna`, slot rank: `article` 0, task starting with `people` 2, all else 1.
- [ ] **Step 4:** Run tests. Expected: PASS.
- [ ] **Step 5:** Commit `feat: extract person mentions for creator pages`.

### Task 2: Identity and person records

**Files:** Modify `pawed_people.py`, `tests/test_people.py`.

**Interfaces:**
- Consumes: `Mention`, `pawed_index._key(name)`.
- Produces:
  - `build_people(episodes: dict[str, dict], visible: set[str], wikidata: dict[str, dict], archive_counts: dict[str, int]) -> dict[str, Person]`, keyed by page slug. `episodes[vid] = {"slug","show","date","title","mentions": [Mention]}`; `wikidata` and `archive_counts` keyed by `pawed_index._key`.
  - `Person = {"slug","key","en","he","qid","image","image_credit","links","apps": [{"vid","slug","show","date","title","role","line_en","line_he"}],"with": {slug: int}}`
  - `wikidata_match(name_en: str, fetch=...) -> dict | None` returning `{"qid","image","image_credit","links"}`

- [ ] **Step 1: Failing tests** (helper `ep(show, *(name, role))` builds an episode; `build(*eps, wd={}, counts={}, visible=None)` wraps `build_people`)
```python
    def test_same_name_unrelated_shows_is_two_pages(self):
        self.assertEqual(len(build(ep("A", ("Dana Cohen", "guest")), ep("B", ("Dana Cohen", "guest")))), 2)
    def test_wikidata_match_merges_across_shows(self):
        self.assertEqual(len(build(ep("A", ("Dana Cohen", "guest")), ep("B", ("Dana Cohen", "guest")), wd={"dana cohen": {"qid": "Q1"}})), 1)
    def test_single_word_name_has_no_page(self):
        self.assertEqual(build(ep("A", ("Dana", "guest"))), {})
    def test_show_name_is_not_a_person(self):
        self.assertEqual(build(ep("SER Podcast", ("SER Podcast", "creator"))), {})
    def test_mentioned_only_needs_wikidata_and_three_episodes(self):
        e = ep("A", ("Elon Musk", "mentioned"))
        self.assertEqual(build(e, wd={"elon musk": {"qid": "Q2"}}, counts={"elon musk": 2}), {})
        self.assertEqual(len(build(e, wd={"elon musk": {"qid": "Q2"}}, counts={"elon musk": 3})), 1)
    def test_invisible_episode_is_left_out(self):
        self.assertEqual(build(ep("A", ("Dana Cohen", "guest")), visible=set()), {})
    def test_wikidata_needs_exactly_one_human(self):   # fake fetch returns two humans with that label
        self.assertIsNone(pp.wikidata_match("Dana Cohen", fetch=two_humans))
```
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Without a `qid`, group same-key mentions with union-find on shared show; slug is `slugify(en or he)` with a `-2`, `-3` suffix on clashes. Wikidata: `wbsearchentities` then `wbgetentities`, accept only humans (P31 = Q5) whose label or alias equals the name; image P18 with author and licence from Commons `imageinfo`/`extmetadata`, no image when either is missing; links P2002 (X), P6634 (LinkedIn), P856 (site). Network errors return `None` and are not cached.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: merge mentions into person records`.

### Task 3: Quotes, reels and description links

**Files:** Modify `pawed_people.py`, `tests/test_people.py`.

**Interfaces (produces):**
- `find_quote(transcript: str, quote: str, ts: str, window_s: int = 90) -> bool`
- `parse_quotes(res: dict, transcript: str, speakers: set[str]) -> list[{"key","text","ts","he"}]`
- `extract_quotes(vid: str, transcript: str, mentions: list[Mention]) -> list` (empty without creators or guests)
- `reel_owner(mentions: list[Mention], gem_role: str) -> str | None` (person key)
- `links_from_description(description: str, name_en: str) -> dict`

- [ ] **Step 1: Failing tests**
```python
    TR = "[0:10] we did not cut the role we cut\n[0:14] the boring half of it\n[9:00] something else entirely"
    def test_quote_found_across_lines_near_timestamp(self):
        self.assertTrue(pp.find_quote(self.TR, "We did not cut the role, we cut the boring half of it.", "0:10"))
    def test_invented_or_far_quote_rejected(self):
        self.assertFalse(pp.find_quote(self.TR, "We fired the whole team last week", "0:10"))
        self.assertFalse(pp.find_quote(self.TR, "the boring half of it", "9:00"))
    def test_only_sure_known_speakers(self):
        q = {"speaker": "Dana Cohen", "text": "we did not cut the role we cut the boring half of it", "ts": "0:10"}
        res = {"quotes": [dict(q, sure=False), dict(q, sure=True, speaker="Someone Else"), dict(q, sure=True), {"sure": True}]}
        self.assertEqual(len(pp.parse_quotes(res, self.TR, {"dana cohen"})), 1)
    def test_reel_owner_needs_a_single_candidate(self):
        solo = [{"en": "Dana Cohen", "role": "creator", "sure": True}]
        two = solo + [{"en": "Avi Levi", "role": "creator", "sure": True}]
        self.assertEqual(pp.reel_owner(solo, "host"), "dana cohen")
        self.assertIsNone(pp.reel_owner(two, "host"))
        self.assertIsNone(pp.reel_owner(solo, "unknown"))
    def test_description_link_must_match_the_name(self):
        d = "Follow https://x.com/danacohen and https://x.com/some_sponsor"
        self.assertEqual(pp.links_from_description(d, "Dana Cohen"), {"x": "https://x.com/danacohen"})
```
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. `find_quote` compares lowercased word sequences (punctuation and niqqud removed) over the lines within the window. Quotes: 6 to 60 words, original language, at most 3 per person per episode, with a Hebrew translation when not Hebrew; the prompt asks for `evidence` of who is speaking and `sure` only when that evidence is explicit. Transcripts over 100,000 characters are sent in parts. `reel_owner`: role `host` maps to the single sure creator, `guest` to the single sure guest.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: verified quotes, reel ownership and social links`.

### Task 4: Pilot run and report

**Files:** Modify `pawed_people.py`, `tests/test_people.py`.

**Interfaces:**
- Consumes: Tasks 1 to 3; `va.public_items()`, `va.ART_DIR`, `va.TR_DIR`, `va._load_ch()`, `va.TOK_PATH`; reels in the article's `gems` list (role field `r`); archive counts from each article's `ent.people`.
- Produces: `pick_pilot(items: list[dict], has_transcript, per_show=10, shows_per_lang=10) -> list[str]` (slugs); `run_pilot(limit=200) -> None`; `load_store() -> dict` with `episodes`, `quotes`, `wikidata`, `run`; `report(store) -> {"episodes","done","errors","pages","creator_guest","with_quote_or_reel","yield_pct","tokens_in","tokens_out","seconds"}`.

- [ ] **Step 1: Failing tests**
```python
    def test_pick_takes_repeat_shows_in_both_languages_with_transcripts(self):   # fixtures: 12 he and 12 en shows with 15 episodes each
        slugs = pp.pick_pilot(ITEMS, has_transcript=lambda vid: not vid.startswith("no"))
        self.assertEqual(len(slugs), 200)
        # 10 shows per language, 10 newest transcribed episodes each
    def test_report_yield_counts_only_creator_and_guest_pages(self):
        self.assertEqual(pp.report(STORE)["yield_pct"], 50)   # STORE: one guest with a quote, one without, one mentioned-only
    def test_one_failing_episode_does_not_stop_the_run(self):   # extract_mentions patched to raise for the first episode
        self.assertEqual((rep["done"], rep["errors"]), (1, 1))
```
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement. Language comes from the show (`language` he / en). `run_pilot` processes one episode at a time, saves the store atomically to `DATA_DIR/vidsum_people.json` after each, skips finished ones on rerun, and refuses to start while already running.
- [ ] **Step 4:** Run. Expected: PASS.
- [ ] **Step 5:** Commit `feat: creator pages pilot run and report`.

### Task 5: Admin pages and routes

**Files:** Create `pawed_people_page.py`, `tests/test_people_page.py`. Modify `vidsum_articles.py` (`handle_get`, `handle_post`), `app.py` (add `/person/` and `/vidsum/people` to the GET prefix lists near line 1162).

**Interfaces:**
- Consumes: `build_people`, `load_store`, `report`, `run_pilot`, `shown_line`.
- Produces: `render_person(p: Person, quotes: list, reels: list, lang: str) -> str`; `render_list(people: dict, rep: dict) -> str`.
- Routes: `GET /person/<slug>?lang=he|en`, `GET /vidsum/people` (report and page list), `POST /api/vidsum/admin/people/pilot` (starts the run in a thread; returns `{"ok": true}`).

- [ ] **Step 1: Failing tests**
```python
    def test_empty_sections_hidden_and_text_escaped(self):
        h = page.render_person(dict(P, en="<script>x</script>"), quotes=[], reels=[], lang="en")
        self.assertNotIn("<script>x", h)
        self.assertNotIn("In their words", h)
        self.assertNotIn("Best moments", h)
    def test_hebrew_is_rtl_and_page_is_noindex(self):
        h = page.render_person(P, quotes=[], reels=[], lang="he")
        self.assertIn('dir="rtl"', h)
        self.assertIn('content="noindex', h)
    def test_non_admin_gets_404(self):   # fake handler, current_user patched to None
        ...assert status == 404 for /person/dana-cohen, 403 for the POST
```
- [ ] **Step 2:** Run. Expected: FAIL.
- [ ] **Step 3:** Implement in the approved order: header (initials unless a licensed image, automatic bio built from role counts and top article topics, role counts, links), Best moments, In their words (original, translation, link to `youtube.com/watch?v=<vid>&t=<s>s`, or the article for podcasts), Talks about, Appearances with All / Creator / Guest / Mentioned filter, Appears with. Share and "Claim or fix" are shown inactive in the pilot. Follow the look of `vidsum_articles.CSS`.
- [ ] **Step 4:** Run. Expected: PASS. Then run the app locally with a temp `DATA_DIR` holding a fixture store and check both languages in the browser.
- [ ] **Step 5:** Commit `feat: admin-only creator pages`.

### Task 6: Deploy and run the pilot (each step needs the user's yes)

- [ ] **Step 1:** Push. Expected: Render deploy of the commit reaches `live`; `/person/x` returns 404 without sign-in.
- [ ] **Step 2:** `POST /api/vidsum/admin/people/pilot`. Expected: `/vidsum/people` shows `done` rising to 200, and new articles keep publishing at their usual rate.
- [ ] **Step 3:** Review about 20 pages against the spec's pass bar. Report errors found, yield, tokens, time and the projected backfill. Stop: backfill and public pages are the next plan.
