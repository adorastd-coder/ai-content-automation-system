#!/usr/bin/env python3
"""
script.py — RSVP script generator for Adora Studios (Channel 2)
================================================================
Pipeline: scraper → [script] → videng → meta → uploader

PSYCHOLOGICAL ARCHITECTURE:
  Every script follows a 4-beat retention arc proven to hold attention:
    BEAT 1 — SCROLL STOP    : Impossible claim or shocking number. Brain says "wait, what?"
    BEAT 2 — CREDIBILITY    : Exact name/year/number. Brain says "this is real."
    BEAT 3 — REFRAME        : Flips mental model. Brain says "I never thought of it that way."
    BEAT 4 — KICKER         : Short. Punchy. Makes brain replay or share.

  The CTA "Follow for one business fact every day." is FIXED as sentence 7.
  It is placed AFTER the reframe and BEFORE the kicker so it rides the dopamine
  peak of the reframe — this is the only moment a CTA does not feel like an interruption.

VALIDATION PHILOSOPHY (trinity-large compatible):
  - Only 3 hard gates: word count, complete sentence, blocked content
  - No sentence count gate (trinity cannot reliably hit exactly N sentences)
  - No hook_word-in-last-sentence gate (too strict for non-reasoning models)
  - Hook word extracted from script automatically — never rejected for missing it

MODEL NOTES:
  - trinity-large-preview:free via OpenRouter works with this prompt
  - deepseek-r1-distill-llama-70b also works (set OPENAI_MODEL env)
  - reasoning_format=hidden only used for deepseek-r1 family
  - max_tokens=350 — trinity rambles if given more, causing sentence count bloat
"""

from __future__ import annotations

import os
import re
import time
import logging
import configparser
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from difflib import SequenceMatcher

import psycopg2
import psycopg2.extras
from openai import OpenAI, APIError, RateLimitError

# ─────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────
BASE_DIR     = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
CONFIG_PATH  = PROJECT_ROOT / "env" / "config.ini"
LOG_DIR      = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# ─────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────
logger = logging.getLogger("script")
logger.setLevel(logging.INFO)
if not logger.handlers:
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    sh  = logging.StreamHandler()
    sh.setFormatter(fmt)
    fh  = logging.FileHandler(LOG_DIR / "script.log", encoding="utf-8")
    fh.setFormatter(fmt)
    logger.addHandler(sh)
    logger.addHandler(fh)

ERROR_FALLBACK_LOG = LOG_DIR / "errors.log"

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
API_KEY  = _get("OPENROUTER_API_KEY", "openrouter", "api_key")
BASE_URL = _get("OPENROUTER_BASE_URL","openrouter", "base_url") or "https://openrouter.ai/api/v1"
MODEL    = _get("OPENROUTER_MODEL",   "openrouter", "model")    or "deepseek/deepseek-r1"

if not DB_URL:  raise RuntimeError("DATABASE_URL not set")
if not API_KEY: raise RuntimeError("OPENAI_API_KEY not set")

DRY_RUN    = bool(int(os.getenv("DRY_RUN", "0")))
BATCH_SIZE = int(os.getenv("SCRIPT_BATCH_SIZE", _cfg("script", "batch_size", "4")))

# reasoning_format=hidden only valid for deepseek-r1 family
USE_REASONING = "deepseek-r1" in MODEL.lower()

# ─────────────────────────────────────────────
# Groq / OpenRouter client
# ─────────────────────────────────────────────
client = OpenAI(api_key=API_KEY, base_url=BASE_URL)


# ================================================================
# PROMPT
# ================================================================
# DESIGN DECISIONS:
#
# 1. No numbered beat labels in the prompt.
#    Trinity-large copies labels literally into output ("BEAT 1:", "HOOK:").
#    Instead we describe what each sentence must DO functionally.
#
# 2. Exactly 3 worked examples — enough for the model to pattern-match
#    without hallucinating structure.
#
# 3. The CTA sentence is hardcoded in the prompt as a literal string.
#    This stops the model from improvising CTAs like "smash that like button."
#
# 4. BANNED PHRASES listed with examples so the model understands WHY
#    they are banned — not just a list to memorize.
#
# 5. Word count target: 45-58 words. At 0.40s/word this = 18-23s.
#    YouTube Shorts sweet spot for RSVP is 20-25s — keeps completion rate high.
#
# 6. "Follow for one business fact every day." is placed at sentence 7 of 8
#    because the dopamine peak from the reframe (sentence 5-6) makes the CTA
#    feel earned rather than interrupting. This is the only psychologically
#    correct placement for a CTA in an RSVP video.
# ================================================================

SCRIPT_PROMPT = """You write psychological RSVP scripts for Adora Studios — a YouTube Shorts channel about Business and Money facts.

In RSVP format, each word flashes on screen individually at 0.40 seconds per word. The viewer reads word by word. Every single word must earn its place. Dead words kill the video.

RAW FACT: {fact}
MOOD: {mood}

YOUR JOB: Write exactly 8 sentences that follow this arc:

Sentence 1 — Start with the most shocking part of the fact. Lead with a number, dollar amount, or impossible-sounding claim. Do NOT start with the company name. Do NOT start with "Did you know." Make the brain say "wait, what?"

Sentence 2 — Create an open loop. A short, incomplete thought that withholds one key detail. The brain cannot scroll away from an open loop.

Sentence 3 — Drop the credibility anchor. Use the exact year, exact dollar amount, exact person's name from the fact. Specificity = trust. "About 30 dollars" feels fake. "$35" feels real.

Sentence 4 — Add one unexpected comparison or contrast. Examples: "Less than a pizza." / "While Apple was losing money." / "Before the internet existed." This resets attention and buys 10 more seconds.

Sentence 5 — Flip the viewer's mental model. They thought they understood business. Show them they were wrong about one specific thing. This is your share-trigger moment.

Sentence 6 — The mechanism. Explain the one insight behind the fact that makes it actionable or memorable. Keep it short.

Sentence 7 — Write this EXACTLY: "Follow for one business fact every day."

Sentence 8 — The kicker. Echo the opening number or claim in a completely fresh way. Under 10 words. Make them want to watch again or tell someone.

RULES:
- Use ONLY numbers, names, and years that appear in the raw fact. Do not invent numbers.
- Write all numbers as digits: $35 not "thirty-five dollars", 1971 not "nineteen seventy-one"
- Total script: 45 to 58 words. Count carefully. No filler words.
- End with a complete sentence that ends in a period.
- Zero exclamation marks anywhere in the script.
- Zero hashtags.
- These phrases are permanently banned (they are generic and destroy credibility):
  "now you see what most people", "that is the playbook", "welcome to how money works",
  "the rest is history", "history was made", "hits differently", "most people never",
  "stop scrolling", "you won't believe", "did you know", "what if i told you",
  "this changed everything", "the real game", "brand first"

WORKED EXAMPLES (study the rhythm, word economy, and arc):

EXAMPLE A — fact has a number:
Fact: Nike paid a design student $35 for their swoosh logo in 1971.
Script: $35 bought the most recognized logo on earth. One check. One afternoon. Carolyn Davidson drew it in 1971 for Nike's co-founder Phil Knight. Less than a tank of gas. Knight initially hated it, but wore it anyway. The brand made the logo iconic, not the designer. Follow for one business fact every day. $35. One stroke worth billions.

EXAMPLE B — fact has a number:
Fact: Pepsi once had a navy with 17 submarines and a cruiser.
Script: 17 submarines. Owned by a soda company. In 1989 the Soviet Union had no hard currency to pay Pepsi. So they traded warships instead. Pepsi sold the entire fleet for scrap metal. For one brief moment, Pepsi had the world's sixth largest navy. Branding is just controlled reality. Follow for one business fact every day. 17 vessels. Traded for pepsi.

EXAMPLE C — fact has no number:
Fact: Coca-Cola's secret formula has been kept in a vault since 1919.
Script: A vault in Atlanta holds the world's most protected recipe. Only two executives alive know the full formula. Since 1919, Coca-Cola has locked it away from chemists, competitors, and courts. The formula has never been patented — patents expire, secrets do not. The mystery is not accidental. Secrecy became their most powerful marketing tool. Follow for one business fact every day. A vault. More valuable than the drink inside it.

Now write the script. Return ONLY the 8 sentences. No labels, no extra text, no explanation."""


# ================================================================
# Banned phrase check
# ================================================================

BANNED_PHRASES: List[str] = [
    "now you see what most people",
    "you now see what most people",
    "that is the playbook",
    "that's the playbook",
    "welcome to how money",
    "welcome to how business",
    "the rest is history",
    "history was made",
    "hits differently",
    "most people never",
    "stop scrolling",
    "you won't believe",
    "you wont believe",
    "did you know",
    "what if i told you",
    "this changed everything",
    "that changed everything",
    "the real game",
    "brand first",
    "smash that like",
    "turn on notifications",
    "comment below",
    "like and subscribe",
    "hit the bell",
    # Spelled-out numbers (enforce digits)
    "thirty-five dollar",
    "thirty five dollar",
    "twenty-five percent",
    "twenty five percent",
    "billion dollar",
    "million dollar",
    "thousand dollar",
]

def check_banned(script: str) -> Tuple[bool, str]:
    """Returns (is_clean, phrase_found). is_clean=True means safe."""
    lower = script.lower()
    for phrase in BANNED_PHRASES:
        if phrase in lower:
            return False, phrase
    return True, ""


# ================================================================
# DB helpers
# ================================================================

def connect_db():
    conn = psycopg2.connect(DB_URL)
    conn.autocommit = True
    return conn

def fetch_new_topics(conn, limit: int) -> List[Dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""
            SELECT id, fact, mood, key_phrase, niche
              FROM topics
             WHERE status = 'new'
             ORDER BY created_at ASC
             LIMIT %s
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]

def with_db_retry(fn):
    def wrapper(*args, **kwargs):
        backoff = 1.5
        for attempt in range(1, 5):
            try:
                return fn(*args, **kwargs)
            except Exception:
                if attempt == 4:
                    raise
                time.sleep(backoff)
                backoff = min(backoff * 2, 20)
    return wrapper

@with_db_retry
def save_script(conn, topic_id: int, script_text: str, hook_word: str, word_count: int):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE topics
               SET script_text = %s,
                   hook_word   = %s,
                   word_count  = %s,
                   status      = 'scripted',
                   fail_reason = NULL,
                   updated_at  = NOW()
             WHERE id = %s
        """, (script_text, hook_word or None, word_count, topic_id))

@with_db_retry
def mark_failed(conn, topic_id: int, reason: str):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE topics
               SET fail_reason = %s,
                   updated_at  = NOW()
             WHERE id = %s
        """, (reason[:500], topic_id))

def log_error_db(conn, topic_id: Optional[int], message: str):
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s, %s, %s)",
                (topic_id, "script.py", message[:2000])
            )
    except Exception as e:
        try:
            with open(ERROR_FALLBACK_LOG, "a", encoding="utf-8") as fh:
                fh.write(f"{datetime.utcnow().isoformat()} topic={topic_id} {message} | {e}\n")
        except Exception:
            pass


# ================================================================
# Response parsing
# ================================================================

def parse_response(raw: str) -> Tuple[str, str]:
    """
    Clean model output and extract hook word.
    Hook word = first dollar amount or number in the script.
    If no number exists, use the first 2 meaningful words.
    """
    # Strip <think> blocks from reasoning models
    raw = re.sub(r'<think>[\s\S]*?</think>', '', raw, flags=re.DOTALL).strip()

    # Strip markdown fences
    raw = re.sub(r'^```[a-zA-Z]*\n?', '', raw, flags=re.MULTILINE)
    raw = re.sub(r'\n?```\s*$', '', raw, flags=re.MULTILINE).strip()

    # Strip beat labels if model added them (e.g. "BEAT 1:", "Sentence 1 —")
    raw = re.sub(r'(?m)^(BEAT\s*\d+|Sentence\s*\d+)[:\-—]\s*', '', raw)

    # Collapse whitespace
    script = re.sub(r'\s+', ' ', raw).strip()

    # Strip surrounding quotes
    if script.startswith('"') and script.endswith('"'):
        script = script[1:-1].strip()

    # Extract hook word: prefer dollar amounts, then plain numbers
    match = re.search(r'\$[\d,]+(?:\.\d+)?[BMK]?|\b\d+(?:,\d+)*(?:\.\d+)?[BMK]?\b', script)
    if match:
        hook_word = match.group(0)
    else:
        # Fall back to first two non-stopwords
        stopwords = {"a", "an", "the", "in", "on", "at", "of", "for", "to", "and", "or"}
        words = [w for w in script.split()[:6] if w.lower().strip(".,") not in stopwords]
        hook_word = " ".join(words[:2]) if words else ""

    return script, hook_word


# ================================================================
# Validation — intentionally lenient for trinity-large
# ================================================================

def ends_complete(script: str) -> bool:
    return bool(script.strip()) and script.strip()[-1] in ".?!"

def validate_script(
    script: str,
    min_words: int = 38,   # lenient lower bound (target is 45)
    max_words: int = 68,   # lenient upper bound (target is 58)
) -> Tuple[bool, str]:
    """
    3 hard gates only:
      1. Word count within bounds
      2. Ends with complete sentence
      3. No blocked content

    Sentence count is NOT checked — trinity-large cannot reliably hit exactly 8.
    Hook word presence is NOT checked as a rejection gate — extracted automatically.
    """
    if not script:
        return False, "empty script"

    words = script.split()
    count = len(words)

    if count < min_words:
        return False, f"too short ({count} words, need {min_words}+)"
    if count > max_words:
        return False, f"too long ({count} words, max {max_words})"

    if not ends_complete(script):
        return False, f"incomplete sentence — ends with: '...{script[-25:]}'"

    BLOCKED = re.compile(
        r'\b(sex|porn|nude|explicit|rape|occult|suicide|self.harm)\b',
        re.IGNORECASE
    )
    if BLOCKED.search(script):
        m = BLOCKED.search(script)
        return False, f"blocked content: {m.group()}"

    return True, ""


def trim_to_limit(script: str, max_words: int = 68) -> str:
    """Trim at last complete sentence boundary within max_words."""
    words = script.split()
    if len(words) <= max_words:
        return script
    truncated = " ".join(words[:max_words])
    # Find last sentence boundary
    match = re.search(r'^(.*[.!?])\s', truncated)
    return match.group(1).strip() if match else truncated


# ================================================================
# Generation
# ================================================================

def _build_api_kwargs(prompt: str, temperature: float) -> dict:
    kwargs = dict(
        model=MODEL,
        messages=[{"role": "user", "content": prompt}],
        max_tokens=350,   # trinity rambles over 350 → sentence count bloat
        temperature=temperature,
    )
    if USE_REASONING:
        kwargs["extra_body"] = {"reasoning_format": "hidden"}
    return kwargs


def generate_script(
    fact: str,
    mood: str,
    key_phrase: str,
    niche: str,
    retries: int = 4,
) -> Optional[Tuple[str, str]]:
    """
    Generate one RSVP script.
    Returns (script_text, hook_word) or None after all retries fail.
    """
    prompt = SCRIPT_PROMPT.format(
        fact=fact,
        mood=mood or "neutral",
        key_phrase=key_phrase or fact[:40],
        niche=niche or "business",
    )

    backoff = 2
    for attempt in range(1, retries + 1):
        # Increase temperature on later attempts to escape stuck patterns
        temp = 0.65 if attempt == 1 else (0.78 if attempt == 2 else 0.90)

        try:
            if DRY_RUN:
                script = (
                    "$35 bought the most recognized logo on earth. "
                    "One check. One afternoon. "
                    "Carolyn Davidson drew it in 1971 for Nike's co-founder Phil Knight. "
                    "Less than a tank of gas. "
                    "Knight initially hated it, but wore it anyway. "
                    "The brand made the logo iconic, not the designer. "
                    "Follow for one business fact every day. "
                    "$35. One stroke worth billions."
                )
                return script, "$35"

            kwargs = _build_api_kwargs(prompt, temp)
            resp   = client.chat.completions.create(**kwargs)
            raw    = (resp.choices[0].message.content or "").strip()

            script, hook_word = parse_response(raw)

            # Auto-trim if slightly over before validation
            if len(script.split()) > 68:
                script = trim_to_limit(script, max_words=68)
                # Re-extract hook after trim
                _, hook_word = parse_response(script)

            # Gate 1: length + complete sentence + blocked content
            valid, reason = validate_script(script)
            if not valid:
                logger.warning(f"  Attempt {attempt}: {reason}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue

            # Gate 2: banned phrases
            clean, banned = check_banned(script)
            if not clean:
                logger.warning(f"  Attempt {attempt}: banned phrase '{banned}'")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue

            # Gate 3: must contain the CTA sentence
            if "follow for one business fact every day" not in script.lower():
                logger.warning(f"  Attempt {attempt}: CTA sentence missing — retrying")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
                continue

            logger.info(f"  OK: {len(script.split())} words | hook: '{hook_word}'")
            return script, hook_word

        except (APIError, RateLimitError) as e:
            logger.warning(f"  API error attempt {attempt}: {e}")
        except Exception as e:
            logger.warning(f"  Error attempt {attempt}: {e}")

        time.sleep(backoff)
        backoff = min(backoff * 2, 60)

    return None


# ================================================================
# Deduplication (within batch)
# ================================================================

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())

def _similar(a: str, b: str, threshold: float = 0.72) -> bool:
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio() >= threshold


# ================================================================
# Main
# ================================================================

def main():
    logger.info("=" * 55)
    logger.info("Adora Studios — script.py starting")
    logger.info(f"  Model        : {MODEL}")
    logger.info(f"  Reasoning    : {USE_REASONING}")
    logger.info(f"  Batch size   : {BATCH_SIZE}")
    logger.info(f"  Dry run      : {DRY_RUN}")
    logger.info("=" * 55)

    try:
        conn = connect_db()
    except Exception as e:
        logger.error(f"DB connection failed: {e}")
        return

    try:
        topics = fetch_new_topics(conn, BATCH_SIZE)
    except Exception as e:
        logger.error(f"DB fetch failed: {e}")
        conn.close()
        return

    if not topics:
        logger.info("No new topics. Run scraper.py first.")
        conn.close()
        return

    logger.info(f"Processing {len(topics)} facts...")
    processed = success = failed = 0
    seen_scripts: List[str] = []

    for row in topics:
        tid        = row["id"]
        fact       = (row.get("fact") or "").strip()
        mood       = (row.get("mood") or "neutral").strip()
        key_phrase = (row.get("key_phrase") or "").strip()
        niche      = (row.get("niche") or "business").strip()
        processed += 1

        logger.info(f"[{processed}/{len(topics)}] id={tid} | {fact[:75]}")

        if not fact:
            logger.warning(f"  Skipping id={tid} — empty fact")
            mark_failed(conn, tid, "Empty fact in DB")
            failed += 1
            continue

        result = generate_script(fact, mood, key_phrase, niche)

        if result is None:
            log_error_db(conn, tid, f"Script generation failed after all retries: {fact[:60]}")
            mark_failed(conn, tid, "Script generation failed")
            failed += 1
            continue

        script_text, hook_word = result

        # Soft dedup — if very similar to a previous script this batch, retry once
        if any(_similar(script_text, prev) for prev in seen_scripts):
            logger.warning(f"  id={tid} — too similar to previous script, retrying once...")
            retry = generate_script(fact, mood, key_phrase, niche, retries=2)
            if retry:
                script_text, hook_word = retry

        word_count = len(script_text.split())

        try:
            save_script(conn, tid, script_text, hook_word, word_count)
            seen_scripts.append(script_text)
            success += 1
            logger.info(f"  Saved → scripted | {word_count} words | hook='{hook_word}'")
        except Exception as e:
            logger.error(f"  DB save failed for id={tid}: {e}")
            log_error_db(conn, tid, f"DB save failed: {e}")
            mark_failed(conn, tid, "DB save failed")
            failed += 1

    conn.close()
    logger.info("=" * 55)
    logger.info(f"Done: {processed} processed → {success} scripted, {failed} failed")


if __name__ == "__main__":
    main()