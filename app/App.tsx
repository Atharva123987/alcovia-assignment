import { useMemo, useState } from "react";
import { SafeAreaView } from "react-native";
import { createClient } from "./src/api/client";
import { API_BASE_URL, APP_SECRET } from "./src/config";
import LoginScreen from "./src/screens/LoginScreen";
import OnboardingScreen from "./src/screens/OnboardingScreen";

// Two screens, no navigation library: Login (dev stand-in) -> Onboarding.
export default function App() {
  const client = useMemo(() => createClient(API_BASE_URL, APP_SECRET), []);
  const [studentId, setStudentId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const api = useMemo(
    () => studentId && {
      next: (edit?: string) => client.next(studentId, edit),
      answer: (key: string, value: string | string[]) => client.answer(studentId, key, value),
    },
    [client, studentId],
  );

  async function login(id: string) {
    setBusy(true);
    setError(null);
    try {
      await client.firstLogin(id);           // records first_app_login_at (idempotent: later logins keep the first time)
      setStudentId(id);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Login failed");
    } finally {
      setBusy(false);
    }
  }

  return <SafeAreaView style={{ flex: 1 }}>{api ? <OnboardingScreen api={api} /> : <LoginScreen onLogin={login} busy={busy} error={error} />}</SafeAreaView>;
}
