import { ApiError, createClient } from "../src/api/client";

const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body }) as Response;
const fail = (status: number, body: unknown) => ({ ok: false, status, json: async () => body }) as Response;

test("sends the app secret and builds urls", async () => {
  const f = jest.fn().mockResolvedValue(ok({ done: true }));
  const c = createClient("http://x:8000", "sek", f as unknown as typeof fetch);
  await c.next("abc 1", "exam_prep");
  expect(f.mock.calls[0][0]).toBe("http://x:8000/api/app/onboarding/next?student_id=abc%201&edit=exam_prep");
  expect(f.mock.calls[0][1].headers["X-App-Secret"]).toBe("sek");
});

test("answer posts a json body", async () => {
  const f = jest.fn().mockResolvedValue(ok({}));
  await createClient("http://x", "s", f as unknown as typeof fetch).answer("sid", "interests", ["coding"]);
  expect(f.mock.calls[0][0]).toBe("http://x/api/app/onboarding/answer");
  expect(JSON.parse(f.mock.calls[0][1].body)).toEqual({ student_id: "sid", question_key: "interests", value: ["coding"] });
  expect(f.mock.calls[0][1].method).toBe("POST");
});

test("first login posts the student id", async () => {
  const f = jest.fn().mockResolvedValue(ok({ first_login: true, onboarding_required: true }));
  const r = await createClient("http://x", "s", f as unknown as typeof fetch).firstLogin("sid");
  expect(r.first_login).toBe(true);
  expect(JSON.parse(f.mock.calls[0][1].body).student_id).toBe("sid");
});

test("maps http errors to ApiError with the server detail", async () => {
  const f = jest.fn().mockResolvedValue(fail(409, { detail: "does not apply" }));
  const c = createClient("http://x", "s", f as unknown as typeof fetch);
  await expect(c.next("a")).rejects.toMatchObject({ status: 409, message: "does not apply" });
  const g = jest.fn().mockResolvedValue(fail(500, "not json"));
  await expect(createClient("http://x", "s", g as unknown as typeof fetch).next("a")).rejects.toBeInstanceOf(ApiError);
});

test("network failure becomes a friendly ApiError(0)", async () => {
  const f = jest.fn().mockRejectedValue(new TypeError("Failed to fetch"));
  await expect(createClient("http://x", "s", f as unknown as typeof fetch).next("a")).rejects.toMatchObject({ status: 0 });
});
