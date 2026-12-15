import type { Progress, Question } from "../src/api/client";
import { initialDraft, lastAnswerKey, progressLabel, questionNumber, submittable, toggle } from "../src/viewModel";

const q = (type: Question["type"], extra: Partial<Question> = {}): Question => ({
  key: "k", type, text: "t", original_text: "t", phrased: false, current_answer: null,
  options: [{ value: "a", label: "A" }, { value: "b", label: "B" }], ...extra,
});

test("initial draft: empty, or the current answer when editing", () => {
  expect(initialDraft(q("single_choice"))).toBe("");
  expect(initialDraft(q("multi_choice"))).toEqual([]);
  expect(initialDraft(q("single_choice", { current_answer: "b" }))).toBe("b");
  expect(initialDraft(q("multi_choice", { current_answer: ["a", "b"] }))).toEqual(["a", "b"]);
});

test("toggle adds and removes without mutating", () => {
  const l = ["a"];
  expect(toggle(l, "b")).toEqual(["a", "b"]);
  expect(toggle(l, "a")).toEqual([]);
  expect(l).toEqual(["a"]);
});

test("submittable per type", () => {
  expect(submittable(q("single_choice"), "")).toBeNull();
  expect(submittable(q("single_choice"), "zzz")).toBeNull();
  expect(submittable(q("single_choice"), "a")).toBe("a");
  expect(submittable(q("multi_choice"), [])).toBeNull();
  expect(submittable(q("multi_choice"), ["a", "b"])).toEqual(["a", "b"]);
  expect(submittable(q("text"), "   ")).toBeNull();
  expect(submittable(q("text"), "  hi  ")).toBe("hi");
  expect(submittable(q("text"), "x".repeat(1001))).toBeNull();
});

test("progress label and last answer key", () => {
  const p: Progress = { done: false, onboarded: false, answered_count: 2, question: null, answers: [{ key: "grade", text: "g", answer: "9" }, { key: "exam_prep", text: "e", answer: "no" }] };
  expect(progressLabel(p)).toBe("2 answered");
  expect(progressLabel({ ...p, done: true })).toBe("All done: 2 answered");
  expect(lastAnswerKey(p)).toBe("exam_prep");
  expect(lastAnswerKey({ ...p, answers: [] })).toBeNull();
});

test("questionNumber keeps the position of a re-opened answered question", () => {
  const mk = (key: string | null, keys: string[]) =>
    ({ question: key ? { key } : null, answers: keys.map((k) => ({ key: k })) }) as never;
  expect(questionNumber(mk("c", ["a", "b"]))).toBe(3);
  expect(questionNumber(mk("a", ["a", "b"]))).toBe(1);
});
