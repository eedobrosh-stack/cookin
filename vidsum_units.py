"""Word-timed 'units' of an episode, built from YouTube json3 captions (word start offsets + '>>' speaker-change marks).

A unit is a run of words with no speaker change and no real pause inside it, so a reel clip cut on unit edges starts at the first word of a
sentence-sized thought and ends after its last word. Built on the Mac (YouTube serves captions to it), uploaded to the server, used by
vidsum_gems.reels().   CLI:  python3 vidsum_units.py VIDEO_ID [VIDEO_ID ...]   (fetch + build + upload to pawed.io)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

PAUSE = 0.55          # seconds of silence (beyond the word's own length) that ends a unit
MAX_WORDS = 34        # a unit never runs longer than this; cut at its biggest gap


def _dur(w):
    return 0.22 + 0.055 * len(w)                       # rough spoken length of a word, seconds


def words_from_json3(d):
    """-> [(start_sec, word)] in time order, rolling-caption duplicates removed; '>>' kept as its own word."""
    out = []
    for ev in d.get("events", []):
        base = ev.get("tStartMs", 0)
        for sg in ev.get("segs") or []:
            t = (sg.get("utf8") or "").strip()
            if not t:
                continue
            out.append((round((base + (sg.get("tOffsetMs") or 0)) / 1000.0, 2), t))
    out.sort(key=lambda x: x[0])
    ded = []
    for t, w in out:                                   # the caption roll repeats a line: same word at (nearly) the same time
        if any(abs(t - pt) < 0.25 and w == pw for pt, pw in ded[-6:]):
            continue
        ded.append((t, w))
    flat = []
    for t, w in ded:                                   # '>>' may be glued to a word
        parts = re.split(r"(>>)", w)
        for p in parts:
            p = p.strip()
            if p:
                flat.append((t, p))
    return flat


def build_units(words):
    """-> [{i, s, e, t, turn}]  s/e in seconds, t the text, turn = a speaker change comes right before this unit."""
    units, cur, turn = [], [], False

    def flush(nxt_start=None):
        nonlocal cur, turn
        if not cur:
            return
        s = cur[0][0]
        e = cur[-1][0] + _dur(cur[-1][1])
        if nxt_start is not None:
            e = min(e, nxt_start)
        units.append({"s": round(s, 2), "e": round(e, 2), "t": " ".join(w for _, w in cur), "turn": turn})
        cur, turn = [], False

    for k, (t, w) in enumerate(words):
        if w == ">>":
            flush(t)
            turn = True
            continue
        if cur:
            pt, pw = cur[-1]
            gap = t - (pt + _dur(pw))
            if gap >= PAUSE:
                flush(t)
            elif len(cur) >= MAX_WORDS:
                gaps = [(cur[j + 1][0] - (cur[j][0] + _dur(cur[j][1])), j) for j in range(8, len(cur) - 8)] or [(0, len(cur) // 2)]
                j = max(gaps)[1]
                keep, cur = cur[:j + 1], cur[j + 1:]
                carry = cur
                cur = keep
                flush(carry[0][0])
                cur = carry
        cur.append((t, w))
    flush()
    for i, u in enumerate(units):
        u["i"] = i
    return units


LAST_ERR = ""


def fetch_json3(vid, outdir, proxy=None):
    """Download the caption track (json3) of a video with yt-dlp; None when there is none or YouTube refused. `proxy` (http://user:pass@host:port) is for the
    server, whose data-centre address YouTube blocks; the Mac needs none. The reason for a failure is left in LAST_ERR."""
    global LAST_ERR
    LAST_ERR = ""
    exe = ["yt-dlp"] if shutil.which("yt-dlp") else [sys.executable, "-m", "yt_dlp"]
    cmd = exe + ["-q", "--no-warnings", "--skip-download", "--write-subs", "--write-auto-subs", "--sub-langs", "iw,he,en", "--sub-format", "json3",
                 "--extractor-args", "youtube:player_client=android", "-o", os.path.join(outdir, "%(id)s")]
    if proxy:
        cmd += ["--proxy", proxy]
    try:
        p = subprocess.run(cmd + ["https://www.youtube.com/watch?v=" + vid], check=False, capture_output=True, text=True, timeout=120)
        LAST_ERR = (p.stderr or "").strip()[-300:].replace(proxy or "\0", "<proxy>")
    except subprocess.TimeoutExpired:
        LAST_ERR = "yt-dlp timed out"
        return None
    for fn in sorted(os.listdir(outdir)):
        if fn.startswith(vid + ".") and fn.endswith(".json3"):
            with open(os.path.join(outdir, fn), encoding="utf-8") as f:
                return json.load(f)
    return None


def main(vids):
    import urllib.request
    tok = subprocess.check_output(["security", "find-generic-password", "-s", "cookin-admin-token", "-w"]).decode().strip()
    for vid in vids:
        with tempfile.TemporaryDirectory() as td:
            d = fetch_json3(vid, td)
        if not d:
            print(vid, "no captions")
            continue
        us = build_units(words_from_json3(d))
        body = json.dumps({"vid": vid, "units": us}, ensure_ascii=False).encode()
        req = urllib.request.Request("https://pawed.io/api/vidsum/admin/units", data=body, method="POST",
                                     headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            print(vid, len(us), "units", r.read().decode()[:120])


if __name__ == "__main__":
    main(sys.argv[1:])
