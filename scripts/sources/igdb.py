"""IGDB fetcher: Twitch OAuth client-credentials + /games incremental pull.

IGDB is the matching backbone (Section 3.2 of PLAN.md) — its external_games
and websites fields give deterministic crosswalks to Steam and Wikipedia
before any fuzzy matching happens.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

from scripts.config import Config
from scripts.sources.base import RateLimiter, get_session, now_iso, request_with_retry, get_cursor, set_cursor

TOKEN_URL = "https://id.twitch.tv/oauth2/token"
GAMES_URL = "https://api.igdb.com/v4/games"
TIME_TO_BEATS_URL = "https://api.igdb.com/v4/game_time_to_beats"
TIME_TO_BEATS_BATCH_SIZE = 500

# IGDB game `game_type` enum (subset we care about for row-identity rules).
# NOTE: IGDB's docs/community references call this field `category`, but the
# live v4 API no longer returns that key at all — verified directly against
# the API that the working field name is `game_type` (same enum values).
# Likewise external_games.category -> external_games.external_game_source,
# websites.category -> websites.type, age_ratings.category/rating ->
# age_ratings.organization/rating_category. Requesting the old names doesn't
# error; IGDB just silently omits them, which is what originally masked this.
# IGDB's age_ratings.organization enum -- only ESRB (1) feeds ESRB_RATING;
# the other orgs' claims (PEGI, CERO, USK, GRAC, CLASS_IND, ACB) are region
# ratings, not ESRB, and are dropped here (still recoverable from raw_json).
_ESRB_ORGANIZATION_ID = 1

# IGDB's age_ratings.rating_category enum, ESRB slice only (organization=1) --
# verified live against IGDB's own /age_rating_categories reference endpoint
# (2026-07-22): ids 1-7 are RP/EC/E/E10+/T/M/AO in that order, and are stable
# per-organization ids, not something IGDB expects callers to look up per call.
_ESRB_RATING_LABELS = {1: "RP", 2: "EC", 3: "E", 4: "E10+", 5: "T", 6: "M", 7: "AO"}


def _esrb_label_from_age_ratings(age_ratings: list[dict] | None) -> str | None:
    """Extract the ESRB label (e.g. "M") from IGDB's age_ratings array.

    age_ratings is multi-organization (ESRB, PEGI, CERO, ...) -- naively
    JSON-dumping the whole array into ESRB_RATING produced garbage like
    '[{"id": 100014, "organization": 3, "rating_category": 13}]' for games
    with no ESRB entry but a CERO/PEGI/etc one. Filter to organization=1.
    """
    for r in age_ratings or []:
        if r.get("organization") == _ESRB_ORGANIZATION_ID:
            label = _ESRB_RATING_LABELS.get(r.get("rating_category"))
            if label:
                return label
    return None


CATEGORY_MAIN_GAME = 0
CATEGORY_DLC_ADDON = 1
CATEGORY_EXPANSION = 2
CATEGORY_BUNDLE = 3
CATEGORY_STANDALONE_EXPANSION = 4
CATEGORY_MOD = 5
CATEGORY_EPISODE = 6
CATEGORY_SEASON = 7
CATEGORY_REMAKE = 8
CATEGORY_REMASTER = 9
CATEGORY_EXPANDED_GAME = 10
CATEGORY_PORT = 11
CATEGORY_FORK = 12
CATEGORY_PACK = 13
CATEGORY_UPDATE = 14

CATEGORY_NAMES = {
    0: "main_game", 1: "dlc_addon", 2: "expansion", 3: "bundle",
    4: "standalone_expansion", 5: "mod", 6: "episode", 7: "season",
    8: "remake", 9: "remaster", 10: "expanded_game", 11: "port",
    12: "fork", 13: "pack", 14: "update",
}

# Row-identity groupings shared by match.py (category-conflict reconciliation)
# and build.py (golden-set row-identity rules) — defined once here to avoid
# a circular import between those two modules.
#
# Dropped outright — not a distinct game for our purposes.
DROP_CATEGORIES = {
    CATEGORY_BUNDLE, CATEGORY_MOD, CATEGORY_SEASON, CATEGORY_PACK, CATEGORY_UPDATE,
}
# Collapsed into their IGDB parent_game (if that parent is one of our games).
# expanded_game (10) is here, not in KEEP — live evidence shows it's used
# for edition/SKU repackagings ("Special Edition", "Anniversary Edition"),
# not substantively different remasters.
COLLAPSE_CATEGORIES = {CATEGORY_PORT, CATEGORY_EXPANDED_GAME}
# Kept as their own row — genuinely distinct games. dlc_addon/expansion/
# episode moved here from DROP_CATEGORIES (2026-07-19 decision): expansions
# ("Warcraft III: The Frozen Throne") and episodes (each Telltale chapter)
# can be substantial standalone content, and admission-worthy DLC is
# filtered upstream by discover.py's own gates (own quality signal OR a
# corroborated time-to-beat estimate, minus a cosmetic-content keyword
# exclusion) before it ever reaches `games` — by the time a row with one of
# these categories exists here, it was already deliberately let in.
KEEP_CATEGORIES = {
    CATEGORY_MAIN_GAME, CATEGORY_STANDALONE_EXPANSION, CATEGORY_REMAKE,
    CATEGORY_REMASTER, CATEGORY_FORK, CATEGORY_DLC_ADDON, CATEGORY_EXPANSION,
    CATEGORY_EPISODE,
}

# IGDB website `type` enum (verified live; subset used here).
WEBSITE_CATEGORY_WIKIPEDIA = 3
WEBSITE_CATEGORY_STEAM = 13

# IGDB external_games `external_game_source` enum (verified live).
EXTERNAL_GAME_SOURCE_STEAM = 1

FIELDS = (
    "id,name,slug,url,game_type,parent_game,first_release_date,"
    "platforms.name,genres.name,summary,"
    "involved_companies.company.name,involved_companies.developer,involved_companies.publisher,"
    "external_games.external_game_source,external_games.uid,"
    "websites.type,websites.url,"
    "age_ratings.organization,age_ratings.rating_category,"
    "cover.url,videos.video_id,videos.name,"
    "rating,rating_count,aggregated_rating,aggregated_rating_count,"
    "total_rating,total_rating_count,hypes,"
    "updated_at"
)

PAGE_SIZE = 500


def get_access_token(client_id: str, client_secret: str) -> str:
    import requests

    resp = requests.post(
        TOKEN_URL,
        params={
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "client_credentials",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def _steam_appid_from_external_games(external_games: list[dict] | None) -> str | None:
    if not external_games:
        return None
    for eg in external_games:
        if eg.get("external_game_source") == EXTERNAL_GAME_SOURCE_STEAM:
            return str(eg.get("uid"))
    return None


def _wikipedia_url_from_websites(websites: list[dict] | None) -> str | None:
    if not websites:
        return None
    for w in websites:
        if w.get("type") == WEBSITE_CATEGORY_WIKIPEDIA:
            return w.get("url")
    return None


def _steam_url_from_websites(websites: list[dict] | None) -> str | None:
    if not websites:
        return None
    for w in websites:
        if w.get("type") == WEBSITE_CATEGORY_STEAM:
            return w.get("url")
    return None


def _developer_publisher(involved_companies: list[dict] | None) -> tuple[str | None, str | None]:
    if not involved_companies:
        return None, None
    devs, pubs = [], []
    for ic in involved_companies:
        name = (ic.get("company") or {}).get("name")
        if not name:
            continue
        if ic.get("developer"):
            devs.append(name)
        if ic.get("publisher"):
            pubs.append(name)
    dev = "|".join(sorted(set(devs))) if devs else None
    pub = "|".join(sorted(set(pubs))) if pubs else None
    return dev, pub


def _first_trailer_video_id(videos: list[dict] | None) -> str | None:
    if not videos:
        return None
    for v in videos:
        name = (v.get("name") or "").casefold()
        if "trailer" in name and v.get("video_id"):
            return v["video_id"]
    for v in videos:
        if v.get("video_id"):
            return v["video_id"]
    return None


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _unix_to_iso_date(ts: int | None) -> str | None:
    """Some IGDB rows carry corrupt/out-of-range timestamps; `fromtimestamp`
    raises OSError on Windows for those (its valid range is narrower than
    Linux's). Pure timedelta arithmetic avoids the platform-specific C call,
    and out-of-range values are treated as an unknown release date rather
    than aborting the whole fetch."""
    if ts is None:
        return None
    try:
        return (_EPOCH + timedelta(seconds=ts)).date().isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def parse_igdb_game(g: dict) -> dict:
    # A few IGDB platform names (e.g. "Xbox Series X|S") use "|" as part of
    # their own official branding, which collides with our "|" list-join
    # delimiter and would silently split one platform into two bogus
    # tokens. Swap to "/" (the form normalize.py's platform vocabulary
    # already treats as the canonical combined-SKU name) before joining.
    platforms = "|".join(
        p["name"].replace("|", "/") for p in (g.get("platforms") or []) if p.get("name")
    )
    genres = "|".join(x["name"] for x in (g.get("genres") or []) if x.get("name"))
    developer, publisher = _developer_publisher(g.get("involved_companies"))
    steam_appid = _steam_appid_from_external_games(g.get("external_games"))
    wikipedia_url = _wikipedia_url_from_websites(g.get("websites"))
    trailer_id = _first_trailer_video_id(g.get("videos"))
    cover = g.get("cover") or {}
    cover_url = cover.get("url")
    if cover_url and cover_url.startswith("//"):
        cover_url = "https:" + cover_url

    return {
        "igdb_id": g["id"],
        "name": g.get("name"),
        "slug": g.get("slug"),
        "url": g.get("url"),
        # IGDB omits `game_type` from the response entirely when it equals the
        # schema default (0 = main_game) — treat missing as main_game.
        "category": g.get("game_type", CATEGORY_MAIN_GAME),
        "parent_igdb_id": g.get("parent_game"),
        "first_release_date": _unix_to_iso_date(g.get("first_release_date")),
        "platforms": platforms or None,
        "genres": genres or None,
        "summary": g.get("summary"),
        "developer": developer,
        "publisher": publisher,
        "steam_appid": steam_appid,
        "wikipedia_url": wikipedia_url,
        "esrb": _esrb_label_from_age_ratings(g.get("age_ratings")),
        "cover_url": cover_url,
        "trailer_youtube_id": trailer_id,
        "rating": g.get("rating"),
        "rating_count": g.get("rating_count"),
        "aggregated_rating": g.get("aggregated_rating"),
        "aggregated_rating_count": g.get("aggregated_rating_count"),
        "total_rating": g.get("total_rating"),
        "total_rating_count": g.get("total_rating_count"),
        "hypes": g.get("hypes"),
        "igdb_updated_at": g.get("updated_at"),
        "raw_json": json.dumps(g),
        "fetched_at": now_iso(),
    }


def upsert_stg_igdb(conn: sqlite3.Connection, games: list[dict]) -> None:
    conn.executemany(
        """
        INSERT INTO stg_igdb (
            igdb_id, name, slug, url, category, parent_igdb_id, first_release_date, platforms, genres, summary,
            developer, publisher, steam_appid, wikipedia_url, esrb, cover_url,
            trailer_youtube_id, rating, rating_count, aggregated_rating, aggregated_rating_count,
            total_rating, total_rating_count, hypes, igdb_updated_at, raw_json, fetched_at
        ) VALUES (
            :igdb_id, :name, :slug, :url, :category, :parent_igdb_id, :first_release_date, :platforms, :genres, :summary,
            :developer, :publisher, :steam_appid, :wikipedia_url, :esrb, :cover_url,
            :trailer_youtube_id, :rating, :rating_count, :aggregated_rating, :aggregated_rating_count,
            :total_rating, :total_rating_count, :hypes, :igdb_updated_at, :raw_json, :fetched_at
        )
        ON CONFLICT(igdb_id) DO UPDATE SET
            name=excluded.name, slug=excluded.slug, url=excluded.url, category=excluded.category, parent_igdb_id=excluded.parent_igdb_id,
            first_release_date=excluded.first_release_date, platforms=excluded.platforms,
            genres=excluded.genres, summary=excluded.summary, developer=excluded.developer,
            publisher=excluded.publisher, steam_appid=excluded.steam_appid,
            wikipedia_url=excluded.wikipedia_url, esrb=excluded.esrb, cover_url=excluded.cover_url,
            trailer_youtube_id=excluded.trailer_youtube_id,
            rating=excluded.rating, rating_count=excluded.rating_count,
            aggregated_rating=excluded.aggregated_rating, aggregated_rating_count=excluded.aggregated_rating_count,
            total_rating=excluded.total_rating, total_rating_count=excluded.total_rating_count,
            hypes=excluded.hypes, igdb_updated_at=excluded.igdb_updated_at,
            raw_json=excluded.raw_json, fetched_at=excluded.fetched_at
        """,
        games,
    )
    conn.commit()


def fetch_igdb(
    conn: sqlite3.Connection,
    config: Config,
    full: bool = False,
    year: int | None = None,
    limit: int | None = None,
) -> dict:
    client_id = config.secrets.igdb_client_id
    client_secret = config.secrets.igdb_client_secret
    if not client_id or not client_secret:
        raise RuntimeError("IGDB_CLIENT_ID / IGDB_CLIENT_SECRET not set in .env")

    token = get_access_token(client_id, client_secret)
    session = get_session(
        {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    )
    rate_limiter = RateLimiter(config.get("rate_limits", "igdb", default=3.5))

    cursor = None if full else get_cursor(conn, "igdb", "last_updated_at")
    where_clauses = []
    if cursor:
        where_clauses.append(f"updated_at > {int(cursor)}")
    if year:
        start = int(datetime(year, 1, 1, tzinfo=timezone.utc).timestamp())
        end = int(datetime(year + 1, 1, 1, tzinfo=timezone.utc).timestamp())
        where_clauses.append(f"first_release_date >= {start} & first_release_date < {end}")

    where = " & ".join(where_clauses) if where_clauses else None

    total_fetched = 0
    max_updated_at = int(cursor) if cursor else 0
    offset = 0
    page_size = min(PAGE_SIZE, limit) if limit else PAGE_SIZE

    while True:
        body_lines = [f"fields {FIELDS};"]
        if where:
            body_lines.append(f"where {where};")
        body_lines.append("sort updated_at asc;")
        body_lines.append(f"limit {page_size};")
        body_lines.append(f"offset {offset};")
        body = "\n".join(body_lines)

        resp = request_with_retry(
            session, "POST", GAMES_URL, rate_limiter=rate_limiter, data=body
        )
        resp.raise_for_status()
        page = resp.json()
        if not page:
            break

        parsed = [parse_igdb_game(g) for g in page]
        upsert_stg_igdb(conn, parsed)
        total_fetched += len(parsed)
        max_updated_at = max(max_updated_at, *(g.get("updated_at") or 0 for g in page))

        if total_fetched % (page_size * 10) == 0:
            print(f"  ...{total_fetched} IGDB games fetched so far", flush=True)

        if limit and total_fetched >= limit:
            break
        if len(page) < page_size:
            break
        offset += page_size

    # Only persist the cursor for complete pulls — a --limit dry run only saw
    # a partial slice and must not advance the incremental watermark.
    if max_updated_at and limit is None:
        set_cursor(conn, "igdb", "last_updated_at", max_updated_at)

    return {"igdb_fetched": total_fetched, "cursor": max_updated_at}


def fetch_time_to_beats(conn: sqlite3.Connection, config: Config, igdb_ids: list[int]) -> dict:
    """Pull IGDB's own HLTB-sourced `game_time_to_beats` data (seconds) for a
    specific list of igdb_ids — used for the DLC content-length quality gate
    (discover.py). Scoped to just the ids the caller needs (dlc_addon pool
    rows), not a full-catalog pull: this data is sparse and only meaningful
    for that one gate today."""
    client_id = config.secrets.igdb_client_id
    client_secret = config.secrets.igdb_client_secret
    if not client_id or not client_secret:
        raise RuntimeError("IGDB_CLIENT_ID / IGDB_CLIENT_SECRET not set in .env")

    token = get_access_token(client_id, client_secret)
    session = get_session(
        {"Client-ID": client_id, "Authorization": f"Bearer {token}", "Accept": "application/json"}
    )
    rate_limiter = RateLimiter(config.get("rate_limits", "igdb", default=3.5))

    n_rows = 0
    n_found = 0
    for i in range(0, len(igdb_ids), TIME_TO_BEATS_BATCH_SIZE):
        batch = igdb_ids[i : i + TIME_TO_BEATS_BATCH_SIZE]
        ids_clause = ",".join(str(x) for x in batch)
        body = f"fields game_id,normally,completely,count; where game_id = ({ids_clause}); limit {TIME_TO_BEATS_BATCH_SIZE};"
        resp = request_with_retry(session, "POST", TIME_TO_BEATS_URL, rate_limiter=rate_limiter, data=body)
        resp.raise_for_status()
        page = resp.json()
        for entry in page:
            conn.execute(
                """
                UPDATE stg_igdb SET time_to_beat_normally=?, time_to_beat_completely=?, time_to_beat_count=?
                WHERE igdb_id=?
                """,
                (entry.get("normally"), entry.get("completely"), entry.get("count"), entry["game_id"]),
            )
            n_found += 1
        n_rows += len(batch)
        conn.commit()
        print(f"  ...{n_rows}/{len(igdb_ids)} DLC ids checked for time-to-beat data so far", flush=True)

    return {"time_to_beat_ids_checked": n_rows, "time_to_beat_rows_found": n_found}
