#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
command_center.py — Adora Studios Pipeline Command Center
==========================================================
Module 5: modules/module5/command_center.py

Run locally:
    pip install flask psycopg2-binary requests
    python modules/module5/command_center.py

Deploy to PythonAnywhere / Render / Railway (see README).

Environment variables (or env/config.ini):
    DATABASE_URL          Supabase connection string
    ADMIN_PASSWORD        Login password (default: admin)
    GITHUB_TOKEN          Personal access token (repo + workflow scope)
    GITHUB_REPO_OWNER     adorastd-coder
    GITHUB_REPO_NAME      ytsyspj2
    GITHUB_WORKFLOW_ID    pipeline.yml
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import configparser
from datetime import datetime, timezone, timedelta
from functools import wraps
from pathlib import Path
from typing import Dict, List, Optional

import psycopg2
import psycopg2.extras
import requests
from flask import (
    Flask, render_template_string, request, redirect,
    url_for, session, flash, Response, jsonify
)

# ─────────────────────────────────────────────
# Paths & Config
# ─────────────────────────────────────────────
BASE_DIR     = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent.parent
CONFIG_PATH  = PROJECT_ROOT / "env" / "config.ini"
LOG_ROOT     = PROJECT_ROOT / "modules"

cfg = configparser.ConfigParser()
if CONFIG_PATH.exists():
    cfg.read(CONFIG_PATH)

def _cfg(section: str, option: str, fallback: str = "") -> str:
    try:
        return cfg.get(section, option, fallback=fallback).strip()
    except Exception:
        return fallback

def _get(env_key: str, section: str, option: str, fallback: str = "") -> str:
    return os.getenv(env_key, "").strip() or _cfg(section, option, fallback)

DATABASE_URL   = _get("DATABASE_URL",    "db",     "database_url")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", _cfg("admin", "password", "admin"))
GITHUB_TOKEN   = _get("GITHUB_TOKEN",    "github", "token")
REPO_OWNER     = _get("GITHUB_REPO_OWNER",  "github", "repo_owner",  "adorastd-coder")
REPO_NAME      = _get("GITHUB_REPO_NAME",   "github", "repo_name",   "ytsyspj2")
WORKFLOW_ID    = _get("GITHUB_WORKFLOW_ID",  "github", "workflow_id", "pipeline.yml")
CRON_SCHEDULE  = "Daily at 07:00 PKT (02:00 UTC)"

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL not set")

# ─────────────────────────────────────────────
# Flask App
# ─────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET", "adora-studios-secret-2025-change-me")

LOG_MODULES = {
    "scraper":  LOG_ROOT / "module1" / "logs" / "scraper.log",
    "script":   LOG_ROOT / "module1" / "logs" / "script.log",
    "videng":   LOG_ROOT / "module3" / "logs" / "videng.log",
    "meta":     LOG_ROOT / "module4" / "logs" / "meta.log",
    "uploader": LOG_ROOT / "module4" / "logs" / "uploader.log",
}

# ─────────────────────────────────────────────
# DB
# ─────────────────────────────────────────────
def get_db():
    conn = psycopg2.connect(DATABASE_URL)
    conn.autocommit = True
    return conn

# ─────────────────────────────────────────────
# Auth
# ─────────────────────────────────────────────
def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

# ─────────────────────────────────────────────
# GitHub API helpers
# ─────────────────────────────────────────────
def gh_headers():
    return {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"token {GITHUB_TOKEN}",
    }

def gh_trigger_workflow() -> tuple[bool, str]:
    if not GITHUB_TOKEN:
        return False, "GITHUB_TOKEN not set"
    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/actions/workflows/{WORKFLOW_ID}/dispatches"
    try:
        r = requests.post(url, json={"ref": "main"}, headers=gh_headers(), timeout=10)
        if r.status_code == 204:
            return True, "Pipeline triggered successfully"
        return False, f"GitHub API error {r.status_code}: {r.text[:200]}"
    except Exception as e:
        return False, str(e)

def gh_last_run() -> Optional[Dict]:
    if not GITHUB_TOKEN:
        return None
    url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/actions/runs?per_page=1"
    try:
        r = requests.get(url, headers=gh_headers(), timeout=10)
        runs = r.json().get("workflow_runs", [])
        if runs:
            run = runs[0]
            return {
                "status":     run.get("status"),
                "conclusion": run.get("conclusion"),
                "created_at": run.get("created_at", "")[:16].replace("T", " "),
                "url":        run.get("html_url"),
            }
    except Exception:
        pass
    return None

# ─────────────────────────────────────────────
# HTML base template (dark theme, responsive)
# ─────────────────────────────────────────────
BASE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{{ page_title or 'Adora Studios' }} — Command Center</title>
<script src="https://cdnjs.cloudflare.com/ajax/libs/Chart.js/4.4.1/chart.umd.min.js"></script>
<style>
  :root {
    --bg:       #0d0d0d;
    --surface:  #161616;
    --border:   #2a2a2a;
    --accent:   #00ff87;
    --danger:   #ff4444;
    --warning:  #ffb300;
    --text:     #e8e8e8;
    --muted:    #888;
    --radius:   8px;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { background: var(--bg); color: var(--text); font-family: 'Segoe UI', sans-serif; font-size: 14px; }

  /* Nav */
  nav { background: var(--surface); border-bottom: 1px solid var(--border);
        padding: 0 24px; display: flex; align-items: center; gap: 8px; height: 52px; }
  nav .logo { font-weight: 700; font-size: 16px; color: var(--accent); margin-right: 16px; white-space: nowrap; }
  nav a { color: var(--muted); text-decoration: none; padding: 6px 12px; border-radius: var(--radius);
          font-size: 13px; transition: all .15s; }
  nav a:hover, nav a.active { background: #222; color: var(--text); }
  nav .spacer { flex: 1; }
  nav .logout { color: var(--danger) !important; }

  /* Layout */
  .container { max-width: 1200px; margin: 0 auto; padding: 24px 16px; }
  .page-title { font-size: 20px; font-weight: 600; margin-bottom: 20px; }

  /* Cards */
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 20px; margin-bottom: 20px; }
  .card-title { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase;
                letter-spacing: .06em; margin-bottom: 14px; }

  /* Stat grid */
  .stat-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); gap: 12px; }
  .stat { background: #1a1a1a; border: 1px solid var(--border); border-radius: var(--radius);
          padding: 16px; text-align: center; }
  .stat .num { font-size: 28px; font-weight: 700; line-height: 1; }
  .stat .lbl { font-size: 11px; color: var(--muted); margin-top: 4px; text-transform: uppercase; }
  .stat.new      .num { color: var(--text); }
  .stat.scripted .num { color: #00c2ff; }
  .stat.video    .num { color: #b47aff; }
  .stat.meta     .num { color: var(--warning); }
  .stat.uploaded .num { color: var(--accent); }
  .stat.failed   .num { color: var(--danger); }

  /* Tables */
  table { width: 100%; border-collapse: collapse; }
  th, td { padding: 10px 12px; border-bottom: 1px solid var(--border); text-align: left; }
  th { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .05em; }
  tr:hover td { background: #1a1a1a; }
  td code { background: #222; padding: 2px 6px; border-radius: 4px; font-size: 12px; }

  /* Badges */
  .badge { display: inline-block; padding: 2px 8px; border-radius: 99px; font-size: 11px; font-weight: 600; }
  .badge-new      { background: #222; color: var(--text); }
  .badge-scripted { background: #003a4a; color: #00c2ff; }
  .badge-video    { background: #2a1a4a; color: #b47aff; }
  .badge-meta     { background: #3a2800; color: var(--warning); }
  .badge-uploaded { background: #003a20; color: var(--accent); }
  .badge-failed   { background: #3a0a0a; color: var(--danger); }

  /* Buttons */
  .btn { display: inline-block; padding: 8px 16px; border-radius: var(--radius); font-size: 13px;
         font-weight: 600; border: none; cursor: pointer; text-decoration: none; transition: opacity .15s; }
  .btn:hover { opacity: .85; }
  .btn-primary  { background: var(--accent); color: #000; }
  .btn-danger   { background: var(--danger); color: #fff; }
  .btn-ghost    { background: #222; color: var(--text); border: 1px solid var(--border); }
  .btn-warning  { background: var(--warning); color: #000; }
  .btn-sm { padding: 4px 10px; font-size: 12px; }

  /* Forms */
  .form-group { margin-bottom: 16px; }
  label { display: block; font-size: 12px; color: var(--muted); margin-bottom: 6px; }
  input[type=text], input[type=password], textarea, select {
    width: 100%; background: #111; border: 1px solid var(--border); color: var(--text);
    padding: 9px 12px; border-radius: var(--radius); font-size: 14px; font-family: inherit; }
  input:focus, textarea:focus, select:focus { outline: none; border-color: var(--accent); }
  textarea { resize: vertical; min-height: 100px; }
  select option { background: #111; }

  /* Alerts */
  .alert { padding: 12px 16px; border-radius: var(--radius); margin-bottom: 16px; font-size: 13px; }
  .alert-success { background: #003a20; border: 1px solid var(--accent); color: var(--accent); }
  .alert-error   { background: #3a0a0a; border: 1px solid var(--danger);  color: var(--danger); }
  .alert-info    { background: #002030; border: 1px solid #00c2ff;         color: #00c2ff; }

  /* Log viewer */
  .log-box { background: #0a0a0a; border: 1px solid var(--border); border-radius: var(--radius);
             padding: 16px; font-family: 'Courier New', monospace; font-size: 12px; line-height: 1.6;
             max-height: 500px; overflow-y: auto; white-space: pre-wrap; word-break: break-all; }
  .log-tabs { display: flex; gap: 4px; margin-bottom: -1px; }
  .log-tab { padding: 8px 16px; border-radius: var(--radius) var(--radius) 0 0; font-size: 12px;
             cursor: pointer; background: #1a1a1a; border: 1px solid var(--border); color: var(--muted);
             text-decoration: none; }
  .log-tab.active { background: var(--surface); border-bottom-color: var(--surface); color: var(--text); }

  /* Run status */
  .run-ok   { color: var(--accent); }
  .run-fail { color: var(--danger); }
  .run-pend { color: var(--warning); }

  /* Grid layout helpers */
  .row { display: grid; gap: 16px; }
  .row-2 { grid-template-columns: 1fr 1fr; }
  .row-3 { grid-template-columns: 1fr 1fr 1fr; }
  @media (max-width: 600px) { .row-2, .row-3 { grid-template-columns: 1fr; } }

  .text-muted { color: var(--muted); }
  .mt-8 { margin-top: 8px; }
  .mb-0 { margin-bottom: 0; }
  .flex { display: flex; gap: 8px; align-items: center; }
  .flex-wrap { flex-wrap: wrap; }
  .ml-auto { margin-left: auto; }
  .w-100 { width: 100%; }
</style>
</head>
<body>
<nav>
  <span class="logo">📺 Adora Studios</span>
  <a href="{{ url_for('dashboard') }}" class="{{ 'active' if active_page == 'dashboard' }}">Dashboard</a>
  <a href="{{ url_for('topics') }}"   class="{{ 'active' if active_page == 'topics' }}">Topics</a>
  <a href="{{ url_for('inject') }}"   class="{{ 'active' if active_page == 'inject' }}">Inject</a>
  <a href="{{ url_for('logs') }}"     class="{{ 'active' if active_page == 'logs' }}">Logs</a>
  <a href="{{ url_for('pipeline') }}" class="{{ 'active' if active_page == 'pipeline' }}">Pipeline</a>
  <span class="spacer"></span>
  <a href="{{ url_for('logout') }}" class="logout">Logout</a>
</nav>

<div class="container">
  {% for cat, msg in get_flashed_messages(with_categories=True) %}
    <div class="alert alert-{{ cat }}">{{ msg }}</div>
  {% endfor %}
  {{ content }}
</div>
</body>
</html>"""

def render_page(content: str, page_title: str = "", active_page: str = "") -> str:
    from flask import get_flashed_messages
    return render_template_string(
        BASE_HTML,
        content=content,
        page_title=page_title,
        active_page=active_page,
    )

# ─────────────────────────────────────────────
# LOGIN
# ─────────────────────────────────────────────
LOGIN_HTML = """
<div style="max-width:360px;margin:80px auto;">
  <div class="card">
    <div class="card-title">🔐 Command Center Login</div>
    <form method="post">
      <div class="form-group">
        <label>Password</label>
        <input type="password" name="password" autofocus required>
      </div>
      <button type="submit" class="btn btn-primary w-100">Enter</button>
    </form>
  </div>
</div>
"""

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        if request.form.get("password") == ADMIN_PASSWORD:
            session["logged_in"] = True
            return redirect(url_for("dashboard"))
        flash("Wrong password", "error")
    return render_template_string(
        BASE_HTML, content=LOGIN_HTML, page_title="Login", active_page=""
    )

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ─────────────────────────────────────────────
# DASHBOARD
# ─────────────────────────────────────────────
@app.route("/")
@login_required
def dashboard():
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            # Status counts
            cur.execute("SELECT status, COUNT(*) FROM topics GROUP BY status")
            counts = {r["status"]: int(r["count"]) for r in cur.fetchall()}

            # Total uploads today
            cur.execute("""
                SELECT COUNT(*) FROM uploads
                WHERE upload_ok=TRUE AND created_at >= NOW() - INTERVAL '24 hours'
            """)
            uploads_today = cur.fetchone()[0]

            # Recent errors
            cur.execute("""
                SELECT e.id, e.module, e.message, e.created_at,
                       t.fact
                FROM errors e
                LEFT JOIN topics t ON t.id = e.topic_id
                ORDER BY e.created_at DESC LIMIT 10
            """)
            errors = [dict(r) for r in cur.fetchall()]

            # Topics per day (last 7 days for chart)
            cur.execute("""
                SELECT DATE(created_at) as day, COUNT(*) as cnt
                FROM topics
                WHERE created_at >= NOW() - INTERVAL '7 days'
                GROUP BY day ORDER BY day
            """)
            chart_data = [dict(r) for r in cur.fetchall()]

    finally:
        conn.close()

    last_run = gh_last_run()

    statuses = ["new", "scripted", "video", "meta", "uploaded", "failed"]
    stat_html = ""
    for s in statuses:
        n = counts.get(s, 0)
        stat_html += f'<div class="stat {s}"><div class="num">{n}</div><div class="lbl">{s}</div></div>'

    total = sum(counts.values())
    stat_html += f'<div class="stat"><div class="num">{total}</div><div class="lbl">Total</div></div>'
    stat_html += f'<div class="stat uploaded"><div class="num">{uploads_today}</div><div class="lbl">Today\'s uploads</div></div>'

    # Last run card
    if last_run:
        con = last_run.get("conclusion") or last_run.get("status") or "unknown"
        cls = "run-ok" if con == "success" else ("run-fail" if con == "failure" else "run-pend")
        run_html = f"""
        <div class="flex">
          <span class="{cls}">● {con.upper()}</span>
          <span class="text-muted">{last_run['created_at']} UTC</span>
          <a href="{last_run['url']}" target="_blank" class="btn btn-ghost btn-sm ml-auto">View on GitHub</a>
        </div>"""
    elif not GITHUB_TOKEN:
        run_html = '<span class="text-muted">Set GITHUB_TOKEN to see run status</span>'
    else:
        run_html = '<span class="text-muted">Could not fetch run data</span>'

    # Errors table
    err_rows = ""
    for e in errors:
        fact_preview = (e.get("fact") or "")[:40]
        msg_preview  = (e.get("message") or "")[:80]
        ts = str(e.get("created_at", ""))[:16]
        err_rows += f"""<tr>
          <td><code>{e['module']}</code></td>
          <td>{fact_preview}</td>
          <td>{msg_preview}</td>
          <td class="text-muted">{ts}</td>
        </tr>"""

    # Chart labels/values
    chart_labels = json.dumps([str(r["day"]) for r in chart_data])
    chart_values = json.dumps([int(r["cnt"]) for r in chart_data])

    content = f"""
    <div class="page-title">Dashboard</div>

    <div class="card">
      <div class="card-title">Pipeline Status</div>
      <div class="stat-grid">{stat_html}</div>
    </div>

    <div class="row row-2">
      <div class="card">
        <div class="card-title">Last GitHub Run</div>
        {run_html}
        <div class="mt-8">
          <span class="text-muted" style="font-size:12px">Schedule: {CRON_SCHEDULE}</span>
        </div>
      </div>
      <div class="card">
        <div class="card-title">Topics Created (Last 7 Days)</div>
        <canvas id="topicChart" height="90"></canvas>
      </div>
    </div>

    <div class="card">
      <div class="card-title flex">
        Recent Errors
        <a href="{url_for('clear_errors')}" class="btn btn-danger btn-sm ml-auto"
           onclick="return confirm('Delete errors older than 7 days?')">Clear Old</a>
      </div>
      {'<p class="text-muted">No errors 🎉</p>' if not errors else f'''
      <table>
        <thead><tr><th>Module</th><th>Topic</th><th>Message</th><th>Time</th></tr></thead>
        <tbody>{err_rows}</tbody>
      </table>'''}
    </div>

    <script>
    new Chart(document.getElementById('topicChart'), {{
      type: 'bar',
      data: {{
        labels: {chart_labels},
        datasets: [{{ label: 'Topics', data: {chart_values},
          backgroundColor: '#00ff8744', borderColor: '#00ff87', borderWidth: 2 }}]
      }},
      options: {{ plugins: {{ legend: {{ display: false }} }},
        scales: {{ x: {{ ticks: {{ color: '#888' }}, grid: {{ color: '#222' }} }},
                   y: {{ ticks: {{ color: '#888' }}, grid: {{ color: '#222' }}, beginAtZero: true }} }} }}
    }});
    </script>
    """
    return render_page(content, "Dashboard", "dashboard")

# ─────────────────────────────────────────────
# TOPICS
# ─────────────────────────────────────────────
@app.route("/topics")
@login_required
def topics():
    status_filter = request.args.get("status", "")
    page = int(request.args.get("page", 1))
    per_page = 25
    offset = (page - 1) * per_page

    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            where = "WHERE status = %s" if status_filter else ""
            params = [status_filter] if status_filter else []

            cur.execute(f"SELECT COUNT(*) FROM topics {where}", params)
            total = cur.fetchone()[0]

            cur.execute(f"""
                SELECT id, fact, status, mood, niche, hook_word,
                       script_text, title, updated_at, retry_count, fail_reason
                FROM topics {where}
                ORDER BY updated_at DESC
                LIMIT %s OFFSET %s
            """, params + [per_page, offset])
            rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    filter_tabs = ""
    for s in ["", "new", "scripted", "video", "meta", "uploaded", "failed"]:
        label = s or "All"
        active = "active" if s == status_filter else ""
        filter_tabs += f'<a href="?status={s}" class="log-tab {active}">{label}</a>'

    rows_html = ""
    for r in rows:
        fact = (r.get("fact") or "")[:70]
        script_prev = (r.get("script_text") or "")[:50]
        title_prev  = (r.get("title") or "")[:50]
        ts = str(r.get("updated_at", ""))[:16]
        badge = f'<span class="badge badge-{r["status"]}">{r["status"]}</span>'
        fail  = f'<br><span class="text-muted" style="font-size:11px">{(r.get("fail_reason") or "")[:40]}</span>' if r.get("fail_reason") else ""
        retry = f' <span class="text-muted">(retry {r["retry_count"]})</span>' if r.get("retry_count") else ""

        rows_html += f"""<tr>
          <td style="color:var(--muted);font-size:12px">{r['id']}</td>
          <td>{fact}…</td>
          <td>{badge}{retry}{fail}</td>
          <td style="font-size:12px;color:var(--muted)">{r.get('mood','')}</td>
          <td style="font-size:12px">{script_prev}{'…' if script_prev else ''}</td>
          <td style="font-size:12px;color:var(--muted)">{ts}</td>
          <td>
            <div class="flex flex-wrap">
              <a href="{url_for('edit_topic', tid=r['id'])}" class="btn btn-ghost btn-sm">Edit</a>
              <a href="{url_for('reset_topic', tid=r['id'], to='new')}"  class="btn btn-ghost btn-sm"
                 onclick="return confirm('Reset to new?')">↺ new</a>
              {'<a href="' + url_for('reset_topic', tid=r['id'], to='scripted') + '" class="btn btn-ghost btn-sm" onclick="return confirm(\'Reset to scripted?\')">↺ script</a>' if r['status'] not in ('new','scripted') else ''}
              <a href="{url_for('delete_topic', tid=r['id'])}" class="btn btn-danger btn-sm"
                 onclick="return confirm('Delete topic {r[&quot;id&quot;]}?')">✕</a>
            </div>
          </td>
        </tr>"""

    pages_total = (total + per_page - 1) // per_page
    prev_page = f'<a href="?status={status_filter}&page={page-1}" class="btn btn-ghost btn-sm">← Prev</a>' if page > 1 else ""
    next_page = f'<a href="?status={status_filter}&page={page+1}" class="btn btn-ghost btn-sm">Next →</a>' if page < pages_total else ""

    content = f"""
    <div class="page-title flex">
      Topics
      <a href="{url_for('export_csv')}" class="btn btn-ghost btn-sm ml-auto">⬇ Export CSV</a>
    </div>

    <div class="log-tabs" style="margin-bottom:16px">{filter_tabs}</div>

    <div class="card mb-0">
      <div class="card-title">Showing {len(rows)} of {total}</div>
      <table>
        <thead><tr><th>ID</th><th>Fact</th><th>Status</th><th>Mood</th><th>Script</th><th>Updated</th><th>Actions</th></tr></thead>
        <tbody>{rows_html}</tbody>
      </table>
      <div class="flex mt-8">{prev_page} <span class="text-muted">Page {page}/{pages_total}</span> {next_page}</div>
    </div>
    """
    return render_page(content, "Topics", "topics")

# ─────────────────────────────────────────────
# EDIT TOPIC
# ─────────────────────────────────────────────
@app.route("/topics/<int:tid>/edit", methods=["GET", "POST"])
@login_required
def edit_topic(tid):
    conn = get_db()
    try:
        if request.method == "POST":
            action = request.form.get("action", "save_script")

            with conn.cursor() as cur:
                if action == "save_script":
                    script_text = request.form.get("script_text", "").strip()
                    hook_word   = request.form.get("hook_word", "").strip()
                    word_count  = len(script_text.split()) if script_text else 0
                    cur.execute("""
                        UPDATE topics SET script_text=%s, hook_word=%s, word_count=%s,
                        status='scripted', fail_reason=NULL, updated_at=NOW() WHERE id=%s
                    """, (script_text, hook_word or None, word_count, tid))
                    flash(f"Script saved → status=scripted", "success")

                elif action == "save_meta":
                    title = request.form.get("title", "").strip()[:95]
                    description = request.form.get("description", "").strip()[:4800]
                    cur.execute("""
                        UPDATE topics SET title=%s, description=%s,
                        status='meta', updated_at=NOW() WHERE id=%s
                    """, (title, description, tid))
                    flash("Metadata saved → status=meta", "success")

                elif action == "mark_uploaded":
                    cur.execute("""
                        UPDATE topics SET status='uploaded', updated_at=NOW() WHERE id=%s
                    """, (tid,))
                    flash("Marked as uploaded", "success")

            return redirect(url_for("topics"))

        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT id, fact, status, mood, niche, hook_word, script_text,
                       title, description, fail_reason, retry_count
                FROM topics WHERE id=%s
            """, (tid,))
            row = dict(cur.fetchone() or {})
    finally:
        conn.close()

    if not row:
        flash("Topic not found", "error")
        return redirect(url_for("topics"))

    script_val = (row.get("script_text") or "").replace('"', '&quot;')
    title_val  = (row.get("title") or "").replace('"', '&quot;')
    desc_val   = (row.get("description") or "")
    hook_val   = (row.get("hook_word") or "").replace('"', '&quot;')
    fact_txt   = row.get("fact", "")
    badge      = f'<span class="badge badge-{row["status"]}">{row["status"]}</span>'

    content = f"""
    <div class="page-title">Edit Topic #{tid}</div>

    <div class="card">
      <div class="card-title">Fact</div>
      <p>{fact_txt}</p>
      <div class="flex mt-8">
        {badge}
        <span class="text-muted">Mood: {row.get('mood','')} | Niche: {row.get('niche','')}</span>
        {'<span style="color:var(--danger)">Fail reason: ' + (row.get("fail_reason") or "") + '</span>' if row.get("fail_reason") else ''}
      </div>
    </div>

    <div class="row row-2">
      <div class="card">
        <div class="card-title">Script (8 sentences, 45-58 words)</div>
        <form method="post">
          <input type="hidden" name="action" value="save_script">
          <div class="form-group">
            <label>Script Text</label>
            <textarea name="script_text" rows="10">{script_val}</textarea>
          </div>
          <div class="form-group">
            <label>Hook Word (first number/dollar amount)</label>
            <input type="text" name="hook_word" value="{hook_val}">
          </div>
          <button type="submit" class="btn btn-primary">Save Script → scripted</button>
        </form>
      </div>

      <div class="card">
        <div class="card-title">Metadata (YouTube)</div>
        <form method="post">
          <input type="hidden" name="action" value="save_meta">
          <div class="form-group">
            <label>Title (max 95 chars, ends with #Shorts)</label>
            <input type="text" name="title" value="{title_val}">
          </div>
          <div class="form-group">
            <label>Description</label>
            <textarea name="description" rows="6">{desc_val}</textarea>
          </div>
          <button type="submit" class="btn btn-warning">Save Meta → meta</button>
        </form>

        <form method="post" style="margin-top:12px">
          <input type="hidden" name="action" value="mark_uploaded">
          <button type="submit" class="btn btn-ghost btn-sm"
                  onclick="return confirm('Mark as uploaded?')">✓ Mark Uploaded</button>
        </form>
      </div>
    </div>

    <a href="{url_for('topics')}" class="btn btn-ghost">← Back to Topics</a>
    """
    return render_page(content, f"Edit Topic #{tid}", "topics")

# ─────────────────────────────────────────────
# TOPIC ACTIONS
# ─────────────────────────────────────────────
@app.route("/topics/<int:tid>/reset/<to>")
@login_required
def reset_topic(tid, to):
    valid = {"new", "scripted", "video", "meta"}
    if to not in valid:
        flash("Invalid status", "error")
        return redirect(url_for("topics"))
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE topics SET status=%s, fail_reason=NULL,
                retry_count=0, updated_at=NOW() WHERE id=%s
            """, (to, tid))
        flash(f"Topic {tid} reset to '{to}'", "success")
    finally:
        conn.close()
    return redirect(url_for("topics"))

@app.route("/topics/<int:tid>/delete")
@login_required
def delete_topic(tid):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM topics WHERE id=%s", (tid,))
        flash(f"Topic {tid} deleted", "success")
    finally:
        conn.close()
    return redirect(url_for("topics"))

@app.route("/errors/clear")
@login_required
def clear_errors():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM errors WHERE created_at < NOW() - INTERVAL '7 days'")
            n = cur.rowcount
        flash(f"Cleared {n} errors older than 7 days", "success")
    finally:
        conn.close()
    return redirect(url_for("dashboard"))

# ─────────────────────────────────────────────
# INJECT TOPIC
# ─────────────────────────────────────────────
@app.route("/inject", methods=["GET", "POST"])
@login_required
def inject():
    if request.method == "POST":
        fact       = request.form.get("fact", "").strip()
        mood       = request.form.get("mood", "neutral")
        niche      = request.form.get("niche", "business")
        key_phrase = request.form.get("key_phrase", "").strip()

        if not fact:
            flash("Fact cannot be empty", "error")
        else:
            conn = get_db()
            try:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO topics (fact, mood, key_phrase, niche, status)
                        VALUES (%s,%s,%s,%s,'new')
                        ON CONFLICT (fact) DO NOTHING
                        RETURNING id
                    """, (fact, mood, key_phrase or None, niche))
                    row = cur.fetchone()
                    if row:
                        flash(f"✅ Topic injected (id={row[0]})", "success")
                    else:
                        flash("⚠️ Fact already exists in database", "error")
            finally:
                conn.close()
        return redirect(url_for("inject"))

    content = """
    <div class="page-title">Inject New Topic</div>
    <div class="card" style="max-width:600px">
      <div class="card-title">Add Fact Directly (bypasses scraper)</div>
      <form method="post">
        <div class="form-group">
          <label>Fact * (one punchy sentence — brand + number + year)</label>
          <textarea name="fact" rows="3" required
            placeholder="e.g. Nike paid a student $35 for the swoosh logo in 1971."></textarea>
        </div>
        <div class="row row-2">
          <div class="form-group">
            <label>Mood</label>
            <select name="mood">
              <option value="hype">hype</option>
              <option value="dark">dark</option>
              <option value="neutral" selected>neutral</option>
              <option value="uplifting">uplifting</option>
            </select>
          </div>
          <div class="form-group">
            <label>Niche</label>
            <select name="niche">
              <option value="business" selected>business</option>
              <option value="marketing">marketing</option>
              <option value="founder">founder</option>
              <option value="consumer">consumer</option>
            </select>
          </div>
        </div>
        <div class="form-group">
          <label>Key Phrase (optional — 1-3 word hook)</label>
          <input type="text" name="key_phrase" placeholder="e.g. $35 logo">
        </div>
        <button type="submit" class="btn btn-primary">Inject Topic</button>
      </form>
    </div>
    """
    return render_page(content, "Inject Topic", "inject")

# ─────────────────────────────────────────────
# PIPELINE CONTROL
# ─────────────────────────────────────────────
@app.route("/pipeline", methods=["GET", "POST"])
@login_required
def pipeline():
    trigger_result = None
    if request.method == "POST":
        ok, msg = gh_trigger_workflow()
        trigger_result = ("success" if ok else "error", msg)

    last_run = gh_last_run()

    # Fetch last 5 runs
    recent_runs_html = ""
    if GITHUB_TOKEN:
        try:
            url = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/actions/runs?per_page=5"
            r = requests.get(url, headers=gh_headers(), timeout=10)
            runs = r.json().get("workflow_runs", [])
            for run in runs:
                con = run.get("conclusion") or run.get("status") or "pending"
                cls = "run-ok" if con == "success" else ("run-fail" if con == "failure" else "run-pend")
                ts  = str(run.get("created_at", ""))[:16].replace("T", " ")
                recent_runs_html += f"""<tr>
                  <td class="{cls}">● {con}</td>
                  <td class="text-muted">{ts} UTC</td>
                  <td><a href="{run['html_url']}" target="_blank" class="btn btn-ghost btn-sm">View</a></td>
                </tr>"""
        except Exception:
            recent_runs_html = "<tr><td colspan=3 class='text-muted'>Could not fetch runs</td></tr>"

    trigger_alert = ""
    if trigger_result:
        cat, msg = trigger_result
        trigger_alert = f'<div class="alert alert-{cat}">{msg}</div>'

    no_token_warn = "" if GITHUB_TOKEN else '<div class="alert alert-error">GITHUB_TOKEN not set — trigger disabled</div>'

    content = f"""
    <div class="page-title">Pipeline Control</div>
    {no_token_warn}
    {trigger_alert}

    <div class="row row-2">
      <div class="card">
        <div class="card-title">Manual Trigger</div>
        <p class="text-muted" style="margin-bottom:16px;font-size:13px">
          Runs the full GitHub Actions workflow immediately (scraper → script → videng → meta → uploader).
        </p>
        <form method="post">
          <button type="submit" class="btn btn-primary" {'disabled' if not GITHUB_TOKEN else ''}
            onclick="return confirm('Trigger pipeline now?')">
            🚀 Run Pipeline Now
          </button>
        </form>
      </div>

      <div class="card">
        <div class="card-title">Schedule</div>
        <p><strong>Cron:</strong> <code>0 2 * * *</code> (UTC)</p>
        <p class="text-muted mt-8">= {CRON_SCHEDULE}</p>
        <p class="text-muted mt-8" style="font-size:12px">
          ⚠️ GitHub pauses scheduled workflows after 60 days of repo inactivity.
          Push a commit or trigger manually to keep it alive.
        </p>
      </div>
    </div>

    <div class="card">
      <div class="card-title">Recent Runs</div>
      {'<p class="text-muted">Set GITHUB_TOKEN to see run history</p>' if not GITHUB_TOKEN else f'''
      <table>
        <thead><tr><th>Result</th><th>Started</th><th>Link</th></tr></thead>
        <tbody>{recent_runs_html}</tbody>
      </table>'''}
    </div>
    """
    return render_page(content, "Pipeline", "pipeline")

# ─────────────────────────────────────────────
# LOGS
# ─────────────────────────────────────────────
@app.route("/logs")
@app.route("/logs/<module>")
@login_required
def logs(module="scraper"):
    if module not in LOG_MODULES:
        module = "scraper"

    log_path = LOG_MODULES[module]
    log_content = ""
    if log_path.exists():
        try:
            lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            log_content = "\n".join(lines[-200:])
        except Exception as e:
            log_content = f"Error reading log: {e}"
    else:
        log_content = f"Log file not found: {log_path}"

    tabs_html = ""
    for mod in LOG_MODULES:
        active = "active" if mod == module else ""
        tabs_html += f'<a href="{url_for("logs", module=mod)}" class="log-tab {active}">{mod}</a>'

    # Color-code log lines
    colored = []
    for line in log_content.splitlines():
        if "[ERROR]" in line:
            colored.append(f'<span style="color:var(--danger)">{line}</span>')
        elif "[WARNING]" in line:
            colored.append(f'<span style="color:var(--warning)">{line}</span>')
        elif "✅" in line or "OK" in line:
            colored.append(f'<span style="color:var(--accent)">{line}</span>')
        else:
            colored.append(line)
    colored_html = "\n".join(colored)

    content = f"""
    <div class="page-title flex">
      Log Viewer
      <a href="{url_for('logs', module=module)}" class="btn btn-ghost btn-sm ml-auto">↻ Refresh</a>
    </div>

    <div class="log-tabs">{tabs_html}</div>
    <div class="card" style="border-top-left-radius:0">
      <div class="card-title">Last 200 lines — {module}.log</div>
      <div class="log-box">{colored_html}</div>
    </div>
    """
    return render_page(content, f"Logs — {module}", "logs")

# ─────────────────────────────────────────────
# EXPORT CSV
# ─────────────────────────────────────────────
@app.route("/export/csv")
@login_required
def export_csv():
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("""
                SELECT id, fact, mood, niche, status, hook_word, word_count,
                       title, description, script_text, fail_reason, retry_count,
                       video_path, created_at, updated_at
                FROM topics ORDER BY id
            """)
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
    finally:
        conn.close()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(cols)
    for row in rows:
        writer.writerow([str(v) if v is not None else "" for v in row])

    ts = datetime.now().strftime("%Y%m%d_%H%M")
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=adora_topics_{ts}.csv"}
    )

# ─────────────────────────────────────────────
# API endpoints (for future mobile)
# ─────────────────────────────────────────────
@app.route("/api/stats")
@login_required
def api_stats():
    conn = get_db()
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute("SELECT status, COUNT(*) FROM topics GROUP BY status")
            counts = {r["status"]: int(r["count"]) for r in cur.fetchall()}
            cur.execute("SELECT COUNT(*) FROM errors WHERE created_at > NOW() - INTERVAL '24h'")
            errors_today = cur.fetchone()[0]
    finally:
        conn.close()
    return jsonify({"counts": counts, "errors_today": errors_today})

# ─────────────────────────────────────────────
# Run
# ─────────────────────────────────────────────
if __name__ == "__main__":
    port = int(os.getenv("PORT", 5000))
    debug = bool(int(os.getenv("DEBUG", "1")))
    print(f"\n📺 Adora Studios Command Center")
    print(f"   URL:      http://localhost:{port}")
    print(f"   Password: {ADMIN_PASSWORD}")
    print(f"   DB:       {DATABASE_URL[:40]}...")
    print(f"   GitHub:   {'configured' if GITHUB_TOKEN else 'NOT SET (trigger disabled)'}\n")
    app.run(debug=debug, host="0.0.0.0", port=port)