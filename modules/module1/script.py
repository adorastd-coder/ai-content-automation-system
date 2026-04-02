#!/usr/bin/env python3
"""
script.py — RSVP script generator for Adora Studios (Channel 2)
================================================================
Pipeline: scraper → [script] → videng → meta → uploader

ARCHITECTURE:
  Agent 1 — DeepSeek-V3.2 (primary, deepseek-chat)
              ~$0.33/year at 3 videos/day. No thinking, no search.
              Generates the full 8-sentence psychological RSVP script.
              On retry, receives Groq's specific feedback in the prompt.

  Agent 2 — Groq llama-3.3-70b (backup + verifier)
              Backup if DeepSeek fails.
              ALSO checks fact accuracy: numbers, names, years.
              Returns {"accurate": true/false, "issues": "..."}

PSYCHOLOGICAL ARC (8 sentences):
  1. Scroll stop    — shocking number/outcome first, never brand name
  2. Open loop      — withholds one detail, Zeigarnik Effect, brain can't scroll away
  3. Credibility    — exact year/dollar/name from the fact, resolves the loop
  4. Interrupt      — sharp contrast, gear shift, resets attention
  5. Accusation     — starts with "You assumed", highest-retention trigger
  6. Mechanism      — one insight, share trigger, makes viewer feel smarter
  7. Fixed CTA      — EXACTLY: "Follow for one business fact every day."
  8. Kicker         — echoes sentence 1, digits not words, triggers loop replay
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
from openai import OpenAI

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

# ================================================================
# Credentials
# ================================================================
DB_URL           = _get("DATABASE_URL",     "db",       "database_url")
DEEPSEEK_API_KEY = _get("DEEPSEEK_API_KEY", "deepseek", "api_key")
DEEPSEEK_URL     = "https://api.deepseek.com"
DEEPSEEK_MODEL   = "deepseek-chat"
GROQ_API_KEY     = _get("OPENAI_API_KEY",   "groq",     "api_key")
GROQ_BASE_URL    = _get("OPENAI_BASE_URL",  "groq",     "base_url") or "https://api.groq.com/openai/v1"
GROQ_MODEL       = _get("OPENAI_MODEL",     "groq",     "model")    or "llama-3.3-70b-versatile"

if not DB_URL:
    raise RuntimeError("DATABASE_URL not set")
if not GROQ_API_KEY:
    raise RuntimeError("OPENAI_API_KEY (Groq) not set")
if not DEEPSEEK_API_KEY:
    raise RuntimeError(
        "DEEPSEEK_API_KEY not set — add to GitHub secrets "
        "or config.ini under [deepseek] api_key"
    )

DRY_RUN    = bool(int(os.getenv("DRY_RUN", "0")))
BATCH_SIZE = int(os.getenv("SCRIPT_BATCH_SIZE", _cfg("script", "batch_size", "6")))

# ================================================================
# Clients
# ================================================================
deepseek_client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url=DEEPSEEK_URL)
groq_client     = OpenAI(api_key=GROQ_API_KEY,     base_url=GROQ_BASE_URL)

# ================================================================
# Prompts
# ================================================================

SCRIPT_PROMPT = """You write psychological RSVP scripts for Adora Studios — a YouTube Shorts channel about Business and Money facts.

RSVP format: no audio, no voiceover. Each word flashes individually on screen at 0.40 seconds. The viewer reads word by word silently. Every word must earn its place. The script must feel like ONE continuous revelation — not separate facts, not bullet points.

RAW FACT: {fact}
MOOD: {mood}

Write exactly 8 sentences in this order:

Sentence 1 — SCROLL STOP: The single most shocking element. Never the brand name first. Under 6 words. The brain must say "wait — that cannot be right."

Sentence 2 — OPEN LOOP (Zeigarnik Effect): Withhold one key detail. Do not resolve it yet. Brain cannot scroll past an unfinished thought. Under 8 words.

Sentence 3 — CREDIBILITY ANCHOR: Resolve the open loop. Name the exact person, company, year, or number from the raw fact. Specificity = trust.

Sentence 4 — PATTERN INTERRUPT: A sharp contrast or comparison. Gear shift. Resets attention. Under 8 words. Must feel different in rhythm from sentence 3.

Sentence 5 — THE ACCUSATION: Start with exactly "You assumed" — no exceptions. State the wrong belief every viewer holds. Make it sting slightly. This is the highest-retention trigger. Brain replays to defend itself.

Sentence 6 — THE MECHANISM: The one insight that explains everything and makes the viewer feel smarter. This is what gets shared.

Sentence 7 — Write EXACTLY: "Follow for one business fact every day."

Sentence 8 — KICKER: Echo sentence 1 in a completely fresh way. Under 8 words. Last frame connects back to first — triggers loop replay.

FLOW RULES — these matter more than any single sentence:
- Each sentence must pull the viewer into the next. End of sentence N creates hunger for sentence N+1.
- Never repeat a word from the previous sentence.
- Rhythm must alternate: short → long → short → long. Short alone = bullet points. Alternating = music.
- Read the full script aloud. Must sound like one thought unfolding, not a list.

LENGTH RULE: The script is exactly as long as the arc requires. At 0.40s per word this should land between 15-25 seconds naturally. Never pad to hit a number. Never cut a line that serves the arc. Rhythm decides length.

HARD RULES:
- Numbers as digits only: $35 not "thirty-five dollars", 1971 not "nineteen seventy-one"
- Use ONLY data from the raw fact. Never invent numbers or names.
- Sentence 5 MUST start with "You assumed" — no exceptions.
- Kicker (sentence 8) must use digits not words: "$35" not "Thirty-five dollars"
- Zero exclamation marks. Zero hashtags.
- End with a complete sentence ending in a period.
- BANNED PHRASES:
  "did you know", "you won't believe", "stop scrolling", "the rest is history",
  "hits differently", "most people never", "what if i told you",
  "this changed everything", "the real game", "welcome to how money works",
  "that is the playbook", "billion dollar", "million dollar", "thousand dollar"

WORKED EXAMPLES — study the rhythm, the accusation line, and the loop kicker:

EXAMPLE A:
Fact: Nike paid a design student $35 for their swoosh logo in 1971.
Script: $35. That bought the most recognized logo on earth. Nobody knew who would wear it yet. Carolyn Davidson sketched it in one afternoon for Phil Knight. Less than a dinner for two. You assumed iconic brands were built on big budgets. The logo became valuable because of the brand, not the price tag. Follow for one business fact every day. $35. Now worth billions.

EXAMPLE B:
Fact: Walmart made $13 billion profit during the 2008 recession while competitors closed stores.
Script: $13 billion profit. During a recession. While other retailers were shutting doors, Walmart had its best year ever. More empty wallets meant more customers at the cheapest store. You assumed hard times hurt every business equally. Scarcity does not kill markets — it redirects them to the lowest price. Follow for one business fact every day. A recession. Walmart's best year on record.

EXAMPLE C:
Fact: Red Bull doesn't own a single factory — manufacturing is handled entirely by Rauch in Austria.
Script: Zero factories. Owned by one of the world's biggest energy drink brands. A company called Rauch in Austria manufactures every single can. Red Bull spends nothing on plants and everything on presence. You assumed big brands controlled their own supply chains. Owning the image is more valuable than owning the equipment. Follow for one business fact every day. Zero factories. Infinite brand value.

Return ONLY the 8 sentences as one flowing paragraph. No labels. No numbers. No explanation.{feedback_block}"""


FEEDBACK_TEMPLATE = """

CRITICAL — PREVIOUS ATTEMPT FAILED. Groq fact-checker found these specific errors:
{issues}

Fix ONLY the inaccurate numbers, names, or years. Keep the full 8-sentence structure intact.
Sentence 5 must still start with "You assumed". Do not change anything that was already correct."""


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
    "now you see what most people", "you now see what most people",
    "that is the playbook", "that's the playbook",
    "welcome to how money", "welcome to how business",
    "the rest is history", "history was made", "hits differently",
    "most people never", "stop scrolling", "you won't believe",
    "you wont believe", "did you know", "what if i told you",
    "this changed everything", "that changed everything",
    "the real game", "brand first", "smash that like",
    "turn on notifications", "comment below", "like and subscribe",
    "hit the bell", "billion dollar", "million dollar", "thousand dollar",
    "thirty-five dollar", "thirty five dollar",
    "twenty-five percent", "twenty five percent",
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
                fh.write(f"{datetime.utcnow().isoformat()} topic={topic_id} {message} | {e}\n")
        except Exception:
            pass


# ================================================================
# Response parsing
# ================================================================

def parse_response(raw: str) -> Tuple[str, str]:
    raw = re.sub(r'<think>[\s\S]*?</think>', '', raw, flags=re.DOTALL).strip()
    raw = re.sub(r'^```[a-zA-Z]*\n?', '', raw, flags=re.MULTILINE)
    raw = re.sub(r'\n?```\s*$', '', raw, flags=re.MULTILINE).strip()
    raw = re.sub(r'(?m)^(BEAT\s*\d+|Sentence\s*\d+)[:\-—]\s*', '', raw)
    script = re.sub(r'\s+', ' ', raw).strip()
    if script.startswith('"') and script.endswith('"'):
        script = script[1:-1].strip()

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
# Validation
# ================================================================

def validate_script(script: str, min_words: int = 30, max_words: int = 80) -> Tuple[bool, str]:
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
    if "you assumed" not in script.lower():
        return False, "accusation line missing — sentence 5 must start with 'You assumed'"
    return True, ""

def trim_to_limit(script: str, max_words: int = 80) -> str:
    words = script.split()
    if len(words) <= max_words:
        return script
    truncated = " ".join(words[:max_words])
    m = re.search(r'^(.*[.!?])\s', truncated)
    return m.group(1).strip() if m else truncated


# ================================================================
# Agent 2 — Groq fact verifier
# ================================================================

def verify_accuracy(fact: str, script: str) -> Tuple[bool, str]:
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
        return bool(data.get("accurate", True)), str(data.get("issues", "")).strip()
    except Exception as e:
        logger.warning(f"  [Groq verify] API error — accepting: {e}")
        return True, ""


# ================================================================
# Agent 1 — DeepSeek generator + Groq fallback
# ================================================================

def _generate_script_call(prompt: str, temperature: float) -> Optional[str]:
    """Try DeepSeek first, fall back to Groq."""
    try:
        resp = deepseek_client.chat.completions.create(
            model=DEEPSEEK_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=400,
            temperature=temperature,
        )
        content = (resp.choices[0].message.content or "").strip()
        if content:
            logger.info("  [DeepSeek] script generated")
            return content
        logger.warning("  [DeepSeek] empty response")
    except Exception as e:
        logger.warning(f"  [DeepSeek] error: {e}")

    logger.info("  [Groq] fallback...")
    try:
        resp = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=400,
            temperature=temperature,
        )
        return (resp.choices[0].message.content or "").strip() or None
    except Exception as e:
        logger.warning(f"  [Groq] error: {e}")
        return None


def generate_and_verify(
    fact: str,
    mood: str,
    key_phrase: str,
    niche: str,
    max_attempts: int = 3,
) -> Optional[Tuple[str, str]]:
    last_issues = ""

    for attempt in range(1, max_attempts + 1):
        temp = 0.65 if attempt == 1 else (0.78 if attempt == 2 else 0.90)
        logger.info(f"  attempt {attempt}/{max_attempts} (temp={temp})")

        if DRY_RUN:
            script = (
                "$35. That bought the most recognized logo on earth. "
                "Nobody knew who would wear it yet. "
                "Carolyn Davidson sketched it in one afternoon for Phil Knight. "
                "Less than a dinner for two. "
                "You assumed iconic brands were built on big budgets. "
                "The logo became valuable because of the brand, not the price tag. "
                "Follow for one business fact every day. "
                "$35. Now worth billions."
            )
            return script, "$35"

        feedback_block = ""
        if attempt > 1 and last_issues:
            feedback_block = FEEDBACK_TEMPLATE.format(issues=last_issues)

        prompt = SCRIPT_PROMPT.format(
            fact=fact,
            mood=mood or "neutral",
            feedback_block=feedback_block,
        )

        raw = _generate_script_call(prompt, temp)
        if not raw:
            time.sleep(3)
            continue

        script, hook_word = parse_response(raw)

        if len(script.split()) > 80:
            script = trim_to_limit(script)
            _, hook_word = parse_response(script)

        valid, reason = validate_script(script)
        if not valid:
            logger.warning(f"  Attempt {attempt}: validation — {reason}")
            last_issues = f"Script failed validation: {reason}"
            time.sleep(2)
            continue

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
    logger.info("Adora Studios — script.py (DeepSeek primary + Groq verifier)")
    logger.info(f"  DeepSeek : ON ({DEEPSEEK_MODEL}) — primary")
    logger.info(f"  Groq     : ON (backup + verifier) | {GROQ_MODEL}")
    logger.info(f"  Batch    : {BATCH_SIZE} | Dry run: {DRY_RUN}")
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
            log_error_db(conn, tid, f"All 3 attempts failed: {fact[:60]}")
            mark_failed(conn, tid, "Script generation failed after 3 attempts")
            failed += 1
            continue

        script_text, hook_word = result

        if any(_similar(script_text, prev) for prev in seen_scripts):
            logger.warning(f"  id={tid} — too similar to previous, retrying once...")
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
    logger.info(f"  Processed: {processed} | Scripted: {success} | Corrected: {corrected} | Failed: {failed}")
    logger.info("=" * 60)


if __name__ == "__main__":
    main()
