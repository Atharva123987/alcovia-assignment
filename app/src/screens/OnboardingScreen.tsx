import { useCallback, useEffect, useState } from "react";
import { ActivityIndicator, Button, Pressable, ScrollView, StyleSheet, Text, TextInput, View } from "react-native";
import { ApiError, Progress } from "../api/client";
import { Draft, initialDraft, lastAnswerKey, progressLabel, submittable, toggle } from "../viewModel";

type Api = {
  next: (edit?: string) => Promise<Progress>;
  answer: (key: string, value: string | string[]) => Promise<Progress>;
};

// One question at a time. The server (rule engine) decides which; "Back" re-opens the last answer for editing, and
// the refetch afterwards shows the contradiction guard: dependants of a changed answer disappear/reappear.
export default function OnboardingScreen({ api }: { api: Api }) {
  const [p, setP] = useState<Progress | null>(null);
  const [draft, setDraft] = useState<Draft>("");
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const show = useCallback((next: Progress) => {
    setP(next);
    setDraft(next.question ? initialDraft(next.question) : "");
  }, []);

  const run = useCallback(async (fn: () => Promise<Progress>) => {
    setBusy(true);
    setError(null);
    try {
      show(await fn());
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Something went wrong.");
    } finally {
      setBusy(false);
    }
  }, [show]);

  useEffect(() => { run(() => api.next()); }, [api, run]);

  const q = p?.question ?? null;
  const value = q ? submittable(q, draft) : null;
  const back = p ? lastAnswerKey(p) : null;

  if (!p) {
    return (
      <View style={s.box}>
        {busy ? <ActivityIndicator /> : null}
        {error ? <><Text style={s.err}>{error}</Text><Button title="Retry" onPress={() => run(() => api.next())} /></> : null}
      </View>
    );
  }

  return (
    <ScrollView contentContainerStyle={s.box}>
      <Text style={s.progress}>{progressLabel(p)}</Text>
      {p.done || !q ? (
        <>
          <Text style={s.h1}>You&apos;re all set!</Text>
          <Text>Thanks, we&apos;ll use your answers to tailor your plan.</Text>
        </>
      ) : (
        <>
          <Text style={s.h1}>{q.text}</Text>
          {q.type === "text" ? (
            <TextInput style={s.input} multiline maxLength={1000} value={typeof draft === "string" ? draft : ""} onChangeText={setDraft} />
          ) : (
            q.options.map((o) => {
              const on = q.type === "multi_choice" ? (draft as string[]).includes(o.value) : draft === o.value;
              return (
                <Pressable key={o.value} accessibilityRole={q.type === "multi_choice" ? "checkbox" : "radio"} accessibilityState={{ checked: on }}
                  style={[s.opt, on && s.optOn]} onPress={() => setDraft(q.type === "multi_choice" ? toggle(draft as string[], o.value) : o.value)}>
                  <Text>{q.type === "multi_choice" ? (on ? "[x] " : "[ ] ") : on ? "(o) " : "( ) "}{o.label}</Text>
                </Pressable>
              );
            })
          )}
          <Button title={busy ? "Saving..." : "Next"} disabled={busy || value === null} onPress={() => run(() => api.answer(q.key, value as string | string[]))} />
        </>
      )}
      {error ? <Text style={s.err}>{error}</Text> : null}
      {busy && p ? <ActivityIndicator /> : null}
      {back ? <Button title="Back: change my last answer" disabled={busy} onPress={() => run(() => api.next(back))} /> : null}
      {error ? <Button title="Retry" onPress={() => run(() => api.next())} /> : null}
    </ScrollView>
  );
}

const s = StyleSheet.create({
  box: { padding: 24, gap: 12 },
  h1: { fontSize: 22, fontWeight: "700" },
  progress: { color: "#555" },
  opt: { borderWidth: 1, borderColor: "#bbb", borderRadius: 8, padding: 12 },
  optOn: { borderColor: "#2d6cdf", backgroundColor: "#eaf1ff" },
  input: { borderWidth: 1, borderColor: "#bbb", borderRadius: 8, padding: 10, minHeight: 80 },
  err: { color: "#b00020" },
});
