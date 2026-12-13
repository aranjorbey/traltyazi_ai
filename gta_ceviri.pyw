"""
Anlık Oyun Çevirmeni (EN -> TR) - tam otomatik (v10.6)
- Simgeler oyunun kendi görüntüsü olarak %100 dokunulmadan kalır; yazılar etrafından akar.
- Diyalog altyazı arka planı SABİT boyut ve SABİT konumdadır; yalnızca üzerindeki yazı değişir.
- Gürültülü OCR koruması: bozuk karakterli ilk kareler kilitlenmez; temiz okuma gelince tek seferde yükseltilip kilitlenir.
- BÜYÜK HARFLİ tabela/nesne etiketleri (COLLECTION, WRENCH, KNIFE vb.) diyalog altyazısına karışmaz.
- Gerçek diyalog cümleleri gün batımı/kırmızı arka planda yanlışlıkla ipucu satırı sanılıp kesilmez.
Kısayollar: F6 = not/telefon modu (tüm ekranı oku) | F8 = çeviriyi aç/kapa | F9 = alt yazıyı aç/kapa | F10 = çıkış
"""
import ctypes
import os
import sys
import threading
import difflib
import re
import time
import traceback
import statistics
from collections import deque
import tkinter as tk
import tkinter.font as tkfont
from ctypes import wintypes
from tkinter import ttk
from PIL import ImageChops, ImageFilter, ImageOps
from concurrent.futures import ThreadPoolExecutor

try:
    import mss
    import winocr
    from PIL import Image
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import cevirmen
except Exception:
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hata.txt"), "a", encoding="utf-8") as _f:
        _f.write(traceback.format_exc() + "\n")
    ctypes.windll.user32.MessageBoxW(
        0, "Gerekli paketler yuklenemedi. TANI.bat dosyasini calistirip sonucu bana gonderin.",
        "Anlik Ceviri", 0x10)
    raise SystemExit

ctypes.windll.shcore.SetProcessDpiAwareness(2)
user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
try:
    kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x4000)  # BELOW_NORMAL
except Exception:
    pass

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsIconic.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.GetForegroundWindow.restype = wintypes.HWND
WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

VK_F6, VK_F7, VK_F8, VK_F9, VK_F10 = 0x75, 0x76, 0x77, 0x78, 0x79
TRANSPARENT = "#010101"
HOLD_SECONDS = 1.6
HERE = os.path.dirname(os.path.abspath(__file__))
SETTINGS = os.path.join(HERE, "ayarlar.txt")


def load_settings():
    d = {"boyut": "100", "mod": "ucretsiz", "sadece_altyazi": "0", "odakli": "0", "talimat": ""}
    try:
        for ln in open(SETTINGS, encoding="utf-8").read().splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                d[k.strip()] = v.strip()
            elif ln.strip().isdigit():
                d["boyut"] = ln.strip()
    except Exception:
        pass
    return d


def save_settings(scale, mode, sub_only=False, custom_prompt=None, focused=None):
    try:
        cp = S.custom_prompt if custom_prompt is None else custom_prompt
        cp = (cp or "").replace("\n", " ").strip()
        fc = S.focused if focused is None else focused
        open(SETTINGS, "w", encoding="utf-8").write(
            f"boyut={int(scale * 100)}\nmod={mode}\nsadece_altyazi={1 if sub_only else 0}\nodakli={1 if fc else 0}\ntalimat={cp}\n"
        )
    except Exception:
        pass


def load_scale():
    try:
        return max(0.5, min(2.0, int(load_settings()["boyut"]) / 100))
    except Exception:
        return 1.0


CROPS = [
    (0.00, 0.00, 1.00, 0.34),  # üst şerit
    (0.00, 0.72, 1.00, 1.00),  # alt şerit (alt yazı, tuş yazıları)
    (0.00, 0.25, 0.32, 0.72),  # sol orta
    (0.56, 0.28, 1.00, 0.76),  # sağ orta (telefon)
]
SUB = (0.10, 0.74, 0.90, 1.00)
CROPS_FULL = [
    (0.00, 0.00, 1.00, 0.76),
    (0.00, 0.68, 1.00, 1.00),
]
CROPS_FOCUSED = [
    (0.00, 0.72, 1.00, 1.00),  # alt şerit: altyazı + görev satırı + sağ alt tuşlar
    (0.00, 0.21, 0.30, 0.45),  # sol üst-orta: nadir çıkan öğretici/ipucu kutusu
]
CROPS_SUB_ONLY = [
    (0.10, 0.72, 0.90, 1.00),  # yalnızca alt yazı şeridi (en hızlı ve en hafif mod)
]

pool = ThreadPoolExecutor(max_workers=4)

with mss.mss() as _s:
    MONITORS = list(_s.monitors[1:])
    PRIMARY = MONITORS[0]
    MAX_MON_W = max(m["width"] for m in MONITORS)
    MAX_MON_H = max(m["height"] for m in MONITORS)


class State:
    def __init__(self):
        self.enabled = True
        self.sub_enabled = True
        self.fullscreen_mode = False
        self.any_window = False
        self.light = False
        self.full_scan = False
        _st = load_settings()
        self.sub_only = _st.get("sadece_altyazi", "0") == "1"
        self.focused = _st.get("odakli", "0") == "1"
        self.custom_prompt = _st.get("talimat", "")
        self.sub_bottom = 0.0
        self.sub_lh = 0.0
        self.auto_full = True
        self.split_hint = True
        self.sub_scale = load_scale()
        self.rect = None
        self.subtitle = ""
        self.items = []
        self.version = 0
        self.running = True
        self.status = "Başlıyor..."
        self.info = ""
        self.err = ""


S = State()


def log_error():
    S.err = traceback.format_exc().strip().splitlines()[-1][:160]
    try:
        with open(os.path.join(HERE, "hata.txt"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S") + "\n" + traceback.format_exc() + "\n")
    except Exception:
        pass


user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
GAME_TITLES = (
    "remote play", "chiaki", "geforce now", "boosteroid",
    "xbox cloud", "cloud gaming", "amazon luna",
    "moonlight", "parsec", "steam link",
)
SHELL_CLASSES = {
    "progman", "workerw", "shell_traywnd", "shell_secondarytraywnd",
    "dv2controlhost", "foregroundstaging", "multiscreenhost",
}
IGNORED_TITLES = (
    "ekran alıntısı", "alıntı ve taslak", "snipping tool", "screen snip",
    "windows giriş deneyimi", "windows input experience", "program manager",
)
# YouTube / video oynatıcı başlıklarını çeviriye sokmamak için
_VIDEO_NOISE = re.compile(r"\b(walkthrough|no commentary|full gameplay|4k uhd|ps5 pro|hassas\s+sarma)\b", re.I)


def win_title(hwnd):
    n = user32.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def win_class(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return buf.value.lower()


def client_rect(hwnd):
    rc = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rc))
    pt = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(pt))
    return (pt.x, pt.y, rc.right, rc.bottom)


def is_fullscreen(rect):
    L, T, W, H = rect
    for m in MONITORS:
        if (abs(L - m["left"]) <= 4 and abs(T - m["top"]) <= 4
                and abs(W - m["width"]) <= 8 and abs(H - m["height"]) <= 8):
            return True
    return False


def target_rect(hwnd):
    try:
        if not hwnd or not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return None
        if win_class(hwnd) in SHELL_CLASSES:
            return None
        rect = client_rect(hwnd)
        if rect[2] < 400 or rect[3] < 250:
            return None
        title = win_title(hwnd).lower()
        if any(t in title for t in IGNORED_TITLES):
            return None
        if not S.any_window and (rect[2] > MAX_MON_W + 16 or rect[3] > MAX_MON_H + 16):
            return None
        if S.any_window or is_fullscreen(rect) or any(t in title for t in GAME_TITLES):
            return rect
    except Exception:
        pass
    return None


def _g(o, k):
    return o[k] if isinstance(o, dict) else getattr(o, k)


_BTN = re.compile(r"^[LR][123]$", re.I)


def is_glyph_word(w):
    w = w.strip()
    if not w:
        return True
    if not any(c.isalnum() for c in w):
        return True
    core = re.sub(r"[^A-Za-z0-9]", "", w)
    if _BTN.match(core):
        return True
    if len(core) == 1 and core.isalpha() and core not in ("a", "A", "I"):
        return True
    return False


def find_edge_icon(img, lx1, ly1, lx2, ly2, side="right"):
    """Satırın hemen sağında veya solunda (aynı zemin kutusu içinde) duran gerçek oyun simgesini bulur."""
    try:
        h = max(8, ly2 - ly1)
        bg_reg = img.crop((max(0, lx1), max(0, ly1 - 2), min(img.width, lx2), min(img.height, ly2 + 2)))
        bg_px = list(bg_reg.getdata())
        if not bg_px:
            return None
        lum = lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]
        bg_px.sort(key=lum)
        bg = bg_px[len(bg_px) // 2]

        pad_y = max(3, int(h * 0.45))
        scan_w = int(h * 2.55)
        if side == "right":
            rx1 = min(img.width - 1, lx2 + 2)
            rx2 = min(img.width, lx2 + 2 + scan_w)
        else:
            rx2 = max(1, lx1 - 2)
            rx1 = max(0, lx1 - 2 - scan_w)
        ry1 = max(0, ly1 - pad_y)
        ry2 = min(img.height, ly2 + pad_y)
        if rx2 - rx1 < max(8, int(h * 0.65)) or ry2 - ry1 < 8:
            return None

        reg = img.crop((rx1, ry1, rx2, ry2))
        rw, rh = reg.size
        px = reg.load()

        def dist(c1, c2):
            return abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2])

        border_pts = [px[x, 0] for x in range(rw)] + [px[x, rh - 1] for x in range(rw)]
        if sum(1 for c in border_pts if dist(c, bg) < 65) / max(1, len(border_pts)) < 0.55:
            return None

        xs, ys = [], []
        bright_or_sat = 0
        for y in range(rh):
            for x in range(rw):
                c = px[x, y]
                if dist(c, bg) > 85:
                    xs.append(x)
                    ys.append(y)
                    if max(c) > 165 or (max(c) - min(c) > 45):
                        bright_or_sat += 1
        if len(xs) < max(10, int(h * h * 0.08)) or bright_or_sat < max(5, int(h * h * 0.03)):
            return None

        bx1, bx2 = min(xs), max(xs)
        by1, by2 = min(ys), max(ys)
        bw, bh = bx2 - bx1 + 1, by2 - by1 + 1
        if not (0.45 * h <= bw <= 2.15 * h and 0.45 * h <= bh <= 2.15 * h):
            return None
        icon_cy = ry1 + (by1 + by2) / 2
        line_cy = (ly1 + ly2) / 2
        if abs(icon_cy - line_cy) > h * 0.4:
            return None
        if side == "right" and (bx1 > h * 1.1 or bx2 >= rw - 2):
            return None
        if side == "left" and (rw - 1 - bx2 > h * 1.1 or bx1 <= 1):
            return None

        return (max(0, rx1 + bx1 - 2), max(0, ry1 + by1 - 2),
                min(img.width, rx1 + bx2 + 3), min(img.height, ry1 + by2 + 3))
    except Exception:
        return None


def ocr_lines(img, detect_edge_icons=True):
    res = winocr.recognize_pil_sync(img, "en")
    out = []
    for line in list(_g(res, "lines")):
        words = list(_g(line, "words"))
        if not words:
            continue
        ws = []
        for w in words:
            r = _g(w, "bounding_rect")
            ws.append((str(_g(w, "text")), int(_g(r, "x")), int(_g(r, "y")),
                       int(_g(r, "x") + _g(r, "width")), int(_g(r, "y") + _g(r, "height"))))
        txt = [w for w in ws if not is_glyph_word(w[0])]
        if not txt:
            continue
        x1, y1 = min(w[1] for w in txt), min(w[2] for w in txt)
        x2, y2 = max(w[3] for w in txt), max(w[4] for w in txt)
        h = max(1, y2 - y1)

        icon_rects = []
        lead_glyphs = [w for w in ws if is_glyph_word(w[0]) and w[3] <= txt[0][1] + 4]
        if detect_edge_icons and len(txt) >= 1:
            if lead_glyphs:
                lg = lead_glyphs[-1]
                icon_rects.append((max(0, lg[1] - 3), max(0, lg[2] - 3),
                                   min(img.width, lg[3] + 3), min(img.height, lg[4] + 3)))
            else:
                li = find_edge_icon(img, x1, y1, x2, y2, side="left")
                if li:
                    icon_rects.append(li)

        for p, q in zip(txt, txt[1:]):
            gap_w = q[1] - p[3]
            if gap_w > max(0.85 * h, 14):
                ix1 = p[3] + 1
                ix2 = max(ix1 + 4, q[1] - 1)
                iy1 = max(0, min(p[2], q[2]) - 3)
                iy2 = max(p[4], q[4]) + 3
                icon_rects.append((ix1, iy1, ix2, iy2))

        trail_glyphs = [w for w in ws if is_glyph_word(w[0]) and w[1] >= txt[-1][3] - 4]
        if detect_edge_icons and len(txt) >= 1:
            if trail_glyphs:
                tg = trail_glyphs[0]
                icon_rects.append((max(0, tg[1] - 3), max(0, tg[2] - 3),
                                   min(img.width, tg[3] + 3), min(img.height, tg[4] + 3)))
            else:
                ri = find_edge_icon(img, x1, y1, x2, y2, side="right")
                if ri:
                    icon_rects.append(ri)

        out.append((" ".join(w[0] for w in txt), x1, y1, x2 - x1, h, icon_rects))
    return out


def dedupe_lines(lines):
    out = []
    for l in lines:
        dup = False
        for i, e in enumerate(out):
            if abs(e[1] - l[1]) <= 18 and abs(e[2] - l[2]) <= 16:
                if len(l[0]) + len(l[5]) * 4 > len(e[0]) + len(e[5]) * 4:
                    out[i] = l
                dup = True
                break
        if not dup:
            out.append(l)
    return out


def looks_like_text(t):
    t = t.strip()
    if len(t) < 3 or _VIDEO_NOISE.search(t):
        return False
    if sum(c.isalpha() or c == " " for c in t) / len(t) < 0.6:
        return False
    return any(len(re.sub(r"[^A-Za-z]", "", w)) >= 3 for w in t.split())


def is_all_caps_label(t):
    """COLLECTION, WRENCH, KNIFE, CLOSE gibi tamamı BÜYÜK HARFLİ tabela/nesne etiketi mi?
    Konuşma diyalogları küçük harf içerir; bu tür etiketler alt yazıya karıştırılmaz."""
    letters = [c for c in t if c.isalpha()]
    if not letters:
        return True
    upper_ratio = sum(c.isupper() for c in letters) / len(letters)
    return upper_ratio >= 0.85 and len(t.split()) <= 4


_CTRL_HINT = re.compile(r"^(?:press|hold|tap|use|release|aim\s+using|aim\s+uxing|hol\s+open|pre\s+access)\b", re.I)
_CTRL_BODY = re.compile(
    r"\b(?:aim\s+around\s+until|locate\s+a\s+signal|open\s+your\s+loadout|close\s+your\s+loadout|"
    r"access\s+your\s+items|select\s+your\s+|equip\s+your\s+|view\s+your\s+current\s+objective|"
    r"reveal\s+the\s+hud|bachelor\s+party\s+through\s+the\s+trench)\b",
    re.I,
)
_HINT_START = re.compile(
    r"^(?:press|hold|tap|use|grab\s+the|release|follow\s+(?:the|\w+)|collect\s+the|catch\s+up|"
    r"head\s+(?:to|for|back|towards)|find\s+(?:a\s+way|the)|drive\s+(?:to|back)|fly\s+back|"
    r"land\s+near|search\s+(?:the|near|for)|take\s+(?:the|out)|escape\s+(?:the|from)|untie|"
    r"purchase\s+a|approach|get\s+(?:in|into|out|to|back)|return\s+to|go\s+(?:to|back|inside|outside)|"
    r"lose\s+the|steal\s+the|deliver\s+the|park\s+(?:the|in|at)|meet\s+|talk\s+to|speak\s+(?:to|with)|"
    r"kill\s+|eliminate\s+|defeat\s+|protect\s+|defend\s+|enter\s+the|leave\s+(?:the|when)|exit\s+the|"
    r"wait\s+for|reach\s+the|investigate\s+|locate\s+|secure\s+|destroy\s+|open\s+the|pick\s+up|"
    r"repair\s+the|respray\s+the|buy\s+an?|adjust\s+your|hol\s+open|pre\s+access|"
    r"escort\s+|change\s+into|swim\s+(?:to|through)|dive\s+(?:to|into)|"
    r"shoot\s+|aim\s+(?:at|using|around)|bring\s+|check\s+the|inspect\s+the|clear\s+the|"
    r"hack\s+the|unlock\s+the|activate\s+the|disable\s+the|work\s+out|climb\s+|interact\s+with)\b",
    re.I,
)


def _starts_upper(t):
    for c in strip_glyphs(t):
        if c.isalpha():
            return c.isupper()
    return False


_SPEAKER_LINE = re.compile(r"^[A-Za-z][A-Za-z0-9 .'\-]{1,18}:\s+\S+")
_NON_SPEAKER_PREFIX = ("tip:", "hint:", "note:", "warning:", "objective:", "mission:", "info:", "controls:")


def is_speaker_line(t):
    s = strip_glyphs(t).strip()
    if not _SPEAKER_LINE.match(s):
        return False
    low = s.lower()
    return not any(low.startswith(p) for p in _NON_SPEAKER_PREFIX)


def is_objective_hint(t):
    """Görev veya tuş-ipucu satırı mı? Küçük harfle başlayan diyalog devam satırlarını (ör. 'get into Merryweather.') ASLA kesmez."""
    if is_speaker_line(t):
        return False
    s = strip_glyphs(t).strip()
    if not s:
        return False
    if any(ch in s for ch in ("?", "!", "...", "—", "\"")):
        return False
    # Tuş/kontrol öğretici ipuçları ('Hold L2 or R2 and aim around until you locate a signal') 'you' içerse ve uzun olsa da ipucudur!
    if (_CTRL_HINT.match(s) and _starts_upper(s)) or _CTRL_BODY.search(s):
        return len(s.split()) <= 15
    if not _starts_upper(s) or not _HINT_START.match(s):
        return False
    low = " " + s.lower() + " "
    if any(k in low for k in (" i'm ", " i ", " we ", " you ", " don't ", " can't ", " fuck", " shit")):
        return False
    return len(s.split()) <= 10


def looks_like_dialogue(t):
    """Gerçek konuşma cümlesi mi? (Kısa kontrol/hedef ipuçları yerine uzun veya noktalı diyaloglar)."""
    if is_speaker_line(t):
        return True
    if is_objective_hint(t):
        return False
    words = t.split()
    if len(words) > 6:
        return True
    if any(ch in t for ch in ("?", "!", "...", "—")):
        return True
    low = " " + t.lower() + " "
    if any(k in low for k in (" i'm ", " i ", " you ", " we ", " don't ", " can't ", " fuck", " shit", " hey,", " yeah")):
        return True
    return False


def clean_sub_text(t):
    """Altyazı başı/sonundaki zararsız OCR çöp noktalarını (•, |, ~) temizler."""
    t = re.sub(r"^[\s•·|~_]+|[\s•·|~_]+$", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def similar(a, b):
    a, b = a.lower().strip(), b.lower().strip()
    return a == b or difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def merge_paragraphs(lines, wide=False):
    lines = sorted(lines, key=lambda l: (l[1] // 14, l[2]))
    out = []
    max_gap = 0.58 if wide else 0.42
    max_dx = 1.85 if wide else 1.45
    for t, x, y, w, h, irecs in lines:
        for m in out:
            mt, mx, my, mw, mh, mlh, mirecs = m
            gap = y - (my + mh)
            if -mlh * 0.24 <= gap <= mlh * max_gap and abs(x - mx) <= mlh * max_dx and abs(h - mlh) <= mlh * 0.38:
                nx, ny = min(x, mx), min(y, my)
                m[:] = [mt + " " + t, nx, ny, max(x + w, mx + mw) - nx,
                        max(y + h, my + mh) - ny, min(mlh, h), mirecs + list(irecs)]
                break
        else:
            out.append([t, x, y, w, h, h, list(irecs)])
    return [tuple(m) for m in out]


MENU_KEYS = {"scroll", "close menu", "put back", "hide text", "show text", "flip", "set destination",
             "add marker", "recenter", "2d view", "zoom", "next page", "previous page", "remove destination",
             "send", "messages encrypted", "new message", "new messages", "reminders", "suggested"}
UI_LABELS = {"talk", "greet", "threaten", "give up", "give", "rob", "enter", "exit", "back", "accept", "cancel",
             "confirm", "select", "continue", "resume", "settings", "options", "map", "phone", "skip", "pay",
             "buy", "sell", "open", "close", "drive", "aim", "shoot", "reload", "sprint", "jump", "climb", "run",
             "hide", "call", "scroll", "send", "next", "flip", "put back", "hide text", "show text", "teller",
             "recenter", "add marker", "set destination", "remove destination", "close menu", "2d view", "zoom",
             "dismiss", "inspect", "search", "look", "talk to", "cash", "story", "brief", "progress", "view",
             "marker", "stop", "press", "hold", "use", "loot", "equip", "craft", "save", "load", "inventory",
             "quests", "missions", "crouch", "dodge", "parry", "heal", "interact", "withdraw", "deposit", "stash",
             "loadout", "apply", "modify", "throw", "grab", "drink", "put down", "turn off",
             "take photo", "light off", "light on", "show grid", "hide grid", "selfie", "filter", "gallery",
             "camera", "flash", "focus", "dock", "undock", "lift", "hang bag", "get up", "get off", "keep off",
             "dive", "surface", "sit", "bartender", "order", "examine", "reply", "call"}



def strip_glyphs(t):
    ws = [w for w in t.split() if any(c.isalnum() for c in w) and (len(w) > 1 or w in ("a", "A", "I"))]
    return " ".join(ws) or t


def ui_ok(t):
    t = strip_glyphs(t).strip()
    letters = [c for c in t if c.isalpha()]
    if not letters or quality(t) < 0.70:
        return False
    base_t = re.sub(r"\s*\([A-Za-z0-9./xX]+\)$", "", t).strip()
    words = re.findall(r"[A-Za-z']+", base_t)
    if sum(c.isupper() for c in letters) / len(letters) < 0.6:
        return len(words) >= 2
    return " ".join(w.lower() for w in words) in UI_LABELS


def sample_colors(shot, x, y, w, h):
    try:
        reg = shot.crop((max(0, x), max(0, y), max(1, x + w), max(1, y + h)))
        if reg.width * reg.height > 20000:
            reg = reg.resize((max(2, min(200, reg.width)), max(2, min(60, reg.height))))
        px = list(reg.getdata())
        lum = lambda c: 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]
        px.sort(key=lum)
        bg = px[len(px) // 2]
        k = max(1, len(px) // 50)
        fg = px[-k] if lum(bg) < 128 else px[k - 1]
        if abs(lum(fg) - lum(bg)) < 90:
            fg = (255, 255, 255) if lum(bg) < 128 else (0, 0, 0)
        return "#%02x%02x%02x" % tuple(bg[:3]), "#%02x%02x%02x" % tuple(fg[:3])
    except Exception:
        return "#000000", "#ffffff"


COMMON = set("""the be to of and a in that have i it for not on with he as you do at this but his by from they we say her she or an
will my one all would there their what so up out if about who get which go me when make can like time no just him know take people
into year your good some could them see other than then now look only come its over think also back after use two how our work first
well way even new want because any these give day most us is are was were been has had did does am im dont cant wont ill ive youre
thats hes shes theyre were gotta gonna wanna yeah okay oh hey man here right going let tell said need got really something nothing
where why home yes still never always much more very too off down again feel left leave guy baby press hold grab cash teller
thanks minute sure view nearby locations set destination actions affect criminal profile lasting impact check current status""".split())
_SHAPE = re.compile(r"^(?:\([A-Za-z0-9./xX]+\)|[\"'“”(\-—]*[A-Za-z0-9][A-Za-z0-9'’\-/]*[\"'”.,!?:;…)]*)$")
_GARBAGE_CHARS = re.compile(r"[€ßåäöüéæø»«%\\{}~_@]|(?:[A-Za-z]\d[A-Za-z])|(?:[a-z][A-Z])")


def quality(t):
    """OCR çıktısı ne kadar temiz? 0..1 (bozuk karakterli/sayılı OCR çöplerini ağır cezalandırır)."""
    t = t.strip()
    if not t:
        return 0.0
    good = sum(1 for c in t if c.isascii() and (c.isalnum() or c in " .,!?'\"-:;…’()/"))
    toks = t.split()
    ok = 0
    common = 0
    garb = 0
    for w in toks:
        core = re.sub(r"[^A-Za-z']", "", w)
        is_paren_num = bool(re.match(r"^\([A-Za-z0-9./xX]+\)$", w))
        has_garb = (not is_paren_num) and (bool(_GARBAGE_CHARS.search(w)) or (any(c.isdigit() for c in w) and any(c.isalpha() for c in w) and len(w) > 3))
        _ok_abbr = core.lower() in {"btw", "omg", "wtf", "thx", "pls", "bro", "mr", "ms", "dr", "tv", "pc", "dj", "vc", "hp", "xp", "mp", "ps", "id", "st"}
        _no_vowel = (len(core) >= 3 and not _ok_abbr and not re.search(r"[aeiouyAEIOUY]", core))
        if _no_vowel:
            has_garb = True
        bad = has_garb or (not _SHAPE.match(w)) or len(core) > 15
        if has_garb:
            garb += 1
        if not bad:
            ok += 1
        if core.lower().replace("'", "") in COMMON:
            common += 1
    n = max(1, len(toks))
    base_q = 0.35 * good / len(t) + 0.40 * ok / n + 0.25 * min(1.0, common / (0.45 * n))
    # Bozuk OCR kelimesi başına ağır ceza: gürültülü ilk kareler asla kilitlenmez
    return max(0.0, base_q - 0.16 * garb)


def same_sentence(a, b):
    a = re.sub(r"[^a-z0-9 ]", "", a.lower()).strip()
    b = re.sub(r"[^a-z0-9 ]", "", b.lower()).strip()
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) > len(b):
        a, b = b, a
    if len(a) < 6:
        return a == b
    if a in b:
        return True
    wa, wb = set(a.split()), set(b.split())
    if wa and len(wa & wb) / max(1, min(len(wa), len(wb))) >= 0.55:
        return True
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    if sm.ratio() >= 0.52:
        return True
    return sum(m.size for m in sm.get_matching_blocks() if m.size >= 3) / len(a) >= 0.58


def clean_text_image(img, keep_colored=True):
    rgb = img.convert("RGB")
    L = rgb.convert("L")
    fg = L.point(lambda p: 255 if p > 185 else 0)
    if keep_colored:
        R, G, B = rgb.split()
        pink = ImageChops.multiply(
            ImageChops.multiply(R.point(lambda p: 255 if p > 160 else 0),
                                ImageChops.subtract(R, G).point(lambda p: 255 if p > 55 else 0)),
            B.point(lambda p: 255 if p > 120 else 0),
        )
        yellow = ImageChops.multiply(
            ImageChops.multiply(R.point(lambda p: 255 if p > 175 else 0),
                                G.point(lambda p: 255 if p > 145 else 0)),
            B.point(lambda p: 255 if p < 115 else 0),
        )
        cyan = ImageChops.multiply(
            ImageChops.multiply(G.point(lambda p: 255 if p > 145 else 0),
                                B.point(lambda p: 255 if p > 165 else 0)),
            R.point(lambda p: 255 if p < 115 else 0),
        )
        fg = ImageChops.lighter(fg, ImageChops.lighter(pink, ImageChops.lighter(yellow, cyan)))
    near_dark = L.filter(ImageFilter.MinFilter(7)).point(lambda p: 255 if p < 95 else 0)
    mask = ImageChops.multiply(fg, near_dark).filter(ImageFilter.MaxFilter(3))
    return ImageOps.invert(mask).convert("RGB")


def has_pink(shot, l):
    """Gerçek pembe/macenta HUD vurgulu kelime var mı?
    Gün batımı / kırmızı stop lambası / turuncu arka planda yanlış tetiklenmemesi için gerçek macenta (B>=125, G<115) arar."""
    try:
        if looks_like_dialogue(l[0]):
            return False
        x, y, w, h = l[1], l[2], l[3], l[4]
        pad = int(h * 7)
        reg = shot.crop((max(0, x - pad), max(0, y - 2), min(shot.width, x + w + pad), min(shot.height, y + h + 2)))
        px = list(reg.getdata())
        pink = sum(1 for p in px if p[0] > 165 and p[1] < 115 and p[2] > 125 and (p[0] - p[1]) > 60 and abs(p[0] - p[2]) < 85)
        white = sum(1 for p in px if min(p) > 195)
        return pink >= 35 and white >= 20 and pink / max(1, pink + white) >= 0.14
    except Exception:
        return False


def worker():
    prev_mask, prev_lines, prev_time = {}, {}, {}
    track, seen = [], {}
    last_stat = 0.0
    sub_seen, last_sig, grp, prev_grp = 0.0, None, None, None
    last_mode = False
    lh_hist, bot_hist = deque(maxlen=40), deque(maxlen=30)
    lh_est, bot_est = [0.0], [0.0]
    hint_logged = set()
    hint_y_band = [None, 0.0]
    last_hint_ts = [0.0]
    auto_until = [0.0]

    with mss.mss() as sct:
        while S.running:
            t0 = time.time()
            try:
                rect = S.rect
                if not S.enabled or rect is None or rect[2] < 300 or rect[3] < 200:
                    if S.items or S.subtitle:
                        S.items, S.subtitle = [], ""
                        seen.clear()
                        track.clear()
                        grp = None
                        S.version += 1
                    time.sleep(0.25)
                    continue

                eff_sub_only = S.sub_only and not S.full_scan
                eff_focused = (not eff_sub_only) and S.focused and not S.full_scan
                eff_full = S.full_scan or (not eff_sub_only and S.auto_full and time.time() < auto_until[0])
                cur_mode = (eff_full, eff_sub_only, eff_focused)
                if cur_mode != last_mode:
                    old_sub_only = last_mode[1] if isinstance(last_mode, tuple) else False
                    last_mode = cur_mode
                    prev_mask.clear(); prev_lines.clear(); prev_time.clear()
                    # Otomatik tam ekran açılıp kapanırken telefon/menü yazılarını silip titretme
                    if eff_sub_only != old_sub_only:
                        track.clear(); seen.clear(); last_sig = None
                    if eff_sub_only and S.items:
                        S.items = []
                        S.version += 1
                    cevirmen.log(f"TARAMA MODU: tam_ekran={eff_full} odakli={eff_focused} sadece_altyazi={eff_sub_only} (F6={S.full_scan}, F7={S.sub_only})")
                L, T, W, H = rect
                s = sct.grab({"left": L, "top": T, "width": W, "height": H})
                shot = Image.frombytes("RGB", s.size, s.bgra, "raw", "BGRX")
                W, H = shot.size

                def in_sub_box(l):
                    cx, cy = l[1] + l[3] / 2, l[2] + l[4] / 2
                    if not (SUB[0] * W <= cx <= SUB[2] * W and SUB[1] * H <= cy <= SUB[3] * H):
                        return False
                    if abs(cx - W / 2) > 0.14 * W:
                        return False
                    if l[1] > 0.54 * W:
                        return False
                    # BÜYÜK HARFLİ tabela/nesne etiketleri (COLLECTION, WRENCH, KNIFE, CLOSE) alt yazı değildir!
                    if is_all_caps_label(l[0]):
                        return False
                    # Baş harfleri büyük kısa arayüz butonları (View Transactions, Family Savings) alt yazı değildir!
                    _sw = l[0].strip().split()
                    if not is_speaker_line(l[0]) and 2 <= len(_sw) <= 3 and all(w[0].isupper() for w in _sw if w[0].isalpha()) and not any(c in l[0] for c in ".?,!"):
                        return False
                    return True

                def improve_sub(img, box, lines):
                    subs = [l for l in lines if in_sub_box(l)]
                    if not subs:
                        return lines
                    q = quality(" ".join(l[0] for l in subs))
                    colored_hit = any(has_pink(shot, l) for l in subs)
                    if q >= 0.85 and not colored_hit:
                        return lines
                    try:
                        alt = [(t, x + box[0], y + box[1], w, h,
                                [(a + box[0], b + box[1], c + box[0], d + box[1]) for a, b, c, d in ir])
                               for t, x, y, w, h, ir in ocr_lines(clean_text_image(img, keep_colored=True), detect_edge_icons=False)]
                    except Exception:
                        return lines
                    alt_subs = [l for l in alt if in_sub_box(l)]
                    if not alt_subs:
                        return lines
                    alt_q = quality(" ".join(l[0] for l in alt_subs))
                    alt_len = sum(len(l[0]) for l in alt_subs)
                    orig_len = sum(len(l[0]) for l in subs)
                    if alt_q > q + 0.03 or (colored_hit and alt_len > orig_len + 2 and alt_q >= q - 0.04):
                        cevirmen.log(f"TEMIZ OKUMA kullanildi q={q:.2f}->{alt_q:.2f}" + (" (renkli)" if colored_hit else ""))
                        return [l for l in lines if not in_sub_box(l)] + alt_subs
                    return lines

                def scan(task):
                    i, z, pm, pl, pt = task
                    box = (int(z[0] * W), int(z[1] * H), int(z[2] * W), int(z[3] * H))
                    img = shot.crop(box)
                    mask = (img.convert("L").point(lambda p: 255 if p > 190 else 0)
                            .resize((max(1, img.width // 8), max(1, img.height // 8)), Image.BOX)
                            .point(lambda p: 255 if p > 25 else 0).tobytes())
                    now_ts = time.time()
                    if pm is not None and len(pm) == len(mask) and pl is not None and now_ts - pt < 1.8:
                        if sum(1 for a, b in zip(mask, pm) if a != b) / len(mask) < 0.004:
                            return (i, pl, pm, pt, False)
                    lines = []
                    is_sub_zone = (eff_sub_only or i == 1)
                    # 720p / düşük çözünürlüklü akışlarda (Remote Play / Chiaki / Cloud) alt yazı şeridini hafifçe büyüt
                    up_sc = min(1.75, 1920.0 / W) if (is_sub_zone and W < 1600) else 1.0
                    ocr_img = img.resize((int(img.width * up_sc), int(img.height * up_sc)), Image.BICUBIC) if up_sc > 1.05 else img
                    for t, x, y, w, h, ir in ocr_lines(ocr_img, detect_edge_icons=True):
                        if up_sc > 1.05:
                            x, y, w, h = int(x / up_sc), int(y / up_sc), max(1, int(w / up_sc)), max(1, int(h / up_sc))
                            ir = [(int(a / up_sc), int(b / up_sc), int(c / up_sc), int(d / up_sc)) for a, b, c, d in ir]
                        abs_ir = [(a + box[0], b + box[1], c + box[0], d + box[1]) for a, b, c, d in ir]
                        lines.append((t, x + box[0], y + box[1], w, h, abs_ir))
                    if is_sub_zone:
                        lines = improve_sub(img, box, lines)
                    return (i, lines, mask, now_ts, True)

                zones = CROPS_SUB_ONLY if eff_sub_only else (CROPS_FULL if eff_full else (CROPS_FOCUSED if eff_focused else CROPS))
                tasks = [(i, z, prev_mask.get(i), prev_lines.get(i), prev_time.get(i, 0.0))
                         for i, z in enumerate(zones)]
                lines = []
                for i, part, mask, ts, updated in pool.map(scan, tasks):
                    lines.extend(part)
                    if updated:
                        prev_mask[i] = mask
                        prev_lines[i] = part
                        prev_time[i] = ts

                lines = dedupe_lines(lines)
                lines = [l for l in lines if looks_like_text(l[0]) and not cevirmen.is_turkish(l[0])]

                if S.auto_full and not eff_sub_only:
                    for l in lines:
                        k = re.sub(r"[^a-z0-9 ]", "", strip_glyphs(l[0]).lower()).strip()
                        if k in MENU_KEYS:
                            if time.time() >= auto_until[0]:
                                cevirmen.log(f"OTOMATIK TAM EKRAN: menu/telefon algilandi ({k!r})")
                            auto_until[0] = time.time() + 6.0
                            break

                now = time.time()
                phone_menu_active = (not eff_sub_only) and (now < auto_until[0])
                if phone_menu_active:
                    # Telefon / harita açıkken dar mesaj baloncuklarını (Rusty Anchor, Will do, Thanks...) altyazı sanma!
                    sub_lines = [l for l in lines if in_sub_box(l) and (":" in l[0] or (l[3] >= 0.34 * W and len(l[0].split()) >= 7))]
                    sub_set = set(id(l) for l in sub_lines)
                    ui_lines = [l for l in lines if id(l) not in sub_set]
                else:
                    sub_lines = [l for l in lines if in_sub_box(l)]
                    ui_lines = [l for l in lines if not in_sub_box(l)]

                # ---- Alt yazı ve ipucu satırı ayrımı (gerçek diyaloglar asla kesilmez) ----
                sub_lines = [l for l in sub_lines if quality(l[0]) >= 0.55]
                hint_lines = []
                if sub_lines and S.split_hint:
                    pink_ys = [l[2] for l in sub_lines if has_pink(shot, l)]
                    if pink_ys:
                        top_y = min(pink_ys)
                        hint_y_band[0], hint_y_band[1] = top_y, now + 3.0
                    active_y = hint_y_band[0] if (hint_y_band[0] is not None and now < hint_y_band[1]) else None
                    kept_sub = []
                    for l in sorted(sub_lines, key=lambda x: x[2]):
                        is_hint = False
                        cy_l = l[2] + l[4] / 2
                        # 1) İçinde tuş simgesi bulunan satır yalnızca gerçek diyalog DEĞİLSE (veya Hold/Press/Use ile başlıyorsa) ipucudur!
                        if l[5] and not any(ch in l[0] for ch in ("?", "!")) and (not looks_like_dialogue(l[0]) or _CTRL_HINT.match(strip_glyphs(l[0]))):
                            is_hint = True
                        elif not looks_like_dialogue(l[0]):
                            # 2) Evrensel görev/ipucu kalıbı (renk gerektirmez, her oyunda çalışır)
                            if is_objective_hint(l[0]):
                                is_hint = True
                            # 3) Diyalogun hemen altında / ekranın en alt görev şeridinde duran satır (beyaz olsa bile!)
                            elif kept_sub and (cy_l >= 0.928 * H or (l[2] - (kept_sub[-1][2] + kept_sub[-1][4])) > max(kept_sub[-1][4] * 1.35, 22)):
                                is_hint = True
                            # 4) Tek başına ekranın en alt kenarında (0.942*H+) duran kısa, noktalama/zamir içermeyen görev satırı
                            elif cy_l >= 0.942 * H and _starts_upper(l[0]) and len(l[0].split()) <= 7 and not any(ch in l[0] for ch in ("?", "!", "...", "—", ",")):
                                is_hint = True
                            # 5) Ek sinyal: önceden renkli görev şeridi algılandıysa
                            elif active_y is not None and l[2] >= active_y - l[4] * 0.35:
                                is_hint = True
                            # 6) 2 satırlı görev satırının alt devamı ('for the cocaine', 'for the packages')
                            elif (now - last_hint_ts[0] <= 1.8) and len(l[0].split()) <= 5 and not any(c in l[0] for c in "?!.") and re.match(r"^(?:for|to|at|in|on|near|from|with)\s+", strip_glyphs(l[0]).strip(), re.I):
                                is_hint = True
                        if is_hint:
                            last_hint_ts[0] = now
                            hint_lines.append(l)
                            if l[0] not in hint_logged and len(hint_logged) < 300:
                                hint_logged.add(l[0])
                                cevirmen.log(f"IPUCU SATIRI (ayrildi): {l[0][:60]!r}")
                        else:
                            kept_sub.append(l)
                    sub_lines = kept_sub

                # ---- Hızlı + Temiz Kilitlemeli Alt Yazı Motoru ----
                text = clean_sub_text(" ".join(l[0] for l in sorted(sub_lines, key=lambda l: (l[2] // 20, l[1]))))
                _single_junk = (len(text.split()) == 1 and len(text) < 9 and not any(c in text for c in "?!.:"))
                if S.sub_enabled and len(text) >= 4 and not _single_junk:
                    sub_seen = now
                    if sub_lines:
                        cur_bot = max(l[2] + l[4] for l in sub_lines)
                        if 0.82 * H <= cur_bot <= 0.99 * H:
                            bot_hist.append(cur_bot)
                            med_b = statistics.median(bot_hist)
                            if not bot_est[0] or abs(med_b - bot_est[0]) > 0.04 * H:
                                bot_est[0] = med_b
                                S.sub_bottom = med_b
                        for l in sub_lines:
                            if len(l[0]) >= 8:
                                lh_hist.append(l[4])
                        if lh_hist:
                            med_l = statistics.median(lh_hist)
                            if not lh_est[0] or abs(med_l - lh_est[0]) > 0.15 * lh_est[0]:
                                lh_est[0] = med_l
                                S.sub_lh = med_l

                    q_cur = quality(text)
                    sc = q_cur + min(len(text), 100) * 0.0015
                    if grp and same_sentence(text, grp["best"]):
                        grp["n"] += 1
                        if sc > grp["score"] + 0.02:
                            grp["best"], grp["score"], grp["q"] = text, sc, q_cur
                    else:
                        if grp is not None and grp["shown"] is None and grp["asked"]:
                            prev_grp = grp
                        grp = {"best": text, "score": sc, "q": q_cur, "n": 1,
                               "asked": {}, "shown": None, "shown_q": 0.0, "hard_locked": False}
                        cevirmen.log(f"YENI CUMLE: {text[:90]!r}")

                    b = grp["best"]
                    # 1) Temiz okuma (q >= 0.84): İLK KAREDE ANINDA çevir ve sert kilitle!
                    # 2) Gürültülü okuma (0.68 <= q < 0.84): 2. karede çevir, temiz okuma gelirse tek sefer yükselt!
                    if not grp["hard_locked"]:
                        ready = (grp["q"] >= 0.84) or (grp["n"] >= 2 and grp["q"] >= 0.68) or (b in cevirmen.cache)
                        if ready and b not in grp["asked"] and len(grp["asked"]) < 2:
                            if grp["shown"] is None or grp["q"] >= grp["shown_q"] + 0.10:
                                grp["asked"][b] = (grp["score"], grp["q"])
                                cevirmen.get(b, 0, "sub")
                    else:
                        # Sert kilitli: yalnızca belirgin yeni satır/devam (+%35 uzun ve temiz) gelirse güncelle
                        sh = grp["shown"] or ""
                        if len(b) >= len(sh) * 1.35 + 10 and grp["q"] >= 0.84 and b not in grp["asked"] and len(grp["asked"]) < 3:
                            grp["asked"][b] = (grp["score"], grp["q"])
                            cevirmen.get(b, 0, "sub")

                    pick = None
                    for q_txt, (qs, qq) in grp["asked"].items():
                        tr = cevirmen.cache.get(q_txt)
                        if tr is not None and q_txt != grp["shown"]:
                            better_clean = (not grp["hard_locked"]) and (grp["shown"] is None or qq >= grp["shown_q"] + 0.10)
                            longer_cont = len(q_txt) >= len(grp["shown"] or "") * 1.35 + 10
                            if better_clean or longer_cont:
                                if pick is None or qs > pick[1]:
                                    pick = (q_txt, qs, qq, tr)
                    if pick:
                        prev_grp = None
                        grp["shown"] = pick[0]
                        grp["shown_q"] = pick[2]
                        if pick[2] >= 0.84:
                            grp["hard_locked"] = True
                        if pick[3] != S.subtitle:
                            S.subtitle = pick[3]
                            S.version += 1
                            tag = "kilitli" if grp["hard_locked"] else f"yumusak q={pick[2]:.2f}"
                            cevirmen.log(f"ALTYAZI GOSTERILDI ({tag}): {pick[3][:90]!r}")
                    elif grp["shown"] is None and prev_grp is not None:
                        for q_txt in prev_grp["asked"]:
                            tr_prev = cevirmen.cache.get(q_txt)
                            if tr_prev is not None:
                                prev_grp["shown"] = q_txt
                                if tr_prev != S.subtitle:
                                    S.subtitle = tr_prev
                                    S.version += 1
                                    cevirmen.log(f"ALTYAZI GOSTERILDI (gecikmeli): {tr_prev[:90]!r}")
                                prev_grp = None
                                break
                elif S.subtitle and (now - sub_seen > 1.4 or not S.sub_enabled):
                    S.subtitle, grp = "", None
                    S.version += 1
                    cevirmen.log("ALTYAZI KALKTI")
                elif not S.subtitle and now - sub_seen > 1.4:
                    grp = None

                # ---- Arayüz yazıları: Sadece Altyazı Modunda (F7) tamamen atlanır ----
                if eff_sub_only:
                    ui_lines, hint_lines = [], []
                    seen.clear(); track.clear()
                ui_lines = [l for l in ui_lines if quality(strip_glyphs(l[0])) >= 0.70]
                if not eff_full:
                    ui_lines = [l for l in ui_lines if ui_ok(l[0])]
                clean_hints = [l for l in hint_lines if quality(strip_glyphs(l[0])) >= 0.65]
                fast_hint_texts = {l[0].strip() for l in clean_hints if quality(strip_glyphs(l[0])) >= 0.72}
                ui_lines += clean_hints
                ui_lines = merge_paragraphs(ui_lines, wide=eff_full)
                stable = []
                for l in ui_lines:
                    t = None
                    for e in track:
                        if abs(e[1] - l[1]) <= 20 and abs(e[2] - l[2]) <= 20 and similar(e[0], l[0]):
                            t = e
                            break
                    if t:
                        t[0], t[1], t[2], t[3], t[4] = l[0], l[1], l[2], t[3] + 1, now
                    else:
                        t = [l[0], l[1], l[2], 1, now]
                        track.append(t)
                    # Temiz görev/ipucu satırları 2. kareyi beklemeden ilk karede anında çevrilir
                    if t[3] >= 2 or l[0].strip() in cevirmen.cache or l[0].strip() in fast_hint_texts:
                        stable.append(l)
                track[:] = [e for e in track if now - e[4] <= 1.0]

                for l in stable:
                    is_short_ui = (len(l[0].split()) <= 4 and l[4] <= l[5] * 1.5)
                    item_kind = "hud" if (not eff_full or is_short_ui) else "note"
                    tr = cevirmen.get(l[0], 1, item_kind)
                    if tr is None or not tr.strip() or tr.strip().lower() == l[0].strip().lower():
                        continue
                    def _boxes_overlap(ax, ay, aw, ah, bx, by, bw, bh):
                        ix1, iy1 = max(ax, bx), max(ay, by)
                        ix2, iy2 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
                        if ix2 <= ix1 or iy2 <= iy1:
                            return False
                        inter = (ix2 - ix1) * (iy2 - iy1)
                        small = max(1, min(aw * ah, bw * bh))
                        return inter / small >= 0.30

                    skip_partial = False
                    l_clean = l[0].strip()
                    l_q = quality(l_clean)
                    for k, v in list(seen.items()):
                        if k == l[0]:
                            continue
                        if (abs(v[1] - l[1]) <= 22 and abs(v[2] - l[2]) <= 22) or _boxes_overlap(v[1], v[2], v[3], v[4], l[1], l[2], l[3], l[4]):
                            k_clean = k.strip()
                            if (now - v[5] < 1.4) and (
                                len(l_clean) < len(k_clean) * 0.90
                                or (len(l_clean) <= len(k_clean) + 4 and l_q < quality(k_clean) - 0.06)
                            ):
                                skip_partial = True
                                break
                            del seen[k]
                    if skip_partial:
                        continue
                    old = seen.get(l[0])
                    if old and abs(old[1] - l[1]) <= 12 and abs(old[2] - l[2]) <= 12 \
                            and abs(old[4] - l[4]) <= 0.3 * max(old[4], 1):
                        seen[l[0]] = (tr, old[1], old[2], old[3], old[4], now, old[6], old[7], old[8], old[9])
                        continue
                    bg, fg = sample_colors(shot, l[1], l[2], l[3], l[4])
                    seen[l[0]] = (tr, l[1], l[2], l[3], l[4], now, l[5], bg, fg, list(l[6]))
                for k in [k for k, v in seen.items() if now - v[5] > HOLD_SECONDS]:
                    del seen[k]
                items = [(v[0], v[1], v[2], v[3], v[4], v[6], v[7], v[8], v[9]) for v in seen.values()]
                sig = tuple(sorted((v[0], v[1] // 8, v[2] // 8) for v in items))
                if sig != last_sig:
                    last_sig = sig
                    S.items = items
                    S.version += 1
                S.err = cevirmen.status["error"] or cevirmen.status.get("note", "")
                if now - last_stat > 5:
                    last_stat = now
                    blk = [n for n, t in cevirmen._blocked.items() if t > now]
                    cevirmen.log(f"DURUM kuyruk={cevirmen.status['queue']} okunan={len(lines)} "
                                 f"altyazi_satir={len(sub_lines)} ui={len(items)} engelli={blk}")
                S.info = f"kuyruk: {cevirmen.status['queue']} | okunan satır: {len(lines)} | ekrandaki çeviri: {len(items)} | çeviri: {cevirmen.status['backend'] or '-'}"
            except Exception:
                log_error()
                time.sleep(0.5)

            base = 0.5 if S.light else 0.04
            time.sleep(max(base, (time.time() - t0) * (0.9 if S.light else 0.25)))


def draw_rounded_rect(canvas, x1, y1, x2, y2, r=14, **kw):
    r = max(2, min(r, int((x2 - x1) / 2), int((y2 - y1) / 2)))
    pts = [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(pts, smooth=True, splinesteps=16, **kw)


def main():
    root = tk.Tk()
    root.title("Anlık Çeviri v10.9")
    root.attributes("-topmost", True)
    root.resizable(False, False)

    ov = tk.Toplevel(root)
    ov.overrideredirect(True)
    ov.attributes("-topmost", True)
    ov.attributes("-transparentcolor", TRANSPARENT)
    canvas = tk.Canvas(ov, bg=TRANSPARENT, highlightthickness=0, width=10, height=10)
    canvas.pack()
    ov.geometry("1x1+0+0")
    ov.withdraw()
    root.update()

    hwnd_root = user32.GetParent(root.winfo_id()) or root.winfo_id()
    user32.SetWindowDisplayAffinity(hwnd_root, 0x11)
    state = {"hwnd_ov": None, "hidden": True}

    def apply_overlay_style():
        hwnd = user32.GetParent(ov.winfo_id()) or ov.winfo_id()
        state["hwnd_ov"] = hwnd
        style = user32.GetWindowLongW(hwnd, -20)
        user32.SetWindowLongW(hwnd, -20, style | 0x80000 | 0x20 | 0x80 | 0x08000000)
        user32.SetWindowDisplayAffinity(hwnd, 0x11)

    def show_overlay(rect):
        L, T, W, H = rect
        ov.geometry(f"{W}x{H}{L:+d}{T:+d}")
        canvas.config(width=W, height=H)
        if state["hidden"]:
            ov.deiconify()
            state["hidden"] = False
        ov.update_idletasks()
        apply_overlay_style()
        S.version += 1

    def hide_overlay():
        if not state["hidden"]:
            ov.withdraw()
            state["hidden"] = True

    # ---------- Küçük kontrol paneli ----------
    pad = {"padx": 12, "pady": 4, "sticky": "we"}
    v_on = tk.BooleanVar(value=True)
    v_sub = tk.BooleanVar(value=True)
    v_full = tk.BooleanVar(value=False)
    v_any = tk.BooleanVar(value=False)
    v_light = tk.BooleanVar(value=False)
    v_hint = tk.BooleanVar(value=True)
    v_auto = tk.BooleanVar(value=True)
    v_scan = tk.BooleanVar(value=False)
    v_sub_only = tk.BooleanVar(value=S.sub_only)
    v_focused = tk.BooleanVar(value=S.focused)

    def sync(*_):
        S.enabled = v_on.get()
        S.sub_enabled = v_sub.get()
        S.fullscreen_mode = v_full.get()
        S.any_window = v_any.get()
        S.light = v_light.get()
        S.split_hint = v_hint.get()
        S.auto_full = v_auto.get()
        S.full_scan = v_scan.get()
        if v_sub_only.get() and S.focused and not v_focused.get():
            pass
        elif v_sub_only.get() and not S.sub_only:
            v_focused.set(False)
        elif v_focused.get() and not S.focused:
            v_sub_only.set(False)
        S.sub_only = v_sub_only.get()
        S.focused = v_focused.get()
        save_settings(S.sub_scale, MODE_VALUES[cb_mode.current()] if ("cb_mode" in locals() or True) and cb_mode.current() >= 0 else "ucretsiz", S.sub_only, focused=S.focused)
        S.version += 1

    tk.Label(root, text="Tam ekran oyun/video açın, gerisi otomatik.\nBu pencereyi küçültebilirsiniz.",
             justify="center").grid(row=0, column=0, **pad)
    tk.Checkbutton(root, text="Çeviri açık (F8)", variable=v_on, command=sync).grid(row=1, column=0, **pad)
    tk.Checkbutton(root, text="Alt yazı çevirisi (F9)", variable=v_sub, command=sync).grid(row=2, column=0, **pad)
    tk.Checkbutton(root, text="Sadece alt yazı modu: menü/tabela tarama (F7)",
                   variable=v_sub_only, command=sync).grid(row=3, column=0, **pad)
    tk.Checkbutton(root, text="Odaklı oyun modu (altyazı + görev + sol ipucu + tuşlar + harita/telefon)",
                   variable=v_focused, command=sync).grid(row=4, column=0, **pad)
    tk.Checkbutton(root, text="Elle tüm ekranı oku: kitap / özel not için (F6)",
                   variable=v_scan, command=sync).grid(row=5, column=0, **pad)
    tk.Checkbutton(root, text="Menü ve telefonu otomatik tanı",
                   variable=v_auto, command=sync).grid(row=6, column=0, **pad)
    tk.Checkbutton(root, text="Görev ve tuş ipuçlarını alt yazıdan ayır",
                   variable=v_hint, command=sync).grid(row=7, column=0, **pad)
    tk.Checkbutton(root, text="Hafif mod (bilgisayar kasarsa)",
                   variable=v_light, command=sync).grid(row=8, column=0, **pad)
    tk.Checkbutton(root, text="Tam ekran olmayan pencerelerde de çalış",
                   variable=v_any, command=sync).grid(row=9, column=0, **pad)
    tk.Checkbutton(root, text="Hep ana ekranın tamamını kullan",
                   variable=v_full, command=sync).grid(row=10, column=0, **pad)

    MODE_LABELS = [
        "1 · Ücretsiz (Google/Edge)",
        "2 · Gemini Hibrit (Altyazı=Gemini, Menü=Hızlı)",
        "3 · Claude Hibrit (Altyazı=Claude, Menü=Hızlı)",
    ]
    MODE_VALUES = ["ucretsiz", "gemini", "claude"]
    v_scale = tk.IntVar(value=int(round(S.sub_scale * 100)))
    fm = tk.Frame(root)
    fm.grid(row=12, column=0, **pad)
    tk.Label(fm, text="Çeviri:").pack(side="left")
    cb_mode = ttk.Combobox(fm, values=MODE_LABELS, state="readonly", width=28)
    cb_mode.pack(side="left", padx=4)

    def ask_key():
        from tkinter import simpledialog
        cur = MODE_VALUES[cb_mode.current()] if cb_mode.current() >= 0 else "gemini"
        which = "claude" if cur == "claude" else "gemini"
        lbl = "Claude" if which == "claude" else "Gemini"
        val = simpledialog.askstring(
            f"{lbl} API Anahtarı",
            f"{lbl} API anahtarınızı yapıştırıp Tamam'a basın:",
            parent=root,
        )
        if val and val.strip():
            cevirmen.save_api_key(which, val.strip())
            cb_mode.current(MODE_VALUES.index(which))
            cevirmen.set_mode(which)
            save_settings(S.sub_scale, which, S.sub_only)
            S.version += 1

    def ask_prompt():
        from tkinter import simpledialog
        val = simpledialog.askstring(
            "Ek Çeviri Talimatı (İsteğe Bağlı)",
            "Gemini/Claude çeviri tonu için özel not (boş bırakırsan varsayılan kullanılır):\n"
            "Örn: Küfürleri yumuşatma | Orta çağ dili kullan | Daha kısa çevir",
            initialvalue=S.custom_prompt,
            parent=root,
        )
        if val is not None:
            S.custom_prompt = val.strip()
            cevirmen.set_custom_prompt(S.custom_prompt)
            save_settings(S.sub_scale, MODE_VALUES[cb_mode.current()] if cb_mode.current() >= 0 else "ucretsiz", S.sub_only, S.custom_prompt)
            S.version += 1

    ttk.Button(fm, text="Anahtar Gir", width=10, command=ask_key).pack(side="left", padx=2)
    ttk.Button(fm, text="Ek Talimat", width=10, command=ask_prompt).pack(side="left", padx=2)
    _m0 = load_settings().get("mod", "ucretsiz")
    cb_mode.current(MODE_VALUES.index(_m0) if _m0 in MODE_VALUES else 0)
    cevirmen.set_custom_prompt(S.custom_prompt)
    cevirmen.set_mode(MODE_VALUES[cb_mode.current()])

    def on_mode(*_):
        cevirmen.set_mode(MODE_VALUES[cb_mode.current()])
        save_settings(S.sub_scale, MODE_VALUES[cb_mode.current()], S.sub_only)
        S.version += 1

    cb_mode.bind("<<ComboboxSelected>>", on_mode)

    def sync_scale(*_):
        try:
            S.sub_scale = max(0.5, min(2.0, int(v_scale.get()) / 100))
            save_settings(S.sub_scale, MODE_VALUES[cb_mode.current()] if cb_mode.current() >= 0 else "ucretsiz", S.sub_only)
        except Exception:
            pass
        S.version += 1

    fr = tk.Frame(root)
    fr.grid(row=11, column=0, **pad)
    tk.Label(fr, text="Alt yazı boyutu (%):").pack(side="left")
    tk.Spinbox(fr, from_=50, to=200, increment=5, width=5, textvariable=v_scale,
               command=sync_scale).pack(side="left", padx=6)

    def quit_app():
        S.running = False
        try:
            cevirmen._save_memory_if_needed(force=True)
        except Exception:
            pass
        root.destroy()

    ttk.Button(root, text="Çıkış (F10)", command=quit_app).grid(row=13, column=0, **pad)
    status_lbl = tk.Label(root, text=S.status, fg="gray30", wraplength=340, justify="left")
    status_lbl.grid(row=14, column=0, **pad)
    root.protocol("WM_DELETE_WINDOW", quit_app)
    v_scale.trace_add("write", lambda *_: sync_scale())
    root.after(8000, root.iconify)

    # ---------- Gerçek oyun simgelerini koruyarak (etrafından akarak) metin çizici ----------
    def draw_around_icons(tr, x, y, w, h, lh, bg, fg, icon_rects, W):
        base = max(10, int(lh * 0.85)) // 2 * 2
        ww = max(int(w * 1.12) + 6, 140)
        x0 = max(4, min(x, W - ww - 6))
        words = tr.split()

        def collides(rx1, ry1, rx2, ry2):
            for ix1, iy1, ix2, iy2 in icon_rects:
                if rx1 < ix2 + 3 and rx2 > ix1 - 3 and ry1 < iy2 + 2 and ry2 > iy1 - 2:
                    return ix2 + 5
            return None

        chosen = None
        for sc in (1.0, 0.9, 0.8, 0.72, 0.64):
            fsize = max(9, int(base * sc))
            fnt = tkfont.Font(family="Segoe UI", size=-fsize, weight="bold")
            sp_w = max(3, fnt.measure(" "))
            line_h = max(fnt.metrics("linespace"), int(lh * sc))
            placed = []
            cx, cy = x0, y
            for wd in words:
                tw = fnt.measure(wd)
                for _ in range(4):
                    if cx > x0 and cx + tw > x0 + ww:
                        cx = x0
                        cy += line_h
                    jump_x = collides(cx, cy, cx + tw, cy + line_h)
                    if jump_x is not None:
                        cx = jump_x
                        if cx + tw > x0 + ww:
                            cx = x0
                            cy += line_h
                    else:
                        break
                placed.append((cx, cy, wd, tw))
                cx += tw + sp_w
            total_h = (placed[-1][1] + line_h - y) if placed else line_h
            chosen = (fnt, line_h, placed, total_h)
            if total_h <= max(h, lh) * 1.4 + 6 or sc == 0.64:
                break

        fnt, line_h, placed, total_h = chosen
        max_x = max([p[0] + p[3] for p in placed] + [x + w])
        canvas.create_rectangle(min(x0, x) - 3, y - 2, max_x + 4,
                                max(y + total_h, y + h) + 3, fill=bg, outline="")
        for ix1, iy1, ix2, iy2 in icon_rects:
            canvas.create_rectangle(ix1 - 1, iy1 - 1, ix2 + 1, iy2 + 1, fill=TRANSPARENT, outline="")
        for px, py, wd, _tw in placed:
            canvas.create_text(px, py + line_h / 2, text=wd, fill=fg, anchor="w", font=fnt)

    # ---------- Çizim ----------
    def draw():
        canvas.delete("all")
        if S.rect is None or not S.enabled:
            return
        W, H = S.rect[2], S.rect[3]

        # Diyalog alt yazısının kaplayacağı sabit alanı önceden hesapla (y2=0.922*H -> alttaki görev satırı ASLA kapanmaz!)
        sub_box = None
        if S.sub_enabled and S.subtitle:
            _sbase = max(16, min(int(H * 0.055), int(H * 0.031 * S.sub_scale))) // 2 * 2
            _sbar_w = int(W * 0.62)
            _sbar_h = int(_sbase * 2.55) + 20
            _sx1 = (W - _sbar_w) // 2
            _sx2 = _sx1 + _sbar_w
            _sy2 = int(H * 0.922)
            _sy1 = _sy2 - _sbar_h
            sub_box = (_sx1, _sy1, _sx2, _sy2, _sbase, _sbar_w, _sbar_h)

        placed_rects = []

        def _overlaps_any(rx1, ry1, rx2, ry2):
            for px1, py1, px2, py2 in placed_rects:
                ix1, iy1 = max(rx1, px1), max(ry1, py1)
                ix2, iy2 = min(rx2, px2), min(ry2, py2)
                if ix2 > ix1 and iy2 > iy1:
                    inter = (ix2 - ix1) * (iy2 - iy1)
                    area = max(1, min((rx2 - rx1) * (ry2 - ry1), (px2 - px1) * (py2 - py1)))
                    if inter / area >= 0.35:
                        return True
            return False

        for tr, x, y, w, h, lh, bg, fg, icon_rects in sorted(S.items, key=lambda it: (it[2], it[1])):
            # Diyalog şeridi aktifken onun üstüne düşen kopya satırları çizme (alttaki görev satırları y >= _sy2 güvenle çizilir)
            if sub_box is not None:
                sx1, sy1, sx2, sy2 = sub_box[0], sub_box[1], sub_box[2], sub_box[3]
                cy_it = y + h / 2
                cx_it = x + w / 2
                if sx1 <= cx_it <= sx2 and sy1 - 4 <= cy_it <= sy2 - 2:
                    continue

            has_inline_icon = any((ix1 > x + 4 and ix2 < x + w - 4) for ix1, iy1, ix2, iy2 in icon_rects)
            if icon_rects and has_inline_icon:
                if _overlaps_any(x, y, x + w, y + h):
                    continue
                draw_around_icons(tr, x, y, w, h, lh, bg, fg, icon_rects, W)
                placed_rects.append((x - 2, y - 2, x + w + 2, y + h + 2))
                continue
            # Sağ/sol kenarda simgesi olan tek satırlık butonlar (TAKE PHOTO [R2], EXIT [○], [△] CASH):
            # Simgenin dışından hizalanır, asla alt satıra sarkıp titremez ve simgeye dokunmaz!
            if icon_rects and not has_inline_icon and (h <= lh * 1.55):
                right_icons = [ix1 for ix1, _, _, _ in icon_rects if ix1 >= x + w - 4]
                left_icons = [ix2 for _, _, ix2, _ in icon_rects if ix2 <= x + 4]
                base_e = max(10, int(lh * 0.84)) // 2 * 2
                if right_icons and (x + w / 2) > W * 0.65:
                    rx_anchor = min(x + w, min(right_icons) - 4)
                    t = None
                    bb = None
                    for sc in (0.96, 0.88, 0.80, 0.72, 0.64):
                        t = canvas.create_text(rx_anchor, y, text=tr, fill=fg, anchor="ne",
                                               font=("Segoe UI", -max(9, int(base_e * sc)), "bold"))
                        bb = canvas.bbox(t)
                        if bb and (bb[2] - bb[0]) <= max(w * 2.4, 220) or sc == 0.64:
                            break
                        canvas.delete(t)
                    if bb:
                        rx1, ry1 = min(bb[0], x) - 3, min(bb[1], y) - 1
                        rx2, ry2 = min(rx_anchor + 2, min(right_icons) - 2), max(bb[3], y + h) + 1
                        if _overlaps_any(rx1, ry1, rx2, ry2):
                            canvas.delete(t)
                            continue
                        r = canvas.create_rectangle(rx1, ry1, rx2, ry2, fill=bg, outline="")
                        canvas.tag_lower(r, t)
                        placed_rects.append((rx1, ry1, rx2, ry2))
                    continue
                elif left_icons:
                    lx_anchor = max(x, max(left_icons) + 4)
                    t = None
                    bb = None
                    for sc in (0.96, 0.88, 0.80, 0.72, 0.64):
                        t = canvas.create_text(lx_anchor, y, text=tr, fill=fg, anchor="nw",
                                               font=("Segoe UI", -max(9, int(base_e * sc)), "bold"))
                        bb = canvas.bbox(t)
                        if bb and (bb[2] - bb[0]) <= max(w * 2.4, 220) or sc == 0.64:
                            break
                        canvas.delete(t)
                    if bb:
                        rx1, ry1 = max(max(left_icons) + 2, lx_anchor - 2), min(bb[1], y) - 1
                        rx2, ry2 = max(bb[2], x + w) + 3, max(bb[3], y + h) + 1
                        if _overlaps_any(rx1, ry1, rx2, ry2):
                            canvas.delete(t)
                            continue
                        r = canvas.create_rectangle(rx1, ry1, rx2, ry2, fill=bg, outline="")
                        canvas.tag_lower(r, t)
                        placed_rects.append((rx1, ry1, rx2, ry2))
                    continue

            base = max(10, int(lh * 0.84)) // 2 * 2
            multi = h > lh * 1.55
            cxn = x + w / 2
            # Sağ alt bildirim kartı (gta6 - 3.jpg) veya telefon baloncuğu: orijinal kutunun içine sıkıca sığdır!
            in_card_or_phone = multi or (x >= W * 0.32 and x + w <= W * 0.99 and y >= H * 0.10 and y <= H * 0.98 and w <= W * 0.34)
            is_bottom_obj = (y >= H * 0.915 and abs(cxn - W / 2) <= W * 0.28)

            def put(ax, ay, anchor, ww, just, max_h_mult=1.22):
                scales = (0.96, 0.88, 0.80, 0.72, 0.64, 0.56, 0.50) if in_card_or_phone else (1.0, 0.9, 0.8, 0.7, 0.62)
                for sc in scales:
                    t = canvas.create_text(ax, ay, text=tr, fill=fg, anchor=anchor, width=ww, justify=just,
                                           font=("Segoe UI", -max(9, int(base * sc)), "bold"))
                    bb = canvas.bbox(t)
                    if bb and (bb[3] - bb[1] <= max(h, lh) * max_h_mult + 4 or sc == scales[-1]):
                        break
                    canvas.delete(t)
                return t, bb

            if is_bottom_obj:
                # Alt görev satırı (ör. "Grab the cash", "Drive to Hamlet"): diyalog şeridinin hemen altında temiz ve ortalı
                ww = int(min(max(w * 1.75, 220), W * 0.56))
                obj_y = max(y, sub_box[3] + 6) if sub_box is not None else y
                t, bb = put(W / 2, obj_y, "n", ww, "center", max_h_mult=1.35)
                rx1, ry1 = min(bb[0], x) - 8, bb[1] - 3
                rx2, ry2 = max(bb[2], x + w) + 8, bb[3] + 3
                if _overlaps_any(rx1, ry1, rx2, ry2):
                    canvas.delete(t)
                    continue
                r = draw_rounded_rect(canvas, rx1, ry1, rx2, ry2, r=10, fill="#0d0e13", outline="#242836", width=1)
                canvas.tag_lower(r, t)
                placed_rects.append((rx1, ry1, rx2, ry2))
                continue

            if multi:
                # Çok satırlı kart / telefon baloncuğu: asla kutu dışına (fotoğraf/ikon/yol) taşma
                ww = max(min(w + 6, W - x - 8), 80)
                x0 = max(4, min(x, W - ww - 6))
                t, bb = put(x0 + 1, y, "nw", ww, "left", max_h_mult=1.18)
            elif in_card_or_phone and x >= W * 0.72 and y >= H * 0.76:
                # Sağ alt bildirim kartındaki tek satırlar sola/sağa taşmasın
                ww = max(min(w + 10, W - x - 8), 80)
                x0 = max(4, min(x, W - ww - 6))
                t, bb = put(x0 + 1, y, "nw", ww, "left", max_h_mult=1.20)
            else:
                if cxn > W * 0.80:
                    ww = int(min(max(w * 1.45, 130), W - 12))
                    t, bb = put(min(W - 6, x + w), y, "ne", ww, "right")
                elif cxn >= W * 0.55:
                    ww = max(min(int(w * 1.10) + 6, W - x - 8), 90)
                    x0 = max(4, min(x, W - ww - 6))
                    t, bb = put(x0 + 1, y, "nw", ww, "left")
                elif cxn < W * 0.38:
                    ww = int(min(max(w * 1.5, 140), W - 12))
                    t, bb = put(max(4, x), y, "nw", ww, "left")
                else:
                    ww = int(min(max(w * 1.4, 130), W - 12))
                    t, bb = put(min(W - ww / 2 - 6, max(ww / 2 + 6, cxn)), y, "n", ww, "center")

            if not bb:
                canvas.delete(t)
                continue
            rx1 = min(bb[0], x) - 2
            ry1 = min(bb[1], y) - 2
            rx2 = max(bb[2], x + w) + 2
            ry2 = max(bb[3], y + h) + 2
            if _overlaps_any(rx1, ry1, rx2, ry2):
                canvas.delete(t)
                continue
            r = canvas.create_rectangle(rx1, ry1, rx2, ry2, fill=bg, outline="")
            canvas.tag_lower(r, t)
            placed_rects.append((rx1, ry1, rx2, ry2))

        # Diyalog Alt Yazısı: %100 SABİT BOYUT ve SABİT KONUMDA KOYU ŞERİT (alttaki görev satırına asla binmez)
        if sub_box is not None:
            x1, y1, x2, y2, base, bar_w, bar_h = sub_box
            cy = (y1 + y2) / 2
            cx = W / 2
            text_w = bar_w - 48
            fnt = ("Segoe UI", -base, "bold")
            pill = draw_rounded_rect(canvas, x1, y1, x2, y2, r=16, fill="#0d0e13", outline="#1d202a", width=1)
            t_sh = canvas.create_text(cx + 1, cy + 1, text=S.subtitle, fill="#000000", anchor="center",
                                      width=text_w, justify="center", font=fnt)
            t = canvas.create_text(cx, cy, text=S.subtitle, fill="#ffffff", anchor="center",
                                   width=text_w, justify="center", font=fnt)
            bb = canvas.bbox(t)
            if bb and (bb[3] - bb[1]) > (bar_h - 12):
                small = max(13, int(base * 0.82)) // 2 * 2
                sfnt = ("Segoe UI", -small, "bold")
                canvas.itemconfig(t_sh, font=sfnt)
                canvas.itemconfig(t, font=sfnt)
            canvas.tag_lower(pill, t_sh)

    # ---------- Ana döngü ----------
    keys = {}
    memo = {"v": -1, "t": 0.0, "last": None}

    def pressed(vk):
        down = bool(user32.GetAsyncKeyState(vk) & 0x8000)
        was = keys.get(vk, False)
        keys[vk] = down
        return down and not was

    def refresh_target():
        own = (state["hwnd_ov"], hwnd_root)
        if S.fullscreen_mode:
            rect = (PRIMARY["left"], PRIMARY["top"], PRIMARY["width"], PRIMARY["height"])
            S.status = "Çalışıyor (ana ekran)" if S.enabled else "Kapalı"
        else:
            fg = user32.GetForegroundWindow()
            if fg in own:
                hwnd = memo.get("last")
            else:
                hwnd = fg
            rect = target_rect(hwnd) if hwnd else None
            if fg not in own:
                memo["last"] = hwnd if rect else None
            if rect is None:
                S.status = "Bekleniyor: tam ekran oyun veya Remote Play / Chiaki / Cloud Gaming penceresi"
            elif S.enabled:
                if S.full_scan:
                    S.status = "Çalışıyor | TÜM EKRAN OKUMA AÇIK (F6 ile kapat)"
                elif S.sub_only:
                    S.status = "Çalışıyor | SADECE ALT YAZI MODU (F7 ile değiştir)"
                elif S.focused:
                    S.status = "Çalışıyor | ODAKLI OYUN MODU"
                else:
                    S.status = "Çalışıyor"
            else:
                S.status = "Kapalı"
        target = rect if S.enabled else None
        if target != S.rect:
            S.rect = target
            S.sub_bottom = 0.0
            cevirmen.log(f"HEDEF PENCERE: {target}")
            S.items, S.subtitle = [], ""
            if target:
                show_overlay(target)
            else:
                hide_overlay()
            S.version += 1

    def tick():
        if not S.running:
            return
        if pressed(VK_F10):
            quit_app()
            return
        if pressed(VK_F6):
            v_scan.set(not v_scan.get())
            sync()
        if pressed(VK_F7):
            v_sub_only.set(not v_sub_only.get())
            sync()
        if pressed(VK_F9):
            v_sub.set(not v_sub.get())
            sync()
        if pressed(VK_F8):
            v_on.set(not v_on.get())
            sync()
        now = time.time()
        if now - memo["t"] >= 0.7:
            memo["t"] = now
            refresh_target()
        if S.version != memo["v"]:
            memo["v"] = S.version
            draw()
        txt = S.status + ("\n" + S.info if S.info else "")
        if S.err:
            txt += "\nHATA: " + S.err
        status_lbl.config(text=txt, fg=("red" if S.err else "gray30"))
        root.after(25, tick)

    threading.Thread(target=worker, daemon=True).start()
    tick()
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        with open(os.path.join(HERE, "hata.txt"), "a", encoding="utf-8") as f:
            f.write(traceback.format_exc())
