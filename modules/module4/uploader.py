#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
uploader.py — YouTube + TikTok uploader for Adora Studios (Channel 2)
======================================================================
Pipeline: scraper → script → videng → meta → [uploader]

GitHub Secrets needed:
  DATABASE_URL
  YOUTUBE_CLIENT_SECRET_B64  (base64-encoded client_secret.json)
  YOUTUBE_TOKEN_PICKLE_B64   (base64-encoded token.pickle, pre-generated locally)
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

DATABASE_URL      = _get("DATABASE_URL",           "db",       "database_url")
TIKTOK_SESSION_ID = _get("TIKTOK_SESSION_ID",      "tiktok",   "session_id")
CATEGORY_ID       = _get("YOUTUBE_CATEGORY_ID",    "youtube",  "category_id") or "22"
DAILY_LIMIT       = int(_get("DAILY_UPLOAD_LIMIT", "uploader", "daily_upload_limit", "3"))
DRY_RUN           = bool(int(os.getenv("DRY_RUN", "0")))
UPLOAD_YOUTUBE    = bool(int(os.getenv("UPLOAD_YOUTUBE", _cfg("uploader", "upload_youtube", "1"))))
UPLOAD_TIKTOK     = bool(int(os.getenv("UPLOAD_TIKTOK",  _cfg("uploader", "upload_tiktok",  "1"))))
FFPROBE_BIN       = _get("FFPROBE_BIN", "ffmpeg", "ffprobe_bin") or "ffprobe"

_YT_SECRET_B64 = os.getenv("YOUTUBE_CLIENT_SECRET_B64", "").strip()
_YT_TOKEN_B64  = os.getenv("YOUTUBE_TOKEN_PICKLE_B64",  "").strip()
CLIENT_SECRET_FILE = Path(_get("YOUTUBE_CLIENT_SECRET", "youtube", "client_secret_file",
                               str(BASE_DIR / "config" / "client_secret.json")))
TOKEN_PICKLE       = Path(_get("YOUTUBE_TOKEN_PICKLE",   "youtube", "token_pickle",
                               str(BASE_DIR / "config" / "token.pickle")))

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set")

# ─────────────────────────────────────────────
# Decode base64 credentials for GitHub Actions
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
# TikTok session health check
# ─────────────────────────────────────────────
def check_tiktok_session() -> tuple[bool, str]:
    """
    Validate TIKTOK_SESSION_ID before attempting any upload.
    Returns (ok, reason_if_not_ok).
    """
    if not TIKTOK_SESSION_ID:
        return False, "TIKTOK_SESSION_ID secret is not set in GitHub — add it under Settings → Secrets"
    if len(TIKTOK_SESSION_ID) < 20:
        return False, f"TIKTOK_SESSION_ID looks too short ({len(TIKTOK_SESSION_ID)} chars) — may be corrupted"
    if " " in TIKTOK_SESSION_ID:
        return False, "TIKTOK_SESSION_ID contains spaces — copy only the value, not the cookie name"
    return True, ""

# ─────────────────────────────────────────────
# Scheduling — 3 fixed daily windows (PKT = UTC+5)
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
        cur.execute("SELECT 1 FROM uploads WHERE file_hash = %s AND upload_ok = TRUE LIMIT 1", (file_hash,))
        return cur.fetchone() is not None

def record_upload(conn, topic_id: int, file_path: str, video_id: str,
                  platform: str, scheduled_at: Optional[dt.datetime],
                  file_hash: Optional[str] = None) -> None:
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
    with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute("""
            SELECT t.id, t.title, t.description, t.tags, t.hashtags,
                   t.video_path, t.mood, t.fact, t.retry_count
              FROM topics t
             WHERE t.status = 'meta'
               AND t.video_path IS NOT NULL
               AND t.title IS NOT NULL
             ORDER BY t.created_at ASC
             LIMIT %s
        """, (limit,))
        return [dict(r) for r in cur.fetchall()]

def already_uploaded_platform(conn, topic_id: int, platform: str) -> bool:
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
                    "Set YOUTUBE_CLIENT_SECRET_B64 env var with base64-encoded file."
                )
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
    Upload via tiktok-uploader using session cookie.
    Session expires ~monthly — update TIKTOK_SESSION_ID secret when it does.
    Error messages are logged clearly so you can see exactly what failed.
    """
    session_ok, session_err = check_tiktok_session()
    if not session_ok:
        raise RuntimeError(f"TikTok session invalid: {session_err}")

    try:
        from tiktok_uploader.upload import upload_video as tt_upload
        from tiktok_uploader.auth import AuthBackend
    except ImportError:
        raise RuntimeError(
            "tiktok-uploader not installed — add it to pipeline.yml dependencies"
        )

    # TikTok title: max 150 chars, strip hashtags from title field
    tt_title = re.sub(r"#\w+", "", title).strip()[:150]
    if not tt_title:
        tt_title = "Business fact"

    logger.info("  TikTok: uploading '%s' with session id %s...",
                tt_title[:50], TIKTOK_SESSION_ID[:8] + "****")

    auth = AuthBackend(cookies=[{
        "name":   "sessionid",
        "value":  TIKTOK_SESSION_ID,
        "domain": ".tiktok.com",
        "path":   "/",
    }])

    try:
        results = tt_upload(
            str(file_path),
            description=tt_title,
            auth=auth,
            headless=True,
        )
    except Exception as e:
        err_str = str(e).lower()
        if "login" in err_str or "auth" in err_str or "session" in err_str:
            raise RuntimeError(
                f"TikTok session expired or invalid — go to tiktok.com, get a new sessionid "
                f"cookie and update the TIKTOK_SESSION_ID GitHub secret. Error: {e}"
            )
        raise RuntimeError(f"TikTok upload error: {e}")

    if not results:
        raise RuntimeError(
            "TikTok upload returned empty results — session may be expired. "
            "Refresh TIKTOK_SESSION_ID secret monthly."
        )

    result = results[0] if isinstance(results, list) else results
    vid_id = result.get("id") if isinstance(result, dict) else None

    if vid_id:
        return f"https://www.tiktok.com/video/{vid_id}"

    # Some versions return differently — log what we got for debugging
    logger.warning("  TikTok result format unexpected: %s", str(result)[:200])
    return f"https://www.tiktok.com/@adorastudios (upload may have succeeded — check manually)"

# ─────────────────────────────────────────────
# TikTok — Official Content Posting API (future)
# ─────────────────────────────────────────────
def upload_tiktok_cookie(file_path: Path, title: str) -> str:
    try:
        from tiktok_uploader.upload import upload_video as tt_upload
        from tiktok_uploader.auth import AuthBackend
    except ImportError:
        raise RuntimeError("tiktok-uploader not installed — add to pipeline.yml dependencies")

    tt_title = re.sub(r"#\w+", "", title).strip()[:150] or "Business fact"

    cookies_b64 = os.getenv("TIKTOK_COOKIES_B64", "").strip()
    if cookies_b64:
        logger.info("  TikTok: using full cookies file")
        tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False)
        tmp.write(base64.b64decode(cookies_b64))
        tmp.flush()
        tmp.close()
        cookies_path = tmp.name
        try:
            auth = AuthBackend(cookies=cookies_path)
            results = tt_upload(str(file_path), description=tt_title, auth=auth, headless=True)
        finally:
            Path(cookies_path).unlink(missing_ok=True)
    elif TIKTOK_SESSION_ID:
        logger.info("  TikTok: using sessionid cookie (fallback)")
        auth = AuthBackend(cookies=[{
            "name": "sessionid", "value": TIKTOK_SESSION_ID,
            "domain": ".tiktok.com", "path": "/",
        }])
        results = tt_upload(str(file_path), description=tt_title, auth=auth, headless=True)
    else:
        raise RuntimeError("Neither TIKTOK_COOKIES_B64 nor TIKTOK_SESSION_ID is set")

    if not results:
        raise RuntimeError("TikTok upload returned empty results — cookies may be expired")

    result = results[0] if isinstance(results, list) else results
    vid_id = result.get("id") if isinstance(result, dict) else None
    if vid_id:
        return f"https://www.tiktok.com/video/{vid_id}"

    logger.warning("  TikTok result format unexpected: %s", str(result)[:200])
    return "https://www.tiktok.com/@adorastudios"

# ─────────────────────────────────────────────
# TikTok dispatcher
# ─────────────────────────────────────────────
def upload_tiktok(file_path: Path, title: str) -> str:
    if os.getenv("TIKTOK_ACCESS_TOKEN", "").strip():
        logger.info("  TikTok: using Content Posting API")
        return upload_tiktok_api(file_path, title)
    logger.info("  TikTok: using session cookie method")
    return upload_tiktok_cookie(file_path, title)

# ─────────────────────────────────────────────
# Video resolution
# ─────────────────────────────────────────────
def resolve_video(topic_id: int, video_path_db: str) -> Optional[Path]:
    if video_path_db:
        p = Path(video_path_db)
        if p.exists():
            return p
    fallback = FINAL_DIR / f"{topic_id}.mp4"
    if fallback.exists():
        return fallback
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

    # ── TikTok session pre-check ──
    if UPLOAD_TIKTOK:
        tt_ok, tt_err = check_tiktok_session()
        if tt_ok:
            logger.info("  TikTok session: ✅ looks valid (%s****)",
                        TIKTOK_SESSION_ID[:8])
        else:
            logger.error("  TikTok session: ❌ %s", tt_err)
            logger.error("  TikTok uploads will be SKIPPED this run.")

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
            if not UPLOAD_TIKTOK:
                conn.close()
                return

    uploaded = 0
    schedule_times = [pick_schedule_time(i) for i in range(len(rows))]

    logger.info("Scheduled publish times (PKT):")
    for i, t in enumerate(schedule_times):
        logger.info("  Video %d → %s", i + 1,
                    t.astimezone(PKT).strftime("%Y-%m-%d %H:%M"))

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
            logger.warning("  id=%d — video file missing, marking failed", tid)
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE topics SET status='failed', fail_reason=%s, updated_at=NOW() WHERE id=%s",
                    ("video file missing", tid)
                )
            continue

        if int(row.get("retry_count") or 0) >= 3:
            logger.warning("  id=%d — max retries reached, marking failed", tid)
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE topics SET status='failed', fail_reason=%s WHERE id=%s",
                    ("max retries exceeded", tid)
                )
            continue

        file_hash = compute_file_hash(video_path)
        if already_uploaded_by_hash(conn, file_hash):
            logger.info("  id=%d — already uploaded (hash match), marking done", tid)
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
            logger.info("  Already on both platforms — marking uploaded")
            mark_topic_uploaded(conn, tid)
            continue

        if DRY_RUN:
            logger.info("  [DRY RUN] YouTube: %s | TikTok: %s",
                        "skip" if yt_done else "would upload",
                        "skip" if tt_done else "would upload")
            mark_topic_uploaded(conn, tid)
            uploaded += 1
            continue

        # ── YouTube ──
        if UPLOAD_YOUTUBE and not yt_done and youtube:
            try:
                yt_id = upload_youtube(
                    youtube, video_path, title, description, tags, scheduled_at
                )
                record_upload(conn, tid, str(video_path), yt_id, "yt",
                              scheduled_at, file_hash=file_hash)
                logger.info("  ✅ YouTube → publishes %s PKT | id=%s",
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
            tt_session_ok, _ = check_tiktok_session()
            if not tt_session_ok:
                logger.warning("  ⚠️  TikTok skipped — session not valid")
            else:
                try:
                    tt_url = upload_tiktok(video_path, title)
                    record_upload(conn, tid, str(video_path), tt_url, "tt",
                                  scheduled_at, file_hash=file_hash)
                    logger.info("  ✅ TikTok → %s", tt_url)
                    if not (UPLOAD_YOUTUBE and not yt_done):
                        uploaded += 1
                except Exception as e:
                    logger.error("  ❌ TikTok error: %s", e)
                    log_error_db(conn, tid, f"TikTok error: {e}")

        # ── Mark uploaded if both platforms done ──
        yt_ok = (not UPLOAD_YOUTUBE) or already_uploaded_platform(conn, tid, "yt")
        tt_ok = (not UPLOAD_TIKTOK)  or already_uploaded_platform(conn, tid, "tt")

        if yt_ok and tt_ok:
            mark_topic_uploaded(conn, tid)
            logger.info("  Topic %d → status=uploaded", tid)
        else:
            logger.warning("  Topic %d — partial upload (will retry next run)", tid)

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
