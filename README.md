# Alcovia: Zero-Touch Student Onboarding & Engagement Engine

FastAPI + MongoDB backend with a server-rendered admin panel, and an Expo React Native student app. It automates onboarding after payment or a granted trial: parent link, reminders, APK link, adaptive questions, daily study nudge. SMS, WhatsApp and email are mocked into an outbox.

## Run locally
Needs Python 3.11+, Docker, Node (app only).
```
docker run -d --name alcovia-mongo -p 27017:27017 mongo:7     # later: docker start alcovia-mongo
cd server
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env          # macOS/Linux: cp
uvicorn app.main:app --reload
```
Admin: http://localhost:8000/admin (password = `ADMIN_PASSWORD` in `server/.env`, default `admin`). `OPENROUTER_API_KEY` is optional. Fast-forward time at `/admin/demo`. Tests: `pytest`. Demo data: `python -m app.demo` (with `MONGODB_URI` unset), then start the server with `MONGODB_URI=mongodb://localhost:27017/alcovia_demo` (PowerShell: `$env:MONGODB_URI=...`).

App: `cd app; npm install; copy .env.example .env; npx expo start --web`, and set `CORS_ORIGINS=http://localhost:8081` in `server/.env`.

## How the flow works
1. **Payment or trial.** A payment (or an admin-granted trial) creates an enrollment and a parent onboarding link, sent immediately by SMS/WhatsApp/email (mocked into the outbox).
2. **Parent onboarding.** The parent opens the link and fills the form. If they don't, reminders go out every 4h, only between 8 AM and 8 PM IST (quiet hours 8 PM-8 AM). After 6 reminders the system raises ONE CRO escalation so a human can call.
3. **APK link.** Once the form is done, the APK link goes out, with install reminders until the student installs.
4. **First login.** The first authenticated login in the student app marks the app as installed.
5. **Adaptive onboarding questions.** Rules pick the next question from earlier answers; an LLM only rewords it (plain text if the LLM fails).
6. **Daily study-log nudge.** After onboarding, the student gets a daily nudge to log their study.

Admin panel pages: students (detail view with timeline and student id), outbox (all mocked messages), CRO escalations, and `/admin/demo`.

**Demo tools** (`/admin/demo`): fast-forward the clock to trigger reminders, quiet hours, escalation and nudges without waiting, and simulate a payment to start a new enrollment.

## Demo logins
| What | URL | Credentials |
|---|---|---|
| Admin (live) | https://alcovia-api.onrender.com/admin/login | password `7nJe8tZIJzmRTA95yopZD2Iy` |
| Student app (live) | https://alcovia-assignment-app.vercel.app | paste a student id from the admin student page, e.g. test student `6b2147838a2696a8b5487324` |
| Admin (local) | http://localhost:8000/admin/login | password `admin` (or `ADMIN_PASSWORD` in `server/.env`) |

The live API runs on Render's free tier and cold-starts in about 50s after idling. Open https://alcovia-api.onrender.com/health first and wait for it to respond before the demo.

## Assumptions
- Enrollment identity is the trigger event id (payment or trial id): same phone, new payment = new enrollment.
- 6 reminders every 4h, then ONE CRO escalation: long enough for a busy parent, short enough to call while the lead is warm.
- Install is inferred from the first authenticated app login.
- Reminders only 8 AM-8 PM IST; the first link and APK messages go out immediately.
- The LLM only rewords the question the rules chose; plain text if it fails.
- Stage 6: only the daily study-log nudge; class/mentor-session nudges are not built.
- Providers are mocked; no rate limiting.
