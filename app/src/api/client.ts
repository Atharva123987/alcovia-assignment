// Tiny typed API client for the student app. `fetch` and config are injectable so it is unit-testable.
export type Option = { value: string; label: string };
export type Question = {
  key: string;
  type: "single_choice" | "multi_choice" | "text";
  text: string;
  original_text: string;
  phrased: boolean;
  options: Option[];
  current_answer: string | string[] | null;
};
export type Progress = {
  done: boolean;
  onboarded: boolean;
  answered_count: number;
  question: Question | null;
  answers: { key: string; text: string; answer: string | string[] }[];
};

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

type Fetch = typeof fetch;

export function createClient(baseUrl: string, secret: string, fetchImpl: Fetch = fetch) {
  async function call<T>(path: string, init?: RequestInit): Promise<T> {
    let res: Response;
    try {
      res = await fetchImpl(`${baseUrl}${path}`, {
        ...init,
        headers: { "Content-Type": "application/json", "X-App-Secret": secret },
      });
    } catch {
      throw new ApiError(0, "Cannot reach the server. Check your connection and try again.");
    }
    if (!res.ok) {
      let detail = `Request failed (${res.status})`;
      try {
        const body = await res.json();
        if (typeof body.detail === "string") detail = body.detail;
      } catch {}
      throw new ApiError(res.status, detail);
    }
    return (await res.json()) as T;
  }
  const q = (s: string) => encodeURIComponent(s);
  return {
    firstLogin: (studentId: string) =>
      call<{ first_login: boolean; onboarding_required: boolean }>("/api/app/first-login", {
        method: "POST",
        body: JSON.stringify({ student_id: studentId, device: "expo-app" }),
      }),
    next: (studentId: string, edit?: string) =>
      call<Progress>(`/api/app/onboarding/next?student_id=${q(studentId)}${edit ? `&edit=${q(edit)}` : ""}`),
    answer: (studentId: string, questionKey: string, value: string | string[]) =>
      call<Progress>("/api/app/onboarding/answer", {
        method: "POST",
        body: JSON.stringify({ student_id: studentId, question_key: questionKey, value }),
      }),
  };
}
