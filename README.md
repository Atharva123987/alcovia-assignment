# Alcovia: zero-touch student onboarding engine

FastAPI + MongoDB backend with a DB-backed job queue and server-rendered admin, plus an Expo student app. Payments, SMS, WhatsApp and email are mocked; the `notifications` collection is the outbox.

## Run
Needs Python 3.11+, Docker (Mongo), Node (app only).
```
docker run -d --name alcovia-mongo -p 27017:27017 mongo:7      # later: docker start alcovia-mongo
cd server && python -m venv .venv && .venv/Scripts/pip install -r requirements.txt   # Linux/macOS: .venv/bin/pip
cp .env.example .env          # set ADMIN_PASSWORD; OPENROUTER_API_KEY optional
.venv/Scripts/uvicorn app.main:app      # admin: http://localhost:8000/admin/login
.venv/Scripts/python -m pytest          # tests use throwaway DBs
.venv/Scripts/python -m app.demo        # seeds DB alcovia_demo, prints the start command for it
cd ../app && npm install && cp .env.example .env && npx expo start --web   # web bundle builds; not device-tested
```
**Fast-forward time:** Admin > Demo tools (+1h/+4h/+12h/+24h, Reset, Run worker now), or `POST /admin/clock/advance {"hours":4}` with header `X-Admin-Password`.

## Assumptions
- First onboarding link and APK link go out immediately; quiet hours (20:00-08:00 IST, pushed to 08:00, never skipped) apply to reminders only.
- Reminders every 4h; after 6, ONE CRO escalation (about 2 days: long enough for a busy parent, short enough to call while the lead is warm). All configurable in admin.
- Install is inferred from the first authenticated app login (`POST /api/app/first-login`).
- Mock magic values: phone ending `0000` invalid, `9999` transient failure, email `@bounce.test` bounces.
- Same parent phone + new payment id = new enrollment. Link valid 72h. Phones are not normalised across sources.
- Dev-only defaults: webhook/app secrets, no login rate limiting, app login is a student-id stand-in.
- LLM (gpt-4o-mini via OpenRouter) only rewords the already-chosen question; branching is rule-based; plain text if no key.
- Stage 6 = daily study-log nudge (student, parent, CRO) only; class/mentor tracking left out.
