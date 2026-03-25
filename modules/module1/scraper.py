#!/usr/bin/env python3
"""
scraper.py — Marketing facts generator for YTSYS Channel 2 (Adora Studios)
===========================================================================

Channel: Adora Studios
Niche  : Business & Money Facts
Goal   : Broad appeal for fast monetization + entrepreneur audience for agency leads

Topic mix per batch:
  40% — Shocking business/money facts    (viral, broad appeal)
  30% — Marketing psychology facts       (attracts entrepreneurs)
  20% — Founder/brand origin stories     (everyone loves these)
  10% — Consumer behavior facts          (relatable to all)

Each fact gets:
  - mood      : hype / dark / neutral / uplifting (auto-tagged by Groq)
  - key_phrase: 1-3 word hook for RSVP first frame
  - niche     : sub-category tag

Config: reads from env/config.ini locally, GitHub secrets on Actions.
Run  : python modules/scraper.py
"""

import os
import re
import json
import time
import logging
import configparser
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Any
from difflib import SequenceMatcher

import psycopg2
import psycopg2.extras
from openai import OpenAI

# ─────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────
BASE_DIR     = Path(__file__).resolve().parent        # modules/module1/
PROJECT_ROOT = BASE_DIR.parent.parent                 # ytsyspj2_shorts/
CONFIG_PATH  = PROJECT_ROOT / "env" / "config.ini"
LOG_DIR      = BASE_DIR / "logs"
CACHE_DIR    = BASE_DIR / "cache"

for d in (LOG_DIR, CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)

# ─────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────
logger = logging.getLogger("scraper")
logger.setLevel(logging.INFO)
if not logger.handlers:
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    sh  = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh  = logging.FileHandler(LOG_DIR / "scraper.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(sh)
    logger.addHandler(fh)

# ─────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────
cfg = configparser.ConfigParser()
if CONFIG_PATH.exists():
    try:
        cfg.read(CONFIG_PATH)
        logger.info(f"Loaded config from {CONFIG_PATH}")
    except Exception as e:
        logger.warning(f"config.ini unreadable ({e}); env only")

def _cfg(section: str, option: str, fallback: str = "") -> str:
    try:
        return cfg.get(section, option, fallback=fallback).strip()
    except Exception:
        return fallback

def _get(env_key: str, section: str, option: str, fallback: str = "") -> str:
    return os.getenv(env_key, "").strip() or _cfg(section, option, fallback)

DB_URL   = _get("DATABASE_URL",   "db",   "database_url")
API_KEY  = _get("OPENAI_API_KEY", "groq", "api_key")
BASE_URL = _get("OPENAI_BASE_URL","groq", "base_url") or "https://api.groq.com/openai/v1"
MODEL    = _get("OPENAI_MODEL",   "groq", "model")    or "llama-3.3-70b-versatile"

if not DB_URL:
    raise RuntimeError("DATABASE_URL not set. Add to env/config.ini or GitHub secrets.")
if not API_KEY:
    raise RuntimeError("OPENAI_API_KEY not set. Add to env/config.ini or GitHub secrets.")

try:
    TARGET_FACTS = int(os.getenv("TARGET_FACTS", _cfg("scraper", "target_facts", "30")))
except Exception:
    TARGET_FACTS = 30

BATCH_SIZE = int(os.getenv("SCRAPER_BATCH", _cfg("scraper", "batch_size", "25")))

# ─────────────────────────────────────────────
# Groq client
# ─────────────────────────────────────────────
client = OpenAI(api_key=API_KEY, base_url=BASE_URL)

# ─────────────────────────────────────────────
# Prompt
# ─────────────────────────────────────────────
PROMPT = """/no_think

Generate 25 business facts for a YouTube Shorts channel called "Adora Studios" (Business & Money Facts).

Mix:
- 10 facts: shocking business/money facts (viral, big numbers, real brands)
- 8 facts:  marketing psychology facts (how brands persuade, price, advertise)
- 5 facts:  founder/brand origin stories (how famous companies started)
- 2 facts:  consumer behavior facts (how people make buying decisions)

Good fact examples:
- "Nike paid a design student $35 for their swoosh logo in 1971."
- "McDonald's makes more money from real estate than from selling burgers."
- "Coca-Cola's secret formula has been kept in a vault since 1919."
- "The word 'free' increases click-through rates by 25%."
- "Amazon was almost called Cadabra until a lawyer misheard it as Cadaver."

Bad facts (reject these): vague claims, no numbers, no brand names, generic statements.

mood values: hype, dark, neutral, uplifting
niche values: business, marketing, founder, consumer

OUTPUT INSTRUCTIONS:
- Return ONLY a JSON object. No explanation. No markdown. No preamble.
- Start your response with { and end with }

{
  "facts": [
    {
      "fact": "one punchy sentence with real brand, real number, real year",
      "key_phrase": "1-3 words capturing the hook",
      "mood": "hype",
      "niche": "business"
    }
  ]
}"""

# ─────────────────────────────────────────────
# DB helpers
# ─────────────────────────────────────────────
def connect_db():
    conn = psycopg2.connect(DB_URL)
    conn.autocommit = True
    return conn

def count_active(conn) -> int:
    """Count topics still in pipeline — excludes 'uploaded' so we refill after a full cycle."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FROM topics
            WHERE status IN ('new', 'scripted', 'video', 'meta')
        """)
        return int(cur.fetchone()[0])

def insert_facts_batch(conn, facts: List[dict]) -> int:
    """
    Insert facts into topics table.
    fact → topics.fact
    mood, key_phrase, niche → their columns
    ON CONFLICT DO NOTHING = safe to re-run, no duplicates.
    """
    inserted = 0
    with conn.cursor() as cur:
        for f in facts:
            fact       = (f.get("fact") or "").strip()
            key_phrase = (f.get("key_phrase") or "").strip()
            mood       = (f.get("mood") or "neutral").strip().lower()
            niche      = (f.get("niche") or "business").strip().lower()

            if not fact:
                continue
            if mood not in ("hype", "dark", "neutral", "uplifting"):
                mood = "neutral"
            if niche not in ("business", "marketing", "founder", "consumer"):
                niche = "business"

            try:
                cur.execute("""
                    INSERT INTO topics (fact, mood, key_phrase, niche, status)
                    VALUES (%s, %s, %s, %s, 'new')
                    ON CONFLICT (fact) DO NOTHING
                    RETURNING id;
                """, (fact, mood, key_phrase or None, niche))
                if cur.fetchone():
                    inserted += 1
            except Exception as e:
                logger.warning(f"Insert failed for fact: {fact[:60]} — {e}")

    logger.info(f"Inserted {inserted} new facts into DB")
    return inserted

def log_error_db(conn, topic_id: Optional[int], message: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s, %s, %s)",
                (topic_id, "scraper.py", message[:2000])
            )
    except Exception as e:
        # Fallback to file log if DB write fails
        fallback = LOG_DIR / "errors.log"
        with open(fallback, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.utcnow().isoformat()} {message} | db_err={e}\n")

# ─────────────────────────────────────────────
# JSON parsing
# ─────────────────────────────────────────────
def _parse_safe(text: str) -> Optional[Any]:
    """
    Bulletproof JSON extractor.
    Handles: think tags, markdown fences, trailing text, messy whitespace.
    """
    if not text:
        return None

    # 1. Strip qwen3/deepseek thinking blocks
    text = re.sub(r'<think>[\s\S]*?</think>', '', text).strip()

    # 2. Strip markdown code fences
    text = re.sub(r'^```[a-zA-Z]*\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'```\s*$', '', text, flags=re.MULTILINE)
    text = text.strip()

    # 3. Direct parse
    try:
        return json.loads(text)
    except Exception:
        pass

    # 4. Find outermost { } block
    start = text.find('{')
    end   = text.rfind('}')
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end+1])
        except Exception:
            pass

    # 5. Find "facts" array and wrap it
    m = re.search(r'"facts"\s*:\s*(\[[\s\S]*?\])', text)
    if m:
        try:
            return {"facts": json.loads(m.group(1))}
        except Exception:
            pass

    logger.warning(f"Parser failed. Raw (first 400):\n{text[:400]}")
    return None

def _extract_facts(raw: str) -> Optional[List[dict]]:
    """Pull facts array from model response."""
    payload = _parse_safe(raw)
    if payload is None:
        return None
    if isinstance(payload, dict):
        facts = payload.get("facts")
    elif isinstance(payload, list):
        facts = payload
    else:
        return None
    if not isinstance(facts, list):
        return None

    clean = []
    for item in facts:
        if not isinstance(item, dict):
            continue
        fact = (item.get("fact") or "").strip()
        if fact and len(fact) > 20:  # filter out garbage
            clean.append({
                "fact":       fact,
                "key_phrase": (item.get("key_phrase") or "").strip(),
                "mood":       (item.get("mood") or "neutral").strip().lower(),
                "niche":      (item.get("niche") or "business").strip().lower(),
            })
    return clean if clean else None

# ─────────────────────────────────────────────
# Deduplication
# ─────────────────────────────────────────────
def _similar(a: str, b: str, threshold: float = 0.70) -> bool:
    """Check if two facts are too similar to both keep."""
    a, b = a.lower(), b.lower()
    if SequenceMatcher(None, a, b).ratio() >= threshold:
        return True
    # Also catch substring overlap for short facts
    if len(a) > 20 and a in b:
        return True
    if len(b) > 20 and b in a:
        return True
    return False

def _dedupe(facts: List[dict], limit: int) -> List[dict]:
    kept = []
    for f in facts:
        fact = f["fact"]
        if not any(_similar(fact, k["fact"]) for k in kept):
            kept.append(f)
        if len(kept) >= limit:
            break
    return kept

# ─────────────────────────────────────────────
# Generation
# ─────────────────────────────────────────────
def generate_facts(max_retries: int = 5, temperature: float = 0.85) -> Optional[List[dict]]:
    """Call Groq to generate facts batch. Retries with backoff."""
    backoff = 2
    for attempt in range(1, max_retries + 1):
        logger.info(f"Generation attempt #{attempt} (model={MODEL})")
        try:
            resp = client.chat.completions.create(
                model=MODEL,
                messages=[{"role": "user", "content": PROMPT}],
                max_tokens=2000,
                temperature=temperature,
            )
            raw   = (resp.choices[0].message.content or "").strip()
            logger.debug(f"RAW (first 500):\n{raw[:500]}")
            facts = _extract_facts(raw)
            if facts:
                logger.info(f"Got {len(facts)} facts from Groq")
                return facts
            logger.warning(f"Attempt {attempt}: could not parse facts from response")
            logger.debug(f"Raw (first 400): {raw[:400]}")
        except Exception as e:
            logger.warning(f"Attempt {attempt} failed: {e}")
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)
    return None

# ─────────────────────────────────────────────
# Cache
# ─────────────────────────────────────────────
def save_cache(facts: List[dict]) -> None:
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = CACHE_DIR / f"facts_{ts}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(facts, f, ensure_ascii=False, indent=2)
    # Also write latest cache for quick access
    with open(CACHE_DIR / "latest.json", "w", encoding="utf-8") as f:
        json.dump(facts, f, ensure_ascii=False, indent=2)
    logger.info(f"Cached {len(facts)} facts → {path.name}")

# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────
def main():
    logger.info("=" * 55)
    logger.info("Adora Studios — scraper.py starting")
    logger.info(f"  Model   : {MODEL}")
    logger.info(f"  Target  : {TARGET_FACTS} facts in queue")
    logger.info(f"  Batch   : {BATCH_SIZE} per run")
    logger.info("=" * 55)

    try:
        conn = connect_db()
    except Exception as e:
        logger.error(f"DB connection failed: {e}")
        return

    try:
        # Skip if pipeline already has enough active topics
        active = count_active(conn)
        logger.info(f"Active topics in pipeline: {active}")
        if active >= TARGET_FACTS:
            logger.info(f"Queue has {active} active topics — skipping generation.")
            return

        # Generate facts
        facts = generate_facts()
        if not facts:
            log_error_db(conn, None, "generate_facts() returned nothing after all retries")
            logger.error("Generation failed. Check Groq API key and model.")
            return

        # Deduplicate
        facts = _dedupe(facts, BATCH_SIZE)
        logger.info(f"After dedup: {len(facts)} facts")

        # Cache locally
        save_cache(facts)

        # Insert into Supabase
        inserted = insert_facts_batch(conn, facts)

        # Log mood/niche breakdown
        from collections import Counter
        moods  = Counter(f["mood"]  for f in facts)
        niches = Counter(f["niche"] for f in facts)
        logger.info(f"Moods  : {dict(moods)}")
        logger.info(f"Niches : {dict(niches)}")
        logger.info(f"Done. {inserted} new facts added to queue.")

    finally:
        try:
            conn.close()
        except Exception:
            pass

if __name__ == "__main__":
    main()