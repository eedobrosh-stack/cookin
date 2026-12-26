/* Cookin — official-player fallback for dishes without a rehosted mp4 (2026-09-13).
   Shared by index.html, en.html and the generated dish pages (../embed.js).
   embedHero(url, poster) → click-to-load box (our thumbnail + ▶). One tap swaps in the
   platform's own iframe player (Facebook video plugin / Instagram / TikTok / YouTube).
   Nothing from Facebook loads until the visitor taps, so the gallery stays fast. */
(function(){
  function embedUrl(u){
    if(!u) return null;
    try{
      const a = new URL(u), h = a.hostname.toLowerCase(), p = a.pathname;
      if(/facebook\.com$|fb\.watch$/.test(h) || h.endsWith(".facebook.com"))
        return "https://www.facebook.com/plugins/video.php?href=" + encodeURIComponent(u) + "&show_text=false&autoplay=true&width=560";
      let m;
      if(h.endsWith("instagram.com") && (m = p.match(/^\/(p|reel|reels|tv)\/([A-Za-z0-9_-]+)/)))
        return "https://www.instagram.com/" + (m[1] === "reels" ? "reel" : m[1]) + "/" + m[2] + "/embed/";
      if(h.endsWith("tiktok.com") && (m = p.match(/\/video\/(\d+)/)))
        return "https://www.tiktok.com/embed/v2/" + m[1];
      if(h === "youtu.be") return "https://www.youtube.com/embed/" + p.split("/")[1] + "?autoplay=1";
      if(h.endsWith("youtube.com")){
        let v = a.searchParams.get("v"); m = p.match(/^\/(shorts|embed|live)\/([A-Za-z0-9_-]{6,})/); if(m) v = m[2];
        if(v) return "https://www.youtube.com/embed/" + v + "?autoplay=1";
      }
    }catch(e){}
    return null;
  }
  const NOEMBED = new Set(["https://www.facebook.com/reel/814920217525095", "https://www.facebook.com/reel/984185104477800", "https://www.facebook.com/reel/1026004606594050", "https://www.facebook.com/reel/846772164754668", "https://www.facebook.com/reel/2389296691597487", "https://www.facebook.com/reel/1054553393753368", "https://www.facebook.com/reel/1004011975510269", "https://www.facebook.com/reel/1494837178664781", "https://www.facebook.com/reel/1915803359013311", "https://www.facebook.com/reel/1076556568205556", "https://www.facebook.com/reel/1807917543983966", "https://www.facebook.com/reel/1314041463913642", "https://www.facebook.com/reel/924284176770471", "https://www.facebook.com/reel/3251537631710073", "https://www.facebook.com/reel/2241373829953655", "https://www.facebook.com/reel/2182529886022931", "https://www.facebook.com/reel/4381618362056491", "https://www.facebook.com/reel/1071848778713858", "https://www.facebook.com/reel/1805302633965686", "https://www.facebook.com/reel/1746463432738199", "https://www.facebook.com/reel/1343927357409383", "https://www.facebook.com/reel/5163190870573142", "https://www.facebook.com/reel/838588915181188", "https://www.facebook.com/reel/1548899929719387", "https://www.facebook.com/reel/1208565837897808", "https://www.facebook.com/reel/1205500718107679", "https://www.facebook.com/reel/826708956449338", "https://www.facebook.com/reel/25073344482351109", "https://www.facebook.com/reel/1194628665833403", "https://www.facebook.com/reel/1342794891102252", "https://www.facebook.com/reel/3070773969791116", "https://www.facebook.com/reel/1364216985909738", "https://www.facebook.com/reel/1706017143854249", "https://www.facebook.com/reel/2967962940223445", "https://www.facebook.com/reel/1077864821392484", "https://www.facebook.com/reel/1978944299493490", "https://www.facebook.com/reel/1836769073964212", "https://www.facebook.com/reel/1377587893799601", "https://www.facebook.com/reel/3597538023720768", "https://www.facebook.com/reel/1557132912189429", "https://www.facebook.com/reel/28295571296752463", "https://www.facebook.com/reel/1552182189972425", "https://www.facebook.com/reel/1609693964162244", "https://www.facebook.com/reel/869464976237163", "https://www.facebook.com/reel/1100976535972434", "https://www.facebook.com/reel/1784825389220303", "https://www.facebook.com/reel/1148983961027223", "https://www.facebook.com/reel/1763492381543259", "https://www.facebook.com/reel/1976428329983336", "https://www.facebook.com/watch/?v=28765872136373282", "https://www.facebook.com/watch/?v=1889491962429834", "https://www.facebook.com/watch/?v=2643689442768797", "https://www.facebook.com/watch/?v=1076682708518229", "https://www.facebook.com/watch/?v=1517374740155284", "https://www.facebook.com/watch/?v=1417687614754066", "https://www.facebook.com/watch/?v=1561734244791006", "https://www.facebook.com/reel/29212964754999349", "https://www.facebook.com/reel/1202522585698071", "https://www.facebook.com/reel/2212674962935286", "https://www.facebook.com/reel/1145600984918591", "https://www.facebook.com/reel/1047411458389942", "https://www.facebook.com/reel/2125911704758750", "https://www.facebook.com/reel/2429909997818904"]);
  function embedHero(url, poster){
    if(NOEMBED.has(url)){
      const t = document.documentElement.lang === "en" ? "Watch on Facebook" : "צפייה בפייסבוק";
      return '<a class="linkbox" href="' + url + '" target="_blank" rel="noopener" style="background-image:url(\'' + poster + '\')"><span>▶ ' + t + '</span></a>';
    }
    const src = embedUrl(url);
    if(!src) return null;
    return '<div class="embedbox" data-embed="' + src.replace(/"/g, "&quot;") + '" style="background-image:url(\'' + poster + '\')">' +
           '<button type="button" class="embedplay" aria-label="play">▶</button></div>';
  }
  document.addEventListener("click", function(e){
    const box = e.target.closest && e.target.closest(".embedbox");
    if(!box || box.dataset.loaded) return;
    box.dataset.loaded = "1";
    const f = document.createElement("iframe");
    f.src = box.dataset.embed; f.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen";
    f.setAttribute("allowfullscreen", ""); f.setAttribute("scrolling", "no");
    box.innerHTML = ""; box.appendChild(f); box.classList.add("loaded");
  });
  const css = document.createElement("style");
  css.textContent =
    ".embedbox{position:relative;width:100%;aspect-ratio:9/16;max-height:560px;background:#111 center/contain no-repeat;display:flex;align-items:center;justify-content:center;cursor:pointer;overflow:hidden}" +
    ".embedbox.loaded{cursor:default}" +
    ".embedbox iframe{position:absolute;inset:0;width:100%;height:100%;border:0;background:#111}" +
    ".embedplay{width:74px;height:74px;border-radius:50%;border:0;background:rgba(224,122,63,.94);color:#fff;font-size:30px;padding-inline-start:6px;box-shadow:0 6px 24px rgba(0,0,0,.35);cursor:pointer;transition:transform .15s}" +
    ".embedbox:hover .embedplay{transform:scale(1.08)}" +
    "body.dishmode .embedbox{height:100%;max-height:none;aspect-ratio:auto}";
  css.textContent +=
    ".linkbox{position:relative;display:flex;align-items:flex-end;justify-content:center;width:100%;aspect-ratio:9/16;max-height:560px;background:#111 center/contain no-repeat;text-decoration:none}" +
    ".linkbox span{margin-bottom:22px;background:rgba(224,122,63,.95);color:#fff;font-weight:700;padding:11px 20px;border-radius:999px}" +
    "body.dishmode .linkbox,.dimg .linkbox{max-height:560px}" +
    "@media(min-width:1020px){body.dishmode .linkbox,.dimg .linkbox{height:100%;max-height:none;aspect-ratio:auto}}";
  document.head.appendChild(css);
  window.embedUrl = embedUrl; window.embedHero = embedHero;
})();
