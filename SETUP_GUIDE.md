# Remote Job Agent — Step-by-Step Setup Guide (Neon + Render)

Use this guide to set up your own personal AI-powered remote job pipeline in under 5 minutes—**no coding or terminal required**.

---

## Step 1: Create a Free Neon PostgreSQL Database

1. Go to **[Neon Console](https://console.neon.tech/signup)** and sign up with GitHub or Google.
2. Click **New Project**, name it `remote-job-agent`, choose a region close to you (e.g., **Frankfurt / EU Central**), and click **Create Project**.
3. On your project dashboard, click **Connect**.
4. Toggle **Connection pooling** **ON** (recommended for cloud web apps) and copy the `postgresql://...` connection string.
   - Example format: `postgresql://neondb_owner:password@ep-xyz-pooler.eu-central-1.aws.neon.tech/neondb?sslmode=require`

---

## Step 2: Get a Free Gemini API Key

1. Go to **[Google AI Studio](https://aistudio.google.com/apikey)** and sign in with your Google account.
2. Click **Create API key**, select a project, and copy the generated key (`AIzaSy...`).

---

## Step 3: Launch the App (2 Ways)

### Option A — Instant Start (Use the Shared App Link)
1. Open the shared app link in Safari or Chrome (e.g., `https://remote-job-agent-d549.onrender.com`).
2. On the **First-Time Setup** screen:
   - Paste your **Neon PostgreSQL Connection URL** from Step 1.
   - Paste your **Gemini API Key** from Step 2.
   - Enter your **Full Name**, **Email**, **Location**, **LinkedIn**, and **GitHub** links.
   - Upload your **CV PDF** (Gemini automatically extracts your skills and experience).
3. Tap **Save & Start Using Job Agent**, then tap **Scan Now** to fetch and score remote jobs tailored to your CV.
4. *(iPhone PWA)* In Safari, tap **Share** → **Add to Home Screen** to install it like a native app.

### Option B — Deploy Your Own Private Instance on Render (Free)
1. Fork or clone **[github.com/kassOmega/remote-job-agent](https://github.com/kassOmega/remote-job-agent)** to your GitHub account.
2. Go to **[Render Dashboard](https://dashboard.render.com)** and sign in with GitHub.
3. Click **New +** → **Web Service**, select your `remote-job-agent` repository, and click **Connect**.
4. Choose **Docker** as the Runtime, select **Frankfurt (EU Central)** (matching Neon), pick the **Free ($0/month)** tier, and click **Deploy Web Service** (you can leave Environment Variables blank—everything is configured in the browser!).
5. Once Render shows **Live**, open your `https://your-service.onrender.com` link and complete the browser Setup Wizard from Option A.
