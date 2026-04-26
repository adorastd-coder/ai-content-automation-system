#!/usr/bin/env python3
"""
scraper.py — Multi-Agent Viral Facts Generator for Adora Studios (Channel 2)
=============================================================================

Pipeline: [scraper] → script → videng → meta → uploader

ARCHITECTURE:
  Agent 1 — Gemini 2.0 Flash + Search Grounding
              Searches the web for trending viral business facts
              No hardcoded queries — Gemini decides what's trending now
              Returns facts + source URLs + viral scores

  Agent 2 — URL Verifier (urllib, parallel)
              Fetches source URL, checks key terms exist in page
              Fast, free, no API cost
              Facts with no URL skip this step and are kept

  Agent 3 — DeepSeek Fallback Generator (deepseek-chat)
              Only runs if Gemini fails entirely
              Generates facts from training data
              Same OpenAI-compatible SDK, DeepSeek's own API endpoint

FILTERS (in order):
  1. viral_score >= 8  (Gemini assigns, we enforce; skipped on DeepSeek fallback)
  2. URL verification  (fetch + keyword match; missing URL = keep)
  3. Niche distribution enforcement (40/30/20/10)
  4. Similarity dedup  (SequenceMatcher >= 0.70)
  5. DB conflict check (ON CONFLICT DO NOTHING)

DB MIGRATIONS (run once or let ensure_columns handle it):
  ALTER TABLE topics ADD COLUMN IF NOT EXISTS source_url TEXT;
  ALTER TABLE topics ADD COLUMN IF NOT EXISTS viral_score INTEGER;

Config: env/config.ini → [db] [deepseek] [google]
GitHub Secrets: DATABASE_URL, DEEPSEEK_API_KEY, GEMINI_API_KEY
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

DB_URL           = _get("DATABASE_URL",    "db",       "database_url")
DEEPSEEK_API_KEY = _get("DEEPSEEK_API_KEY","deepseek", "api_key")
DEEPSEEK_MODEL   = _get("VIDENG_MODEL",    "deepseek", "model") or "deepseek-chat"
GEMINI_API_KEY   = _get("GEMINI_API_KEY",  "google",   "gemini_api_key")

if not DB_URL:
    raise RuntimeError("DATABASE_URL not set.")
if not DEEPSEEK_API_KEY:
    raise RuntimeError("DEEPSEEK_API_KEY not set.")

try:
    TARGET_FACTS = int(os.getenv("TARGET_FACTS", _cfg("scraper", "target_facts", "15")))
except Exception:
    TARGET_FACTS = 15

BATCH_SIZE      = int(os.getenv("SCRAPER_BATCH", _cfg("scraper", "batch_size", "15")))
VIRAL_THRESHOLD = 8
VERIFY_WORKERS  = 5

# ─────────────────────────────────────────────
# DeepSeek client (fallback generator)
# ─────────────────────────────────────────────
deepseek_client = OpenAI(api_key=DEEPSEEK_API_KEY, base_url="https://api.deepseek.com")

# ─────────────────────────────────────────────
# Gemini client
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
    logger.warning("GEMINI_API_KEY not set — DeepSeek fallback only")


# ═══════════════════════════════════════════════════════════
# AGENT 1 — GEMINI SEARCH GROUNDING
# ═══════════════════════════════════════════════════════════

GEMINI_PROMPT = """You are a viral content researcher for Adora Studios — a YouTube Shorts channel about Business & Money facts.

Search the internet RIGHT NOW and find {batch_size} business facts to use as YouTube Shorts.

HOW THIS CHANNEL ACTUALLY GETS VIEWS:
Videos are discovered primarily through YouTube and Google search — not the Shorts feed.
This means the title must be the fact itself, stated plainly. The full surprise must be in the title.
A viewer searching "how much money is physical" or "did nike pay $35 for the swoosh" must find this video.
Optimize every fact for: (1) people actively searching for it, and (2) immediate jaw-drop on reading the title.

SCORE EVERY CANDIDATE FACT ON THESE THREE CRITERIA (all three must score 7 or above to qualify):

1. GASP FACTOR (1–10): How surprising is this to the average person who has never heard it?
   10 = "I'm texting this to someone right now"
   7  = "Wait, seriously?"
   Below 7 = rejected

2. SEARCH DEMAND (1–10): Is this something people actually type into Google or YouTube?
   Ask yourself: would someone search "only 8% of money is physical" or "nike logo cost $35"?
   10 = extremely searchable, specific, has a well-known brand or concept people wonder about
   7  = plausibly searchable
   Below 7 = rejected

3. SELF-CONTAINED TITLE (1–10): Can the entire "wow" be understood from the title alone?
   The title must be a plain factual statement — not a tease, not a question, not clickbait.
   GOOD: "Only 8% of Money in the World is Physical"
   GOOD: "Nike Paid $35 for the Most Famous Logo on Earth"
   BAD:  "You Won't Believe What Nike Paid for Their Logo"
   BAD:  "The Shocking Truth About Money Nobody Tells You"
   Below 7 = rejected

TWO TYPES OF WINNING FACTS:

TYPE A — BRAND FACT: Famous brand + one shocking number + counterintuitive outcome.
All three elements required. Brand must be globally recognized.
Examples that work:
  "Nike paid a design student $35 for the swoosh logo in 1971 and gave no royalties for 10 years."
  "Red Bull sells 12 billion cans a year and owns zero factories."
  "IKEA's founder was on a US sanctions list and banned from America for 20 years."
  "Rolls-Royce makes more revenue from airplane engines than from luxury cars."
  "Amazon's 1-Click patent generated royalties from Apple for 17 consecutive years."
  "McDonald's makes more money from real estate than from selling food."

TYPE B — SYSTEM FACT: A counterintuitive truth about how money, economics, or business actually works.
No brand required. Must shatter a common assumption about reality.
Must be expressible in one plain sentence a 12-year-old understands instantly.
Examples that work:
  "Only 8% of all money in the world exists as physical cash."
  "The US government loses 3 cents on every penny it mints."
  "Lego produces more tires per year than any car manufacturer on earth."

HARD RULES — violating any of these means the fact is rejected:

CONTENT:
- Every fact must score 7+ on all three criteria above
- TYPE A: must include brand name + specific number + specific year or outcome
- TYPE B: must flip a common assumption — vague observations are rejected
- Facts must be verifiable — no invented or unverifiable statistics

WHAT TO REJECT:
- Any percentage stat with no named brand: "89% of shoppers research online" = REJECTED
- Any fact where the brand is not globally recognized
- Vague outcomes: "companies spend a lot on branding" = REJECTED
- Controversial or demonetizable content: drugs in products, sexual history, illegal acts
- Over-saturated facts: Domino's pizza apology, KFC vault, Coca-Cola formula, Blockbuster Netflix offer
- Any brand already used elsewhere in THIS batch (one brand per batch maximum)

BATCH MIX for {batch_size} facts:
  ~30%: TYPE A — shocking brand decisions or company secrets → niche: business
  ~25%: TYPE A — counterintuitive marketing facts with specific brand + number → niche: marketing
  ~25%: TYPE A — founder origin stories, how famous companies really started → niche: founder
  ~20%: TYPE B — how money or economic systems actually work → niche: consumer

These are targets, not hard caps. Prioritize quality over hitting exact percentages.
If you find 5 exceptional TYPE B facts and only 2 TYPE A founder facts, include them.

For each fact assign:
  mood: hype / dark / neutral / uplifting
  niche: business / marketing / founder / consumer
  viral_score: your average of the three scores above (gasp + search + self-contained / 3)
  source_url: a real URL where this fact is verified (empty string if unsure)

Return ONLY valid JSON, no markdown, no explanation:
{{
  "facts": [
    {{
      "fact": "one plain declarative sentence. specific. shocking. under 30 words. the full surprise is in the sentence itself.",
      "key_phrase": "1-3 words capturing the hook",
      "mood": "hype",
      "niche": "business",
      "viral_score": 9,
      "source_url": "https://..."
    }}
  ]
}}"""


def _extract_grounding_urls(response) -> List[str]:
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


def generate_with_gemini(batch_size: int) -> Optional[List[Dict]]:
    """Agent 1: Gemini 2.0 Flash + Search Grounding."""
    if not GEMINI_AVAILABLE or not gemini_client:
        return None

    from google.genai.types import Tool, GenerateContentConfig, GoogleSearch

    prompt = GEMINI_PROMPT.format(batch_size=batch_size)

    for attempt in range(3):
        try:
            logger.info(f"  [Gemini] attempt {attempt+1} — searching web...")
            response = gemini_client.models.generate_content(
                model="gemini-2.0-flash",
                contents=prompt,
                config=GenerateContentConfig(
                    tools=[Tool(google_search=GoogleSearch())],
                    temperature=0.7,
                ),
            )

            raw   = response.text or ""
            facts = _parse_facts(raw)
            if not facts:
                logger.warning(f"  [Gemini] attempt {attempt+1}: parse failed")
                time.sleep(3)
                continue

            # Fill missing source_url from grounding metadata
            grounding_urls = _extract_grounding_urls(response)
            for i, f in enumerate(facts):
                if not f.get("source_url") and i < len(grounding_urls):
                    f["source_url"] = grounding_urls[i]

            logger.info(f"  [Gemini] {len(facts)} facts, {len(grounding_urls)} grounding URLs")
            return facts

        except Exception as e:
            logger.warning(f"  [Gemini] attempt {attempt+1} failed: {e}")
            time.sleep(5 * (attempt + 1))

    return None


# ═══════════════════════════════════════════════════════════
# AGENT 2 — URL VERIFICATION (parallel)
# ═══════════════════════════════════════════════════════════

def _valid_url(url: str) -> bool:
    try:
        r = urllib.parse.urlparse(url)
        return all([r.scheme in ("http", "https"), r.netloc])
    except Exception:
        return False


def verify_url(fact: str, source_url: str) -> bool:
    """
    Fetch source URL and check if key terms from the fact appear in the page.
    Returns True if at least 2 keywords match.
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
        return matches >= 2

    except Exception as e:
        logger.debug(f"  URL verify failed ({source_url[:60]}): {e}")
        return False


def verify_urls_parallel(facts: List[Dict]) -> List[Dict]:
    """Run URL verification concurrently. Adds _url_verified to each fact."""
    def _check(f: Dict) -> Dict:
        f["_url_verified"] = verify_url(f.get("fact", ""), f.get("source_url", ""))
        return f

    with ThreadPoolExecutor(max_workers=VERIFY_WORKERS) as ex:
        futures  = {ex.submit(_check, f): f for f in facts}
        results  = []
        for fut in as_completed(futures):
            try:
                results.append(fut.result())
            except Exception as e:
                logger.warning(f"  URL verify thread error: {e}")
                results.append(futures[fut])
    return results


# ═══════════════════════════════════════════════════════════
# AGENT 3 — DEEPSEEK FALLBACK GENERATOR
# ═══════════════════════════════════════════════════════════

DEEPSEEK_PROMPT = """Generate {batch_size} business facts for a YouTube Shorts channel called "Adora Studios" (Business & Money Facts).

Mix:
- 40%%: shocking brand secrets / company decisions nobody talks about  (niche: business)
- 30%%: counterintuitive marketing facts — specific brand + number     (niche: marketing)
- 20%%: founder origin stories — how famous companies really started   (niche: founder)
- 10%%: money/consumer behavior — must have real brand + number        (niche: consumer)

PERFECT examples (specific brand + shocking number + twist):
- "Nike paid a student $35 for the swoosh logo in 1971. She got no royalties for 10 years."
- "Red Bull sells 12 billion cans a year but owns zero factories."
- "McDonald's makes more money from real estate than from selling burgers."
- "IKEA's founder was on a US sanctions list and banned from America for 20 years."
- "Rolls-Royce makes more revenue from airplane engines than luxury cars."
- "Duolingo made their owl mascot intentionally annoying — downloads rose 40%%."
- "Apple's first logo had Isaac Newton under a tree — Jobs scrapped it in 1977."
- "Coca-Cola's secret formula has been locked in a vault since 1919."
- "Amazon was almost called Cadabra until a lawyer misheard it as Cadaver."
- "The word free increases click-through rates by 25%%."

BAD facts — never generate:
- Vague psychology: "people buy more when they hear music"
- No brand name: "companies spend a lot on branding"
- Generic: "customer experience is important for retention"

mood values: hype, dark, neutral, uplifting
niche values: business, marketing, founder, consumer

Return ONLY valid JSON. Start with {{ end with }}:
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


def generate_with_deepseek(batch_size: int) -> Optional[List[Dict]]:
    """Agent 3 fallback: DeepSeek generates facts from training data."""
    backoff = 2
    for attempt in range(1, 5):
        logger.info(f"  [DeepSeek fallback] attempt {attempt}")
        try:
            resp = deepseek_client.chat.completions.create(
                model=DEEPSEEK_MODEL,
                messages=[{"role": "user", "content": DEEPSEEK_PROMPT.format(
                    batch_size=batch_size
                )}],
                max_tokens=2500,
                temperature=0.85,
            )
            raw   = (resp.choices[0].message.content or "").strip()
            facts = _parse_facts(raw)
            if facts:
                logger.info(f"  [DeepSeek fallback] got {len(facts)} facts")
                return facts
            logger.warning(f"  [DeepSeek fallback] attempt {attempt}: parse failed")
        except Exception as e:
            logger.warning(f"  [DeepSeek fallback] attempt {attempt} error: {e}")
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)
    return None


# ═══════════════════════════════════════════════════════════
# ORCHESTRATOR
# ═══════════════════════════════════════════════════════════

def generate_facts(batch_size: int) -> Optional[List[Dict]]:
    """Try Gemini first, fall back to DeepSeek."""
    if GEMINI_AVAILABLE:
        facts = generate_with_gemini(batch_size)
        if facts:
            logger.info(f"✅ Gemini produced {len(facts)} facts")
            return facts
        logger.warning("Gemini failed — falling back to DeepSeek")

    facts = generate_with_deepseek(batch_size)
    if facts:
        logger.info(f"✅ DeepSeek fallback produced {len(facts)} facts")
    return facts


# ═══════════════════════════════════════════════════════════
# FILTERING
# ═══════════════════════════════════════════════════════════

def filter_viral_score(facts: List[Dict], threshold: int) -> List[Dict]:
    before = len(facts)
    result = [f for f in facts if int(f.get("viral_score") or 0) >= threshold]
    logger.info(f"  Viral filter: {before} → {len(result)} (score >= {threshold})")
    return result


def filter_verified(facts: List[Dict]) -> List[Dict]:
    """
    URL verification (parallel).
    - Has URL + passes check → keep
    - Has URL + fails check  → reject
    - No URL at all          → keep (DeepSeek fallback facts have no URL)
    """
    with_url    = [f for f in facts if f.get("source_url")]
    without_url = [f for f in facts if not f.get("source_url")]

    if with_url:
        with_url = verify_urls_parallel(with_url)
        verified = []
        for f in with_url:
            ok = f.pop("_url_verified", False)
            if ok:
                verified.append(f)
            else:
                logger.info(f"  URL rejected: {f.get('fact','')[:65]}")
    else:
        verified = []

    result = verified + without_url
    logger.info(f"  Verification: {len(facts)} → {len(result)} kept "
                f"({len(verified)} url-ok, {len(without_url)} no-url)")
    return result


def enforce_distribution(facts: List[Dict], batch_size: int) -> List[Dict]:
    """Enforce 40/30/20/10 niche distribution."""
    buckets: Dict[str, List] = defaultdict(list)
    for f in facts:
        buckets[f.get("niche", "business")].append(f)

    cap = {
        "business":  max(1, int(batch_size * 0.40)),
        "marketing": max(1, int(batch_size * 0.30)),
        "founder":   max(1, int(batch_size * 0.20)),
        "consumer":  max(1, int(batch_size * 0.10)),
    }

    result = []
    used   = set()
    for niche, limit in cap.items():
        for f in buckets[niche][:limit]:
            result.append(f)
            used.add(id(f))

    # Fill remaining slots with leftovers
    for f in facts:
        if id(f) not in used and len(result) < batch_size:
            result.append(f)
            used.add(id(f))

    counts = Counter(f.get("niche", "business") for f in result)
    logger.info(f"  Distribution: {dict(counts)}")
    return result


# ═══════════════════════════════════════════════════════════
# JSON PARSING
# ═══════════════════════════════════════════════════════════

def _parse_safe(text: str) -> Optional[Any]:
    if not text:
        return None

    text = re.sub(r'<think>[\s\S]*?</think>', '', text).strip()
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

        mood  = (item.get("mood")  or "neutral").strip().lower()
        niche = (item.get("niche") or "business").strip().lower()
        if mood  not in ("hype", "dark", "neutral", "uplifting"): mood  = "neutral"
        if niche not in ("business", "marketing", "founder", "consumer"): niche = "business"

        try:
            score = int(item.get("viral_score") or 0)
        except Exception:
            score = 0

        clean.append({
            "fact":        fact,
            "key_phrase":  (item.get("key_phrase")  or "").strip(),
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
    for sql in [
        "ALTER TABLE topics ADD COLUMN IF NOT EXISTS source_url TEXT",
        "ALTER TABLE topics ADD COLUMN IF NOT EXISTS viral_score INTEGER",
    ]:
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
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
            fact        = (f.get("fact")       or "").strip()
            key_phrase  = (f.get("key_phrase") or "").strip()
            mood        = (f.get("mood")       or "neutral").strip().lower()
            niche       = (f.get("niche")      or "business").strip().lower()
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
    logger.info(f"  Gemini   : {'ON (search grounding)' if GEMINI_AVAILABLE else 'OFF'}")
    logger.info(f"  Fallback : DeepSeek ({DEEPSEEK_MODEL})")
    logger.info(f"  Target   : {TARGET_FACTS} facts in queue")
    logger.info(f"  Batch    : {BATCH_SIZE} per run")
    logger.info(f"  Viral >= : {VIRAL_THRESHOLD}")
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

        # ── Step 2: Viral score filter (only when Gemini ran — DeepSeek scores are 0) ──
        has_scores = any(int(f.get("viral_score") or 0) > 0 for f in raw_facts)
        if has_scores:
            facts = filter_viral_score(raw_facts, VIRAL_THRESHOLD)
            if not facts:
                logger.info("  No facts passed viral filter — using all raw")
                facts = raw_facts
        else:
            facts = raw_facts
            logger.info("  Viral filter skipped (DeepSeek fallback, no scores)")

        # ── Step 3: URL verification ──
        facts = filter_verified(facts)

        # ── Step 4: Niche distribution ──
        facts = enforce_distribution(facts, BATCH_SIZE)

        # ── Step 5: Dedup ──
        facts = dedupe(facts, BATCH_SIZE)

        if not facts:
            log_error_db(conn, None, "Zero facts remaining after all filters")
            logger.error("Zero facts after filters.")
            return

        # ── Step 6: Cache + Insert ──
        save_cache(facts)
        inserted = insert_facts_batch(conn, facts)

        # ── Summary ──
        moods  = Counter(f.get("mood",  "neutral") for f in facts)
        niches = Counter(f.get("niche", "business") for f in facts)
        scores = [f.get("viral_score") or 0 for f in facts]
        avg    = sum(scores) / len(scores) if scores else 0

        logger.info("=" * 60)
        logger.info(f"  Raw        : {len(raw_facts)}")
        logger.info(f"  After filters: {len(facts)}")
        logger.info(f"  Inserted   : {inserted}")
        logger.info(f"  Avg viral  : {avg:.1f}")
        logger.info(f"  Moods      : {dict(moods)}")
        logger.info(f"  Niches     : {dict(niches)}")
        logger.info("=" * 60)

    finally:
        try:
            conn.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
