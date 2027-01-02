"""Creator pages for the whole archive, from the people the site's index already stores (no model calls).

Design: docs/superpowers/specs/2027-01-02-creators-backfill-design.md
"""
import re
import time

import pawed_people as pp

ROLE = {"host": "creator", "guest": "guest", "mentioned": "mentioned"}
NAMES_MAX_AGE_S = 86400                    # how long text search keeps one list of names before rereading the archive with a newer one


def _names(p):
    return {k for k in (pp.pawed_index._key(p.get("en")), pp.pawed_index._key(p.get("he"))) if k}


def compare(store, articles):
    """How the index's on-air people (host / guest) match the pilot's (creator / guest), over the episodes both read."""
    index = {a.get("vid"): a["ent"] for a in articles if isinstance(a.get("ent"), dict) and a["ent"].get("llm")}
    episodes = pilot_on = found = index_on = wrong = 0
    for vid, e in (store.get("episodes") or {}).items():
        if vid not in index:
            continue
        episodes += 1
        want = [_names(m) for m in e.get("mentions") or [] if m.get("sure") and m.get("role") in ("creator", "guest")]
        got = [_names(p) for p in index[vid].get("people") or [] if isinstance(p, dict) and p.get("role") in ("host", "guest")]
        pilot_on, index_on = pilot_on + len(want), index_on + len(got)
        found += sum(1 for w in want if any(w & g for g in got))
        wrong += sum(1 for g in got if not any(g & w for w in want))
    return {"episodes": episodes, "pilot_on_air": pilot_on, "found_pct": round(100 * found / pilot_on) if pilot_on else 0,
            "index_on_air": index_on, "wrong_pct": round(100 * wrong / index_on) if index_on else 0}


def index_episodes(articles, items):
    """{vid: episode} in the pilot store's shape. items: public episodes by slug; anything else is left out."""
    out = {}
    for a in articles:
        item, ent = items.get(a.get("slug")), a.get("ent")
        people = ent.get("people") if isinstance(ent, dict) and ent.get("llm") else None
        if not item or not item.get("vid") or not isinstance(people, list):
            continue
        en = a.get("en") or {}
        mentions = [{"kind": "person", "en": p.get("en") or "", "he": p.get("he") or "", "role": ROLE.get(p.get("role"), "mentioned"), "sure": True,
                     "line_en": en.get("standfirst") or "", "line_he": a.get("standfirst") or ""}
                    for p in people if isinstance(p, dict) and (p.get("en") or p.get("he"))]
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
    for e in episodes.values():
        hits = seen["hits"].get(e["slug"])
        if hits is None:
            try:
                a = read_article(e["slug"])
                hits = found_names(pp._body(a) + "\n" + pp._body(a.get("en") or {}), seen["names"])
            except (OSError, ValueError):
                continue
            seen["hits"][e["slug"]] = hits
            if pause:
                time.sleep(pause)
        listed = set().union(*[_names(m) for m in e["mentions"]]) if e["mentions"] else set()
        for key in hits:
            en, he = seen["who"][key]
            if not ({key} | _names({"en": en, "he": he})) & listed:
                e["mentions"].append({"kind": "person", "en": en, "he": he, "role": "mentioned", "sure": True})
                added += 1
    return added
