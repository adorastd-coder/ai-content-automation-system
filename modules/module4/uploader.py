# -*- coding: utf-8 -*-
"""
uploader.py — YouTube uploader for Adora Studios (Channel 2)
======================================================================
Pipeline: scraper → script → videng → meta → [uploader]

Uploads each topic's video to YouTube only (no TikTok).

Retry policy: NONE. If upload fails → status='failed'. Done.
New facts are cheap to make. Broken uploads are not retried.

GitHub Secrets needed:
  DATABASE_URL
  YOUTUBE_CLIENT_SECRET_B64  (base64-encoded client_secret.json)
  YOUTUBE_TOKEN_PICKLE_B64   (base64-encoded token.pickle, pre-generated locally)

Config: env/config.ini → [db] [youtube] [uploader]
"""

from __future__ import annotations

import os
import json
import base64
import logging
import datetime as dt
import time
import re
import pickle
import random
import configparser
import subprocess
from pathlib import Path
from typing import Optional
import hashlib

import psycopg2
import psycopg2.extras
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request

# ─────────────────────────────────────────────
# Paths
# ─────────────────────────────────────────────
BASE_DIR    = Path(__file__).resolve().parent
META_DIR    = BASE_DIR / "meta"
FINAL_DIR   = BASE_DIR / "final_videos"
LOG_DIR     = BASE_DIR / "logs"
CONFIG_PATH = BASE_DIR.parent.parent / "env" / "config.ini"
LOG_DIR.mkdir(parents=True, exist_ok=True)

# ─────────────────────────────────────────────
# Logging
# ─────────────────────────────────────────────
logger = logging.getLogger("uploader")
if not logger.handlers:
    _fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    _sh  = logging.StreamHandler()
    _sh.setFormatter(_fmt)
    _fh  = logging.FileHandler(LOG_DIR / "uploader.log", encoding="utf-8")
    _fh.setFormatter(_fmt)
    logger.addHandler(_sh)
    logger.addHandler(_fh)
logger.setLevel(logging.INFO)

# ─────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────
cfg = configparser.ConfigParser()
if CONFIG_PATH.exists():
    try:
        cfg.read(CONFIG_PATH)
    except Exception:
        pass

def _cfg(section: str, option: str, fallback: str = "") -> str:
    try:
        return cfg.get(section, option, fallback=fallback).strip()
    except Exception:
        return fallback

def _get(env_key: str, section: str, option: str, fallback: str = "") -> str:
    return os.getenv(env_key, "").strip() or _cfg(section, option, fallback)

DATABASE_URL   = _get("DATABASE_URL",           "db",       "database_url")
CATEGORY_ID    = _get("YOUTUBE_CATEGORY_ID",    "youtube",  "category_id") or "22"
DAILY_LIMIT    = int(_get("DAILY_UPLOAD_LIMIT", "uploader", "daily_upload_limit", "3"))
DRY_RUN        = bool(int(os.getenv("DRY_RUN", "0")))
UPLOAD_YOUTUBE = bool(int(_get("UPLOAD_YOUTUBE", "uploader", "upload_youtube", "1")))

_YT_SECRET_B64     = os.getenv("YOUTUBE_CLIENT_SECRET_B64", "").strip()
_YT_TOKEN_B64      = os.getenv("YOUTUBE_TOKEN_PICKLE_B64",  "").strip()
CLIENT_SECRET_FILE = Path(_get("YOUTUBE_CLIENT_SECRET", "youtube", "client_secret_file",
                               str(BASE_DIR / "config" / "client_secret.json")))
TOKEN_PICKLE       = Path(_get("YOUTUBE_TOKEN_PICKLE",   "youtube", "token_pickle",
                               str(BASE_DIR / "config" / "token.pickle")))

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set")

# ─────────────────────────────────────────────
# Decode base64 credentials (GitHub Actions)
# ─────────────────────────────────────────────
def _decode_b64_to_file(b64_str: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(base64.b64decode(b64_str))

if _YT_SECRET_B64 and not CLIENT_SECRET_FILE.exists():
    _decode_b64_to_file(_YT_SECRET_B64, CLIENT_SECRET_FILE)
    logger.info("Decoded YOUTUBE_CLIENT_SECRET_B64 → %s", CLIENT_SECRET_FILE)

if _YT_TOKEN_B64 and not TOKEN_PICKLE.exists():
    _decode_b64_to_file(_YT_TOKEN_B64, TOKEN_PICKLE)
    logger.info("Decoded YOUTUBE_TOKEN_PICKLE_B64 → %s", TOKEN_PICKLE)

# ─────────────────────────────────────────────
# Scheduling — 3 daily windows (PKT = UTC+5)
# ─────────────────────────────────────────────
DAILY_WINDOWS = [
    (6,  9),   # morning  06:00–08:59 PKT
    (12, 15),  # noon     12:00–14:59 PKT
    (20, 23),  # night    20:00–22:59 PKT
]

def pick_schedule_time(slot_index: int) -> dt.datetime:
    PKT     = dt.timezone(dt.timedelta(hours=5))
    now_pkt = dt.datetime.now(PKT)

    start_h, end_h = DAILY_WINDOWS[slot_index % len(DAILY_WINDOWS)]
    rand_h  = random.randint(start_h, end_h - 1)
    rand_m  = random.randint(0, 59)

    slot_pkt = now_pkt.replace(hour=rand_h, minute=rand_m, second=0, microsecond=0)

    if slot_pkt <= now_pkt + dt.timedelta(minutes=15):
        slot_pkt += dt.timedelta(days=1)

    return slot_pkt.astimezone(dt.timezone.utc)

# ─────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────
def compute_file_hash(path: Path) -> str:
    sha256 = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256.update(chunk)
    return sha256.hexdigest()

def ensure_shorts_tag(title: str) -> str:
    if "#shorts" not in title.lower():
        candidate = title + " #Shorts"
        return candidate[:100] if len(candidate) <= 100 else title
    return title

def sanitize_title(raw: str, fallback: str) -> str:
    t = re.sub(r"\s+", " ", (raw or fallback or "Untitled Short").strip())[:95]
    return ensure_shorts_tag(t)

def sanitize_description(desc: str) -> str:
    return (desc or "Follow Adora Studios for one business fact every day.\n#Shorts").strip()[:4800]

def sanitize_tags(raw_tags: list) -> list[str]:
    out, total = [], 0
    for t in (raw_tags or []):
        tag = str(t).strip()[:30]
        if not tag:
            continue
        cost = len(tag) + 1
        if total + cost > 490:
            break
        out.append(tag)
        total += cost
    if "shorts" not in [x.lower() for x in out]:
        out.insert(0, "shorts")
    return out

def classify_http_error(err: HttpError) -> str:
    try:
        data    = json.loads(err.content.decode("utf-8"))
        reasons = [e.get("reason", "") for e in (data.get("error", {}).get("errors") or [])]
        return ",".join(r for r in reasons if r) or "unknown"
    except Exception:
        return "unknown"

# ─────────────────────────────────────────────
# DB
# ─────────────────────────────────────────────
def connect_db() -> psycopg2.extensions.connection:
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    return conn

def already_uploaded_by_hash(conn, file_hash: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM uploads WHERE file_hash=%s AND upload_ok=TRUE LIMIT 1",
            (file_hash,)
        )
        return cur.fetchone() is not None

def already_uploaded_platform(conn, topic_id: int, platform: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM uploads WHERE topic_id=%s AND platform=%s AND upload_ok=TRUE",
            (topic_id, platform)
        )
        return cur.fetchone() is not None

def record_upload(conn, topic_id: int, file_path: str, video_id: str,
                  platform: str, scheduled_at: Optional[dt.datetime],
                  file_hash: Optional[str] = None) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO uploads
                    (topic_id, file_path, video_id, platform,
                     scheduled_at, is_short, upload_ok, file_hash)
                VALUES (%s, %s, %s, %s, %s, TRUE, TRUE, %s)
            """, (topic_id, file_path, video_id, platform, scheduled_at, file_hash))
    except Exception as e:
        logger.warning("record_upload failed: %s", e)

def mark_topic_uploaded(conn, topic_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE topics SET status='uploaded', updated_at=NOW() WHERE id=%s",
            (topic_id,)
        )

def mark_topic_failed(conn, topic_id: int, reason: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE topics SET status='failed', fail_reason=%s, updated_at=NOW() WHERE id=%s",
            (reason[:500], topic_id)
        )

def log_error_db(conn, topic_id: Optional[int], msg: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s,%s,%s)",
                (topic_id, "uploader.py", msg[:2000])
            )
    except Exception:
        pass

def fetch_meta_topics(conn, limit: int) -> list[dict]:
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""
            SELECT t.id, t.title, t.description, t.tags, t.hashtags,
                   t.video_path, t.mood, t.fact
              FROM topics t
             WHERE t.status = 'meta'
               AND t.video_path IS NOT NULL
               AND t.title IS NOT NULL
             ORDER BY t.created_at ASC
             LIMIT %s
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]

# ─────────────────────────────────────────────
# Video resolution
# ─────────────────────────────────────────────
VIDENG_FINAL_DIR = BASE_DIR.parent / "module3" / "final_videos"

def resolve_video(topic_id: int, video_path_db: str) -> Optional[Path]:
    filename = f"{topic_id}.mp4"

    if video_path_db:
        p = Path(video_path_db)
        if p.exists():
            return p

    p2 = FINAL_DIR / filename
    if p2.exists():
        return p2

    p3 = VIDENG_FINAL_DIR / filename
    if p3.exists():
        return p3

    repo_root = BASE_DIR.parent.parent
    for candidate in repo_root.rglob(f"final_videos/{filename}"):
        if candidate.exists():
            logger.info("  resolve_video: found via rglob at %s", candidate)
            return candidate

    return None

# ─────────────────────────────────────────────
# YouTube
# ─────────────────────────────────────────────
def youtube_service():
    creds = None
    if TOKEN_PICKLE.exists():
        with open(TOKEN_PICKLE, "rb") as fh:
            creds = pickle.load(fh)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            logger.info("Refreshing YouTube token...")
            creds.refresh(Request())
        else:
            if not CLIENT_SECRET_FILE.exists():
                raise RuntimeError(
                    f"client_secret.json not found at {CLIENT_SECRET_FILE}\n"
                    "Download from Google Cloud Console → YouTube Data API v3 → Credentials\n"
                    "Or set YOUTUBE_CLIENT_SECRET_B64 env var with base64-encoded file."
                )
            logger.info("Opening browser for YouTube OAuth (first-time setup)...")
            flow  = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_FILE), SCOPES)
            creds = flow.run_local_server(port=0)

        TOKEN_PICKLE.parent.mkdir(parents=True, exist_ok=True)
        with open(TOKEN_PICKLE, "wb") as fh:
            pickle.dump(creds, fh)
        logger.info("Token saved → %s", TOKEN_PICKLE)

    return build("youtube", "v3", credentials=creds)


def upload_youtube(youtube, file_path: Path, title: str, description: str,
                   tags: list[str], scheduled_at: dt.datetime) -> str:
    body = {
        "snippet": {
            "title":       title,
            "description": description,
            "tags":        tags,
            "categoryId":  CATEGORY_ID,
        },
        "status": {
            "privacyStatus":           "private",
            "publishAt":               scheduled_at.strftime("%Y-%m-%dT%H:%M:%S") + "Z",
            "selfDeclaredMadeForKids": False,
        },
    }

    media = MediaFileUpload(str(file_path), mimetype="video/mp4",
                            chunksize=4 * 1024 * 1024, resumable=True)

    resp = youtube.videos().insert(
        part="snippet,status", body=body, media_body=media
    ).execute()

    vid = resp.get("id", "")
    if not vid:
        raise RuntimeError(f"Empty video ID returned: {resp}")
    return vid

# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────
def main() -> None:
    PKT = dt.timezone(dt.timedelta(hours=5))

    logger.info("=" * 60)
    logger.info("Adora Studios — uploader.py (YouTube only, no retries)")
    logger.info("  YouTube : %s", "ON" if UPLOAD_YOUTUBE else "OFF")
    logger.info("  Limit   : %d/day", DAILY_LIMIT)
    logger.info("  Dry run : %s", DRY_RUN)
    logger.info("  Windows : morning %02d-%02dh | noon %02d-%02dh | night %02d-%02dh (PKT)",
                *DAILY_WINDOWS[0], *DAILY_WINDOWS[1], *DAILY_WINDOWS[2])
    logger.info("=" * 60)

    try:
        conn = connect_db()
    except Exception as e:
        logger.error("DB connection failed: %s", e)
        return

    rows = fetch_meta_topics(conn, DAILY_LIMIT)
    if not rows:
        logger.info("No meta-ready topics. Run meta.py first.")
        conn.close()
        return

    logger.info("Found %d topics to upload", len(rows))

    youtube = None
    if UPLOAD_YOUTUBE and not DRY_RUN:
        try:
            youtube = youtube_service()
            logger.info("YouTube OAuth OK")
        except Exception as e:
            logger.error("YouTube auth failed: %s", e)
            conn.close()
            return

    uploaded = 0
    schedule_times = [pick_schedule_time(i) for i in range(len(rows))]
    logger.info("Scheduled publish times (PKT):")
    for i, t in enumerate(schedule_times):
        logger.info("  Video %d → %s", i + 1, t.astimezone(PKT).strftime("%Y-%m-%d %H:%M"))

    for i, row in enumerate(rows):
        tid           = int(row["id"])
        title_raw     = (row.get("title")       or "").strip()
        description   = sanitize_description(row.get("description") or "")
        tags_raw      = row.get("tags")    or []
        video_path_db = (row.get("video_path") or "").strip()

        if isinstance(tags_raw, str):
            try:    tags_raw = json.loads(tags_raw)
            except: tags_raw = []

        tags         = sanitize_tags(tags_raw)
        title        = sanitize_title(title_raw, f"Business Fact #{tid}")
        scheduled_at = schedule_times[i]

        logger.info("─" * 50)
        logger.info("  id=%d | %s", tid, title[:70])

        # ── Resolve video file ──
        video_path = resolve_video(tid, video_path_db)
        if not video_path:
            logger.warning(
                "  id=%d — video file missing. Resetting to 'scripted' for regeneration.", tid
            )
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE topics
                       SET status      = 'scripted',
                           fail_reason = 'video file missing — will regenerate',
                           retry_count = 0,
                           updated_at  = NOW()
                     WHERE id = %s
                """, (tid,))
            continue

        # ── Hash dedup — already uploaded? ──
        file_hash = compute_file_hash(video_path)
        if already_uploaded_by_hash(conn, file_hash):
            logger.info("  id=%d — hash match, already uploaded. Marking done.", tid)
            mark_topic_uploaded(conn, tid)
            continue

        if already_uploaded_platform(conn, tid, "yt"):
            logger.info("  id=%d — already on YouTube. Marking done.", tid)
            mark_topic_uploaded(conn, tid)
            continue

        # ── DRY RUN ──
        if DRY_RUN:
            logger.info("  [DRY RUN] Would upload: %s → %s PKT",
                        video_path.name,
                        scheduled_at.astimezone(PKT).strftime("%Y-%m-%d %H:%M"))
            mark_topic_uploaded(conn, tid)
            uploaded += 1
            continue

        # ── Upload ──
        if UPLOAD_YOUTUBE and youtube:
            try:
                yt_id = upload_youtube(
                    youtube, video_path, title, description, tags, scheduled_at
                )
                record_upload(
                    conn, tid, str(video_path), yt_id, "yt",
                    scheduled_at, file_hash=file_hash
                )
                mark_topic_uploaded(conn, tid)
                logger.info(
                    "  ✅ Uploaded → publish %s PKT | yt_id=%s",
                    scheduled_at.astimezone(PKT).strftime("%Y-%m-%d %H:%M"), yt_id
                )
                uploaded += 1

            except HttpError as he:
                reason = classify_http_error(he)
                logger.error("  ❌ YouTube HttpError: %s", reason)
                log_error_db(conn, tid, f"YouTube upload failed: {reason}")
                mark_topic_failed(conn, tid, f"YouTube HttpError: {reason}")

                if "dailyLimitExceeded" in reason or "uploadLimitExceeded" in reason:
                    logger.error("YouTube quota hit — stopping run.")
                    break

            except Exception as e:
                logger.error("  ❌ YouTube error: %s", e)
                log_error_db(conn, tid, f"YouTube error: {e}")
                mark_topic_failed(conn, tid, f"YouTube error: {e}")

        if i < len(rows) - 1:
            time.sleep(random.uniform(3, 7))

    logger.info("=" * 60)
    logger.info("Done. %d video(s) uploaded.", uploaded)
    if DRY_RUN:
        logger.info("(DRY RUN — nothing actually uploaded)")

    try:
        conn.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()  
