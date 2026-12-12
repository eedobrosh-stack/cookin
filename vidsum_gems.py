"""Golden moments: the segments of an episode a person would clip and share (a punchline, a blunt claim, a sharp exchange).

Experiment 2026-11-27: 33 model picks over 5 Hebrew episodes, rated by the owner: 20 "I would clip it", 9 meh, 1 no. Debate exchanges and punchlines
passed most often, "sharp turn" and "insight" least, and the model's own score did not predict the rating, so ranking here uses the kind.

Admin-only for now: the section shows on an article page only for an admin, and gems are generated on demand (admin endpoint) unless
VIDSUM_GEMS_AUTO=1, which also lets a background loop do recent articles (capped per day).
"""
import json, os, re, threading, time

import vidsum_articles as va

rvid = lambda a: va.vidsum_render.reel_vid(a)
rmedia = lambda a: va.vidsum_render.reel_media(a)


def ukey(a):
    """Key of the word-timed units file of an article: the YouTube id, or (audio reels) the podcast episode's own id."""
    v = rvid(a)
    if v:
        return v
    if a.get("kind") == "rss" and a.get("audio") and a.get("vid") and os.path.exists(os.path.join(va.TR_DIR, a["vid"] + ".units.json")):
        return a["vid"]
    return ""

GEMS_AUTO = os.environ.get("VIDSUM_GEMS_AUTO", "0") == "1"
GEMS_DAILY_CAP = int(os.environ.get("VIDSUM_GEMS_DAILY_CAP", "40"))
CHUNK_SEC = 20 * 60                      # long episodes are read in 20 minute windows (LunaRoute returned an empty reply on 30 minute ones) so the gems spread over the whole conversation
KEEP = 10
KIND_BONUS = {"debate_exchange": 0.5, "punchline": 0.5, "blunt_claim": 0.3, "story": 0.0, "emotional": 0.0, "sharp_turn": -1.0, "insight": -1.5}
_BUSY = set()
_LAST = {}                               # slug -> outcome of the last run (admin endpoint shows it)
_DAY = {"day": "", "n": 0}
_LOCK = threading.Lock()


def _ts(s):
    p = [int(x) for x in re.findall(r"\d+", str(s))]
    return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1] if len(p) == 2 else (p[0] if p else None)


def _chunks(transcript):
    """-> [(start_sec, text)]: the transcript cut into windows at line boundaries; each line starts with its [m:ss] timestamp."""
    lines = re.findall(r"(?m)^(\[[\d:]+\].*)$", transcript) or transcript.splitlines()
    out, cur, t0 = [], [], None
    for ln in lines:
        m = re.match(r"\[([\d:]+)\]", ln)
        t = _ts(m.group(1)) if m else None
        if t is not None and t0 is None:
            t0 = t
        if t is not None and t0 is not None and t - t0 >= CHUNK_SEC and cur:
            out.append((t0, "\n".join(cur)))
            cur, t0 = [], t
        cur.append(ln)
    if cur:
        tail = "\n".join(cur)
        if out and len(tail) < 3000:                          # a sliver at the end belongs to the window before it
            out[-1] = (out[-1][0], out[-1][1] + "\n" + tail)
        else:
            out.append((t0 or 0, tail))
    return out


def _prompt(title, channel, lang_name, text, n, t0, last):
    return (
        f"You find the golden moments of a podcast episode: the moments a person would clip and post on social media.\n"
        f"Show: {channel}\nEpisode: {title}\nLanguage of the transcript: {lang_name}.\n"
        "Real listeners pick SHORT, sharp moments (5 to 45 seconds): a punchline, a devastating line inside an argument, a blunt claim, "
        "a sharp exchange between speakers, a sudden reversal. Prefer moments that stand on their own.\n"
        f"The transcript below is one window of the episode (it starts at {t0 // 60}:{t0 % 60:02d}{', and it is the end of the episode' if last else ''}). "
        "It is speech recognition with word errors: infer the intended words, but quote as written. Each line starts with its timestamp.\n"
        f"Return JSON only: {{\"gems\": [ ... ]}} with up to {n} gems in this window (fewer if there are not that many real ones; never pad). Each gem:\n"
        "- core_start, core_end: the tight moment, in SECONDS from the start of the episode (integers); 5 to 45 seconds; core_end is the timestamp of the line after the last line.\n"
        "- context_start, context_end: a wider window in seconds (up to 120 seconds) that adds the setup a viewer needs.\n"
        f"- title: punchy headline of 4 to 9 words in {lang_name}; title_en: the same in English.\n"
        "- kind: one of punchline | debate_exchange | blunt_claim | story | emotional | sharp_turn | insight\n"
        "- speaker_role: host | guest | caller | unknown\n"
        "- score: 1 to 10\n- why: one English sentence\n"
        f"- sum: ONE plain sentence in {lang_name} (max 25 words) that tells a stranger who has not heard the episode what this moment says and why it matters, so they could decide to watch; no quotation marks, no 'in this clip'.\n"
        "- sum_en: the same sentence in English\n"
        "- excerpt: the core, verbatim, as written in the transcript\n"
        "- risk: null, or one short English line if it is an accusation about a named person, sensitive, or easy to misread out of context.\n"
        "Include moments from heated or argumentative stretches. Never use the ASCII double quote inside a string value.\n\nTRANSCRIPT:\n" + text)


def _clean(g, dur):
    try:
        cs, ce = _ts(g.get("core_start")), _ts(g.get("core_end"))
        xs, xe = _ts(g.get("context_start")), _ts(g.get("context_end"))
        if cs is None or ce is None or ce <= cs:
            return None
        if ce - cs < 10:                                       # a one or two second 'gem' is a transcript artifact, not a clip
            return None
        xs = cs if xs is None else min(xs, cs)
        xe = ce if xe is None else max(xe, ce)
        if dur and cs > dur + 60:
            return None
        ce = min(ce, cs + 90)                                  # a core is a clip, not a chapter
        kind = str(g.get("kind") or "story")
        s = float(g.get("score") or 5)
        rk = s + KIND_BONUS.get(kind, 0.0)
        return {"cs": cs, "ce": ce, "xs": xs, "xe": min(xe, xs + 150), "t": str(g.get("title") or "")[:140], "te": str(g.get("title_en") or "")[:140],
                "k": kind, "r": str(g.get("speaker_role") or "unknown"), "s": s, "rk": round(rk, 2), "why": str(g.get("why") or "")[:240], "sum": str(g.get("sum") or "")[:260], "sum_en": str(g.get("sum_en") or "")[:260],
                "ex": str(g.get("excerpt") or "")[:500], "risk": (str(g["risk"])[:200] if g.get("risk") else None)}
    except (TypeError, ValueError):
        return None


def _pick(gems):
    """Highest rank first, no two gems overlapping."""
    out = []
    for g in sorted(gems, key=lambda g: -g["rk"]):
        if all(g["ce"] <= o["cs"] or g["cs"] >= o["ce"] for o in out):
            out.append(g)
        if len(out) >= KEEP:
            break
    return sorted(out, key=lambda g: g["cs"])


def _load_tr(vid):
    try:
        with open(os.path.join(va.TR_DIR, vid + ".json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _full_article(slug):
    with open(os.path.join(va.ART_DIR, slug + ".json"), encoding="utf-8") as f:
        return json.load(f)


def extract(slug):
    """Generate and store the gems of one article. -> (ok, message)"""
    ok, msg = _extract(slug)
    _LAST[slug] = {"ok": ok, "msg": msg, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    return ok, msg


def _extract(slug):
    with _LOCK:
        if slug in _BUSY:
            return False, "already running"
        _BUSY.add(slug)
    try:
        a = _full_article(slug)
        tr = _load_tr(a.get("vid") or "")
        if not tr or not (tr.get("transcript") or "").strip():
            return False, "no stored transcript"
        langs = va.LANG_NAMES
        al = va.audio_lang(a, None) or "he"
        lang_name = langs.get(al, "Hebrew" if al == "he" else "English")
        dur = int(tr.get("duration") or 0)
        chunks = _chunks(tr["transcript"])
        per = 5 if len(chunks) > 1 else 8
        allg, errs = [], []
        for i, (t0, text) in enumerate(chunks):
            try:
                res, _tok, _stop = va._luna(_prompt(a.get("title") or "", a.get("channel") or "", lang_name, text, per, t0, i == len(chunks) - 1), max_tokens=24000)
            except Exception as e:                              # one bad window does not lose the others
                errs.append(f"window {i}: {va._scrub(str(e))[:120]}")
                continue
            for g in (res.get("gems") or []) if isinstance(res, dict) else []:
                c = _clean(g, dur)
                if c:
                    allg.append(c)
        if not allg:
            return False, "no gems: " + "; ".join(errs)[:300]
        gems = _pick(allg)
        with va.LOCK:
            cur = _full_article(slug)
            cur["gems"] = gems
            cur["gems_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            va._write_article(cur)
        return True, f"{len(gems)} gems from {len(allg)} candidates in {len(chunks)} window(s)" + (f"; {len(errs)} window(s) failed" if errs else "")
    except Exception as e:
        va.log(f"vidsum gems failed for {slug}: {va._scrub(str(e))[:200]}")
        return False, str(e)[:200]
    finally:
        with _LOCK:
            _BUSY.discard(slug)


def summarize_reels(slug, gemini=False):
    """Backfill the one-sentence summary (sum, sum_en) of every reel of an article that lacks it, in one call. -> (ok, message)"""
    try:
        a = _full_article(slug)
        rs = a.get("reels") or []
        todo = [i for i, g in enumerate(rs) if not g.get("sum")]
        if not todo:
            return True, "nothing to do"
        al = va.audio_lang(a, None) or "he"
        lang_name = va.LANG_NAMES.get(al, "Hebrew" if al == "he" else "English")
        items = "\n".join(f"[{i}] ({_fmt(rs[i]['cs'])}, {rs[i]['k']}) {rs[i]['ex']}" for i in todo)
        prompt = (f"Podcast: {a.get('channel') or ''}\nEpisode: {a.get('title') or ''}\n"
                  "Below are verbatim clips from the episode (speech recognition, may contain word errors). For each, write ONE plain sentence "
                  f"in {lang_name} (max 25 words) telling a stranger who has not heard the episode what the speaker says and why it matters. "
                  "State the claim, do not describe the clip ('in this clip' is not allowed). Use only what the text says: never add a name, number or fact that is not in it. No quotation marks.\n"
                  "Return JSON only: {\"items\": [{\"i\": <number>, \"sum\": \"...\", \"sum_en\": \"<same sentence in English>\"}]}\n\nCLIPS:\n" + items)
        if gemini:                                            # Gemini Flash by its own small request: does not wait in the shared Luna queue
            import vidsum_validate as vv
            res = vv._gemini_check(prompt)
        else:
            res, _tok, _stop = va._luna(prompt, max_tokens=8000)
        got = {int(x["i"]): x for x in (res.get("items") or []) if isinstance(x, dict) and str(x.get("i", "")).lstrip("-").isdigit()} if isinstance(res, dict) else {}
        if not got:
            return False, "no sentences returned"
        with va.LOCK:
            cur = _full_article(slug)
            n = 0
            for i, x in got.items():
                if 0 <= i < len(cur.get("reels") or []) and x.get("sum"):
                    cur["reels"][i]["sum"] = str(x["sum"])[:260]
                    cur["reels"][i]["sum_en"] = str(x.get("sum_en") or "")[:260]
                    n += 1
            va._write_article(cur)
        return True, f"{n} of {len(todo)} reel sentences"
    except Exception as e:
        va.log(f"vidsum reel summaries failed for {slug}: {va._scrub(str(e))[:200]}")
        return False, str(e)[:200]


_RS = {"running": False, "done": 0, "total": 0, "errors": 0, "last": ""}


def reel_sums_all():
    """Worker: every article whose reels lack the one-sentence summary, newest first, one Gemini Flash call each (paced). Progress in _RS."""
    if _RS["running"]:
        return
    _RS.update(running=True, done=0, total=0, errors=0, last="")
    try:
        todo = []
        for a in sorted(va._article_index(), key=lambda a: a.get("created") or "", reverse=True):
            if not a.get("reels"):
                continue
            try:
                if any(not g.get("sum") for g in _full_article(a["slug"]).get("reels") or []):
                    todo.append(a["slug"])
            except Exception:
                continue
        _RS["total"] = len(todo)
        for sl in todo:
            for attempt in range(2):
                ok, msg = summarize_reels(sl, gemini=True)
                if ok:
                    break
                time.sleep(30)
            _RS["done" if ok else "errors"] += 1
            _RS["last"] = f"{sl[:40]}: {msg[:80]}"
            time.sleep(4)
    finally:
        _RS["running"] = False


def summarize(slug):
    """Add the one sentence summary (sum, sum_en) to the gems of an article that lack it, in one call. -> (ok, message)"""
    ok, msg = _summarize(slug)
    _LAST[slug] = {"ok": ok, "msg": "sum: " + msg, "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    return ok, msg


def _summarize(slug):
    try:
        a = _full_article(slug)
        gems = a.get("gems") or []
        todo = [i for i, g in enumerate(gems) if not g.get("sum")]
        if not todo:
            return True, "nothing to do"
        al = va.audio_lang(a, None) or "he"
        lang_name = va.LANG_NAMES.get(al, "Hebrew" if al == "he" else "English")
        items = "\n".join(f"[{i}] ({_fmt(gems[i]['cs'])}, {gems[i]['k']}) {gems[i]['ex']}" for i in todo)
        prompt = (f"Podcast: {a.get('channel') or ''}\nEpisode: {a.get('title') or ''}\n"
                  "Below are verbatim moments from the episode (speech recognition, may contain word errors). For each, write ONE plain sentence "
                  f"in {lang_name} (max 25 words) telling a stranger who has not heard the episode what the speaker says and why it matters, so they could decide to watch. "
                  "State the claim, do not describe the clip ('here he argues' is fine, 'in this clip' is not). Do not add facts that are not in the text. No quotation marks.\n"
                  "Return JSON only: {\"items\": [{\"i\": <number>, \"sum\": \"...\", \"sum_en\": \"<same sentence in English>\"}]}\n\nMOMENTS:\n" + items)
        res, _tok, _stop = va._luna(prompt, max_tokens=8000)
        got = {int(x["i"]): x for x in (res.get("items") or []) if isinstance(x, dict) and str(x.get("i", "")).lstrip("-").isdigit()} if isinstance(res, dict) else {}
        if not got:
            return False, "no sentences returned"
        with va.LOCK:
            cur = _full_article(slug)
            n = 0
            for i, x in got.items():
                if 0 <= i < len(cur.get("gems") or []) and x.get("sum"):
                    cur["gems"][i]["sum"] = str(x["sum"])[:260]
                    cur["gems"][i]["sum_en"] = str(x.get("sum_en") or "")[:260]
                    n += 1
            va._write_article(cur)
        return True, f"{n} of {len(todo)} sentences"
    except Exception as e:
        va.log(f"vidsum gems summarize failed for {slug}: {va._scrub(str(e))[:200]}")
        return False, str(e)[:200]


# ---- reels: clips cut on word-timed unit edges (vidsum_units.py), segmented by claim / argument / example / conclusion ----
PAD_LEAD = 0.4            # seconds of the previous speaker kept before a clip that follows a speaker change
PAD_TAIL = 1.3            # seconds kept after the last word: the caption timing only gives word STARTS, so the last word and its trailing breath were cut off (owner feedback 2026-12-01: ends almost always too soon)
TAIL_V = 2                # bump to recompute every stored reel end with the current rule
REEL_MIN, REEL_MAX = 10, 80


def _load_units(vid):
    try:
        with open(os.path.join(va.TR_DIR, vid + ".units.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _reel_prompt(title, channel, lang_name, units, n, last):
    lines = []
    for u in units:
        lines.append(f"[{u['i']} {int(u['s']) // 60}:{int(u['s']) % 60:02d} {u['e'] - u['s']:.0f}s]{' >>' if u.get('turn') else ''} {u['t']}")
    return (
        "You cut a podcast episode into REELS: short clips a listener plays back to back to decide whether to hear the whole episode.\n"
        f"Show: {channel}\nEpisode: {title}\nLanguage of the transcript: {lang_name}. It is speech recognition with word errors; infer the intended words.\n"
        "The transcript is split into numbered UNITS, each one a breath-sized stretch of speech with its start time and length. '>>' before a unit means the "
        "speaker changed right before it. Units are the only thing you can cut on: a reel is a run of consecutive units.\n"
        "Find the structure of what is said: CLAIM (a thesis stated), ARGUMENT (why), EXAMPLE (a story or case), CONCLUSION (the takeaway, the so-what). "
        "Make reels of these shapes:\n"
        "- a concise claim together with its argument or example, ending on its point;\n"
        "- a CONCLUSION, alone or together with the claim/argument/example right next to it. A standalone conclusion is fine, but it must be comprehensible "
        "by itself (a stranger understands what it is about without the earlier minutes) and be at least 10 seconds long;\n"
        "- in a dialogue, a sharp exchange, or one speaker's strong statement. In a monologue, or when one person talks at length inside a multi-speaker conversation, "
        "look specifically for the conclusions and for the claim they close.\n"
        "HARD RULES for the cut: start_unit must open a sentence or thought and name its subject within the first lines (never start on 'and so', 'because of that', "
        "a bare pronoun, or the middle of a sentence: if the sentence began in an earlier unit of the same speaker, start there). end_unit must finish the thought "
        "(never cut a sentence in half or leave the speaker mid-argument). A reel is 10 to 80 seconds in total (sum of its unit lengths); prefer 20 to 60. "
        "Never include a speaker change in the middle of a reel unless the exchange itself is the point.\n"
        f"Return JSON only: {{\"reels\": [ ... ]}} with up to {n} reels from this window ({'it is the end of the episode' if last else 'the window may cut a thought at its edges: ignore those'}), none overlapping, "
        "never padding with weak ones. Each reel:\n"
        "- start_unit, end_unit: integers (inclusive)\n"
        "- role: claim | argument | example | conclusion | bundle (several of those together)\n"
        f"- title: punchy headline of 4 to 9 words in {lang_name}; title_en: the same in English\n"
        "- kind: one of punchline | debate_exchange | blunt_claim | story | emotional | sharp_turn | insight\n"
        "- speaker_role: host | guest | caller | unknown\n- score: 1 to 10 (how much it makes a stranger want to hear more)\n- why: one English sentence\n"
        f"- sum: ONE plain sentence in {lang_name} (max 25 words) telling a stranger who has not heard the episode what the speaker says and why it matters. State the claim, do not write 'in this clip'; add nothing that is not in the units. sum_en: the same sentence in English\n"
        "- risk: null, or one short English line if it is an accusation about a named person, sensitive, or easy to misread out of context.\n"
        "Never use the ASCII double quote inside a string value.\n\nUNITS:\n" + "\n".join(lines))


def _tail_end(units, b):
    """Where a reel whose last unit is `b` stops playing: the end of the last word plus a breath, but never into the next sentence (a pause of at least half a second
    follows every unit that was split on silence, so up to just before the next unit starts is safe)."""
    e0 = units[b]["e"]
    nxt = units[b + 1] if b + 1 < len(units) else None
    if nxt is None:
        return round(e0 + PAD_TAIL, 2)
    if nxt.get("turn"):
        return round(min(e0 + PAD_TAIL + 0.3, max(e0 + PAD_TAIL, nxt["s"] + 0.4)), 2)          # a fraction of the other speaker's answer
    return round(min(e0 + PAD_TAIL, max(e0 + 0.5, nxt["s"] - 0.05)), 2)


def retail_all():
    """One-off per TAIL_V: recompute the end of every stored unit-cut reel (clip starts and picks stay). -> number of articles changed."""
    n = 0
    for ia in va._article_index():
        if not ia.get("reels") or ia.get("reels_audio") or (ia.get("reels_tv") or 0) >= TAIL_V:
            continue
        try:
            units = _load_units(ukey(ia))
            if not units:
                continue
            with va.LOCK:
                a = _full_article(ia["slug"])
                for g in a.get("reels") or []:
                    u = g.get("u")
                    if u and 0 <= u[1] < len(units):
                        g["pe"] = max(_tail_end(units, u[1]), g.get("pe") or 0)
                a["reels_tv"] = TAIL_V
                va._write_article(a)
            n += 1
        except Exception as ex:
            va.log(f"reel retail failed {ia.get('slug', '')[:40]}: {va._scrub(str(ex))[:100]}")
    return n


def _clean_reel(r, units):
    try:
        a, b = int(r.get("start_unit")), int(r.get("end_unit"))
    except (TypeError, ValueError):
        return None
    if not (0 <= a <= b < len(units)):
        return None
    dur = units[b]["e"] - units[a]["s"]
    if dur < REEL_MIN or dur > REEL_MAX:
        return None
    s0, e0 = units[a]["s"], units[b]["e"]
    prev = units[a - 1] if a > 0 else None
    nxt = units[b + 1] if b + 1 < len(units) else None
    ps = s0 - (PAD_LEAD if units[a].get("turn") else 0.25)
    if prev is not None:
        ps = max(ps, prev["s"])
    pe = _tail_end(units, b)
    kind = str(r.get("kind") or "story")
    sc = float(r.get("score") or 5)
    return {"ps": round(max(ps, 0), 2), "pe": round(pe, 2), "cs": int(s0), "ce": int(e0 + 0.999), "xs": int(s0), "xe": int(e0 + 0.999),
            "t": str(r.get("title") or "")[:140], "te": str(r.get("title_en") or "")[:140], "k": kind, "role": str(r.get("role") or "claim"),
            "r": str(r.get("speaker_role") or "unknown"), "s": sc, "rk": round(sc + KIND_BONUS.get(kind, 0.0) + (0.3 if r.get("role") in ("conclusion", "bundle") else 0), 2),
            "why": str(r.get("why") or "")[:240], "u": [a, b], "ex": " ".join(units[j]["t"] for j in range(a, b + 1))[:500],
            "risk": (str(r["risk"])[:200] if r.get("risk") else None),
            "sum": str(r.get("sum") or "")[:260], "sum_en": str(r.get("sum_en") or "")[:260]}


def reels(slug, gemini=False):
    """Generate and store the unit-cut reels of one article (needs the uploaded <vid>.units.json). -> (ok, message)"""
    with _LOCK:
        if slug in _BUSY:
            return False, "already running"
        _BUSY.add(slug)
    try:
        a = _full_article(slug)
        if va.no_reels(a):
            return False, "reels are switched off for this source"
        units = _load_units(ukey(a))
        if not units:
            return False, "no word-timed units uploaded for this video"
        al = va.audio_lang(a, None) or "he"
        lang_name = va.LANG_NAMES.get(al, "Hebrew" if al == "he" else "English")
        wins, cur, t0 = [], [], None
        for u in units:
            if t0 is None:
                t0 = u["s"]
            if u["s"] - t0 >= CHUNK_SEC and cur:
                wins.append(cur)
                cur, t0 = [], u["s"]
            cur.append(u)
        if cur:
            if wins and len(cur) < 40:
                wins[-1].extend(cur)
            else:
                wins.append(cur)
        allr, errs = [], []
        va.log(f"reels {slug[:30]}: {len(wins)} window(s), {'gemini' if gemini else 'luna'}")

        def _cut(iw):
            i, w = iw
            pr = _reel_prompt(a.get("title") or "", a.get("channel") or "", lang_name, w, 6, i == len(wins) - 1)
            try:
                res = vidsum_validate._gemini_check(pr, 16000) if gemini else va._luna(pr, max_tokens=24000)[0]
            except Exception as ex:
                try:                                          # the other model when the first one is down or keeps failing
                    res = va._luna(pr, max_tokens=24000)[0] if gemini else vidsum_validate._gemini_check(pr, 16000)
                except Exception as ex2:
                    va.log(f"reels {slug[:30]} window {i} failed")
                    return i, [], f"window {i}: {va._scrub(str(ex))[:80]} / {va._scrub(str(ex2))[:80]}"
            out = [c for c in (_clean_reel(r, units) for r in ((res.get("reels") or []) if isinstance(res, dict) else [])) if c]
            va.log(f"reels {slug[:30]} window {i + 1}/{len(wins)}: {len(out)} reels")
            return i, out, ""
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=(4 if gemini else 1)) as ex_pool:
            for i, out, err in ex_pool.map(_cut, list(enumerate(wins))):
                allr.extend(out)
                if err:
                    errs.append(err)
        if not allr:
            return False, "no reels: " + "; ".join(errs)[:300]
        keep = []
        def _same_topic(g, o):                                  # near-duplicate reels of one topic: overlapping words in the English title+summary (or the Hebrew ones)
            def w(x):
                return set(re.findall(r"[\w']{4,}", ((x.get("te") or x.get("t") or "") + " " + (x.get("sum_en") or x.get("sum") or "")).lower()))
            a_, b_ = w(g), w(o)
            return bool(a_ and b_) and len(a_ & b_) / min(len(a_), len(b_)) >= 0.6
        for g in sorted(allr, key=lambda g: -g["rk"]):
            if all(g["pe"] <= o["ps"] or g["ps"] >= o["pe"] for o in keep) and not any(_same_topic(g, o) for o in keep):
                keep.append(g)
            if len(keep) >= 14:
                break
        keep.sort(key=lambda g: g["ps"])
        with va.LOCK:
            cur_a = _full_article(slug)
            cur_a["reels"] = keep
            cur_a["reels_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            va._write_article(cur_a)
        try:                                                  # warm the captions for the two main UI languages (a no-op when the episode already speaks it)
            import vidsum_deck
            for lg in ("en", "he"):
                vidsum_deck.reel_caps(cur_a, lg)
        except Exception as ex:
            va.log(f"reel caption warm-up failed for {slug}: {va._scrub(str(ex))[:120]}")
        return True, f"{len(keep)} reels from {len(allr)} candidates in {len(wins)} window(s)" + (f"; {len(errs)} failed" if errs else "")
    except Exception as ex:
        va.log(f"vidsum reels failed for {slug}: {va._scrub(str(ex))[:200]}")
        return False, str(ex)[:200]
    finally:
        with _LOCK:
            _BUSY.discard(slug)


def _fmt(s):
    h, m, c = s // 3600, s % 3600 // 60, s % 60
    return f"{h}:{m:02d}:{c:02d}" if h else f"{m}:{c:02d}"


_CSS = ("<style>.gems{margin:28px 0;padding:16px 18px;border:2px dashed #6d3fc9;border-radius:10px;background:rgba(109,63,201,.06)}"
        ".gems h3{margin:0 0 2px}.gems .gl{font-size:13px;opacity:.7;margin:0 0 10px}.gems .g{padding:12px 0;border-top:1px solid rgba(128,128,128,.25)}"
        ".gems .gt{font-weight:700;font-size:17px}.gems .gm{font-size:13px;opacity:.75;margin:4px 0;display:flex;gap:8px;flex-wrap:wrap;align-items:center}"
        ".gems .gm span{border:1px solid rgba(128,128,128,.4);border-radius:999px;padding:0 8px}.gems .gx{margin:6px 0;font-size:15px;opacity:.92}"
        ".gems .gr{font-size:13px;color:#c2410c}.gems a.go{font-weight:700}</style>")


def section_html(a, lang="he"):
    """The admin-only Golden moments block (empty when the article has none)."""
    import html as H
    gems = a.get("gems") or []
    if not gems:
        return ""
    e = H.escape
    nd = va.vidsum_render.nodash
    he = lang == "he"
    yt = rvid(a)
    rows = []
    for g in gems:
        title = g["t"] if he and g.get("t") else (g.get("te") or g.get("t"))
        link = (f'<a class="go" href="https://www.youtube.com/watch?v={e(rvid(a))}&amp;t={g["cs"]}s" target="_blank" rel="noopener">&#9654; {e(_fmt(g["cs"]))}</a>'
                if yt else f'<span>at {e(_fmt(g["cs"]))} in the episode</span>')
        rows.append(f'<div class="g"><div class="gt">{e(nd(title))}</div><div class="gm"><span>{e(_fmt(g["cs"]))} to {e(_fmt(g["ce"]))}</span>'
                    f'<span>{e(g["k"].replace("_", " "))}</span>{link}</div><div class="gx" dir="auto">{e(nd(g["ex"]))}</div>'
                    + (f'<div class="gr">{e(nd(g["risk"]))}</div>' if g.get("risk") else "") + "</div>")
    return (_CSS + '<section class="gems"><h3>Golden moments</h3><p class="gl">Admin preview. Picked by a model, not checked by a person.</p>'
            + "".join(rows) + "</section>")


def pending_recent(limit=10):
    out = []
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 3 * 86400))
    for a in va._article_index():
        if (a.get("created") or "") >= since and not a.get("gems") and a.get("blocks") and a.get("vid") and os.path.exists(os.path.join(va.TR_DIR, a["vid"] + ".json")):
            out.append(a["slug"])
            if len(out) >= limit:
                break
    return out


def _loop():
    time.sleep(600)
    while True:
        try:
            d = time.strftime("%Y-%m-%d")
            if _DAY["day"] != d:
                _DAY.update(day=d, n=0)
            if _DAY["n"] < GEMS_DAILY_CAP:
                todo = pending_recent(1)
                if todo:
                    _DAY["n"] += 1
                    extract(todo[0])
                    time.sleep(5)
                    continue
        except Exception as e:
            va.log(f"vidsum gems loop error: {str(e)[:200]}")
        time.sleep(300)


YT_PROXY = os.environ.get("YT_PROXY", "").strip()          # http://user:pass@host:port, a residential proxy: lets the server fetch YouTube captions itself
_UNITS_TRY = {}
_YT_COOL = {"until": 0.0, "hours": 2.0}         # after a YouTube 429 through the proxy, stop asking for a while (2h, doubling to 12h); a success resets it


def _units_path(vid):
    return os.path.join(va.TR_DIR, vid + ".units.json")


def fetch_units(vid):
    """-> (units or None, message). Downloads the captions through the proxy and builds the word-timed units."""
    import tempfile
    import vidsum_units as vu
    if not YT_PROXY:
        return None, "YT_PROXY is not set"
    with tempfile.TemporaryDirectory() as td:
        d = vu.fetch_json3(vid, td, YT_PROXY)
    if not d:
        return None, "no captions (" + (vu.LAST_ERR or "none found") + ")"
    us = vu.build_units(vu.words_from_json3(d))
    return (us, f"{len(us)} units") if len(us) >= 20 else (None, f"too few units ({len(us)})")


def units_once(limit=3):
    """One pass: recent YouTube episodes with no reels get their captions fetched here (through the proxy) and their reels cut. -> number handled."""
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 21 * 86400))
    if time.time() < _YT_COOL["until"]:
        return 0
    todo = [a for a in va._article_index() if rvid(a) and not a.get("reels")
            and (a.get("created") or "") >= since and not va.no_reels(a)]
    todo.sort(key=lambda a: a.get("created") or "", reverse=True)
    n = 0
    for a in todo:
        vid, slug = rvid(a), a["slug"]
        tries, last = _UNITS_TRY.get(vid, (0, 0))
        if tries >= 4 or time.time() - last < 2700 or slug in _BUSY:
            continue
        if n >= limit:
            break
        n += 1
        _UNITS_TRY[vid] = (tries + 1, time.time())
        if not os.path.exists(_units_path(vid)):
            us, msg = fetch_units(vid)
            if not us:
                if "Too Many Requests" in msg or "429" in msg:        # YouTube throttling the proxy address: not this video's fault
                    _UNITS_TRY[vid] = (tries, time.time())
                    _YT_COOL["until"] = time.time() + _YT_COOL["hours"] * 3600
                    va.log(f"reels server units: YouTube 429, pausing caption fetches {_YT_COOL['hours']:g}h")
                    _YT_COOL["hours"] = min(12.0, _YT_COOL["hours"] * 2)
                    break
                va.log(f"reels server units {vid}: {msg}")
                continue
            _YT_COOL["hours"] = 2.0
            with open(_units_path(vid), "w", encoding="utf-8") as f:
                json.dump([{"i": int(u["i"]), "s": float(u["s"]), "e": float(u["e"]), "t": str(u["t"])[:600], "turn": bool(u.get("turn"))} for u in us], f, ensure_ascii=False)
            va.log(f"reels server units {vid}: {msg}")
        res = reels(slug)
        _LAST[slug] = {"ok": bool(res[0]), "msg": str(res[1])[:300]}
    return n



# ---- audio reels: podcast episodes with no video. The stored transcript ([m:ss] blocks of ~30 s) is cut into caption-sized pseudo units, the reels are cut on those with the
# same model prompt, and each reel edge is snapped to the nearest real pause in the audio (ffmpeg silencedetect) so a clip starts and ends in silence. ----
_AUDIO_TRY = {}
AUDIO_MAX_MB = 220


def audio_units(a):
    """-> [{i,s,e,t,turn}] from the stored transcript: each timed block is split into sentence-sized chunks, timed in proportion to their length."""
    import stt_test
    with open(os.path.join(va.TR_DIR, a["vid"] + ".json"), encoding="utf-8") as f:
        tr = json.load(f)
    blocks = stt_test._blocks(tr.get("transcript") or "")
    if len(blocks) < 6:
        return []
    units = []
    for k, (t0, text) in enumerate(blocks):
        t1 = blocks[k + 1][0] if k + 1 < len(blocks) else t0 + 30
        if t1 <= t0:
            t1 = t0 + 30
        t1 = min(t1, t0 + 90)
        sents = [x for x in re.split(r"(?<=[.!?\u2026\u061f\u3002])\s+", text.strip()) if x]
        chunks = []
        for sn in sents:
            w = sn.split()
            if len(w) > 13:                                   # a run-on sentence: pieces of ~10 words
                for j in range(0, len(w), 10):
                    chunks.append(" ".join(w[j:j + 10]))
            elif len(sn) > 40 or not chunks:
                chunks.append(sn)
            else:
                chunks[-1] += " " + sn
        tot = sum(len(c) for c in chunks) or 1
        pos = t0
        for c in chunks:
            d = (t1 - t0) * len(c) / tot
            units.append({"s": round(pos, 2), "e": round(pos + d, 2), "t": c, "turn": False})
            pos += d
    for i, u in enumerate(units):
        u["i"] = i
    return units


def _silences(path):
    """-> [(start, end)] of pauses of >= 0.3 s in an audio file (ffmpeg silencedetect)"""
    import subprocess
    import imageio_ffmpeg
    p = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-nostats", "-hide_banner", "-i", path, "-vn", "-af", "silencedetect=noise=-32dB:d=0.3", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=900)
    out, st = [], None
    for ln in (p.stderr or "").splitlines():
        m = re.search(r"silence_start: (-?[\d.]+)", ln)
        if m:
            st = max(0.0, float(m.group(1)))
        m = re.search(r"silence_end: (-?[\d.]+)", ln)
        if m and st is not None:
            out.append((st, float(m.group(1))))
            st = None
    return out


def _download(url, path):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; PawedBot/1.0)"})
    n = 0
    with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            n += len(b)
            if n > AUDIO_MAX_MB << 20:
                raise ValueError("audio file too large")
            f.write(b)
    return n


def _snap(reels_, sil):
    """move each reel's start / end to the nearest pause (within 6 s): start where the speech resumes, end where it stops"""
    out = []
    for g in reels_:
        ps, pe = g["ps"], g["pe"]
        c1 = [(abs(se - ps), se) for ss, se in sil if abs(se - ps) <= 6]
        c2 = [(abs(ss - pe), ss) for ss, se in sil if abs(ss - pe) <= 6]
        n1 = max(0.0, min(c1)[1] - 0.12) if c1 else ps
        n2 = min(c2)[1] + 0.3 if c2 else pe
        if 8 <= n2 - n1 <= 95:
            g = {**g, "ps0": ps, "pe0": pe, "ps": round(n1, 2), "pe": round(n2, 2)}
        out.append(g)
    return out


def audio_reels(slug):
    """Cut and store the audio reels of one podcast episode. -> (ok, message)"""
    import tempfile
    a = _full_article(slug)
    if a.get("kind") != "rss" or rvid(a) or not a.get("audio") or not a.get("vid"):
        return False, "not an audio-only podcast episode"
    if not os.path.exists(os.path.join(va.TR_DIR, a["vid"] + ".json")):
        return False, "no stored transcript"
    if not os.path.exists(os.path.join(va.TR_DIR, a["vid"] + ".units.json")):
        us = audio_units(a)
        if not us:
            return False, "transcript too short"
        with open(os.path.join(va.TR_DIR, a["vid"] + ".units.json"), "w", encoding="utf-8") as f:
            json.dump(us, f, ensure_ascii=False)
    ok, msg = reels(slug)
    if not ok:
        return False, msg
    a = _full_article(slug)
    note = ""
    try:
        with tempfile.TemporaryDirectory() as td:
            fp = os.path.join(td, "a.mp3")
            _download(a["audio"], fp)
            sil = _silences(fp)
        a["reels"] = _snap(a["reels"], sil)
        note = f"; snapped to {len(sil)} pauses"
    except Exception as ex:
        note = f"; no snapping ({va._scrub(str(ex))[:80]})"
    with va.LOCK:
        cur = _full_article(slug)
        cur["reels"] = a["reels"]
        cur["reels_audio"] = True
        va._write_article(cur)
    return True, msg + note


def audio_once(limit=1):
    """One pass: recent podcast episodes without a video version and without reels get audio reels. -> number handled."""
    since = time.strftime("%Y-%m-%d", time.localtime(time.time() - 21 * 86400))
    todo = [a for a in va._article_index() if a.get("kind") == "rss" and not rvid(a) and a.get("audio") and not a.get("reels")
            and (a.get("created") or "") >= since and (a.get("_min") or 0) <= 180 and not va.no_reels(a)]
    todo.sort(key=lambda a: a.get("created") or "", reverse=True)
    n = 0
    for a in todo:
        slug = a["slug"]
        tries, last = _AUDIO_TRY.get(slug, (0, 0))
        if tries >= 3 or time.time() - last < 3600 or slug in _BUSY:
            continue
        if not os.path.exists(os.path.join(va.TR_DIR, (a.get("vid") or "x") + ".json")):
            continue
        if n >= limit:
            break
        n += 1
        _AUDIO_TRY[slug] = (tries + 1, time.time())
        try:
            res = audio_reels(slug)
        except Exception as ex:
            res = (False, va._scrub(str(ex))[:200])
        _LAST[slug] = {"ok": bool(res[0]), "msg": str(res[1])[:300]}
        va.log(f"audio reels {slug[:40]}: {res[0]} {str(res[1])[:120]}")
    return n


def _units_loop():
    time.sleep(240)
    try:
        va.log(f"reel ends recomputed for {retail_all()} article(s)")
    except Exception as ex:
        va.log(f"reel retail error: {va._scrub(str(ex))[:160]}")
    while True:
        try:
            if YT_PROXY:
                units_once()
        except Exception as ex:
            va.log(f"reels server units loop error: {va._scrub(str(ex))[:160]}")
        try:
            audio_once()
        except Exception as ex:
            va.log(f"audio reels loop error: {va._scrub(str(ex))[:160]}")
        time.sleep(1200)


def start():
    if GEMS_AUTO:
        threading.Thread(target=_loop, daemon=True).start()
    threading.Thread(target=_units_loop, daemon=True).start()


def moment_html(a, n, lang="he"):
    """Public page for one golden moment: headline, verbatim quote, the YouTube player started at the moment (embed, not hosted), the summary, and the way on to the article. -> html or None"""
    import html as H
    import urllib.parse
    gems = a.get("gems") or []
    if not (0 <= n < len(gems)):
        return None
    g = gems[n]
    e = H.escape
    nd = va.vidsum_render.nodash
    yt = rvid(a)
    he = lang == "he"
    title = nd(g["t"] if he and g.get("t") else (g.get("te") or g.get("t")))
    show = a.get("channel") or ""
    ep = nd(a.get("title") or "")
    art = "/vidsum/article/" + urllib.parse.quote(a["slug"])
    cs, ce = g["cs"], g["ce"]
    if yt:
        player = (f'<div class="pl"><iframe src="https://www.youtube-nocookie.com/embed/{e(rvid(a))}?start={cs}&amp;end={ce + 8}&amp;rel=0" '
                  f'title="{e(title)}" allow="accelerometer; encrypted-media; picture-in-picture" allowfullscreen loading="lazy"></iframe></div>'
                  f'<p class="lk"><a href="https://www.youtube.com/watch?v={e(rvid(a))}&amp;t={cs}s" target="_blank" rel="noopener">&#9654; {e(_fmt(cs))} on YouTube</a></p>')
    else:
        player = f'<p class="lk">At {e(_fmt(cs))} in the episode.</p>'
    sub = a.get("subtitle") or ""
    sent = nd((g.get("sum") if he else (g.get("sum_en") or g.get("sum"))) or "")
    desc = (sent or nd(g.get("ex") or title))[:200]
    url = f"https://pawed.io/moment/{urllib.parse.quote(a['slug'])}/{n}"
    css = ("<style>:root{--ink:#1c1b19;--muted:#6b665d;--bg:#faf8f3;--card:#fff;--line:#e4dfd3;--ac:#6d3fc9}"
           "@media(prefers-color-scheme:dark){:root{--ink:#ece9e1;--muted:#a39d92;--bg:#171614;--card:#1f1e1b;--line:#35332e;--ac:#a98bf0}}"
           "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.6 system-ui,-apple-system,sans-serif}"
           ".w{max-width:680px;margin:0 auto;padding:20px 16px 48px}.k{font-size:13px;color:var(--muted);margin:0 0 14px}.k a{color:var(--ac);font-weight:700;text-decoration:none}"
           "h1{font-size:28px;line-height:1.25;margin:0 0 6px}.src{color:var(--muted);font-size:15px;margin:0 0 16px}"
           ".lead{font-size:21px;font-weight:600;line-height:1.45;margin:0 0 16px}blockquote{margin:0 0 18px;padding:14px 18px;background:var(--card);border-inline-start:4px solid var(--ac);border-radius:8px;font-size:19px}"
           ".pl{position:relative;padding-top:56.25%;border-radius:10px;overflow:hidden;background:#000}.pl iframe{position:absolute;inset:0;width:100%;height:100%;border:0}"
           ".lk{font-size:14px;margin:8px 0 22px}.lk a{color:var(--ac)}"
           ".sum{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 18px;margin:0 0 18px}.sum b{display:block;margin-bottom:4px}"
           ".more{display:inline-block;background:var(--ac);color:#fff;font-weight:700;padding:11px 20px;border-radius:999px;text-decoration:none}"
           ".sh{margin:18px 0 0}.sh button{font:inherit;font-size:15px;background:none;color:var(--ac);border:1px solid var(--ac);border-radius:999px;padding:8px 18px;cursor:pointer}"
           ".ft{margin-top:28px;font-size:13px;color:var(--muted)}</style>")
    head = (f'<!doctype html><html lang="{"he" if he else "en"}" dir="{"rtl" if he else "ltr"}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f'<title>{e(title)} | Pawed</title><meta name="description" content="{e(desc)}">'
            f'<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(desc)}">'
            f'<meta property="og:type" content="article"><meta property="og:url" content="{e(url)}"><meta property="og:image" content="{e(url)}.png"><meta property="og:image:width" content="1200"><meta property="og:image:height" content="630"><meta name="twitter:card" content="summary_large_image"><meta name="twitter:image" content="{e(url)}.png">'
            f'{css}</head><body><div class="w">')
    body = (f'<p class="k"><a href="/">Pawed</a> &middot; {e(show)}</p><h1>{e(title)}</h1><p class="src">{e(show)} &middot; {e(ep)}</p>'
            + (f'<p class="lead" dir="auto">{e(sent)}</p>' if sent else "")
            + f'<blockquote dir="auto">{e(nd(g.get("ex") or ""))}</blockquote>{player}'
            + (f'<div class="sum"><b>{"על מה הפרק" if he else "About the episode"}</b>{e(nd(sub))}</div>' if sub else "")
            + f'<a class="more" href="{e(art)}">{"הסיכום המלא של הפרק" if he else "Read the full episode summary"} &rarr;</a>'
            f'<p class="sh"><button type="button" id="cp" data-u="{e(url)}">{"העתקת קישור" if he else "Copy link"}</button></p>'
            f'<p class="ft">{"המקטע נבחר אוטומטית ולא נבדק. הציטוט מתומלל אוטומטית ועלול להכיל שגיאות. הקול והווידאו שייכים ליוצרי הפודקאסט." if he else "This moment was picked automatically and not checked. The quote is machine transcribed and may contain errors. The audio and video belong to the podcast creators."}</p>'
            '</div><script>document.getElementById("cp").onclick=function(){var b=this,u=b.dataset.u;'
            'if(navigator.share){navigator.share({url:u}).catch(function(){});return}'
            'try{navigator.clipboard.writeText(u).then(function(){b.textContent="\\u2713"})}catch(e){prompt("",u)}}</script></body></html>')
    return head + body


_MIRROR = str.maketrans("()[]{}<>", ")(][}{><")


def _visual(s, base_dir="R"):
    """Logical text -> the order PIL must draw left to right. Right-to-left paragraphs only: Hebrew runs are reversed, Latin and number runs
    stay as they are, and the runs are laid out right to left. No library, so it behaves the same on every host."""
    if base_dir != "R":
        return s
    def cls(c):
        if "\u0590" <= c <= "\u05ff":
            return "R"
        return "L" if c.isalnum() else "N"
    cl = [cls(c) for c in s]
    for i, c in enumerate(cl):                              # neutrals take the direction around them when both sides agree, else the paragraph's (R);
        if c == "N":                                        # a separator inside a number (3,000 / 1.5 / 48-) stays with the number
            j = i - 1
            while j >= 0 and cl[j] == "N":
                j -= 1
            k = i + 1
            while k < len(cl) and cl[k] == "N":
                k += 1
            a, b = (cl[j] if j >= 0 else "R"), (cl[k] if k < len(cl) else "R")
            digits = j >= 0 and k < len(cl) and s[j].isdigit() and s[k].isdigit() and s[i] in ",.:/"
            cl[i] = "L" if (a == b == "L" and (digits or s[i] == " " and False)) else ("L" if a == b == "L" and s[i] != " " else ("R" if a != b or a == "R" else "L"))
    runs, cur, d = [], "", None
    for ch, c in zip(s, cl):
        if c != d and cur:
            runs.append((d, cur))
            cur = ""
        d = c
        cur += ch
    if cur:
        runs.append((d, cur))
    return "".join((r[::-1].translate(_MIRROR) if dd == "R" else r) for dd, r in reversed(runs))


_FONT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "fonts", "Heebo.ttf")


def _font(size, weight=b"Bold"):
    from PIL import ImageFont
    f = ImageFont.truetype(_FONT, size)
    try:
        f.set_variation_by_name(weight)
    except Exception:
        pass
    return f


def card_png(a, n, lang="he"):
    """1200x630 share image for one moment (headline, quote, show). -> PNG bytes or None"""
    import io
    from PIL import Image, ImageDraw
    gems = a.get("gems") or []
    if not (0 <= n < len(gems)):
        return None
    g = gems[n]
    he = lang == "he"
    nd = va.vidsum_render.nodash
    title = nd(g["t"] if he and g.get("t") else (g.get("te") or g.get("t")))
    quote = nd(g.get("ex") or "")
    show = nd(a.get("channel") or "")
    from PIL import features
    raqm = features.check("raqm")                           # Pillow wheels on Linux ship libraqm, which does the bidi itself; without it we reorder ourselves
    get_display = (lambda s, **k: s) if raqm else _visual
    kw = {"direction": "rtl", "language": "he"} if (raqm and he) else {}

    W, H = 1200, 630
    im = Image.new("RGB", (W, H), "#faf8f3")
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 18, H], fill="#6d3fc9")
    pad, right = 70, W - 70
    maxw = W - 2 * pad

    def wrap(text, font, limit, lines_max):
        words, lines, cur = text.split(), [], ""
        for w in words:
            t = (cur + " " + w).strip()
            if d.textlength(t, font=font) <= limit:
                cur = t
            else:
                lines.append(cur)
                cur = w
        if cur:
            lines.append(cur)
        if len(lines) > lines_max:
            lines = lines[:lines_max]
            lines[-1] = lines[-1].rstrip(" ,.;:") + "..."
        return lines

    def put(lines, font, y, fill, gap, inset=0):
        for ln in lines:
            vis = get_display(ln, base_dir="R" if he else "L")
            if he:
                d.text((right - inset, y), vis, font=font, fill=fill, anchor="ra", **kw)
            else:
                d.text((pad + inset, y), vis, font=font, fill=fill)
            y += gap
        return y

    d.text((right if he else pad, 46), "Pawed", font=_font(34, b"ExtraBold"), fill="#6d3fc9", anchor="ra" if he else "la")
    sent = nd((g.get("sum") if he else (g.get("sum_en") or g.get("sum"))) or "")
    tf, sf, qf = _font(56, b"ExtraBold"), _font(38, b"SemiBold"), _font(28, b"Regular")
    y = put(wrap(title, tf, maxw, 2), tf, 112, "#1c1b19", 68)
    y += 14
    if sent:
        y = put(wrap(sent, sf, maxw, 3), sf, y, "#3d3a35", 52) + 14
    qlines = wrap(quote, qf, maxw - 40, 2 if sent else 5)
    d.rectangle([(right - 6) if he else pad, y, right if he else pad + 6, y + 38 * len(qlines)], fill="#6d3fc9")
    put(qlines, qf, y + 2, "#6b665d" if sent else "#3d3a35", 38, inset=28)
    foot = _font(28, b"Medium")
    d.text((right if he else pad, H - 52), get_display(show, base_dir="R" if he else "L") + "  |  pawed.io", font=foot, fill="#6b665d",
           anchor="rs" if he else "ls", **kw)
    out = io.BytesIO()
    im.save(out, "PNG", optimize=True)
    return out.getvalue()


REEL_PICKS = {"lMOwnQlTESg": [4, 2, 1, 7], "sMFYaxScRDw": [2, 5, 7, 1], "RbsFuJXfKpA": [0, 3, 2, 6], "pFbSv6-816Y": [0, 4, 5, 7], "SBy6Hrv1Z7M": [0, 3, 5, 8]}                   # hand-chosen reels (by video id), in play order; others use the model rank


def reel_picks(a, n=4):
    """Indices for a reel -> (list name, [i]): the unit-cut reels when they exist (best ranks, played in episode order), else the gems."""
    rl = a.get("reels") or []
    if rl:
        top, order = [], sorted(range(len(rl)), key=lambda i: -rl[i].get("rk", 0))
        for i in order:
            if all(rl[i]["pe"] <= rl[j]["ps"] or rl[i]["ps"] >= rl[j]["pe"] for j in top):
                top.append(i)
            if len(top) >= n:
                break
        return "reels", sorted(top, key=lambda i: rl[i]["ps"])
    gems = a.get("gems") or []
    fixed = [i for i in REEL_PICKS.get(a.get("vid") or "", []) if 0 <= i < len(gems)]
    if fixed:
        return "gems", fixed[:n]
    order = sorted(range(len(gems)), key=lambda i: (-gems[i].get("rk", 0), -(gems[i]["ce"] - gems[i]["cs"])))
    with_sum = [i for i in order if gems[i].get("sum")]
    return "gems", (with_sum if len(with_sum) >= n else order)[:n]


def reel_html(a, lang="he", n=4, embed=False):
    """Public reel page: the best moments of one episode played back to back from the original YouTube video (embedded, nothing hosted)."""
    import html as H
    import urllib.parse
    yt = rvid(a)
    src, picks = reel_picks(a, n)
    if not yt or not picks:
        return None
    e = H.escape
    nd = va.vidsum_render.nodash
    he = lang == "he"
    gems = a.get("reels") if src == "reels" else (a.get("gems") or [])
    clips = []
    for i in picks:
        g = gems[i]
        clips.append({"s": g.get("ps", g["cs"]), "e": g.get("pe", g["ce"] + 2),
                      "t": nd(g["t"] if he and g.get("t") else (g.get("te") or g.get("t"))),
                      "x": nd((g.get("sum") if he else (g.get("sum_en") or g.get("sum"))) or "")})
    art = "/vidsum/article/" + urllib.parse.quote(a["slug"])
    show, ep = nd(a.get("channel") or ""), nd(a.get("title") or "")
    intro = None                                                  # an AI-narrated opening line (our own work), bundled per episode when it exists
    try:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "reel_intro", rvid(a))
        if he and os.path.exists(base + ".mp3") and os.path.exists(base + ".txt"):
            with open(base + ".txt", encoding="utf-8") as f:
                intro = {"a": f"/reel/audio/{rvid(a)}.mp3", "t": f.read().strip(), "l": "הקדמה בקריינות מחשב"}
    except Exception:
        intro = None
    L = {"play": "השמעת הרגעים" if he else "Play the highlights", "next": "הבא" if he else "Next", "of": "מתוך" if he else "of",
         "full": "לפרק המלא ביוטיוב" if he else "Watch the full episode on YouTube", "sum": "הסיכום המלא" if he else "Read the full summary",
         "share": "העתקת קישור" if he else "Copy link", "done": "זה היה הטעימה. הפרק המלא:" if he else "That was the taste. The full episode:",
         "note": "הרגעים נבחרו אוטומטית ולא נבדקו. הווידאו מושמע מיוטיוב ושייך ליוצרי הפודקאסט." if he else "Moments were picked automatically and not checked. The video plays from YouTube and belongs to the podcast creators."}
    css = ("<style>:root{--ink:#1c1b19;--muted:#6b665d;--bg:#faf8f3;--card:#fff;--line:#e4dfd3;--ac:#6d3fc9}"
           "@media(prefers-color-scheme:dark){:root{--ink:#ece9e1;--muted:#a39d92;--bg:#171614;--card:#1f1e1b;--line:#35332e;--ac:#a98bf0}}"
           "*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:17px/1.55 system-ui,-apple-system,sans-serif}"
           ".w{max-width:720px;margin:0 auto;padding:20px 16px 48px}.k{font-size:13px;color:var(--muted);margin:0 0 12px}.k a{color:var(--ac);font-weight:700;text-decoration:none}"
           "h1{font-size:24px;line-height:1.3;margin:0 0 4px}.src{color:var(--muted);font-size:15px;margin:0 0 14px}"
           ".stage{position:relative;padding-top:56.25%;background:#000;border-radius:12px;overflow:hidden}.stage>div,.stage iframe,#cover{position:absolute;inset:0;width:100%;height:100%}"
           "#cover{display:flex;align-items:center;justify-content:center;background:#000 center/cover no-repeat;cursor:pointer;border:0;padding:0}"
           "#cover span{background:var(--ac);color:#fff;font-weight:700;font-size:20px;padding:14px 28px;border-radius:999px;box-shadow:0 4px 18px rgba(0,0,0,.4)}"
           ".bar{display:flex;gap:6px;margin:12px 0}.bar i{flex:1;height:5px;border-radius:3px;background:var(--line);transition:background .2s}.bar i.on{background:var(--ac)}.bar i.dn{background:#8d7bd6}"
           ".cap{min-height:96px;margin:6px 0 4px}.cap b{display:block;font-size:20px;line-height:1.35}.cap p{margin:6px 0 0;font-size:17px}"
           ".ctl{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:8px 0 22px;font-size:14px;color:var(--muted)}"
           "button.b{font:inherit;font-size:15px;background:var(--ac);color:#fff;border:0;border-radius:999px;padding:9px 20px;cursor:pointer}button.g{background:none;color:var(--ac);border:1px solid var(--ac)}"
           "ol{list-style:none;margin:0 0 22px;padding:0}ol li{padding:11px 14px;margin:0 0 8px;background:var(--card);border:1px solid var(--line);border-radius:10px;cursor:pointer}"
           "ol li.on{border-color:var(--ac)}ol li small{display:block;color:var(--muted);font-size:14px;margin-top:2px}"
           "#end{display:none;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px 18px;margin:0 0 20px}#end a.b{display:inline-block;text-decoration:none;margin:8px 8px 0 0}"
           ".ft{font-size:13px;color:var(--muted)}</style>")
    if embed:                                                      # inside an article: no page chrome, light palette, reports its height to the parent
        css = css.replace("@media(prefers-color-scheme:dark){:root{--ink:#ece9e1;--muted:#a39d92;--bg:#171614;--card:#1f1e1b;--line:#35332e;--ac:#a98bf0}}", "")
        css = css.replace("</style>", "body{background:transparent}.w{padding:0 0 8px;max-width:none}.k,h1,.src,.ft{display:none}.cap{min-height:70px}</style>")
    import json as _j
    data = _j.dumps({"vid": rvid(a), "intro": intro, "clips": clips, "of": L["of"], "next": L["next"]}, ensure_ascii=False).replace("</", "<\\/")
    items = "".join(f'<li data-i="{k}"><b>{e(c["t"])}</b><small>{e(_fmt(int(c["s"])))}</small></li>' for k, c in enumerate(clips))
    page = (f'<!doctype html><html lang="{"he" if he else "en"}" dir="{"rtl" if he else "ltr"}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex">'
            f'<title>{e(ep)} | Pawed</title><meta property="og:title" content="{e(ep)}"><meta property="og:description" content="{e((clips[0]["x"] or clips[0]["t"])[:180])}">'
            f'<meta property="og:image" content="https://pawed.io/moment/{urllib.parse.quote(a["slug"])}/0.png"><meta name="twitter:card" content="summary_large_image">'
            f'{css}</head><body><div class="w"><p class="k"><a href="/">Pawed</a> &middot; {e(show)}</p><h1>{e(ep)}</h1><p class="src">{e(show)}</p>'
            f'<div class="stage"><div id="pl"></div><button id="cover" type="button" style="background-image:url(https://i.ytimg.com/vi/{e(rvid(a))}/hqdefault.jpg)"><span>&#9654; {e(L["play"])}</span></button></div>'
            f'<div class="bar" id="bar">{"".join("<i></i>" for _ in clips)}</div>'
            '<div class="cap" id="cap" dir="auto"></div>'
            f'<div class="ctl"><span id="pos"></span><button class="b g" id="nx" type="button">{e(L["next"])} &rsaquo;</button><button class="b g" id="cp" type="button">{e(L["share"])}</button></div>'
            f'<ol id="ls">{items}</ol>'
            f'<div id="end"><b>{e(L["done"])}</b><br><a class="b" href="https://www.youtube.com/watch?v={e(rvid(a))}" target="_blank" rel="noopener">{e(L["full"])}</a>'
            f'<a class="b g" href="{e(art)}">{e(L["sum"])}</a></div><p class="ft">{e(L["note"])}</p></div>'
            f'<script>var R={data};'
            '(function(){var P,k=0,ready=0,want=0,au=null,inIntro=0,$=function(i){return document.getElementById(i)};'
            'function show(i){k=i;var c=R.clips[i];$("cap").innerHTML="<b></b><p></p>";$("cap").firstChild.textContent=c.t;$("cap").lastChild.textContent=c.x;'
            'var b=$("bar").children;for(var j=0;j<b.length;j++)b[j].className=j<i?"dn":(j==i?"on":"");'
            'var l=$("ls").children;for(j=0;j<l.length;j++)l[j].className=j==i?"on":"";$("pos").textContent=(i+1)+" "+R.of+" "+R.clips.length}'
            'function go(i){if(i>=R.clips.length){$("end").style.display="block";var b=$("bar").children;for(var j=0;j<b.length;j++)b[j].className="dn";return}'
            'show(i);var c=R.clips[i];if(ready)P.loadVideoById({videoId:R.vid,startSeconds:c.s,endSeconds:c.e});else want=1}'
            'function boot(auto){window._auto=auto;var s=document.createElement("script");s.src="https://www.youtube.com/iframe_api";document.head.appendChild(s)}'
            'window.onYouTubeIframeAPIReady=function(){var c=R.clips[k];P=new YT.Player("pl",{host:"https://www.youtube-nocookie.com",videoId:R.vid,'
            'playerVars:{start:c.s,end:c.e,autoplay:window._auto?1:0,rel:0,playsinline:1,modestbranding:1},events:{onReady:function(){ready=1;if(want&&!inIntro){want=0;go(k)}},'
            'onStateChange:function(e){if(e.data===0)go(k+1)}}})};'
            'function endIntro(){if(!inIntro)return;inIntro=0;if(au){try{au.pause()}catch(e){}}$("cap").className="cap";go(0)}'
            'function startIntro(){inIntro=1;show(0);$("cap").innerHTML="<b></b><p></p><small></small>";$("cap").firstChild.textContent=R.intro.l;$("cap").children[1].textContent=R.intro.t;'
            'au=new Audio(R.intro.a);au.onended=endIntro;au.onerror=endIntro;var pr=au.play();if(pr&&pr.catch)pr.catch(endIntro)}'
            '$("cover").onclick=function(){$("cover").style.display="none";if(R.intro){boot(0);startIntro()}else{show(0);boot(1)}};'
            '$("nx").onclick=function(){if(inIntro){endIntro();return}go(k+1)};'
            '$("ls").onclick=function(e){var t=e.target;while(t&&t.tagName!=="LI")t=t.parentNode;if(!t)return;$("end").style.display="none";'
            'if(inIntro){inIntro=0;if(au){try{au.pause()}catch(x){}}}'
            'if(!ready&&!document.querySelector("#pl iframe")&&$("cover").style.display!=="none"){$("cover").style.display="none";k=+t.dataset.i;show(k);boot(1);return}go(+t.dataset.i)};'
            '$("cp").onclick=function(){var u=location.href.split("#")[0];if(navigator.share){navigator.share({url:u}).catch(function(){});return}'
            'try{navigator.clipboard.writeText(u).then(function(){$("cp").textContent="\\u2713"})}catch(e){prompt("",u)}};'
            'show(0);'
            + ('function H(){parent.postMessage({pawedReelH:document.querySelector(".w").offsetHeight+8},"*")}addEventListener("load",H);addEventListener("resize",H);'
               'new MutationObserver(H).observe(document.body,{subtree:true,childList:true,attributes:true});'
               'addEventListener("message",function(m){var d=m.data;if(d&&typeof d.pawedReelGo==="number"){var l=$("ls").children[d.pawedReelGo];if(l)l.click()}});' if embed else '')
            + '})();</script></body></html>')
    return page


_MOM = {"t": 0.0, "rows": []}


def moments_feed(limit=150):
    """Homepage 'Moments' row: one card per episode that has reels (its first picked clip, played in episode order), newest first.
    Cached 60 s. The page keeps only the slugs the viewer may see (it intersects with the news feed)."""
    if time.time() - _MOM["t"] < 60 and _MOM["rows"]:
        return _MOM["rows"]
    nd = va.vidsum_render.nodash
    rows = []
    for a in va._article_index():
        if not rmedia(a):
            continue
        src, picks = reel_picks(a, 4)
        if src != "reels" or not picks:
            continue
        g = a["reels"][picks[0]]
        rows.append({"slug": a["slug"], "sid": va.pawed_bm.short_id(a["slug"]), "vid": rvid(a), **({"au": rmedia(a)["au"], "img": rmedia(a)["img"]} if not rvid(a) else {}), "s": g.get("ps", g["cs"]), "e": g.get("pe", g["ce"] + 2), "n": len(picks),
                     "t": nd(g.get("t") or ""), "te": nd(g.get("te") or g.get("t") or ""), "x": nd(g.get("sum") or ""), "xe": nd(g.get("sum_en") or g.get("sum") or ""),
                     "clips": [{"s": a["reels"][i].get("ps", a["reels"][i]["cs"]), "e": a["reels"][i].get("pe", a["reels"][i]["ce"] + 2),
                                "t": nd(a["reels"][i].get("t") or ""), "te": nd(a["reels"][i].get("te") or a["reels"][i].get("t") or "")} for i in picks]})
        if len(rows) >= limit:
            break
    _MOM["t"], _MOM["rows"] = time.time(), rows
    return rows


def article_player_html(a, lang="he", r=0, platform=""):
    """-> (html block, moments list) for an article page: the reels deck (an iframe of /reel/<slug>?embed=1) plus the clip list the render uses for per-section chips."""
    import html as H
    import urllib.parse
    if not rmedia(a):
        return "", None
    src, picks = reel_picks(a, 4)
    if src != "reels" or not picks:
        return "", None
    he = lang == "he"
    nd = va.vidsum_render.nodash
    ms = [{"s": a["reels"][i].get("ps", a["reels"][i]["cs"]), "t": nd(a["reels"][i].get("t") if he and a["reels"][i].get("t") else (a["reels"][i].get("te") or a["reels"][i].get("t") or ""))} for i in picks]
    q = urllib.parse.quote(a["slug"])
    u = f"/reel/{q}?embed=1&lang={urllib.parse.quote(lang)}&r={max(0, int(r))}&b=" + urllib.parse.quote("https://pawed.io/reel/" + q, safe="")
    head = "רגעים מהפרק" if he else "Moments from this episode"
    import vidsum_deck
    ch = nd(a.get("channel") or "")
    rdata = json.dumps({"slug": a["slug"], "sid": va.pawed_bm.short_id(a["slug"]), "vid": rvid(a), "au": rmedia(a).get("au", ""), "img": rmedia(a).get("img", ""), "lang": lang, "channel": ch, "pf": va.vidsum_render.platform_links(a, a.get("kind") == "rss"), "platform": platform, "cc": __import__("vidsum_deck").src_cc(va.audio_lang(a, None), va._origin_cc(a, None) if va.audio_lang(a, None) == "en" else ""), "title": nd((a.get("title") if he else ((a.get("en") or {}).get("title") or a.get("title"))) or ""),
                        "clips": [{"s": a["reels"][i].get("ps", a["reels"][i]["cs"]), "e": a["reels"][i].get("pe", a["reels"][i]["ce"] + 2), "t": ms[k]["t"]} for k, i in enumerate(picks)]},
                       ensure_ascii=False).replace("</", "<\\/")
    auto = '<script>(function(){var m=location.search.match(/[?&]r=(\\d+)/)||location.pathname.match(/^\\/r\\/[0-9a-z]{8}\\/(\\d+)/);if(m&&window.pawedOpenReel)setTimeout(function(){window.pawedOpenReel(Math.max(0,(+m[1]||1)-1),undefined,/[?&]only=1(&|$)/.test(location.search))},400)})();</script>'
    blk = (f'<script>window.PAWED_R={rdata};</script><script src="/vidsum/reelviewer.js?v=14"></script>' + auto) + (f'<section id="pawed-moments" style="margin:0 0 26px"><h4 style="margin:0 0 8px;font-size:14px;color:#6d3fc9">{H.escape(head)}</h4>'
           f'<iframe id="pawed-mo-f" src="{H.escape(u)}" title="{H.escape(head)}" allow="autoplay; encrypted-media; fullscreen" '
           'style="width:100%;height:420px;border:0;display:block"></iframe>'
           '<script>(function(){var f=document.getElementById("pawed-mo-f");addEventListener("message",function(m){if(m.source!==f.contentWindow||!m.data)return;'
           'if(m.data.pawedReelH)f.style.height=m.data.pawedReelH+"px";'
           'if(typeof m.data.pawedReelOpen==="number"&&window.pawedOpenReel)window.pawedOpenReel(m.data.pawedReelOpen,m.data.at)});'
           'document.addEventListener("click",function(e){var c=e.target.closest&&e.target.closest(".mchip");if(!c)return;e.preventDefault();'
           'if(window.pawedOpenReel)window.pawedOpenReel(+c.dataset.i)})})();</script></section>')
    return blk, ms
