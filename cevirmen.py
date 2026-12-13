"""Çeviri motoru (EN -> TR) - v10.6
- Alt yazılar (prio=0) gecikme kapısını (MIN_GAP) atlayarak doğrudan anlık çevrilir.
- Google GTX bağlantısı HTTP Keep-Alive ile açık tutulur (~0.08s yanıt).
- Ücretsiz modda oyun/argo terimleri ve yanlış çevrilen kalıplar (redneck, haul ass, shut the fuck up,
  Barrels, Magazines, Longarms, Withdraw, Deposit, Loadout, Vapid vb.) doğal Türkçeye çevrilir.
- Gemini / Claude modunda menü ve arayüz satırları tek istekte toplu (batch) çevrilir.
- Zaten Türkçe olan metinler çeviri servisine gönderilmeden atlanır.
"""
import difflib
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

HERE = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(HERE, "ceviri_log.txt")
_log_lock = threading.Lock()
_t0 = time.time()


def log(msg):
    """Kayıt dosyasına bir satır yazar (ceviri_log.txt). Her açılışta sıfırlanır, 2 MB'ı geçmez."""
    try:
        with _log_lock:
            if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2_000_000:
                return
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"{time.time() - _t0:8.2f} {msg}\n")
    except Exception:
        pass


try:
    open(LOG_PATH, "w", encoding="utf-8").write("Anlik Ceviri kaydi - saniye | olay\n")
except Exception:
    pass

KEY_PATH = os.path.join(HERE, "anahtar.txt")


def _read_key_file(base_path):
    """Hem 'dosya.txt' hem de Windows gizli uzantı hatası olan 'dosya.txt.txt' dosyasını okur."""
    for p in (base_path, base_path + ".txt"):
        if os.path.exists(p):
            try:
                lines = [l.strip() for l in open(p, encoding="utf-8-sig").read().splitlines()
                         if l.strip() and not l.strip().startswith("#")]
                if lines:
                    return lines
            except Exception:
                pass
    return []


def _load_key():
    """anahtar.txt: 1. satır API anahtarı, (isteğe bağlı) 2. satır model adı."""
    lines = _read_key_file(KEY_PATH)
    key = lines[0] if lines else ""
    if key.startswith("BURAYA"):
        key = ""
    return key, (lines[1] if len(lines) > 1 else "claude-haiku-5-5")


_KEY, _MODEL = _load_key()
GEMINI_PATH = os.path.join(HERE, "gemini_anahtar.txt")


def _load_gemini():
    """gemini_anahtar.txt: 1. satır anahtar, (isteğe bağlı) 2. satır model adı."""
    lines = _read_key_file(GEMINI_PATH)
    key = lines[0] if lines else ""
    if key.startswith("BURAYA"):
        key = ""
    return key, (lines[1] if len(lines) > 1 else "")


def reload_keys():
    """Anahtar dosyalarını çalışma sırasında yeniden okur."""
    global _KEY, _MODEL, _GKEY, _GMODEL
    _KEY, _MODEL = _load_key()
    _GKEY, _GMODEL = _load_gemini()
    _gmodel_cache[0] = ""
    _gmodel_list.clear()
    _gmodel_blocked.clear()
    _gmodel_dead.clear()


def save_api_key(which, key_text):
    """Panelden girilen API anahtarını doğrudan dosyaya kaydedip anında etkinleştirir."""
    path = GEMINI_PATH if which == "gemini" else KEY_PATH
    with open(path, "w", encoding="utf-8") as f:
        f.write(key_text.strip() + "\n")
    reload_keys()


_GKEY, _GMODEL = _load_gemini()
if _KEY.startswith("BURAYA"):
    _KEY = ""
_mode = ["ucretsiz"]        # ucretsiz | gemini | claude  (panelden canlı değiştirilir)
LLM_NAMES = ("Claude", "Gemini")
_hist = []                  # son alt yazılar (LLM'e bağlam olarak verilir)
_hist_lock = threading.Lock()
SKIP = "\x00SKIP"
_custom_prompt = [""]       # Kullanıcının panelden girebildiği isteğe bağlı ek talimat

MEMORY_PATH = os.path.join(HERE, "hafiza.json")
PATCHES_DIR = os.path.join(HERE, "yamalar")
_disk_mem = {}              # normalize_anahtar -> Türkçe çeviri (kalıcı 0ms hafıza)
_patch_mem = {}             # normalize_anahtar -> Türkçe çeviri (yamalar/ klasörü, 0ms)
_mem_lock = threading.Lock()
_mem_dirty = [False]
_mem_last_save = [0.0]
_MEM_MAX = 15000


def _mem_key(text):
    return re.sub(r"\s+", " ", text.strip().lower())


def _load_patches():
    """yamalar/ klasöründeki .json ve .txt (TAB veya || ayrılmış) hazır çevirileri 0ms hafızaya yükler."""
    loaded = 0
    if not os.path.isdir(PATCHES_DIR):
        return
    for fn in sorted(os.listdir(PATCHES_DIR)):
        fp = os.path.join(PATCHES_DIR, fn)
        if not os.path.isfile(fp) or fn.lower() == "oku.txt":
            continue
        low = fn.lower()
        try:
            if low.endswith(".json"):
                data = json.load(open(fp, encoding="utf-8-sig"))
                if isinstance(data, dict):
                    for k, v in data.items():
                        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip():
                            _patch_mem[_mem_key(k)] = v.strip()
                            loaded += 1
            elif low.endswith(".txt"):
                for ln in open(fp, encoding="utf-8-sig").read().splitlines():
                    ln = ln.strip()
                    if not ln or ln.startswith("#"):
                        continue
                    sep = "||" if "||" in ln else ("\t" if "\t" in ln else None)
                    if sep:
                        k, v = ln.split(sep, 1)
                        if k.strip() and v.strip():
                            _patch_mem[_mem_key(k)] = v.strip()
                            loaded += 1
        except Exception as e:
            log(f"YAMA OKUMA HATA [{fn}]: {str(e)[:80]}")
    if loaded:
        log(f"HAZIR YAMA YUKLENDI: {loaded} satir")


def _load_memory():
    """Önceki oturumlardan kalan kalıcı hafiza.json dosyasını yükler."""
    if not os.path.exists(MEMORY_PATH):
        return
    try:
        data = json.load(open(MEMORY_PATH, encoding="utf-8"))
        if isinstance(data, dict):
            with _mem_lock:
                for k, v in data.items():
                    if isinstance(k, str) and isinstance(v, str) and k and v:
                        _disk_mem[k] = v
            log(f"KALICI HAFIZA YUKLENDI: {len(_disk_mem)} satir")
    except Exception:
        pass


def _save_memory_if_needed(force=False):
    now = time.time()
    if not _mem_dirty[0]:
        return
    if not force and (now - _mem_last_save[0]) < 10.0:
        return
    with _mem_lock:
        if len(_disk_mem) > _MEM_MAX:
            for k in list(_disk_mem.keys())[:len(_disk_mem) - _MEM_MAX]:
                del _disk_mem[k]
        snap = dict(_disk_mem)
        _mem_dirty[0] = False
        _mem_last_save[0] = now
    try:
        tmp = MEMORY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, MEMORY_PATH)
    except Exception:
        pass


def _remember(text, out):
    if not out or not out.strip():
        return
    k = _mem_key(text)
    if len(k) < 3 or k == _mem_key(out):
        return
    # Bariz bozuk OCR çöplerini kalıcı hafızaya yazma
    if re.search(r"[€ßåäöüéæø»«\\{}~_@]", text):
        return
    with _mem_lock:
        if _disk_mem.get(k) != out.strip():
            _disk_mem[k] = out.strip()
            _mem_dirty[0] = True
    _save_memory_if_needed()


def set_custom_prompt(text):
    """Gemini / Claude için isteğe bağlı ek çeviri talimatını günceller."""
    t = (text or "").strip()[:400]
    if t != _custom_prompt[0]:
        _custom_prompt[0] = t
        with _cv:
            cache.clear()
        log(f"EK TALIMAT GUNCELLENDI: {t[:80]!r}")


def _effective_system_prompt():
    if _custom_prompt[0]:
        return SYSTEM_PROMPT + "\n\nAdditional user instruction:\n" + _custom_prompt[0]
    return SYSTEM_PROMPT


_load_patches()
_load_memory()


def has_llm():
    return (_mode[0] == "gemini" and bool(_GKEY)) or (_mode[0] == "claude" and bool(_KEY))


def set_mode(mode):
    """Çeviri kaynağını değiştirir. Anahtar dosyaları yeniden okunur ve eski önbellek temizlenir."""
    reload_keys()
    mode = mode if mode in ("ucretsiz", "gemini", "claude") else "ucretsiz"
    with _cv:
        _mode[0] = mode
        cache.clear()
        _failed.clear()
        _queue.clear()
        _pending.clear()
    _blocked.clear()
    _fails.clear()
    _gmodel_blocked.clear()
    note = ""
    if mode == "gemini" and not _GKEY:
        note = "gemini_anahtar.txt yok/boş: şimdilik ücretsiz servisler kullanılıyor"
    if mode == "claude" and not _KEY:
        note = "anahtar.txt yok/boş: şimdilik ücretsiz servisler kullanılıyor"
    status["error"] = ""
    status["note"] = note
    status["backend"] = ""
    log(f"MOD DEGISTI: {mode} {note}")


# ---- Türkçe metin algılama (zaten Türkçe olan yazıları API'ye göndermemek için) ----
_TR_ONLY_CHARS = set("ğĞşŞıİ")
_TR_DIACRITICS = set("çÇöÖüÜ")
_TR_WORDS = {
    "ve", "bir", "bu", "için", "icin", "ile", "olan", "gibi", "videoda", "yeni",
    "belgesi", "dosya", "dosyalar", "ekran", "kaydedildi", "panoya", "klasör",
    "ayarlar", "tamamen", "nerede", "falan", "filan", "sesler", "oyun", "geri",
    "ara", "sola", "sağa", "kapat", "aç", "taslak", "alıntı", "alinti", "metin",
    "zengin", "görüntüyü", "işaretlemek", "paylaşmak", "tarayıcı", "istemcisi",
    "projeler", "vokaller", "biten", "alınacak", "alinacak", "prova", "provası",
    "masaüstü", "başlat", "çıkış", "devam", "tamam", "indir", "indirme", "yerel",
    "giriş", "giris", "resimler", "videolar", "çeviri", "ceviri", "sözleri",
    "hassas", "sarma", "yukarı", "yukari", "ekranı", "ekrani",
    "kupalar", "oyuna", "ilerlemenizi", "takip", "edin", "hedefleri", "goruntule",
    "fazlasini", "kesfet", "mevcut", "etkinlik", "medya", "icerikleri", "aile",
    "ebeveyn", "kontrolleri", "tarih", "saat", "uzaktan", "oynama", "sistem",
    "yazilimi", "tasarrufu", "ekrandan", "yakinlardaki", "baglantilar", "araniyor",
    "kontrol", "ediliyor", "merkezine", "kullanicilar", "erisilebilirlik", "iptal",
    "tam", "cik", "çık", "guc", "güç", "daha", "yeni", "ipuclari", "var", "seqenekler", "araci", "oyunculu", "yapma", "etkinlikler", "hikaye", "oyunlarinizdan", "resmi", "haberler",
}
_EN_STRONG = {
    "the", "and", "you", "that", "this", "with", "for", "from", "your", "have",
    "are", "was", "not", "but", "what", "when", "where", "who", "how", "can",
    "will", "press", "hold", "use", "open", "close", "exit", "back", "continue",
    "resume", "settings", "map", "menu", "play", "start", "stop", "skip",
    "grab", "take", "get", "go", "see", "look", "find", "collect", "shoot",
    "aim", "run", "jump", "climb", "sprint", "stay", "down", "here", "there",
}


def is_turkish(text):
    """Metin zaten Türkçe mi? (Türkçe harfler veya Türkçe kelimelerden anlaşılır)."""
    t = text.strip()
    if not t:
        return False
    words = [w.lower() for w in re.findall(r"[A-Za-zçÇğĞıİöÖşŞüÜ]+", t)]
    if not words:
        return False
    en_hits = sum(1 for w in words if w in _EN_STRONG)
    tr_hits = sum(1 for w in words if w in _TR_WORDS)
    has_tr_only = any(c in _TR_ONLY_CHARS for c in t)
    has_tr_dia = any(c in _TR_DIACRITICS for c in t)

    if has_tr_only and en_hits == 0:
        return True
    if tr_hits >= 2 and tr_hits > en_hits:
        return True
    if len(words) <= 2 and tr_hits >= 1 and en_hits == 0:
        return True
    if has_tr_dia and tr_hits >= 1 and en_hits == 0:
        return True
    return False


cache = {}
status = {"backend": "", "error": "", "queue": 0}
_blocked = {}        # servis adı -> bu zamana kadar atla
_fails = {}          # servis adı -> üst üste hata sayısı
_failed = {}         # metin -> bu zamana kadar tekrar deneme
_queue = []          # [öncelik, sıra, metin, tür]  (öncelik 0 = alt yazı, 1 = arayüz)
_pending = set()
_cv = threading.Condition()
_gate = threading.Lock()
_next = [0.0]
_seq = [0]
_started = [False]

MIN_GAP = 0.08       # yalnızca arayüz (prio=1) istekleri arası aralık; alt yazılar (prio=0) beklemez
MAX_QUEUE = 30
WORKERS = 4
BATCH_MAX = 8        # Gemini/Claude toplu menü çevirisi üst sınırı

_tls = threading.local()


def _get_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8"))


def _google_gtx(text):
    path = "/translate_a/single?" + urllib.parse.urlencode(
        {"client": "gtx", "sl": "en", "tl": "tr", "dt": "t", "q": text})
    headers = {"User-Agent": UA, "Connection": "keep-alive"}
    for attempt in range(2):
        conn = getattr(_tls, "gtx_conn", None)
        if conn is None:
            conn = http.client.HTTPSConnection("translate.googleapis.com", timeout=4)
            _tls.gtx_conn = conn
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"HTTP Error {resp.status}")
            data = json.loads(raw.decode("utf-8"))
            return "".join(seg[0] for seg in data[0] if seg and seg[0])
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            _tls.gtx_conn = None
            if attempt == 1:
                raise


def _google_clients5(text):
    """İkinci hızlı Google Translate uç noktası (Keep-Alive, gtx 429 verirse yedek)."""
    path = "/translate_a/t?" + urllib.parse.urlencode(
        {"client": "dict-chrome-ex", "sl": "en", "tl": "tr", "q": text})
    headers = {"User-Agent": UA, "Connection": "keep-alive"}
    for attempt in range(2):
        conn = getattr(_tls, "c5_conn", None)
        if conn is None:
            conn = http.client.HTTPSConnection("clients5.google.com", timeout=3.5)
            _tls.c5_conn = conn
        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status != 200:
                raise RuntimeError(f"HTTP Error {resp.status}")
            data = json.loads(raw.decode("utf-8"))
            if isinstance(data, list) and data:
                first = data[0]
                if isinstance(first, list) and first:
                    return str(first[0])
                if isinstance(first, str):
                    return first
            raise RuntimeError("clients5 beklenmeyen yanıt")
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            _tls.c5_conn = None
            if attempt == 1:
                raise


def _mymemory(text):
    url = "https://api.mymemory.translated.net/get?" + urllib.parse.urlencode(
        {"q": text, "langpair": "en|tr"})
    data = _get_json(url)
    out = data["responseData"]["translatedText"]
    if str(data.get("responseStatus")) != "200" or "MYMEMORY WARNING" in out.upper():
        raise RuntimeError("MyMemory günlük sınır/hata")
    return out


def _deep_google(text):
    from deep_translator import GoogleTranslator
    return GoogleTranslator(source="en", target="tr").translate(text)


SYSTEM_PROMPT = """You are the localization engine of a live on-screen translation overlay for Turkish players playing English PC and console video games (action, open-world, RPG, adventure, shooter, story-driven games). You translate English game text into natural, colloquial Turkish, exactly as a professional Turkish game localizer would: the way native Turkish speakers really talk, never word-for-word.

Rules:
- Use everyday spoken Turkish. Example: "Can I get a coffee?" -> "Bir kahve alabilir miyim?" (never "Kahve almak"). Choose idioms, politeness and register that fit the speaker and situation.
- Keep each character's tone, slang and swearing at the same intensity. Use natural Turkish profanity; never soften, censor or moralize.
- Names of characters, places, brands, vehicle makes and businesses stay as they are ("coffee shop" in dialogue is "kafe" or "kahveci", whichever sounds natural).
- HUD prompts, action hints, menu labels and tutorial hints: short, crisp game-UI Turkish in imperative or noun form ("Nişan almak için basılı tut", "Zıpla", "Merkezle", "İlerleme", "Nakit"); use the imperative ("Zıpla", "Dur", "Bas"), never the infinitive ("Zıplamak", "Durmak", "Basmak").
- The text comes from imperfect OCR. Silently repair obvious OCR mistakes (dropped or swapped letters, stray symbols, merged words) using the context.
- Subtitles must be quickly readable: keep the Turkish about as short as the English.
- Output ONLY the Turkish translation. No quotes, no explanations, no notes.
- NEVER output any non-Latin or non-Turkish script characters (no Bengali, Cyrillic, Arabic, Chinese, Hindi, etc.). Always write 100% pure Turkish Latin script.
- Text types: SUBTITLE = spoken dialogue (always translate; previous lines are given only as context, do not translate them). HUD = on-screen prompt, button label, menu item or objective. NOTE = a document, note, journal entry, codex or phone message: translate fully and faithfully.
- For HUD and NOTE only: if the text is clearly NOT interface text but part of the game world or OCR noise (street signs, shop signs, billboards, posters, license plates, clothing prints, graffiti, vehicle markings, YouTube/video titles, meaningless fragments), output exactly [SKIP]."""

BATCH_SYSTEM_PROMPT = """You are the localization engine of a live on-screen translation overlay for Turkish players playing English video games.
You will receive a JSON object mapping string IDs ("0", "1", ...) to objects {"type": "HUD"|"NOTE", "text": "..."}.
Translate each item into natural Turkish game-UI / localization language:
- HUD items: short, crisp game-UI Turkish (imperative for actions like "Zıpla", "Dur", "Bas", "Merkezle", never infinitives like "Durmak"; natural nouns for tabs/menus like "İlerleme", "Özet", "Nakit").
- NOTE items: full, natural Turkish for descriptions, phone messages, notes, codex entries.
- Silently repair obvious OCR typos using context.
- Keep proper names (characters, places, brands) as they are.
- If an item is clearly in-world background noise (street signs, billboards, posters, graffiti, YouTube titles, meaningless fragments), output "[SKIP]" for that ID.
- Respond with ONLY a valid JSON object mapping each exact string ID to its Turkish string (or "[SKIP]"). No markdown, no explanations."""


def _push_hist(text):
    with _hist_lock:
        _hist.append(text)
        del _hist[:-6]


def _get_hist():
    with _hist_lock:
        return list(_hist[-4:])


def _parse_batch_json(raw):
    s = raw.strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    m = re.search(r"\{.*\}", s, re.S)
    if m:
        s = m.group(0)
    data = json.loads(s)
    if not isinstance(data, dict):
        raise ValueError("Toplu yanıt sözlük değil")
    return {str(k): str(v).strip() for k, v in data.items() if v is not None}


def _claude(text, kind="hud"):
    kind = kind if kind in ("sub", "hud", "note") else "hud"
    label = {"sub": "SUBTITLE", "hud": "HUD", "note": "NOTE"}[kind]
    ctx = ""
    if kind == "sub":
        h = _get_hist()
        if h:
            ctx = "Previous subtitle lines (context only):\n" + "\n".join(h) + "\n\n"
    body = json.dumps({
        "model": _MODEL, "max_tokens": 400, "temperature": 0.3,
        "system": _effective_system_prompt(),
        "messages": [{"role": "user", "content": f"{ctx}TYPE: {label}\nTEXT:\n{text}"}],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": _KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:150]
        except Exception:
            pass
        raise RuntimeError(f"HTTP Error {e.code}: {detail}")
    out = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    if not out:
        raise RuntimeError("Claude boş yanıt verdi")
    if "[SKIP]" in out:
        return text if kind == "sub" else SKIP
    return out


def _claude_batch(items):
    payload = {str(i): {"type": ("NOTE" if k == "note" else "HUD"), "text": t}
               for i, (t, k) in enumerate(items)}
    body = json.dumps({
        "model": _MODEL, "max_tokens": 1000, "temperature": 0.2,
        "system": BATCH_SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
    }).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body,
        headers={"x-api-key": _KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:150]
        except Exception:
            pass
        raise RuntimeError(f"HTTP Error {e.code}: {detail}")
    out = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text").strip()
    return _parse_batch_json(out)


_gmodel_cache = [""]
_gmodel_list = []           # 429/503 rotasyonu için tüm erişilebilir ücretsiz Flash modelleri
_gmodel_blocked = {}        # model_adı -> bu zamana kadar atla (her modelin kotası ayrı!)
_gmodel_dead = set()        # 404 veren modeller oturum boyunca bir daha denenmez


def _gemini_get_models():
    """Erişilebilir tüm Flash modellerini hız ve ayrı kota havuzuna göre sıralı döndürür."""
    if _GMODEL:
        return [_GMODEL]
    if _gmodel_list:
        return list(_gmodel_list)
    req = urllib.request.Request(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
        headers={"x-goog-api-key": _GKEY, "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.loads(r.read().decode("utf-8"))
    names = [m["name"].split("/")[-1] for m in data.get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    bad = ("image", "tts", "audio", "live", "embed", "thinking", "robotics", "computer", "exp")
    ok_names = [n for n in names if "flash" in n and not any(x in n for x in bad)]
    preferred = [
        "gemini-flash-lite-latest",
        "gemini-3.1-flash-lite-preview",
        "gemini-3-flash-preview",
        "gemini-flash-latest",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
    ]
    ordered = [m for m in preferred if m in ok_names]
    for n in sorted(ok_names, reverse=True):
        if n not in ordered:
            ordered.append(n)
    if not ordered:
        raise RuntimeError("Gemini anahtarıyla kullanılabilir flash modeli bulunamadı")
    _gmodel_list[:] = ordered
    _gmodel_cache[0] = ordered[0]
    log(f"GEMINI MODEL HAVUZU ({len(ordered)} model): {ordered}")
    return list(ordered)


def _gemini_pick_model():
    return _gemini_get_models()[0]


def _has_foreign_script(text):
    """Türkçe/Latin alfabesi dışı (Bengalce, Kiril, Arapça, Çince vb.) garip karakter sızıntısı var mı?"""
    return any(c.isalpha() and ord(c) > 0x024F for c in text)


_g_thinking_ok = [True]


def _gemini_post(path, body, timeout=3.4):
    """Gemini API için kalıcı HTTPS (Keep-Alive) bağlantısı.
    Eski/kopuk soketlerde anında yeniler; gerçek zamanlı alt yazı için 3.4s zaman aşımı uygular."""
    headers = {
        "x-goog-api-key": _GKEY,
        "content-type": "application/json",
        "User-Agent": UA,
        "Connection": "keep-alive",
    }
    for attempt in range(2):
        conn = getattr(_tls, "gemini_conn", None)
        last_ts = getattr(_tls, "gemini_last", 0.0)
        if conn is not None and (time.time() - last_ts) > 12.0:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
            _tls.gemini_conn = None
        reused = conn is not None
        if conn is None:
            conn = http.client.HTTPSConnection("generativelanguage.googleapis.com", timeout=timeout)
            _tls.gemini_conn = conn
        try:
            conn.request("POST", path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            _tls.gemini_last = time.time()
        except Exception as exc:
            try:
                conn.close()
            except Exception:
                pass
            _tls.gemini_conn = None
            # Yalnızca eski soket koptuysa hemen tekrar dene; gerçek zaman aşımında bekletmeden düş
            if attempt == 0 and reused and "timed out" not in str(exc).lower():
                continue
            raise
        if resp.status != 200:
            detail = raw.decode("utf-8", "ignore")[:180]
            if resp.status == 404:
                _gmodel_cache[0] = ""
            if resp.status >= 500:
                try:
                    conn.close()
                except Exception:
                    pass
                _tls.gemini_conn = None
            raise RuntimeError(f"HTTP Error {resp.status}: {detail}")
        return json.loads(raw.decode("utf-8"))


def _gemini(text, kind="hud"):
    kind = kind if kind in ("sub", "hud", "note") else "hud"
    label = {"sub": "SUBTITLE", "hud": "HUD", "note": "NOTE"}[kind]
    ctx = ""
    if kind == "sub":
        h = _get_hist()
        if h:
            ctx = "Previous subtitle lines (context only):\n" + "\n".join(h) + "\n\n"
    models = _gemini_get_models()
    cats = ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
            "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": _effective_system_prompt()}]},
        "contents": [{"role": "user", "parts": [{"text": f"{ctx}TYPE: {label}\nTEXT:\n{text}"}]}],
        "generationConfig": {"temperature": 0.25, "maxOutputTokens": 260},
        "safetySettings": [{"category": c, "threshold": "BLOCK_NONE"} for c in cats],
    }).encode("utf-8")
    now_m = time.time()
    avail = [m for m in models if m not in _gmodel_dead and _gmodel_blocked.get(m, 0) <= now_m]
    if not avail:
        raise RuntimeError("HTTP Error 429: Tüm Gemini modelleri geçici kota beklemesinde")
    last_err = None
    t_start = time.time()
    for model in avail:
        if time.time() - t_start > 4.0:
            break
        try:
            data = _gemini_post(f"/v1beta/models/{model}:generateContent", body, timeout=(3.2 if kind == "note" else 2.3))
            parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
            out = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
            if not out:
                raise RuntimeError("Gemini boş yanıt verdi " + str(data.get("promptFeedback", ""))[:80])
            if "[SKIP]" in out:
                return text if kind == "sub" else SKIP
            if model != _gmodel_cache[0]:
                log(f"GEMINI MODEL GECISI: {_gmodel_cache[0]} -> {model}")
                _gmodel_cache[0] = model
            return out
        except Exception as e:
            msg = str(e)
            last_err = e
            if "404" in msg:
                _gmodel_dead.add(model)
                log(f"GEMINI MODEL 404 [{model}] -> oturumdan kalici cikarildi")
                continue
            elif "429" in msg:
                _gmodel_blocked[model] = time.time() + 90
                log(f"GEMINI MODEL 429 [{model}] -> 90s atlanip sonraki modele geciliyor")
                continue
            elif "503" in msg or "400" in msg:
                _gmodel_blocked[model] = time.time() + 25
                log(f"GEMINI MODEL HATA [{model}] {msg[:60]} -> sonraki modele geciliyor")
                continue
            elif "timed out" in msg.lower() or "timeout" in msg.lower():
                _gmodel_blocked[model] = time.time() + 18
                log(f"GEMINI MODEL TIMEOUT [{model}] -> 18s atlanip sonraki modele geciliyor")
                continue
            raise
    raise last_err or RuntimeError("HTTP Error 429: Gemini model rotasyonu tükendi")


def _gemini_batch(items):
    model = _gemini_pick_model()
    payload = {str(i): {"type": ("NOTE" if k == "note" else "HUD"), "text": t}
               for i, (t, k) in enumerate(items)}
    cats = ("HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
            "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")
    body = json.dumps({
        "systemInstruction": {"parts": [{"text": BATCH_SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1200, "responseMimeType": "application/json"},
        "safetySettings": [{"category": c, "threshold": "BLOCK_NONE"} for c in cats],
    }).encode("utf-8")
    data = _gemini_post(f"/v1beta/models/{model}:generateContent", body, timeout=12)
    parts = (data.get("candidates") or [{}])[0].get("content", {}).get("parts", [])
    out = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    return _parse_batch_json(out)


_edge_tok = ["", 0.0]


def _edge(text):
    if not _edge_tok[0] or time.time() > _edge_tok[1]:
        req = urllib.request.Request("https://edge.microsoft.com/translate/auth", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=5) as r:
            _edge_tok[0] = r.read().decode("utf-8").strip()
            _edge_tok[1] = time.time() + 480
    body = json.dumps([{"Text": text}]).encode("utf-8")
    req = urllib.request.Request(
        "https://api.cognitive.microsofttranslator.com/translate?api-version=3.0&from=en&to=tr",
        data=body, headers={"Authorization": "Bearer " + _edge_tok[0],
                            "Content-Type": "application/json", "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        _edge_tok[0] = ""
        raise
    return data[0]["translations"][0]["text"]


def _lingva(text):
    url = "https://lingva.ml/api/v1/en/tr/" + urllib.parse.quote(text, safe="")
    return _get_json(url)["translation"]


BACKENDS = [
    ("Google (clients5)", _google_clients5),
    ("Google (gtx)", _google_gtx),
    ("MyMemory", _mymemory),
    ("Google (deep-translator)", _deep_google),
]


def _active_llm_name():
    if _mode[0] == "gemini" and _GKEY:
        return "Gemini"
    if _mode[0] == "claude" and _KEY:
        return "Claude"
    return ""


def _llm_ready_for(kind, text=""):
    """Hibrit mod: Diyalog alt yazıları (sub) ve uzun telefon/not metinleri (note) LLM'e gider;
    kısa menü/HUD etiketleri 0.07 sn'lik sözlük + Google ile anında ve kotasız çevrilir."""
    if kind not in ("sub", "note"):
        return False
    if kind == "note" and text and len(text.split()) < 4:
        return False
    name = _active_llm_name()
    return bool(name) and (_blocked.get(name, 0) <= time.time())


def _backends(kind="hud", text=""):
    first = []
    use_llm = (kind == "sub") or (kind == "note" and len(text.split()) >= 4)
    if use_llm:
        if _mode[0] == "gemini" and _GKEY:
            first = [("Gemini", _gemini)]
        elif _mode[0] == "claude" and _KEY:
            first = [("Claude", _claude)]
    return first + BACKENDS


# Ücretsiz servisler (Google/Edge...) için genişletilmiş oyun arayüzü + diyalog sözlüğü
_PHRASES = {
    # Diyalog kalıpları
    "okay": "Tamam.", "ok": "Tamam.", "alright": "Pekâlâ.", "copy": "Anlaşıldı.", "copy that": "Anlaşıldı.",
    "yep copy that": "Evet, anlaşıldı.", "no fuck ups": "Sakın batırma.", "hurry the fuck up": "Acele et be!",
    "get the fuck off me": "Çekil üstümden be!", "what the fuck": "Ne oluyor lan?", "what the hell": "Ne oluyor?",
    "stay down": "Yerde kal!", "hands up": "Eller yukarı!", "freeze": "Kıpırdama!", "got it": "Anladım.",
    "hang on": "Bekle biraz.", "hold on": "Bir dakika.", "never mind": "Boş ver.", "no way": "Olamaz.",
    "come on": "Hadi ama!", "watch out": "Dikkat et!", "look out": "Dikkat et!", "shut up": "Kapa çeneni!",
    "damn it": "Kahretsin!", "shit": "Kahretsin.", "ugh shit": "Ah, kahretsin.", "oh shit": "Kahretsin.",
    "will do thanks man": "Tamamdır, sağ ol dostum.", "when i get a minute sure": "Fırsat bulunca olur tabii.",
    "i gotta take a shit": "Tuvalete gitmem lazım.", "lets roll": "Hadi gidelim.",
    # Menü / HUD / silah / mağaza / banka / oyun arayüzü terimleri
    "jump": "Zıpla", "climb": "Tırman", "sprint": "Depar At", "crouch": "Çömel", "dodge": "Kaçın",
    "parry": "Savuştur", "reload": "Şarjör Değiştir", "heal": "İyileş", "aim": "Nişan Al", "shoot": "Ateş Et",
    "press": "Bas", "hold": "Basılı Tut", "use": "Kullan", "stop": "Dur", "skip": "Atla",
    "interact": "Etkileş", "loot": "Yağmala", "equip": "Kuşan", "unequip": "Çıkar", "drop": "Bırak",
    "craft": "Üret", "buy": "Satın Al", "sell": "Sat", "pay": "Öde", "rob": "Soy",
    "threaten": "Tehdit Et", "teller": "Veznedar", "cash": "Nakit", "talk": "Konuş", "greet": "Selamla",
    "exit": "Çıkış", "back": "Geri", "close": "Kapat", "open": "Aç", "cancel": "İptal", "select": "Seç",
    "confirm": "Onayla", "accept": "Kabul Et", "continue": "Devam", "resume": "Devam Et", "pause": "Duraklat",
    "settings": "Ayarlar", "options": "Seçenekler", "controls": "Kontroller", "inventory": "Envanter",
    "quests": "Görevler", "missions": "Görevler", "story": "Hikâye", "map": "Harita", "phone": "Telefon",
    "brief": "Özet", "progress": "İlerleme", "view": "Görünüm", "2d view": "2B Görünüm",
    "recenter": "Merkezle", "marker": "İşaretçi", "add marker": "İşaretçi Ekle",
    "set destination": "Hedef Belirle", "remove destination": "Hedefi Kaldır",
    "close menu": "Menüyü Kapat", "save": "Kaydet", "load": "Yükle", "new game": "Yeni Oyun",
    "main menu": "Ana Menü", "quit": "Çıkış", "dismiss": "Kapat", "inspect": "İncele",
    "scroll": "Kaydır", "send": "Gönder", "messages encrypted": "Mesajlar şifreli", "new message": "Yeni mesaj",
    "map updated": "Harita güncellendi", "grab the cash": "Parayı kap", "turn left": "Sola dön", "turn right": "Sağa dön",
    "withdraw": "Para Çek", "deposit": "Para Yatır", "stash": "Zula", "loadout": "Ekipman", "flip": "Çevir",
    "sleep": "Uyku", "damage": "Hasar", "accuracy": "İsabet", "handling": "Kullanım", "range": "Menzil",
    "barrels": "Namlular", "magazines": "Şarjörler", "longarms": "Uzun Namlulular", "sidearms": "Tabancalar",
    "muzzles suppressors": "Namlu Uçları / Susturucular", "attachments": "Eklentiler", "optics": "Dürbünler",
    "foregrips": "Ön Kabzalar", "handguards": "El Kundakları", "wraps": "Kaplamalar", "equipped": "Kuşanıldı",
    "take off": "Havalan", "accelerate": "Hızlan", "vapid": "VAPID",
    "keep right": "Sağdan git", "keep left": "Soldan git", "u turn left": "Sola U dönüşü",
    "u turn right": "Sağa U dönüşü", "restart mission": "Görevi Yeniden Başlat",
    "retry checkpoint": "Kontrol Noktasından Dene", "quit mission": "Görevden Çık",
    "load game": "Oyunu Yükle", "save game": "Oyunu Kaydet", "empty slot": "Boş Yuva",
    "call ended": "Çağrı sona erdi", "incoming call": "Gelen Çağrı",
    "crime reported": "Suç bildirildi", "heat cleared": "Aranma temizlendi",
    "health buffed": "Sağlık arttı", "focus buffed": "Odak arttı", "stamina buffed": "Dayanıklılık arttı",
    "messages": "Mesajlar", "new messages": "Yeni mesajlar", "suggested": "Önerilen",
    "reminders": "Hatırlatmalar", "drink": "İç", "apply": "Uygula", "put down": "Bırak",
    "release": "Bırak", "zoom": "Yakınlaştır", "focus": "Odak",
    "put back": "Geri koy", "hide text": "Metni gizle", "show text": "Metni göster",
    "see you there": "Orada görüşürüz", "cool see you then": "Harika, o zaman görüşürüz",
    "bachelor party": "Bekarlığa Veda Partisi", "bachelor": "Bekarlığa Veda",
    "dive": "Dal", "surface": "Yüzey", "sit": "Otur", "bartender": "Barmen",
    "order": "Sipariş Ver", "unarmed": "Silahsız", "weapons": "Silahlar",
    "items": "Eşyalar", "in hand": "Elde", "cinematic": "Sinematik",
    "markers": "İşaretçiler", "camera": "Kamera", "next image": "Sonraki Görüntü",
    "stash total": "Zula Toplamı", "marked bills": "İşaretli Banknotlar",
    "brians lockup": "Brian'ın Deposu", "lockup": "Depo", "thrift": "İkinci El",
    "get up": "Kalk", "keep off": "Uzak Dur", "undock": "Ayrıl", "dock": "Rıhtım",
    "fishing rod": "Olta", "very low": "Çok Düşük", "goods to sell": "Satılacak Mallar",
    "sleep until morning": "Sabaha Kadar Uyu", "take clothes": "Kıyafetleri Al",
    "hang bag": "Çantayı As", "lift": "Kaldır", "examine": "İncele", "turn off": "Kapat",
    "take photo": "Fotoğraf Çek", "light off": "Işık Kapalı", "light on": "Işık Açık",
    "show grid": "Izgarayı Göster", "hide grid": "Izgarayı Gizle", "selfie": "Özçekim",
    "filter": "Filtre", "gallery": "Galeri", "flash": "Flaş",
    "throw": "Fırlat", "will do": "Tamamdır", "cant wait": "Sabırsızlanıyorum",
    "reply": "Yanıtla", "call": "Ara",
}

_MAK_NOUNS = {
    "parmak", "çakmak", "ekmek", "kaymak", "ırmak", "tokmak", "yemek", "örnek",
    "emek", "gömlek", "köpek", "çiçek", "böcek", "erkek", "gerçek", "destek",
    "yedek", "bilek", "etek", "petek", "seçenek", "yetenek", "gelenek", "görenek",
}


def _norm_phrase(t):
    return re.sub(r"[^a-z0-9 ]", "", t.lower().replace("'", "")).strip()


def _pre_free(t):
    """Ücretsiz servislerin yanlış çevirdiği argo ve oyun kalıplarını net İngilizceye çevirir."""
    t = re.sub(r"\bshut the fuck up\b", "shut up", t, flags=re.I)
    t = re.sub(r"\bhurry the fuck up\b", "hurry up", t, flags=re.I)
    t = re.sub(r"\bchill the fuck out\b", "calm down", t, flags=re.I)
    t = re.sub(r"\bstick[- ]?ups?\b", "robbery", t, flags=re.I)
    t = re.sub(r"\b(?:a|the|this)\s+hold[- ]?up\b", "a robbery", t, flags=re.I)
    t = re.sub(r"\bso\s+fuckin'?\s+dope\b", "so awesome", t, flags=re.I)
    t = re.sub(r"\bkinda\s+sick\b", "pretty cool", t, flags=re.I)
    t = re.sub(r"\bwhat\s+the\s+actual\s+fuck\b", "what the hell", t, flags=re.I)
    t = re.sub(r"\bfuck[- ]?ups?\b", "screw-ups", t, flags=re.I)
    t = re.sub(r"\bwearing my lifts\b", "wearing shoe lifts", t, flags=re.I)
    t = re.sub(r"\bhaul(?:ing)?\s+ass\b", "hurry up", t, flags=re.I)
    t = re.sub(r"\brednecks?\b", "country folks", t, flags=re.I)
    t = re.sub(r"\blongarms?\b", "rifles", t, flags=re.I)
    t = re.sub(r"\btake a shit\b", "use the bathroom", t, flags=re.I)
    t = re.sub(r"\b(this|the)\s+trailer\b", r"\1 caravan", t, flags=re.I)
    t = re.sub(r"\bcopy that\b", "understood", t, flags=re.I)
    t = re.sub(r"\b(?:1\s*urn|rurn|urn)\s+(left|right)\b", r"Turn \1", t, flags=re.I)
    t = re.sub(r"\b(?:koop|meep)\s+(left|right)\b", r"Keep \1", t, flags=re.I)
    t = re.sub(r"\bturn\s+(?:loft|i-eft)\b", "Turn Left", t, flags=re.I)
    t = re.sub(r"\bheat\s+cleared\b", "wanted level cleared", t, flags=re.I)
    t = re.sub(r"\boutfit\s+heat\b", "outfit suspicion", t, flags=re.I)
    return t


def _post_free(o):
    o = re.sub(r"\bTamam,? aşkım\b", "Tamam", o)
    o = re.sub(r"\bTamam,? canım\b", "Tamam", o)
    # Google'ın zaman zaman ürettiği görünmez sıfır genişlikli boşlukları temizle
    o = o.replace("\u200b", "")
    return o


def _strip_infinitive(out):
    def _rep(m):
        full = m.group(0)
        if full.lower() in _MAK_NOUNS:
            return full
        return m.group(1)
    return re.sub(r"\b([A-Za-zçÇğĞıİöÖşŞüÜ]{2,}?)(?:mak|mek|MAK|MEK)\b", _rep, out)


def _record_error(name, msg):
    n = _fails.get(name, 0) + 1
    _fails[name] = n
    if name in LLM_NAMES and (any(c in msg for c in ("401", "403", "404")) or "API key" in msg):
        wait = 600
        msg = f"{name} anahtarı veya model adı hatalı " + msg[:80]
    elif name in LLM_NAMES and ("503" in msg or "timed out" in msg.lower() or "timeout" in msg.lower()):
        wait = min(15, 4 * n)
    elif "429" in msg or "Too" in msg:
        wait = min(300, 30 * 2 ** (n - 1))
    else:
        wait = min(45, 8 * n)
    _blocked[name] = time.time() + wait
    log(f"CEVIRI HATA [{name}] {msg[:120]} -> {wait}s atlanacak")
    return msg


def _translate_batch_llm(items):
    if not items or not has_llm():
        return {}
    if _mode[0] == "gemini" and _GKEY:
        name, fn = "Gemini", _gemini_batch
    elif _mode[0] == "claude" and _KEY:
        name, fn = "Claude", _claude_batch
    else:
        return {}
    if _blocked.get(name, 0) > time.time():
        return {}
    t1 = time.time()
    try:
        res = fn(items)
        status["backend"] = name
        status["error"] = ""
        _fails[name] = 0
        mapped = {}
        for i, (txt, _kind) in enumerate(items):
            val = res.get(str(i))
            if val is None:
                continue
            if "[SKIP]" in val:
                mapped[txt] = ""
                log(f"ATLANDI (toplu) [{name}]: {txt[:60]!r}")
            elif val.strip():
                mapped[txt] = val.strip()
        log(f"CEVIRI TOPLU OK [{name}/{len(mapped)}/{len(items)}] {time.time() - t1:.2f}s")
        return mapped
    except Exception as e:
        msg = _record_error(name, str(e))
        status["error"] = f"{name}: {msg[:150]}"
        return {}


_PROPER_SKIP = re.compile(r"^[A-Z][a-z]{2,14}$")
_COMMON_SINGLE_UI = set(_PHRASES.keys()) | {
    "health", "stamina", "armor", "ammo", "weapon", "weapons", "money", "wanted",
    "vehicle", "garage", "store", "shop", "house", "hotel", "police", "mission",
    "missions", "options", "controls", "audio", "video", "display", "graphics",
    "restart", "retry", "checkpoint", "features", "contacts", "gallery", "camera",
    "browser", "music", "radio", "notifications", "inbox", "drafts", "trash",
}


def _norm_fuzzy(s):
    return re.sub(r"[^a-z0-9 ]", "", s.lower()).strip()


def _fuzzy_cache_get(text):
    """OCR'nin 1-2 harf kaydırdığı aynı HUD/telefon metnini API'ye göndermeden önbellekten döndürür."""
    nt = _norm_fuzzy(text)
    if len(nt) < 10:
        return None
    for k, v in list(cache.items()):
        if not v:
            continue
        nk = _norm_fuzzy(k)
        if abs(len(nk) - len(nt)) > max(4, int(len(nt) * 0.14)):
            continue
        if nk == nt or difflib.SequenceMatcher(None, nt, nk).ratio() >= 0.88:
            return v
    return None


def _translate_now(text, kind="hud"):
    if is_turkish(text):
        log(f"ATLANDI (Turkce): {text[:60]!r}")
        return text
    # Tek kelimelik kişi/yer adlarını (Donnie, Brian, Cal, Joey...) MyMemory'de bozma
    if kind in ("hud", "note") and _PROPER_SKIP.match(text.strip()) and text.strip().lower() not in _COMMON_SINGLE_UI:
        return text.strip()
    if kind in ("hud", "note"):
        fhit = _fuzzy_cache_get(text)
        if fhit is not None:
            return fhit
    errors = []
    if kind in ("sub", "hud"):
        q = _PHRASES.get(_norm_phrase(text))
        suffix = ""
        if not q and kind == "hud":
            _pm = re.match(r"^(.+?)\s*(\([A-Za-z0-9./xX]+\))$", text.strip())
            if _pm:
                q = _PHRASES.get(_norm_phrase(_pm.group(1)))
                if q:
                    suffix = " " + _pm.group(2)
            if not q:
                _cleaned = re.sub(r"^[\(\[\-•*\d\s]+", "", text.strip())
                _cleaned = re.sub(r"(?:\s+(?:CD|O|0|1|2|3|X)|[\(\[,\s]+\d)$", "", _cleaned, flags=re.I).strip()
                q = _PHRASES.get(_norm_phrase(_cleaned))
                if not q and len(_cleaned) >= 5 and _cleaned[0] in "ITPO(" and _cleaned[1:].isupper():
                    q = _PHRASES.get(_norm_phrase(_cleaned[1:]))
        if q and not _llm_ready_for(kind, text):
            if text.isupper() and len(text.split()) <= 3:
                q = q.replace("i", "İ").replace("ı", "I").upper()
            q = q + suffix
            log(f"SOZLUK [{kind}]: {text[:40]!r} -> {q!r}")
            if kind == "sub":
                _push_hist(text)
            return q
    for name, fn in _backends(kind, text):
        if _blocked.get(name, 0) > time.time():
            continue
        t1 = time.time()
        try:
            out = fn(text, kind) if name in LLM_NAMES else _post_free(fn(_pre_free(text)))
            if out == SKIP:
                status["backend"] = name
                status["error"] = ""
                _fails[name] = 0
                log(f"ATLANDI (dunya yazisi/gurultu) [{name}]: {text[:60]!r}")
                return ""
            if out and out.strip():
                if _has_foreign_script(out):
                    log(f"YABANCI ALFABE SIZINTISI [{name}] atlandi: {out[:60]!r}")
                    continue
                if name not in LLM_NAMES and kind in ("sub", "hud") and len(text.split()) <= 2 and len(out.split()) <= 3:
                    out = _strip_infinitive(out)
                status["backend"] = name
                status["error"] = ""
                _fails[name] = 0
                log(f"CEVIRI OK [{name}/{kind}] {time.time() - t1:.2f}s: {text[:60]!r} -> {out[:60]!r}")
                if kind == "sub":
                    _push_hist(text)
                if not _custom_prompt[0] or kind != "sub":
                    _remember(text, out)
                return out
        except Exception as e:
            msg = _record_error(name, str(e))
            errors.append(f"{name}: {msg[:50]}")
    if errors:
        status["error"] = " | ".join(errors)[:200]
    else:
        status["error"] = "Çeviri servislerinin hepsi geçici olarak engelli, bekleniyor..."
        log("TUM SERVISLER ENGELLI")
        time.sleep(1.0)
    return None


def _loop():
    while True:
        batch = []
        with _cv:
            while not _queue:
                _cv.wait()
            _queue.sort(key=lambda q: (q[0], q[1]))
            first = _queue.pop(0)
            batch.append(first)
            if False and first[0] == 1 and has_llm():
                while _queue and len(batch) < BATCH_MAX:
                    if _queue[0][0] == 1:
                        batch.append(_queue.pop(0))
                    else:
                        break
            status["queue"] = len(_queue)

        if first[0] != 0:
            with _gate:
                wait = _next[0] - time.time()
                if wait > 0:
                    time.sleep(wait)
                _next[0] = time.time() + MIN_GAP

        if len(batch) > 1:
            items = [(it[2], it[3]) for it in batch]
            results = _translate_batch_llm(items)
            remaining = []
            for it in batch:
                txt, kind = it[2], it[3]
                if txt in results:
                    with _cv:
                        _pending.discard(txt)
                    cache[txt] = results[txt]
                else:
                    remaining.append((txt, kind))
            for txt, kind in remaining:
                out = _translate_now(txt, kind)
                with _cv:
                    _pending.discard(txt)
                if out is not None:
                    cache[txt] = out
                else:
                    _failed[txt] = time.time() + 4
        else:
            text, kind = batch[0][2], batch[0][3]
            out = _translate_now(text, kind)
            with _cv:
                _pending.discard(text)
            if out is not None:
                cache[text] = out
            else:
                _failed[text] = time.time() + 4
                time.sleep(0.2)


def _start():
    if not _started[0]:
        _started[0] = True
        for _ in range(WORKERS):
            threading.Thread(target=_loop, daemon=True).start()


def get(text, prio=1, kind=None):
    text = text.strip()
    kind = kind or ("sub" if prio == 0 else "hud")
    if len(text) < 2:
        return text
    if is_turkish(text):
        return text
    if text in cache:
        return cache[text]
    mk = _mem_key(text)
    if mk in _patch_mem:
        tr = _patch_mem[mk]
        cache[text] = tr
        return tr
    # Özel talimat boşsa veya HUD/menü ise kalıcı hafızadan 0ms döndür
    if (not _custom_prompt[0] or kind != "sub") and mk in _disk_mem:
        tr = _disk_mem[mk]
        cache[text] = tr
        return tr
    if kind in ("hud", "note"):
        fhit = _fuzzy_cache_get(text)
        if fhit is not None:
            cache[text] = fhit
            return fhit
    if _failed.get(text, 0) > time.time():
        return None
    _start()
    with _cv:
        if text in _pending:
            return None
        if prio == 0:
            for q in [q for q in _queue if q[0] == 0]:
                _queue.remove(q)
                _pending.discard(q[2])
        elif len(_queue) >= MAX_QUEUE:
            _queue.sort(key=lambda q: (q[0], q[1]))
            old = _queue.pop()
            _pending.discard(old[2])
        _seq[0] += 1
        _queue.append([prio, _seq[0], text, kind])
        _pending.add(text)
        status["queue"] = len(_queue)
        _cv.notify()
    return None


def translate(text):
    text = text.strip()
    if len(text) < 2 or is_turkish(text):
        return text
    if text in cache:
        return cache[text]
    out = _translate_now(text, "sub")
    if out is not None:
        cache[text] = out
        return out or text
    return text


def test_all(text):
    results = []
    for name, fn in BACKENDS:
        try:
            results.append((name, True, fn(text)))
        except Exception as e:
            results.append((name, False, str(e)[:150]))
        time.sleep(0.3)
    return results
