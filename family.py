"""Family-only dishes: the ids in hidden_dishes.json are visible only to admins and to the addresses in the
FAMILY_EMAILS env var (comma separated, set in Render). Everyone else gets them stripped from the dish data,
and a 404 for their pages and images."""
import json, os, posixpath, re, urllib.parse

ROOT = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(ROOT, "site")
with open(os.path.join(ROOT, "hidden_dishes.json"), encoding="utf-8") as fh:
    HIDDEN = set(json.load(fh))

_TOKEN = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\])*`|//[^\n]*|/\*.*?\*/|[{}]', re.S)
_ID = re.compile(r'\{\s*"?id"?\s*:\s*"(\d+)"')
_AFTER = re.compile(r'\s*,')


def strip_recipes(src):
    """Cut every {id:"<hidden>", ...} object (and its trailing comma) out of a data*.js file."""
    stack, cuts = [], []
    for m in _TOKEN.finditer(src):
        t = m.group()
        if t == "{":
            stack.append(m.start())
        elif t == "}" and stack:
            start = stack.pop()
            found = _ID.match(src, start)
            if found and found.group(1) in HIDDEN:
                comma = _AFTER.match(src, m.end())
                cuts.append((start, comma.end() if comma else m.end()))
    for start, end in sorted(cuts, reverse=True):
        src = src[:start] + src[end:]
    return src


def _links():
    with open(os.path.join(SITE, "dishlinks.js"), encoding="utf-8") as fh:
        return json.loads(fh.read().split("DISH_PAGE = ", 1)[1].strip().rstrip(";"))


def _is_family(user):
    if not user:
        return False
    allowed = {a.strip().lower() for a in os.environ.get("FAMILY_EMAILS", "").split(",") if a.strip()}
    return bool(user.get("admin")) or (user.get("email") or "").lower() in allowed


def _send(handler, code, body, ctype):
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def gate(handler, path, current_user):
    """True when the request has been answered here; False to let the normal file serving continue."""
    handler._family_only = False
    p = posixpath.normpath(urllib.parse.unquote(path))
    data = re.fullmatch(r"/(data\d*(?:-en)?\.js|dishlinks\.js)", p)
    image = re.match(r"/images/(\d+)(?!\d)", p)
    page = p.startswith("/dish/") and p[1:] in {urllib.parse.unquote(v) for k, v in _links().items() if k in HIDDEN}
    if not (data or page or (image and image.group(1) in HIDDEN)):
        return False
    if _is_family(current_user(handler)):
        handler._family_only = True            # never let a shared cache keep a family-only response
        return False
    if not data:
        _send(handler, 404, b"Not found", "text/plain; charset=utf-8")
        return True
    name = data.group(1)
    if name == "dishlinks.js":
        kept = {k: v for k, v in _links().items() if k not in HIDDEN}
        src = "const DISH_PAGE = " + json.dumps(kept) + ";\n"
    else:
        try:
            with open(os.path.join(SITE, name), encoding="utf-8") as fh:
                src = strip_recipes(fh.read())
        except OSError:
            return False
    _send(handler, 200, src.encode("utf-8"), "text/javascript; charset=utf-8")
    return True
