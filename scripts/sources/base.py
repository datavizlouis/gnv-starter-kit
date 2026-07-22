"""Shared plumbing for all source fetchers: HTTP session, rate limiting,
retry/backoff, and resumable fetch-state cursors."""

from __future__ import annotations

import random
import sqlite3
import time
from datetime import datetime, timezone

import requests

USER_AGENT = "gnv-masterlist-pipeline/0.1 (personal research project; contact via GitHub)"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RateLimiter:
    """Simple token-bucket limiter: blocks in `acquire()` to cap requests/sec."""

    def __init__(self, requests_per_second: float):
        self.min_interval = 1.0 / requests_per_second if requests_per_second > 0 else 0.0
        self._last_call = 0.0

    def acquire(self) -> None:
        if self.min_interval <= 0:
            return
        elapsed = time.monotonic() - self._last_call
        wait = self.min_interval - elapsed
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()


def get_session(extra_headers: dict | None = None) -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    if extra_headers:
        session.headers.update(extra_headers)
    return session


class RetryableHTTPError(RuntimeError):
    pass


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    rate_limiter: RateLimiter | None = None,
    max_retries: int = 5,
    retry_statuses: tuple[int, ...] = (429, 500, 502, 503, 504),
    timeout: int = 30,
    **kwargs,
) -> requests.Response:
    """requests call with rate limiting + exponential backoff with jitter.

    Retries on connection errors and the given HTTP status codes (default:
    429 + 5xx). Honors a Retry-After header on 429s when present.
    """
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        if rate_limiter:
            rate_limiter.acquire()
        try:
            resp = session.request(method, url, timeout=timeout, **kwargs)
        except (requests.ConnectionError, requests.Timeout) as e:
            last_exc = e
            _sleep_backoff(attempt)
            continue

        if resp.status_code in retry_statuses:
            last_exc = RetryableHTTPError(f"{resp.status_code} from {url}: {resp.text[:200]}")
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    time.sleep(float(retry_after))
                except ValueError:
                    _sleep_backoff(attempt)
            else:
                _sleep_backoff(attempt)
            continue

        return resp

    assert last_exc is not None
    raise last_exc


def _sleep_backoff(attempt: int, base: float = 1.0, cap: float = 60.0) -> None:
    delay = min(cap, base * (2**attempt))
    time.sleep(delay * (0.5 + random.random()))


# ---------------------------------------------------------------------------
# Resumable fetch-state cursors (fetch_state table)
# ---------------------------------------------------------------------------


def get_cursor(conn: sqlite3.Connection, source: str, key: str, default=None):
    row = conn.execute(
        "SELECT value FROM fetch_state WHERE source = ? AND key = ?", (source, key)
    ).fetchone()
    return row["value"] if row else default


def set_cursor(conn: sqlite3.Connection, source: str, key: str, value) -> None:
    conn.execute(
        """
        INSERT INTO fetch_state (source, key, value, updated_at) VALUES (?, ?, ?, ?)
        ON CONFLICT(source, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
        """,
        (source, key, str(value), now_iso()),
    )
    conn.commit()
