"""SQLite schema + connection helpers. Plain sqlite3, no ORM."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 3

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- ============ CANONICAL ============
CREATE TABLE IF NOT EXISTS games (
    game_uid        INTEGER PRIMARY KEY AUTOINCREMENT,
    gnv_id          TEXT UNIQUE,                 -- 'GNV_ID_00000001'; NULL until golden-set build assigns it
    legacy_gnv_id   TEXT,                         -- old-format ID this row descends from, if any (traceability)
    game_title      TEXT NOT NULL,
    first_released  TEXT,                         -- ISO date, earliest street date across sources/platforms
    igdb_id         INTEGER,                      -- numeric IGDB game id, from the accepted igdb crosswalk
    url_igdb        TEXT,                         -- https://www.igdb.com/games/{slug}
    url_youtube     TEXT,
    url_wikipedia   TEXT,
    url_metacritic  TEXT,
    url_hltb        TEXT,
    url_steamid     TEXT,
    game_synopsis   TEXT,
    esrb_rating     TEXT,
    platform_list   TEXT,                         -- '|'-separated
    platform_count  INTEGER,
    developer       TEXT,                         -- '|'-separated, alphabetical
    publisher       TEXT,                         -- '|'-separated, alphabetical
    genre           TEXT,                          -- '|'-separated, alphabetical
    editions        TEXT,                          -- '|'-separated edition names collapsed into this row
    origin          TEXT NOT NULL DEFAULT 'seed',  -- 'seed' | 'discovery'
    build_status    TEXT,                          -- NULL=not yet built, 'kept','dropped','collapsed'
    build_reason    TEXT,                          -- human-readable explanation (audit trail)
    collapsed_into_uid INTEGER,                    -- target game_uid if build_status='collapsed'
    created_at      TEXT,
    updated_at      TEXT
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Fields locked against pipeline overwrite (seeded manual values). Composite key.
CREATE TABLE IF NOT EXISTS field_locks (
    game_uid INTEGER NOT NULL,
    field    TEXT NOT NULL,
    PRIMARY KEY (game_uid, field)
);

-- ============ CROSSWALK ============
CREATE TABLE IF NOT EXISTS crosswalk (
    game_uid    INTEGER NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('metacritic','hltb','wikidata','igdb','steam')),
    source_id   TEXT NOT NULL,                    -- mc slug, hltb id, QID, igdb id, steam appid
    status      TEXT NOT NULL CHECK (status IN ('accepted','rejected','pending')),
    confidence  REAL,
    method      TEXT,                              -- 'seed_url','igdb_external','exact_norm','fuzzy_auto','human','human_rejected'
    decided_at  TEXT,
    UNIQUE (source, source_id)
    -- NOTE: no blanket UNIQUE(game_uid, source) — a game may legitimately
    -- collect several *pending* proposals from different source entities
    -- (e.g. two different IGDB rows both proposing the same GNV game as
    -- their best match); the partial unique index below only enforces
    -- "at most one accepted link per (game, source)".
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_crosswalk_accepted
    ON crosswalk(game_uid, source) WHERE status = 'accepted';
-- Non-partial companion index (2026-07-21): the partial index above only
-- covers status='accepted' lookups. Any query filtering by game_uid+source
-- across multiple statuses (e.g. discover_hltb's "no accepted OR pending
-- link yet" check) can't use it and falls back to a full table scan at
-- masterlist scale (100k+ games x 400k+ crosswalk rows) -- this is what
-- made discover_hltb's target-selection query take minutes to even start.
CREATE INDEX IF NOT EXISTS ix_crosswalk_game_source_status ON crosswalk(game_uid, source, status);

-- ============ STAGING ============
CREATE TABLE IF NOT EXISTS stg_legacy (
    legacy_gnv_id TEXT PRIMARY KEY,
    game_title TEXT,
    first_released TEXT,
    url_wikipedia TEXT,
    url_metacritic TEXT,
    url_hltb TEXT,
    game_synopsis TEXT,
    esrb_rating TEXT,
    platform_long TEXT,
    platform_flag_pc INTEGER,
    platform_flag_nsw INTEGER,
    platform_flag_handheld INTEGER,
    platform_flag_ps INTEGER,
    platform_flag_xb INTEGER,
    platform_flag_console INTEGER,
    platform_flag_mobile INTEGER,
    developer TEXT,
    publisher TEXT,
    genre_long TEXT,
    genre_main TEXT,
    genre_sub TEXT,
    mechanic TEXT,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS stg_igdb (
    igdb_id INTEGER PRIMARY KEY,
    name TEXT,
    slug TEXT,                           -- IGDB's URL slug: https://www.igdb.com/games/{slug}
    url TEXT,                            -- IGDB's own canonical game URL (preferred over constructing from slug)
    category INTEGER,                    -- IGDB game_type: 0=main_game,1=dlc_addon,2=expansion,3=bundle,4=standalone_expansion,5=mod,6=episode,7=season,8=remake,9=remaster,10=expanded_game,11=port,12=fork,13=pack,14=update
    parent_igdb_id INTEGER,              -- IGDB `parent_game` — the base game for ports/DLC/editions (reliable relational link, not fuzzy-matched)
    first_release_date TEXT,
    platforms TEXT,
    genres TEXT,
    summary TEXT,
    developer TEXT,
    publisher TEXT,
    steam_appid TEXT,
    wikipedia_url TEXT,
    esrb TEXT,
    cover_url TEXT,
    trailer_youtube_id TEXT,
    rating REAL,                         -- IGDB user rating, 0-100
    rating_count INTEGER,
    aggregated_rating REAL,              -- IGDB external-critic rating, 0-100
    aggregated_rating_count INTEGER,
    total_rating REAL,
    total_rating_count INTEGER,
    hypes INTEGER,
    igdb_updated_at INTEGER,
    raw_json TEXT,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS stg_wikidata (
    qid TEXT PRIMARY KEY,
    title TEXT,
    pub_date TEXT,
    platforms TEXT,
    genres TEXT,
    developer TEXT,
    publisher TEXT,
    enwiki_title TEXT,
    steam_appid TEXT,
    raw_json TEXT,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS stg_metacritic (
    slug TEXT PRIMARY KEY,
    title TEXT,
    release_date TEXT,
    platforms TEXT,
    score_meta INTEGER,
    n_critic_reviews INTEGER,
    score_user REAL,
    n_user_reviews INTEGER,
    mustplay INTEGER,
    thumb_small TEXT,
    thumb_big TEXT,
    description TEXT,
    esrb TEXT,
    developer TEXT,
    publisher TEXT,
    genres TEXT,
    url TEXT,
    raw_json TEXT,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS stg_hltb (
    hltb_id INTEGER PRIMARY KEY,
    title TEXT,
    release_year INTEGER,
    platforms TEXT,
    main_avg REAL,
    main_count INTEGER,
    extra_avg REAL,
    extra_count INTEGER,
    comp_avg REAL,
    comp_count INTEGER,
    allstyles_avg REAL,
    allstyles_count INTEGER,
    coop_avg REAL,
    coop_count INTEGER,
    mp_avg REAL,
    mp_count INTEGER,
    url TEXT,
    raw_json TEXT,
    fetched_at TEXT
);

CREATE TABLE IF NOT EXISTS stg_steam (
    appid INTEGER PRIMARY KEY,
    name TEXT,
    type TEXT,                           -- 'game','dlc','bundle', etc (from appdetails)
    release_date TEXT,
    developers TEXT,
    publishers TEXT,
    genres TEXT,
    short_description TEXT,
    total_reviews INTEGER,
    review_score_desc TEXT,
    seen_in_applist_at TEXT,
    appdetails_fetched_at TEXT,
    appreviews_fetched_at TEXT,
    raw_json TEXT
);

-- ============ FACTS (mirror export sheets) ============
-- Keyed by game_uid (GNV_ID) now that build assigns one. Metacritic and IGDB
-- are considered independently per metric (critic score+count, user
-- score+count): whichever side has the higher review count for that metric
-- wins it, so a game can carry e.g. Metacritic's user score alongside IGDB's
-- critic score in the same row. must_play always comes from Metacritic (IGDB
-- has no editorial equivalent) and is FALSE for IGDB-only games.
CREATE TABLE IF NOT EXISTS fact_popularity (
    game_uid INTEGER PRIMARY KEY REFERENCES games(game_uid),
    thumbnail TEXT,
    mustplay_flag INTEGER,
    score_meta INTEGER,
    no_of_critic_reviews INTEGER,
    score_meta_source TEXT,       -- 'metacritic' | 'igdb'
    score_user REAL,
    no_of_user_reviews INTEGER,
    score_user_source TEXT,       -- 'metacritic' | 'igdb'
    updated_at TEXT
);

-- Keyed by game_uid (GNV_ID), matching fact_popularity/fact_steam_sentiment's
-- 2026-07-21 move away from URL-keyed join columns. Each of the 4 original
-- averages gains its own submission count (confidence/sample-size signal),
-- plus co-op and multiplayer time as a distinct signal from single-player
-- length -- all already present in the HLTB payload we fetch.
CREATE TABLE IF NOT EXISTS fact_playtime (
    game_uid INTEGER PRIMARY KEY REFERENCES games(game_uid),
    playtime_main REAL,
    playtime_main_count INTEGER,
    playtime_extra REAL,
    playtime_extra_count INTEGER,
    playtime_full REAL,
    playtime_full_count INTEGER,
    playtime_avg REAL,
    playtime_avg_count INTEGER,
    playtime_coop REAL,
    playtime_coop_count INTEGER,
    playtime_mp REAL,
    playtime_mp_count INTEGER,
    updated_at TEXT
);

-- Keyed by game_uid (GNV_ID), matching fact_popularity's 2026-07-21 move
-- away from URL-keyed join columns.
CREATE TABLE IF NOT EXISTS fact_steam_sentiment (
    game_uid INTEGER PRIMARY KEY REFERENCES games(game_uid),
    steam_sentiment TEXT,
    steam_reviews INTEGER,
    steam_positive_reviews INTEGER,
    steam_negative_reviews INTEGER,
    updated_at TEXT
);

-- ============ DISCOVERY (from-scratch IGDB golden set) ============
-- One row per IGDB main-family entry considered for admission. Gate columns
-- record which quality gates the entry passes (Metacritic presence OR
-- Wikidata/Wikipedia entry OR >= steam_min_reviews Steam reviews); admission
-- creates the `games` row and stamps admitted_game_uid.
CREATE TABLE IF NOT EXISTS discovery_pool (
    igdb_id INTEGER PRIMARY KEY,
    name TEXT,
    year INTEGER,                        -- best available year (IGDB > Metacritic > Wikidata)
    category INTEGER,
    steam_appid TEXT,
    gate_metacritic_slug TEXT,
    gate_metacritic_status TEXT,         -- 'accepted' | 'pending' (ambiguous fuzzy match, report-only)
    gate_metacritic_confidence REAL,
    gate_wikidata_qid TEXT,
    gate_wikidata_status TEXT,
    gate_wikidata_confidence REAL,
    gate_steam_reviews INTEGER,          -- total_reviews from stg_steam appreviews
    gates TEXT,                          -- '|'-joined passed gates: metacritic|wikidata|steam
    eligible INTEGER,                    -- 1 = passes category + year + >=1 gate
    exclude_reason TEXT,                 -- 'no_date' | 'pre_min_year' | 'no_gate' (report visibility)
    admitted_game_uid INTEGER,           -- set on admission; NULL = not admitted
    hltb_search_attempted_at TEXT,       -- stamp so HLTB title-search misses aren't retried every run
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_pool_steam ON discovery_pool(steam_appid);

-- Verified IGDB<->Metacritic/HLTB link pairs salvaged from the retired legacy
-- workbook's hand-vetted URLs (via the legacy games' accepted crosswalks),
-- extracted by `scripts rebuild-reset` before the crosswalk table is cleared.
CREATE TABLE IF NOT EXISTS legacy_links (
    igdb_id INTEGER NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('metacritic','hltb')),
    source_id TEXT NOT NULL,
    legacy_gnv_id TEXT,
    PRIMARY KEY (igdb_id, source)
);

-- ============ RESIDUALS (sets 2-4 not matched onto the IGDB pool) ============
-- Built AFTER pool admission from scored MC slugs / enwiki-paged QIDs / Steam
-- catalog appids that never claimed (or were claimed onto) a pool row. The
-- process_residuals() cascade classifies each row; only 'new_row' cluster
-- heads become their own `games` row (origin='metacritic'/'wikidata'/'steam').
CREATE TABLE IF NOT EXISTS residual_pool (
    source        TEXT NOT NULL CHECK (source IN ('metacritic','wikidata','steam')),
    source_id     TEXT NOT NULL,          -- slug | qid | appid
    title TEXT, year INTEGER,
    status TEXT,                          -- matched_existing|pending_review|clustered|new_row|human_confirmed_new|excluded
    exclude_reason TEXT,                  -- bundle_keyword|cosmetic_keyword|edition_of_existing|near_dup_of_answered|possible_year_skew_dup|no_date|pre_min_year|type_not_game
    matched_game_uid INTEGER,             -- set for matched_existing AND pending_review (candidate target)
    confidence REAL,
    cluster_source TEXT, cluster_source_id TEXT,
    admitted_game_uid INTEGER, updated_at TEXT,
    PRIMARY KEY (source, source_id)
);
CREATE INDEX IF NOT EXISTS ix_residual_status ON residual_pool(status);

-- Durable human overrides for build classification (2026-07-21): a manual
-- duplicate-review decision (drop or collapse-into) that classify_games()
-- must check BEFORE its own automated category/type/suffix heuristics --
-- same "human decision survives re-runs" pattern as residual_pool's
-- human_confirmed_new status. Without this, a re-run of `scripts build` would
-- silently re-admit a manually-rejected duplicate the automated heuristic
-- has no way to recognize (e.g. two distinct IGDB entries with the exact
-- same title, no parent_igdb_id link, no bad category).
CREATE TABLE IF NOT EXISTS human_review (
    game_uid    INTEGER PRIMARY KEY,
    action      TEXT NOT NULL CHECK (action IN ('drop','collapse')),
    target_uid  INTEGER,                  -- set when action='collapse'
    reason      TEXT,
    decided_at  TEXT
);

-- ============ OPERATIONAL ============
CREATE TABLE IF NOT EXISTS fetch_state (
    source TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT,
    updated_at TEXT,
    PRIMARY KEY (source, key)
);

CREATE TABLE IF NOT EXISTS runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT,
    finished_at TEXT,
    command TEXT,
    stats_json TEXT
);

CREATE TABLE IF NOT EXISTS title_index (
    game_uid INTEGER NOT NULL,
    norm_key TEXT,
    edition_stripped_key TEXT,
    year INTEGER
);
CREATE INDEX IF NOT EXISTS ix_title_norm ON title_index(norm_key);
CREATE INDEX IF NOT EXISTS ix_title_stripped ON title_index(edition_stripped_key);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    # Multiple `scripts fetch` commands can legitimately run concurrently
    # (different hosts, e.g. a Steam sweep alongside a Metacritic crawl).
    # Fetch loops commit in batches of 100 rows, and at the slowest
    # configured rate limit (~1 req/s) that batch can keep a write
    # transaction open for close to 100s — so the busy timeout needs
    # comfortable margin above that, not SQLite's default of failing
    # instantly with "database is locked".
    conn = sqlite3.connect(db_path, timeout=180)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=180000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# Columns added after a table already shipped. SCHEMA_SQL's CREATE IF NOT
# EXISTS won't touch existing tables, so init_db reconciles them here with
# guarded ALTER TABLE ADD COLUMN (no-op when the column already exists).
_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("stg_igdb", "slug", "TEXT"),
    ("stg_igdb", "url", "TEXT"),
    ("stg_igdb", "rating", "REAL"),
    ("stg_igdb", "rating_count", "INTEGER"),
    ("stg_igdb", "aggregated_rating", "REAL"),
    ("stg_igdb", "aggregated_rating_count", "INTEGER"),
    ("stg_igdb", "total_rating", "REAL"),
    ("stg_igdb", "total_rating_count", "INTEGER"),
    ("stg_igdb", "hypes", "INTEGER"),
    ("games", "igdb_id", "INTEGER"),
    ("games", "url_igdb", "TEXT"),
    # Separate from `raw_json` (the appdetails payload) so the discovery
    # review-count sweep's writes never clobber a row's cached appdetails,
    # and vice versa when refresh_steam later fills in appdetails.
    ("stg_steam", "raw_json_reviews", "TEXT"),
    # HLTB-sourced time-to-beat data from IGDB's own game_time_to_beats
    # endpoint (seconds), used for the DLC content-length quality gate.
    ("stg_igdb", "time_to_beat_normally", "INTEGER"),
    ("stg_igdb", "time_to_beat_completely", "INTEGER"),
    ("stg_igdb", "time_to_beat_count", "INTEGER"),
    # HLTB title-search now targets `games` directly (igdb- AND residual-
    # origin rows alike), replacing discovery_pool.hltb_search_attempted_at
    # which only ever reached igdb-origin rows via admitted_game_uid.
    ("games", "hltb_search_attempted_at", "TEXT"),
    # Populated by both the live fetch (from json_content.profile_steam, when
    # present) and the bulk Kaggle-dump loader -- lets HLTB matching join on
    # an exact Steam appid instead of fuzzy title matching where possible.
    ("stg_hltb", "steam_appid", "INTEGER"),
    # POPULARITY thumbnail fallback chain gains a 3rd tier (Metacritic ->
    # IGDB -> Steam) for games with neither of the first two, 2026-07-21.
    ("stg_steam", "header_image", "TEXT"),
    # STEAM_SENTIMENT positive/negative counts -- already present in every
    # fetched appreviews payload's raw_json_reviews, just never extracted
    # into their own columns before now.
    ("stg_steam", "total_positive", "INTEGER"),
    ("stg_steam", "total_negative", "INTEGER"),
    # GAME_DETAILS platform coalescing gains a Steam source (windows/mac/linux
    # from appdetails), 2026-07-21.
    ("stg_steam", "platforms", "TEXT"),
    # PLAYTIME submission counts + co-op/multiplayer time, 2026-07-21 --
    # already present in the HLTB payload we fetch (both the live search
    # result and the bulk dump's raw CSV row), just never extracted before.
    ("stg_hltb", "main_count", "INTEGER"),
    ("stg_hltb", "extra_count", "INTEGER"),
    ("stg_hltb", "comp_count", "INTEGER"),
    ("stg_hltb", "allstyles_count", "INTEGER"),
    ("stg_hltb", "coop_avg", "REAL"),
    ("stg_hltb", "coop_count", "INTEGER"),
    ("stg_hltb", "mp_avg", "REAL"),
    ("stg_hltb", "mp_count", "INTEGER"),
]


def _apply_column_migrations(conn: sqlite3.Connection) -> list[str]:
    applied: list[str] = []
    for table, column, decl in _COLUMN_MIGRATIONS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if existing and column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            applied.append(f"{table}.{column}")
    return applied


# Tables whose shape changed beyond an added column (e.g. a different primary
# key) -- CREATE TABLE IF NOT EXISTS can't reconcile those, so an existing
# table missing the marker column is dropped and let CREATE TABLE recreate it
# fresh. Only ever used for tables that are 100% derived/regenerable (facts),
# never for anything holding hand-authored or fetched-and-uncached data.
_TABLE_REBUILDS: list[tuple[str, str]] = [
    # PK moved from url_metacritic to game_uid, and the single score_source
    # flag split into per-metric score_meta_source/score_user_source (Rule
    # 1/2 per-metric Metacritic-vs-IGDB precedence, 2026-07-21).
    ("fact_popularity", "game_uid"),
    # PK moved from url_steamid to game_uid, plus positive/negative review
    # counts (2026-07-21).
    ("fact_steam_sentiment", "game_uid"),
    # PK moved from url_hltb to game_uid, plus per-metric submission counts
    # and co-op/multiplayer time (2026-07-21).
    ("fact_playtime", "game_uid"),
]


def _apply_table_rebuilds(conn: sqlite3.Connection) -> list[str]:
    rebuilt: list[str] = []
    for table, required_column in _TABLE_REBUILDS:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if existing and required_column not in existing:
            conn.execute(f"DROP TABLE {table}")
            rebuilt.append(table)
    return rebuilt


def init_db(conn: sqlite3.Connection) -> None:
    rebuilt = _apply_table_rebuilds(conn)
    conn.executescript(SCHEMA_SQL)
    applied = _apply_column_migrations(conn)
    if rebuilt:
        print(f"Schema rebuilt (dropped + recreated, fully derived data): {', '.join(rebuilt)}")
    if applied:
        print(f"Schema migrations applied: {', '.join(applied)}")
    conn.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
    conn.commit()


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )
