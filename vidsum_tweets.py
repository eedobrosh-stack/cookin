"""Tweet -> reel matcher (admin tool). Paste tweet URLs or text; each tweet gets the best-fitting reel(s) from the catalog plus a drafted reply.
Nothing is ever posted: the page only suggests. Tweet text for a URL comes from X's public oEmbed endpoint (no login, no API key); when that
fails the page asks for the text to be pasted."""
import html
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

import vidsum_articles as va

JOBS = {}
_LOCK = threading.Lock()
_CAT = {"sig": None, "items": []}
STOP = set("the a an of to in on and or is are was were be for with that this it as at by from not no yes you your i we they he she les de la le el und der die das של את על עם הוא היא הם זה זו לא כן או גם אבל כי מה מי".split())


def _path():
    return os.path.join(os.path.dirname(va.ART_DIR), "vidsum_tweet_matches.json")


def fetch_tweet(url):
    """-> (text, author) from the public oEmbed endpoint, or ("", "") when X refuses."""
    try:
        u = "https://publish.twitter.com/oembed?omit_script=1&dnt=1&url=" + urllib.parse.quote(url, safe="")
        with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as r:
            d = json.loads(r.read().decode())
        m = re.search(r"<p[^>]*>(.*?)</p>", d.get("html", ""), re.S)
        t = re.sub(r"<br\s*/?>", "\n", m.group(1)) if m else ""
        t = html.unescape(re.sub(r"<[^>]+>", "", t)).strip()
        return t, d.get("author_name", "")
    except Exception:
        return "", ""


def _catalog():
    """Every reel-bearing episode's best reels (same picks the viewer plays) -> [{slug, n, title, text, ep, ch}]. Cached on directory signature."""
    import vidsum_gems
    try:
        names = sorted(x for x in os.listdir(va.ART_DIR) if x.endswith(".json"))
        sig = tuple((x, os.stat(os.path.join(va.ART_DIR, x)).st_mtime_ns) for x in names)
    except OSError:
        return []
    if _CAT["sig"] == sig:
        return _CAT["items"]
    out = []
    for x in names:
        try:
            with open(os.path.join(va.ART_DIR, x), encoding="utf-8") as f:
                a = json.load(f)
            if not a.get("reels"):
                continue
            src, picks = vidsum_gems.reel_picks(a, 4)
            if src != "reels":
                continue
            for n, i in enumerate(picks):
                g = a["reels"][i]
                out.append({"slug": a["slug"], "n": n, "title": g.get("te") or g.get("t") or "", "title_he": g.get("t") or "",
                            "text": " ".join(str(g.get(k) or "") for k in ("t", "te", "sum")), "ep": a.get("title") or "", "ch": a.get("channel") or "",
                            "sum": g.get("sum") or ""})
        except Exception:
            continue
    _CAT.update(sig=sig, items=out)
    return out


def _words(s):
    return {w for w in re.findall(r"[\w']{3,}", (s or "").lower()) if w not in STOP}


def _match_one(text):
    cat = _catalog()
    if not cat:
        return {"error": "no reels in catalog"}
    kw, _, _ = va._luna("Tweet below (any language). Return JSON {\"lang\":\"iso code\",\"gist\":\"one English sentence: the claim or topic\","
                        "\"terms\":[up to 16 search words/short phrases covering the topic in English AND Hebrew AND the tweet's own language]}\n\nTWEET:\n" + text[:1500], 8000)
    terms = _words(" ".join(kw.get("terms") or []) + " " + text)
    scored = sorted(cat, key=lambda c: -len(terms & _words(c["text"] + " " + c["ep"])))[:25]
    lines = [f"[{k}] {c['title']} | {c['title_he']} | episode: {c['ep']} ({c['ch']}) | {c['sum'][:240]}" for k, c in enumerate(scored)]
    j, _, _ = va._luna(
        "A popular tweet, and candidate podcast/video reels (short best-moment clips). Judge which reel, if any, directly speaks to the tweet's topic so that sharing "
        "it as a reply adds real value. Be strict: a loosely related theme is a 2.\n"
        "Return JSON {\"matches\":[{\"i\":candidate number,\"score\":1-5 (5 = the reel answers/extends the tweet's exact point),\"why\":\"one short sentence in English\","
        "\"reply\":\"a short, human, non-spammy reply draft in the TWEET's language that points to the reel, no hashtags, no dashes\"}]} with at most 3 matches, best first, "
        "only those scoring 3 or more (empty list when none).\n\nTWEET:\n" + text[:1500] + "\n\nCANDIDATES:\n" + "\n".join(lines), 16000)
    res = []
    for m in (j.get("matches") or [])[:3]:
        try:
            c = scored[int(m["i"])]
        except Exception:
            continue
        res.append({"score": m.get("score"), "why": m.get("why"), "reply": m.get("reply"), "title": c["title"] or c["title_he"], "episode": c["ep"], "channel": c["ch"],
                    "url": f"https://pawed.io/reel/{urllib.parse.quote(c['slug'])}?r={c['n']}"})
    return {"gist": kw.get("gist"), "lang": kw.get("lang"), "matches": res}


def _run(jid, entries):
    job = JOBS[jid]
    for e in entries:
        row = {"url": e.get("url") or "", "text": e.get("text") or "", "author": ""}
        if row["url"] and not row["text"]:
            row["text"], row["author"] = fetch_tweet(row["url"])
        if not row["text"]:
            row["error"] = "could not read this tweet (X refused); paste its text under the link"
        else:
            try:
                row.update(_match_one(row["text"]))
            except Exception as ex:
                row["error"] = str(ex)[:200]
        job["rows"].append(row)
    job["done"] = True
    try:
        p = _path()
        old = json.load(open(p, encoding="utf-8")) if os.path.exists(p) else []
        json.dump((old + [dict(r, at=time.strftime("%Y-%m-%d %H:%M")) for r in job["rows"]])[-500:], open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass


def start(entries):
    jid = "%x" % int(time.time() * 1000)
    with _LOCK:
        JOBS[jid] = {"rows": [], "total": len(entries), "done": False}
        for k in list(JOBS)[:-20]:
            JOBS.pop(k, None)
    threading.Thread(target=_run, args=(jid, entries), daemon=True).start()
    return jid
