"""Creator pages: the person page and the admin list. Admin only, never indexed."""
import html
import json
import urllib.parse

import pawed_i18n
import pawed_people as pp
import pawed_people_i18n as pi
import vidsum_articles as va

_e = html.escape
_TOPIC_EN = dict(zip(va.TOPICS, ["Politics", "Technology", "Economy", "Sport", "Culture", "Health", "True crime", "History", "Comedy"]))
_EXTRA = """body.ltr{direction:ltr;text-align:left}
.head{display:flex;gap:18px;flex-wrap:wrap;align-items:center}.face{width:84px;height:84px;border-radius:50%;object-fit:cover;background:var(--chip);color:var(--chiptext);display:flex;align-items:center;justify-content:center;font-size:1.5rem;font-weight:700}
.thumb{width:32px;height:32px;border-radius:50%;object-fit:cover;vertical-align:middle}.grow{flex:1;min-width:220px}.muted{color:var(--muted);font-size:.85rem;margin:4px 0}.muted a,.card a{color:var(--accent)}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px}.card{border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:0 0 10px}
.chip{display:inline-block;border:1px solid var(--line);border-radius:20px;padding:2px 12px;margin:0 0 6px;font-size:.85rem;background:none;color:inherit;font-family:inherit}
button.chip{cursor:pointer}button.chip[aria-pressed=true]{background:var(--chip);color:var(--chiptext)}button.chip:disabled{opacity:.5;cursor:default}
table{border-collapse:collapse;width:100%;font-size:.9rem}td,th{border-bottom:1px solid var(--line);padding:6px 8px;text-align:start}
:root{--ink:#1c1b19;--muted:#6f6a61;--line:#e8dcae;--bg:#fdf6dd;--accent:#2c5f7c;--chip:#f3e8bd;--chiptext:#204a62;color-scheme:light}
.pull{margin:0 0 12px;padding:12px 16px;background:#e9ddf3;border-inline-start:5px solid #5b2a86;color:#5b2a86}
.pull q{display:block;quotes:none;font-family:Georgia,"Frank Ruhl Libre","David Libre",serif;font-style:italic;font-size:1.25rem;line-height:1.35;font-weight:700}
.pull cite{display:block;margin-top:8px;font-size:.8rem}.pull a{color:#1d4ed8}.pull .from{display:block;margin-top:6px;font-size:.9rem;font-weight:700;color:#12295a}.pull small{color:var(--muted)}
.ep{display:flex;min-height:150px;margin:0 0 12px;border-radius:10px;overflow:hidden;background:#12295a;color:#fff;text-decoration:none}
.ep[hidden]{display:none}body.ltr .ep{flex-direction:row-reverse}.ep .txt{flex:1;min-width:0;padding:14px 18px}
.ep img,.ep .noimg{width:32%;object-fit:cover;background:linear-gradient(135deg,#102844,#147b9b)}
.ep b{display:block;font-size:1.15rem;line-height:1.35}.ep span{display:block;color:#dfe6f5;font-size:.92rem;margin:6px 0}.ep small{color:#b9c4dc}
@media(max-width:560px){.ep,body.ltr .ep{flex-direction:column-reverse}.ep img,.ep .noimg{width:100%;aspect-ratio:16/9}}"""
_FILTER_JS = """<script>document.querySelectorAll('[data-f]').forEach(function(b){b.onclick=function(){var f=b.getAttribute('data-f');
document.querySelectorAll('[data-f]').forEach(function(x){x.setAttribute('aria-pressed',x===b)});
document.querySelectorAll('[data-role]').forEach(function(c){c.hidden=f!=='all'&&c.getAttribute('data-role')!==f})}})</script>"""


def _doc(title, body, lang):
    d = ('dir="rtl" lang="he"', "") if lang == "he" else ('dir="ltr" lang="%s"' % lang, ' class="ltr"')
    return ('<!doctype html><html %s><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex,nofollow"><title>%s | Pawed</title><style>%s\n%s</style></head><body%s><div class="wrap">%s</div></body></html>'
            % (d[0], _e(title), va.CSS % {"a": va.ACCENT}, _EXTRA, d[1], body))


def _play(m, second):
    """YouTube episodes play from the second; podcasts open the article."""
    if m.get("kind") != "rss":
        return "https://www.youtube.com/watch?v=%s&t=%ds" % (urllib.parse.quote(m["vid"]), second)
    return "/vidsum/article/" + urllib.parse.quote(m["slug"])


def _section(title, inner):
    return "<section><h2>%s</h2>%s</section>" % (_e(title), inner) if inner else ""


def _pull(q, lang, item):
    """A highlighted statement, boxed as in the article, with the episode and its release date."""
    he = lang == "he"
    text = next((q["text_" + x] for x in (lang, "en", "he") if q.get("text_" + x)), "")
    speaker = next((q["speaker_" + x] for x in (lang, "en", "he") if q.get("speaker_" + x)), "")
    second = pp.seconds(q.get("ts"))
    play = ' <a href="%s">▶ %s</a>' % (_e(_play(q, second or 0)), _e(q["ts"])) if second is not None else ""
    title = (q.get("title") if he else ((item.get("tr") or {}).get(lang) or [""])[0] or q.get("title_en")) or q.get("title") or ""
    return ('<blockquote class="pull"><q dir="auto">%s</q><cite dir="auto">%s%s</cite><a class="from" dir="auto" href="/vidsum/article/%s%s">%s</a><small>%s</small></blockquote>'
            % (_e(text), _e(speaker), play, urllib.parse.quote(q["slug"]), "" if he else "?lang=" + lang, _e(title), _e(q.get("date") or "")))


MAX_APPS, MAX_WITH, MAX_ROWS = 100, 30, 500      # a name in thousands of episodes must still open


def flag(item):
    """The flag of the show's country, as on the site's cards."""
    cc = item.get("afc") or va._LANG_COUNTRY.get(item.get("lang") or "", "")
    return "".join(chr(127397 + ord(x)) for x in cc.upper()) if len(cc) == 2 else ""


def _creator_flag(p, cards):
    seen = [f for f in (flag(cards.get(a.get("vid")) or {}) for a in p["apps"] if a["role"] == "creator") if f]
    return max(seen, key=seen.count) + " " if seen else ""


_PLATFORMS = {"youtube": "YouTube", "spotify": "Spotify", "apple": "Apple", "rss": "Podcast"}


def _card(a, item, lang, t):
    """One appearance, laid out like the article cards on the site."""
    tr = (item.get("tr") or {}).get(lang) or ["", ""]
    vid = a.get("vid") or ""
    src = item.get("image") or ("https://i.ytimg.com/vi/%s/mqdefault.jpg" % vid if item.get("kind") != "rss" and len(vid) == 11 else "")
    pic = '<img src="%s" alt="" loading="lazy">' % _e(src) if src.startswith("https://") else '<div class="noimg"></div>'
    he = lang == "he"
    line = a.get("line_he" if he else "line_en") or ""
    if not he and lang != "en" and line:                          # the two fixed lines have our words; a summary has the article's
        fixed = {pi.T["en"]["took"]: t["took"], pi.T["en"]["named"]: t["named"]}
        line = fixed.get(line) or (tr[1] if a["role"] == "creator" else "") or line
    title = a["title"] if he else tr[0] or a.get("title_en") or a["title"]
    meta = " · ".join(x for x in (t[a["role"]], flag(item), a.get("show"), a.get("date"),
                                  next((_PLATFORMS[k] for k in _PLATFORMS if k in (item.get("pf") or {})), "")) if x)
    return ('<a class="ep" data-role="%s" href="/vidsum/article/%s%s"><div class="txt"><b dir="auto">%s</b>%s<small>%s</small></div>%s</a>'
            % (a["role"], urllib.parse.quote(a["slug"]), "" if he else "?lang=" + lang, _e(title), '<span dir="auto">%s</span>' % _e(line) if line else "", _e(meta), pic))


def _post(api, payload, label, working):
    js = "this.disabled=true;this.textContent=%s;fetch('%s',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(%s)})" % (
        json.dumps(working), api, json.dumps(payload))
    return '<p><button class="chip" onclick="%s">%s</button></p>' % (_e(js), _e(label))


def render_building():
    return _doc("Creator pages", "<p>The pages are building. They are ready a few minutes after a restart; reload then.</p>", "en")


def render_person(p, quotes, reels, lang, slug="", cards=None, face=None, native=None, native_name=""):
    t, native = pi.T[lang], native or lang
    english = p.get("en") or p.get("he") or ""
    name = native_name or (p.get("he") if lang == "he" else "") or english
    both = _e(name) + (' <small dir="ltr">%s</small>' % _e(p["en"]) if p.get("en") and p["en"] != name else "")
    roles = [a["role"] for a in p["apps"]]
    counts = " · ".join("%s %d" % (t[r], roles.count(r)) for r in pp.ROLES if r in roles)
    topics = {}
    for a in p["apps"]:
        for x in a.get("topics") or []:
            topics[x] = topics.get(x, 0) + 1
    topics = [pi.topic(x, _TOPIC_EN.get(x, x), lang) for x in sorted(topics, key=lambda x: -topics[x])[:5]]
    talks = any(r != "mentioned" for r in roles)
    shows = list(dict.fromkeys(a["show"] for a in p["apps"] if a["role"] == "creator"))
    bio = " · ".join(x for x in ((t["creator"] + ": " + ", ".join(shows)) if shows else "", (t["mostly" if talks else "comes"] + " " + ", ".join(topics[:2])) if topics else "") if x)
    found = face or {}
    src, by = (p["image"], p.get("image_credit")) if p.get("image", "").startswith("https://upload.wikimedia.org/") else (found.get("image", ""), found.get("credit"))
    if src.startswith("https://"):
        face = '<img class="face" src="%s" alt="%s">' % (_e(src), _e(name))
        credit = ('<p class="muted">%s: %s, Wikimedia Commons</p>' % (t["photo"], _e(by)) if by else
                  '<p class="muted">%s: %s</p>' % (t["image"], _e(found.get("caption") or "")))
    else:
        face = '<div class="face" aria-hidden="true">%s</div>' % _e("".join(w[0] for w in name.split()[:2]))
        credit = ""
    pairs = list(found.get("links") or [])
    have = {u.rstrip("/").casefold() for _, u in pairs}
    pairs += [({"x": "X", "linkedin": "LinkedIn", "web": "Web"}.get(k, k), u) for k, u in (p.get("links") or {}).items() if u.rstrip("/").casefold() not in have]
    links = " ".join('<a href="%s" rel="noopener nofollow" target="_blank">%s</a>' % (_e(u), _e(k)) for k, u in pairs if u.startswith(("https://", "http://")))
    if links:
        links = '<p class="muted">%s</p>' % links.replace("</a> <a", "</a> · <a")
    if found.get("email"):                                       # these pages are admin only
        links += '<p class="muted">Owner email (admin): %s</p>' % _e(found["email"])
    switch = ('<a class="chip" href="?lang=en">English</a>' if lang != "en" else
              '<a class="chip" href="/person/%s">%s</a>' % (urllib.parse.quote(slug or p.get("slug") or ""), _e(pawed_i18n.NATIVE[native])) if native != "en" else "")
    out = ['<p style="text-align:end">%s</p>' % switch if switch else "",
           '<div class="head">%s<div class="grow"><h1>%s</h1>%s<p class="muted">%s</p><p class="muted">%s</p></div></div>%s'
           '<p><button class="chip" disabled>%s</button> <button class="chip" disabled>%s</button></p>'
           % (face, both, '<p class="muted">%s <small>(%s)</small></p>' % (_e(bio), t["auto"]) if bio else "", _e(counts), links, credit, t["share"], t["claim"])]
    out.append(_section(t["moments"], '<div class="grid">%s</div>' % "".join(
        '<div class="card"><a href="%s">▶ %s</a><p class="muted">%s</p></div>'
        % (_e(_play(r, r["start"])), _e(r["title_he"] if lang == "he" else r["title_en"]), _e(r["show"])) for r in reels) if reels else ""))
    by_slug = {a["slug"]: (cards or {}).get(a.get("vid")) or {} for a in p["apps"]}
    out.append(_section(t["words"], "".join(_pull(q, lang, by_slug.get(q.get("slug")) or {}) for q in quotes)))
    out.append(_section(t["about" if talks else "comes"], "".join('<span class="chip">%s</span> ' % _e(x) for x in topics)))
    chips = '<p><button class="chip" data-f="all" aria-pressed="true">%s %d</button> %s</p>' % (t["all"], len(roles), " ".join(
        '<button class="chip" data-f="%s" aria-pressed="false">%s %d</button>' % (r, t[r], roles.count(r)) for r in pp.ROLES if r in roles))
    out.append(_section(t["apps"], chips + "".join(_card(a, (cards or {}).get(a.get("vid")) or {}, lang, t) for a in p["apps"][:MAX_APPS])))
    out.append(_section(t["with"], "".join(
        '<a class="chip" href="/person/%s%s" dir="auto">%s · %d %s</a> ' % (urllib.parse.quote(s), "?lang=en" if lang == "en" and native != "en" else "", _e(p["with_names"].get(s, {}).get("en") or s), n, t["eps"])
        for s, n in sorted(p["with"].items(), key=lambda kv: -kv[1])[:MAX_WITH])))
    return _doc(name, "".join(out) + _FILTER_JS, lang)


def _thumb(src):
    return '<img class="thumb" src="%s" alt="" loading="lazy"> ' % _e(src) if src.startswith("https://") else ""


def _table(values):
    return "<section><table>%s</table></section>" % "".join("<tr><th>%s</th><td>%s</td></tr>" % (_e(k.replace("_", " ")), _e(str(v))) for k, v in values.items())


def render_list(people, q="", backfill=None, cards=None, faces=None):
    want, faces = q.casefold(), faces or {}
    coverage = ('<p class="muted">%d of %d creators have an image, %d a link</p>'
                % (sum(bool(f["image"]) for f in faces.values()), len(faces), sum(bool(f["links"]) for f in faces.values()))) if faces else ""
    people = {s: p for s, p in people.items() if not want or want in (p["en"] or "").casefold() or want in (p["he"] or "").casefold()}
    rows = "".join('<tr><td><a href="/person/%s">%s%s%s</a></td><td>%s</td><td>%d</td></tr>'
                   % (urllib.parse.quote(s), _thumb((faces.get(s) or {}).get("image") or p.get("image") or ""), _creator_flag(p, cards or {}), _e(p["en"] or p["he"]), _e(", ".join(sorted({a["role"] for a in p["apps"]}))), len(p["apps"]))
                   for s, p in sorted(people.items(), key=lambda kv: (-sum(a["role"] != "mentioned" for a in kv[1]["apps"]), -len(kv[1]["apps"])))[:MAX_ROWS])
    stats = "<h2>All episodes</h2>" + _table(backfill) if backfill else ""
    search = '<form method="get"><input name="q" value="%s" placeholder="Name"> <button class="chip">Search</button></form>' % _e(q)
    body = ('<h1>Creator pages</h1>' + coverage + '%s'
            '%s<section><table><tr><th>Person</th><th>Roles</th><th>Episodes</th></tr>%s</table></section>') % (stats, search, rows)
    return _doc("Creator pages", body, "en")
