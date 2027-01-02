"""Words of the creator pages in every UI language, and which language a page opens in. Only the profile pages use these."""
import re

import pawed_i18n

KEYS = ("creator", "guest", "mentioned", "all", "moments", "words", "about", "apps", "with", "share", "claim", "auto", "mostly",
        "comes", "eps", "photo", "image", "took", "named", "Sport", "True crime")
_ROWS = {
    "en": ("Creator", "Guest", "Mentioned", "All", "Best moments", "In their words", "Talks about", "Appearances", "Appears with", "Share", "Claim or fix this page", "Automatic summary", "Talks mostly about", "Comes up in", "episodes", "Photo", "Image", "Took part in this episode", "Mentioned in this episode", "Sport", "True crime"),
    "he": ("יוצר/ת", "אורח/ת", "אזכור", "הכול", "רגעים נבחרים", "במילים שלהם", "מדברים על", "הופעות", "מופיעים יחד עם", "שיתוף", "זה העמוד שלכם? תקנו או בקשו הסרה", "תקציר אוטומטי", "בעיקר על", "עולה בנושאים", "פרקים", "צילום", "תמונה", "השתתף/ה בפרק", "הוזכר בפרק", "ספורט", "פשע אמיתי"),
    "de": ("Creator", "Gast", "Erwähnt", "Alle", "Beste Momente", "In eigenen Worten", "Spricht über", "Auftritte", "Zu hören mit", "Teilen", "Seite beanspruchen oder korrigieren", "Automatische Zusammenfassung", "Spricht vor allem über", "Kommt vor bei", "Folgen", "Foto", "Bild", "Hat an dieser Folge teilgenommen", "In dieser Folge erwähnt", "Sport", "True Crime"),
    "fr": ("Créateur", "Invité", "Mentionné", "Tout", "Meilleurs moments", "En ses propres mots", "Parle de", "Apparitions", "Apparaît avec", "Partager", "Revendiquer ou corriger cette page", "Résumé automatique", "Parle surtout de", "Apparaît dans les sujets", "épisodes", "Photo", "Image", "A participé à cet épisode", "Mentionné dans cet épisode", "Sport", "Affaires criminelles"),
    "it": ("Creatore", "Ospite", "Citato", "Tutto", "Momenti migliori", "Con le sue parole", "Parla di", "Apparizioni", "Compare con", "Condividi", "Rivendica o correggi questa pagina", "Riassunto automatico", "Parla soprattutto di", "Compare nei temi", "episodi", "Foto", "Immagine", "Ha partecipato a questo episodio", "Citato in questo episodio", "Sport", "Cronaca nera"),
    "es": ("Creador", "Invitado", "Mencionado", "Todo", "Mejores momentos", "En sus palabras", "Habla de", "Apariciones", "Aparece con", "Compartir", "Reclamar o corregir esta página", "Resumen automático", "Habla sobre todo de", "Aparece en temas de", "episodios", "Foto", "Imagen", "Participó en este episodio", "Mencionado en este episodio", "Deporte", "Crímenes reales"),
    "pt": ("Criador", "Convidado", "Mencionado", "Tudo", "Melhores momentos", "Em suas palavras", "Fala sobre", "Aparições", "Aparece com", "Compartilhar", "Reivindicar ou corrigir esta página", "Resumo automático", "Fala principalmente sobre", "Aparece em temas de", "episódios", "Foto", "Imagem", "Participou deste episódio", "Mencionado neste episódio", "Esporte", "Crimes reais"),
    "nl": ("Maker", "Gast", "Genoemd", "Alles", "Beste momenten", "In eigen woorden", "Praat over", "Optredens", "Te horen met", "Delen", "Deze pagina claimen of corrigeren", "Automatische samenvatting", "Praat vooral over", "Komt voor bij", "afleveringen", "Foto", "Afbeelding", "Deed mee aan deze aflevering", "Genoemd in deze aflevering", "Sport", "True crime"),
    "ja": ("クリエイター", "ゲスト", "言及", "すべて", "ベストシーン", "本人の言葉", "よく話すテーマ", "出演一覧", "共演者", "共有", "このページの申請・修正", "自動要約", "主な話題", "登場する話題", "エピソード", "写真", "画像", "このエピソードに出演", "このエピソードで言及", "スポーツ", "実録犯罪"),
    "zh": ("創作者", "來賓", "被提及", "全部", "精彩時刻", "原話摘錄", "談論主題", "出現紀錄", "共同出現", "分享", "認領或更正此頁面", "自動摘要", "主要談論", "出現於以下主題", "集", "照片", "圖片", "參與了本集", "本集提及", "體育", "真實犯罪"),
    "ko": ("크리에이터", "게스트", "언급", "전체", "명장면", "직접 한 말", "주로 다루는 주제", "출연 목록", "함께 출연", "공유", "이 페이지 소유 확인 또는 수정", "자동 요약", "주로 이야기하는 주제", "등장하는 주제", "에피소드", "사진", "이미지", "이 에피소드에 참여", "이 에피소드에서 언급", "스포츠", "실화 범죄"),
    "sv": ("Kreatör", "Gäst", "Omnämnd", "Alla", "Bästa ögonblicken", "Med egna ord", "Pratar om", "Medverkan", "Hörs med", "Dela", "Gör anspråk på eller rätta sidan", "Automatisk sammanfattning", "Pratar mest om", "Förekommer i ämnena", "avsnitt", "Foto", "Bild", "Medverkade i avsnittet", "Omnämnd i avsnittet", "Sport", "True crime"),
    "no": ("Skaper", "Gjest", "Omtalt", "Alle", "Beste øyeblikk", "Med egne ord", "Snakker om", "Opptredener", "Høres med", "Del", "Gjør krav på eller rett siden", "Automatisk sammendrag", "Snakker mest om", "Dukker opp i temaene", "episoder", "Foto", "Bilde", "Deltok i denne episoden", "Omtalt i denne episoden", "Sport", "True crime"),
    "fi": ("Tekijä", "Vieras", "Mainittu", "Kaikki", "Parhaat hetket", "Omin sanoin", "Puhuu aiheista", "Esiintymiset", "Esiintyy yhdessä", "Jaa", "Lunasta tai korjaa sivu", "Automaattinen tiivistelmä", "Puhuu eniten aiheista", "Esiintyy aiheissa", "jaksoa", "Kuva", "Kuva", "Osallistui tähän jaksoon", "Mainittu tässä jaksossa", "Urheilu", "True crime"),
}
T = {lang: dict(zip(KEYS, row)) for lang, row in _ROWS.items()}


def topic(he_name, english, lang):
    if lang == "he":
        return he_name
    if lang == "en":
        return english
    return T[lang].get(english) or pawed_i18n.lookup(english, lang) or english


def profile_lang(p, cards):
    """The language of the shows they make; for others, of the episodes they were on."""
    for keep in (lambda a: a["role"] == "creator", lambda a: a["role"] != "mentioned", lambda a: True):
        seen = [re.split("[-_]", ((cards.get(a.get("vid")) or {}).get("lang") or "").lower())[0] for a in p["apps"] if keep(a)]
        seen = ["he" if x == "iw" else x for x in seen if x]
        if seen:
            top = max(seen, key=seen.count)
            return top if top in T else "en"
    return "en"


def native_name(p, lang, quotes, labels):
    """The name as its own language writes it; "" when we do not hold it. Never transliterated here."""
    if lang == "he":
        return p.get("he") or ""
    if lang not in ("ja", "zh", "ko"):
        return p.get("en") or ""
    if labels.get(lang):
        return labels[lang]
    names = []
    for q in quotes:                                             # the edition's own speaker line, the most usual spelling
        name = re.split(r"[,(\u3001\uff0c\uff08\u2013\u2014]| - ", q.get("speaker_" + lang) or "")[0].strip()
        if q.get("edition") and name and not any("a" <= c.lower() <= "z" for c in name) and len(name) <= 30:
            names.append(name)
    if names:
        return max(names, key=names.count)
    return ""
