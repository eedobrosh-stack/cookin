#!/usr/bin/env python3
"""Cookin — family recipe site, Render deployment.

Serves the static site from ./site plus the family-vote JSON API.
Mutable data lives on the persistent disk (DATA_DIR, default /var/data):
  DATA_DIR/family.json   — family vote state
  DATA_DIR/videos/*.mp4  — dish videos (uploaded once via SSH, not in the repo)

Pure stdlib — no requirements. Includes HTTP Range support (Safari/iOS video).
"""
import json, os, re, random, threading, datetime, time, sys
if __name__ == "__main__" and sys.platform.startswith("linux") and not os.environ.get("MALLOC_ARENA_MAX"):
    os.environ["MALLOC_ARENA_MAX"] = "2"                    # glibc: at most 2 allocator arenas (many threads otherwise fragment and never give memory back); needs a fresh process
    os.execv(sys.executable, [sys.executable] + sys.argv)
import urllib.request, urllib.parse
from collections import Counter
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
import multiuser
import family
import traffic
import bandwidth
import cands
import vidsum_articles
import geo_suites
import podscanner
import bernard

# Category landing pages: /salads serves the gallery with the Salads category
# preselected, so browser "back" from a dish returns to that category rather
# than the unfiltered homepage. The slug is the English category name lower-
# cased with hyphens ("Vegetables & Sides" -> "vegetables-sides"); /all is the
# unfiltered homepage and /salads?lang=en serves the English gallery.
CATEGORY_SLUGS = {
    "pasta": "Pasta",
    "chicken": "Chicken",
    "beef": "Beef",
    "fish": "Fish",
    "salads": "Salads",
    "vegetables-sides": "Vegetables & Sides",
    "soups-sauces": "Soups & Sauces",
}

PORT = int(os.environ.get("PORT", "10000"))
DATA_DIR = os.environ.get("DATA_DIR", "/var/data")
SITE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "site")
ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
GAME_PATH = os.path.join(ASSETS, "lielmali.html")
SUMMER_PATH = os.path.join(ASSETS, "ilsummer.html")
BARRACE_PATH = os.path.join(ASSETS, "barrace.html")
INVADERS_PATH = os.path.join(ASSETS, "invaders.html")
PADDLE_PATH = os.path.join(ASSETS, "paddle.html")
RACER_PATH = os.path.join(ASSETS, "racer.html")
SKI2027_PATH = os.path.join(ASSETS, "ski2027.html")
BERNARD_PATH = os.path.join(ASSETS, "bernard.html")
bernard.init(os.path.join(ASSETS, "bernard_db.json"), DATA_DIR)
VIDEOS_DIR = os.path.join(DATA_DIR, "videos")
STATE_PATH = os.path.join(DATA_DIR, "family.json")
LOCK = threading.Lock()

# Vidsum Discover: topic -> recent podcast episodes (iTunes Search API, which
# indexes the open-RSS ecosystem incl. non-exclusive Spotify shows) + a job
# queue on the persistent disk, processed later from the owner's Mac.
VIDSUM_PAGE_PATH = os.path.join(ASSETS, "vidsum_discover.html")
VIDSUM_QUEUE_PATH = os.path.join(DATA_DIR, "vidsum_queue.json")
VIDSUM_FOLLOWS_PATH = os.path.join(DATA_DIR, "vidsum_follows.json")
VIDSUM_LOCK = threading.Lock()
VIDSUM_MAX_PENDING = 100
# Countries whose chart titles are NOT translated (English-speaking + Hebrew per user)
VIDSUM_NO_TRANSLATE = {"us", "gb", "ca", "au", "in", "za", "il"}


def vidsum_load_queue():
    try:
        with open(VIDSUM_QUEUE_PATH, encoding="utf-8") as f:
            q = json.load(f)
        q.setdefault("jobs", [])
        return q
    except Exception:
        return {"jobs": []}


def vidsum_save_queue(q):
    tmp = VIDSUM_QUEUE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(q, f, ensure_ascii=False, indent=1)
    os.replace(tmp, VIDSUM_QUEUE_PATH)


def vidsum_search(topic):
    url = ("https://itunes.apple.com/search?media=podcast&entity=podcastEpisode"
           "&limit=200&term=" + urllib.parse.quote(topic))
    req = urllib.request.Request(url, headers={"User-Agent": "jarcud-vidsum/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        data = json.load(r)
    cutoff = (datetime.datetime.now(datetime.timezone.utc)
              - datetime.timedelta(days=30)).strftime("%Y-%m-%d")
    eps = []
    for it in data.get("results", []):
        rel = (it.get("releaseDate") or "")[:10]
        if rel < cutoff or not it.get("episodeUrl"):
            continue
        eps.append({
            "id": str(it.get("trackId") or it.get("episodeGuid") or it.get("episodeUrl")),
            "title": it.get("trackName", ""),
            "show": it.get("collectionName", ""),
            "date": rel,
            "duration_ms": it.get("trackTimeMillis") or 0,
            "mp3": it.get("episodeUrl"),
            "page": it.get("trackViewUrl") or "",
            "desc": (it.get("description") or it.get("shortDescription") or "")[:1500],
        })
    eps.sort(key=lambda e: e["date"], reverse=True)
    return eps[:100]


def _vidsum_fill_episodes(pod):
    """Fetch a podcast's last 3 episodes into pod['episodes'] (iTunes lookup)."""
    pod["episodes"] = []
    try:
        look = _vidsum_get_json(
            "https://itunes.apple.com/lookup?id=" + str(pod["pid"])
            + "&entity=podcastEpisode&limit=3")
    except Exception:
        return
    for it in look.get("results", []):
        if it.get("wrapperType") != "podcastEpisode" or not it.get("episodeUrl"):
            continue
        pod["episodes"].append({
            "id": str(it.get("trackId") or it.get("episodeUrl")),
            "title": it.get("trackName", ""),
            "show": pod["name"],
            "date": (it.get("releaseDate") or "")[:10],
            "duration_ms": it.get("trackTimeMillis") or 0,
            "mp3": it.get("episodeUrl"),
            "page": it.get("trackViewUrl") or "",
            "desc": (it.get("description") or it.get("shortDescription") or "")[:1500],
        })


def _vidsum_get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": "jarcud-vidsum/1.0"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.load(r)


def vidsum_translate(texts):
    """Translate a list of strings to English in ONE request (batched — per-string
    calls get 429'd). Tries gtx (newline batch), then clients5 (multi-q).
    Same-length result; originals on failure."""
    texts = [str(t or "").replace("\n", " ").strip() for t in texts]
    try:
        q = "\n".join(texts)
        u = ("https://translate.googleapis.com/translate_a/single"
             "?client=gtx&sl=auto&tl=en&dt=t&q=" + urllib.parse.quote(q))
        data = _vidsum_get_json(u)
        joined = "".join(seg[0] for seg in data[0] if seg and seg[0])
        lines = [l.strip() for l in joined.split("\n")]
        if len(lines) == len(texts):
            return [l or t for l, t in zip(lines, texts)]
    except Exception:
        pass
    try:
        u = ("https://clients5.google.com/translate_a/t?client=dict-chrome-ex"
             "&sl=auto&tl=en&" + "&".join("q=" + urllib.parse.quote(t) for t in texts))
        data = _vidsum_get_json(u)
        # returns ["translation", ...] or [["translation","lang"], ...]
        out = [d[0] if isinstance(d, list) else d for d in data]
        if len(out) == len(texts):
            return [str(o).strip() or t for o, t in zip(out, texts)]
    except Exception:
        pass
    return texts


def vidsum_translate_text(text):
    """Translate one free-form text (may contain newlines) to English via gtx;
    returns the original on failure."""
    text = str(text or "")[:2000]
    try:
        u = ("https://translate.googleapis.com/translate_a/single"
             "?client=gtx&sl=auto&tl=en&dt=t&q=" + urllib.parse.quote(text))
        data = _vidsum_get_json(u)
        tr = "".join(seg[0] for seg in data[0] if seg and seg[0])
        if tr.strip():
            return tr
    except Exception:
        pass
    try:
        u = ("https://clients5.google.com/translate_a/t?client=dict-chrome-ex"
             "&sl=auto&tl=en&q=" + urllib.parse.quote(text))
        data = _vidsum_get_json(u)
        d0 = data[0] if isinstance(data, list) and data else None
        tr = d0[0] if isinstance(d0, list) else d0
        if tr and str(tr).strip():
            return str(tr)
    except Exception:
        pass
    return text


def _vidsum_get_text(url, timeout=12):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _word_overlap(a, b):
    wa = set(re.sub(r"[^\w֐-׿]+", " ", a).lower().split())
    wb = set(re.sub(r"[^\w֐-׿]+", " ", b).lower().split())
    return len(wa & wb) / max(1, len(wa))


VIDSUM_DBG = []

# Optional official Spotify API (exact episode links): set SPOTIFY_CLIENT_ID /
# SPOTIFY_CLIENT_SECRET env vars on Render (free app at developer.spotify.com).
_SPOTIFY_TOK = {"tok": None, "exp": 0}


def _spotify_token():
    cid = os.environ.get("SPOTIFY_CLIENT_ID")
    sec = os.environ.get("SPOTIFY_CLIENT_SECRET")
    if not cid or not sec:
        return None
    if _SPOTIFY_TOK["tok"] and time.time() < _SPOTIFY_TOK["exp"]:
        return _SPOTIFY_TOK["tok"]
    import base64
    req = urllib.request.Request(
        "https://accounts.spotify.com/api/token",
        data=b"grant_type=client_credentials",
        headers={"Authorization": "Basic " + base64.b64encode(
            f"{cid}:{sec}".encode()).decode(),
            "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.load(r)
    _SPOTIFY_TOK["tok"] = d["access_token"]
    _SPOTIFY_TOK["exp"] = time.time() + int(d.get("expires_in", 3600)) - 60
    return _SPOTIFY_TOK["tok"]


def _spotify_api_search(show, title):
    tok = _spotify_token()
    if not tok:
        return None
    q = urllib.parse.quote(f"{show} {title}"[:100])
    req = urllib.request.Request(
        f"https://api.spotify.com/v1/search?type=episode&limit=5&q={q}",
        headers={"Authorization": "Bearer " + tok})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.load(r)
    best = None
    for it in (d.get("episodes", {}).get("items") or []):
        if not it:
            continue
        score = _word_overlap(title, it.get("name", ""))
        if best is None or score > best[0]:
            best = (score, it["external_urls"]["spotify"])
    VIDSUM_DBG.append(f"sp-api best={best[0] if best else None}")
    return best[1] if best and best[0] >= 0.5 else None


def _vidsum_search_ids(query, pattern, deadline):
    """Search engines in order for `query`; stop at the deadline (epoch secs)."""
    # a bare "-" acts as an exclusion operator on DDG and kills results
    query = re.sub(r"\s-+(?=\s|\w)", " ", query).replace("|", " ")
    query = re.sub(r"\s+", " ", query).strip()
    for eng in ("https://search.brave.com/search?q=",
                "https://lite.duckduckgo.com/lite/?q=",
                "https://html.duckduckgo.com/html/?q=",
                "https://www.mojeek.com/search?q=",
                "https://www.ecosia.org/search?q="):
        left = deadline - time.time()
        if left < 2:
            VIDSUM_DBG.append("search: out of time")
            break
        try:
            h = _vidsum_get_text(eng + urllib.parse.quote(query),
                                 timeout=min(6, left))
            ids = list(dict.fromkeys(re.findall(pattern, urllib.parse.unquote(h))))
            VIDSUM_DBG.append(f"{eng[8:20]}: len={len(h)} ids={len(ids)}")
            if ids:
                return ids
        except Exception as e:
            VIDSUM_DBG.append(f"{eng[8:20]}: ERR {e}")
            continue
    return []


VIDSUM_LINKS_PATH = os.path.join(DATA_DIR, "vidsum_links.json")


def vidsum_resolve_cached(kind, show, title):
    key = kind + "|" + title[:200]
    with VIDSUM_LOCK:
        try:
            cache = json.load(open(VIDSUM_LINKS_PATH, encoding="utf-8"))
        except Exception:
            cache = {}
        if key in cache:
            return cache[key]
    url = vidsum_resolve(kind, show, title)
    if url:
        with VIDSUM_LOCK:
            try:
                cache = json.load(open(VIDSUM_LINKS_PATH, encoding="utf-8"))
            except Exception:
                cache = {}
            cache[key] = url
            if len(cache) > 3000:
                cache = dict(list(cache.items())[-2000:])
            tmp = VIDSUM_LINKS_PATH + ".tmp"
            json.dump(cache, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
            os.replace(tmp, VIDSUM_LINKS_PATH)
    return url


def vidsum_resolve(kind, show, title):
    """Resolve an episode to its actual YouTube / Spotify URL. Returns url or None."""
    query = f"{show} {title}".strip()
    if kind == "yt":
        h = _vidsum_get_text("https://www.youtube.com/results?search_query="
                             + urllib.parse.quote(query))
        pairs = re.findall(
            r'"videoRenderer":\{"videoId":"([\w-]{11})".*?"title":\{"runs":\[\{"text":"(.*?)"\}',
            h)[:6]
        VIDSUM_DBG.append(f"yt pairs={len(pairs)}")
        best = None
        for vid, vtitle in pairs:
            # titles come through as JSON-escaped text; \uXXXX only where non-literal
            unesc = re.sub(r"\\u([0-9a-fA-F]{4})",
                           lambda m: chr(int(m.group(1), 16)), vtitle).replace('\\"', '"')
            score = max(_word_overlap(title, vtitle), _word_overlap(title, unesc))
            if best is None or score > best[0]:
                best = (score, vid)
        if best and best[0] >= 0.35:
            return "https://www.youtube.com/watch?v=" + best[1]
        return None
    if kind == "sp":
        t0 = time.time()
        # 0) official API when credentials are configured (exact + fast)
        try:
            url = _spotify_api_search(show, title)
            if url:
                return url
        except Exception as e:
            VIDSUM_DBG.append(f"sp-api ERR {e}")
        # 1) search-engine-indexed episode page, verified via Spotify oEmbed title
        ids = _vidsum_search_ids(f"site:open.spotify.com/episode {title}",
                                 r"open\.spotify\.com/episode/([A-Za-z0-9]{22})",
                                 t0 + 9)
        for eid in ids[:3]:
            if time.time() - t0 > 15:
                break
            try:
                oe = _vidsum_get_json("https://open.spotify.com/oembed?url="
                                      "https://open.spotify.com/episode/" + eid)
                if _word_overlap(title, oe.get("title", "")) >= 0.5:
                    return "https://open.spotify.com/episode/" + eid
            except Exception:
                continue
        # 2) show page -> embed carries the LATEST episode; use it if it matches
        try:
            sids = _vidsum_search_ids(f"site:open.spotify.com/show {show}",
                                      r"open\.spotify\.com/show/([A-Za-z0-9]{22})",
                                      t0 + 22)
            if sids and time.time() - t0 < 24:
                emb = _vidsum_get_text("https://open.spotify.com/embed/show/" + sids[0])
                m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', emb, re.S)
                ent = json.loads(m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
                if (ent.get("type") == "episode"
                        and _word_overlap(title, ent.get("name", "")) >= 0.5):
                    return "https://open.spotify.com/episode/" + ent["id"]
        except Exception:
            pass
        return None
    return None


_VIDSUM_TOP_CACHE = {}  # country -> (epoch, pods)


def vidsum_load_follows():
    try:
        with open(VIDSUM_FOLLOWS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        d.setdefault("shows", [])
        return d
    except Exception:
        return {"shows": []}


def vidsum_save_follows(d):
    tmp = VIDSUM_FOLLOWS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, VIDSUM_FOLLOWS_PATH)


def vidsum_top(country):
    """Top-20 podcasts for a country (iTunes chart RSS) + last 3 episodes each.
    Episode lookups (and title translation for non-English countries) run in
    parallel threads. 10-min per-country cache (protects the translate quota)."""
    hit = _VIDSUM_TOP_CACHE.get(country)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    chart = _vidsum_get_json(
        f"https://itunes.apple.com/{country}/rss/toppodcasts/limit=20/json")
    pods = []
    for e in chart.get("feed", {}).get("entry", []) or []:
        pods.append({"pid": e["id"]["attributes"]["im:id"],
                     "name": e["im:name"]["label"],
                     "artist": e["im:artist"]["label"]})
    threads = [threading.Thread(target=_vidsum_fill_episodes, args=(p,))
               for p in pods]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45)
    if country not in VIDSUM_NO_TRANSLATE:
        # ONE batched gtx call for all show + episode titles of this chart
        texts, slots = [], []
        for p in pods:
            texts.append(p["name"]); slots.append((p, "name_en"))
            for e in p["episodes"]:
                texts.append(e["title"]); slots.append((e, "title_en"))
        tr = vidsum_translate(texts)
        for (obj, key), val in zip(slots, tr):
            obj[key] = val
        for p in pods:
            for e in p["episodes"]:
                e["show"] = p.get("name_en") or p["name"]
                e["tr"] = True  # client may request description translation
    _VIDSUM_TOP_CACHE[country] = (time.time(), pods)
    return pods


def vidsum_myfeed():
    """Latest 3 episodes for each followed show."""
    pods = [dict(s) for s in vidsum_load_follows()["shows"]][:60]
    threads = [threading.Thread(target=_vidsum_fill_episodes, args=(p,))
               for p in pods]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=45)
    return pods

DEFAULT = {"members": [], "votes": {}, "decision": None, "tieCounter": None, "history": []}

# Google Analytics (GA4) — property "Jarcud". Injected into HTML responses for
# the public host only (skip onrender.com previews and health checks).
GA_ID = "G-TFS1NEQBVQ"
def _ga_snippet(ga_id):
    """The page never contains the GA Measurement ID. After the first TRUSTED interaction (a real pointer/key/scroll/touch event, not a
    scripted one) the browser sends a few hardware and timing signals to /api/vidsum/eng; the server scores them and returns the ID only to
    something that looks like a person on a real device. Software-rendered (headless/server) browsers and scrapers never get it."""
    return (
        "<script>(function(){"
        "if(navigator.webdriver||/HeadlessChrome|Lighthouse|PhantomJS/i.test(navigator.userAgent)||!(navigator.languages&&navigator.languages.length)||!screen.width||!screen.height)return;"
        "var ev=['pointerdown','keydown','scroll','touchstart','mousemove','wheel'],done=0,n=0,t0=performance.now();"
        "function gpu(){try{var c=document.createElement('canvas'),g=c.getContext('webgl')||c.getContext('experimental-webgl');if(!g)return 'none';"
        "var x=g.getExtension('WEBGL_debug_renderer_info');return x?g.getParameter(x.UNMASKED_RENDERER_WEBGL):'noext'}catch(e){return 'err'}}"
        "function go(e){if(!e.isTrusted||done)return;if(e.type==='mousemove'&&++n<3)return;done=1;"
        "ev.forEach(function(k){removeEventListener(k,go,true)});"
        "var tz='';try{tz=Intl.DateTimeFormat().resolvedOptions().timeZone}catch(x){}"
        "var q=new URLSearchParams({k:e.type,t:Math.round(performance.now()-t0),g:gpu().slice(0,80),z:tz,sw:screen.width+'x'+screen.height,"
        "dp:window.devicePixelRatio||0,hc:navigator.hardwareConcurrency||0,dm:navigator.deviceMemory||0,mt:navigator.maxTouchPoints||0,pl:(navigator.plugins||[]).length,"
        "ow:window.outerWidth+'x'+window.outerHeight,v:document.visibilityState});"
        "fetch('/api/vidsum/eng?'+q,{cache:'no-store',credentials:'same-origin'}).then(function(r){return r.json()}).then(function(j){"
        "if(!j||!j.id)return;window.dataLayer=window.dataLayer||[];window.gtag=function(){dataLayer.push(arguments)};"
        "var s=document.createElement('script');s.async=1;s.src='https://www.googletagmanager.com/gtag/js?id='+j.id;document.head.appendChild(s);"
        "gtag('js',new Date());gtag('config',j.id)}).catch(function(){})}"
        "ev.forEach(function(k){addEventListener(k,go,{capture:true,passive:true})})})();</script>"
    )


GA_SNIPPET = _ga_snippet(GA_ID)          # (the ids themselves live in traffic.GA_IDS and are only served to verified visitors)
# Visitors from the EEA, the UK and Switzerland get Google Analytics only after they accept it (cookie pawed_consent=1). Everyone else: as before.
CONSENT_COUNTRIES = {"AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL", "PL", "PT", "RO",
                     "SK", "SI", "ES", "SE", "IS", "LI", "NO", "GB", "CH"}
CONSENT_TEXT = {
    "en": ("We use Google Analytics to understand how the site is used. It sets cookies only if you accept.", "Accept", "Decline", "Privacy policy"),
    "he": ("אנו משתמשים ב-Google Analytics כדי להבין איך משתמשים באתר. הוא מציב עוגיות רק אם תסכימו.", "אישור", "דחייה", "מדיניות פרטיות"),
    "de": ("Wir nutzen Google Analytics, um zu verstehen, wie die Seite genutzt wird. Cookies werden nur gesetzt, wenn Sie zustimmen.", "Akzeptieren", "Ablehnen", "Datenschutz"),
    "fr": ("Nous utilisons Google Analytics pour comprendre l'usage du site. Il ne dépose de cookies que si vous acceptez.", "Accepter", "Refuser", "Politique de confidentialité"),
    "it": ("Usiamo Google Analytics per capire come viene usato il sito. Imposta cookie solo se accetti.", "Accetta", "Rifiuta", "Informativa sulla privacy"),
    "es": ("Usamos Google Analytics para entender cómo se usa el sitio. Solo instala cookies si aceptas.", "Aceptar", "Rechazar", "Política de privacidad"),
    "pt": ("Usamos o Google Analytics para entender como o site é usado. Ele só define cookies se você aceitar.", "Aceitar", "Recusar", "Política de privacidade"),
    "nl": ("We gebruiken Google Analytics om te begrijpen hoe de site wordt gebruikt. Het plaatst alleen cookies als je accepteert.", "Accepteren", "Weigeren", "Privacybeleid"),
    "ja": ("当サイトでは、利用状況を把握するためにGoogleアナリティクスを使用しています。同意いただいた場合のみCookieを設定します。", "同意する", "同意しない", "プライバシーポリシー"),
    "zh": ("我們使用 Google Analytics 了解網站的使用情況，僅在您接受時才會設定 Cookie。", "接受", "拒絕", "隱私權政策"),
    "ko": ("Google Analytics를 사용해 사이트 이용 현황을 파악해요. 동의하시는 경우에만 쿠키가 설정됩니다.", "수락", "거부", "개인정보처리방침"),
    "sv": ("Vi använder Google Analytics för att förstå hur sajten används. Cookies sätts bara om du godkänner.", "Godkänn", "Avvisa", "Integritetspolicy"),
    "no": ("Vi bruker Google Analytics for å forstå hvordan nettstedet brukes. Det settes informasjonskapsler bare hvis du godtar.", "Godta", "Avslå", "Personvernerklæring"),
    "fi": ("Käytämme Google Analyticsia ymmärtääksemme, miten sivustoa käytetään. Evästeet asetetaan vain, jos hyväksyt ne.", "Hyväksy", "Hylkää", "Tietosuojakäytäntö"),
}


def consent_banner(lang, with_link):
    t = CONSENT_TEXT.get(lang, CONSENT_TEXT["en"])
    link = f' <a href="/vidsum/privacy" style="color:#9cf">{t[3]}</a>' if with_link else ""
    rtl = "rtl" if lang == "he" else "ltr"
    return ('<div id="pcons" dir="%s" style="position:fixed;left:0;right:0;bottom:0;z-index:9999;background:#222;color:#eee;font:14px/1.45 -apple-system,Segoe UI,Arial,sans-serif;'
            'padding:12px 16px;display:flex;gap:14px;align-items:center;justify-content:center;flex-wrap:wrap;box-shadow:0 -2px 12px rgba(0,0,0,.3)"><span>%s%s</span>'
            '<button id="pcons-y" style="background:#e3222b;color:#fff;border:0;border-radius:999px;padding:8px 20px;font:inherit;font-weight:700;cursor:pointer">%s</button>'
            '<button id="pcons-n" style="background:transparent;color:#eee;border:1px solid #888;border-radius:999px;padding:8px 20px;font:inherit;font-weight:700;cursor:pointer">%s</button></div>'
            "<script>(function(){var b=document.getElementById('pcons');function set(v){document.cookie='pawed_consent='+v+';path=/;max-age=31536000;samesite=lax';}"
            "function ping(v){try{fetch('/api/vidsum/consent?v='+v,{keepalive:true,cache:'no-store'})}catch(e){}}"
            "document.getElementById('pcons-y').onclick=function(){ping(1);set(1);setTimeout(function(){location.reload()},150)};"
            "document.getElementById('pcons-n').onclick=function(){ping(0);set(0);b.remove()};})();</script>" % (rtl, t[0], link, t[1], t[2]))


PAWED_GA_ID = "G-JHRSTQ084Y"                  # GA4 property "Pawed" (stream pawed.io), separate from Jarcud
PAWED_GA_SNIPPET = _ga_snippet(PAWED_GA_ID)

# Jarcud's face (pencil sketch, assets/favicon*.png|ico) is the favicon of every
# HTML page this server emits, on every host: _brand() strips any per-page emoji
# icon and inserts these tags right after <meta charset> (or at the top).
ICON_TAGS = (
    '<link rel="icon" href="/favicon.ico" sizes="any">'
    '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'
    '<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">'
    '<link rel="apple-touch-icon" href="/apple-touch-icon.png">'
)
_ICON_LINK_RE = re.compile(
    rb'<link\s+rel="icon"(?:[^>]*?data:image/svg\+xml,.*?</svg>")?[^>]*>\s*', re.S | re.I)
_CHARSET_RE = re.compile(rb'<meta\s+charset=[^>]*>', re.I)

PAWED_ICON_TAGS = (
    '<link rel="icon" href="/favicon.ico" sizes="any">'
    '<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">'
    '<link rel="apple-touch-icon" href="/apple-touch-icon.png">'
)
PAWED_HOSTS = ("pawed.io", "www.pawed.io")


def secret_flag(name):
    v = multiuser.secret(name)
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def brand_html(body, pawed=False):
    body = _ICON_LINK_RE.sub(b"", body)
    if pawed:                                  # the portal lives at the bare domain: pawed.io, not pawed.io/vidsum
        body = body.replace(b'href="/vidsum"', b'href="/"').replace(b'href="/vidsum/"', b'href="/"').replace(b'href="/vidsum#', b'href="/#')
    tags = (PAWED_ICON_TAGS if pawed else ICON_TAGS).encode("utf-8")
    m = _CHARSET_RE.search(body)
    if m:
        return body[:m.end()] + b"\n" + tags + b"\n" + body[m.end():]
    m = re.match(rb'\s*<!doctype[^>]*>\s*', body, re.I)
    i = m.end() if m else 0
    return body[:i] + tags + b"\n" + body[i:]

SUMMER_PREFIX = (
    "<!doctype html>\n"
    '<meta charset="utf-8">\n'
    '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
    '<link rel="icon" href="data:image/svg+xml,'
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'>"
    "<text y='.9em' font-size='90'>&#9728;&#65039;</text></svg>\">\n"
)

# Same wrapper for other artifact-style assets, different favicon.
BARRACE_PREFIX = SUMMER_PREFIX.replace("&#9728;&#65039;", "&#127937;")
PADDLE_PREFIX = SUMMER_PREFIX.replace("&#9728;&#65039;", "&#127955;")
RACER_PREFIX = SUMMER_PREFIX.replace("&#9728;&#65039;", "&#127950;&#65039;")
BERNARD_PREFIX = SUMMER_PREFIX.replace("&#9728;&#65039;", "&#128722;")
SKI2027_PREFIX = SUMMER_PREFIX.replace("&#9728;&#65039;", "&#127935;")


# ---- Neon Paddle: global top-10 high scores (persistent disk) ----
PADDLE_SCORES_PATH = os.path.join(DATA_DIR, "paddle_scores.json")
PADDLE_LOCK = threading.Lock()

def paddle_load():
    try:
        with open(PADDLE_SCORES_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []

PADDLE_GAMES_PATH = os.path.join(DATA_DIR, "paddle_games.json")

def paddle_games_load():
    """All finished-game scores (ints), for the live all-time rank. Seeded from the top 10 on first use."""
    try:
        with open(PADDLE_GAMES_PATH, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, list):
            return d
    except Exception:
        pass
    return [e.get("s", 0) for e in paddle_load()]

def paddle_game_add(score):
    score = int(score)
    if score <= 0 or score > 2_000_000:
        raise ValueError("bad score")
    with PADDLE_LOCK:
        g = paddle_games_load()
        g.append(score)
        g.sort(reverse=True)
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = PADDLE_GAMES_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(g, f)
        os.replace(tmp, PADDLE_GAMES_PATH)
    return g

def paddle_add(name, score, level, platform=None):
    """Insert a score; return (top10, rank or -1). Rank is the 0-based index."""
    name = re.sub(r"[\x00-\x1f<>&\"'`]", "", str(name or "")).strip()[:12] or "Anon"
    score = int(score)
    level = max(1, min(int(level), 99))
    if score <= 0 or score > 2_000_000:
        raise ValueError("bad score")
    entry = {"n": name, "s": score, "l": level, "d": time.strftime("%Y-%m-%d"),
             "ts": int(time.time() * 1000), "p": platform if platform in ("Desktop", "Mobile") else None}
    with PADDLE_LOCK:
        top = paddle_load()
        top.append(entry)
        top.sort(key=lambda e: -e.get("s", 0))  # stable: earlier score wins ties
        top = top[:10]
        rank = next((i for i, e in enumerate(top) if e is entry), -1)
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = PADDLE_SCORES_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(top, f)
        os.replace(tmp, PADDLE_SCORES_PATH)
    return top, rank


# ---- Shadow Racer: best run per player and arena, with the recorded path (persistent disk) ----
RACER_RUNS_PATH = os.path.join(DATA_DIR, "racer_runs.json")
RACER_LOCK = threading.Lock()
RACER_LAST_POST = {}
RACER_BOTS = {"mika", "dante"}   # rival drivers in the game: never real players

def racer_load():
    try:
        with open(RACER_RUNS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def racer_name(name):
    return re.sub(r"[\x00-\x1f<>&\"'`]", "", str(name or "")).strip()[:14] or "Anon"

def racer_board(d, v, track):
    return d.get("%d:%d" % (v, track), {})

def racer_sorted(d, v, track):
    return sorted(racer_board(d, v, track).values(), key=lambda e: e["t"])

def racer_records(v):
    d = racer_load()
    out = {}
    for t in range(0, 10):
        top = [e for e in racer_sorted(d, v, t) if e["n"].strip().lower() not in RACER_BOTS][:30]
        if top:
            out[str(t)] = [{"n": e["n"], "t": e["t"], "ts": e.get("ts"), "p": e.get("p")} for e in top]
    return out

def racer_shadows(v, track):
    """The 5 fastest players on this arena, each with the recorded path."""
    d = racer_load()
    return [{"n": e["n"], "t": e["t"], "s": e["s"]} for e in racer_sorted(d, v, track) if e.get("s") and e["n"].strip().lower() not in RACER_BOTS][:5]

def racer_laps(v):
    """Best single lap per player, per arena."""
    d = racer_load().get("laps", {})
    out = {}
    for t in range(0, 10):
        rows = [e for e in d.get("%d:%d" % (v, t), {}).values() if e["n"].strip().lower() not in RACER_BOTS]
        rows.sort(key=lambda e: e["l"])
        if rows:
            out[str(t)] = [{"n": e["n"], "l": e["l"], "ts": e.get("ts"), "p": e.get("p")} for e in rows[:30]]
    return out

def racer_save(v, track, name, t, s, platform=None, lap=None):
    """Store a finished race: the best run (with its path, when s is sent) and the best lap, each kept per player."""
    v = int(v); track = int(track)
    if not (0 < v < 100 and 0 <= track < 10):
        raise ValueError("bad arena")
    name = racer_name(name)
    if name.strip().lower() in RACER_BOTS:
        raise ValueError("reserved name")
    key = re.sub(r"\s+", " ", name).lower()
    plat = platform if platform in ("Desktop", "Mobile") else None
    now = int(time.time() * 1000)
    entry = None
    if s is not None:
        t = float(t)
        if not (5 <= t <= 900):
            raise ValueError("bad time")
        if not isinstance(s, list) or len(s) % 3 or not (6 <= len(s) <= 24000):
            raise ValueError("bad path")
        s = [int(x) for x in s]
        if any(abs(x) > 200000 for x in s) or any(abs(s[i]) > 700 for i in range(2, len(s), 3)):
            raise ValueError("bad path")
        if abs(len(s) / 3 * 0.125 - t) > 4:
            raise ValueError("path does not match time")
        entry = {"n": name, "t": round(t, 3), "s": s, "ts": now, "p": plat}
    lapv = None
    if lap is not None:
        lapv = float(lap)
        if not (3 <= lapv <= 300):
            raise ValueError("bad lap")
        if t is not None and float(t) + 0.5 < lapv:
            raise ValueError("lap longer than the race")
    if entry is None and lapv is None:
        raise ValueError("nothing to save")
    saved, rank, changed = False, None, False
    with RACER_LOCK:
        d = racer_load()
        if entry is not None:
            board = d.setdefault("%d:%d" % (v, track), {})
            old = board.get(key)
            saved = old is None or entry["t"] < old["t"]
            if saved:
                board[key] = entry
                changed = True
                ranked = sorted(board.items(), key=lambda kv: kv[1]["t"])
                for i, (k, e) in enumerate(ranked):
                    if i >= 10 and "s" in e:
                        del e["s"]          # only the fastest 10 keep their path
            rank = 1 + sum(1 for e in board.values() if e["t"] < min(entry["t"], old["t"] if old else 1e9))
        lap_saved = False
        if lapv is not None:
            laps = d.setdefault("laps", {}).setdefault("%d:%d" % (v, track), {})
            oldl = laps.get(key)
            if oldl is None or lapv < oldl["l"]:
                laps[key] = {"n": name, "l": round(lapv, 3), "ts": now, "p": plat}
                lap_saved = True
                changed = True
        if changed:
            os.makedirs(DATA_DIR, exist_ok=True)
            tmp = RACER_RUNS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(tmp, RACER_RUNS_PATH)
    return saved, rank, lap_saved

JARCUD_LANDING = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Jarcud</title>
<style>
  body { margin:0; min-height:100vh; display:flex; flex-direction:column;
         align-items:center; justify-content:center; gap:22px; padding:24px 0;
         box-sizing:border-box; background:#241c12; color:#f6ecd8;
         font-family:system-ui,-apple-system,"Segoe UI",sans-serif; }
  img.king { width:min(300px,62vw); max-height:52vh; object-fit:contain;
             display:block; filter:drop-shadow(0 10px 28px rgba(0,0,0,.55)); }
  h1 { font-size:clamp(30px,7vw,58px); letter-spacing:.12em; margin:0;
       text-transform:uppercase; text-align:center; padding:0 16px; }
</style>
<img class="king" src="/jarcud-cat.png" alt="Jarcud">
<h1>Jarcud is King &#128081;</h1>
"""

JARCUD_ARTIFACTS = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Jarcud Artifacts</title>
<style>
  body { margin:0; min-height:100vh; display:flex; flex-direction:column;
         align-items:center; justify-content:center; gap:14px;
         background:#241c12; color:#f6ecd8;
         font-family:system-ui,-apple-system,"Segoe UI",sans-serif; }
  h1 { font-size:clamp(28px,6vw,44px); letter-spacing:.14em; margin:0 0 10px;
       text-transform:uppercase; }
  a.card { display:flex; align-items:center; gap:14px; width:min(420px,86vw);
      padding:18px 22px; border-radius:14px; text-decoration:none;
      background:rgba(246,236,216,.07); border:1px solid rgba(246,236,216,.22);
      color:#f6ecd8; font-size:18px; font-weight:600; }
  a.card:hover { background:rgba(246,236,216,.14); }
  a.card span.e { font-size:26px; }
  a.card small { display:block; font-weight:400; font-size:13px; color:rgba(246,236,216,.65); }
  a.home { margin-top:14px; color:rgba(246,236,216,.55); text-decoration:none;
           font-size:14px; letter-spacing:.06em; }
  a.home:hover { color:#f6ecd8; }
</style>
<h1>Artifacts</h1>
<a class="card" href="https://cookin.jarcud.com"><span class="e">&#127859;</span><span>Cookin<small>ספר המתכונים המשפחתי</small></span></a>
<a class="card" href="/ilsummer"><span class="e">&#9728;&#65039;</span><span>IL Summer<small>How much summer is left?</small></span></a>
<a class="card" href="/lielmali"><span class="e">&#128373;&#65039;</span><span>Where in the World are Liel &amp; Mali?<small>The detective game</small></span></a>
<a class="card" href="/barrace"><span class="e">&#127937;</span><span>Bar Race<small>7-color racing game</small></span></a>
<a class="card" href="/invaders"><span class="e">&#128126;</span><span>Space Invaders<small>power-ups, UFOs, 8 space scenes</small></span></a>
<a class="card" href="/paddle"><span class="e">&#127955;</span><span>Neon Paddle<small>brick-breaker with 10 power-up pills</small></span></a>
<a class="card" href="/racer"><span class="e">&#127950;&#65039;</span><span>Shadow Racer<small>kart racing against the best runs of other players</small></span></a>
<a class="card" href="/ski2027"><span class="e">&#127935;</span><span>Ski 2027<small>chalet candidates, 17–22 Feb 2027</small></span></a>
<a class="card" href="/bernard"><span class="e">&#128722;</span><span>Bernard<small>רשימת קניות משפחתית</small></span></a>
<a class="card" href="/vidsum"><span class="e">&#127916;</span><span>Pawed<small>News from podcast &amp; video summaries</small></span></a>
<a class="home" href="/">&#128081; Jarcud</a>
"""


PRIVACY_HTML = """<!doctype html>
<html lang="he" dir="rtl"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Cookin — פרטיות / Privacy</title>
<style>body{font-family:-apple-system,"Segoe UI",Rubik,Arial,sans-serif;background:#faf7f2;color:#2b2420;margin:0;padding:32px 20px 60px}
.w{max-width:760px;margin:0 auto;background:#fff;border:1px solid #eee5d8;border-radius:18px;padding:28px 30px;line-height:1.7}
h1{font-size:1.5rem;margin:0 0 6px}h2{font-size:1.1rem;color:#c05f28;margin:26px 0 8px}p,li{font-size:.97rem}a{color:#c05f28}
section[dir=ltr]{border-top:1px dashed #eee5d8;margin-top:28px;padding-top:18px;text-align:left}</style></head><body><div class="w">
<h1>🍳 Cookin — מדיניות פרטיות</h1>
<p>Cookin הוא ספר מתכונים משפחתי (cookin.jarcud.com) שמופעל על ידי אידו ברוש כפרויקט אישי, ללא מטרות רווח וללא פרסומות.</p>
<h2>מה נשמר כשמתחברים עם Google</h2>
<ul><li>השם, כתובת האימייל ותמונת הפרופיל של חשבון Google, כפי ש-Google מספקת אותם, כדי לזהות אתכם ולהציג את שמכם ליד מנות שבחרתם לפרסם.</li>
<li>המנות שהוספתם (קישור המקור, הסרטון, התמונה, המתכון שנוצר) וההגדרות שלכם: מנות שהסתרתם, מנות ציבוריות/פרטיות ומקורות שכללתם.</li>
<li>מונה יומי של מנות שנוספו (מכסה של 15 ביום).</li></ul>
<h2>מה לא נעשה</h2>
<ul><li>לא מוכרים ולא משתפים מידע עם צד שלישי. הסרטון של מנה חדשה נשלח ל-Google Gemini לצורך כתיבת המתכון בלבד ונמחק משם מיד לאחר מכן.</li>
<li>לא שולחים מיילים, לא מבקשים הרשאות מעבר לפרופיל בסיסי (שם, אימייל, תמונה).</li></ul>
<h2>שליטה ומחיקה</h2>
<p>מנות פרטיות נראות רק לכם. אפשר למחוק כל מנה בכל רגע מהמסך ⚙️. למחיקת החשבון וכל המידע — שלחו מייל ל-<a href="mailto:eedo.brosh@gmail.com">eedo.brosh@gmail.com</a>.</p>
<section dir="ltr"><h1>Privacy Policy (English)</h1>
<p>Cookin (cookin.jarcud.com) is a personal, non-commercial family recipe book run by Eedo Brosh.</p>
<p><b>When you sign in with Google</b> we store your Google name, email address and profile picture (to identify you and show your name next to dishes you choose to publish), the dishes you add (source link, video, thumbnail, generated recipe), your preferences (hidden dishes, public/private flags, included sources) and a daily counter of added dishes (limit 15/day).</p>
<p><b>We do not</b> sell or share data with third parties. The video of a new dish is sent to Google Gemini only to write the recipe and is deleted there right after. We request only basic profile scopes (openid, email, profile) and never send emails.</p>
<p><b>Your control:</b> private dishes are visible only to you; delete any dish from the ⚙️ screen at any time. To delete your account and all data, email <a href="mailto:eedo.brosh@gmail.com">eedo.brosh@gmail.com</a>.</p>
<p>Last updated: September 9, 2026.</p></section>
</div></body></html>"""


class _LimitedFile:
    """File wrapper that stops after `remaining` bytes (for HTTP 206 responses)."""
    def __init__(self, f, remaining):
        self.f, self.remaining = f, remaining

    def read(self, n=-1):
        if self.remaining <= 0:
            return b""
        n = self.remaining if n < 0 else min(n, self.remaining)
        data = self.f.read(n)
        self.remaining -= len(data)
        return data

    def close(self):
        self.f.close()


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            s = json.load(f)
        for k, v in DEFAULT.items():
            s.setdefault(k, v if not isinstance(v, (list, dict)) else type(v)())
        return s
    except Exception:
        return json.loads(json.dumps(DEFAULT))


def save_state(s):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


def maybe_finalize(s, force=False):
    """Finalize tomorrow's lunch if conditions are met. Returns True if changed."""
    now = datetime.datetime.now()
    target = (now + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    if s.get("decision") and s["decision"].get("date", "") >= target:
        return False
    members, votes = s.get("members", []), s.get("votes", {})
    votes = {m: d for m, d in votes.items() if m in members}
    if not members or not votes:
        return False
    all_voted = all(m in votes for m in members)
    deadline = now.hour >= 22
    if not (all_voted or deadline or force):
        return False
    tally = Counter(votes.values())
    top = max(tally.values())
    tied = sorted([d for d, n in tally.items() if n == top])
    is_tie = len(tied) > 1
    if is_tie:
        if s.get("tieCounter") is None:
            idx = random.randrange(len(tied))
            s["tieCounter"] = idx + 1
        else:
            idx = s["tieCounter"] % len(tied)
            s["tieCounter"] += 1
        dish = tied[idx]
    else:
        dish = tied[0]
    s["decision"] = {
        "date": target,
        "dishId": dish,
        "decidedAt": now.isoformat(timespec="seconds"),
        "reason": "all-voted" if all_voted else ("manual" if force and not deadline else "deadline-22"),
        "tie": is_tie,
        "tiedWith": tied if is_tie else [],
        "votes": dict(votes),
    }
    s["history"] = (s.get("history") or [])[-29:] + [s["decision"]]
    s["votes"] = {}
    return True


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=SITE, **kw)

    def log_message(self, *a):
        pass

    def handle_one_request(self):
        """Count the bytes each request sends (bandwidth.py): the response body goes through self.wfile, so wrap it for the duration of one request."""
        class _Count:
            def __init__(s, w):
                s._w, s.n = w, 0

            def write(s, b):
                s.n += len(b)
                return s._w.write(b)

            def __getattr__(s, k):
                return getattr(s._w, k)
        real = self.wfile
        cw = self.wfile = _Count(real)
        self.path = ""                                     # stays empty if the connection closes without a request
        t0 = time.thread_time()
        try:
            super().handle_one_request()
        finally:
            self.wfile = real
            if self.path:
                ua = (self.headers.get("User-Agent") or "") if getattr(self, "headers", None) else ""
                vidsum_articles.cpu_route(self.path, time.thread_time() - t0, traffic.is_bot_ua(ua))
            try:
                bandwidth.add((self.headers.get("Host") or "").split(":")[0].lower() if getattr(self, "headers", None) else "",
                              getattr(self, "path", "") or "", cw.n, traffic.is_bot_ua((self.headers.get("User-Agent") or "") if getattr(self, "headers", None) else ""))
            except Exception:
                pass

    def translate_path(self, path):
        # /videos/* is served from the persistent disk, not the repo.
        p = path.split("?")[0]
        if p.startswith("/videos/"):
            name = os.path.basename(p)
            return os.path.join(VIDEOS_DIR, name)
        um = multiuser.user_media_path(p)
        if um:
            return um
        return super().translate_path(path)

    def _inject_ga(self):
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        return host == "jarcud.com" or host.endswith(".jarcud.com") or host in PAWED_HOSTS

    def _is_pawed_host(self):
        return (self.headers.get("Host") or "").split(":")[0].lower() in PAWED_HOSTS

    def _is_main_host(self):
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        return host in ("jarcud.com", "www.jarcud.com")

    def _consent(self):
        """'ok' = load analytics, 'ask' = show the banner (no analytics yet), 'no' = declined"""
        cc = (self.headers.get("CF-IPCountry") or "").strip().upper()
        if cc not in CONSENT_COUNTRIES:
            return "ok"
        m = re.search(r"(?:^|;\s*)pawed_consent=([01])\b", self.headers.get("Cookie") or "")
        return "ask" if not m else ("ok" if m.group(1) == "1" else "no")

    def _ga(self, body):
        if not self._inject_ga():
            return body
        if traffic.is_bot_ua(self.headers.get("User-Agent") or "") or not (self.headers.get("Accept-Language") or ""):
            return body                                                  # crawlers and scripts get no analytics tag and no consent banner
        st = self._consent()
        if st == "no":
            return body
        if st == "ask":
            m = re.search(r"(?:^|;\s*)pawed_lang=(he|en|de|fr|it|es|pt|nl|ja|zh|ko|sv|no|fi)\b", self.headers.get("Cookie") or "")
            cc = (self.headers.get("CF-IPCountry") or "").strip().upper()
            geo_lang = geo_suites.GEOS[geo_suites.CC2SLUG[cc]][4] if cc in geo_suites.CC2SLUG else "en"     # no choice yet: the visitor's country language
            snip = consent_banner(m.group(1) if m else geo_lang, self._is_pawed_host()).encode("utf-8")
            i = body.rfind(b"</body>")
            return body[:i] + snip + body[i:] if i != -1 else body + snip
        snip = (PAWED_GA_SNIPPET if self._is_pawed_host() else GA_SNIPPET).encode("utf-8")
        i = body.rfind(b"</body>")
        return body[:i] + snip + body[i:] if i != -1 else body + snip

    def _html(self, body, cache_control=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        body = self._ga(brand_html(body, self._is_pawed_host()))
        if self._inject_ga():
            try:
                traffic.record(self, self.path.split("?")[0], b"googletagmanager" in body or b"gtag" in body, self._consent())
            except Exception:
                pass
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cache_control:
            self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    # Static assets are immutable-ish (new dishes = new filenames): let browsers
    # and Cloudflare cache them so a refresh doesn't re-pull ~46MB of JPEGs.
    _CACHEABLE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4",
                      ".ico", ".svg", ".woff", ".woff2")

    def end_headers(self):
        p = self.path.split("?")[0].lower()
        if getattr(self, "_family_only", False):
            self.send_header("Cache-Control", "private, no-store")
        elif p.endswith(self._CACHEABLE_EXT):
            self.send_header("Cache-Control", "public, max-age=86400")
        elif p.endswith((".html", ".js")):
            # The gallery order is generated during page/script evaluation;
            # stale HTML/JS can otherwise make a refresh look non-random after
            # a deploy or while a CDN/browser still serves an older asset.
            self.send_header("Cache-Control", "no-store, max-age=0")
        super().end_headers()

    # --- HTTP Range support (required by Safari/iOS for <video>) ---
    def send_head(self):
        path = self.translate_path(self.path)
        rng = self.headers.get("Range")
        if not rng or not os.path.isfile(path):
            return super().send_head()
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
        if not m or (m.group(1) == "" and m.group(2) == ""):
            return super().send_head()
        size = os.path.getsize(path)
        start_s, end_s = m.groups()
        if start_s == "":
            start = max(0, size - int(end_s)); end = size - 1
        else:
            start = int(start_s)
            end = min(int(end_s), size - 1) if end_s else size - 1
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        f = open(path, "rb")
        f.seek(start)
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        return _LimitedFile(f, end - start + 1)

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    _ICONS = {
        "/favicon.ico": ("favicon.ico", "image/x-icon"),
        "/favicon.svg": ("favicon.svg", "image/svg+xml"),
        "/favicon-32.png": ("favicon-32.png", "image/png"),
        "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
        "/jarcud-512.png": ("jarcud-512.png", "image/png"),
        "/jarcud-cat.png": ("jarcud-cat.png", "image/png"),
    }

    _BLOCK_UA = re.compile(r"ExaSearchBot|Bytespider|PetalBot|MJ12bot|SemrushBot|AhrefsBot|DataForSeoBot|ImagesiftBot|Timpibot", re.I)
    _BOT_SEM = threading.BoundedSemaphore(3)       # crawlers share 3 slots on the heavy paths; a crawl flood used to OOM the 2 GB instance

    def _refuse(self, code, retry=60):
        self.send_response(code); self.send_header("Retry-After", str(retry)); self.send_header("Content-Length", "0"); self.send_header("Connection", "close")
        self.end_headers(); self.close_connection = True

    def do_GET(self):
        p = self.path.split("?")[0]
        if p != "/healthz" and p not in ("/robots.txt", "/sitemap.xml"):
            ua = self.headers.get("User-Agent") or ""
            if self._BLOCK_UA.search(ua):
                return self._refuse(429, 3600)
            if traffic.is_bot_ua(ua) and (p.startswith(("/vidsum/article/", "/a/", "/reel/", "/moment/", "/r/")) or p.startswith("/api/vidsum/")):
                if not self._BOT_SEM.acquire(blocking=False):
                    return self._refuse(429, 60)
                try:
                    return self._do_get()
                finally:
                    self._BOT_SEM.release()
        return self._do_get()

    def _do_get(self):
        p = self.path.split("?")[0]
        if p == "/healthz":                       # Render's health check arrives with Host: pawed.io, so answer before the host filter
            self._json({"ok": True})
            return
        if self._is_pawed_host():
            # pawed.io (bare domain) is canonical; Render redirects www to it, so the app must not redirect (that caused a loop)
            pawed_icons = {"/favicon.ico": ("pawed-favicon.ico", "image/x-icon"), "/favicon-32.png": ("pawed-favicon-32.png", "image/png"),
                           "/apple-touch-icon.png": ("pawed-apple-touch-icon.png", "image/png")}
            if p in pawed_icons:
                name, ctype = pawed_icons[p]
                try:
                    with open(os.path.join(ASSETS, name), "rb") as f:
                        body = f.read()
                except OSError:
                    self._json({"error": "icon not found"}, 404); return
                self.send_response(200); self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=604800"); self.end_headers(); self.wfile.write(body); return
            if p in ("/design.html", "/design"):                      # how Pawed works: one static page
                try:
                    with open(os.path.join(ASSETS, "pawed_design.html"), "rb") as f:
                        body = f.read()
                except OSError:
                    self._json({"error": "not found"}, 404); return
                self.send_response(200); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "public, max-age=300"); self.end_headers(); self.wfile.write(body); return
            if p in ("/robots.txt", "/sitemap.xml", "/llms.txt") or re.fullmatch(r"/sitemap-[a-z]{2,3}\.xml", p):
                if vidsum_articles.handle_get(self, p, {}):
                    return
            if p in ("/vidsum", "/vidsum/"):
                self.send_response(301); self.send_header("Location", "/")
                self.send_header("Content-Length", "0"); self.end_headers(); return
            if p == "/":
                if vidsum_articles.handle_get(self, "/vidsum", {}):
                    return
            if not p.startswith(("/vidsum", "/a/", "/r/", "/moment/", "/reel/", "/person/", "/api/vidsum/", "/auth/", "/api/me", "/podscanner", "/api/podscanner/")):
                self._json({"error": "not found"}, 404); return
        elif secret_flag("PAWED_REDIRECT") and (self._is_main_host() or (self.headers.get("Host") or "").split(":")[0].lower() == "cookin.jarcud.com") \
                and (p in ("/vidsum", "/vidsum/") or p.startswith(("/vidsum/v1", "/vidsum/sources", "/vidsum/logs", "/vidsum/articles", "/vidsum/article/", "/vidsum/news"))):
            self.send_response(301); self.send_header("Location", "https://pawed.io" + self.path)   # pages moved to Pawed
            self.send_header("Content-Length", "0"); self.end_headers(); return
        if family.gate(self, p, multiuser.current_user):   # family-only dishes
            return
        if p in self._ICONS:
            name, ctype = self._ICONS[p]
            try:
                with open(os.path.join(ASSETS, name), "rb") as f:
                    body = f.read()
            except OSError:
                self._json({"error": "icon not found"}, 404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=604800")
            self.end_headers()
            self.wfile.write(body)
            return
        if self._is_main_host() and p == "/":
            self._html(JARCUD_LANDING)
            return
        host_ = (self.headers.get("Host") or "").split(":")[0].lower()
        if host_ == "cookin.jarcud.com" and (p.startswith(("/vidsum/art", "/vidsum/news", "/vidsum/v1", "/vidsum/sources", "/vidsum/logs", "/vidsum/terms", "/vidsum/privacy", "/vidsum/takedown", "/vidsum/pawed", "/vidsum/cover", "/vidsum/addep", "/vidsum/geo", "/vidsum/globalux", "/vidsum/bookmarks", "/vidsum/stats", "/vidsum/tweets", "/vidsum/charts", "/vidsum/err", "/vidsum/index", "/vidsum/people", "/person/", "/a/", "/vidsum/i18n.js", "/vidsum/nav.js", "/vidsum/reelviewer.js", "/api/vidsum/catalog/", "/api/vidsum/admin/"))
                                             or p in ("/vidsum", "/vidsum/", "/api/vidsum/sources", "/api/vidsum/logs", "/api/vidsum/news", "/api/vidsum/moments", "/api/vidsum/reelcaps", "/api/vidsum/reelfeed", "/api/vidsum/charts", "/api/vidsum/charts/options", "/api/vidsum/live", "/api/vidsum/cooking", "/api/vidsum/me", "/api/vidsum/rating", "/api/vidsum/lang", "/api/vidsum/geo", "/api/vidsum/eng", "/api/vidsum/consent", "/api/vidsum/bookmarks", "/api/vidsum/bookmarks/items", "/api/vidsum/links/todo", "/api/vidsum/links/audit",
                                                      "/api/vidsum/articles", "/api/vidsum/job")):
            # Google sign-in is registered for cookin.jarcud.com only, so the sources editor is also reachable here
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if vidsum_articles.handle_get(self, p, qs):
                return
        if (self._is_main_host() or self._is_pawed_host()) and (p.startswith(("/vidsum/art", "/vidsum/news", "/vidsum/v1", "/vidsum/sources", "/vidsum/logs", "/vidsum/terms", "/vidsum/privacy", "/vidsum/takedown", "/vidsum/pawed", "/vidsum/cover", "/vidsum/addep", "/vidsum/geo", "/vidsum/globalux", "/vidsum/bookmarks", "/vidsum/stats", "/vidsum/tweets", "/vidsum/charts", "/vidsum/err", "/vidsum/index", "/vidsum/people", "/person/", "/a/", "/r/", "/moment/", "/reel/", "/vidsum/i18n.js", "/vidsum/nav.js", "/vidsum/reelviewer.js", "/vidsum/topics", "/api/vidsum/catalog/", "/api/vidsum/admin/")) or p in ("/vidsum", "/vidsum/", "/api/vidsum/topics", "/api/vidsum/topics/pods", "/api/vidsum/topics/others", "/api/vidsum/topics/countries", "/api/vidsum/sources", "/api/vidsum/logs", "/api/vidsum/articles", "/api/vidsum/job", "/api/vidsum/news", "/api/vidsum/moments", "/api/vidsum/reelcaps", "/api/vidsum/reelfeed", "/api/vidsum/charts", "/api/vidsum/charts/options", "/api/vidsum/live", "/api/vidsum/cooking", "/api/vidsum/me", "/api/vidsum/rating", "/api/vidsum/lang", "/api/vidsum/geo", "/api/vidsum/eng", "/api/vidsum/consent", "/api/vidsum/bookmarks", "/api/vidsum/bookmarks/items", "/api/vidsum/links/todo", "/api/vidsum/links/audit", "/api/vidsum/channels", "/api/vidsum/diag", "/api/vidsum/index", "/api/vidsum/index/entry", "/api/vidsum/index/suggest", "/api/vidsum/relay/queue", "/api/vidsum/relay/sources")):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if vidsum_articles.handle_get(self, p, qs):
                return
        if p in ("/podscanner", "/podscanner/") or p.startswith("/api/podscanner/"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if podscanner.handle_get(self, p, qs):
                return
        if p in ("/cands", "/cands/") or p.startswith("/api/admin/cands"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if cands.handle_get(self, p, qs):
                return
        if p.startswith(("/auth/", "/api/me", "/api/shopping", "/api/favs", "/api/dishes", "/api/admin/", "/d/")):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if multiuser.handle_get(self, p, qs):
                return
        if self._is_main_host() and p in ("/artifacts", "/artifacts/"):
            self._html(JARCUD_ARTIFACTS)
            return
        if self._is_main_host() and p in ("/game", "/game/", "/lielmali", "/lielmali/"):
            try:
                with open(GAME_PATH, "rb") as f:
                    self._html(f.read())
            except OSError:
                self._json({"error": "game not found"}, 404)
            return
        if self._is_main_host() and p in ("/summer", "/summer/", "/ilsummer", "/ilsummer/"):
            try:
                with open(SUMMER_PATH, encoding="utf-8") as f:
                    self._html(SUMMER_PREFIX + f.read(), "no-store")
            except OSError:
                self._json({"error": "summer page not found"}, 404)
            return
        if self._is_main_host() and p in ("/vidsum", "/vidsum/"):
            try:
                with open(VIDSUM_PAGE_PATH, "rb") as f:
                    self._html(f.read(), "no-store")
            except OSError:
                self._json({"error": "vidsum page not found"}, 404)
            return
        if p == "/api/vidsum/search":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            topic = (qs.get("topic", [""])[0] or "").strip()[:100]
            if not topic:
                self._json({"ok": False, "error": "missing topic"}, 400)
                return
            try:
                self._json({"ok": True, "episodes": vidsum_search(topic)})
            except Exception as e:
                self._json({"ok": False, "error": f"search failed: {e}"}, 502)
            return
        if p == "/api/vidsum/top":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            country = (qs.get("country", [""])[0] or "").strip().lower()
            if not re.fullmatch(r"[a-z]{2}", country):
                self._json({"ok": False, "error": "bad country code"}, 400)
                return
            try:
                self._json({"ok": True, "podcasts": vidsum_top(country)})
            except Exception as e:
                self._json({"ok": False, "error": f"chart failed: {e}"}, 502)
            return
        if p == "/api/vidsum/myfeed":
            try:
                self._json({"ok": True, "podcasts": vidsum_myfeed()})
            except Exception as e:
                self._json({"ok": False, "error": f"myfeed failed: {e}"}, 502)
            return
        if p == "/api/vidsum/follows":
            with VIDSUM_LOCK:
                self._json({"ok": True, **vidsum_load_follows()})
            return
        if p == "/api/vidsum/queue":
            with VIDSUM_LOCK:
                self._json({"ok": True, **vidsum_load_queue()})
            return
        if (self._is_main_host() and p in ("/ski2027", "/ski2027/")) or (self.headers.get("Host") or "").split(":")[0].lower() == "ski2027.jarcud.com":
            try:
                with open(SKI2027_PATH, encoding="utf-8") as f:
                    self._html(SKI2027_PREFIX + f.read(), "no-store")
            except OSError:
                self._json({"error": "ski2027 page not found"}, 404)
            return
        if self._is_main_host() and p in ("/bernard", "/bernard/"):
            try:
                with open(BERNARD_PATH, encoding="utf-8") as f:
                    self._html(f.read(), "no-store")
            except OSError:
                self._json({"error": "bernard not found"}, 404)
            return
        if self._is_main_host() and p.startswith("/bernard/api/") and bernard.handle_get(self, p):
            return
        if self._is_main_host() and p in ("/barrace", "/barrace/", "/race", "/race/"):
            try:
                with open(BARRACE_PATH, encoding="utf-8") as f:
                    self._html(BARRACE_PREFIX + f.read(), "no-store")
            except OSError:
                self._json({"error": "bar race not found"}, 404)
            return
        if self._is_main_host() and p in ("/invaders", "/invaders/", "/spaceinvaders", "/spaceinvaders/"):
            try:
                with open(INVADERS_PATH, encoding="utf-8") as f:
                    self._html(f.read(), "no-store")
            except OSError:
                self._json({"error": "invaders not found"}, 404)
            return
        if self._is_main_host() and p in ("/paddle", "/paddle/", "/neonpaddle", "/neonpaddle/"):
            try:
                with open(PADDLE_PATH, encoding="utf-8") as f:
                    self._html(PADDLE_PREFIX + f.read(), "no-store")
            except OSError:
                self._json({"error": "paddle not found"}, 404)
            return
        if self._is_main_host() and p in ("/racer/scores", "/racer/scores/", "/racer/highscores"):
            self.send_response(302)
            self.send_header("Location", "/racer#scores")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self._is_main_host() and p in ("/racer", "/racer/", "/shadowracer", "/shadowracer/"):
            try:
                with open(RACER_PATH, encoding="utf-8") as f:
                    self._html(RACER_PREFIX + f.read(), "no-store")
            except OSError:
                self._json({"error": "racer not found"}, 404)
            return
        # legacy path: the site used to be mounted at /cookin/ on jarcud.com
        if p == "/cookin" or p.startswith("/cookin/"):
            target = self.path[len("/cookin"):] or "/"
            if self._is_main_host():
                target = "https://cookin.jarcud.com" + target
            self.send_response(301)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        # Category landing pages: /salads serves the gallery with that category
        # preselected (index.html reads the slug off the path). English uses the
        # same slug with ?lang=en, which is en.html. /all is the plain homepage.
        cs = p.strip("/").lower()
        if cs in CATEGORY_SLUGS:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if (qs.get("lang", [""])[0] or "").lower() == "en":
                page = "en.html"
            else:
                page = "index.html"
            try:
                with open(os.path.join(SITE, page), "rb") as f:
                    self._html(f.read(), "no-store")
            except OSError:
                self._json({"error": "gallery not found"}, 404)
            return
        # Short, paste-safe dish links: /dish/80380 -> the Hebrew-slug page (long
        # percent-encoded URLs get truncated by WhatsApp and similar apps).
        m = re.fullmatch(r"/dish/(\d+)/?", p)
        if m:
            try:
                with open(os.path.join(SITE, "dishlinks.js"), encoding="utf-8") as f:
                    mm = re.search(r'"%s":"([^"]+)"' % m.group(1), f.read())
            except OSError:
                mm = None
            if mm:
                self.send_response(302)
                self.send_header("Location", "/" + mm.group(1))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
        if cs == "all":
            self.send_response(302)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p == "/healthz":
            self._json({"ok": True})
            return
        if p in ("/privacy", "/privacy/", "/terms", "/terms/"):
            self._html(PRIVACY_HTML)
            return
        if p == "/api/racer/records":
            rq = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                self._json({"records": racer_records(int(rq.get("v", ["0"])[0])), "laps": racer_laps(int(rq.get("v", ["0"])[0]))})
            except (ValueError, TypeError):
                self._json({"error": "bad request"}, 400)
            return
        if p == "/api/racer/shadows":
            rq = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                self._json({"shadows": racer_shadows(int(rq.get("v", ["0"])[0]), int(rq.get("track", ["0"])[0]))})
            except (ValueError, TypeError):
                self._json({"error": "bad request"}, 400)
            return
        if p == "/api/paddle/games":
            self._json({"games": paddle_games_load()})
            return
        if p == "/api/paddle/scores":
            with PADDLE_LOCK:
                self._json({"scores": paddle_load()})
            return
        if p == "/api/family":
            with LOCK:
                s = load_state()
                if maybe_finalize(s):
                    save_state(s)
                self._json(s)
            return
        # HTML gets the GA snippet; everything else (images/videos/Range) falls through.
        if self._inject_ga():
            fs = self.translate_path(self.path)
            if os.path.isdir(fs):
                fs = os.path.join(fs, "index.html")
            if fs.endswith(".html") and os.path.isfile(fs):
                with open(fs, "rb") as f:
                    body = self._ga(brand_html(f.read()))
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return
        super().do_GET()

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
        except Exception:
            return {}

    def do_PUT(self):
        p = self.path.split("?")[0]
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if not multiuser.handle_put(self, p, qs):
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        p = self.path.split("?")[0]
        if p in ("/api/vidsum/summarize", "/api/vidsum/article/delete", "/api/vidsum/article/import", "/api/vidsum/article/fixtext", "/api/vidsum/article/release", "/api/vidsum/article/topic", "/api/vidsum/article/source", "/api/vidsum/links/set", "/api/vidsum/topics/backfill", "/api/vidsum/submit") or p.startswith(("/api/vidsum/channels/", "/api/vidsum/relay/", "/api/vidsum/sources/", "/api/vidsum/admin/")) or p in ("/api/vidsum/bulk", "/api/vidsum/prefs", "/api/vidsum/bookmarks", "/api/vidsum/lang", "/api/vidsum/rate", "/api/vidsum/takedown"):
            if vidsum_articles.handle_post(self, p, self._read_json()):
                return
        if p.startswith("/bernard/api/") and self._is_main_host():
            if bernard.handle_post(self, p, self._read_json()):
                return
        if p == "/api/racer/run":
            ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
            now = time.time()
            if now - RACER_LAST_POST.get(ip, 0) < 2:
                self._json({"error": "slow down"}, 429)
                return
            RACER_LAST_POST[ip] = now
            if len(RACER_LAST_POST) > 5000:
                RACER_LAST_POST.clear()
            req = self._read_json() or {}
            try:
                saved, rank, lap_saved = racer_save(req.get("v"), req.get("track"), req.get("name"), req.get("time"), req.get("s"), req.get("platform"), req.get("lap"))
            except (ValueError, TypeError):
                self._json({"error": "bad run"}, 400)
                return
            self._json({"saved": saved, "reason": None if saved else "slower", "rank": rank, "lap_saved": lap_saved})
            return
        if p == "/api/paddle/game":
            req = self._read_json() or {}
            try:
                g = paddle_game_add(req.get("score"))
            except (ValueError, TypeError):
                self._json({"error": "bad score"}, 400)
                return
            self._json({"games": g})
            return
        if p == "/api/paddle/score":
            req = self._read_json() or {}
            try:
                top, rank = paddle_add(req.get("name"), req.get("score"), req.get("level", 1), req.get("platform"))
            except (ValueError, TypeError):
                self._json({"error": "bad score"}, 400)
                return
            self._json({"scores": top, "rank": rank})
            return
        if p.startswith("/api/podscanner/"):
            if podscanner.handle_post(self, p, self._read_json()):
                return
        if p.startswith("/api/admin/cands"):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if cands.handle_post(self, p, qs, self._read_json):
                return
        if p.startswith(("/auth/", "/api/prefs", "/api/shopping", "/api/favs", "/api/dishes", "/api/admin/", "/api/claim/")):
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if multiuser.handle_post(self, p, qs, self._read_json):
                return
        if p not in ("/api/family", "/api/vidsum/queue", "/api/vidsum/complete",
                     "/api/vidsum/follows", "/api/vidsum/translate",
                     "/api/vidsum/resolve"):
            self._json({"error": "not found"}, 404)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
        except Exception:
            self._json({"error": "bad json"}, 400)
            return
        if p == "/api/vidsum/queue":
            eps = req.get("episodes") or []
            if not isinstance(eps, list) or not eps:
                self._json({"ok": False, "error": "no episodes"}, 400)
                return
            topic = str(req.get("topic") or "")[:100]
            with VIDSUM_LOCK:
                q = vidsum_load_queue()
                pending = [j for j in q["jobs"] if j.get("status") == "pending"]
                known = {j.get("ep_id") for j in q["jobs"]}
                added = 0
                for ep in eps[:50]:
                    # accept either a direct MP3 (discovered episode) or a raw
                    # video/episode url (the "paste a link" option)
                    if not isinstance(ep, dict) or not (ep.get("mp3") or ep.get("url")):
                        continue
                    ep_id = str(ep.get("id") or ep.get("mp3") or ep.get("url"))
                    if ep_id in known or len(pending) + added >= VIDSUM_MAX_PENDING:
                        continue
                    q["jobs"].append({
                        "ep_id": ep_id, "status": "pending", "topic": topic,
                        "title": str(ep.get("title") or ep.get("url") or "")[:300],
                        "show": str(ep.get("show") or "")[:200],
                        "date": str(ep.get("date") or "")[:10],
                        "duration_ms": int(ep.get("duration_ms") or 0),
                        "mp3": str(ep.get("mp3") or "")[:2000],
                        "url": str(ep.get("url") or "")[:2000],
                        "page": str(ep.get("page") or "")[:2000],
                        "queued_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    })
                    known.add(ep_id)
                    added += 1
                vidsum_save_queue(q)
                pend = sum(1 for j in q["jobs"] if j["status"] == "pending")
            self._json({"ok": True, "added": added, "pending": pend})
            return
        if p == "/api/vidsum/resolve":
            kind = req.get("kind")
            title = str(req.get("title") or "").strip()[:300]
            show = str(req.get("show") or "").strip()[:200]
            if kind not in ("yt", "sp") or not title:
                self._json({"ok": False, "error": "bad request"}, 400)
                return
            VIDSUM_DBG.clear()
            try:
                url = vidsum_resolve_cached(kind, show, title)
            except Exception as e:
                VIDSUM_DBG.append(f"resolve ERR {e}")
                url = None
            out = {"ok": bool(url), "url": url}
            if req.get("dbg"):
                out["dbg"] = list(VIDSUM_DBG)
            self._json(out)
            return
        if p == "/api/vidsum/translate":
            text = str(req.get("text") or "").strip()
            if not text:
                self._json({"ok": False, "error": "no text"}, 400)
                return
            self._json({"ok": True, "text": vidsum_translate_text(text)})
            return
        if p == "/api/vidsum/follows":
            shows = req.get("shows")
            if not isinstance(shows, list):
                self._json({"ok": False, "error": "no shows"}, 400)
                return
            mode = req.get("mode") if req.get("mode") in ("replace", "merge") else "merge"
            clean = [{"pid": str(s.get("pid"))[:20], "name": str(s.get("name") or "")[:200],
                      "source": str(s.get("source") or "")[:40]}
                     for s in shows[:200]
                     if isinstance(s, dict) and str(s.get("pid") or "").isdigit()]
            with VIDSUM_LOCK:
                d = vidsum_load_follows() if mode == "merge" else {"shows": []}
                have = {s["pid"] for s in d["shows"]}
                d["shows"].extend(s for s in clean if s["pid"] not in have)
                d["shows"] = d["shows"][:200]
                vidsum_save_follows(d)
                n = len(d["shows"])
            self._json({"ok": True, "total": n})
            return
        if p == "/api/vidsum/complete":
            ids = req.get("ids") or []
            status = req.get("status") if req.get("status") in ("done", "failed") else "done"
            with VIDSUM_LOCK:
                q = vidsum_load_queue()
                hit = 0
                for j in q["jobs"]:
                    if j.get("ep_id") in ids and j.get("status") == "pending":
                        j["status"] = status
                        j["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        hit += 1
                vidsum_save_queue(q)
            self._json({"ok": True, "updated": hit})
            return
        action = req.get("action")
        with LOCK:
            s = load_state()
            name = (req.get("name") or "").strip()
            if action == "addMember" and name:
                if name not in s["members"]:
                    s["members"].append(name)
            elif action == "removeMember" and name:
                s["members"] = [m for m in s["members"] if m != name]
                s["votes"].pop(name, None)
            elif action == "vote" and name and req.get("dishId"):
                if name in s["members"]:
                    s["votes"][name] = str(req["dishId"])
            elif action == "unvote" and name:
                s["votes"].pop(name, None)
            elif action == "newRound":
                s["votes"] = {}
            else:
                self._json({"error": "unknown action"}, 400)
                return
            maybe_finalize(s)
            save_state(s)
            self._json(s)


if __name__ == "__main__":
    os.makedirs(VIDEOS_DIR, exist_ok=True)
    multiuser.init()
    cands.start_scheduler()
    vidsum_articles.start_background()
    if not os.path.exists(STATE_PATH):
        save_state(json.loads(json.dumps(DEFAULT)))
    print(f"cookin serving on 0.0.0.0:{PORT}, data={DATA_DIR}", flush=True)
    ThreadingHTTPServer.request_queue_size = 128   # default 5 dropped bursts of page assets (502s, empty gallery)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
