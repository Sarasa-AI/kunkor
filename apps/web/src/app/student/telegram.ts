"use client";

/**
 * Read the Telegram Mini App credential from the host page.
 *
 * Returns null when the page is opened outside Telegram. There is deliberately
 * no fallback credential: a browser-only visitor cannot obtain a valid TMA
 * signature, so the UI shows a notice instead of pretending to be signed in.
 */
export function readInitData(): string | null {
  if (typeof window === "undefined") return null;
  const telegram = (window as unknown as { Telegram?: { WebApp?: { initData?: string } } }).Telegram;
  const value = telegram?.WebApp?.initData;
  return typeof value === "string" && value.length > 0 ? value : null;
}

/** Idempotency key for a mutating request; unique per user action. */
export function newIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}

export type StudentApiResult<T> = { ok: true; data: T } | { ok: false; status: number; message: string };

/** Call the thin student proxy. The TMA header never leaves this request. */
export async function studentApi<T>(
  path: string,
  init: { method?: "GET" | "POST" | "PATCH"; body?: unknown; idempotencyKey?: string; tma: string },
): Promise<StudentApiResult<T>> {
  const method = init.method ?? "GET";
  const headers: Record<string, string> = {
    Authorization: `TMA ${init.tma}`,
    "Content-Type": "application/json",
  };
  if (method === "POST" && init.idempotencyKey) headers["Idempotency-Key"] = init.idempotencyKey;
  let response: Response;
  try {
    response = await fetch(`/api/student/${path}`, {
      method,
      headers,
      body: init.body === undefined ? undefined : JSON.stringify(init.body),
      cache: "no-store",
      credentials: "omit",
    });
  } catch {
    return { ok: false, status: 0, message: "ارتباط با سرور برقرار نشد." };
  }
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  if (!response.ok) {
    const detail =
      typeof payload === "object" && payload !== null && "detail" in payload
        ? (payload as { detail?: unknown }).detail
        : null;
    return {
      ok: false,
      status: response.status,
      message: typeof detail === "string" ? detail : "درخواست شما پذیرفته نشد.",
    };
  }
  return { ok: true, data: payload as T };
}
