"""Metacritic fetcher: unofficial 'composer' backend JSON API.

Verified live (2026-07-17) against `backend.metacritic.com/composer/metacritic/
pages/games/{slug}/web` — no API key, plain GET, one request per game returns
everything needed (critic/user scores, must-play, developer/publisher,
genres, ESRB rating, thumbnail, synopsis). A missing game still returns HTTP
200 with the `product` component's own `status` field set to 404 — that's
what actually needs checking, not the outer HTTP status.

Full-catalog enumeration (discovery) uses the 'finder' backend behind
metacritic.com/browse/game/. Verified live (2026-07-18): keyless GET on
`backend.metacritic.com/finder/metacritic/web?productType=games` with
releaseYearMin/releaseYearMax + offset/limit. Full catalog = ~173k entries
(mostly unscored); limit is capped somewhere in (50, 96] — 50 is used; a
past-the-end offset returns an empty items list (no error). Items are thin
browse rows (no platforms/developer/publisher) — those columns are left for
the composer detail fetch and never clobbered here.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from scripts.config import Config
from scripts.sources.base import RateLimiter, get_cursor, get_session, now_iso, request_with_retry, set_cursor

COMPOSER_URL = "https://backend.metacritic.com/composer/metacritic/pages/games/{slug}/web"
FINDER_URL = "https://backend.metacritic.com/finder/metacritic/web"
IMAGE_BASE_URL = "https://www.metacritic.com/a/img/catalog"
CATALOG_PAGE_SIZE = 50


def _find_component(data: dict, component_name: str) -> dict | None:
    for c in data.get("components", []):
        if (c.get("meta") or {}).get("componentName") == component_name:
            return c
    return None


def _thumbnail_url(images: list[dict] | None) -> str | None:
    if not images:
        return None
    for preferred in ("mainImage", "cardImage"):
        for img in images:
            if img.get("typeName") == preferred and img.get("bucketPath"):
                return IMAGE_BASE_URL + img["bucketPath"]
    for img in images:
        if img.get("bucketPath"):
            return IMAGE_BASE_URL + img["bucketPath"]
    return None


def _companies(production: dict | None, type_name: str) -> str | None:
    if not production:
        return None
    names = [
        c["name"]
        for c in production.get("companies", [])
        if c.get("typeName") == type_name and c.get("name")
    ]
    return "|".join(sorted(set(names))) if names else None


def parse_metacritic_response(slug: str, data: dict) -> dict | None:
    product_component = _find_component(data, "product")
    if not product_component or product_component.get("status") == 404:
        return None
    item = product_component["data"]["item"]

    critic_component = _find_component(data, "critic-score-summary")
    critic = (critic_component or {}).get("data", {}).get("item") or item.get("criticScoreSummary") or {}

    user_component = _find_component(data, "user-score-summary")
    user = (user_component or {}).get("data", {}).get("item") or {}

    platforms = "|".join(p["name"] for p in item.get("platforms", []) if p.get("name"))
    genres = "|".join(g["name"] for g in item.get("genres", []) if g.get("name"))

    return {
        "slug": slug,
        "title": item.get("title"),
        "release_date": item.get("releaseDate"),
        "platforms": platforms or None,
        "score_meta": critic.get("score"),
        "n_critic_reviews": critic.get("reviewCount"),
        "score_user": user.get("score"),
        "n_user_reviews": user.get("reviewCount"),
        "mustplay": 1 if item.get("mustPlay") else 0,
        "thumb_small": None,
        "thumb_big": _thumbnail_url(item.get("images")),
        "description": item.get("description"),
        "esrb": item.get("rating"),
        "developer": _companies(item.get("production"), "Developer"),
        "publisher": _companies(item.get("production"), "Publisher"),
        "genres": genres or None,
        "url": f"https://www.metacritic.com/game/{slug}/",
        "raw_json": json.dumps(data),
        "fetched_at": now_iso(),
    }


def fetch_one(session, rate_limiter: RateLimiter, slug: str) -> dict | None:
    url = COMPOSER_URL.format(slug=slug)
    resp = request_with_retry(
        session, "GET", url, rate_limiter=rate_limiter, params={"filter": "all", "sort": "score"}
    )
    resp.raise_for_status()
    return parse_metacritic_response(slug, resp.json())


def upsert_stg_metacritic(conn: sqlite3.Connection, row: dict) -> None:
    conn.execute(
        """
        INSERT INTO stg_metacritic (
            slug, title, release_date, platforms, score_meta, n_critic_reviews,
            score_user, n_user_reviews, mustplay, thumb_small, thumb_big,
            description, esrb, developer, publisher, genres, url, raw_json, fetched_at
        ) VALUES (
            :slug, :title, :release_date, :platforms, :score_meta, :n_critic_reviews,
            :score_user, :n_user_reviews, :mustplay, :thumb_small, :thumb_big,
            :description, :esrb, :developer, :publisher, :genres, :url, :raw_json, :fetched_at
        )
        ON CONFLICT(slug) DO UPDATE SET
            title=excluded.title, release_date=excluded.release_date, platforms=excluded.platforms,
            score_meta=excluded.score_meta, n_critic_reviews=excluded.n_critic_reviews,
            score_user=excluded.score_user, n_user_reviews=excluded.n_user_reviews,
            mustplay=excluded.mustplay, thumb_small=excluded.thumb_small, thumb_big=excluded.thumb_big,
            description=excluded.description, esrb=excluded.esrb, developer=excluded.developer,
            publisher=excluded.publisher, genres=excluded.genres, url=excluded.url,
            raw_json=excluded.raw_json, fetched_at=excluded.fetched_at
        """,
        row,
    )


def parse_finder_item(item: dict) -> dict | None:
    """Parse one browse row from the finder endpoint into stg_metacritic
    shape. Fields the browse row doesn't carry (platforms, developer,
    publisher, thumb_small) are omitted entirely so the upsert can leave any
    composer-fetched values untouched."""
    slug = item.get("slug")
    if not slug:
        return None
    critic = item.get("criticScoreSummary") or {}
    user = item.get("userScore")
    if isinstance(user, dict):
        score_user, n_user_reviews = user.get("score"), user.get("reviewCount")
    else:
        score_user, n_user_reviews = user, None
    genres = "|".join(g["name"] for g in item.get("genres") or [] if g.get("name"))
    image = item.get("image") or {}
    thumb = IMAGE_BASE_URL + image["bucketPath"] if image.get("bucketPath") else None
    return {
        "slug": slug,
        "title": item.get("title"),
        "release_date": item.get("releaseDate"),
        "score_meta": critic.get("score"),
        "n_critic_reviews": critic.get("reviewCount"),
        "score_user": score_user,
        "n_user_reviews": n_user_reviews,
        "mustplay": 1 if item.get("mustPlay") else 0,
        "thumb_big": thumb,
        "description": item.get("description"),
        "esrb": item.get("rating"),
        "genres": genres or None,
        "url": f"https://www.metacritic.com/game/{slug}/",
        "raw_json": json.dumps(item),
        "fetched_at": now_iso(),
    }


def upsert_stg_metacritic_catalog(conn: sqlite3.Connection, row: dict) -> None:
    """Non-clobbering upsert for thin catalog rows: scores/dates/title are
    always refreshed (catalog is fresher), but composer-only detail columns
    (platforms, developer, publisher) and an existing fuller raw_json are
    preserved."""
    conn.execute(
        """
        INSERT INTO stg_metacritic (
            slug, title, release_date, score_meta, n_critic_reviews,
            score_user, n_user_reviews, mustplay, thumb_big,
            description, esrb, genres, url, raw_json, fetched_at
        ) VALUES (
            :slug, :title, :release_date, :score_meta, :n_critic_reviews,
            :score_user, :n_user_reviews, :mustplay, :thumb_big,
            :description, :esrb, :genres, :url, :raw_json, :fetched_at
        )
        ON CONFLICT(slug) DO UPDATE SET
            title=excluded.title, release_date=excluded.release_date,
            score_meta=excluded.score_meta, n_critic_reviews=excluded.n_critic_reviews,
            score_user=excluded.score_user, n_user_reviews=excluded.n_user_reviews,
            mustplay=excluded.mustplay,
            thumb_big=COALESCE(thumb_big, excluded.thumb_big),
            description=COALESCE(description, excluded.description),
            esrb=COALESCE(esrb, excluded.esrb),
            genres=COALESCE(genres, excluded.genres),
            url=excluded.url,
            raw_json=COALESCE(raw_json, excluded.raw_json),
            fetched_at=excluded.fetched_at
        """,
        row,
    )


def fetch_metacritic_catalog(
    conn: sqlite3.Connection,
    config: Config,
    year: int | None = None,
    limit: int | None = None,
) -> dict:
    """Enumerate the full Metacritic games catalog via the finder endpoint,
    chunked by release year (resumable: completed years are recorded as a
    cursor and skipped on re-run; pass --year to force one year, --full via
    clearing the cursor isn't needed — just re-run after the current year).

    This is discovery-direction fetching: the whole catalog lands in
    stg_metacritic so matching runs locally against IGDB, instead of
    title-searching Metacritic 300k times.
    """
    rate_limiter = RateLimiter(config.get("rate_limits", "metacritic", default=0.8))
    session = get_session()

    min_year = config.get("discovery", "min_year", default=1950)
    current_year = datetime.now(timezone.utc).year

    if year is not None:
        years = [year]
        use_cursor = False
    else:
        years = list(range(min_year, current_year + 2))
        use_cursor = True
        done = get_cursor(conn, "metacritic", "catalog_year_done")
        if done is not None:
            years = [y for y in years if y > int(done)]

    n_rows = 0
    n_errors = 0
    for y in years:
        offset = 0
        year_total = None
        while True:
            resp = request_with_retry(
                session, "GET", FINDER_URL, rate_limiter=rate_limiter,
                params={
                    "sortBy": "-releaseDate", "productType": "games",
                    "releaseYearMin": y, "releaseYearMax": y,
                    "offset": offset, "limit": CATALOG_PAGE_SIZE,
                },
            )
            if resp.status_code >= 400:
                # 400 here means we hit an unexpected server-side cap —
                # surface it loudly rather than silently truncating the year.
                raise RuntimeError(
                    f"Metacritic finder returned {resp.status_code} for year {y} offset {offset}: {resp.text[:200]}"
                )
            data = resp.json().get("data") or {}
            items = data.get("items") or []
            year_total = data.get("totalResults")
            for item in items:
                parsed = parse_finder_item(item)
                if parsed is None:
                    n_errors += 1
                    continue
                upsert_stg_metacritic_catalog(conn, parsed)
                n_rows += 1
            conn.commit()
            offset += CATALOG_PAGE_SIZE
            if not items or (year_total is not None and offset >= year_total):
                break
            if limit and n_rows >= limit:
                break
        print(f"  ...year {y}: {year_total} catalog rows ({n_rows} total so far)", flush=True)
        if use_cursor and not (limit and n_rows >= limit):
            set_cursor(conn, "metacritic", "catalog_year_done", y)
        if limit and n_rows >= limit:
            break

    if use_cursor and years and not limit:
        set_cursor(conn, "metacritic", "catalog_hwm", now_iso())

    return {
        "metacritic_catalog_rows": n_rows,
        "metacritic_catalog_parse_errors": n_errors,
        "metacritic_catalog_years": f"{years[0]}..{years[-1]}" if years else "none (cursor complete)",
    }


def refresh_metacritic(
    conn: sqlite3.Connection,
    config: Config,
    limit: int | None = None,
    year: int | None = None,
    thin_only: bool = False,
) -> dict:
    """Refresh known, already-vetted Metacritic slugs (accepted crosswalk).

    Discovery of *new* Metacritic slugs (for games without one yet) is a
    later-phase concern — Phase 2 only refreshes what's already linked.

    `thin_only` (2026-07-19): restrict to slugs this composer-detail fetch
    has never actually reached — i.e. rows still carrying only what the
    catalog/finder enumeration wrote (see parse_finder_item/
    upsert_stg_metacritic_catalog: finder rows never carry `platforms`).
    Lets the first full backfill after residual admission (tens of
    thousands of newly-accepted slugs, most already finder-thin) skip
    anything a prior run of this same function already detailed.
    """
    rate_limiter = RateLimiter(config.get("rate_limits", "metacritic", default=0.8))
    session = get_session()

    query = """
        SELECT cw.source_id AS slug, g.first_released
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        WHERE cw.source = 'metacritic' AND cw.status = 'accepted'
    """
    params: list = []
    if thin_only:
        query += " AND cw.source_id IN (SELECT slug FROM stg_metacritic WHERE platforms IS NULL)"
    if year:
        query += " AND substr(g.first_released, 1, 4) = ?"
        params.append(str(year))
    query += " ORDER BY cw.source_id"
    if limit:
        query += " LIMIT ?"
        params.append(limit)

    targets = conn.execute(query, params).fetchall()

    n_ok = n_not_found = n_error = 0
    for i, t in enumerate(targets, start=1):
        slug = t["slug"]
        try:
            parsed = fetch_one(session, rate_limiter, slug)
        except Exception:
            n_error += 1
            continue
        if parsed is None:
            n_not_found += 1
            continue
        upsert_stg_metacritic(conn, parsed)
        n_ok += 1
        if i % 100 == 0:
            conn.commit()
            print(f"  ...{i}/{len(targets)} Metacritic games refreshed so far", flush=True)

    conn.commit()
    return {
        "metacritic_refreshed": n_ok,
        "metacritic_not_found": n_not_found,
        "metacritic_errors": n_error,
        "metacritic_total_considered": len(targets),
    }
