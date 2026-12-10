import asyncio
import html
import json
import re
import time
from datetime import datetime
from pathlib import Path

import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types
from playwright.async_api import async_playwright
from pydantic import BaseModel, Field

CONFIG = json.loads(Path("config.json").read_text(encoding="utf-8"))
COMPANIES = json.loads(Path("companies.json").read_text(encoding="utf-8"))
SEEN_FILE = Path("seen_jobs.json")
APPLIED_FILE = Path("applied_log.json")
def _fallback_cv_profile(pdf_bytes: bytes, full_name: str = "", email: str = "") -> tuple[str, str, list[str], str]:
    raw_text = ""
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        raw_text = "\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:
        pass
    if not raw_text.strip():
        try:
            import subprocess, tempfile
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
                tmp.write(pdf_bytes)
                tmp.flush()
                res = subprocess.run(["pdftotext", tmp.name, "-"], capture_output=True, text=True, timeout=10)
                if res.returncode == 0:
                    raw_text = res.stdout
        except Exception:
            pass

    haystack = f"{raw_text}\n{full_name}\n{email}".lower()
    known_skills = [
        "TypeScript", "JavaScript", "React", "Next.js", "Node.js", "NestJS",
        "Express", "Python", "FastAPI", "PostgreSQL", "MongoDB", "Prisma",
        "TypeORM", "Tailwind CSS", "Docker", "AWS", "Git", "REST APIs",
        "GraphQL", "Playwright", "Linux", "Full-Stack", "Frontend", "Backend"
    ]
    skills = [s for s in known_skills if s.lower() in haystack]
    if not skills:
        skills = ["Full-Stack Development", "TypeScript", "React", "Node.js", "PostgreSQL"]

    summary_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    summary = " ".join(summary_lines[:6])[:500] if summary_lines else (
        f"Experienced software engineer ({full_name or email}) focused on full-stack web development and scalable systems."
    )
    return (
        full_name or "Candidate",
        "Senior Full-Stack Software Engineer",
        skills[:15],
        summary,
    )


def _call_gemini_json(prompt: str, schema_cls, api_key: str = "", pdf_bytes: bytes | None = None, model: str = "gemini-3.5-flash-lite"):
    import base64
    import os
    import requests
    key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if key.startswith("AQ."):
        parts = []
        if pdf_bytes:
            parts.append({"inlineData": {"mimeType": "application/pdf", "data": base64.b64encode(pdf_bytes).decode("ascii")}})
        parts.append({"text": prompt})
        url = f"https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent?key={key}"
        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
                "responseSchema": schema_cls.model_json_schema(),
            },
        }
        r = requests.post(url, json=payload, timeout=45)
        if r.status_code != 200:
            raise RuntimeError(f"Vertex Express HTTP {r.status_code}: {r.text[:400]}")
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        return schema_cls.model_validate_json(text)

    cl = genai.Client(api_key=key) if key else genai.Client()
    contents = [types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"), prompt] if pdf_bytes else prompt
    resp = cl.models.generate_content(
        model=model,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=schema_cls,
            temperature=0.1,
        ),
    )
    return schema_cls.model_validate_json(resp.text)


def get_genai_client(api_key: str = ""):
    import os
    key = (api_key or os.getenv("GEMINI_API_KEY", "")).strip()
    if not key:
        return genai.Client()
    if key.startswith("AQ."):
        return genai.Client(vertexai=True, api_key=key)
    return genai.Client(api_key=key)

MY_CV_SUMMARY = f"""
Name: {CONFIG['full_name']}
Role: Full-Stack Software Engineer (5+ years professional experience, 4+ years remote)
Links: GitHub ({CONFIG['github']}) | LinkedIn ({CONFIG['linkedin']}) | Portfolio ({CONFIG['portfolio']})
Core Stack: TypeScript, JavaScript, React.js, Next.js, Node.js, NestJS, Express.js,
PostgreSQL, Prisma, TypeORM, MongoDB, Tailwind CSS, Docker, AWS S3, GitHub Actions, PWA.
Experience & Shipped Projects:
- Web Developer at Stat-Health / Lumia Health (Boston-based US healthtech wearable startup):
  Built the greenfield customer-facing web application from scratch using React.js, Node.js,
  AWS, RudderStack analytics, and ShakeBugs monitoring, including an order-tracking portal
  and a 25-photo mobile ear-capture workflow.
- Multi-Tenant Inventory, POS & Hospitality SaaS Platform (inventory.ethioterratrade.com):
  Architected a four-vertical SaaS ERP using Next.js, NestJS, Prisma, and PostgreSQL featuring
  offline-first PWA sync, double-entry general ledger accounting, and automated notifications.
- Mining Concession Marketplace Platform (mining.ethioterratrade.com):
  Built a full-stack concession and incident-reporting marketplace with NestJS, PostgreSQL,
  React, AWS S3, and Capacitor mobile shells.
Location: {CONFIG['location']} (UTC+3). Available for async or EMEA/US-overlap remote roles.
"""

RSS_FEEDS = [
    "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-front-end-programming-jobs.rss",
    "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
    "https://remotive.com/remote-jobs/feed/software-dev",
    "https://himalayas.app/jobs/rss",
]

STACK_KEYWORDS = {
    "typescript", "react", "next.js", "nextjs", "node", "nodejs",
    "nestjs", "javascript", "full-stack", "fullstack", "frontend", "front-end"
}

OBVIOUS_LOCAL_ONLY_RE = re.compile(
    r"\b(us\s*only|united\s*states\s*only|u\.s\.\s*only|must\s*reside\s*in\s*the\s*us|"
    r"authorized\s*to\s*work\s*in\s*the\s*united\s*states|canada\s*only|uk\s*only)\b",
    re.IGNORECASE,
)


class JobEvaluation(BaseModel):
    is_globally_eligible: bool = Field(
        description="True ONLY if someone in Ethiopia (UTC+3) can apply. False if restricted to US-only, North America, EU-only, UK-only, or requires US work authorization."
    )
    location_restriction_reason: str = Field(
        description="Short note on location/timezone rules (e.g., 'Worldwide', 'EMEA/UTC+3 compatible', or 'US-only W2')."
    )
    match_score: int = Field(description="1 to 10 fit score against the candidate's CV.")
    matching_skills: list[str] = Field(description="Top 3-5 matching skills.")
    tailored_pitch: str = Field(description="Punchy 2-sentence LinkedIn/email outreach hook.")
    cover_letter: str = Field(
        description=(
            "ONLY if is_globally_eligible is true AND match_score >= 8, write a crisp, "
            "plain-text 3-paragraph cover letter (180-220 words, zero Markdown) ready to paste. "
            "Highlight shipped work matching the role, remote US startup experience, and sign off "
            f"as {CONFIG['full_name']}. Otherwise return empty string."
        )
    )


class FormAnswers(BaseModel):
    answers: dict[str, str] = Field(
        description="Map of exact question label -> concise, honest, engineer-to-engineer answer based strictly on the CV."
    )


def clean_html(raw_html: str) -> str:
    unescaped = html.unescape(raw_html or "")
    soup = BeautifulSoup(unescaped, "html.parser")
    return re.sub(r"\s+", " ", soup.get_text(separator=" ", strip=True))[:4500]


def slugify(text: str, max_len: int = 45) -> str:
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")[:max_len] or "role"


def load_json_set(path: Path) -> set[str]:
    return set(json.loads(path.read_text())) if path.exists() else set()


def save_json_set(path: Path, data: set[str]) -> None:
    path.write_text(json.dumps(sorted(data), indent=2))


def passes_local_filter(title: str, location: str, description: str, custom_skills: list[str] | None = None) -> bool:
    blob = f"{title} {location} {description}".lower()
    keywords = {s.lower().strip() for s in custom_skills if s and len(s.strip()) >= 2} if custom_skills else STACK_KEYWORDS
    if not any(kw in blob for kw in keywords):
        return False
    if OBVIOUS_LOCAL_ONLY_RE.search(f"{title} {location} {description[:1000]}"):
        return False
    return True


def send_telegram(message: str) -> None:
    token = CONFIG.get("telegram_bot_token", "").strip()
    chat_id = CONFIG.get("telegram_chat_id", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": message[:4000], "disable_web_page_preview": True},
            timeout=10,
        )
    except Exception as e:
        print(f"  [!] Telegram error: {e}")


def fetch_greenhouse_jobs(slugs: list[str]) -> list[dict]:
    jobs = []
    for slug in slugs:
        url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
        try:
            resp = requests.get(url, timeout=12)
            if resp.status_code != 200:
                continue
            for item in resp.json().get("jobs", []):
                loc = (item.get("location") or {}).get("name", "")
                desc = clean_html(item.get("content", ""))
                if "remote" not in f"{loc} {desc[:500]}".lower():
                    continue
                jobs.append({
                    "source": f"Greenhouse ({slug})",
                    "title": f"{item.get('title', 'Role')} @ {slug.capitalize()}",
                    "link": item.get("absolute_url", ""),
                    "location": loc,
                    "description": f"Location: {loc}\n{desc}",
                })
        except Exception:
            continue
    return jobs


def fetch_ashby_jobs(slugs: list[str]) -> list[dict]:
    jobs = []
    for slug in slugs:
        url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        try:
            resp = requests.get(url, timeout=12)
            if resp.status_code != 200:
                continue
            for item in resp.json().get("jobs", []):
                is_remote = item.get("isRemote") or item.get("workplaceType") == "Remote"
                loc = item.get("location", "")
                if not is_remote and "remote" not in loc.lower():
                    continue
                desc = item.get("descriptionPlain") or clean_html(item.get("descriptionHtml", ""))
                apply_link = item.get("applyUrl") or item.get("jobUrl", "")
                jobs.append({
                    "source": f"Ashby ({slug})",
                    "title": f"{item.get('title', 'Role')} @ {slug.capitalize()}",
                    "link": apply_link,
                    "location": loc,
                    "description": f"Location: {loc}\n{desc[:4500]}",
                })
        except Exception:
            continue
    return jobs


def fetch_lever_jobs(slugs: list[str]) -> list[dict]:
    jobs = []
    for slug in slugs:
        url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        try:
            resp = requests.get(url, timeout=12)
            if resp.status_code != 200:
                continue
            for item in resp.json():
                cats = item.get("categories") or {}
                loc = cats.get("location", "")
                workplace = item.get("workplaceType", "")
                if "remote" not in f"{loc} {workplace}".lower():
                    continue
                lists_text = " ".join(
                    f"{lst.get('text', '')}: {clean_html(lst.get('content', ''))}"
                    for lst in item.get("lists", [])
                )
                full_desc = f"{item.get('descriptionPlain', '')} {lists_text} {item.get('additionalPlain', '')}"
                jobs.append({
                    "source": f"Lever ({slug})",
                    "title": f"{item.get('text', 'Role')} @ {slug.capitalize()}",
                    "link": item.get("applyUrl") or item.get("hostedUrl", ""),
                    "location": loc,
                    "description": f"Location: {loc}\n{full_desc[:4500]}",
                })
        except Exception:
            continue
    return jobs


def fetch_rss_jobs(feed_urls: list[str]) -> list[dict]:
    jobs = []
    for feed_url in feed_urls:
        feed = feedparser.parse(feed_url)
        for entry in feed.entries:
            jobs.append({
                "source": "RSS",
                "title": entry.get("title", "Untitled").strip(),
                "link": entry.get("link", "").strip(),
                "location": "",
                "description": clean_html(entry.get("summary", "") or entry.get("description", "")),
            })
    return jobs


class ExtractedCVProfile(BaseModel):
    summary: str = Field(description="Comprehensive plain-text CV summary including role, years of experience, core tech stack, shipped projects, and location.")
    skills: list[str] = Field(description="List of 10-25 lowercase technical keywords/skills from the CV (e.g. ['typescript', 'react', 'node.js', 'python', 'postgresql', 'aws']).")


def _extract_pdf_text_local(pdf_bytes: bytes) -> str:
    try:
        import io
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(pdf_bytes))
        txt = "
".join((page.extract_text() or "") for page in reader.pages).strip()
        if txt:
            return txt
    except Exception:
        pass
    try:
        import subprocess, tempfile
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            tmp.write(pdf_bytes)
            tmp.flush()
            res = subprocess.run(["pdftotext", tmp.name, "-"], capture_output=True, text=True, timeout=10)
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip()
    except Exception:
        pass
    return ""


def _infer_skills_from_text(text: str) -> list[str]:
    known = [
        "TypeScript", "JavaScript", "React", "Next.js", "Node.js", "NestJS",
        "Express", "Python", "FastAPI", "PostgreSQL", "MongoDB", "Prisma",
        "TypeORM", "Tailwind CSS", "Docker", "AWS", "Git", "REST APIs",
        "GraphQL", "Playwright", "Linux", "Full-Stack", "Frontend", "Backend"
    ]
    low = text.lower()
    found = [k for k in known if k.lower() in low]
    return found[:15] or ["Full-Stack Development", "TypeScript", "React", "Node.js", "PostgreSQL"]


def extract_cv_profile_from_pdf(pdf_bytes: bytes, api_key: str = ""):
    raw_text = _extract_pdf_text_local(pdf_bytes)
    skills = _infer_skills_from_text(raw_text)
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    summary = " ".join(lines[:6])[:500] if lines else (
        "Full-stack software engineer experienced with modern web applications, APIs, and databases."
    )
    try:
        prompt = (
            "Extract candidate profile JSON with keys: candidate_name (str), headline (str), "
            "skills (list of str), summary (str).

CV TEXT:
" + (raw_text[:8000] or "PDF resume")
        )
        parsed = _call_gemini_json(prompt, ExtractedCVProfile, api_key=api_key)
        out_skills = list(parsed.skills) if getattr(parsed, "skills", None) else skills
        out_summary = getattr(parsed, "summary", "") or summary
        return (
            getattr(parsed, "candidate_name", "") or "Candidate",
            getattr(parsed, "headline", "") or "Senior Full-Stack Software Engineer",
            out_skills,
            out_summary,
        )
    except Exception:
        return (
            "Candidate",
            "Senior Full-Stack Software Engineer",
            skills,
            summary,
        )


def extract_cv_summary_from_pdf(pdf_bytes: bytes, profile: dict, api_key: str = "") -> str:
    cl = get_genai_client(api_key)
    prompt = (
        "Extract a clean, comprehensive plain-text CV summary from this resume PDF for a technical recruiter AI. "
        "Include full name, target roles, years of experience, core tech stack, shipped projects with measurable details, "
        f"and location ({profile.get('location', 'Remote')}). Return plain text only."
    )
    resp = cl.models.generate_content(
        model="gemini-2.5-flash",
        contents=[
            types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"),
            prompt,
        ],
    )
    return (resp.text or "").strip()


def evaluate_job(
    title: str,
    description: str,
    cv_summary: str = "",
    location: str = "",
    full_name: str = "",
    api_key: str = "",
) -> JobEvaluation | None:
    active_cv = (cv_summary or MY_CV_SUMMARY).strip()
    active_loc = (location or CONFIG.get("location", "Remote")).strip()
    active_name = (full_name or CONFIG.get("full_name", "Candidate")).strip()
    prompt = f"""
    Evaluate this remote job posting for the candidate below.
    Be strict about location eligibility: many "remote" jobs hide US-only, SSN, W2, or EU-residency requirements inside the description.
    Candidate location: {active_loc}. If the role strictly excludes the candidate's region or requires local work authorization they lack, set is_globally_eligible to false.
    If is_globally_eligible is true and match_score >= 8, sign the cover letter as {active_name}.

    CANDIDATE CV:
    {active_cv}

    JOB TITLE: {title}
    JOB DESCRIPTION:
    {description}
    """
    try:
        return _call_gemini_json(prompt, JobEvaluation, api_key=api_key)
    except Exception as e:
        print(f"  [!] Gemini error on '{title}': {e}")
        return None


def draft_custom_answers(
    job_title: str,
    questions: list[str],
    cv_summary: str = "",
    location: str = "",
    full_name: str = "",
    api_key: str = "",
) -> dict[str, str]:
    if not questions:
        return {}
    active_cv = (cv_summary or MY_CV_SUMMARY).strip()
    active_loc = (location or CONFIG.get("location", "Remote")).strip()
    active_name = (full_name or CONFIG.get("full_name", "Candidate")).strip()
    prompt = f"""
    You are helping {active_name} fill out an engineering job application for: {job_title}.
    Answer each custom question concisely (2-4 sentences) using ONLY facts from the CV below.
    Never invent experience or degrees. If asked about visa sponsorship, clarify that the candidate works remotely as an independent contractor from {active_loc} and requires no relocation or visa sponsorship.

    CV:
    {active_cv}

    QUESTIONS:
    {json.dumps(questions, indent=2)}
    """
    try:
        return _call_gemini_json(prompt, FormAnswers, api_key=api_key).answers
    except Exception:
        return {}


async def assist_application(job: dict) -> bool:
    cv_path = Path(CONFIG["cv_pdf_path"]).resolve()
    if not cv_path.exists():
        print(f"  [!] CV file not found at {cv_path}. Skipping browser auto-fill.")
        return False

    async with async_playwright() as p:
        browser = await p.chromium.launch(channel="chrome", headless=False, slow_mo=150)
        context = await browser.new_context(viewport={"width": 1280, "height": 900})
        page = await context.new_page()

        try:
            print(f"\n>>> Opening application page: {job['link']}")
            await page.goto(job["link"], wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(2000)

            apply_btn = page.get_by_role("link", name=re.compile(r"apply", re.I)).first
            if await apply_btn.count() > 0:
                href = await apply_btn.get_attribute("href")
                if href and href.startswith("http") and href != page.url:
                    await page.goto(href, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(2000)

            field_mappings = [
                (r"full\s*name|^name$|_systemfield_name", CONFIG["full_name"]),
                (r"first\s*name", CONFIG["first_name"]),
                (r"last\s*name|surname", CONFIG["last_name"]),
                (r"email", CONFIG["email"]),
                (r"phone|mobile", CONFIG["phone"]),
                (r"location|city|country", CONFIG["location"]),
                (r"linkedin", CONFIG["linkedin"]),
                (r"github", CONFIG["github"]),
                (r"portfolio|website|personal\s*url", CONFIG["portfolio"]),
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
                    if re.search(pattern, combined_meta):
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

                if re.search(r"cover\s*letter|additional\s*info", lbl_text, re.I):
                    await ta.fill(job["cover_letter"])
                    print("  [+] Filled Cover Letter")
                elif lbl_text:
                    custom_questions.append(lbl_text)
                    ta_elements.append((lbl_text, ta))

            if custom_questions:
                print(f"  [+] Drafting answers for {len(custom_questions)} custom question(s)...")
                ai_answers = draft_custom_answers(job["title"], custom_questions)
                for q_text, ta in ta_elements:
                    if q_text in ai_answers:
                        await ta.fill(ai_answers[q_text])

            file_inputs = page.locator('input[type="file"]')
            if await file_inputs.count() > 0:
                await file_inputs.last.set_input_files(str(cv_path))
                print("  [+] Uploaded CV PDF")

            print("\n" + "=" * 60)
            print("FORM PRE-FILLED! Verify dropdowns in the browser,")
            print("click SUBMIT manually, then press [Enter] here to continue...")
            print("=" * 60)
            await asyncio.to_thread(input)
            return True

        except Exception as e:
            print(f"  [!] Browser error on {job['title']}: {e}")
            return False
        finally:
            await browser.close()


async def main() -> None:
    seen_urls = load_json_set(SEEN_FILE)
    applied_urls = load_json_set(APPLIED_FILE)

    print("1. Polling Ashby, Greenhouse, Lever & RSS feeds...")
    raw_jobs = []
    raw_jobs.extend(fetch_ashby_jobs(COMPANIES.get("ashby", [])))
    raw_jobs.extend(fetch_greenhouse_jobs(COMPANIES.get("greenhouse", [])))
    raw_jobs.extend(fetch_lever_jobs(COMPANIES.get("lever", [])))
    raw_jobs.extend(fetch_rss_jobs(RSS_FEEDS))

    candidates = []
    for job in raw_jobs:
        link = job["link"]
        if not link or link in seen_urls:
            continue
        seen_urls.add(link)
        if passes_local_filter(job["title"], job["location"], job["description"]):
            candidates.append(job)

    save_json_set(SEEN_FILE, seen_urls)
    print(f"2. Found {len(candidates)} brand-new remote stack-matching roles across {len(raw_jobs)} total listings.\n")

    shortlist = []
    for idx, job in enumerate(candidates, 1):
        print(f"[{idx}/{len(candidates)}] ({job['source']}) {job['title']}")
        result = evaluate_job(job["title"], job["description"])

        if result and result.is_globally_eligible and result.match_score >= 7:
            shortlist.append({**job, **result.model_dump()})
            print(f"   -> MATCH ({result.match_score}/10) | {result.location_restriction_reason}")
        elif result:
            print(f"   -> Skipped ({result.match_score}/10 - {result.location_restriction_reason})")

        time.sleep(5)

    shortlist.sort(key=lambda x: x["match_score"], reverse=True)
    today = datetime.now().strftime("%Y-%m-%d")
    report_path = Path(f"shortlist_{today}.md")
    letters_dir = Path(f"cover_letters_{today}")

    lines = [f"# Remote Engineering Shortlist ({today})\n"]
    tg_lines = [f"Remote Job Shortlist ({today}):\n"]

    for rank, job in enumerate(shortlist, 1):
        letter_note = "N/A (Score 7/10)"
        if job["match_score"] >= 8 and job["cover_letter"].strip():
            letters_dir.mkdir(exist_ok=True)
            letter_file = letters_dir / f"{rank:02d}_{slugify(job['title'])}.txt"
            letter_file.write_text(job["cover_letter"].strip() + "\n", encoding="utf-8")
            letter_note = f"`{letter_file}`"

        lines.extend([
            f"## [{job['match_score']}/10] {job['title']}",
            f"- **Source:** {job['source']}",
            f"- **Apply Link:** {job['link']}",
            f"- **Location Policy:** {job['location_restriction_reason']}",
            f"- **Matching Skills:** {', '.join(job['matching_skills'])}",
            f"- **Cover Letter File:** {letter_note}",
            f"- **Outreach Hook:** {job['tailored_pitch']}\n",
        ])
        tg_lines.append(f"• [{job['match_score']}/10] {job['title']} ({job['source']})\n  {job['link']}")

    report_path.write_text("\n".join(lines), encoding="utf-8")
    if shortlist:
        send_telegram("\n".join(tg_lines))

    print(f"\nDone! Saved {len(shortlist)} matches to {report_path}")

    top_jobs = [j for j in shortlist if j["match_score"] >= 8 and j["link"] not in applied_urls]
    if top_jobs:
        try:
            choice = input(f"\nLaunch assisted browser auto-filler for {len(top_jobs)} top (8+/10) job(s)? [y/N]: ").strip().lower()
        except EOFError:
            choice = "n"
        if choice == "y":
            for job in top_jobs:
                completed = await assist_application(job)
                if completed:
                    applied_urls.add(job["link"])
                    save_json_set(APPLIED_FILE, applied_urls)


if __name__ == "__main__":
    asyncio.run(main())

class ExtractedCVProfile(BaseModel):
    summary: str = Field(description="Comprehensive plain-text CV summary including role, years of experience, core tech stack, shipped projects, and location.")
    skills: list[str] = Field(description="List of 10-25 lowercase technical keywords/skills from the CV (e.g. ['typescript', 'react', 'node.js', 'python', 'postgresql', 'aws']).")


def extract_cv_profile_from_pdf(pdf_bytes: bytes, profile: dict, api_key: str = "") -> tuple[str, list[str]]:
    cl = get_genai_client(api_key)
    prompt = (
        "Analyze this resume PDF for a technical job-matching agent. "
        "1) Produce a detailed plain-text CV summary (experience, stack, shipped projects, location). "
        "2) Extract 10-25 lowercase technical skill/role keywords (frameworks, languages, cloud tools, domain terms) "
        f"for candidate {profile.get('full_name', '')} located in {profile.get('location', 'Remote')}."
    )
    try:
        parsed = _call_gemini_json(prompt, ExtractedCVProfile, api_key=api_key, pdf_bytes=pdf_bytes)
        return (
            parsed.candidate_name,
            parsed.headline,
            parsed.skills,
            parsed.summary,
        )
    except Exception as exc:
        name, headline, skills, summary = _fallback_cv_profile(pdf_bytes)
        return (name, headline, skills, f"{summary} (Local fallback: {str(exc)[:100]})")
    skills = [s.strip().lower() for s in parsed.skills if s.strip()]
    return parsed.summary.strip(), skills
