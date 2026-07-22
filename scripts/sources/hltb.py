"""HowLongToBeat fetcher: known-ID refresh via `howlongtobeatpy`.

No browse/list API exists for HLTB, so the refresh path only operates on IDs
we already have (accepted crosswalks — originally the legacy workbook's
hand-vetted URLs, salvaged as `legacy_links`). `discover_hltb` title-searches
admitted games that have no HLTB link yet: top hit is auto-accepted only at
>= [discovery] hltb_search_min title similarity AND release year within ±1;
the 0.80–0.95 band goes to the review queue as a pending crosswalk; misses
are stamped in discovery_pool so they aren't re-searched every run.
"""

from __future__ import annotations

import csv
import json
import queue
import sqlite3
import threading
import time
from collections import defaultdict

import requests
from fake_useragent import UserAgent
from howlongtobeatpy import HowLongToBeat
from howlongtobeatpy.HTMLRequests import HTMLRequests, SearchModifiers
from rapidfuzz import fuzz

from scripts.config import Config
from scripts.normalize import norm_title
from scripts.sources.base import RateLimiter, now_iso

_hltb_client = HowLongToBeat()

# howlongtobeatpy has no real API: every search() call re-scrapes the HLTB
# homepage for the current search-endpoint path, then fetches a fresh
# auth token -- 3 extra HTTP round trips before the actual search POST,
# repeated on every single call. The scraped endpoint/token are valid for
# many searches (verified: 5 reused searches against different titles all
# returned 200 with real results), so cache them across calls within a run
# instead of re-scraping per row. Bounded by TTL and use-count so a
# multi-day discover_hltb run doesn't ride a stale/expired token forever;
# a non-200 response forces one immediate refresh-and-retry.
_HLTB_SESSION_CACHE_TTL_SECONDS = 600
_HLTB_SESSION_CACHE_MAX_USES = 200
_hltb_session_cache = {"search_url": None, "auth_struct": None, "user_agent": None, "fetched_at": 0.0, "uses": 0}
_hltb_cache_lock = threading.Lock()
_orig_send_web_request = HTMLRequests.send_web_request

# Shared across all threads for TCP/TLS connection-pool reuse (keep-alive) --
# a fresh `requests.post` opens a new connection each time, costing a TLS
# handshake (~150-250ms) on top of the round trip every single search.
_hltb_http_session = requests.Session()


def _refresh_hltb_session_cache() -> None:
    user_agent = UserAgent().random.strip()
    search_info = HTMLRequests.send_website_request_getcode(False, user_agent)
    if search_info is None or search_info.search_url is None:
        search_info = HTMLRequests.send_website_request_getcode(True, user_agent)
    search_url = search_info.search_url if search_info is not None else None
    auth_struct = HTMLRequests.send_website_get_auth_token(search_url, user_agent)
    with _hltb_cache_lock:
        _hltb_session_cache.update(
            search_url=search_url, auth_struct=auth_struct, user_agent=user_agent, fetched_at=time.time(), uses=0
        )


def _cached_send_web_request(game_name: str, search_modifiers=SearchModifiers.NONE, page: int = 1):
    def _do_request(snapshot: dict):
        url = HTMLRequests.BASE_URL + snapshot["search_url"] if snapshot["search_url"] else HTMLRequests.SEARCH_URL
        headers = HTMLRequests.get_search_request_headers(snapshot["auth_struct"], snapshot["user_agent"])
        payload = HTMLRequests.get_search_request_data(game_name, search_modifiers, page, snapshot["auth_struct"])
        return _hltb_http_session.post(url, headers=headers, data=payload, timeout=60)

    with _hltb_cache_lock:
        stale = (
            _hltb_session_cache["search_url"] is None
            or time.time() - _hltb_session_cache["fetched_at"] > _HLTB_SESSION_CACHE_TTL_SECONDS
            or _hltb_session_cache["uses"] >= _HLTB_SESSION_CACHE_MAX_USES
        )
    if stale:
        _refresh_hltb_session_cache()
    with _hltb_cache_lock:
        _hltb_session_cache["uses"] += 1
        snapshot = dict(_hltb_session_cache)

    resp = _do_request(snapshot)
    if resp.status_code != 200:
        _refresh_hltb_session_cache()
        with _hltb_cache_lock:
            snapshot = dict(_hltb_session_cache)
        resp = _do_request(snapshot)
    return resp.text if resp.status_code == 200 else None


def install_hltb_session_cache() -> None:
    """Monkeypatch howlongtobeatpy's per-call scrape-then-search flow with a
    cached-session version (see comment above `_hltb_session_cache`). Safe to
    call repeatedly. Does not touch `search_from_id`'s game-title lookup,
    which uses a separate, cheap endpoint."""
    HTMLRequests.send_web_request = staticmethod(_cached_send_web_request)


def uninstall_hltb_session_cache() -> None:
    """Restore the original uncached request flow (used by tests)."""
    HTMLRequests.send_web_request = _orig_send_web_request


def parse_hltb_entry(hltb_id: int, entry) -> dict:
    raw = getattr(entry, "json_content", None) or {}
    steam_appid = raw.get("profile_steam") or None
    return {
        "hltb_id": hltb_id,
        "title": entry.game_name,
        "release_year": entry.release_world,
        "platforms": "|".join(entry.profile_platforms) if entry.profile_platforms else None,
        "main_avg": entry.main_story or None,
        "main_count": raw.get("comp_main_count") or None,
        "extra_avg": entry.main_extra or None,
        "extra_count": raw.get("comp_plus_count") or None,
        "comp_avg": entry.completionist or None,
        "comp_count": raw.get("comp_100_count") or None,
        "allstyles_avg": entry.all_styles or None,
        "allstyles_count": raw.get("comp_all_count") or None,
        "coop_avg": getattr(entry, "coop_time", None) or None,
        "coop_count": raw.get("invested_co_count") or None,
        "mp_avg": getattr(entry, "mp_time", None) or None,
        "mp_count": raw.get("invested_mp_count") or None,
        "steam_appid": int(steam_appid) if steam_appid else None,
        "url": entry.game_web_link,
        "raw_json": json.dumps(entry.json_content),
        "fetched_at": now_iso(),
    }


def upsert_stg_hltb(conn: sqlite3.Connection, row: dict) -> None:
    row = {
        "main_count": None, "extra_count": None, "comp_count": None, "allstyles_count": None,
        "coop_avg": None, "coop_count": None, "mp_avg": None, "mp_count": None,
        **row,
    }
    conn.execute(
        """
        INSERT INTO stg_hltb (
            hltb_id, title, release_year, platforms, main_avg, main_count, extra_avg, extra_count,
            comp_avg, comp_count, allstyles_avg, allstyles_count, coop_avg, coop_count, mp_avg, mp_count,
            steam_appid, url, raw_json, fetched_at
        ) VALUES (
            :hltb_id, :title, :release_year, :platforms, :main_avg, :main_count, :extra_avg, :extra_count,
            :comp_avg, :comp_count, :allstyles_avg, :allstyles_count, :coop_avg, :coop_count, :mp_avg, :mp_count,
            :steam_appid, :url, :raw_json, :fetched_at
        )
        ON CONFLICT(hltb_id) DO UPDATE SET
            title=excluded.title, release_year=excluded.release_year, platforms=excluded.platforms,
            main_avg=excluded.main_avg, main_count=excluded.main_count,
            extra_avg=excluded.extra_avg, extra_count=excluded.extra_count,
            comp_avg=excluded.comp_avg, comp_count=excluded.comp_count,
            allstyles_avg=excluded.allstyles_avg, allstyles_count=excluded.allstyles_count,
            coop_avg=excluded.coop_avg, coop_count=excluded.coop_count,
            mp_avg=excluded.mp_avg, mp_count=excluded.mp_count,
            steam_appid=excluded.steam_appid, url=excluded.url,
            raw_json=excluded.raw_json, fetched_at=excluded.fetched_at
        """,
        row,
    )


def refresh_hltb(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    year: int | None = None,
) -> dict:
    install_hltb_session_cache()
    rate_limiter = RateLimiter(config.get("rate_limits", "hltb", default=0.8))

    query = """
        SELECT cw.source_id AS hltb_id
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        WHERE cw.source = 'hltb' AND cw.status = 'accepted'
    """
    params: list = []
    if year:
        query += " AND substr(g.first_released, 1, 4) = ?"
        params.append(str(year))
    query += " ORDER BY CAST(cw.source_id AS INTEGER)"
    if limit:
        query += " LIMIT ?"
        params.append(limit)

    targets = conn.execute(query, params).fetchall()

    n_ok = n_not_found = n_error = 0
    for i, t in enumerate(targets, start=1):
        hltb_id = int(t["hltb_id"])
        rate_limiter.acquire()
        try:
            entry = _hltb_client.search_from_id(hltb_id)
        except Exception:
            n_error += 1
            continue
        if entry is None:
            n_not_found += 1
            continue
        upsert_stg_hltb(conn, parse_hltb_entry(hltb_id, entry))
        n_ok += 1
        if i % 100 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} HLTB games refreshed so far", flush=True)

    conn.commit()
    return {
        "hltb_refreshed": n_ok,
        "hltb_not_found": n_not_found,
        "hltb_errors": n_error,
        "hltb_total_considered": len(targets),
    }


def _title_similarity(a: str, b: str) -> float:
    """Strict similarity for auto-accepting a search hit: plain ratio on
    normalized titles (token_set_ratio would score subset titles like
    'X: Foo Pack' vs 'X' as 1.0 — exactly the DLC false-positive to avoid)."""
    return fuzz.ratio(norm_title(a), norm_title(b)) / 100.0


def _hltb_discover_targets(conn: sqlite3.Connection, limit: int | None = None) -> list:
    query = """
        SELECT g.game_uid, g.game_title, g.first_released
        FROM games g
        WHERE g.hltb_search_attempted_at IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM crosswalk cw
              WHERE cw.game_uid = g.game_uid AND cw.source = 'hltb'
                AND cw.status IN ('accepted', 'pending')
          )
        ORDER BY g.game_uid
    """
    params: list = []
    if limit:
        query += " LIMIT ?"
        params.append(limit)
    return conn.execute(query, params).fetchall()


def _apply_hltb_search_result(
    conn: sqlite3.Connection, t, results: list, search_min: float, review_min: float,
) -> str:
    """Score live search results against one target game and write the
    outcome (stg_hltb upsert + crosswalk). Returns 'accepted', 'pending', or
    'missed'. Shared by the single-threaded and concurrent discover paths so
    their accept/pending/miss rules can't silently diverge."""
    from scripts.match import _write_crosswalk, _year_from_iso

    src_year = _year_from_iso(t["first_released"])
    best_entry, best_sim = None, 0.0
    for entry in results:
        sim = _title_similarity(t["game_title"], entry.game_name or "")
        if sim > best_sim:
            best_entry, best_sim = entry, sim

    if best_entry is None or best_sim < review_min:
        return "missed"

    hltb_year = best_entry.release_world
    year_ok = src_year is not None and hltb_year is not None and abs(src_year - int(hltb_year)) <= 1
    upsert_stg_hltb(conn, parse_hltb_entry(best_entry.game_id, best_entry))
    if best_sim >= search_min and year_ok:
        _write_crosswalk(conn, t["game_uid"], "hltb", str(best_entry.game_id), "accepted", best_sim, "hltb_search")
        return "accepted"
    _write_crosswalk(conn, t["game_uid"], "hltb", str(best_entry.game_id), "pending", best_sim, "hltb_search")
    return "pending"


def discover_hltb(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
) -> dict:
    """Title-search HLTB for admitted games with no HLTB crosswalk yet.

    Targets `games.hltb_search_attempted_at` directly (not discovery_pool's
    column of the same name, which only ever reached igdb-origin rows via
    admitted_game_uid) — this covers igdb- AND residual-origin rows
    uniformly, since games is where both kinds of admission land."""
    install_hltb_session_cache()

    rate_limiter = RateLimiter(config.get("rate_limits", "hltb", default=0.8))
    search_min = config.get("discovery", "hltb_search_min", default=0.95)
    review_min = config.get("discovery", "hltb_review_band_min", default=0.80)

    targets = _hltb_discover_targets(conn, limit)

    n_accepted = n_pending = n_missed = n_error = 0
    for i, t in enumerate(targets, start=1):
        rate_limiter.acquire()
        try:
            results = _hltb_client.search(t["game_title"]) or []
        except Exception:
            n_error += 1
            results = None

        now = now_iso()
        if results is None:
            pass
        else:
            outcome = _apply_hltb_search_result(conn, t, results, search_min, review_min)
            if outcome == "accepted":
                n_accepted += 1
            elif outcome == "pending":
                n_pending += 1
            else:
                n_missed += 1

        conn.execute(
            "UPDATE games SET hltb_search_attempted_at=?, updated_at=? WHERE game_uid=?",
            (now, now, t["game_uid"]),
        )
        if i % 100 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} HLTB searches done so far", flush=True)

    conn.commit()
    return {
        "hltb_search_accepted": n_accepted,
        "hltb_search_pending": n_pending,
        "hltb_search_missed": n_missed,
        "hltb_search_errors": n_error,
        "hltb_search_total_considered": len(targets),
    }


def discover_hltb_concurrent(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    n_workers: int = 4,
) -> dict:
    """Same target selection and accept/pending/miss rules as `discover_hltb`,
    but N worker threads do the network search concurrently (each with its
    own RateLimiter at the configured per-worker rate, so aggregate request
    rate is roughly n_workers x that, bounded by real network latency) while
    this thread alone performs every DB write -- sqlite3 connections aren't
    thread-safe, so workers only ever touch the network and a result queue."""
    install_hltb_session_cache()

    per_worker_rate = config.get("rate_limits", "hltb", default=0.8)
    search_min = config.get("discovery", "hltb_search_min", default=0.95)
    review_min = config.get("discovery", "hltb_review_band_min", default=0.80)

    targets = _hltb_discover_targets(conn, limit)
    work_q: queue.Queue = queue.Queue()
    result_q: queue.Queue = queue.Queue()
    for t in targets:
        work_q.put(dict(t))

    def _worker() -> None:
        limiter = RateLimiter(per_worker_rate)
        while True:
            try:
                t = work_q.get_nowait()
            except queue.Empty:
                return
            limiter.acquire()
            try:
                results = _hltb_client.search(t["game_title"]) or []
                result_q.put((t, results, None))
            except Exception as e:
                result_q.put((t, None, e))

    threads = [threading.Thread(target=_worker, daemon=True) for _ in range(max(1, n_workers))]
    for th in threads:
        th.start()

    n_accepted = n_pending = n_missed = n_error = 0
    for i in range(1, len(targets) + 1):
        t, results, err = result_q.get()
        now = now_iso()
        if err is not None:
            n_error += 1
        else:
            outcome = _apply_hltb_search_result(conn, t, results, search_min, review_min)
            if outcome == "accepted":
                n_accepted += 1
            elif outcome == "pending":
                n_pending += 1
            else:
                n_missed += 1

        conn.execute(
            "UPDATE games SET hltb_search_attempted_at=?, updated_at=? WHERE game_uid=?",
            (now, now, t["game_uid"]),
        )
        if i % 100 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} HLTB searches done so far (concurrent, {n_workers} workers)", flush=True)

    conn.commit()
    for th in threads:
        th.join(timeout=5)

    return {
        "hltb_search_accepted": n_accepted,
        "hltb_search_pending": n_pending,
        "hltb_search_missed": n_missed,
        "hltb_search_errors": n_error,
        "hltb_search_total_considered": len(targets),
    }


# ---------------------------------------------------------------------------
# Bulk third-party dump loader + local (offline) matching
# ---------------------------------------------------------------------------
#
# A live title-search hits HLTB's own relevance ranking, which only ever
# returns its top ~20 hits per query -- so a real match can be missed if it's
# buried below that. A third-party bulk scrape (e.g. a Kaggle export of the
# same JSON shape as HLTB's own game-detail pages) lets us match locally
# against the *entire* dumped catalog instead, with no per-game network call.
# `load_kaggle_hltb_dump` loads such a CSV into stg_hltb; `match_hltb_from_dump`
# then resolves as many games as it can against that local data, leaving the
# rest (dump misses, and anything added to HLTB after the dump was taken) for
# the live `discover_hltb` pass -- it deliberately never stamps
# `games.hltb_search_attempted_at`, so unmatched rows still get a live search.


def _dump_seconds_to_hours(value: str | None) -> float | None:
    if not value or value == "0":
        return None
    return round(int(value) / 3600, 2)


def _dump_int_or_none(value: str | None) -> int | None:
    if not value or value == "0":
        return None
    return int(value)


def _parse_dump_row(row: dict) -> dict:
    hltb_id = int(row["game_game_id"])
    release_world = row.get("game_release_world") or ""
    release_year = int(release_world[:4]) if release_world and release_world != "0000-00-00" else None
    platforms_raw = row.get("game_profile_platform") or ""
    platforms = "|".join(p.strip() for p in platforms_raw.split(",") if p.strip()) or None
    return {
        "hltb_id": hltb_id,
        "title": row.get("game_game_name"),
        "release_year": release_year,
        "platforms": platforms,
        "main_avg": _dump_seconds_to_hours(row.get("game_comp_main")),
        "main_count": _dump_int_or_none(row.get("game_comp_main_count")),
        "extra_avg": _dump_seconds_to_hours(row.get("game_comp_plus")),
        "extra_count": _dump_int_or_none(row.get("game_comp_plus_count")),
        "comp_avg": _dump_seconds_to_hours(row.get("game_comp_100")),
        "comp_count": _dump_int_or_none(row.get("game_comp_100_count")),
        "allstyles_avg": _dump_seconds_to_hours(row.get("game_comp_all")),
        "allstyles_count": _dump_int_or_none(row.get("game_comp_all_count")),
        "coop_avg": _dump_seconds_to_hours(row.get("game_invested_co")),
        "coop_count": _dump_int_or_none(row.get("game_invested_co_count")),
        "mp_avg": _dump_seconds_to_hours(row.get("game_invested_mp")),
        "mp_count": _dump_int_or_none(row.get("game_invested_mp_count")),
        "steam_appid": _dump_int_or_none(row.get("game_profile_steam")),
        "url": f"https://howlongtobeat.com/game/{hltb_id}",
        "raw_json": json.dumps(row),
        "fetched_at": row.get("game_added_stats") or now_iso(),
    }


def load_kaggle_hltb_dump(conn: sqlite3.Connection, csv_path: str, limit: int | None = None) -> dict:
    """One-time bulk load of a third-party HLTB catalog scrape into stg_hltb.
    Never overwrites a row whose existing `fetched_at` is newer than the
    dump's (a live fetch that happened after the dump was taken wins)."""
    existing_fetched_at = {
        r["hltb_id"]: r["fetched_at"] for r in conn.execute("SELECT hltb_id, fetched_at FROM stg_hltb")
    }

    n_loaded = n_skipped_stale = 0
    i = 0
    with open(csv_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for i, row in enumerate(reader, start=1):
            if limit and i > limit:
                i -= 1
                break
            parsed = _parse_dump_row(row)
            prior = existing_fetched_at.get(parsed["hltb_id"])
            if prior and prior > parsed["fetched_at"]:
                n_skipped_stale += 1
                continue
            upsert_stg_hltb(conn, parsed)
            n_loaded += 1
            if i % 5000 == 0:
                conn.commit()
                print(f"  ...{i} dump rows processed so far", flush=True)

    conn.commit()
    return {
        "hltb_dump_rows_seen": i,
        "hltb_dump_loaded": n_loaded,
        "hltb_dump_skipped_stale": n_skipped_stale,
    }


def _build_dump_index(conn: sqlite3.Connection) -> dict:
    rows = conn.execute("SELECT hltb_id, title, release_year, steam_appid FROM stg_hltb").fetchall()
    by_norm: dict[str, list[int]] = defaultdict(list)
    by_prefix: dict[str, list[int]] = defaultdict(list)
    by_steam_appid: dict[int, list[int]] = defaultdict(list)
    meta: dict[int, dict] = {}
    for r in rows:
        meta[r["hltb_id"]] = {"title": r["title"], "release_year": r["release_year"]}
        norm = norm_title(r["title"])
        by_norm[norm].append(r["hltb_id"])
        prefix = " ".join(norm.split(" ")[:2])
        if prefix:
            by_prefix[prefix].append(r["hltb_id"])
        if r["steam_appid"]:
            by_steam_appid[r["steam_appid"]].append(r["hltb_id"])
    return {"by_norm": by_norm, "by_prefix": by_prefix, "by_steam_appid": by_steam_appid, "meta": meta}


def match_hltb_from_dump(conn: sqlite3.Connection, config: Config, limit: int | None = None) -> dict:
    """Resolve HLTB links locally against the loaded stg_hltb dump: an exact
    Steam-appid join first (unambiguous single hit only), then the same
    title-similarity + year(±1) rule `discover_hltb` uses live. Deliberately
    does NOT stamp `games.hltb_search_attempted_at` -- anything left
    unmatched here still gets a live search."""
    from scripts.match import _write_crosswalk, _year_from_iso

    search_min = config.get("discovery", "hltb_search_min", default=0.95)
    review_min = config.get("discovery", "hltb_review_band_min", default=0.80)

    index = _build_dump_index(conn)

    steam_by_uid: dict[int, int] = {}
    for r in conn.execute("SELECT game_uid, source_id FROM crosswalk WHERE source='steam' AND status='accepted'"):
        if r["source_id"].isdigit():
            steam_by_uid[r["game_uid"]] = int(r["source_id"])

    query = """
        SELECT g.game_uid, g.game_title, g.first_released
        FROM games g
        WHERE NOT EXISTS (
            SELECT 1 FROM crosswalk cw
            WHERE cw.game_uid = g.game_uid AND cw.source = 'hltb'
              AND cw.status IN ('accepted', 'pending')
        )
        ORDER BY g.game_uid
    """
    params: list = []
    if limit:
        query += " LIMIT ?"
        params.append(limit)
    targets = conn.execute(query, params).fetchall()

    n_accepted = n_via_steam = n_via_title = n_pending = n_unmatched = 0
    for i, t in enumerate(targets, start=1):
        uid = t["game_uid"]
        matched = False

        appid = steam_by_uid.get(uid)
        if appid is not None:
            candidates = index["by_steam_appid"].get(appid, [])
            if len(candidates) == 1 and _write_crosswalk(
                conn, uid, "hltb", str(candidates[0]), "accepted", 0.99, "hltb_dump_steam_appid"
            ):
                n_accepted += 1
                n_via_steam += 1
                matched = True

        if not matched:
            norm = norm_title(t["game_title"])
            prefix = " ".join(norm.split(" ")[:2])
            cand_ids = set(index["by_norm"].get(norm, [])) | set(index["by_prefix"].get(prefix, []))
            best_id, best_sim = None, 0.0
            for hltb_id in cand_ids:
                sim = _title_similarity(t["game_title"], index["meta"][hltb_id]["title"] or "")
                if sim > best_sim:
                    best_id, best_sim = hltb_id, sim

            if best_id is not None and best_sim >= review_min:
                src_year = _year_from_iso(t["first_released"])
                hltb_year = index["meta"][best_id]["release_year"]
                year_ok = src_year is not None and hltb_year is not None and abs(src_year - hltb_year) <= 1
                if best_sim >= search_min and year_ok:
                    if _write_crosswalk(conn, uid, "hltb", str(best_id), "accepted", best_sim, "hltb_dump_title"):
                        n_accepted += 1
                        n_via_title += 1
                        matched = True
                else:
                    if _write_crosswalk(conn, uid, "hltb", str(best_id), "pending", best_sim, "hltb_dump_title"):
                        n_pending += 1
                        matched = True

        if not matched:
            n_unmatched += 1

        if i % 5000 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} local-dump matches attempted so far", flush=True)

    conn.commit()
    return {
        "hltb_dump_match_targets": len(targets),
        "hltb_dump_match_accepted": n_accepted,
        "hltb_dump_match_accepted_via_steam_appid": n_via_steam,
        "hltb_dump_match_accepted_via_title": n_via_title,
        "hltb_dump_match_pending": n_pending,
        "hltb_dump_match_left_for_live_search": n_unmatched,
    }


def promote_year_mismatch_pending_hltb(conn: sqlite3.Connection, config: Config) -> dict:
    """Promote 'pending' HLTB crosswalk rows to 'accepted' when the title
    match alone was strong enough to auto-accept (>= hltb_search_min) and a
    release-year mismatch (or missing year data on either side) was the only
    reason `_apply_hltb_search_result`/`match_hltb_from_dump` held it back.

    That's a different, much safer bucket than the 0.80-0.95 similarity band
    (still left in `pending` for human review): a near-exact title match is
    far more likely to be a real match tripped up by inconsistent
    release-date metadata between sources than a genuine mismatch, so these
    are auto-promoted rather than queued (2026-07-22 decision)."""
    search_min = config.get("discovery", "hltb_search_min", default=0.95)
    now = now_iso()
    cur = conn.execute(
        """
        UPDATE crosswalk
        SET status = 'accepted', method = method || '_year_override', decided_at = ?
        WHERE source = 'hltb' AND status = 'pending' AND confidence >= ?
        """,
        (now, search_min),
    )
    conn.commit()
    return {"hltb_pending_year_mismatch_promoted": cur.rowcount}


# ---------------------------------------------------------------------------
# Human review queue: the genuine 0.80-0.95 similarity band left in `pending`
# after promote_year_mismatch_pending_hltb -- these are ambiguous title
# matches, not just metadata noise, so they need an actual human decision.
# ---------------------------------------------------------------------------

HLTB_PENDING_REVIEW_FIELDS = [
    "game_uid", "gnv_id", "game_title", "first_released",
    "hltb_id", "hltb_title", "hltb_release_year", "hltb_url",
    "confidence", "method", "decision",
]


def export_hltb_pending_review(conn: sqlite3.Connection, path) -> int:
    """One row per remaining 'pending' HLTB crosswalk entry (the 0.80-0.95
    similarity band) needing a human decision. `decision` column: 'accept'
    (promote to accepted) | 'reject' (permanently rejected, never re-proposed
    since (source, source_id) stays UNIQUE) | blank (left pending, reviewed
    later)."""
    rows = conn.execute(
        """
        SELECT cw.game_uid, COALESCE(g.gnv_id, g.legacy_gnv_id) AS gnv_id, g.game_title, g.first_released,
               cw.source_id AS hltb_id, sh.title AS hltb_title, sh.release_year AS hltb_release_year,
               sh.url AS hltb_url, cw.confidence, cw.method
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        LEFT JOIN stg_hltb sh ON sh.hltb_id = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'hltb' AND cw.status = 'pending'
        ORDER BY cw.confidence DESC
        """
    ).fetchall()

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=HLTB_PENDING_REVIEW_FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "game_uid": r["game_uid"], "gnv_id": r["gnv_id"], "game_title": r["game_title"],
                "first_released": r["first_released"],
                "hltb_id": r["hltb_id"], "hltb_title": r["hltb_title"],
                "hltb_release_year": r["hltb_release_year"], "hltb_url": r["hltb_url"],
                "confidence": round(r["confidence"], 3) if r["confidence"] is not None else None,
                "method": r["method"],
                "decision": "",
            })
    return len(rows)


def apply_hltb_pending_reviews(conn: sqlite3.Connection, path) -> dict:
    """Apply human decisions from a reviewed hltb_pending_review.csv.

    'accept' -> status='accepted' (now feeds fact_playtime on the next `scripts
    merge`). 'reject' -> status='rejected' (source_id stays UNIQUE, so it's
    never re-proposed by a future discover/dump-match pass). Blank rows are
    skipped."""
    now = now_iso()
    n_accept = n_reject = n_skipped = 0
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            decision = (row.get("decision") or "").strip().lower()
            if not decision:
                n_skipped += 1
                continue
            game_uid, hltb_id = row["game_uid"], row["hltb_id"]
            if decision == "accept":
                conn.execute(
                    "UPDATE crosswalk SET status='accepted', decided_at=? "
                    "WHERE game_uid=? AND source='hltb' AND source_id=? AND status='pending'",
                    (now, game_uid, hltb_id),
                )
                n_accept += 1
            elif decision == "reject":
                conn.execute(
                    "UPDATE crosswalk SET status='rejected', decided_at=? "
                    "WHERE game_uid=? AND source='hltb' AND source_id=? AND status='pending'",
                    (now, game_uid, hltb_id),
                )
                n_reject += 1
    conn.commit()
    return {
        "hltb_review_accepted": n_accept,
        "hltb_review_rejected": n_reject,
        "hltb_review_skipped_blank": n_skipped,
    }
