// Pure helpers behind the Onboarding screen (no React): easy to unit-test.
import type { Progress, Question } from "./api/client";

export type Draft = string | string[];

export function initialDraft(q: Question): Draft {
  if (q.current_answer != null) return q.current_answer;
  return q.type === "multi_choice" ? [] : "";
}

export function toggle(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

/** The value to send, or null while the draft is not submittable. */
export function submittable(q: Question, draft: Draft): string | string[] | null {
  if (q.type === "multi_choice") return Array.isArray(draft) && draft.length > 0 ? draft : null;
  if (typeof draft !== "string") return null;
  if (q.type === "text") {
    const t = draft.trim();
    return t.length >= 1 && t.length <= 1000 ? t : null;
  }
  return q.options.some((o) => o.value === draft) ? draft : null;
}

export function progressLabel(p: Progress): string {
  if (p.done) return `All done: ${p.answered_count} answered`;
  return `${p.answered_count} answered`;
}

/** The key of the last effective answer: what the "Back" button lets the student change. */
export function lastAnswerKey(p: Progress): string | null {
  return p.answers.length ? p.answers[p.answers.length - 1].key : null;
}

/** 1-based number shown in the header: an already-answered question (re-opened with Back) keeps its own position. */
export function questionNumber(p: Progress): number {
  const key = p.question?.key;
  const i = key ? p.answers.findIndex((a) => a.key === key) : -1;
  return i >= 0 ? i + 1 : p.answers.length + 1;
}
