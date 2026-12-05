"""Simple thread-safe per-IP sliding-window rate limiter for public/recruiter demos."""

from collections import deque
import math
import os
import threading
import time
from typing import Deque

from fastapi import HTTPException, Request, Response, status


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return max(minimum, int(raw.strip()))
    except ValueError:
        return default


def get_client_ip(request: Request) -> str:
    """Resolve visitor IP across Vercel Next.js BFF proxy and Render load balancer."""
    forwarded_client = (request.headers.get("x-forwarded-client-ip") or "").strip()
    if forwarded_client:
        return forwarded_client.split(",")[0].strip()

    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        return xff.split(",")[0].strip()

    real_ip = (request.headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip

    if request.client and request.client.host:
        return request.client.host

    return "unknown"


class SlidingWindowRateLimiter:
    """In-memory per-key sliding-window rate limiter."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, Deque[float]] = {}

    def check_and_record(
        self,
        key: str,
        limit: int,
        window_seconds: int,
    ) -> tuple[bool, int, int]:
        """Return (allowed, remaining, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            if len(self._hits) > 2000:
                stale_keys = [
                    k for k, q in self._hits.items() if not q or q[-1] <= cutoff
                ]
                for k in stale_keys:
                    self._hits.pop(k, None)

            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
                return False, 0, retry_after

            bucket.append(now)
            remaining = max(0, limit - len(bucket))
            reset_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
            return True, remaining, reset_after


_limiter = SlidingWindowRateLimiter()


def is_demo_rate_limit_enabled() -> bool:
    return _env_bool("DEMO_RATE_LIMIT_ENABLED", True)


def get_demo_max_files_per_batch() -> int:
    return _env_int("DEMO_MAX_FILES_PER_BATCH", 5, minimum=1)


def _enforce_limit(
    request: Request,
    response: Response,
    scope: str,
    limit: int,
    window_seconds: int,
    action_label: str,
) -> None:
    if not is_demo_rate_limit_enabled():
        return

    client_ip = get_client_ip(request)
    allowed, remaining, retry_or_reset = _limiter.check_and_record(
        key=f"{scope}:{client_ip}",
        limit=limit,
        window_seconds=window_seconds,
    )
    reset_epoch = int(time.time()) + retry_or_reset

    if not allowed:
        wait_minutes = max(1, math.ceil(retry_or_reset / 60))
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Demo rate limit reached (max {limit} {action_label} per hour per IP). "
                f"Please try again in about {wait_minutes} minute(s)."
            ),
            headers={
                "Retry-After": str(retry_or_reset),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(reset_epoch),
            },
        )

    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(remaining)
    response.headers["X-RateLimit-Reset"] = str(reset_epoch)


def enforce_analysis_rate_limit(request: Request, response: Response) -> None:
    """Limit primary CV batch AI analyses (default: 5 per hour per IP)."""
    limit = _env_int("DEMO_ANALYSES_PER_HOUR", 5, minimum=1)
    window = _env_int("DEMO_RATE_LIMIT_WINDOW_SECONDS", 3600, minimum=60)
    _enforce_limit(
        request=request,
        response=response,
        scope="analyze",
        limit=limit,
        window_seconds=window,
        action_label="CV analyses",
    )


def enforce_secondary_ai_rate_limit(request: Request, response: Response) -> None:
    """Protect detailed report & interview quiz Gemini endpoints from quota abuse."""
    limit = _env_int("DEMO_SECONDARY_AI_PER_HOUR", 15, minimum=1)
    window = _env_int("DEMO_RATE_LIMIT_WINDOW_SECONDS", 3600, minimum=60)
    _enforce_limit(
        request=request,
        response=response,
        scope="secondary_ai",
        limit=limit,
        window_seconds=window,
        action_label="detailed AI reports/quizzes",
    )
