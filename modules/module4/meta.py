#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
meta.py — AI-powered metadata generator for Adora Studios Channel 2
=====================================================================
Pipeline: scraper -> script -> videng -> [meta] -> uploader
"""

from __future__ import annotations

import os
import re
import json
import time
import random
import logging
import configparser
import shutil
from pathlib import Path
from typing import Dict, List, Optional

import psycopg2
import psycopg2.extras
from openai import OpenAI

# ─────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────
BASE_DIR     = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
CONFIG_PATH  = PROJECT_ROOT / "env" / "config.ini"

META_OUT_DIR = BASE_DIR / "meta"
FINAL_DIR    = BASE_DIR.parent / "module3" / "final_videos"
THUMB_DIR    = BASE_DIR / "thumbnails"
LOG_DIR      = BASE_DIR / "logs"

for d in (META_OUT_DIR, LOG_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ─────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────
cfg = configparser.ConfigParser()
if CONFIG_PATH.exists():
    try:
        cfg.read(CONFIG_PATH)
    except Exception as e:
        print(f"[meta] config.ini unreadable: {e}")

def _cfg(section: str, option: str, fallback: str = "") -> str:
    try:
        return cfg.get(section, option, fallback=fallback).strip()
    except Exception:
        return fallback

def _get(env_key: str, section: str, option: str, fallback: str = "") -> str:
    return os.getenv(env_key, "").strip() or _cfg(section, option, fallback)

DATABASE_URL = _get("DATABASE_URL", "db", "database_url")
DEEPSEEK_API_KEY = _get("DEEPSEEK_API_KEY", "deepseek", "api_key")
DEEPSEEK_MODEL = _get("META_MODEL", "deepseek", "meta_model") or "deepseek-chat"
GROQ_API_KEY = _get("OPENAI_API_KEY", "groq", "api_key")
GROQ_MODEL = _get("GROQ_MODEL", "groq", "meta_model") or "llama-3.3-70b-versatile"
AI_MODEL = DEEPSEEK_MODEL
BATCH_SIZE   = int(os.getenv("META_BATCH_SIZE", _cfg("meta", "batch_size", "10")))

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set")

# ─────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────
LOG = logging.getLogger("meta")
LOG.setLevel(logging.INFO)
if not LOG.handlers:
    _fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    _sh  = logging.StreamHandler()
    _sh.setFormatter(_fmt)
    _fh  = logging.FileHandler(LOG_DIR / "meta.log", encoding="utf-8")
    _fh.setFormatter(_fmt)
    LOG.addHandler(_sh)
    LOG.addHandler(_fh)

def _build_client(name: str, api_key: str, base_url: str) -> Optional[OpenAI]:
    if not api_key:
        return None
    try:
        return OpenAI(api_key=api_key, base_url=base_url)
    except Exception as exc:
        LOG.error("Failed to initialize %s client: %s", name, exc)
        return None

DEEPSEEK_CLIENT = _build_client("DeepSeek", DEEPSEEK_API_KEY, DEEPSEEK_BASE_URL)
GROQ_CLIENT = _build_client("Groq", GROQ_API_KEY, GROQ_BASE_URL)

# ─────────────────────────────────────────────
# AI client  (defined once at line 63 above)
# ─────────────────────────────────────────────

# ─────────────────────────────────────────────
# AI SEO prompt
# NOTE: The JSON example at the bottom uses {{ }} to escape curly braces
# so Python's .format() does not try to parse them as template variables.
# ─────────────────────────────────────────────
_META_PROMPT = """You are a YouTube Shorts SEO expert for "Adora Studios" — a business and money facts channel.

Generate viral metadata for this YouTube Short.

FACT: {fact}
SCRIPT PREVIEW: {script_preview}
MOOD: {mood}
NICHE: {niche}
HOOK WORD: {hook_word}

TITLE RULES:
- 60-95 characters, must end with #Shorts
- Lead with the most shocking element: number, dollar amount, or brand name
- Create a curiosity gap — viewer must watch to understand
- Never start with "Did you know"
- Good title examples:
  "$35 Bought the Most Famous Logo on Earth #Shorts"
  "Pepsi Once Owned 17 Submarines #Shorts"
  "The Word Free Increases Sales by 25 Percent #Shorts"

DESCRIPTION RULES:
- Sentence 1: restate the most shocking part of the fact
- Sentence 2: tease what makes it surprising
- Sentence 3: exactly "Follow Adora Studios for one business fact every day."
- End with 5 inline hashtags like #BusinessFacts #Shorts
- 300-500 characters total

HASHTAGS: exactly 25, no hash symbol, no spaces within each tag
- Mix broad (Shorts, Business) + niche (MarketingFacts, BrandHistory) + viral (MindBlown, DidYouKnow)

TAGS: exactly 15 YouTube keyword tags, what people actually search
- Mix 1-2 word and 3-4 word phrases
- Include brand names and topics from the fact

IMPORTANT: Return ONLY valid JSON with double quotes. No single quotes anywhere. No markdown. No explanation:
{{"title": "...", "description": "...", "hashtags": ["tag1", "tag2"], "tags": ["kw1", "kw2"]}}"""


# ─────────────────────────────────────────────
# JSON parsing
# ─────────────────────────────────────────────
def _clean_keys(d: dict) -> dict:
    """Strip embedded quotes from JSON keys."""
    return {k.strip().strip('"').strip("'"): v for k, v in d.items()}


def _safe_parse_json(raw: str) -> dict:
    # Strip markdown fences
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw, flags=re.MULTILINE)
    raw = re.sub(r"\n?```\s*$", "", raw, flags=re.MULTILINE).strip()

    # Extract outermost JSON object
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if not match:
        raise ValueError("No JSON object found in response")
    raw = match.group()

    # Attempt 1: direct parse
    try:
        return _clean_keys(json.loads(raw))
    except json.JSONDecodeError:
        pass

    # Attempt 2: smart quotes
    cleaned = raw.replace("\u2018", "'").replace("\u2019", "'") \
                 .replace("\u201c", '"').replace("\u201d", '"')
    try:
        return _clean_keys(json.loads(cleaned))
    except json.JSONDecodeError:
        pass

    # Attempt 3: fix structural single quotes
    def fix_quotes(s: str) -> str:
        result = []
        in_string = False
        in_double = False
        i = 0
        while i < len(s):
            ch = s[i]
            if ch == '"' and not in_string:
                in_double = not in_double
                result.append(ch)
            elif ch == "'" and not in_double:
                before = s[:i].rstrip()
                if before and before[-1] in (':', '{', '[', ',') or \
                   (not in_string and not any(c.isalpha() for c in before[-3:])):
                    result.append('"')
                    in_string = not in_string
                else:
                    result.append(ch)
            else:
                result.append(ch)
            i += 1
        return "".join(result)

    try:
        return _clean_keys(json.loads(fix_quotes(cleaned)))
    except json.JSONDecodeError:
        pass

    # Attempt 4: nuclear regex extraction
    title_m = re.search(r'["\']title["\']\s*:\s*["\'](.+?)["\'](?:\s*[,}])', raw, re.DOTALL)
    desc_m  = re.search(r'["\']description["\']\s*:\s*["\'](.+?)["\'](?:\s*[,}])', raw, re.DOTALL)
    if title_m and desc_m:
        return {
            "title":       title_m.group(1),
            "description": desc_m.group(1),
            "hashtags":    [],
            "tags":        [],
        }

    raise ValueError(f"Could not parse JSON after all attempts. Raw: {raw[:200]}")


def ai_generate_meta(
    fact: str,
    script: str,
    mood: str,
    niche: str,
    hook_word: str,
) -> Optional[Dict]:
    prompt = _META_PROMPT.format(
        fact           = fact[:300],
        script_preview = script[:200],
        mood           = mood,
        niche          = niche,
        hook_word      = hook_word or "none",
    )

    def _call_provider(client: OpenAI, model: str, provider: str) -> Dict:
        resp = client.chat.completions.create(
            model       = model,
            messages    = [{"role": "user", "content": prompt}],
            max_tokens  = 800,
            temperature = 0.4,
        )
        raw = (resp.choices[0].message.content or "").strip()

        data = _safe_parse_json(raw)
        # Extra defensive key clean - catches any edge case from parsing path
        data = {k.strip().strip('"').strip("'"): v for k, v in data.items()}

        title       = str(data.get("title",       "")).strip()[:95]
        description = str(data.get("description", "")).strip()[:4800]
        hashtags    = [str(h).strip().lstrip("#") for h in data.get("hashtags", [])[:30] if h]
        tags        = [str(t).strip()[:30]        for t in data.get("tags",     [])[:15] if t]

        if not title or not description:
            raise ValueError("Missing title or description in AI response")

        if "#shorts" not in title.lower():
            candidate = title + " #Shorts"
            title = candidate[:95] if len(candidate) <= 95 else title

        LOG.info("  %s meta OK | %s", provider, title[:70])
        return {
            "title":       title,
            "description": description,
            "hashtags":    hashtags,
            "tags":        tags,
        }

    providers = [
        ("DeepSeek", DEEPSEEK_CLIENT, DEEPSEEK_MODEL, 3),
        ("Groq", GROQ_CLIENT, GROQ_MODEL, 2),
    ]

    for idx, (provider, client, model, attempts) in enumerate(providers):
        if not client:
            continue
        for attempt in range(attempts):
            try:
                return _call_provider(client, model, provider)
            except Exception as e:
                LOG.warning("  %s meta attempt %d failed: %s", provider, attempt + 1, e)
                time.sleep(2 * (attempt + 1))
        has_fallback = any(next_client for _, next_client, _, _ in providers[idx + 1:] if next_client)
        if has_fallback:
            LOG.warning("  %s provider exhausted, trying fallback", provider)

    LOG.warning("  AI meta failed all retries - using rule-based fallback")
    return None


# ─────────────────────────────────────────────
# Rule-based fallback
# ─────────────────────────────────────────────
_FALLBACK_TITLES = [
    "{hook} — Business Fact #Shorts",
    "The Truth About {hook} #Shorts",
    "{hook}: How Business Really Works #Shorts",
    "Nobody Talks About {hook} #Shorts",
    "{hook} Will Change How You See Money #Shorts",
]

_FALLBACK_HASHTAGS = [
    "BusinessFacts", "MoneyFacts", "Shorts", "YouTubeShorts", "Business",
    "Marketing", "Entrepreneur", "StartupFacts", "MoneyMindset", "FinanceFacts",
    "BusinessTips", "MarketingFacts", "SuccessMindset", "WealthFacts",
    "AdoraStudios", "DidYouKnow", "MindBlown", "ViralFacts", "DailyFacts",
    "LearnSomethingNew", "BrandHistory", "BusinessSecrets", "MoneySecrets",
    "HowBusinessWorks", "BusinessPsychology",
]

_FALLBACK_TAGS = [
    "business facts", "money facts", "marketing facts", "youtube shorts",
    "business secrets", "entrepreneur", "startup facts", "brand history",
    "how business works", "marketing psychology", "finance facts",
    "adora studios", "did you know", "business tips", "viral facts",
]

def fallback_meta(fact: str, hook_word: str) -> Dict:
    hook  = (hook_word or fact[:40]).rstrip(".,!?").strip()
    hook  = (hook[:47] + "...") if len(hook) > 50 else hook
    title = random.choice(_FALLBACK_TITLES).format(hook=hook)
    desc  = (
        f"{fact}\n\n"
        "Follow Adora Studios for one business fact every day.\n\n"
        "#BusinessFacts #MoneyFacts #Shorts #Entrepreneur #AdoraStudios"
    )
    return {
        "title":       title[:95],
        "description": desc[:4800],
        "hashtags":    _FALLBACK_HASHTAGS,
        "tags":        _FALLBACK_TAGS,
    }


# ─────────────────────────────────────────────
# DB helpers
# ─────────────────────────────────────────────

def fetch_recent_titles(conn, limit: int = 50) -> list:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT title FROM topics
             WHERE status IN ('uploaded','meta','video')
               AND title IS NOT NULL
             ORDER BY created_at DESC LIMIT %s
        """, (limit,))
        return [row[0] for row in cur.fetchall()]

def titles_too_similar(new_title: str, existing: list, threshold: float = 0.72) -> bool:
    from difflib import SequenceMatcher
    nl = new_title.lower()
    for t in existing:
        if SequenceMatcher(None, nl, t.lower()).ratio() >= threshold:
            return True
    return False

def connect_db() -> psycopg2.extensions.connection:
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    return conn

def fetch_video_topics(conn, limit: int) -> List[Dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""
            SELECT id, fact, script_text, hook_word,
                   mood, key_phrase, niche, video_path
              FROM topics
             WHERE status = 'video'
               AND video_path IS NOT NULL
             ORDER BY created_at ASC
             LIMIT %s
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]

def save_meta_to_db(conn, tid: int, title: str, description: str,
                    tags: list, hashtags: list) -> None:
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE topics
               SET title       = %s,
                   description = %s,
                   tags        = %s,
                   hashtags    = %s,
                   status      = 'meta',
                   fail_reason = NULL,
                   updated_at  = NOW()
             WHERE id = %s
        """, (
            title[:100],
            description[:4800],
            json.dumps(tags),
            json.dumps(hashtags),
            tid,
        ))

def log_error_db(conn, tid: Optional[int], msg: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s, %s, %s)",
                (tid, "meta.py", msg[:2000])
            )
    except Exception as e:
        LOG.warning("DB error log failed: %s", e)

def mark_video_missing(conn,
                       tid: int,
                       db_path: str,
                       expected_path: Path) -> None:
    reason = f"video missing: expected {expected_path}"
    if db_path:
        reason = f"video missing: db_path={db_path}, expected={expected_path}"
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics
                   SET status = 'failed',
                       fail_reason = %s,
                       updated_at = NOW()
                 WHERE id = %s
            """, (reason[:500], tid))
    except Exception as exc:
        LOG.error("Failed to mark topic %d as missing video: %s", tid, exc)

# ─────────────────────────────────────────────
# Asset helpers
# ─────────────────────────────────────────────
def resolve_video(tid: int, video_path_db: str) -> Optional[Path]:
    if video_path_db:
        p = Path(video_path_db)
        if p.exists():
            return p
    fallback = FINAL_DIR / f"{tid}.mp4"
    if fallback.exists():
        return fallback
    return None

def resolve_thumbnail(tid: int) -> str:
    for ext in ("png", "jpg", "jpeg"):
        p = THUMB_DIR / f"{tid}.{ext}"
        if p.exists():
            return str(p)
    return ""

def atomic_write(path: Path, content: str) -> None:
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(content, encoding="utf-8")
        shutil.move(str(tmp), str(path))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────
def main() -> None:
    LOG.info("=" * 60)
    LOG.info("Adora Studios — meta.py (AI-powered SEO)")
    LOG.info("  Model      : %s", AI_MODEL)
    LOG.info("  Batch      : %d", BATCH_SIZE)
    LOG.info("  META_DIR   : %s", META_OUT_DIR)
    LOG.info("  FINAL_DIR  : %s", FINAL_DIR)
    LOG.info("=" * 60)

    try:
        conn = connect_db()
    except Exception as e:
        LOG.error("DB connection failed: %s", e)
        return

    try:
        rows = fetch_video_topics(conn, BATCH_SIZE)
    except Exception as e:
        LOG.error("DB fetch failed: %s", e)
        conn.close()
        return

    recent_titles = fetch_recent_titles(conn, limit=50)
    
    if not rows:
        LOG.info("No video-ready topics. Run videng.py first.")
        conn.close()
        return

    LOG.info("Found %d topics to process", len(rows))
    written = skipped = errors = ai_ok = ai_fallback = 0

    for row in rows:
        tid           = int(row["id"])
        fact          = (row.get("fact")        or "").strip()
        script        = (row.get("script_text") or "").strip()
        hook_word     = (row.get("hook_word")   or "").strip()
        key_phrase    = (row.get("key_phrase")  or "").strip()
        mood          = (row.get("mood")        or "neutral").strip().lower()
        niche         = (row.get("niche")       or "business").strip().lower()
        video_path_db = (row.get("video_path")  or "").strip()

        out_path = META_OUT_DIR / f"{tid}.json"

        if out_path.exists() and out_path.stat().st_size > 50:
            LOG.info("  Skip id=%d — already done", tid)
            skipped += 1
            continue

        video_file = resolve_video(tid, video_path_db)
        if not video_file:
            expected_final = FINAL_DIR / f"{tid}.mp4"
            LOG.warning("  Skip id=%d - video not found (checked: %s and %s)",
                        tid, video_path_db, expected_final)
            mark_video_missing(conn, tid, video_path_db, expected_final)
            errors += 1
            continue

        LOG.info("  id=%d | %s | %s", tid, mood, fact[:65])

        try:
            hook      = hook_word or key_phrase
            ai_result = ai_generate_meta(fact, script, mood, niche, hook)

            # --- Initial metadata generation ---
            if ai_result:
                meta_content = ai_result
                ai_ok += 1
            else:
                meta_content = fallback_meta(fact, hook)
                ai_fallback += 1

            # --- Title deduplication ---
            if titles_too_similar(meta_content["title"], recent_titles):
                LOG.warning("  id=%d — title too similar to existing, regenerating", tid)
                if ai_result:
                    retry_meta = ai_generate_meta(fact, script, mood, niche, hook + " (unique title)")
                    if retry_meta and not titles_too_similar(retry_meta["title"], recent_titles):
                        meta_content = retry_meta
                        LOG.info("  id=%d — regenerated unique title: %s", tid, meta_content["title"][:50])
                    else:
                        meta_content["title"] = meta_content["title"].rstrip(" #Shorts") + f" #{random.randint(2, 99)} #Shorts"
                        LOG.info("  id=%d — forced unique title suffix", tid)
                else:
                    meta_content["title"] = meta_content["title"].rstrip(" #Shorts") + f" #{random.randint(2, 99)} #Shorts"
                    LOG.info("  id=%d — forced unique title suffix (fallback)", tid)

            # Add the final title to recent_titles to prevent duplicates within the same batch
            recent_titles.append(meta_content["title"])

            meta: Dict = {
                "id":             tid,
                "fact":           fact,
                "mood":           mood,
                "niche":          niche,
                "title":          meta_content["title"],
                "description":    meta_content["description"],
                "tags":           meta_content["tags"],
                "hashtags":       meta_content["hashtags"],
                "video_file":     str(video_file),
                "thumbnail_file": resolve_thumbnail(tid),
            }

            atomic_write(out_path, json.dumps(meta, indent=2, ensure_ascii=False))
            save_meta_to_db(conn, tid,
                            meta_content["title"],
                            meta_content["description"],
                            meta_content["tags"],
                            meta_content["hashtags"])

            written += 1
            LOG.info('  ✅ id=%d — "%s"', tid, meta_content["title"][:70])

        except Exception as e:
            LOG.error("  ❌ id=%d: %s", tid, e)
            log_error_db(conn, tid, f"meta failed: {e}")
            errors += 1

    LOG.info("=" * 60)
    LOG.info("Done. written=%d skipped=%d errors=%d ai_ok=%d fallback=%d",
             written, skipped, errors, ai_ok, ai_fallback)

    try:
        conn.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()
