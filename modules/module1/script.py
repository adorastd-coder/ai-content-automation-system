#!/usr/bin/env python3
"""
script.py — RSVP script generator for Adora Studios (Channel 2)
================================================================
Pipeline: scraper → [script] → videng → meta → uploader

ARCHITECTURE:
  Agent 1 — OpenRouter (openai/gpt-oss-120b:free)
              Generates the full 8-sentence psychological RSVP script.
              On retry, receives Groq's specific feedback in the prompt.

  Agent 2 — Groq llama-3.3-70b
              ONLY checks fact accuracy: numbers, names, years.
              Returns {"accurate": true/false, "issues": "..."}
              Does NOT judge writing quality or structure.

RETRY FLOW per topic:
  Attempt 1 → OpenRouter generates → Groq verifies
  If inaccurate → Attempt 2 → OpenRouter regenerates with Groq feedback
  If still inaccurate → Attempt 3 → final try
  If all 3 fail → mark_failed, move to next topic

PSYCHOLOGICAL ARC (8 sentences):
  1. Scroll stop    — shocking number/outcome first, never brand name
  2. Open loop      — withholds one detail, brain can't scroll away
  3. Credibility    — exact year/dollar/name from the fact
  4. Interrupt      — sharp contrast, resets attention
  5. Reframe        — flips mental model, share trigger
  6. Mechanism      — one short actionable insight
  7. Fixed CTA      — EXACTLY: "Follow for one business fact every day."
  8. Kicker         — under 10 words, echoes opening, makes them replay

VALIDATION GATES (in order):
  1. Word count 38-68 (target 45-58)
  2. Ends with complete sentence
  3. No blocked content
  4. No banned phrases
  5. Exact CTA present
  6. Groq accuracy check (accurate=true required)
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import configparser
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import psycopg2
import psycopg2.extras
from openai import OpenAI, APIError, RateLimitError

# ================================================================
# Paths
# ================================================================
BASE_DIR     = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
CONFIG_PATH  = PROJECT_ROOT / "env" / "config.ini"
LOG_DIR      = BASE_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ERROR_FALLBACK_LOG = LOG_DIR / "errors.log"

# ================================================================
# Logging
# ================================================================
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

# ================================================================
# Config
# ================================================================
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

# Credentials
DB_URL              = _get("DATABASE_URL",        "db",         "database_url")
OPENROUTER_API_KEY  = _get("OPENROUTER_API_KEY",  "openrouter", "api_key")
OPENROUTER_BASE_URL = _get("OPENROUTER_BASE_URL", "openrouter", "base_url") or "https://openrouter.ai/api/v1"
OPENROUTER_MODEL    = _get("OPENROUTER_MODEL",    "openrouter", "model")    or "nousresearch/hermes-3-llama-3.1-405b:free"
GROQ_API_KEY        = _get("OPENAI_API_KEY",      "groq",       "api_key")
GROQ_BASE_URL       = _get("OPENAI_BASE_URL",     "groq",       "base_url") or "https://api.groq.com/openai/v1"
GROQ_MODEL          = _get("OPENAI_MODEL",        "groq",       "model")    or "llama-3.3-70b-versatile"

if not DB_URL:        raise RuntimeError("DATABASE_URL not set")
if not GROQ_API_KEY:  raise RuntimeError("OPENAI_API_KEY (Groq) not set")

DRY_RUN    = bool(int(os.getenv("DRY_RUN", "0")))
BATCH_SIZE = int(os.getenv("SCRIPT_BATCH_SIZE", _cfg("script", "batch_size", "4")))

# ================================================================
# Clients
# ================================================================
openrouter_client = OpenAI(api_key=OPENROUTER_API_KEY, base_url=OPENROUTER_BASE_URL)
groq_client       = OpenAI(api_key=GROQ_API_KEY,       base_url=GROQ_BASE_URL)

# ================================================================
# SCRIPT GENERATION PROMPT (OpenRouter)
# ================================================================

SCRIPT_PROMPT = """You write psychological RSVP scripts for Adora Studios — a YouTube Shorts channel about Business and Money facts.

RSVP format: each word flashes individually at 0.40 seconds. Viewer reads word by word. Every word must earn its place. Dead words kill the video.

RAW FACT: {fact}
MOOD: {mood}

Write exactly 8 sentences following this arc:

Sentence 1 — The most shocking part of the fact. Lead with the number, dollar amount, or impossible-sounding outcome. Do NOT start with the company name. Do NOT start with "Did you know." Make the brain say "wait, what?"

Sentence 2 — Open loop. Short. Withholds one key detail. The brain cannot scroll away from an unfinished thought.

Sentence 3 — Credibility anchor. Use the exact year, dollar, name from the raw fact. "About $30" feels fake. "$35" feels real.

Sentence 4 — Pattern interrupt. One sharp contrast specific to this fact. Resets attention. Buys 10 more seconds.

Sentence 5 — Reframe. Flip the viewer's mental model about something specific. This is the share-trigger — people share things that make them feel smarter.

Sentence 6 — The mechanism. One short insight that makes the fact actionable or unforgettable.

Sentence 7 — Write this EXACTLY and nothing else: "Follow for one business fact every day."

Sentence 8 — Kicker. Under 10 words. Echoes the opening number or claim in a completely fresh way. Makes them replay or share.

RULES — non-negotiable:
- Use ONLY numbers, names, years from the raw fact. Do not invent anything.
- All numbers as digits: $35 not "thirty-five dollars", 1971 not "nineteen seventy-one"
- Total: 45 to 58 words. Count carefully.
- End with a period.
- Zero exclamation marks. Zero hashtags.
- Banned phrases (never use these — they are generic and kill credibility):
  "now you see what most people", "that is the playbook", "welcome to how money works",
  "the rest is history", "history was made", "hits differently", "most people never",
  "stop scrolling", "you won't believe", "did you know", "what if i told you",
  "this changed everything", "the real game", "brand first", "billion dollar",
  "million dollar", "thousand dollar"

WORKED EXAMPLES — study rhythm, word economy, arc:

EXAMPLE A:
Fact: Nike paid a design student $35 for their swoosh logo in 1971.
Script: $35 bought the most recognized logo on earth. One check. One afternoon. Carolyn Davidson drew it in 1971 for Nike's co-founder Phil Knight. Less than a tank of gas. Knight initially hated it but wore it anyway. The brand made the logo iconic, not the designer. Follow for one business fact every day. $35. One stroke worth billions.

EXAMPLE B:
Fact: Pepsi once had a navy with 17 submarines and a cruiser.
Script: 17 submarines. Owned by a soda company. In 1989 the Soviet Union had no hard currency to pay Pepsi. So they traded warships instead. Pepsi sold the entire fleet for scrap metal. For one brief moment, Pepsi had the world's sixth largest navy. Branding is just controlled reality. Follow for one business fact every day. 17 vessels. Traded for Pepsi.

EXAMPLE C:
Fact: Coca-Cola's secret formula has been kept in a vault since 1919.
Script: A vault in Atlanta holds the world's most protected recipe. Only 2 executives alive know the full formula. Since 1919, Coca-Cola locked it away from chemists, competitors, and courts. The formula has never been patented — patents expire, secrets do not. The mystery is not accidental. Secrecy became their most powerful marketing tool. Follow for one business fact every day. A vault. More valuable than the drink inside it.

Return ONLY the 8 sentences. No labels, no explanation, nothing else.{feedback_block}"""

FEEDBACK_TEMPLATE = """

IMPORTANT — PREVIOUS ATTEMPT FAILED FACT ACCURACY CHECK.
Groq found these specific issues with the last script:
{issues}

Fix ONLY the inaccurate numbers/names/years. Keep the psychological structure intact."""

# ================================================================
# FACT VERIFICATION PROMPT (Groq)
# ================================================================

VERIFY_PROMPT = """You are a fact-checker for a YouTube Shorts pipeline.

Check ONLY whether the script uses the correct numbers, names, and years from the original fact.
Do NOT judge writing quality, style, or psychological structure.

ORIGINAL FACT:
{fact}

GENERATED SCRIPT:
{script}

Return ONLY this JSON with no markdown, no explanation:
{{"accurate": true, "issues": ""}}

If any number, name, or year in the script does NOT match the original fact exactly, return:
{{"accurate": false, "issues": "Describe exactly what is wrong"}}"""

# ================================================================
# Banned phrases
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
    "billion dollar",
    "million dollar",
    "thousand dollar",
    "thirty-five dollar",
    "thirty five dollar",
    "twenty-five percent",
    "twenty five percent",
]

def check_banned(script: str) -> Tuple[bool, str]:
    lower = script.lower()
    for phrase in BANNED_PHRASES:
        if phrase in lower:
            return False, phrase
    return True, ""

# ================================================================
# DB helpers
# ================================================================

def connect_db() -> psycopg2.extensions.connection:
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

def _with_retry(fn):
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

@_with_retry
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

@_with_retry
def mark_failed(conn, topic_id: int, reason: str):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE topics
               SET fail_reason  = %s,
                   retry_count  = retry_count + 1,
                   updated_at   = NOW()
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
                fh.write(
                    f"{datetime.utcnow().isoformat()} "
                    f"topic={topic_id} {message} | {e}\n"
                )
        except Exception:
            pass

# ================================================================
# Response parsing
# ================================================================

def parse_response(raw: str) -> Tuple[str, str]:
    """
    Clean model output → (script_text, hook_word).
    Strips: think blocks, markdown fences, beat labels, surrounding quotes.
    Hook word: first dollar/number found, else first 2 meaningful words.
    """
    # Strip <think>...</think>
    raw = re.sub(r'<think>[\s\S]*?</think>', '', raw, flags=re.DOTALL).strip()
    # Strip markdown fences
    raw = re.sub(r'^```[a-zA-Z]*\n?', '', raw, flags=re.MULTILINE)
    raw = re.sub(r'\n?```\s*$', '', raw, flags=re.MULTILINE).strip()
    # Strip sentence/beat labels
    raw = re.sub(r'(?m)^(BEAT\s*\d+|Sentence\s*\d+)[:\-—]\s*', '', raw)
    # Collapse whitespace
    script = re.sub(r'\s+', ' ', raw).strip()
    # Strip surrounding quotes
    if script.startswith('"') and script.endswith('"'):
        script = script[1:-1].strip()

    # Extract hook word
    match = re.search(
        r'\$[\d,]+(?:\.\d+)?[BMKbmk]?|\b\d+(?:,\d+)*(?:\.\d+)?[BMKbmk]?\b',
        script
    )
    if match:
        hook_word = match.group(0)
    else:
        STOPWORDS = {"a","an","the","in","on","at","of","for","to","and","or","is","was"}
        words = [w for w in script.split()[:8] if w.lower().strip(".,") not in STOPWORDS]
        hook_word = " ".join(words[:2]) if words else ""

    return script, hook_word

# ================================================================
# JSON parser (for Groq verification response)
# ================================================================

def _parse_json_safe(text: str) -> Optional[dict]:
    text = re.sub(r'<think>[\s\S]*?</think>', '', text).strip()
    text = re.sub(r'^```[a-zA-Z]*\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'```\s*$', '', text, flags=re.MULTILINE).strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r'\{[\s\S]*?\}', text)
    if m:
        try:
            return json.loads(m.group())
        except Exception:
            pass
    return None

# ================================================================
# Validation (gates 1-5)
# ================================================================

def validate_script(script: str, min_words: int = 38, max_words: int = 68) -> Tuple[bool, str]:
    if not script:
        return False, "empty script"

    words = script.split()
    count = len(words)

    if count < min_words:
        return False, f"too short ({count} words, need {min_words}+)"
    if count > max_words:
        return False, f"too long ({count} words, max {max_words})"

    if script.strip()[-1] not in ".?!":
        return False, f"incomplete ending: ...{script[-25:]!r}"

    BLOCKED = re.compile(
        r'\b(sex|porn|nude|explicit|rape|occult|suicide|self.harm)\b',
        re.IGNORECASE
    )
    if m := BLOCKED.search(script):
        return False, f"blocked content: {m.group()}"

    clean, banned = check_banned(script)
    if not clean:
        return False, f"banned phrase: '{banned}'"

    if "follow for one business fact every day" not in script.lower():
        return False, "CTA missing"

    return True, ""


def trim_to_limit(script: str, max_words: int = 68) -> str:
    words = script.split()
    if len(words) <= max_words:
        return script
    truncated = " ".join(words[:max_words])
    m = re.search(r'^(.*[.!?])\s', truncated)
    return m.group(1).strip() if m else truncated

# ================================================================
# Agent 2 — Groq fact verifier (gate 6)
# ================================================================

def verify_accuracy(fact: str, script: str) -> Tuple[bool, str]:
    """
    Check numbers/names/years in script match the original fact.
    Fails open on API error — never blocks the pipeline.
    """
    prompt = VERIFY_PROMPT.format(fact=fact, script=script)
    try:
        resp = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=150,
            temperature=0.0,
        )
        raw  = (resp.choices[0].message.content or "").strip()
        data = _parse_json_safe(raw)

        if data is None:
            logger.warning("  [Groq verify] parse failed — accepting script")
            return True, ""

        accurate = bool(data.get("accurate", True))
        issues   = str(data.get("issues", "")).strip()
        return accurate, issues

    except Exception as e:
        logger.warning(f"  [Groq verify] API error — accepting script: {e}")
        return True, ""  # fail open: verifier outage should not kill pipeline

# ================================================================
# Agent 1 — OpenRouter script generator
# ================================================================

# FROM (calls Gemini):
def _openrouter_call(prompt: str, temperature: float) -> Optional[str]:
    try:
        import google.generativeai as genai
        genai.configure(api_key=_get("GEMINI_API_KEY", "google", "gemini_api_key"))
        model = genai.GenerativeModel(_get("GEMINI_MODEL", "google", "model") or "gemini-2.0-flash")
        response = model.generate_content(prompt)
        content = response.text or ""
        if not content:
            logger.warning("  [Gemini] empty response")
            return None
        return content.strip()
    except Exception as e:
        logger.warning(f"  [Gemini] API error: {e}")
        return None

# TO (actually uses OpenRouter):
def _openrouter_call(prompt: str, temperature: float) -> Optional[str]:
    if not OPENROUTER_API_KEY:
        logger.warning("  [OpenRouter] OPENROUTER_API_KEY not set — falling back to Groq")
        try:
            resp = groq_client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=600,
                temperature=temperature,
            )
            return (resp.choices[0].message.content or "").strip() or None
        except Exception as e:
            logger.warning(f"  [Groq fallback] error: {e}")
            return None
    try:
        resp = openrouter_client.chat.completions.create(
            model=OPENROUTER_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=600,
            temperature=temperature,
        )
        content = (resp.choices[0].message.content or "").strip()
        if not content:
            logger.warning("  [OpenRouter] empty response")
            return None
        return content
    except Exception as e:
        logger.warning(f"  [OpenRouter] API error: {e}")
        return None

def generate_and_verify(
    fact: str,
    mood: str,
    key_phrase: str,
    niche: str,
    max_attempts: int = 3,
) -> Optional[Tuple[str, str]]:
    """
    Full generation + verification loop for one fact.
    Returns (script_text, hook_word) or None if all attempts fail.
    """
    last_issues = ""

    for attempt in range(1, max_attempts + 1):
        temp = 0.65 if attempt == 1 else (0.78 if attempt == 2 else 0.90)
        logger.info(f"  [OpenRouter] attempt {attempt}/{max_attempts} (temp={temp})")

        # DRY RUN shortcut
        if DRY_RUN:
            script = (
                "$35 bought the most recognized logo on earth. "
                "One check. One afternoon. "
                "Carolyn Davidson drew it in 1971 for Nike's co-founder Phil Knight. "
                "Less than a tank of gas. "
                "Knight initially hated it but wore it anyway. "
                "The brand made the logo iconic, not the designer. "
                "Follow for one business fact every day. "
                "$35. One stroke worth billions."
            )
            return script, "$35"

        # Build prompt — add Groq feedback on retries
        feedback_block = ""
        if attempt > 1 and last_issues:
            feedback_block = FEEDBACK_TEMPLATE.format(issues=last_issues)

        prompt = SCRIPT_PROMPT.format(
            fact=fact,
            mood=mood or "neutral",
            feedback_block=feedback_block,
        )

        raw = _openrouter_call(prompt, temp)
        if not raw:
            time.sleep(3)
            continue

        script, hook_word = parse_response(raw)

        # Auto-trim if slightly over
        if len(script.split()) > 68:
            script = trim_to_limit(script)
            _, hook_word = parse_response(script)

        # Gates 1-5
        valid, reason = validate_script(script)
        if not valid:
            logger.warning(f"  Attempt {attempt}: validation — {reason}")
            last_issues = f"Script failed validation: {reason}"
            time.sleep(2)
            continue

        # Gate 6 — Groq fact accuracy
        accurate, issues = verify_accuracy(fact, script)
        if not accurate:
            logger.warning(f"  Attempt {attempt}: Groq rejected — {issues}")
            last_issues = issues
            time.sleep(2)
            continue

        logger.info(f"  OK: {len(script.split())} words | hook='{hook_word}' | verified")
        return script, hook_word

    return None

# ================================================================
# Within-batch deduplication
# ================================================================

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())

def _similar(a: str, b: str, threshold: float = 0.72) -> bool:
    return SequenceMatcher(None, _norm(a), _norm(b)).ratio() >= threshold

# ================================================================
# Main
# ================================================================

def main():
    logger.info("=" * 60)
    logger.info("Adora Studios — script.py (OpenRouter generator + Groq verifier)")
    logger.info(f"  OpenRouter model : {OPENROUTER_MODEL}")
    logger.info(f"  Groq model       : {GROQ_MODEL}")
    logger.info(f"  Batch size       : {BATCH_SIZE}")
    logger.info(f"  Dry run          : {DRY_RUN}")
    logger.info("=" * 60)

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

    processed = success = failed = corrected = 0
    seen_scripts: List[str] = []

    for row in topics:
        tid        = row["id"]
        fact       = (row.get("fact") or "").strip()
        mood       = (row.get("mood") or "neutral").strip()
        key_phrase = (row.get("key_phrase") or "").strip()
        niche      = (row.get("niche") or "business").strip()
        processed += 1

        logger.info(f"[{processed}/{len(topics)}] id={tid} | {fact[:80]}")

        if not fact:
            logger.warning(f"  Skipping id={tid} — empty fact")
            mark_failed(conn, tid, "Empty fact in DB")
            failed += 1
            continue

        result = generate_and_verify(fact, mood, key_phrase, niche, max_attempts=3)

        if result is None:
            msg = f"All 3 attempts failed: {fact[:60]}"
            log_error_db(conn, tid, msg)
            mark_failed(conn, tid, "Script generation failed after 3 attempts")
            failed += 1
            continue

        script_text, hook_word = result

        # Soft dedup — retry once if too similar to a previous script this batch
        if any(_similar(script_text, prev) for prev in seen_scripts):
            logger.warning(f"  id={tid} — too similar to previous script, retrying once...")
            retry = generate_and_verify(fact, mood, key_phrase, niche, max_attempts=2)
            if retry:
                script_text, hook_word = retry
                corrected += 1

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

    logger.info("=" * 60)
    logger.info(f"  Processed  : {processed}")
    logger.info(f"  Scripted   : {success}")
    logger.info(f"  Corrected  : {corrected}")
    logger.info(f"  Failed     : {failed}")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
