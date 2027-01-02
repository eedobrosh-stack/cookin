"""Art and social accounts a show publishes about itself: its feed, its website or its YouTube channel. Raw findings are
stored per source; whose account each one is gets decided when a creator page is rendered."""
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import threading
import time
import unicodedata
import urllib.parse
import urllib.request

import vidsum_articles as va
import vidsum_feeds
import ytserver

PATH = os.path.join(va.multiuser.DATA_DIR, "vidsum_show_profiles.json")
MAX_PAGE = 1_500_000
MAX_HEAD = 200_000                     # the show's own details; other people's text is never scanned further
FRESH_S, RETRY_S = 7 * 86400, 86400
SITES = {"x.com": "x", "twitter.com": "x", "instagram.com": "instagram", "linkedin.com": "linkedin", "facebook.com": "facebook",
         "tiktok.com": "tiktok", "youtube.com": "youtube"}
NAMES = {"x": "X", "instagram": "Instagram", "linkedin": "LinkedIn", "facebook": "Facebook", "tiktok": "TikTok", "youtube": "YouTube", "web": "Web"}
_NOT_PROFILES = {"share", "sharer", "sharer.php", "intent", "home", "search", "hashtag", "embed", "embed.js", "watch", "playlist", "reel", "reels", "p",
                 "tv", "stories", "explore", "company", "school", "posts", "groups", "events", "pages", "tr", "plugins", "dialog", "profile.php", "shorts", "results", "i", "privacy", "tos"}
_PLATFORMS = ("podbean", "spotify", "apple", "anchor", "libsyn", "buzzsprout", "simplecast", "megaphone", "omny", "omnycontent", "transistor",
              "spreaker", "acast", "patreon", "iheart", "art19", "audioboom", "captivate", "redcircle", "soundcloud", "substack", "linktr", "google", "youtube", "wordpress", "wixsite")


def _split(url):
    """urlsplit that answers "nothing here" for a broken address: show sites are full of them."""
    try:
        return urllib.parse.urlsplit(url)
    except ValueError:
        return urllib.parse.urlsplit("")


def _letters(s):
    return "".join(c for c in (s or "").casefold() if c.isalnum())


def profile(url):
    """(site, handle, clean address) for a profile address; None for posts, reels, share buttons and everything else."""
    u = _split((url or "").strip().rstrip(".,;:!"))
    host = (u.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    site = SITES.get(host)
    parts = [x for x in u.path.split("/") if x]
    if u.scheme not in ("http", "https") or not site or not parts:
        return None
    prefix = ""
    if site == "linkedin":
        if len(parts) != 2 or parts[0] != "in":
            return None
        prefix, parts = "in/", parts[1:]
    elif site == "youtube" and parts[0] in ("c", "user", "channel") and len(parts) == 2:
        prefix, parts = parts[0] + "/", parts[1:]
    handle = parts[0].rstrip(".")
    if len(parts) != 1 or handle.lower() in _NOT_PROFILES or (site == "youtube" and not prefix and not handle.startswith("@")) \
            or (site == "tiktok" and not handle.startswith("@")):
        return None
    base = {"x": "x.com", "linkedin": "www.linkedin.com", "youtube": "www.youtube.com"}.get(site, "www." + host)
    return site, handle.lstrip("@"), "https://%s/%s%s" % (base, prefix, handle)


def public_url(url):
    """Feeds and show sites are other people's text: never let them point the server at itself or its network."""
    u = _split(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    try:
        found = socket.getaddrinfo(u.hostname, u.port or 443)
        return bool(found) and all(ipaddress.ip_address(f[4][0].split("%")[0]).is_global for f in found)
    except (OSError, ValueError):
        return False


class _Guard(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise OSError("redirect to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _public_socket(*a, **kw):
    """Check the address really connected to: a name can answer differently the second time it is looked up."""
    sock = socket.create_connection(*a, **kw)
    if not ipaddress.ip_address(sock.getpeername()[0].split("%")[0]).is_global:
        sock.close()
        raise OSError("connected to a non-public address")
    return sock


def _guarded(base):
    class Conn(base):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self._create_connection = _public_socket
    return Conn


class _HTTP(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_guarded(http.client.HTTPConnection), req)


class _HTTPS(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_guarded(http.client.HTTPSConnection), req)


def _fetch(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Guard, _HTTP, _HTTPS)
    with opener.open(urllib.request.Request(url, headers=vidsum_feeds.UA), timeout=20) as r:
        return r.read(MAX_PAGE).decode(r.headers.get_content_charset() or "utf-8", "replace")


def _yt(what, **params):
    if not ytserver.api_enabled():
        raise OSError("no YouTube key")
    return ytserver._get("%s/%s?%s" % (ytserver.YT, what, urllib.parse.urlencode(dict(params, key=ytserver._key("YOUTUBE_API_KEY")))))[1]


def _urls(text):
    out = []
    for u in re.findall(r"https?://[^\s\"'<>\\)`\]]+", html.unescape(text or "")):
        p = profile(u)
        if p and p[2] not in out:
            out.append(p[2])
    return out[:60]


def _domain(url):
    """The name part of a show's own website; "" for hosting platforms."""
    labels = (_split(url or "").hostname or "").lower().split(".")
    labels = labels[1:] if labels[:1] == ["www"] else labels
    if len(labels) < 2 or any(x in _PLATFORMS for x in labels[:-1]):
        return ""
    return labels[-3] if len(labels) > 2 and labels[-2] in ("co", "com", "org") else labels[-2]


def _tag(head, name):
    opening = re.search(r"<%s(?:\s[^<>]*)?>" % name, head)             # find, not a lazy regex: unclosed tags must cost nothing
    end = head.find("</%s>" % name, opening.end()) if opening else -1
    return html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", head[opening.end():end])).strip() if end >= 0 else ""


def collect(ch, fetch=_fetch, yt=_yt):
    """What one source publishes about itself. Raises when the feed or channel cannot be read."""
    cid = ch.get("id") or ""
    if ch.get("kind") != "rss":
        if cid.startswith("PL"):
            cid = yt("playlists", part="snippet", id=cid)["items"][0]["snippet"]["channelId"]
        sn = yt("channels", part="snippet", id=cid)["items"][0]["snippet"]
        thumbs = sn.get("thumbnails") or {}
        avatar = (thumbs.get("medium") or thumbs.get("default") or {}).get("url") or ""
        return {"art": "", "avatar": avatar, "site": "", "urls": _urls(sn.get("description")), "email": ""}
    if not public_url(ch.get("feed_url")):
        raise OSError("not a public feed address")
    head = fetch(ch["feed_url"]).split("<item", 1)[0][:MAX_HEAD]              # the show's own details come before the episodes
    if "<channel" not in head:
        raise ValueError("not a podcast feed")
    art = re.search(r"<itunes:image\b[^<>]{0,500}?\bhref=[\"']([^\"']+)", head)
    site = _tag(head, "link")
    urls = _urls(_tag(head, "description") + " " + _tag(head, "itunes:summary"))
    if profile(site):
        urls.append(profile(site)[2])
        site = ""
    failed = False
    if site:
        try:
            if not public_url(site):
                raise OSError("website address did not resolve")
            urls += [u for u in _urls(fetch(site)) if u not in urls]
        except Exception as e:                                     # the website is a bonus; the feed already answered
            va.log(f"show site {ch.get('name', '')[:40]}: {e.__class__.__name__}")
            failed = True
    return {"art": html.unescape(art.group(1)) if art else ch.get("image") or "", "avatar": "", "site": site, "urls": urls,
            "email": _tag(head, "itunes:email"), **({"site_failed": True} if failed else {})}


def load():
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(store):
    with open(PATH + ".tmp", "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False)
    os.replace(PATH + ".tmp", PATH)


def refresh_some(n, channels, fetch=_fetch, yt=_yt, pause=2.0):
    """Read up to n sources that are due. A failed read keeps the previous result and is retried in a day."""
    store, done = load(), 0
    for ch in channels:
        cid = ch.get("id") or ""
        if done >= n:
            break
        if not cid or cid.startswith("pending-") or time.time() - (store.get(cid) or {}).get("tried", 0) < FRESH_S:
            continue
        try:
            got, old = collect(ch, fetch=fetch, yt=yt), store.get(cid) or {}
            if got.pop("site_failed", False):                      # keep what the website gave before, try it again in a day
                got["urls"] += [u for u in old.get("urls") or [] if u not in got["urls"]]
                got["tried"] = time.time() - FRESH_S + RETRY_S
            store[cid] = dict({"tried": time.time()}, **got)
        except Exception as e:
            va.log(f"show profile {ch.get('name', '')[:40]}: {e.__class__.__name__}: {str(e)[:60]}")
            store[cid] = dict(store.get(cid) or {}, tried=time.time() - FRESH_S + RETRY_S)
        done += 1
        save(store)
        time.sleep(pause)
    return done


_COMMON = {"the", "podcast", "show", "with", "news", "daily", "talk", "radio", "live", "media", "from", "your"}


def _words_of(text):
    plain = unicodedata.normalize("NFKD", (text or "").casefold()).encode("ascii", "ignore").decode()
    return {w for w in re.findall(r"[a-z0-9]{4,}", plain) if w not in _COMMON}


def _own_site(site, show, person, sites):
    """Is this website the show's, or a network's (siriusxm.com, rtl.fr)? sites: the website of every source."""
    domain = _letters(_domain(site))
    if not domain:
        return ""
    words = _words_of(show)
    if words:
        return site if any(w in domain for w in words | _words_of(person)) else ""
    return site if sum(_letters(_domain(x)) == domain for x in sites) < 2 else ""     # nothing to compare: shared means network


def _owner(handle, person, show, site):
    h, words = _letters(handle), [w for w in (_letters(w) for w in (person or "").split()) if w]
    if len(words) > 1 and (words[0] + words[-1] in h or words[-1] + words[0] in h or h.startswith(words[0][0] + words[-1])):
        return "person"                                            # a surname alone is a relative, a guest or a stranger
    if _domain(site) and h == _letters(_domain(site)):
        return "show"
    name = _letters(re.sub(r"\b(the|podcast|show)\b", " ", (show or "").casefold()))
    if len(name) >= 5 and name in h:                              # "@science" is not the account of "Science Vs"
        return "show"
    return None


def _address(url):
    p = profile(url)
    if p:
        return p[2].casefold()
    u = _split(url or "")
    return ((u.hostname or "").lower().removeprefix("www.") + u.path.rstrip("/")).casefold()


def for_person(p, source_ids, channels, store, wd):
    """The image, links and contact address for a creator, from the shows they make. Others get nothing from a show."""
    out = {"image": "", "caption": "", "credit": "", "links": [], "email": ""}
    if not any(a["role"] == "creator" for a in p["apps"]):
        return out
    sources = sorted(dict.fromkeys(s for s in source_ids if s in store), key=lambda s: -source_ids.count(s))
    published, mine, theirs = set(), [], []
    sites = [(d or {}).get("site") or "" for d in store.values()]
    for sid in sources:
        d, show = store[sid], (channels.get(sid) or {}).get("name") or ""
        site = d.get("site") or ""
        published.update(_address(u) for u in (d.get("urls") or []) + [site] if u)
        site = _own_site(site, show, p.get("en"), sites)
        for url in d.get("urls") or []:
            found = profile(url)
            owner = found and _owner(found[1], p.get("en"), show, site)
            if owner == "person":
                mine.append((NAMES[found[0]], found[2]))
            elif owner == "show":
                theirs.append(("%s (%s)" % (NAMES[found[0]], show), found[2]))
        if site:
            theirs.append(("Web (%s)" % show, site))
        out["email"] = out["email"] or d.get("email") or ""
    seen = set()
    for label, url in mine + theirs:
        if _address(url) not in seen:
            seen.add(_address(url))
            out["links"].append((label, url))
    match = next((w for w in (wd.get(k) or {} for k in p.get("keys", []))
                  if w.get("image") and any(_address(u) in published for u in (w.get("links") or {}).values())), None)
    if match:
        out.update(image=match["image"], credit=match.get("image_credit") or "")
        return out
    for sid in sources:
        url = store[sid].get("avatar") or store[sid].get("art") or ""
        if url.startswith("https://"):
            out.update(image=url, caption=(channels.get(sid) or {}).get("name") or "")
            break
    return out


def _loop():
    time.sleep(420)                                              # after the people build has had its turn
    while True:
        try:
            busy = refresh_some(5, va._load_ch()["channels"])
        except Exception as e:
            va.log(f"show profiles: {str(e)[:160]}")
            busy = 0
        time.sleep(10 if busy else 3600)


def start():
    threading.Thread(target=_loop, daemon=True, name="show-profiles").start()
