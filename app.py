import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import Cookie, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel

import job_agent

BASE_DIR = Path(__file__).parent.resolve()
DB_PATH = BASE_DIR / "jobs.db"
CONFIG_PATH = BASE_DIR / "config.json"
DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
APP_PASSWORD = os.getenv("APP_PASSWORD", "").strip()
IS_CLOUD = bool(os.getenv("SPACE_ID") or os.getenv("RENDER") or os.getenv("CLOUD_MODE"))

app = FastAPI(title="Kass Job Agent PWA")
scan_running = False


def make_auth_token(password: str) -> str:
    return hmac.new(password.encode(), b"kass-job-agent-session", hashlib.sha256).hexdigest()


def verify_auth(session_token: Optional[str] = Cookie(default=None)):
    if not APP_PASSWORD:
        return True
    if session_token and hmac.compare_digest(session_token, make_auth_token(APP_PASSWORD)):
        return True
    raise HTTPException(status_code=401, detail="Unauthorized")


class DBWrapper:
    """Unified cursor wrapper supporting both PostgreSQL (psycopg) and local SQLite."""

    def __init__(self):
        self.is_pg = bool(DATABASE_URL)
        if self.is_pg:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row)
        else:
            self.conn = sqlite3.connect(DB_PATH)
            self.conn.row_factory = sqlite3.Row

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.conn.rollback()
        else:
            self.conn.commit()
        self.conn.close()

    def execute(self, sql: str, params: tuple | list = ()):
        if self.is_pg:
            sql = sql.replace("?", "%s")
            sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
            if "INSERT OR IGNORE INTO jobs" in sql:
                sql = sql.replace("INSERT OR IGNORE INTO jobs", "INSERT INTO jobs") + " ON CONFLICT (link) DO NOTHING"
            elif "INSERT OR IGNORE INTO seen_urls" in sql:
                sql = sql.replace("INSERT OR IGNORE INTO seen_urls", "INSERT INTO seen_urls") + " ON CONFLICT (link) DO NOTHING"
        cur = self.conn.cursor()
        cur.execute(sql, tuple(params))
        return cur


def init_db() -> None:
    with DBWrapper() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                link TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                source TEXT DEFAULT '',
                location TEXT DEFAULT '',
                score INTEGER DEFAULT 0,
                reason TEXT DEFAULT '',
                matching_skills TEXT DEFAULT '',
                outreach_hook TEXT DEFAULT '',
                cover_letter TEXT DEFAULT '',
                status TEXT DEFAULT 'new',
                created_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_urls (
                link TEXT PRIMARY KEY
            )
            """
        )
    migrate_existing_files()


def migrate_existing_files() -> None:
    """Import local shortlist markdown, seen_jobs.json, and applied_log.json into DB."""
    applied_path = BASE_DIR / "applied_log.json"
    seen_path = BASE_DIR / "seen_jobs.json"
    applied = set(json.loads(applied_path.read_text())) if applied_path.exists() else set()
    seen = set(json.loads(seen_path.read_text())) if seen_path.exists() else set()

    with DBWrapper() as db:
        for url in seen | applied:
            db.execute("INSERT OR IGNORE INTO seen_urls (link) VALUES (?)", (url,))

        for md_file in sorted(BASE_DIR.glob("shortlist_*.md")):
            md_text = md_file.read_text()
            for block in md_text.split("## ")[1:]:
                lines = block.splitlines()
                m_head = re.match(r"\[(\d+)/10\]\s+(.+?)\s+@\s+(.+)", lines[0])
                m_url = re.search(r"\*\*Apply Link:\*\*\s+(\S+)", block)
                if not (m_head and m_url):
                    continue
                score = int(m_head.group(1))
                title = m_head.group(2).strip()
                company = m_head.group(3).strip()
                link = m_url.group(1).strip()

                m_src = re.search(r"\*\*Source:\*\*\s+(.+)", block)
                m_loc = re.search(r"\*\*Location Policy:\*\*\s+(.+)", block)
                m_skills = re.search(r"\*\*Matching Skills:\*\*\s+(.+)", block)
                m_hook = re.search(r"\*\*Outreach Hook:\*\*\s+(.+)", block)
                m_cl = re.search(r"\*\*Cover Letter File:\*\*\s+`([^`]+)`", block)

                cl_text = ""
                if m_cl and (BASE_DIR / m_cl.group(1)).exists():
                    cl_text = (BASE_DIR / m_cl.group(1)).read_text()

                status = "applied" if link in applied else "new"
                db.execute(
                    """
                    INSERT OR IGNORE INTO jobs
                    (link, title, company, source, location, score, matching_skills, outreach_hook, cover_letter, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        link,
                        title,
                        company,
                        m_src.group(1).strip() if m_src else "",
                        m_loc.group(1).strip() if m_loc else "",
                        score,
                        m_skills.group(1).strip() if m_skills else "",
                        m_hook.group(1).strip() if m_hook else "",
                        cl_text,
                        status,
                        datetime.now().isoformat(),
                    ),
                )


class StatusUpdate(BaseModel):
    status: str


@app.on_event("startup")
def on_startup():
    init_db()


@app.post("/api/login")
def login(password: str = Form(...)):
    if not APP_PASSWORD or hmac.compare_digest(password.strip(), APP_PASSWORD):
        resp = RedirectResponse(url="/", status_code=303)
        if APP_PASSWORD:
            resp.set_cookie(
                key="session_token",
                value=make_auth_token(APP_PASSWORD),
                httponly=True,
                samesite="lax",
                max_age=60 * 60 * 24 * 30,
            )
        return resp
    return HTMLResponse(login_page_html(error="Invalid password"), status_code=401)


@app.get("/api/profile", dependencies=[Depends(verify_auth)])
def get_profile():
    cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    return {
        "full_name": cfg.get("full_name", "Kassahun Takele"),
        "email": cfg.get("email", "kass3me@gmail.com"),
        "phone": cfg.get("phone", ""),
        "location": cfg.get("location", "Addis Ababa, Ethiopia"),
        "linkedin": cfg.get("linkedin", "https://www.linkedin.com/in/kassahun-takele-a98a6b225"),
        "github": cfg.get("github", "https://github.com/kassOmega"),
        "portfolio": cfg.get("portfolio", ""),
        "is_cloud": IS_CLOUD,
        "db_mode": "PostgreSQL" if DATABASE_URL else "SQLite (Local)",
    }


@app.get("/api/jobs", dependencies=[Depends(verify_auth)])
def list_jobs(status: Optional[str] = None, min_score: int = 0):
    with DBWrapper() as db:
        query = "SELECT * FROM jobs WHERE score >= ?"
        params: list = [min_score]
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY score DESC, id DESC"
        rows = db.execute(query, params).fetchall()
        return {"jobs": [dict(r) for r in rows], "scan_running": scan_running}


@app.patch("/api/jobs/{job_id}/status", dependencies=[Depends(verify_auth)])
def update_status(job_id: int, payload: StatusUpdate):
    with DBWrapper() as db:
        row = db.execute("SELECT link FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        db.execute("UPDATE jobs SET status = ? WHERE id = ?", (payload.status, job_id))

        if payload.status == "applied" and not DATABASE_URL:
            applied_path = BASE_DIR / "applied_log.json"
            applied = job_agent.load_json_set(applied_path)
            applied.add(dict(row)["link"])
            job_agent.save_json_set(applied_path, applied)
    return {"ok": True}


@app.post("/api/jobs/{job_id}/autofill", dependencies=[Depends(verify_auth)])
async def trigger_autofill(job_id: int):
    if IS_CLOUD:
        raise HTTPException(status_code=400, detail="Playwright auto-fill is only available on local Mac")
    with DBWrapper() as db:
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        job = dict(row)

    asyncio.create_task(_run_browser_fill(job))
    return {"ok": True, "message": f"Opening Chrome for {job['title']} @ {job['company']}..."}


async def _run_browser_fill(job: dict):
    from playwright.async_api import async_playwright

    cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else getattr(job_agent, "CONFIG", {})
    cv_path = (BASE_DIR / cfg.get("cv_pdf_path", "Kassahun_Takele_CV.pdf")).resolve()

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome", headless=False, slow_mo=120)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()

        try:
            await page.goto(job["link"], wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2000)

            apply_btn = page.get_by_role("link", name=re.compile(r"apply", re.I)).first
            if await apply_btn.count() > 0:
                href = await apply_btn.get_attribute("href")
                if href and href.startswith("http") and href != page.url:
                    await page.goto(href, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(2000)

            field_mappings = [
                (r"full\s*name|^name$|_systemfield_name", cfg.get("full_name", "Kassahun Takele")),
                (r"first\s*name", cfg.get("first_name", "Kassahun")),
                (r"last\s*name|surname", cfg.get("last_name", "Takele")),
                (r"email", cfg.get("email", "kass3me@gmail.com")),
                (r"phone|mobile", cfg.get("phone", "")),
                (r"location|city|country", cfg.get("location", "Addis Ababa, Ethiopia")),
                (r"linkedin", cfg.get("linkedin", "https://www.linkedin.com/in/kassahun-takele-a98a6b225")),
                (r"github", cfg.get("github", "https://github.com/kassOmega")),
                (r"portfolio|website|personal\s*url", cfg.get("portfolio", "")),
            ]

            inputs = page.locator('input[type="text"], input[type="email"], input[type="tel"], input[type="url"], input:not([type])')
            for i in range(await inputs.count()):
                inp = inputs.nth(i)
                if not await inp.is_visible() or (await inp.input_value()).strip():
                    continue
                aria = await inp.get_attribute("aria-label") or ""
                placeholder = await inp.get_attribute("placeholder") or ""
                name_attr = await inp.get_attribute("name") or ""
                inp_id = await inp.get_attribute("id") or ""
                label_text = ""
                if inp_id:
                    lbl = page.locator(f'label[for="{inp_id}"]')
                    if await lbl.count() > 0:
                        label_text = await lbl.first.inner_text()
                if not label_text:
                    labelledby = await inp.get_attribute("aria-labelledby") or ""
                    for lid in labelledby.split():
                        l_el = page.locator(f"#{lid}")
                        if await l_el.count() > 0:
                            label_text += " " + (await l_el.first.inner_text())
                if not label_text.strip():
                    p_lbl = inp.locator("xpath=preceding::label[1]").first
                    if await p_lbl.count() > 0:
                        label_text = await p_lbl.inner_text()

                combined_meta = f"{label_text} {aria} {placeholder} {name_attr}".lower()
                for pattern, value in field_mappings:
                    if value and re.search(pattern, combined_meta):
                        await inp.fill(value)
                        break

            textareas = page.locator("textarea")
            custom_questions = []
            ta_elements = []

            for i in range(await textareas.count()):
                ta = textareas.nth(i)
                if not await ta.is_visible():
                    continue
                ta_id = await ta.get_attribute("id") or ""
                lbl_text = ""
                if ta_id:
                    lbl = page.locator(f'label[for="{ta_id}"]')
                    if await lbl.count() > 0:
                        lbl_text = (await lbl.first.inner_text()).strip()
                if not lbl_text:
                    labelledby = await ta.get_attribute("aria-labelledby") or ""
                    for lid in labelledby.split():
                        l_el = page.locator(f"#{lid}")
                        if await l_el.count() > 0:
                            lbl_text += " " + (await l_el.first.inner_text())
                    lbl_text = lbl_text.strip()
                if not lbl_text:
                    parent_lbl = ta.locator("xpath=preceding::label[1]").first
                    if await parent_lbl.count() > 0:
                        lbl_text = (await parent_lbl.inner_text()).strip()
                if not lbl_text:
                    lbl_text = (await ta.get_attribute("aria-label") or await ta.get_attribute("placeholder") or "").strip()

                if re.search(r"cover\s*letter|additional\s*info", lbl_text, re.I) and job.get("cover_letter"):
                    await ta.fill(job["cover_letter"])
                elif lbl_text:
                    custom_questions.append(lbl_text)
                    ta_elements.append((lbl_text, ta))

            if custom_questions and hasattr(job_agent, "draft_custom_answers"):
                ai_answers = await asyncio.to_thread(job_agent.draft_custom_answers, job["title"], custom_questions)
                for q_text, ta in ta_elements:
                    if q_text in ai_answers:
                        await ta.fill(ai_answers[q_text])

            file_inputs = page.locator('input[type="file"]')
            if cv_path.exists() and await file_inputs.count() > 0:
                await file_inputs.last.set_input_files(str(cv_path))

            await page.wait_for_event("close", timeout=0)
        except Exception as exc:
            print(f"[!] Browser auto-fill notice: {exc}")
        finally:
            await browser.close()


@app.post("/api/scan", dependencies=[Depends(verify_auth)])
async def start_scan():
    global scan_running
    if scan_running:
        return {"ok": False, "message": "Scan already in progress"}
    asyncio.create_task(_run_background_scan())
    return {"ok": True, "message": "Background job scan started!"}


@app.api_route("/api/cron/scan", methods=["GET", "POST"])
async def cron_scan(key: str = Query(default="")):
    """Endpoint for cron-job.org to trigger 4-hour automated scans."""
    if APP_PASSWORD and not hmac.compare_digest(key, APP_PASSWORD):
        raise HTTPException(status_code=401, detail="Invalid cron key")
    if scan_running:
        return {"ok": False, "message": "Scan already in progress"}
    asyncio.create_task(_run_background_scan())
    return {"ok": True, "message": "Cron job scan triggered"}


async def _run_background_scan():
    global scan_running
    scan_running = True
    try:
        cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else getattr(job_agent, "CONFIG", {})
        with DBWrapper() as db:
            seen = {dict(r)["link"] for r in db.execute("SELECT link FROM seen_urls").fetchall()}

        raw_jobs = []
        if cfg.get("greenhouse_boards"):
            raw_jobs.extend(await asyncio.to_thread(job_agent.fetch_greenhouse_jobs, cfg["greenhouse_boards"]))
        if cfg.get("ashby_boards"):
            raw_jobs.extend(await asyncio.to_thread(job_agent.fetch_ashby_jobs, cfg["ashby_boards"]))
        if cfg.get("lever_boards"):
            raw_jobs.extend(await asyncio.to_thread(job_agent.fetch_lever_jobs, cfg["lever_boards"]))

        new_candidates = []
        new_seen_links = []
        for j in raw_jobs:
            link = j.get("link") or j.get("url")
            if not link or link in seen:
                continue
            seen.add(link)
            new_seen_links.append(link)
            if job_agent.passes_local_filter(j.get("title", ""), j.get("location", ""), j.get("description", "")):
                j["link"] = link
                new_candidates.append(j)

        with DBWrapper() as db:
            for link in new_seen_links:
                db.execute("INSERT OR IGNORE INTO seen_urls (link) VALUES (?)", (link,))

        top_alerts = []
        for cand in new_candidates:
            ev = await asyncio.to_thread(job_agent.evaluate_job, cand["title"], cand.get("description", ""))
            if not ev or ev.score < 7:
                continue
            with DBWrapper() as db:
                db.execute(
                    """
                    INSERT OR IGNORE INTO jobs
                    (link, title, company, source, location, score, reason, matching_skills, outreach_hook, cover_letter, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                    """,
                    (
                        cand["link"],
                        cand["title"],
                        cand.get("company", ""),
                        cand.get("source", ""),
                        getattr(ev, "location_policy", cand.get("location", "")),
                        ev.score,
                        getattr(ev, "reason", ""),
                        ", ".join(getattr(ev, "matching_skills", [])),
                        getattr(ev, "outreach_hook", ""),
                        getattr(ev, "cover_letter", ""),
                        datetime.now().isoformat(),
                    ),
                )
            if ev.score >= 8:
                top_alerts.append(f"• [{ev.score}/10] {cand['title']} @ {cand.get('company', '')}\n  {cand['link']}")

        if top_alerts and hasattr(job_agent, "send_telegram"):
            msg = f"🚀 *{len(top_alerts)} New Top Remote Matches!*\n\n" + "\n\n".join(top_alerts[:10])
            await asyncio.to_thread(job_agent.send_telegram, msg)
    except Exception as exc:
        print(f"[!] Background scan error: {exc}")
    finally:
        scan_running = False


@app.post("/api/cv", dependencies=[Depends(verify_auth)])
async def upload_cv(file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported")
    dest = BASE_DIR / "Kassahun_Takele_CV.pdf"
    dest.write_bytes(await file.read())
    return {"ok": True, "filename": dest.name}


@app.get("/api/cv/download", dependencies=[Depends(verify_auth)])
def download_cv():
    dest = BASE_DIR / "Kassahun_Takele_CV.pdf"
    if not dest.exists():
        raise HTTPException(status_code=404, detail="CV not found")
    return FileResponse(dest, filename="Kassahun_Takele_CV.pdf", media_type="application/pdf")


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        content={
            "name": "Kass Job Agent",
            "short_name": "JobAgent",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#020617",
            "theme_color": "#10b981",
            "icons": [
                {
                    "src": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 128 128'%3E%3Crect width='128' height='128' rx='28' fill='%2310b981'/%3E%3Ctext x='64' y='84' font-size='64' text-anchor='middle' fill='%23020617' font-family='sans-serif' font-weight='bold'%3EK%3C/text%3E%3C/svg%3E",
                    "sizes": "128x128",
                    "type": "image/svg+xml",
                }
            ],
        },
        media_type="application/manifest+json",
    )


@app.get("/sw.js")
def service_worker():
    sw_code = """
const CACHE = 'kass-job-agent-v2';
self.addEventListener('install', (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(['/'])));
  self.skipWaiting();
});
self.addEventListener('fetch', (e) => {
  if (e.request.url.includes('/api/')) return;
  e.respondWith(fetch(e.request).catch(() => caches.match(e.request)));
});
"""
    return Response(content=sw_code, media_type="application/javascript")


def login_page_html(error: str = "") -> str:
    err_html = f'<p class="text-rose-400 text-xs mb-3">{error}</p>' if error else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <title>Unlock Kass Job Agent</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen flex items-center justify-center p-6">
  <form method="POST" action="/api/login" class="w-full max-w-sm bg-slate-900 border border-slate-800 rounded-2xl p-6 shadow-xl">
    <h1 class="text-lg font-bold text-emerald-400 mb-1">Kass Job Agent</h1>
    <p class="text-xs text-slate-400 mb-5">Enter your PIN / password to unlock your job queue.</p>
    {err_html}
    <input type="password" name="password" placeholder="App Password" autofocus required
      class="w-full bg-slate-950 border border-slate-700 rounded-xl px-4 py-3 text-sm text-white mb-4 focus:outline-none focus:border-emerald-500" />
    <button type="submit" class="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-sm py-3 rounded-xl">
      Unlock Dashboard
    </button>
  </form>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse)
def index(session_token: Optional[str] = Cookie(default=None)):
    if APP_PASSWORD and (not session_token or not hmac.compare_digest(session_token, make_auth_token(APP_PASSWORD))):
        return HTMLResponse(login_page_html())

    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <meta name="theme-color" content="#10b981" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="JobAgent" />
  <link rel="manifest" href="/manifest.webmanifest" />
  <title>Kass Job Agent</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen font-sans pb-16">
  <header class="sticky top-0 z-20 bg-slate-900/95 backdrop-blur border-b border-slate-800 px-4 sm:px-6 py-3.5">
    <div class="max-w-5xl mx-auto flex flex-wrap items-center justify-between gap-3">
      <div>
        <div class="flex items-center gap-2">
          <h1 class="text-lg sm:text-xl font-bold tracking-tight text-emerald-400">Kass Job Agent</h1>
          <span id="dbBadge" class="text-[10px] px-2 py-0.5 rounded-full bg-slate-800 text-slate-300 border border-slate-700">...</span>
        </div>
        <p class="text-[11px] text-slate-400">Synced Desktop + iPhone Remote Pipeline</p>
      </div>
      <div class="flex flex-wrap items-center gap-2">
        <a href="/api/cv/download" class="bg-slate-800 hover:bg-slate-700 text-xs font-medium px-3 py-2 rounded-lg border border-slate-700">
          CV PDF
        </a>
        <label class="cursor-pointer bg-slate-800 hover:bg-slate-700 text-xs font-medium px-3 py-2 rounded-lg border border-slate-700">
          <span>Upload CV</span>
          <input type="file" id="cvInput" accept=".pdf" class="hidden" onchange="uploadCV(event)" />
        </label>
        <button id="scanBtn" onclick="triggerScan()" class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3.5 py-2 rounded-lg transition">
          Scan Now
        </button>
      </div>
    </div>
  </header>

  <main class="max-w-5xl mx-auto px-4 sm:px-6 py-5">
    <!-- Quick Copy Bar for iPhone Applications -->
    <div class="bg-slate-900/80 border border-slate-800 rounded-xl p-3 mb-5 flex flex-wrap items-center gap-2">
      <span class="text-[11px] font-semibold text-slate-400 mr-1">1-Tap Copy:</span>
      <button onclick="copyProfile('full_name', 'Full Name')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">Name</button>
      <button onclick="copyProfile('email', 'Email')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">Email</button>
      <button onclick="copyProfile('linkedin', 'LinkedIn URL')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">LinkedIn</button>
      <button onclick="copyProfile('github', 'GitHub URL')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">GitHub</button>
      <button onclick="copyProfile('location', 'Location')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">Location</button>
    </div>

    <div class="flex flex-wrap items-center justify-between gap-3 mb-5">
      <div class="flex gap-1.5 overflow-x-auto pb-1">
        <button data-status="new" onclick="setFilter('new')" class="tab-btn bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap">New Queue</button>
        <button data-status="applied" onclick="setFilter('applied')" class="tab-btn bg-slate-900 text-slate-400 border border-slate-800 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap">Applied</button>
        <button data-status="skipped" onclick="setFilter('skipped')" class="tab-btn bg-slate-900 text-slate-400 border border-slate-800 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap">Skipped</button>
        <button data-status="all" onclick="setFilter('all')" class="tab-btn bg-slate-900 text-slate-400 border border-slate-800 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap">All</button>
      </div>
      <div class="text-xs text-slate-400" id="statsLabel">Loading roles...</div>
    </div>

    <div id="toast" class="hidden fixed bottom-6 left-1/2 -translate-x-1/2 bg-slate-800 border border-emerald-500/60 text-emerald-300 text-xs font-medium px-4 py-2.5 rounded-full shadow-2xl z-50 whitespace-nowrap"></div>
    <div id="jobsList" class="grid gap-4"></div>
  </main>

  <script>
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }

    let currentStatus = 'new';
    let profile = {};

    function showToast(msg) {
      const t = document.getElementById('toast');
      t.textContent = msg;
      t.classList.remove('hidden');
      setTimeout(() => t.classList.add('hidden'), 2800);
    }

    async function loadProfile() {
      const res = await fetch('/api/profile');
      if (res.status === 401) { window.location.reload(); return; }
      profile = await res.json();
      document.getElementById('dbBadge').textContent = profile.db_mode || '';
    }

    function copyProfile(key, label) {
      if (!profile[key]) { showToast(`No ${label} configured`); return; }
      navigator.clipboard.writeText(profile[key]);
      showToast(`Copied ${label}!`);
    }

    function setFilter(status) {
      currentStatus = status;
      document.querySelectorAll('.tab-btn').forEach(btn => {
        const active = btn.dataset.status === status;
        btn.className = active
          ? 'tab-btn bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap'
          : 'tab-btn bg-slate-900 text-slate-400 border border-slate-800 px-3 py-1.5 rounded-lg text-xs font-medium whitespace-nowrap';
      });
      loadJobs();
    }

    async function loadJobs() {
      const res = await fetch(`/api/jobs?status=${currentStatus}`);
      if (res.status === 401) { window.location.reload(); return; }
      const data = await res.json();
      const list = document.getElementById('jobsList');
      document.getElementById('statsLabel').textContent = `${data.jobs.length} role(s)`;

      const scanBtn = document.getElementById('scanBtn');
      scanBtn.textContent = data.scan_running ? 'Scanning...' : 'Scan Now';
      scanBtn.disabled = data.scan_running;

      if (!data.jobs.length) {
        list.innerHTML = `<div class="bg-slate-900/60 border border-slate-800 rounded-xl p-8 text-center text-sm text-slate-400">No jobs in this view yet.</div>`;
        return;
      }

      list.innerHTML = data.jobs.map(j => `
        <div class="bg-slate-900 border border-slate-800 rounded-xl p-4 sm:p-5 flex flex-col gap-3">
          <div class="flex flex-wrap items-start justify-between gap-3">
            <div>
              <div class="flex flex-wrap items-center gap-2">
                <span class="px-2 py-0.5 rounded text-xs font-bold ${j.score >= 9 ? 'bg-emerald-500/20 text-emerald-300' : 'bg-sky-500/20 text-sky-300'}">${j.score}/10</span>
                <h2 class="text-base font-semibold text-white">${escapeHtml(j.title)}</h2>
                <span class="text-sm text-slate-400">@ ${escapeHtml(j.company)}</span>
              </div>
              <p class="text-xs text-slate-400 mt-1">${escapeHtml(j.location || 'Remote')} ${j.matching_skills ? '• ' + escapeHtml(j.matching_skills) : ''}</p>
            </div>
            <div class="flex flex-wrap items-center gap-2">
              ${!profile.is_cloud ? `
                <button onclick="autoFill(${j.id})" class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3.5 py-2 rounded-lg">
                  Auto-Fill in Chrome
                </button>
              ` : ''}
              <a href="${j.link}" target="_blank" class="${profile.is_cloud ? 'bg-emerald-500 text-slate-950 font-semibold' : 'bg-slate-800 text-slate-200'} text-xs px-3.5 py-2 rounded-lg">
                Apply Link ↗
              </a>
              ${j.status !== 'applied' ? `<button onclick="markStatus(${j.id}, 'applied')" class="bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 border border-sky-500/30 text-xs px-3 py-2 rounded-lg">Mark Applied</button>` : ''}
              ${j.status === 'new' ? `<button onclick="markStatus(${j.id}, 'skipped')" class="bg-slate-800 hover:bg-rose-950 text-slate-400 hover:text-rose-300 text-xs px-3 py-2 rounded-lg">Skip</button>` : ''}
            </div>
          </div>

          ${j.outreach_hook ? `
            <div class="bg-slate-950/70 border border-slate-800/80 rounded-lg p-3 text-xs text-slate-300 flex items-start justify-between gap-2">
              <div><span class="text-emerald-400 font-semibold">Hook:</span> ${escapeHtml(j.outreach_hook)}</div>
              <button onclick="copyField(${j.id}, 'outreach_hook', 'Outreach hook')" class="shrink-0 bg-slate-800 px-2.5 py-1 rounded text-[11px] text-slate-200">Copy</button>
            </div>
          ` : ''}

          ${j.cover_letter ? `
            <div class="flex items-center gap-2">
              <button onclick="copyField(${j.id}, 'cover_letter', 'Cover letter')" class="bg-slate-800 hover:bg-slate-700 text-emerald-300 text-xs px-3 py-1.5 rounded-lg border border-slate-700">
                Copy Tailored Cover Letter
              </button>
              <details class="text-xs text-slate-400 flex-1">
                <summary class="cursor-pointer hover:text-slate-200">Preview</summary>
                <div class="mt-2 bg-slate-950 border border-slate-800 rounded-lg p-3 whitespace-pre-wrap text-slate-300">${escapeHtml(j.cover_letter)}</div>
              </details>
            </div>
          ` : ''}
        </div>
      `).join('');
      window._jobsMap = Object.fromEntries(data.jobs.map(j => [j.id, j]));
    }

    function escapeHtml(str) {
      return (str || '').replace(/[&<>"']/g, m => ({'&':'&','<':'<','>':'>','"':'"',"'":'''}[m]));
    }

    function copyField(id, field, label) {
      const val = window._jobsMap[id]?.[field] || '';
      navigator.clipboard.writeText(val);
      showToast(`${label} copied!`);
    }

    async function autoFill(id) {
      const res = await fetch(`/api/jobs/${id}/autofill`, { method: 'POST' });
      const data = await res.json();
      showToast(data.message || 'Launching Chrome...');
    }

    async function markStatus(id, status) {
      await fetch(`/api/jobs/${id}/status`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ status })
      });
      showToast(`Marked as ${status}`);
      loadJobs();
    }

    async function triggerScan() {
      const res = await fetch('/api/scan', { method: 'POST' });
      const data = await res.json();
      showToast(data.message);
      loadJobs();
    }

    async function uploadCV(e) {
      const file = e.target.files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append('file', file);
      const res = await fetch('/api/cv', { method: 'POST', body: fd });
      if (res.ok) showToast('Updated Kassahun_Takele_CV.pdf!');
      else showToast('Failed to upload CV');
    }

    loadProfile().then(loadJobs);
  </script>
</body>
</html>"""
