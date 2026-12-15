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

## Assumptions
- Enrollment identity is the trigger event id (payment or trial id): same phone, new payment = new enrollment.
- 6 reminders every 4h, then ONE CRO escalation: long enough for a busy parent, short enough to call while the lead is warm.
- Install is inferred from the first authenticated app login.
- Reminders only 8 AM-8 PM IST; the first link and APK messages go out immediately.
- The LLM only rewords the question the rules chose; plain text if it fails.
- Stage 6: only the daily study-log nudge; class/mentor-session nudges are not built.
- Providers are mocked; no rate limiting.
