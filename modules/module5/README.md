# Module 5 — Adora Studios Command Center

## Files
- `command_center.py` — single-file Flask app
- `requirements.txt` — pip deps

## Quick Start (local)

```bash
cd modules/module5
pip install -r requirements.txt
python command_center.py
# open http://localhost:5000
# password: admin (change via ADMIN_PASSWORD env var)
```

## Environment Variables

| Variable | Required | Description |
|---|---|---|
| `DATABASE_URL` | ✅ | Supabase connection string |
| `ADMIN_PASSWORD` | ✅ | Login password (default: `admin`) |
| `GITHUB_TOKEN` | for trigger | GitHub PAT with `repo` + `workflow` scope |
| `GITHUB_REPO_OWNER` | for trigger | `adorastd-coder` |
| `GITHUB_REPO_NAME` | for trigger | `ytsyspj2` |
| `GITHUB_WORKFLOW_ID` | for trigger | `pipeline.yml` |
| `FLASK_SECRET` | optional | Session secret (change in prod) |
| `PORT` | optional | Default 5000 |

Or add to `env/config.ini`:
```ini
[admin]
password = yourpassword

[github]
token = ghp_xxx
repo_owner = adorastd-coder
repo_name = ytsyspj2
workflow_id = pipeline.yml
```

## GitHub Token Setup
1. github.com → Settings → Developer settings → Personal access tokens → Fine-grained
2. Repository: ytsyspj2
3. Permissions: Actions (read+write), Contents (read)
4. Copy token → set as `GITHUB_TOKEN` env var

## Deploy to PythonAnywhere (free)
1. Sign up at pythonanywhere.com
2. Upload `command_center.py` + `requirements.txt`
3. Web tab → Add new web app → Flask → Python 3.11
4. Set WSGI file to point to `command_center.app`
5. Set env vars in the WSGI config
6. Done — you get `yourname.pythonanywhere.com`

## Deploy to Railway (free tier)
1. railway.app → New project → Deploy from GitHub
2. Add env vars in Railway dashboard
3. Done — gets a public URL

## Features
- Dashboard: status counts, last run, error table, 7-day chart
- Topics: paginated list, filter by status, edit/reset/delete
- Edit: set custom script → scripted, set meta → meta, mark uploaded
- Inject: add fact bypassing scraper
- Pipeline: trigger GitHub Actions, view last 5 runs
- Logs: last 200 lines of each module log, color-coded
- Export: all topics as CSV
- Clear old errors (>7 days)
- Password protected
- Mobile responsive
- JSON API at /api/stats for future APK
