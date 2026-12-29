"""Podcast transcription on the server: Gemini listens to the episode audio (no Mac needed).

A podcast episode waiting for a transcript (job status needs_transcript, kind rss) is downloaded from its public RSS enclosure, sent to
Gemini (Files API) and the timed text goes to the article writer exactly like the Mac's Whisper output would. The Mac stays as the
fallback for what this path skips or cannot do: episodes over MAX_MIN, the daily cap, any Gemini error.
"""
import os, re, tempfile, threading, time

import multiuser
import stt_test as st
import vidsum_articles as va

MAX_MIN = va.SERVER_PODCAST_MAX_MIN                                        # episodes longer than this stay with the Mac (Gemini audio proved unreliable on long files)
REPEAT_MAX = 0.10                                                          # more of a window than this repeating earlier windows = Gemini re-told an old stretch
WINDOW_MIN = 30                                                            # one Gemini answer covers ~30 minutes of speech; longer episodes are done in windows
DAILY_MINUTES = int(os.environ.get("VIDSUM_PODCAST_MIN_PER_DAY", "600"))   # audio minutes sent to Gemini per day (about 10 hours)
_ONE = threading.Semaphore(1)


GROQ_DAILY_MIN = int(os.environ.get("GROQ_MAX_MIN_PER_DAY", "24000"))      # spend guard for server mode: audio minutes per day (400 h, about $16 at Groq's price)
GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"
DEEPINFRA_URL = "https://api.deepinfra.com/v1/openai/audio/transcriptions"
DEEPINFRA_MODEL = "openai/whisper-large-v3-turbo"
GROQ_CHUNK_S = 1200                                                        # ffmpeg cuts the audio into 20-minute 16 kHz mono mp3 pieces (~5 MB, far under Groq's 25 MB file limit)
GROQ_MAX_MB = 400


def _today_minutes(field="gemini_stt"):
    today = time.strftime("%Y-%m-%d")
    return sum((j.get("duration") or 2400) / 60 for j in va._load_jobs().values() if (j.get(field) or "").startswith(today))


def hebrew_share(s):
    letters = [c for c in (s or "") if c.isalpha()]
    return sum(1 for c in letters if "֐" <= c <= "׿") / len(letters) if letters else 0


def episode_language(job):
    """what the episode is spoken in: the title/description say it better than the feed's language tag (which can be wrong)"""
    he = hebrew_share((job.get("title") or "") + " " + (job.get("description") or "")[:400])
    return "Hebrew" if he > 0.3 else ("English" if job.get("language") in ("en", "other") or he < 0.05 else "Hebrew")


def _prompt(lang, a=None, b=None):
    part = (f" Transcribe ONLY the part from {_fmt(a)} to {_fmt(b)} of the recording (elapsed time from the very start of the file; start exactly "
            f"at {_fmt(a)}, stop at {_fmt(b)}, and keep the original elapsed times in the timestamps)." if a is not None else "")
    return (f"Transcribe this {lang} podcast episode word for word, in {lang}, with nothing summarised and nothing left out.{part} Start a new line "
            "every ~30 seconds with the elapsed time in the form [m:ss] (or [h:mm:ss] after an hour), then the speech of that stretch. "
            "No speaker names, no comments, no music or sound notes.")


def _normalise(text):
    """Gemini's '[00:24] ...' lines -> the '[m:ss] ...' blocks the article writer expects; blocks with no speech are dropped"""
    out = []
    for sec, t in st._blocks(text):
        t = re.sub(r"\[[^\]]{0,40}\]", " ", t).strip()                    # [מוזיקה] / [music] markers
        if len(t) >= 20:
            out.append(f"[{_fmt(sec)}] {t}")
    return "\n".join(out)


def _fmt(sec):
    h, r = divmod(int(sec), 3600)
    return f"{h}:{r // 60:02d}:{r % 60:02d}" if h else f"{r // 60}:{r % 60:02d}"


DEBUG_PARTS = []                                                           # (from, to, verdict, text) of every window answer of the last transcribe() call, for stt-compare


def _shingles(text, n=6):
    w = re.findall(r"[\w']+", re.sub(r"\[[^\]]{0,12}\]", " ", text or ""))
    return {" ".join(w[i:i + n]) for i in range(max(0, len(w) - n + 1))}


def _repeat_share(piece, prior):
    """share of this window's 6-word runs that already appear in the windows accepted before it (a real conversation barely repeats
    itself; a Gemini answer that re-tells an earlier stretch does)"""
    mine = _shingles(piece)
    if not mine or not prior:
        return 0.0
    old = set()
    for x in prior:
        old |= _shingles(x)
    return len(mine & old) / len(mine)


def _check_window(piece, lang, a, b, prior=None):
    """content check of one window's answer -> None if it looks like the right stretch, else the reason. Gemini can answer STOP with
    text from the wrong part of the file (or invented text), so the finish reason alone is not proof."""
    if a is None:
        return None
    blocks = st._blocks(piece)
    if not blocks:
        return "no timestamped blocks"
    if lang == "Hebrew" and hebrew_share(piece) < 0.5:
        return "not Hebrew"
    inside = sum(1 for sec, _t in blocks if a - 60 <= sec <= b + 60)
    if inside < 0.8 * len(blocks):
        return f"timestamps outside the window ({inside}/{len(blocks)} inside)"
    if blocks[-1][0] < a + 0.6 * (b - a):
        return f"speech ends at {_fmt(blocks[-1][0])}, well before {_fmt(b)}"
    rep = _repeat_share(piece, prior)
    if rep > REPEAT_MAX:
        return f"{int(rep * 100)}% of it repeats text already transcribed"
    return None


def _window(info, key, lang, a, b, dur, depth=0, retried=False, prior=None):
    prior = [] if prior is None else prior                                 # pieces accepted so far, in order (filled by the call that accepts them)
    """one window of the episode -> list of normalised pieces. A window that stops early (output limit, malformed or empty answer), returns too
    little speech or fails the content check is asked once more, then split in half and both halves are done separately."""
    if a is None and dur:
        a, b = 0, dur
    text, um, fin = st._with_retry(st._generate, info, key, _prompt(lang, a, b))
    va._tok_log(multiuser.GEMINI_MODEL, um.get("promptTokenCount", 0), (um.get("candidatesTokenCount") or 0) + (um.get("thoughtsTokenCount") or 0))
    piece = _normalise(text)
    span_min = ((b - a) / 60) if a is not None else (dur / 60)
    bad = None
    if fin not in ("STOP", None):
        bad = f"stopped early ({fin})"
    elif len(piece) < max(300, int(200 * span_min)) or len(piece.splitlines()) < 2:                  # real speech runs ~500-900 characters a minute
        bad = "too little speech"
    else:
        bad = _check_window(piece, lang, a, b, prior)
    DEBUG_PARTS.append((a, b, bad or "ok", piece or text))
    if not bad:
        prior.append(piece)
        return [piece]
    where = f"{_fmt(a or 0)}-{_fmt(b or dur)}"
    if not retried:
        va.log(f"vidsum podcast stt: window {where} {bad}, retrying")
        return _window(info, key, lang, a, b, dur, depth, True, prior)
    if a is not None and (b - a) > 600 and depth < 3:
        mid = (a + b) // 2
        va.log(f"vidsum podcast stt: window {where} {bad} again, splitting")
        return (_window(info, key, lang, a, mid, dur, depth + 1, False, prior)
                + _window(info, key, lang, mid, b, dur, depth + 1, False, prior))
    raise RuntimeError(f"Gemini window {where}: {bad}")


def transcribe(vid, job):
    """-> dict for relay_transcript. Raises on any failure (the caller leaves the job to the Mac)."""
    key = (multiuser.secret("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY missing")
    lang = episode_language(job)
    tmp = tempfile.mkdtemp(prefix="pstt_")
    path = os.path.join(tmp, "a.mp3")
    try:
        _size, mime = st._download(job["audio"], path)
        info = st._with_retry(st._upload, path, mime, key)
        dur = int(job.get("duration") or 0)
        windows = [(None, None)] if dur <= (WINDOW_MIN + 10) * 60 else [(a, min(dur, a + WINDOW_MIN * 60)) for a in range(0, dur, WINDOW_MIN * 60)]
        parts = []
        del DEBUG_PARTS[:]
        prior = []
        with va.tok_ctx("podcast-stt", vid, va._job_owner(vid)):
            for a, b in windows:
                parts += _window(info, key, lang, a, b, dur, prior=prior)
        transcript = "\n".join(parts)
        if lang == "Hebrew" and hebrew_share(transcript) < 0.5:
            raise RuntimeError("Gemini transcript is not Hebrew")
        last = st._blocks(transcript)[-1][0] if st._blocks(transcript) else 0
        return {"transcript": transcript, "duration": job.get("duration") or last, "published_at": job.get("published_at"),
                "published": (job.get("published_at") or "")[:10] or None, "title": job.get("title") or "", "channel": job.get("channel") or "",
                "description": (job.get("description") or "")[:3000], "source": "gemini-audio"}
    finally:
        try:
            os.remove(path)
            os.rmdir(tmp)
        except OSError:
            pass


def whisper_provider():
    """Server-mode Whisper host, as picked on the log page -> (name, url, model, key); key is "" when that host's key is missing."""
    if va.stt_host() == "deepinfra":
        return "DeepInfra", DEEPINFRA_URL, DEEPINFRA_MODEL, (multiuser.secret("DEEPINFRA_API_KEY") or "").strip()
    return "Groq", GROQ_URL, GROQ_MODEL, (multiuser.secret("GROQ_API_KEY") or "").strip()


def _groq_post(path, iso, key):
    """One audio piece -> Groq verbose_json (segments with start/end seconds). Waits out rate limits."""
    import json, urllib.error, urllib.request, uuid
    name, url, model, _ = whisper_provider()
    bd = "----pawed" + uuid.uuid4().hex
    fields = [("model", model), ("response_format", "verbose_json"), ("temperature", "0")] + ([("language", iso)] if iso else [])
    body = b""
    for k, v in fields:
        body += f'--{bd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    with open(path, "rb") as f:
        body += f'--{bd}\r\nContent-Disposition: form-data; name="file"; filename="a.mp3"\r\nContent-Type: audio/mpeg\r\n\r\n'.encode() + f.read() + f"\r\n--{bd}--\r\n".encode()
    last = ""
    for attempt in range(6):
        req = urllib.request.Request(url, data=body, headers={"Authorization": "Bearer " + key, "Content-Type": "multipart/form-data; boundary=" + bd,
                                                                   "User-Agent": "pawed-stt/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            last = f"{e.code}: {e.read().decode()[:200]}"
            if e.code in (429, 500, 502, 503) and attempt < 5:
                try:
                    wait = float(e.headers.get("retry-after") or 0)
                except ValueError:
                    wait = 0
                time.sleep(min(120, max(wait, 10 * (attempt + 1))))
                continue
            raise RuntimeError(name.lower() + " " + last)
        except (TimeoutError, urllib.error.URLError, ConnectionError, OSError) as e:
            last = str(e)[:160]
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(name.lower() + " unreachable: " + last)


def groq_transcribe(vid, job):
    """Whisper large-v3-turbo on the server's Whisper host (the model the Mac runs) for an episode of any length -> dict for relay_transcript. Raises on any failure."""
    import glob, subprocess
    name, _, _, key = whisper_provider()
    if not key:
        raise RuntimeError("DEEPINFRA_API_KEY / GROQ_API_KEY missing")
    lang = episode_language(job)
    iso = "he" if lang == "Hebrew" else (job.get("language") if job.get("language") in ("en", "he") else None)       # other languages: Whisper detects it
    if re.fullmatch(r"[a-z]{2,3}", job.get("force_lang") or ""):
        iso = job["force_lang"]                      # admin override (e.g. a Portuguese show whose English intro ad fooled language detection)
        lang = "forced"
    ff = multiuser._ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg missing")
    tmp = tempfile.mkdtemp(prefix="gstt_")
    src = os.path.join(tmp, "src")
    try:
        import urllib.request
        size = 0
        with urllib.request.urlopen(urllib.request.Request(job["audio"], headers={"User-Agent": "Mozilla/5.0 (pawed)"}), timeout=120) as r, open(src, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                size += len(chunk)
                if size > GROQ_MAX_MB * (1 << 20):
                    raise RuntimeError(f"audio larger than {GROQ_MAX_MB} MB")
                f.write(chunk)
        subprocess.run([ff, "-nostdin", "-v", "error", "-i", src, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k", "-f", "segment", "-segment_time", str(GROQ_CHUNK_S),
                        "-reset_timestamps", "1", os.path.join(tmp, "c%03d.mp3")], check=True, capture_output=True, timeout=1500)
        os.remove(src)
        pieces = sorted(glob.glob(os.path.join(tmp, "c*.mp3")))
        if not pieces:
            raise RuntimeError("ffmpeg produced no audio")
        segs, audio_s = [], 0.0
        for k, pth in enumerate(pieces):
            res = _groq_post(pth, iso, key)
            off = k * GROQ_CHUNK_S
            for sg in res.get("segments") or []:
                t = (sg.get("text") or "").strip()
                if not t or (sg.get("no_speech_prob") or 0) > 0.8 and (sg.get("avg_logprob") or 0) < -1.0 or (sg.get("compression_ratio") or 0) > 2.4:
                    continue                                              # silence / a repetition loop, the usual Whisper hallucinations
                if segs and segs[-1][1] == t:
                    continue
                segs.append((off + float(sg.get("start") or 0), t))
            audio_s = max(audio_s, off + float((res.get("segments") or [{}])[-1].get("end") or 0))
        va._tok_log("groq-whisper-seconds", int(audio_s), 0)
        lines, cur, t0 = [], [], None
        for sec, t in segs:
            if cur and sec - t0 >= 30:
                lines.append(f"[{_fmt(t0)}] " + " ".join(cur))
                cur, t0 = [], None
            if t0 is None:
                t0 = sec
            cur.append(t)
        if cur:
            lines.append(f"[{_fmt(t0)}] " + " ".join(cur))
        transcript = "\n".join(l for l in lines if len(l) >= 20)
        if len(transcript) < 200:
            raise RuntimeError(name + " returned too little speech")
        if lang == "Hebrew" and hebrew_share(transcript) < 0.5:
            raise RuntimeError(name + " transcript is not Hebrew")
        return {"transcript": transcript, "duration": job.get("duration") or int(audio_s), "published_at": job.get("published_at"),
                "published": (job.get("published_at") or "")[:10] or None, "title": job.get("title") or "", "channel": job.get("channel") or "",
                "description": (job.get("description") or "")[:3000], "source": "groq-whisper"}
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def _pick(stamp, max_min=None):
    """claim the next waiting podcast episode for the server (newest-added sources first) -> (vid, job) or None"""
    with va.LOCK:
        jobs = va._load_jobs()
        for vid, _row in [(r["vid"], r) for r in va.relay_queue(10 ** 6, for_mac=False) if r.get("kind") == "rss"]:
            j = jobs.get(vid) or {}
            if not j.get("audio"):
                continue
            d = j.get("duration") or 0
            if max_min and d and d > max_min * 60:
                continue
            if time.time() < j.get("gstt_next", 0):
                continue
            j["srv_claim"] = time.time() + 480           # keeps the Mac away for ~12 minutes (relay_queue hides claims younger than 240 s)
            j[stamp] = time.strftime("%Y-%m-%d %H:%M:%S")
            va._save_jobs(jobs)
            return vid, dict(j)
    return None


def once():
    """Take at most one waiting podcast episode, newest-added sources first. Returns True if one was attempted.
    Mode (admin log page): mac = the server stays out; auto = Gemini audio for episodes up to MAX_MIN within the daily budget; server = hosted Whisper (Groq or DeepInfra) for every episode."""
    mode = va.stt_mode()
    if mode == "mac":
        return False
    if mode == "server" and whisper_provider()[3]:
        if _today_minutes("groq_stt") >= GROQ_DAILY_MIN:
            return False
        pick = _pick("groq_stt")
        if not pick:
            return False
        vid, job = pick
        with _ONE:
            try:
                va._event(vid, "fetching", whisper_provider()[0] + " Whisper transcription (server)", job)
                with va.tok_ctx("podcast-stt-groq", vid, va._job_owner(vid)):
                    req = groq_transcribe(vid, job)
                va.relay_transcript({"vid": vid, **req})
            except Exception as e:
                va.log(f"vidsum groq stt {vid} failed, leaving it to the Mac: {va._scrub(str(e))[:200]}")
                va._set_job(vid, srv_claim=0, groq_stt="", gstt_next=time.time() + 1800)
        return True
    if not (multiuser.secret("GEMINI_API_KEY") or "").strip() or _today_minutes() >= DAILY_MINUTES:
        return False
    pick = _pick("gemini_stt", MAX_MIN)
    if not pick:
        return False
    vid, job = pick
    with _ONE:
        try:
            va._event(vid, "fetching", "Gemini audio transcription", job)
            req = transcribe(vid, job)
            va.relay_transcript({"vid": vid, **req})
        except Exception as e:
            va.log(f"vidsum podcast stt {vid} failed, leaving it to the Mac: {va._scrub(str(e))[:200]}")
            va._set_job(vid, srv_claim=0, gemini_stt="", gstt_next=time.time() + 1800)
    return True


def loop():
    time.sleep(120)
    while True:
        busy = False
        try:
            busy = once()
        except Exception as e:
            va.log(f"vidsum podcast stt loop error: {str(e)[:200]}")
        time.sleep((3 if va.stt_mode() == "server" else 15) if busy else 60)
