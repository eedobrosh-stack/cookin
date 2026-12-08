"""Pawed topics: a two-level taxonomy (topic -> sub-topics) for the beginners' picker, and a podcast -> topics map.

Two classifiers fill DATA_DIR/pod_topics.json (key = normalised podcast name):
  sources  podcasts we extract: judged from the titles + leads of their stored episodes ("basis": "episodes")
  catalog  every other podcast of the Apple-charts catalog: judged from name, hosts, Apple genres, language ("basis": "catalog")
Both ask Gemini Flash (LunaRoute as the fallback) for a primary topic, up to 3 sub-topics (first = primary) and a confidence 1..3.
"""
import json, os, re, threading, time

import multiuser
import vidsum_articles as va

PATH = os.path.join(multiuser.DATA_DIR, "pod_topics.json")
LOCK = threading.RLock()
STATUS = {"running": False, "mode": "", "done": 0, "total": 0, "msg": "", "started": None, "finished": None, "error": None}

# id, Hebrew, English, icon, [(sub id, Hebrew, English)]
TAXONOMY = [
    ("news", "חדשות ואקטואליה", "News & Current Affairs", "📰", [
        ("daily-briefing", "סיכום חדשות יומי", "Daily news briefing"),
        ("politics", "פוליטיקה ובחירות", "Politics & elections"),
        ("world-conflict", "העולם, מלחמות וגיאופוליטיקה", "World affairs & conflict"),
        ("investigative", "תחקירים וכתבות עומק", "Investigations & long-form"),
        ("opinion-debate", "דעות ועימותים", "Opinion & debate")]),
    ("business", "עסקים וכסף", "Business & Money", "💼", [
        ("investing", "שוק ההון והשקעות", "Markets & investing"),
        ("personal-finance", "כסף אישי", "Personal finance"),
        ("startups", "סטארטאפים ויזמות", "Startups & entrepreneurship"),
        ("career-management", "קריירה וניהול", "Career & management"),
        ("economy", "כלכלה ומדיניות", "Economy & policy"),
        ("real-estate", "נדל\"ן", "Real estate"),
        ("marketing-sales", "שיווק ומכירות", "Marketing & sales")]),
    ("tech", "טכנולוגיה", "Technology", "💻", [
        ("ai", "בינה מלאכותית", "Artificial intelligence"),
        ("software", "פיתוח תוכנה ונתונים", "Software & data"),
        ("gadgets", "גאדג'טים וצרכנות", "Gadgets & consumer tech"),
        ("cyber", "סייבר ופרטיות", "Cybersecurity & privacy"),
        ("crypto", "קריפטו וWeb3", "Crypto & Web3"),
        ("tech-industry", "תעשיית הטכנולוגיה", "Tech industry news")]),
    ("science", "מדע וטבע", "Science & Nature", "🔬", [
        ("space", "חלל ואסטרונומיה", "Space & astronomy"),
        ("physics-math", "פיזיקה ומתמטיקה", "Physics & math"),
        ("life-science", "ביולוגיה וטבע", "Biology & nature"),
        ("climate", "אקלים וסביבה", "Climate & environment"),
        ("explainers", "סקרנות והסברים", "Curiosity & explainers")]),
    ("health", "בריאות וכושר", "Health & Fitness", "🩺", [
        ("mental-health", "בריאות הנפש", "Mental health"),
        ("nutrition", "תזונה", "Nutrition"),
        ("fitness", "כושר ואימונים", "Fitness & training"),
        ("medicine", "רפואה ומחקר", "Medicine & research"),
        ("longevity", "שינה ואריכות ימים", "Sleep & longevity")]),
    ("sports", "ספורט", "Sports", "⚽", [
        ("football", "כדורגל", "Football (soccer)"),
        ("basketball", "כדורסל", "Basketball"),
        ("us-sports", "ספורט אמריקאי", "American football & baseball"),
        ("combat", "אומנויות לחימה ואגרוף", "Combat sports"),
        ("motorsport-other", "מירוצים וענפים נוספים", "Motorsport & other sports"),
        ("fantasy-betting", "פנטזי והימורים", "Fantasy & betting")]),
    ("culture", "תרבות ובידור", "Culture & Entertainment", "🎬", [
        ("tv-film", "טלוויזיה וקולנוע", "TV & film"),
        ("music", "מוזיקה", "Music"),
        ("books", "ספרים וספרות", "Books & literature"),
        ("pop-culture", "תרבות פופ וסלבס", "Pop culture & celebrities"),
        ("gaming", "משחקים וגיימינג", "Games & gaming"),
        ("arts", "אמנות ועיצוב", "Art & design")]),
    ("comedy", "קומדיה", "Comedy", "😂", [
        ("standup", "סטנד אפ", "Stand-up"),
        ("funny-chat", "שיחות מצחיקות", "Funny conversations"),
        ("satire", "סאטירה", "Satire & parody"),
        ("improv", "אימפרוביזציה וסקצ'ים", "Improv & sketch")]),
    ("true-crime", "פשע אמיתי", "True Crime", "🕵️", [
        ("murder", "רצח ותעלומות", "Murder & mysteries"),
        ("cases", "תיקים ומשפטים", "Cases & courtroom"),
        ("scams-cults", "הונאות וכתות", "Scams & cults"),
        ("paranormal", "פרא-נורמלי ומסתורין", "Paranormal & unexplained")]),
    ("history", "היסטוריה", "History", "🏛️", [
        ("ancient", "העת העתיקה", "Ancient history"),
        ("modern-wars", "העת החדשה ומלחמות", "Modern history & wars"),
        ("biography", "ביוגרפיות", "Biographies"),
        ("jewish-israeli", "היסטוריה יהודית וישראלית", "Jewish & Israeli history")]),
    ("society", "חברה ואנשים", "Society & People", "🧑‍🤝‍🧑", [
        ("relationships", "זוגיות ויחסים", "Relationships & dating"),
        ("parenting", "הורות ומשפחה", "Parenting & family"),
        ("philosophy", "פילוסופיה ופסיכולוגיה", "Philosophy & psychology"),
        ("social-issues", "סוגיות חברתיות", "Social issues"),
        ("life-stories", "סיפורים אישיים", "Personal stories & interviews")]),
    ("self-growth", "התפתחות ולמידה", "Self-growth & Learning", "🌱", [
        ("self-help", "התפתחות אישית", "Self-improvement"),
        ("productivity", "פרודוקטיביות", "Productivity"),
        ("languages", "לימוד שפות", "Language learning"),
        ("education", "חינוך והשכלה", "Education & study")]),
    ("lifestyle", "אוכל ואורח חיים", "Food & Lifestyle", "🍳", [
        ("food", "אוכל ובישול", "Food & cooking"),
        ("travel", "טיולים ויעדים", "Travel"),
        ("home-diy", "בית וגינה", "Home, garden & DIY"),
        ("fashion-beauty", "אופנה ויופי", "Fashion & beauty"),
        ("cars", "רכב", "Cars"),
        ("pets-outdoors", "חיות וטבע", "Pets & outdoors")]),
    ("faith", "דת ורוחניות", "Faith & Spirituality", "🕊️", [
        ("judaism", "יהדות", "Judaism"),
        ("christianity", "נצרות", "Christianity"),
        ("islam-other", "איסלאם ודתות אחרות", "Islam & other faiths"),
        ("mindfulness", "רוחניות ומיינדפולנס", "Spirituality & mindfulness")]),
    ("stories", "סיפורים ודרמה", "Stories & Drama", "🎭", [
        ("audio-drama", "דרמות אודיו", "Audio drama & fiction"),
        ("storytelling", "סיפור סיפורים", "Storytelling"),
        ("horror", "אימה ומתח", "Horror & thriller"),
        ("kids", "ילדים ומשפחה", "Kids & family")]),
]
TOPIC_IDS = [t[0] for t in TAXONOMY]
SUB_PARENT = {s[0]: t[0] for t in TAXONOMY for s in t[4]}


def taxonomy_json():
    return [{"id": t[0], "he": t[1], "en": t[2], "icon": t[3],
             "subs": [{"id": s[0], "he": s[1], "en": s[2]} for s in t[4]]} for t in TAXONOMY]


def _compact():
    return "\n".join(f"{t[0]}: " + ", ".join(s[0] for s in t[4]) for t in TAXONOMY)


# ------------------------------------------------------------------ store
def _load():
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(d):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, PATH)


def key_of(name):
    return re.sub(r"[^\w]", "", name or "").lower()


def _clean(r):
    """model answer -> {"topic", "subs", "conf"} with only known ids, or None"""
    if not isinstance(r, dict):
        return None
    subs = []
    for s in (r.get("subs") or []):
        if s in SUB_PARENT and s not in subs:
            subs.append(s)
    t = r.get("topic") if r.get("topic") in TOPIC_IDS else (SUB_PARENT.get(subs[0]) if subs else None)
    if not t:
        return None
    subs = [s for s in subs if SUB_PARENT[s] == t] or [s for s in subs][:1]
    try:
        conf = max(1, min(3, int(r.get("conf") or 2)))
    except (TypeError, ValueError):
        conf = 2
    return {"topic": t, "subs": subs[:3], "conf": conf}


def _ask(prompt):
    import vidsum_validate
    try:
        return vidsum_validate._gemini_check(prompt, 8000)
    except Exception:
        return va._luna(prompt, max_tokens=8000)[0]


_RULES = ("Taxonomy (topic: its sub-topic ids):\n" + _compact() + "\n\n"
          "For each podcast return {\"id\", \"topic\", \"subs\", \"conf\"}: topic = ONE topic id; subs = 1 to 3 sub-topic ids (the first is the best fit; "
          "every sub must belong to the chosen topic); conf = 3 when you know the show or the evidence is clear, 2 when it is a reasonable guess, 1 when you are guessing from the name alone. "
          "Classify by what the show is mostly ABOUT, not by its format. Return JSON {\"pods\": [...]}, one entry per input id.")


def _run_batch(rows, render, basis, store):
    """rows: [(id, text)]; one model call; results written into store[key]"""
    lines = "\n".join(f"[{i}] {t}" for i, t in rows)
    res = _ask("Classify these podcasts into the taxonomy below.\n\n" + _RULES + "\n\nPODCASTS:\n" + lines)
    by_id = {str(p.get("id")): p for p in (res.get("pods") or []) if isinstance(p, dict)}
    n = 0
    for i, _t in rows:
        c = _clean(by_id.get(str(i)))
        if c:
            k, meta = render[i]
            store[k] = dict(c, name=meta["name"], basis=basis, lang=meta.get("lang", ""), t=time.strftime("%Y-%m-%d"))
            n += 1
    return n


# ------------------------------------------------------------------ sources (episodes)
def _source_rows():
    """podcasts with stored episodes -> {key: {"name", "lang", "eps": [text]}}"""
    by = {}
    for a in va._article_index():
        ch = a.get("channel") or ""
        if not ch:
            continue
        k = key_of(ch)
        d = by.setdefault(k, {"name": ch, "lang": a.get("lang") or "", "eps": []})
        if len(d["eps"]) < 10:
            en = a.get("en") or {}
            t = (en.get("title") or a.get("title") or "")[:110]
            s = (en.get("standfirst") or en.get("lead") or a.get("standfirst") or a.get("lead") or "")[:140]
            d["eps"].append(f"{t} | {s}" if s else t)
    return by


def run_sources(redo=False, batch=6):
    by = _source_rows()
    store = _load()
    todo = [(k, d) for k, d in by.items() if redo or store.get(k, {}).get("basis") != "episodes"]
    STATUS.update(running=True, mode="sources", done=0, total=len(todo), msg="", started=time.strftime("%H:%M:%S"), finished=None, error=None)
    try:
        for b in range(0, len(todo), batch):
            chunk = todo[b:b + batch]
            rows, render = [], {}
            for j, (k, d) in enumerate(chunk):
                i = str(j)
                rows.append((i, f"{d['name']} (language {d['lang'] or '?'}). Episodes: " + " // ".join(d["eps"])))
                render[i] = (k, d)
            try:
                _run_batch(rows, render, "episodes", store)
            except Exception as e:
                va.log(f"pod topics sources batch failed: {str(e)[:160]}")
                STATUS["error"] = str(e)[:160]
            STATUS["done"] += len(chunk)
            with LOCK:
                cur = _load()
                cur.update(store)
                _save(cur)
    finally:
        STATUS.update(running=False, finished=time.strftime("%H:%M:%S"))


# ------------------------------------------------------------------ catalog (metadata only)
def run_catalog(limit=None, batch=40, loose=True):
    import podscanner
    store = _load()
    have = set(store)
    todo = []
    q = podscanner.quality_for(0) if loose else podscanner.QUALITY
    for r in podscanner._catalog():
        k = key_of(r["name"])
        if k in have or not podscanner.catalog_quality(r, q):
            continue
        todo.append((k, r))
    todo.sort(key=lambda kr: -kr[1]["score"])
    if limit:
        todo = todo[:int(limit)]
    STATUS.update(running=True, mode="catalog", done=0, total=len(todo), msg="", started=time.strftime("%H:%M:%S"), finished=None, error=None)
    try:
        for b in range(0, len(todo), batch):
            chunk = todo[b:b + batch]
            rows, render = [], {}
            for j, (k, r) in enumerate(chunk):
                i = str(j)
                meta = {"name": r["name"], "lang": r["language"]}
                hosts = ", ".join(r.get("hosts") or [])
                rows.append((i, f"{r['name']} | by {hosts or '?'} | lang {r['language'] or '?'} | Apple genres: {', '.join(r.get('genres') or []) or '?'} | {r.get('episodes') or '?'} episodes"))
                render[i] = (k, meta)
            try:
                _run_batch(rows, render, "catalog", store)
            except Exception as e:
                va.log(f"pod topics catalog batch failed: {str(e)[:160]}")
                STATUS["error"] = str(e)[:160]
            STATUS["done"] += len(chunk)
            if (b // batch) % 5 == 4 or b + batch >= len(todo):
                with LOCK:
                    cur = _load()
                    cur.update(store)
                    _save(cur)
    finally:
        STATUS.update(running=False, finished=time.strftime("%H:%M:%S"))


def start(mode, **kw):
    if STATUS["running"]:
        return False
    fn = run_sources if mode == "sources" else run_catalog
    threading.Thread(target=lambda: fn(**kw), daemon=True).start()
    return True


def stats():
    d = _load()
    by_topic, by_sub, basis = {}, {}, {}
    for v in d.values():
        by_topic[v["topic"]] = by_topic.get(v["topic"], 0) + 1
        for s in v["subs"]:
            by_sub[s] = by_sub.get(s, 0) + 1
        basis[v["basis"]] = basis.get(v["basis"], 0) + 1
    return {"total": len(d), "basis": basis, "by_topic": by_topic, "by_sub": by_sub, "status": STATUS}


# ------------------------------------------------------------------ views for the beginners' picker
_IDX = {"src": None, "rows": {}}


def _cat_rows():
    import podscanner
    pods = podscanner._catalog()
    if _IDX["src"] is not pods:
        _IDX["rows"] = {key_of(r["name"]): r for r in pods}
        _IDX["src"] = pods
    return _IDX["rows"]


def _pawed():
    """key -> source row of the Pawed roster (owner None) that has a stored classification target"""
    return {key_of(c["name"]): c for c in va._load_ch()["channels"] if c.get("owner_id") is None and not c["id"].startswith("pending-")}


_NAMES = {"t": 0, "list": []}
_Q = {}


def _quality(strict):
    if strict not in _Q:
        import podscanner
        _Q[strict] = podscanner.quality_for(strict)
    return _Q[strict]


def _taken(name):
    """True when a Pawed source already has this podcast's name (either contains the other). Source names are normalised once a minute, not per call."""
    import podscanner
    if time.time() - _NAMES["t"] > 60:
        _NAMES["list"] = [n for n in (podscanner._nname(c.get("name")) for c in va._load_ch()["channels"]) if n]
        _NAMES["t"] = time.time()
    k = podscanner._nname(name)
    return len(k) >= 3 and any(o in k or k in o for o in _NAMES["list"])


def _cached(key, fn):
    now = time.time()
    hit = _VIEW.get(key)
    if hit and now - hit[0] < 120:
        return hit[1]
    out = fn()
    if len(_VIEW) > 200:
        _VIEW.clear()
    _VIEW[key] = (now, out)
    return out


_VIEW = {}


def _eligible(k, v, pawed, cat, langs, hide, strict):
    """-> (where, row) when the podcast can be offered, else None"""
    import podscanner
    lang = v.get("lang") or ""
    if lang in hide or (langs and lang not in langs):
        return None
    if k in pawed:
        return "pawed", pawed[k]
    r = cat.get(k)
    if r and podscanner.catalog_quality(r, _quality(strict)) and not _taken(v["name"]):
        return "catalog", r
    return None


def topics_view(langs=(), hide=(), strict=6):
    return _cached(("t", tuple(sorted(langs)), tuple(sorted(hide)), strict), lambda: _topics_view(langs, hide, strict))


def _topics_view(langs, hide, strict):
    d, pawed, cat = _load(), _pawed(), _cat_rows()
    sub_n, top_n, lang_n = {}, {}, {}
    for k, v in d.items():
        e = _eligible(k, v, pawed, cat, set(langs), set(hide), strict)
        if not e:
            continue
        if v.get("lang"):
            lang_n[v["lang"]] = lang_n.get(v["lang"], 0) + 1
        top_n.setdefault(v["topic"], {"pawed": 0, "catalog": 0})[e[0]] += 1
        for s in v["subs"][:2]:
            sub_n.setdefault(s, {"pawed": 0, "catalog": 0})[e[0]] += 1
    return {"taxonomy": taxonomy_json(), "topics": top_n, "subs": sub_n, "langs": lang_n}


def pods_view(subs, langs=(), hide=(), per=4, strict=6, countries=()):
    return _cached(("p", tuple(subs), tuple(sorted(langs)), tuple(sorted(hide)), per, strict, tuple(sorted(countries))), lambda: _pods_view(subs, langs, hide, per, strict, countries))


def _geo(k, cat):
    r = cat.get(k)
    return [c.lower() for c in (r.get("geo_codes") or [])] if r else []


def countries_view(subs, hide=(), strict=6):
    """country code -> number of offerable podcasts charting there, over these sub-topics"""
    return _cached(("c", tuple(subs), tuple(sorted(hide)), strict), lambda: _countries_view(subs, hide, strict))


def _countries_view(subs, hide, strict):
    d, pawed, cat = _load(), _pawed(), _cat_rows()
    want, out, nogeo = set(subs), {}, 0
    for k, v in d.items():
        if not (want & set(v["subs"][:2])) or not _eligible(k, v, pawed, cat, set(), set(hide), strict):
            continue
        g = _geo(k, cat)
        if not g:
            nogeo += 1
        for c in g:
            out[c] = out.get(c, 0) + 1
    return {"countries": out, "nogeo": nogeo}


def _pods_view(subs, langs, hide, per, strict, countries=()):
    d, pawed, cat = _load(), _pawed(), _cat_rows()
    out = {}
    for s in subs:
        rows = []
        for k, v in d.items():
            if s not in v["subs"][:2]:
                continue
            e = _eligible(k, v, pawed, cat, set(langs), set(hide), strict)
            if not e:
                continue
            where, r = e
            g = _geo(k, cat)
            if countries and g and not (set(g) & set(countries)):
                continue
            first = 0 if v["subs"][0] == s else 1                           # a pod whose main sub-topic this is ranks above one that only touches it
            if where == "pawed":
                rows.append(((0, first, -v["conf"]), {"where": "pawed", "id": r["id"], "name": r["name"], "language": r.get("language") or v.get("lang"), "image": r.get("image") or "", "hosts": [], "geo": g}))
            else:
                rows.append(((1, first, -v["conf"], -r["score"]), {"where": "catalog", "id": r["id"], "name": r["name"], "language": r["language"], "image": r.get("image") or "", "hosts": (r.get("hosts") or [])[:2], "geo": g}))
        rows.sort(key=lambda x: x[0])
        pw = [x[1] for x in rows if x[1]["where"] == "pawed"]                   # every Pawed source in the sub-topic, plus the best `per` new ones
        out[s] = pw + [x[1] for x in rows if x[1]["where"] == "catalog"][:per]
    return out


def topic_pod_keys(subs):
    """keys of every classified podcast touching one of these sub-topics (primary or second sub)"""
    want = set(subs)
    return {k for k, v in _load().items() if want & set(v["subs"][:2])}
