# traltyazi_ai (v10.9)

Lightweight, real-time English-to-Turkish OCR subtitle and HUD overlay translator built for Windows PC gaming, Cloud Gaming (GeForce NOW, Boosteroid, Xbox Cloud Gaming, Amazon Luna), PS Remote Play, and Chiaki / Chiaki-ng.

## Key Features
- **Low-Overhead Screen Capture & OCR:** Uses `mss` + native Windows OCR (`winocr`) with minimal CPU/GPU impact—designed to run smoothly alongside streaming clients even on entry-level GPUs.
- **Focused & Full-Screen Modes:**
  - **Odaklı Oyun Modu (Focused Mode):** Scans only the bottom subtitle strip and upper-left tutorial/notification box for maximum performance, with automatic expansion when in-game maps or phone screens open.
  - **Tam Ekran / HUD Modu:** Translates dialogue subtitles, mission objectives, in-game phone messages, menus, and button prompts.
- **Multi-Backend Translation:** Combines fast Google Translate fallback with optional Gemini or Anthropic Claude APIs for context-aware, natural Turkish dialogue and slang translation.
- **Translation Memory & Noise Filtering:** Local translation cache, OCR flicker/garbage filtering, and Turkish-text detection to prevent re-translating already-translated overlays.
- **Click-Through Transparent Overlay:** Renders clean Turkish subtitles directly over Borderless/Maximized game or stream windows without stealing focus.

## Requirements
- Windows 10 / 11 (with English OCR language pack enabled in Windows)
- Python 3.10+
- Dependencies:
  ```bash
  pip install -r requirements.txt
  ```

## Quick Start (Windows)
1. Install Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. *(Optional)* For higher-quality AI translation, copy `gemini_anahtar_ornek.txt` to `gemini_anahtar.txt` (or `anahtar_ornek.txt` to `anahtar.txt` for Claude) and paste your API key—or enter it directly from the app's settings UI.
3. Run `BASLAT.bat` (or `pythonw gta_ceviri.pyw`).
4. Run your game or stream client (Chiaki-ng / PS Remote Play / GeForce NOW) in **Borderless** or **Maximized** window mode.

> See `BENI_OKU_ONCE.txt` and `OKU.txt` for Turkish setup instructions and troubleshooting (`TANI.bat`).

## License
MIT License — see `LICENSE` for details.
