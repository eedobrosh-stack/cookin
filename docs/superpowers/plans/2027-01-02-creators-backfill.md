# Creator Pages Backfill Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Admin-only person pages for the whole archive, built from the people the site's index already stores, with no model calls for the backlog.

**Architecture:** An adapter turns indexed articles into the episode shape `build_people` already reads. A background thread rebuilds the pages hourly into memory and looks names up on Wikidata slowly; page requests only read the cache. Quotes are generated only when an admin asks for one person.

**Tech Stack:** Python 3.9+, standard library, unittest.

**Spec:** `docs/superpowers/specs/2027-01-02-creators-backfill-design.md`

## Global Constraints
- No model calls for the backlog. No new paid services.
- Pages stay admin only and `noindex`.
- Article writing and page requests are not slowed: no full build inside a request.
- Gate after Task 1: at least 90% of the pilot's creators and guests found, and at most 5% given an on-air role wrongly. Otherwise stop and report.
- Every push needs the user's yes.
- Tests: `python3 -m unittest discover -s tests`, all green before each commit.

## Review Focus
1. An article with no `ent`, or `ent.people` empty or malformed: skipped, never a crash.
2. Wikidata rate limits or network errors: nothing cached as "no match", retried later.
3. A restart mid-build: the list says "building", not "0 people".
4. A short name inside a longer one ("Ben Gurion" in "Ben Gurion University"): no page is created from text search, only appearances for existing full-name pages.
5. A taken-down or private episode: gone from pages at the next rebuild, and its quotes never shown.

---

### Task 1: Measure the index against the pilot

**Files:** Create `pawed_people_backfill.py`, `tests/test_people_backfill.py`. Modify `vidsum_articles.py` (`_people_get`), `pawed_people_page.py` (`render_list`).

**Interfaces:**
- Produces: `compare(store: dict, articles: list) -> {"episodes": int, "pilot_on_air": int, "found_pct": int, "index_on_air": int, "wrong_pct": int}`. A person matches on `pawed_people._key` of the English or the Hebrew name. On air = pilot role creator/guest with `sure`; index role host/guest. Only episodes present in both, with `ent.llm` true.

- [ ] Test `test_compare_counts_missed_and_wrongly_promoted`: pilot has on air Dana Cohen and Avi Levi; index has Dana Cohen host, Avi Levi mentioned, Noa Bar guest. Assert `episodes 1, pilot_on_air 2, found_pct 50, index_on_air 2, wrong_pct 50`.
- [ ] Test `test_compare_matches_by_hebrew_name_and_skips_unindexed_articles`: spellings differ in English, same `he` → found; article without `ent.llm` is not counted.
- [ ] Run, expect FAIL. Implement. Run, expect PASS.
- [ ] Show the five numbers on `/vidsum/people` under "Index check" (admin only). Test `render_list` contains them.
- [ ] Commit. Ask the user to push. After deploy, read the numbers and apply the gate.

### Task 2: Episodes from the index

**Files:** Modify `pawed_people_backfill.py`, `pawed_people.py` (`build_people`).

**Interfaces:**
- Produces: `index_episodes(articles: list, items: dict[str, dict]) -> dict[vid, episode]`, same shape as `store["episodes"]`. `items` is public items by slug; an article not in it is skipped. Role map host→creator, guest→guest, mentioned→mentioned; `sure=True`, `kind="person"`. On-air `line_he` = standfirst, `line_en` = `en.standfirst`.

- [ ] Test `test_index_people_become_mentions_with_roles_and_standfirst`.
- [ ] Test `test_private_or_unindexed_article_is_left_out` (not in `items`; no `ent`; `ent.people` = "x").
- [ ] Test `test_mentioned_only_page_has_no_wikidata_links`: `wikidata` entry with links, mentioned only → `p["links"] == {}`.
- [ ] Run, expect FAIL. Implement. Run, expect PASS. Commit.

Note: without episode descriptions, on-air people from the index are not corroborated, so they get no photo and do not merge across shows.

### Task 3: Mentions the index missed

**Files:** Modify `pawed_people_backfill.py`.

**Interfaces:**
- Produces: `found_names(text: str, names: dict[str, str]) -> set[str]` (`names` maps a normalized full name, English or Hebrew, to a person key).
- Produces: `add_missed(episodes, people, read_article: Callable[[slug], dict], seen: dict) -> int`: appends `mentioned` mentions to episodes; `seen` caches results per slug and is cleared when the set of names changes.

- [ ] Test `test_full_name_is_found_deep_in_the_article`, including a Hebrew name with a one-letter prefix ("ולנתניהו" form of a two-word name).
- [ ] Test `test_single_words_and_partial_words_never_match`.
- [ ] Test `test_person_already_listed_is_not_added_twice`.
- [ ] Run, expect FAIL. Implement with 2 and 3 word n-grams and a set lookup. Run, expect PASS. Commit.

### Task 4: Cached build and Wikidata lookups

**Files:** Modify `pawed_people_backfill.py`, `vidsum_articles.py` (`_people_get`, startup next to `pawed_index.start()`), `pawed_people_page.py`.

**Interfaces:**
- Produces: `build() -> None` (pilot episodes override index episodes with the same vid); `cached() -> tuple[dict, dict] | None` (people, merged store); `lookup_some(n: int, fetch=...) -> int`; `start()`: build after 5 minutes, then hourly, `lookup_some` in between at 1 name per second. Wikidata cache in `DATA_DIR/vidsum_people_wikidata.json`.
- Lookups only for full names on air, or mentioned in 3 or more articles.

- [ ] Test `test_network_error_is_not_cached` and `test_name_is_looked_up_once`.
- [ ] Test `test_pilot_episode_wins_over_index_episode`.
- [ ] Test `test_request_before_first_build_says_building`.
- [ ] Test `test_list_shows_on_air_first_and_at_most_500_rows_with_a_name_filter` (`?q=`).
- [ ] Run, expect FAIL. Implement. Run, expect PASS. Commit.

### Task 5: Quotes on request

**Files:** Modify `pawed_people_backfill.py`, `pawed_people_page.py`, `vidsum_articles.py` (`handle_post`).

**Interfaces:**
- Produces: `POST /api/vidsum/admin/people/quotes {"slug": str}` (admin only) → thread running `quotes_for_person(slug)`: newest 10 on-air episodes with a transcript and no stored quotes, using `pawed_people.extract_quotes`, saved to the pilot store under a lock shared with the pilot.

- [ ] Test `test_quotes_are_made_only_for_this_persons_episodes_up_to_ten`.
- [ ] Test `test_one_failed_episode_does_not_stop_the_rest`.
- [ ] Test `test_anonymous_post_is_403`.
- [ ] Run, expect FAIL. Implement, with a "Get quotes" button on the person page for on-air people. Run, expect PASS. Commit.

### Task 6: Deploy and check

- [ ] Run the whole suite. Ask the user to push.
- [ ] After deploy: anonymous list and person pages 404, admin 200.
- [ ] Report people count, on-air count, build time, memory before and after (`/api/vidsum/admin/health`).
- [ ] Review 20 pages against the first design's pass bar and report errors.
