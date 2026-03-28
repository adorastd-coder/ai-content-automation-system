#!/usr/bin/env python3
"""
videng_ch2.py — RSVP Video Engine for Adora Studios (Channel 2)
================================================================
Version: 4.0  |  Pipeline: scraper → script → [videng] → meta → uploader

━━━ WHAT'S NEW IN v4.0 (5 psychology-backed upgrades) ━━━━━━━

  UPGRADE 1 — HARD 20-SECOND CAP
    Scripts are trimmed to MAX_WORDS=45 at 0.45s avg pace = ~20s.
    42% of viewers complete Shorts under 20s vs 18% at 60s.
    Completion rate is the #1 algorithm signal in 2025.

  UPGRADE 2 — LOOP ENDING (biggest algorithm unlock)
    Last 3 frames = copy of first 3 frames (first word re-rendered).
    Brain sees the video "restart" → passive replay fires.
    Each replay counts as an engaged view in the algorithm.

  UPGRADE 3 — OPEN LOOP HOOK (neuroscience: Zeigarnik Effect)
    First word always gets class "hook" regardless of AI classification.
    Hook class = underline bar + glow = maximum visual anchor.
    Brain cannot scroll away from an unresolved visual promise.

  UPGRADE 4 — SHOCK WORD EXTENDED GAP (10 frames, was 7)
    After the most surprising word, blank gap extends from 7 → 10 frames.
    At 42fps this = +71ms of silence = brain registers the surprise.
    Rewatch intent spikes when the shock word has time to land.

  UPGRADE 5 — NUMBER PULSE ANIMATION (novelty response)
    Number words get 4 rendered frames at scales 100→108→115→108→100%.
    Scale pulse triggers the visual cortex novelty response.
    $35, 1971, 400% — credibility anchors that also *feel* important.

━━━ UNCHANGED (already optimal) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  Word color classes, phonk music, 42fps, 1080x1920, Pillow render,
  AI word classification, Jamendo/Pixabay auto-download, vignette+logo.

━━━ SETUP ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  GitHub Secrets:
    DATABASE_URL         Supabase connection string
    OPENAI_API_KEY       Groq API key
    JAMENDO_CLIENT_ID    free from devportal.jamendo.com
    PIXABAY_API_KEY      free from pixabay.com/api/docs/ (fallback)

  env/config.ini sections: [db] [groq] [jamendo] [pixabay] [videng]

  Logo: assets/logo.png (80x80px transparent PNG)
  Font: assets/Poppins-Bold.ttf (falls back to system fonts)

━━━ TIME BUDGET (GitHub Actions free tier ~66 min/day) ━━━━━━━

  Per video:  AI call ~1s + frame render ~2-4min + ffmpeg ~30s
  Shorter videos (20s cap) = fewer frames = faster render than v3.
  3 videos/day: ~9-15 minutes total. Better margin than v3.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import subprocess
import configparser
import time
import urllib.request
import urllib.parse
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from collections import Counter

import psycopg2
import psycopg2.extras
from PIL import Image, ImageDraw, ImageFont
from openai import OpenAI

# ═══════════════════════════════════════════════════════════════
# PATHS
# ═══════════════════════════════════════════════════════════════
BASE_DIR     = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
CONFIG_PATH  = PROJECT_ROOT / "env" / "config.ini"

LOG_DIR    = BASE_DIR / "logs"
FINAL_DIR  = BASE_DIR / "final_videos"
FRAMES_DIR = BASE_DIR / "_frames"
MUSIC_DIR  = BASE_DIR / "music"
ASSETS_DIR = BASE_DIR / "assets"
MUSIC_LIB  = BASE_DIR / "music_library.json"
LOGO_PATH  = ASSETS_DIR / "logo.png"

for _d in (LOG_DIR, FINAL_DIR, FRAMES_DIR, MUSIC_DIR, ASSETS_DIR):
    _d.mkdir(parents=True, exist_ok=True)
for _mood in ("hype", "dark", "neutral", "uplifting"):
    (MUSIC_DIR / _mood).mkdir(exist_ok=True)

# ═══════════════════════════════════════════════════════════════
# LOGGING
# ═══════════════════════════════════════════════════════════════
logger = logging.getLogger("videng")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    _sh  = logging.StreamHandler()
    _sh.setFormatter(_fmt)
    _fh  = logging.FileHandler(LOG_DIR / "videng.log", encoding="utf-8")
    _fh.setFormatter(_fmt)
    logger.addHandler(_sh)
    logger.addHandler(_fh)

# ═══════════════════════════════════════════════════════════════
# CONFIG
# ═══════════════════════════════════════════════════════════════
cfg = configparser.ConfigParser()
if CONFIG_PATH.exists():
    try:
        cfg.read(CONFIG_PATH)
        logger.info(f"Config loaded from {CONFIG_PATH}")
    except Exception as e:
        logger.warning(f"config.ini unreadable: {e}")

def _cfg(section: str, option: str, fallback: str = "") -> str:
    try:
        return cfg.get(section, option, fallback=fallback).strip()
    except Exception:
        return fallback

def _get(env_key: str, section: str, option: str, fallback: str = "") -> str:
    return os.getenv(env_key, "").strip() or _cfg(section, option, fallback)

DB_URL            = _get("DATABASE_URL",      "db",      "database_url")
API_KEY           = _get("OPENAI_API_KEY",    "groq",    "api_key")
BASE_URL          = _get("OPENAI_BASE_URL",   "groq",    "base_url") or "https://api.groq.com/openai/v1"
AI_MODEL          = _get("VIDENG_MODEL",      "groq",    "videng_model") or "llama-3.1-8b-instant"
JAMENDO_CLIENT_ID = _get("JAMENDO_CLIENT_ID", "jamendo", "client_id")
PIXABAY_API_KEY   = _get("PIXABAY_API_KEY",   "pixabay", "api_key")

if not DB_URL:  raise RuntimeError("DATABASE_URL not set")
if not API_KEY: raise RuntimeError("OPENAI_API_KEY (Groq key) not set")
if not JAMENDO_CLIENT_ID:
    logger.warning("JAMENDO_CLIENT_ID not set — Jamendo auto-download disabled")
if not PIXABAY_API_KEY:
    logger.warning("PIXABAY_API_KEY not set — Pixabay fallback disabled")

BATCH_SIZE   = int(os.getenv("VIDEO_BATCH_SIZE", _cfg("videng", "batch_size", "3")))
MUSIC_VOLUME = float(_cfg("videng", "music_volume", "0.15"))

# ═══════════════════════════════════════════════════════════════
# AI CLIENT
# ═══════════════════════════════════════════════════════════════
ai_client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

# ═══════════════════════════════════════════════════════════════
# VIDEO CONSTANTS
# ═══════════════════════════════════════════════════════════════
FPS          = 42
W, H         = 1080, 1920
BASE_FONT_SZ = 130

# ── UPGRADE 1: Hard 20-second cap ───────────────────────────
# At avg 0.45s/word (mix of classes), 45 words ≈ 20s.
# Script is trimmed to this before frame generation.
MAX_WORDS = 45

# ═══════════════════════════════════════════════════════════════
# WORD RENDER CLASSES
# ═══════════════════════════════════════════════════════════════
RENDER_CLASSES = {"normal", "emphasis", "shock", "hook", "whisper", "number"}

# Display duration per class (seconds at 42fps)
CLASS_DUR: Dict[str, float] = {
    "normal":   0.50,
    "emphasis": 0.60,
    "shock":    0.65,
    "hook":     0.65,
    "whisper":  0.42,
    "number":   0.58,
}

# Font scale multiplier per class
CLASS_SCALE: Dict[str, float] = {
    "normal":   1.00,
    "emphasis": 1.00,
    "shock":    1.15,
    "hook":     1.00,
    "whisper":  0.85,
    "number":   1.00,
}

# Gap frames after each word per class (42fps)
# ── UPGRADE 4: shock gap raised 7 → 10 (71ms extra silence) ──
CLASS_GAP: Dict[str, int] = {
    "normal":   5,
    "emphasis": 5,
    "shock":    10,   # was 7 — extended for emotional landing
    "hook":     6,
    "whisper":  3,
    "number":   6,
}

# ── UPGRADE 5: Number pulse scale keyframes (100→108→115→108→100%) ──
# Applied as 5 rendered frames at different scales before the full-dur frames.
NUMBER_PULSE_SCALES = [1.00, 1.08, 1.15, 1.08, 1.00]

# ═══════════════════════════════════════════════════════════════
# COLOR SCHEMES
# ═══════════════════════════════════════════════════════════════
SCHEMES: Dict[str, Tuple[str, str, str]] = {
    "hype":      ("#0a0a0a", "#FFFFFF", "#FF3030"),
    "dark":      ("#0a0a0a", "#FFFFFF", "#FFD700"),
    "neutral":   ("#0a0a0a", "#FFFFFF", "#00FF87"),
    "uplifting": ("#0a0a0a", "#FFFFFF", "#00C2FF"),
}

def hex_rgb(h: str) -> Tuple[int, int, int]:
    h = h.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

# ═══════════════════════════════════════════════════════════════
# MUSIC SEARCH QUERIES per mood
# ═══════════════════════════════════════════════════════════════
MOOD_QUERIES: Dict[str, List[str]] = {
    "hype":      ["phonk", "dark trap beat", "aggressive instrumental"],
    "dark":      ["dark ambient", "eerie instrumental", "mysterious beat"],
    "neutral":   ["lofi hip hop", "chill beats", "study music instrumental"],
    "uplifting": ["upbeat instrumental", "positive hip hop", "inspiring background"],
}

# ═══════════════════════════════════════════════════════════════
# FONT  (cached by size)
# ═══════════════════════════════════════════════════════════════
FONT_CANDIDATES = [
    ASSETS_DIR / "Poppins-Bold.ttf",
    Path("/usr/share/fonts/truetype/google-fonts/Poppins-Bold.ttf"),
    Path("/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    Path("C:/Windows/Fonts/arialbd.ttf"),
]
_font_cache: Dict[int, ImageFont.FreeTypeFont] = {}

def get_font(size: int) -> ImageFont.FreeTypeFont:
    size = int(size)
    if size in _font_cache:
        return _font_cache[size]
    for path in FONT_CANDIDATES:
        if Path(path).exists():
            try:
                f = ImageFont.truetype(str(path), size)
                _font_cache[size] = f
                return f
            except Exception:
                continue
    logger.warning("No TTF font — using Pillow default (quality will be poor)")
    f = ImageFont.load_default()
    _font_cache[size] = f
    return f

# ═══════════════════════════════════════════════════════════════
# CACHED ASSETS
# ═══════════════════════════════════════════════════════════════
_logo_cache:     Optional[Image.Image] = None
_logo_checked    = False
_vignette_cache: Optional[Image.Image] = None

def get_logo() -> Optional[Image.Image]:
    global _logo_cache, _logo_checked
    if _logo_checked:
        return _logo_cache
    _logo_checked = True
    if LOGO_PATH.exists():
        try:
            img = Image.open(LOGO_PATH).convert("RGBA")
            # Strip white/near-white background pixels → transparent
            data = img.getdata()
            new_data = []
            for r, g, b, a in data:
                if r > 230 and g > 230 and b > 230:
                    new_data.append((r, g, b, 0))
                else:
                    new_data.append((r, g, b, a))
            img.putdata(new_data)
            img = img.resize((120, 120), Image.LANCZOS)
            _logo_cache = img
            logger.info("Logo loaded")
        except Exception as e:
            logger.warning(f"Logo load failed: {e}")
    return _logo_cache

def get_vignette() -> Image.Image:
    global _vignette_cache
    if _vignette_cache is not None:
        return _vignette_cache
    vig  = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(vig)
    steps = 60
    for i in range(steps):
        ratio = i / steps
        alpha = int(180 * ((1 - ratio) ** 2.5))
        m = int(ratio * min(W, H) * 0.5)
        box = [m, m, W - m, H - m]
        if box[2] > box[0] and box[3] > box[1]:
            draw.rectangle(box, outline=(0, 0, 0, alpha), width=3)
    _vignette_cache = vig
    return vig

def apply_vignette_logo(img: Image.Image) -> Image.Image:
    vig  = get_vignette()
    base = img.convert("RGBA")
    base.alpha_composite(vig)
    logo = get_logo()
    if logo:
        lx = W - logo.width - 30
        ly = H - logo.height - 30
        base.alpha_composite(logo, dest=(lx, ly))
    return base.convert("RGB")


# ═══════════════════════════════════════════════════════════════
# AUTO MUSIC DOWNLOADER
# ═══════════════════════════════════════════════════════════════

def _http_get(url: str, timeout: int = 30) -> Optional[bytes]:
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "AdoraStudios-YTSYS/4.0"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception as e:
        logger.debug(f"  HTTP GET failed {url[:70]}: {e}")
        return None

def _download_file(url: str, dest: Path, timeout: int = 90) -> bool:
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "AdoraStudios-YTSYS/4.0"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
        if len(data) < 50_000:
            logger.warning(f"  File too small ({len(data)} bytes) — rejected")
            return False
        dest.write_bytes(data)
        logger.info(f"  Saved: {dest.name} ({len(data)//1024} KB)")
        return True
    except Exception as e:
        logger.warning(f"  Download failed: {e}")
        return False

def _jamendo_fetch(query: str) -> Optional[Tuple[str, str, str]]:
    """Returns (safe_name, artist, audio_url) or None."""
    if not JAMENDO_CLIENT_ID:
        return None

    # Try with audiodownload_allowed first, then without (broader fallback)
    param_sets = [
        {   # Attempt 1: strict — only tracks with direct download
            "client_id": JAMENDO_CLIENT_ID,
            "format": "json", "limit": "10",
            "search": query,
            "audioformat": "mp32",
            "audiodownload_allowed": "true",
            "boost": "downloads_week",
        },
        {   # Attempt 2: broad — any track, use streaming 'audio' URL
            "client_id": JAMENDO_CLIENT_ID,
            "format": "json", "limit": "10",
            "search": query,
            "boost": "downloads_week",
        },
    ]

    for params in param_sets:
        raw = _http_get(
            f"https://api.jamendo.com/v3.0/tracks/?{urllib.parse.urlencode(params)}"
        )
        if not raw:
            continue
        try:
            results = json.loads(raw).get("results", [])
            logger.debug(f"  Jamendo '{query}': {len(results)} tracks")
            for t in results:
                # Prefer direct download, fall back to streaming audio URL
                audio = t.get("audiodownload") or t.get("audio", "")
                if not audio:
                    continue
                name   = re.sub(r"[^a-z0-9]", "_", t.get("name", "track").lower())[:28]
                artist = t.get("artist_name", "Jamendo artist")
                logger.info(f"  Jamendo found: {name} by {artist}")
                return name, artist, audio
        except Exception as e:
            logger.warning(f"  Jamendo parse error: {e}")

    return None
def _pixabay_fetch(query: str) -> Optional[Tuple[str, str]]:
    """Returns (safe_name, audio_url) or None."""
    if not PIXABAY_API_KEY:
        return None
    params = urllib.parse.urlencode({
        "key": PIXABAY_API_KEY, "q": query, "per_page": "10"
    })
    raw = _http_get(f"https://pixabay.com/api/music/?{params}")
    if not raw:
        return None
    try:
        hits = json.loads(raw).get("hits", [])
        for t in hits:
            audio = t.get("audio") or t.get("audiodownload", "")
            if not audio:
                continue
            name = re.sub(r"[^a-z0-9]", "_", t.get("title", "track").lower())[:28]
            return name, audio
    except Exception as e:
        logger.warning(f"  Pixabay parse error: {e}")
    return None

def _register_in_library(mood: str, filename: str, artist: str, query: str) -> None:
    lib = _load_library_raw()
    if any(t.get("filename") == filename for t in lib):
        return
    energy = "high" if mood == "hype" else "medium"
    lib.append({
        "filename": filename, "mood": mood, "energy": energy,
        "bpm_feel": "fast" if mood == "hype" else "medium",
        "artist": artist, "source": "auto-downloaded",
        "search_query": query, "tags": MOOD_QUERIES.get(mood, [mood]),
    })
    try:
        MUSIC_LIB.write_text(json.dumps(lib, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.info(f"  music_library.json updated (+{filename})")
    except Exception as e:
        logger.warning(f"  Could not update music_library.json: {e}")

def ensure_music_for_mood(mood: str) -> None:
    """Auto-download one track for mood if folder is empty. Silently skips on failure."""
    mood_dir = MUSIC_DIR / mood
    existing = list(mood_dir.glob("*.mp3")) + list(mood_dir.glob("*.wav"))
    if existing:
        return

    logger.info(f"  No music in music/{mood}/ — attempting auto-download...")
    for query in MOOD_QUERIES.get(mood, ["instrumental"]):

        res = _jamendo_fetch(query)
        if res:
            name, artist, audio_url = res
            filename = f"{mood}_{name}.mp3"
            dest     = mood_dir / filename
            if _download_file(audio_url, dest):
                _register_in_library(mood, filename, artist, query)
                logger.info(f"  ✅ Jamendo track downloaded for mood={mood}")
                return

        res2 = _pixabay_fetch(query)
        if res2:
            name2, audio_url2 = res2
            filename2 = f"{mood}_{name2}.mp3"
            dest2     = mood_dir / filename2
            if _download_file(audio_url2, dest2):
                _register_in_library(mood, filename2, "Pixabay", query)
                logger.info(f"  ✅ Pixabay track downloaded for mood={mood}")
                return

        time.sleep(1)

    logger.warning(f"  Auto-download failed for mood={mood} — will render silent")


# ═══════════════════════════════════════════════════════════════
# MUSIC RESOLVER
# ═══════════════════════════════════════════════════════════════

def resolve_music(mood: str, ai_pick: str) -> Optional[Path]:
    ensure_music_for_mood(mood)

    if ai_pick:
        for candidate in (MUSIC_DIR / ai_pick, MUSIC_DIR / mood / ai_pick):
            if candidate.exists():
                logger.info(f"  Music: AI-pick → {candidate.name}")
                return candidate
        logger.warning(f"  AI pick '{ai_pick}' not found — using fallback")

    tracks = (
        list((MUSIC_DIR / mood).glob("*.mp3")) +
        list((MUSIC_DIR / mood).glob("*.wav")) +
        list(MUSIC_DIR.glob("*.mp3")) +
        list(MUSIC_DIR.glob("*.wav"))
    )
    if tracks:
        pick = random.choice(tracks)
        logger.info(f"  Music: fallback → {pick.name}")
        return pick

    logger.warning("  No music found — silent video")
    return None


# ═══════════════════════════════════════════════════════════════
# AI WORD-CLASS SYSTEM  (1 Groq call per video)
# ═══════════════════════════════════════════════════════════════

_WORD_CLASS_PROMPT = """You are a YouTube Shorts RSVP visual designer. Words flash one at a time on screen.
Assign a render class to EVERY word to maximize viewer retention.

RENDER CLASSES:
  normal   — plain white text (majority of words)
  emphasis — accent-colored + glowing (brand names, key actions, emotional words)
  shock    — accent-colored + 15% bigger + deep glow (MAX 1-2 words, most shocking fact)
  hook     — white + glow + underline bar (the DB hook phrase, 1-4 words)
  whisper  — 70% opacity + smaller (fillers: a, the, to, in, of, and, but, was, is, are)
  number   — accent-colored + pulse animation ($35, 1971, 40%, any statistic)

SCRIPT (classify every word): {script}
MOOD: {mood}
HOOK_WORD: {hook_word}

MUSIC LIBRARY (pick best track):
{music_json}

RULES:
- Return word_classes as object with EXACT words as keys (with punctuation)
- 50-60% should be "normal"
- "whisper" for filler/connector words
- "number" for ANY dollar amount, year, percentage, specific count
- "shock" for 1-2 words MAX (the single most surprising element)
- "hook" for words matching the hook_word phrase (1-4 words)
- "emphasis" for 3-6 words (brand names, power verbs, emotional words)
- After "shock", the next word should be "normal" or "whisper" (rhythm reset)
- Pick music_file from library OR return "" if none fits

Return ONLY valid JSON:
{{"word_classes": {{"word1": "class"}}, "music_file": "filename.mp3"}}"""


def ai_classify_words(
    script: str,
    mood: str,
    hook_word: str,
    music_library: List[Dict],
) -> Tuple[Dict[str, str], str]:
    """Single Groq call → word_classes dict + music_file. Falls back to rule-based."""
    music_json = json.dumps(music_library[:8], ensure_ascii=False) if music_library else "[]"
    prompt = _WORD_CLASS_PROMPT.format(
        script     = script[:700],
        mood       = mood,
        hook_word  = hook_word or "none",
        music_json = music_json[:1200],
    )

    for attempt in range(3):
        try:
            resp = ai_client.chat.completions.create(
                model       = AI_MODEL,
                messages    = [{"role": "user", "content": prompt}],
                max_tokens  = 700,
                temperature = 0.2,
            )
            raw = (resp.choices[0].message.content or "").strip()
            raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw).strip()

            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if not match:
                raise ValueError("No JSON in response")

            data         = json.loads(match.group())
            word_classes = data.get("word_classes", {})
            music_file   = str(data.get("music_file", "") or "").strip()

            if not isinstance(word_classes, dict):
                raise ValueError("word_classes not a dict")

            clean = {w: (cls if cls in RENDER_CLASSES else "normal")
                     for w, cls in word_classes.items()}

            # ── UPGRADE 3: Force first word to "hook" for open loop ──
            words = script.split()
            if words and words[0] in clean:
                clean[words[0]] = "hook"

            counts = Counter(clean.values())
            logger.info(f"  AI word classes: {dict(counts)} | music='{music_file}'")
            return clean, music_file

        except Exception as e:
            logger.warning(f"  AI attempt {attempt+1} failed: {e}")
            time.sleep(2 * (attempt + 1))

    logger.warning("  AI failed all retries — using rule-based fallback")
    return _rule_classes(script.split(), hook_word), ""


def _rule_classes(words: List[str], hook_word: str) -> Dict[str, str]:
    """Rule-based fallback word classifier."""
    FILLERS = {
        "a","an","the","to","in","of","and","but","that","this","was","is",
        "are","with","for","they","their","it","its","by","at","on","or",
        "as","be","been","have","has","from","not","we","you","he","she",
        "so","then","just","now","still","even","only","very","more","most"
    }
    NUM_RE    = re.compile(r"[\$\%]|\b\d{4}\b|\b\d{2,}\b")
    hook_norm = hook_word.lower().strip("$.,!?") if hook_word else ""
    result: Dict[str, str] = {}
    shock_used = 0
    mid        = len(words) // 3

    for i, word in enumerate(words):
        norm = word.lower().strip("$.,!?%#@'\"")
        # UPGRADE 3: first word always hook
        if i == 0:
            result[word] = "hook"
        elif hook_norm and hook_norm in norm:
            result[word] = "hook"
        elif NUM_RE.search(word):
            result[word] = "number"
        elif norm in FILLERS:
            result[word] = "whisper"
        elif shock_used == 0 and i >= mid:
            result[word] = "shock"
            shock_used   += 1
        elif i % 7 == 0 and len(norm) > 3:
            result[word] = "emphasis"
        else:
            result[word] = "normal"
    return result


# ═══════════════════════════════════════════════════════════════
# FRAME RENDERER
# ═══════════════════════════════════════════════════════════════

def render_word_frame(
    word:         str,
    render_class: str,
    bg_color:     Tuple[int, int, int],
    text_color:   Tuple[int, int, int],
    accent_color: Tuple[int, int, int],
    opacity:      int = 255,
    scale_override: float = 1.0,
) -> Image.Image:
    """
    Render one RSVP word frame.

      normal   → white, drop shadow
      emphasis → accent + 3-layer glow
      shock    → accent + 15% bigger + 4-layer deep glow
      hook     → white + glow + accent underline bar
      whisper  → white at 70% opacity, 85% scale
      number   → accent + pulse animation (scale_override used for keyframes)
    """
    base_scale = CLASS_SCALE.get(render_class, 1.0)
    effective_scale = base_scale * scale_override
    font_size = max(60, int(BASE_FONT_SZ * effective_scale))
    font      = get_font(font_size)

    img  = Image.new("RGBA", (W, H), (*bg_color, 255))
    draw = ImageDraw.Draw(img)

    bbox = draw.textbbox((0, 0), word, font=font)
    tw   = bbox[2] - bbox[0]
    th   = bbox[3] - bbox[1]
    x    = (W - tw) // 2
    y    = (H - th) // 2 - 60

    eff_op = int(opacity * 0.70) if render_class == "whisper" else opacity

    # ── Glow layers ──
    if render_class in ("emphasis", "shock", "hook"):
        glow_cfg = (
            [(14, 22), (9, 45), (5, 75), (3, 105)]
            if render_class == "shock"
            else [(10, 28), (6, 52), (3, 82)]
        )
        for offset, alpha in glow_cfg:
            steps = [-offset, -offset//2, 0, offset//2, offset]
            for dx in steps:
                for dy in steps:
                    if dx == 0 and dy == 0:
                        continue
                    gl = Image.new("RGBA", (W, H), (0, 0, 0, 0))
                    gd = ImageDraw.Draw(gl)
                    gd.text((x + dx, y + dy), word, font=font,
                            fill=(*accent_color, alpha))
                    img = Image.alpha_composite(img, gl)

    draw = ImageDraw.Draw(img)

    shadow_d = 6 if render_class == "shock" else 4
    draw.text((x + shadow_d, y + shadow_d), word, font=font,
              fill=(0, 0, 0, 230))

    if render_class in ("emphasis", "shock", "number"):
        fill = (*accent_color, eff_op)
    else:
        fill = (*text_color, eff_op)

    draw.text((x, y), word, font=font, fill=fill)

    # ── Hook underline bar ──
    if render_class == "hook":
        bar_y = y + th + 14
        bar_m = max(0, (W - tw) // 2 - 20)
        draw.rectangle([bar_m, bar_y, W - bar_m, bar_y + 9],
                       fill=(*accent_color, 255))

    # ── Number dot (only on full-scale frames, not pulse keyframes) ──
    if render_class == "number" and scale_override == 1.0:
        cx, cy, r = W // 2, y + th + 22, 6
        draw.ellipse([cx - r, cy - r, cx + r, cy + r],
                     fill=(*accent_color, 200))

    rgb = img.convert("RGB")
    rgb = apply_vignette_logo(rgb)
    return rgb


def render_blank_frame(bg_color: Tuple[int, int, int]) -> Image.Image:
    img = Image.new("RGB", (W, H), bg_color)
    return apply_vignette_logo(img)


# ═══════════════════════════════════════════════════════════════
# SCRIPT TRIMMER  (Upgrade 1: 20-second cap)
# ═══════════════════════════════════════════════════════════════

def trim_script(script: str) -> str:
    """
    Trim script to MAX_WORDS at the last complete sentence boundary.
    Preserves the CTA sentence 'Follow for one business fact every day.'
    if it falls within the word limit.
    """
    words = script.split()
    if len(words) <= MAX_WORDS:
        return script

    # Find last sentence-ending punctuation within MAX_WORDS
    trimmed = " ".join(words[:MAX_WORDS])
    match   = re.search(r'^(.*[.!?])\s', trimmed)
    result  = match.group(1).strip() if match else trimmed

    trimmed_count = len(result.split())
    if len(words) > trimmed_count:
        logger.info(
            f"  Script trimmed: {len(words)} → {trimmed_count} words "
            f"(20s cap, removed {len(words)-trimmed_count} words)"
        )
    return result


# ═══════════════════════════════════════════════════════════════
# RSVP SEQUENCE BUILDER
# ═══════════════════════════════════════════════════════════════

def build_frame_sequence(
    script:       str,
    hook_word:    str,
    word_classes: Dict[str, str],
    mood:         str,
) -> Tuple[List[Path], float]:
    """
    Generate all PNG frames for the RSVP sequence.

    Frame layout per word:
      [fade-in frames if word_idx==0]
      + [pulse keyframes if number class]   ← UPGRADE 5
      + [word frames × n]
      + [gap frames × g]                    ← UPGRADE 4: shock gap = 10
      [loop frames appended at end]         ← UPGRADE 2

    Returns (frame_path_list, total_seconds).
    """
    # ── UPGRADE 1: Apply word cap before rendering ──
    script = trim_script(script)

    scheme       = SCHEMES.get(mood, SCHEMES["neutral"])
    bg_color     = hex_rgb(scheme[0])
    text_color   = hex_rgb(scheme[1])
    accent_color = hex_rgb(scheme[2])

    words = script.split()
    if not words:
        return [], 0.0

    for f in FRAMES_DIR.glob("frame_*.png"):
        f.unlink(missing_ok=True)

    blank        = render_blank_frame(bg_color)
    frame_paths: List[Path] = []
    frame_idx    = 0
    total_dur    = 0.0

    # Cache for loop ending — store first word's rendered frame
    first_word_frames: List[Image.Image] = []

    for word_idx, word in enumerate(words):
        cls      = word_classes.get(word, "normal")
        dur      = CLASS_DUR.get(cls, 0.50)
        n_frames = max(1, round(dur * FPS))
        gap      = CLASS_GAP.get(cls, 5)
        is_first = (word_idx == 0)

        # ── Fade-in on first word ──
        if is_first:
            fade_n = min(8, n_frames)
            for fi in range(fade_n):
                opacity = int(255 * (fi + 1) / fade_n)
                frame   = render_word_frame(
                    word, cls, bg_color, text_color, accent_color, opacity=opacity
                )
                path = FRAMES_DIR / f"frame_{frame_idx:06d}.png"
                frame.save(path, "PNG")
                frame_paths.append(path)
                # Cache for loop ending
                if len(first_word_frames) < 3:
                    first_word_frames.append(frame)
                frame_idx += 1
            remaining = n_frames - fade_n
        else:
            remaining = n_frames

        # ── UPGRADE 5: Number pulse keyframes ──
        if cls == "number":
            for pulse_scale in NUMBER_PULSE_SCALES:
                pulse_frame = render_word_frame(
                    word, cls, bg_color, text_color, accent_color,
                    opacity=255, scale_override=pulse_scale
                )
                path = FRAMES_DIR / f"frame_{frame_idx:06d}.png"
                pulse_frame.save(path, "PNG")
                frame_paths.append(path)
                frame_idx += 1
            # After pulse, remaining frames at full scale
            # (pulse already counted as part of display, so reduce remaining)
            remaining = max(0, remaining - len(NUMBER_PULSE_SCALES))

        if remaining > 0:
            full = render_word_frame(
                word, cls, bg_color, text_color, accent_color, opacity=255
            )
            # Cache first word's full frame for loop ending
            if is_first and len(first_word_frames) < 3:
                first_word_frames.append(full)
            for _ in range(remaining):
                path = FRAMES_DIR / f"frame_{frame_idx:06d}.png"
                full.save(path, "PNG")
                frame_paths.append(path)
                frame_idx += 1

        # Gap frames
        for _ in range(gap):
            path = FRAMES_DIR / f"frame_{frame_idx:06d}.png"
            blank.save(path, "PNG")
            frame_paths.append(path)
            frame_idx += 1

        total_dur += dur + (gap / FPS)

    # ── UPGRADE 2: Loop ending — append first word frames ──
    # This causes seamless replay: last frame matches first frame visually.
    # Algorithm counts each replay as an engaged view.
    loop_frames_added = 0
    for lf in first_word_frames[:3]:
        path = FRAMES_DIR / f"frame_{frame_idx:06d}.png"
        lf.save(path, "PNG")
        frame_paths.append(path)
        frame_idx += 1
        loop_frames_added += 1
    if loop_frames_added:
        total_dur += loop_frames_added / FPS
        logger.info(f"  Loop ending: {loop_frames_added} frames appended")

    logger.info(
        f"  Frames: {len(words)} words → {len(frame_paths)} frames "
        f"({total_dur:.1f}s @ {FPS}fps)"
    )
    return frame_paths, total_dur


# ═══════════════════════════════════════════════════════════════
# FFMPEG ASSEMBLY
# ═══════════════════════════════════════════════════════════════

def assemble_video(total_dur: float, music: Optional[Path], out_path: Path) -> bool:
    """PNG sequence → H.264 MP4. Single image2 demuxer = zero stutter."""
    pattern  = str(FRAMES_DIR / "frame_%06d.png")
    base_cmd = ["ffmpeg", "-y", "-framerate", str(FPS), "-i", pattern]

    if music:
        cmd = base_cmd + [
            "-stream_loop", "-1", "-i", str(music),
            "-filter_complex",
            (f"[1:a]volume={MUSIC_VOLUME},"
             f"atrim=0:{total_dur:.3f},"
             f"asetpts=PTS-STARTPTS[a]"),
            "-map", "0:v", "-map", "[a]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-c:a", "aac", "-b:a", "128k",
            "-t", f"{total_dur:.3f}", "-movflags", "+faststart",
            str(out_path),
        ]
    else:
        cmd = base_cmd + [
            "-c:v", "libx264", "-preset", "fast", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", str(FPS),
            "-t", f"{total_dur:.3f}", "-movflags", "+faststart",
            str(out_path),
        ]

    result = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, timeout=300)
    if result.returncode != 0:
        logger.error(f"  ffmpeg: {result.stderr.decode(errors='replace')[-400:]}")
        return False

    mb = out_path.stat().st_size / (1024 * 1024)
    logger.info(f"  ✅ {out_path.name} ({mb:.1f} MB, {total_dur:.1f}s @ {FPS}fps)")
    return True


def cleanup_frames() -> None:
    for f in FRAMES_DIR.glob("frame_*.png"):
        try:
            f.unlink()
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════
# MUSIC LIBRARY
# ═══════════════════════════════════════════════════════════════

def _load_library_raw() -> List[Dict]:
    if not MUSIC_LIB.exists():
        return []
    try:
        return json.loads(MUSIC_LIB.read_text(encoding="utf-8"))
    except Exception:
        return []


# ═══════════════════════════════════════════════════════════════
# DB
# ═══════════════════════════════════════════════════════════════

def connect_db():
    conn = psycopg2.connect(DB_URL)
    conn.autocommit = True
    return conn

def ensure_columns(conn) -> None:
    for sql in [
        "ALTER TABLE topics ADD COLUMN IF NOT EXISTS emphasized_words JSONB",
        "ALTER TABLE topics ADD COLUMN IF NOT EXISTS word_classes JSONB",
    ]:
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
        except Exception as e:
            logger.warning(f"ensure_columns: {e}")

def fetch_scripted(conn, limit: int) -> List[Dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""
            SELECT id, fact, script_text, hook_word, mood, word_count
              FROM topics
             WHERE status = 'scripted' AND script_text IS NOT NULL
             ORDER BY created_at ASC LIMIT %s
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]

def mark_done(conn, tid: int, video_path: str, color_scheme: str,
              word_classes: Dict) -> None:
    emphasized = [w for w, c in word_classes.items() if c in ("emphasis","shock","hook")]
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE topics
               SET video_path=%s, color_scheme=%s,
                   emphasized_words=%s, word_classes=%s,
                   status='video', fail_reason=NULL, updated_at=NOW()
             WHERE id=%s
        """, (video_path, color_scheme,
              json.dumps(emphasized), json.dumps(word_classes), tid))

def mark_failed(conn, tid: int, reason: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE topics SET fail_reason=%s, updated_at=NOW() WHERE id=%s",
            (reason[:500], tid)
        )

def log_error_db(conn, tid: int, msg: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s,%s,%s)",
                (tid, "videng_ch2.py", msg[:2000])
            )
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════
# PER-TOPIC PROCESSOR
# ═══════════════════════════════════════════════════════════════

def process_topic(conn, row: Dict, music_library: List[Dict]) -> bool:
    tid       = int(row["id"])
    script    = (row.get("script_text") or "").strip()
    hook_word = (row.get("hook_word") or "").strip()
    mood      = (row.get("mood") or "neutral").strip().lower()
    if mood not in SCHEMES:
        mood = "neutral"

    logger.info(f"\n{'─'*55}")
    logger.info(f"  id={tid} | mood={mood} | words={len(script.split())}")
    logger.info(f"  fact: {str(row.get('fact',''))[:65]}")

    if not script:
        mark_failed(conn, tid, "Empty script")
        return False

    # 1. AI: classify all words + pick music
    logger.info("  [1/4] AI word classification...")
    word_classes, ai_music = ai_classify_words(script, mood, hook_word, music_library)

    # 2. Music
    logger.info("  [2/4] Music resolution...")
    music = resolve_music(mood, ai_music)

    # 3. Build frames (all 5 upgrades applied inside)
    logger.info("  [3/4] Rendering frames...")
    try:
        frame_paths, total_dur = build_frame_sequence(
            script, hook_word, word_classes, mood
        )
    except Exception as e:
        logger.error(f"  Frame render error: {e}")
        log_error_db(conn, tid, f"Frame render: {e}")
        mark_failed(conn, tid, str(e)[:400])
        cleanup_frames()
        return False

    if not frame_paths or total_dur <= 0:
        mark_failed(conn, tid, "No frames generated")
        cleanup_frames()
        return False

    # 4. Assemble
    out_path = FINAL_DIR / f"{tid}.mp4"
    logger.info(f"  [4/4] Assembling → {out_path.name}...")
    try:
        ok = assemble_video(total_dur, music, out_path)
    except Exception as e:
        logger.error(f"  ffmpeg error: {e}")
        log_error_db(conn, tid, f"ffmpeg: {e}")
        mark_failed(conn, tid, str(e)[:400])
        return False
    finally:
        cleanup_frames()

    if not ok:
        log_error_db(conn, tid, "ffmpeg non-zero")
        mark_failed(conn, tid, "ffmpeg failed")
        return False

    scheme = SCHEMES[mood]
    mark_done(conn, tid, str(out_path), f"{scheme[0]}/{scheme[2]}", word_classes)
    logger.info(
        f"  id={tid} ✅ done | {total_dur:.1f}s | "
        f"music={music and music.name or 'none'}"
    )
    return True


# ═══════════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════════

def main() -> None:
    logger.info("=" * 55)
    logger.info("Adora Studios — videng_ch2.py v4.0")
    logger.info(f"  {W}x{H} @ {FPS}fps | AI: {AI_MODEL}")
    logger.info(f"  Word classes : {sorted(RENDER_CLASSES)}")
    logger.info(f"  Max words    : {MAX_WORDS} (~20s hard cap)  [UPGRADE 1]")
    logger.info(f"  Loop ending  : enabled                      [UPGRADE 2]")
    logger.info(f"  Hook first   : enabled                      [UPGRADE 3]")
    logger.info(f"  Shock gap    : {CLASS_GAP['shock']} frames (~{CLASS_GAP['shock']/FPS*1000:.0f}ms) [UPGRADE 4]")
    logger.info(f"  Number pulse : {NUMBER_PULSE_SCALES}        [UPGRADE 5]")
    logger.info(f"  Jamendo      : {'enabled' if JAMENDO_CLIENT_ID else 'DISABLED'}")
    logger.info(f"  Pixabay      : {'enabled' if PIXABAY_API_KEY else 'DISABLED'}")
    logger.info(f"  Logo         : {'found' if LOGO_PATH.exists() else 'not found'}")
    logger.info(f"  Music vol    : {MUSIC_VOLUME} | Batch: {BATCH_SIZE}")
    logger.info("=" * 55)

    try:
        conn = connect_db()
        ensure_columns(conn)
    except Exception as e:
        logger.error(f"DB failed: {e}")
        return

    rows = fetch_scripted(conn, BATCH_SIZE)
    if not rows:
        logger.info("No scripted topics. Run script.py first.")
        conn.close()
        return

    music_library = _load_library_raw()
    logger.info(
        f"Music library: {len(music_library)} tracks | "
        f"Processing {len(rows)} topics..."
    )

    ok = failed = 0
    for row in rows:
        if process_topic(conn, row, music_library):
            ok += 1
        else:
            failed += 1

    conn.close()
    logger.info("=" * 55)
    logger.info(f"Done: {ok} ok, {failed} failed | {FINAL_DIR}")


if __name__ == "__main__":
    main()
