# Creator Images and Social Links Plan

> Native execution (superpowers:executing-plans). Spec: docs/superpowers/specs/2027-01-02-creator-images-links-design.md

**Goal:** every creator page has an image and the accounts the creator's show publishes.
**Architecture:** new `pawed_show_profiles.py` collects raw profile URLs and art per source into one JSON file; classification happens at render time.

## Global Constraints
Admin only. Profile addresses only. Personal = handle spells the person; show = handle spells show name or website domain; else drop. Guests/mentioned get no show data. No scraping of social sites.

## Review Focus
Feed website pointing at a private address; redirect to one; a failed read wiping stored data; post/reel links; a guest receiving show art.

### Task 1: collect and classify (`pawed_show_profiles.py`, `tests/test_show_profiles.py`)
`profile(url) -> (site, handle, url)|None`, `public_url(url) -> bool`, `collect(ch, fetch, yt) -> dict`, `refresh_some(n, channels, ...) -> int`, `for_person(p, source_ids, channels, store, wd) -> {"image","caption","credit","links":[(label,url)],"email"}`

### Task 2: render (`pawed_people_page.py`, `vidsum_articles.py`)
`render_person(..., face=None)`, `render_list(..., faces=None)` with the coverage line; `_people_get` maps creator appearances' `source_id` to channels; `start()` launched from `start_background`.
