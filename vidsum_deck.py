"""The Reels deck: the best moments of one episode as a carousel of cards (title + big play button), played back to back from the original
YouTube video, with captions in the viewer's UI language. Served as an iframe document (/reel/<slug>?embed=1) at the top of the article page."""
import html as H
import json
import os
import re
import threading
import time
import urllib.parse

import vidsum_articles as va

rvid = lambda a: va.vidsum_render.reel_vid(a)
import vidsum_gems as vg

_CAP_RUN = set()
_CAP_FAIL = {}                                    # (key, lang) -> when a translation last failed: not retried for 30 min, the original-language captions show meanwhile
_CAP_HOUR = {"h": "", "n": 0}
CAP_HOURLY_CAP = int(os.environ.get("VIDSUM_CAPS_HOURLY_CAP", "80"))


def _lines_for(a, units):
    src, picks = vg.reel_picks(a, 4)
    if src != "reels" or not picks:
        return None
    out = []
    for i in picks:
        ua, ub = a["reels"][i]["u"]
        out.append([{"s": round(units[j]["s"], 2), "e": round(units[j]["e"], 2), "t": units[j]["t"]} for j in range(ua, min(ub, len(units) - 1) + 1)])
    return out


def _cached(a, lang, sig):
    try:
        with open(os.path.join(va.TR_DIR, f"{vg.ukey(a)}.caps.{lang}.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d["clips"] if d.get("sig") == sig else None
    except Exception:
        return None


def reel_caps(a, lang):
    """-> [[{s,e,t}] per clip] with t in `lang`: the caption text itself when the episode already speaks that language, else a cached translation
    (one background model call per episode and language, deduplicated and capped per hour). -> (clips or None, 'ok'|'pending'|'none')."""
    units = vg._load_units(vg.ukey(a))
    if not units:
        return None, "none"
    clips = _lines_for(a, units)
    if not clips:
        return None, "none"
    flat = " ".join(l["t"] for c in clips for l in c)
    heb = va._hebrew_share(flat) > 0.5
    letters = [ch for ch in flat if ch.isalpha()]
    latin = sum(1 for ch in letters if ch.isascii()) / len(letters) if letters else 0
    if (lang == "he" and heb) or (lang == "en" and latin > 0.85):
        return clips, "ok"
    path = os.path.join(va.TR_DIR, f"{vg.ukey(a)}.caps.{lang}.json")
    sig = [c[0]["s"] if c else 0 for c in clips]
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("sig") == sig:
            return d["clips"], "ok"
    except Exception:
        pass
    key = (vg.ukey(a), lang)
    fb = (_cached(a, "en", sig) if lang != "en" else None) or clips        # until the translation exists: English captions, else the episode's own language
    if key in _CAP_RUN:
        return fb, "pending"
    if time.time() - _CAP_FAIL.get(key, 0) < 1800:
        return fb, "orig"
    hr = time.strftime("%Y%m%d%H")
    if _CAP_HOUR["h"] != hr:
        _CAP_HOUR.update(h=hr, n=0)
    if _CAP_HOUR["n"] >= CAP_HOURLY_CAP:
        return fb, "orig"
    _CAP_HOUR["n"] += 1
    _CAP_RUN.add(key)
    threading.Thread(target=_translate, args=(vg.ukey(a), lang, clips, sig, path), daemon=True).start()
    return fb, "pending"


def _translate(vid, lang, clips, sig, path):
    try:
        lines = [l["t"] for c in clips for l in c]
        name = va.LANG_NAMES.get(lang, lang)
        p = (f"Translate these subtitle lines of a podcast excerpt into {name}. They come from automatic speech recognition and may contain word errors: "
             "infer the intended words from context. Keep each line short and natural for on-screen captions, keep the same order, return exactly one output line per input line "
             f"(never merge or split lines). If a line is already in {name}, copy it with obvious errors fixed. Never use the ASCII double-quote character inside a value. "
             'Return ONLY JSON: {"lines": ["...", ...]}\n\nLINES:\n' + "\n".join(f"{k + 1}. {t}" for k, t in enumerate(lines)))
        tr = [str(x) for x in (va._luna(p, 16000)[0].get("lines") or [])]
        if len(tr) != len(lines):
            va.log(f"reel captions: got {len(tr)} lines for {len(lines)}")
            _CAP_FAIL[(vid, lang)] = time.time()
            return
        k, out = 0, []
        for c in clips:
            out.append([{"s": l["s"], "e": l["e"], "t": re.sub(r"^\s*\d+\.\s*", "", tr[k + j])} for j, l in enumerate(c)])
            k += len(c)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"sig": sig, "clips": out}, f, ensure_ascii=False)
    except Exception as e:
        _CAP_FAIL[(vid, lang)] = time.time()
        va.log(f"reel captions failed: {str(e)[:120]}")
    finally:
        _CAP_RUN.discard((vid, lang))


_CSS = """:root{--ink:#1c1b19;--muted:#6b665d;--line:#e4dfd3;--ac:#6d3fc9}
*{box-sizing:border-box}body{margin:0;background:transparent;color:var(--ink);font:16px/1.5 system-ui,-apple-system,Arial,sans-serif}
.w{padding:0 0 6px}
.deck{position:relative}
.track{display:flex;gap:12px;overflow-x:auto;scroll-snap-type:x mandatory;padding:6px 9%;scrollbar-width:none;-webkit-overflow-scrolling:touch}
.track::-webkit-scrollbar{display:none}
.sl{flex:0 0 82%;scroll-snap-align:center;aspect-ratio:16/9;position:relative;border-radius:14px;overflow:hidden;background:#000 center/cover no-repeat;cursor:pointer;
 transform:scale(.9);opacity:.6;transition:transform .25s,opacity .25s}
.sl.on{transform:none;opacity:1}
@keyframes kbz{from{transform:scale(1)}to{transform:scale(1.3) translate(-4%,-3%)}}
.sl.au::before{content:"";position:absolute;inset:0;background:inherit;background-size:cover;background-position:center}.sl.au::after{content:"";position:absolute;top:50%;left:50%;width:min(30%,150px);aspect-ratio:1;transform:translate(-50%,-50%);background:url("data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22%3E%3Cstyle%3E.c%7Bfill:rgba%280%2C0%2C0%2C.38%29%3Bstroke:%23fff%3Bstroke-width:4.5%3Bstroke-linecap:round%3Bstroke-dasharray:240%3Bstroke-dashoffset:240%3Bopacity:0%3Banimation:c 5s ease-in-out infinite%7D.t%7Bfill:rgba%28255%2C255%2C255%2C0%29%3Bstroke:%23fff%3Bstroke-width:4.5%3Bstroke-linejoin:round%3Bstroke-linecap:round%3Bstroke-dasharray:116%3Bstroke-dashoffset:116%3Bopacity:0%3Banimation:t 5s ease-in-out infinite%7D%40keyframes c%7B0%25%7Bopacity:1%3Bstroke-dashoffset:240%7D26%25%7Bopacity:1%3Bstroke-dashoffset:0%7D86%25%7Bopacity:1%3Bstroke-dashoffset:0%7D96%25%2C100%25%7Bopacity:0%3Bstroke-dashoffset:0%7D%7D%40keyframes t%7B0%25%2C22%25%7Bopacity:1%3Bstroke-dashoffset:116%3Bfill:rgba%28255%2C255%2C255%2C0%29%7D42%25%7Bopacity:1%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C0%29%7D56%25%7Bopacity:1%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C.95%29%7D86%25%7Bopacity:1%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C.95%29%7D96%25%2C100%25%7Bopacity:0%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C.95%29%7D%7D%3C/style%3E%3Ccircle class=%22c%22 cx=%2250%22 cy=%2250%22 r=%2238%22 transform=%22rotate%28-90 50 50%29%22/%3E%3Cpath class=%22t%22 d=%22M41 32L70 50L41 68Z%22/%3E%3C/svg%3E") center/contain no-repeat;opacity:0;pointer-events:none}.sl.au.on::after{opacity:1}
.sl::after{content:"";position:absolute;inset:0;background:linear-gradient(transparent 45%,rgba(0,0,0,.78))}
.sl iframe{position:absolute;inset:0;width:100%;height:100%;border:0;pointer-events:none}.sl.pv .pb{display:none}
.sl .tt{position:absolute;z-index:1;inset-inline:14px;bottom:12px;color:#fff;font-weight:800;font-size:clamp(15px,2.6vw,22px);line-height:1.3;text-shadow:0 1px 8px rgba(0,0,0,.6)}
.sl .pb{position:absolute;z-index:1;left:50%;top:50%;width:68px;height:68px;margin:-34px 0 0 -34px;border-radius:50%;background:rgba(109,63,201,.92);display:flex;align-items:center;justify-content:center;
 box-shadow:0 4px 18px rgba(0,0,0,.45)}
.sl .pb::before{content:"";border-style:solid;border-width:13px 0 13px 22px;border-color:transparent transparent transparent #fff;margin-left:5px}
.sl .nm{position:absolute;z-index:1;top:10px;inset-inline-start:12px;background:rgba(0,0,0,.6);color:#fff;font-size:12px;font-weight:700;padding:2px 9px;border-radius:999px}
.pw{position:absolute;z-index:3;visibility:hidden;background:#000;border-radius:14px;overflow:hidden}
.pw.on{visibility:visible}.pw iframe{position:absolute;inset:0;width:100%;height:100%;border:0}
.cc{position:absolute;z-index:4;display:flex;justify-content:center;pointer-events:none;padding:0 6%}
.cc span{background:rgba(0,0,0,.76);color:#fff;font-size:clamp(14px,2.4vw,19px);line-height:1.35;padding:3px 11px;border-radius:6px;text-align:center}
.cc span:empty{display:none}
.nav{position:absolute;z-index:5;top:50%;margin-top:-20px;width:40px;height:40px;border-radius:50%;border:0;background:rgba(255,255,255,.92);color:#222;font-size:22px;cursor:pointer;box-shadow:0 2px 10px rgba(0,0,0,.3)}
.nav.l{left:4px}.nav.r{right:4px}
@media(max-width:600px){.nav{display:none}.track{padding:6px 6%}.sl{flex-basis:88%}.sl .pb{width:56px;height:56px;margin:-28px 0 0 -28px}}
.bar{display:flex;gap:6px;margin:8px 0}.bar i{flex:1;height:5px;border-radius:3px;background:var(--line);transition:background .2s;cursor:pointer}.bar i.on{background:var(--ac)}.bar i.dn{background:#8d7bd6}
.cap{margin:4px 0 2px}.cap b{display:block;font-size:19px;line-height:1.35}
.ctl{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:8px 0 6px;font-size:14px;color:var(--muted)}
button.b{font:inherit;font-size:14px;background:var(--ac);color:#fff;border:0;border-radius:999px;padding:8px 16px;cursor:pointer}button.g{background:none;color:var(--ac);border:1px solid var(--ac)}
#end{display:none;background:#fff;border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:8px 0}#end a.b{display:inline-block;text-decoration:none;margin:8px 8px 0 0}"""

_JS = r"""(function(){
var $=function(i){return document.getElementById(i)},P=null,ready=0,act=R.r0,started=0,caps=null,ccOn=1,sl=[].slice.call(document.querySelectorAll(".sl")),tmr=0,scT=0,lock=0,lastSel=0;
try{ccOn=localStorage.getItem("pawed_cc")!=="0"}catch(e){}
function post(m){try{parent.postMessage(m,"*")}catch(e){}}
function H(){post({pawedReelH:document.querySelector(".w").offsetHeight+8})}
function setBar(){var b=$("bar").children;for(var j=0;j<b.length;j++)b[j].className=j<act?"dn":(j==act?"on":"")}
function mark(){sl.forEach(function(s,j){s.className="sl"+(j==act?" on":"")});setBar();$("cap").firstChild.textContent=R.clips[act].t;$("pos").textContent=(act+1)+" "+R.of+" "+R.clips.length;$("end").style.display="none"}
function center(){var s=sl[act],t=$("track"),a=s.getBoundingClientRect(),b=t.getBoundingClientRect();t.scrollBy({left:a.left+a.width/2-(b.left+b.width/2),behavior:"smooth"})}
function place(){var s=sl[act],d=$("deck").getBoundingClientRect(),r=s.getBoundingClientRect(),w=$("pw");w.style.left=(r.left-d.left)+"px";w.style.top=(r.top-d.top)+"px";w.style.width=r.width+"px";w.style.height=r.height+"px";$("ccw").style.left=w.style.left;$("ccw").style.top=(r.top-d.top+r.height-60)+"px";$("ccw").style.width=r.width+"px"}
function boot(){if(window.YT&&YT.Player){mk();return}var s=document.createElement("script");s.src="https://www.youtube.com/iframe_api";document.head.appendChild(s);window.onYouTubeIframeAPIReady=mk}
function mk(){var c=R.clips[act];P=new YT.Player("pl",{host:"https://www.youtube-nocookie.com",videoId:R.vid,playerVars:{start:Math.floor(c.s),end:Math.ceil(c.e),autoplay:1,rel:0,playsinline:1,modestbranding:1,controls:0,disablekb:1,iv_load_policy:3},
 events:{onReady:function(){ready=1;try{P.unloadModule("captions");P.unloadModule("cc")}catch(e){}if(started)load()},onStateChange:function(e){if(e.data===0)next()}}})}
function load(){var c=R.clips[act];P.loadVideoById({videoId:R.vid,startSeconds:c.s,endSeconds:c.e})}
function show(){place();$("pw").className="pw on"}
function select(i,play){if(i<0||i>=R.clips.length)return;act=i;lastSel=Date.now();mark();post({pawedReelR:i+1});
 if(play){started=1;lock=1;$("pw").className="pw";center();clearTimeout(tmr);tmr=setTimeout(function(){lock=0;show();if(ready)load();else boot()},330)}
 else{$("pw").className="pw";started=0;if(P&&ready){try{P.pauseVideo()}catch(e){}}center()}}
function next(){if(act+1<R.clips.length)select(act+1,1);else{$("end").style.display="block";var b=$("bar").children;for(var j=0;j<b.length;j++)b[j].className="dn";$("pw").className="pw"}}
var PV=null,TOUCH=matchMedia("(hover:none)").matches;
function pvStop(){if(!PV)return;clearTimeout(PV.loop);if(PV.f)PV.f.remove();sl.forEach(function(s){s.classList.remove("pv")});PV=null}
function pvMount(){if(!PV)return;clearTimeout(PV.loop);if(PV.f)PV.f.remove();var c=R.clips[PV.j],f=document.createElement("iframe");PV.f=f;PV.t=null;PV.at=Date.now();
 f.allow="autoplay; encrypted-media";f.setAttribute("aria-hidden","true");f.tabIndex=-1;
 f.src="https://www.youtube-nocookie.com/embed/"+R.vid+"?start="+Math.floor(c.s)+"&end="+Math.ceil(c.e)+"&autoplay=1&mute=1&controls=0&playsinline=1&modestbranding=1&rel=0&disablekb=1&iv_load_policy=3&cc_load_policy=0&enablejsapi=1&origin="+encodeURIComponent(location.origin);
 f.addEventListener("load",function(){function q(){try{["captions","cc"].forEach(function(m){f.contentWindow.postMessage(JSON.stringify({event:"command",func:"unloadModule",args:[m]}),"*")})}catch(e){}}try{f.contentWindow.postMessage(JSON.stringify({event:"listening",id:1,channel:"widget"}),"*")}catch(e){}q();setTimeout(q,1500)});
 sl.forEach(function(s,k){s.classList.toggle("pv",k===PV.j)});sl[PV.j].insertBefore(f,sl[PV.j].firstChild);PV.loop=setTimeout(pvNext,(c.e-c.s+3)*1000)}
function pvNext(){if(!PV)return;PV.j=(PV.j+1)%R.clips.length;select(PV.j,0);pvMount()}
function pvStart(j){if(!R.vid||started||(PV&&PV.j===j))return;pvStop();PV={j:j,f:null,loop:0,t:null,at:0};pvMount()}
function pvPos(j){if(!PV||PV.j!==j)return null;var c=R.clips[j],t=(PV.t!=null&&PV.t>=c.s-0.5)?PV.t:c.s+(Date.now()-PV.at)/1000;return Math.max(c.s,Math.min(t,c.e-1))}
addEventListener("message",function(e){if(!PV||e.origin!=="https://www.youtube-nocookie.com"||!PV.f||e.source!==PV.f.contentWindow)return;var d;try{d=typeof e.data==="string"?JSON.parse(e.data):e.data}catch(x){return}var i=d&&d.info;if(!i)return;
 if(typeof i.currentTime==="number")PV.t=i.currentTime;if(i.playerState===1&&!PV.q){PV.q=1;try{["captions","cc"].forEach(function(m){PV.f.contentWindow.postMessage(JSON.stringify({event:"command",func:"unloadModule",args:[m]}),"*")})}catch(e){}}if(i.playerState===0)pvNext()});
if(!TOUCH){var tm=0;sl.forEach(function(s,j){s.addEventListener("pointerenter",function(){clearTimeout(tm);tm=setTimeout(function(){pvStart(j)},350)})});
 $("deck").addEventListener("pointerleave",function(){clearTimeout(tm);pvStop()})}
function userPlay(j){if(window.parent!==window){var at=pvPos(j);pvStop();post({pawedReelOpen:j,at:at});select(j,0)}else{pvStop();select(j,1)}}
sl.forEach(function(s,j){s.onclick=function(){if(window.parent!==window){userPlay(j);return}if(j!==act||!started)select(j,1);else if(P&&ready){try{P.getPlayerState()===1?P.pauseVideo():P.playVideo()}catch(e){}}}});
$("pw").onclick=function(){if(P&&ready){try{P.getPlayerState()===1?P.pauseVideo():P.playVideo()}catch(e){}}};
[].slice.call($("bar").children).forEach(function(b,j){b.onclick=function(){userPlay(j)}});
$("prv").onclick=function(){select(act-1,started)};$("nxt").onclick=function(){select(act+1,started)};
$("track").addEventListener("scroll",function(){clearTimeout(scT);scT=setTimeout(function(){if(lock||Date.now()-lastSel<1200)return;var t=$("track").getBoundingClientRect(),cx=t.left+t.width/2,best=0,bd=1e9;
 sl.forEach(function(s,j){var r=s.getBoundingClientRect(),d=Math.abs(r.left+r.width/2-cx);if(d<bd){bd=d;best=j}});if(best!==act)select(best,started)},140)},{passive:true});
addEventListener("resize",function(){if(started)place();H()});
setInterval(function(){if(!P||!ready||!started||!caps)return;var t;try{t=P.getCurrentTime()}catch(e){return}var ls=caps[act]||[],tx="";
 for(var k=0;k<ls.length;k++){if(t>=ls[k].s-0.1&&t<ls[k].e+0.25){tx=ls[k].t;break}}$("ccs").textContent=ccOn?tx:""},200);
addEventListener("message",function(m){var d=m.data;if(d&&typeof d.pawedReelGo==="number")select(d.pawedReelGo,1)});

function getCaps(n){fetch(R.caps).then(function(r){return r.json()}).then(function(j){if(j&&j.caps)caps=j.caps;if(j&&j.pending&&n<40)setTimeout(function(){getCaps(n+1)},4000)}).catch(function(){})}getCaps(0);
mark();setTimeout(function(){center();H()},60);addEventListener("load",function(){center();H()});new MutationObserver(H).observe(document.body,{subtree:true,childList:true,attributes:true});
})();"""


def deck_html(a, lang="he", r0=0, base=""):
    """The deck document (iframe content). None when the episode has no YouTube video or no reels."""
    md = va.vidsum_render.reel_media(a)
    yt = rvid(a)
    src, picks = vg.reel_picks(a, 4)
    if not md or src != "reels" or not picks:
        return None
    he = lang == "he"
    nd = va.vidsum_render.nodash
    e = H.escape
    clips = []
    for i in picks:
        g = a["reels"][i]
        clips.append({"s": g.get("ps", g["cs"]), "e": g.get("pe", g["ce"] + 2), "t": nd(g["t"] if he and g.get("t") else (g.get("te") or g.get("t") or ""))})
    r0 = r0 if 0 <= r0 < len(clips) else 0
    L = {"of": "מתוך" if he else "of", "one": "שיתוף הרגע" if he else "Share this moment", "all": "שיתוף כל הרגעים" if he else "Share all moments",
         "done": "זה היה הטעימה. הפרק המלא:" if he else "That was the taste. The full episode:", "full": "לפרק המלא ביוטיוב" if he else "Watch the full episode on YouTube",
         "prev": "הקודם" if he else "Previous", "next": "הבא" if he else "Next"}
    thumb = f"https://i.ytimg.com/vi/{rvid(a)}/maxresdefault.jpg"
    bgi = (f"url({thumb}),url(https://i.ytimg.com/vi/{rvid(a)}/hqdefault.jpg)" if yt else (f"url({e(md['img'])})" if md.get("img") else "linear-gradient(135deg,#3b2a6b,#6d3fc9)"))
    slides = "".join(f'<div class="sl{"" if yt else " au"}" role="button" tabindex="0" aria-label="{e(c["t"])}" style="background-image:{bgi}">'
                     f'<span class="nm">{k + 1}/{len(clips)}</span><span class="tt" dir="auto">{e(c["t"])}</span><span class="pb"></span></div>' for k, c in enumerate(clips))
    data = json.dumps({"vid": rvid(a), "au": md.get("au", ""), "clips": clips, "r0": r0, "of": L["of"], "base": base,
                       "caps": "/api/vidsum/reelcaps?slug=" + urllib.parse.quote(a["slug"]) + "&lang=" + urllib.parse.quote(lang)}, ensure_ascii=False).replace("</", "<\\/")
    rtl = lang in ("he", "ar")
    return (f'<!doctype html><html lang="{e(lang)}" dir="{"rtl" if he else "ltr"}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{e(a.get("title") or "")}</title><style>{_CSS}</style></head><body><div class="w">'
            f'<div class="deck" id="deck"><button class="nav l" id="prv" type="button" aria-label="{e(L["prev"])}">&lsaquo;</button><button class="nav r" id="nxt" type="button" aria-label="{e(L["next"])}">&rsaquo;</button>'
            f'<div class="track" id="track">{slides}</div>'
            f'<div class="pw" id="pw"><div id="pl"></div></div><div class="cc" id="ccw" dir="{"rtl" if rtl else "ltr"}"><span id="ccs"></span></div></div>'
            f'<div class="bar" id="bar">{"".join("<i></i>" for _ in clips)}</div><div class="cap" id="cap" dir="auto"><b></b></div>'
            f'<div class="ctl"><span id="pos"></span></div>'
            f'<div id="end"><b>{e(L["done"])}</b><br>' + (f'<a class="b" href="https://www.youtube.com/watch?v={e(rvid(a))}" target="_blank" rel="noopener">{e(L["full"])}</a>' if yt else "") + '</div></div>'
            f'<script>var R={data};{_JS}</script></body></html>')


# ----------------------------------------------------------------------------------- the fullscreen feed (Facebook-style viewer)
import random


def src_cc(row_or_lang, afc=""):
    """flag country of the show: where an English show comes from (afc), else the country of its audio language"""
    lang = row_or_lang or ""
    if afc:
        return afc
    return "US" if lang == "en" else (va.vidsum_render.LANG_CC.get(lang) or "")


def reel_feed(cur, seen, rows, ui_lang, n_eps=3):
    """Next reels for the fullscreen viewer: n_eps episodes, 2 reels each. Same language and category as the episode the viewer was opened from;
    an English episode (the joker language) can appear in any slot. `rows` = news rows the viewer may see, `cur` = the starting episode's row."""
    arts = {a["slug"]: a for a in va._article_index() if va.vidsum_render.reel_media(a)}
    pool = [r for s, r in rows.items() if s in arts and s not in seen]
    cl = cur.get("lang")
    ct = set(cur.get("topics") or [cur.get("topic")])
    key = lambda r: r.get("released") or ""
    same = sorted([r for r in pool if r.get("lang") == cl and (set(r.get("topics") or [r.get("topic")]) & ct)], key=key, reverse=True)
    same_l = sorted([r for r in pool if r.get("lang") == cl], key=key, reverse=True)
    eng = sorted([r for r in pool if r.get("lang") == "en" and cl != "en"], key=key, reverse=True)
    rest = sorted(pool, key=key, reverse=True)
    he = ui_lang == "he"
    nd = va.vidsum_render.nodash
    out, used = [], set()
    for _ in range(n_eps):
        pick = None
        lists = ([eng] if eng and random.random() < 0.18 else []) + [same, same_l, rest]
        for lst in lists:
            cand = [r for r in lst if r["slug"] not in used][:12]
            if cand:
                pick = random.choice(cand)
                break
        if not pick:
            break
        used.add(pick["slug"])
        a = arts[pick["slug"]]
        src, picks = vg.reel_picks(a, 4)
        if src != "reels" or not picks:
            continue
        top = sorted(range(len(picks)), key=lambda k: -(a["reels"][picks[k]].get("rk") or 0))[:2]
        for k in sorted(top):
            g = a["reels"][picks[k]]
            out.append({"slug": a["slug"], "sid": va.pawed_bm.short_id(a["slug"]), "vid": rvid(a), **({"au": a["audio"], "img": a.get("image") or ""} if not rvid(a) else {}), "ci": k, "s": g.get("ps", g["cs"]), "e": g.get("pe", g["ce"] + 2),
                        "t": nd(g["t"] if he and g.get("t") else (g.get("te") or g.get("t") or "")), "channel": nd(pick.get("channel") or ""), "pf": va.vidsum_render.platform_links(a, a.get("kind") == "rss"), "cc": src_cc(pick.get("lang"), pick.get("afc") or ""),
                        "ep": nd((pick.get("title") if he else (pick.get("title_en") or pick.get("title"))) or "")})
    return out


VIEWER_CSS = """<style>
.pvw{position:fixed;inset:0;z-index:2147483000;background:#000;color:#fff;display:none;align-items:center;justify-content:center;font-family:system-ui,-apple-system,Arial,sans-serif;touch-action:none;overscroll-behavior:contain}
.pvw.on{display:flex}
.pvx{position:absolute;z-index:3;top:max(14px,env(safe-area-inset-top));inset-inline-start:14px;width:44px;height:44px;border-radius:50%;border:0;background:rgba(255,255,255,.16);color:#fff;font-size:22px;cursor:pointer}
.pvs{width:min(100vw,900px,calc((100vh - 320px) * 16 / 9));display:flex;flex-direction:column;gap:12px}
.pvs.up{animation:pvu .26s ease-out}.pvs.dn{animation:pvd .26s ease-out}
@keyframes pvu{from{transform:translateY(60px);opacity:.2}to{transform:none;opacity:1}}@keyframes pvd{from{transform:translateY(-60px);opacity:.2}to{transform:none;opacity:1}}
.pvb{position:relative;aspect-ratio:16/9;background:#111;border-radius:12px;overflow:hidden}
.pvimg{display:none;position:absolute;inset:0;background:#2a1d4d center/cover no-repeat}.pvimg::after{content:"";position:absolute;top:50%;left:50%;width:min(30%,150px);aspect-ratio:1;transform:translate(-50%,-50%);background:url("data:image/svg+xml,%3Csvg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22%3E%3Cstyle%3E.c%7Bfill:rgba%280%2C0%2C0%2C.38%29%3Bstroke:%23fff%3Bstroke-width:4.5%3Bstroke-linecap:round%3Bstroke-dasharray:240%3Bstroke-dashoffset:240%3Bopacity:0%3Banimation:c 5s ease-in-out infinite%7D.t%7Bfill:rgba%28255%2C255%2C255%2C0%29%3Bstroke:%23fff%3Bstroke-width:4.5%3Bstroke-linejoin:round%3Bstroke-linecap:round%3Bstroke-dasharray:116%3Bstroke-dashoffset:116%3Bopacity:0%3Banimation:t 5s ease-in-out infinite%7D%40keyframes c%7B0%25%7Bopacity:1%3Bstroke-dashoffset:240%7D26%25%7Bopacity:1%3Bstroke-dashoffset:0%7D86%25%7Bopacity:1%3Bstroke-dashoffset:0%7D96%25%2C100%25%7Bopacity:0%3Bstroke-dashoffset:0%7D%7D%40keyframes t%7B0%25%2C22%25%7Bopacity:1%3Bstroke-dashoffset:116%3Bfill:rgba%28255%2C255%2C255%2C0%29%7D42%25%7Bopacity:1%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C0%29%7D56%25%7Bopacity:1%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C.95%29%7D86%25%7Bopacity:1%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C.95%29%7D96%25%2C100%25%7Bopacity:0%3Bstroke-dashoffset:0%3Bfill:rgba%28255%2C255%2C255%2C.95%29%7D%7D%3C/style%3E%3Ccircle class=%22c%22 cx=%2250%22 cy=%2250%22 r=%2238%22 transform=%22rotate%28-90 50 50%29%22/%3E%3Cpath class=%22t%22 d=%22M41 32L70 50L41 68Z%22/%3E%3C/svg%3E") center/contain no-repeat}.pvb.au .pvimg{display:block}.pvb.au #pvpl,.pvb.au iframe{visibility:hidden}@keyframes pvkb{from{transform:scale(1)}to{transform:scale(1.22) translate(-3%,-2%)}}
.pvb{overflow:hidden}
.pvb iframe,.pvb #pvpl{position:absolute;inset:0;width:100%;height:100%;border:0}
.pvtap{position:absolute;inset:0;z-index:2;display:flex;align-items:center;justify-content:center;cursor:pointer}
.pvtap i{display:none;width:72px;height:72px;border-radius:50%;background:rgba(0,0,0,.55);align-items:center;justify-content:center}
.pvtap i::before{content:"";border-style:solid;border-width:14px 0 14px 23px;border-color:transparent transparent transparent #fff;margin-left:6px}
.pvtap.paused i{display:flex}
.pvcc{min-height:4.2em;display:flex;justify-content:center;align-items:flex-start;padding:0 6px}
.pvcc span{color:#fff;font-size:clamp(16px,2.8vw,22px);line-height:1.4;text-align:center;font-weight:600}
.pvm{padding:0 6px;text-align:center}.pvm span{color:#9a9a9a;font-size:13px}
.pvm .pvch{display:inline-flex;align-items:center;gap:6px;background:rgba(255,255,255,.14);color:#fff;border-radius:999px;padding:3px 10px;margin-inline-end:8px;font-weight:600}
.pvf{padding:2px 6px 0;text-align:center;display:flex;flex-wrap:wrap;gap:8px;justify-content:center}.pvf a{display:inline-flex;align-items:center;gap:8px;border:1px solid rgba(255,255,255,.4);color:#fff;text-decoration:none;border-radius:999px;padding:8px 18px;font-size:14px;font-weight:700}.pvf a:hover{background:rgba(255,255,255,.18)}.pvf small{opacity:.7;font-weight:400}
.pvp{direction:ltr;position:absolute;z-index:3;left:0;right:0;bottom:0;height:3px;background:rgba(255,255,255,.25)}.pvp i{display:block;height:100%;width:0;background:#fff}
.pvi{padding:0 6px}.pvi b{display:block;font-size:clamp(17px,2.8vw,22px);line-height:1.35}
.pvrv{position:absolute;z-index:4;top:max(14px,env(safe-area-inset-top));inset-inline-start:max(12px,calc(50vw - min(50vw,450px) - 76px));display:none;flex-direction:column;gap:8px;align-items:flex-start;font-size:13px}
.pvrv.on{display:flex}.pvrv .rr{display:flex;gap:6px;align-items:center}.pvrv .rr span{width:62px;opacity:.9}.pvrv input{width:190px;border-radius:8px;border:0;padding:6px 8px;font:inherit;background:rgba(255,255,255,.9);color:#111}.pvrv button{border:0;border-radius:999px;background:rgba(255,255,255,.18);color:#fff;padding:7px 12px;font:inherit;cursor:pointer}
.pvrv button.sel{background:#fff;color:#111;font-weight:700}.pvrv .rc{display:none;flex-wrap:wrap;gap:6px;max-width:240px;background:rgba(0,0,0,.72);padding:10px;border-radius:12px}.pvrv .rc.on{display:flex}
.pvrv .rc input{width:100%;border-radius:8px;border:0;padding:6px 8px;font:inherit}.pvrv small{opacity:.8}
.pvr{position:absolute;z-index:3;bottom:max(90px,env(safe-area-inset-bottom));inset-inline-end:max(12px,calc(50vw - min(50vw,450px) - 76px));display:flex;flex-direction:column;gap:18px;align-items:center}
.pvr button{width:52px;height:52px;border-radius:50%;border:0;background:rgba(255,255,255,.16);color:#fff;cursor:pointer;display:flex;align-items:center;justify-content:center}
.pvr button svg{width:26px;height:26px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.pvr button.on{background:#fff;color:#1877f2}.pvr button.on svg{fill:currentColor}
.pvr small{display:block;text-align:center;font-size:12px;margin-top:-12px;color:#ddd}
.pvsm{position:absolute;z-index:5;bottom:max(90px,env(safe-area-inset-bottom));inset-inline-end:calc(max(12px,calc(50vw - min(50vw,450px) - 76px)) + 64px);display:none;flex-direction:column;gap:6px;background:rgba(28,28,28,.96);padding:8px;border-radius:14px;box-shadow:0 6px 24px rgba(0,0,0,.5)}
.pvsm.on{display:flex}.pvsm button{border:0;border-radius:10px;background:rgba(255,255,255,.12);color:#fff;font:inherit;font-size:15px;padding:11px 14px;cursor:pointer;white-space:nowrap;text-align:start}.pvsm button:hover{background:rgba(255,255,255,.24)}
.pvt{position:absolute;z-index:4;left:50%;bottom:40px;transform:translateX(-50%);background:rgba(255,255,255,.95);color:#111;font-weight:700;padding:9px 18px;border-radius:999px;opacity:0;pointer-events:none;transition:opacity .2s}.pvt.on{opacity:1}
@media(max-width:700px){.pvb{border-radius:0}.pvs{width:100vw}.pvi{padding:0 16px 0 70px}.pvcc{padding:0 16px}.pvm{padding:0 16px}}
</style>"""

VIEWER_JS = r"""(function(){
var D=null,L="he",HE=1,S={},$=function(i){return document.getElementById(i)};
function strs(){HE=L==="he";S={copied:HE?"הקישור הועתק":"Link copied",close:HE?"סגירה":"Close",like:HE?"לייק":"Like",share:HE?"שיתוף":"Share",one:HE?"שיתוף הרגע הזה בלבד":"Share this reel only",on:HE?"שיתוף הרגע והמשך לבאים":"Share reel and move on",full:HE?"הפרק המלא":"Full Episode",art:HE?"לכתבה":"Read the article"}}
var A=null,Q=[],idx=0,seen=[],fetching=0,noMore=0,want=0,P=null,ready=0,el=null,open=0,pushed=0,lock=0,tmr=0,CAP={},liked={},SOLO=0,LT=0,lw=0,wg=0,PLAT="";
try{liked=JSON.parse(localStorage.getItem("pawed_likes")||"{}")}catch(e){}
function build(){strs();el=document.createElement("div");el.className="pvw";el.id="pvw";el.setAttribute("role","dialog");el.setAttribute("aria-modal","true");
 el.innerHTML='<button class="pvx" id="pvx" type="button" aria-label="'+S.close+'">\u2715</button><div class="pvs" id="pvs"><div class="pvi" dir="auto"><b id="pvt"></b></div><div class="pvb" id="pvb"><div class="pvimg" id="pvimg"></div><div id="pvpl"></div><div class="pvtap" id="pvtap"><i></i></div><div class="pvp"><i id="pvbar"></i></div></div><div class="pvcc" dir="auto"><span id="pvcc"></span></div><div class="pvm" dir="auto"><span id="pvm"></span></div><div class="pvf" id="pvf"><a id="pvfe" target="_blank" rel="noopener"></a><a id="pvar" target="_blank" rel="noopener"></a></div></div>'
 +'<div class="pvr"><button id="pvl" type="button" aria-label="'+S.like+'"><svg viewBox="0 0 24 24"><path d="M7 11v9H4a1 1 0 01-1-1v-7a1 1 0 011-1h3zM7 11l4-8a2.2 2.2 0 012.2 2.6L12.6 9H19a2 2 0 012 2.3l-1.3 7A2 2 0 0117.7 20H7"/></svg></button><small id="pvln"></small>'
 +'<button id="pvsh" type="button" aria-label="'+S.share+'"><svg viewBox="0 0 24 24"><path d="M14 4l7 7-7 7v-4c-6 0-10 1-12 5 1-7 5-11 12-12V4z"/></svg></button></div><div class="pvsm" id="pvsm"><button type="button" data-o="1">'+S.one+'</button><button type="button" data-o="0">'+S.on+'</button></div><div class="pvt" id="pvtoast">'+S.copied+'</div>'
 +'<div class="pvrv" id="pvrv"><div class="rr"><span>Content</span><button type="button" data-d="content" data-v="up">\ud83d\udc4d</button><button type="button" data-d="content" data-v="down">\ud83d\udc4e</button></div><div class="rr"><span>Cut</span><button type="button" data-d="cut" data-v="up">\ud83d\udc4d</button><button type="button" data-d="cut" data-v="down">\ud83d\udc4e</button></div><div class="rr"><span>Captions</span><button type="button" data-d="captions" data-v="up">\ud83d\udc4d</button><button type="button" data-d="captions" data-v="down">\ud83d\udc4e</button></div><input id="pvrn" placeholder="note (optional)"></div>';
 document.body.appendChild(el);adminInit();
 $("pvx").onclick=function(){close()};$("pvl").onclick=toggleLike;$("pvsh").onclick=function(e){e.stopPropagation();$("pvsm").classList.toggle("on")};
 var sb=$("pvsm").querySelectorAll("button");for(var i=0;i<sb.length;i++)(function(b){b.onclick=function(e){e.stopPropagation();shareIt(b.dataset.o==="1")}})(sb[i]);
 el.addEventListener("click",function(){$("pvsm").classList.remove("on")});
 $("pvtap").onclick=function(){var q=Q[idx];if(q&&q.fin&&SOLO){play();return}if(q&&q.au){if(A){if(A.paused){var pr=A.play();if(pr&&pr.catch)pr.catch(function(){})}else A.pause()}return}if(!P||!ready)return;try{P.getPlayerState()===1?P.pauseVideo():P.playVideo()}catch(e){}};
 el.addEventListener("wheel",function(e){e.preventDefault();var n=Date.now();if(n-lw>160)wg=0;lw=n;if(lock||wg)return;if(Math.abs(e.deltaY)>18){wg=1;go(e.deltaY>0?1:-1)}},{passive:false});
 var y0=null;el.addEventListener("touchstart",function(e){y0=e.touches[0].clientY},{passive:true});
 el.addEventListener("touchend",function(e){if(y0===null)return;var dy=e.changedTouches[0].clientY-y0;y0=null;if(Math.abs(dy)>50)go(dy<0?1:-1)},{passive:true});
}
function lk(it){return it.slug+":"+it.ci}
var RV={},ADM=0,nt=0,at=0;
function fin(){if(SOLO){$("pvtap").className="pvtap paused";return}auto()}
function likeN(it){var k=lk(it),h=5381;for(var i=0;i<k.length;i++)h=((h*33)^k.charCodeAt(i))>>>0;return h%30+1+(liked[k]?1:0)}
function auto(){if(!ADM){go(1);return}var i=idx;clearTimeout(at);at=setTimeout(function(){if(open&&idx===i)go(1)},2000)}
function rk(it){return it.slug+":"+Math.round(it.s)}
function adminInit(){fetch("/api/vidsum/me").then(function(r){return r.json()}).then(function(j){if(!j||!j.admin)return;ADM=1;$("pvrv").className="pvrv on";return fetch("/api/vidsum/admin/reel-reviews").then(function(r){return r.json()}).then(function(x){RV=x.reviews||{};adminShow()})}).catch(function(){});
 var bs=$("pvrv").querySelectorAll("button");for(var i=0;i<bs.length;i++)(function(b){b.onclick=function(){var it=Q[idx];if(!it)return;var r=RV[rk(it)]=RV[rk(it)]||{};r[b.dataset.d]=r[b.dataset.d]===b.dataset.v?"":b.dataset.v;sendRV(it);adminShow()}})(bs[i]);
 var n=$("pvrn");n.onkeydown=function(e){e.stopPropagation()};n.oninput=function(){var it=Q[idx];if(!it)return;(RV[rk(it)]=RV[rk(it)]||{}).note=n.value;clearTimeout(nt);nt=setTimeout(function(){sendRV(it)},600)}}
function sendRV(it){var r=RV[rk(it)]||{};fetch("/api/vidsum/admin/reel-review",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({slug:it.slug,s:it.s,content:r.content||"",cut:r.cut||"",captions:r.captions||"",note:r.note||""})}).catch(function(){})}
function adminShow(){if(!ADM)return;var it=Q[idx];if(!it)return;var r=RV[rk(it)]||{};var bs=$("pvrv").querySelectorAll("button");for(var i=0;i<bs.length;i++)bs[i].className=r[bs[i].dataset.d]===bs[i].dataset.v?"sel":"";$("pvrn").value=r.note||""}
function item(ci){var c=D.clips[ci];return{slug:D.slug,sid:D.sid,vid:D.vid,au:D.au||"",img:D.img||"",ci:ci,s:c.s,e:c.e,t:c.t,channel:D.channel,ep:D.title,pf:D.pf||{},cc:D.cc||""}}
function more(){if(fetching||noMore)return;fetching=1;fetch("/api/vidsum/reelfeed?from="+encodeURIComponent(D.slug)+"&seen="+encodeURIComponent(seen.slice(-40).join(","))+"&lang="+encodeURIComponent(L)).then(function(r){return r.json()}).then(function(j){
 var its=(j&&j.items)||[];its.forEach(function(it){Q.push(it);if(seen.indexOf(it.slug)<0)seen.push(it.slug)});if(j&&j.platform)PLAT=j.platform;if(!its.length)noMore=1;fetching=0;if(want){want=0;go(1)}}).catch(function(){fetching=0;noMore=1})}
function quiet(){try{P.unloadModule("captions");P.unloadModule("cc");P.setOption("captions","track",{})}catch(e){}}
function loadYT(cb){if(window.YT&&YT.Player){cb();return}var s=document.createElement("script");s.src="https://www.youtube.com/iframe_api";document.head.appendChild(s);var prev=window.onYouTubeIframeAPIReady;window.onYouTubeIframeAPIReady=function(){if(prev)prev();cb()}}
function playAudio(it,st){if(P&&ready){try{P.pauseVideo()}catch(e){}}$("pvb").className="pvb au";$("pvimg").style.backgroundImage=it.img?"url(\""+it.img.replace(/"/g,"%22")+"\")":"";$("pvtap").className="pvtap";
 if(!A){A=document.createElement("audio");A.preload="auto";A.setAttribute("playsinline","");A.addEventListener("pause",function(){var q=Q[idx];if(open&&q&&q.au&&!A.ended&&A.currentTime<q.e-.3)$("pvtap").className="pvtap paused"});A.addEventListener("playing",function(){$("pvtap").className="pvtap"});document.body.appendChild(A)}
 var go2=function(){try{A.currentTime=st}catch(e){}var pr=A.play();if(pr&&pr.catch)pr.catch(function(){$("pvtap").className="pvtap paused"})};
 if(A.getAttribute("data-s")!==it.au){A.setAttribute("data-s",it.au);A.src=it.au;A.onloadedmetadata=function(){A.onloadedmetadata=null;go2()};A.load()}else go2()}
function play(){var it=Q[idx];if(!it)return;var st=it.at!=null?it.at:it.s;it.at=null;it.fin=0;it.pl=0;it.rt=0;LT=Date.now();
 if(it.au){playAudio(it,st);return}
 if(A){try{A.pause()}catch(e){}}$("pvb").className="pvb";
 if(P&&ready){P.loadVideoById({videoId:it.vid,startSeconds:st,endSeconds:it.e});setTimeout(quiet,1200);return}
 if(P)return;
 P=new YT.Player("pvpl",{host:"https://www.youtube-nocookie.com",videoId:it.vid,playerVars:{start:Math.floor(st),end:Math.ceil(it.e),autoplay:1,rel:0,playsinline:1,modestbranding:1,controls:0,disablekb:1,iv_load_policy:3},
  events:{onReady:function(){ready=1;try{P.unloadModule("captions");P.unloadModule("cc")}catch(e){}var c=Q[idx];if(c)P.loadVideoById({videoId:c.vid,startSeconds:st,endSeconds:c.e})},onStateChange:function(e){var q=Q[idx];if(e.data===1||e.data===3){quiet()}if(e.data===1&&q&&Date.now()-LT>250)q.pl=1;$("pvtap").className="pvtap"+((q&&q.fin)?(SOLO?" paused":""):(e.data===2||e.data===-1||e.data===5?" paused":""))},onAutoplayBlocked:function(){$("pvtap").className="pvtap paused"}}})}
function caps(it){if(CAP[it.slug]!==undefined)return;CAP[it.slug]=null;var n=0;(function g(){fetch("/api/vidsum/reelcaps?slug="+encodeURIComponent(it.slug)+"&lang="+encodeURIComponent(L)).then(function(r){return r.json()}).then(function(j){if(j&&j.caps)CAP[it.slug]=j.caps;if(j&&j.pending&&n++<40)setTimeout(g,4000);else if(!(j&&j.caps))delete CAP[it.slug]}).catch(function(){delete CAP[it.slug]})})()}
var PFN={youtube:"YouTube",spotify:"Spotify",apple:"Apple Podcasts",rss:"Podcast"};
function flg(cc){return cc&&cc.length===2?String.fromCodePoint(0x1F1E6+cc.charCodeAt(0)-65,0x1F1E6+cc.charCodeAt(1)-65):""}
function meta(it){var m=$("pvm");m.textContent="";if(it.channel){var c=document.createElement("span");c.className="pvch";c.textContent=(flg(it.cc)?flg(it.cc)+" ":"")+it.channel;m.appendChild(c)}if(it.ep){var e=document.createElement("span");e.textContent=it.ep;m.appendChild(e)}
 var ar=$("pvar");ar.textContent=S.art;ar.href=it.sid?("/a/"+it.sid+(L!=="he"?"?lang="+encodeURIComponent(L):"")):("/vidsum/article/"+encodeURIComponent(it.slug)+(L!=="he"?"?lang="+encodeURIComponent(L):""));ar.onclick=function(){try{if(A)A.pause()}catch(e){}try{if(P&&ready)P.pauseVideo()}catch(e){}};
 var f=$("pvf"),a=$("pvfe"),p=it.pf||{},k=(PLAT&&p[PLAT])?PLAT:(p.youtube?"youtube":(p.rss?"rss":(Object.keys(p)[0]||"")));
 if(!k){a.style.display="none";return}a.style.display="";a.href=p[k];a.textContent="";a.appendChild(document.createTextNode(S.full+" "));var sm=document.createElement("small");sm.textContent="· "+PFN[k];a.appendChild(sm);
 a.onclick=function(){try{if(A)A.pause()}catch(e){}try{if(P&&ready)P.pauseVideo()}catch(e){}}}
function show(dir){var it=Q[idx];$("pvt").textContent=it.t;meta(it);$("pvcc").textContent="";
 $("pvl").className=liked[lk(it)]?"on":"";$("pvln").textContent=likeN(it);$("pvsm").classList.remove("on");var s=$("pvs");s.className="pvs";if(dir){void s.offsetWidth;s.className="pvs "+(dir>0?"up":"dn")}
 adminShow();caps(it);play();if(idx>=Q.length-3)more()}
function go(d){if(!open)return;var ni=idx+d;if(ni<0)return;if(ni>=Q.length){if(!noMore){want=1;more()}return}lock=1;setTimeout(function(){lock=0},650);idx=ni;show(d)}
function toggleLike(){var it=Q[idx];if(!it)return;if(liked[lk(it)])delete liked[lk(it)];else liked[lk(it)]=1;try{localStorage.setItem("pawed_likes",JSON.stringify(liked))}catch(e){}$("pvl").className=liked[lk(it)]?"on":"";$("pvln").textContent=likeN(it)}
function shareIt(only){var it=Q[idx];if(!it)return;$("pvsm").classList.remove("on");var qp=[];if(!it.sid)qp.push("r="+(it.ci+1));if(L!=="he")qp.push("lang="+encodeURIComponent(L));if(only)qp.push("only=1");
 var u=(it.sid?("https://pawed.io/r/"+it.sid+"/"+(it.ci+1)):("https://pawed.io/reel/"+encodeURIComponent(it.slug)))+(qp.length?"?"+qp.join("&"):"");
 function done(){var t=$("pvtoast");t.className="pvt on";clearTimeout(tmr);tmr=setTimeout(function(){t.className="pvt"},2000)}
 try{navigator.clipboard.writeText(u).then(done,function(){fb(u,done)})}catch(e){fb(u,done)}}
function fb(u,done){var t=document.createElement("textarea");t.value=u;t.style.position="fixed";t.style.opacity="0";document.body.appendChild(t);t.select();try{document.execCommand("copy")}catch(e){}t.remove();done()}
function onKey(e){if(!open)return;if(e.key==="Escape"){e.preventDefault();close()}else if(e.key==="ArrowDown"||e.key==="PageDown"||e.key==="j"){e.preventDefault();go(1)}else if(e.key==="ArrowUp"||e.key==="PageUp"||e.key==="k"){e.preventDefault();go(-1)}else if(e.key===" "){e.preventDefault();$("pvtap").click()}}
function openV(d,ci,at,solo){if(open||!d)return;SOLO=solo?1:0;D=d;if(d.platform)PLAT=d.platform;L=D.lang||"he";strs();if(!el)build();$("pvtoast").textContent=S.copied;$("pvx").setAttribute("aria-label",S.close);ci=(ci>=0&&ci<D.clips.length)?ci:0;Q=[];for(var k=0;k<(SOLO?1:D.clips.length);k++)Q.push(item((ci+k)%D.clips.length));if(typeof at==="number"&&at>=Q[0].s&&at<Q[0].e-1)Q[0].at=at;idx=0;seen=[D.slug];noMore=SOLO;want=0;open=1;
 el.className="pvw on";document.documentElement.style.overflow="hidden";addEventListener("keydown",onKey);try{history.pushState({pvw:1},"");pushed=1}catch(e){pushed=0}
 loadYT(function(){show(0)});if(!SOLO)more()}
function close(fromPop){if(!open)return;open=0;if(A){try{A.pause()}catch(e){}}if(P&&ready){try{P.stopVideo()}catch(e){}}el.className="pvw";document.documentElement.style.overflow="";removeEventListener("keydown",onKey);
 if(pushed&&!fromPop){pushed=0;try{history.back()}catch(e){}}else pushed=0}
addEventListener("popstate",function(){if(open)close(true)});
setInterval(function(){if(!open)return;var it=Q[idx];if(!it)return;var t;if(it.au){if(!A)return;t=A.currentTime;if(t>=it.e&&!A.paused){it.fin=1;A.pause();fin()}}else{if(!P||!ready)return;var ps;try{t=P.getCurrentTime();ps=P.getPlayerState()}catch(e){return}
  if(!it.fin&&it.pl&&Date.now()-LT>1500){
   if(t>=it.e-0.05||(ps===0&&t>=it.e-1.5)){it.fin=1;try{P.pauseVideo()}catch(e){}fin()}
   else if(ps===0){if((it.rt=(it.rt||0)+1)<=3){LT=Date.now();it.pl=0;P.loadVideoById({videoId:it.vid,startSeconds:(t>it.s&&t<it.e)?t:it.s,endSeconds:it.e})}else{it.fin=1;fin()}}}}
 var d=it.e-it.s;$("pvbar").style.width=Math.max(0,Math.min(100,(t-it.s)/d*100))+"%";var c=CAP[it.slug],ls=c&&c[it.ci]||[],tx="";for(var k=0;k<ls.length;k++){if(t>=ls[k].s-0.1&&t<ls[k].e+0.25){tx=ls[k].t;break}}$("pvcc").textContent=tx},200);
window.pawedViewerOpen=openV;window.pawedOpenReel=function(ci,at,solo){openV(window.PAWED_R,ci,at,solo)};
})();"""


def viewer_script():
    """The standalone fullscreen-viewer script (served at /vidsum/reelviewer.js): injects its CSS, then defines window.pawedViewerOpen(data, clipIndex)."""
    css = re.sub(r"</?style>", "", VIEWER_CSS)
    return "(function(){var st=document.createElement('style');st.textContent=" + json.dumps(css) + ";document.head.appendChild(st)})();\n" + VIEWER_JS
