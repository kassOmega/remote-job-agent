import asyncio
import base64
import json
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel

import job_agent

BASE_DIR = Path(__file__).parent.resolve()
DB_PATH = BASE_DIR / "jobs.db"
CONFIG_PATH = BASE_DIR / "config.json"
ENV_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
ENV_GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
IS_CLOUD = bool(os.getenv("SPACE_ID") or os.getenv("RENDER") or os.getenv("CLOUD_MODE"))

app = FastAPI(title="Remote Job Agent PWA")
active_scans: set[str] = set()


def resolve_credentials(request: Optional[Request] = None) -> tuple[str, str]:
    db_url = ENV_DATABASE_URL
    gemini_key = ENV_GEMINI_API_KEY
    if request is not None:
        hdr_db = (request.headers.get("x-database-url") or "").strip()
        hdr_key = (request.headers.get("x-gemini-key") or "").strip()
        if hdr_db:
            db_url = hdr_db
        if hdr_key:
            gemini_key = hdr_key
    return db_url, gemini_key


class DBWrapper:
    """Unified cursor wrapper supporting Neon PostgreSQL (psycopg) and local SQLite."""

    def __init__(self, db_url: str = ""):
        self.db_url = (db_url or "").strip()
        self.is_pg = bool(self.db_url)
        if self.is_pg:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(self.db_url, row_factory=dict_row, connect_timeout=10)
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


def init_db(db_url: str = "") -> None:
    with DBWrapper(db_url) as db:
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
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )


def get_setting(db: DBWrapper, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return dict(row)["value"] if row else default


def set_setting(db: DBWrapper, key: str, value: str) -> None:
    if db.is_pg:
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (key, value),
        )
    else:
        db.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def load_user_profile(db_url: str) -> dict:
    local_cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    with DBWrapper(db_url) as db:
        raw = get_setting(db, "profile_json", "")
        cv_summary = get_setting(db, "cv_summary", "")
        cv_filename = get_setting(db, "cv_filename", "")
        setup_done = get_setting(db, "setup_completed", "") == "true"

    stored = json.loads(raw) if raw else {}
    # If server has env vars + local config already seeded, allow immediate access
    has_env_defaults = bool(ENV_DATABASE_URL and ENV_GEMINI_API_KEY and local_cfg.get("full_name"))
    return {
        "setup_completed": setup_done or has_env_defaults,
        "full_name": stored.get("full_name") or local_cfg.get("full_name", ""),
        "email": stored.get("email") or local_cfg.get("email", ""),
        "phone": stored.get("phone") or local_cfg.get("phone", ""),
        "location": stored.get("location") or local_cfg.get("location", ""),
        "linkedin": stored.get("linkedin") or local_cfg.get("linkedin", ""),
        "github": stored.get("github") or local_cfg.get("github", ""),
        "portfolio": stored.get("portfolio") or local_cfg.get("portfolio", ""),
        "cv_summary": cv_summary,
        "cv_filename": cv_filename or ("Kassahun_Takele_CV.pdf" if (BASE_DIR / "Kassahun_Takele_CV.pdf").exists() else ""),
        "has_server_db": bool(ENV_DATABASE_URL),
        "has_server_gemini": bool(ENV_GEMINI_API_KEY),
        "is_cloud": IS_CLOUD,
        "db_mode": "PostgreSQL" if db_url else "SQLite (Local)",
    }


class StatusUpdate(BaseModel):
    status: str


@app.on_event("startup")
def on_startup():
    if ENV_DATABASE_URL or not IS_CLOUD:
        try:
            init_db(ENV_DATABASE_URL)
        except Exception as exc:
            print(f"[!] Startup DB notice: {exc}")


@app.get("/api/profile")
def get_profile(request: Request):
    db_url, gemini_key = resolve_credentials(request)
    if IS_CLOUD and not db_url:
        return {
            "setup_completed": False,
            "needs_db": True,
            "has_server_db": False,
            "has_server_gemini": bool(ENV_GEMINI_API_KEY),
            "is_cloud": IS_CLOUD,
            "db_mode": "Not Connected",
        }
    try:
        init_db(db_url)
        prof = load_user_profile(db_url)
        prof["has_gemini"] = bool(gemini_key)
        return prof
    except Exception as exc:
        return JSONResponse(
            status_code=400,
            content={"setup_completed": False, "error": f"Database connection failed: {exc}"},
        )


@app.post("/api/setup")
async def save_setup(
    request: Request,
    database_url: str = Form(default=""),
    gemini_api_key: str = Form(default=""),
    full_name: str = Form(default=""),
    email: str = Form(default=""),
    phone: str = Form(default=""),
    location: str = Form(default=""),
    linkedin: str = Form(default=""),
    github: str = Form(default=""),
    portfolio: str = Form(default=""),
    cv_summary: str = Form(default=""),
    cv_file: Optional[UploadFile] = File(default=None),
):
    hdr_db, hdr_key = resolve_credentials(request)
    db_url = database_url.strip() or hdr_db
    gem_key = gemini_api_key.strip() or hdr_key

    if IS_CLOUD and not db_url:
        raise HTTPException(status_code=400, detail="Neon PostgreSQL DATABASE_URL is required.")
    if not gem_key:
        raise HTTPException(status_code=400, detail="Gemini API Key is required.")
    if not full_name.strip():
        raise HTTPException(status_code=400, detail="Full Name is required.")

    try:
        init_db(db_url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not connect to Neon PostgreSQL: {exc}")

    profile_payload = {
        "full_name": full_name.strip(),
        "email": email.strip(),
        "phone": phone.strip(),
        "location": location.strip() or "Remote",
        "linkedin": linkedin.strip(),
        "github": github.strip(),
        "portfolio": portfolio.strip(),
    }

    extracted_summary = cv_summary.strip()
    pdf_b64 = ""
    pdf_name = ""

    if cv_file and cv_file.filename:
        if not cv_file.filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="CV must be a PDF file.")
        pdf_bytes = await cv_file.read()
        pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
        pdf_name = cv_file.filename
        if not extracted_summary:
            try:
                extracted_summary = await asyncio.to_thread(
                    job_agent.extract_cv_summary_from_pdf, pdf_bytes, profile_payload, gem_key
                )
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Gemini could not read CV PDF (check API key): {exc}")

    with DBWrapper(db_url) as db:
        existing_summary = get_setting(db, "cv_summary", "")
        final_summary = extracted_summary or existing_summary
        if not final_summary:
            raise HTTPException(status_code=400, detail="Please upload a CV PDF or paste your skills/experience summary.")
        set_setting(db, "profile_json", json.dumps(profile_payload))
        set_setting(db, "cv_summary", final_summary)
        set_setting(db, "setup_completed", "true")
        if pdf_b64:
            set_setting(db, "cv_pdf_b64", pdf_b64)
            set_setting(db, "cv_filename", pdf_name)

    return {
        "ok": True,
        "database_url": db_url,
        "gemini_api_key": gem_key,
        "cv_summary": final_summary,
    }


@app.get("/api/jobs")
def list_jobs(request: Request, status: Optional[str] = None, min_score: int = 0):
    db_url, _ = resolve_credentials(request)
    if IS_CLOUD and not db_url:
        return {"jobs": [], "scan_running": False}
    init_db(db_url)
    with DBWrapper(db_url) as db:
        query = "SELECT * FROM jobs WHERE score >= ?"
        params: list = [min_score]
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY score DESC, id DESC"
        rows = db.execute(query, params).fetchall()
        return {"jobs": [dict(r) for r in rows], "scan_running": (db_url or "local") in active_scans}


@app.patch("/api/jobs/{job_id}/status")
def update_status(request: Request, job_id: int, payload: StatusUpdate):
    db_url, _ = resolve_credentials(request)
    with DBWrapper(db_url) as db:
        row = db.execute("SELECT link FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        db.execute("UPDATE jobs SET status = ? WHERE id = ?", (payload.status, job_id))
    return {"ok": True}


@app.post("/api/jobs/{job_id}/autofill")
async def trigger_autofill(request: Request, job_id: int):
    if IS_CLOUD:
        raise HTTPException(status_code=400, detail="Playwright auto-fill is only available when running locally on desktop")
    db_url, gemini_key = resolve_credentials(request)
    with DBWrapper(db_url) as db:
        row = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        job = dict(row)
    prof = load_user_profile(db_url)
    asyncio.create_task(_run_browser_fill(job, prof, db_url, gemini_key))
    return {"ok": True, "message": f"Opening Chrome for {job['title']} @ {job['company']}..."}


async def _run_browser_fill(job: dict, prof: dict, db_url: str, gemini_key: str):
    from playwright.async_api import async_playwright

    cv_path = (BASE_DIR / "active_candidate_cv.pdf").resolve()
    with DBWrapper(db_url) as db:
        b64 = get_setting(db, "cv_pdf_b64", "")
    if b64:
        cv_path.write_bytes(base64.b64decode(b64))
    elif (BASE_DIR / "Kassahun_Takele_CV.pdf").exists():
        cv_path = (BASE_DIR / "Kassahun_Takele_CV.pdf").resolve()

    full_name = prof.get("full_name", "")
    parts = full_name.split()
    first_name = parts[0] if parts else ""
    last_name = " ".join(parts[1:]) if len(parts) > 1 else ""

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
                (r"full\s*name|^name$|_systemfield_name", full_name),
                (r"first\s*name", first_name),
                (r"last\s*name|surname", last_name),
                (r"email", prof.get("email", "")),
                (r"phone|mobile", prof.get("phone", "")),
                (r"location|city|country", prof.get("location", "")),
                (r"linkedin", prof.get("linkedin", "")),
                (r"github", prof.get("github", "")),
                (r"portfolio|website|personal\s*url", prof.get("portfolio", "")),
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
                    lbl_text = (await ta.get_attribute("aria-label") or await ta.get_attribute("placeholder") or "").strip()

                if re.search(r"cover\s*letter|additional\s*info", lbl_text, re.I) and job.get("cover_letter"):
                    await ta.fill(job["cover_letter"])
                elif lbl_text:
                    custom_questions.append(lbl_text)
                    ta_elements.append((lbl_text, ta))

            if custom_questions:
                ai_answers = await asyncio.to_thread(
                    job_agent.draft_custom_answers,
                    job["title"],
                    custom_questions,
                    prof.get("cv_summary", ""),
                    prof.get("location", ""),
                    full_name,
                    gemini_key,
                )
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


@app.post("/api/scan")
async def start_scan(request: Request):
    db_url, gemini_key = resolve_credentials(request)
    if IS_CLOUD and not db_url:
        raise HTTPException(status_code=400, detail="Complete setup first.")
    scan_key = db_url or "local"
    if scan_key in active_scans:
        return {"ok": False, "message": "Scan already in progress"}
    asyncio.create_task(_run_background_scan(db_url, gemini_key))
    return {"ok": True, "message": "Background job scan started!"}


@app.api_route("/api/cron/scan", methods=["GET", "POST"])
async def cron_scan(request: Request):
    """Passwordless endpoint for cron-job.org automated scans."""
    db_url, gemini_key = resolve_credentials(request)
    if not db_url:
        return {"ok": False, "message": "No server DATABASE_URL configured for cron."}
    if db_url in active_scans:
        return {"ok": False, "message": "Scan already in progress"}
    asyncio.create_task(_run_background_scan(db_url, gemini_key))
    return {"ok": True, "message": "Cron job scan triggered"}


async def _run_background_scan(db_url: str, gemini_key: str):
    scan_key = db_url or "local"
    active_scans.add(scan_key)
    try:
        init_db(db_url)
        prof = load_user_profile(db_url)
        cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else getattr(job_agent, "CONFIG", {})
        companies = json.loads((BASE_DIR / "companies.json").read_text()) if (BASE_DIR / "companies.json").exists() else {}

        gh_boards = cfg.get("greenhouse_boards") or companies.get("greenhouse", [])
        ashby_boards = cfg.get("ashby_boards") or companies.get("ashby", [])
        lever_boards = cfg.get("lever_boards") or companies.get("lever", [])

        with DBWrapper(db_url) as db:
            seen = {dict(r)["link"] for r in db.execute("SELECT link FROM seen_urls").fetchall()}

        raw_jobs = []
        if gh_boards:
            raw_jobs.extend(await asyncio.to_thread(job_agent.fetch_greenhouse_jobs, gh_boards))
        if ashby_boards:
            raw_jobs.extend(await asyncio.to_thread(job_agent.fetch_ashby_jobs, ashby_boards))
        if lever_boards:
            raw_jobs.extend(await asyncio.to_thread(job_agent.fetch_lever_jobs, lever_boards))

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

        with DBWrapper(db_url) as db:
            for link in new_seen_links:
                db.execute("INSERT OR IGNORE INTO seen_urls (link) VALUES (?)", (link,))

        for cand in new_candidates:
            ev = await asyncio.to_thread(
                job_agent.evaluate_job,
                cand["title"],
                cand.get("description", ""),
                prof.get("cv_summary", ""),
                prof.get("location", ""),
                prof.get("full_name", ""),
                gemini_key,
            )
            if not ev:
                continue
            score = getattr(ev, "match_score", getattr(ev, "score", 0))
            eligible = getattr(ev, "is_globally_eligible", True)
            if not eligible or score < 7:
                continue

            title_parts = cand["title"].split(" @ ", 1)
            clean_title = title_parts[0]
            company = cand.get("company") or (title_parts[1] if len(title_parts) > 1 else "")

            with DBWrapper(db_url) as db:
                db.execute(
                    """
                    INSERT OR IGNORE INTO jobs
                    (link, title, company, source, location, score, reason, matching_skills, outreach_hook, cover_letter, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                    """,
                    (
                        cand["link"],
                        clean_title,
                        company,
                        cand.get("source", ""),
                        getattr(ev, "location_restriction_reason", cand.get("location", "")),
                        score,
                        getattr(ev, "location_restriction_reason", ""),
                        ", ".join(getattr(ev, "matching_skills", [])),
                        getattr(ev, "tailored_pitch", ""),
                        getattr(ev, "cover_letter", ""),
                        datetime.now().isoformat(),
                    ),
                )
    except Exception as exc:
        print(f"[!] Background scan error: {exc}")
    finally:
        active_scans.discard(scan_key)


@app.post("/api/cv")
async def upload_cv(request: Request, file: UploadFile = File(...)):
    if not file.filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail="Only PDF files are supported")
    db_url, gemini_key = resolve_credentials(request)
    pdf_bytes = await file.read()
    prof = load_user_profile(db_url)

    extracted = ""
    if gemini_key:
        try:
            extracted = await asyncio.to_thread(
                job_agent.extract_cv_summary_from_pdf, pdf_bytes, prof, gemini_key
            )
        except Exception:
            extracted = ""

    with DBWrapper(db_url) as db:
        set_setting(db, "cv_pdf_b64", base64.b64encode(pdf_bytes).decode("ascii"))
        set_setting(db, "cv_filename", file.filename)
        if extracted:
            set_setting(db, "cv_summary", extracted)

    return {"ok": True, "filename": file.filename}


@app.get("/api/cv/download")
def download_cv(request: Request, db: str = ""):
    db_url, _ = resolve_credentials(request)
    effective_db = db.strip() or db_url
    with DBWrapper(effective_db) as conn:
        b64 = get_setting(conn, "cv_pdf_b64", "")
        fname = get_setting(conn, "cv_filename", "Candidate_CV.pdf")
    if b64:
        return Response(
            content=base64.b64decode(b64),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    fallback = BASE_DIR / "Kassahun_Takele_CV.pdf"
    if fallback.exists():
        return Response(
            content=fallback.read_bytes(),
            media_type="application/pdf",
            headers={"Content-Disposition": 'attachment; filename="Kassahun_Takele_CV.pdf"'},
        )
    raise HTTPException(status_code=404, detail="No CV uploaded yet")


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        content={
            "name": "Remote Job Agent",
            "short_name": "JobAgent",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#020617",
            "theme_color": "#10b981",
            "icons": [
                {
                    "src": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 128 128'%3E%3Crect width='128' height='128' rx='28' fill='%2310b981'/%3E%3Ctext x='64' y='84' font-size='64' text-anchor='middle' fill='%23020617' font-family='sans-serif' font-weight='bold'%3EJ%3C/text%3E%3C/svg%3E",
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
const CACHE = 'remote-job-agent-v3';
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


@app.get("/", response_class=HTMLResponse)
def index():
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
  <title>Remote Job Agent</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen font-sans pb-16">
  <header class="sticky top-0 z-20 bg-slate-900/95 backdrop-blur border-b border-slate-800 px-4 sm:px-6 py-3.5">
    <div class="max-w-5xl mx-auto flex flex-wrap items-center justify-between gap-3">
      <div>
        <div class="flex items-center gap-2">
          <h1 id="appTitle" class="text-lg sm:text-xl font-bold tracking-tight text-emerald-400">Remote Job Agent</h1>
          <span id="dbBadge" class="text-[10px] px-2 py-0.5 rounded-full bg-slate-800 text-slate-300 border border-slate-700">Connecting...</span>
        </div>
        <p class="text-[11px] text-slate-400">AI-Scored Remote Job Pipeline • Zero-Config Browser Setup</p>
      </div>
      <div id="headerActions" class="hidden flex flex-wrap items-center gap-2">
        <button onclick="openSetup(true)" class="bg-slate-800 hover:bg-slate-700 text-xs font-medium px-3 py-2 rounded-lg border border-slate-700">
          Settings & CV
        </button>
        <button onclick="downloadCV()" class="bg-slate-800 hover:bg-slate-700 text-xs font-medium px-3 py-2 rounded-lg border border-slate-700">
          CV PDF
        </button>
        <button id="scanBtn" onclick="triggerScan()" class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3.5 py-2 rounded-lg transition">
          Scan Now
        </button>
      </div>
    </div>
  </header>

  <main class="max-w-5xl mx-auto px-4 sm:px-6 py-5">
    <!-- FIRST-TIME SETUP WIZARD -->
    <section id="setupWizard" class="hidden max-w-2xl mx-auto">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5 sm:p-7 shadow-2xl">
        <div class="flex items-center justify-between gap-2 mb-2">
          <span class="text-[11px] font-semibold uppercase tracking-wider text-emerald-400">First-Time Setup</span>
          <button id="cancelSetupBtn" onclick="closeSetup()" class="hidden text-xs text-slate-400 hover:text-white">Back to Queue ×</button>
        </div>
        <h2 class="text-xl sm:text-2xl font-bold text-white mb-2">Connect Your Database, AI Key & CV</h2>
        <p class="text-xs sm:text-sm text-slate-400 mb-6">
          No server configuration or password needed. Your credentials stay in your browser and your own Neon PostgreSQL database.
        </p>

        <!-- Step-by-Step Mini Flow -->
        <div class="grid sm:grid-cols-3 gap-3 mb-6 text-xs">
          <div class="bg-slate-950 border border-slate-800 rounded-xl p-3.5">
            <div class="font-bold text-emerald-400 mb-1">1. Free Neon Database</div>
            <p class="text-slate-400 mb-2">Create a free Postgres project and copy the pooled connection string.</p>
            <a href="https://console.neon.tech/signup" target="_blank" class="inline-block text-sky-400 hover:underline font-medium">Open Neon Console ↗</a>
          </div>
          <div class="bg-slate-950 border border-slate-800 rounded-xl p-3.5">
            <div class="font-bold text-emerald-400 mb-1">2. Free Gemini API Key</div>
            <p class="text-slate-400 mb-2">Generate a free Google AI Studio API key to score roles and draft cover letters.</p>
            <a href="https://aistudio.google.com/apikey" target="_blank" class="inline-block text-sky-400 hover:underline font-medium">Get Gemini Key ↗</a>
          </div>
          <div class="bg-slate-950 border border-slate-800 rounded-xl p-3.5">
            <div class="font-bold text-emerald-400 mb-1">3. Upload CV & Launch</div>
            <p class="text-slate-400 mb-2">Upload your resume PDF below—AI reads it automatically and starts matching jobs.</p>
            <a href="https://dashboard.render.com" target="_blank" class="inline-block text-slate-400 hover:text-slate-200 underline">Self-host on Render ↗</a>
          </div>
        </div>

        <div id="setupError" class="hidden bg-rose-950/70 border border-rose-500/40 text-rose-200 text-xs rounded-xl p-3.5 mb-4"></div>

        <form id="setupForm" onsubmit="submitSetup(event)" class="space-y-4">
          <div>
            <label class="block text-xs font-semibold text-slate-300 mb-1">Neon PostgreSQL Connection URL <span class="text-rose-400">*</span></label>
            <input type="text" id="inDbUrl" name="database_url" placeholder="postgresql://neondb_owner:...@ep-...-pooler.aws.neon.tech/neondb?sslmode=require"
              class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            <p class="text-[11px] text-slate-500 mt-1">In Neon Dashboard → Connect → enable <strong>Connection pooling</strong> and copy the <code>postgresql://...</code> URI.</p>
          </div>

          <div>
            <label class="block text-xs font-semibold text-slate-300 mb-1">Gemini API Key <span class="text-rose-400">*</span></label>
            <input type="password" id="inGeminiKey" name="gemini_api_key" placeholder="AIzaSy..."
              class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
          </div>

          <div class="grid sm:grid-cols-2 gap-3">
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">Full Name <span class="text-rose-400">*</span></label>
              <input type="text" id="inFullName" name="full_name" placeholder="Jane Doe" required
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">Email</label>
              <input type="email" id="inEmail" name="email" placeholder="jane@example.com"
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
          </div>

          <div class="grid sm:grid-cols-2 gap-3">
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">Location & Timezone</label>
              <input type="text" id="inLocation" name="location" placeholder="Addis Ababa, Ethiopia (UTC+3)"
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">Phone (Optional)</label>
              <input type="text" id="inPhone" name="phone" placeholder="+251..."
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
          </div>

          <div class="grid sm:grid-cols-3 gap-3">
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">LinkedIn URL</label>
              <input type="url" id="inLinkedin" name="linkedin" placeholder="https://linkedin.com/in/..."
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">GitHub URL</label>
              <input type="url" id="inGithub" name="github" placeholder="https://github.com/..."
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
            <div>
              <label class="block text-xs font-semibold text-slate-300 mb-1">Portfolio URL</label>
              <input type="url" id="inPortfolio" name="portfolio" placeholder="https://..."
                class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
            </div>
          </div>

          <div class="bg-slate-950 border border-slate-800 rounded-xl p-4">
            <label class="block text-xs font-semibold text-slate-200 mb-1">Upload Your CV (PDF) <span class="text-rose-400">*</span></label>
            <input type="file" id="inCvFile" name="cv_file" accept=".pdf"
              class="block w-full text-xs text-slate-300 file:mr-3 file:py-2 file:px-3 file:rounded-lg file:border-0 file:text-xs file:font-semibold file:bg-emerald-500 file:text-slate-950 hover:file:bg-emerald-400 cursor-pointer" />
            <p id="existingCvNote" class="text-[11px] text-emerald-400 mt-1.5 hidden"></p>
            <details class="mt-3">
              <summary class="text-[11px] text-slate-400 cursor-pointer hover:text-slate-200">Or view/edit extracted CV summary text</summary>
              <textarea id="inCvSummary" name="cv_summary" rows="4" placeholder="Auto-filled from your PDF, or paste your tech stack & experience here..."
                class="mt-2 w-full bg-slate-900 border border-slate-700 rounded-xl p-3 text-xs text-slate-200 focus:outline-none focus:border-emerald-500"></textarea>
            </details>
          </div>

          <button id="saveSetupBtn" type="submit" class="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold text-sm py-3 rounded-xl transition">
            Save & Start Using Job Agent
          </button>
        </form>
      </div>
    </section>

    <!-- MAIN DASHBOARD -->
    <section id="dashboardView" class="hidden">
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

      <div id="jobsList" class="grid gap-4"></div>
    </section>

    <div id="toast" class="hidden fixed bottom-6 left-1/2 -translate-x-1/2 bg-slate-800 border border-emerald-500/60 text-emerald-300 text-xs font-medium px-4 py-2.5 rounded-full shadow-2xl z-50 whitespace-nowrap"></div>
  </main>

  <script>
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }

    let currentStatus = 'new';
    let profile = {};

    function getCreds() {
      return {
        dbUrl: localStorage.getItem('rja_database_url') || '',
        geminiKey: localStorage.getItem('rja_gemini_api_key') || '',
      };
    }

    function apiHeaders(extra = {}) {
      const { dbUrl, geminiKey } = getCreds();
      const h = { ...extra };
      if (dbUrl) h['X-Database-Url'] = dbUrl;
      if (geminiKey) h['X-Gemini-Key'] = geminiKey;
      return h;
    }

    function showToast(msg) {
      const t = document.getElementById('toast');
      t.textContent = msg;
      t.classList.remove('hidden');
      setTimeout(() => t.classList.add('hidden'), 3200);
    }

    function openSetup(canCancel = false) {
      document.getElementById('dashboardView').classList.add('hidden');
      document.getElementById('setupWizard').classList.remove('hidden');
      document.getElementById('cancelSetupBtn').classList.toggle('hidden', !canCancel);

      const { dbUrl, geminiKey } = getCreds();
      document.getElementById('inDbUrl').value = dbUrl;
      document.getElementById('inGeminiKey').value = geminiKey;
      document.getElementById('inFullName').value = profile.full_name || '';
      document.getElementById('inEmail').value = profile.email || '';
      document.getElementById('inLocation').value = profile.location || '';
      document.getElementById('inPhone').value = profile.phone || '';
      document.getElementById('inLinkedin').value = profile.linkedin || '';
      document.getElementById('inGithub').value = profile.github || '';
      document.getElementById('inPortfolio').value = profile.portfolio || '';
      document.getElementById('inCvSummary').value = profile.cv_summary || '';

      const cvNote = document.getElementById('existingCvNote');
      if (profile.cv_filename) {
        cvNote.textContent = `Current CV saved: ${profile.cv_filename} (upload a new PDF only if you want to replace it)`;
        cvNote.classList.remove('hidden');
      }
    }

    function closeSetup() {
      document.getElementById('setupWizard').classList.add('hidden');
      document.getElementById('dashboardView').classList.remove('hidden');
    }

    async function submitSetup(e) {
      e.preventDefault();
      const btn = document.getElementById('saveSetupBtn');
      const errBox = document.getElementById('setupError');
      errBox.classList.add('hidden');
      btn.disabled = true;
      btn.textContent = 'Connecting & Analyzing CV...';

      try {
        const fd = new FormData(document.getElementById('setupForm'));
        const res = await fetch('/api/setup', {
          method: 'POST',
          headers: apiHeaders(),
          body: fd,
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.detail || 'Setup failed');
        }
        if (data.database_url) localStorage.setItem('rja_database_url', data.database_url);
        if (data.gemini_api_key) localStorage.setItem('rja_gemini_api_key', data.gemini_api_key);
        showToast('Setup complete!');
        await initApp();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Save & Start Using Job Agent';
      }
    }

    async function initApp() {
      const res = await fetch('/api/profile', { headers: apiHeaders() });
      profile = await res.json();
      document.getElementById('dbBadge').textContent = profile.db_mode || 'Setup Needed';

      if (!res.ok || !profile.setup_completed) {
        document.getElementById('headerActions').classList.add('hidden');
        openSetup(false);
        if (profile.error) {
          const errBox = document.getElementById('setupError');
          errBox.textContent = profile.error;
          errBox.classList.remove('hidden');
        }
        return;
      }

      if (profile.full_name) {
        document.getElementById('appTitle').textContent = `${profile.full_name.split(' ')[0]}'s Job Agent`;
      }
      document.getElementById('headerActions').classList.remove('hidden');
      closeSetup();
      await loadJobs();
    }

    function copyProfile(key, label) {
      if (!profile[key]) { showToast(`No ${label} configured`); return; }
      navigator.clipboard.writeText(profile[key]);
      showToast(`Copied ${label}!`);
    }

    function downloadCV() {
      const { dbUrl } = getCreds();
      const q = dbUrl ? `?db=${encodeURIComponent(dbUrl)}` : '';
      window.open(`/api/cv/download${q}`, '_blank');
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
      const res = await fetch(`/api/jobs?status=${currentStatus}`, { headers: apiHeaders() });
      const data = await res.json();
      const list = document.getElementById('jobsList');
      document.getElementById('statsLabel').textContent = `${data.jobs.length} role(s)`;

      const scanBtn = document.getElementById('scanBtn');
      scanBtn.textContent = data.scan_running ? 'Scanning...' : 'Scan Now';
      scanBtn.disabled = data.scan_running;

      if (!data.jobs.length) {
        list.innerHTML = `<div class="bg-slate-900/60 border border-slate-800 rounded-xl p-8 text-center text-sm text-slate-400">No roles in this view yet. Tap <strong class="text-emerald-400">Scan Now</strong> to fetch and score remote jobs against your CV!</div>`;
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
      const d = document.createElement('div');
      d.textContent = str || '';
      return d.innerHTML;
    }

    function copyField(id, field, label) {
      const val = window._jobsMap[id]?.[field] || '';
      navigator.clipboard.writeText(val);
      showToast(`${label} copied!`);
    }

    async function autoFill(id) {
      const res = await fetch(`/api/jobs/${id}/autofill`, { method: 'POST', headers: apiHeaders() });
      const data = await res.json();
      showToast(data.message || 'Launching Chrome...');
    }

    async function markStatus(id, status) {
      await fetch(`/api/jobs/${id}/status`, {
        method: 'PATCH',
        headers: apiHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ status })
      });
      showToast(`Marked as ${status}`);
      loadJobs();
    }

    async function triggerScan() {
      const res = await fetch('/api/scan', { method: 'POST', headers: apiHeaders() });
      const data = await res.json();
      showToast(data.message);
      loadJobs();
    }

    initApp();
  </script>
</body>
</html>"""
