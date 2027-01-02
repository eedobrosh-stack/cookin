"""Creator pages (pilot): who appears in each episode, what they said, and the person records the pages are built from.

Design: docs/superpowers/specs/2027-01-01-creators-profiles-design.md
"""
import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

import pawed_index
import vidsum_articles as va

ROLES = ("creator", "guest", "mentioned")
RULES_V = 2                  # bump when the names prompt changes: episodes read under an older one are read again
STORE_PATH = os.path.join(va.multiuser.DATA_DIR, "vidsum_people.json")
_RUNNING = threading.Lock()


def _s(x, n=300):
    return re.sub(r"\s+", " ", x).strip()[:n] if isinstance(x, str) else ""


def _body(a):
    parts = [a.get("title") or "", a.get("standfirst") or ""] + [k for k in a.get("key_points") or [] if isinstance(k, str)]
    for b in a.get("blocks") or []:
        parts.append(b.get("text") or "")
        parts.extend(i for i in b.get("items") or [] if isinstance(i, str))
    return "\n".join(p for p in parts if p)


def _prompt(article, description, feed_author):
    en = article.get("en") or {}
    src = {"show": article.get("channel") or "", "show_author": feed_author or "", "episode_title": article.get("src_title") or article.get("title") or "",
           "episode_description": (description or "")[:3000], "article": _body(article), "article_english": _body(en) if en else ""}
    return ("List the real PERSONS who appear in or are named in this podcast episode (given as a written article of it).\n"
            "For each: kind = \"person\" for a real human, \"other\" for a show, company, organisation or place; en = full name in usual English spelling; he = the name in Hebrew, empty if unknown; role = \"creator\" (a regular host or owner of the show), "
            "\"guest\" (interviewed or a main speaker, not a regular) or \"mentioned\" (everyone else, including a regular host who is absent from this episode); sure = true only when the text makes the identity and role clear; "
            "line_en / line_he = one sentence on what this person said (creator, guest) or what was said about them (mentioned); "
            "context_en / context_he = a short neutral noun phrase for the topic they came up in (for example \"the election\"); "
            "sensitive = true if that sentence involves any accusation, insult, rumour or allegation, whether made by them or about them, otherwise false.\n"
            "Named individuals only, never shows, companies or roles. At most 30, the most important first. Never invent. "
            "Output ONLY one valid JSON object, no markdown, never use the ASCII double-quote character inside a string value. Shape: "
            '{"people":[{"kind":"person","en":"","he":"","role":"","sure":true,"line_en":"","line_he":"","context_en":"","context_he":"","sensitive":false}]}\n\nEPISODE:\n'
            + json.dumps(src, ensure_ascii=False))


def parse_mentions(res):
    people = res.get("people") if isinstance(res, dict) else None
    out = []
    for p in people[:30] if isinstance(people, list) else []:
        if not isinstance(p, dict) or not (_s(p.get("en")) or _s(p.get("he"))) or p.get("kind") == "other":
            continue
        role = "creator" if p.get("role") in ("creator", "host") else p.get("role")
        out.append({"kind": "person" if p.get("kind") == "person" else "", "en": _s(p.get("en"), 80), "he": _s(p.get("he"), 80), "role": role if role in ROLES else "mentioned", "sure": p.get("sure") is True,
                    "line_en": _s(p.get("line_en")), "line_he": _s(p.get("line_he")), "context_en": _s(p.get("context_en"), 80),
                    "context_he": _s(p.get("context_he"), 80), "sensitive": p.get("sensitive") is not False})
    return out


def shown_line(m, lang):
    """A mentioned person's page only says they came up: even a topic phrase can repeat an allegation or a jibe.
    A creator's or guest's sentence is shown as written unless it carries an accusation (theirs or about them)."""
    if m.get("role") == "mentioned":
        return "הוזכר בפרק" if lang == "he" else "Mentioned in this episode"
    if m.get("sensitive") is False or "sensitive" not in m:
        return m.get("line_" + lang) or ""
    ctx = m.get("context_" + lang) or ""
    if lang == "he":
        return "דיבר/ה על " + ctx if ctx else "השתתף/ה בפרק"
    return "Talked about " + ctx if ctx else "Took part in this episode"


def _ask(task, vid, prompt, max_tokens):
    """One model call, logged on both sides so a stalled pilot shows where it stands."""
    began = time.time()
    va.log(f"{task} {vid}: asking the model")
    with va.tok_ctx(task, vid):
        res = va._luna(prompt, max_tokens=max_tokens)[0]
    va.log(f"{task} {vid}: answered in {int(time.time() - began)}s")
    return res


def extract_mentions(article, description="", feed_author=""):
    res = _ask("people", article.get("vid"), _prompt(article, description, feed_author), 12000)
    return parse_mentions(res)


# ------------------------------------------------------------------ identity ---
_NOT_A_PERSON = re.compile(r"\b(podcast|panel|institute|radio|fm|news|show|council|committee|university)\b|פודקאסט|פאנל|המכון", re.I)


def _key(m):
    return pawed_index._key(m.get("en") or m.get("he"))


_TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms", "sir", "rabbi", "president", "senator", "judge", "minister", "coach", "the",
           "דר", "הרב", "רבי", "פרופ", "פרופסור", "עוד", "השר"}


def _full_name(name):
    """At least two real words once titles are set aside: "Rabbi Dana" and "Dana C." are not full names."""
    words = [w for w in re.sub(r"[.'\"\u05f3\u05f4]", "", name or "").lower().split() if w not in _TITLES]
    return len([w for w in words if len(w) >= 2]) >= 2


def _same_link(a, b):
    return a.lower().rstrip("/") == b.lower().rstrip("/")


def _corroborated(mention, match):
    """A name alone does not say which namesake this is: the episode must link to the same account Wikidata lists."""
    return any(_same_link(u, v) for u in (mention.get("links") or {}).values() for v in (match.get("links") or {}).values())


def _he_name(m):
    """The Hebrew full name, comparable: transliterations vary in English far more than the Hebrew spelling does."""
    name = _NIQQUD.sub("", m.get("he") or "")
    return " ".join(re.sub(r"[.'\"\u05f3\u05f4]", "", name).split()) if _full_name(name) else ""


def build_people(episodes, visible, wikidata, archive_counts, with_links=True):
    """{page slug: Person}. One full name, or one Hebrew full name, is one person on every show; a shorter name stays within its show.
    A Wikidata ID (for mentions, or people on air whose link confirms it) joins spellings too."""
    shows = {pawed_index._key(e.get("show")) for e in episodes.values()}
    kept = []
    for vid, e in sorted(episodes.items()):
        if vid not in visible:
            continue
        for m in e.get("mentions") or []:
            k = _key(m)
            name = m.get("en") or m.get("he")
            if not k or not m.get("sure") or _NOT_A_PERSON.search(name) or name.lower().startswith("the ") \
                    or (k in shows and m.get("kind") != "person"):
                continue
            kept.append((vid, e, m, k, pawed_index._key(e.get("show"))))
    hebrew, anywhere = {}, {}
    for _, _, m, k, show in kept:
        if _he_name(m):
            hebrew.setdefault((show, k), _he_name(m))
            anywhere.setdefault(k, set()).add(_he_name(m))
    groups = {}
    for vid, e, m, k, show in kept:
        match = wikidata.get(k) or {}
        qid = match.get("qid") if m["role"] == "mentioned" or _corroborated(m, match) else None
        he = hebrew.get((show, k)) or (next(iter(anywhere[k])) if len(anywhere.get(k, ())) == 1 else None)
        full = he or _full_name(m.get("en") or m.get("he"))
        gid = ("qid", qid) if qid else ("name", he or k) if full else ("show", show, k)
        g = groups.setdefault(gid, {"qid": qid, "items": {}})
        old = g["items"].get(vid)
        if not old or ROLES.index(m["role"]) < ROLES.index(old[2]["role"]):       # one appearance per episode, the strongest role
            g["items"][vid] = (vid, e, m, k)
    named = {}
    for gid, g in groups.items():
        if gid[0] == "name":
            for i in g["items"].values():
                named.setdefault(i[3], gid)
    for gid in [x for x in groups if x[0] == "qid"]:           # the same name matched on Wikidata and on air is one page
        g = groups[gid]
        target = next((named[i[3]] for i in g["items"].values() if i[3] in named), None)
        if not target:
            continue
        t = groups[target]
        if any(i[2]["role"] != "mentioned" for i in g["items"].values()):     # corroborated on air: the merged page may keep it
            t["qid"] = g["qid"]
        for vid, item in g["items"].items():
            old = t["items"].get(vid)
            if not old or ROLES.index(item[2]["role"]) < ROLES.index(old[2]["role"]):
                t["items"][vid] = item
        del groups[gid]
    people, by_vid = {}, {}
    for g in sorted(groups.values(), key=lambda g: (min(i[3] for i in g["items"].values()), min(g["items"]))):
        qid, items = g["qid"], list(g["items"].values())
        keys = sorted({i[3] for i in items})
        k = max(keys, key=lambda x: sum(i[3] == x for i in items))
        on_air = any(i[2]["role"] != "mentioned" for i in items)
        if not qid and not _full_name(items[0][2].get("en") or items[0][2].get("he")):
            continue
        if all(i[2].get("found") for i in items):          # text search adds appearances to people, never a page of its own
            continue
        if not on_air and not (qid and max(archive_counts.get(x, 0) for x in keys) >= 3):
            continue
        en = next((i[2]["en"] for i in items if i[3] == k and i[2]["en"]), "")
        he = next((i[2]["he"] for i in items if i[2]["he"]), "")
        base = slug = va.slugify(en or he)
        n = 2
        while slug in people:
            slug, n = "%s-%d" % (base, n), n + 1
        wd = next((wikidata[x] for x in keys if (wikidata.get(x) or {}).get("qid") == qid), {}) if qid else {}
        apps = [{"vid": v, "slug": e.get("slug"), "show": e.get("show"), "date": e.get("date") or "", "title": e.get("title") or "", "title_en": e.get("title_en") or "", "topics": e.get("topics") or [], "role": m["role"],
                 "summary": bool(m.get("summary")) and shown_line(m, "en") == (m.get("line_en") or ""), "line_en": shown_line(m, "en"), "line_he": shown_line(m, "he")} for v, e, m, _ in items]
        apps.sort(key=lambda a: a["date"], reverse=True)
        photo = wd if on_air else {}          # a name match can be a namesake: no face on someone who was only talked about
        people[slug] = {"slug": slug, "key": k, "keys": keys, "en": en, "he": he, "qid": qid, "image": photo.get("image") or "", "image_credit": photo.get("image_credit") or "",
                        "links": {**{k2: v2 for i in items for k2, v2 in (i[2].get("links") or {}).items()}, **((wd.get("links") or {}) if on_air else {})}, "apps": apps, "with": {}}
        for a in apps:
            by_vid.setdefault(a["vid"], []).append(slug)
    for slugs in by_vid.values() if with_links else ():     # pairwise over a whole archive is memory the server does not have
        for a in slugs:
            for b in slugs:
                if a != b:
                    people[a]["with"][b] = people[a]["with"].get(b, 0) + 1
    for p in people.values():
        p["with_names"] = {s: {"en": people[s]["en"] or people[s]["he"], "he": people[s]["he"] or people[s]["en"]} for s in p["with"]}
    return people


# ------------------------------------------------------------------ wikidata ---
def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "pawed/1.0 (https://pawed.io)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _claim(entity, prop):
    try:
        return entity["claims"][prop][0]["mainsnak"]["datavalue"]["value"]
    except (KeyError, IndexError, TypeError):
        return None


def wikidata_match(name_en, fetch=_get_json):
    """The one human on Wikidata with exactly this name, or None. Network errors raise (the caller must not cache them)."""
    api = "https://www.wikidata.org/w/api.php?format=json&"
    def ask(url):
        res = fetch(url)
        if "error" in res:                                   # the API says "rate limited" with HTTP 200: not an answer
            raise ValueError("wikidata: %s" % str(res["error"])[:60])
        return res

    found = ask(api + urllib.parse.urlencode({"action": "wbsearchentities", "language": "en", "type": "item", "limit": 7, "search": name_en}))
    ids = [r["id"] for r in found.get("search") or []]
    if not ids:
        return None
    ents = ask(api + urllib.parse.urlencode({"action": "wbgetentities", "ids": "|".join(ids), "props": "claims|labels|aliases|sitelinks", "languages": "en|he"}))
    want, hits = name_en.strip().casefold(), []
    for e in (ents.get("entities") or {}).values():
        names = [l.get("value", "") for l in (e.get("labels") or {}).values()]
        names += [a.get("value", "") for al in (e.get("aliases") or {}).values() for a in al]
        if (_claim(e, "P31") or {}).get("id") == "Q5" and len(e.get("sitelinks") or {}) >= 5 and want in (n.casefold() for n in names):
            hits.append(e)
    if len(hits) != 1:
        return None
    e = hits[0]
    links = {}
    for prop, name, prefix in (("P2002", "x", "https://x.com/"), ("P6634", "linkedin", "https://www.linkedin.com/in/"), ("P856", "web", "")):
        v = _claim(e, prop)
        if isinstance(v, str) and (prefix + v).startswith("https://"):
            links[name] = prefix + v
    out = {"qid": e["id"], "image": "", "image_credit": "", "links": links}
    img = _claim(e, "P18")
    if img:
        info = ask("https://commons.wikimedia.org/w/api.php?" + urllib.parse.urlencode(
            {"format": "json", "action": "query", "titles": "File:" + img, "prop": "imageinfo", "iiprop": "url|extmetadata", "iiurlwidth": 300}))
        for page in ((info.get("query") or {}).get("pages") or {}).values():
            ii = (page.get("imageinfo") or [{}])[0]
            meta = ii.get("extmetadata") or {}
            artist = html.unescape(re.sub(r"<[^>]+>", "", (meta.get("Artist") or {}).get("value") or "")).strip()
            lic = (meta.get("LicenseShortName") or {}).get("value") or ""
            if ii.get("thumburl") and artist and lic:
                out["image"], out["image_credit"] = ii["thumburl"], artist + ", " + lic
    return out


# ------------------------------------------------------------------ quotes, reels, links ---
_STAMP = re.compile(r"\[((?:\d+:)?\d{1,2}:\d{2})\]")
_NIQQUD = re.compile(r"[\u0591-\u05c7]")


def seconds(ts):
    if not re.fullmatch(r"(?:\d+:)?\d{1,3}:\d{2}", str(ts or "")):
        return None
    n = 0
    for part in ts.split(":"):
        n = n * 60 + int(part)
    return n


def _words(text):
    return re.findall(r"\w+", re.sub(r"['\u2019\u05f3\u05f4\"]", "", _NIQQUD.sub("", text or "")).lower())


def find_quote(transcript, quote, ts, window_s=90):
    """Is the quote really said, word for word, within window_s of its timestamp?"""
    at, want = seconds(ts), _words(quote)
    if at is None or not want:
        return False
    parts = _STAMP.split(transcript or "")                  # [before, ts, text, ts, text, ...]
    near = []
    for stamp, text in zip(parts[1::2], parts[2::2]):
        if abs(seconds(stamp) - at) <= window_s:
            near += _words(text)
    return " %s " % " ".join(want) in " %s " % " ".join(near)


def parse_quotes(res, transcript, speakers):
    quotes = res.get("quotes") if isinstance(res, dict) else None
    out, count = [], {}
    for q in quotes if isinstance(quotes, list) else []:
        if not isinstance(q, dict) or q.get("sure") is not True:
            continue
        k, text, ts = pawed_index._key(_s(q.get("speaker"), 80)), _s(q.get("text"), 600), _s(q.get("ts"), 10)
        if k not in speakers or not 6 <= len(_words(text)) <= 60 or count.get(k, 0) >= 3 or not find_quote(transcript, text, ts):
            continue
        count[k] = count.get(k, 0) + 1
        out.append({"key": k, "text": text, "ts": ts, "he": _s(q.get("he"), 600)})
    return out


def _quote_prompt(transcript, names):
    return ("Below is part of an episode transcript with [m:ss] timestamps. It does not label who is speaking. People on the episode: " + ", ".join(names) + ".\n"
            "Pick up to 3 striking quotes per person. text = the exact words as they appear in the transcript, 6 to 60 words, original language, copied not paraphrased; "
            "ts = the timestamp just before the quote; speaker = the name from the list; evidence = what in the transcript shows this person is the one speaking "
            "(introduced by name, addressed by name, says who they are, or is the only speaker); sure = true only when that evidence is explicit, otherwise leave the quote out; "
            "he = a faithful Hebrew translation, empty if the quote is already Hebrew.\n"
            "Output ONLY one valid JSON object, no markdown, never use the ASCII double-quote character inside a string value. Shape: "
            '{"quotes":[{"speaker":"","text":"","ts":"","evidence":"","sure":true,"he":""}]}\n\nTRANSCRIPT:\n' + transcript)


def extract_quotes(vid, transcript, mentions, part=12000):
    on_air = [m for m in mentions if m.get("sure") and m.get("role") in ("creator", "guest")]
    if not on_air or not transcript:
        return []
    names, speakers = [m.get("en") or m.get("he") for m in on_air], {_key(m) for m in on_air}
    found = []
    for i in range(0, len(transcript), part):
        res = _ask("people-quotes", vid, _quote_prompt(transcript[i:i + part], names), 16000)
        found += (res.get("quotes") or []) if isinstance(res, dict) else []
    return parse_quotes({"quotes": found}, transcript, speakers)


def reel_owner(mentions, gem_role):
    """The person a reel belongs to, only when the episode leaves one possible answer."""
    role = {"host": "creator", "guest": "guest"}.get(gem_role)
    who = [m for m in mentions if m.get("role") == role] if role else []
    return _key(who[0]) if len(who) == 1 and who[0].get("sure") else None


def reels_for(gems, mentions):
    """The episode's moments that have one possible owner. A moment the gem scorer flagged as risky never goes on a person's page."""
    out = []
    for g in gems or []:
        who = None if g.get("risk") else reel_owner(mentions, g.get("r"))
        if who:
            out.append({"key": who, "start": int(g.get("cs") or 0), "title_he": g.get("t") or "", "title_en": g.get("te") or g.get("t") or ""})
    return out


def links_from_description(description, name_en):
    """X and LinkedIn addresses in the episode description whose handle spells the person's name."""
    names = [w.lower() for w in re.findall(r"[A-Za-z]+", name_en or "")]
    out = {}
    if len(names) < 2:
        return out
    for site, handle in re.findall(r"https?://(?:www\.)?(x\.com|twitter\.com|linkedin\.com/in)/([A-Za-z0-9_\-]+)", description or ""):
        first, last = names[0], names[-1]
        letters, parts = re.sub(r"[^a-z]", "", handle.lower()), re.split(r"[-_]", handle.lower())[:2]
        if letters in (first + last, last + first) or parts in ([first, last], [last, first]):
            if site == "linkedin.com/in":
                out.setdefault("linkedin", "https://www.linkedin.com/in/" + handle)
            else:
                out.setdefault("x", "https://x.com/" + handle)
    return out


# ------------------------------------------------------------------ pilot ---
def empty_store():
    return {"episodes": {}, "quotes": {}, "reels": {}, "wikidata": {}, "counts": {}, "errors": {}, "quote_errors": {}, "run": {}}


def load_store():
    try:
        with open(STORE_PATH, encoding="utf-8") as f:
            return dict(empty_store(), **json.load(f))
    except (OSError, ValueError):
        return empty_store()


def _save_store(store):
    tmp = STORE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False)
    os.replace(tmp, STORE_PATH)


def pick_pilot(items, has_transcript, per_show=10, shows_per_lang=10):
    """The newest transcribed episodes of the shows that have the most of them, so people recur, in Hebrew and English."""
    slugs = []
    for lang in ("he", "en"):
        shows = {}
        for i in sorted(items, key=lambda i: i.get("released") or "", reverse=True):
            if i.get("lang") == lang and i.get("vid") and has_transcript(i["vid"]):
                shows.setdefault(i.get("source_id") or i.get("channel"), []).append(i)
        best = sorted(shows.values(), key=lambda x: (min(len(x), per_show), x[0].get("released") or ""), reverse=True)[:shows_per_lang]
        slugs += [i["slug"] for show in best for i in show[:per_show]]
    return slugs


def _read(directory, name):
    with open(os.path.join(directory, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


def archive_counts(visible):
    """How many public articles name each person, from the entities the index already stores."""
    counts = {}
    for a in va._article_index():
        if a.get("vid") not in visible:
            continue
        ent = a.get("ent")
        people = ent.get("people") if isinstance(ent, dict) else None
        names = [p for p in people if isinstance(p, dict) and isinstance(p.get("en") or p.get("he"), str)] if isinstance(people, list) else []
        for k in {_key(p) for p in names}:
            counts[k] = counts.get(k, 0) + 1
    return counts


def _one_episode(store, item, counts):
    vid = item["vid"]
    article, tr = _read(va.ART_DIR, item["slug"]), _read(va.TR_DIR, vid)
    description = tr.get("description") or ""
    mentions = extract_mentions(dict(article, vid=vid), description)
    reels = reels_for(article.get("gems"), mentions)
    for m in mentions:
        k = _key(m)
        if counts.get(k):
            store["counts"][k] = counts[k]
        if " " in k and k not in store["wikidata"] and (m["role"] != "mentioned" or counts.get(k, 0) >= 3):
            try:
                store["wikidata"][k] = wikidata_match(m.get("en") or m.get("he")) or {}
            except (OSError, ValueError) as e:
                va.log(f"people wikidata {k}: {str(e)[:80]}")
    for m in mentions:
        if m["role"] != "mentioned":
            m["links"] = links_from_description(description, m.get("en"))
    store["reels"][vid] = reels
    store["episodes"][vid] = {"v": RULES_V, "slug": item["slug"], "show": item.get("channel") or article.get("channel") or "", "date": (item.get("released") or "")[:10],
                              "title": article.get("title") or "", "title_en": (article.get("en") or {}).get("title") or "", "lang": item.get("lang") or "",
                              "kind": item.get("kind") or "yt", "topics": item.get("topics") or [], "mentions": mentions}


def _quotes_for(store, vid):
    transcript = _read(va.TR_DIR, vid).get("transcript") or ""
    store["quotes"][vid] = extract_quotes(vid, transcript, store["episodes"][vid]["mentions"])


def run_pilot(limit=200):
    """Two passes: names and roles for every episode first (pages appear at once), then the slower quotes."""
    if not _RUNNING.acquire(blocking=False):
        return
    began, store = time.time(), load_store()
    before = store["run"].get("seconds") or 0
    store["run"] = dict(store["run"], failed="", started=store["run"].get("started") or began, finished=None)
    try:
        items = {i["slug"]: i for i in va.public_items()}
        slugs = store["run"].get("slugs") or pick_pilot(list(items.values()), lambda v: os.path.exists(os.path.join(va.TR_DIR, v + ".json")))[:limit]
        store["run"]["slugs"] = slugs
        _save_store(store)
        va.log(f"people pilot: {len(slugs)} episodes picked")
        counts = archive_counts({i.get("vid") for i in items.values()})
        for slug in slugs:
            item = items.get(slug)
            if not item or (store["episodes"].get(item["vid"]) or {}).get("v") == RULES_V:
                continue
            try:
                _one_episode(store, item, counts)
                store["errors"].pop(item["vid"], None)
            except Exception as e:
                store["errors"][item["vid"]] = str(e)[:200]
                va.log(f"people pilot {slug}: {str(e)[:160]}")
            store["run"]["seconds"] = before + time.time() - began
            _save_store(store)
        for slug in slugs:
            vid = (items.get(slug) or {}).get("vid")
            if vid not in store["episodes"] or vid in store["quotes"]:
                continue
            try:
                _quotes_for(store, vid)
                store["quote_errors"].pop(vid, None)
            except Exception as e:
                store["quote_errors"][vid] = str(e)[:200]
                va.log(f"people pilot quotes {slug}: {str(e)[:160]}")
            store["run"]["seconds"] = before + time.time() - began
            _save_store(store)
        store["run"]["finished"] = time.time()
    except Exception as e:
        store["run"]["failed"] = str(e)[:200]
        va.log(f"people pilot stopped: {str(e)[:160]}")
    finally:
        try:
            store["run"]["seconds"] = before + time.time() - began
            _save_store(store)
        finally:
            _RUNNING.release()


def pages(store, visible=None):
    """visible: episode ids the pages may draw on (None = every stored one)."""
    return build_people(store["episodes"], set(store["episodes"]) if visible is None else visible, store["wikidata"], store["counts"])


def person_media(p, store):
    """(quotes, reels) of one person, from the episodes on their page."""
    quotes, reels = [], []
    for a in p["apps"]:
        e = store["episodes"].get(a["vid"]) or {}
        extra = {"vid": a["vid"], "slug": a["slug"], "show": a["show"], "kind": e.get("kind") or "yt"}
        quotes += [dict(q, **extra) for q in store["quotes"].get(a["vid"]) or [] if q["key"] in p["keys"]]
        reels += [dict(r, **extra) for r in store["reels"].get(a["vid"]) or [] if r["key"] in p["keys"]]
    return quotes, reels


def _tokens():
    tin = tout = 0
    try:
        with open(va.TOK_PATH, encoding="utf-8") as f:
            for line in f:
                if '"people' in line:
                    r = json.loads(line)
                    if str(r.get("task")).startswith("people"):
                        tin, tout = tin + r.get("in", 0), tout + r.get("out", 0)
    except (OSError, ValueError):
        pass
    return tin, tout


def report(store, visible=None):
    people = pages(store, visible)
    on_air = [p for p in people.values() if any(a["role"] != "mentioned" for a in p["apps"])]
    rich = sum(1 for p in on_air if any(person_media(p, store)))
    run, (tin, tout) = store.get("run") or {}, _tokens()
    return {"episodes": len(run.get("slugs") or []), "done": len(store["episodes"]), "quotes_done": len(store["quotes"]),
            "errors": len(store["errors"]) + len(store.get("quote_errors") or {}), "pages": len(people),
            "creator_guest": len(on_air), "with_quote_or_reel": rich, "yield_pct": round(100 * rich / len(on_air)) if on_air else 0,
            "tokens_in": tin, "tokens_out": tout, "seconds": int(run.get("seconds") or 0), "running": _RUNNING.locked(), "failed": run.get("failed") or ""}
