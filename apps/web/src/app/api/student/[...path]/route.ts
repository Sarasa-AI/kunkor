import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

type RouteContext = { params: Promise<{ path: string[] }> };

// The complete student surface. Anything not matched here is a 404 before the
// backend is contacted, so this proxy cannot become a general tunnel.
const ALLOWED: Record<string, readonly RegExp[]> = {
  GET: [/^identity\/me$/, /^identity\/context$/, /^consultation\/me$/, /^consultation\/active-plan$/, /^consultation\/history$/],
  PATCH: [/^identity\/me$/],
  POST: [/^consultation\/intake$/, /^consultation\/progress$/],
};

function permitted(method: string, relative: string): boolean {
  return (ALLOWED[method] ?? []).some((pattern) => pattern.test(relative));
}

function json(data: unknown, status = 200) {
  return NextResponse.json(data, { status, headers: { "Cache-Control": "no-store" } });
}

// Student auth is Telegram Mini App only: `Authorization: TMA <initData>`.
// The header is validated for shape here and forwarded untouched; signature
// verification stays in the API (single source of truth for auth).
function tmaHeader(request: Request): string | null {
  const raw = request.headers.get("authorization");
  if (!raw || raw.length > 8192) return null;
  const [scheme, ...rest] = raw.trim().split(/\s+/);
  if (scheme.toLowerCase() !== "tma") return null;
  const value = rest.join(" ");
  if (!value) return null;
  // initData is a URL-encoded query string containing at least `hash=` and
  // `auth_date=`. Reject anything that clearly is not that shape.
  if (!/(^|&)hash=/.test(value) || !/(^|&)auth_date=/.test(value)) return null;
  return raw;
}

async function proxy(request: Request, context: RouteContext) {
  const tma = tmaHeader(request);
  if (!tma) return json({ detail: "برای استفاده از این بخش، از طریق ربات تلگرام وارد شوید." }, 401);

  const { path } = await context.params;
  const relative = path.join("/");
  if (!permitted(request.method, relative)) return json({ detail: "نشانی مورد نظر یافت نشد." }, 404);

  if (request.method !== "GET" && request.headers.get("origin") !== new URL(request.url).origin) {
    return json({ detail: "درخواست باید از همین برنامه ارسال شود." }, 403);
  }

  // Never forward the admin credential; a student request has no business with it.
  const headers: Record<string, string> = {
    Authorization: tma,
    "Content-Type": "application/json",
  };
  const idempotency = request.headers.get("idempotency-key");
  if (request.method === "POST") {
    if (idempotency) {
      if (idempotency.length > 128) return json({ detail: "کلید درخواست نامعتبر است." }, 400);
      headers["Idempotency-Key"] = idempotency;
    }
  }

  const backendUrl = (process.env.INTERNAL_API_URL || "http://127.0.0.1:8008").replace(/\/+$/, "");
  try {
    let body: string | undefined;
    if (request.method !== "GET") {
      body = await request.text();
      if (body.length > 65536) return json({ detail: "حجم درخواست بیش از حد مجاز است." }, 413);
      try {
        JSON.parse(body);
      } catch {
        return json({ detail: "بدنه درخواست باید JSON باشد." }, 400);
      }
    }
    const response = await fetch(`${backendUrl}/api/v1/${relative}`, {
      method: request.method,
      headers,
      body,
      cache: "no-store",
      redirect: "error",
      signal: AbortSignal.timeout(10000),
    });
    if (response.status >= 500) return json({ detail: "سرویس در حال حاضر در دسترس نیست." }, 502);
    const data: unknown = await response.json();
    if (!response.ok) {
      const detail =
        typeof data === "object" && data !== null && "detail" in data ? (data as { detail: unknown }).detail : null;
      // Validation payloads can echo submitted values; only a plain string is
      // safe to reflect, and only after stripping anything that looks like a token.
      const safe = typeof detail === "string" && !/hash=|auth_date=|TMA\s/i.test(detail) ? detail : null;
      return json({ detail: safe ?? "درخواست شما پذیرفته نشد. لطفاً دوباره تلاش کنید." }, response.status);
    }
    return json(data, response.status);
  } catch {
    return json({ detail: "سرویس در حال حاضر در دسترس نیست." }, 502);
  }
}

export const GET = proxy;
export const POST = proxy;
export const PATCH = proxy;
