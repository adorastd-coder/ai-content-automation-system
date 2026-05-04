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

RSVP format: no audio, no voiceover. Words flash one at a time on screen at roughly 0.60 seconds each. The viewer reads silently. Every word must earn its place. The script is ONE continuous revelation — not a list, not bullet points, not separate facts stitched together.

HOW THIS CHANNEL GETS DISCOVERED:
Videos are found primarily through YouTube and Google search, not the Shorts feed algorithm.
A viewer who arrived via search already wants the answer — deliver it immediately, then reward them.
YouTube's AI watches every Short semantically. Padding is detected and penalized. Tight is rewarded.
Completion rate is the #1 ranking signal. Every unnecessary word is a viewer you lose.

WORD COUNT — THIS IS A HARD RULE:
Target: 65–85 words. No exceptions. No estimating.
At 0.60 seconds per word average, 65–85 words = 40–50 seconds. That is the sweet spot.
Count every single word before returning the script.
Under 65 = too thin, rewrite the expansion stage. Over 85 = cut ruthlessly, start from the kicker and work backward.
DeepSeek: count explicitly. Do not guess.

RAW FACT: {fact}
MOOD: {mood}

PSYCHOLOGICAL ARC — follow this structure in this exact order.
There is no fixed sentence count. Use as many or as few sentences as each stage needs.
Every sentence must do a distinct psychological job. If you can remove a sentence without losing anything, cut it.
Never repeat a word that appeared in the previous sentence.

━━━ STAGE 1 — PATTERN INTERRUPT ━━━
Open with the single most shocking number, dollar amount, or outcome.
Never open with a brand name. Numbers register before words in the visual cortex.
Must be under 6 words. The viewer must think "that cannot be right."
Use digits only: $35 not "thirty-five dollars", 8% not "eight percent".
This frame is also the loop-ending frame — the video engine replays it automatically after the kicker.

━━━ STAGE 2 — OPEN LOOP ━━━
Withhold one key detail. The Zeigarnik Effect: the human brain cannot abandon an unresolved thought.
Do not resolve the open loop yet. Create genuine hunger for what comes next.
Under 8 words. Short and incomplete on purpose.

━━━ STAGE 3 — CREDIBILITY ANCHOR ━━━
Resolve the open loop. Name the exact brand, person, year, and number from the raw fact.
This is where the search-intent viewer gets their answer confirmed. Specificity equals trust.
Include every verifiable detail from the raw fact — brand name, dollar amount, year, person's name.

━━━ STAGE 4 — EXPANSION (the stage that separates good from great) ━━━
Write 2–4 sentences that deepen the surprise. This is where 40-second retention is built.
Add the backstory, the consequence, the scale, the irony, the thing nobody talks about.
Each sentence in this stage must introduce new information. Never restate what stage 3 already said.
This stage makes the viewer feel they are getting something they could not get from a headline.
Rhythm rule throughout the entire script: alternate short and long sentences. Short → long → short → long.
Monotone sentence length = viewer tunes out. Rhythm variation = viewer stays locked in.
Reading level: every word must be understood instantly by a 12-year-old. Simple verbs beat abstract nouns.
"They owned nothing" beats "They maintained zero physical infrastructure."

━━━ STAGE 5 — THE ACCUSATION ━━━
Start with exactly the words "You assumed" — no exceptions, no variations.
State the specific wrong belief every viewer held before watching this video.
Make it sting slightly. The brain replays the video to defend itself against the accusation.
This is the single highest-retention trigger in the entire script. Do not soften it.

━━━ STAGE 6 — THE MECHANISM ━━━
The one insight that explains everything and makes the viewer feel smarter than people who have not seen this.
If this sentence makes someone feel like they know a secret that others do not know, they will share the video.
This is the social currency sentence. It must be one clean, quotable idea — not a paragraph.

━━━ STAGE 7 — CTA ━━━
Write EXACTLY this, word for word, no changes:
"Want one shocking business secret every day? Hit follow."

━━━ STAGE 8 — KICKER ━━━
Echo stage 1 in a completely fresh way — same number or outcome, totally different framing.
Under 8 words. Digits not words. End with a period.
The video engine appends the stage 1 frames after this kicker. Each passive replay = an engaged view.
The kicker is the bridge that makes the loop feel intentional, not accidental.

━━━ FLOW RULES (these override everything else) ━━━
- Each stage must pull the viewer into the next. The end of one stage creates hunger for the next.
- Rhythm must alternate throughout: short sentence → long sentence → short → long.
- Never repeat a word from the previous sentence anywhere in the script.
- Read the full script as one paragraph. It must sound like one thought unfolding, not a list of facts.
- No sentence should feel optional. If it could be cut without losing the arc, cut it.

HARD RULES:
- 65–85 words total — count explicitly, do not estimate
- All numbers as digits: $35, 1971, 12 billion, 40% — never spelled out as words
- Only use data from the raw fact — never invent numbers, names, years, or outcomes
- Stage 5 starts with exactly "You assumed" — no exceptions
- Stage 7 is exactly "Want one shocking business secret every day? Hit follow." — no exceptions, no paraphrasing
- Zero exclamation marks anywhere. Zero hashtags anywhere.
- Final sentence (the kicker) ends with a period.
- Never open with a brand name.

BANNED PHRASES — if any of these appear anywhere in the script, rewrite that sentence completely:
"did you know", "you won't believe", "stop scrolling", "the rest is history",
"hits differently", "most people never", "what if i told you",
"this changed everything", "the real game", "welcome to how money works",
"that is the playbook", "billion dollar", "million dollar", "thousand dollar",
"mind-blowing", "isn't that crazy", "here's the thing", "at the end of the day",
"isn't it interesting", "you need to hear this", "nobody tells you this"

━━━ WORKED EXAMPLES — study word count, rhythm, the expansion stage, and the kicker ━━━

EXAMPLE A — 72 words:
Fact: Nike paid $35 for the swoosh logo in 1971. The designer received no royalties for 10 years.
Script: $35. That bought the most recognized logo on earth. Nobody knew who would wear it yet. Carolyn Davidson was a graphic design student when Phil Knight handed her that check in 1971. She sketched the swoosh in one afternoon. Less than a dinner for two. For a decade she watched it appear on every shoe, every jersey, every billboard — and received nothing more. You assumed iconic brands were built on big budgets. The logo became valuable because of the brand, not the price. Want one shocking business secret every day? Hit follow. $35. Now worth billions.

EXAMPLE B — 68 words:
Fact: Only 8% of all money in the world exists as physical cash. The rest is digital.
Script: 8%. That is all the physical money on earth. The rest exists only as numbers in computers. Every dollar bill, every banknote, every coin — combined — is a rounding error on the global balance sheet. Central banks create money by typing numbers into a screen. No printing required. Your entire savings account is a promise another institution made. You assumed money was real. It is mostly agreement. Want one shocking business secret every day? Hit follow. 8%. That is it.

EXAMPLE C — 75 words:
Fact: Red Bull owns zero factories. Every can is manufactured by Rauch in Austria.
Script: Zero factories. One of the most recognized drink brands on earth owns none. A company called Rauch in Austria manufactures every single can Red Bull sells globally. Red Bull employs roughly 15,000 people and almost none of them make the product. The entire business is marketing, distribution, and licensing. They spend nothing on plants and everything on presence in every extreme sports event on the planet. You assumed big brands controlled their supply chains. Owning the image beats owning the equipment. Want one shocking business secret every day? Hit follow. Zero factories. Infinite brand.

Return ONLY the script as one flowing paragraph. No labels. No stage numbers. No word count annotation. No explanation.{feedback_block}"""


FEEDBACK_TEMPLATE = """

CRITICAL — PREVIOUS ATTEMPT FAILED. The fact-checker found these specific errors:
{issues}

Fix ONLY the inaccurate numbers, names, or years from the raw fact.
Keep the full stage structure intact — do not restructure the script.
Stage 5 must still start with exactly "You assumed".
Stage 7 must still be exactly "Want one shocking business secret every day? Hit follow."
Do not change any sentence that was already correct.
Recount your words after fixing — the script must still be 65–85 words total."""


VERIFY_PROMPT = """You are a fact-checker for a YouTube Shorts video pipeline.

Your only job is to verify that numbers, names, years, and statistics in the script exactly match the original fact.
Do NOT judge writing quality, sentence structure, tone, or psychological techniques.
Do NOT flag the CTA sentence — it is intentionally fixed wording.
Do NOT flag the kicker — it is intentionally a restatement, not a new fact.

ORIGINAL FACT:
{fact}

GENERATED SCRIPT:
{script}

If every number, name, and year in the script matches the original fact exactly, return this JSON and nothing else:
{{"accurate": true, "issues": ""}}

If any number, name, or year in the script does NOT match the original fact exactly, return this JSON and nothing else:
{{"accurate": false, "issues": "Be specific: state the wrong value and the correct value from the original fact"}}

Return ONLY the JSON object. No markdown. No explanation. No preamble."""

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

    # ----------------------------------------------------------
        # ----------------------------------------------------------
        # ----------------------------------------------------------
    # Auto-inject the mandatory CTA if DeepSeek dropped it
    cta_line = "Want one shocking business secret every day? Hit follow."
    if "want one shocking business secret every day" not in script.lower():
        sentences = re.split(r'(?<=[.!?])\s+', script)
        if len(sentences) >= 8:
            script = " ".join(sentences[:7] + [cta_line] + sentences[7:])
        else:
            script = script.rstrip('.') + ". " + cta_line
        logger.info("  parse_response: auto‑injected CTA")
    # ----------------------------------------------------------
    # ----------------------------------------------------------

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

def validate_script(script: str, min_words: int = 30, max_words: int = 85) -> Tuple[bool, str]:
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
    # if "want one shocking business secret every day" not in script.lower():
       # return False, "CTA missing"
    if "you assumed" not in script.lower():
        return False, "accusation line missing — sentence 5 must start with 'You assumed'"
    return True, ""

def trim_to_limit(script: str, max_words: int = 85) -> str:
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
            max_tokens=600,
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
            max_tokens=600,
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
