"""Steam fetcher: public appdetails + appreviews endpoints (no API key), plus
the authenticated IStoreService/GetAppList/v1 full-catalog enumeration
(2026-07-19 union-of-four-golden-sets redesign — STEAM_API_KEY required).

Verified live (2026-07-17): both `store.steampowered.com/api/appdetails` and
`store.steampowered.com/appreviews/{appid}` work unauthenticated. The
targeted fetchers below (refresh_steam, fetch_discovery_appreviews) stay
bounded to appids already discovered via IGDB/Wikidata crosswalk propagation
or the discovery pool. The full-catalog functions (fetch_steam_applist,
fetch_catalog_appreviews, fetch_details_for_review_passers) are the only way
Steam-only games (no IGDB entry at all) can ever enter the masterlist — see
UNION_REBUILD_PLAN.md.
"""

from __future__ import annotations

import json
import queue
import sqlite3
import threading
from datetime import datetime

from scripts.config import Config
from scripts.sources.base import RateLimiter, get_cursor, get_session, now_iso, request_with_retry, set_cursor

APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
APPREVIEWS_URL = "https://store.steampowered.com/appreviews/{appid}"
APPLIST_URL = "https://api.steampowered.com/IStoreService/GetAppList/v1/"


def _parse_release_date(raw: dict | None) -> str | None:
    if not raw or not raw.get("date"):
        return None
    date_str = raw["date"]
    for fmt in ("%d %b, %Y", "%b %d, %Y", "%Y"):
        try:
            return datetime.strptime(date_str, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def fetch_appdetails(session, rate_limiter: RateLimiter, appid: int) -> dict | None:
    resp = request_with_retry(
        session, "GET", APPDETAILS_URL, rate_limiter=rate_limiter, params={"appids": appid}
    )
    resp.raise_for_status()
    entry = resp.json().get(str(appid))
    if not entry or not entry.get("success"):
        return None
    data = entry["data"]
    platforms = data.get("platforms") or {}
    platform_tokens = [name for name, supported in (
        ("windows", platforms.get("windows")), ("mac", platforms.get("mac")), ("linux", platforms.get("linux")),
    ) if supported]
    return {
        "appid": appid,
        "name": data.get("name"),
        "type": data.get("type"),
        "release_date": _parse_release_date(data.get("release_date")),
        "developers": "|".join(data.get("developers", [])) or None,
        "publishers": "|".join(data.get("publishers", [])) or None,
        "genres": "|".join(g["description"] for g in data.get("genres", []) if g.get("description")) or None,
        "short_description": data.get("short_description"),
        "header_image": data.get("header_image"),
        "platforms": "|".join(platform_tokens) or None,
        "raw_json": json.dumps(data),
    }


def fetch_appreviews(session, rate_limiter: RateLimiter, appid: int) -> dict | None:
    url = APPREVIEWS_URL.format(appid=appid)
    resp = request_with_retry(
        session, "GET", url, rate_limiter=rate_limiter,
        params={"json": 1, "num_per_page": 0, "purchase_type": "all"},
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("success"):
        return None
    summary = data.get("query_summary", {})
    return {
        "total_reviews": summary.get("total_reviews"),
        "review_score_desc": summary.get("review_score_desc"),
        "total_positive": summary.get("total_positive"),
        "total_negative": summary.get("total_negative"),
        "raw_json": json.dumps(data),
    }


def upsert_stg_steam(conn: sqlite3.Connection, row: dict) -> None:
    row = {"header_image": None, "total_positive": None, "total_negative": None, "platforms": None, **row}
    conn.execute(
        """
        INSERT INTO stg_steam (
            appid, name, type, release_date, developers, publishers, genres,
            short_description, total_reviews, review_score_desc, total_positive, total_negative,
            header_image, platforms, appdetails_fetched_at, appreviews_fetched_at, raw_json
        ) VALUES (
            :appid, :name, :type, :release_date, :developers, :publishers, :genres,
            :short_description, :total_reviews, :review_score_desc, :total_positive, :total_negative,
            :header_image, :platforms, :appdetails_fetched_at, :appreviews_fetched_at, :raw_json
        )
        ON CONFLICT(appid) DO UPDATE SET
            name=excluded.name, type=excluded.type, release_date=excluded.release_date,
            developers=excluded.developers, publishers=excluded.publishers, genres=excluded.genres,
            short_description=excluded.short_description,
            total_reviews=COALESCE(excluded.total_reviews, total_reviews),
            review_score_desc=COALESCE(excluded.review_score_desc, review_score_desc),
            total_positive=COALESCE(excluded.total_positive, total_positive),
            total_negative=COALESCE(excluded.total_negative, total_negative),
            header_image=COALESCE(excluded.header_image, header_image),
            platforms=COALESCE(excluded.platforms, platforms),
            appdetails_fetched_at=excluded.appdetails_fetched_at,
            appreviews_fetched_at=COALESCE(excluded.appreviews_fetched_at, appreviews_fetched_at),
            raw_json=excluded.raw_json
        """,
        row,
    )


def _insert_unavailable_stub(conn: sqlite3.Connection, appid: int, which: str) -> None:
    """Record a definitive not-found so resumable loops don't re-fetch the
    same dead appid forever. `which` is 'appdetails' or 'appreviews' — only
    that fetched-at column is stamped (network errors never stub; they stay
    retryable)."""
    col = "appdetails_fetched_at" if which == "appdetails" else "appreviews_fetched_at"
    now = now_iso()
    conn.execute(
        f"""
        INSERT INTO stg_steam (appid, type, {col})
        VALUES (?, 'unavailable', ?)
        ON CONFLICT(appid) DO UPDATE SET
            type=COALESCE(type, 'unavailable'), {col}=excluded.{col}
        """,
        (appid, now),
    )


def upsert_appreviews_only(conn: sqlite3.Connection, appid: int, reviews: dict) -> None:
    """Targeted upsert for the discovery review sweep: writes only the
    appreviews columns (+ their own raw_json_reviews cache), never clobbering
    appdetails data (incl. `raw_json`) on the same row."""
    conn.execute(
        """
        INSERT INTO stg_steam (
            appid, total_reviews, review_score_desc, total_positive, total_negative,
            raw_json_reviews, appreviews_fetched_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(appid) DO UPDATE SET
            total_reviews=excluded.total_reviews,
            review_score_desc=excluded.review_score_desc,
            total_positive=excluded.total_positive,
            total_negative=excluded.total_negative,
            raw_json_reviews=excluded.raw_json_reviews,
            appreviews_fetched_at=excluded.appreviews_fetched_at
        """,
        (
            appid, reviews.get("total_reviews"), reviews.get("review_score_desc"),
            reviews.get("total_positive"), reviews.get("total_negative"),
            reviews.get("raw_json"), now_iso(),
        ),
    )


def fetch_discovery_appreviews(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
) -> dict:
    """Steam-gate sweep for the discovery pool: fetch review counts (cheap
    appreviews call, num_per_page=0) for pool appids that aren't already
    gated by Metacritic/Wikidata and were never fetched. Ordered by IGDB
    total_rating_count DESC so the most popular games land first — a partial
    sweep still front-loads nearly all the value. Fully resumable
    (appreviews_fetched_at stamps, including not-found stubs)."""
    rate_limiter = RateLimiter(config.get("rate_limits", "steam_appreviews", default=1.0))
    session = get_session()

    targets = conn.execute(
        """
        SELECT CAST(dp.steam_appid AS INTEGER) AS target_appid,
               MAX(COALESCE(si.total_rating_count, 0)) AS priority
        FROM discovery_pool dp
        JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
        LEFT JOIN stg_steam ss ON ss.appid = CAST(dp.steam_appid AS INTEGER)
        WHERE dp.steam_appid IS NOT NULL
          AND ss.appreviews_fetched_at IS NULL
          AND COALESCE(dp.gate_metacritic_status, '') != 'accepted'
          AND COALESCE(dp.gate_wikidata_status, '') != 'accepted'
        GROUP BY CAST(dp.steam_appid AS INTEGER)
        ORDER BY priority DESC, target_appid
        """ + (" LIMIT ?" if limit else ""),
        ([limit] if limit else []),
    ).fetchall()

    n_ok = n_not_found = n_error = 0
    for i, t in enumerate(targets, start=1):
        appid = t["target_appid"]
        try:
            reviews = fetch_appreviews(session, rate_limiter, appid)
        except Exception:
            n_error += 1
            continue
        if reviews is None:
            _insert_unavailable_stub(conn, appid, "appreviews")
            n_not_found += 1
        else:
            upsert_appreviews_only(conn, appid, reviews)
            n_ok += 1
        if i % 100 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} discovery appreviews fetched so far", flush=True)

    conn.commit()
    return {
        "steam_discovery_reviews_ok": n_ok,
        "steam_discovery_reviews_not_found": n_not_found,
        "steam_discovery_reviews_errors": n_error,
        "steam_discovery_total_considered": len(targets),
    }


def _review_breakdown_backfill_targets(conn: sqlite3.Connection, limit: int | None = None) -> list[int]:
    """appids feeding a currently-kept game's Steam Sentiment row whose
    `stg_steam` cache has a review count/sentiment label (fetched by an
    older appreviews sweep, before total_positive/total_negative were
    parsed) but no positive/negative breakdown yet."""
    query = """
        SELECT DISTINCT CAST(cw.source_id AS INTEGER) AS appid
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        JOIN stg_steam ss ON ss.appid = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'steam' AND cw.status = 'accepted'
          AND COALESCE(g.build_status, 'kept') = 'kept'
          AND ss.total_reviews IS NOT NULL AND ss.total_positive IS NULL
        ORDER BY appid
    """
    if limit:
        query += " LIMIT ?"
        return [r["appid"] for r in conn.execute(query, (limit,)).fetchall()]
    return [r["appid"] for r in conn.execute(query).fetchall()]


def backfill_review_breakdown_concurrent(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    n_workers: int = 4,
) -> dict:
    """Re-fetch appreviews for Steam Sentiment rows stuck with a sentiment
    label but no positive/negative count (see `_review_breakdown_backfill_targets`),
    N worker threads deep -- same division of labor as
    `hltb.discover_hltb_concurrent`: each worker owns its own RateLimiter and
    only ever touches the network, this thread alone writes to sqlite3 (not
    thread-safe) off a shared result queue."""
    per_worker_rate = config.get("rate_limits", "steam_appreviews", default=1.0)
    session = get_session()

    targets = _review_breakdown_backfill_targets(conn, limit)
    work_q: queue.Queue = queue.Queue()
    result_q: queue.Queue = queue.Queue()
    for appid in targets:
        work_q.put(appid)

    def _worker() -> None:
        limiter = RateLimiter(per_worker_rate)
        while True:
            try:
                appid = work_q.get_nowait()
            except queue.Empty:
                return
            limiter.acquire()
            try:
                reviews = fetch_appreviews(session, limiter, appid)
                result_q.put((appid, reviews, None))
            except Exception as e:
                result_q.put((appid, None, e))

    threads = [threading.Thread(target=_worker, daemon=True) for _ in range(max(1, n_workers))]
    for th in threads:
        th.start()

    n_ok = n_not_found = n_error = 0
    for i in range(1, len(targets) + 1):
        appid, reviews, err = result_q.get()
        if err is not None:
            n_error += 1
        elif reviews is None:
            _insert_unavailable_stub(conn, appid, "appreviews")
            n_not_found += 1
        else:
            upsert_appreviews_only(conn, appid, reviews)
            n_ok += 1
        if i % 500 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} review-breakdown backfills done so far (concurrent, {n_workers} workers)", flush=True)

    conn.commit()
    for th in threads:
        th.join(timeout=5)

    return {
        "steam_review_backfill_ok": n_ok,
        "steam_review_backfill_not_found": n_not_found,
        "steam_review_backfill_errors": n_error,
        "steam_review_backfill_total_considered": len(targets),
    }


def refresh_steam(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    full: bool = False,
) -> dict:
    """Refresh appdetails+appreviews for appids already in the crosswalk.

    Widened target (2026-07-19): rows missing EITHER half, not just rows
    that never got appdetails at all — fixes the class of gap where a game
    was admitted via a Metacritic/Wikidata gate (so its Steam appid never
    needed its own review sweep to pass discovery) and ends up with a Steam
    crosswalk + appdetails but no review count. Only the half actually
    missing is fetched per row (skips a redundant appdetails or appreviews
    call when that half is already present); --full forces a full re-fetch
    of both regardless of what's cached.
    """
    rate_appdetails = RateLimiter(config.get("rate_limits", "steam_appdetails", default=0.6))
    rate_appreviews = RateLimiter(config.get("rate_limits", "steam_appreviews", default=1.0))
    session = get_session()

    query = """
        SELECT DISTINCT CAST(cw.source_id AS INTEGER) AS appid,
               ss.appdetails_fetched_at, ss.appreviews_fetched_at
        FROM crosswalk cw
        LEFT JOIN stg_steam ss ON ss.appid = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'steam' AND cw.status = 'accepted'
    """
    if not full:
        query += " AND (ss.appdetails_fetched_at IS NULL OR ss.appreviews_fetched_at IS NULL)"
    query += " ORDER BY appid"
    params: list = []
    if limit:
        query += " LIMIT ?"
        params.append(limit)

    targets = conn.execute(query, params).fetchall()

    n_ok = n_not_found = n_error = 0
    for i, t in enumerate(targets, start=1):
        appid = t["appid"]
        need_details = full or t["appdetails_fetched_at"] is None
        need_reviews = full or t["appreviews_fetched_at"] is None

        details = None
        if need_details:
            try:
                details = fetch_appdetails(session, rate_appdetails, appid)
            except Exception:
                n_error += 1
                continue
            if details is None:
                # Stamp a stub so the resumability check (appdetails_fetched_at
                # IS NULL) doesn't re-fetch this dead appid every run.
                _insert_unavailable_stub(conn, appid, "appdetails")
                n_not_found += 1
                if not need_reviews:
                    continue
                # Fall through to still try reviews below -- an appdetails
                # 404 doesn't necessarily mean appreviews will too.

        reviews = {}
        if need_reviews:
            try:
                reviews = fetch_appreviews(session, rate_appreviews, appid) or {}
            except Exception:
                reviews = {}

        now = now_iso()
        if details is not None:
            # upsert_stg_steam's own COALESCE guards keep whichever half we
            # didn't (need to) fetch this round untouched.
            row = {
                **details,
                "total_reviews": reviews.get("total_reviews"),
                "review_score_desc": reviews.get("review_score_desc"),
                "total_positive": reviews.get("total_positive"),
                "total_negative": reviews.get("total_negative"),
                "appdetails_fetched_at": now,
                "appreviews_fetched_at": now if reviews else None,
            }
            upsert_stg_steam(conn, row)
        elif need_reviews:
            if reviews:
                upsert_appreviews_only(conn, appid, reviews)
            else:
                _insert_unavailable_stub(conn, appid, "appreviews")
        n_ok += 1
        if i % 50 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} Steam apps refreshed so far", flush=True)

    conn.commit()
    return {
        "steam_refreshed": n_ok,
        "steam_not_found": n_not_found,
        "steam_errors": n_error,
        "steam_total_considered": len(targets),
    }


# ---------------------------------------------------------------------------
# Full catalog enumeration (2026-07-19 union-of-four-golden-sets redesign)
# ---------------------------------------------------------------------------


def fetch_steam_applist(conn: sqlite3.Connection, config: Config) -> dict:
    """Full Steam catalog enumeration via IStoreService/GetAppList/v1 (needs
    STEAM_API_KEY, already loaded in .env) — the only way Steam-only games
    (no IGDB entry at all) can ever be discovered. Paginates on
    have_more_results/last_appid; the cursor persists in fetch_state so a
    multi-call sweep resumes cleanly and a completed sweep short-circuits.
    Non-clobbering upsert: only stamps seen_in_applist_at (+ name if this
    appid is new), never touches appdetails/appreviews columns.
    """
    api_key = config.secrets.steam_api_key
    if not api_key:
        raise RuntimeError("STEAM_API_KEY is not set in .env — required for the full catalog enumeration")

    have_more = get_cursor(conn, "steam", "applist_have_more", default="1")
    if have_more == "0":
        return {"steam_applist_rows": 0, "steam_applist_pages": 0, "steam_applist_done": True}

    session = get_session()
    rate_limiter = RateLimiter(config.get("rate_limits", "steam_appdetails", default=0.6))

    last_appid = get_cursor(conn, "steam", "applist_last_appid")
    cursor = int(last_appid) if last_appid else None
    now = now_iso()
    total_rows = 0
    n_pages = 0

    while True:
        params = {
            "key": api_key,
            "include_games": "true", "include_dlc": "false", "include_software": "false",
            "include_videos": "false", "include_hardware": "false",
            "max_results": 50000,
        }
        if cursor is not None:
            params["last_appid"] = cursor
        resp = request_with_retry(session, "GET", APPLIST_URL, rate_limiter=rate_limiter, params=params)
        resp.raise_for_status()
        data = resp.json().get("response", {})
        apps = data.get("apps", [])

        for app in apps:
            appid = app.get("appid")
            if appid is None:
                continue
            conn.execute(
                """
                INSERT INTO stg_steam (appid, name, seen_in_applist_at)
                VALUES (?, ?, ?)
                ON CONFLICT(appid) DO UPDATE SET
                    name=COALESCE(name, excluded.name),
                    seen_in_applist_at=excluded.seen_in_applist_at
                """,
                (appid, app.get("name"), now),
            )
        total_rows += len(apps)
        n_pages += 1
        conn.commit()

        have_more_results = bool(data.get("have_more_results"))
        cursor = data.get("last_appid")
        set_cursor(conn, "steam", "applist_last_appid", cursor if cursor is not None else "")
        set_cursor(conn, "steam", "applist_have_more", "1" if have_more_results else "0")
        print(f"  ...applist page {n_pages}: {len(apps)} apps ({total_rows} total so far)", flush=True)
        if not have_more_results:
            break

    return {"steam_applist_rows": total_rows, "steam_applist_pages": n_pages, "steam_applist_done": True}


def fetch_catalog_appreviews(conn: sqlite3.Connection, config: Config, limit: int | None = None) -> dict:
    """Set-diff sweep over the full catalog: fetch review counts for every
    appid the applist enumeration surfaced that hasn't had a review sweep
    yet. appid ASC for deterministic, resumable progress. 1-3 days at
    ~1 req/s — the dominant cost of the whole restructure, and the only way
    Steam-only games gain the review count their residual-admission gate
    (>= steam_min_reviews, type='game') checks. Reuses the same not-found
    stub machinery as the targeted sweep."""
    rate_limiter = RateLimiter(config.get("rate_limits", "steam_appreviews", default=1.0))
    session = get_session()

    query = """
        SELECT appid FROM stg_steam
        WHERE seen_in_applist_at IS NOT NULL AND appreviews_fetched_at IS NULL
        ORDER BY appid
    """
    params: list = []
    if limit:
        query += " LIMIT ?"
        params.append(limit)
    targets = conn.execute(query, params).fetchall()

    n_ok = n_not_found = n_error = 0
    for i, t in enumerate(targets, start=1):
        appid = t["appid"]
        try:
            reviews = fetch_appreviews(session, rate_limiter, appid)
        except Exception:
            n_error += 1
            continue
        if reviews is None:
            _insert_unavailable_stub(conn, appid, "appreviews")
            n_not_found += 1
        else:
            upsert_appreviews_only(conn, appid, reviews)
            n_ok += 1
        if i % 100 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} catalog appreviews fetched so far", flush=True)

    conn.commit()
    return {
        "steam_catalog_reviews_ok": n_ok,
        "steam_catalog_reviews_not_found": n_not_found,
        "steam_catalog_reviews_errors": n_error,
        "steam_catalog_total_considered": len(targets),
    }


def fetch_details_for_review_passers(conn: sqlite3.Connection, config: Config, limit: int | None = None) -> dict:
    """appdetails (name/type/release_date/dev/pub/genres/synopsis) only for
    appids the catalog review sweep proved clear >= steam_min_reviews, scoped
    STRICTLY to residual candidates: not already an IGDB pool appid, and not
    already an accepted steam crosswalk. Pool rows never need this (IGDB
    already supplies identity/name/date); unscoped, this would be 15-30k+
    appdetails fetches at 0.6 req/s (7-14h+) — scoped to residual candidates
    only, it stays in the low thousands."""
    steam_min = config.get("discovery", "steam_min_reviews", default=100)
    rate_limiter = RateLimiter(config.get("rate_limits", "steam_appdetails", default=0.6))
    session = get_session()

    query = """
        SELECT ss.appid FROM stg_steam ss
        WHERE ss.total_reviews >= ? AND ss.appdetails_fetched_at IS NULL
          AND ss.appid NOT IN (
              SELECT CAST(steam_appid AS INTEGER) FROM discovery_pool WHERE steam_appid IS NOT NULL
          )
          AND CAST(ss.appid AS TEXT) NOT IN (SELECT source_id FROM crosswalk WHERE source = 'steam')
        ORDER BY ss.appid
    """
    params: list = [steam_min]
    if limit:
        query += " LIMIT ?"
        params.append(limit)
    targets = conn.execute(query, params).fetchall()

    n_ok = n_not_found = n_error = 0
    for i, t in enumerate(targets, start=1):
        appid = t["appid"]
        try:
            details = fetch_appdetails(session, rate_limiter, appid)
        except Exception:
            n_error += 1
            continue
        if details is None:
            _insert_unavailable_stub(conn, appid, "appdetails")
            n_not_found += 1
            continue
        now = now_iso()
        # Never touch total_reviews/review_score_desc/appreviews_fetched_at
        # here — those columns already carry the catalog sweep's data, and
        # upsert_stg_steam's own COALESCE keeps them as-is when passed None.
        row = {
            **details,
            "total_reviews": None, "review_score_desc": None,
            "appdetails_fetched_at": now, "appreviews_fetched_at": None,
        }
        upsert_stg_steam(conn, row)
        n_ok += 1
        if i % 50 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} residual-candidate appdetails fetched so far", flush=True)

    conn.commit()
    return {
        "steam_details_for_review_ok": n_ok,
        "steam_details_for_review_not_found": n_not_found,
        "steam_details_for_review_errors": n_error,
        "steam_details_for_review_considered": len(targets),
    }


def fetch_appdetails_for_appids(conn: sqlite3.Connection, config: Config, appids: list[int]) -> dict:
    """Targeted appdetails fetch for an explicit appid list, for games that
    already have an accepted Steam crosswalk (identity already resolved via
    IGDB/residual admission, so name/date/etc. aren't needed) but were only
    ever swept for review counts -- e.g. backfilling POPULARITY's Steam
    header_image thumbnail fallback for games with neither a Metacritic nor
    an IGDB cover image."""
    rate_limiter = RateLimiter(config.get("rate_limits", "steam_appdetails", default=0.6))
    session = get_session()

    n_ok = n_not_found = n_error = 0
    for i, appid in enumerate(appids, start=1):
        try:
            details = fetch_appdetails(session, rate_limiter, appid)
        except Exception:
            n_error += 1
            continue
        if details is None:
            _insert_unavailable_stub(conn, appid, "appdetails")
            n_not_found += 1
            continue
        row = {
            **details,
            "total_reviews": None, "review_score_desc": None,
            "appdetails_fetched_at": now_iso(), "appreviews_fetched_at": None,
        }
        upsert_stg_steam(conn, row)
        n_ok += 1
        if i % 50 == 0:
            conn.commit()
            print(f"  ...{i}/{len(appids)} targeted appdetails fetched so far", flush=True)

    conn.commit()
    return {
        "steam_targeted_appdetails_ok": n_ok,
        "steam_targeted_appdetails_not_found": n_not_found,
        "steam_targeted_appdetails_errors": n_error,
        "steam_targeted_appdetails_considered": len(appids),
    }
