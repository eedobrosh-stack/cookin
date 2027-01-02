"""Creator pages for the whole archive, from the people the site's index already stores (no model calls).

Design: docs/superpowers/specs/2027-01-02-creators-backfill-design.md
"""
import json
import os
import re
import threading
import time

import pawed_people as pp
import vidsum_articles as va
import vidsum_render

ROLE = {"host": "creator", "guest": "guest", "mentioned": "mentioned"}
WD_PATH = os.path.join(va.multiuser.DATA_DIR, "vidsum_people_wikidata.json")
QUOTE_EPISODES = 10
_CACHE = None                              # the last build; page requests only ever read this
_SEEN = {}
NAMES_MAX_AGE_S = 86400                    # how long text search keeps one list of names before rereading the archive with a newer one


def _str(x):
    return x if isinstance(x, str) else ""


def _names(p):
    return {k for k in (pp.pawed_index._key(_str(p.get("en"))), pp.pawed_index._key(_str(p.get("he")))) if k}


def _index_people(ent):
    people = ent.get("people") if isinstance(ent, dict) and ent.get("llm") else None
    return people if isinstance(people, list) else None


def compare(store, articles):
    """How the index's on-air people (host / guest) match the pilot's (creator / guest), over the episodes both read."""
    index = {a.get("vid"): a["ent"] for a in articles if isinstance(a.get("ent"), dict) and a["ent"].get("llm")}
    episodes = pilot_on = found = index_on = wrong = 0
    for vid, e in (store.get("episodes") or {}).items():
        if vid not in index:
            continue
        episodes += 1
        want = [_names(m) for m in e.get("mentions") or [] if m.get("sure") and m.get("role") in ("creator", "guest")]
        got = [_names(p) for p in _index_people(index[vid]) or [] if isinstance(p, dict) and p.get("role") in ("host", "guest")]
        pilot_on, index_on = pilot_on + len(want), index_on + len(got)
        found += sum(1 for w in want if any(w & g for g in got))
        wrong += sum(1 for g in got if not any(g & w for w in want))
    return {"episodes": episodes, "pilot_on_air": pilot_on, "found_pct": round(100 * found / pilot_on) if pilot_on else 0,
            "index_on_air": index_on, "wrong_pct": round(100 * wrong / index_on) if index_on else 0}


def index_episodes(articles, items):
    """{vid: episode} in the pilot store's shape. items: public episodes by slug; anything else is left out."""
    out = {}
    for a in articles:
        item, people = items.get(a.get("slug")), _index_people(a.get("ent"))
        if not item or not item.get("vid") or people is None:
            continue
        en = a.get("en") if isinstance(a.get("en"), dict) else {}
        mentions = []
        for p in people:
            if not isinstance(p, dict) or not (_str(p.get("en")) or _str(p.get("he"))):
                continue
            m = {"kind": "person", "en": _str(p.get("en")), "he": _str(p.get("he")), "role": ROLE.get(p.get("role"), "mentioned"), "sure": True,
                 "line_en": en.get("standfirst") or "", "line_he": a.get("standfirst") or "", "summary": True}
            if m["role"] == "guest":              # the index sometimes calls the episode's subject its guest: no summary on their page
                m.update(sensitive=True, line_en="", line_he="")
            mentions.append(m)
        out[item["vid"]] = {"slug": item["slug"], "show": item.get("channel") or a.get("channel") or "", "date": (item.get("released") or "")[:10],
                            "title": a.get("title") or "", "title_en": en.get("title") or "", "lang": item.get("lang") or "",
                            "kind": item.get("kind") or "yt", "topics": item.get("topics") or [], "mentions": mentions}
    return out


# ------------------------------------------------------------------ mentions the index missed ---
_PREFIXES = ("ו", "ול")                   # "and", "and to". Other one-letter prefixes also start real names (לירון is not "to Yaron").


def found_names(text, names):
    """Which of these full names (2 or 3 words, English or Hebrew) the text spells out. names: {normalized name: person key}."""
    words = [w for w in (pp.pawed_index._key(t) for t in re.split(r"[\s,;:!?()\[\]\u05be/\u2013\u2014]+", pp._NIQQUD.sub("", text or ""))) if w]
    found = set()
    for n in (2, 3):
        for i in range(len(words) - n + 1):
            gram = " ".join(words[i:i + n])
            key = names.get(gram)
            for prefix in _PREFIXES if not key else ():
                if gram.startswith(prefix):
                    key = key or names.get(gram[len(prefix):])
            if key:
                found.add(key)
    return found


def add_missed(episodes, people, read_article, seen, now=None, pause=0.0):
    """Add a "mentioned" entry wherever a person who already has a page is named in the full text but not listed. seen keeps the search results."""
    now = time.time() if now is None else now
    if not seen or now - seen["at"] > NAMES_MAX_AGE_S:
        names, who = {}, {}
        for p in people.values():
            for lang in ("en", "he"):
                if pp._full_name(p.get(lang)):
                    names[pp.pawed_index._key(p[lang])] = p["key"]
            who[p["key"]] = (p["en"], p["he"])
        seen.clear()
        seen.update({"at": now, "names": names, "who": who, "hits": {}})
    added = 0
    for ep in episodes.values():
        hits = seen["hits"].get(ep["slug"])
        if hits is None:
            try:
                a = read_article(ep["slug"])
                hits = found_names(pp._body(a) + "\n" + pp._body(a.get("en") or {}), seen["names"])
            except OSError:
                continue
            except Exception as e:                       # one bad file must not stop the build; remembered, so it is not reread hourly
                va.log(f"people text search {e.__class__.__name__}: {str(e)[:80]}")
                hits = set()
            seen["hits"][ep["slug"]] = hits
            if pause:
                time.sleep(pause)
        listed = set().union(*[_names(m) for m in ep["mentions"]]) if ep["mentions"] else set()
        for key in hits:
            en, he = seen["who"][key]
            if not ({key} | _names({"en": en, "he": he})) & listed:
                ep["mentions"].append({"kind": "person", "en": en, "he": he, "role": "mentioned", "sure": True, "found": True})
                added += 1
    return added


# ------------------------------------------------------------------ build and cache ---
def load_wd():
    try:
        with open(WD_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_wd(cache):
    with open(WD_PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(WD_PATH + ".tmp", WD_PATH)


def _wanted(episodes, counts, known):
    """{key: name} still to look up on Wikidata: full names on air, or named in 3 or more articles. People on air and the most named first."""
    found = {}
    for e in episodes.values():
        for m in e.get("mentions") or []:
            k, on_air = pp._key(m), m.get("role") != "mentioned"
            if k in known or " " not in k or not m.get("sure") or not m.get("en") or not (on_air or counts.get(k, 0) >= 3):
                continue
            name, was = found.get(k, (m["en"], False))
            found[k] = (name, was or on_air)
    return {k: found[k][0] for k in sorted(found, key=lambda k: (not found[k][1], -counts.get(k, 0), k))}


def role_counts(people):
    """How many people held each role, and how many held exactly each mix of roles (every person is in one mix)."""
    mixes = [tuple(r for r in pp.ROLES if any(a["role"] == r for a in p["apps"])) for p in people.values()]
    out = {"ever " + r: sum(r in m for m in mixes) for r in pp.ROLES}
    for mix in (("creator",), ("guest",), ("mentioned",), ("creator", "guest"), ("creator", "mentioned"), ("guest", "mentioned"), pp.ROLES):
        out[" + ".join(mix) + (" only" if len(mix) == 1 else "")] = mixes.count(tuple(mix))
    return out


def build():
    global _CACHE
    began = time.time()
    items = {i["slug"]: i for i in va.public_items()}
    visible = {i.get("vid") for i in items.values()}
    store = pp.load_store()
    episodes = index_episodes(va._article_index(), items)
    episodes.update({v: e for v, e in store["episodes"].items() if v in visible})      # the pilot read these fully
    wikidata = dict(store["wikidata"], **load_wd())
    counts = pp.archive_counts(visible)

    def make():
        return pp.build_people(episodes, visible, wikidata, counts, with_links=False)

    people = make()
    if add_missed(episodes, people, lambda slug: pp._read(va.ART_DIR, slug), _SEEN, pause=0.01):
        people = None                                    # let the first set go before building the second
        people = make()
    by_vid = {}
    for slug, p in people.items():
        for a in p["apps"]:
            by_vid.setdefault(a["vid"], []).append(slug)
    on_air = sum(1 for p in people.values() if any(a["role"] != "mentioned" for a in p["apps"]))
    stats = {"pages": len(people), "creator_guest": on_air, "episodes": len(episodes),
             "built": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()), "build_seconds": int(time.time() - began), **role_counts(people)}
    _CACHE = {"people": people, "by_vid": by_vid, "wanted": _wanted(episodes, counts, wikidata), "stats": stats,
              "store": dict(store, episodes=episodes, wikidata=wikidata, counts=counts)}
    va.log(f"people backfill: {stats['pages']} pages from {len(episodes)} episodes in {stats['build_seconds']}s")


def cached():
    return _CACHE


def visible_only(p, vids):
    """The person without episodes taken down or made private since the last build; None when nothing is left."""
    apps = [a for a in p["apps"] if a["vid"] in vids]
    return dict(p, apps=apps) if apps else None


def reels_of(p, store, limit=12):
    """A creator's own moments, from the reels the episodes already have. Only creators: the index is too loose about guests."""
    out, read = [], 0
    for a in p["apps"]:
        if a["role"] != "creator" or store["reels"].get(a["vid"]):       # the pilot's reels come with person_media
            continue
        if len(out) >= limit or read >= 40:
            break
        read += 1
        try:
            art = pp._read(va.ART_DIR, a["slug"])
            if not vidsum_render.reel_media(art):
                continue
            e = store["episodes"].get(a["vid"]) or {}
            mine = [r for r in pp.reels_for(art.get("reels"), e.get("mentions") or []) if r["key"] in p["keys"]]
        except Exception:
            continue
        vid = vidsum_render.reel_vid(art)
        out += [dict(r, vid=vid, slug=a["slug"], show=a["show"], kind="yt" if vid else "rss") for r in mine]
    return out[:limit]


def fill_with(slug):
    """One person with their "appears with" list."""
    c = _CACHE
    p = c["people"][slug]
    shared = {}
    for a in p["apps"]:
        for other in c["by_vid"].get(a["vid"], []):
            if other != slug:
                shared[other] = shared.get(other, 0) + 1
    names = {s: {"en": c["people"][s]["en"] or c["people"][s]["he"], "he": c["people"][s]["he"] or c["people"][s]["en"]} for s in shared}
    return dict(p, **{"with": shared, "with_names": names})


def lookup_some(n, fetch=pp._get_json, pause=1.0):
    """Look up up to n waiting names. A network error is not an answer: nothing is cached and the batch stops."""
    cache, done = load_wd(), 0
    for key, name in (_CACHE or {}).get("wanted", {}).items():
        if done >= n:
            break
        if key in cache:
            continue
        try:
            cache[key] = pp.wikidata_match(name, fetch) or {}
        except Exception as e:
            va.log(f"people wikidata {key}: {str(e)[:80]}")
            break
        done += 1
        time.sleep(pause)
    if done:
        _save_wd(cache)
    return done


# ------------------------------------------------------------------ statements the articles highlighted ---
def _quote_blocks(art):
    blocks = art.get("blocks") if isinstance(art, dict) else None
    return [b for b in blocks or [] if isinstance(b, dict) and b.get("type") == "quote"]


def _speaker(block):
    """The name part of a speaker line ("name, a few words of context")."""
    return re.split(r"[,(|\u3001\uff0c\uff08\u2013\u2014]| - ", _str((block or {}).get("speaker")))[0].strip()


def _said_by(block, names):
    return pp.pawed_index._key(_speaker(block)) in names


def _at(block, blocks):
    """The one quote in `blocks` from the same moment. Editions are written separately, so position proves nothing."""
    when = pp.seconds((block or {}).get("ts"))
    near = [b for b in blocks if when is not None and pp.seconds(b.get("ts")) is not None and abs(pp.seconds(b.get("ts")) - when) <= 2]
    return near[0] if len(near) == 1 else None


def _paired(he, en, names):
    """(Hebrew, English) for each quote of theirs; each side only if its own speaker line names them."""
    mine_he, mine_en = [b for b in he if _said_by(b, names)], [b for b in en if _said_by(b, names)]
    out, used = [], set()
    for h in mine_he:
        e = _at(h, mine_en)
        e = e if e is not None and _at(e, mine_he) is h else None
        used.add(id(e))
        out.append((h, e or {}))
    return out + [({}, e) for e in mine_en if id(e) not in used]


def _edition(h, e, own, names):
    """The same quote in another edition: same moment, and a speaker line in Latin letters must still be theirs."""
    b = _at(e or h, [x for x in own if _said_by(x, names)])
    if b is None:                                            # a speaker line in another script cannot be checked: only if it is alone
        b = _at(e or h, own)
        if b is not None and any("a" <= c <= "z" for c in _speaker(b).lower()):
            b = None
    return b if b is not None and _str(b.get("text")) else None


def highlights(p, read_article, limit=30, lang=""):
    """The pull quotes their episodes' articles attribute to this creator or guest."""
    names = {pp.pawed_index._key(p[k]) for k in ("en", "he") if pp._full_name(p.get(k))}
    if not names or all(a["role"] == "mentioned" for a in p["apps"]):
        return []
    out = []
    for a in p["apps"][:100]:                                # the page lists no more than these
        if len(out) >= limit:
            break
        try:
            art = read_article(a["slug"])
            mine = _paired(_quote_blocks(art), _quote_blocks(art.get("en")), names)
            vid = vidsum_render.reel_vid(art) if mine else ""
            own = _quote_blocks((art.get("tr") or {}).get(lang)) if mine and lang not in ("", "he", "en") else []
        except Exception:                                    # one bad or missing article must not empty the page
            continue
        for h, e in mine:
            if not _str(h.get("text") or e.get("text")):
                continue
            out.append({"text_he": _str(h.get("text")), "text_en": _str(e.get("text")), "speaker_he": _str(h.get("speaker")),
                        "speaker_en": _str(e.get("speaker")), "ts": _str(h.get("ts") or e.get("ts")), "vid": vid, "slug": a["slug"],
                        "kind": "yt" if vid else "rss", "title": a.get("title") or "", "title_en": a.get("title_en") or "",
                        "date": a.get("date") or "", "show": a.get("show") or ""})
            b = _edition(h, e, own, names)
            if b:
                out[-1].update({"text_" + lang: _str(b["text"]), "speaker_" + lang: _str(b.get("speaker")), "edition": True})
    return out[:limit]


# ------------------------------------------------------------------ quotes on request ---
def quotes_for_person(slug):
    """Quotes for one person's newest appearances on air. Shares the pilot's lock, so neither overwrites the other's store."""
    c = _CACHE
    p = (c or {}).get("people", {}).get(slug)
    if not p:
        return
    public = {i.get("vid") for i in va.public_items()}
    with pp._RUNNING:
        store, tried = pp.load_store(), 0
        for a in p["apps"]:                                    # newest first
            vid = a["vid"]
            if tried >= QUOTE_EPISODES:
                break
            if a["role"] == "mentioned" or vid not in public or vid in store["quotes"]:
                continue
            try:
                transcript = pp._read(va.TR_DIR, vid).get("transcript") or ""
                if not transcript:
                    continue
                tried += 1
                store["quotes"][vid] = pp.extract_quotes(vid, transcript, c["store"]["episodes"][vid]["mentions"])
            except Exception as e:
                va.log(f"people quotes {a['slug']}: {str(e)[:160]}")
                continue
            pp._save_store(store)


def _loop():
    time.sleep(300)                                            # let a fresh start settle first
    while True:
        try:
            build()
            until = time.time() + 3600
            while time.time() < until:
                if not lookup_some(20):
                    time.sleep(600)
        except Exception as e:
            va.log(f"people backfill: {str(e)[:160]}")
            time.sleep(600)


def start():
    threading.Thread(target=_loop, daemon=True, name="people-backfill").start()
