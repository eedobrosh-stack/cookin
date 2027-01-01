# Pawed Creators: a page per person

Status: draft for approval, 2027-01-01.

## Intent
Pawed's traffic is mostly bots. A page per person gives creators and guests something worth sharing: "you've been Pawed", one link with everything they said across shows. The page is built around the person, not a show.

## Goals
- One page per person across all shows and languages.
- Each appearance carries a role: Creator, Guest (or expert), or Mentioned. One person can have all three.
- Pages accurate enough that the person is happy to share theirs.
- A list of creators and guests we can contact.

## Non-goals (first version)
- Show pages.
- Sending outreach (email, DM, X). The admin list supports it; sending is a separate, confirmed step.
- Self-service accounts. Claim, fix and remove go through a form handled by the admin.
- Follow alerts, embeddable badge.
- Profile text in languages other than Hebrew and English (my call).

## Anti-goals
- A quote attributed to the wrong person.
- Two people merged into one page, or a private person getting a page because they were mentioned.
- AI-generated portraits or lookalikes.
- Guessed social links.
- Thousands of near-empty pages indexed by search engines.
- Slowing article writing or the site.

## Who gets a page
| Role | Page when |
|---|---|
| Creator (regular host or owner of a show) | any appearance |
| Guest / expert | any appearance |
| Mentioned only | matched to a Wikipedia/Wikidata person AND mentioned in 3 or more episodes |

Mentions below the bar are still stored, so a page appears when the person crosses it. Only public episodes count; a deleted or taken-down episode removes its appearance.

My call: a page with a single appearance exists but is `noindex` until it has two.

## What a Mentioned appearance may say
The line for any Mentioned appearance never repeats accusations, insults or rumours, even when the show said them. It uses a neutral form such as "discussed in the context of the election". When in doubt, use the neutral form. This applies to every person, including creators and guests mentioned elsewhere.

## Page (`/person/<slug>`)
Order, with empty sections hidden:
1. Header: name, one-line bio from their appearances (labelled automatic), role counts, social links, image, Share, "Claim or fix this page".
2. Best moments: reels where this person is the identified speaker.
3. In their words: quotes, original language, translation under it, play from that timestamp.
4. Talks about: topic tags.
5. Appearances: filter All / Creator / Guest / Mentioned; role badge, show, date, title, one line on what this person said (or what was said about them), link to the article.
6. Appears with: links to other people pages.

Hebrew pages are right to left. A share preview image carries the name and one quote (name only when there is no verified quote).

Image: initials by default; a Wikimedia Commons photo with its licence credit for public figures; the person's own photo after a claim. Social links only from episode descriptions, feeds or Wikidata.

## Approaches
- A. Extract from existing articles and episode descriptions. Cheap, fast backfill of about 8,800. Misses people; quotes stay translated.
- B. Extract from full transcripts. Better coverage, original quotes, exact times. Costs far more.
- **C. Both (chosen).** A finds who appears where and in what role. The transcript is read only to get quotes for creators and guests. Accuracy money goes on the pages people will be asked to share.

## How
**What exists (found while planning):** `pawed_index.py` already stores people and roles (host / guest / mentioned) for nearly every article; 9,822 people appear in two or more. It reads only the first 3,500 characters of each article, keeps no confidence or per-person line, and includes first names and some non-persons. Pass 1 reuses its name keys and its archive-wide counts, and reads the full article.

My call: a single-word name gets no page unless matched to a Wikidata person.

**Pass 1 (every public article):** input is article text, title, episode description, show name and feed author. Output per person: name as written, Latin-script name, role, confidence, one line in Hebrew and English.

**Pass 2 (creators and guests):** input is the stored transcript. Output quotes with timestamp and the evidence that this person is the speaker. A quote is kept only if (a) code finds its words in the transcript near that time and (b) the speaker is clear. Transcripts do not label speakers, so doubtful attribution means no quote. No transcript means no quotes for that episode.

**Identity:** Wikidata ID when matched; for creators and guests a name match alone is not enough (the episode description must link to an account Wikidata lists, since a namesake's photo on the wrong page is the worst failure). Otherwise normalized name. Same name without an ID merges only when the shows overlap; otherwise two pages. Admin can merge, split, edit, hide.

**Model and load:** the existing LunaRoute writer model, with no new paid services in the pilot, at the lowest priority so new articles are never delayed. Storage on the server data disk (builder's choice of format).

**Wiring:** people pages go in the sitemap; article pages link names to people pages; the existing takedown form is extended for claim / fix / remove. A removed person stays removed and is not recreated by later runs.

**Admin list:** creators and guests with appearance count, page link, social links and the feed's owner email where the feed publishes one (not read today).

## Rollout
Two build plans: the admin-only pilot first; public pages, sitemap, article links, claim form, admin editing and owner emails after the review.

1. Pilot: about 200 episodes, Hebrew and English mixed, pages visible to admin only.
2. Review about 20 pages. My call for passing: no misattributed quote, no wrong merge, at most 1 page with another factual error, and no Mentioned line repeating an accusation, insult or rumour. Report measured tokens, cost and time, the projected backfill, and the yield: how many creator and guest pages got at least one quote or reel. If the yield is under half, decide on speaker identification before any backfill.
3. With your approval: backfill, make pages public, run on new episodes.
4. Outreach, separately.

## Left to the builder
Storage format, prompt wording, slug rules, page styling within the site's look, matching thresholds.
