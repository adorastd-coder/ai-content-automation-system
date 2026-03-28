#!/usr/bin/env python3
"""
scraper.py — Multi-Agent Viral Facts Generator for Adora Studios (Channel 2)
=============================================================================

Pipeline: [scraper] → script → videng → meta → uploader

ARCHITECTURE:
  Agent 1 — Gemini 2.5 Flash Lite + Search Grounding
              Searches the web for trending viral business facts
              Returns facts + source URLs + viral scores
              No hardcoded queries — Gemini decides what's trending

  Agent 2 — URL Verifier (requests)
              Fetches source URL, checks key terms exist in page
              Fast, free, no API cost

  Agent 3 — Groq Verifier (llama-3.3-70b-versatile)
              Only called when URL check is suspicious
              YES/NO verdict on whether fact matches source

  Fallback — Groq Generator (llama-3.3-70b-versatile)
              If Gemini fails for any reason, generates facts from
              training data (old behaviour, kept for reliability)

FILTERS (in order):
  1. viral_score >= 8 (Gemini assigns, we enforce)
  2. URL verification (fetch + keyword match)
  3. Groq verification (only on suspicious facts)
  4. Niche distribution enforcement (40/30/20/10)
  5. Similarity dedup (SequenceMatcher >= 0.70)
  6. DB conflict check (ON CONFLICT DO NOTHING)

DB COLUMNS ADDED (run db.py or migrate manually):
  ALTER TABLE topics ADD COLUMN IF NOT EXISTS source_url TEXT;
  ALTER TABLE topics ADD COLUMN IF NOT EXISTS viral_score INTEGER;

Config: env/config.ini → [db] [groq] [google]
GitHub Secrets: DATABASE_URL, OPENAI_API_KEY, GEMINI_API_KEY
"""

import os
import re
import json
import time
import logging
import configparser
import urllib.request
import urllib.parse
from collections import defaultdict, Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import psycopg2
import psycopg2.extras
from openai import OpenAI

# ─────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────
BASE_DIR     = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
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

DB_URL         = _get("DATABASE_URL",    "db",     "database_url")
GROQ_KEY       = _get("OPENAI_API_KEY",  "groq",   "api_key")
GROQ_BASE_URL  = _get("OPENAI_BASE_URL", "groq",   "base_url") or "https://api.groq.com/openai/v1"
GROQ_MODEL     = _get("OPENAI_MODEL",    "groq",   "model")    or "llama-3.3-70b-versatile"
GEMINI_API_KEY = _get("GEMINI_API_KEY",  "google", "gemini_api_key")

if not DB_URL:
    raise RuntimeError("DATABASE_URL not set.")
if not GROQ_KEY:
    raise RuntimeError("OPENAI_API_KEY (Groq) not set.")

try:
    TARGET_FACTS = int(os.getenv("TARGET_FACTS", _cfg("scraper", "target_facts", "15")))
except Exception:
    TARGET_FACTS = 15

BATCH_SIZE      = int(os.getenv("SCRAPER_BATCH", _cfg("scraper", "batch_size", "15")))
VIRAL_THRESHOLD = 8   # minimum viral_score to pass filter
VERIFY_WORKERS  = 5   # concurrent URL verification threads

# ─────────────────────────────────────────────
# Groq client (fallback + verifier)
# ─────────────────────────────────────────────
groq_client = OpenAI(api_key=GROQ_KEY, base_url=GROQ_BASE_URL)

# ─────────────────────────────────────────────
# Gemini client setup
# ─────────────────────────────────────────────
GEMINI_AVAILABLE = False
gemini_client    = None

if GEMINI_API_KEY:
    try:
        from google import genai as google_genai
        from google.genai.types import Tool, GenerateContentConfig, GoogleSearch
        gemini_client    = google_genai.Client(api_key=GEMINI_API_KEY)
        GEMINI_AVAILABLE = True
        logger.info("Gemini client initialized (search grounding enabled)")
    except ImportError:
        logger.warning("google-genai not installed — pip install google-genai")
    except Exception as e:
        logger.warning(f"Gemini init failed: {e}")
else:
    logger.warning("GEMINI_API_KEY not set — will use Groq fallback only")

# ═══════════════════════════════════════════════════════════
# AGENT 1 — GEMINI SEARCH GROUNDING
# ═══════════════════════════════════════════════════════════

GEMINI_PROMPT = """You are a viral content researcher for a YouTube Shorts channel called Adora Studios (Business & Money Facts).

Search the internet RIGHT NOW and find {batch_size} business facts that are currently spreading on social media, Reddit, and YouTube.

WHAT MAKES A FACT GO VIRAL (score each 1-10, only return 8+):
  1. Makes you say "wait, WHAT?" out loud
  2. Involves a brand or CEO everyone recognizes
  3. Has a specific number, dollar amount, or year — not vague
  4. Completely flips what you assumed about that company
  5. You would immediately tell a friend
  6. Has a shocking mistake, accident, or secret behind it
  7. David vs Goliath — small thing became massive

PERFECT EXAMPLES of viral facts (study these):
  - "Nike paid a student $35 for the swoosh logo in 1971. She got no royalties for 10 years."
  - "Red Bull sells 12 billion cans a year but owns zero factories — it outsources everything."
  - "IKEA's founder was on a sanctions list and couldn't enter the USA for 20 years."
  - "Duolingo's dead owl mascot caused a 40%% spike in app downloads."
  - "Rolls-Royce makes more money from airplane engines than luxury cars."
  - "Apple's first logo featured Isaac Newton under a tree — Jobs changed it in 1977."

BAD FACTS (never return these):
  - Generic psychology ("people buy more when music plays")
  - Vague claims ("companies spend a lot on marketing")
  - No brand name, no number, no year

MIX for {batch_size} facts:
  - 12 facts: shocking brand secrets / company decisions nobody talks about
  - 6 facts:  founder origin stories (how famous companies really started)
  - 4 facts:  counterintuitive marketing facts (specific, not generic)
  - 3 facts:  money/consumer behavior (must have real brand + number)

For each fact assign:
  - mood: hype / dark / neutral / uplifting
  - niche: business / marketing / founder / consumer
  - viral_score: 1-10 (only return 8 or above)
  - source_url: real URL where this fact is verified

Return ONLY valid JSON, no markdown, no explanation:
{{
  "facts": [
    {{
      "fact": "one punchy sentence with real brand, real number, real year",
      "key_phrase": "1-3 words capturing the hook",
      "mood": "hype",
      "niche": "business",
      "viral_score": 9,
      "source_url": "https://..."
    }}
  ]
}}"""


def _extract_sources_from_grounding(response) -> List[str]:
    """Pull source URLs from Gemini grounding metadata."""
    urls = []
    try:
        metadata = response.candidates[0].grounding_metadata
        if not metadata:
            return urls
        for chunk in metadata.grounding_chunks:
            if hasattr(chunk, "web") and chunk.web:
                uri = getattr(chunk.web, "uri", "") or getattr(chunk.web, "url", "")
                if uri:
                    urls.append(uri)
    except Exception as e:
        logger.debug(f"Grounding metadata extraction: {e}")
    return urls


def generate_with_gemini(batch_size: int = 25) -> Optional[List[Dict]]:
    """
    Agent 1: Gemini 2.5 Flash Lite + Search Grounding.
    Returns list of fact dicts with source_url and viral_score.
    """
    if not GEMINI_AVAILABLE or not gemini_client:
        return None

    from google.genai.types import Tool, GenerateContentConfig, GoogleSearch

    prompt = GEMINI_PROMPT.format(batch_size=batch_size)

    for attempt in range(3):
        try:
            logger.info(f"  [Gemini] attempt {attempt+1} — searching web for viral facts...")
            response = gemini_client.models.generate_content(
                model="gemini-2.5-flash-lite",
                contents=prompt,
                config=GenerateContentConfig(
                    tools=[Tool(google_search=GoogleSearch())],
                    temperature=0.7,
                ),
            )

            raw = response.text or ""
            logger.debug(f"  [Gemini] raw (first 500): {raw[:500]}")

            facts = _parse_facts(raw)
            if not facts:
                logger.warning(f"  [Gemini] attempt {attempt+1}: could not parse facts")
                time.sleep(3)
                continue

            # Attach any grounding URLs to facts missing source_url
            grounding_urls = _extract_sources_from_grounding(response)
            for i, f in enumerate(facts):
                if not f.get("source_url") and i < len(grounding_urls):
                    f["source_url"] = grounding_urls[i]

            logger.info(f"  [Gemini] got {len(facts)} facts, "
                        f"{len(grounding_urls)} grounding URLs")
            return facts

        except Exception as e:
            logger.warning(f"  [Gemini] attempt {attempt+1} failed: {e}")
            time.sleep(5 * (attempt + 1))

    return None


# ═══════════════════════════════════════════════════════════
# AGENT 2 — URL VERIFICATION
# ═══════════════════════════════════════════════════════════

def _valid_url(url: str) -> bool:
    """Check URL is well-formed."""
    try:
        r = urllib.parse.urlparse(url)
        return all([r.scheme in ("http", "https"), r.netloc])
    except Exception:
        return False


def verify_url(fact: str, source_url: str) -> bool:
    """
    Fetch source URL and check if key terms from fact appear in page.
    Returns True if at least 2 of the first 5 fact words appear in the page.
    """
    if not source_url or not _valid_url(source_url):
        return False

    try:
        req = urllib.request.Request(
            source_url,
            headers={"User-Agent": "Mozilla/5.0 AdoraStudios/1.0"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            if r.status != 200:
                return False
            page = r.read(50_000).decode("utf-8", errors="ignore").lower()

        # Extract meaningful keywords (skip stopwords)
        STOPWORDS = {"a","an","the","in","on","at","of","for","to","and","or",
                     "is","was","it","its","by","with","that","this","has","had"}
        keywords = [
            w.strip("$.,!?%#'\"").lower()
            for w in fact.split()[:8]
            if w.strip("$.,!?%#'\"").lower() not in STOPWORDS
            and len(w.strip("$.,!?%#'\"")) > 2
        ]

        if not keywords:
            return False

        matches = sum(1 for k in keywords if k in page)
        result  = matches >= 2
        logger.debug(f"  URL verify: {matches}/{len(keywords)} keywords matched → {result}")
        return result

    except Exception as e:
        logger.debug(f"  URL verify failed ({source_url[:60]}): {e}")
        return False


def verify_urls_parallel(facts: List[Dict]) -> List[Dict]:
    """Verify all facts concurrently. Adds verified=True/False to each."""
    def _check(f: Dict) -> Dict:
        url = f.get("source_url", "")
        f["_url_verified"] = verify_url(f.get("fact", ""), url)
        return f

    with ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as ex:
        futures = {ex.submit(_check, f): f for f in facts}
        results = []
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as e:
                logger.warning(f"  URL verify thread error: {e}")
                results.append(futures[fut])
    return results


# ═══════════════════════════════════════════════════════════
# AGENT 3 — GROQ VERIFIER (only on suspicious facts)
# ═══════════════════════════════════════════════════════════

_VERIFY_PROMPT = """You are a fact-checker. Answer YES or NO only.

FACT: {fact}
SOURCE URL: {url}

Does this fact appear to be credible and supported by real sources?
Answer only YES or NO."""


def groq_verify(fact: str, source_url: str) -> bool:
    """Ask Groq to verify a fact. Returns True if YES."""
    try:
        resp = groq_client.chat.completions.create(
            model=GROQ_MODEL,
            messages=[{"role": "user", "content": _VERIFY_PROMPT.format(
                fact=fact[:200], url=source_url[:200]
            )}],
            max_tokens=10,
            temperature=0.0,
        )
        answer = (resp.choices[0].message.content or "").strip().upper()
        return answer.startswith("YES")
    except Exception as e:
        logger.warning(f"  Groq verify failed: {e}")
        return True  # Default to accepting on API error


# ═══════════════════════════════════════════════════════════
# FALLBACK — GROQ GENERATOR
# ═══════════════════════════════════════════════════════════

GROQ_PROMPT = """/no_think

Generate {batch_size} business facts for a YouTube Shorts channel called "Adora Studios" (Business & Money Facts).

Mix:
- 12 facts: shocking brand secrets / company decisions nobody talks about
- 6 facts:  founder origin stories (how famous companies really started)
- 4 facts:  counterintuitive marketing facts (specific brand + number only)
- 3 facts:  money/consumer behavior (must have real brand + number)

PERFECT examples (study these — specific brand + shocking number + twist):
- "Nike paid a student $35 for the swoosh logo in 1971. She got no royalties for 10 years."
- "Red Bull sells 12 billion cans a year but owns zero factories."
- "McDonald's makes more money from real estate than from selling burgers."
- "IKEA's founder was on a US sanctions list and banned from entering America for 20 years."
- "Rolls-Royce makes more revenue from airplane engines than luxury cars."
- "Duolingo made their owl mascot intentionally annoying — downloads rose 40%%."
- "Apple's first logo had Isaac Newton under a tree — Jobs scrapped it in 1977."

BAD facts (never generate):
- Vague psychology: "people buy more when they hear music"
- No brand name: "companies spend a lot on branding"
- Generic: "customer experience is important for retention"

mood values: hype, dark, neutral, uplifting
niche values: business, marketing, founder, consumer

OUTPUT: Return ONLY a JSON object. No explanation. No markdown.
Start with {{ and end with }}

{{
  "facts": [
    {{
      "fact": "one punchy sentence with real brand, real number, real year",
      "key_phrase": "1-3 words capturing the hook",
      "mood": "hype",
      "niche": "business",
      "viral_score": 8,
      "source_url": ""
    }}
  ]
}}"""


def generate_with_groq(batch_size: int = 25) -> Optional[List[Dict]]:
    """Fallback: Groq generates facts from training data."""
    backoff = 2
    for attempt in range(1, 5):
        logger.info(f"  [Groq fallback] attempt {attempt}")
        try:
            resp = groq_client.chat.completions.create(
                model=GROQ_MODEL,
                messages=[{"role": "user", "content": GROQ_PROMPT.format(
                    batch_size=batch_size
                )}],
                max_tokens=2000,
                temperature=0.85,
            )
            raw   = (resp.choices[0].message.content or "").strip()
            facts = _parse_facts(raw)
            if facts:
                logger.info(f"  [Groq fallback] got {len(facts)} facts")
                return facts
            logger.warning(f"  [Groq fallback] attempt {attempt}: parse failed")
        except Exception as e:
            logger.warning(f"  [Groq fallback] attempt {attempt} error: {e}")
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)
    return None


# ═══════════════════════════════════════════════════════════
# MAIN GENERATION ORCHESTRATOR
# ═══════════════════════════════════════════════════════════

def generate_facts(batch_size: int = 25) -> Optional[List[Dict]]:
    """
    Try Gemini first, fall back to Groq.
    Returns raw fact list before filtering.
    """
    facts = None

    if GEMINI_AVAILABLE:
        facts = generate_with_gemini(batch_size)
        if facts:
            logger.info(f"  ✅ Gemini generated {len(facts)} facts")
        else:
            logger.warning("  Gemini returned nothing — using Groq fallback")

    if not facts:
        facts = generate_with_groq(batch_size)
        if facts:
            logger.info(f"  ✅ Groq fallback generated {len(facts)} facts")

    return facts


# ═══════════════════════════════════════════════════════════
# FILTERING PIPELINE
# ═══════════════════════════════════════════════════════════

def filter_viral_score(facts: List[Dict], threshold: int = VIRAL_THRESHOLD) -> List[Dict]:
    """Keep only facts with viral_score >= threshold."""
    before = len(facts)
    result = [f for f in facts if int(f.get("viral_score") or 0) >= threshold]
    logger.info(f"  Viral filter: {before} → {len(result)} (score >= {threshold})")
    return result


def filter_verified(facts: List[Dict]) -> List[Dict]:
    """
    Run URL verification in parallel.
    If URL check fails, run Groq verification.
    Keep fact if either passes.
    """
    if not facts:
        return facts

    logger.info(f"  Verifying {len(facts)} facts...")
    facts = verify_urls_parallel(facts)

    verified = []
    for f in facts:
        url_ok = f.pop("_url_verified", False)

        if url_ok:
            verified.append(f)
            continue

        # URL check failed — try Groq verifier as second opinion
        url = f.get("source_url", "")
        if url and groq_verify(f.get("fact", ""), url):
            logger.debug(f"  Groq verified: {f['fact'][:60]}")
            verified.append(f)
        else:
            logger.info(f"  Rejected: {f.get('fact','')[:60]}")

    logger.info(f"  Verification: {len(facts)} → {len(verified)} passed")
    return verified


def enforce_distribution(facts: List[Dict]) -> List[Dict]:
    """
    Enforce niche distribution: 40% business, 30% marketing, 20% founder, 10% consumer.
    For batch of 25: business=10, marketing=8, founder=5, consumer=2.
    """
    buckets: Dict[str, List] = defaultdict(list)
    for f in facts:
        buckets[f.get("niche", "business")].append(f)

    result = []
    result += buckets["business"][:10]
    result += buckets["marketing"][:8]
    result += buckets["founder"][:5]
    result += buckets["consumer"][:2]

    # Fill remaining slots with whatever's left
    used = set(id(f) for f in result)
    for f in facts:
        if id(f) not in used and len(result) < BATCH_SIZE:
            result.append(f)
            used.add(id(f))

    counts = Counter(f.get("niche", "business") for f in result)
    logger.info(f"  Distribution: {dict(counts)}")
    return result


def filter_fresh(facts: List[Dict]) -> List[Dict]:
    """Keep facts referencing year >= 2010 or no year (timeless facts still valid)."""
    result = []
    for f in facts:
        years = re.findall(r'\b(19[0-9]{2}|20[0-2][0-9])\b', f.get("fact", ""))
        if not years:
            result.append(f)  # no year = timeless fact, keep it
        elif max(int(y) for y in years) >= 2010:
            result.append(f)
        else:
            logger.debug(f"  Stale year filtered: {f['fact'][:60]}")
    logger.info(f"  Freshness filter: {len(facts)} → {len(result)}")
    return result


# ═══════════════════════════════════════════════════════════
# JSON PARSING
# ═══════════════════════════════════════════════════════════

def _parse_safe(text: str) -> Optional[Any]:
    if not text:
        return None

    # Strip think blocks
    text = re.sub(r'<think>[\s\S]*?</think>', '', text).strip()

    # Strip markdown fences
    text = re.sub(r'^```[a-zA-Z]*\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'```\s*$', '', text, flags=re.MULTILINE).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    start = text.find('{')
    end   = text.rfind('}')
    if start != -1 and end != -1 and end > start:
        try:
            return json.loads(text[start:end+1])
        except Exception:
            pass

    m = re.search(r'"facts"\s*:\s*(\[[\s\S]*?\])', text)
    if m:
        try:
            return {"facts": json.loads(m.group(1))}
        except Exception:
            pass

    logger.warning(f"Parser failed. Raw (first 400):\n{text[:400]}")
    return None


def _parse_facts(raw: str) -> Optional[List[Dict]]:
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
        if not fact or len(fact) < 20:
            continue

        mood  = (item.get("mood") or "neutral").strip().lower()
        niche = (item.get("niche") or "business").strip().lower()
        if mood  not in ("hype", "dark", "neutral", "uplifting"): mood  = "neutral"
        if niche not in ("business", "marketing", "founder", "consumer"): niche = "business"

        try:
            score = int(item.get("viral_score") or 0)
        except Exception:
            score = 0

        clean.append({
            "fact":        fact,
            "key_phrase":  (item.get("key_phrase") or "").strip(),
            "mood":        mood,
            "niche":       niche,
            "viral_score": score,
            "source_url":  (item.get("source_url") or "").strip(),
        })

    return clean if clean else None


# ═══════════════════════════════════════════════════════════
# DEDUPLICATION
# ═══════════════════════════════════════════════════════════

def _similar(a: str, b: str, threshold: float = 0.70) -> bool:
    a, b = a.lower(), b.lower()
    if SequenceMatcher(None, a, b).ratio() >= threshold:
        return True
    if len(a) > 20 and a in b:
        return True
    if len(b) > 20 and b in a:
        return True
    return False


def dedupe(facts: List[Dict], limit: int) -> List[Dict]:
    kept = []
    for f in facts:
        if not any(_similar(f["fact"], k["fact"]) for k in kept):
            kept.append(f)
        if len(kept) >= limit:
            break
    logger.info(f"  Dedup: {len(facts)} → {len(kept)}")
    return kept


# ═══════════════════════════════════════════════════════════
# DB
# ═══════════════════════════════════════════════════════════

def connect_db():
    conn = psycopg2.connect(DB_URL)
    conn.autocommit = True
    return conn


def ensure_columns(conn) -> None:
    """Add source_url and viral_score columns if they don't exist."""
    migrations = [
        "ALTER TABLE topics ADD COLUMN IF NOT EXISTS source_url TEXT",
        "ALTER TABLE topics ADD COLUMN IF NOT EXISTS viral_score INTEGER",
    ]
    for sql in migrations:
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
            logger.info(f"  Migration: {sql[:60]}")
        except Exception as e:
            logger.debug(f"  Migration skip: {e}")


def count_active(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT COUNT(*) FROM topics
            WHERE status IN ('new', 'scripted', 'video', 'meta')
        """)
        return int(cur.fetchone()[0])


def insert_facts_batch(conn, facts: List[Dict]) -> int:
    inserted = 0
    with conn.cursor() as cur:
        for f in facts:
            fact       = (f.get("fact") or "").strip()
            key_phrase = (f.get("key_phrase") or "").strip()
            mood       = (f.get("mood") or "neutral").strip().lower()
            niche      = (f.get("niche") or "business").strip().lower()
            viral_score = int(f.get("viral_score") or 0)
            source_url  = (f.get("source_url") or "").strip() or None

            if not fact:
                continue
            if mood  not in ("hype", "dark", "neutral", "uplifting"): mood  = "neutral"
            if niche not in ("business", "marketing", "founder", "consumer"): niche = "business"

            try:
                cur.execute("""
                    INSERT INTO topics (fact, mood, key_phrase, niche,
                                       viral_score, source_url, status)
                    VALUES (%s, %s, %s, %s, %s, %s, 'new')
                    ON CONFLICT (fact) DO NOTHING
                    RETURNING id;
                """, (fact, mood, key_phrase or None, niche,
                      viral_score or None, source_url))
                if cur.fetchone():
                    inserted += 1
            except Exception as e:
                logger.warning(f"  Insert failed: {fact[:60]} — {e}")

    logger.info(f"  Inserted {inserted} new facts into DB")
    return inserted


def log_error_db(conn, topic_id: Optional[int], message: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s, %s, %s)",
                (topic_id, "scraper.py", message[:2000])
            )
    except Exception as e:
        fallback = LOG_DIR / "errors.log"
        with open(fallback, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.utcnow().isoformat()} {message} | db_err={e}\n")


# ═══════════════════════════════════════════════════════════
# CACHE
# ═══════════════════════════════════════════════════════════

def save_cache(facts: List[Dict]) -> None:
    ts   = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = CACHE_DIR / f"facts_{ts}.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(facts, f, ensure_ascii=False, indent=2)
    with open(CACHE_DIR / "latest.json", "w", encoding="utf-8") as f:
        json.dump(facts, f, ensure_ascii=False, indent=2)
    logger.info(f"  Cached {len(facts)} facts → {path.name}")


# ═══════════════════════════════════════════════════════════
# MAIN
# ═══════════════════════════════════════════════════════════

def main():
    logger.info("=" * 60)
    logger.info("Adora Studios — scraper.py (multi-agent)")
    logger.info(f"  Gemini   : {'ON (search grounding)' if GEMINI_AVAILABLE else 'OFF (no key)'}")
    logger.info(f"  Groq     : ON (fallback + verifier)")
    logger.info(f"  Model    : {GROQ_MODEL}")
    logger.info(f"  Target   : {TARGET_FACTS} facts in queue")
    logger.info(f"  Batch    : {BATCH_SIZE} per run")
    logger.info(f"  Viral ≥  : {VIRAL_THRESHOLD}")
    logger.info("=" * 60)

    try:
        conn = connect_db()
        ensure_columns(conn)
    except Exception as e:
        logger.error(f"DB connection failed: {e}")
        return

    try:
        active = count_active(conn)
        logger.info(f"Active topics in pipeline: {active}")
        if active >= TARGET_FACTS:
            logger.info(f"Queue full ({active} >= {TARGET_FACTS}) — skipping.")
            return

        # ── Step 1: Generate ──
        raw_facts = generate_facts(BATCH_SIZE)
        if not raw_facts:
            log_error_db(conn, None, "All generators failed — no facts produced")
            logger.error("All generators failed.")
            return

        logger.info(f"Raw facts: {len(raw_facts)}")

        # ── Step 2: Viral score filter ──
        facts = filter_viral_score(raw_facts, VIRAL_THRESHOLD)

        # If Groq fallback was used, scores are 0 — skip viral filter
        if not facts:
            logger.info("  No facts passed viral filter — using all raw facts")
            facts = raw_facts

        # ── Step 3: Freshness filter ──
        facts = filter_fresh(facts)

        # ── Step 4: URL + Groq verification ──
        # Only verify facts that have a source URL
        with_url    = [f for f in facts if f.get("source_url")]
        without_url = [f for f in facts if not f.get("source_url")]

        if with_url:
            verified = filter_verified(with_url)
        else:
            verified = []

        # Facts without URL skip verification but get kept
        facts = verified + without_url
        logger.info(f"  After verification: {len(facts)} facts")

        # ── Step 5: Niche distribution ──
        facts = enforce_distribution(facts)

        # ── Step 6: Dedup ──
        facts = dedupe(facts, BATCH_SIZE)

        # ── Step 7: Cache + Insert ──
        save_cache(facts)
        inserted = insert_facts_batch(conn, facts)

        # ── Summary ──
        moods  = Counter(f.get("mood",  "neutral") for f in facts)
        niches = Counter(f.get("niche", "business") for f in facts)
        scores = [f.get("viral_score") or 0 for f in facts]
        avg_score = sum(scores) / len(scores) if scores else 0

        logger.info("=" * 60)
        logger.info(f"  Generated : {len(raw_facts)}")
        logger.info(f"  After filters: {len(facts)}")
        logger.info(f"  Inserted  : {inserted}")
        logger.info(f"  Avg viral score: {avg_score:.1f}")
        logger.info(f"  Moods  : {dict(moods)}")
        logger.info(f"  Niches : {dict(niches)}")
        logger.info(f"  Gemini : {'used' if GEMINI_AVAILABLE else 'fallback used'}")
        logger.info("=" * 60)

    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    
    main()
