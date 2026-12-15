// Read from EXPO_PUBLIC_* env (see .env.example). A secret bundled in a client app is NOT secret: dev only.
export const API_BASE_URL = (process.env.EXPO_PUBLIC_API_BASE_URL ?? "http://localhost:8000").replace(/\/$/, "");
export const APP_SECRET = process.env.EXPO_PUBLIC_APP_SECRET ?? "dev_app_secret";
