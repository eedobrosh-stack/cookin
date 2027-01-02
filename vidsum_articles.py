"""Vidsum server-side: YouTube link -> Gemini (reads the URL itself, so Render's
blocked IP never touches YouTube) -> detailed RTL summary stored as an article
served at /vidsum/article/<slug>."""
import bisect, calendar, contextlib, heapq, random, datetime, json, math, os, re, sys, threading, uuid, time, html as _html, unicodedata
import urllib.request, urllib.parse, urllib.error

import multiuser
import geo_suites
import pawed_i18n
import pawed_bm
from multiuser import secret, GEMINI_MODEL, BudgetExhausted, current_user
from multiuser import log as _mlog

_SECRET_RE = re.compile(r"(lr_[0-9a-fA-F]{16,}|Bearer\s+\S+|AIza[\w-]{20,}|key=[^&\s'\"]+)")


def _scrub(msg):
    """Never let an API key reach logs or the public job-status endpoint."""
    return _SECRET_RE.sub("[redacted]", str(msg))


def log(msg):
    _mlog(_scrub(msg))

ART_DIR = os.path.join(multiuser.DATA_DIR, "vidsum_articles")
JOBS_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_jobs.json")
LOCK = threading.Lock()
WORKER = threading.Semaphore(1)          # one Gemini video job at a time
class _WriteGate:
    """A semaphore whose free slot goes to the waiter with the smallest rank, not to whoever started waiting first."""

    def __init__(self, slots):
        self.free, self.wait, self.n, self.cv = slots, [], 0, threading.Condition()

    def acquire(self, rank):
        with self.cv:
            self.n += 1
            me = (rank, self.n)
            heapq.heappush(self.wait, me)
            while not (self.free > 0 and self.wait[0] == me):
                self.cv.wait()
            heapq.heappop(self.wait)
            self.free -= 1
            self.cv.notify_all()

    @contextlib.contextmanager
    def slot(self, rank):
        self.acquire(rank)
        try:
            yield
        finally:
            with self.cv:
                self.free += 1
                self.cv.notify_all()


LUNA_WORKER = _WriteGate(int(os.environ.get("LUNA_WORKERS", "3")))     # LunaRoute (DeepSeek) writes up to 3 articles at once (2 while the box had 2 GB: a backlog drain OOM-killed it 2026-12-18); Gemini stays one at a time
TOK_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_tokens.jsonl")
_TOK = threading.local()
_TOK_LOCK = threading.Lock()


class tok_ctx:
    """with tok_ctx("article", vid, owner): ...  -> every LLM call inside is logged to vidsum_tokens.jsonl with this task / vid / owner."""
    def __init__(self, task, vid=None, owner=None):
        self.c = {"task": task, "vid": vid, "owner": owner}

    def __enter__(self):
        self.prev = getattr(_TOK, "c", None)
        _TOK.c = self.c

    def __exit__(self, *a):
        _TOK.c = self.prev


def _tok_log(model, tin, tout):
    c = getattr(_TOK, "c", None) or {}
    rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "model": model, "in": int(tin or 0), "out": int(tout or 0),
           "task": c.get("task") or "other", "vid": c.get("vid"), "owner": c.get("owner")}
    try:
        with _TOK_LOCK, open(TOK_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass

PUBLIC_DAILY_CAP = 15                    # non-admin submissions per day (admin unlimited)
MAX_ACTIVE = 8
NEWS_CAP = 700                           # rows in /api/vidsum/news (newest first); ?all=1 returns every article
ACCENT = "#2c5f7c"
HEADNOTE = "Summarized by Pawed (by Mr. Brosh)"

_YT_RE = re.compile(r"(?:youtu\.be/|youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|embed/|live/|v/))([\w-]{11})")


def yt_id(url):
    m = _YT_RE.search(url or "")
    return m.group(1) if m else None


# ------------------------------------------------------------------ store ---
def _load_jobs():
    try:
        with open(JOBS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_jobs(j):
    os.makedirs(os.path.dirname(JOBS_PATH), exist_ok=True)
    tmp = JOBS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(j, f, ensure_ascii=False, indent=1)
    os.replace(tmp, JOBS_PATH)


EVENTS_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_events.jsonl")
EV_LOCK = threading.Lock()
_STAGE = {"needs_transcript": "queued", "running": "writing", "queued": "transcript", "done": "done",
          "failed": "failed", "no_captions": "no_captions"}


def _event(vid, stage, detail="", rec=None):
    """Append one line to the live activity log shown at /vidsum/logs."""
    rec = rec or {}
    ev = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "vid": vid, "stage": stage, "title": rec.get("title") or "",
          "channel": rec.get("channel") or "", "detail": _scrub(detail)[:300], "slug": rec.get("slug") or ""}
    try:
        with EV_LOCK:
            os.makedirs(os.path.dirname(EVENTS_PATH), exist_ok=True)
            with open(EVENTS_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            if os.path.getsize(EVENTS_PATH) > 3_000_000:            # keep the newest half
                with open(EVENTS_PATH, encoding="utf-8") as f:
                    lines = f.readlines()
                with open(EVENTS_PATH, "w", encoding="utf-8") as f:
                    f.writelines(lines[len(lines) // 2:])
    except OSError:
        pass


RELAY_STATUS_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_relay_status.json")


def relay_status_get():
    try:
        with open(RELAY_STATUS_PATH, encoding="utf-8") as f:
            st = json.load(f)
    except Exception:
        st = {}
    rss = [c.get("checked") for c in _load_ch()["channels"] if c.get("kind") == "rss" and c.get("checked")]
    if rss:
        st["rss_checked_at"] = calendar.timegm(time.strptime(max(rss), "%Y-%m-%d %H:%M:%S"))
    st["now"] = time.time()
    return st


def relay_status_set(req):
    st = relay_status_get()
    st.pop("now", None)
    st.pop("rss_checked_at", None)
    now = time.time()
    st["tick_at"] = now                                       # the Mac relay is alive
    if req.get("kind") == "discover":
        st["discover_at"] = now
        st["discover"] = {"sources": int(req.get("sources") or 0), "reachable": int(req.get("reachable") or 0), "found": int(req.get("found") or 0)}
    if req.get("kind") == "tick":
        st["waiting"] = int(req.get("waiting") or 0)
    tmp = RELAY_STATUS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    os.replace(tmp, RELAY_STATUS_PATH)


def _recent_events(limit=300):
    try:
        with EV_LOCK, open(EVENTS_PATH, encoding="utf-8") as f:
            lines = f.readlines()[-limit:]
    except OSError:
        return []
    out = []
    for ln in reversed(lines):
        try:
            out.append(json.loads(ln))
        except ValueError:
            pass
    return out


def _set_job(vid, **kw):
    with LOCK:
        jobs = _load_jobs()
        if "error" in kw:
            kw["error"] = _scrub(kw["error"])
        jobs.setdefault(vid, {}).update(kw)
        jobs[vid]["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_jobs(jobs)
        rec = dict(jobs[vid])
    if "status" in kw and kw["status"] in _STAGE:
        _event(vid, _STAGE[kw["status"]], kw.get("error") or kw.get("detail") or "", rec)


def slugify(title):
    s = unicodedata.normalize("NFKC", title or "").lower()
    s = re.sub(r"[^\w֐-׿]+", "-", s).strip("-_")
    return s[:70].strip("-_") or "summary"


def _rel(a):
    """Episode release moment as 'YYYY-MM-DD HH:MM:SS' (UTC). Unknown dates sort LAST: the moment we processed an
    episode says nothing about when it came out, so it is never used for ordering."""
    pa = (a.get("published_at") or "").replace("T", " ").replace("Z", "")[:19]
    if len(pa) == 19:
        return pa
    if (a.get("published") or "")[:10].count("-") == 2:
        return a["published"][:10] + " 12:00:00"
    return ""


def _articles():
    out = []
    try:
        names = os.listdir(ART_DIR)
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            try:
                with open(os.path.join(ART_DIR, n), encoding="utf-8") as f:
                    out.append(json.load(f))
            except Exception:
                pass
    out.sort(key=_rel, reverse=True)                   # newest release first, everywhere
    return out


def _article_file(slug):
    """One full article by slug, read straight from its file (the callers that only need one must not parse all of them)."""
    if not slug or "/" in slug or ".." in slug:
        return None
    try:
        with open(os.path.join(ART_DIR, slug + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


_IDX_FILES = {}                                   # file name -> ((mtime_ns, size), slim article)
_IDX = {"sig": None, "items": []}
_IDX_LOCK = threading.Lock()
_SLIM_DROP = ("blocks", "key_points", "sections", "en", "tr")


def _slim(a):
    """An article without its body text and without the English edition's body: what the lists, lookups and the news feed need.
    A full article (blocks + 'en' blocks) is tens of KB of Python objects; 200 of them parsed on every call is what ran the 512 MB instance out of memory."""
    s = {k: v for k, v in a.items() if k not in _SLIM_DROP}
    s["_min"] = _length_min(a)
    e = a.get("ent")
    if isinstance(e, dict):                             # keywords and names repeat across thousands of articles: one shared string each instead of a copy per article
        _i = sys.intern
        s["ent"] = {k: ([_i(x) if isinstance(x, str) else ({kk: (_i(vv) if isinstance(vv, str) else vv) for kk, vv in x.items()} if isinstance(x, dict) else x) for x in v]
                        if isinstance(v, list) else v) for k, v in e.items()}
    en = a.get("en")
    if en:
        s["en"] = {"title": en.get("title", ""), "lead": en.get("lead", ""), "standfirst": en.get("standfirst", ""), "original": bool(en.get("original"))}
    if a.get("tr"):                                     # language editions: titles and leads only, the bodies stay on disk
        s["tr"] = {l: {"title": e.get("title", ""), "lead": e.get("lead", ""), "standfirst": e.get("standfirst", "")} for l, e in a["tr"].items()}
    return s


def _article_index():
    """Slim copies of every article, newest release first. Cached: a file is read again only when its mtime or size changed. Read-only: callers
    that rewrite an article use _articles() (the full ones)."""
    now = time.time()
    if _IDX["items"] and now - _IDX.get("chk", 0) < 1.5:      # listdir + stat of every file on each of the many calls per request was the cost
        return _IDX["items"]
    try:
        names = sorted(n for n in os.listdir(ART_DIR) if n.endswith(".json"))
    except OSError:
        return []
    sig = []
    for n in names:
        try:
            st = os.stat(os.path.join(ART_DIR, n))
            sig.append((n, st.st_mtime_ns, st.st_size))
        except OSError:
            pass
    sig = tuple(sig)
    with _IDX_LOCK:
        if _IDX["sig"] == sig:
            _IDX["chk"] = now
            return _IDX["items"]
        files, items = {}, []
        for n, mt, sz in sig:
            old = _IDX_FILES.get(n)
            if old and old[0] == (mt, sz):
                files[n] = old
            else:
                try:
                    with open(os.path.join(ART_DIR, n), encoding="utf-8") as f:
                        files[n] = ((mt, sz), _slim(json.load(f)))
                except Exception:
                    continue
            items.append(files[n][1])
        items.sort(key=_rel, reverse=True)
        _IDX_FILES.clear()
        _IDX_FILES.update(files)
        _IDX["sig"], _IDX["items"], _IDX["chk"] = sig, items, now
        return items


def _article_index_cached():
    """The index as last built, without checking the directory or rebuilding. For the admin status pages: opening them must not start a rebuild
    (the warm loop and the normal pages keep it fresh); falls back to a real build only when nothing is cached yet (right after a restart)."""
    return _IDX["items"] or _article_index()


def _find_by_vid(vid):
    for a in _article_index():
        if a.get("vid") == vid:
            return a
    return None


def _unique_slug(title, vid):
    base = slugify(title)
    taken = {a["slug"] for a in _article_index()}
    if base not in taken:
        return base
    return f"{base}-{vid[:5].lower()}"


# ----------------------------------------------------------------- gemini ---
TOPICS = ["פוליטיקה", "טכנולוגיה", "כלכלה", "ספורט", "תרבות", "בריאות", "פשע אמיתי", "היסטוריה", "קומדיה"]
TOPIC_ALIAS = {"לייפסטייל": "בריאות", "רכילות": "בריאות"}   # lifestyle was merged into Health on 2026-11-18
LIFESTYLE_HINT = ("בריאות = health, fitness, nutrition AND everyday-living advice: psychology and wellbeing tips, relationships, parenting, food, beauty and fashion, personal growth. "
                  "A news event, incident, security, political or economic story is NEVER בריאות, even when it is told as a personal testimony or a lessons-learned story")
TOPIC_HINT = ("פשע אמיתי = real criminal cases, investigations, trials, cold cases and serial-crime storytelling (not today's crime news items, which stay in פוליטיקה or תרבות as before); "
              "היסטוריה = history episodes about past events, eras, wars and figures told as history (a current-affairs story stays in פוליטיקה); "
              "קומדיה = comedy shows, stand-up, sketch and banter chat shows whose main point is humour")
SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "title": {"type": "STRING"},
        "standfirst": {"type": "STRING"},
        "topic": {"type": "STRING", "enum": TOPICS},
        "topics": {"type": "ARRAY", "items": {"type": "STRING", "enum": TOPICS}},
        "lead": {"type": "STRING"},
        "key_points": {"type": "ARRAY", "items": {"type": "STRING"}},
        "blocks": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {
            "type": {"type": "STRING", "enum": ["h2", "p", "quote", "list"]},
            "text": {"type": "STRING"},
            "ts": {"type": "STRING"},
            "speaker": {"type": "STRING"},
            "items": {"type": "ARRAY", "items": {"type": "STRING"}}},
            "required": ["type", "text", "ts"]}},
    },
    "required": ["title", "standfirst", "topic", "lead", "key_points", "blocks"],
}


_META = {}
_LAST_USAGE = {}


def _dur_from_usage():
    """Video length from Gemini's own token accounting (audio = 32 tokens/s) when the watch page is unreachable."""
    for d in (_LAST_USAGE.get('promptTokensDetails') or []):
        if d.get('modality') == 'AUDIO' and d.get('tokenCount'):
            return round(d['tokenCount'] / 32)
    return None


def _video_meta(vid):
    """(length in seconds, publish date YYYY-MM-DD) from the watch page; None where unavailable."""
    if vid in _META:
        return _META[vid]
    dur = pub = None
    try:
        h = _http(f"https://www.youtube.com/watch?v={vid}")
        m = re.search(r'"lengthSeconds":"(\d+)"', h)
        dur = int(m.group(1)) if m else None
        m = re.search(r'"publishDate":"(\d{4}-\d\d-\d\d)', h)
        pub = m.group(1) if m else None
    except Exception:
        pass
    _META[vid] = (dur, pub)
    return _META[vid]


def _duration(vid):
    return _video_meta(vid)[0]


def _fmt(sec):
    h, r = divmod(int(sec), 3600)
    return f"{h}:{r // 60:02d}:{r % 60:02d}" if h else f"{r // 60}:{r % 60:02d}"


def _norm_ts(ts):
    """m:ss with minutes >= 60 -> h:mm:ss."""
    sec = _ts_sec(ts)
    return _fmt(sec) if sec is not None else ""


def _prompt(title, channel, dur=None, retry=False):
    m = (dur or 0) / 60
    words = min(1800, round(500 + 10 * m)) if dur else 900
    quotes = max(3, min(8, round(m / 12))) if dur else 4
    extra = ""
    if dur:
        extra = (f"\nThe video is EXACTLY {_fmt(dur)} long ({dur} seconds). No timestamp may exceed {_fmt(dur)}. "
                 + ("Use h:mm:ss for any time past 59:59. " if dur >= 3600 else "")
                 + "Only give a timestamp you can actually place in the audio; never space them evenly or guess.")
    if retry:
        extra += "\nYour previous attempt had timestamps beyond the video length or invented evenly-spaced ones. Re-listen and give real ones."
    return f"""You are a news editor turning the attached YouTube video ("{title}", channel "{channel}") into a Hebrew NEWS ARTICLE for a news portal.{extra}
Write like an Israeli news site feature, not like a meeting summary:
- title: a sharp, specific Hebrew headline stating the main claim or story (no clickbait, no question marks unless essential). standfirst: 1-2 sentences under the headline. lead: one 200-char teaser.
- topic: the single best-fitting section from the allowed list. topics: the primary section first (same as topic) plus at most ONE secondary section, and only when the episode substantially covers it (e.g. tech business = טכנולוגיה + כלכלה). The primary section is what the episode is mostly ABOUT (a TV-history conversation is תרבות even if it mentions money).
- key_points: 4-5 short Hebrew sentences ("עיקרי הדברים").
- blocks: the article body, in order. Every block MUST carry its content in "text" (for "list" blocks put the bullets in "items" and leave "text" empty). Use type "h2" for subheadings (a new one every 2-4 paragraphs), "p" for flowing prose paragraphs, "list" (with "items") at most once for a real enumeration, and "quote" for pull quotes.
- About {words} Hebrew words in total across the "p" blocks. Third person, past/present tense news style, attribute claims ("לדבריו", "לטענתו"), keep concrete names, numbers, examples and the logic of the argument. Do not invent facts; do not editorialize. Use a person's name only as it appears in the title, description or transcript: never guess a first name from a surname alone (write just the surname if that is all the source gives).
- Every "p" block has "ts": the timestamp (m:ss or h:mm:ss) where its content is said. Cover the whole video to the end, chronologically.
- Include {quotes} "quote" blocks: the MOST PROVOCATIVE, punchy, quotable statements actually spoken, copied as close to verbatim as you can hear them, each under 25 words, with "speaker" (name + a few words of context, e.g. "אלון אולמן, על מנהיגות") and "ts". Place each quote right after the paragraph it relates to.
Return only JSON matching the schema."""


# Gemini pacing: one big video request at a time, and a gap after each one proportional to the tokens it used, so the
# per-minute token limit is not hit by back-to-back ~300k-token requests (every rejected attempt also shows up as an error in AI Studio).
GEM_TOKENS_PER_SEC = int(os.environ.get("VIDSUM_GEMINI_TPS", "5000"))     # gap seconds = last request tokens / this
GEM_MIN_GAP_S = int(os.environ.get("VIDSUM_GEMINI_MIN_GAP", "20"))
_GEM_LOCK = threading.Lock()
_GEM_NEXT_OK = 0.0


def _gem_wait():
    global _GEM_NEXT_OK
    wait = _GEM_NEXT_OK - time.time()
    if wait > 0:
        time.sleep(min(wait, 180))


def _gem_after(tokens):
    global _GEM_NEXT_OK
    _GEM_NEXT_OK = time.time() + max(GEM_MIN_GAP_S, tokens / GEM_TOKENS_PER_SEC)


def _retry_delay(body_text, attempt):
    m = re.search(r'retryDelay"?\s*:\s*"?(\d+(?:\.\d+)?)s', body_text or "")
    return min(float(m.group(1)) + 2, 120) if m else min(20 * (2 ** attempt), 120)


def _gemini(parts, media_low=True, schema=None, max_out=32768, vid=None):
    key = (secret("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing")
    gc = {"temperature": 0.3, "response_mime_type": "application/json",
          "response_schema": schema or SCHEMA, "maxOutputTokens": max_out}
    if media_low:
        gc["mediaResolution"] = "MEDIA_RESOLUTION_LOW"   # ~100 tok/s of video instead of ~300
    body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": gc}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={key}"
    last = None
    with _GEM_LOCK:
        for attempt in range(4):
            _gem_wait()
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=900) as r:
                    res = json.loads(r.read().decode())
                break
            except urllib.error.HTTPError as e:
                last = e.read().decode()[:700]
                if e.code == 429 and "spending cap" in last:
                    raise BudgetExhausted(last)
                if e.code == 400 and media_low and "mediaResolution" in last:
                    return _gemini(parts, media_low=False, schema=schema, max_out=max_out, vid=vid)
                if e.code in (429, 500, 503) and attempt < 3:
                    d = _retry_delay(last, attempt)
                    why = "rate limit (not the spend cap)" if e.code == 429 else f"HTTP {e.code}"
                    log(f"vidsum gemini {why}, waiting {d:.0f}s: {' '.join(last.split())[:160]}")
                    if vid:
                        _event(vid, "rate_limited", f"Gemini {why}: waiting {d:.0f}s", _load_jobs().get(vid, {}))
                    _GEM_NEXT_OK_set(time.time() + d)
                    continue
                raise RuntimeError(f"gemini {e.code}: {last}")
        cand = res["candidates"][0]
        text = cand["content"]["parts"][0]["text"]
        data = json.loads(text)
        tokens = int((res.get("usageMetadata") or {}).get("totalTokenCount") or 0)
        _um = res.get("usageMetadata") or {}
        _tok_log(GEMINI_MODEL, _um.get("promptTokenCount", 0), max(0, tokens - int(_um.get("promptTokenCount") or 0)))
        global _LAST_USAGE
        _LAST_USAGE = res.get("usageMetadata") or {}
        _gem_after(tokens)
    return data, tokens, cand.get("finishReason")


def _GEM_NEXT_OK_set(t):
    global _GEM_NEXT_OK
    _GEM_NEXT_OK = t


# ------------------------------------------------- LunaRoute (text-only, free) ---
LUNA_URL = "https://gw.lunaroute.com"
LUNA_MODEL = os.environ.get("VIDSUM_LUNA_MODEL", "deepseek-4.1-flash")
SCHEMA_HINT = """{"title": str, "standfirst": str, "topic": one of %s, "topics": [primary, optional secondary: from the same list], "lead": str, "key_points": [str],
 "blocks": [{"type": "h2"|"p"|"quote"|"list", "text": str, "ts": "m:ss or h:mm:ss", "speaker": str (quotes only), "items": [str] (list only)}]}""" % (json.dumps(TOPICS, ensure_ascii=False))
SCHEMA_HINT += "\n" + LIFESTYLE_HINT + "; " + TOPIC_HINT


def _clean_topics(topics, primary):
    """1-3 valid sections, primary first."""
    primary = TOPIC_ALIAS.get(primary, primary)
    out = [primary] if primary in TOPICS else []
    for t in (TOPIC_ALIAS.get(x, x) for x in (topics if isinstance(topics, list) else [])):
        if t in TOPICS and t not in out:
            out.append(t)
    return out[:2] or ["תרבות"]                       # one primary section and at most one secondary


def article_topics(a):
    return _clean_topics(a.get("topics"), a.get("topic") or "תרבות")


def _write_article(a):
    tmp = os.path.join(ART_DIR, a["slug"] + ".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(a, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(ART_DIR, a["slug"] + ".json"))


_NOREEL = {"t": 0.0, "ids": set(), "names": set()}


def no_reels(a):
    """True when the article's source has reels switched off (its content is tied to a moment in time, e.g. daily market commentary):
    no reels are cut for it and stored ones are never shown. Source flag `no_reels`, read at most once a minute."""
    if time.time() - _NOREEL["t"] > 60:
        chs = [c for c in _load_ch()["channels"] if c.get("no_reels")]
        _NOREEL.update(t=time.time(), ids={c["id"] for c in chs}, names={(c.get("name") or "").strip() for c in chs} - {""})
    return bool(_NOREEL["ids"]) and (a.get("source_id") in _NOREEL["ids"] or (a.get("channel") or "").strip() in _NOREEL["names"])


def purge_reels(source_id):
    """Delete the stored reels of every article of one source (a copy goes to vidsum_reels_removed.jsonl). -> number of articles changed"""
    ch = next((c for c in _load_ch()["channels"] if c["id"] == source_id), None)
    name = ((ch or {}).get("name") or "").strip()
    slugs = [a["slug"] for a in _article_index() if a.get("reels") and (a.get("source_id") == source_id or (name and (a.get("channel") or "").strip() == name))]
    n = 0
    for sl in slugs:
        try:
            with LOCK:
                with open(os.path.join(ART_DIR, sl + ".json"), encoding="utf-8") as f:
                    a = json.load(f)
                if not a.get("reels"):
                    continue
                with open(os.path.join(multiuser.DATA_DIR, "vidsum_reels_removed.jsonl"), "a", encoding="utf-8") as f:
                    f.write(json.dumps({"slug": sl, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "reels": a["reels"], "reels_at": a.get("reels_at"),
                                        "reels_audio": a.get("reels_audio")}, ensure_ascii=False) + "\n")
                for k in ("reels", "reels_at", "reels_audio"):
                    a.pop(k, None)
                _write_article(a)
            n += 1
        except Exception as ex:
            log(f"purge reels failed for {sl[:40]}: {str(ex)[:120]}")
    log(f"reels purged for source {source_id}: {n} articles")
    return n


def backfill_topics(limit=12, redo=False, only=None):
    """Existing articles: ask the model (text-only) for ONE primary section (what the episode is mostly about) and at most one
    secondary. redo=True re-judges articles classified under the older rules too (marker topics_v == 3)."""
    done = 0
    for a in _articles():
        if done >= limit:
            break
        if not a.get("blocks") or (a.get("topics_v") == 4 if redo else a.get("topics")):
            continue
        if only and only not in article_topics(a):          # re-judge just the articles currently filed under one section
            continue
        txt = a["title"] + "\n" + (a.get("standfirst") or "") + "\n" + "\n".join(a.get("key_points") or []) + "\n" + \
            " ".join(b.get("text", "") for b in a["blocks"] if b.get("type") == "p")[:1200]
        prompt = ("Choose the news sections for this Hebrew podcast article. Allowed sections: " + json.dumps(TOPICS, ensure_ascii=False) + " (" + LIFESTYLE_HINT + "; " + TOPIC_HINT + ")"
                  + ". primary = the section the episode is mostly ABOUT (judge the subject, not the vocabulary: a conversation about a TV "
                  "show's history is תרבות even if it mentions money; stock-market analysis is כלכלה). secondary = ONE other section only if the "
                  'episode substantially covers it, otherwise null. Reply with only JSON: {"primary": "..", "secondary": ".." or null}\n\n' + txt[:3500])
        try:
            with tok_ctx("topics", a.get("vid")):
                d, _, _ = _luna(prompt, max_tokens=300)
            prim = d.get("primary") if d.get("primary") in TOPICS else (a.get("topic") or "תרבות")
            sec = d.get("secondary") if d.get("secondary") in TOPICS and d.get("secondary") != prim else None
            a["topic"], a["topics"], a["topics_v"] = prim, [prim] + ([sec] if sec else []), 4
            _write_article(a)
            log(f"vidsum topics {a['slug']} -> {a['topics']}")
            done += 1
        except Exception as e:
            log(f"vidsum topics failed {a.get('slug')}: {str(e)[:160]}")
    return done


LUNA_HTTP = _WriteGate(int(os.environ.get("LUNA_HTTP", "4")))      # every LunaRoute call in the process (org limit: 4 active + 8 background). Article writing is served first; with 3 writers one slot stays for translation, reels and headlines


def _http_rank(task):
    """Article writing and the pilot's names calls first, in turn, then profile-page quotes, then everything else.
    (Behind translation and reels, a names call waited minutes for a slot, and profile quotes stayed in English.)"""
    return 0 if task in ("article", "people") else 1 if task == "people-quote-tr" else 2


def _http_limits(task):
    """(seconds, attempts) for one model call. A stuck creator-page call is dropped sooner: the pilot retries it on a later run."""
    return (600, 2) if (task or "").startswith("people") else (1800, 4)


def _luna(prompt, max_tokens=24000):
    key = (secret("LUNAROUTE_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("LUNAROUTE_API_KEY missing")
    body = {"model": LUNA_MODEL, "max_tokens": max_tokens, "messages": [{"role": "user", "content": prompt}]}
    last = None
    timeout, tries = _http_limits((getattr(_TOK, "c", None) or {}).get("task"))
    for attempt in range(tries):
        req = urllib.request.Request(LUNA_URL + "/v1/messages", data=json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + key, "anthropic-version": "2023-06-01",
                                              "content-type": "application/json"})
        try:
            c, asked = getattr(_TOK, "c", None) or {}, time.time()
            with LUNA_HTTP.slot(_http_rank(c.get("task"))):
                if (c.get("task") or "").startswith("people"):
                    log(f"{c['task']} {c.get('vid')}: got a model slot after {int(time.time() - asked)}s")
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    res = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = e.read().decode()[:400]
            if e.code in (429, 500, 502, 503, 529) and attempt < tries - 1:
                time.sleep(15 * (attempt + 1) + random.random() * 10)
                continue
            raise RuntimeError(f"luna {e.code}: {last}")
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:      # LunaRoute queues instead of failing: a slow call is not a failed one, ask again
            last = str(e)[:200]
            if attempt < tries - 1:
                log(f"vidsum luna slow/unreachable (attempt {attempt + 1}): {last}")
                time.sleep(20)
                continue
            raise RuntimeError("luna unreachable: " + last)
        text = "".join(c.get("text", "") for c in res.get("content", []) if c.get("type") == "text")
        i, j = text.find("{"), text.rfind("}")
        usage = res.get("usage") or {}
        _tok_log(LUNA_MODEL, usage.get("input_tokens", 0), usage.get("output_tokens", 0))
        try:
            if i < 0 or j < i:
                raise ValueError(f"no JSON in reply (stop={res.get('stop_reason')}, blocks={[c.get('type') for c in res.get('content', [])]}, out_tokens={usage.get('output_tokens')}, max={max_tokens}): " + text[:120])
            return (json.loads(text[i:j + 1]), int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0)),
                    res.get("stop_reason"))
        except ValueError as e:                      # malformed JSON (often an unescaped quote in Hebrew): ask again
            last = str(e)[:200]
            if res.get("stop_reason") == "max_tokens":          # the model's reasoning ate the whole budget (blocks thinking + empty text): ask again with a bigger one
                body["max_tokens"] = min(64000, int(body["max_tokens"] * 1.7))
            log(f"vidsum luna bad JSON (attempt {attempt + 1}): {last}")
    raise RuntimeError("luna kept returning invalid JSON: " + str(last))


WRITER_RULES = (
    "STRICT FACTUAL RULES: (1) Never fill a gap with a plausible guess. A name, role, employer, number, date, month, grade or title that the transcript or the video description does not state must not appear; if the speaker is unclear, say it is unclear or leave it out. "
    "(2) Reported speech stays reported: never turn it into a first-person quote. A quote block holds only words the speaker actually said, and its ts must be a real timestamp from the transcript. "
    "(3) Never copy a transcript timestamp or a time like 35:11 into the running text. "
    "(4) Use one spelling per name through the whole article and keep a person's gender consistent. Transcribe a title, show or brand name as the speaker means it, never literally letter by letter. "
    "(6) Never add a title, role, profession or affiliation (e.g. professor, minister, CEO, reporter for X) unless the transcript or description states it. When two spellings of a name compete, use the one the speaker says most often. "
    "(7) For a non-Hebrew source write natural, idiomatic Hebrew, never a literal word-for-word translation: use the established Hebrew term for the concept (e.g. barnebolig = דיור לילדים). Never transliterate a pun or wordplay; explain it in a few words. "
    "(8) A quote block must be a complete, grammatical sentence that reads cleanly; skip any fragment, garbled or half-heard line. "
    "(9) Claim only what the transcript supports: add no year, name, number or comparison from your own knowledge (for example 'in 2020', a person's surname the speaker never says), and when the speaker is unsure or approximate (maybe, about, I think) say so in the text instead of stating it as fact. "
    "(10) Never write a spaced hyphen ( - ) as a dash; compound names take an unspaced hyphen (סקסוניה-אנהלט), otherwise restructure the sentence. "
    "(5) The headline makes ONE specific point (at most 100 characters); never a list of topics, even for a banter, compilation or entertainment show. "
)


def _glossary(channel, title="", transcript=""):
    """Canonical name spellings -> prompt text or ''. vidsum_glossary.json: {substring of channel/title: [lines]} plus a shared "_global" section
    {regex found in the transcript/title: line} applied to every article of every show."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "vidsum_glossary.json"), encoding="utf-8") as f:
            g = json.load(f)
    except Exception:
        return ""
    hay = ((channel or "") + " " + (title or "")).lower()
    lines = [l for k, v in g.items() if k != "_global" and k.lower() in hay for l in v]
    th = (title or "") + " " + (transcript or "")
    for rx, line in (g.get("_global") or {}).items():
        try:
            if re.search(rx, th, re.I) and line not in lines:
                lines.append(line)
        except re.error:
            pass
    return ("Known names (use exactly these spellings): " + "; ".join(lines) + ".\n") if lines else ""


def _text_prompt(title, channel, dur, transcript, retry=False):
    p = _prompt(title, channel, dur, retry).replace("the attached YouTube video", "the video whose transcript is below")
    p = p.replace("Return only JSON matching the schema.", "")
    return (p + "\nThe transcript is auto-generated Hebrew speech recognition and contains word errors: infer the intended words "
            "from context and fix obvious mistakes (names, numbers), never copy garbled text.\n" + WRITER_RULES + _glossary(channel, title, transcript) +
            "Return ONLY one valid JSON object, no markdown. Never use the ASCII double-quote character inside a string value (use ״ or single quotes instead), so the JSON stays valid. Shape:\n" + SCHEMA_HINT +
            "\n\nTRANSCRIPT (each line starts with its timestamp in brackets):\n" + transcript)


def _hebrew_share(text):
    letters = [c for c in (text or "") if c.isalpha()]
    return sum(1 for c in letters if "\u0590" <= c <= "\u05ff") / len(letters) if letters else 1.0


def _text_prompt_en(title, channel, dur, transcript, retry=False):
    """The same news-article brief, written in ENGLISH straight from a non-Hebrew transcript (never translated back from Hebrew)."""
    p = _prompt(title, channel, dur, retry).replace("the attached YouTube video", "the video whose transcript is below")
    for a, b in (("into a Hebrew NEWS ARTICLE", "into an English NEWS ARTICLE"), ("Write like an Israeli news site feature", "Write like a quality English-language news feature"),
                 ("a sharp, specific Hebrew headline", "a sharp, specific English headline"),
                 ('4-5 short Hebrew sentences ("עיקרי הדברים")', "4-5 short English sentences (the key points)"), ("Hebrew words in total", "English words in total"),
                 ('("לדבריו", "לטענתו")', '("he said", "according to her", "he claimed")'), ('"אלון אולמן, על מנהיגות"', '"Alon Ullman, on leadership"'),
                 ("Return only JSON matching the schema.", "")):
        p = p.replace(a, b)
    return (p + "\nWrite everything in English (names in their original English spelling). The topic and topics values must be copied EXACTLY, in Hebrew, from the allowed section list. "
            "The transcript is automatic speech recognition and contains word errors: infer the intended words from context and fix obvious mistakes "
            "(names, numbers), never copy garbled text.\n" + WRITER_RULES + _glossary(channel, title, transcript) +
            "\nReturn ONLY one valid JSON object, no markdown. Never use the ASCII double-quote character inside a string value (use single quotes instead), so the JSON stays valid. Shape:\n" + SCHEMA_HINT
            + "\n\nTRANSCRIPT (each line starts with its timestamp in brackets):\n" + transcript)


def _oembed(vid):
    try:
        with urllib.request.urlopen("https://www.youtube.com/oembed?format=json&url=" +
                                    urllib.parse.quote(f"https://www.youtube.com/watch?v={vid}", safe=""),
                                    timeout=20) as r:
            o = json.loads(r.read().decode())
        return o.get("title") or "", o.get("author_name") or ""
    except Exception:
        return "", ""


def _norm_title(t):
    return re.sub(r"[\W_]+", " ", (t or "").lower()).strip()


def find_duplicate(title, vid, source_id=None, channel=None, pub=None):
    """The same episode re-uploaded under a new video id (the channel replaced a video): an article for a DIFFERENT vid with the
    same original title, from the same source / channel, released within 3 days. -> that article or None."""
    nt = _norm_title(title)
    if len(nt) < 8:
        return None
    for a in _article_index():
        if a.get("vid") == vid or _norm_title(a.get("src_title")) != nt:
            continue
        if not ((source_id and a.get("source_id") == source_id) or (channel and (a.get("channel") or "").strip() == channel.strip())):
            continue
        if pub and _rel(a)[:10]:
            try:
                d1 = datetime.date.fromisoformat(str(pub)[:10])
                d2 = datetime.date.fromisoformat(_rel(a)[:10])
                if abs((d1 - d2).days) > 3:
                    continue
            except ValueError:
                pass
        return a
    return None


def _mark_duplicate(vid, art):
    """Close a job whose episode already has an article (re-upload): no more retries, the log says why."""
    _set_job(vid, status="done", slug=art["slug"], title=art.get("src_title") or art["title"], channel=art.get("channel") or "",
             detail=f"duplicate of an existing article ({art['vid']}): same episode re-uploaded", error="")


def _captions_fallback(vid):
    """Best-effort transcript via yt-dlp (often blocked from datacenter IPs)."""
    import subprocess, sys, tempfile, glob
    with tempfile.TemporaryDirectory() as tmp:
        px = (os.environ.get("YT_PROXY") or "").strip()
        subprocess.run([sys.executable, "-m", "yt_dlp", "--skip-download", "--write-auto-subs", "--write-subs",
                        "--sub-langs", "he,en.*,iw", "--sub-format", "vtt", "--no-warnings"] + (["--proxy", px] if px else []) +
                       ["-o", os.path.join(tmp, "s"), f"https://www.youtube.com/watch?v={vid}"],
                       capture_output=True, timeout=120)
        files = glob.glob(os.path.join(tmp, "*.vtt"))
        if not files:
            raise RuntimeError("no captions available")
        raw = open(files[0], encoding="utf-8", errors="ignore").read()
    lines, last = [], ""
    ts = ""
    for ln in raw.splitlines():
        m = re.match(r"(\d\d):(\d\d):(\d\d)\.\d+ -->", ln)
        if m:
            h, mi, s = int(m[1]), int(m[2]), int(m[3])
            ts = f"{h}:{mi:02d}:{s:02d}" if h else f"{mi}:{s:02d}"
            continue
        ln = re.sub(r"<[^>]+>", "", ln).strip()
        if ln and ln != last and not ln.startswith(("WEBVTT", "Kind:", "Language:")):
            lines.append(f"[{ts}] {ln}")
            last = ln
    return "\n".join(lines)[:900000]


def _all_ts(data):
    return [b.get("ts") for b in data.get("blocks", []) if b.get("type") in ("p", "quote")]


def _ts_ok(data, dur):
    ps = [b for b in data.get("blocks", []) if b.get("type") == "p"]
    secs = [t for t in (_ts_sec(x) for x in _all_ts(data)) if t is not None]
    if not secs or len(secs) < 0.8 * len([b for b in data.get("blocks", []) if b.get("type") in ("p", "quote")]):
        return False                                   # most blocks must carry a usable timestamp
    if dur:
        if max(secs) > dur * 1.02 + 10:
            return False                               # beyond the end of the video
        if max(secs) < dur * 0.8:
            return False                               # did not cover the whole video
    return True


def summarize(vid):
    url = f"https://www.youtube.com/watch?v={vid}"
    title, channel = _oembed(vid)
    dur, published = _video_meta(vid)
    method = None
    data = tokens = fin = None
    for retry in (False, True):
        prompt = _prompt(title, channel, dur, retry)
        try:
            data, tokens, fin = _gemini([{"file_data": {"file_uri": url}}, {"text": prompt}], vid=vid)
            method = "gemini-video"
        except BudgetExhausted:
            raise
        except Exception as e:
            log(f"vidsum {vid} video path failed ({str(e)[:200]}); trying captions")
            try:
                tr = _captions_fallback(vid)
            except Exception as e2:
                raise RuntimeError(f"Gemini could not read the video ({str(e)[:230]}); captions: {str(e2)[:60]}")
            data, tokens, fin = _gemini([{"text": prompt + "\n\nTranscript with timestamps:\n" + tr}])
            method = "gemini-captions"
        if not dur:
            dur = _dur_from_usage()
            if dur:
                log(f"vidsum {vid} duration from tokens: {dur}s")
        if _ts_ok(data, dur):
            break
        log(f"vidsum {vid} bad timestamps (dur={dur}); {'retrying' if not retry else 'clamping'}")
    return _finalize(data, dur, {"channel": channel, "src_title": title, "tokens": tokens, "method": method,
                                 "finish": fin, "published": published})


def _good_quote(q):
    """reject garbled / non-sentence pull quotes: too short, no real words, repeated words, stray latin mix, no ending."""
    w = (q or "").split()
    if len(w) < 4 or len(w) > 40:
        return False
    if len(set(x.strip('.,!?:;"״\'').lower() for x in w)) < 0.6 * len(w):
        return False
    letters = [c for c in q if c.isalpha()]
    if not letters:
        return False
    he = sum(1 for c in letters if "\u0590" <= c <= "\u05ff") / len(letters)
    if he < 0.5:
        return False
    return True


def _finalize(data, dur, extra):
    blocks = []
    for b in data.get("blocks", []):
        t = b.get("type")
        if t in ("p", "quote") and not (b.get("text") or "").strip() and b.get("items"):
            b = {**b, "text": " ".join(str(i) for i in b["items"])}      # model put prose in items
        if t == "list" and b.get("items"):
            blocks.append({"type": "list", "items": [str(i) for i in b["items"]]})
        elif t in ("h2", "p", "quote") and (b.get("text") or "").strip():
            ts = b.get("ts") or ""
            sec = _ts_sec(ts)
            ts = "" if (sec is None or (dur and sec > dur + 5)) else _norm_ts(ts)
            nb = {"type": t, "text": b["text"].strip(), "ts": ts}
            if t == "quote" and not _good_quote(nb["text"]):
                continue
            if t == "quote":
                nb["speaker"] = (b.get("speaker") or "").strip()
            blocks.append(nb)
    if sum(1 for b in blocks if b["type"] == "p") < 3:
        raise RuntimeError(f"empty article: blocks={[(b.get('type'), len(b.get('text') or '')) for b in data.get('blocks', [])][:12]} keys={list(data)}")
    return {"title": data["title"].strip(), "standfirst": data.get("standfirst", "").strip(), "blocks": blocks,
            "key_points": [k.strip() for k in data.get("key_points", []) if k.strip()][:6],
            "topic": data.get("topic") if data.get("topic") in TOPICS else "תרבות",
            "topics": _clean_topics(data.get("topics"), data.get("topic")),
            "lead": (data.get("lead") or data.get("standfirst") or "").strip(),
            "duration": dur, **extra}


_VHE = {}


def _validated_he(art, vid):
    """validation of the HEBREW text (the translation of an English-first article, or a direct Hebrew write): stray scripts, dashes, long title. Never raises."""
    try:
        import vidsum_validate
        return vidsum_validate.validate_hebrew(art, vid)
    except Exception as e:
        log(f"vidsum validate-he {vid} failed: {str(e)[:160]}")
        return art


def _validated(art, tr, vid):
    """the validation pass (vidsum_validate): dashes, timestamp order, stray scripts, numbers and headline/body consistency. Never raises."""
    try:
        import vidsum_validate
        return vidsum_validate.validate_article(art, tr.get("transcript") or "", vid, tr.get("description") or "")
    except Exception as e:
        log(f"vidsum validate {vid} failed: {str(e)[:160]}")
        return art


def _release_from_feeds(vid, source_id=None):
    """Real release moment (UTC ISO) of a video from the public RSS feed of its source / its channel."""
    import datetime as _dt
    feeds = []
    if source_id and not source_id.startswith("pending-"):
        feeds.append(source_id)
    try:
        with urllib.request.urlopen("https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
                f"https://www.youtube.com/watch?v={vid}", safe=""), timeout=20) as r:
            au = (json.loads(r.read().decode()).get("author_url") or "")
        if au:
            cid, _n = resolve_channel(au)
            if cid not in feeds:
                feeds.append(cid)
    except Exception:
        pass
    for fid in feeds:
        try:
            x = _http(_feed_url(fid))
        except Exception:
            continue
        m = re.search(r"<yt:videoId>" + re.escape(vid) + r"</yt:videoId>.*?<published>([^<]+)</published>", x, re.S)
        if m:
            try:
                dt = _dt.datetime.fromisoformat(m.group(1).replace("Z", "+00:00")).astimezone(_dt.timezone.utc)
                return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                pass
    return None


def _save_article(vid, d):
    if not d.get("published_at"):
        try:
            pa = _release_from_feeds(vid, _load_jobs().get(vid, {}).get("source"))
            if pa:
                d = {**d, "published_at": pa, "published": pa[:10]}
        except Exception as e:
            log(f"vidsum {vid} release lookup failed: {str(e)[:100]}")
    slug = _unique_slug(d["title"], vid)
    src_id = _load_jobs().get(vid, {}).get("source")
    if src_id:
        d = {**d, "source_id": src_id}
    owner_id = _load_jobs().get(vid, {}).get("owner")
    if owner_id:
        d = {**d, "submitted_by": owner_id}
    art = {"slug": slug, "vid": vid, "url": f"https://www.youtube.com/watch?v={vid}",
           "created": time.strftime("%Y-%m-%d %H:%M:%S"), **d}
    os.makedirs(ART_DIR, exist_ok=True)
    tmp = os.path.join(ART_DIR, slug + ".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(art, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(ART_DIR, slug + ".json"))
    if src_id:
        with LOCK:
            dch = _load_ch()
            sc = next((x for x in dch["channels"] if x["id"] == src_id), None)
            if sc and sc.pop("vertical_auto", False):                  # a source added without a section takes the one its first article got
                sc["vertical"] = art.get("topic") if art.get("topic") in TOPICS else sc.get("vertical")
                _save_ch(dch)
    _set_job(vid, status="done", slug=slug, title=d["title"], error="",
             detail=f"{d.get('method', '')} · {d.get('tokens', 0):,} tokens", channel=d.get("channel") or "")
    log(f"vidsum {vid} DONE slug={slug} tokens={d.get('tokens')} via {d.get('method')}")


def _run(vid):
    with tok_ctx("article-gemini", vid, _job_owner(vid)):
        return _run_inner(vid)


def _run_inner(vid):
    """Gemini path: Google reads the YouTube URL itself (costs tokens)."""
    with WORKER:
        _set_job(vid, status="running", started=time.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            _save_article(vid, summarize(vid))
        except Exception as e:
            log(f"vidsum {vid} FAILED: {str(e)[:400]}")
            _set_job(vid, status="failed", error=str(e)[:300])


# ------------------------------------------------ automatic Gemini fallback ---
FALLBACK_AFTER_MIN = int(os.environ.get("VIDSUM_FALLBACK_AFTER_MIN", "180"))   # captions still missing after this long
FALLBACK_DAILY_CAP = int(os.environ.get("VIDSUM_GEMINI_DAILY_CAP", "10"))     # hard daily ceiling on Gemini fallbacks


def _gemini_today():
    today = time.strftime("%Y-%m-%d")
    return sum(1 for j in _load_jobs().values() if j.get("fallback") and (j.get("fallback_at") or "").startswith(today))


def fallback_sweep():
    """LunaRoute stays the default. A video falls back to Gemini only when its captions never arrive: YouTube has blocked the
    relay for FALLBACK_AFTER_MIN minutes, or the video has no captions at all. Capped per day so spend stays bounded."""
    jobs = _load_jobs()
    now = time.time()
    cands = []
    for vid, j in jobs.items():
        if j.get("fallback") or j.get("engine", "luna") != "luna":
            continue
        st = j.get("status")
        if st == "no_captions":
            try:
                age0 = (now - calendar.timegm(time.strptime(j.get("submitted", ""), "%Y-%m-%d %H:%M:%S"))) / 60
            except ValueError:
                age0 = 0
            if int(j.get("attempts", 0)) >= 1 and age0 >= FALLBACK_AFTER_MIN:      # free path already retried and still nothing
                cands.append((j.get("updated") or "", vid, "no captions after automatic retries"))
        elif st == "needs_transcript":
            try:      # job timestamps are server time (UTC)
                age = (now - calendar.timegm(time.strptime(j.get("submitted", ""), "%Y-%m-%d %H:%M:%S"))) / 60
            except ValueError:
                continue
            if age >= FALLBACK_AFTER_MIN:
                cands.append((j.get("submitted") or "", vid, f"captions still blocked after {int(age)} min"))
    for _t, vid, why in sorted(cands):
        if _gemini_today() >= FALLBACK_DAILY_CAP:
            log(f"vidsum fallback: daily Gemini cap ({FALLBACK_DAILY_CAP}) reached, {len(cands)} waiting")
            break
        with LOCK:
            jobs = _load_jobs()
            j = jobs.get(vid) or {}
            if j.get("fallback"):
                continue
            j.update({"engine": "gemini", "status": "queued", "fallback": True, "error": "",
                      "fallback_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            jobs[vid] = j
            _save_jobs(jobs)
        _event(vid, "queued", f"fallback to Gemini: {why}", j)
        threading.Thread(target=_run, args=(vid,), daemon=True).start()


RETRY_FIRST_MIN = 10          # first automatic retry 10 min after a failure, then doubling
RETRY_MAX_MIN = 360           # ...but never wait longer than 6 hours: failed videos are always being tried again


def retry_sweep():
    """Rule: a failed attempt is never final. Every failed / no-captions job goes back to the free path (LunaRoute) after a
    growing delay (20 min, 40, 80 ... up to 6 h) and keeps being retried for as long as it stays failed."""
    now = time.time()
    due = []
    for vid, j in _load_jobs().items():
        if j.get("status") not in ("failed", "no_captions"):
            continue
        try:
            failed_at = calendar.timegm(time.strptime(j.get("updated", ""), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            continue
        delay = min(RETRY_MAX_MIN, RETRY_FIRST_MIN * (2 ** int(j.get("attempts", 0)))) * 60
        if now - failed_at >= delay:
            due.append((failed_at, vid))
    for _t, vid in sorted(due)[:40]:
        j0 = _load_jobs().get(vid) or {}
        if j0.get("status") not in ("failed", "no_captions"):
            continue
        have = _find_by_vid(vid)
        if have:                                                # an article already exists (made by another path): the job is done, stop retrying
            _set_job(vid, status="done", slug=have["slug"], error="")
            continue
        ttl, ch_name = j0.get("title") or "", j0.get("channel") or ""
        if not ttl and j0.get("kind") != "rss":
            ttl, au = _oembed(vid)                              # a deleted video has no title: nothing to compare, retry as usual
            ch_name = ch_name or au
        dup = find_duplicate(ttl, vid, j0.get("source"), ch_name) if ttl else None
        if dup:                                                 # the channel replaced this video with a new upload of the same episode
            _mark_duplicate(vid, dup)
            continue
        with LOCK:
            jobs = _load_jobs()
            j = jobs.get(vid) or {}
            if j.get("status") not in ("failed", "no_captions"):
                continue
            n = int(j.get("attempts", 0)) + 1
            has_tr = os.path.exists(os.path.join(TR_DIR, vid + ".json"))
            j.update({"attempts": n, "engine": "luna", "error": "", "status": "queued" if has_tr else "needs_transcript"})
            jobs[vid] = j
            _save_jobs(jobs)
        nxt = min(RETRY_MAX_MIN, RETRY_FIRST_MIN * (2 ** n))
        _event(vid, "queued", f"automatic retry #{n} (if it fails again, next try in {nxt} min)", j)
        if has_tr:
            threading.Thread(target=_run_luna, args=(vid,), daemon=True).start()


def _fallback_loop():
    time.sleep(120)
    while True:
        try:
            retry_sweep()
        except Exception as e:
            log(f"vidsum retry sweep error: {str(e)[:200]}")
        try:
            fallback_sweep()
        except Exception as e:
            log(f"vidsum fallback sweep error: {str(e)[:200]}")
        time.sleep(600)


# ----------------------------------------------- transcript relay (free path) ---
TR_DIR = os.path.join(multiuser.DATA_DIR, "vidsum_transcripts")
MAX_WAITING = 800


def _job_owner(vid):
    """who a job is billed to: the user who submitted it, else the owner of its source (None = Pawed / admin)"""
    j = _load_jobs().get(vid, {})
    if j.get("owner"):
        return j["owner"]
    src = j.get("source")
    if src:
        return next((c.get("owner_id") for c in _load_ch()["channels"] if c["id"] == src), None)
    return None


_IN_LINE, _LINE_LOCK = set(), threading.Lock()


def _run_luna(vid):
    with tok_ctx("article", vid, _job_owner(vid)):
        return _run_luna_inner(vid)


GEMINI_TEXT_DAILY_CAP = int(os.environ.get("VIDSUM_GEMINI_TEXT_DAILY_CAP", "30"))   # LunaRoute-outage fallbacks per day (text only, cheap)


def _provider_down(e):
    """LunaRoute itself is unavailable (5xx / rate limit after its own retries, or the connection failed): not a problem with the article"""
    return bool(re.match(r"luna (429|5\d\d)", str(e))) or isinstance(e, (urllib.error.URLError, TimeoutError, ConnectionError))


def _gemini_text_today():
    today = time.strftime("%Y-%m-%d")
    return sum(1 for j in _load_jobs().values() if (j.get("gemini_text") or "").startswith(today))


def _write_text(vid, prompt):
    """LunaRoute first; if the provider is down, Gemini writes the same article from the same transcript (capped per day).
    -> (data, tokens, finish, method_override)"""
    try:
        d, t, f = _luna(prompt)
        return d, t, f, None
    except Exception as e:
        if not _provider_down(e) or not (secret("GEMINI_API_KEY") or "").strip():
            raise
        if _gemini_text_today() >= GEMINI_TEXT_DAILY_CAP:
            log(f"vidsum {vid}: LunaRoute down but the Gemini text cap ({GEMINI_TEXT_DAILY_CAP}/day) is used up")
            raise
        log(f"vidsum {vid}: LunaRoute unavailable ({str(e)[:80]}), writing with Gemini text instead")
        _set_job(vid, gemini_text=time.strftime("%Y-%m-%d %H:%M:%S"))
        _event(vid, "fallback", "LunaRoute unavailable: Gemini writes the article", _load_jobs().get(vid, {}))
        d, t, f = _gemini([{"text": prompt}], media_low=False, vid=vid)
        return d, t, f, "gemini-text"


def _run_luna_inner(vid):
    """LunaRoute path: the Mac relay supplied captions; DeepSeek writes the article."""
    with _LINE_LOCK:                                    # a parked and refilled episode may still have its first thread in line
        if vid in _IN_LINE:
            return
        _IN_LINE.add(vid)
    with LUNA_WORKER.slot(_write_rank(vid)):
        with _LINE_LOCK:
            _IN_LINE.discard(vid)
        if (_load_jobs().get(vid) or {}).get("status") == "parked":
            return
        _set_job(vid, status="running", started=time.strftime("%Y-%m-%d %H:%M:%S"))
        try:
            with open(os.path.join(TR_DIR, vid + ".json"), encoding="utf-8") as f:
                tr = json.load(f)
            dur, pub = tr.get("duration"), tr.get("published")
            title, channel = tr.get("title", ""), tr.get("channel", "")
            job = _load_jobs().get(vid, {})
            rss_extra = ({"kind": "rss", "url": job.get("page") or job.get("audio"), "audio": job.get("audio"), "image": job.get("image") or ""}
                         if job.get("kind") == "rss" else {})
            foreign = _hebrew_share((tr.get("transcript") or "")[:30000]) < 0.3        # an English (or other non-Hebrew) episode
            if foreign:
                try:                                            # write it in English first, then translate THAT to Hebrew: the English never goes through Hebrew
                    import vidsum_translate
                    edata = None
                    for retry in (False, True):
                        prompt = _text_prompt_en(title, channel, dur, tr["transcript"], retry)
                        if tr.get("description"):
                            prompt += "\n\nVIDEO DESCRIPTION (use for names and context):\n" + tr["description"][:2500]
                        edata, tokens, fin, used = _write_text(vid, prompt)
                        if _ts_ok(edata, dur):
                            break
                        log(f"vidsum {vid} luna bad timestamps (dur={dur}); {'retrying' if not retry else 'accepting'}")
                    en_art = _finalize(edata, dur, {"channel": channel, "src_title": title, "tokens": tokens,
                                                    "method": (used or ("luna-gemini-audio" if tr.get("source") == "gemini-audio" else "luna-whisper" if rss_extra else "luna-captions")) + "+en-first",
                                                    "finish": fin, "published": pub, "published_at": tr.get("published_at"), **rss_extra})
                    en_art = _validated(en_art, tr, vid)
                    he = vidsum_translate.to_hebrew(en_art)
                    art = _validated_he(dict(en_art, **he), vid)
                    art["en"] = {"title": en_art["title"], "standfirst": en_art["standfirst"], "lead": en_art["lead"], "key_points": en_art["key_points"],
                                 "blocks": en_art["blocks"], "original": True, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "model": LUNA_MODEL}
                    _save_article(vid, art)
                    return
                except Exception as e:
                    log(f"vidsum {vid} English-first failed ({str(e)[:200]}), writing the Hebrew article directly")
            data = fin = None
            for retry in (False, True):
                prompt = _text_prompt(title, channel, dur, tr["transcript"], retry)
                if tr.get("description"):
                    prompt += "\n\nVIDEO DESCRIPTION (use for names and context):\n" + tr["description"][:2500]
                data, tokens, fin, used = _write_text(vid, prompt)
                if _ts_ok(data, dur):
                    break
                log(f"vidsum {vid} luna bad timestamps (dur={dur}); {'retrying' if not retry else 'accepting'}")
            _save_article(vid, _validated_he(_validated(_finalize(data, dur, {"channel": channel, "src_title": title, "tokens": tokens,
                                                     "method": used or ("luna-gemini-audio" if tr.get("source") == "gemini-audio" else "luna-whisper" if rss_extra else "luna-captions"), "finish": fin, "published": pub,
                                                     "published_at": tr.get("published_at"), **rss_extra}), tr, vid), vid))
        except Exception as e:
            log(f"vidsum {vid} luna FAILED: {str(e)[:400]}")
            _set_job(vid, status="failed", error=str(e)[:300])


DEFAULT_ENGINE = "luna"      # free path first (Mac relay fetches captions, LunaRoute writes); Gemini only as a fallback


def submit(url, admin, engine=DEFAULT_ENGINE, source=None, owner=None):
    """-> (http_code, payload). engine "luna": wait for the Mac relay's transcript; "gemini": immediate (costs tokens)."""
    vid = yt_id(url)
    if not vid:
        return 400, {"ok": False, "error": "not a YouTube link"}
    ex = _find_by_vid(vid)
    if ex:
        return 200, {"ok": True, "id": vid, "status": "done", "slug": ex["slug"], "existing": True}
    with LOCK:
        jobs = _load_jobs()
        cur = jobs.get(vid)
        if cur and cur.get("status") == "parked" and source:           # a watcher seeing it again; a person asking by hand revives it
            return 200, {"ok": True, "id": vid, "status": "parked", "existing": True}
        if cur and cur.get("status") in ("queued", "running", "needs_transcript") and not (
                engine == "gemini" and cur.get("status") == "needs_transcript"):
            if not source and not cur.get("priority"):          # asked for by hand while it waits: move it to the front
                cur["priority"] = time.strftime("%Y-%m-%d %H:%M:%S")
                _save_jobs(jobs)
            return 200, {"ok": True, "id": vid, "status": cur["status"]}
        active = sum(1 for j in jobs.values() if j.get("status") in ("queued", "running") and (admin or not j.get("source")))   # a visitor's limit counts hand-added episodes only: the watched-source backlog (RSS intake) must not lock them out with "busy"
        waiting = sum(1 for j in jobs.values() if j.get("status") == "needs_transcript")
        if (active >= MAX_ACTIVE and not admin) or waiting >= MAX_WAITING:
            return 429, {"ok": False, "error": "busy, try again in a few minutes"}
        if not admin:
            today = time.strftime("%Y-%m-%d")
            n = sum(1 for j in jobs.values() if j.get("public") and (j.get("submitted") or "").startswith(today))
            if n >= PUBLIC_DAILY_CAP:
                return 429, {"ok": False, "error": "daily limit reached"}
            if owner and sum(1 for j in jobs.values() if j.get("owner") == owner and (j.get("submitted") or "").startswith(today)) >= USER_DAILY_VIDEOS:
                return 429, {"ok": False, "error": f"you can add up to {USER_DAILY_VIDEOS} episodes a day"}
        status = "needs_transcript" if engine == "luna" else "queued"
        jobs[vid] = {"status": status, "engine": engine, "public": not admin, "source": source or (cur or {}).get("source"),
                     "submitted": time.strftime("%Y-%m-%d %H:%M:%S")}
        if not jobs[vid]["source"]:                 # a single episode someone asked for: front of the queue
            jobs[vid]["priority"] = jobs[vid]["submitted"]
        if owner:                                   # a standalone episode someone added by hand (not from a watched source)
            jobs[vid].update(owner=owner, standalone=not jobs[vid]["source"])
        _save_jobs(jobs)
    if engine != "luna":
        threading.Thread(target=_run, args=(vid,), daemon=True).start()
    return 202, {"ok": True, "id": vid, "status": status}


def relay_discovered(req):
    """The Mac relay scanned a source's feed (YouTube answers it, not Render): apply the same rules the server watcher uses.
    Decisions are taken under the lock; submit() (which takes the same lock) is called AFTER releasing it."""
    sid = str(req.get("source_id") or "")
    today = time.strftime("%Y-%m-%d")
    out = {"submitted": 0, "skipped": 0, "deferred": 0}
    to_submit = []
    with LOCK:
        d = _load_ch()
        ch = next((c for c in d["channels"] if c["id"] == sid), None)
        if not ch:
            return out
        seen = set(ch.setdefault("seen", []))
        used = _used_today(d, today)
        owner_used = _used_today(d, today, ch.get("owner_id")) if ch.get("owner_id") else 0
        added = (ch.get("added") or "")[:19]
        # a new subscription takes the newest episode (from the last 30 days) right away instead of waiting for the next one
        latest_set = set()                                   # the newest N episodes (N = take_latest, default 3 for a new source)
        if ch.get("take_latest"):
            cut = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 7 * 86400))   # nothing older than 7 days, however few that leaves
            fresh = [i for i in req.get("items") or [] if re.fullmatch(r"[\w-]{11}", str(i.get("vid") or "")) and str(i.get("vid")) not in seen
                     and (i.get("duration") or 999) >= 150 and (i.get("published") or "").replace("T", " ").replace("Z", "")[:19] >= cut]
            fresh.sort(key=lambda i: i.get("published", ""), reverse=True)
            latest_set = {str(i["vid"]) for i in fresh[:max(1, int(ch["take_latest"]))]}
            if req.get("items"):
                ch.pop("take_latest", None)
        for it in sorted(req.get("items") or [], key=lambda i: i.get("published", "")):
            vid = str(it.get("vid") or "")
            if not re.fullmatch(r"[\w-]{11}", vid) or vid in seen:
                continue
            pub = (it.get("published") or "").replace("T", " ").replace("Z", "")[:19]
            if latest_set and vid not in latest_set and pub < added:
                seen.add(vid); out["skipped"] += 1               # older than the newest one taken when subscribing
                continue
            if (pub and pub < added and not ch.get("backfill") and vid not in latest_set) or (it.get("duration") or 999) < 150:
                seen.add(vid); out["skipped"] += 1               # older than the subscription, or a Short
                continue
            if vid not in latest_set and (used >= WATCH_DAILY_CAP or (ch.get("owner_id") and owner_used >= USER_DAILY_VIDEOS)):
                out["deferred"] += 1                              # not marked seen: picked up on a later run
                log(f"vidsum discovery: {ch['name']} -> {vid} deferred (daily cap {used}/{WATCH_DAILY_CAP})")
                continue
            if it.get("title") and find_duplicate(it["title"], vid, sid, ch.get("name"), pub):
                seen.add(vid); out["skipped"] += 1               # same episode re-uploaded under a new video id
                log(f"vidsum relay discovery: {ch['name']} -> {vid} skipped (duplicate of an existing article)")
                continue
            seen.add(vid)
            to_submit.append(vid)
            if vid not in latest_set:                              # a new source's first episodes never use up the daily cap
                used += 1
                owner_used += 1 if ch.get("owner_id") else 0
        ch["seen"] = sorted(seen)[-300:]
        ch["checked"] = time.strftime("%Y-%m-%d %H:%M:%S")
        ch["error"] = ""
        if req.get("cadence") in ("daily", "regular"):
            ch["cadence"] = req["cadence"]
        if isinstance(req.get("pub_days"), list):
            ch["pub_days"] = sorted({int(x) for x in req["pub_days"] if str(x).isdigit() and 0 <= int(x) <= 6})
        if ch.get("backfill") and out["deferred"] == 0:
            ch.pop("backfill", None)
        _save_ch(d)
        name, owner = ch["name"], ch.get("owner_id")
    new_logs = []
    for vid in to_submit:                                         # lock is free here
        code, payload = submit(f"https://www.youtube.com/watch?v={vid}", True, "luna", sid)
        if code == 202:                                           # genuinely new (already-known videos answer 200)
            out["submitted"] += 1
            new_logs.append({"day": today, "kind": "submit", "vid": vid, "channel": name, "owner": owner, "first": vid in latest_set,
                             "at": time.strftime("%H:%M:%S")})
            log(f"vidsum relay discovery: {name} -> {vid} ({payload.get('status')})")
    if new_logs:
        with LOCK:
            d = _load_ch()
            d["log"].extend(new_logs)
            _save_ch(d)
    return out


STT_MODE_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_stt_mode.json")


def _stt_choice():
    try:
        with open(STT_MODE_PATH, encoding="utf-8") as f:
            m = json.load(f).get("mode")
    except Exception:
        m = "auto"
    return m if m in ("auto", "server", "deepinfra", "mac") else "auto"


def stt_mode():
    """Who transcribes podcast episodes: 'auto' (server Gemini for short ones, Mac Whisper for the rest), 'server' (hosted Whisper for every episode, Mac only as the
    fallback after a server failure) or 'mac' (the server never transcribes). Set from the admin log page."""
    m = _stt_choice()
    return "server" if m == "deepinfra" else m


def stt_host():
    """Which Whisper host server mode uses: the log page's choice (stored as "server" = Groq, "deepinfra" = DeepInfra)."""
    return "deepinfra" if _stt_choice() == "deepinfra" else "groq"


def set_stt_mode(m):
    tmp = STT_MODE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"mode": m, "at": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    os.replace(tmp, STT_MODE_PATH)


PRIORITY_VERTICALS = {"פוליטיקה", "טכנולוגיה"}


def _is_priority_job(j, verticals):
    """Rule: only Hebrew (Israeli) politics and tech sources jump the transcription queue."""
    return verticals.get(j.get("source")) in PRIORITY_VERTICALS and _hebrew_share(" ".join([j.get("title") or "", j.get("channel") or "", (j.get("description") or "")[:400]])) >= 0.3


def _write_rank(vid):
    """Place in the article-writing line, same rule as transcription: hand-prioritized, then Israeli politics and tech (newest first), then oldest first."""
    j = _load_jobs().get(vid) or {}
    if j.get("priority"):
        return (0, str(j["priority"]))
    verticals = {c["id"]: c.get("vertical") for c in _load_ch()["channels"]}
    if _is_priority_job(j, verticals):
        when = (j.get("published_at") or j.get("submitted") or "").replace("T", " ")[:19]
        return (1, -int(re.sub(r"\D", "", when) or 0))
    return (2, j.get("submitted") or "")


def _israel_first(items, verticals):
    """Transcription order: hand-prioritized jobs, then Israeli politics and tech episodes (newest first), then the rest in the order given."""
    urgent = sorted((kv for kv in items if kv[1].get("priority")), key=lambda kv: str(kv[1]["priority"]))
    rest = [kv for kv in items if not kv[1].get("priority")]
    he = [kv for kv in rest if kv[1].get("status") in ("needs_transcript", "queued") and _is_priority_job(kv[1], verticals)]
    he.sort(key=lambda kv: (kv[1].get("published_at") or kv[1].get("submitted") or "").replace("T", " ")[:19], reverse=True)
    taken = {v for v, _ in he}
    return urgent + he + [kv for kv in rest if kv[0] not in taken]


def relay_queue(limit=15, for_mac=True):
    out = []
    mode = stt_mode()
    import podstt
    groq_on = bool(podstt.whisper_provider()[3])              # "groq" = the server Whisper host, DeepInfra or Groq
    fresh = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 24 * 3600))
    chans = _load_ch()["channels"]
    verticals = {c["id"]: c.get("vertical") for c in chans}
    new_src = {c["id"] for c in chans if (c.get("added") or "") >= fresh}      # sources added in the last 24 h go first
    ordered = sorted(_load_jobs().items(), key=lambda kv: (0 if kv[1].get("source") in new_src else 1, kv[1].get("submitted", "")))
    for v, j in _israel_first(ordered, verticals):
        if j.get("status") != "needs_transcript":
            continue
        if j.get("srv_claim") and time.time() - j["srv_claim"] < 240:              # the server is fetching this one itself
            continue
        if for_mac and j.get("kind") == "rss" and not j.get("gstt_next") and mode == "server" and groq_on:       # server mode: the hosted Whisper takes every podcast episode; the Mac only gets what the server failed on
            continue
        if for_mac and j.get("kind") == "rss" and not j.get("gstt_next") and mode != "mac" and (secret("GEMINI_API_KEY") or "").strip() \
                and (j.get("duration") or 0) <= SERVER_PODCAST_MAX_MIN * 60:             # a long episode is the Mac's from the start (Whisper), no head start
            try:                                                                    # a fresh podcast episode: the server's Gemini path gets 4 minutes' head start
                if time.time() - calendar.timegm(time.strptime(j.get("submitted", ""), "%Y-%m-%d %H:%M:%S")) < 240:
                    continue
            except ValueError:
                pass
        row = {"vid": v, "url": f"https://www.youtube.com/watch?v={v}", "submitted": j.get("submitted"), "priority": bool(j.get("priority"))}
        if j.get("no_caps"):
            row["no_caps"] = True
        if j.get("kind") == "rss":                  # podcast episode: the Mac downloads the audio and transcribes it (Whisper)
            row.update(kind="rss", url=j.get("page") or j.get("audio"), audio=j.get("audio"), title=j.get("title"), channel=j.get("channel"),
                       duration=j.get("duration"), published_at=j.get("published_at"), description=j.get("description"),
                       language=j.get("language") or "he")
        out.append(row)
    return out[:limit]


QUEUE_WINDOW_H = 6


QUEUE_CAP = int(os.environ.get("VIDSUM_QUEUE_CAP", "50"))      # never more than this many episodes waiting; 0 = no cap


PARK_RULE = 2                                                  # bump when the parking order changes: what an older rule parked is judged again


def _unpark(vid, j, now):
    j["status"] = "queued" if j.get("engine") == "luna" and os.path.exists(os.path.join(TR_DIR, vid + ".json")) else "needs_transcript"
    if j.get("parked_at"):
        j.setdefault("parked_spans", []).append([j.pop("parked_at"), now])
    j.pop("parked_rule", None)
    j["updated"] = now


def revive_parked():
    """At startup, before resume_stuck: put back what an older rule parked; the cap loop then trims by the current one."""
    with LOCK:
        jobs = _load_jobs()
        old = [(v, j) for v, j in jobs.items() if j.get("status") == "parked" and j.get("parked_rule") != PARK_RULE]
        for v, j in old:
            _unpark(v, j, time.strftime("%Y-%m-%d %H:%M:%S"))
        if old:
            _save_jobs(jobs)
            log(f"vidsum queue cap: revived {len(old)} episodes parked by an older rule")
    return len(old)


def _age_key(j):
    return (j.get("published_at") or j.get("submitted") or "").replace("T", " ")[:19]


def _by_group(items, chs, verticals):
    """[other languages, Hebrew and English, Israeli politics/tech], each {source: [(vid, job)]}"""
    groups = [{}, {}, {}]
    for v, j in items:
        lang = (j.get("language") or (chs.get(j.get("source")) or {}).get("language")
                or ("he" if _hebrew_share((j.get("title") or "") + " " + (j.get("channel") or "")) >= 0.3 else "en"))
        g = 2 if _is_priority_job(j, verticals) else 1 if lang.lower()[:2] in ("he", "iw", "en") else 0
        groups[g].setdefault(j.get("source") or j.get("channel") or "", []).append((v, j))
    return groups


def _round_robin(lines, n):
    """Up to n items, one from each line in turn."""
    out, depth = [], 0
    while len(out) < n and any(depth < len(x) for x in lines):
        out += [x[depth] for x in lines if depth < len(x)][:n - len(out)]
        depth += 1
    return out


def refill_queue(cap=None):
    """The other half of the cap: while fewer than `cap` episodes wait, take parked ones back, so the cap slows the low-priority ones down instead of dropping them.
    The reverse of the parking order: Israeli politics/tech, then Hebrew and English, then other languages; round robin over sources, newest first."""
    cap = QUEUE_CAP if cap is None else cap
    with LOCK:
        jobs = _load_jobs()
        parked = [(v, j) for v, j in jobs.items() if j.get("status") == "parked"]
        room = len(parked) if cap <= 0 else cap - sum(1 for j in jobs.values() if j.get("status") in ("needs_transcript", "queued"))
        if room <= 0 or not parked:
            return 0
        chs = {c["id"]: c for c in _load_ch()["channels"]}
        verticals = {c: ch.get("vertical") for c, ch in chs.items()}
        back = []
        for by_source in reversed(_by_group(parked, chs, verticals)):
            lines = [sorted(x, key=lambda kv: _age_key(kv[1]), reverse=True) for _, x in sorted(by_source.items())]
            lines.sort(key=lambda x: _age_key(x[0][1]), reverse=True)
            back += _round_robin(lines, room - len(back))
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        for v, j in back:
            _unpark(v, j, now)
        _save_jobs(jobs)
    for v, j in back:
        if j["status"] == "queued":                     # it has its transcript: put it back in the writing line
            threading.Thread(target=_run_luna, args=(v,), daemon=True).start()
    log(f"vidsum queue cap {cap}: took back {len(back)} parked episodes")
    return len(back)


def trim_queue(cap=None):
    """Park (status "parked", nothing is deleted) waiting episodes until at most `cap` are left. Order: languages other than Hebrew and English first, then Hebrew and English together,
    and only if that is not enough the Israeli politics and tech ones; inside each group round robin over the sources, one episode each in turn, so no show is wiped out
    before the others give up theirs. A show loses its oldest first (without a transcript before with one). Hand-added episodes are never parked."""
    cap = QUEUE_CAP if cap is None else cap
    if cap <= 0:
        return 0
    with LOCK:
        jobs = _load_jobs()
        waiting = [(v, j) for v, j in jobs.items() if j.get("status") in ("needs_transcript", "queued")]
        excess = len(waiting) - cap
        if excess <= 0:
            return 0
        chs = {c["id"]: c for c in _load_ch()["channels"]}
        verticals = {c: ch.get("vertical") for c, ch in chs.items()}
        out = []
        for by_source in _by_group([kv for kv in waiting if not kv[1].get("priority")], chs, verticals):
            lines = [sorted(x, key=lambda kv: (kv[1].get("status") == "queued", _age_key(kv[1])))
                     for _, x in sorted(by_source.items(), key=lambda kv: (-len(kv[1]), kv[0]))]
            out += _round_robin(lines, excess - len(out))
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        for v, j in out:
            j.update(status="parked", parked_at=now, parked_rule=PARK_RULE, updated=now)
        if out:
            _save_jobs(jobs)
    if out:
        log(f"vidsum queue cap {cap}: parked {len(out)} waiting episodes")
    return len(out)


def _queue_cap_loop():
    while True:
        try:
            trim_queue()
            refill_queue()
        except Exception as e:
            log(f"vidsum queue cap failed: {str(e)[:160]}")
        time.sleep(30)


def queue_drain(jobs):
    """For the log page: how big the queue is, how fast episodes join it, how fast they get pawed, and when it should be empty (eta_h None = never at this pace)."""
    now = time.time()
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - QUEUE_WINDOW_H * 3600))
    waiting = ("needs_transcript", "queued", "running")
    queued = sum(1 for j in jobs.values() if j.get("status") in waiting)
    added = sum(1 for j in jobs.values() if j.get("status") in waiting + ("done",) and (j.get("submitted") or "") >= since)
    pawed = sum(1 for a in _article_index_cached() if (a.get("created") or "")[:19] >= since)
    net = (pawed - added) / QUEUE_WINDOW_H
    eta_h = 0 if not queued else (round(queued / net, 1) if net > 0 else None)
    return {"queued": queued, "added_per_h": round(added / QUEUE_WINDOW_H, 1), "pawed_per_h": round(pawed / QUEUE_WINDOW_H, 1),
            "window_h": QUEUE_WINDOW_H, "eta_h": eta_h}


_HIST = {"t": 0.0, "v": None}
HISTORY_DAYS = 7


def queue_history():
    """The queue_drain numbers for every hour of the last 7 days, rebuilt from when each job joined and when its article was made (so it covers the past,
    not only since this was added). Jobs that were later dropped from the queue are not in the past counts. Cached 5 minutes."""
    now = time.time()
    if _HIST["v"] and now - _HIST["t"] < 300:
        return _HIST["v"]
    def epoch(x):
        try:
            return calendar.timegm(time.strptime((x or "")[:19], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            return None
    arts = _article_index_cached()
    made = {a.get("vid"): epoch(a.get("created")) for a in arts if a.get("vid")}
    joined, left, out, back = [], [], [], []
    for vid, j in _load_jobs().items():
        st, sub = j.get("status"), epoch(j.get("submitted"))
        if sub is None or st not in ("needs_transcript", "queued", "running", "done", "parked"):
            continue
        joined.append(sub)
        for p, r in j.get("parked_spans") or []:
            p, r = epoch(p), epoch(r)
            if p and r:
                out.append(p)
                back.append(r)
        if st == "parked":
            left.append(max(sub, epoch(j.get("parked_at")) or sub))
        if st == "done":
            left.append(max(sub, made.get(vid) or epoch(j.get("updated")) or sub))
    joined.sort()
    left.sort()
    out.sort()
    back.sort()
    pawed = sorted(t for t in (epoch(a.get("created")) for a in arts) if t)
    win, w = QUEUE_WINDOW_H * 3600, QUEUE_WINDOW_H
    n = lambda xs, t: bisect.bisect_right(xs, t)
    times = [int(now // 3600 - k) * 3600 for k in range(HISTORY_DAYS * 24 - 1, -1, -1)] + [int(now)]
    pts = []
    for t in times:
        q = n(joined, t) - n(left, t) - n(out, t) + n(back, t)
        a, p = (n(joined, t) - n(joined, t - win)) / w, (n(pawed, t) - n(pawed, t - win)) / w
        pts.append({"t": t, "queued": q, "added_per_h": round(a, 1), "pawed_per_h": round(p, 1),
                    "eta_h": 0 if q <= 0 else (round(q / (p - a), 1) if p > a else None)})
    _HIST.update(t=now, v=pts)
    return pts


def queue_view(limit=80):
    """What is waiting, in the order it will be handled, for the log page."""
    now = time.time()
    chs = {c["id"]: c for c in _load_ch()["channels"]}
    srv_caps = ytserver.captions_enabled()
    rank = {"running": 0, "queued": 1, "needs_transcript": 2, "no_captions": 3, "failed": 3}
    rows = []
    jobs = _load_jobs()
    verticals = {c: ch.get("vertical") for c, ch in chs.items()}
    he_pos = {v: i for i, (v, j) in enumerate(_israel_first(list(jobs.items()), verticals)) if j.get("status") in ("needs_transcript", "queued") and _is_priority_job(j, verticals)}
    for vid, j in jobs.items():
        st = j.get("status")
        if st not in rank:
            continue
        podcast = j.get("kind") == "rss"
        try:
            sub = calendar.timegm(time.strptime(j.get("submitted", ""), "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            sub = now
        row = {"vid": vid, "status": st, "podcast": podcast, "title": j.get("title") or "", "submitted": j.get("submitted"),
               "waiting_min": max(0, int((now - sub) / 60)), "source": (chs.get(j.get("source")) or {}).get("name") or j.get("channel") or "",
               "attempts": int(j.get("attempts", 0)), "error": (j.get("error") or "")[:100]}
        if st == "running":
            row["handler"] = "server: writing"
        elif st == "queued":
            row["handler"] = "server: writing"
        elif st == "needs_transcript":
            row["handler"] = "Mac: Whisper" if (podcast or j.get("no_caps")) else ("server: caption service" if srv_caps else "Mac: captions")
        else:
            try:
                failed_at = calendar.timegm(time.strptime(j.get("updated", ""), "%Y-%m-%d %H:%M:%S"))
            except ValueError:
                failed_at = now
            delay = min(RETRY_MAX_MIN, RETRY_FIRST_MIN * (2 ** row["attempts"])) * 60
            row["retry_in_min"] = max(0, int((failed_at + delay - now) / 60) + 1)
            row["handler"] = "automatic retry"
        row["_k"] = (rank[st], 0 if j.get("priority") else 1, 0 if (chs.get(j.get("source")) or {}).get("added", "") >= time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 86400)) else 1,
                     he_pos.get(vid, len(jobs)), j.get("submitted", ""))
        rows.append(row)
    rows.sort(key=lambda r: r["_k"])
    for i, r in enumerate(rows, 1):
        r["pos"] = i
        r.pop("_k", None)
    return rows[:limit], len(rows)


def relay_transcript(req):
    vid = str(req.get("vid") or "")
    if not re.fullmatch(r"[\w-]{11}", vid) or len(req.get("transcript") or "") < 200:
        raise ValueError("bad vid or transcript too short")
    dup = find_duplicate(req.get("title") or "", vid, _load_jobs().get(vid, {}).get("source"), req.get("channel"),
                         req.get("published_at") or req.get("published"))
    if dup:
        _mark_duplicate(vid, dup)
        return
    os.makedirs(TR_DIR, exist_ok=True)
    with open(os.path.join(TR_DIR, vid + ".json"), "w", encoding="utf-8") as f:
        json.dump({k: req.get(k) for k in ("transcript", "duration", "published", "published_at", "title", "channel", "description", "source")},
                  f, ensure_ascii=False)
    _set_job(vid, status="queued", error="", title=req.get("title") or "", channel=req.get("channel") or "")
    threading.Thread(target=_run_luna, args=(vid,), daemon=True).start()


def resume_stuck():
    """Server restart mid-job: re-run anything left queued/running, each on the path it was on (a job with a transcript is LunaRoute's)."""
    for vid, j in _load_jobs().items():
        if j.get("status") in ("queued", "running"):
            luna = j.get("engine", "luna") == "luna" and os.path.exists(os.path.join(TR_DIR, vid + ".json"))
            threading.Thread(target=_run_luna if luna else _run, args=(vid,), daemon=True).start()


# ------------------------------------------------------------------ pages ---
def _ts_sec(ts):
    try:
        p = [int(x) for x in str(ts).split(":")]
        return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1]
    except Exception:
        return None


CSS = """:root{--ink:#1c1b19;--muted:#6f6a61;--line:#e6e2d9;--bg:#f7f6f1;--accent:%(a)s;--chip:#eef3f6;--chiptext:%(a)s}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font-family:"Heebo","Assistant","Segoe UI",system-ui,sans-serif;direction:rtl;text-align:right;line-height:1.75}
.wrap{max-width:840px;margin:0 auto;padding:48px 26px 80px}
.kicker{color:var(--accent);font-weight:700;font-size:.82rem;margin:0 0 8px}.kicker a{color:inherit;text-decoration:none}
h1{font-size:1.7rem;line-height:1.26;margin:0 0 10px}
.sub{color:var(--muted);font-size:.92rem;margin:0 0 8px}
.meta{color:var(--muted);font-size:.85rem;margin:0 0 30px}.meta a{color:var(--accent);text-decoration:none}.meta a:hover{text-decoration:underline}
.headnote{color:var(--muted);font-style:italic;font-size:.85rem;margin:-18px 0 30px}
section{margin:0 0 28px}
h2{font-size:1.1rem;margin:0 0 12px;padding-bottom:8px;border-bottom:2px solid var(--line)}
.secnum{color:var(--accent);font-weight:800;margin-inline-end:10px}
ul{margin:0;padding:0;list-style:none}
li{position:relative;margin:0 0 13px;padding-inline-start:16px}
li::before{content:"\\2014";position:absolute;right:-14px;color:var(--accent);font-weight:700}
.ts{display:inline-block;margin-inline-start:6px;padding:1px 8px;background:var(--chip);color:var(--chiptext);border-radius:20px;font-size:.78rem;font-weight:600;text-decoration:none;white-space:nowrap;direction:ltr}
.list a.item{display:block;padding:14px 18px;margin:0 0 10px;background:#fff;border:1px solid var(--line);border-radius:10px;color:var(--ink);text-decoration:none}
.list a.item:hover{border-color:var(--accent)}.list small{display:block;color:var(--muted)}
@media(prefers-color-scheme:dark){:root{--ink:#ece9e1;--muted:#a39d92;--line:#35332e;--bg:#171614;--chip:#232a2f;--chiptext:#8fc1dc;--accent:#8fc1dc}
.list a.item{background:#1f1e1b}}
""" % {"a": ACCENT}


def _page(title, body, desc=""):
    e = _html.escape
    return (f'<!doctype html><html lang="he" dir="rtl"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)}</title><meta name="description" content="{e(desc)}">'
            f'<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(desc)}">'
            f'<style>{CSS}</style></head><body><div class="wrap">{body}</div></body></html>')


def article_html(a):
    e = _html.escape
    out = ['<p class="kicker"><a href="/vidsum/articles">Pawed &middot; כל הסיכומים</a></p>',
           f'<h1>{e(a["title"])}</h1>']
    if a.get("subtitle"):
        out.append(f'<p class="sub">{e(a["subtitle"])}</p>')
    out.append(f'<p class="meta"><a href="{e(a["url"])}">פתיחת המקור ↗</a></p>')
    out.append(f'<p class="headnote">{e(HEADNOTE)}</p>')
    for i, s in enumerate(a["sections"], 1):
        out.append(f'<section><h2><span class="secnum">{i}</span>{e(s["title"])}</h2><ul>')
        for b in s["bullets"]:
            li = e(b["text"])
            sec = _ts_sec(b.get("ts"))
            if sec is not None:
                li += f' <a class="ts" href="{e(a["url"])}&amp;t={sec}s">▶ {e(b["ts"])}</a>'
            out.append(f"<li>{li}</li>")
        out.append("</ul></section>")
    return _page(a["title"], "".join(out), a.get("subtitle", ""))


def index_html():
    e = _html.escape
    arts = _article_index()
    import podscanner
    chs = _load_ch()["channels"]
    chmap = {c["id"]: c for c in chs}
    resolve = _source_resolver(chs)
    flag = lambda cc: "".join(chr(127397 + ord(x)) for x in cc.upper()) if len(cc) == 2 else ""
    rows = []
    for a in arts:
        ch = chmap.get(resolve(a))
        lang = audio_lang(a, ch)
        cc = podscanner.catalog_country(a.get("channel") or (ch or {}).get("name") or "") or {"he": "il", "en": "us"}.get(lang[:2], "")
        cname = podscanner.COUNTRIES.get(cc, ("", ""))[0]
        cats = " · ".join(article_topics(a))
        rel = _rel(a)
        has_t = len((a.get("published_at") or "")) >= 19
        rel_txt = (rel[:16] if has_t else rel[:10]) if rel else "?"
        added = (a.get("created") or "")[:19]
        lname = podscanner.LANG_NATIVE.get(lang[:2], lang) if lang else ""
        rows.append(f'<a class="item" data-pod="{e(a.get("channel", ""))}" data-cat="{e("|".join(article_topics(a)))}" data-ctry="{e(cname)}" data-lang="{e(lname)}" '
                    f'data-added="{e(added)}" data-rel="{e(rel)}" href="/vidsum/article/{urllib.parse.quote(a["slug"])}"><span class="n"></span>{e(a["title"])}'
                    f'<small>פודקאסט: {e(a.get("channel", ""))} &middot; קטגוריה: {e(cats)} &middot; מדינה: {flag(cc)} {e(cname) or "?"} &middot; שפת מקור: {e(podscanner.LANG_NATIVE.get(lang[:2], lang) if lang else "?")}</small>'
                    f'<small class="d"><span class="da">נוסף ל-Pawed: {e(added[:16])}</span> &middot; <span class="dr">יצא: {e(rel_txt)}</span></small></a>')
    flt = ('<div class="fbar"><div class="ac"><input id="q" type="search" placeholder="חיפוש: פודקאסט, קטגוריה, מדינה, שפה או מילים מהכותרת" autocomplete="off"><div id="sg" hidden></div></div>'
           '<select id="f_pod"><option value="">כל הפודקאסטים</option></select><select id="f_cat"><option value="">כל הקטגוריות</option></select>'
           '<select id="f_ctry"><option value="">כל המדינות</option></select><select id="f_lang"><option value="">כל השפות</option></select>'
           '<button type="button" id="f_clr">נקה</button></div>')
    ctl = ('<div class="sortbar">מיון: <button type="button" data-k="added" class="on">נוסף ל-Pawed</button>'
           '<button type="button" data-k="rel">תאריך יציאת הפרק</button><span class="sub"> (שעון UTC)</span></div>')
    js = ("<script>(function(){var L=document.querySelector('.list'),B=document.querySelectorAll('.sortbar button'),ALL=[].slice.call(L.children),TOT=ALL.length,H=document.getElementById('cnt');"
          "var Q=document.getElementById('q'),SG=document.getElementById('sg'),F={pod:document.getElementById('f_pod'),cat:document.getElementById('f_cat'),ctry:document.getElementById('f_ctry'),lang:document.getElementById('f_lang')};"
          "var TL={pod:'פודקאסט',cat:'קטגוריה',ctry:'מדינה',lang:'שפה'},V={pod:{},cat:{},ctry:{},lang:{}};"
          "ALL.forEach(function(n){var d=n.dataset;n._q=n.textContent.toLowerCase();V.pod[d.pod]=(V.pod[d.pod]||0)+1;"
          "d.cat.split('|').forEach(function(c){if(c)V.cat[c]=(V.cat[c]||0)+1});if(d.ctry)V.ctry[d.ctry]=(V.ctry[d.ctry]||0)+1;if(d.lang)V.lang[d.lang]=(V.lang[d.lang]||0)+1;});"
          "Object.keys(F).forEach(function(k){Object.keys(V[k]).sort(function(a,b){return V[k][b]-V[k][a]||a.localeCompare(b)}).forEach(function(v){var o=document.createElement('option');o.value=v;o.textContent=v+' ('+V[k][v]+')';F[k].appendChild(o)});F[k].onchange=apply});"
          "function ok(n){var d=n.dataset,t=Q.value.trim().toLowerCase();"
          "if(F.pod.value&&d.pod!==F.pod.value)return false;if(F.cat.value&&('|'+d.cat+'|').indexOf('|'+F.cat.value+'|')<0)return false;"
          "if(F.ctry.value&&d.ctry!==F.ctry.value)return false;if(F.lang.value&&d.lang!==F.lang.value)return false;"
          "if(t&&(n._q+' '+d.pod+' '+d.cat+' '+d.ctry+' '+d.lang).toLowerCase().indexOf(t)<0)return false;return true;}"
          "function apply(){var c=0;[].slice.call(L.children).forEach(function(n){var v=ok(n);n.style.display=v?'':'none';if(v){c++;n.querySelector('.n').textContent=c+'. ';}});"
          "H.textContent='('+(c===TOT?c.toLocaleString():c.toLocaleString()+' מתוך '+TOT.toLocaleString())+')';}"
          "function go(k){var it=[].slice.call(L.children);it.sort(function(a,b){var x=a.dataset[k]||'',y=b.dataset[k]||'';return x<y?1:x>y?-1:0;});"
          "it.forEach(function(n){L.appendChild(n)});B.forEach(function(b){b.classList.toggle('on',b.dataset.k===k)});apply();"
          "try{localStorage.setItem('artsort',k)}catch(e){}}"
          "function sugg(){var t=Q.value.trim().toLowerCase();if(!t){SG.hidden=true;return;}var out=[];"
          "Object.keys(V).forEach(function(k){Object.keys(V[k]).forEach(function(v){var i=v.toLowerCase().indexOf(t);if(i>=0)out.push({k:k,v:v,n:V[k][v],r:(i===0?0:1)+(k==='pod'?0:0.1)});});});"
          "out.sort(function(a,b){return a.r-b.r||b.n-a.n}).splice(12);"
          "SG.innerHTML=out.map(function(o,i){return '<div data-i=\"'+i+'\"><b>'+TL[o.k]+'</b> '+o.v.replace(/</g,'&lt;')+' <small>'+o.n+'</small></div>'}).join('');SG._o=out;SG.hidden=!out.length;}"
          "SG.onclick=function(e){var d=e.target.closest('[data-i]');if(!d)return;var o=SG._o[+d.dataset.i];F[o.k].value=o.v;Q.value='';SG.hidden=true;apply();};"
          "Q.oninput=function(){sugg();apply();};Q.onfocus=sugg;document.addEventListener('click',function(e){if(!e.target.closest('.ac'))SG.hidden=true;});"
          "document.getElementById('f_clr').onclick=function(){Q.value='';Object.keys(F).forEach(function(k){F[k].value=''});SG.hidden=true;apply();};"
          "B.forEach(function(b){b.onclick=function(){go(b.dataset.k)}});var k='added';try{k=localStorage.getItem('artsort')||'added'}catch(e){}go(k==='rel'?'rel':'added');})();</script>")
    css = ("<style>.sortbar{margin:10px 0 16px;font-size:14px}.sortbar button{border:1px solid #bbb;background:#fff;padding:5px 12px;margin-inline-end:6px;border-radius:5px;cursor:pointer;font-size:14px}"
           ".sortbar button.on{background:#e3222b;border-color:#e3222b;color:#fff}.item .d{display:block}.fbar{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 14px;align-items:center}.fbar select,.fbar input,.fbar button{padding:7px 9px;border:1px solid #bbb;border-radius:5px;font-size:14px;background:#fff;max-width:220px}.fbar .ac{position:relative;flex:1 1 280px}.fbar .ac input{width:100%;max-width:none}#sg{position:absolute;z-index:9;top:100%;inset-inline:0;background:#fff;border:1px solid #bbb;border-radius:5px;box-shadow:0 6px 18px rgba(0,0,0,.15);max-height:320px;overflow:auto}#sg div{padding:7px 10px;cursor:pointer;font-size:14px}#sg div:hover{background:#f3f3f3}#sg b{color:#e3222b;font-size:12px;margin-inline-end:6px}#sg small{color:#999;float:left}.item .n{color:#999;font-variant-numeric:tabular-nums;margin-inline-end:4px}</style>")
    body = ('<p class="kicker"><a href="/vidsum">&larr; Pawed</a></p><h1>סיכומי וידאו <span class="sub" id="cnt">(' + format(len(arts), ",") + ')</span></h1>' + css + flt + ctl +
            f'<div class="list">{"".join(rows) or "<p class=sub>אין עדיין סיכומים.</p>"}</div>' + js)
    return _page("סיכומי וידאו", body)



import html as _html
import vidsum_render
import vidsum_feeds
DISCLAIMER = "הדברים המובאים הם של המרואיינים ולא נבדקו. הכתבה נערכה אוטומטית מתוך תמלול של השיחה."


def _serve_article(handler, a, qs):
    lang = request_lang(handler, qs)
    if lang != "he" and a.get("blocks") and not a.get("en"):
        import vidsum_translate
        vidsum_translate.want(a["slug"])                       # not translated yet: do this one next
    elif lang in pawed_i18n.ALL and a.get("blocks") and not (a.get("tr") or {}).get(lang):
        import vidsum_translate
        vidsum_translate.want_lang(a["slug"], lang)            # this language edition does not exist yet (recent articles only)
    try:
        pf = viewer_platform(handler, current_user(handler))
    except Exception:
        pf = ""
    _u = current_user(handler)
    try:
        rr = int((qs.get("r") or ["0"])[0])
    except ValueError:
        rr = 0
    handler._html(render_article(a, lang, pf, admin=bool(_u and _u.get("admin")), reel_r=max(0, rr - 1) if rr else 0), "no-store")


def render_article(a, lang="he", platform="", admin=False, reel_r=0):
    if a.get("blocks"):
        ch = next((c for c in _load_ch()["channels"] if c["id"] == a.get("source_id")), None)
        blk, ms = "", None
        try:
            import vidsum_gems
            blk, ms = vidsum_gems.article_player_html(a, lang, reel_r, platform)
        except Exception as e:
            log(f"article moments failed: {str(e)[:120]}")
        html = vidsum_render.render(a, news_items(), base="", disclaimer=a.get("disclaimer") or DISCLAIMER, lang=lang, platform=platform,
                                    audio=audio_lang(a, ch), moments=ms)
        if blk:
            for anchor in ('<div class="keybox"', '<div class="body">'):
                if anchor in html:
                    html = html.replace(anchor, blk + anchor, 1)
                    break
            if reel_r and ms and 0 <= reel_r < len(ms):                         # a shared single reel: the link preview names that moment
                ct = ms[reel_r]["t"]
                html = re.sub(r'(<meta property="og:title" content=")[^"]*', lambda m: m.group(1) + _html.escape(ct), html, count=1)
                html = re.sub(r'(<meta property="og:description" content=")[^"]*', lambda m: m.group(1) + _html.escape(a.get("title") or ""), html, count=1)
        if admin and a.get("gems"):                          # Golden moments: admin preview only
            try:
                import vidsum_gems
                sec = vidsum_gems.section_html(a, lang)
                if sec and '<div class="rate"' in html:
                    html = html.replace('<div class="rate"', sec + '<div class="rate"', 1)
            except Exception as e:
                log(f"gems section failed: {str(e)[:120]}")
        return html
    return article_html(a)



# ------------------------------------------------ generated cover art (no usable YouTube thumbnail) ---
_COVER_ACC = {"כלכלה": "#e0a43a", "פוליטיקה": "#6fbf5a", "טכנולוגיה": "#ff6b4a", "ספורט": "#ff9a3c",
              "תרבות": "#b07be0", "לייפסטייל": "#f07ab0", "בריאות": "#3fcfb4",
              "פשע אמיתי": "#8d99ae", "היסטוריה": "#c9a26b", "קומדיה": "#ffd23f"}
_KEYS = [("chip", r"\bAI\b|בינה מלאכותית|GPT|סוכן|סוכנים|אלגוריתם|סייבר|הייטק|רובוט|OpenAI|אנטרופיק|צ'אט"),
         ("chart", r"מניות|בורסה|S&P|נאסד|שוק ההון|השקעות|מסחר|וול סטריט|כלכל|ריבית|אינפלציה|מטבע|קריפטו|דולר"),
         ("ball", r"כדורגל|ליגה|שחקן|קבוצ|מונדיאל|יורו|מאמן|כדורסל|ספורט|משחק"),
         ("columns", r"בחירות|ממשלה|כנסת|נתניהו|פוליטי|קואליציה|ראש הממשלה|שר |סקר|מפלגה"),
         ("heart", r"בריאות|רפוא|מחל|סוכר|תזונה|מוח|דיאטה|שינה|רופא|טיפול"),
         ("mic", r"פודקאסט|ראיון|תרבות|מוזיק|סרט|טלוויזיה|סלבס|לייפסטייל|אופנה|קומדי|סאטיר")]
_TOPIC_MOTIF = {"טכנולוגיה": "chip", "כלכלה": "chart", "ספורט": "ball", "פוליטיקה": "columns", "בריאות": "heart",
                "תרבות": "mic", "לייפסטייל": "mic", "פשע אמיתי": "mic", "היסטוריה": "mic", "קומדיה": "mic"}


def _motif_name(a):
    text = f"{a.get('title', '')} {a.get('lead', '')} {a.get('standfirst', '')}"
    for name, rx in _KEYS:
        if name == _TOPIC_MOTIF.get(a.get("topic")) and re.search(rx, text, re.I):
            return name
    for name, rx in _KEYS[:2]:                        # AI / markets override the section when clearly the subject
        if re.search(rx, a.get("title", ""), re.I):
            return name
    return _TOPIC_MOTIF.get(a.get("topic"), "mic")


def _motif_svg(m, acc):
    w, k = "#ffffff", acc
    if m == "chip":
        pins = "".join(f'<line x1="{x}" y1="215" x2="{x}" y2="170" /><line x1="{x}" y1="505" x2="{x}" y2="550" />' for x in range(520, 761, 40))
        pins += "".join(f'<line x1="505" y1="{y}" x2="460" y2="{y}" /><line x1="775" y1="{y}" x2="820" y2="{y}" />' for y in range(260, 461, 50))
        nodes = [(250, 200), (300, 360), (230, 520), (1030, 190), (990, 370), (1060, 520), (640, 90), (640, 640)]
        lines = "".join(f'<path d="M{x} {y} L{640 + (-1 if x < 640 else 1) * 195} 360" opacity=".45"/><circle cx="{x}" cy="{y}" r="9" fill="{k}" stroke="none"/>' for x, y in nodes)
        return (f'<g fill="none" stroke="{w}" stroke-width="5" stroke-linecap="round">{lines}{pins}'
                f'<rect x="500" y="230" width="280" height="260" rx="26" fill="rgba(255,255,255,.08)"/>'
                f'<rect x="545" y="275" width="190" height="170" rx="14" stroke="{k}"/></g>'
                f'<text x="640" y="395" text-anchor="middle" font-family="Arial Black,Arial" font-weight="900" font-size="110" fill="{w}">AI</text>')
    if m == "chart":
        bars = [(380, 430, 150, 560), (450, 400, 130, 520), (520, 360, 200, 540), (590, 330, 110, 470), (660, 290, 170, 480),
                (730, 250, 120, 410), (800, 215, 190, 430), (870, 190, 100, 330)]
        g = ""
        for i, (x, top, hgt, wick) in enumerate(bars):
            up = i % 3 != 1
            col = k if up else "#ffffff"
            g += (f'<line x1="{x + 20}" y1="{top - 40}" x2="{x + 20}" y2="{top + hgt + 40}" stroke="{col}" stroke-width="5"/>'
                  f'<rect x="{x}" y="{top}" width="40" height="{hgt}" rx="5" fill="{col}" opacity="{.95 if up else .45}"/>')
        grid = "".join(f'<line x1="300" y1="{y}" x2="980" y2="{y}" stroke="#fff" stroke-opacity=".12" stroke-width="2"/>' for y in range(180, 600, 70))
        return grid + g + f'<path d="M330 540 L450 500 L520 470 L600 430 L690 380 L760 320 L850 270 L930 205" fill="none" stroke="{w}" stroke-width="7" stroke-linecap="round" stroke-dasharray="2 16"/>'
    if m == "ball":
        pitch = f'<g fill="none" stroke="{w}" stroke-opacity=".2" stroke-width="4"><circle cx="640" cy="360" r="300"/><line x1="640" y1="60" x2="640" y2="660"/><rect x="140" y="210" width="190" height="300"/><rect x="950" y="210" width="190" height="300"/></g>'
        def _pg(cx, cy, r, scale):
            pts = " ".join("%.0f,%.0f" % (cx + r * scale * math.cos(math.radians(d)), cy + r * scale * math.sin(math.radians(d)))
                           for d in range(-90, 270, 72))
            return '<polygon points="%s" fill="#15131a" opacity=".85"/>' % pts
        pent = _pg(640, 360, 46, 1) + _pg(490, 310, 30, .9) + _pg(790, 310, 30, .9) + _pg(545, 495, 30, .9) + _pg(735, 495, 30, .9)
        return pitch + f'<circle cx="640" cy="360" r="185" fill="{w}"/>' + pent + f'<circle cx="640" cy="360" r="185" fill="none" stroke="{k}" stroke-width="10"/>'
    if m == "columns":
        cols = "".join(f'<rect x="{x}" y="320" width="46" height="200" rx="8" fill="{w}" opacity=".92"/><rect x="{x - 8}" y="300" width="62" height="24" rx="6" fill="{w}"/><rect x="{x - 8}" y="516" width="62" height="20" rx="6" fill="{w}"/>' for x in range(430, 800, 82))
        return (f'<polygon points="380,300 640,170 900,300" fill="{k}"/><rect x="380" y="296" width="520" height="12" fill="{w}"/>{cols}'
                f'<rect x="360" y="536" width="560" height="22" rx="6" fill="{w}"/><rect x="330" y="558" width="620" height="22" rx="6" fill="{w}" opacity=".8"/>'
                f'<circle cx="640" cy="262" r="26" fill="{w}" opacity=".9"/>')
    if m == "heart":
        return (f'<path d="M640 560 C 380 400 400 210 540 200 C 600 196 630 230 640 262 C 650 230 680 196 740 200 C 880 210 900 400 640 560 Z" fill="{k}" opacity=".95"/>'
                f'<path d="M280 380 L470 380 L520 300 L590 470 L650 330 L700 400 L770 400 L840 380 L1000 380" fill="none" stroke="{w}" stroke-width="9" stroke-linecap="round" stroke-linejoin="round"/>')
    # mic (culture, gossip, general talk)
    waves = "".join(f'<path d="M{640 - r} 330 A{r} {r} 0 0 0 {640 + r} 330" fill="none" stroke="{w}" stroke-opacity="{o}" stroke-width="6" stroke-linecap="round" transform="rotate(180 640 330)" />' for r, o in ((210, .55), (270, .35), (330, .2)))
    spark = "".join(f'<path d="M{x} {y - s} L{x + s * .28} {y - s * .28} L{x + s} {y} L{x + s * .28} {y + s * .28} L{x} {y + s} L{x - s * .28} {y + s * .28} L{x - s} {y} L{x - s * .28} {y - s * .28} Z" fill="{k}"/>' for x, y, s in ((300, 220, 34), (990, 190, 26), (1050, 470, 38), (250, 500, 22)))
    return (waves + f'<rect x="580" y="170" width="120" height="230" rx="60" fill="{w}"/><path d="M540 330 A100 100 0 0 0 740 330" fill="none" stroke="{w}" stroke-width="12" stroke-linecap="round"/>'
            f'<line x1="640" y1="430" x2="640" y2="520" stroke="{w}" stroke-width="12"/><rect x="570" y="520" width="140" height="16" rx="8" fill="{w}"/>' + spark)


def cover_svg(a, lang="he"):
    motif = _motif_name(a)                          # chosen from the Hebrew topic, before the label is translated
    if lang != "he":
        a = dict(a, topic=vidsum_render.EN_TOPICS.get(a.get("topic"), a.get("topic", "")), _acc_topic=a.get("topic"))
    acc = _COVER_ACC.get(a.get("_acc_topic") or a.get("topic"), "#e0a43a")
    seed = sum(ord(c) for c in a.get("vid", "x"))
    dots = "".join(f'<circle cx="{(seed * (i + 3) * 37) % 1280}" cy="{(seed * (i + 5) * 53) % 720}" r="{3 + (seed * (i + 1)) % 5}" fill="#fff" opacity=".14"/>' for i in range(26))
    e = _html.escape
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1280 720" preserveAspectRatio="xMidYMid slice">'
            f'<defs><radialGradient id="g" cx="50%" cy="46%" r="75%"><stop offset="0" stop-color="{acc}" stop-opacity=".55"/><stop offset=".62" stop-color="#1b1722"/><stop offset="1" stop-color="#0e0c12"/></radialGradient></defs>'
            f'<rect width="1280" height="720" fill="url(#g)"/>{dots}{_motif_svg(motif, acc)}'
            f'<rect x="56" y="48" rx="22" ry="22" width="{40 + 24 * len(a.get("topic", ""))}" height="48" fill="{acc}"/>'
            f'<text x="{56 + (40 + 24 * len(a.get("topic", ""))) / 2}" y="82" text-anchor="middle" font-family="Arial" font-weight="800" font-size="30" fill="#17120a">{e(a.get("topic", ""))}</text>'
            f'<text x="1224" y="676" text-anchor="end" font-family="Arial" font-weight="700" font-size="34" fill="#fff" fill-opacity=".72">{e((a.get("channel") or "").strip()[:42])}</text></svg>')

# ------------------------------------------------------------- news portal ---
CLS_SCHEMA = {"type": "OBJECT", "properties": {"topic": {"type": "STRING", "enum": TOPICS},
                                               "lead": {"type": "STRING"}}, "required": ["topic", "lead"]}


def backfill():
    """Older articles lack topic/lead: classify them from their text (cheap, text-only)."""
    for a in _articles():
        if (a.get("topic") and a.get("lead")) or a.get("blocks"):
            continue
        try:
            txt = a["title"] + "\n" + "\n".join(b["text"] for s in a["sections"][:3] for b in s["bullets"][:3])
            d, _, _ = _gemini([{"text": "Classify this Hebrew video summary into one news section and write a 1-2 sentence "
                                        "Hebrew teaser (max 220 chars) stating the core story.\n\n" + txt[:6000]}],
                              schema=CLS_SCHEMA, max_out=1024)
            a["topic"] = d["topic"] if d.get("topic") in TOPICS else "תרבות"
            a["lead"] = d.get("lead", "").strip()
            tmp = os.path.join(ART_DIR, a["slug"] + ".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(a, f, ensure_ascii=False, indent=1)
            os.replace(tmp, os.path.join(ART_DIR, a["slug"] + ".json"))
            log(f"vidsum backfill {a['slug']} -> {a['topic']}")
        except Exception as e:
            log(f"vidsum backfill failed {a.get('slug')}: {str(e)[:200]}")


def _length_min(a):
    if a.get("duration"):
        return round(a["duration"] / 60)
    m = 0
    items = [b for s in a.get("sections", []) for b in s.get("bullets", [])] + list(a.get("blocks", []))
    for b in items:
        t = _ts_sec(b.get("ts"))
        if t and t > m:
            m = t
    return round(m / 60)


def _norm_key(s):
    return re.sub(r"[^\w]", "", s or "").lower()


def _source_resolver(chs):
    """article -> source id for articles written before source tracking: (1) the channel's seen-video list, (2) channel name or
    @handle equal to / contained in the article's channel name."""
    vid_src, names = {}, []
    for c in chs:
        for x in (c.get("seen") or []):
            vid_src.setdefault(str(x), c["id"])
        keys = {_norm_key(c.get("name"))}
        m = re.search(r"youtube\.com/@([^/?#]+)", c.get("url") or "")
        if m:
            keys.add(_norm_key(m.group(1)))
        names.append((c["id"], [k for k in keys if len(k) >= 3]))

    def resolve(a):
        if a.get("source_id"):
            return a["source_id"]
        if a.get("vid") and str(a["vid"]) in vid_src:
            return vid_src[str(a["vid"])]
        ch = _norm_key(a.get("channel"))
        if len(ch) >= 3:
            for cid, keys in names:
                if any(k == ch or (min(len(k), len(ch)) >= 5 and (k in ch or ch in k)) for k in keys):
                    return cid
        return None
    return resolve


def audio_lang(a, ch=None):
    """Language spoken in the episode: the source's own language (full code when the catalog gave one), else guessed from the title."""
    l = (ch or {}).get("lang_full") or (ch or {}).get("language") or a.get("language") or ""
    if l and l != "other":
        return l
    try:                                    # saved as "other" before the exact language was kept: ask the podcast catalog by name
        import podscanner
        l = podscanner.catalog_language((ch or {}).get("name") or a.get("channel") or "")
        if l:
            return l
    except Exception:
        pass
    letters = [c for c in (a.get("src_title") or "") if c.isalpha()]       # the ORIGINAL episode title (the article title is always the Hebrew summary)
    if letters and sum(1 for c in letters if "\u0590" <= c <= "\u05ff") / len(letters) > 0.3:
        return "he"
    return ""


def _origin_cc(a, ch):
    """flag country for English audio: where the show comes from (GB, CA, AU...), '' = the default (US)"""
    try:
        import podscanner
        cc = podscanner.catalog_origin((ch or {}).get("name") or a.get("channel") or "")
    except Exception:
        cc = ""
    return "" if cc == "US" else cc


LOCAL_HEAD_START_DAYS = 2


def add_local_rank(items):
    """Local content first: for a visitor whose home suite is not the US, a story from the home suite ranks as if it were LOCAL_HEAD_START_DAYS newer
    ('rk' = release + head start; the shown date is untouched). The US suite is the filler: a 3-day-old Dutch story beats a fresh US one."""
    try:
        home = geo_suites.geos()[0]
    except Exception:
        return items
    if home == "us":
        return items
    import datetime as _dt
    chmap = {c["id"]: c for c in _load_ch()["channels"]}
    for i in items:
        rel = i.get("released") or ""
        g = (chmap.get(i.get("source_id")) or {}).get("geos") or []
        local = (home in g) or (home == "il" and not g and i.get("lang") == "he")
        if local and len(rel) == 19:
            try:
                t = _dt.datetime.strptime(rel, "%Y-%m-%d %H:%M:%S") + _dt.timedelta(days=LOCAL_HEAD_START_DAYS)
                i["rk"] = t.strftime("%Y-%m-%d %H:%M:%S")
            except ValueError:
                pass
    return items


def visible_news_items(handler, qs, user, ul, il=None):
    """The articles THIS viewer may see (same rules as the homepage feed): private sources stay private, Hebrew-audio hidden outside Israel, switched-off sections removed."""
    items = news_items()
    for i in items:
        trs = i.pop("tr", None)
        if trs and ul in trs:
            i["title_en"], i["lead_en"] = trs[ul]
    vis = _visible_source_ids(user)
    if vis is not None:
        uid = user["id"] if user else None
        pr = get_vprefs(uid) if uid else {"hideBase": False, "hiddenBase": []}
        base_ok = not pr["hideBase"]
        custom = bool(pr["hideBase"] or pr["hiddenBase"])
        items = [i for i in items if (i["source_id"] in vis) or (not i["source_id"] and not i.get("submitted_by") and base_ok and not custom)
                 or (uid and i.get("submitted_by") == uid)]
    if vis is None and user and user.get("admin") and user.get("id") != "admin-token":
        owners = {c["id"]: c.get("owner_id") for c in _load_ch()["channels"]}
        items = [i for i in items if not owners.get(i["source_id"]) and not i.get("submitted_by")]
    if not (show_il(handler, qs, user) if il is None else il):
        items = [i for i in items if i.get("lang") != "he"]
    if ul != "he":
        items = [i for i in items if i.get("title_en")]          # no English title yet: do not show a Hebrew headline to a non-Hebrew reader
    gone = removed_topics(user)
    if gone:
        items = [i for i in items if i["topic"] not in gone]
    return dedupe_episodes(items)


_STOP = {"with", "from", "that", "this", "about", "says", "said", "tells", "into", "over", "their", "have", "your", "what", "when", "will", "than", "they", "them"}


def _toks(i):
    return {w for w in re.findall(r"[^\W_]{4,}", ((i.get("title_en") or "") + " " + (i.get("channel") or "") * 0).lower()) if w not in _STOP}


def _same_episode(a, b):
    """The same episode listed twice (a YouTube channel and the show's own podcast feed): published within minutes of each other (the exact
    timestamp), the same length to the minute, and headlines naming the same people/topics. Different shows covering one story never match."""
    try:
        t1 = datetime.datetime.fromisoformat(str(a["released"])[:19]); t2 = datetime.datetime.fromisoformat(str(b["released"])[:19])
    except (ValueError, KeyError, TypeError):
        return False
    if len(str(a["released"])) < 19 or len(str(b["released"])) < 19 or abs((t1 - t2).total_seconds()) > 300:
        return False
    ma, mb = a.get("minutes") or 0, b.get("minutes") or 0
    if min(ma, mb) < 15 or abs(ma - mb) > 1:
        return False
    ta, tb = _toks(a), _toks(b)
    return len(ta & tb) >= 2


def dedupe_episodes(items):
    """One card per episode. Of the copies, keep the one from the show's own feed (podcast over a YouTube re-upload), then the oldest-added."""
    by_day, drop = {}, set()
    for n, i in enumerate(items):
        by_day.setdefault(str(i.get("released") or "")[:10], []).append(n)
    days = sorted(by_day)
    for k, day in enumerate(days):
        near = [n for d in days[max(0, k - 1):k + 2] for n in by_day[d]] if day else by_day[day]
        for n in by_day[day]:
            if n in drop:
                continue
            for m in near:
                if m <= n or m in drop or items[m].get("channel") == items[n].get("channel"):
                    continue
                if _same_episode(items[n], items[m]):
                    rank = lambda x: (x.get("kind") != "rss", str(x.get("created") or ""))
                    drop.add(m if rank(items[n]) <= rank(items[m]) else n)
                    if n in drop:
                        break
    return [i for n, i in enumerate(items) if n not in drop]


_NEWS_C = {"t": 0.0, "items": None}
_NEWS_LOCK = threading.Lock()
_IDX_USED = {}                                      # viewer classes seen recently -> (user, lang, show_il, last use); the warm loop rebuilds these
def _idx_build(user, ul, il):
    import pawed_index
    items = visible_news_items(None, {}, user, ul, il)
    by = {i["slug"]: i for i in items}
    ents = pawed_index.entries_for(set(by), ul)
    while len(_IDX_C) >= 12:                                  # one entry per viewer class, each holds a list of every article: keep the 12 most recent, not 60 (a rebuild of each briefly doubled it)
        _IDX_C.pop(min(_IDX_C, key=lambda k: _IDX_C[k][0]), None)
    _IDX_C[(ul, (user or {}).get("id"), il)] = (time.time(), ents, by)
    return ents, by


def _idx_warm_loop():
    """Pre-build the Index entry lists in the background so no visitor waits for the 5-10 s cold build: the main audiences at start, then every
    viewer class used in the last 20 minutes. Checked every 2 min; rebuilt about every 8 min, never just because an article was added or edited
    (that happened constantly while a backlog drained and kept a core busy)."""
    seeds = [("he", True), ("en", True), ("en", False)]
    time.sleep(20)
    while True:
        try:
            now = time.time()
            todo = {(ul, None, il): None for ul, il in seeds}
            for k, (u, ul, il, t) in list(_IDX_USED.items()):
                if now - t < 1200:
                    todo[k] = u
                else:
                    _IDX_USED.pop(k, None)
            for (ul, uid, il), u in todo.items():
                h = _IDX_C.get((ul, uid, il))
                if h and now - h[0] < 420:                   # checked every 2 min, so rebuilt at about 8 min, inside the 10 min life
                    continue
                _idx_build(u, ul, il)
                time.sleep(1)                               # one class at a time, leave the CPU to the requests
        except Exception as e:
            print("idx warm:", e)
        time.sleep(120)


_IDX_E = {}                                         # /api/vidsum/index/entry responses
_IDX_C = {}                                         # /api/vidsum/index responses by (lang, user, show_il, feed build)
_NEWS_SEM = threading.BoundedSemaphore(8)          # at most 8 homepage-feed responses being assembled at once (a restart makes every open page re-request it together)
NEWS_TTL = 30
NEWS_RATE = (8, 60)                                # per IP: 8 feed requests per 60 s (a page load makes 1-2)
_RATE = {}
_RATE_LOCK = threading.Lock()


def _client_ip(handler):
    h = handler.headers
    ip = (h.get("CF-Connecting-IP") or (h.get("X-Forwarded-For") or "").split(",")[0] or "").strip()
    return ip or (handler.client_address[0] if getattr(handler, "client_address", None) else "?")


def rate_limited(handler, bucket="news", limit=None):
    """True when this IP already used its quota for the bucket in the window (the request should get a 429). Admins are exempt."""
    n, win = limit or NEWS_RATE
    now = time.time()
    key = (bucket, _client_ip(handler))
    with _RATE_LOCK:
        q = [t for t in _RATE.get(key, ()) if now - t < win]
        hit = len(q) >= n
        if not hit:
            q.append(now)
        _RATE[key] = q
        if len(_RATE) > 5000:                                  # drop idle IPs
            for k in [k for k, v in _RATE.items() if not v or now - v[-1] >= win]:
                del _RATE[k]
    return hit


def news_items():
    """Every article as a feed row. Built once per NEWS_TTL seconds and shared (one build even when many requests arrive together); callers get shallow
    copies, so popping or replacing keys on a row never touches the cache."""
    c = _NEWS_C
    if c["items"] is None or time.time() - c["t"] > NEWS_TTL:
        with _NEWS_LOCK:
            if c["items"] is None or time.time() - c["t"] > NEWS_TTL:
                c["items"], c["t"] = _news_items_build(), time.time()
    return [dict(i) for i in c["items"]]


def _news_items_build():
    nd = vidsum_render.nodash
    chs = _load_ch()["channels"]
    chmap = {c["id"]: c for c in chs}
    daily_ids = {c["id"] for c in chs if c.get("cadence") == "daily"}     # daily pods own the morning slots
    nohead_ids = {c["id"] for c in chs if c.get("no_headline")}           # good but spammy sources: never a headline
    resolve = _source_resolver(chs)
    out = []
    for a in _article_index():
        sid = resolve(a)
        out.append({"slug": a["slug"], "title": nd(a["title"]), "lead": nd(a.get("lead") or a.get("standfirst") or a.get("subtitle", "")),
                    "title_en": nd(((a.get("en") or {}).get("title")) or ""), "lead_en": nd(((a.get("en") or {}).get("lead") or (a.get("en") or {}).get("standfirst")) or ""),
                    "topic": a.get("topic") or "תרבות", "topics": article_topics(a), "channel": a.get("channel", ""), "vid": a.get("vid"),
                    "source_id": sid, "image": a.get("image") or "", "kind": a.get("kind") or "yt", "daily": sid in daily_ids, "nohead": sid in nohead_ids,
                    "submitted_by": a.get("submitted_by"), "created": a.get("created"), "released": _rel(a),
                    "released_time": len((a.get("published_at") or "")) >= 19, "minutes": a["_min"] if "_min" in a else _length_min(a),
                    "ed": ([l for l in ("en",) if a.get("en")] + [l for l, e in (a.get("tr") or {}).items() if e and l != "en"]),
                    "lang": (al := audio_lang(a, chmap.get(sid))),
                    **({"afc": _origin_cc(a, chmap.get(sid))} if al == "en" else {}),
                    **({"tr": {**{l: [nd(e["title"]), nd(e.get("lead") or "")] for l, e in (a.get("trh") or {}).items() if e.get("title")},
                                **{l: [nd(e["title"]), nd(e.get("lead") or e.get("standfirst") or "")] for l, e in (a.get("tr") or {}).items()}}} if (a.get("tr") or a.get("trh")) else {}),
                    "pf": (pl := vidsum_render.platform_links(a, a.get("kind") == "rss")),
                    "pfa": {k: ap for k, ap in ((k, vidsum_render._pf_app(k, u)) for k, u in pl.items()) if ap},
                    **({"rl": pawed_bm.short_id(a["slug"])} if vidsum_render.reel_media(a) else {})})
    return out



LANG_NAMES = {"he": "Hebrew", "en": "English", "de": "German", "fr": "French", "it": "Italian", "es": "Spanish", "pt": "Portuguese", "nl": "Dutch", "ru": "Russian",
              "ar": "Arabic", "tr": "Turkish", "pl": "Polish", "ja": "Japanese", "ko": "Korean", "zh": "Chinese", "hi": "Hindi", "sv": "Swedish", "da": "Danish",
              "no": "Norwegian", "fi": "Finnish", "uk": "Ukrainian", "ro": "Romanian", "el": "Greek", "cs": "Czech", "hu": "Hungarian", "id": "Indonesian", "other": "Other"}
STAT_FRAMES = [("24h", 1), ("7d", 7), ("30d", 30), ("90d", 90), ("all", None)]


_LANG_COUNTRY = {"he": "IL", "en": "US", "es": "ES", "fr": "FR", "de": "DE", "it": "IT", "pt": "BR", "nl": "NL", "sv": "SE", "no": "NO", "pl": "PL",
                 "ru": "RU", "tr": "TR", "ja": "JP", "ko": "KR", "ar": "SA", "da": "DK", "fi": "FI", "hi": "IN", "zh": "CN"}   # mirrors ACC in vidsum_news.html


def stats_report():
    """Coverage numbers for the Stats page: what was added to Pawed (by creation time) per time frame, by source language, podcast vs video,
    translations available, and per source. All from the article index, no extra reads."""
    now = time.time()
    items = news_items()
    cut = {k: (now - d * 86400 if d else None) for k, d in STAT_FRAMES}

    def ts(i):
        for f in (i.get("created"), i.get("released")):
            if f:
                try:
                    return time.mktime(time.strptime(f[:19], "%Y-%m-%d %H:%M:%S"))
                except ValueError:
                    pass
        return 0
    tot = {k: {"articles": 0, "podcasts": 0, "videos": 0} for k, _ in STAT_FRAMES}
    by_lang, sources, trans = {}, {}, {k: {"he": 0} for k, _ in STAT_FRAMES}
    by_origin = {}
    daily = {}
    wk_now = int(now // (7 * 86400))
    origin_wk = {}                      # cc -> {weeks_ago: articles}
    origin_src = {}                     # cc -> set of sources seen in the last 12 weeks
    for i in items:
        t = ts(i)
        pod = i["kind"] == "rss"
        lang = (i.get("lang") or "other").split("-")[0].lower() or "other"
        src = (i["channel"] or "?").strip()
        langs_have = ["he"] + (["en"] if i.get("title_en") else []) + [l for l in (i.get("tr") or {}) if l not in ("he", "en")]
        sd = sources.setdefault(src, {"name": src, "kind": "podcast" if pod else "video", "lang": lang, "counts": {k: 0 for k, _ in STAT_FRAMES}, "last": ""})
        ld = by_lang.setdefault(lang, {"lang": lang, "name": LANG_NAMES.get(lang, lang), "counts": {k: 0 for k, _ in STAT_FRAMES}, "podcasts": {k: 0 for k, _ in STAT_FRAMES}})
        oc = (i.get("afc") or _LANG_COUNTRY.get(lang) or "??").upper()
        od = by_origin.setdefault(oc, {"cc": oc, "counts": {k: 0 for k, _ in STAT_FRAMES}, "podcasts": {k: 0 for k, _ in STAT_FRAMES}})
        if t and time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) > sd["last"]:
            sd["last"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
        if t and t >= now - 84 * 86400:
            wa = wk_now - int(t // (7 * 86400))
            origin_wk.setdefault(oc, {})[wa] = origin_wk.setdefault(oc, {}).get(wa, 0) + 1
            origin_src.setdefault(oc, set()).add(src)
        if t and t >= now - 60 * 86400:
            dd = daily.setdefault(time.strftime("%Y-%m-%d", time.localtime(t)), {"pod": 0, "vid": 0})
            dd["pod" if pod else "vid"] += 1
        for k, _ in STAT_FRAMES:
            if cut[k] is not None and t < cut[k]:
                continue
            tot[k]["articles"] += 1
            tot[k]["podcasts" if pod else "videos"] += 1
            ld["counts"][k] += 1
            od["counts"][k] += 1
            if pod:
                ld["podcasts"][k] += 1
                od["podcasts"][k] += 1
            sd["counts"][k] += 1
            for l in langs_have:
                if l != "he":
                    trans[k][l] = trans[k].get(l, 0) + 1
            trans[k]["he"] += 1
    days = []
    for n in range(59, -1, -1):
        d = time.strftime("%Y-%m-%d", time.localtime(now - n * 86400))
        days.append({"d": d, **(daily.get(d) or {"pod": 0, "vid": 0})})
    rl_tot = {k: {"total": 0, "video": 0, "podcast_yt": 0, "audio": 0} for k, _ in STAT_FRAMES}
    rl_day, awaiting = {}, 0
    since21 = time.strftime("%Y-%m-%d", time.localtime(now - 21 * 86400))
    for a in _article_index():
        md = vidsum_render.reel_media(a) if a.get("reels") else None
        if not md:
            if not a.get("reels") and (a.get("created") or "") >= since21 and (vidsum_render.reel_vid(a) or (a.get("kind") == "rss" and a.get("audio"))):
                awaiting += 1
            continue
        cat = "audio" if not md.get("vid") else ("podcast_yt" if a.get("kind") == "rss" else "video")
        f = (a.get("reels_at") or a.get("created") or "")[:19]
        try:
            t = time.mktime(time.strptime(f, "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            t = 0
        dd = rl_day.setdefault(time.strftime("%Y-%m-%d", time.localtime(t)) if t else "", {"video": 0, "podcast_yt": 0, "audio": 0})
        dd[cat] += 1
        for k, _ in STAT_FRAMES:
            if cut[k] is not None and t < cut[k]:
                continue
            rl_tot[k]["total"] += 1
            rl_tot[k][cat] += 1
    before = sum(sum(v.values()) for d, v in rl_day.items() if d < time.strftime("%Y-%m-%d", time.localtime(now - 59 * 86400)))
    rdays, cum = [], before
    for n in range(59, -1, -1):
        d = time.strftime("%Y-%m-%d", time.localtime(now - n * 86400))
        v = rl_day.get(d) or {"video": 0, "podcast_yt": 0, "audio": 0}
        cum += sum(v.values())
        rdays.append({"d": d, **v, "cum": cum})
    reels_stats = {"totals": rl_tot, "daily": rdays, "awaiting": awaiting, "all_time": rl_tot["all"]["total"]}
    return {"ok": True, "now": time.strftime("%Y-%m-%d %H:%M:%S"), "frames": [k for k, _ in STAT_FRAMES], "totals": tot, "reels": reels_stats,
            "by_lang": sorted(by_lang.values(), key=lambda x: -x["counts"]["all"]),
            "by_origin": sorted(by_origin.values(), key=lambda x: -x["counts"]["all"]),
            "origin_weekly": {"weeks": [time.strftime("%d/%m", time.localtime((wk_now - w) * 7 * 86400)) for w in range(11, -1, -1)],
                              "rows": sorted([{"cc": cc, "sources": len(origin_src.get(cc, ())), "w": [m.get(w, 0) for w in range(11, -1, -1)]} for cc, m in origin_wk.items()],
                                             key=lambda r: -sum(r["w"]))},
            "translations": {k: [{"lang": l, "name": LANG_NAMES.get(l, l), "count": n} for l, n in sorted(v.items(), key=lambda kv: -kv[1])] for k, v in trans.items()},
            "sources": sorted(sources.values(), key=lambda x: -x["counts"]["all"]), "daily": days,
            "note": "Added = when Pawed created the article. Podcast = RSS episode; video = YouTube episode (a podcast that publishes on YouTube counts as video)."}


def removed_topics(viewer):
    """Sections a signed-in user has switched off: every Pawed-roster source of that section is off and none of their own sources
    in that section is on. Picking even one source (roster or their own) in a section brings the section back."""
    if not viewer or viewer.get("id") == "admin-token" or viewer.get("admin"):
        return set()
    p = get_vprefs(viewer["id"])
    base, own_on = {}, set()
    chs = _load_ch()["channels"]
    for c in chs:
        v = c.get("vertical")
        if c.get("owner_id") is None:
            if geo_suites.channel_ok(c, chs):
                base.setdefault(v, []).append(c["id"])
        elif c.get("owner_id") == viewer["id"] and c["id"] not in p["hiddenBase"]:
            own_on.add(v)
    return {v for v, ids in base.items() if v in TOPICS and v not in own_on and all(p["hideBase"] or i in p["hiddenBase"] for i in ids)}


# ------------------------------------------------- users: prefs + visibility ---
MAX_USER_SOURCES = 40
USER_DAILY_VIDEOS = 8


def _vdb():
    c = multiuser.db()
    c.execute("CREATE TABLE IF NOT EXISTS vidsum_prefs(user_id TEXT PRIMARY KEY, hide_base INTEGER DEFAULT 0, "
              "hide_name INTEGER DEFAULT 0, muted TEXT DEFAULT '[]')")
    for ddl in ("ALTER TABLE vidsum_prefs ADD COLUMN hidden_base TEXT DEFAULT '[]'", "ALTER TABLE vidsum_prefs ADD COLUMN lang TEXT DEFAULT ''",
                "ALTER TABLE vidsum_prefs ADD COLUMN platform TEXT DEFAULT ''", "ALTER TABLE vidsum_prefs ADD COLUMN home_geo TEXT DEFAULT ''",
                "ALTER TABLE vidsum_prefs ADD COLUMN content_geo TEXT DEFAULT ''", "ALTER TABLE vidsum_prefs ADD COLUMN content_geos TEXT DEFAULT ''"):
        try:
            c.execute(ddl)
        except Exception:
            pass                                  # column already there
    return c


def _rdb():
    c = multiuser.db()
    c.execute("CREATE TABLE IF NOT EXISTS vidsum_ratings(user_id TEXT NOT NULL, slug TEXT NOT NULL, source_id TEXT DEFAULT '', "
              "rating INTEGER NOT NULL, ts TEXT DEFAULT '', PRIMARY KEY(user_id, slug))")
    return c


def get_rating(uid, slug):
    with _rdb() as c:
        r = c.execute("SELECT rating FROM vidsum_ratings WHERE user_id=? AND slug=?", (uid, slug)).fetchone()
    return int(r["rating"]) if r else 0


def source_plus(uid):
    """{source_id: number of articles of that source the user gave a thumbs up}. The meaning of the score comes later."""
    if not uid:
        return {}
    with _rdb() as c:
        return {r["source_id"]: r["n"] for r in c.execute(
            "SELECT source_id, COUNT(*) n FROM vidsum_ratings WHERE user_id=? AND rating=1 AND source_id<>'' GROUP BY source_id", (uid,)).fetchall()}


def rate_article(uid, slug, rating, remove_source=False):
    """rating 1 = thumbs up (toggles off when sent again), -1 = thumbs down; remove_source switches the article's podcast off for this user."""
    a = _article_file(slug)
    if not a:
        raise ValueError("unknown article")
    sid = str(a.get("source_id") or "")
    cur = get_rating(uid, slug)
    new = 0 if (rating == 1 and cur == 1) else rating
    removed = None
    if remove_source:
        ch = next((c for c in _load_ch()["channels"] if c["id"] == sid), None)
        if not ch:
            raise ValueError("this episode is not tied to a podcast in your list")
        p = get_vprefs(uid)
        if sid not in p["hiddenBase"]:                       # same switch-off the Sources page uses, so it can be turned back on there
            set_vprefs(uid, {"hiddenBase": p["hiddenBase"] + [sid]})
        removed = ch["name"]
    with _rdb() as c:
        if new == 0:
            c.execute("DELETE FROM vidsum_ratings WHERE user_id=? AND slug=?", (uid, slug))
        else:
            c.execute("INSERT OR REPLACE INTO vidsum_ratings(user_id,slug,source_id,rating,ts) VALUES(?,?,?,?,?)",
                      (uid, slug, sid, new, time.strftime("%Y-%m-%d %H:%M:%S")))
    return {"rating": new, "removed": removed, "plus": source_plus(uid).get(sid, 0)}


# ------------------------------------------------- short links + bookmarks ---
_SID_MAP = {"n": -1, "m": {}}


def slug_for_sid(sid):
    """/a/<8 chars> -> article slug (map rebuilt when the article count changes)."""
    idx = _article_index()
    if _SID_MAP["n"] != len(idx):
        _SID_MAP["m"] = {pawed_bm.short_id(a["slug"]): a["slug"] for a in idx}
        _SID_MAP["n"] = len(idx)
    return _SID_MAP["m"].get(sid)


def _bm_db():
    c = multiuser.db()
    c.execute("CREATE TABLE IF NOT EXISTS vidsum_bookmarks(user_id TEXT PRIMARY KEY, ids TEXT DEFAULT '[]')")
    return c


def get_bookmarks(uid):
    with _bm_db() as c:
        r = c.execute("SELECT ids FROM vidsum_bookmarks WHERE user_id=?", (uid,)).fetchone()
    try:
        return json.loads((r["ids"] if r else None) or "[]")
    except ValueError:
        return []


def set_bookmarks(uid, ids):
    out, seen = [], set()
    for x in ids or []:
        x = str(x)
        if re.fullmatch(r"[0-9a-z]{8}", x) and x not in seen:
            seen.add(x); out.append(x)
    out = out[-2000:]
    with _bm_db() as c:
        c.execute("INSERT INTO vidsum_bookmarks(user_id,ids) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET ids=excluded.ids", (uid, json.dumps(out)))
    return out


def _real_user(user):
    return user if user and user.get("id") and user.get("id") != "admin-token" else None


def get_vprefs(uid):
    with _vdb() as c:
        r = c.execute("SELECT * FROM vidsum_prefs WHERE user_id=?", (uid,)).fetchone()
    if not r:
        return {"hideBase": False, "hideName": False, "muted": [], "hiddenBase": [], "lang": "", "platform": "", "homeGeo": "", "contentGeo": "", "contentGeos": []}
    try:
        muted = json.loads(r["muted"] or "[]")
    except ValueError:
        muted = []
    try:
        hidden_base = json.loads(r["hidden_base"] or "[]")
    except (ValueError, IndexError, KeyError):
        hidden_base = []
    try:
        lang = r["lang"] or ""
    except (IndexError, KeyError):
        lang = ""
    try:
        platform = r["platform"] or ""
    except (IndexError, KeyError):
        platform = ""
    try:
        home_geo, content_geo = r["home_geo"] or "", r["content_geo"] or ""
    except (IndexError, KeyError):
        home_geo = content_geo = ""
    try:
        geos = [g for g in (r["content_geos"] or "").split(",") if g in geo_suites.GEOS]
    except (IndexError, KeyError):
        geos = []
    return {"hideBase": bool(r["hide_base"]), "hideName": bool(r["hide_name"]), "muted": muted, "hiddenBase": hidden_base, "lang": lang, "platform": platform,
            "homeGeo": home_geo, "contentGeo": content_geo, "contentGeos": geos}


def set_vprefs(uid, req):
    p = get_vprefs(uid)
    if "hideBase" in req:
        p["hideBase"] = bool(req["hideBase"])
    if "hideName" in req:
        p["hideName"] = bool(req["hideName"])
    if isinstance(req.get("muted"), list):
        p["muted"] = [str(x)[:40] for x in req["muted"]][:200]
    if isinstance(req.get("hiddenBase"), list):
        p["hiddenBase"] = [str(x)[:80] for x in req["hiddenBase"]][:300]
    if req.get("lang") in pawed_i18n.UI_LANGS:
        p["lang"] = req["lang"]
    if req.get("platform") in ("youtube", "spotify", "apple", "rss"):
        p["platform"] = req["platform"]
    if isinstance(req.get("contentGeos"), list):         # content origin: any number of regions, saved per user
        p["contentGeos"] = list(dict.fromkeys(g for g in (geo_suites.norm(x) for x in req["contentGeos"]) if g))
    with _vdb() as c:
        c.execute("INSERT INTO vidsum_prefs(user_id,hide_base,hide_name,muted,hidden_base,lang,platform,home_geo,content_geo,content_geos) VALUES(?,?,?,?,?,?,?,?,?,?) "
                  "ON CONFLICT(user_id) DO UPDATE SET hide_base=excluded.hide_base, hide_name=excluded.hide_name, muted=excluded.muted, "
                  "hidden_base=excluded.hidden_base, lang=excluded.lang, platform=excluded.platform, home_geo=excluded.home_geo, content_geo=excluded.content_geo, content_geos=excluded.content_geos",
                  (uid, int(p["hideBase"]), int(p["hideName"]), json.dumps(p["muted"]), json.dumps(p["hiddenBase"]), p.get("lang") or "", p.get("platform") or "",
                   p.get("homeGeo") or "", p.get("contentGeo") or "", ",".join(p.get("contentGeos") or [])))
    return p


def viewer_country(handler):
    """Two-letter country of the visitor from Cloudflare's CF-IPCountry header ('' when unknown, e.g. direct hits or Tor)."""
    g, explicit = geo_suites.ctx()
    if explicit and g:                                  # ?geo=brazil / the pawed_geo cookie stand in for the visitor's IP
        return geo_suites.GEOS[g][0]
    c = (handler.headers.get("CF-IPCountry") or "").strip().upper()
    return c if len(c) == 2 and c.isalpha() and c not in ("XX", "T1") else ""


def viewer_platform(handler, user=None):
    """Preferred listening platform: the signed-in user's saved one, else the pawed_platform cookie a guest set on Resources."""
    if user and user.get("id") != "admin-token":
        pl = get_vprefs(user["id"]).get("platform") or ""
        if pl:
            return pl
    m = re.search(r"(?:^|;\s*)pawed_platform=(youtube|spotify|apple|rss)\b", handler.headers.get("Cookie") or "")
    return m.group(1) if m else ""


def explicit_lang(handler, qs=None):
    """The language the visitor chose themselves: ?lang=, the signed-in user's saved flag, the pawed_lang cookie. '' if never chosen."""
    q = ((qs or {}).get("lang") or [""])[0]
    if q in pawed_i18n.UI_LANGS:
        return q
    try:
        u = current_user(handler)
        if u and u.get("id") != "admin-token":
            l = get_vprefs(u["id"]).get("lang")
            if l in pawed_i18n.UI_LANGS:
                return l
    except Exception:
        pass
    m = re.search(r"(?:^|;\s*)pawed_lang=(he|en|de|fr|it|es|pt|nl)\b", handler.headers.get("Cookie") or "")
    return m.group(1) if m else ""


def default_lang(handler):
    """No choice made yet: the language of the visitor's detected country (Hebrew for Israel); unknown or unresolved country: English."""
    cc = viewer_country(handler)
    if not cc:
        return "en"
    if cc == "IL":
        return "he"
    return geo_suites.GEOS[geo_suites.CC2SLUG[cc]][4] if cc in geo_suites.CC2SLUG else "en"


def request_lang(handler, qs=None):
    return explicit_lang(handler, qs) or default_lang(handler)


def show_il(handler, qs=None, user=None):
    """Israeli (Hebrew-audio) content: shown to visitors in Israel, to admins, and to anyone who picked the Israeli flag."""
    if user and user.get("admin"):
        return True
    cc = viewer_country(handler)
    if cc == "IL":
        return True
    return explicit_lang(handler, qs) == "he"          # unknown / unresolved country: the US set, no Hebrew unless chosen


def _hidden_names():
    with _vdb() as c:
        return {r["user_id"] for r in c.execute("SELECT user_id FROM vidsum_prefs WHERE hide_name=1")}


def _viewer(handler):
    u = current_user(handler)
    if not u or u.get("id") == "admin-token":
        return u
    return u


_REQ = threading.local()


def _roster_cookie(handler, any_=False):
    """A signed-out visitor's chosen Pawed sources, kept in the pawed_roster cookie by the topics picker: {"only": 1, "ids": [...]}"""
    try:
        from multiuser import parse_cookies
        raw = parse_cookies(handler.headers.get("Cookie")).get("pawed_roster")
        if not raw:
            return None
        d = json.loads(urllib.parse.unquote(raw))
        if (d.get("only") or any_) and isinstance(d.get("ids"), list):
            return {str(x)[:80] for x in d["ids"][:300]}
    except Exception:
        pass
    return None


def _visible_source_ids(viewer):
    """Source ids a viewer sees (None = no filtering, admins only). A user's own sources are private to them; the Pawed roster
    (owner None) is shown to everyone unless the signed-in viewer hid it whole or per source."""
    if viewer and (viewer.get("id") == "admin-token" or (viewer.get("admin") and not geo_suites.ctx()[1])):
        return None                                                     # admins see the whole roster unless they preview a geo
    p = get_vprefs(viewer["id"]) if viewer and viewer.get("id") != "admin-token" else {"hideBase": False, "hiddenBase": [], "muted": []}
    out = set()
    chs = _load_ch()["channels"]
    mine = None if viewer else getattr(_REQ, "roster", None)          # signed out: the roster from the cookie, if they made one
    if mine:
        return {c["id"] for c in chs if c.get("owner_id") is None and c["id"] in mine and geo_suites.channel_ok(c, chs)}
    for c in chs:
        owner = c.get("owner_id")
        if viewer and owner == viewer["id"]:
            if c["id"] not in p["hiddenBase"]:             # a user can switch one of their own sources off without deleting it
                out.add(c["id"])
        elif owner is None and not p["hideBase"] and c["id"] not in p["hiddenBase"] and geo_suites.channel_ok(c, chs):
            out.add(c["id"])
    return out


def _can_edit_source(c, user):
    return bool(user and (user.get("admin") or (c.get("owner_id") and c.get("owner_id") == user.get("id"))))


# ------------------------------------------------------- channel watcher ---
CH_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_channels.json")
_CH_IO = threading.Lock()
WATCH_DAILY_CAP = int(os.environ.get("VIDSUM_WATCH_DAILY_CAP", "300"))   # was 120: expected load is ~125/day, so a backlog could never drain
SERVER_PODCAST_MAX_MIN = int(os.environ.get("VIDSUM_PODCAST_MAX_MIN", "40"))   # podcast episodes longer than this are transcribed by the Mac (Whisper), not Gemini audio


def _used_today(d, today, owner=None):
    """Distinct episodes the watchers submitted today (not log lines: a repeated line must not eat the daily cap)."""
    return len({e.get("vid") for e in d["log"] if e.get("day") == today and e.get("kind") == "submit" and not e.get("first")
                and (owner is None or e.get("owner") == owner)})
WATCH_EVERY_S = 3 * 3600
_UA = {"User-Agent": "Mozilla/5.0 (jarcud-vidsum)", "Accept-Language": "en"}


LANGS = {"he": "עברית", "en": "English", "other": "אחר"}
_SEED = {  # url / language / vertical for sources subscribed before the sources table existed
    "UCkfjrjH3vuHaM_Pa_MMSi5Q": ("https://www.youtube.com/@DanielDushi", "he", "תרבות"),
    "UCMjZQzhn3nt7aJIHfYdjc9g": ("https://www.youtube.com/@NadavEyal", "he", "פוליטיקה"),
    "PLZPgleW4baxpCtioKMLwGfWxeUUIuZi49": ("https://www.youtube.com/playlist?list=PLZPgleW4baxpCtioKMLwGfWxeUUIuZi49", "he", "פוליטיקה"),
    "UCwywdccdYsNS_Cs6tS0U_dg": ("https://www.youtube.com/@TrashTechNews", "he", "טכנולוגיה"),
}


def _load_ch():
    d = None
    for attempt in range(4):                       # a concurrent save may be mid-rename: retry before believing the file is gone
        try:
            with open(CH_PATH, encoding="utf-8") as f:
                d = json.load(f)
            break
        except FileNotFoundError:
            if attempt == 3 and not os.path.exists(CH_PATH):
                d = {"channels": [], "log": []}    # genuinely never written yet
        except ValueError:
            pass
        time.sleep(0.05)
    if d is None:
        raise RuntimeError("vidsum_channels.json unreadable; refusing to treat it as empty")   # never let a failed read become an empty save
    d.setdefault("channels", [])
    d.setdefault("log", [])
    for c in d["channels"]:
        if c.get("vertical") in TOPIC_ALIAS:
            c["vertical"] = TOPIC_ALIAS[c["vertical"]]
        url, lang, vert = _SEED.get(c["id"], (None, "he", "תרבות"))
        if c["id"].startswith("pending-"):
            c.setdefault("url", "")
        else:
            c.setdefault("url", url or (f"https://www.youtube.com/channel/{c['id']}" if c["id"].startswith("UC")
                                        else f"https://www.youtube.com/playlist?list={c['id']}"))
        c.setdefault("language", lang)
        c.setdefault("vertical", vert)
    return d


def _save_ch(d):
    d["log"] = d["log"][-60:]
    with _CH_IO:                                   # one writer at a time, each with its own temp file (a shared .tmp lost the registry on 2026-11-07)
        if not d.pop("_geos_write", False):        # watchers save a snapshot loaded minutes ago: keep the geo tags on disk (only geo_suites sets _geos_write)
            try:
                with open(CH_PATH, encoding="utf-8") as f:
                    cur = {c["id"]: c.get("geos") for c in json.load(f).get("channels", [])}
                for c in d.get("channels", []):
                    if c.get("id") in cur:
                        if cur[c["id"]]:
                            c["geos"] = cur[c["id"]]
                        else:
                            c.pop("geos", None)
            except (OSError, ValueError):
                pass
        tmp = f"{CH_PATH}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, CH_PATH)


def _http(url, timeout=20):
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _feed_url(fid):
    return ("https://www.youtube.com/feeds/videos.xml?playlist_id=" if not fid.startswith("UC")
            else "https://www.youtube.com/feeds/videos.xml?channel_id=") + fid


def _is_youtube_ref(ref):
    ref = (ref or "").strip()
    if not ref.startswith("http"):
        return ref.startswith("@") or bool(re.match(r"UC[\w-]{22}$", ref))
    host = (urllib.parse.urlparse(ref).hostname or "").lower()
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def resolve_channel(ref):
    """channel URL / @handle / UC… id / playlist URL (list=PL…) -> (feed_id, name)"""
    ref = ref.strip()
    if ref.startswith("http"):
        host = (urllib.parse.urlparse(ref).hostname or "").lower()
        if not (host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")):
            raise ValueError("only YouTube channel or playlist links are allowed")
    pl = re.search(r"[?&]list=([\w-]+)", ref) or re.search(r"youtube\.com/show/VL(PL[\w-]+)", ref)    # a /show/ page is a playlist: VL + its id
    if pl:
        feed = _http(_feed_url(pl.group(1)))
        n = re.search(r"<title>([^<]+)</title>", feed)
        return pl.group(1), _html.unescape(n.group(1)) if n else pl.group(1)
    m = re.search(r"(UC[\w-]{22})", ref)
    if m:
        cid = m.group(1)
    else:
        if ref.startswith("@"):
            ref = "https://www.youtube.com/" + ref
        if not ref.startswith("http"):
            ref = "https://www.youtube.com/@" + ref
        try:
            html = _http(ref.split("?")[0])
        except urllib.error.HTTPError as e:
            raise ValueError(f"YouTube could not open this link (HTTP {e.code}). Use a channel link (youtube.com/@name) or a playlist link (youtube.com/playlist?list=...)")
        m = (re.search(r'"channelId":"(UC[\w-]{22})"', html) or re.search(r'channel_id=(UC[\w-]{22})', html)
             or re.search(r'youtube\.com/channel/(UC[\w-]{22})', html))
        if not m:
            raise RuntimeError("could not resolve channel id")
        cid = m.group(1)
    feed = _http(_feed_url(cid))
    n = re.search(r"<title>([^<]+)</title>", feed)
    return cid, _html.unescape(n.group(1)) if n else cid


def _is_short(vid):
    class NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        op = urllib.request.build_opener(NoRedir)
        op.open(urllib.request.Request(f"https://www.youtube.com/shorts/{vid}", headers=_UA, method="HEAD"), timeout=15)
        return True            # 200 = it is a Short
    except urllib.error.HTTPError as e:
        return e.code not in (301, 302, 303, 307, 308) and e.code == 200
    except Exception:
        return False


def watch_once():
    """Look at every channel feed; summarize videos published after the channel was added."""
    d = _load_ch()
    today = time.strftime("%Y-%m-%d")
    used = _used_today(d, today)
    for ch in d["channels"]:
        if ch["id"].startswith("pending-") or ch.get("kind") == "rss":     # name only (not valid yet) / podcast feeds have their own loop
            continue
        try:
            feed = _http(_feed_url(ch["id"]))
        except Exception as e:
            ch["error"] = str(e)[:120]
            continue
        ch["error"] = ""
        ch["checked"] = time.strftime("%Y-%m-%d %H:%M:%S")
        seen = set(ch.setdefault("seen", []))
        entries = re.findall(r"<entry>.*?</entry>", feed, re.S)
        for ent in reversed(entries):                       # oldest first
            vm = re.search(r"<yt:videoId>([\w-]{11})</yt:videoId>", ent)
            pm = re.search(r"<published>([^<]+)</published>", ent)
            if not vm or not pm:
                continue
            vid, pub = vm.group(1), pm.group(1)
            if vid in seen:
                continue
            if (pub[:19].replace("T", " ") < ch["added"][:19] and not ch.get("backfill")) or pub[:19].replace("T", " ") < time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 7 * 86400)):
                seen.add(vid)                                # older than the subscription, or older than 7 days: ignore
                continue
            if used >= WATCH_DAILY_CAP:
                break
            if ch.get("owner_id"):
                owner_used = _used_today(d, today, ch["owner_id"])
                if owner_used >= USER_DAILY_VIDEOS:
                    continue
            if _is_short(vid):
                seen.add(vid)
                continue
            tm = re.search(r"<title>([^<]*)</title>", ent)
            if tm and find_duplicate(_html.unescape(tm.group(1)), vid, ch["id"], ch.get("name"), pub):
                seen.add(vid)                                # same episode re-uploaded: already has an article
                log(f"vidsum watcher: {ch['name']} -> {vid} skipped (duplicate of an existing article)")
                continue
            code, payload = submit(f"https://www.youtube.com/watch?v={vid}", True, "luna", ch["id"])
            seen.add(vid)
            if code in (200, 202):
                used += 1
                d["log"].append({"day": today, "kind": "submit", "vid": vid, "channel": ch["name"], "owner": ch.get("owner_id"),
                                 "at": time.strftime("%H:%M:%S")})
                log(f"vidsum watcher: {ch['name']} -> {vid} ({payload.get('status')})")
        ch["seen"] = sorted(seen)[-200:]
        if ch.get("backfill") and all(m in seen for m in re.findall(r"<yt:videoId>([\w-]{11})</yt:videoId>", feed)):
            ch["backfill"] = False
    _save_ch(d)


RSS_EVERY_S = 20 * 60


def _submit_rss(ch, it):
    """Queue one podcast episode for the Mac relay (download audio + Whisper). -> True if queued."""
    vid = vidsum_feeds.episode_id(it)
    if _find_by_vid(vid):
        return True
    with LOCK:
        jobs = _load_jobs()
        cur = jobs.get(vid)
        if cur and cur.get("status") in ("queued", "running", "needs_transcript", "parked"):
            return True
        if sum(1 for j in jobs.values() if j.get("status") == "needs_transcript") >= MAX_WAITING:
            return False
        jobs[vid] = {"status": "needs_transcript", "engine": "luna", "public": False, "source": ch["id"], "kind": "rss",
                     "audio": it["audio"], "title": it["title"], "channel": ch["name"], "duration": it["duration"],
                     "published_at": it["published_at"], "page": it["link"], "image": it["image"],
                     "description": it["description"], "language": ch.get("language") or "he",
                     "submitted": time.strftime("%Y-%m-%d %H:%M:%S")}
        _save_jobs(jobs)
    return True


def watch_rss():
    """Podcast-feed sources: queue episodes published after the source was added (the newest one right away on a new source).
    Fair share: the pass first collects every source's new episodes, then submits them round-robin (one per source per round, newest first),
    so the daily cap can no longer be eaten by the first prolific shows in the list. The day's count is kept in d["rss_day"] because
    d["log"] is trimmed to 60 lines and under-counted."""
    d = _load_ch()
    today = time.strftime("%Y-%m-%d")
    cnt = d.get("rss_day") if isinstance(d.get("rss_day"), dict) else {}
    if cnt.get("day") != today:
        cnt = {"day": today, "n": 0}
    used = max(_used_today(d, today), cnt["n"])
    queues, seens = [], {}
    for ch in d["channels"]:
        if ch.get("kind") != "rss":
            continue
        try:
            feed = vidsum_feeds.parse_feed(vidsum_feeds.fetch(ch["feed_url"]))
        except Exception as e:
            ch["error"] = str(e)[:120]
            continue
        ch["error"] = ""
        ch["checked"] = time.strftime("%Y-%m-%d %H:%M:%S")
        seen = set(ch.setdefault("seen", []))
        seens[ch["id"]] = (ch, seen)
        items = feed["items"]
        n_latest = int(ch.pop("take_latest", 0) or 0)
        if n_latest and items:                               # new subscription: the latest N episodes (if recent), nothing older
            cut7 = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 7 * 86400))   # episodes older than 7 days are never taken
            fresh = sorted([i for i in items if i["published_at"] and i["published_at"].replace("T", " ").replace("Z", "")[:19] >= cut7], key=lambda i: i["published_at"], reverse=True)
            first = fresh[:n_latest]
            for i in items:
                if not any(i is f for f in first):
                    seen.add(vidsum_feeds.episode_id(i))
            for it in first:                                 # a new source's first episodes never use up the daily caps
                eid = vidsum_feeds.episode_id(it)
                if _submit_rss(ch, it):
                    seen.add(eid)
                    if not any(e.get("vid") == eid and e.get("day") == today for e in d["log"]):
                        d["log"].append({"day": today, "kind": "submit", "vid": eid, "channel": ch["name"], "owner": ch.get("owner_id"), "first": True,
                                         "at": time.strftime("%H:%M:%S")})
                        log(f"vidsum rss: {ch['name']} -> {it['title'][:60]} ({eid})")
            continue
        todo = []
        for it in items:
            eid = vidsum_feeds.episode_id(it)
            if eid in seen:
                continue
            pub = (it["published_at"] or "").replace("T", " ").replace("Z", "")
            if (pub and pub < ch["added"][:19] and not ch.get("backfill")) or (it["duration"] or 999) < 150 \
                    or (pub and pub[:19] < time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - 7 * 86400))):       # nothing older than 7 days, backfill or not
                seen.add(eid)
                continue
            todo.append((pub, eid, it))
        if todo:
            todo.sort(key=lambda t: t[0], reverse=True)       # newest first: with a backlog the site catches up from today backwards
            queues.append((ch, [(eid, it) for _, eid, it in todo]))
    queues.sort(key=lambda cq: (cq[0].get("last_sub", 0), random.random()))     # longest-unserved source first: with the cap hit every day, list order starved the sources added last (JP/KR/NO/FI/SE/NL/ZH ingested nothing for 9 days)
    for ch, q in queues:                                      # Hebrew sources are the core product: never held back by the daily cap, and not counted against it
        if (ch.get("language") or "he") != "he" or ch.get("owner_id"):
            continue
        for eid, it in list(q):
            if _submit_rss(ch, it):
                seens[ch["id"]][1].add(eid)
                q.remove((eid, it))
                if not any(e.get("vid") == eid and e.get("day") == today for e in d["log"]):
                    d["log"].append({"day": today, "kind": "submit", "vid": eid, "channel": ch["name"], "owner": None, "first": True, "he": True,
                                     "at": time.strftime("%H:%M:%S")})
                    log(f"vidsum rss: {ch['name']} -> {it['title'][:60]} ({eid}) [he, outside cap]")
    rnd = 0
    while used < WATCH_DAILY_CAP and any(len(q) > rnd for _, q in queues):
        for ch, q in queues:
            if rnd >= len(q):
                continue
            if used >= WATCH_DAILY_CAP:
                break
            eid, it = q[rnd]
            if ch.get("owner_id") and _used_today(d, today, ch["owner_id"]) >= USER_DAILY_VIDEOS:
                continue
            if _submit_rss(ch, it):
                ch["last_sub"] = time.time()
                seens[ch["id"]][1].add(eid)
                used += 1
                cnt["n"] += 1
                if not any(e.get("vid") == eid and e.get("day") == today for e in d["log"]):
                    d["log"].append({"day": today, "kind": "submit", "vid": eid, "channel": ch["name"], "owner": ch.get("owner_id"), "first": False,
                                     "at": time.strftime("%H:%M:%S")})
                    log(f"vidsum rss: {ch['name']} -> {it['title'][:60]} ({eid})")
        rnd += 1
    for ch, seen in seens.values():
        ch["seen"] = sorted(seen)[-400:]
    d["rss_day"] = cnt
    _save_ch(d)


def purge_stale_jobs(days=7):
    """Drop waiting jobs (not running ones) that a feed watcher queued for an episode released more than `days` days ago. Jobs a person submitted by hand
    (no source) are never touched. -> number dropped."""
    cut = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() - days * 86400))
    n = 0
    with LOCK:
        jobs = _load_jobs()
        for vid in list(jobs):
            j = jobs[vid]
            pa = (j.get("published_at") or "").replace("T", " ").replace("Z", "")[:19]
            if j.get("source") and j.get("status") in ("needs_transcript", "queued", "failed", "no_captions") and pa and pa < cut and not j.get("priority"):
                log(f"vidsum purge: dropped stale queued episode {vid} ({pa[:10]}) {str(j.get('title'))[:60]}")
                del jobs[vid]
                n += 1
        if n:
            _save_jobs(jobs)
    return n


def _rss_loop():
    time.sleep(120)
    while True:
        try:
            purge_stale_jobs()
            watch_rss()
        except Exception as e:
            log(f"vidsum rss watcher error: {str(e)[:200]}")
        time.sleep(RSS_EVERY_S)


def _watch_loop():
    time.sleep(90)
    while True:
        try:
            watch_once()
        except Exception as e:
            log(f"vidsum watcher error: {str(e)[:200]}")
        time.sleep(WATCH_EVERY_S)



# ------------------------------------------- server-side YouTube (optional: YOUTUBE_API_KEY + SUPADATA_API_KEY) ---
import ytserver


def yt_api_watch():
    """Discovery without the Mac: list each YouTube source's latest videos via the Data API and apply the same rules as the relay."""
    if not ytserver.api_enabled():
        return
    n, tot = 0, {"submitted": 0, "skipped": 0, "deferred": 0}
    for ch in _load_ch()["channels"]:
        if ch.get("kind") == "rss" or ch["id"].startswith("pending-") or not re.fullmatch(r"(UC|PL|UU|OL|FL)[\w-]{10,}", ch["id"]):
            continue
        try:
            items = ytserver.list_videos(ch["id"], 10)
        except Exception as e:
            log(f"vidsum yt-api list failed for {ch['name']}: {str(e)[:120]}")
            continue
        if items:
            r = relay_discovered({"source_id": ch["id"], "items": items})
            for k in tot:
                tot[k] += r.get(k, 0)
        n += 1
    log(f"vidsum yt-api pass: {n} sources, submitted {tot['submitted']}, skipped {tot['skipped']}, deferred {tot['deferred']}")


def discover_now(source_id):
    """A source was just added: list its latest videos right away (Data API) instead of waiting for the next 10-minute pass."""
    def work():
        try:
            if ytserver.api_enabled():
                items = ytserver.list_videos(source_id, 10)
                if items:
                    relay_discovered({"source_id": source_id, "items": items})
                    for _ in range(12):                                     # a minute or two of quick passes for the rate-limited stragglers
                        if not server_captions_once():
                            break
                        time.sleep(10)
        except Exception as e:
            log(f"vidsum discover_now {source_id}: {str(e)[:160]}")
    threading.Thread(target=work, daemon=True).start()


def server_captions_once(limit=6):
    """Fetch captions for waiting YouTube jobs through the caption service (up to 3 at a time); anything it cannot do stays for the Mac."""
    if not ytserver.captions_enabled():
        return 0
    todo = []
    with LOCK:
        jobs = _load_jobs()
        for v, j in sorted(jobs.items(), key=lambda kv: (0 if kv[1].get("priority") else 1, kv[1].get("submitted", ""))):
            if j.get("status") == "needs_transcript" and j.get("kind") != "rss" and not re.fullmatch(r"r[0-9a-f]{10}", v) and time.time() >= j.get("srv_next", 0) \
                    and not (j.get("srv_claim") and time.time() - j["srv_claim"] < 240):
                j["srv_claim"] = time.time()
                todo.append(v)
                if len(todo) >= limit:
                    break
        _save_jobs(jobs)

    def one(vid):
        try:
            _event(vid, "fetching", "caption service", _load_jobs().get(vid, {}))
            c = ytserver.captions(vid)
            relay_transcript({"vid": vid, **c})
        except ytserver.NoCaptions as e:
            if str(e) == "video not found or private":          # gone from YouTube (deleted / private): retrying can never work
                _set_job(vid, status="unavailable", error=str(e)[:200], srv_claim=0)
                log(f"vidsum {vid} unavailable on YouTube, no more retries")
            else:                                               # no captions on YouTube: the Mac downloads the audio and transcribes it (Whisper)
                _set_job(vid, status="needs_transcript", no_caps=True, error="", srv_claim=0, srv_next=time.time() + 10 ** 9)
                _event(vid, "queued", "no captions, audio goes to Whisper on the Mac", _load_jobs().get(vid, {}))
        except ytserver.RateLimited as e:                                   # the service allows only a few requests per second: try again shortly
            _set_job(vid, srv_claim=0, srv_next=time.time() + e.after)
        except RuntimeError as e:
            if str(e).startswith("too short"):
                _set_job(vid, status="no_captions", error=str(e)[:200], srv_claim=0)
            else:
                log(f"vidsum server captions {vid}: {str(e)[:160]}")
                _set_job(vid, srv_claim=0, srv_next=time.time() + 300)       # leave it to the Mac meanwhile
        except Exception as e:
            log(f"vidsum server captions {vid} error: {str(e)[:160]}")
            _set_job(vid, srv_claim=0, srv_next=time.time() + 300)

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as ex:
        list(ex.map(one, todo))
    return len(todo)


def _yt_api_loop():
    time.sleep(150)
    while True:
        try:
            yt_api_watch()
        except Exception as e:
            log(f"vidsum yt-api watcher error: {str(e)[:200]}")
        time.sleep(10 * 60)


def _server_captions_loop():
    time.sleep(60)
    while True:
        try:
            busy = server_captions_once()
        except Exception as e:
            busy = 0
            log(f"vidsum server captions loop error: {str(e)[:200]}")
        time.sleep(10 if busy else 30)


def _migrate_lifestyle():
    """2026-11-18: the Lifestyle section was merged into Health; rewrite the stored articles once."""
    n = 0
    try:
        names = [x for x in os.listdir(ART_DIR) if x.endswith(".json")]
    except OSError:
        return
    for x in names:
        pth = os.path.join(ART_DIR, x)
        try:
            with open(pth, encoding="utf-8") as f:
                a = json.load(f)
            if a.get("topic") not in TOPIC_ALIAS and not any(t in TOPIC_ALIAS for t in (a.get("topics") or [])):
                continue
            a["topics"] = _clean_topics(a.get("topics"), a.get("topic"))
            a["topic"] = TOPIC_ALIAS.get(a.get("topic"), a.get("topic"))
            tmp = pth + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(a, f, ensure_ascii=False)
            os.replace(tmp, pth)
            n += 1
        except Exception as e:
            log(f"vidsum lifestyle migration {x}: {str(e)[:100]}")
    with LOCK:
        d = _load_ch()
        _save_ch(d)                                   # _load_ch already mapped the sources' verticals
    log(f"vidsum lifestyle -> health: {n} articles migrated")


_CPU = {"prev": {}, "hist": [], "t": 0.0, "peak": {}, "exited": {}, "routes": {}, "proc": 0.0, "since": time.time()}
_CPU_LOCK = threading.Lock()
_CPU_TICK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def _thread_label(t, frames):
    """A readable name for a thread: web requests grouped, background loops named by the module + function they run."""
    if "process_request_thread" in t.name:
        return "web requests"
    f = frames.get(t.ident)
    bottom = []
    while f:
        bottom.append(f)
        f = f.f_back
    for fr in reversed(bottom):                           # the first frame past threading's own bootstrap
        mod = os.path.basename(fr.f_code.co_filename)
        if mod != "threading.py" and fr.f_code.co_name != "counted":      # counted = the CPU wrapper round every thread
            return "%s:%s" % (mod.replace(".py", ""), fr.f_code.co_name)
    return t.name


def _count_exited_threads():
    """A thread that starts and ends between two samples (a web request, one article) is invisible to /proc sampling: add its CPU when it ends."""
    run = threading.Thread.run

    def counted(self):
        target = getattr(self, "_target", None)
        name = getattr(target, "__name__", "") or type(self).__name__
        try:
            run(self)
        finally:
            used = time.thread_time() - _CPU["prev"].pop(self.native_id, 0.0)
            label = "web requests" if name == "process_request_thread" else "%s:%s" % (getattr(target, "__module__", "?"), name)
            if used > 0:
                with _CPU_LOCK:
                    _CPU["exited"][label] = _CPU["exited"].get(label, 0.0) + used
    threading.Thread.run = counted


def cpu_route(path, secs, bot):
    """CPU one web request took, grouped by route and by bot or person (app.py calls it after every request)."""
    parts = path.split("?")[0].split("/")
    n = 4 if parts[1:2] == ["api"] else 3 if parts[1:2] == ["vidsum"] else 2
    key = ("bot " if bot else "") + "/".join(parts[:n]) + ("/*" if len(parts) > n else "")
    with _CPU_LOCK:
        if key not in _CPU["routes"] and len(_CPU["routes"]) >= 300:
            key = "other"
        row = _CPU["routes"].setdefault(key, [0.0, 0])
        row[0] += secs
        row[1] += 1


def _cpu_sample():
    """CPU seconds used per thread since the last sample (Linux /proc), grouped by label."""
    now = time.time()
    frames = sys._current_frames()
    cur, by_id = {}, {t.native_id: t for t in threading.enumerate()}
    for tid, t in by_id.items():
        try:
            with open("/proc/self/task/%s/stat" % tid) as f:
                parts = f.read().rsplit(")", 1)[1].split()
            cur[tid] = (int(parts[11]) + int(parts[12])) / _CPU_TICK       # utime + stime
        except Exception:
            continue
    delta = {}
    for tid, v in cur.items():
        d = v - _CPU["prev"].get(tid, v if _CPU["t"] else 0.0)
        if d > 0:
            lab = _thread_label(by_id[tid], frames)
            delta[lab] = delta.get(lab, 0.0) + d
    wall = now - _CPU["t"] if _CPU["t"] else 0.0
    proc = time.process_time()                             # the whole process: every thread, live, ended or started by a C library
    used, _CPU["proc"] = proc - _CPU["proc"], proc
    with _CPU_LOCK:
        ended, _CPU["exited"] = _CPU["exited"], {}
    for k, v in ended.items():
        delta[k] = delta.get(k, 0.0) + v
    _CPU["prev"], _CPU["t"] = cur, now
    if wall > 0:
        _CPU["hist"].append((now, wall, delta, used))
        stamp = time.strftime("%H:%M", time.localtime(now))
        for k, v in delta.items():                         # busiest single sample per job since boot (a short spike hides in the average)
            if v / wall > _CPU["peak"].get(k, (0, ""))[0]:
                _CPU["peak"][k] = (v / wall, stamp)
        _CPU["peak"]["_all"] = max(_CPU["peak"].get("_all", (0, "")), (sum(delta.values()) / wall, stamp))
        del _CPU["hist"][:-30]


def _trim_loop():
    """Give freed memory back to the OS every 30 s. Python frees into a fragmented glibc heap, so RSS stayed ~350 MB above the live data and a
    burst (a crawl, a big translation batch) pushed the 2 GB instance into an OOM kill; malloc_trim(0) returned that in one call."""
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
    except Exception:
        return
    while True:
        time.sleep(30)
        try:
            libc.malloc_trim(0)
        except Exception:
            return


_MEMEV = []


def _rss_mb():
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") // 1048576


def _mem_watch():
    """Every 3 s: when RSS jumps 150 MB+ or passes 1.5 GB, record what every busy thread is doing (innermost frames) so a spike has a culprit."""
    last = 0
    time.sleep(30)
    while True:
        try:
            r = _rss_mb()
            if last and (r - last >= 150 or (r >= 1500 and r - last >= 40)):
                names = {t.ident: t.name for t in threading.enumerate()}
                st = []
                for tid, fr in sys._current_frames().items():
                    if tid == threading.get_ident():
                        continue
                    f, chain = fr, []
                    while f and len(chain) < 4:
                        chain.append("%s:%s:%d" % (os.path.basename(f.f_code.co_filename), f.f_code.co_name, f.f_lineno))
                        f = f.f_back
                    if chain[0].split(":")[1] in ("wait", "sleep", "select", "accept", "_wait_for_tstate_lock", "get", "acquire", "readinto", "recv_into", "serve_forever"):
                        continue
                    st.append(" < ".join(chain))
                _MEMEV.append({"at": time.strftime("%H:%M:%S"), "rss": r, "jump": r - last, "busy": st[:6]})
                del _MEMEV[:-12]
            last = r
        except Exception:
            pass
        time.sleep(3)


def _cpu_loop():
    while True:
        time.sleep(60)
        try:
            _cpu_sample()
        except Exception as e:
            print("cpu sample:", e)


def cpu_report():
    """Share of one CPU each thread group used over the last ~30 min (1.0 = a whole CPU), heaviest first."""
    h = _CPU["hist"]
    if not h:
        return {"note": "sampling, check again in a minute or two"}
    wall = sum(row[1] for row in h)
    tot = {}
    for _, _, d, _ in h:
        for k, v in d.items():
            tot[k] = tot.get(k, 0.0) + v
    with _CPU_LOCK:
        routes = sorted(_CPU["routes"].items(), key=lambda kv: -kv[1][0])[:15]
    up = time.time() - _CPU["since"]
    return {"window_min": round(wall / 60, 1), "total_cpu": round(sum(tot.values()) / wall, 2), "process_cpu": round(sum(row[3] for row in h) / wall, 2),
            "routes": [{"route": k, "cpu": round(v[0] / up, 3), "requests": v[1], "ms_each": round(v[0] * 1000 / v[1], 1)} for k, v in routes],
            "top": [{"thread": k, "cpu": round(v / wall, 3), "peak_min": round(_CPU["peak"].get(k, (0, ""))[0], 2), "peak_at": _CPU["peak"].get(k, (0, ""))[1]}
                    for k, v in sorted(tot.items(), key=lambda x: -x[1])[:12]],
            "peak_total": {"cpu": round(_CPU["peak"].get("_all", (0, ""))[0], 2), "at": _CPU["peak"].get("_all", (0, ""))[1]},
            "peaks_by_job": [{"thread": k, "peak_min": round(v[0], 2), "at": v[1]} for k, v in sorted(_CPU["peak"].items(), key=lambda x: -x[1][0]) if k != "_all"][:8]}


def start_background():
    _count_exited_threads()
    threading.Thread(target=_cpu_loop, daemon=True, name="cpu-sampler").start()
    threading.Thread(target=_trim_loop, daemon=True, name="malloc-trim").start()
    threading.Thread(target=_mem_watch, daemon=True, name="mem-watch").start()
    revive_parked()
    resume_stuck()
    threading.Thread(target=_migrate_lifestyle, daemon=True).start()
    threading.Thread(target=backfill, daemon=True).start()
    threading.Thread(target=_queue_cap_loop, daemon=True, name="queue-cap").start()
    threading.Thread(target=_watch_loop, daemon=True).start()
    threading.Thread(target=_rss_loop, daemon=True).start()
    threading.Thread(target=_fallback_loop, daemon=True).start()
    threading.Thread(target=_yt_api_loop, daemon=True).start()
    threading.Thread(target=_server_captions_loop, daemon=True).start()
    import podstt
    threading.Thread(target=podstt.loop, daemon=True).start()
    import vidsum_translate
    vidsum_translate.start()
    import vidsum_gems
    vidsum_gems.start()
    import pawed_index
    pawed_index.start()
    import pawed_people_backfill
    pawed_people_backfill.start()
    import pawed_show_profiles
    pawed_show_profiles.start()
    import pawed_quote_tr
    pawed_quote_tr.start()
    threading.Thread(target=_idx_warm_loop, daemon=True).start()


def podcast_hours():
    """Hours of podcast audio turned into published stories: all time, today and the last 7 days (by the day the story was made), plus the
    Gemini audio budget used today. Episode length = the article's duration."""
    now = time.time()
    today = time.strftime("%Y-%m-%d")
    week = time.strftime("%Y-%m-%d", time.localtime(now - 6 * 86400))
    tot = tod = wk = n = 0
    for a in _article_index():
        if a.get("kind") != "rss":
            continue
        d = float(a.get("duration") or 0)
        c = (a.get("created") or "")[:10]
        tot += d
        n += 1
        if c == today:
            tod += d
        if c >= week:
            wk += d
    try:
        import podstt
        used = int(podstt._today_minutes())
        budget = podstt.DAILY_MINUTES
    except Exception:
        used = budget = None
    return {"total_h": round(tot / 3600, 1), "today_h": round(tod / 3600, 1), "week_h": round(wk / 3600, 1), "episodes": n,
            "gemini_min_today": used, "gemini_budget_min": budget}


_ERRST = {"t": 0.0, "v": None}
_NOT_ERRORS = {"rss-new-episode", "article-done"}          # log lines that only look like errors


def err_status():
    """Colour of the ERR link: red = at least one alert is in the "waiting for your decision" tier (same list as the ERR page), orange = errors came in during the last 24 h,
    green = none. Cached for a minute (health_report scans the log)."""
    if _ERRST["v"] and time.time() - _ERRST["t"] < 60:
        return _ERRST["v"]
    rep = health_report({"hours": ["24"]})
    al = [a for a in rep["alerts"] if a["id"] not in _NOT_ERRORS]
    red = [a for a in al if a["tier"] == "decision"]            # exactly what the ERR page lists under "waiting for your decision"
    level = "red" if red else ("orange" if al else "green")
    _ERRST["t"], _ERRST["v"] = time.time(), {"ok": True, "level": level, "red": len(red), "errors": len(al)}
    return _ERRST["v"]


RATE_WINDOW_D = 60


def _source_rates():
    """Expected episodes per day for every ACTIVE source, from what we know of its cadence: a declared daily cadence (pub_days = which weekdays), else
    the observed release rate over the last 60 days (episodes / days, the span starting at its first release or when it was added). A source with no
    release for 60 days (and older than that) is dormant and counts 0; a brand-new source with no history counts 1/7."""
    now = time.time()
    chs = [c for c in _load_ch()["channels"] if not c["id"].startswith("pending-")]
    resolve = _source_resolver(chs)
    rel = {c["id"]: [] for c in chs}
    for a in _article_index_cached():
        sid = resolve(a)
        r = _rel(a)
        if sid in rel and r:
            try:
                rel[sid].append(calendar.timegm(time.strptime(r, "%Y-%m-%d %H:%M:%S")))
            except ValueError:
                pass
    out = []
    for c in chs:
        ts = rel[c["id"]]
        cut = now - RATE_WINDOW_D * 86400
        n = sum(1 for t in ts if t >= cut)
        try:
            added = calendar.timegm(time.strptime((c.get("added") or "")[:19], "%Y-%m-%d %H:%M:%S"))
        except ValueError:
            added = 0
        first = min(ts + ([added] if added else [])) if (ts or added) else now
        age_d = (now - first) / 86400
        if c.get("cadence") == "daily":
            rate, how = (len(c.get("pub_days") or []) or 7) / 7, "declared"
        elif n:
            rate, how = n / max(7.0, min(float(RATE_WINDOW_D), age_d)), "observed"
        elif age_d < 14:
            rate, how = 1 / 7, "new"
        else:
            rate, how = 0.0, "dormant"
        out.append({"id": c["id"], "name": c.get("name"), "rate": rate, "how": how})
    return out


def extraction_rate():
    """Episodes turned into articles in the last 24 h (actual) vs EXPECTED = the sum of the active sources' expected daily rates (see _source_rates).
    The 14-day median of past 24 h counts is kept as a second reference (history)."""
    now = time.time()
    ts = []
    for a in _article_index_cached():
        c = (a.get("created") or "")[:19]
        try:
            ts.append(calendar.timegm(time.strptime(c, "%Y-%m-%d %H:%M:%S")))
        except ValueError:
            pass
    def win(end):
        return sum(1 for t in ts if end - 86400 < t <= end)
    hist = [win(now - 86400 * k) for k in range(1, 15)]
    s = sorted(hist)
    mid = len(s) // 2
    median = (s[mid] if len(s) % 2 else (s[mid - 1] + s[mid]) / 2) if s else 0
    src = _source_rates()
    act = [x for x in src if x["rate"] > 0]
    mix = {"daily": sum(1 for x in act if x["rate"] >= 0.7), "several": sum(1 for x in act if 0.25 <= x["rate"] < 0.7), "weekly": sum(1 for x in act if x["rate"] < 0.25)}
    return {"actual": win(now), "expected": round(sum(x["rate"] for x in src), 1), "sources": len(src), "active": len(act), "mix": mix,
            "median": round(median, 1), "history": hist[::-1]}


_ERR_RX = re.compile(r"fail|error|exception|traceback|quota|unavailable|memory|\b(?:4\d\d|5\d\d)\b|reset by peer|timed? ?out|stopped early|malformed|repeats", re.I)
_BOOT = time.time()


def _norm_msg(line):
    """one error 'kind' per distinct message: ids, numbers and slugs removed so the same problem groups together"""
    m = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", "", line.strip())
    m = re.sub(r"\b(?:r[0-9a-f]{10}|[\w-]{11})\b(?= (?:DONE|FAILED|video|failed|unavailable|luna|gemini|error|server))", "<id>", m)
    m = re.sub(r"slug=\S+", "slug=<s>", m)
    m = re.sub(r"vidsum translate \S+ ", "vidsum translate <slug> ", m)
    m = re.sub(r"\d+(?:[.,]\d+)?", "N", m)
    return m[:200]


def _tail_lines(path, max_bytes=1_500_000):
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    return data.splitlines()[1 if size > max_bytes else 0:]


def transcripts_report(lang=None, limit=0):
    """admin: how many full transcripts are kept on disk, per audio language (count, MB, words); with lang= also the vids"""
    by, vids = {}, []
    for i in news_items():
        l = ((i.get("lang") or "other").split("-")[0].lower()) or "other"
        d = by.setdefault(l, {"lang": l, "name": LANG_NAMES.get(l, l), "articles": 0, "stored": 0, "bytes": 0, "chars": 0})
        d["articles"] += 1
        fp = os.path.join(TR_DIR, (i.get("vid") or "") + ".json")
        if i.get("vid") and os.path.exists(fp):
            d["stored"] += 1
            d["bytes"] += os.path.getsize(fp)
            if lang == l:
                vids.append({"vid": i["vid"], "channel": i.get("channel"), "kind": i.get("kind"), "bytes": os.path.getsize(fp)})
    for d in by.values():
        d["mb"] = round(d["bytes"] / 1048576, 1)
    tot = {"articles": sum(d["articles"] for d in by.values()), "stored": sum(d["stored"] for d in by.values()),
           "mb": round(sum(d["bytes"] for d in by.values()) / 1048576, 1)}
    try:
        tot["files_on_disk"] = len([f for f in os.listdir(TR_DIR) if f.endswith(".json")])
    except OSError:
        tot["files_on_disk"] = 0
    out = {"ok": True, "total": tot, "by_lang": sorted(by.values(), key=lambda d: -d["stored"])}
    if lang:
        out["vids"] = vids[:limit] if limit else vids
    return out


def _deep_size(o, seen=None, budget=3_000_000):
    """rough recursive size in bytes of a JSON-like structure (dict/list/str/number), capped by object count"""
    seen = set() if seen is None else seen
    total, stack = 0, [o]
    while stack and budget > 0:
        x = stack.pop()
        if id(x) in seen:
            continue
        seen.add(id(x))
        budget -= 1
        total += sys.getsizeof(x)
        if isinstance(x, dict):
            stack.extend(x.keys()); stack.extend(x.values())
        elif isinstance(x, (list, tuple, set)):
            stack.extend(x)
    return total


def memory_report(trim=False):
    """Admin: where the process memory is. RSS split, the C allocator's in-use vs free bytes (free = fragmentation that malloc_trim can give
    back), the big in-process caches, Python object counts by type and the size of the data files. trim=True calls malloc_trim(0) first-and-after."""
    import ctypes, gc, collections
    out = {}
    try:
        with open("/proc/self/status") as f:
            st = dict(l.split(":", 1) for l in f.read().splitlines() if ":" in l)
        out["rss_mb"] = {k: int(st[k].split()[0]) // 1024 for k in ("VmRSS", "RssAnon", "RssFile", "VmHWM") if k in st}
    except Exception:
        pass
    libc = None
    try:
        libc = ctypes.CDLL("libc.so.6")
    except Exception:
        pass

    def alloc():
        try:
            class MI(ctypes.Structure):
                _fields_ = [(n, ctypes.c_size_t) for n in ("arena", "ordblks", "smblks", "hblks", "hblkhd", "usmblks", "fsmblks", "uordblks", "fordblks", "keepcost")]
            libc.mallinfo2.restype = MI
            m = libc.mallinfo2()
            return {"heap_mb": (m.arena + m.hblkhd) // 1048576, "in_use_mb": (m.uordblks + m.hblkhd) // 1048576, "free_mb": m.fordblks // 1048576, "mmap_mb": m.hblkhd // 1048576}
        except Exception as e:
            return {"error": str(e)[:80]}
    out["allocator"] = alloc() if libc else None
    if trim and libc:
        try:
            libc.malloc_trim(0)
            out["allocator_after_trim"] = alloc()
            with open("/proc/self/status") as f:
                out["rss_after_trim_mb"] = next(int(l.split()[1]) // 1024 for l in f if l.startswith("VmRSS"))
        except Exception as e:
            out["trim_error"] = str(e)[:80]
    caches = {}
    try:
        import podscanner
        caches["podscanner_catalog_rows"] = (len(podscanner._CAT["pods"]), _deep_size(podscanner._CAT["pods"]) // 1048576)
    except Exception:
        pass
    caches["article_index_items"] = (len(_IDX["items"]), _deep_size(_IDX["items"]) // 1048576)
    caches["article_index_files"] = (len(_IDX_FILES), _deep_size(_IDX_FILES) // 1048576)
    try:
        caches["jobs"] = (lambda j: (len(j), _deep_size(j) // 1048576))(_load_jobs())
        caches["channels"] = (lambda c: (len(c), _deep_size(c) // 1048576))(_load_ch()["channels"])
    except Exception:
        pass
    for modname, attr in (("app", "_VIDSUM_TOP_CACHE"),):
        try:
            v = getattr(sys.modules[modname], attr)
            caches[modname + "." + attr] = (len(v), _deep_size(v) // 1048576)
        except Exception:
            pass
    try:
        caches["index_responses_IDX_C"] = (len(_IDX_C), _deep_size(_IDX_C) // 1048576)
        caches["index_entries_IDX_E"] = (len(_IDX_E), _deep_size(_IDX_E) // 1048576)
        kb = collections.Counter()
        for a in list(_IDX["items"])[:400]:
            for k, v in a.items():
                kb[k] += _deep_size(v)
        out["index_item_bytes_per_key_top"] = [(k, v * len(_IDX["items"]) // max(1, min(400, len(_IDX["items"]))) // 1048576) for k, v in kb.most_common(8)]
    except Exception as e:
        out["diag_error"] = str(e)[:80]
    out["caches_count_mb"] = caches
    try:
        c = collections.Counter(type(o).__name__ for o in gc.get_objects())
        out["gc_objects"] = c.most_common(8)
        out["gc_total"] = sum(c.values())
    except Exception:
        pass
    files = {}
    for nm in ("podscanner.json", "podscanner_catalog.json", "geo_suites.json", "vidsum_jobs.json", "vidsum_channels.json"):
        fp = os.path.join(multiuser.DATA_DIR, nm)
        if os.path.exists(fp):
            files[nm] = round(os.path.getsize(fp) / 1048576, 1)
    out["files_mb"] = files
    return out


def health_report(qs=None):
    """Admin: what the server knows about its own health, for the QA agent: memory, uptime, loops, disk, and the error lines of the
    persistent log grouped by kind (the log survives restarts and out-of-memory kills, unlike the dashboard's live tail)."""
    import shutil
    qs = qs or {}
    rss = peak = None
    try:
        with open("/proc/self/status") as f:
            st = dict(l.split(":", 1) for l in f.read().splitlines() if ":" in l)
        rss = int(st["VmRSS"].split()[0]) // 1024
        peak = int(st["VmHWM"].split()[0]) // 1024
    except Exception:
        try:
            import resource
            peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024 if sys.platform == "darwin" else 1024))
        except Exception:
            pass
    du = shutil.disk_usage(multiuser.DATA_DIR)
    hours = float((qs.get("hours") or ["24"])[0])
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - hours * 3600))
    ts_rx = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ")
    lines, cur, in_tb = [], "", False                  # lines with a timestamp; a Python traceback block becomes ONE line "<time> traceback: <exception line>"
    for l in _tail_lines(multiuser.LOG_PATH + ".1", 600_000) + _tail_lines(multiuser.LOG_PATH):
        if ts_rx.match(l):
            cur, in_tb = l[:19], False
            if cur >= since:
                lines.append(l)
        elif l.startswith("Traceback"):
            in_tb = True
        elif in_tb and l and not l[0].isspace():        # the exception line that ends the block
            in_tb = False
            if cur >= since:
                lines.append(f"{cur} traceback: {l}")
    groups = {}
    for l in lines:
        if _ERR_RX.search(l):
            k = _norm_msg(l)
            g = groups.setdefault(k, {"kind": k, "count": 0, "first": l[:19], "last": l[:19], "example": l[:400]})
            g["count"] += 1
            g["last"] = l[:19]
    last = lambda needle: next((l[:19] for l in reversed(lines) if needle in l), None)
    jobs = {}
    for j in _load_jobs().values():
        jobs[j.get("status", "?")] = jobs.get(j.get("status", "?"), 0) + 1
    raw_q = (qs.get("q") or [""])[0]
    raw = [l for l in lines if re.search(raw_q, l, re.I)][-int((qs.get("limit") or ["40"])[0]):] if raw_q else []
    import vidsum_translate, pawed_alerts
    n_src = hwm = hrs = None
    try:
        n_src = sum(1 for c in _load_ch()["channels"] if not c["id"].startswith("pending-"))
        hp = os.path.join(multiuser.DATA_DIR, "vidsum_sources_hwm.json")
        try:
            with open(hp) as f:
                hwm = int(json.load(f).get("max") or 0)
        except Exception:
            hwm = 0
        if n_src > hwm:
            hwm = n_src
            with open(hp, "w") as f:
                json.dump({"max": hwm, "t": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
        newest = max((a.get("created") or "" for a in _article_index_cached()), default="")
        if newest:
            hrs = (time.time() - calendar.timegm(time.strptime(newest[:19], "%Y-%m-%d %H:%M:%S")) ) / 3600
    except Exception as e:
        log(f"health: source/article check failed: {str(e)[:120]}")
    rep = {"ok": True, "sources": n_src, "sources_hwm": hwm, "hours_since_article": None if hrs is None else round(hrs, 1), "now": time.strftime("%Y-%m-%d %H:%M:%S"), "uptime_min": int((time.time() - _BOOT) / 60), "rss_mb": rss, "peak_mb": peak,
            "disk_free_mb": du.free // 1048576, "disk_used_mb": du.used // 1048576, "log_mb": round(os.path.getsize(multiuser.LOG_PATH) / 1048576, 1) if os.path.exists(multiuser.LOG_PATH) else 0,
            "threads": sorted({t.name for t in threading.enumerate()})[:30], "thread_count": threading.active_count(), "cpu": cpu_report(), "mem_events": list(_MEMEV),
            "last": {"yt_pass": last("vidsum yt-api pass"), "rss_found": last("vidsum rss:"), "translate": last("vidsum translate"), "done": last(" DONE "),
                     "quota": last("caption service QUOTA")},
            "jobs": jobs, "translate_pending": vidsum_translate.pending(), "translate_lang_pending": vidsum_translate.pending_langs(), "hours": hours, "log_lines": len(lines),
            "errors": sorted(groups.values(), key=lambda g: -g["count"])[:60], "raw": raw}
    for g in rep["errors"]:
        g["class"] = pawed_alerts.classify(g["example"])
    rep["alerts"] = pawed_alerts.system_alerts({**rep, "relay": relay_status_get()}) + [
        {"severity": g["class"]["severity"], "id": g["class"]["id"], "title": g["kind"], "count": g["count"], "last": g["last"], "first": g["first"],
         "meaning": g["class"]["meaning"], "next": g["class"]["next"], "who": g["class"]["who"], "example": g["example"], "source": "log"} for g in rep["errors"]]
    merged, order_ids = {}, []
    for a in rep["alerts"]:                                   # one row per catalog id (variants of the same message are noise); not-errors (new-episode lines) are dropped
        if a["id"] in _NOT_ERRORS:
            continue
        if a["id"] == "unknown" or a.get("source") != "log":
            merged[(a["id"], a["title"])] = a
            order_ids.append((a["id"], a["title"]))
            continue
        m = merged.get((a["id"], ""))
        if not m:
            merged[(a["id"], "")] = a
            order_ids.append((a["id"], ""))
        else:
            m["count"] += a["count"]
            m["first"] = min(m.get("first") or a["first"], a["first"])
            if a["last"] > m["last"]:
                m["last"], m["example"] = a["last"], a["example"]
    rep["alerts"] = [merged[k] for k in order_ids]
    for a in rep["alerts"]:                                   # a quota hit is logged every 10 min while it lasts: silence for 45 min means it has cleared
        if a["id"] == "supadata-quota" and a["severity"] != "info" and a.get("last"):
            try:
                age = (time.mktime(time.strptime(rep["now"], "%Y-%m-%d %H:%M:%S")) - time.mktime(time.strptime(a["last"], "%Y-%m-%d %H:%M:%S"))) / 60
                if age > 45:
                    a["severity"], a["title"] = "info", f"Earlier: {a['title']} (last seen {int(age // 60)} h {int(age % 60)} min ago, not since)"
            except Exception:
                pass
    for a in rep["alerts"]:
        pawed_alerts.decorate(a)
    order = {"crit": 0, "warn": 1, "info": 2}
    rep["alerts"].sort(key=lambda a: (order[a["severity"]], -a["count"]))
    return rep


_ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
NEWS_PAGE = os.path.join(_ASSETS, "vidsum_news.html")
V1_PAGE = os.path.join(_ASSETS, "vidsum_discover.html")
SOURCES_PAGE = os.path.join(_ASSETS, "vidsum_sources.html")
CHARTS_PAGE = os.path.join(_ASSETS, "vidsum_charts.html")
TOPICS_PAGE = os.path.join(_ASSETS, "vidsum_topics.html")
BOOKMARKS_PAGE = os.path.join(_ASSETS, "vidsum_bookmarks.html")
STATS_PAGE = os.path.join(_ASSETS, "vidsum_stats.html")
ERR_PAGE = os.path.join(_ASSETS, "vidsum_err.html")
INDEX_PAGE = os.path.join(_ASSETS, "vidsum_index.html")
LOGS_PAGE = os.path.join(_ASSETS, "vidsum_logs.html")


def _geo_preview(qs):
    """?geo=xx on a page URL (not auto, no explicit ?lang=): the page opens as a visitor from there would see it, UI language included."""
    g = ((qs or {}).get("geo") or [""])[0].lower()
    return bool(g) and g != "auto" and not (qs or {}).get("lang")


SITE = "https://pawed.io"
ROBOTS_TXT = """User-agent: ExaBot
User-agent: ExaSearchBot
Disallow: /

User-agent: *
Allow: /
Disallow: /api/
Disallow: /auth/
Disallow: /vidsum/logs
Disallow: /vidsum/stats
Disallow: /vidsum/err
Disallow: /vidsum/globalux
Disallow: /vidsum/geo
Disallow: /vidsum/sources
Disallow: /vidsum/bookmarks
Disallow: /vidsum/topics
Disallow: /vidsum/articles
Disallow: /podscanner
Disallow: /*?*as=

# AI crawlers and agents are welcome: every article links back to its source episode.
User-agent: GPTBot
User-agent: OAI-SearchBot
User-agent: ChatGPT-User
User-agent: ClaudeBot
User-agent: Claude-User
User-agent: Claude-SearchBot
User-agent: anthropic-ai
User-agent: PerplexityBot
User-agent: Perplexity-User
User-agent: Google-Extended
User-agent: Applebot-Extended
User-agent: CCBot
User-agent: Bytespider
User-agent: Amazonbot
User-agent: DuckAssistBot
User-agent: MistralAI-User
Allow: /
Disallow: /api/
Disallow: /auth/
Disallow: /vidsum/logs
Disallow: /vidsum/stats
Disallow: /vidsum/err
Disallow: /vidsum/globalux
Disallow: /vidsum/geo
Disallow: /vidsum/sources
Disallow: /vidsum/bookmarks
Disallow: /vidsum/topics
Disallow: /vidsum/articles
Disallow: /podscanner

Sitemap: https://pawed.io/sitemap.xml
"""


def public_items():
    """articles anyone may read: the Pawed roster, never a user's private source or one-off submission; newest release first"""
    owners = {c["id"]: c.get("owner_id") for c in _load_ch()["channels"]}
    out = [i for i in news_items() if not i.get("submitted_by") and not owners.get(i.get("source_id"))]
    out.sort(key=lambda i: i.get("released") or i.get("created") or "", reverse=True)
    return out


_SM_HL = {"zh": "zh-Hant"}


def _sm_url(slug, lang):
    return "%s/vidsum/article/%s%s" % (SITE, urllib.parse.quote(slug), "" if lang == "he" else "?lang=" + lang)


def sitemap_langs():
    """languages with at least one full edition (Hebrew is the stored text)"""
    ls = {"he"}
    for i in public_items():
        ls.update(i.get("ed") or [])
    return sorted(ls, key=lambda l: (l != "he", l))


def sitemap_xml(lang=None):
    """No lang: a sitemap index (one file per language edition, so each stays far below the 50,000-URL limit).
    With lang: that language's article URLs, each carrying xhtml:link alternates to every edition the article really has."""
    e = _html.escape
    if lang is None:
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
                + "\n".join("<sitemap><loc>%s/sitemap-%s.xml</loc></sitemap>" % (SITE, l) for l in sitemap_langs()) + "\n</sitemapindex>\n")
    rows = []
    if lang == "he":
        rows += ['<url><loc>%s/</loc><changefreq>hourly</changefreq><priority>1.0</priority></url>' % SITE,
                 '<url><loc>%s/vidsum/index</loc><changefreq>daily</changefreq></url>' % SITE,
                 '<url><loc>%s/vidsum/charts</loc><changefreq>daily</changefreq></url>' % SITE]
    for i in public_items()[:45000]:
        eds = ["he"] + [l for l in (i.get("ed") or []) if l != "he"]
        if lang not in eds:
            continue
        lm = (i.get("created") or i.get("released") or "")[:10]
        alts = ""
        if len(eds) > 1:
            alts = "".join('<xhtml:link rel="alternate" hreflang="%s" href="%s"/>' % (_SM_HL.get(l, l), e(_sm_url(i["slug"], l))) for l in eds)
            alts += '<xhtml:link rel="alternate" hreflang="x-default" href="%s"/>' % e(_sm_url(i["slug"], "he"))
        rows.append('<url><loc>%s</loc>%s%s</url>' % (e(_sm_url(i["slug"], lang)), ('<lastmod>%s</lastmod>' % lm) if lm.count("-") == 2 else "", alts))
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" xmlns:xhtml="http://www.w3.org/1999/xhtml">\n'
            + "\n".join(rows) + "\n</urlset>\n")


def llms_txt():
    items = public_items()[:40]
    lines = ["# Pawed", "",
             "> Pawed turns podcasts and videos into readable news-style summaries, with a link to the source episode and timestamps. Articles are written in Hebrew and English, and many also in German, French, Italian, Spanish, Portuguese, Dutch, Japanese, Chinese, Korean, Swedish, Norwegian and Finnish.", "",
             "Every article page is plain server-rendered HTML. Add ?lang=<code> (he, en, de, fr, it, es, pt, nl, ja, zh, ko, sv, no, fi) to read another language edition. Please cite the article and link to the source episode it names.", "",
             "## Browse", "",
             "- [Index](%s/vidsum/index): A-Z map of the people, companies, topics, podcasts and episodes Pawed covers" % SITE,
             "- [All Podcasts](%s/vidsum/charts): podcast charts by country, language and genre" % SITE,
             "- [Sitemap](%s/sitemap.xml): every public article" % SITE, "",
             "## Latest summaries", ""]
    for i in items:
        t = (i.get("title_en") or i["title"]).replace("[", "(").replace("]", ")")
        lines.append("- [%s](%s/vidsum/article/%s)" % (t, SITE, urllib.parse.quote(i["slug"])))
    return "\n".join(lines) + "\n"


def crawler_list(n=80):
    """plain links to the latest articles for crawlers that do not run the page's JavaScript"""
    e = _html.escape
    li = "".join('<li><a href="/vidsum/article/%s">%s</a>%s</li>' % (e(urllib.parse.quote(i["slug"])), e(i["title"]), (" - " + e(i["lead"][:160])) if i.get("lead") else "")
                 for i in public_items()[:n])
    return "<noscript><h2>Pawed: the latest summaries</h2><ul>%s</ul><p><a href=\"/vidsum/index\">Index</a> | <a href=\"/vidsum/charts\">All Podcasts</a> | <a href=\"/sitemap.xml\">Sitemap</a></p></noscript>" % li


def _serve(handler, path, dflt=None, force=False, crawl=False):
    try:
        with open(path, "rb") as f:
            html = f.read()
        html = html.replace(b"(he|en)/", b"(he|en|de|fr|it|es|pt|nl)/", 1)         # every UI language is a valid cookie value
        if force and dflt:               # a ?geo= preview also sets the UI language (and its cookie, so the page's API calls agree)
            html = html.replace(b'l=m?m[1]:"he"', b'l="%s";document.cookie="pawed_lang=%s;path=/;max-age=31536000;samesite=lax"' % (dflt.encode(), dflt.encode()), 1)
        elif dflt and dflt != "he":      # visitors outside Israel open their suite's language until they pick one
            html = html.replace(b'l=m?m[1]:"he"', b'l=m?m[1]:"%s"' % dflt.encode(), 1)
        if crawl:
            try:
                html = html.replace(b"</main>", crawler_list().encode("utf-8") + b"</main>", 1)
            except Exception as ex:
                log(f"crawler list failed: {str(ex)[:120]}")
        handler._html(html, "no-store")
    except OSError:
        handler._json({"error": "page missing"}, 404)


def sources_view(viewer=None, hide_he=False):
    hidden = _hidden_names()
    real_names = {_norm_key(c["name"]) for c in _load_ch()["channels"] if not c["id"].startswith("pending-")}
    vis = _visible_source_ids(viewer)
    all_ch = _load_ch()["channels"]
    geo_on = not (viewer and viewer.get("admin") and not geo_suites.ctx()[1])
    out = []
    plus = source_plus(viewer["id"]) if viewer and viewer.get("id") != "admin-token" else {}
    for c in _load_ch()["channels"]:
        owner = c.get("owner_id")
        mine_c = bool(viewer and owner and owner == viewer.get("id"))
        if c["id"].startswith("pending-") and not (viewer and viewer.get("admin")) and _norm_key(c["name"]) in real_names:
            continue                                                   # a name-only placeholder next to the real source of the same name
        if vis is not None and owner is not None and not mine_c:      # other users' sources are private; the whole Pawed roster is always listed
            continue                                                   # (hidden ones too, so the viewer can switch them back on)
        if owner is None and geo_on and not geo_suites.channel_ok(c, all_ch):
            continue                                                   # another geo's suite
        if hide_he and c.get("language") == "he":
            continue                                                   # Israeli content stays out of the list for visitors outside Israel
        label = "Pawed" if owner is None else ("אנונימי" if owner in hidden else (c.get("owner_name") or "משתמש"))
        out.append({"id": c["id"], "name": c["name"], "language": c["language"], "url": c["url"],
                    "vertical": c["vertical"], "added": c.get("added", ""), "pending": c["id"].startswith("pending-"),
                    "daily": c.get("cadence") == "daily", "pub_days": c.get("pub_days") or [], "owner_id": owner, "owner_label": label, "mine": bool(viewer and owner and owner == viewer.get("id")),
                    "plus": plus.get(c["id"], 0), "base": owner is None, "kind": c.get("kind") or "yt", "no_headline": bool(c.get("no_headline")), "no_reels": bool(c.get("no_reels")), "can_edit": _can_edit_source(c, viewer)})
    return out


def sources_hidden_count(viewer):
    """How many sources the viewer's own preferences are hiding."""
    vis = _visible_source_ids(viewer)
    if vis is None:
        return 0
    return sum(1 for c in _load_ch()["channels"] if c["id"] not in vis)


def add_source(req, user=None):
    url = str(req.get("url") or "").strip()
    name = str(req.get("name") or "").strip()
    lang = req.get("language") if req.get("language") in LANGS else ""
    vert = req.get("vertical") if req.get("vertical") in TOPICS else "תרבות"
    v_auto = req.get("vertical") not in TOPICS            # no section chosen: it follows the first article's section once one is written
    admin = bool(user and user.get("admin"))
    owner_id = None if admin else user["id"]
    owner_name = None if admin else (user.get("name") or (user.get("email") or "").split("@")[0] or "משתמש")
    if not admin:
        mine = sum(1 for c in _load_ch()["channels"] if c.get("owner_id") == owner_id)
        if mine >= MAX_USER_SOURCES:
            raise ValueError(f"you can have up to {MAX_USER_SOURCES} sources")
    if not url and name and len(name) >= 3:        # pod name only: look the show up on Apple Podcasts first
        try:
            url = vidsum_feeds.itunes_find(name) or ""
        except Exception:
            url = ""
    if (not url or _is_youtube_ref(url)) and req.get("language") not in LANGS:      # a feed states its own language; a channel does not, so never guess Hebrew
        raise ValueError("choose the show's language")
    if not url:                                   # pod name only: stays inactive until a YouTube URL is attached
        if not name:
            raise ValueError("enter a podcast name, or a YouTube URL")
        with LOCK:
            d = _load_ch()
            if any(c["name"].strip() == name and c.get("owner_id") == owner_id for c in d["channels"]):
                raise ValueError("this podcast is already in the table")
            cid = "pending-" + uuid.uuid4().hex[:8]
            d["channels"].append({"id": cid, "name": name[:120], "url": "", "language": lang, "vertical": vert, "vertical_auto": v_auto,
                                  "added": time.strftime("%Y-%m-%d %H:%M:%S"), "owner_id": owner_id, "owner_name": owner_name})
            _save_ch(d)
        return cid
    if not _is_youtube_ref(url):                    # a podcast page, an RSS feed or a show name: read it as a podcast feed
        info = vidsum_feeds.resolve_feed(url, name)
        cid = info["id"]
        with LOCK:
            d = _load_ch()
            if any(c["id"] == cid for c in d["channels"]):
                raise ValueError("this source is already in the table")
            d["channels"].append({"id": cid, "kind": "rss", "feed_url": info["feed_url"], "image": info["image"],
                                  "name": (name or info["name"])[:120], "url": url[:300], "language": req.get("language") if req.get("language") in LANGS else info["language"],
                                  "lang_full": str(req.get("lang_full") or "")[:5],
                                  "vertical": vert, "vertical_auto": v_auto, "added": time.strftime("%Y-%m-%d %H:%M:%S"), "take_latest": 3,   # rule: every new source starts with its 3 most recent episodes, however old
                                  "owner_id": owner_id, "owner_name": owner_name})
            _save_ch(d)
        return cid
    cid, found = resolve_channel(url)
    with LOCK:
        d = _load_ch()
        if any(c["id"] == cid for c in d["channels"]):
            raise ValueError("this source is already in the table")
        d["channels"].append({"id": cid, "name": (name or found)[:120], "url": url[:300],
                              "language": lang, "vertical": vert, "vertical_auto": v_auto, "added": time.strftime("%Y-%m-%d %H:%M:%S"),
                              "owner_id": owner_id, "owner_name": owner_name, "take_latest": 3,
                              "backfill": bool(req.get("backfill")) and admin})
        _save_ch(d)
    discover_now(cid)
    return cid


# ------------------------------------------------- Live Shows (upcoming Israeli events from Supercaly) ---
LIVE_URL = "https://superca.ly/api/events?country=Israel&categories=Music,Comedy,Dance,Festival&limit=500&start_date=%s"
_LIVE = {"t": 0.0, "items": []}


def live_events():
    """Upcoming Israeli shows from the Supercaly API, cached 30 min; the stale copy is served if Supercaly is down."""
    if _LIVE["items"] and time.time() - _LIVE["t"] < 1800:
        return _LIVE["items"]
    try:
        raw = json.loads(_http(LIVE_URL % time.strftime("%Y-%m-%d"), timeout=40))
        if not isinstance(raw, list):
            raise ValueError("unexpected reply")
    except Exception as e:
        log(f"vidsum live fetch failed: {str(e)[:120]}")
        return _LIVE["items"]
    seen, out = set(), []
    for e in raw:
        if not isinstance(e, dict) or not e.get("name") or not e.get("start_date"):
            continue
        key = (_html.unescape(e["name"]).strip().lower(), e["start_date"], (e.get("venue_name") or "").lower())
        if key in seen:
            continue
        seen.add(key)
        img = e.get("image_url") or ""
        cats = e.get("categories") or []
        out.append({"id": e.get("id"), "name": _html.unescape(e["name"]).strip(), "date": e["start_date"], "time": (e.get("start_time") or "")[:5],
                    "venue": _html.unescape(e.get("venue_name") or ""), "city": e.get("venue_city") or "", "image": img if img.startswith("https://") else "",
                    "link": e.get("purchase_link") or "", "price": e.get("price"), "currency": e.get("price_currency") or "",
                    "cat": cats[0] if cats else "Music", "cats": cats[:3]})
    out.sort(key=lambda x: (x["date"], x["time"] or "99", x["name"]))
    _LIVE["t"], _LIVE["items"] = time.time(), out
    return out


# ------------------------------------------------- מבשלים: dishes of the day from the cookin site ---
DISHES_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "pawed_dishes.json")
DISH_GROUPS = [("beef", "בקר"), ("chicken", "עוף"), ("fish", "דגים"), ("veg", "צמחוני")]


def cooking_today():
    """2 dishes per group (beef / chicken / fish / vegetarian), a different pair every Israeli calendar day (stable within the day)."""
    import hashlib
    try:
        from zoneinfo import ZoneInfo
        day = datetime.datetime.now(ZoneInfo("Asia/Jerusalem")).strftime("%Y-%m-%d")
    except Exception:
        day = time.strftime("%Y-%m-%d")
    with open(DISHES_PATH, encoding="utf-8") as f:
        d = json.load(f)
    groups = []
    for key, label in DISH_GROUPS:
        pool = [x for x in d["dishes"] if x["group"] == key]
        pool.sort(key=lambda x: hashlib.md5((day + x["id"]).encode()).hexdigest())
        groups.append({"key": key, "label": label, "dishes": [dict(x, image="https://cookin.jarcud.com/images/" + x["image"]) for x in pool[:2]],
                       "count": len(pool)})
    return {"ok": True, "day": day, "total": d["total"], "groups": groups, "site": "https://cookin.jarcud.com"}

# ---------------------------------------------------------------- routing ---
ART_PREFIX = "/vidsum/article/"


# Countries with no suite and no UI language of their own (top-100 GDP or GDP per capita): they get the US suite in English
EXTRA_COUNTRIES = [
    ('CN', 'China', 'GDP'),
    ('IN', 'India', 'GDP'),
    ('RU', 'Russia', 'GDP'),
    ('TR', 'Turkey', 'GDP/GDP per capita'),
    ('SA', 'Saudi Arabia', 'GDP/GDP per capita'),
    ('ID', 'Indonesia', 'GDP'),
    ('PL', 'Poland', 'GDP/GDP per capita'),
    ('CH', 'Switzerland', 'GDP/GDP per capita'),
    ('TW', 'Taiwan', 'GDP'),
    ('BE', 'Belgium', 'GDP'),
    ('AR', 'Argentina', 'GDP'),
    ('IE', 'Ireland', 'GDP/GDP per capita'),
    ('SG', 'Singapore', 'GDP/GDP per capita'),
    ('AE', 'United Arab Emirates', 'GDP/GDP per capita'),
    ('TH', 'Thailand', 'GDP'),
    ('AT', 'Austria', 'GDP'),
    ('PH', 'Philippines', 'GDP'),
    ('VN', 'Vietnam', 'GDP'),
    ('BD', 'Bangladesh', 'GDP'),
    ('DK', 'Denmark', 'GDP/GDP per capita'),
    ('MY', 'Malaysia', 'GDP/GDP per capita'),
    ('ZA', 'South Africa', 'GDP'),
    ('EG', 'Egypt', 'GDP'),
    ('HK', 'Hong Kong', 'GDP/GDP per capita'),
    ('IR', 'Iran', 'GDP'),
    ('PK', 'Pakistan', 'GDP'),
    ('NG', 'Nigeria', 'GDP'),
    ('CL', 'Chile', 'GDP/GDP per capita'),
    ('RO', 'Romania', 'GDP/GDP per capita'),
    ('CO', 'Colombia', 'GDP'),
    ('CZ', 'Czechia', 'GDP/GDP per capita'),
    ('PT', 'Portugal', 'GDP/GDP per capita'),
    ('PE', 'Peru', 'GDP'),
    ('NZ', 'New Zealand', 'GDP/GDP per capita'),
    ('KZ', 'Kazakhstan', 'GDP/GDP per capita'),
    ('GR', 'Greece', 'GDP/GDP per capita'),
    ('IQ', 'Iraq', 'GDP'),
    ('DZ', 'Algeria', 'GDP'),
    ('QA', 'Qatar', 'GDP/GDP per capita'),
    ('HU', 'Hungary', 'GDP/GDP per capita'),
    ('KW', 'Kuwait', 'GDP/GDP per capita'),
    ('ET', 'Ethiopia', 'GDP'),
    ('MA', 'Morocco', 'GDP'),
    ('DO', 'Dominican Republic', 'GDP'),
    ('SK', 'Slovakia', 'GDP/GDP per capita'),
    ('EC', 'Ecuador', 'GDP'),
    ('KE', 'Kenya', 'GDP'),
    ('AO', 'Angola', 'GDP'),
    ('OM', 'Oman', 'GDP/GDP per capita'),
    ('GT', 'Guatemala', 'GDP'),
    ('BG', 'Bulgaria', 'GDP/GDP per capita'),
    ('LU', 'Luxembourg', 'GDP/GDP per capita'),
    ('UZ', 'Uzbekistan', 'GDP'),
    ('UA', 'Ukraine', 'GDP'),
    ('CR', 'Costa Rica', 'GDP'),
    ('PA', 'Panama', 'GDP/GDP per capita'),
    ('RS', 'Serbia', 'GDP'),
    ('HR', 'Croatia', 'GDP/GDP per capita'),
    ('LT', 'Lithuania', 'GDP/GDP per capita'),
    ('SI', 'Slovenia', 'GDP/GDP per capita'),
    ('UY', 'Uruguay', 'GDP/GDP per capita'),
    ('LK', 'Sri Lanka', 'GDP'),
    ('TZ', 'Tanzania', 'GDP'),
    ('GH', 'Ghana', 'GDP'),
    ('CI', 'Ivory Coast', 'GDP'),
    ('AZ', 'Azerbaijan', 'GDP'),
    ('LB', 'Lebanon', 'GDP'),
    ('BY', 'Belarus', 'GDP'),
    ('MM', 'Myanmar', 'GDP'),
    ('JO', 'Jordan', 'GDP'),
    ('TN', 'Tunisia', 'GDP'),
    ('CM', 'Cameroon', 'GDP'),
    ('LY', 'Libya', 'GDP'),
    ('BO', 'Bolivia', 'GDP'),
    ('PY', 'Paraguay', 'GDP'),
    ('UG', 'Uganda', 'GDP'),
    ('KH', 'Cambodia', 'GDP'),
    ('NP', 'Nepal', 'GDP'),
    ('SD', 'Sudan', 'GDP'),
    ('BH', 'Bahrain', 'GDP/GDP per capita'),
    ('CD', 'DR Congo', 'GDP'),
    ('MO', 'Macau', 'GDP/GDP per capita'),
    ('IS', 'Iceland', 'GDP/GDP per capita'),
    ('CY', 'Cyprus', 'GDP/GDP per capita'),
    ('LV', 'Latvia', 'GDP/GDP per capita'),
    ('EE', 'Estonia', 'GDP/GDP per capita'),
    ('SM', 'San Marino', 'GDP per capita'),
    ('MT', 'Malta', 'GDP per capita'),
    ('PR', 'Puerto Rico', 'GDP per capita'),
    ('BS', 'Bahamas', 'GDP per capita'),
    ('BN', 'Brunei', 'GDP per capita'),
    ('SC', 'Seychelles', 'GDP per capita'),
    ('TT', 'Trinidad and Tobago', 'GDP per capita'),
    ('MU', 'Mauritius', 'GDP per capita'),
    ('GY', 'Guyana', 'GDP per capita'),
    ('LI', 'Liechtenstein', 'GDP per capita'),
    ('MC', 'Monaco', 'GDP per capita'),
    ('AD', 'Andorra', 'GDP per capita'),
]


_GUX = {"t": 0, "v": None}
TOPIC_EN = {"פוליטיקה": "Politics", "טכנולוגיה": "Tech", "כלכלה": "Economy", "ספורט": "Sports", "תרבות": "Culture", "לייפסטייל": "Lifestyle", "בריאות": "Health",
            "פשע אמיתי": "True Crime", "היסטוריה": "History", "קומדיה": "Comedy", "הופעות חיות": "Live Shows", "מבשלים": "Cooking"}


def _globalux():
    """What a first-time visitor (no cookie, not signed in, not admin) from each country gets: UI language, live suites, default podcasts per section.
    Cached for a minute (one pass over the channels, then per-country set arithmetic)."""
    if _GUX["v"] is not None and time.time() - _GUX["t"] < 60:
        return _GUX["v"]
    chs = _load_ch()["channels"]
    base = [c for c in chs if c.get("owner_id") is None and not str(c.get("id", "")).startswith("pending-")]
    live = {k for k in geo_suites.GEOS if k != "il" and any(k in (c.get("geos") or ()) for c in base)}
    cc_of = {k: v[0] for k, v in geo_suites.GEOS.items()}
    rows = [(k, v) for k, v in geo_suites.GEOS.items()] + [("x-" + c.lower(), (c, n, "", "en", "en")) for c, n, _b in EXTRA_COUNTRIES if c not in geo_suites.CC2SLUG] + [("other", ("--", "Any other country / unknown", "", "en", "en"))]
    basis = {"x-" + c.lower(): b for c, _n, b in EXTRA_COUNTRIES}
    out = []
    for slug, v in rows:
        sel = geo_suites.roster(slug if slug in geo_suites.GEOS else "us")
        lv = [g for g in sel if g == "il" or g in live]
        eff = lv or ["il" if "us" not in live else "us"]           # geo_suites.effective(): own suite, else US, else the Israel roster
        own_live = slug == "il" or slug in live
        by = {}
        for c in base:
            g = c.get("geos") or []
            ok = ("il" in eff and (not g or "il" in g)) or bool((set(eff) - {"il"}) & set(g))
            if not ok or (c.get("language") == "he" and slug != "il"):          # Hebrew only for visitors in Israel (show_il)
                continue
            src = cc_of.get(g[0], "") if g else "IL"
            own = (src == cc_of.get(slug)) if slug in geo_suites.GEOS else False
            by.setdefault(c.get("vertical") or "-", []).append({"name": c["name"], "language": (c.get("language") or "").upper(), "src": src, "own": own})
        order = [t for t in TOPICS if t in by] + [t for t in by if t not in TOPICS]
        out.append({"slug": slug, "cc": v[0], "name": v[1], "audio": v[3], "ui": v[4], "suite_live": bool(own_live), "extra": slug not in geo_suites.GEOS,
                    "basis": basis.get(slug, ""), "suites": eff, "count": sum(len(x) for x in by.values()),
                    "sections": [{"topic": TOPIC_EN.get(t, t), "pods": sorted(by[t], key=lambda p: (not p["own"], p["name"].lower()))} for t in order]})
    _GUX["t"], _GUX["v"] = time.time(), out
    return out


def _geo_get(handler, path, qs):
    """/api/vidsum/geo (public: the visitor's suite) and the admin review of the geo suites."""
    if path == "/api/vidsum/geo":
        g, explicit = geo_suites.ctx()
        chs = _load_ch()["channels"]
        handler._json({"ok": True, "geo": g, "sel": geo_suites.geos(), "explicit": explicit, "effective": geo_suites.effective(chs), "lang": request_lang(handler, qs),
                       "geos": [{"slug": k, "cc": v[0], "name": v[1], "name_he": v[2], "live": k == "il" or geo_suites.active(k, chs)} for k, v in geo_suites.GEOS.items()]})
        return True
    if not path.startswith(("/api/vidsum/admin/geo", "/vidsum/geo", "/vidsum/globalux", "/api/vidsum/admin/globalux", "/api/vidsum/admin/traffic")):
        return False
    user = current_user(handler)
    if not (user and user.get("admin")):
        if path.startswith("/vidsum/geo") and not user:
            handler.send_response(302)
            handler.send_header("Location", "/auth/login?next=" + urllib.parse.quote("/vidsum/geo"))
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return True
        handler._json({"error": "not found"}, 404)
        return True
    if path in ("/vidsum/globalux", "/vidsum/globalux/"):
        _serve(handler, os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "vidsum_globalux.html"))
    elif path == "/api/vidsum/admin/traffic":
        import traffic
        handler._json({"ok": True, **traffic.report(int((qs.get("days") or ["7"])[0] or 7))})
    elif path == "/api/vidsum/admin/globalux":
        handler._json({"ok": True, "countries": _globalux()})
    elif path in ("/vidsum/geo", "/vidsum/geo/"):
        _serve(handler, os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "vidsum_geo.html"))
    elif path == "/api/vidsum/admin/geo/review":
        handler._json({"ok": True, "suites": geo_suites.review(), "topics": TOPICS, "per_topic": geo_suites.PER_TOPIC})
    elif path == "/api/vidsum/admin/geo/alts":
        g = lambda k: (qs.get(k) or [""])[0]
        handler._json({"ok": True, "alts": geo_suites.alternatives(g("geo"), g("topic"))})
    elif path == "/api/vidsum/admin/geo/csv":
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["geo", "status", "section", "podcast", "rank_in_country", "score", "episodes", "days_since_last", "relaxed", "hosts", "feed"])
        for su in geo_suites.review():
            for t, pods in su["pods"].items():
                for p in pods:
                    w.writerow([su["name"], su["status"], t, p["name"], p["rank"], p["score"], p["episodes"], p["days_since"], p["relaxed"], ", ".join(p["hosts"]), p["feed"]])
        handler.send_response(200)
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")
        handler.send_header("Content-Type", "text/csv; charset=utf-8")
        handler.send_header("Content-Disposition", 'attachment; filename="pawed_geo_suites.csv"')
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    else:
        return False
    return True


def _set_geo_ctx(handler, qs=None):
    """?geo= wins (testing), then the signed-in user's saved content region / home region, then the cookie, then the visitor's country."""
    geo_suites.set_ctx(handler, qs)
    q = ((qs or {}).get("geo") or [""])[0] or re.search(r"[?&]geo=([A-Za-z_-]{2,20})", getattr(handler, "path", "") or "")
    if q:
        return
    try:
        u = current_user(handler)
        if u and u.get("id") != "admin-token":
            pr = get_vprefs(u["id"])
            sel = pr.get("contentGeos") or [g for g in (pr.get("contentGeo"),) if g in geo_suites.GEOS]
            if sel:
                geo_suites.set_geos(sel)
    except Exception:
        pass


def handle_get(handler, path, qs):
    if path.startswith("/person/") or path in ("/vidsum/people", "/vidsum/people/"):
        return _people_get(handler, path, qs)
    _REQ.roster = _roster_cookie(handler)
    if path == "/api/vidsum/eng":                         # a browser proves it is a person; only then does it learn the GA Measurement ID
        out = {"ok": False}
        try:
            import traffic
            if not rate_limited(handler, "eng", (20, 60)) and handler._consent() == "ok":
                ok, why = traffic.verify(handler, qs)
                if ok:
                    out = {"ok": True, "id": traffic.GA_IDS["pawed" if handler._is_pawed_host() else "jarcud"]}
        except Exception:
            pass
        handler._json(out)
        return True
    if path == "/api/vidsum/consent":                     # the banner's Accept / Decline press, counted anonymously
        try:
            import traffic
            if not rate_limited(handler, "consent", (20, 60)):
                traffic.consent_click(handler, (qs.get("v") or [""])[0][:1])
        except Exception:
            pass
        handler._json({"ok": True})
        return True
    _set_geo_ctx(handler, qs)
    if _geo_get(handler, path, qs):
        return True
    if path in ("/vidsum/articles", "/vidsum/articles/"):
        handler._html(index_html(), "no-store")
        return True
    if path.startswith("/reel/audio/") and path.endswith(".mp3"):        # the bundled narrated opening of a reel
        vv = path[len("/reel/audio/"):-4]
        fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "reel_intro", vv + ".mp3")
        if re.fullmatch(r"[\w-]{11}", vv) and os.path.exists(fp):
            with open(fp, "rb") as f:
                body = f.read()
            handler.send_response(200)
            handler.send_header("Content-Type", "audio/mpeg")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "public, max-age=3600")
            handler.end_headers()
            handler.wfile.write(body)
        else:
            handler._json({"error": "not found"}, 404)
        return True
    if path.startswith("/reel/"):                         # one episode's reels: the deck (embed=1) or the merged page (deck on top, article below)
        rs = urllib.parse.unquote(path[len("/reel/"):]).strip("/")
        a = None
        if rs and "/" not in rs and ".." not in rs:
            try:
                with open(os.path.join(ART_DIR, rs + ".json"), encoding="utf-8") as f:
                    a = json.load(f)
            except Exception as ex:
                log(f"reel page failed: {_scrub(str(ex))[:160]}")
        if not a:
            handler._json({"error": "reel not found"}, 404)
        elif (qs.get("embed") or [""])[0] == "1":
            import vidsum_deck
            try:
                r0 = int((qs.get("r") or ["0"])[0])
            except ValueError:
                r0 = 0
            base = (qs.get("b") or [""])[0]
            if not base.startswith("https://pawed.io/reel/"):
                base = "https://pawed.io/reel/" + urllib.parse.quote(a["slug"])
            pg = vidsum_deck.deck_html(a, request_lang(handler, qs), r0, base)
            if pg:
                handler._html(pg, "no-store")
            else:
                handler._json({"error": "no reels"}, 404)
        else:
            _serve_article(handler, a, qs)
        return True
    if path.startswith("/moment/"):                       # one golden moment as its own shareable page
        mm = re.fullmatch(r"/moment/([^/]+)/(\d{1,2})(\.png|/)?", path)
        pg, png = None, bool(mm and mm.group(3) == ".png")
        if mm:
            try:
                import vidsum_gems
                slug_m = urllib.parse.unquote(mm.group(1))
                if ".." not in slug_m:
                    with open(os.path.join(ART_DIR, slug_m + ".json"), encoding="utf-8") as f:
                        art_m = json.load(f)
                    lg = request_lang(handler, qs)
                    pg = vidsum_gems.card_png(art_m, int(mm.group(2)), lg) if png else vidsum_gems.moment_html(art_m, int(mm.group(2)), lg)
            except Exception as ex:
                log(f"moment page failed: {_scrub(str(ex))[:160]}")
                pg = None
        if pg and png:
            handler.send_response(200)
            handler.send_header("Content-Type", "image/png")
            handler.send_header("Content-Length", str(len(pg)))
            handler.send_header("Cache-Control", "public, max-age=3600")
            handler.end_headers()
            handler.wfile.write(pg)
        elif pg:
            handler._html(pg, "no-store")
        else:
            handler._json({"error": "moment not found"}, 404)
        return True
    if path.startswith(ART_PREFIX):
        slug = urllib.parse.unquote(path[len(ART_PREFIX):]).strip("/")
        mp_ = re.search(r"~([0-9a-z]{8})$", slug)
        if mp_:                                           # English-looking URL: <title words>~<id>
            slug = slug_for_sid(mp_.group(1)) or slug
        a = None
        if slug and "/" not in slug and ".." not in slug:
            try:
                with open(os.path.join(ART_DIR, slug + ".json"), encoding="utf-8") as f:
                    a = json.load(f)
            except Exception:
                a = None
        if not a:
            handler._json({"error": "article not found"}, 404)
        else:
            _serve_article(handler, a, qs)
        return True
    if path in ("/vidsum", "/vidsum/"):
        _serve(handler, NEWS_PAGE, default_lang(handler), _geo_preview(qs), crawl=True)
        return True
    if path in ("/vidsum/news", "/vidsum/news/"):            # old address of the portal
        handler.send_response(302)
        handler.send_header("Location", "/vidsum")
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return True
    if path.startswith("/vidsum/cover/") and path.endswith(".svg"):
        vid = path[len("/vidsum/cover/"):-4]
        a = _find_by_vid(vid) if re.fullmatch(r"[\w-]{11}", vid) else None
        body = cover_svg(a or {"vid": vid, "topic": "תרבות", "title": ""}, "en" if (qs.get("lang") or [""])[0] == "en" else "he").encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "image/svg+xml")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "public, max-age=3600")
        handler.end_headers()
        handler.wfile.write(body)
        return True
    if path == "/vidsum/pawed-logo.png":
        try:
            with open(os.path.join(_ASSETS, "pawed-logo.png"), "rb") as f:
                body = f.read()
            handler.send_response(200)
            handler.send_header("Content-Type", "image/png")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "public, max-age=86400")
            handler.end_headers()
            handler.wfile.write(body)
        except OSError:
            handler._json({"error": "logo missing"}, 404)
        return True
    if path == "/vidsum/pawed-wordmark.png":
        try:
            with open(os.path.join(_ASSETS, "pawed-wordmark.png"), "rb") as f:
                body = f.read()
            handler.send_response(200)
            handler.send_header("Content-Type", "image/png")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "public, max-age=86400")
            handler.end_headers()
            handler.wfile.write(body)
        except OSError:
            handler._json({"error": "logo missing"}, 404)
        return True
    if path == "/vidsum/addep.js":
        try:
            with open(os.path.join(_ASSETS, "vidsum_addep.js"), "rb") as f:
                body = f.read()
            handler.send_response(200)
            handler.send_header("Content-Type", "application/javascript; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-cache")
            handler.end_headers()
            handler.wfile.write(body)
        except OSError:
            handler._json({"error": "script missing"}, 404)
        return True
    if path in ("/vidsum/v1", "/vidsum/v1/"):
        _serve(handler, V1_PAGE)
        return True
    m_ = re.fullmatch(r"/r/([0-9a-z]{8})(?:/(\d{1,2}))?/?", path)          # short reel link: /r/<id> = the episode's reels, /r/<id>/<n> = reel n (opens fullscreen)
    if m_:
        slug = slug_for_sid(m_.group(1))
        a = None
        if slug:
            try:
                with open(os.path.join(ART_DIR, slug + ".json"), encoding="utf-8") as f:
                    a = json.load(f)
            except Exception:
                a = None
        if not a:
            handler._json({"error": "not found"}, 404)
        else:
            q2 = dict(qs)
            q2["r"] = [m_.group(2) or "0"]
            _serve_article(handler, a, q2)
        return True
    m_ = re.fullmatch(r"/a/([0-9a-z]{8})/?", path)
    if m_:
        slug = slug_for_sid(m_.group(1))
        if not slug:
            handler._json({"error": "not found"}, 404)
        else:
            handler.send_response(302)
            ql = (qs.get("lang") or [""])[0]
            handler.send_header("Location", "/vidsum/article/" + urllib.parse.quote(slug) + ("?lang=" + ql if ql in pawed_i18n.UI_LANGS else ""))
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        return True
    if path in ("/vidsum/bookmarks", "/vidsum/bookmarks/"):
        _serve(handler, BOOKMARKS_PAGE, default_lang(handler))
        return True
    if path == "/api/vidsum/bookmarks":
        user = _real_user(current_user(handler))
        handler._json({"ok": True, "signed": bool(user), "ids": get_bookmarks(user["id"]) if user else []})
        return True
    if path == "/api/vidsum/bookmarks/items":
        user = current_user(handler)
        want = [x for x in (qs.get("ids") or [""])[0].split(",") if re.fullmatch(r"[0-9a-z]{8}", x)][-300:]
        ul = request_lang(handler, qs)
        vis = _visible_source_ids(user)
        uid = user["id"] if user else None
        pr = get_vprefs(uid) if uid and uid != "admin-token" else {"hideBase": False, "hiddenBase": []}
        by = {}
        for i in news_items():
            k = pawed_bm.short_id(i["slug"])
            if k not in want:
                continue
            if vis is not None and not ((i["source_id"] in vis) or (not i["source_id"] and not i.get("submitted_by") and not pr["hideBase"] and not pr["hiddenBase"])
                                        or (uid and i.get("submitted_by") == uid)):
                continue                                  # private sources stay private; geo and language filters do not apply to what you saved
            trs = i.get("tr") or {}
            if ul in trs:
                i["title_en"], i["lead_en"] = trs[ul]
            by[k] = {"id": k, "slug": i["slug"], "title": i["title"], "title_en": i["title_en"], "lead": i["lead"], "lead_en": i["lead_en"], "channel": i["channel"],
                     "topic": i["topic"], "vid": i["vid"], "kind": i["kind"], "image": i["image"], "released": i["released"], "minutes": i["minutes"], "lang": i["lang"]}
        handler._json({"ok": True, "items": [by[k] for k in reversed(want) if k in by]})
        return True
    if path in ("/vidsum/sources", "/vidsum/sources/"):
        _serve(handler, SOURCES_PAGE, default_lang(handler), _geo_preview(qs))
        return True
    if path in ("/vidsum/topics", "/vidsum/topics/"):                       # the beginners' topic picker
        _serve(handler, TOPICS_PAGE, default_lang(handler), _geo_preview(qs))
        return True
    if path in ("/api/vidsum/topics", "/api/vidsum/topics/pods", "/api/vidsum/topics/others", "/api/vidsum/topics/countries"):          # public: browse the taxonomy and its podcasts without signing in
        import pawed_topics
        user = current_user(handler)
        g = lambda k: [x for x in ((qs.get(k) or [""])[0]).split(",") if x]
        hide = () if show_il(handler, qs, user) else ("he",)
        if path.endswith("/others"):                                          # Pawed sources outside the chosen sub-topics (unclassified ones are kept)
            keep = pawed_topics.topic_pod_keys([x for x in g("subs") if x in pawed_topics.SUB_PARENT])
            known = set(pawed_topics._load())
            ids = [c["id"] for c in _load_ch()["channels"] if c.get("owner_id") is None and not c["id"].startswith("pending-")
                   and pawed_topics.key_of(c["name"]) in known and pawed_topics.key_of(c["name"]) not in keep]
            handler._json({"ok": True, "hide": ids})
            return True
        if path.endswith("/countries"):
            handler._json(dict(ok=True, **pawed_topics.countries_view([x for x in g("subs") if x in pawed_topics.SUB_PARENT], hide)))
            return True
        if path.endswith("/pods"):
            subs = [x for x in g("subs") if x in pawed_topics.SUB_PARENT][:80]
            try:
                per = max(1, min(20, int((qs.get("per") or ["4"])[0])))
            except ValueError:
                per = 4
            handler._json({"ok": True, "pods": pawed_topics.pods_view(subs, g("langs"), hide, per, countries=[c.lower() for c in g("countries")])})
        else:
            handler._json(dict(ok=True, country=(viewer_country(handler) or "").lower(), **pawed_topics.topics_view(g("langs"), hide)))
        return True
    if path in ("/vidsum/charts", "/vidsum/charts/"):
        _serve(handler, CHARTS_PAGE, default_lang(handler), _geo_preview(qs))
        return True
    if path in ("/api/vidsum/charts", "/api/vidsum/charts/options"):      # public: no sign-in needed to browse
        import podscanner
        user = current_user(handler)
        hide = () if show_il(handler, qs, user) else ("he",)
        g = lambda k: [x for x in (qs.get(k) or [""])[0].split(",") if x]
        if path.endswith("/options"):
            handler._json(dict(ok=True, **podscanner.charts_options(hide)))
        else:
            try:
                pg = int((qs.get("page") or ["1"])[0])
            except ValueError:
                pg = 1
            handler._json(dict(ok=True, **podscanner.charts_query(g("country"), g("language"), g("genre"), pg, hide)))
        return True
    if path.rstrip("/") in ("/vidsum/terms", "/vidsum/privacy", "/vidsum/takedown"):
        import pawed_legal
        page = {"/vidsum/terms": pawed_legal.render_terms, "/vidsum/privacy": pawed_legal.render_privacy,
                "/vidsum/takedown": pawed_legal.render_takedown}[path.rstrip("/")]
        handler._html(page(request_lang(handler, qs)), "no-store")
        return True
    if path == "/api/vidsum/admin/takedowns":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import pawed_legal
            handler._json({"ok": True, "requests": pawed_legal.list_requests()})
        return True
    if path in ("/vidsum/index", "/vidsum/index/"):
        _serve(handler, INDEX_PAGE, default_lang(handler))
        return True
    if path in ("/vidsum/err", "/vidsum/err/"):
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
        else:
            _serve(handler, ERR_PAGE)
        return True
    if path == "/api/vidsum/admin/errstatus":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
        else:
            handler._json(err_status())
        return True
    if path in ("/vidsum/tweets", "/vidsum/tweets/"):
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
        else:
            _serve(handler, os.path.join(_ASSETS, "vidsum_tweets.html"))
        return True
    if path == "/api/vidsum/admin/tweet-match":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        import vidsum_tweets
        j = vidsum_tweets.JOBS.get((qs.get("id") or [""])[0])
        handler._json({"ok": bool(j), **(j or {})})
        return True
    if path == "/api/vidsum/admin/stt-mode":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        import podstt
        handler._json({"ok": True, "mode": stt_mode(), "choice": _stt_choice(), "groq_key": bool((secret("GROQ_API_KEY") or "").strip()), "deepinfra_key": bool((secret("DEEPINFRA_API_KEY") or "").strip()), "provider": podstt.whisper_provider()[0], "gemini_key": bool((secret("GEMINI_API_KEY") or "").strip()),
                       "groq_min_today": int(podstt._today_minutes("groq_stt")), "groq_cap_min": podstt.GROQ_DAILY_MIN,
                       "gemini_min_today": int(podstt._today_minutes()), "gemini_cap_min": podstt.DAILY_MINUTES,
                       "waiting": sum(1 for j in _load_jobs().values() if j.get("status") == "needs_transcript")})
        return True
    if path in ("/vidsum/stats", "/vidsum/stats/"):
        _serve(handler, STATS_PAGE)
        return True
    if path == "/api/vidsum/admin/transcripts":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            vid = (qs.get("vid") or [""])[0]
            if vid:
                fp = os.path.join(TR_DIR, vid + ".json") if re.fullmatch(r"[\w-]{11}", vid) else ""
                if fp and os.path.exists(fp):
                    with open(fp, encoding="utf-8") as f:
                        handler._json({"ok": True, "vid": vid, **json.load(f)})
                else:
                    handler._json({"error": "no transcript"}, 404)
            else:
                handler._json(transcripts_report((qs.get("lang") or [""])[0] or None, int((qs.get("limit") or ["0"])[0] or 0)))
        return True
    if path == "/api/vidsum/admin/yt-proxy-test":        # admin: can the server fetch a video's captions through YT_PROXY? (never prints the proxy)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import vidsum_gems
            vid = (qs.get("vid") or ["SBy6Hrv1Z7M"])[0]
            if not re.fullmatch(r"[\w-]{11}", vid):
                handler._json({"error": "bad vid"}, 400)
            else:
                t0 = time.time()
                us, msg = vidsum_gems.fetch_units(vid)
                handler._json({"ok": bool(us), "proxy_set": bool(vidsum_gems.YT_PROXY), "message": msg, "seconds": round(time.time() - t0, 1)})
        return True
    if path == "/api/vidsum/admin/reels-todo":           # admin: recent YouTube episodes that have no reels yet (the Mac job fetches their captions)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 21 * 86400))
            rows = []
            for a in _article_index():
                rv = vidsum_render.reel_vid(a)
                if not rv or a.get("reels") or (a.get("created") or "") < since or no_reels(a):
                    continue
                rows.append({"slug": a["slug"], "vid": rv, "tvid": a.get("vid") or rv, "created": a.get("created"),
                             "has_units": os.path.exists(os.path.join(TR_DIR, rv + ".units.json"))})
            rows.sort(key=lambda r: r["created"] or "", reverse=True)
            handler._json({"ok": True, "todo": rows[:20]})
        return True
    if path == "/api/vidsum/admin/gems":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import vidsum_gems
            sl = (qs.get("slug") or [""])[0]
            if sl and "/" not in sl and ".." not in sl:
                try:
                    a = vidsum_gems._full_article(sl)
                    handler._json({"ok": True, "slug": sl, "busy": sl in vidsum_gems._BUSY, "last": vidsum_gems._LAST.get(sl), "gems_at": a.get("gems_at"), "gems": a.get("gems") or []})
                except Exception:
                    handler._json({"error": "article not found"}, 404)
            else:
                handler._json({"ok": True, "auto": vidsum_gems.GEMS_AUTO, "busy": sorted(vidsum_gems._BUSY), "pending_recent": vidsum_gems.pending_recent(20)})
        return True
    if path == "/api/vidsum/admin/pod-topics":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import pawed_topics
            handler._json(dict(ok=True, **pawed_topics.stats()))
        return True
    if path == "/api/vidsum/admin/stats":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            handler._json(stats_report())
        return True
    if path in ("/vidsum/logs", "/vidsum/logs/"):
        _serve(handler, LOGS_PAGE)
        return True
    if path == "/api/vidsum/logs":
        if qs.get("history"):
            handler._json({"ok": True, "history": queue_history()})
            return True
        jobs = _load_jobs()
        cnt = {}
        for j in jobs.values():
            cnt[j.get("status", "?")] = cnt.get(j.get("status", "?"), 0) + 1
        qrows, qtotal = queue_view()
        handler._json({"ok": True, "now": time.strftime("%Y-%m-%d %H:%M:%S"), "summary": cnt, "total": len(jobs), "podcast_hours": podcast_hours(), "rate": extraction_rate(), "drain": queue_drain(jobs),
                       "events": _recent_events(int((qs.get("limit") or ["300"])[0])), "relay": relay_status_get(),
                       "queue": qrows, "queue_total": qtotal})
        return True
    if path == "/api/vidsum/lang":
        handler._json({"ok": True, "lang": request_lang(handler, qs)})
        return True
    if path == "/vidsum/reelviewer.js":
        import vidsum_deck
        body = vidsum_deck.viewer_script().encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/javascript; charset=utf-8")
        handler.send_header("Cache-Control", "public, max-age=300")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    m_sm = re.fullmatch(r"/sitemap-([a-z]{2,3})\.xml", path)
    if path in ("/robots.txt", "/sitemap.xml", "/llms.txt") or (m_sm and m_sm.group(1) in sitemap_langs()):
        body = (ROBOTS_TXT if path == "/robots.txt" else llms_txt() if path == "/llms.txt" else sitemap_xml(m_sm.group(1) if m_sm else None)).encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "text/plain; charset=utf-8" if path in ("/robots.txt", "/llms.txt") else "application/xml; charset=utf-8")
        handler.send_header("Cache-Control", "public, max-age=3600")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    if path == "/vidsum/nav.js":
        body = pawed_i18n.NAV_JS.encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/javascript; charset=utf-8")
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    if path == "/vidsum/i18n.js":
        body = pawed_i18n.js().encode("utf-8")
        handler.send_response(200)
        handler.send_header("Content-Type", "application/javascript; charset=utf-8")
        handler.send_header("Cache-Control", "public, max-age=300")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        return True
    if path == "/api/vidsum/sources":
        user = current_user(handler)
        signed = bool(user and user.get("id") != "admin-token")
        handler._json({"ok": True, "can_edit": bool(user), "admin": bool(user and user.get("admin")),
                       "me": ({"id": user["id"], "name": user.get("name") or user.get("email"), "avatar": user.get("avatar", "")}
                              if signed else None),
                       "prefs": get_vprefs(user["id"]) if signed else None, "hidden": sources_hidden_count(user) if signed else 0,
                       "hidden_base": ([{"id": c["id"], "name": c["name"]} for c in _load_ch()["channels"]
                                        if c.get("owner_id") is None and c["id"] in get_vprefs(user["id"])["hiddenBase"]]
                                       if signed else []),
                       "limit": MAX_USER_SOURCES, "verticals": TOPICS, "languages": LANGS, "sources": sources_view(user, not show_il(handler, qs, user))})
        return True
    if path == "/api/vidsum/admin/stt-windows":              # admin experiment: the production windowed Gemini transcription of one episode, stored beside (never over) the live transcript
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        vid = (qs.get("vid") or [""])[0]
        if not re.fullmatch(r"[\w-]{11}", vid):
            handler._json({"error": "bad vid"}, 400)
            return True
        fp = os.path.join(multiuser.DATA_DIR, f"stt_windows_{vid}.json")
        if (qs.get("run") or [""])[0] == "1":
            job = _load_jobs().get(vid)
            if not job or not job.get("audio"):
                handler._json({"error": "no such podcast job"}, 404)
                return True
            def work():
                t0 = time.time()
                try:
                    import podstt
                    r = podstt.transcribe(vid, job)
                    out = {"status": "done", "seconds": round(time.time() - t0), "transcript": r["transcript"]}
                except Exception as e:
                    out = {"status": "failed", "error": _scrub(str(e))[:300], "seconds": round(time.time() - t0)}
                with open(fp, "w", encoding="utf-8") as f:
                    json.dump(out, f, ensure_ascii=False)
            if os.path.exists(fp):
                os.remove(fp)
            threading.Thread(target=work, daemon=True).start()
            handler._json({"ok": True, "started": vid})
            return True
        try:
            with open(fp, encoding="utf-8") as f:
                handler._json({"ok": True, **json.load(f)})
        except OSError:
            handler._json({"ok": True, "status": "running or not started"})
        return True
    if path == "/api/vidsum/admin/stt-compare":
        import stt_test
        return stt_test.handle_get(handler, qs)
    if path == "/api/vidsum/admin/health":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        handler._json(health_report(qs))
        return True
    if path == "/api/vidsum/admin/memory":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        handler._json({"ok": True, **memory_report(trim=(qs.get("trim") or [""])[0] == "1")})
        return True
    if path == "/api/vidsum/admin/ytcheck":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        res = {"api_key": ytserver.api_enabled(), "captions_key": ytserver.captions_enabled()}
        src = (qs.get("source") or [""])[0] or next((c["id"] for c in _load_ch()["channels"] if c.get("kind") != "rss" and c["id"][:2] in ("UC", "PL")), "")
        if res["api_key"] and src:
            t0 = time.time()
            try:
                rows = ytserver.list_videos(src, 5)
                res["list"] = {"ok": True, "source": src, "n": len(rows), "ms": int((time.time() - t0) * 1000),
                               "newest": [{"vid": r["vid"], "title": r["title"][:50], "published": r["published"], "duration": r["duration"]} for r in rows[:3]]}
            except Exception as e:
                rows = []
                res["list"] = {"ok": False, "error": _scrub(str(e))[:240]}
            vid = (qs.get("vid") or [""])[0] or (rows[0]["vid"] if rows else "")
            if res["captions_key"] and vid:
                t0 = time.time()
                try:
                    c = ytserver.captions(vid)
                    res["captions"] = {"ok": True, "vid": vid, "ms": int((time.time() - t0) * 1000), "blocks": c["transcript"].count("\n") + 1,
                                       "chars": len(c["transcript"]), "source": c["source"], "title": c["title"][:50], "sample": c["transcript"][:80]}
                except Exception as e:
                    res["captions"] = {"ok": False, "vid": vid, "error": _scrub(str(e))[:300], "kind": type(e).__name__}
        handler._json({"ok": True, **res})
        return True
    if path == "/api/vidsum/admin/rss-debug":              # read-only: replay watch_rss's decision for one podcast source on the live data
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        name = (qs.get("name") or [""])[0]
        d = _load_ch()
        ch = next((c for c in d["channels"] if c.get("kind") == "rss" and (c["id"] == name or name in c.get("name", ""))), None)
        if not ch:
            handler._json({"ok": False, "error": "no such rss source"})
            return True
        out = {"id": ch["id"], "name": ch["name"], "added": ch.get("added"), "seen": len(ch.get("seen") or []), "backfill": bool(ch.get("backfill")),
               "owner": ch.get("owner_id"), "used_today": _used_today(d, time.strftime("%Y-%m-%d")), "cap": WATCH_DAILY_CAP,
               "waiting": sum(1 for j in _load_jobs().values() if j.get("status") == "needs_transcript"), "max_waiting": MAX_WAITING}
        try:
            t0 = time.time()
            feed = vidsum_feeds.parse_feed(vidsum_feeds.fetch(ch["feed_url"]))
            out["fetch_ms"] = int((time.time() - t0) * 1000)
            out["feed_items"] = len(feed["items"])
            seen = set(ch.get("seen") or [])
            jobs = _load_jobs()
            rows = []
            for it in sorted([i for i in feed["items"] if i["published_at"]], key=lambda i: i["published_at"], reverse=True)[:6]:
                e = vidsum_feeds.episode_id(it)
                a = _find_by_vid(e)
                rows.append({"eid": e, "pub": it["published_at"], "dur": it["duration"], "title": it["title"][:40], "in_seen": e in seen,
                             "job": (jobs.get(e) or {}).get("status"), "article": (a or {}).get("slug", "")[:30] if a else None})
            out["newest"] = rows
        except Exception as e:
            out["fetch_error"] = f"{type(e).__name__}: {str(e)[:200]}"
        handler._json({"ok": True, **out})
        return True
    if path == "/api/vidsum/admin/tokens":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        days = max(1, min(60, int((qs.get("days") or ["7"])[0])))
        cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - (days - 1) * 86400))
        rows = []
        try:
            with open(TOK_PATH, encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if r["t"][:10] >= cut:
                        rows.append(r)
        except OSError:
            pass
        with multiuser.db() as c:
            names = {r["id"]: (r["name"] or r["email"]) for r in c.execute("SELECT id,name,email FROM users").fetchall()}
        agg = lambda key: [dict(zip(("key", "calls", "in", "out"), (k, *v))) for k, v in sorted(
            ((k, [sum(1 for r in rows if key(r) == k), sum(r["in"] for r in rows if key(r) == k), sum(r["out"] for r in rows if key(r) == k)])
             for k in {key(r) for r in rows}), key=lambda kv: -(kv[1][1] + kv[1][2]))]
        handler._json({"ok": True, "days": days, "since": cut, "calls": len(rows), "total_in": sum(r["in"] for r in rows), "total_out": sum(r["out"] for r in rows),
                       "by_task": agg(lambda r: r["task"] + " · " + r["model"]), "by_day": agg(lambda r: r["t"][:10]),
                       "by_user": agg(lambda r: names.get(r["owner"], "Pawed (admin)") if r["owner"] else "Pawed (admin)")})
        return True
    if path == "/api/vidsum/admin/users":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        chs = _load_ch()["channels"]
        base_n = sum(1 for c in chs if c.get("owner_id") is None)
        with multiuser.db() as c:
            urows = {r["id"]: dict(r) for r in c.execute("SELECT id,email,name,last_seen FROM users").fetchall()}
        with _vdb() as c:
            prefs = {r["user_id"]: r for r in c.execute("SELECT * FROM vidsum_prefs").fetchall()}
        out = []
        for uid in set(urows) & ({c.get("owner_id") for c in chs if c.get("owner_id")} | set(prefs)):
            u, p = urows[uid], get_vprefs(uid)
            mine = [{"name": c["name"], "language": c.get("language"), "vertical": c.get("vertical"), "kind": c.get("kind") or "yt",
                     "off": c["id"] in p["hiddenBase"], "added": c.get("added", "")} for c in chs if c.get("owner_id") == uid]
            hid_base = [c["id"] for c in chs if c.get("owner_id") is None and c["id"] in p["hiddenBase"]]
            if not mine and not p["hideBase"] and not hid_base:
                continue
            out.append({"id": uid, "name": u.get("name") or "", "email": u.get("email") or "", "last_seen": u.get("last_seen") or "",
                        "sources": mine, "hide_all_base": p["hideBase"], "hidden_base": len(hid_base), "base_total": base_n})
        out.sort(key=lambda x: x["last_seen"], reverse=True)
        handler._json({"ok": True, "users": out})
        return True
    if path.startswith("/api/vidsum/catalog/"):
        user = current_user(handler)
        if not user:
            handler._json({"ok": False, "error": "sign in with Google first"}, 401)
            return True
        import podscanner
        if path == "/api/vidsum/catalog/suggest":
            pods = podscanner.catalog_suggest((qs.get("q") or [""])[0])
            if not show_il(handler, qs, user):
                pods = [p for p in pods if p["language"] != "he"]
            handler._json({"ok": True, "pods": pods})
        elif path == "/api/vidsum/catalog/options":
            langs, ctry = podscanner.catalog_options()
            if not show_il(handler, qs, user):
                langs.pop("he", None)
            handler._json({"ok": True, "languages": langs, "names": podscanner.LANG_NATIVE, "names_en": podscanner.LANG_ENGLISH, "countries": ctry, "topics": TOPICS, "rules": podscanner.QUALITY,
                           "default_strict": podscanner.DEFAULT_STRICT, "il": show_il(handler, qs, user)})
        elif path == "/api/vidsum/catalog/browse":
            g = lambda k: (qs.get(k) or [""])[0]
            if g("language") == "he" and not show_il(handler, qs, user):
                handler._json({"ok": True, "pods": [], "total": 0, "rules": podscanner.quality_for(g("strict") or podscanner.DEFAULT_STRICT)})
                return True
            st = g("strict")
            pods, total = podscanner.catalog_browse(g("language"), g("country"), g("topic"), strict=(st if st != "" else None))
            handler._json({"ok": True, "pods": pods, "total": total, "rules": podscanner.quality_for(st if st != "" else 10)})
        elif path == "/api/vidsum/catalog/select":        # the generic layer: weights per section + languages + strictness
            g = lambda k: (qs.get(k) or [""])[0]
            try:
                w = {t: max(0, min(10, int(v))) for t, v in json.loads(g("weights") or "{}").items() if t in TOPICS}
            except (ValueError, AttributeError):
                w = {}
            langs = [x for x in g("langs").split(",") if x]
            hide = () if show_il(handler, qs, user) else ("he",)
            st = g("strict")
            pods, counts = podscanner.catalog_select(w, langs, st if st != "" else None, podscanner.existing_source_name, hide)
            handler._json({"ok": True, "pods": pods, "counts": counts, "rules": podscanner.quality_for(st if st != "" else podscanner.DEFAULT_STRICT)})
        else:
            return False
        return True
    if path == "/api/vidsum/cooking":
        try:
            handler._json(cooking_today())
        except Exception as e:
            log(f"vidsum cooking failed: {str(e)[:120]}")
            handler._json({"ok": False, "error": "dishes unavailable"}, 500)
        return True
    if path == "/api/vidsum/live":
        handler._json({"ok": True, "items": live_events(), "source": "https://superca.ly"})
        return True
    if path == "/api/vidsum/me":
        user = current_user(handler)
        named = bool(user and user.get("id") != "admin-token")
        handler._json({"signed": bool(user), "admin": bool(user and user.get("admin")),
                       "name": (user.get("name") or user.get("email") or "") if named else "", "email": (user.get("email") or "") if named else "",
                       "avatar": (user.get("avatar") or "") if named else ""})
        return True
    if path == "/api/vidsum/rating":
        user = current_user(handler)
        ok = bool(user and user.get("id") != "admin-token")
        handler._json({"signed": ok, "rating": get_rating(user["id"], (qs.get("slug") or [""])[0]) if ok else 0})
        return True
    if path in ("/api/vidsum/index", "/api/vidsum/index/entry", "/api/vidsum/index/suggest"):
        import pawed_index
        user = current_user(handler)
        ul = request_lang(handler, qs)
        il = bool(show_il(handler, qs, user))
        ck = (ul, (user or {}).get("id"), il)
        _IDX_USED[ck] = (user, ul, il, time.time())
        hit = _IDX_C.get(ck)
        if hit and time.time() - hit[0] < 600:                  # kept fresh by _idx_warm_loop; only the first visit of a viewer class builds inline
            ents, by = hit[1], hit[2]
        else:
            ents, by = _idx_build(user, ul, il)
        nart = len(by)
        ek = (ck, path, (qs.get("q") or [""])[0], (qs.get("id") or [""])[0], (qs.get("offset") or ["0"])[0], (qs.get("limit") or ["25"])[0])
        if path == "/api/vidsum/index/entry":
            eh = _IDX_E.get(ek)
            if eh and time.time() - eh[0] < 300:
                handler._json(eh[1], eh[2])
                return True
        if path == "/api/vidsum/index":
            # the page lists and suggests only entries that cover 2+ articles; one-article names (11k of 16k) are found by typed search or /suggest
            handler._json({"ok": True, "lang": ul, "entries": [e for e in ents if e["n"] >= 2], "articles": nart, "trimmed": True})
            return True
        if path == "/api/vidsum/index/suggest":
            q = pawed_index.norm((qs.get("q") or [""])[0].strip())
            out = []
            if q:
                for e in ents:
                    if e["n"] >= 2 or e["id"].startswith("e:"):
                        continue
                    l, a = pawed_index.norm(e["l"]), pawed_index.norm(e.get("a") or "")
                    r = 0 if l.startswith(q) else 1 if a.startswith(q) else 2 if q in l else 3 if q in a else 9
                    if r < 9:
                        out.append((r, e))
                out.sort(key=lambda x: x[0])
            handler._json({"ok": True, "entries": [e for _, e in out[:8]]})
            return True
        qtext = (qs.get("q") or [""])[0].strip()
        corrected = ""
        if qtext:                                           # a typed search: all entries that match, their articles together
            mids, slugs, corrected = pawed_index.search(qtext, set(by))
            slugs = list(slugs)
            info = {"id": "q:" + qtext, "l": corrected or qtext, "a": "", "t": [], "n": len(slugs), "q": qtext, "corrected": bool(corrected)}
        else:
            eid = (qs.get("id") or [""])[0]
            info = next((e for e in ents if e["id"] == eid), None)
            _, slugs = pawed_index.articles_of(eid, set(by))
            if not info:
                handler._json({"ok": False, "error": "not found"}, 404)
                return True
        rows = []
        for s in slugs:
            i = by[s]
            rows.append({"slug": s, "title": i["title"] if ul == "he" else (i.get("title_en") or i["title"]), "hosts": pawed_index.hosts_of(i["channel"]),
                         "channel": i["channel"], "lang": i.get("lang") or "", "afc": i.get("afc") or "", "released": i["released"]})
        rows.sort(key=lambda r: r["released"], reverse=True)
        total = len(rows)
        try:
            off = max(0, int((qs.get("offset") or ["0"])[0]))
            lim = min(50, max(1, int((qs.get("limit") or ["25"])[0])))
        except ValueError:
            off, lim = 0, 25
        rows = rows[off:off + lim]
        terms = pawed_index.terms_for(None, corrected or qtext) if qtext else pawed_index.terms_for(eid)
        for r in rows:                                      # the line where the searched word is mentioned (a few files read per page, never the whole list)
            sn = pawed_index.snippet(r["slug"], terms, prefer_he=(ul == "he"))
            if sn:
                r["snip"], r["hl"] = sn["t"], sn["hl"]
        resp = {"ok": True, "lang": ul, "entry": info, "articles": rows, "total": total, "offset": off}
        if len(_IDX_E) > 300:
            _IDX_E.clear()
        _IDX_E[ek] = (time.time(), resp, 200)
        handler._json(resp)
        return True
    if path == "/api/vidsum/reelfeed":                    # fullscreen viewer: the next reels (2 per episode; same language + category, English can show up anywhere)
        import vidsum_deck
        user = current_user(handler)
        frm = (qs.get("from") or [""])[0]
        seen = set(x for x in ((qs.get("seen") or [""])[0]).split(",") if x)
        ul = request_lang(handler, qs)
        items = news_items()
        cur = next((i for i in items if i["slug"] == frm), None)
        out = []
        if cur:
            vis = _visible_source_ids(user)
            il = show_il(handler, qs, user)
            def _ok(i):
                if vis is not None and not ((i["source_id"] in vis) or (not i["source_id"] and not i.get("submitted_by"))):
                    return False
                if not il and i.get("lang") == "he":
                    return False
                return not (ul != "he" and not i.get("title_en"))
            try:
                out = vidsum_deck.reel_feed(cur, seen | {frm}, {i["slug"]: i for i in items if _ok(i)}, ul)
            except Exception as ex:
                log(f"reelfeed failed: {_scrub(str(ex))[:160]}")
        handler._json({"ok": True, "items": out, "platform": viewer_platform(handler, user)})
        return True
    if path == "/api/vidsum/reelcaps":
        import vidsum_deck
        sl = (qs.get("slug") or [""])[0]
        out, st = None, "none"
        if sl and "/" not in sl and ".." not in sl:
            try:
                with open(os.path.join(ART_DIR, sl + ".json"), encoding="utf-8") as f:
                    out, st = vidsum_deck.reel_caps(json.load(f), request_lang(handler, qs))
            except Exception as ex:
                log(f"reelcaps failed: {_scrub(str(ex))[:160]}")
        handler._json({"ok": True, "pending": st == "pending", "caps": ({str(k): v for k, v in enumerate(out)} if out else None)})
        return True
    if path == "/api/vidsum/admin/reel-reviews":             # admin: the human verdicts on reels, {"slug:start_second": {content, cut, captions: "up"|"down"|"", note, at}}
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        sl = (qs.get("slug") or [""])[0]
        rv = _load_reel_reviews()
        handler._json({"ok": True, "reviews": {k: v for k, v in rv.items() if not sl or k.startswith(sl + ":")}})
        return True
    if path == "/api/vidsum/admin/set-title":               # admin: replace one article's Hebrew title (slug=, title=, run=1); the old title is logged
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        slug = (qs.get("slug") or [""])[0]
        title = ((qs.get("title") or [""])[0]).strip()
        fp = os.path.join(ART_DIR, os.path.basename(slug) + ".json")
        if not slug or not title or len(title) > 140 or not os.path.exists(fp):
            handler._json({"error": "bad slug or title"}, 400)
            return True
        with open(fp, encoding="utf-8") as f:
            a = json.load(f)
        if (qs.get("run") or [""])[0] == "1":
            log(f"vidsum set-title {slug[:40]}: {a.get('title')!r} -> {title!r}")
            a["title"] = title
            _write_article(a)
        handler._json({"ok": True, "before": a.get("title"), "after": title, "applied": (qs.get("run") or [""])[0] == "1"})
        return True
    if path == "/api/vidsum/admin/validate-he":             # admin: run the Hebrew validation pass over existing articles (day=YYYY-MM-DD, source=transcript source, run=1 starts)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        day = (qs.get("day") or [time.strftime("%Y-%m-%d")])[0]
        srcf = (qs.get("source") or [""])[0]
        if (qs.get("run") or [""])[0] == "1" and not _VHE.get("running"):
            def _go():
                import vidsum_validate
                _VHE.clear()
                _VHE.update({"running": True, "day": day, "source": srcf, "seen": 0, "changed": 0, "errors": 0, "changes": []})
                try:
                    for n in sorted(os.listdir(ART_DIR)):
                        if not n.endswith(".json"):
                            continue
                        try:
                            with open(os.path.join(ART_DIR, n), encoding="utf-8") as f:
                                a = json.load(f)
                            if not str(a.get("created") or "").startswith(day):
                                continue
                            if srcf:
                                try:
                                    with open(os.path.join(TR_DIR, (a.get("vid") or "") + ".json"), encoding="utf-8") as f:
                                        if (json.load(f).get("source") or "") != srcf:
                                            continue
                                except (OSError, ValueError):
                                    continue
                            _VHE["seen"] += 1
                            before = json.dumps({k: a.get(k) for k in ("title", "standfirst", "lead", "key_points", "blocks")}, ensure_ascii=False, sort_keys=True)
                            b = vidsum_validate.validate_hebrew(json.loads(json.dumps(a)), a.get("vid") or "")
                            after = json.dumps({k: b.get(k) for k in ("title", "standfirst", "lead", "key_points", "blocks")}, ensure_ascii=False, sort_keys=True)
                            if after != before:
                                _write_article(b)
                                _VHE["changed"] += 1
                                _VHE["changes"].append({"slug": a["slug"][:50], "title_before": (a.get("title") or "")[:80], "title_after": (b.get("title") or "")[:80]})
                        except Exception as e:
                            _VHE["errors"] += 1
                            log(f"vidsum validate-he {n}: {str(e)[:120]}")
                finally:
                    _VHE["running"] = False
            threading.Thread(target=_go, daemon=True).start()
        handler._json({"ok": True, **_VHE})
        return True
    if path == "/api/vidsum/admin/reel-sums":                # admin: backfill the one-sentence summary of every reel with Gemini Flash (run=1 starts the worker; no run = progress)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import vidsum_gems
            if (qs.get("run") or [""])[0] == "1" and not vidsum_gems._RS["running"]:
                threading.Thread(target=vidsum_gems.reel_sums_all, daemon=True).start()
                time.sleep(0.3)
            handler._json({"ok": True, **vidsum_gems._RS})
        return True
    if path == "/api/vidsum/admin/bandwidth":               # admin: outbound bytes per day and per route group (Render bandwidth warning: what is serving it?)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import bandwidth
            handler._json(bandwidth.report(int((qs.get("days") or ["31"])[0] or 31)))
        return True
    if path == "/api/vidsum/admin/validation":               # admin: what the validation pass found and fixed on recently written articles
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        rows = []
        try:
            import vidsum_validate
            with open(vidsum_validate.LOG_PATH, encoding="utf-8") as f:
                for line in f.readlines()[-200:]:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
        handler._json({"ok": True, "n": len(rows), "with_issues": sum(1 for r in rows if r.get("issues") or r.get("applied")), "rows": rows[-60:]})
        return True
    if path == "/api/vidsum/admin/article-text":             # admin: the written text of one article (all languages) for the text-quality audit
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        sl = (qs.get("slug") or [""])[0]
        if not sl or "/" in sl or ".." in sl:
            handler._json({"error": "bad slug"}, 400)
            return True
        try:
            with open(os.path.join(ART_DIR, sl + ".json"), encoding="utf-8") as f:
                a = json.load(f)
        except Exception:
            handler._json({"error": "not found"}, 404)
            return True
        cap = lambda o: json.loads(json.dumps(o, ensure_ascii=False)[:30000]) if len(json.dumps(o, ensure_ascii=False)) <= 30000 else json.dumps(o, ensure_ascii=False)[:30000]
        tr = a.get("tr") if isinstance(a.get("tr"), dict) else {}
        handler._json({"ok": True, "slug": a["slug"], "vid": a.get("vid"), "kind": a.get("kind"), "channel": a.get("channel"), "lang": a.get("lang"), "created": a.get("created"),
                       "title": a.get("title"), "subtitle": a.get("subtitle"), "title_en": a.get("title_en"), "key_points": a.get("key_points"), "blocks": cap(a.get("blocks")),
                       "en": cap(a.get("en")), "tr_langs": sorted(tr), "tr": {lg: cap(v) for lg, v in list(tr.items())[:3]},
                       "reels": [{"t": g.get("t"), "te": g.get("te"), "sum": g.get("sum"), "rk": g.get("rk")} for g in (a.get("reels") or [])[:12]],
                       "engine": a.get("engine"), "source": a.get("source")})
        return True
    if path == "/api/vidsum/admin/reel-audit":              # admin: everything a reviewer needs to judge one episode's reels (content, cut edges, captions per language)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        import vidsum_deck, vidsum_gems
        sl = (qs.get("slug") or [""])[0]
        if not sl or "/" in sl or ".." in sl:
            handler._json({"error": "bad slug"}, 400)
            return True
        try:
            with open(os.path.join(ART_DIR, sl + ".json"), encoding="utf-8") as f:
                a = json.load(f)
        except Exception:
            handler._json({"error": "not found"}, 404)
            return True
        units = vidsum_gems._load_units(vidsum_gems.ukey(a)) or []
        src, picks = vidsum_gems.reel_picks(a, 4)
        rl = a.get("reels") or []
        out = []
        for i in picks if src == "reels" else []:
            g = rl[i]
            ua, ub = g["u"]
            ut = lambda lo, hi: " ".join(u["t"] for u in units[max(0, lo):hi + 1])
            last = (units[min(ub, len(units) - 1)]["t"] if units else "").rstrip()
            out.append({"idx": i, "start": g.get("ps"), "end": g.get("pe"), "seconds": round((g.get("pe") or 0) - (g.get("ps") or 0), 1), "rank": g.get("rk"),
                        "title": g.get("t"), "title_en": g.get("te"), "summary": g.get("sum"),
                        "text": ut(ua, ub), "before": ut(ua - 3, ua - 1), "after": ut(ub + 1, ub + 3),
                        "first_unit_turn": bool(units[ua].get("turn")) if units and ua < len(units) else None,
                        "ends_with_terminal_punct": last[-1:] in ".?!…\"'" if last else None,
                        "starts_lowercase": (units[ua]["t"][:1].islower() if units and ua < len(units) else None)})
        caps, langs = {}, ["he", "en"]
        try:
            for fn in os.listdir(TR_DIR):
                m = re.fullmatch(re.escape(vidsum_gems.ukey(a)) + r"\.caps\.([\w-]+)\.json", fn)
                if m and m.group(1) not in langs:
                    langs.append(m.group(1))
        except OSError:
            pass
        for lg in langs:
            try:
                c, st = vidsum_deck.reel_caps(a, lg)
            except Exception as ex:
                c, st = None, "error: " + str(ex)[:80]
            caps[lg] = {"status": st, "clips": len(c or []), "lines": sum(len(x) for x in (c or [])), "empty_clips": sum(1 for x in (c or []) if not x),
                        "sample": (c[0][:2] if c and c[0] else None)}
        handler._json({"ok": True, "slug": a["slug"], "title": a.get("title"), "channel": a.get("channel"), "kind": a.get("kind"), "lang": a.get("lang"),
                       "created": a.get("created"), "subtitle": a.get("subtitle"), "key_points": (a.get("key_points") or [])[:8], "units": len(units),
                       "source": src, "reels": out, "captions": caps})
        return True
    if path == "/api/vidsum/moments":
        import vidsum_gems
        handler._json({"ok": True, "moments": vidsum_gems.moments_feed()})
        return True
    if path == "/api/vidsum/news":
        user = current_user(handler)
        if not (user and user.get("admin")) and rate_limited(handler):
            handler.send_response(429)
            handler.send_header("Retry-After", "30")
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            body = b'{"ok": false, "error": "too many requests"}'
            handler.send_header("Content-Length", str(len(body)))
            handler.end_headers()
            handler.wfile.write(body)
            return True
        with _NEWS_SEM:
            as_id = (qs.get("as") or [""])[0]
            if as_id and user and user.get("admin"):                      # admin preview: the homepage exactly as that user gets it
                with multiuser.db() as c:
                    r = c.execute("SELECT id,email,name FROM users WHERE id=?", (as_id,)).fetchone()
                if r:
                    user = {"id": r["id"], "email": r["email"], "name": r["name"], "admin": False}
            items = news_items()
            ul = request_lang(handler, qs)
            for i in items:                                  # a de/fr/it/es/pt/nl visitor gets that edition's headline where it exists, English otherwise
                trs = i.pop("tr", None)
                if trs and ul in trs:
                    i["title_en"], i["lead_en"] = trs[ul]
            vis = _visible_source_ids(user)
            personal = vis is not None and bool(user)
            if vis is not None:                              # guests and signed-in users: private sources and one-off episodes stay private
                uid = user["id"] if user else None
                pr = get_vprefs(uid) if uid else {"hideBase": False, "hiddenBase": []}
                base_ok = not pr["hideBase"]
                custom = bool(pr["hideBase"] or pr["hiddenBase"])        # an article we cannot tie to a source is only shown to people on the default roster
                items = [i for i in items if (i["source_id"] in vis) or (not i["source_id"] and not i.get("submitted_by") and base_ok and not custom)
                         or (uid and i.get("submitted_by") == uid)]
            if vis is None and user and user.get("admin") and user.get("id") != "admin-token":
                owners = {c["id"]: c.get("owner_id") for c in _load_ch()["channels"]}        # an admin's homepage is the Pawed roster, not other users' private sources
                items = [i for i in items if not owners.get(i["source_id"]) and not i.get("submitted_by")]
            if not show_il(handler, qs, user):                # outside Israel and no Israeli flag chosen: no Hebrew-audio content at all
                items = [i for i in items if i.get("lang") != "he"]
            if ul != "he":                                   # no English title yet: hold it back rather than show a Hebrew headline
                items = [i for i in items if i.get("title_en")]
            gone = removed_topics(user)
            if gone:                                         # a switched-off section loses its tab and every article filed under it
                items = [dict(i, topics=[t for t in i["topics"] if t not in gone]) for i in items if i["topic"] not in gone]
            items = add_local_rank(items)
            pick = _roster_cookie(handler, True)
            if pick:                                         # the topics picker adds to the feed, never replaces it: picked sources come first
                items = [i for i in items if i.get("source_id") in pick] + [i for i in items if i.get("source_id") not in pick]
            if len(items) > NEWS_CAP and (qs.get("all") or [""])[0] != "1":      # the homepage needs the newest stories, not the whole archive: 2000 rows were a 4 MB / 1 MB-brotli first load
                keep = {i["slug"] for i in sorted(items, key=lambda i: i.get("rk") or i.get("released") or "", reverse=True)[:NEWS_CAP]}
                items = [i for i in items if i["slug"] in keep]
            handler._json({"ok": True, "topics": [t for t in TOPICS if t not in gone], "items": items, "personal": personal,
                           "me": ({"name": user.get("name") or user.get("email")} if user and user.get("id") != "admin-token" else None),
                           "platform": viewer_platform(handler, user)})
            return True
    if path == "/api/vidsum/channels":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            d = _load_ch()
            handler._json({"ok": True, "channels": [{k: v for k, v in c.items() if k != "seen"} | {"seen": len(c.get("seen", []))}
                                                    for c in d["channels"]], "log": d["log"][-20:]})
        return True
    if path == "/api/vidsum/articles":
        handler._json({"ok": True, "articles": [
            {k: a.get(k) for k in ("slug", "title", "subtitle", "vid", "channel", "created")} for a in _article_index()]})
        return True
    if path == "/api/vidsum/relay/sources":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            handler._json({"ok": True, "sources": [
                {"id": c["id"], "name": c["name"], "added": c.get("added", ""), "backfill": bool(c.get("backfill")),
                 "daily": c.get("cadence") == "daily", "pub_days": c.get("pub_days") or [], "seen": (c.get("seen") or [])[-300:]} for c in _load_ch()["channels"] if not c["id"].startswith("pending-") and c.get("kind") != "rss"]})
        return True
    if path == "/api/vidsum/links/audit":                 # every article that carries a platform link, for the Mac-side link auditor
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            rows = []
            for a in sorted(_article_index(), key=lambda x: x.get("published_at") or x.get("created") or "", reverse=True):
                lk = a.get("links") or {}
                if not (lk.get("spotify") or lk.get("apple") or lk.get("youtube")) and a.get("kind") != "rss" and not a.get("url"):
                    continue
                rows.append({"slug": a["slug"], "kind": a.get("kind") or "youtube", "vid": a.get("vid"), "channel": a.get("channel", ""),
                             "src_title": a.get("src_title") or a.get("title", ""), "published": (a.get("published") or a.get("created") or "")[:10],
                             "duration": a.get("duration") or 0, "url": a.get("url") or "", "audited": lk.get("audited") or "",
                             "links": {k: lk[k] for k in ("spotify", "apple", "youtube") if lk.get(k)}})
            handler._json({"ok": True, "articles": rows})
        return True
    if path == "/api/vidsum/links/todo":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            lim = int((qs.get("limit") or ["20"])[0])
            today = time.strftime("%Y-%m-%d")
            todo = []
            need_yt = (qs.get("need") or [""])[0] == "youtube"
            old3 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 3 * 86400))
            old30 = time.strftime("%Y-%m-%d", time.localtime(time.time() - 30 * 86400))
            for a in sorted(_article_index(), key=lambda x: x.get("published_at") or x.get("created") or "", reverse=True):
                lk = a.get("links") or {}
                if need_yt:                       # podcast episodes still without a YouTube video: retry every 3 days for a month
                    if a.get("kind") != "rss" or lk.get("youtube") or not a.get("vid"):
                        continue
                    if (a.get("published") or a.get("created") or "")[:10] < old30 or (lk.get("yt_checked") or "") >= old3:
                        continue
                    todo.append({"slug": a["slug"], "vid": a["vid"], "channel": a.get("channel", ""), "title": a.get("src_title") or a.get("title", ""),
                                 "published": (a.get("published") or a.get("created") or "")[:10], "duration": a.get("duration") or 0})
                    if len(todo) >= lim:
                        break
                    continue
                if not a.get("vid") or (lk.get("apple") and lk.get("spotify")):
                    continue
                if not (qs.get("recheck") or [""])[0] and lk.get("checked") and lk["checked"] >= time.strftime("%Y-%m-%d", time.localtime(time.time() - 3 * 86400)):
                    continue                      # looked recently; new episodes appear on podcast feeds late, retry after 3 days (recheck=1 ignores this)
                todo.append({"slug": a["slug"], "vid": a["vid"], "channel": a.get("channel", ""), "src_title": a.get("src_title", ""),
                             "published": a.get("published") or "", "duration": a.get("duration") or 0})
                if len(todo) >= lim:
                    break
            handler._json({"ok": True, "todo": todo})
        return True
    if path == "/api/vidsum/relay/queue":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            handler._json({"ok": True, "queue": relay_queue(int((qs.get("limit") or ["15"])[0])),
                           "need_dates": [a["vid"] for a in _article_index() if a.get("vid") and not a.get("published_at") and a.get("kind") != "rss"][:25]})
        return True
    if path == "/api/vidsum/diag":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        vid = (qs.get("id") or ["h_hXk-1fP50"])[0]
        res = {}
        try:
            h = _http(f"https://www.youtube.com/watch?v={vid}")
            res["watch_page"] = {"bytes": len(h), "lengthSeconds": bool(re.search(r'"lengthSeconds"', h)),
                                 "bot_wall": ("confirm you" in h and "bot" in h), "consent": "consent.youtube" in h}
        except Exception as e:
            res["watch_page"] = {"error": str(e)[:160]}
        import subprocess, sys, tempfile, glob
        try:
            with tempfile.TemporaryDirectory() as tmp:
                p = subprocess.run([sys.executable, "-m", "yt_dlp", "--skip-download", "--write-auto-subs", "--sub-langs", "he,iw,en.*",
                                    "--sub-format", "vtt", "--no-warnings", "-o", os.path.join(tmp, "s"),
                                    f"https://www.youtube.com/watch?v={vid}"], capture_output=True, text=True, timeout=90)
                res["captions"] = {"files": [os.path.basename(f) for f in glob.glob(os.path.join(tmp, "*.vtt"))],
                                   "stderr": (p.stderr or "")[-300:]}
        except Exception as e:
            res["captions"] = {"error": str(e)[:200]}
        try:
            p = subprocess.run([sys.executable, "-m", "yt_dlp", "-f", "bestaudio", "-g", "--no-warnings",
                                f"https://www.youtube.com/watch?v={vid}"], capture_output=True, text=True, timeout=90)
            res["audio_url"] = {"ok": p.returncode == 0 and p.stdout.startswith("http"), "stderr": (p.stderr or "")[-300:]}
        except Exception as e:
            res["audio_url"] = {"error": str(e)[:200]}
        handler._json({"ok": True, **res})
        return True
    if path == "/api/vidsum/job":
        vid = (qs.get("id") or [""])[0]
        j = _load_jobs().get(vid)
        handler._json({"ok": bool(j), **(j or {})})
        return True
    return False


def delete_article(slug, vid=None):
    n = 0
    for a in _articles():
        if a["slug"] == slug or (vid and a.get("vid") == vid):
            try:
                os.remove(os.path.join(ART_DIR, a["slug"] + ".json"))
                n += 1
                with LOCK:
                    jobs = _load_jobs()
                    jobs.pop(a.get("vid"), None)
                    _save_jobs(jobs)
            except OSError:
                pass
    return n


def patch_release(vid, published_at):
    """Admin: set an article's real release moment (ISO, UTC)."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", published_at or ""):
        raise ValueError("published_at must look like 2026-10-17T09:30:00Z")
    for a in _articles():
        if a.get("vid") == vid:
            a["published_at"], a["published"] = published_at, published_at[:10]
            tmp = os.path.join(ART_DIR, a["slug"] + ".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(a, f, ensure_ascii=False, indent=1)
            os.replace(tmp, os.path.join(ART_DIR, a["slug"] + ".json"))
            return True
    return False


def import_article(req):
    """Admin: store a hand-edited article dict (must have title, standfirst, topic, vid, blocks)."""
    for k in ("title", "standfirst", "topic", "vid", "blocks"):
        if not req.get(k):
            raise ValueError(f"missing {k}")
    if req["topic"] not in TOPICS:
        raise ValueError("bad topic")
    vid = req["vid"]
    delete_article("", vid)
    dur, pub = _video_meta(vid)
    art = {"slug": _unique_slug(req["title"], vid), "url": f"https://www.youtube.com/watch?v={vid}",
           "created": time.strftime("%Y-%m-%d %H:%M:%S"), "duration": dur, "published": pub, "lead": req["standfirst"],
           "method": "manual", **{k: v for k, v in req.items() if k not in ("slug",)}}
    os.makedirs(ART_DIR, exist_ok=True)
    with open(os.path.join(ART_DIR, art["slug"] + ".json"), "w", encoding="utf-8") as f:
        json.dump(art, f, ensure_ascii=False, indent=1)
    _set_job(vid, status="done", slug=art["slug"], title=art["title"], error="")
    return art["slug"]


def fix_article_text(slug, old, new):
    """Admin: replace a wrong string in every text field of a stored article (all languages), in place; slug, dates and media untouched."""
    fp = os.path.join(ART_DIR, os.path.basename(slug) + ".json")
    with open(fp, encoding="utf-8") as f:
        art = json.load(f)
    n = [0]

    def walk(x):
        if isinstance(x, str):
            if old in x:
                n[0] += x.count(old)
                return x.replace(old, new)
            return x
        if isinstance(x, list):
            return [walk(i) for i in x]
        if isinstance(x, dict):
            return {k: (v if k in ("slug", "url", "vid") else walk(v)) for k, v in x.items()}
        return x
    art = walk(art)
    if n[0]:
        tmp = fp + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(art, f, ensure_ascii=False, indent=1)
        os.replace(tmp, fp)
        try:
            pawed_index.refresh_slug(slug)
        except Exception:
            pass
    return n[0]


def _geo_post(handler, path, req):
    user = current_user(handler)
    if not (user and user.get("admin")):
        handler._json({"error": "forbidden"}, 403)
        return True
    try:
        g = geo_suites.norm(req.get("geo"))
        if path == "/api/vidsum/admin/geo/regenerate":
            if req.get("geo") == "all":
                geo_suites.propose_all()
            else:
                geo_suites.propose(g)
            handler._json({"ok": True})
        elif path == "/api/vidsum/admin/geo/pick":
            geo_suites.pick(g, str(req.get("topic") or ""), req.get("remove") or None, req.get("add") or None)
            handler._json({"ok": True})
        elif path == "/api/vidsum/admin/geo/retag":
            handler._json({"ok": True, **geo_suites.retag(dry=req.get("apply") is not True)})
        elif path == "/api/vidsum/admin/geo/activate":
            handler._json({"ok": True, **geo_suites.activate(g)})
        else:
            return False
    except (ValueError, KeyError) as e:
        handler._json({"ok": False, "error": str(e)[:200]}, 400)
    return True


REEL_REVIEWS_PATH = os.path.join(multiuser.DATA_DIR, "reel_reviews.json")


def _load_reel_reviews():
    try:
        with open(REEL_REVIEWS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _people_get(handler, path, qs):
    """Creator pages pilot: admin only, everyone else sees a plain 404."""
    import pawed_people
    import pawed_people_backfill
    import pawed_people_page
    import pawed_show_profiles
    import pawed_people_i18n
    import pawed_quote_tr
    user, status, body = current_user(handler), 404, "Not found"
    if user and user.get("admin"):
        built, store = pawed_people_backfill.cached(), pawed_people.load_store()
        shows, chans = pawed_show_profiles.load(), {c["id"]: c for c in _load_ch()["channels"]}
        def face(p, cards):
            sources = [(cards.get(a["vid"]) or {}).get("source_id") for a in p["apps"] if a["role"] == "creator"]
            return pawed_show_profiles.for_person(p, sources, chans, shows, wd)
        wd = dict((built or {}).get("store", {}).get("wikidata") or {}, **pawed_people_backfill.load_wd())
        if path.startswith("/vidsum/people"):
            cards = {i.get("vid"): i for i in public_items()}
            status, body = 200, pawed_people_page.render_list(
                built["people"] if built else {}, q=(qs.get("q") or [""])[0].strip(),
                backfill=built["stats"] if built else {"pages": "building, ready a few minutes after a restart"},
                cards=cards, faces={s: face(p, cards) for s, p in (built["people"] if built else {}).items() if any(a["role"] == "creator" for a in p["apps"])})
        elif not built:
            status, body = 200, pawed_people_page.render_building()
        else:
            slug = urllib.parse.unquote(path[len("/person/"):]).strip("/")
            p, cards = built["people"].get(slug), {}
            if p:
                cards = {i.get("vid"): i for i in public_items()}
                p = pawed_people_backfill.visible_only(pawed_people_backfill.fill_with(slug), set(cards))
            if p:
                view = dict(built["store"], quotes=store["quotes"], reels=store["reels"])
                _, reels = pawed_people.person_media(p, view)
                native = pawed_people_i18n.profile_lang(p, cards)
                lang = "en" if (qs.get("lang") or [""])[0] == "en" else native
                quotes = pawed_quote_tr.apply(pawed_people_backfill.highlights(p, lambda s: pawed_people._read(ART_DIR, s), lang=lang), lang)
                labels = pawed_quote_tr.load().get("names|" + p["qid"]) if p.get("qid") else None
                reels += pawed_people_backfill.reels_of(p, view)
                on_air = any(a["role"] != "mentioned" for a in p["apps"])
                status, body = 200, pawed_people_page.render_person(p, quotes, reels, lang, slug=slug if on_air else "", cards=cards, face=face(p, cards), native=native,
                                                                 native_name=pawed_people_i18n.native_name(p, lang, quotes, labels or {}) if lang != "en" else "")
    data = body.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)
    return True


def handle_post(handler, path, req):
    if path == "/api/vidsum/admin/people/quotes":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import pawed_people_backfill
            threading.Thread(target=pawed_people_backfill.quotes_for_person, args=(str(req.get("slug") or ""),), daemon=True, name="people-quotes").start()
            handler._json({"ok": True})
        return True
    if path == "/api/vidsum/admin/people/pilot":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            import pawed_people
            threading.Thread(target=pawed_people.run_pilot, daemon=True, name="people-pilot").start()
            handler._json({"ok": True})
        return True
    _REQ.roster = None
    _set_geo_ctx(handler)
    if path == "/api/vidsum/admin/retranscribe":              # admin: queue a podcast episode for a fresh server transcription, optionally in a forced language
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        vid = str(req.get("vid") or "")
        fl = str(req.get("lang") or "").lower()
        if not re.fullmatch(r"[\w-]{11}", vid) or vid not in _load_jobs() or (fl and not re.fullmatch(r"[a-z]{2,3}", fl)):
            handler._json({"error": "bad vid or lang"}, 400)
            return True
        _set_job(vid, status="needs_transcript", error="", force_lang=fl, srv_claim=0, groq_stt="", gemini_stt="", gstt_next=0, priority=time.strftime("%Y-%m-%d %H:%M:%S"))
        handler._json({"ok": True, "vid": vid, "lang": fl})
        return True
    if path == "/api/vidsum/admin/stt-mode":                 # admin: choose who transcribes podcasts, optionally store the Groq key (never returned)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        gk = str(req.get("groq_key") or "").strip()
        if gk:
            if not re.fullmatch(r"gsk_[\w-]{20,200}", gk):
                handler._json({"error": "that does not look like a Groq key (starts with gsk_)"}, 400)
                return True
            with LOCK:
                try:
                    with open(multiuser.SECRETS_PATH, encoding="utf-8") as f:
                        sec = json.load(f)
                except Exception:
                    sec = {}
                sec["GROQ_API_KEY"] = gk
                tmp = multiuser.SECRETS_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(sec, f)
                os.replace(tmp, multiuser.SECRETS_PATH)
                multiuser._SECRETS = None
        m = str(req.get("mode") or "")
        if m:
            need = {"server": "GROQ_API_KEY", "deepinfra": "DEEPINFRA_API_KEY"}.get(m)
            if m not in ("auto", "server", "deepinfra", "mac") or (need and not (multiuser.secret(need) or "").strip()):
                handler._json({"error": "unknown mode, or server mode without a Whisper key"}, 400)
                return True
            set_stt_mode(m)
            log(f"vidsum stt mode -> {m}")
        handler._json({"ok": True, "mode": stt_mode(), "choice": _stt_choice()})
        return True
    if path == "/api/vidsum/admin/tweet-match":              # admin: start a tweet -> reel matching job (suggest only, nothing is posted)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        import vidsum_tweets
        ents = [{"url": str(e.get("url") or "")[:300], "text": str(e.get("text") or "")[:1500]} for e in (req.get("entries") or [])[:20] if isinstance(e, dict)]
        ents = [e for e in ents if e["url"] or e["text"]]
        handler._json({"ok": True, "id": vidsum_tweets.start(ents)} if ents else {"error": "nothing to match"}, 200 if ents else 400)
        return True
    if path == "/api/vidsum/admin/reel-review":              # admin: save (or clear) the human verdict on one reel
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        sl = str(req.get("slug") or "")
        try:
            st = int(round(float(req.get("s"))))
        except (TypeError, ValueError):
            handler._json({"error": "bad request"}, 400)
            return True
        if not sl or "/" in sl or ".." in sl:
            handler._json({"error": "bad request"}, 400)
            return True
        key = f"{sl}:{st}"
        row = {d: (str(req.get(d) or "") if str(req.get(d) or "") in ("up", "down") else "") for d in ("content", "cut", "captions")}
        row["note"] = str(req.get("note") or "")[:400]
        with LOCK:
            rv = _load_reel_reviews()
            if any(row[d] for d in ("content", "cut", "captions")) or row["note"]:
                row["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                rv[key] = row
            else:
                rv.pop(key, None)
            tmp = REEL_REVIEWS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(rv, f, ensure_ascii=False, indent=1)
            os.replace(tmp, REEL_REVIEWS_PATH)
        handler._json({"ok": True, "key": key, "total": len(rv)})
        return True
    if path.startswith("/api/vidsum/admin/geo/") and _geo_post(handler, path, req):
        return True
    if path.startswith("/api/vidsum/relay/") or path == "/api/vidsum/bulk":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        try:
            if path == "/api/vidsum/relay/transcript":
                relay_transcript(req)
                handler._json({"ok": True})
            elif path == "/api/vidsum/relay/discovered":
                handler._json({"ok": True, **relay_discovered(req)})
            elif path == "/api/vidsum/relay/status":
                relay_status_set(req)
                handler._json({"ok": True})
            elif path == "/api/vidsum/relay/event":
                vid = str(req.get("vid") or "")
                stage = req.get("stage") if req.get("stage") in ("fetching", "rate_limited") else None
                if stage and re.fullmatch(r"[\w-]{11}", vid):
                    rec = _load_jobs().get(vid, {})
                    _event(vid, stage, str(req.get("detail") or ""), rec)
                handler._json({"ok": True})
            elif path == "/api/vidsum/relay/fail":
                _set_job(str(req.get("vid")), status="no_captions", error=str(req.get("reason") or "")[:200])
                handler._json({"ok": True})
            elif path == "/api/vidsum/bulk":
                res = {"added": 0, "existing": 0, "rejected": 0}
                for u in (req.get("urls") or [])[:500]:
                    code, p = submit(str(u), True, req.get("engine", "luna"), req.get("source"))
                    res["existing" if p.get("existing") else "added" if code in (200, 202) else "rejected"] += 1
                handler._json({"ok": True, **res})
            else:
                return False
        except Exception as e:
            handler._json({"ok": False, "error": str(e)[:200]}, 400)
        return True
    if path == "/api/vidsum/article/source":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            n = 0
            for a in _articles():
                sid = (req.get("map") or {}).get(a.get("vid"))
                if sid and a.get("source_id") != sid:
                    a["source_id"] = str(sid)[:80]
                    tmp = os.path.join(ART_DIR, a["slug"] + ".json.tmp")
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(a, f, ensure_ascii=False, indent=1)
                    os.replace(tmp, os.path.join(ART_DIR, a["slug"] + ".json"))
                    n += 1
            handler._json({"ok": True, "updated": n})
        return True
    if path == "/api/vidsum/links/set":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            slug = str(req.get("slug") or "")
            try:
                with open(os.path.join(ART_DIR, os.path.basename(slug) + ".json"), encoding="utf-8") as f:
                    a = json.load(f)
            except Exception:
                handler._json({"ok": False, "error": "no such article"}, 404)
                return True
            clear = [k for k in (req.get("clear") or []) if k in ("apple", "spotify", "youtube", "checked", "yt_checked")]   # auditor: this link is wrong
            lk = {k: str(v)[:400] for k, v in (req.get("links") or {}).items() if k in ("apple", "spotify", "youtube", "checked", "yt_checked", "audited") and v}
            for k in ("apple", "spotify", "youtube", "checked", "yt_checked", "audited"):     # never overwrite what we already have with nothing
                if not lk.get(k) and k not in clear and (a.get("links") or {}).get(k):
                    lk[k] = a["links"][k]
            ok_host = {"apple": "https://podcasts.apple.com/", "spotify": "https://open.spotify.com/", "youtube": "https://www.youtube.com/watch?v="}
            lk = {k: v for k, v in lk.items() if k in ("checked", "yt_checked", "audited") or v.startswith(ok_host[k])}
            a["links"] = lk
            _write_article(a)
            handler._json({"ok": True, "links": lk})
        return True
    if path == "/api/vidsum/admin/users/reset-own":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "not found"}, 404)
            return True
        uid = str(req.get("user_id") or "")
        own = {c["id"] for c in _load_ch()["channels"] if c.get("owner_id") == uid}
        p = get_vprefs(uid)
        fixed = [i for i in p["hiddenBase"] if i in own]
        set_vprefs(uid, {"hiddenBase": [i for i in p["hiddenBase"] if i not in own]})
        handler._json({"ok": True, "switched_on": len(fixed)})
        return True
    if path == "/api/vidsum/article/topic":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        slug, prim = str(req.get("slug") or ""), req.get("topic")
        a = _article_file(slug)
        if not a or prim not in TOPICS:
            handler._json({"ok": False, "error": "unknown article or topic"}, 400)
            return True
        sec = req.get("secondary") if req.get("secondary") in TOPICS and req.get("secondary") != prim else None
        a["topic"], a["topics"], a["topics_v"] = prim, [prim] + ([sec] if sec else []), 4
        _write_article(a)
        handler._json({"ok": True, "topics": a["topics"]})
        return True
    if path == "/api/vidsum/topics/backfill":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            redo = bool(req.get("redo"))
            n = backfill_topics(int(req.get("limit") or 12), redo, req.get("only") or None)
            handler._json({"ok": True, "done": n, "remaining": sum(1 for a in _articles() if a.get("blocks") and (a.get("topics_v") != 4 if redo else not a.get("topics")))})
        return True
    if path == "/api/vidsum/article/release":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            try:
                handler._json({"ok": True, "updated": patch_release(str(req.get("vid") or ""), str(req.get("published_at") or ""))})
            except Exception as e:
                handler._json({"ok": False, "error": str(e)[:200]}, 400)
        return True
    if path == "/api/vidsum/article/import":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            try:
                handler._json({"ok": True, "slug": import_article(req)})
            except Exception as e:
                handler._json({"ok": False, "error": str(e)[:200]}, 400)
        return True
    if path == "/api/vidsum/article/fixtext":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            try:
                old, new = str(req.get("old") or ""), str(req.get("new") or "")
                if len(old) < 3 or old == new:
                    raise ValueError("bad old/new")
                handler._json({"ok": True, "replaced": fix_article_text(str(req.get("slug") or ""), old, new)})
            except Exception as e:
                handler._json({"ok": False, "error": str(e)[:200]}, 400)
        return True
    if path == "/api/vidsum/lang":                       # remember the language for the signed-in user (the cookie is set by the page)
        l = req.get("lang")
        user = current_user(handler)
        if l in pawed_i18n.UI_LANGS and user and user.get("id") != "admin-token":
            set_vprefs(user["id"], {"lang": l})
        handler._json({"ok": l in pawed_i18n.UI_LANGS, "lang": l})
        return True
    if path == "/api/vidsum/takedown":                 # public form: no sign-in needed
        import pawed_legal
        ip = (handler.headers.get("CF-Connecting-IP") or (handler.client_address[0] if getattr(handler, "client_address", None) else "")).strip()
        ok, out = pawed_legal.submit(req, ip)
        handler._json(dict(out, ok=ok), 200 if ok else 400)
        return True
    if path == "/api/vidsum/rate":
        user = current_user(handler)
        if not user or user.get("id") == "admin-token":
            handler._json({"ok": False, "error": "login"}, 401)
            return True
        try:
            rating = 1 if int(req.get("rating") or 0) > 0 else -1
            handler._json({"ok": True, **rate_article(user["id"], str(req.get("slug") or ""), rating, bool(req.get("remove_source")))})
        except ValueError as e:
            handler._json({"ok": False, "error": str(e)}, 400)
        return True
    if path == "/api/vidsum/bookmarks":
        user = _real_user(current_user(handler))
        if not user:
            handler._json({"ok": False, "error": "sign in with Google first"}, 401)
        else:
            handler._json({"ok": True, "ids": set_bookmarks(user["id"], req.get("ids"))})
        return True
    if path == "/api/vidsum/prefs":
        user = current_user(handler)
        if not user or user.get("id") == "admin-token":
            handler._json({"ok": False, "error": "sign in with Google first"}, 401)
        else:
            handler._json({"ok": True, "prefs": set_vprefs(user["id"], req)})
        return True
    if path.startswith("/api/vidsum/sources/"):
        user = current_user(handler)
        if not user:
            handler._json({"ok": False, "error": "sign in with Google to edit sources"}, 401)
            return True
        try:
            if path == "/api/vidsum/sources/add":
                if req.get("catalog_id"):                   # picked from the scanner catalog: name, feed, language and topic are already known
                    import podscanner
                    p = podscanner.catalog_pod(str(req["catalog_id"]))
                    if not p:
                        raise ValueError("this podcast is not in the catalog")
                    twin = podscanner.existing_source_name(p["name"])
                    if twin:
                        raise ValueError(f"already in the sources table as \"{twin}\"")
                    req = {"url": p["feed"], "name": p["name"], "lang_full": p["language"], "language": p["language"] if p["language"] in LANGS else "other",
                           "vertical": podscanner.topic_for_add(p)}
                add_source(req, user)
            elif path in ("/api/vidsum/sources/remove", "/api/vidsum/sources/update"):
                with LOCK:
                    d = _load_ch()
                    hit = next((c for c in d["channels"] if c["id"] == req.get("id")), None)
                    if hit and not _can_edit_source(hit, user):
                        raise PermissionError("you can only change your own sources")
                    if path.endswith("/remove"):
                        d["channels"] = [c for c in d["channels"] if c["id"] != req.get("id")]
                    elif hit:
                        c = hit
                        if (req.get("url") or "").strip() and not _is_youtube_ref(req["url"]):
                            info = vidsum_feeds.resolve_feed(req["url"].strip(), req.get("name") or c.get("name"))
                            if info["id"] != c["id"] and any(x["id"] == info["id"] for x in d["channels"]):
                                raise ValueError("this source is already in the table")
                            c.update(id=info["id"], kind="rss", feed_url=info["feed_url"], image=info["image"], url=req["url"].strip()[:300],
                                     added=time.strftime("%Y-%m-%d %H:%M:%S"), take_latest=3)
                            c.pop("seen", None)
                        elif (req.get("url") or "").strip():
                            newid, _found = resolve_channel(req["url"].strip())      # raises if not a valid channel
                            if newid != c["id"] and any(x["id"] == newid for x in d["channels"]):
                                raise ValueError("this YouTube source is already in the table")
                            c["id"], c["url"] = newid, req["url"].strip()[:300]
                            c["added"] = time.strftime("%Y-%m-%d %H:%M:%S")
                            c.pop("seen", None)
                        if req.get("language") in LANGS:
                            c["language"] = req["language"]
                        if req.get("vertical") in TOPICS:
                            c["vertical"] = req["vertical"]
                            c.pop("vertical_auto", None)
                        if (req.get("name") or "").strip():
                            c["name"] = req["name"].strip()[:120]
                        if "no_headline" in req and user.get("admin"):
                            c["no_headline"] = bool(req["no_headline"])
                        if "no_reels" in req and user.get("admin"):
                            c["no_reels"] = bool(req["no_reels"])
                            _NOREEL["t"] = 0.0
                            if c["no_reels"]:             # waits for this lock, then removes the source's stored reels
                                threading.Thread(target=purge_reels, args=(c["id"],), daemon=True).start()
                    _save_ch(d)
            else:
                return False
            handler._json({"ok": True, "sources": sources_view(user, not show_il(handler, None, user)), "hidden": sources_hidden_count(user)})
        except PermissionError as e:
            handler._json({"ok": False, "error": str(e)}, 403)
        except Exception as e:
            handler._json({"ok": False, "error": str(e)[:200]}, 400)
        return True
    if path.startswith("/api/vidsum/channels"):
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        try:
            if path == "/api/vidsum/channels/add":
                cid, name = resolve_channel(str(req.get("channel") or ""))
                with LOCK:
                    d = _load_ch()
                    if not any(c["id"] == cid for c in d["channels"]):
                        d["channels"].append({"id": cid, "name": name, "added": time.strftime("%Y-%m-%d %H:%M:%S"),
                                              "backfill": bool(req.get("backfill"))})
                    _save_ch(d)
                handler._json({"ok": True, "id": cid, "name": name})
            elif path == "/api/vidsum/channels/restore":          # recovery: merge a rebuilt roster in (existing ids are kept untouched)
                rows = [c for c in (req.get("channels") or []) if isinstance(c, dict) and c.get("id")]
                with LOCK:
                    d = _load_ch()
                    have = {c["id"] for c in d["channels"]}
                    add = [c for c in rows if c["id"] not in have]
                    d["channels"].extend(add)
                    d["log"].append({"kind": "restore", "added": len(add), "t": time.strftime("%Y-%m-%d %H:%M:%S")})
                    _save_ch(d)
                handler._json({"ok": True, "added": len(add), "total": len(d["channels"])})
            elif path == "/api/vidsum/channels/remove":
                with LOCK:
                    d = _load_ch()
                    d["channels"] = [c for c in d["channels"] if c["id"] != req.get("id")]
                    _save_ch(d)
                handler._json({"ok": True})
            elif path == "/api/vidsum/channels/take_latest":
                ids = {str(x) for x in (req.get("ids") or [])}
                with LOCK:
                    d = _load_ch()
                    n = 0
                    for c in d["channels"]:
                        if c["id"] in ids:
                            c["take_latest"] = 3
                            c["seen"] = []                      # the next scan sees the whole feed again; only the newest is taken
                            n += 1
                    _save_ch(d)
                handler._json({"ok": True, "armed": n})
            elif path == "/api/vidsum/channels/run":
                threading.Thread(target=watch_once, daemon=True).start()
                handler._json({"ok": True, "started": True})
            else:
                return False
        except Exception as e:
            handler._json({"ok": False, "error": str(e)[:200]}, 400)
        return True
    if path == "/api/vidsum/article/delete":
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
        else:
            handler._json({"ok": True, "deleted": delete_article(str(req.get("slug") or ""), req.get("vid"))})
        return True
    if path == "/api/vidsum/admin/units":                 # admin: store the word-timed units of one video (built on the Mac by vidsum_units.py)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        vid, us = str(req.get("vid") or ""), req.get("units")
        if not re.fullmatch(r"[\w-]{11}", vid) or not isinstance(us, list) or not us:
            handler._json({"error": "bad request"}, 400)
            return True
        clean = [{"i": int(u["i"]), "s": float(u["s"]), "e": float(u["e"]), "t": str(u["t"])[:600], "turn": bool(u.get("turn"))} for u in us]
        with open(os.path.join(TR_DIR, vid + ".units.json"), "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False)
        handler._json({"ok": True, "units": len(clean)})
        return True
    if path == "/api/vidsum/admin/pod-topics":            # admin: classify podcasts into the topics taxonomy (background)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        import pawed_topics
        kw = {"redo": bool(req.get("redo"))} if req.get("mode") == "sources" else {"limit": req.get("limit")}
        handler._json({"ok": True, "started": pawed_topics.start("sources" if req.get("mode") == "sources" else "catalog", **kw)})
        return True
    if path == "/api/vidsum/admin/gems":                  # admin: generate the Golden moments of an article (runs in the background, minutes for long episodes)
        user = current_user(handler)
        if not (user and user.get("admin")):
            handler._json({"error": "forbidden"}, 403)
            return True
        import vidsum_gems
        slugs = [str(x) for x in (req.get("slugs") or ([req.get("slug")] if req.get("slug") else []))][:12]
        if req.get("recent"):
            slugs = vidsum_gems.pending_recent(int(req.get("recent") or 5))
        if req.get("mode") == "rsum" and req.get("missing"):          # every article whose reels lack the one-sentence summary (newest first, up to 12 per call)
            slugs = []
            for a in sorted(_article_index(), key=lambda a: a.get("created") or "", reverse=True):
                if not a.get("reels"):
                    continue
                try:
                    full = vidsum_gems._full_article(a["slug"])          # the index can lag behind a rewrite: judge by the stored article
                except Exception:
                    continue
                if any(not g.get("sum") for g in full.get("reels") or []):
                    slugs.append(a["slug"])
                    if len(slugs) >= 12:
                        break
        fn = {"sum": vidsum_gems.summarize, "reels": vidsum_gems.reels, "rsum": vidsum_gems.summarize_reels}.get(req.get("mode"), vidsum_gems.extract)
        if req.get("mode") == "reels" and req.get("gemini"):            # the Luna route is down or stalling: cut with Gemini Flash
            fn = lambda sl: vidsum_gems.reels(sl, gemini=True)
        def _run(ss):
            for sl in ss:
                res = fn(sl)
                vidsum_gems._LAST[sl] = {"ok": bool(res[0]), "msg": str(res[1])[:300]} if isinstance(res, tuple) else res
                if isinstance(res, tuple) and not res[0]:
                    log(f"vidsum gems/reels run failed for {sl[:40]}: {str(res[1])[:200]}")
        threading.Thread(target=_run, args=(slugs,), daemon=True).start()
        handler._json({"ok": True, "started": slugs})
        return True
    if path == "/api/vidsum/submit":
        user = current_user(handler)
        if not user:
            handler._json({"ok": False, "error": "sign in with Google first"}, 401)
            return True
        is_admin = bool(user.get("admin"))
        owner = "admin" if user.get("id") == "admin-token" else user["id"]
        url = str(req.get("url") or "").strip()[:300]
        code, payload = submit(url, is_admin, "luna", None, owner)
        if payload.get("ok") and payload.get("existing"):
            payload["slug"] = payload.get("slug")
        handler._json(payload, code)
        return True
    if path == "/api/vidsum/summarize":
        user = current_user(handler)
        is_admin = bool(user and user.get("admin"))
        code, payload = submit(str(req.get("url") or ""), is_admin, req.get("engine", "luna") if is_admin else "luna")
        handler._json(payload, code)
        return True
    return False
