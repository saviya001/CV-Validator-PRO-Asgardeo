import { NextRequest, NextResponse } from "next/server";
import { asgardeo } from "@asgardeo/nextjs/server";

// Browser calls only /api/cv/*; the user access token stays on this server.
// DO NOT use a user-supplied arbitrary URL as the upstream.
const allowedOperations = new Set([
  "analyze-multiple",
  "get-quiz",
  "generate-report",
]);

type Context = { params: Promise<{ operation: string }> };

export async function POST(request: NextRequest, context: Context) {
  const { operation } = await context.params;
  if (!allowedOperations.has(operation)) {
    return NextResponse.json({ detail: "Not found" }, { status: 404 });
  }

  let accessToken: string;
  try {
    const client = await asgardeo();
    const sessionId = await client.getSessionId();
    if (!sessionId) {
      return NextResponse.json({ detail: "Sign in required" }, { status: 401 });
    }
    const token = await client.getAccessToken(sessionId);
    if (!token) {
      return NextResponse.json({ detail: "Access token unavailable" }, { status: 401 });
    }
    accessToken = token;
  } catch {
    return NextResponse.json({ detail: "Sign in required" }, { status: 401 });
  }

  const rawUpstream =
    process.env.FASTAPI_INTERNAL_URL ||
    process.env.NEXT_PUBLIC_API_URL ||
    (process.env.NODE_ENV !== "production" ? "http://127.0.0.1:8000" : "");
  const upstream = rawUpstream.trim().replace(/\/$/, "");

  if (!upstream) {
    return NextResponse.json(
      { detail: "Backend API URL is not configured." },
      { status: 503 },
    );
  }

  const clientIp =
    request.headers.get("x-forwarded-for")?.split(",")[0]?.trim() ||
    request.headers.get("x-real-ip")?.trim() ||
    "";

  try {
    // Use FormData so the browser never needs the Bearer token.
    const form = await request.formData();
    const upstreamHeaders: Record<string, string> = {
      Authorization: `Bearer ${accessToken}`,
    };
    if (clientIp) {
      upstreamHeaders["X-Forwarded-Client-IP"] = clientIp;
      upstreamHeaders["X-Forwarded-For"] = clientIp;
    }

    const response = await fetch(`${upstream}/${operation}`, {
      method: "POST",
      headers: upstreamHeaders,
      body: form,
      cache: "no-store",
      redirect: "manual",
    });

    const responseHeaders: Record<string, string> = {
      "Cache-Control": "no-store",
    };
    for (const headerName of [
      "Retry-After",
      "X-RateLimit-Limit",
      "X-RateLimit-Remaining",
      "X-RateLimit-Reset",
    ]) {
      const val = response.headers.get(headerName);
      if (val) {
        responseHeaders[headerName] = val;
      }
    }

    const contentType = response.headers.get("content-type") ?? "";
    if (!contentType.includes("application/json")) {
      return NextResponse.json(
        { detail: response.ok ? "Unexpected API response" : "Backend request failed" },
        { status: response.ok ? 502 : response.status, headers: responseHeaders },
      );
    }
    const data: unknown = await response.json();
    return NextResponse.json(data, {
      status: response.status,
      headers: responseHeaders,
    });
  } catch {
    // Never log or return access tokens or the uploaded CV contents.
    return NextResponse.json(
      { detail: "CV API is unreachable. Check your FastAPI server." },
      { status: 502 },
    );
  }
}
