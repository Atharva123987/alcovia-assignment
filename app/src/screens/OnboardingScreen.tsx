import { useCallback, useEffect, useState } from "react";
import { ActivityIndicator, StyleSheet, Text, TextInput, View } from "react-native";
import { ApiError, Progress } from "../api/client";
import { ErrorBanner, OptionCard, PrimaryButton, ProgressBar, TextButton } from "../ui/components";
import Screen from "../ui/Screen";
import { colors, radius, space } from "../ui/theme";
import { Draft, initialDraft, lastAnswerKey, progressLabel, questionNumber, submittable, toggle } from "../viewModel";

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
  const [focus, setFocus] = useState(false);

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
      <Screen>
        <View style={s.center}>
          {busy ? <ActivityIndicator size="large" color={colors.primary} /> : null}
          {error ? <ErrorBanner message={error} onRetry={() => run(() => api.next())} /> : null}
        </View>
      </Screen>
    );
  }

  const finished = p.done || !q;
  const footer = finished ? null : (
    <>
      {error ? <ErrorBanner message={error} onRetry={() => run(() => api.next())} /> : null}
      <PrimaryButton title={busy ? "Saving..." : "Next"} busy={busy} disabled={value === null} onPress={() => run(() => api.answer(q.key, value as string | string[]))} />
      {back ? <TextButton title="Back: change my last answer" disabled={busy} onPress={() => run(() => api.next(back))} /> : null}
    </>
  );

  return (
    <Screen footer={footer}>
      {finished ? (
        <View style={s.done}>
          <View style={s.check}><Text style={s.checkMark}>✓</Text></View>
          <Text style={s.h1}>You&apos;re all set!</Text>
          <Text style={s.sub}>Thanks, we&apos;ll use your answers to tailor your plan.</Text>
          <Text style={s.pill}>{progressLabel(p)}</Text>
          {error ? <ErrorBanner message={error} onRetry={() => run(() => api.next())} /> : null}
          {back ? <TextButton title="Back: change my last answer" disabled={busy} onPress={() => run(() => api.next(back))} /> : null}
        </View>
      ) : (
        <>
          <View style={s.top}>
            <Text style={s.step}>Question {questionNumber(p)}</Text>
            {/* The tree length is rule-driven and unknown up front, so the bar fills with diminishing steps, never claims a total. */}
            <ProgressBar fraction={(questionNumber(p) - 1) / (questionNumber(p) + 2)} />
          </View>
          <Text style={s.h1}>{q.text}</Text>
          {q.type === "multi_choice" ? <Text style={s.sub}>Select all that apply</Text> : null}
          {q.type === "text" ? (
            <TextInput style={[s.input, focus && s.inputFocus]} multiline maxLength={1000} placeholder="Type your answer" placeholderTextColor={colors.muted}
              onFocus={() => setFocus(true)} onBlur={() => setFocus(false)} value={typeof draft === "string" ? draft : ""} onChangeText={setDraft} />
          ) : (
            <View style={s.opts}>
              {q.options.map((o) => {
                const multi = q.type === "multi_choice";
                const on = multi ? (draft as string[]).includes(o.value) : draft === o.value;
                return <OptionCard key={o.value} label={o.label} selected={on} multi={multi} onPress={() => setDraft(multi ? toggle(draft as string[], o.value) : o.value)} />;
              })}
            </View>
          )}
        </>
      )}
    </Screen>
  );
}

const s = StyleSheet.create({
  center: { flex: 1, justifyContent: "center", gap: space.md },
  top: { gap: space.sm, marginBottom: space.sm },
  step: { color: colors.primary, fontSize: 13, fontWeight: "800", textTransform: "uppercase", letterSpacing: 1 },
  h1: { fontSize: 26, lineHeight: 33, fontWeight: "800", color: colors.text },
  sub: { color: colors.muted, fontSize: 15 },
  opts: { gap: space.sm, marginTop: space.sm },
  input: { borderWidth: 2, borderColor: colors.border, borderRadius: radius.md, padding: space.md, minHeight: 120, fontSize: 16, color: colors.text, backgroundColor: colors.surface, textAlignVertical: "top" },
  inputFocus: { borderColor: colors.primary },
  done: { flex: 1, alignItems: "center", justifyContent: "center", gap: space.md, paddingVertical: space.xl },
  check: { width: 96, height: 96, borderRadius: 48, backgroundColor: colors.success, alignItems: "center", justifyContent: "center" },
  checkMark: { color: "#fff", fontSize: 52, fontWeight: "800" },
  pill: { color: colors.primary, backgroundColor: colors.primarySoft, paddingVertical: 6, paddingHorizontal: space.md, borderRadius: radius.pill, fontWeight: "700", overflow: "hidden" },
});
