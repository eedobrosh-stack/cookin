"""Visitor traffic log for the portal: every HTML page load is counted per day by class (human / bot-UA), country and device, with the top
user agents and the busiest bot IPs; a client-side beacon counts the loads that showed real interaction ("engaged"). Aggregates only, persisted
to DATA_DIR/traffic.json. Also decides whether the Google Analytics tag is served at all (never for bot user agents)."""
import json, os, re, threading, time

import multiuser

PATH = os.path.join(multiuser.DATA_DIR, "traffic.json")
LOCK = threading.Lock()
KEEP_DAYS = 45
GA_IDS = {"pawed": "G-JHRSTQ084Y", "jarcud": "G-TFS1NEQBVQ"}
SOFT_GPU = re.compile(r"swiftshader|llvmpipe|softpipe|software|basic render|mesa offscreen|virgl|vmware|svga|virtualbox|parallels|^none$|^err$|^noext$", re.I)
BOT_RE = re.compile(r"bot|crawl|spider|slurp|preview|headless|phantom|python|curl|wget|httpclient|http-client|go-http|java/|okhttp|libwww|scrapy|"
                    r"monitor|uptime|pingdom|lighthouse|gtmetrix|semrush|ahrefs|mj12|dataforseo|bytespider|petalbot|facebookexternalhit|embedly|"
                    r"whatsapp|telegram|discord|slack|twitterbot|linkedin|pinterest|applebot|duckduck|yandex|baidu|bingpreview|"
                    r"gptbot|claude|perplexity|ccbot|amazonbot|chatgpt|axios|node-fetch|aiohttp|requests|postman|insomnia", re.I)
_D = {}
_dirty = False
_last = 0.0


def _load():
    global _D
    try:
        with open(PATH, encoding="utf-8") as f:
            _D = json.load(f)
    except (OSError, ValueError):
        _D = {}


_load()


def is_bot_ua(ua):
    return not ua or len(ua) < 20 or bool(BOT_RE.search(ua))


def _ip(h):
    return ((h.get("CF-Connecting-IP") or (h.get("X-Forwarded-For") or "").split(",")[0] or "").strip()) or "?"


def _bump(d, k, n=1):
    d[k] = d.get(k, 0) + n


def _day():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _row():
    r = _D.setdefault(_day(), {"human": 0, "bot": 0, "engaged": 0, "eng_rejected": 0, "ga_served": 0, "country": {}, "bot_country": {}, "device": {}, "ua": {}, "bot_ip": {}, "hours": {}, "paths": {}})
    return r


def record(handler, path, ga_served, consent=None):
    """One HTML page load. Humans are counted without any IP; bot IPs are kept (top few) to spot datacenters."""
    global _dirty
    h = handler.headers
    ua = h.get("User-Agent") or ""
    bot = is_bot_ua(ua) or not (h.get("Accept-Language") or "")
    cc = (h.get("CF-IPCountry") or "?").upper()
    with LOCK:
        r = _row()
        _bump(r, "bot" if bot else "human")
        _bump(r["bot_country" if bot else "country"], cc)
        if not bot:
            _bump(r["device"], "mobile" if re.search(r"Mobi|Android|iPhone|iPad", ua) else "desktop")
        _bump(r["ua"], ("BOT " if bot else "") + ua[:110])
        _bump(r["hours"], time.strftime("%H", time.gmtime()))
        _bump(r["paths"], (path or "/")[:60])
        if bot:
            _bump(r["bot_ip"], _ip(h))
        if ga_served:
            _bump(r, "ga_served")
        if not bot and consent in ("ask", "no"):            # a person in a consent country: banner shown (no choice yet) or earlier decline
            _bump(r, "banner" if consent == "ask" else "consent_no_loads")
            _bump(r.setdefault("banner_country", {}), cc)
        _dirty = True
    _flush()


def consent_click(handler, v):
    """The visitor pressed Accept (1) or Decline (0) on the banner."""
    global _dirty
    ua = handler.headers.get("User-Agent") or ""
    if is_bot_ua(ua) or not (handler.headers.get("Accept-Language") or ""):
        return
    with LOCK:
        r = _row()
        _bump(r, "consent_yes" if v == "1" else "consent_no")
        _bump(r.setdefault("consent_country", {}), ((handler.headers.get("CF-IPCountry") or "?").upper()) + (" yes" if v == "1" else " no"))
        _dirty = True
    _flush()


def verify(handler, q):
    """Score the signals a browser sent after a trusted interaction. -> (ok, reason). Counts every verdict and the GPU strings seen."""
    global _dirty
    ua = handler.headers.get("User-Agent") or ""
    g = (q.get("g") or [""])[0]
    why = ""
    if is_bot_ua(ua) or not (handler.headers.get("Accept-Language") or ""):
        why = "bot_ua"
    elif SOFT_GPU.search(g or "none"):
        why = "software_gpu"                      # headless / server browsers render in software: no real graphics card
    elif (q.get("dp") or ["0"])[0] in ("0", ""):
        why = "no_dpr"
    elif (q.get("pl") or ["0"])[0] == "0" and (q.get("mt") or ["0"])[0] == "0" and not re.search(r"Mobi|Android|iPhone|iPad|Firefox|Safari", ua):
        why = "no_plugins_no_touch"
    ok = not why
    mobile = bool(re.search(r"Mobi|Android|iPhone|iPad", ua))
    with LOCK:
        r = _row()
        _bump(r, "engaged" if ok else "eng_rejected")
        _bump(r.setdefault("verdict", {}), "ok" if ok else why)
        _bump(r.setdefault("gpu", {}), ("OK " if ok else "NO ") + g[:60])
        _bump(r.setdefault("sizes", {}), ("OK " if ok else "NO ") + ((q.get("sw") or [""])[0])[:12])
        _bump(r.setdefault("eng_device", {}), "mobile" if mobile else "desktop")
        _bump(r.setdefault("eng_country" if ok else "rej_country", {}), (handler.headers.get("CF-IPCountry") or "?").upper())
        _dirty = True
    _flush()
    return ok, why


def _flush(force=False):
    global _dirty, _last
    if not _dirty or (not force and time.time() - _last < 60):
        return
    with LOCK:
        for d in sorted(_D)[:-KEEP_DAYS]:
            del _D[d]
        for r in _D.values():
            for k in ("ua", "bot_ip", "paths", "gpu", "sizes"):
                if len(r.get(k, {})) > 60:
                    r[k] = dict(sorted(r[k].items(), key=lambda kv: -kv[1])[:40])
        tmp = PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_D, f, ensure_ascii=False)
            os.replace(tmp, PATH)
        except OSError:
            return
        _dirty, _last = False, time.time()


def report(days=7):
    _flush(True)
    ds = sorted(_D)[-days:]
    tot = {"human": 0, "bot": 0, "engaged": 0, "eng_rejected": 0, "ga_served": 0, "banner": 0, "consent_yes": 0, "consent_no": 0, "consent_no_loads": 0}
    agg = {k: {} for k in ("country", "bot_country", "device", "eng_device", "eng_country", "rej_country", "ua", "bot_ip", "hours", "paths", "verdict", "gpu", "sizes", "banner_country", "consent_country")}
    for d in ds:
        r = _D[d]
        for k in tot:
            tot[k] += r.get(k, 0)
        for k in agg:
            for a, n in r.get(k, {}).items():
                _bump(agg[k], a, n)
    top = lambda m, n=15: sorted(m.items(), key=lambda kv: -kv[1])[:n]
    loads = tot["human"] + tot["bot"]
    return {"days": ds, "loads": loads, "human_loads": tot["human"], "bot_loads": tot["bot"], "bot_share": round(tot["bot"] / loads, 3) if loads else 0,
            "engaged": tot["engaged"], "eng_rejected": tot["eng_rejected"], "engaged_of_human": round(tot["engaged"] / tot["human"], 3) if tot["human"] else 0, "ga_served": tot["ga_served"],
            "per_day": {d: {k: _D[d].get(k, 0) for k in ("human", "bot", "engaged")} for d in ds},
            "eng_by_day": {d: dict(sorted(_D[d].get("eng_country", {}).items(), key=lambda kv: -kv[1])[:12]) for d in ds},
            "human_countries": top(agg["country"]), "bot_countries": top(agg["bot_country"]), "device_human": top(agg["device"]), "device_engaged": top(agg["eng_device"]), "eng_countries": top(agg["eng_country"]), "rej_countries": top(agg["rej_country"]),
            "verdicts": top(agg["verdict"]), "gpus": top(agg["gpu"], 20), "screens": top(agg["sizes"], 15), "top_uas": top(agg["ua"], 25), "top_bot_ips": top(agg["bot_ip"], 15), "banner": tot["banner"], "consent_yes": tot["consent_yes"], "consent_no": tot["consent_no"], "consent_no_loads": tot["consent_no_loads"], "banner_countries": top(agg["banner_country"]), "consent_countries": top(agg["consent_country"]), "hours_utc": sorted(agg["hours"].items()), "top_paths": top(agg["paths"], 15)}
