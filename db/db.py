#!/usr/bin/env python3
"""
db.py — Centralized Postgres schema + helpers for YTSYS Channel 2
===================================================================

Channel 2: Marketing Facts Shorts
Pipeline: scraper → script → videng → meta → uploader
Status flow: new → scripted → video → meta → uploaded

Config priority:
  1. Environment variables (GitHub Actions secrets)
  2. env/config.ini (local development)

Run once to initialize / migrate Supabase schema:
    python db.py

Fixes applied (vs original):
  1. Added emphasized_words + word_classes JSONB columns to topics
  2. Renamed uploads.slot → uploads.platform (values: 'yt', 'tt')
     Dropped the '7am'/'1pm'/'8pm' CHECK constraint
  3. Migration logic: ALTER TABLE statements upgrade existing tables
  4. record_upload / already_uploaded_platform use 'platform' correctly
  5. Added `import datetime as dt` (was missing → NameError)
  6. log_error falls back to stderr on DB failure (no silent discard)
  7. record_upload signature now uses 'platform' param (not 'slot')
"""

import os
import json
import logging
import datetime as dt
import configparser
from pathlib import Path
from typing import Optional, Dict, Any, List

import psycopg2
import psycopg2.extras

# ─────────────────────────────────────────────
# Config loader
# ─────────────────────────────────────────────
_HERE        = Path(__file__).resolve().parent
_PROJECT     = _HERE.parent
_CONFIG_PATH = _PROJECT / "env" / "config.ini"

cfg = configparser.ConfigParser()
if _CONFIG_PATH.exists():
    cfg.read(_CONFIG_PATH)

def _cfg(section: str, option: str, fallback: str = "") -> str:
    try:
        return cfg.get(section, option, fallback=fallback).strip()
    except Exception:
        return fallback

def _get(env_key: str, section: str, option: str, fallback: str = "") -> str:
    return os.getenv(env_key, "").strip() or _cfg(section, option, fallback)

# ─────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────
logger = logging.getLogger("db")
logger.setLevel(logging.INFO)
if not logger.handlers:
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s"))
    logger.addHandler(h)

# ─────────────────────────────────────────────
# Credentials
# ─────────────────────────────────────────────
DB_URL   = _get("DATABASE_URL",   "db",          "database_url")
GROQ_KEY = _get("OPENAI_API_KEY", "groq",        "api_key")
HF_KEY   = _get("HF_API_KEY",     "huggingface", "api_key")

if not DB_URL:
    raise RuntimeError(
        "DATABASE_URL not set.\n"
        "Local  : add database_url under [db] in env/config.ini\n"
        "GitHub : add DATABASE_URL to repository secrets"
    )

# ─────────────────────────────────────────────
# Connection
# ─────────────────────────────────────────────
def connect_db() -> psycopg2.extensions.connection:
    """Connect to Postgres (Supabase). Raises on failure."""
    try:
        conn = psycopg2.connect(DB_URL)
        conn.autocommit = True
        logger.info("Connected to PostgreSQL (Supabase).")
        return conn
    except Exception as e:
        logger.error(f"DB connection failed: {e}")
        raise

# ─────────────────────────────────────────────
# Schema — create + migrate
# ─────────────────────────────────────────────
def create_tables(conn: psycopg2.extensions.connection) -> None:
    """
    Create all Channel 2 tables and apply any missing migrations.
    Safe to run multiple times (fully idempotent).
    """
    try:
        with conn.cursor() as cur:

            # ── topics ──────────────────────────────────────────────────
            cur.execute("""
                CREATE TABLE IF NOT EXISTS topics (
                    id                SERIAL PRIMARY KEY,

                    -- Content
                    fact              TEXT UNIQUE NOT NULL
                                      CHECK (length(trim(fact)) > 0),
                    mood              TEXT NOT NULL DEFAULT 'neutral'
                                      CHECK (mood IN ('hype','dark','neutral','uplifting')),
                    key_phrase        TEXT,
                    niche             TEXT NOT NULL DEFAULT 'marketing',

                    -- Script (filled by script.py)
                    script_text       TEXT,
                    word_count        INT,
                    hook_word         TEXT,

                    -- Video word-class data (filled by videng.py)
                    emphasized_words  JSONB,
                    word_classes      JSONB,

                    -- Video (filled by videng.py)
                    video_path        TEXT,
                    color_scheme      TEXT,

                    -- Meta (filled by meta.py)
                    title             TEXT,
                    description       TEXT,
                    tags              JSONB,
                    hashtags          JSONB,

                    -- Pipeline state
                    status            TEXT NOT NULL DEFAULT 'new'
                                      CHECK (status IN (
                                          'new',
                                          'scripted',
                                          'video',
                                          'meta',
                                          'uploaded',
                                          'failed'
                                      )),
                    fail_reason       TEXT,
                    retry_count       INT NOT NULL DEFAULT 0,

                    -- Timestamps
                    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

            # Migration: add emphasized_words / word_classes if table already existed
            for col, coltype in [("emphasized_words", "JSONB"), ("word_classes", "JSONB")]:
                cur.execute("""
                    SELECT 1 FROM information_schema.columns
                     WHERE table_name = 'topics' AND column_name = %s;
                """, (col,))
                if not cur.fetchone():
                    cur.execute(f"ALTER TABLE topics ADD COLUMN {col} {coltype};")
                    logger.info(f"Migration: added topics.{col}")

            cur.execute("CREATE INDEX IF NOT EXISTS idx_topics_status     ON topics(status);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_topics_mood       ON topics(mood);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_topics_created_at ON topics(created_at DESC);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_topics_niche      ON topics(niche);")

            # Ensure 'failed' status is allowed
            cur.execute("""
                ALTER TABLE topics DROP CONSTRAINT IF EXISTS topics_status_check;
                ALTER TABLE topics ADD CONSTRAINT topics_status_check
                    CHECK (status IN ('new','scripted','video','meta','uploaded','failed'));
            """)

            # ── uploads ─────────────────────────────────────────────────
            # Uses 'platform' column (values: 'yt', 'tt') — NO time-slot CHECK constraint
            cur.execute("""
                CREATE TABLE IF NOT EXISTS uploads (
                    id           SERIAL PRIMARY KEY,

                    topic_id     INT REFERENCES topics(id) ON DELETE SET NULL,
                    video_id     TEXT,
                    file_path    TEXT NOT NULL,
                    platform     TEXT,          -- 'yt' | 'tt' | future platforms
                    scheduled_at TIMESTAMPTZ,
                    is_short     BOOLEAN NOT NULL DEFAULT TRUE,
                    upload_ok    BOOLEAN NOT NULL DEFAULT FALSE,

                    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

            # Migration: rename slot → platform on existing tables
            cur.execute("""
                SELECT 1 FROM information_schema.columns
                 WHERE table_name = 'uploads' AND column_name = 'slot';
            """)
            if cur.fetchone():
                # Drop the old CHECK constraint before renaming
                cur.execute("""
                    SELECT conname FROM pg_constraint
                     WHERE conrelid = 'uploads'::regclass
                       AND contype = 'c'
                       AND conname LIKE '%slot%';
                """)
                for (cname,) in cur.fetchall():
                    cur.execute(f"ALTER TABLE uploads DROP CONSTRAINT IF EXISTS {cname};")
                cur.execute("ALTER TABLE uploads RENAME COLUMN slot TO platform;")
                logger.info("Migration: renamed uploads.slot → uploads.platform")

            # Migration: add platform column if it doesn't exist yet
            cur.execute("""
                SELECT 1 FROM information_schema.columns
                 WHERE table_name = 'uploads' AND column_name = 'platform';
            """)
            if not cur.fetchone():
                cur.execute("ALTER TABLE uploads ADD COLUMN platform TEXT;")
                logger.info("Migration: added uploads.platform")

            cur.execute("CREATE INDEX IF NOT EXISTS idx_uploads_topic_id     ON uploads(topic_id);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_uploads_scheduled_at ON uploads(scheduled_at DESC);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_uploads_platform      ON uploads(platform);")
            cur.execute("ALTER TABLE uploads ADD COLUMN IF NOT EXISTS file_hash TEXT;")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_uploads_file_hash ON uploads(file_hash);")
            # ── errors ───────────────────────────────────────────────────
            cur.execute("""
                CREATE TABLE IF NOT EXISTS errors (
                    id         SERIAL PRIMARY KEY,
                    topic_id   INT REFERENCES topics(id) ON DELETE CASCADE,
                    module     TEXT NOT NULL,
                    message    TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
            """)

            cur.execute("CREATE INDEX IF NOT EXISTS idx_errors_topic_id   ON errors(topic_id);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_errors_module      ON errors(module);")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_errors_created_at  ON errors(created_at DESC);")

        logger.info("✅ All Channel 2 tables and indexes created/migrated.")

    except Exception as e:
        logger.error(f"Schema creation failed: {e}")
        raise

# ─────────────────────────────────────────────
# Topic Operations
# ─────────────────────────────────────────────
def insert_topic(
    conn: psycopg2.extensions.connection,
    fact: str,
    mood: str = "neutral",
    key_phrase: str = "",
    niche: str = "marketing",
) -> Optional[int]:
    """
    Insert a new marketing fact topic.
    Returns topic id. Returns existing id if fact already exists.
    Returns None on error.
    """
    fact = (fact or "").strip()
    if not fact:
        logger.error("Refusing to insert empty fact.")
        return None

    mood = mood if mood in ("hype", "dark", "neutral", "uplifting") else "neutral"

    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                INSERT INTO topics (fact, mood, key_phrase, niche, status)
                VALUES (%s, %s, %s, %s, 'new')
                ON CONFLICT (fact) DO NOTHING
                RETURNING id;
            """, (fact, mood, key_phrase.strip() or None, niche.strip() or "marketing"))
            row = cur.fetchone()
            if row:
                logger.info(f"Inserted new topic id={row['id']}: {fact[:60]}")
                return row["id"]
            cur.execute("SELECT id FROM topics WHERE fact = %s;", (fact,))
            row = cur.fetchone()
            return row["id"] if row else None
    except Exception as e:
        logger.error(f"insert_topic failed: {e}")
        return None


def update_status(
    conn: psycopg2.extensions.connection,
    topic_id: int,
    status: str,
    fail_reason: str = "",
) -> bool:
    """Advance topic to new status. Clears fail_reason on success."""
    valid = ("new", "scripted", "video", "meta", "uploaded")
    if status not in valid:
        logger.error(f"Invalid status: {status}")
        return False
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics
                   SET status      = %s,
                       fail_reason = %s,
                       updated_at  = NOW()
                 WHERE id = %s;
            """, (status, fail_reason.strip() or None, topic_id))
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"update_status failed: {e}")
        return False


def mark_failed(
    conn: psycopg2.extensions.connection,
    topic_id: int,
    reason: str,
) -> None:
    """Record failure reason and increment retry_count. Does not change status."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics
                   SET fail_reason  = %s,
                       retry_count  = retry_count + 1,
                       updated_at   = NOW()
                 WHERE id = %s;
            """, (reason[:500], topic_id))
    except Exception as e:
        logger.error(f"mark_failed failed: {e}")


def save_script(
    conn: psycopg2.extensions.connection,
    topic_id: int,
    script_text: str,
    hook_word: str = "",
    word_count: int = 0,
) -> bool:
    """Save generated RSVP script and advance to 'scripted'."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics
                   SET script_text = %s,
                       hook_word   = %s,
                       word_count  = %s,
                       status      = 'scripted',
                       fail_reason = NULL,
                       updated_at  = NOW()
                 WHERE id = %s;
            """, (
                script_text.strip(),
                hook_word.strip() or None,
                word_count or len(script_text.split()),
                topic_id,
            ))
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"save_script failed: {e}")
        return False


def save_video(
    conn: psycopg2.extensions.connection,
    topic_id: int,
    video_path: str,
    color_scheme: str = "",
    emphasized_words: Optional[list] = None,
    word_classes: Optional[dict] = None,
) -> bool:
    """Save video path + word-class data, advance to 'video'."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics
                   SET video_path       = %s,
                       color_scheme     = %s,
                       emphasized_words = %s,
                       word_classes     = %s,
                       status           = 'video',
                       fail_reason      = NULL,
                       updated_at       = NOW()
                 WHERE id = %s;
            """, (
                video_path.strip(),
                color_scheme.strip() or None,
                json.dumps(emphasized_words) if emphasized_words is not None else None,
                json.dumps(word_classes)     if word_classes     is not None else None,
                topic_id,
            ))
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"save_video failed: {e}")
        return False


def save_meta(
    conn: psycopg2.extensions.connection,
    topic_id: int,
    title: str,
    description: str,
    tags: list,
    hashtags: list,
) -> bool:
    """Save generated metadata and advance to 'meta'."""
    try:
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
                 WHERE id = %s;
            """, (
                title.strip()[:100],
                description.strip()[:4800],
                json.dumps(tags),
                json.dumps(hashtags),
                topic_id,
            ))
            return cur.rowcount > 0
    except Exception as e:
        logger.error(f"save_meta failed: {e}")
        return False


# ─────────────────────────────────────────────
# Fetch Helpers
# ─────────────────────────────────────────────
def fetch_by_status(
    conn: psycopg2.extensions.connection,
    status: str,
    limit: int = 10,
) -> List[Dict]:
    """Fetch topics at given status. Returns list of dicts."""
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT *
                  FROM topics
                 WHERE status = %s
                 ORDER BY created_at ASC
                 LIMIT %s;
            """, (status, limit))
            return [dict(r) for r in cur.fetchall()]
    except Exception as e:
        logger.error(f"fetch_by_status failed: {e}")
        return []


def count_by_status(
    conn: psycopg2.extensions.connection,
    status: str,
) -> int:
    """Fast count of topics at a given status."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM topics WHERE status = %s;",
                (status,)
            )
            return int(cur.fetchone()[0])
    except Exception as e:
        logger.error(f"count_by_status failed: {e}")
        return 0


# ─────────────────────────────────────────────
# Upload Operations
# ─────────────────────────────────────────────
def record_upload(conn, topic_id, file_path, video_id, platform,
                  scheduled_at, is_short=True, upload_ok=True, file_hash=None):
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO uploads
                    (topic_id, file_path, video_id, platform, scheduled_at,
                     is_short, upload_ok, file_hash)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                RETURNING id;
            """, (topic_id, file_path, video_id, platform, scheduled_at,
                  is_short, upload_ok, file_hash))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception as e:
        logger.error(f"record_upload failed: {e}")
        return None
    
def already_uploaded_by_hash(conn, file_hash: str) -> bool:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM uploads WHERE file_hash=%s AND upload_ok=TRUE;",
                (file_hash,)
            )
            return cur.fetchone() is not None
    except Exception as e:
        logger.error(f"already_uploaded_by_hash failed: {e}")
        return False


def already_uploaded(
    conn: psycopg2.extensions.connection,
    file_path: str,
) -> bool:
    """Check if this file_path was already successfully uploaded (any platform)."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM uploads WHERE file_path = %s AND upload_ok = TRUE;",
                (file_path,)
            )
            return cur.fetchone() is not None
    except Exception as e:
        logger.error(f"already_uploaded check failed: {e}")
        return False


def already_uploaded_platform(
    conn: psycopg2.extensions.connection,
    topic_id: int,
    platform: str,
) -> bool:
    """Check if a topic was already uploaded to a specific platform ('yt' or 'tt')."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM uploads WHERE topic_id = %s AND platform = %s AND upload_ok = TRUE;",
                (topic_id, platform),
            )
            return cur.fetchone() is not None
    except Exception as e:
        logger.error(f"already_uploaded_platform check failed: {e}")
        return False


def mark_topic_uploaded(
    conn: psycopg2.extensions.connection,
    topic_id: int,
) -> None:
    """Advance topic to 'uploaded' after all platform uploads are done."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics
                   SET status     = 'uploaded',
                       updated_at = NOW()
                 WHERE id = %s;
            """, (topic_id,))
    except Exception as e:
        logger.error(f"mark_topic_uploaded failed: {e}")


# ─────────────────────────────────────────────
# Error Logging
# ─────────────────────────────────────────────
def log_error(
    conn: psycopg2.extensions.connection,
    topic_id: Optional[int],
    module: str,
    message: str,
) -> None:
    """
    Log a pipeline error to the errors table.
    Falls back to stderr if the DB write itself fails — never silently discards.
    """
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO errors (topic_id, module, message)
                VALUES (%s, %s, %s);
            """, (topic_id, module[:50], message[:2000]))
    except Exception as e:
        # Fallback: at minimum write to stderr so the error is never lost
        import sys
        print(
            f"[log_error FALLBACK] topic={topic_id} module={module} "
            f"msg={message[:200]} | db_err={e}",
            file=sys.stderr,
        )


# ─────────────────────────────────────────────
# Stats
# ─────────────────────────────────────────────
def pipeline_stats(
    conn: psycopg2.extensions.connection,
) -> Dict[str, Any]:
    """
    Full pipeline stats for Admin PWA dashboard.
    Returns:
    {
      topics:  {new: N, scripted: N, video: N, meta: N, uploaded: N},
      errors:  {'scraper.py': N, 'videng.py': N, ...},
      uploads: {total: N, today: N}
    }
    """
    out: Dict[str, Any] = {"topics": {}, "errors": {}, "uploads": {}}
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:

            cur.execute("SELECT status, COUNT(*) FROM topics GROUP BY status;")
            for row in cur.fetchall():
                out["topics"][row["status"]] = int(row["count"])

            cur.execute("SELECT module, COUNT(*) FROM errors GROUP BY module;")
            for row in cur.fetchall():
                out["errors"][row["module"]] = int(row["count"])

            cur.execute("SELECT COUNT(*) FROM uploads WHERE upload_ok = TRUE;")
            out["uploads"]["total"] = int(cur.fetchone()[0])

            cur.execute("""
                SELECT COUNT(*) FROM uploads
                 WHERE upload_ok = TRUE
                   AND created_at >= NOW() - INTERVAL '24 hours';
            """)
            out["uploads"]["today"] = int(cur.fetchone()[0])

    except Exception as e:
        logger.error(f"pipeline_stats failed: {e}")
    return out


# ─────────────────────────────────────────────
# Main — run once to initialize / migrate
# ─────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 50)
    print("YTSYS Channel 2 — DB Setup / Migration")
    print("=" * 50)
    print(f"Config file : {_CONFIG_PATH}")
    print(f"Config found: {_CONFIG_PATH.exists()}")
    print(f"DB URL      : {DB_URL[:40]}...")
    print()
    conn = connect_db()
    print("Creating / migrating schema...")
    create_tables(conn)
    stats = pipeline_stats(conn)
    print(f"\nPipeline stats:")
    print(f"  Topics  : {stats['topics']}")
    print(f"  Errors  : {stats['errors']}")
    print(f"  Uploads : {stats['uploads']}")
    conn.close()
    print("\n✅ Channel 2 database ready.")
