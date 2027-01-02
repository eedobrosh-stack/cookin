# Creator images and social links

## Intent
Creator pages are meant to be sent to creators so they share them. Today 80 sampled creator pages show 0 photos and 1 link. Give every creator page an image and the social links that the creator's own show publishes. Creators first; guests and mentioned people are a later step.

## Approaches
1. **Own show data (chosen).** Feed, YouTube channel and show website, plus Wikidata when the show data confirms the match. Free. Weakness: often the show's art and accounts rather than the person's.
2. Own show data plus a web search per creator, checked by a model. More personal accounts, costs money, can pick the wrong person, needs review.
3. Admin pastes photo and links by hand. Accurate, does not scale.

## What to collect, per source
- Podcast feed: show artwork, website, social addresses in the show description, owner email (stored for later outreach, shown to admin only).
- YouTube channel: avatar and social addresses in the channel description (Data API, existing key).
- Show website home page: social addresses.

## Rules
- A link is kept only when it is a profile address (not a post, reel, share or embed) on X, Instagram, LinkedIn, Facebook, TikTok or YouTube, plus the show website.
- A kept account is **personal** when its handle spells the person's name, and **the show's** when its handle spells the show's name or the website's domain name. Anything else is dropped: show sites link to friends and sponsors.
- Show accounts and website are labelled with the show's name.
- Image, first that exists: Wikidata photo with licence credit (the match confirmed by a link the show or an episode publishes); YouTube channel avatar; show artwork; initials. Artwork and avatar are captioned with the show's name.
- No generated portraits. No photos taken from social profiles.
- A creator with several shows takes the image of the show with the most episodes, and links from all of them.
- Guests and mentioned people never get show art or show links.

## Behaviour
- A background job reads one source at a time, slowly, and refreshes each weekly. Results are kept on disk. A failed read keeps the previous result.
- Pages read the stored results when rendered, so the people build uses no more memory.
- The people list shows a small image per creator and a line: creators with an image, creators with a link.
- Pages stay admin-only.

## Not in this step
Admin editing or removing a photo or link, web search, guests, public pages.
