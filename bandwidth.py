"""Outbound bytes per day, by host and route group, so a Render bandwidth warning can be traced to what served it. Aggregates only, in DATA_DIR/bandwidth.json.
Route group = first path segment plus the file extension when there is one ("/videos .mp4", "/api", "/vidsum"), split into bot / human by user agent."""
import json, os, threading, time

import multiuser

PATH = os.path.join(multiuser.DATA_DIR, "bandwidth.json")
LOCK = threading.Lock()
KEEP_DAYS = 45
_D, _dirty, _last = {}, False, 0.0


def _load():
    global _D
    try:
        with open(PATH, encoding="utf-8") as f:
            _D = json.load(f)
    except (OSError, ValueError):
        _D = {}


_load()


def group(host, path):
    p = (path or "/").split("?")[0]
    parts = [x for x in p.split("/") if x]
    first = "/" + parts[0] if parts else "/"
    ext = os.path.splitext(p)[1].lower()
    return (host or "?") + " " + first + (" " + ext if ext and len(ext) <= 6 else "")


def add(host, path, nbytes, bot=False):
    global _dirty
    if nbytes <= 0:
        return
    day = time.strftime("%Y-%m-%d", time.gmtime())
    k = ("bot " if bot else "") + group(host, path)
    with LOCK:
        d = _D.setdefault(day, {}).setdefault(k, [0, 0])
        d[0] += nbytes
        d[1] += 1
        _dirty = True
    _flush()


def _flush(force=False):
    global _dirty, _last
    if not _dirty or (not force and time.time() - _last < 60):
        return
    with LOCK:
        for d in sorted(_D)[:-KEEP_DAYS]:
            _D.pop(d, None)
        tmp = PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(_D, f, ensure_ascii=False)
            os.replace(tmp, PATH)
        except OSError:
            return
        _dirty, _last = False, time.time()


def report(days=31):
    """-> {"days": {day: total MB}, "routes": [{route, mb, requests}] summed over the period, biggest first, "total_mb"}"""
    _flush(True)
    ds = sorted(_D)[-days:]
    tot, per = {}, {}
    with LOCK:
        for d in ds:
            tot[d] = round(sum(v[0] for v in _D[d].values()) / 1e6, 1)
            for k, v in _D[d].items():
                a = per.setdefault(k, [0, 0])
                a[0] += v[0]
                a[1] += v[1]
    rows = sorted(({"route": k, "mb": round(v[0] / 1e6, 1), "requests": v[1]} for k, v in per.items()), key=lambda r: -r["mb"])
    return {"ok": True, "since": ds[0] if ds else None, "total_mb": round(sum(tot.values()), 1), "days": tot, "routes": rows[:40]}
