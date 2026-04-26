#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
uploader.py — YouTube + TikTok uploader for Adora Studios (Channel 2)
======================================================================
Pipeline: scraper → script → videng → meta → [uploader]

Uploads each topic's video to:
  - YouTube  : via OAuth (google-api-python-client)
  - TikTok   : via session cookie (tiktok-uploader) — ships now
               via Content Posting API              — when approved

1 video per topic. No "parts" / "stories" — Channel 2 is single shorts.

GitHub Secrets needed:
  DATABASE_URL
  YOUTUBE_CLIENT_SECRET      (base64-encoded client_secret.json)
  YOUTUBE_TOKEN_PICKLE       (base64-encoded token.pickle, pre-generated locally)
  TIKTOK_SESSION_ID          (cookie value from tiktok.com, refresh monthly)

Config: env/config.ini → [db] [youtube] [tiktok] [uploader]
"""

from __future__ import annotations

import os
import sys
import json
import base64
import logging
import datetime as dt
import time
import re
import pickle
import random
import tempfile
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
BASE_DIR  = Path(__file__).resolve().parent
META_DIR  = BASE_DIR / "meta"
FINAL_DIR = BASE_DIR / "final_videos"
LOG_DIR   = BASE_DIR / "logs"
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

DATABASE_URL      = _get("DATABASE_URL",           "db",       "database_url")
TIKTOK_SESSION_ID = _get("TIKTOK_SESSION_ID",      "tiktok",   "session_id")
CATEGORY_ID       = _get("YOUTUBE_CATEGORY_ID",    "youtube",  "category_id") or "22"
DAILY_LIMIT       = int(_get("DAILY_UPLOAD_LIMIT", "uploader", "daily_upload_limit", "3"))
DRY_RUN           = bool(int(os.getenv("DRY_RUN", "0")))
UPLOAD_YOUTUBE    = bool(int(_get("UPLOAD_YOUTUBE", "uploader", "upload_youtube", "1")))
UPLOAD_TIKTOK     = bool(int(_get("UPLOAD_TIKTOK",  "uploader", "upload_tiktok",  "1")))
FFPROBE_BIN       = _get("FFPROBE_BIN", "ffmpeg", "ffprobe_bin") or "ffprobe"

# YouTube credentials — support both file path and base64 env var (GitHub Actions)
_YT_SECRET_B64  = os.getenv("YOUTUBE_CLIENT_SECRET_B64", "").strip()
_YT_TOKEN_B64   = os.getenv("YOUTUBE_TOKEN_PICKLE_B64",  "").strip()
CLIENT_SECRET_FILE = Path(_get("YOUTUBE_CLIENT_SECRET", "youtube", "client_secret_file",
                               str(BASE_DIR / "config" / "client_secret.json")))
TOKEN_PICKLE       = Path(_get("YOUTUBE_TOKEN_PICKLE",   "youtube", "token_pickle",
                               str(BASE_DIR / "config" / "token.pickle")))

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set")

# ─────────────────────────────────────────────
# Decode base64 credentials if running on GitHub Actions
# ─────────────────────────────────────────────
def _decode_b64_to_file(b64_str: str, dest: Path) -> None:
    """Decode a base64 env var to a temp file. Used for GitHub Actions secrets."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(base64.b64decode(b64_str))

if _YT_SECRET_B64 and not CLIENT_SECRET_FILE.exists():
    _decode_b64_to_file(_YT_SECRET_B64, CLIENT_SECRET_FILE)
    logger.info("Decoded YOUTUBE_CLIENT_SECRET_B64 → %s", CLIENT_SECRET_FILE)

if _YT_TOKEN_B64 and not TOKEN_PICKLE.exists():
    _decode_b64_to_file(_YT_TOKEN_B64, TOKEN_PICKLE)
    logger.info("Decoded YOUTUBE_TOKEN_PICKLE_B64 → %s", TOKEN_PICKLE)

# ─────────────────────────────────────────────
# Scheduling — 3 fixed daily windows (PKT = UTC+5)
# Videos are uploaded immediately but scheduled to publish
# at different times: morning / noon / night
# ─────────────────────────────────────────────
DAILY_WINDOWS = [
    (6,  9),   # morning  06:00–08:59 PKT
    (12, 15),  # noon     12:00–14:59 PKT
    (20, 23),  # night    20:00–22:59 PKT
]

def pick_schedule_time(slot_index: int) -> dt.datetime:
    """
    Assign video to a specific daily window by slot index.
    slot_index 0 = morning, 1 = noon, 2 = night.
    If that window has already passed today, schedules for tomorrow.
    Returns UTC datetime.
    """
    PKT     = dt.timezone(dt.timedelta(hours=5))
    now_pkt = dt.datetime.now(PKT)

    start_h, end_h = DAILY_WINDOWS[slot_index % len(DAILY_WINDOWS)]
    rand_h   = random.randint(start_h, end_h - 1)
    rand_m   = random.randint(0, 59)

    slot_pkt = now_pkt.replace(
        hour=rand_h, minute=rand_m, second=0, microsecond=0
    )

    # If window already passed (or less than 15 min away), push to tomorrow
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


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)

def ffprobe_duration(path: Path) -> float:
    try:
        out = subprocess.check_output(
            [FFPROBE_BIN, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            stderr=subprocess.STDOUT, timeout=30
        ).decode().strip()
        return float(out or 0.0)
    except Exception:
        return 0.0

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

def already_uploaded(conn, file_path: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM uploads WHERE file_path = %s AND upload_ok = TRUE", (file_path,))
        return cur.fetchone() is not None

def already_uploaded_by_hash(conn, file_hash: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM uploads WHERE file_hash = %s AND upload_ok = TRUE LIMIT 1", (file_hash,))
        return cur.fetchone() is not None


def record_upload(conn, topic_id: int, file_path: str, video_id: str,
                  platform: str, scheduled_at: Optional[dt.datetime],
                  file_hash: Optional[str] = None) -> None:
    """Record upload. Uses platform column to store platform (yt/tt)."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO uploads (topic_id, file_path, video_id, platform,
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

def log_error_db(conn, topic_id: Optional[int], msg: str) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO errors (topic_id, module, message) VALUES (%s, %s, %s)",
                (topic_id, "uploader.py", msg[:2000])
            )
    except Exception:
        pass

def fetch_meta_topics(conn, limit: int) -> list[dict]:
    """Fetch topics ready to upload (status=meta, video exists)."""
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""
            SELECT t.id, t.title, t.description, t.tags, t.hashtags,
                   t.video_path, t.mood, t.fact,t.retry_count
              FROM topics t
             WHERE t.status = 'meta'
               AND t.video_path IS NOT NULL
               AND t.title IS NOT NULL
             ORDER BY t.created_at ASC
             LIMIT %s
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]

def already_uploaded_platform(conn, topic_id: int, platform: str) -> bool:
    """Check if this topic was already uploaded to this specific platform."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM uploads WHERE topic_id=%s AND platform=%s AND upload_ok=TRUE",
            (topic_id, platform)
        )
        return cur.fetchone() is not None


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
    """
    Upload video immediately but schedule it to go public at scheduled_at.
    YouTube requires privacyStatus='private' + publishAt for scheduled publishing.
    """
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

    media    = MediaFileUpload(str(file_path), mimetype="video/mp4",
                               chunksize=4 * 1024 * 1024, resumable=True)
    last_err = None

    for attempt in range(1, 4):
        try:
            resp = youtube.videos().insert(
                part="snippet,status", body=body, media_body=media
            ).execute()
            vid = resp.get("id", "")
            if not vid:
                raise RuntimeError(f"Empty video ID returned: {resp}")
            return vid
        except HttpError as he:
            reason = classify_http_error(he)
            logger.warning("  YT API error attempt %d: %s", attempt, reason)
            if any(r in reason for r in (
                "uploadLimitExceeded", "dailyLimitExceeded", "forbidden",
                "invalidTitle", "invalidDescription"
            )):
                raise
            last_err = he
            time.sleep(10 * attempt)
        except Exception as e:
            last_err = e
            time.sleep(10 * attempt)

    raise RuntimeError(f"YouTube upload failed after 3 attempts: {last_err}")


# ─────────────────────────────────────────────
# TikTok — Session Cookie Method
# ─────────────────────────────────────────────
def upload_tiktok_cookie(file_path: Path, title: str) -> str:
    """
    Upload via tiktok-uploader (pip install tiktok-uploader).
    Uses TIKTOK_SESSION_ID cookie — refresh monthly from browser.

    Returns video URL string on success, raises on failure.

    Setup:
      pip install tiktok-uploader
      Get sessionid: tiktok.com → DevTools → Application → Cookies → sessionid
      Set as TIKTOK_SESSION_ID env var / GitHub secret.
    """
    if not TIKTOK_SESSION_ID:
        raise RuntimeError("TIKTOK_SESSION_ID not set — skipping TikTok upload")

    try:
        from tiktok_uploader.upload import upload_video as tt_upload
        from tiktok_uploader.auth import AuthBackend
    except ImportError:
        raise RuntimeError(
            "tiktok-uploader not installed.\n"
            "Run: pip install tiktok-uploader"
        )

    # Title max 150 chars, no hashtags in title field for TikTok
    tt_title = re.sub(r"#\w+", "", title).strip()[:150]

    auth = AuthBackend(cookies=[{
        "name":   "sessionid",
        "value":  TIKTOK_SESSION_ID,
        "domain": ".tiktok.com",
        "path":   "/",
    }])

    # tiktok-uploader returns list of results
    results = tt_upload(
        str(file_path),
        description=tt_title,
        auth=auth,
        headless=True,   # required for GitHub Actions
    )

    if results and results[0].get("id"):
        return f"https://www.tiktok.com/video/{results[0]['id']}"

    raise RuntimeError(f"TikTok upload returned unexpected result: {results}")


# ─────────────────────────────────────────────
# TikTok — Official Content Posting API (stub)
# ─────────────────────────────────────────────
def upload_tiktok_api(file_path: Path, title: str) -> str:
    """
    Stub for TikTok Content Posting API.
    Fill in once your app is approved at developers.tiktok.com.

    Required env vars when approved:
      TIKTOK_ACCESS_TOKEN   — OAuth2 access token
      TIKTOK_OPEN_ID        — creator's open_id

    Docs: https://developers.tiktok.com/doc/content-posting-api-get-started
    """
    access_token = os.getenv("TIKTOK_ACCESS_TOKEN", "").strip()
    open_id      = os.getenv("TIKTOK_OPEN_ID", "").strip()

    if not access_token or not open_id:
        raise RuntimeError("TIKTOK_ACCESS_TOKEN or TIKTOK_OPEN_ID not set")

    import urllib.request
    import urllib.parse

    # Step 1: Init upload
    init_url  = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
    init_body = json.dumps({
        "post_info": {
            "title":           title[:150],
            "privacy_level":   "PUBLIC_TO_EVERYONE",
            "disable_comment": False,
        },
        "source_info": {
            "source":     "FILE_UPLOAD",
            "video_size": file_path.stat().st_size,
        }
    }).encode()

    req  = urllib.request.Request(init_url, data=init_body, method="POST")
    req.add_header("Authorization", f"Bearer {access_token}")
    req.add_header("Content-Type",  "application/json; charset=utf-8")

    with urllib.request.urlopen(req, timeout=30) as r:
        init_resp = json.loads(r.read())

    upload_url = init_resp["data"]["upload_url"]
    video_id   = init_resp["data"]["publish_id"]

    # Step 2: Upload file chunks
    chunk_size = 10 * 1024 * 1024  # 10MB
    file_size  = file_path.stat().st_size
    offset     = 0

    with open(file_path, "rb") as f:
        while offset < file_size:
            chunk = f.read(chunk_size)
            end   = offset + len(chunk) - 1
            req2  = urllib.request.Request(upload_url, data=chunk, method="PUT")
            req2.add_header("Content-Range",  f"bytes {offset}-{end}/{file_size}")
            req2.add_header("Content-Length", str(len(chunk)))
            req2.add_header("Content-Type",   "video/mp4")
            with urllib.request.urlopen(req2, timeout=120):
                pass
            offset += len(chunk)

    logger.info("  TikTok API upload complete — publish_id=%s", video_id)
    return f"https://www.tiktok.com/video/{video_id}"


# ─────────────────────────────────────────────
# TikTok dispatcher
# ─────────────────────────────────────────────
def upload_tiktok(file_path: Path, title: str) -> str:
    """
    Try official API first (if token set), fall back to cookie method.
    This makes the transition seamless once API is approved.
    """
    if os.getenv("TIKTOK_ACCESS_TOKEN", "").strip():
        logger.info("  TikTok: using Content Posting API")
        return upload_tiktok_api(file_path, title)

    logger.info("  TikTok: using session cookie method")
    return upload_tiktok_cookie(file_path, title)


# ─────────────────────────────────────────────
# Video resolution
# ─────────────────────────────────────────────
# Module3 path: videng lives in modules/module3/ and writes there.
# Uploader lives in modules/module4/ so FINAL_DIR points there.
# We check both, plus the exact DB path.
VIDENG_FINAL_DIR = BASE_DIR.parent / "module3" / "final_videos"

def resolve_video(topic_id: int, video_path_db: str) -> Optional[Path]:
    filename = f"{topic_id}.mp4"

    # 1. Exact path stored in DB (works when paths haven't drifted)
    if video_path_db:
        p = Path(video_path_db)
        if p.exists():
            logger.debug("  resolve_video: found via DB path %s", p)
            return p

    # 2. Uploader's own final_videos/ (modules/module4/final_videos/)
    p2 = FINAL_DIR / filename
    if p2.exists():
        logger.debug("  resolve_video: found via FINAL_DIR %s", p2)
        return p2

    # 3. Videng's output dir (modules/module3/final_videos/) — most common case
    p3 = VIDENG_FINAL_DIR / filename
    if p3.exists():
        logger.debug("  resolve_video: found via VIDENG_FINAL_DIR %s", p3)
        return p3

    # 4. Walk up to repo root and scan all final_videos/ folders as last resort
    repo_root = BASE_DIR.parent.parent
    for candidate in repo_root.rglob(f"final_videos/{filename}"):
        if candidate.exists():
            logger.info("  resolve_video: found via rglob at %s", candidate)
            return candidate

    logger.warning(
        "  resolve_video: NOT FOUND for id=%d — checked DB path=%r, %s, %s",
        topic_id, video_path_db, p2, p3
    )
    return None


# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────
def main() -> None:
    PKT = dt.timezone(dt.timedelta(hours=5))

    logger.info("=" * 60)
    logger.info("Adora Studios — uploader.py")
    logger.info("  YouTube : %s", "ON" if UPLOAD_YOUTUBE else "OFF")
    logger.info("  TikTok  : %s", "ON" if UPLOAD_TIKTOK  else "OFF")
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

    # Init YouTube once — all uploads happen in this single run
    youtube = None
    if UPLOAD_YOUTUBE and not DRY_RUN:
        try:
            youtube = youtube_service()
            logger.info("YouTube OAuth OK")
        except Exception as e:
            logger.error("YouTube auth failed: %s", e)
            if not UPLOAD_TIKTOK:
                conn.close()
                return

    uploaded = 0

    # Pre-compute schedule times so we can log the full plan upfront
    schedule_times = [pick_schedule_time(i) for i in range(len(rows))]
    logger.info("Scheduled publish times (PKT):")
    for i, t in enumerate(schedule_times):
        logger.info("  Video %d → %s", i + 1, t.astimezone(PKT).strftime("%Y-%m-%d %H:%M"))

    for i, row in enumerate(rows):
        tid           = int(row["id"])
        title_raw     = (row.get("title")       or "").strip()
        description   = sanitize_description(row.get("description") or "")
        tags_raw      = row.get("tags")    or []
        hashtags_raw  = row.get("hashtags") or []
        video_path_db = (row.get("video_path") or "").strip()

        if isinstance(tags_raw, str):
            try:    tags_raw = json.loads(tags_raw)
            except: tags_raw = []
        if isinstance(hashtags_raw, str):
            try:    hashtags_raw = json.loads(hashtags_raw)
            except: hashtags_raw = []

        tags         = sanitize_tags(tags_raw)
        title        = sanitize_title(title_raw, f"Business Fact #{tid}")
        scheduled_at = schedule_times[i]

        video_path = resolve_video(tid, video_path_db)
        if not video_path:
            # Video file is missing — this happens when a topic was stuck at 'meta'
            # from a previous pipeline run (ephemeral GitHub Actions workspace).
            # Reset to 'scripted' so videng regenerates the video next run.
            # Never mark 'failed' for a missing file — that's recoverable.
            logger.warning(
                "  id=%d — video file missing (was likely generated in a previous run). "
                "Resetting to 'scripted' for regeneration next run.", tid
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

        # ── Retry cap ──
        if int(row.get("retry_count") or 0) >= 3:
            logger.warning("  id=%d — max retries (3) reached, marking as failed", tid)
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE topics SET status='failed', fail_reason=%s WHERE id=%s",
                    ("max retries exceeded", tid)
                )
            continue

        # ── Hash‑based dedup (catches path‑change re‑uploads) ──
        file_hash = compute_file_hash(video_path)
        if already_uploaded_by_hash(conn, file_hash):
            logger.info("  id=%d — hash match, already uploaded. Marking done.", tid)
            mark_topic_uploaded(conn, tid)
            continue

        logger.info("─" * 50)
        logger.info("  id=%d | slot=%s | %s",
                    tid,
                    scheduled_at.astimezone(PKT).strftime("%H:%M PKT"),
                    title[:65])

        yt_done = already_uploaded_platform(conn, tid, "yt")
        tt_done = already_uploaded_platform(conn, tid, "tt")

        if yt_done and tt_done:
            logger.info("  Already uploaded to both platforms — marking uploaded")
            mark_topic_uploaded(conn, tid)
            continue

        if DRY_RUN:
            logger.info("  [DRY RUN] Would upload: %s", video_path.name)
            logger.info("  [DRY RUN] Scheduled: %s PKT",
                        scheduled_at.astimezone(PKT).strftime("%Y-%m-%d %H:%M"))
            logger.info("  [DRY RUN] YouTube: %s | TikTok: %s",
                        "skip" if yt_done else "upload",
                        "skip" if tt_done else "upload")
            mark_topic_uploaded(conn, tid)
            uploaded += 1
            continue

        # ── YouTube — upload now, publish at scheduled_at ──
        if UPLOAD_YOUTUBE and not yt_done and youtube:
            try:
                yt_id = upload_youtube(
                    youtube, video_path, title, description, tags, scheduled_at
                )
                record_upload(conn, tid, str(video_path), yt_id, "yt", scheduled_at, file_hash=file_hash)
                logger.info("  ✅ YouTube uploaded → will publish %s PKT | id=%s",
                            scheduled_at.astimezone(PKT).strftime("%Y-%m-%d %H:%M"), yt_id)
                uploaded += 1
            except HttpError as he:
                reason = classify_http_error(he)
                logger.error("  ❌ YouTube HttpError: %s", reason)
                log_error_db(conn, tid, f"YouTube upload failed: {reason}")
                if "dailyLimitExceeded" in reason or "uploadLimitExceeded" in reason:
                    logger.error("YouTube quota hit — stopping.")
                    break
            except Exception as e:
                logger.error("  ❌ YouTube error: %s", e)
                log_error_db(conn, tid, f"YouTube error: {e}")

        # ── TikTok ──
        if UPLOAD_TIKTOK and not tt_done:
            try:
                tt_url = upload_tiktok(video_path, title)
                record_upload(conn, tid, str(video_path), tt_url, "tt", scheduled_at, file_hash=file_hash)
                logger.info("  ✅ TikTok → %s", tt_url)
                if not (UPLOAD_YOUTUBE and not yt_done):
                    uploaded += 1
            except Exception as e:
                logger.error("  ❌ TikTok error: %s", e)
                log_error_db(conn, tid, f"TikTok error: {e}")

        # ── Mark topic uploaded based on enabled platforms only ──
        # Each platform is independent. A disabled platform is always "ok".
        yt_ok = (not UPLOAD_YOUTUBE) or already_uploaded_platform(conn, tid, "yt")
        tt_ok = (not UPLOAD_TIKTOK)  or already_uploaded_platform(conn, tid, "tt")

        if yt_ok and tt_ok:
            mark_topic_uploaded(conn, tid)
            logger.info("  Topic %d → status=uploaded ✅", tid)
        elif yt_ok and not tt_ok:
            # YouTube done but TikTok failed — still mark uploaded so
            # YouTube videos go public on schedule. TikTok can be retried
            # manually later. Never block YouTube because of TikTok.
            mark_topic_uploaded(conn, tid)
            logger.warning("  Topic %d → marked uploaded (YouTube ok, TikTok skipped)", tid)
        else:
            logger.warning("  Topic %d — YouTube failed, will retry next run", tid)
          
        # Small delay between uploads — avoids rate limits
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
