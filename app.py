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
DEFAULT_DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
DEFAULT_GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
IS_CLOUD = bool(os.getenv("SPACE_ID") or os.getenv("RENDER") or os.getenv("CLOUD_MODE"))

app = FastAPI(title="Remote Job Agent PWA")
active_scans: set[str] = set()


def resolve_context(request: Optional[Request] = None) -> tuple[str, str, str]:
    """Returns (db_url, gemini_key, user_email) from headers with server env fallback for infra."""
    db_url = DEFAULT_DATABASE_URL
    gemini_key = DEFAULT_GEMINI_API_KEY
    user_email = ""
    if request is not None:
        hdr_db = (request.headers.get("x-database-url") or "").strip()
        hdr_key = (request.headers.get("x-gemini-key") or "").strip()
        hdr_email = (request.headers.get("x-user-email") or "").strip().lower()
        if hdr_db:
            db_url = hdr_db
        if hdr_key:
            gemini_key = hdr_key
        if hdr_email:
            user_email = hdr_email
    return db_url, gemini_key, user_email


class DBWrapper:
    """Unified cursor wrapper supporting Neon PostgreSQL (psycopg) and local SQLite."""

    def __init__(self, db_url: str = ""):
        self.db_url = (db_url or DEFAULT_DATABASE_URL).strip()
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
                sql = sql.replace("INSERT OR IGNORE INTO jobs", "INSERT INTO jobs") + " ON CONFLICT (user_id, link) DO NOTHING"
            elif "INSERT OR IGNORE INTO seen_urls" in sql:
                sql = sql.replace("INSERT OR IGNORE INTO seen_urls", "INSERT INTO seen_urls") + " ON CONFLICT (user_id, link) DO NOTHING"
        cur = self.conn.cursor()
        cur.execute(sql, tuple(params))
        return cur


def init_db(db_url: str = "") -> None:
    with DBWrapper(db_url) as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL,
                phone TEXT DEFAULT '',
                location TEXT DEFAULT 'Remote',
                linkedin TEXT DEFAULT '',
                github TEXT DEFAULT '',
                portfolio TEXT DEFAULT '',
                cv_summary TEXT DEFAULT '',
                skills_json TEXT DEFAULT '[]',
                cv_pdf_b64 TEXT DEFAULT '',
                cv_filename TEXT DEFAULT '',
                created_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL DEFAULT 1,
                link TEXT NOT NULL,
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
                created_at TEXT NOT NULL,
                UNIQUE(user_id, link)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS seen_urls (
                user_id INTEGER NOT NULL DEFAULT 1,
                link TEXT NOT NULL,
                PRIMARY KEY (user_id, link)
            )
            """
        )

        # Migrate legacy single-user tables if user_id column was missing
        if db.is_pg:
            db.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS user_id INTEGER NOT NULL DEFAULT 1")
            db.execute("ALTER TABLE seen_urls ADD COLUMN IF NOT EXISTS user_id INTEGER NOT NULL DEFAULT 1")
            db.execute("ALTER TABLE jobs DROP CONSTRAINT IF EXISTS jobs_link_key")
            db.execute(
                """
                DO $$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint WHERE conname = 'jobs_user_id_link_key'
                    ) THEN
                        ALTER TABLE jobs ADD CONSTRAINT jobs_user_id_link_key UNIQUE (user_id, link);
                    END IF;
                END $$;
                """
            )

        for col_sql in (
            "ALTER TABLE users ADD COLUMN telegram_bot_token TEXT",
            "ALTER TABLE users ADD COLUMN telegram_chat_id TEXT",
        ):
            try:
                db.execute(col_sql)
            except Exception:
                pass

def get_user_by_email(db_url: str, email: str) -> Optional[dict]:
    if not email:
        return None
    with DBWrapper(db_url) as db:
        row = db.execute("SELECT * FROM users WHERE LOWER(email) = LOWER(?)", (email.strip(),)).fetchone()
        return dict(row) if row else None


class StatusUpdate(BaseModel):
    status: str


@app.on_event("startup")
def on_startup():
    if DEFAULT_DATABASE_URL or not IS_CLOUD:
        try:
            init_db(DEFAULT_DATABASE_URL)
        except Exception as exc:
            print(f"[!] Startup DB notice: {exc}")


@app.get("/api/profile")
def get_profile(request: Request):
    db_url, gemini_key, user_email = resolve_context(request)
    if not db_url and IS_CLOUD:
        return {
            "authenticated": False,
            "has_server_db": False,
            "has_server_gemini": bool(DEFAULT_GEMINI_API_KEY),
            "db_mode": "Not Connected",
        }

    init_db(db_url)
    if not user_email:
        return {
            "authenticated": False,
            "has_server_db": bool(DEFAULT_DATABASE_URL),
            "has_server_gemini": bool(DEFAULT_GEMINI_API_KEY),
            "db_mode": "PostgreSQL (Shared)" if db_url else "SQLite (Local)",
        }

    user = get_user_by_email(db_url, user_email)
    if not user:
        return {
            "authenticated": False,
            "has_server_db": bool(DEFAULT_DATABASE_URL),
            "has_server_gemini": bool(DEFAULT_GEMINI_API_KEY),
            "db_mode": "PostgreSQL (Shared)" if db_url else "SQLite (Local)",
            "error": "No account found for that email. Please complete the New User setup below.",
        }

    return {
        "authenticated": True,
        "user_id": user["id"],
        "email": user["email"],
        "full_name": user["full_name"],
        "phone": user["phone"],
        "location": user["location"],
        "linkedin": user["linkedin"],
        "github": user["github"],
        "portfolio": user["portfolio"],
        "cv_summary": user["cv_summary"],
        "skills": json.loads(user["skills_json"] or "[]"),
        "cv_filename": user["cv_filename"],
        "has_server_db": bool(DEFAULT_DATABASE_URL),
        "has_server_gemini": bool(DEFAULT_GEMINI_API_KEY),
        "has_gemini": bool(gemini_key),
        "is_cloud": IS_CLOUD,
        "db_mode": "PostgreSQL" if db_url else "SQLite (Local)",
    }


@app.post("/api/login")
def login_by_email(request: Request, email: str = Form(...), database_url: str = Form(default="")):
    hdr_db, _, _ = resolve_context(request)
    db_url = database_url.strip() or hdr_db
    clean_email = email.strip().lower()
    if not clean_email:
        raise HTTPException(status_code=400, detail="Email is required.")
    try:
        init_db(db_url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Database connection failed: {exc}")

    user = get_user_by_email(db_url, clean_email)
    if not user:
        raise HTTPException(status_code=404, detail="Email not registered yet. Switch to 'New User Setup' to upload your CV.")

    return {"ok": True, "email": user["email"], "database_url": database_url.strip()}


@app.post("/api/setup")
async def save_setup(
    request: Request,
    email: str = Form(...),
    full_name: str = Form(...),
    phone: str = Form(default=""),
    location: str = Form(default=""),
    linkedin: str = Form(default=""),
    github: str = Form(default=""),
    portfolio: str = Form(default=""),
    database_url: str = Form(default=""),
    gemini_api_key: str = Form(default=""),
    keywords: str = Form(default=""),
    cv_summary: str = Form(default=""),
    cv_file: Optional[UploadFile] = File(default=None),
):
    hdr_db, hdr_key, _ = resolve_context(request)
    db_url = database_url.strip() or hdr_db
    gem_key = gemini_api_key.strip() or hdr_key
    clean_email = email.strip().lower()

    if not clean_email or "@" not in clean_email:
        raise HTTPException(status_code=400, detail="A valid Email address is required to identify your profile.")
    if not full_name.strip():
        raise HTTPException(status_code=400, detail="Full Name is required.")
    if IS_CLOUD and not db_url:
        raise HTTPException(status_code=400, detail="Backend Database URL is required.")

    try:
        init_db(db_url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not connect to database: {exc}")

    existing = get_user_by_email(db_url, clean_email)
    pdf_b64 = existing.get("cv_pdf_b64", "") if existing else ""
    pdf_name = existing.get("cv_filename", "") if existing else ""

    if cv_file and cv_file.filename:
        if not cv_file.filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="CV must be a PDF file.")
        pdf_bytes = await cv_file.read()
        pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
        pdf_name = cv_file.filename

    parsed_keywords = [
        kw.strip().lower()
        for kw in re.split(r"[\n,]+", keywords or "")
        if kw.strip()
    ]
    if parsed_keywords:
        extracted_skills = list(dict.fromkeys(parsed_keywords))
    elif existing and existing.get("skills_json"):
        extracted_skills = json.loads(existing["skills_json"])
    else:
        extracted_skills = ["full-stack", "typescript", "react", "node.js", "python"]

    manual_summary = cv_summary.strip()
    if manual_summary:
        final_summary = manual_summary
    elif existing and existing.get("cv_summary"):
        final_summary = existing["cv_summary"]
    else:
        final_summary = (
            f"{full_name.strip()} based in {location.strip() or 'Remote'}. "
            f"Target remote roles and keywords: {', '.join(extracted_skills)}."
        )

    with DBWrapper(db_url) as db:
        if existing:
            db.execute(
                """
                UPDATE users
                SET full_name = ?, phone = ?, location = ?, linkedin = ?, github = ?, portfolio = ?,
                    cv_summary = ?, skills_json = ?, cv_pdf_b64 = ?, cv_filename = ?
                WHERE id = ?
                """,
                (
                    full_name.strip(),
                    phone.strip(),
                    location.strip() or "Remote",
                    linkedin.strip(),
                    github.strip(),
                    portfolio.strip(),
                    final_summary,
                    json.dumps(extracted_skills),
                    pdf_b64,
                    pdf_name,
                    existing["id"],
                ),
            )
        else:
            row_count = dict(db.execute("SELECT COUNT(*) AS cnt FROM users").fetchone())["cnt"]
            if row_count == 0 and "kass" in clean_email:
                db.execute(
                    """
                    INSERT INTO users (id, email, full_name, phone, location, linkedin, github, portfolio, cv_summary, skills_json, cv_pdf_b64, cv_filename, created_at)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_email,
                        full_name.strip(),
                        phone.strip(),
                        location.strip() or "Remote",
                        linkedin.strip(),
                        github.strip(),
                        portfolio.strip(),
                        final_summary,
                        json.dumps(extracted_skills),
                        pdf_b64,
                        pdf_name,
                        datetime.now().isoformat(),
                    ),
                )
                if db.is_pg:
                    db.execute("SELECT setval(pg_get_serial_sequence('users', 'id'), GREATEST(1, (SELECT MAX(id) FROM users)))")
            else:
                db.execute(
                    """
                    INSERT INTO users (email, full_name, phone, location, linkedin, github, portfolio, cv_summary, skills_json, cv_pdf_b64, cv_filename, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_email,
                        full_name.strip(),
                        phone.strip(),
                        location.strip() or "Remote",
                        linkedin.strip(),
                        github.strip(),
                        portfolio.strip(),
                        final_summary,
                        json.dumps(extracted_skills),
                        pdf_b64,
                        pdf_name,
                        datetime.now().isoformat(),
                    ),
                )

    return {
        "ok": True,
        "email": clean_email,
        "database_url": database_url.strip(),
        "gemini_api_key": gemini_api_key.strip(),
        "skills": extracted_skills,
    }

@app.get("/api/jobs")
def list_jobs(request: Request, status: Optional[str] = None, min_score: int = 0):
    db_url, _, user_email = resolve_context(request)
    if not user_email:
        raise HTTPException(status_code=401, detail="Sign in or complete setup first.")
    user = get_user_by_email(db_url, user_email)
    if not user:
        raise HTTPException(status_code=401, detail="User not found.")

    scan_key = f"{db_url}:{user['id']}"
    with DBWrapper(db_url) as db:
        query = "SELECT * FROM jobs WHERE user_id = ? AND score >= ?"
        params: list = [user["id"], min_score]
        if status and status != "all":
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY score DESC, id DESC"
        rows = db.execute(query, params).fetchall()
        return {"jobs": [dict(r) for r in rows], "scan_running": scan_key in active_scans}


@app.patch("/api/jobs/{job_id}/status")
def update_status(request: Request, job_id: int, payload: StatusUpdate):
    db_url, _, user_email = resolve_context(request)
    user = get_user_by_email(db_url, user_email)
    if not user:
        raise HTTPException(status_code=401, detail="User not found.")
    with DBWrapper(db_url) as db:
        row = db.execute("SELECT id FROM jobs WHERE id = ? AND user_id = ?", (job_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        db.execute("UPDATE jobs SET status = ? WHERE id = ? AND user_id = ?", (payload.status, job_id, user["id"]))
    return {"ok": True}


@app.get("/apply/{job_id}", response_class=HTMLResponse)
def apply_job_page(request: Request, job_id: int, email: str = "", db: str = ""):
    db_url, _, hdr_email = resolve_context(request)
    effective_db = db.strip() or db_url
    effective_email = (email.strip() or hdr_email).lower()
    if not effective_email:
        raise HTTPException(status_code=400, detail="Missing user email for application.")
    init_db(effective_db)
    user = get_user_by_email(effective_db, effective_email)
    if not user:
        raise HTTPException(status_code=404, detail="User profile not found.")
    with DBWrapper(effective_db) as db_conn:
        row = db_conn.execute("SELECT * FROM jobs WHERE id = ? AND user_id = ?", (job_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found.")
        job = dict(row)

    has_cv = bool(user.get("cv_pdf_b64"))
    cv_name = user.get("cv_filename") or "Candidate_CV.pdf"
    q_params = f"email={effective_email}" + (f"&db={effective_db}" if effective_db else "")
    cv_download_url = f"/api/cv/download?{q_params}"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Apply — {job["title"]}</title>
  <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-slate-950 text-slate-100 min-h-screen font-sans p-5">
  <div class="max-w-2xl mx-auto bg-slate-900 border border-slate-800 rounded-2xl p-6 space-y-5">
    <div class="flex items-center justify-between gap-2">
      <a href="/" class="text-xs text-emerald-400 hover:underline">← Back to Job Queue</a>
      <span class="text-xs text-slate-400">{user["email"]}</span>
    </div>
    <div>
      <h1 class="text-xl font-bold text-white">{job["title"]}</h1>
      <p class="text-xs text-slate-400 mt-1">{job["company"]} • {job.get("location") or "Remote"}</p>
    </div>
    <div class="bg-slate-950 border border-slate-800 rounded-xl p-4 space-y-2">
      <div class="text-xs font-semibold text-emerald-400">Your Uploaded CV File</div>
      {"<p class='text-xs text-slate-200'>File: <strong>" + cv_name + "</strong> — downloaded automatically so you can select/drop it into the application form.</p><a id='cvLink' href='" + cv_download_url + "' download='" + cv_name + "' class='inline-block mt-1 bg-slate-800 hover:bg-slate-700 text-xs text-emerald-300 px-3 py-1.5 rounded-lg border border-slate-700'>Download CV Again (" + cv_name + ")</a>" if has_cv else "<p class='text-xs text-amber-300'>No CV PDF uploaded on this profile yet. Upload one in Profile & CV.</p>"}
    </div>
    <div class="bg-slate-950 border border-slate-800 rounded-xl p-4 space-y-2 text-xs text-slate-300">
      <div class="font-semibold text-slate-200">Quick Candidate Fields</div>
      <div><strong>Name:</strong> {user.get("full_name") or ""}</div>
      <div><strong>Email:</strong> {user.get("email") or ""}</div>
      <div><strong>Location:</strong> {user.get("location") or ""}</div>
      <div><strong>LinkedIn:</strong> {user.get("linkedin") or "—"}</div>
      <div><strong>GitHub:</strong> {user.get("github") or "—"}</div>
    </div>
    <div class="flex flex-wrap gap-3">
      <a id="continueApplyBtn" href="{job["link"]}" target="_blank" rel="noopener noreferrer"
        class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold text-xs px-4 py-2.5 rounded-xl">
        Open Application Form ↗
      </a>
      <button type="button" onclick="markApplied()"
        class="bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 border border-sky-500/30 text-xs px-4 py-2.5 rounded-xl">
        Mark as Applied
      </button>
    </div>
  </div>
  <script>
    {"(function(){ const a = document.createElement('a'); a.href = '" + cv_download_url + "'; a.download = '" + cv_name + "'; document.body.appendChild(a); a.click(); a.remove(); })();" if has_cv else ""}
    async function markApplied() {{
      await fetch("/api/jobs/{job_id}/status", {{
        method: "PATCH",
        headers: {{
          "Content-Type": "application/json",
          "X-User-Email": "{effective_email}",
          "X-Database-Url": "{effective_db}",
        }},
        body: JSON.stringify({{ status: "applied" }})
      }});
      window.location.href = "/";
    }}
  </script>
</body>
</html>"""

@app.post("/api/jobs/{job_id}/autofill")
async def trigger_autofill(request: Request, job_id: int):
    if IS_CLOUD:
        raise HTTPException(status_code=400, detail="Playwright auto-fill is only available when running locally on desktop")
    db_url, gemini_key, user_email = resolve_context(request)
    user = get_user_by_email(db_url, user_email)
    if not user:
        raise HTTPException(status_code=401, detail="User not found.")
    with DBWrapper(db_url) as db:
        row = db.execute("SELECT * FROM jobs WHERE id = ? AND user_id = ?", (job_id, user["id"])).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        job = dict(row)
    asyncio.create_task(_run_browser_fill(job, user, gemini_key))
    return {"ok": True, "message": f"Opening Chrome for {job['title']} @ {job['company']}..."}


async def _run_browser_fill(job: dict, user: dict, gemini_key: str):
    from playwright.async_api import async_playwright

    cv_path = (BASE_DIR / f"candidate_{user['id']}_cv.pdf").resolve()
    if user.get("cv_pdf_b64"):
        cv_path.write_bytes(base64.b64decode(user["cv_pdf_b64"]))

    full_name = user.get("full_name", "")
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
                (r"email", user.get("email", "")),
                (r"phone|mobile", user.get("phone", "")),
                (r"location|city|country", user.get("location", "")),
                (r"linkedin", user.get("linkedin", "")),
                (r"github", user.get("github", "")),
                (r"portfolio|website|personal\s*url", user.get("portfolio", "")),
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
                    user.get("cv_summary", ""),
                    user.get("location", ""),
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


@app.post("/api/profile/keywords")
def update_profile_keywords(request: Request, payload: dict):
    db_url, _, email = resolve_context(request)
    if not email:
        raise HTTPException(status_code=401, detail="Not authenticated")
    init_db(db_url)
    user = get_user_by_email(db_url, email)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    raw_kws = payload.get("keywords", [])
    if isinstance(raw_kws, str):
        parts = [x.strip().lower() for x in re.split(r"[,\n]+", raw_kws) if x.strip()]
    elif isinstance(raw_kws, list):
        parts = [str(x).strip().lower() for x in raw_kws if str(x).strip()]
    else:
        parts = []
    deduped = list(dict.fromkeys(parts))
    with DBWrapper(db_url) as db:
        db.execute("UPDATE users SET skills_json = ? WHERE id = ?", (json.dumps(deduped), user["id"]))
    return {"ok": True, "skills": deduped}


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> tuple[bool, str]:
    token = (bot_token or "").strip()
    cid = (chat_id or "").strip()
    if not token or not cid:
        return False, "Telegram Bot Token and Chat ID are required."
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id": cid,
                "text": text[:4096],
                "disable_web_page_preview": False,
            },
            timeout=15,
        )
        data = resp.json() if resp.content else {}
        if resp.status_code == 200 and data.get("ok"):
            return True, "Telegram message sent!"
        return False, data.get("description") or f"Telegram API HTTP {resp.status_code}"
    except Exception as exc:
        return False, str(exc)


@app.post("/api/telegram/test")
async def test_telegram_delivery(request: Request):
    db_url, _, email = resolve_context(request)
    if not email:
        raise HTTPException(status_code=401, detail="Not authenticated")
    init_db(db_url)
    user = get_user_by_email(db_url, email)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}

    token = (body.get("telegram_bot_token") or user.get("telegram_bot_token") or "").strip()
    chat_id = (body.get("telegram_chat_id") or user.get("telegram_chat_id") or "").strip()
    ok, msg = send_telegram_message(
        token,
        chat_id,
        f"✅ Remote Job Agent connected for {user.get('full_name') or user['email']}! Job matches, cover letters, and tips will arrive here.",
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"ok": True, "message": msg}


@app.post("/api/scan")
async def start_scan(request: Request):
    db_url, gemini_key, user_email = resolve_context(request)
    user = get_user_by_email(db_url, user_email)
    if not user:
        raise HTTPException(status_code=401, detail="Complete setup or sign in first.")
    scan_key = f"{db_url}:{user['id']}"
    if scan_key in active_scans:
        return {"ok": False, "message": "Scan already in progress for your profile"}
    asyncio.create_task(_run_background_scan(db_url, gemini_key, user))
    return {"ok": True, "message": f"Scanning remote jobs matching {user['full_name']}'s CV skills..."}


@app.api_route("/api/cron/scan", methods=["GET", "POST"])
async def cron_scan(request: Request):
    """Scans jobs for all registered users in the shared database."""
    db_url, gemini_key, _ = resolve_context(request)
    if not db_url:
        return {"ok": False, "message": "No DATABASE_URL configured."}
    init_db(db_url)
    with DBWrapper(db_url) as db:
        users = [dict(r) for r in db.execute("SELECT * FROM users").fetchall()]
    started = 0
    for u in users:
        scan_key = f"{db_url}:{u['id']}"
        if scan_key not in active_scans:
            asyncio.create_task(_run_background_scan(db_url, gemini_key, u))
            started += 1
    return {"ok": True, "message": f"Triggered scan for {started} user(s)"}


async def _run_background_scan(db_url: str, gemini_key: str, user: dict):
    user_id = user["id"]
    scan_key = f"{db_url}:{user_id}"
    active_scans.add(scan_key)
    try:
        init_db(db_url)
        user_skills = json.loads(user.get("skills_json") or "[]")
        cfg = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else getattr(job_agent, "CONFIG", {})
        companies = json.loads((BASE_DIR / "companies.json").read_text()) if (BASE_DIR / "companies.json").exists() else {}

        gh_boards = cfg.get("greenhouse_boards") or companies.get("greenhouse", [])
        ashby_boards = cfg.get("ashby_boards") or companies.get("ashby", [])
        lever_boards = cfg.get("lever_boards") or companies.get("lever", [])

        with DBWrapper(db_url) as db:
            seen = {dict(r)["link"] for r in db.execute("SELECT link FROM seen_urls WHERE user_id = ?", (user_id,)).fetchall()}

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
            if job_agent.passes_local_filter(j.get("title", ""), j.get("location", ""), j.get("description", ""), user_skills):
                j["link"] = link
                new_candidates.append(j)

        with DBWrapper(db_url) as db:
            for link in new_seen_links:
                db.execute("INSERT OR IGNORE INTO seen_urls (user_id, link) VALUES (?, ?)", (user_id, link))

        for cand in new_candidates:
            skill_hint = f"Target Skills & Keywords: {', '.join(user_skills)}" if user_skills else ""
            enriched_cv = f"{user.get('cv_summary', '')}\n{skill_hint}".strip()
            ev = await asyncio.to_thread(
                job_agent.evaluate_job,
                cand["title"],
                cand.get("description", ""),
                enriched_cv,
                user.get("location", ""),
                user.get("full_name", ""),
                gemini_key,
                user_skills,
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
                    (user_id, link, title, company, source, location, score, reason, matching_skills, outreach_hook, cover_letter, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)
                    """,
                    (
                        user_id,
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
        print(f"[!] Background scan error for user {user_id}: {exc}")
    finally:
        active_scans.discard(scan_key)


@app.get("/api/cv/download")
def download_cv(request: Request, email: str = "", db: str = ""):
    db_url, _, hdr_email = resolve_context(request)
    effective_db = db.strip() or db_url
    effective_email = email.strip() or hdr_email
    user = get_user_by_email(effective_db, effective_email)
    if user and user.get("cv_pdf_b64"):
        fname = user.get("cv_filename") or "Candidate_CV.pdf"
        return Response(
            content=base64.b64decode(user["cv_pdf_b64"]),
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )
    raise HTTPException(status_code=404, detail="No CV PDF uploaded for this account yet.")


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
const CACHE = 'remote-job-agent-v4';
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
        <p id="subTitle" class="text-[11px] text-slate-400">Personalized AI Remote Job Pipeline</p>
      </div>
      <div id="headerActions" class="hidden flex flex-wrap items-center gap-2">
        <button onclick="openSetup(true)" class="bg-slate-800 hover:bg-slate-700 text-xs font-medium px-3 py-2 rounded-lg border border-slate-700">
          Profile & CV
        </button>
        <button onclick="downloadCV()" class="bg-slate-800 hover:bg-slate-700 text-xs font-medium px-3 py-2 rounded-lg border border-slate-700">
          CV PDF
        </button>
        <button id="scanBtn" onclick="triggerScan()" class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3.5 py-2 rounded-lg transition">
          Scan Now
        </button>
        <button onclick="signOut()" class="bg-slate-900 hover:bg-rose-950 text-slate-400 hover:text-rose-300 text-xs px-2.5 py-2 rounded-lg border border-slate-800" title="Switch User">
          Switch User
        </button>
      </div>
    </div>
  </header>

  <main class="max-w-5xl mx-auto px-4 sm:px-6 py-5">
    <!-- ONBOARDING / SIGN-IN SCREEN (Always shown on initial open / Incognito) -->
    <section id="setupWizard" class="hidden max-w-2xl mx-auto">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-5 sm:p-7 shadow-2xl">
        <div class="flex items-center justify-between gap-2 mb-3">
          <div class="flex gap-2">
            <button type="button" id="tabNewUser" onclick="switchAuthTab('new')" class="bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 text-xs font-semibold px-3.5 py-1.5 rounded-lg">
              New User Setup
            </button>
            <button type="button" id="tabSignIn" onclick="switchAuthTab('signin')" class="bg-slate-950 text-slate-400 border border-slate-800 text-xs font-semibold px-3.5 py-1.5 rounded-lg">
              Returning User (Sign In)
            </button>
          </div>
          <button id="cancelSetupBtn" onclick="closeSetup()" class="hidden text-xs text-slate-400 hover:text-white">Back to Queue ×</button>
        </div>

        <div id="setupError" class="hidden bg-rose-950/70 border border-rose-500/40 text-rose-200 text-xs rounded-xl p-3.5 mb-4"></div>

        <!-- RETURNING USER LOGIN FORM -->
        <form id="signInForm" onsubmit="submitSignIn(event)" class="hidden space-y-4">
          <div>
            <h2 class="text-xl font-bold text-white mb-1">Welcome Back</h2>
            <p class="text-xs text-slate-400">Enter the email you registered with to load your CV-matched jobs.</p>
          </div>
          <div>
            <label class="block text-xs font-semibold text-slate-300 mb-1">Your Registered Email <span class="text-rose-400">*</span></label>
            <input type="email" id="loginEmail" name="email" placeholder="you@example.com" required
              class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-3 text-sm text-white focus:outline-none focus:border-emerald-500" />
          </div>
          <details class="text-xs text-slate-400">
            <summary class="cursor-pointer hover:text-slate-200">Using a custom Neon Database URL? (Optional)</summary>
            <input type="text" id="loginDbUrl" name="database_url" placeholder="Leave blank to use the shared app database"
              class="mt-2 w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
          </details>
          <button id="signInBtn" type="submit" class="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold text-sm py-3 rounded-xl transition">
            Open My Job Queue
          </button>
        </form>

        <!-- NEW USER / PROFILE & CV SETUP FORM -->
        <div id="newUserPanel">
          <h2 class="text-xl sm:text-2xl font-bold text-white mb-1">Set Up Your Profile & Upload Your CV</h2>
          <p class="text-xs sm:text-sm text-slate-400 mb-5">
            Your jobs and cover letters are matched strictly to the skills in your CV and isolated to your email account.
          </p>

          <!-- Setup Guidance Banner -->
          <div id="dbConnectedNote" class="bg-emerald-950/40 border border-emerald-500/30 rounded-xl p-3.5 mb-5 text-xs text-emerald-200">
            <strong>Shared Cloud Backend Ready:</strong> The app's Neon PostgreSQL database and AI engine are already connected—just enter your details and upload your CV PDF below (or expand <em>Advanced Backend Settings</em> to use your own Neon DB / Gemini Key).
          </div>

          <form id="setupForm" onsubmit="submitSetup(event)" class="space-y-4">
            <div class="grid sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-xs font-semibold text-slate-300 mb-1">Email Address (Your Login ID) <span class="text-rose-400">*</span></label>
                <input type="email" id="inEmail" name="email" placeholder="you@example.com" required
                  class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
              </div>
              <div>
                <label class="block text-xs font-semibold text-slate-300 mb-1">Full Name <span class="text-rose-400">*</span></label>
                <input type="text" id="inFullName" name="full_name" placeholder="e.g. Kassahun Takele" required
                  class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
              </div>
            </div>

            <div class="grid sm:grid-cols-2 gap-3">
              <div>
                <label class="block text-xs font-semibold text-slate-300 mb-1">Location & Timezone <span class="text-rose-400">*</span></label>
                <input type="text" id="inLocation" name="location" placeholder="Addis Ababa, Ethiopia (UTC+3)" required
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
<label class="block text-xs font-semibold text-slate-200 mb-1">Job Search Keywords (Comma-separated)</label>
              <p class="text-[11px] text-slate-400 mb-2">Enter roles, frameworks, or skills to filter and match remote jobs directly.</p>
              <div class="flex flex-wrap gap-2 mb-2">
                <input type="text" id="inKeywordDraft" placeholder="Type a skill or keyword & press Enter or Add..."
                  class="flex-1 min-w-[200px] bg-slate-900 border border-slate-700 rounded-xl px-3.5 py-2 text-xs text-white focus:outline-none focus:border-emerald-500" />
                <button type="button" onclick="addKeywordFromDraft()"
                  class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3.5 py-2 rounded-xl">
                  + Add Keyword
                </button>
              </div>
              <div id="keywordTags" class="flex flex-wrap gap-1.5 mb-3"></div>
              <input type="hidden" id="inKeywords" name="keywords" value="" />
                class="mb-4 w-full bg-slate-900 border border-slate-700 rounded-xl px-3.5 py-2.5 text-xs text-white focus:outline-none focus:border-emerald-500" />

              <label class="block text-xs font-semibold text-slate-200 mb-1">Upload Your CV (PDF, Stored for Applications)</label>
              <p class="text-[11px] text-slate-400 mb-2">Saved on your profile for application auto-fill and download without PDF parsing.</p>
                            <input type="file" id="inCvFile" name="cv_file" accept=".pdf"
                class="block w-full text-xs text-slate-300 file:mr-3 file:py-2 file:px-3 file:rounded-lg file:border-0 file:text-xs file:font-semibold file:bg-emerald-500 file:text-slate-950 hover:file:bg-emerald-400 cursor-pointer" />
              <p id="existingCvNote" class="text-[11px] text-emerald-400 mt-1.5 hidden"></p>
              <details class="mt-3">
                <summary class="text-[11px] text-slate-400 cursor-pointer hover:text-slate-200">View/edit extracted CV summary text</summary>
                <textarea id="inCvSummary" name="cv_summary" rows="4" placeholder="Auto-extracted from your PDF..."
                  class="mt-2 w-full bg-slate-900 border border-slate-700 rounded-xl p-3 text-xs text-slate-200 focus:outline-none focus:border-emerald-500"></textarea>
              </details>
            </div>

            <!-- Optional Custom Backend / Neon / Gemini Override -->
            <details id="advancedBackendBox" class="bg-slate-950 border border-slate-800 rounded-xl p-4 text-xs">
              <summary class="font-semibold text-slate-300 cursor-pointer">
                Optional: Custom Backend URL / Neon DB & Gemini API Key (For Self-Hosting)
              </summary>
              <div class="mt-3 space-y-3">
                <div class="grid sm:grid-cols-3 gap-2 text-[11px]">
                  <a href="https://console.neon.tech/signup" target="_blank" class="bg-slate-900 border border-slate-800 rounded-lg p-2.5 text-sky-400 hover:underline">1. Neon Postgres ↗</a>
                  <a href="https://aistudio.google.com/apikey" target="_blank" class="bg-slate-900 border border-slate-800 rounded-lg p-2.5 text-sky-400 hover:underline">2. Gemini API Key ↗</a>
                  <a href="https://dashboard.render.com" target="_blank" class="bg-slate-900 border border-slate-800 rounded-lg p-2.5 text-sky-400 hover:underline">3. Render Deploy ↗</a>
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-400 mb-1">Custom Backend API URL (Leave blank to use current host)</label>
                  <input type="url" id="inBackendUrl" placeholder="https://your-backend.onrender.com"
                    class="w-full bg-slate-900 border border-slate-700 rounded-xl px-3 py-2 text-xs text-white focus:outline-none focus:border-emerald-500" />
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-400 mb-1">Custom Neon PostgreSQL URL (Leave blank to use shared DB)</label>
                  <input type="text" id="inDbUrl" name="database_url" placeholder="postgresql://..."
                    class="w-full bg-slate-900 border border-slate-700 rounded-xl px-3 py-2 text-xs text-white focus:outline-none focus:border-emerald-500" />
                </div>
                <div>
                  <label class="block text-[11px] font-semibold text-slate-400 mb-1">Custom Gemini API Key (Leave blank to use shared AI key)</label>
                  <input type="password" id="inGeminiKey" name="gemini_api_key" placeholder="AIzaSy..."
                    class="w-full bg-slate-900 border border-slate-700 rounded-xl px-3 py-2 text-xs text-white focus:outline-none focus:border-emerald-500" />
                </div>
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-2 border-t border-slate-800/80">
                <div>
                  <label class="block text-xs font-semibold text-slate-300 mb-1">Telegram Bot Token (Optional)</label>
                  <input type="password" id="inTelegramToken" name="telegram_bot_token" placeholder="123456:ABC-DEF..."
                    class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2 text-xs text-white focus:outline-none focus:border-emerald-500" />
                </div>
                <div>
                  <label class="block text-xs font-semibold text-slate-300 mb-1">Telegram Chat ID (Optional)</label>
                  <input type="text" id="inTelegramChatId" name="telegram_chat_id" placeholder="e.g. 987654321 or @channel"
                    class="w-full bg-slate-950 border border-slate-700 rounded-xl px-3.5 py-2 text-xs text-white focus:outline-none focus:border-emerald-500" />
                </div>
              </div>
              <div class="flex items-center justify-between gap-2">
                <span class="text-[11px] text-slate-400">Get a token from <strong>@BotFather</strong> and your Chat ID from <strong>@userinfobot</strong> on Telegram.</span>
                <button type="button" onclick="testTelegramFromForm()"
                  class="shrink-0 bg-slate-800 hover:bg-slate-700 text-sky-300 border border-slate-700 text-xs font-medium px-3 py-1.5 rounded-lg">
                  Test Telegram
                </button>
              </div>
              </div>
            </details>

            <button id="saveSetupBtn" type="submit" class="w-full bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-bold text-sm py-3 rounded-xl transition">
              Save Profile & View My Matched Jobs
            </button>
          </form>
        </div>
      </div>
    </section>

    <!-- MAIN DASHBOARD -->
    <section id="dashboardView" class="hidden">
      <div class="bg-slate-900/80 border border-slate-800 rounded-xl p-3 mb-3 flex flex-wrap items-center gap-2">
        <span class="text-[11px] font-semibold text-slate-400 mr-1">1-Tap Copy:</span>
        <button onclick="copyProfile('full_name', 'Full Name')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">Name</button>
        <button onclick="copyProfile('email', 'Email')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">Email</button>
        <button onclick="copyProfile('linkedin', 'LinkedIn URL')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">LinkedIn</button>
        <button onclick="copyProfile('github', 'GitHub URL')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">GitHub</button>
        <button onclick="copyProfile('location', 'Location')" class="bg-slate-800 active:bg-emerald-600 text-xs px-2.5 py-1.5 rounded-lg">Location</button>
      </div>

      <!-- Active CV Skills Pill Bar -->
      <div id="scanStatusBanner" class="hidden mb-4 bg-emerald-950/50 border border-emerald-500/30 rounded-xl px-4 py-2.5 text-xs text-emerald-200 flex items-center justify-between gap-3">
        <span id="scanStatusText">Scanning remote job boards with your keywords...</span>
        <span class="text-[11px] text-emerald-400">Auto-refreshing</span>
      </div>

      <div id="skillsBar" class="hidden mb-4 bg-slate-900/70 border border-slate-800/90 rounded-xl px-3.5 py-3 flex flex-col gap-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <div class="flex flex-wrap items-center gap-1.5">
            <span class="text-xs text-slate-400 mr-1">Active Search Keywords (click to filter):</span>
            <span id="skillsList" class="inline-flex flex-wrap items-center gap-1.5"></span>
          </div>
          <button id="clearFilterBtn" type="button" onclick="toggleKeywordFilter('')" class="hidden text-[11px] text-amber-300 hover:underline">
            Clear filter
          </button>
        </div>
        <div class="flex flex-wrap items-center gap-2 pt-1 border-t border-slate-800/80">
          <input type="text" id="inlineKeywordInput" placeholder="Add skill or keyword (e.g. next.js, nestjs, aws)..."
            class="flex-1 min-w-[200px] bg-slate-950 border border-slate-700 rounded-lg px-3 py-1.5 text-xs text-white focus:outline-none focus:border-emerald-500" />
          <button type="button" onclick="addInlineKeyword()"
            class="bg-slate-800 hover:bg-slate-700 text-emerald-300 border border-slate-700 text-xs font-medium px-3 py-1.5 rounded-lg">
            + Add
          </button>
          <button type="button" onclick="saveAndRescanKeywords()"
            class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3 py-1.5 rounded-lg">
            Save & Scan Keywords
          </button>
        </div>
      </div>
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
    let activeKeywordFilter = '';
    let draftKeywords = [];

    function getCreds() {
      return {
        userEmail: localStorage.getItem('rja_user_email') || '',
        backendUrl: (localStorage.getItem('rja_backend_url') || '').replace(/\/$/, ''),
        dbUrl: localStorage.getItem('rja_database_url') || '',
        geminiKey: localStorage.getItem('rja_gemini_api_key') || '',
      };
    }

    function apiUrl(path) {
      const { backendUrl } = getCreds();
      return backendUrl ? `${backendUrl}${path}` : path;
    }

    function apiHeaders(extra = {}) {
      const { userEmail, dbUrl, geminiKey } = getCreds();
      const h = { ...extra };
      if (userEmail) h['X-User-Email'] = userEmail;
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

    function renderKeywordEditor() {
      const box = document.getElementById('keywordTags');
      const hidden = document.getElementById('inKeywords');
      if (!box || !hidden) return;
      hidden.value = draftKeywords.join(', ');
      if (!draftKeywords.length) {
        box.innerHTML = '<span class="text-[11px] text-slate-500">No keywords added yet. Add skills or roles like React, TypeScript, Node.js, Python.</span>';
        return;
      }
      box.innerHTML = draftKeywords.map((kw, idx) =>
        `<button type="button" onclick="removeKeywordAt(${idx})" title="Click to remove"
          class="inline-flex items-center gap-1 text-[11px] bg-slate-800 hover:bg-rose-950 text-emerald-300 hover:text-rose-200 px-2.5 py-1 rounded-full border border-slate-700 transition">
          <span>${escapeHtml(kw)}</span><span class="font-bold">×</span>
        </button>`
      ).join('');
    }

    function addKeywordFromDraft() {
   const inp = document.getElementById('inKeywordDraft');
   if (!inp) return;
      const parts = inp.value.split(new RegExp('[,\\n]+')).map(s => s.trim().toLowerCase()).filter(Boolean);
   for (const part of parts) {
     if (!draftKeywords.includes(part)) draftKeywords.push(part);
   }
   inp.value = '';
   renderKeywordEditor();
 }

    function removeKeywordAt(idx) {
      draftKeywords.splice(idx, 1);
      renderKeywordEditor();
    }

    function toggleKeywordFilter(kw) {
      activeKeywordFilter = (activeKeywordFilter === kw) ? '' : kw;
      loadJobs();
    }

    document.addEventListener('keydown', (e) => {
      if (e.target && e.target.id === 'inKeywordDraft' && (e.key === 'Enter' || e.key === ',')) {
        e.preventDefault();
        addKeywordFromDraft();
      }
    });

    function switchAuthTab(mode) {
      const isNew = mode === 'new';
      document.getElementById('newUserPanel').classList.toggle('hidden', !isNew);
      document.getElementById('signInForm').classList.toggle('hidden', isNew);
      document.getElementById('tabNewUser').className = isNew
        ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 text-xs font-semibold px-3.5 py-1.5 rounded-lg'
        : 'bg-slate-950 text-slate-400 border border-slate-800 text-xs font-semibold px-3.5 py-1.5 rounded-lg';
      document.getElementById('tabSignIn').className = !isNew
        ? 'bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 text-xs font-semibold px-3.5 py-1.5 rounded-lg'
        : 'bg-slate-950 text-slate-400 border border-slate-800 text-xs font-semibold px-3.5 py-1.5 rounded-lg';
      document.getElementById('setupError').classList.add('hidden');
    }

    async function testTelegramFromForm() {
      const token = document.getElementById('inTelegramToken')?.value.trim() || '';
      const chatId = document.getElementById('inTelegramChatId')?.value.trim() || '';
      const res = await fetch(apiUrl('/api/telegram/test'), {
        method: 'POST',
        headers: apiHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ telegram_bot_token: token, telegram_chat_id: chatId }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || 'Telegram test failed');
        return;
      }
      showToast(data.message || 'Test message sent to Telegram!');
    }

    function openSetup(canCancel = false) {
      document.getElementById('dashboardView').classList.add('hidden');
      document.getElementById('setupWizard').classList.remove('hidden');
      document.getElementById('cancelSetupBtn').classList.toggle('hidden', !canCancel);
      switchAuthTab('new');

      const { userEmail, backendUrl, dbUrl, geminiKey } = getCreds();
      document.getElementById('inEmail').value = profile.email || userEmail || '';
      document.getElementById('inFullName').value = profile.full_name || '';
      document.getElementById('inLocation').value = profile.location || '';
      document.getElementById('inPhone').value = profile.phone || '';
      document.getElementById('inLinkedin').value = profile.linkedin || '';
      document.getElementById('inGithub').value = profile.github || '';
      document.getElementById('inPortfolio').value = profile.portfolio || '';
      draftKeywords = [...(profile.skills || [])];
      renderKeywordEditor();
      document.getElementById('inCvSummary').value = profile.cv_summary || '';
      document.getElementById('inBackendUrl').value = backendUrl;
      document.getElementById('inDbUrl').value = dbUrl;
      document.getElementById('inGeminiKey').value = geminiKey;
      document.getElementById('inTelegramToken').value = profile.telegram_bot_token || '';
      document.getElementById('inTelegramChatId').value = profile.telegram_chat_id || '';

      const cvNote = document.getElementById('existingCvNote');
      if (profile.cv_filename) {
        cvNote.textContent = `Current CV saved: ${profile.cv_filename} (upload a new PDF only if you want to update it)`;
        cvNote.classList.remove('hidden');
      } else {
        cvNote.classList.add('hidden');
      }
    }

    function closeSetup() {
      document.getElementById('setupWizard').classList.add('hidden');
      document.getElementById('dashboardView').classList.remove('hidden');
    }

    function signOut() {
      localStorage.removeItem('rja_user_email');
      profile = {};
      activeKeywordFilter = '';
      document.getElementById('headerActions').classList.add('hidden');
      document.getElementById('appTitle').textContent = 'Remote Job Agent';
      document.getElementById('subTitle').textContent = 'Personalized AI Remote Job Pipeline';
      openSetup(false);
    }

    async function submitSignIn(e) {
      e.preventDefault();
      const btn = document.getElementById('signInBtn');
      const errBox = document.getElementById('setupError');
      errBox.classList.add('hidden');
      btn.disabled = true;
      btn.textContent = 'Loading Your Profile...';

      try {
        const fd = new FormData(document.getElementById('signInForm'));
        const res = await fetch(apiUrl('/api/login'), {
          method: 'POST',
          headers: apiHeaders(),
          body: fd,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Sign in failed');
        localStorage.setItem('rja_user_email', data.email);
        if (data.database_url) localStorage.setItem('rja_database_url', data.database_url);
        showToast(`Welcome back, ${data.email}!`);
        await initApp();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Open My Job Queue';
      }
    }

    async function submitSetup(e) {
      e.preventDefault();
      addKeywordFromDraft();
      renderKeywordEditor();

      const btn = document.getElementById('saveSetupBtn');
      const errBox = document.getElementById('setupError');
      errBox.classList.add('hidden');
      btn.disabled = true;
      btn.textContent = 'Saving Profile & Keywords...';

      try {
        const customBackend = document.getElementById('inBackendUrl').value.trim().replace(/\/$/, '');
        if (customBackend) localStorage.setItem('rja_backend_url', customBackend);
        else localStorage.removeItem('rja_backend_url');

        const fd = new FormData(document.getElementById('setupForm'));
        const res = await fetch(apiUrl('/api/setup'), {
          method: 'POST',
          headers: apiHeaders(),
          body: fd,
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Setup failed');

        localStorage.setItem('rja_user_email', data.email);
        if (data.database_url) localStorage.setItem('rja_database_url', data.database_url);
        if (data.gemini_api_key) localStorage.setItem('rja_gemini_api_key', data.gemini_api_key);
        showToast('Profile & keywords saved!');
        await initApp();
      } catch (err) {
        errBox.textContent = err.message;
        errBox.classList.remove('hidden');
      } finally {
        btn.disabled = false;
        btn.textContent = 'Save Profile & View My Matched Jobs';
      }
    }

    async function initApp() {
      try {
        const res = await fetch(apiUrl('/api/profile'), { headers: apiHeaders() });
        profile = await res.json();
        document.getElementById('dbBadge').textContent = profile.db_mode || 'Setup Needed';

        if (!profile.has_server_db && !getCreds().dbUrl) {
          const note = document.getElementById('dbConnectedNote');
          const adv = document.getElementById('advancedBackendBox');
          if (note) note.classList.add('hidden');
          if (adv) adv.open = true;
        }

        if (!res.ok || !profile.authenticated) {
          document.getElementById('headerActions').classList.add('hidden');
          openSetup(false);
          if (profile.error) {
            const errBox = document.getElementById('setupError');
            errBox.textContent = profile.error;
            errBox.classList.remove('hidden');
          }
          return;
        }

        document.getElementById('appTitle').textContent = `${profile.full_name.split(' ')[0]}'s Job Agent`;
        document.getElementById('subTitle').textContent = `Signed in as ${profile.email} • Filtered by your keywords`;
        document.getElementById('headerActions').classList.remove('hidden');

        const skillsBar = document.getElementById('skillsBar');
        const skillsList = document.getElementById('skillsList');
        if (true) {
          renderDashboardKeywords();
          skillsBar.classList.remove('hidden');
        } else {
          skillsBar.classList.add('hidden');
        }

        closeSetup();
        await loadJobs();
      } catch (err) {
        document.getElementById('dbBadge').textContent = 'Connection Error';
        openSetup(false);
        const errBox = document.getElementById('setupError');
        errBox.textContent = `Could not reach server: ${err.message}`;
        errBox.classList.remove('hidden');
      }
    }

    function copyProfile(key, label) {
      if (!profile[key]) { showToast(`No ${label} configured`); return; }
      navigator.clipboard.writeText(profile[key]);
      showToast(`Copied ${label}!`);
    }

    function downloadCV() {
      const { userEmail, dbUrl } = getCreds();
      const params = new URLSearchParams();
      if (userEmail) params.set('email', userEmail);
      if (dbUrl) params.set('db', dbUrl);
      window.open(apiUrl(`/api/cv/download?${params.toString()}`), '_blank');
    }

    function openApplyRoute(jobId) {
      const { userEmail, dbUrl } = getCreds();
      const params = new URLSearchParams();
      if (userEmail) params.set('email', userEmail);
      if (dbUrl) params.set('db', dbUrl);
      if (!profile.is_cloud) {
        autoFill(jobId);
      }
      window.open(apiUrl(`/apply/${jobId}?${params.toString()}`), '_blank');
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
      const res = await fetch(apiUrl(`/api/jobs?status=${currentStatus}`), { headers: apiHeaders() });
      if (res.status === 401) { signOut(); return; }
      const data = await res.json();
      const list = document.getElementById('jobsList');
      const filteredJobs = activeKeywordFilter
        ? data.jobs.filter(j => `${j.title} ${j.company} ${j.matching_skills} ${j.outreach_hook}`.toLowerCase().includes(activeKeywordFilter.toLowerCase()))
        : data.jobs;

      const filterNote = activeKeywordFilter ? ` for "${activeKeywordFilter}"` : '';
      document.getElementById('statsLabel').textContent = `${filteredJobs.length} role(s) matched${filterNote}`;

      const scanBtn = document.getElementById('scanBtn');
      scanBtn.textContent = data.scan_running ? 'Scanning...' : 'Scan Now';
      scanBtn.disabled = data.scan_running;
      syncScanBanner(Boolean(data.scan_running));

      if (!filteredJobs.length) {
        list.innerHTML = `<div class="bg-slate-900/60 border border-slate-800 rounded-xl p-8 text-center text-sm text-slate-400">No roles in your queue yet. Tap <strong class="text-emerald-400">Scan Now</strong> to fetch and score remote jobs tailored to your keywords!</div>`;
        return;
      }

      list.innerHTML = filteredJobs.map(j => `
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
                <button type="button" onclick="autoFill(${j.id})" class="bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold text-xs px-3.5 py-2 rounded-lg">
                  Auto-Fill in Chrome
                </button>
              ` : ''}
              <button type="button" onclick="openApplyRoute(${j.id})" class="${profile.is_cloud ? 'bg-emerald-500 hover:bg-emerald-400 text-slate-950 font-semibold' : 'bg-slate-800 hover:bg-slate-700 text-slate-200'} text-xs px-3.5 py-2 rounded-lg">
                Apply & Attach CV ↗
              </button>
              ${j.status !== 'applied' ? `<button type="button" onclick="markStatus(${j.id}, 'applied')" class="bg-sky-500/20 hover:bg-sky-500/30 text-sky-300 border border-sky-500/30 text-xs px-3 py-2 rounded-lg">Mark Applied</button>` : ''}
              ${j.status === 'new' ? `<button type="button" onclick="markStatus(${j.id}, 'skipped')" class="bg-slate-800 hover:bg-rose-950 text-slate-400 hover:text-rose-300 text-xs px-3 py-2 rounded-lg">Skip</button>` : ''}
            </div>
          </div>

          ${j.outreach_hook ? `
            <div class="bg-slate-950/70 border border-slate-800/80 rounded-lg p-3 text-xs text-slate-300 flex items-start justify-between gap-2">
              <div><span class="text-emerald-400 font-semibold">Hook:</span> ${escapeHtml(j.outreach_hook)}</div>
              <button type="button" onclick="copyField(${j.id}, 'outreach_hook', 'Outreach hook')" class="shrink-0 bg-slate-800 px-2.5 py-1 rounded text-[11px] text-slate-200">Copy</button>
            </div>
          ` : ''}

          ${j.cover_letter ? `
            <div class="flex items-center gap-2">
              <button type="button" onclick="copyField(${j.id}, 'cover_letter', 'Cover letter')" class="bg-slate-800 hover:bg-slate-700 text-emerald-300 text-xs px-3 py-1.5 rounded-lg border border-slate-700">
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
      const res = await fetch(apiUrl(`/api/jobs/${id}/autofill`), { method: 'POST', headers: apiHeaders() });
      const data = await res.json();
      showToast(data.message || 'Launching Chrome...');
    }

    async function markStatus(id, status) {
      await fetch(apiUrl(`/api/jobs/${id}/status`), {
        method: 'PATCH',
        headers: apiHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ status })
      });
      showToast(`Marked as ${status}`);
      loadJobs();
    }

        let scanPollTimer = null;

    function syncScanBanner(isScanning) {
      const banner = document.getElementById('scanStatusBanner');
      const textEl = document.getElementById('scanStatusText');
      if (!banner || !textEl) return;
      const kws = (profile.skills || []).join(', ') || 'default stack keywords';
      if (isScanning) {
        textEl.textContent = `Scanning live job boards for keywords: ${kws} — evaluating & scoring matches...`;
        banner.classList.remove('hidden');
        if (!scanPollTimer) {
          scanPollTimer = setInterval(async () => {
            await loadJobs();
          }, 3000);
        }
      } else {
        banner.classList.add('hidden');
        if (scanPollTimer) {
          clearInterval(scanPollTimer);
          scanPollTimer = null;
        }
      }
    }

    function addInlineKeyword() {
      const inp = document.getElementById('inlineKeywordInput');
      if (!inp) return;
      const parts = inp.value.split(new RegExp('[,\\n]+')).map(s => s.trim().toLowerCase()).filter(Boolean);
      const current = Array.isArray(profile.skills) ? [...profile.skills] : [];
      for (const part of parts) {
        if (!current.includes(part)) current.push(part);
      }
      profile.skills = current;
      inp.value = '';
      renderDashboardKeywords();
    }

    function removeDashboardKeyword(kw) {
      profile.skills = (profile.skills || []).filter(x => x !== kw);
      if (activeKeywordFilter === kw) activeKeywordFilter = '';
      renderDashboardKeywords();
      loadJobs();
    }

    function renderDashboardKeywords() {
      const skillsBar = document.getElementById('skillsBar');
      const skillsList = document.getElementById('skillsList');
      const clearBtn = document.getElementById('clearFilterBtn');
      if (!skillsBar || !skillsList) return;
      const kws = profile.skills || [];
      skillsBar.classList.remove('hidden');
      if (clearBtn) {
        clearBtn.classList.toggle('hidden', !activeKeywordFilter);
      }
      if (!kws.length) {
        skillsList.innerHTML = '<span class="text-[11px] text-amber-300">No keywords set — add one below to match exact jobs.</span>';
        return;
      }
      skillsList.innerHTML = kws.map(s => {
        const isSel = activeKeywordFilter === s;
        const safeEnc = encodeURIComponent(s);
        return `<span class="inline-flex items-center gap-1 text-[11px] rounded-md border ${isSel ? 'bg-emerald-500 text-slate-950 border-emerald-400 font-semibold' : 'bg-slate-800 text-slate-200 border-slate-700'}">
          <button type="button" onclick="toggleKeywordFilter(decodeURIComponent('${safeEnc}'))" class="px-2 py-0.5 cursor-pointer">${escapeHtml(s)}</button>
          <button type="button" onclick="removeDashboardKeyword(decodeURIComponent('${safeEnc}'))" title="Remove keyword" class="pr-1.5 pl-0.5 opacity-75 hover:opacity-100 cursor-pointer">×</button>
        </span>`;
      }).join('');
    }

    async function saveAndRescanKeywords() {
      addInlineKeyword();
      const res = await fetch(apiUrl('/api/profile/keywords'), {
        method: 'POST',
        headers: apiHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ keywords: profile.skills || [] }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || 'Could not save keywords');
        return;
      }
      profile.skills = data.skills || [];
      renderDashboardKeywords();
      showToast('Keywords saved — scanning matching jobs...');
      await triggerScan();
    }

    document.addEventListener('keydown', (e) => {
      if (e.target && e.target.id === 'inlineKeywordInput' && (e.key === 'Enter' || e.key === ',')) {
        e.preventDefault();
        addInlineKeyword();
      }
    });

    async function triggerScan() {
      if (Array.isArray(profile.skills)) {
        await fetch(apiUrl('/api/profile/keywords'), {
          method: 'POST',
          headers: apiHeaders({ 'Content-Type': 'application/json' }),
          body: JSON.stringify({ keywords: profile.skills }),
        }).catch(() => {});
      }
      const res = await fetch(apiUrl('/api/scan'), { method: 'POST', headers: apiHeaders() });
      const data = await res.json();
      showToast(data.message);
      loadJobs();
    }

    initApp();
  </script>
</body>
</html>"""
