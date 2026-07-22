"""Wikidata integration.

Phase 1: resolve the masterlist's seeded, hand-vetted URL_WIKIPEDIA links to
Wikidata QIDs (via the wbgetentities action API, batched 50/request) so they
become crosswalk entries. This replaces manually reading Wikipedia decade
pages.

Phase 3: `fetch_wikidata_full` — a full SPARQL-based discovery pull over
*all* Wikidata video games (Q7889), chunked by release year (plus one
no-date chunk) to stay under WDQS's ~60s timeout. Verified live: a lean
query (drop the multi-valued platform/genre/dev/pub GROUP_CONCATs, which
cause a combinatorial join explosion) comfortably fits the timeout even
for the busiest year (2024: 17,279 games in ~8s) and the no-date chunk
(40,042 games in ~33s). This only populates `stg_wikidata` — matching it
against `games` (for crosswalk/discovery) is Phase 4's job.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

from scripts.config import Config
from scripts.sources.base import RateLimiter, get_session, now_iso, request_with_retry

WBGETENTITIES_URL = "https://www.wikidata.org/w/api.php"
SPARQL_URL = "https://query.wikidata.org/sparql"
BATCH_SIZE = 50


def extract_enwiki_title(url: str | None) -> str | None:
    """'https://en.wikipedia.org/wiki/Half-Life_2' -> 'Half-Life 2'."""
    if not url or not isinstance(url, str):
        return None
    path = urlparse(url).path
    if "/wiki/" not in path:
        return None
    title = path.split("/wiki/", 1)[1]
    title = unquote(title).replace("_", " ").strip()
    return title or None


def _fetch_batch(session, rate_limiter: RateLimiter, titles: list[str]) -> dict:
    resp = request_with_retry(
        session,
        "GET",
        WBGETENTITIES_URL,
        rate_limiter=rate_limiter,
        params={
            "action": "wbgetentities",
            "sites": "enwiki",
            "titles": "|".join(titles),
            "props": "sitelinks",
            "sitefilter": "enwiki",
            "redirects": "yes",
            "format": "json",
        },
    )
    resp.raise_for_status()
    return resp.json()


def resolve_titles_to_qids(
    session,
    rate_limiter: RateLimiter,
    titles: list[str],
    on_batch_resolved=None,
) -> tuple[dict[str, str], list[str]]:
    """Returns (casefolded_title -> QID, list of titles that did not resolve).

    If `on_batch_resolved(batch_resolved_dict)` is given, it's called after
    each batch so callers can persist progress incrementally — a kill mid-run
    then only loses the in-flight batch, not everything fetched so far.
    """
    resolved: dict[str, str] = {}
    unresolved: list[str] = []

    n_batches = (len(titles) + BATCH_SIZE - 1) // BATCH_SIZE
    for batch_num, i in enumerate(range(0, len(titles), BATCH_SIZE), start=1):
        batch = titles[i : i + BATCH_SIZE]
        data = _fetch_batch(session, rate_limiter, batch)
        entities = data.get("entities", {})

        batch_resolved: dict[str, str] = {}
        found_titles_cf = set()
        for qid, entity in entities.items():
            if qid.startswith("-") or entity.get("missing") is not None:
                continue
            sitelink_title = (entity.get("sitelinks", {}).get("enwiki", {}) or {}).get("title")
            if sitelink_title:
                batch_resolved[sitelink_title.casefold()] = qid
                found_titles_cf.add(sitelink_title.casefold())

        resolved.update(batch_resolved)
        if on_batch_resolved and batch_resolved:
            on_batch_resolved(batch_resolved)

        for t in batch:
            if t.casefold() not in found_titles_cf and t.casefold() not in resolved:
                unresolved.append(t)

        if batch_num % 20 == 0 or batch_num == n_batches:
            print(f"  ...batch {batch_num}/{n_batches} ({len(resolved)} resolved so far)", flush=True)

    return resolved, unresolved


def resolve_wikipedia_crosswalk(conn: sqlite3.Connection, config: Config) -> dict:
    """Resolve games.url_wikipedia -> Wikidata QID for rows not yet linked."""
    rate_limiter = RateLimiter(config.get("rate_limits", "wikidata_api", default=2.0))
    session = get_session()

    rows = conn.execute(
        """
        SELECT g.game_uid, g.url_wikipedia
        FROM games g
        LEFT JOIN crosswalk cw ON cw.game_uid = g.game_uid AND cw.source = 'wikidata'
        WHERE g.url_wikipedia IS NOT NULL AND cw.game_uid IS NULL
        """
    ).fetchall()

    game_uid_by_title: dict[str, list[int]] = {}
    titles: list[str] = []
    for r in rows:
        title = extract_enwiki_title(r["url_wikipedia"])
        if not title:
            continue
        game_uid_by_title.setdefault(title, []).append(r["game_uid"])
        titles.append(title)

    unique_titles = list(dict.fromkeys(titles))
    by_title_cf: dict[str, tuple[str, list[int]]] = {
        title.casefold(): (title, game_uids) for title, game_uids in game_uid_by_title.items()
    }
    n_resolved = 0

    def _persist_batch(batch_resolved: dict[str, str]) -> None:
        nonlocal n_resolved
        now = now_iso()
        for title_cf, qid in batch_resolved.items():
            entry = by_title_cf.get(title_cf)
            if entry:
                title, game_uids = entry
                for game_uid in game_uids:
                    conn.execute(
                        """
                        INSERT INTO stg_wikidata (qid, title, enwiki_title, fetched_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(qid) DO UPDATE SET enwiki_title=excluded.enwiki_title, fetched_at=excluded.fetched_at
                        """,
                        (qid, title, title, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at)
                        VALUES (?, 'wikidata', ?, 'accepted', 1.0, 'seed_url', ?)
                        ON CONFLICT(source, source_id) DO NOTHING
                        ON CONFLICT(game_uid, source) WHERE status='accepted' DO NOTHING
                        """,
                        (game_uid, qid, now),
                    )
                    n_resolved += 1
        conn.commit()

    _, unresolved_titles = resolve_titles_to_qids(
        session, rate_limiter, unique_titles, on_batch_resolved=_persist_batch
    )

    return {
        "wikidata_titles_attempted": len(unique_titles),
        "wikidata_resolved": n_resolved,
        "wikidata_unresolved": len(unresolved_titles),
        "wikidata_unresolved_titles": unresolved_titles,
    }


# ---------------------------------------------------------------------------
# Phase 3: full SPARQL discovery pull (populates stg_wikidata only)
# ---------------------------------------------------------------------------

_YEAR_QUERY = """
SELECT ?item ?itemLabel (MIN(?pubdate) AS ?minpubdate) (SAMPLE(?steamid) AS ?steam) (SAMPLE(?sitelink) AS ?wikiurl) WHERE {
  ?item wdt:P31 wd:Q7889.
  ?item wdt:P577 ?pubdate.
  FILTER(YEAR(?pubdate) = %(year)d)
  OPTIONAL { ?item wdt:P1733 ?steamid. }
  OPTIONAL { ?sitelink schema:about ?item; schema:isPartOf <https://en.wikipedia.org/>; schema:name ?enwikiTitle. }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}
GROUP BY ?item ?itemLabel
"""

_NO_DATE_QUERY = """
SELECT ?item ?itemLabel (SAMPLE(?steamid) AS ?steam) (SAMPLE(?sitelink) AS ?wikiurl) WHERE {
  ?item wdt:P31 wd:Q7889.
  FILTER NOT EXISTS { ?item wdt:P577 ?anydate. }
  OPTIONAL { ?item wdt:P1733 ?steamid. }
  OPTIONAL { ?sitelink schema:about ?item; schema:isPartOf <https://en.wikipedia.org/>; schema:name ?enwikiTitle. }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}
GROUP BY ?item ?itemLabel
"""


def _qid_from_uri(uri: str) -> str:
    return uri.rsplit("/", 1)[-1]


def _run_sparql(session, rate_limiter: RateLimiter, query: str, timeout: int = 55) -> list[dict]:
    resp = request_with_retry(
        session,
        "GET",
        SPARQL_URL,
        rate_limiter=rate_limiter,
        params={"query": query, "format": "json"},
        timeout=timeout,
        max_retries=2,
    )
    resp.raise_for_status()
    return resp.json()["results"]["bindings"]


def _parse_binding(b: dict) -> dict:
    qid = _qid_from_uri(b["item"]["value"])
    title = b.get("itemLabel", {}).get("value")
    pubdate = b.get("minpubdate", {}).get("value")
    pub_date = pubdate[:10] if pubdate else None
    steam_appid = b.get("steam", {}).get("value")
    wiki_url = b.get("wikiurl", {}).get("value")
    enwiki_title = extract_enwiki_title(wiki_url) if wiki_url else None
    if title == qid and enwiki_title:
        # wikibase:label falls back to the raw QID when no English rdfs:label
        # exists on the entity -- happens even when a real enwiki sitelink
        # (and thus a perfectly good display title) is present, so prefer it
        # over showing a bare QID as the game's name (2026-07-20 fix).
        title = enwiki_title
    return {
        "qid": qid,
        "title": title,
        "pub_date": pub_date,
        "enwiki_title": enwiki_title,
        "steam_appid": steam_appid,
        # The raw SPARQL binding, so a future parser fix (new field, bug fix)
        "raw_json": json.dumps(b),
    }


def upsert_stg_wikidata_discovery(conn: sqlite3.Connection, rows: list[dict]) -> None:
    now = now_iso()
    for r in rows:
        conn.execute(
            """
            INSERT INTO stg_wikidata (qid, title, pub_date, enwiki_title, steam_appid, raw_json, fetched_at)
            VALUES (:qid, :title, :pub_date, :enwiki_title, :steam_appid, :raw_json, :fetched_at)
            ON CONFLICT(qid) DO UPDATE SET
                title=excluded.title, pub_date=excluded.pub_date, enwiki_title=excluded.enwiki_title,
                steam_appid=excluded.steam_appid, raw_json=excluded.raw_json, fetched_at=excluded.fetched_at
            """,
            {**r, "fetched_at": now},
        )
    conn.commit()


_STALE_RECHECK_QUERY = """
SELECT ?item (MIN(?pubdate) AS ?minpubdate) WHERE {
  VALUES ?item { %(items)s }
  ?item wdt:P577 ?pubdate.
}
GROUP BY ?item
"""

_STALE_RECHECK_BATCH_SIZE = 200


def refresh_stale_no_date_rows(
    conn: sqlite3.Connection,
    config: Config,
    batch_size: int = _STALE_RECHECK_BATCH_SIZE,
) -> dict:
    """Re-check `stg_wikidata` rows with `pub_date IS NULL` for a P577 claim
    gained since they were first caught by the (now-disabled) no-date sweep.

    `fetch_wikidata_full`'s per-year queries only ever re-touch a QID whose
    *current* P577 falls in the year being swept, so a QID that was NULL when
    it was written (or has never had a year re-swept since gaining a date)
    stays stuck showing no date forever. Rather than re-running the no-date
    (~40k rows) or full year (76 chunks) sweeps to catch this, batch just the
    already-NULL QIDs (a small, bounded set) into a targeted VALUES query —
    cheap enough to run routinely.
    """
    rate_limiter = RateLimiter(config.get("rate_limits", "wikidata_sparql", default=0.3))
    session = get_session()

    qids = [
        r["qid"]
        for r in conn.execute("SELECT qid FROM stg_wikidata WHERE pub_date IS NULL").fetchall()
    ]

    now = now_iso()
    n_updated = 0
    for i in range(0, len(qids), batch_size):
        batch = qids[i : i + batch_size]
        query = _STALE_RECHECK_QUERY % {"items": " ".join(f"wd:{q}" for q in batch)}
        bindings = _run_sparql(session, rate_limiter, query)
        for b in bindings:
            qid = _qid_from_uri(b["item"]["value"])
            pubdate = b.get("minpubdate", {}).get("value")
            if not pubdate:
                continue
            conn.execute(
                "UPDATE stg_wikidata SET pub_date=?, fetched_at=? WHERE qid=?",
                (pubdate[:10], now, qid),
            )
            n_updated += 1
        conn.commit()

    return {
        "wikidata_stale_checked": len(qids),
        "wikidata_stale_updated": n_updated,
    }


def fetch_wikidata_full(
    conn: sqlite3.Connection,
    config: Config,
    year: int | None = None,
    limit: int | None = None,
) -> dict:
    """Full SPARQL discovery pull over all Wikidata video games, year-chunked.

    `year` restricts to a single year (dry runs). `limit` caps total rows
    written (also for dry runs) — chunks are still fetched whole (a single
    WDQS call can't be partially limited without risking pagination
    instability), so the actual write count may exceed `limit` slightly.

    Stops at the current year (no next-year lookahead for unreleased/announced
    titles) and skips the no-date chunk entirely: a null pub_date makes a row
    unconditionally excluded downstream (`no_date`, both pool eligibility and
    the residual cascade) once it's a standalone admission candidate, so
    fetching it only ever pays for itself as an occasional pool-gate fuzzy-
    match confirmation (2026-07-20 decision — not worth the chunk's cost).
    """
    rate_limiter = RateLimiter(config.get("rate_limits", "wikidata_sparql", default=0.3))
    session = get_session()

    min_year = config.get("discovery", "min_year", default=1950)
    current_year = datetime.now(timezone.utc).year

    if year is not None:
        years = [year]
        include_no_date = False
    else:
        years = list(range(min_year, current_year + 1))
        include_no_date = False

    total_written = 0
    n_chunks_ok = 0
    n_chunks_failed = 0
    failed_years: list[str] = []

    for y in years:
        query = _YEAR_QUERY % {"year": y}
        try:
            bindings = _run_sparql(session, rate_limiter, query)
        except Exception:
            n_chunks_failed += 1
            failed_years.append(str(y))
            continue
        rows = [_parse_binding(b) for b in bindings]
        upsert_stg_wikidata_discovery(conn, rows)
        total_written += len(rows)
        n_chunks_ok += 1
        print(f"  ...year {y}: {len(rows)} games ({total_written} total so far)", flush=True)
        if limit and total_written >= limit:
            break

    if include_no_date and not (limit and total_written >= limit):
        try:
            bindings = _run_sparql(session, rate_limiter, _NO_DATE_QUERY, timeout=90)
            rows = [_parse_binding(b) for b in bindings]
            upsert_stg_wikidata_discovery(conn, rows)
            total_written += len(rows)
            n_chunks_ok += 1
            print(f"  ...no-date chunk: {len(rows)} games ({total_written} total so far)", flush=True)
        except Exception:
            n_chunks_failed += 1
            failed_years.append("no-date")

    return {
        "wikidata_discovery_rows_written": total_written,
        "wikidata_chunks_ok": n_chunks_ok,
        "wikidata_chunks_failed": n_chunks_failed,
        "wikidata_failed_chunks": failed_years,
    }
