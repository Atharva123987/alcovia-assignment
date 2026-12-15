# Alcovia: Zero-Touch Student Onboarding & Engagement Engine

Automates a student's journey after payment (or an admin-granted trial): a unique expiring onboarding link to the parent, reminders every 4h (8 AM-8 PM IST) with one CRO escalation, the app link on form submit, adaptive onboarding questions, and a daily study-log nudge. FastAPI + MongoDB backend with an admin panel, and an Expo (React Native) student app. Payments, SMS, WhatsApp and email are mocked; the `notifications` collection is the outbox.

## Quick start

**Prerequisites:** Python 3.11+, Docker (for MongoDB), Node.js (only for the app).

**1. MongoDB**
```
docker run -d --name alcovia-mongo -p 27017:27017 mongo:7
```
If the container already exists: `docker start alcovia-mongo`.

**2. Backend** (from the repo root)
```
cd server
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # Windows cmd: copy .env.example .env
uvicorn app.main:app --reload
```
Edit `server/.env` first: `ADMIN_PASSWORD` (default `admin` if unset) is the only value you need. `OPENROUTER_API_KEY` is optional; without it onboarding questions use their plain stored text. Leave the other values as they are for local use.

Admin panel: http://localhost:8000/admin (log in with `ADMIN_PASSWORD`). Health check: http://localhost:8000/health.

**3. Fast-forward time:** open http://localhost:8000/admin/demo (Simulate payment, +1h/+4h/+12h/+24h clock buttons, Reset, Run worker now).

**4. Tests** (from `server`, venv active): `pytest`. They use throwaway databases. Lint: `pip install -r requirements-dev.txt && ruff check . && ruff format --check .`; app: `npm run lint`.

**5. Demo data** (from `server`, with `MONGODB_URI` unset): `python -m app.demo` seeds a separate `alcovia_demo` database. Start the server on it with
```
MONGODB_URI=mongodb://localhost:27017/alcovia_demo uvicorn app.main:app           # PowerShell: $env:MONGODB_URI='mongodb://localhost:27017/alcovia_demo'; uvicorn app.main:app
```

**6. Student app** (web, from the repo root)
```
cd app
npm install
cp .env.example .env            # API URL http://localhost:8000 and the dev app secret
npx expo start --web
```
Set `CORS_ORIGINS=http://localhost:8081` in `server/.env` and restart the backend so the browser app can call the API. Log in to the app by typing a student id (a dev stand-in; the id is in the student's admin page URL, /admin/students/<id>). The web bundle builds; it has not been tested on a device.
