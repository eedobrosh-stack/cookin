# Creator pages: backfilling the whole archive

Status: draft for approval, 2027-01-02. Builds on `2027-01-01-creators-profiles-design.md`.

## Intent
Person pages for all 8,000+ articles in hours, not weeks, and new episodes covered as they arrive.

## Why the pilot method does not scale
It asks the model about every person in every episode: about 340 seconds and 20,000 tokens per episode, roughly a month for names alone.

## Goals
- Every public article contributes to person pages.
- No model calls for the backlog.
- Accuracy measured against the pilot before anything is backfilled.
- Article writing is not slowed.

## Non-goals
- Quotes for the whole archive.
- Making pages public, outreach, claim form (the second plan from the first design).

## Approaches
| | How | Speed | Trade-off |
|---|---|---|---|
| **A. Index only (proposed)** | Pages from the people and roles the site's index already stores | Hours, no model calls | No personal line per appearance; roles come from the first 3,500 characters |
| B. Index plus a short model call for creators and guests | A, then one small question per episode | Days | Personal line for people on air; more tokens |
| C. Pilot prompt on everything | As today | About a month | Richest, too slow |

## Design (approach A)
- **People and roles:** `ent.people` from `pawed_index` (host = Creator, guest = Guest, mentioned = Mentioned).
- **Missed mentions:** for people who already have a page, code searches the full article text for their full name, English or Hebrew. No model.
- **Appearance:** show, date, title, role. Creators and guests also get the article's standfirst. Mentioned appearances say "Mentioned in this episode".
- **Who gets a page, identity, photos, merging:** unchanged from the pilot, including the rules added on 2027-01-02. Mentioned-only pages also lose Wikidata links, since a namesake match is the same risk as the photo.
- **Wikidata lookups:** in the background, slowly, cached, once per name.
- **Quotes and a personal line:** on request, for one person, from an admin button on their page. Used for people about to be contacted.
- **New episodes:** picked up from the index as it processes them. No extra call.

## Step 1: measure before building out
Compare the index's roles with the pilot's on the episodes both cover (70 or more): share of creators and guests found, wrong roles, people on air who were absent. My call for passing: at least 9 in 10 of the pilot's creators and guests found, and at most 1 in 20 given a creator or guest role wrongly. If it fails, move to B for creators and guests.

## The running pilot
Its finished episodes are the yardstick. It does not need to reach 200.

## Left to the builder
Storage, how often pages are rebuilt, lookup pacing.
