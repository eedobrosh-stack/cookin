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
import vidsum_gems as vg

_CAP_RUN = set()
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


def reel_caps(a, lang):
    """-> [[{s,e,t}] per clip] with t in `lang`: the caption text itself when the episode already speaks that language, else a cached translation
    (one background model call per episode and language, deduplicated and capped per hour). -> (clips or None, 'ok'|'pending'|'none')."""
    units = vg._load_units(a.get("vid") or "")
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
    path = os.path.join(va.TR_DIR, f"{a['vid']}.caps.{lang}.json")
    sig = [c[0]["s"] if c else 0 for c in clips]
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("sig") == sig:
            return d["clips"], "ok"
    except Exception:
        pass
    key = (a["vid"], lang)
    if key in _CAP_RUN:
        return None, "pending"
    hr = time.strftime("%Y%m%d%H")
    if _CAP_HOUR["h"] != hr:
        _CAP_HOUR.update(h=hr, n=0)
    if _CAP_HOUR["n"] >= CAP_HOURLY_CAP:
        return None, "none"
    _CAP_HOUR["n"] += 1
    _CAP_RUN.add(key)
    threading.Thread(target=_translate, args=(a["vid"], lang, clips, sig, path), daemon=True).start()
    return None, "pending"


def _translate(vid, lang, clips, sig, path):
    try:
        lines = [l["t"] for c in clips for l in c]
        name = va.LANG_NAMES.get(lang, lang)
        p = (f"Translate these subtitle lines of a podcast excerpt into {name}. They come from automatic speech recognition and may contain word errors: "
             "infer the intended words from context. Keep each line short and natural for on-screen captions, keep the same order, return exactly one output line per input line "
             f"(never merge or split lines). If a line is already in {name}, copy it with obvious errors fixed. Never use the ASCII double-quote character inside a value. "
             'Return ONLY JSON: {"lines": ["...", ...]}\n\nLINES:\n' + "\n".join(f"{k + 1}. {t}" for k, t in enumerate(lines)))
        tr = [str(x) for x in (va._luna(p, 8000)[0].get("lines") or [])]
        if len(tr) != len(lines):
            va.log(f"reel captions: got {len(tr)} lines for {len(lines)}")
            return
        k, out = 0, []
        for c in clips:
            out.append([{"s": l["s"], "e": l["e"], "t": re.sub(r"^\s*\d+\.\s*", "", tr[k + j])} for j, l in enumerate(c)])
            k += len(c)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"sig": sig, "clips": out}, f, ensure_ascii=False)
    except Exception as e:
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
.sl::after{content:"";position:absolute;inset:0;background:linear-gradient(transparent 45%,rgba(0,0,0,.78))}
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
 events:{onReady:function(){ready=1;if(started)load()},onStateChange:function(e){if(e.data===0)next()}}})}
function load(){var c=R.clips[act];P.loadVideoById({videoId:R.vid,startSeconds:c.s,endSeconds:c.e})}
function show(){place();$("pw").className="pw on"}
function select(i,play){if(i<0||i>=R.clips.length)return;act=i;lastSel=Date.now();mark();post({pawedReelR:i+1});
 if(play){started=1;lock=1;$("pw").className="pw";center();clearTimeout(tmr);tmr=setTimeout(function(){lock=0;show();if(ready)load();else boot()},330)}
 else{$("pw").className="pw";started=0;if(P&&ready){try{P.pauseVideo()}catch(e){}}center()}}
function next(){if(act+1<R.clips.length)select(act+1,1);else{$("end").style.display="block";var b=$("bar").children;for(var j=0;j<b.length;j++)b[j].className="dn";$("pw").className="pw"}}
sl.forEach(function(s,j){s.onclick=function(){if(j!==act||!started)select(j,1);else if(P&&ready){try{P.getPlayerState()===1?P.pauseVideo():P.playVideo()}catch(e){}}}});
$("pw").onclick=function(){if(P&&ready){try{P.getPlayerState()===1?P.pauseVideo():P.playVideo()}catch(e){}}};
[].slice.call($("bar").children).forEach(function(b,j){b.onclick=function(){select(j,1)}});
$("prv").onclick=function(){select(act-1,started)};$("nxt").onclick=function(){select(act+1,started)};
$("track").addEventListener("scroll",function(){clearTimeout(scT);scT=setTimeout(function(){if(lock||Date.now()-lastSel<1200)return;var t=$("track").getBoundingClientRect(),cx=t.left+t.width/2,best=0,bd=1e9;
 sl.forEach(function(s,j){var r=s.getBoundingClientRect(),d=Math.abs(r.left+r.width/2-cx);if(d<bd){bd=d;best=j}});if(best!==act)select(best,started)},140)},{passive:true});
addEventListener("resize",function(){if(started)place();H()});
setInterval(function(){if(!P||!ready||!started||!caps)return;var t;try{t=P.getCurrentTime()}catch(e){return}var ls=caps[act]||[],tx="";
 for(var k=0;k<ls.length;k++){if(t>=ls[k].s-0.1&&t<ls[k].e+0.25){tx=ls[k].t;break}}$("ccs").textContent=ccOn?tx:""},200);
$("cct").onclick=function(){ccOn=!ccOn;try{localStorage.setItem("pawed_cc",ccOn?"1":"0")}catch(e){}$("cct").style.opacity=ccOn?1:.5;if(!ccOn)$("ccs").textContent=""};$("cct").style.opacity=ccOn?1:.5;
function share(u,btn){if(navigator.share){navigator.share({url:u}).catch(function(){});return}
 try{navigator.clipboard.writeText(u).then(function(){var o=btn.textContent;btn.textContent="✓";setTimeout(function(){btn.textContent=o},1500)})}catch(e){prompt("",u)}}
$("sh1").onclick=function(){share(R.base+"?r="+(act+1),$("sh1"))};$("shA").onclick=function(){share(R.base,$("shA"))};
addEventListener("message",function(m){var d=m.data;if(d&&typeof d.pawedReelGo==="number")select(d.pawedReelGo,1)});

function getCaps(n){fetch(R.caps).then(function(r){return r.json()}).then(function(j){if(j&&j.caps)caps=j.caps;else if(j&&j.pending&&n<40)setTimeout(function(){getCaps(n+1)},4000)}).catch(function(){})}getCaps(0);
mark();setTimeout(function(){center();H()},60);addEventListener("load",function(){center();H()});new MutationObserver(H).observe(document.body,{subtree:true,childList:true,attributes:true});
})();"""


def deck_html(a, lang="he", r0=0, base=""):
    """The deck document (iframe content). None when the episode has no YouTube video or no reels."""
    yt = a.get("kind") != "rss" and re.fullmatch(r"[\w-]{11}", a.get("vid") or "")
    src, picks = vg.reel_picks(a, 4)
    if not yt or src != "reels" or not picks:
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
    thumb = f"https://i.ytimg.com/vi/{a['vid']}/maxresdefault.jpg"
    slides = "".join(f'<div class="sl" role="button" tabindex="0" aria-label="{e(c["t"])}" style="background-image:url({thumb}),url(https://i.ytimg.com/vi/{a["vid"]}/hqdefault.jpg)">'
                     f'<span class="nm">{k + 1}/{len(clips)}</span><span class="tt" dir="auto">{e(c["t"])}</span><span class="pb"></span></div>' for k, c in enumerate(clips))
    data = json.dumps({"vid": a["vid"], "clips": clips, "r0": r0, "of": L["of"], "base": base,
                       "caps": "/api/vidsum/reelcaps?slug=" + urllib.parse.quote(a["slug"]) + "&lang=" + urllib.parse.quote(lang)}, ensure_ascii=False).replace("</", "<\\/")
    rtl = lang in ("he", "ar")
    return (f'<!doctype html><html lang="{e(lang)}" dir="{"rtl" if he else "ltr"}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>{e(a.get("title") or "")}</title><style>{_CSS}</style></head><body><div class="w">'
            f'<div class="deck" id="deck"><button class="nav l" id="prv" type="button" aria-label="{e(L["prev"])}">&lsaquo;</button><button class="nav r" id="nxt" type="button" aria-label="{e(L["next"])}">&rsaquo;</button>'
            f'<div class="track" id="track">{slides}</div>'
            f'<div class="pw" id="pw"><div id="pl"></div></div><div class="cc" id="ccw" dir="{"rtl" if rtl else "ltr"}"><span id="ccs"></span></div></div>'
            f'<div class="bar" id="bar">{"".join("<i></i>" for _ in clips)}</div><div class="cap" id="cap" dir="auto"><b></b></div>'
            f'<div class="ctl"><span id="pos"></span><button class="b" id="sh1" type="button">{e(L["one"])}</button><button class="b g" id="shA" type="button">{e(L["all"])}</button>'
            '<button class="b g" id="cct" type="button" title="CC">CC</button></div>'
            f'<div id="end"><b>{e(L["done"])}</b><br><a class="b" href="https://www.youtube.com/watch?v={e(a["vid"])}" target="_blank" rel="noopener">{e(L["full"])}</a></div></div>'
            f'<script>var R={data};{_JS}</script></body></html>')
