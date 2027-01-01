"""Creator pages (pilot): who appears in each episode, what they said, and the person records the pages are built from.

Design: docs/superpowers/specs/2027-01-01-creators-profiles-design.md
"""
import json
import re

import vidsum_articles as va

ROLES = ("creator", "guest", "mentioned")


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
            "For each: en = full name in usual English spelling; he = the name in Hebrew, empty if unknown; role = \"creator\" (a regular host or owner of the show), "
            "\"guest\" (interviewed or a main speaker, not a regular) or \"mentioned\"; sure = true only when the text makes the identity and role clear; "
            "line_en / line_he = one sentence on what this person said (creator, guest) or what was said about them (mentioned); "
            "context_en / context_he = a short neutral noun phrase for the topic they came up in (for example \"the election\"); "
            "sensitive = true if the sentence about them involves any accusation, insult, rumour or allegation, otherwise false.\n"
            "Named individuals only, never shows, companies or roles. At most 30, the most important first. Never invent. "
            "Output ONLY one valid JSON object, no markdown, never use the ASCII double-quote character inside a string value. Shape: "
            '{"people":[{"en":"","he":"","role":"","sure":true,"line_en":"","line_he":"","context_en":"","context_he":"","sensitive":false}]}\n\nEPISODE:\n'
            + json.dumps(src, ensure_ascii=False))


def parse_mentions(res):
    people = res.get("people") if isinstance(res, dict) else None
    out = []
    for p in people[:30] if isinstance(people, list) else []:
        if not isinstance(p, dict) or not (_s(p.get("en")) or _s(p.get("he"))):
            continue
        role = "creator" if p.get("role") in ("creator", "host") else p.get("role")
        out.append({"en": _s(p.get("en"), 80), "he": _s(p.get("he"), 80), "role": role if role in ROLES else "mentioned", "sure": p.get("sure") is True,
                    "line_en": _s(p.get("line_en")), "line_he": _s(p.get("line_he")), "context_en": _s(p.get("context_en"), 80),
                    "context_he": _s(p.get("context_he"), 80), "sensitive": p.get("sensitive") is not False})
    return out


def shown_line(m, lang):
    """A mentioned person's sentence is shown only when the model cleared it; otherwise a neutral one."""
    if m.get("role") != "mentioned" or m.get("sensitive") is False:
        return m.get("line_" + lang) or ""
    ctx = m.get("context_" + lang) or ""
    if lang == "he":
        return "נידון בהקשר של " + ctx if ctx else "הוזכר בפרק"
    return "Discussed in the context of " + ctx if ctx else "Mentioned in this episode"


def extract_mentions(article, description="", feed_author=""):
    with va.tok_ctx("people", article.get("vid")):
        res = va._luna(_prompt(article, description, feed_author), max_tokens=12000)[0]
    return parse_mentions(res)
