"""Validation pass on a freshly written article (added 2026-12-02 after the text-quality audit).

Free, deterministic fixes: dashes in prose, timestamps that run backwards, stray Arabic letters inside Hebrew words.
Then one small LunaRoute call that sees the article (plus transcript lines for any number the transcript does not contain) and returns minimal exact-text
replacements: numbers that lost their qualifier or contradict the transcript, a headline that claims what the body denies, a key point that disagrees with the body,
a headline over 100 characters. Never raises: a failure leaves the article as written. Every finding is appended to vidsum_validation.jsonl.
"""
import json
import os
import re
import time

import multiuser
import vidsum_articles as va

LOG_PATH = os.path.join(multiuser.DATA_DIR, "vidsum_validation.jsonl")
MAX_TITLE = 100
_ARABIC = re.compile(r"[؀-ۿ]")


def clean_text(s):
    """no em/en dashes or double hyphens in prose (ranges between digits keep a plain hyphen)"""
    if not isinstance(s, str) or not s:
        return s
    s = re.sub(r"(?<=\d)\s*[–—]\s*(?=\d)", "-", s)
    s = re.sub(r"\s*(?:[–—]|--)\s*", ", ", s)
    return s


def _ts(t):
    try:
        parts = [int(x) for x in str(t).split(":")]
    except ValueError:
        return None
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def fix_timestamps(blocks):
    """a block whose timestamp is earlier than one already seen loses it (the text stays); -> number cleared"""
    top, n = -1, 0
    for b in blocks:
        s = _ts(b.get("ts")) if b.get("ts") else None
        if s is None:
            continue
        if s < top:
            b["ts"] = ""
            n += 1
        else:
            top = s
    return n


def _numbers(text):
    out = set()
    for m in re.finditer(r"\d[\d,.]*\d|\d", text or ""):
        out.add(m.group(0).replace(",", ""))
    return out


def unsupported_numbers(art, transcript):
    """numbers worth checking (a % or $ nearby, a decimal, or 3+ digits) that the transcript does not contain as digits. Spelled-out numbers cannot be matched, so
    this is a hint for the LLM pass, not a verdict."""
    have = _numbers(transcript)
    texts = [art.get("title") or "", art.get("standfirst") or ""] + list(art.get("key_points") or []) + [b.get("text") or "" for b in art.get("blocks") or []] + \
            [i for b in art.get("blocks") or [] if b.get("type") == "list" for i in b.get("items") or []]
    found = []
    for t in texts:
        for m in re.finditer(r"[$₪€]?\d[\d,.]*\d%?|[$₪€]?\d%?", t):
            raw = m.group(0)
            num = re.sub(r"[^\d.]", "", raw)
            if not num or num in have or num.rstrip("0").rstrip(".") in have:
                continue
            ctx = t[max(0, m.start() - 70): m.end() + 70]
            worth = ("%" in raw or any(c in raw for c in "$₪€") or "." in num or len(num) >= 3)
            if worth and not any(f[0] == raw and f[1] == ctx for f in found):
                found.append((raw, ctx))
    return found[:6]


def _words(s):
    return set(re.findall(r"[\w']{3,}", (s or "").lower()))


def _evidence(transcript, ctx):
    lines = [l for l in (transcript or "").split("\n") if l.strip()]
    cw = _words(ctx)
    scored = sorted(lines, key=lambda l: -len(cw & _words(l)))[:2]
    return [l[:500] for l in scored]


def _all_fields(art):
    """(label, getter text) for every editable string"""
    yield "title", art.get("title") or ""
    yield "standfirst", art.get("standfirst") or ""
    yield "lead", art.get("lead") or ""
    for i, k in enumerate(art.get("key_points") or []):
        yield f"key_points[{i}]", k
    for i, b in enumerate(art.get("blocks") or []):
        if b.get("type") == "list":
            for j, it in enumerate(b.get("items") or []):
                yield f"blocks[{i}].items[{j}]", it
        else:
            yield f"blocks[{i}].text", b.get("text") or ""


def _apply(art, old, new):
    """replace one exact substring in the first field that has it; -> True if applied"""
    if not isinstance(old, str) or not isinstance(new, str) or len(old) < 4 or old == new:
        return False
    done = False
    for label, txt in list(_all_fields(art)):
        if old in txt:
            fixed = txt.replace(old, new)
            m = re.fullmatch(r"(\w+)(?:\[(\d+)\])?(?:\.(\w+)(?:\[(\d+)\])?)?", label)
            name, i, sub, j = m.group(1), m.group(2), m.group(3), m.group(4)
            if name in ("title", "standfirst", "lead"):
                art[name] = fixed
            elif name == "key_points":
                art["key_points"][int(i)] = fixed
            elif sub == "text":
                art["blocks"][int(i)]["text"] = fixed
            else:
                art["blocks"][int(i)]["items"][int(j)] = fixed
            done = True
    return done


def _gemini_check(prompt):
    """One small JSON call to Gemini Flash (a different model than the DeepSeek writer). Own request, not va._gemini: that one holds the global
    lock and the long pacing gap meant for big audio requests, which would stall podcast transcription."""
    import urllib.request
    key = (va.secret("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("no gemini key")
    body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "response_mime_type": "application/json", "maxOutputTokens": 4000}}
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{va.GEMINI_MODEL}:generateContent?key={key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        res = json.loads(r.read().decode())
    um = res.get("usageMetadata") or {}
    va._tok_log(va.GEMINI_MODEL, um.get("promptTokenCount", 0), um.get("candidatesTokenCount", 0))
    data = json.loads(res["candidates"][0]["content"]["parts"][0]["text"])
    return data if isinstance(data, dict) else {"issues": [], "replacements": []}


def _check(prompt, rec):
    """Gemini Flash first; LunaRoute (same family as the writer, weaker as a check) only when Gemini is unavailable."""
    try:
        rec["checker"] = "gemini"
        return _gemini_check(prompt)
    except Exception as e:
        rec["checker"] = "luna"
        rec["gemini_error"] = str(e)[:120]
        return va._luna(prompt, 8000)[0]



def validate_article(art, transcript, vid=""):
    """-> the article, repaired in place where it is safe. Never raises."""
    rec = {"t": time.strftime("%Y-%m-%d %H:%M:%S"), "vid": vid, "title": (art.get("title") or "")[:80]}
    try:
        n_dash = 0
        for name in ("title", "standfirst", "lead"):
            v = art.get(name)
            if isinstance(v, str):
                c = clean_text(v)
                n_dash += c != v
                art[name] = c
        art["key_points"] = [clean_text(k) for k in art.get("key_points") or []]
        for b in art.get("blocks") or []:
            if b.get("type") == "list":
                b["items"] = [clean_text(i) for i in b.get("items") or []]
            elif isinstance(b.get("text"), str):
                c = clean_text(b["text"])
                n_dash += c != b["text"]
                b["text"] = c
        rec["dash_fields"] = int(n_dash)
        rec["ts_cleared"] = fix_timestamps(art.get("blocks") or [])
        arabic = [txt[:60] for _l, txt in _all_fields(art) if _ARABIC.search(txt)]
        rec["arabic_letters"] = len(arabic)
        flagged = unsupported_numbers(art, transcript)
        rec["unsupported_numbers"] = [f[0] for f in flagged]
        long_title = len(art.get("title") or "") > MAX_TITLE
        rec["long_title"] = long_title
        doc = {"title": art.get("title"), "standfirst": art.get("standfirst"), "key_points": art.get("key_points"),
               "blocks": [b.get("text") if b.get("type") != "list" else b.get("items") for b in art.get("blocks") or []]}
        ev = [{"number": raw, "article_context": ctx, "transcript_lines": _evidence(transcript, ctx)} for raw, ctx in flagged]
        prompt = (
            "You are the fact and consistency checker of a news site. Below is a freshly written article (JSON) and, for numbers the transcript might not contain, the closest transcript lines.\n"
            "Find ONLY these problems:\n"
            "1. A number, percentage or amount that contradicts the transcript lines given, or lost the qualifier it had there (forecast vs actual, per year vs per week, a condition such as 'with guardrails off').\n"
            "2. The title or standfirst claims something the body denies or never says (for example 'returns to power' when the body says it is the first time).\n"
            "3. A key point that disagrees with the body (different number, different period, different name).\n"
            f"4. {'The title is longer than %d characters: shorten it keeping its meaning.' % MAX_TITLE if long_title else 'Title length is fine.'}\n"
            f"5. {'A Hebrew word contains Arabic letters: replace the word with the correct Hebrew or Latin spelling.' if arabic else 'No stray scripts.'}\n"
            "Rules: change as little as possible; never add facts that are not in the article or the transcript lines; if a number has no support in the lines but is plausible, leave it. "
            "No dashes (em, en, double hyphen) in any new text. Write each replacement in the same language as the text it replaces.\n"
            "Return JSON only: {\"issues\":[\"short description\"],\"replacements\":[{\"old\":\"EXACT substring of the article (at least 4 characters)\",\"new\":\"replacement\"}]}. "
            "Use empty lists when nothing is wrong. For a long title, old is the whole title.\n\n"
            "ARTICLE:\n" + json.dumps(doc, ensure_ascii=False)[:24000] + "\n\nNUMBERS TO CHECK:\n" + (json.dumps(ev, ensure_ascii=False) if ev else "none"))
        res = _check(prompt, rec)
        applied = 0
        for r in (res.get("replacements") or [])[:10]:
            if isinstance(r, dict) and _apply(art, r.get("old"), clean_text(r.get("new"))):
                applied += 1
        rec["issues"] = [str(i)[:200] for i in (res.get("issues") or [])][:8]
        rec["applied"] = applied
    except Exception as e:
        rec["error"] = str(e)[:200]
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return art
