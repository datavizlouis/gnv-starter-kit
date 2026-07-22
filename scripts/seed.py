"""One-time import: legacy GNV Masterlist.xlsx -> SQLite staging + canonical seed.

The existing workbook's URLs are hand-vetted, so they become ground-truth
crosswalk entries (method='seed_url', confidence=1.0, accepted). Every
seeded `games` row starts as a 1:1 copy of a legacy row (origin='seed',
gnv_id=NULL) — the golden-set build (Phase 4) later merges/drops/rekeys
these according to the row-identity rules.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from scripts.normalize import norm_legacy_platforms

UTC_NOW = lambda: datetime.now(timezone.utc).isoformat()

# Lockable GAME_DETAILS fields: manual/seeded values here are never silently
# overwritten by the pipeline (see field_locks table).
LOCKABLE_FIELDS = [
    "game_title",
    "first_released",
    "game_synopsis",
    "esrb_rating",
    "developer",
    "publisher",
    "genre",
]

_MC_SLUG_RE = re.compile(r"metacritic\.com/game/(?:[^/]+/)?([^/?#]+)/?$", re.IGNORECASE)
_HLTB_ID_RE = re.compile(r"howlongtobeat\.com/game(?:\.php\?id=|/)(\d+)", re.IGNORECASE)


def parse_metacritic_slug(url: str | None) -> str | None:
    """Handle both legacy '/game/{platform}/{slug}' and new '/game/{slug}' URL eras."""
    if not url or not isinstance(url, str):
        return None
    m = _MC_SLUG_RE.search(url.strip())
    return m.group(1) if m else None


def parse_hltb_id(url: str | None) -> str | None:
    if not url or not isinstance(url, str):
        return None
    m = _HLTB_ID_RE.search(url.strip())
    return m.group(1) if m else None


def _clean(v):
    if pd.isna(v):
        return None
    return v


def _bool_to_int(v) -> int | None:
    if pd.isna(v):
        return None
    return 1 if bool(v) else 0


def _date_to_iso(v) -> str | None:
    if pd.isna(v):
        return None
    if isinstance(v, str):
        return v
    return pd.Timestamp(v).date().isoformat()


def _platform_list_and_count(platform_long: str | None) -> tuple[str | None, int]:
    platforms = norm_legacy_platforms(platform_long)
    if not platforms:
        return None, 0
    return "|".join(platforms), len(platforms)


def load_legacy_workbook(xlsx_path: Path) -> dict[str, pd.DataFrame]:
    xl = pd.ExcelFile(xlsx_path)
    return {
        "masterlist": xl.parse("MASTERLIST"),
        "fact_metascore": xl.parse("FACT_METASCORE"),
        "fact_playtime": xl.parse("FACT_PLAYTIME"),
    }


def seed_stg_legacy(conn: sqlite3.Connection, masterlist: pd.DataFrame) -> int:
    fetched_at = UTC_NOW()
    rows = []
    for _, r in masterlist.iterrows():
        rows.append(
            (
                r["GNV_ID"],
                _clean(r["GAME_TITLE"]),
                _date_to_iso(r["FIRST_RELEASED"]),
                _clean(r["URL_WIKIPEDIA"]),
                _clean(r["URL_METACRITIC"]),
                _clean(r["URL_HLTB"]),
                _clean(r["GAME_SYNOPSIS"]),
                _clean(r["ESRB_RATING"]),
                _clean(r["PLATFORM_LONG"]),
                _bool_to_int(r["PLATFORM_FLAG_PC"]),
                _bool_to_int(r["PLATFORM_FLAG_NSW"]),
                _bool_to_int(r["PLATFORM_FLAG_HANDHELD"]),
                _bool_to_int(r["PLATFORM_FLAG_PS"]),
                _bool_to_int(r["PLATFORM_FLAG_XB"]),
                _bool_to_int(r["PLATFORM_FLAG_CONSOLE"]),
                _bool_to_int(r["PLATFORM_FLAG_MOBILE"]),
                _clean(r["DEVELOPER"]),
                _clean(r["PUBLISHER"]),
                _clean(r["GENRE_LONG"]),
                _clean(r["GENRE_MAIN"]),
                _clean(r["GENRE_SUB"]),
                _clean(r["MECHANIC"]),
                fetched_at,
            )
        )
    conn.executemany(
        """
        INSERT INTO stg_legacy (
            legacy_gnv_id, game_title, first_released, url_wikipedia, url_metacritic,
            url_hltb, game_synopsis, esrb_rating, platform_long,
            platform_flag_pc, platform_flag_nsw, platform_flag_handheld, platform_flag_ps,
            platform_flag_xb, platform_flag_console, platform_flag_mobile,
            developer, publisher, genre_long, genre_main, genre_sub, mechanic, fetched_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(legacy_gnv_id) DO NOTHING
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def seed_fact_popularity(conn: sqlite3.Connection, fact_metascore: pd.DataFrame) -> int:
    now = UTC_NOW()
    rows = []
    for _, r in fact_metascore.iterrows():
        link = _clean(r["METACRITIC_LINK"])
        if link is None:
            continue
        rows.append(
            (
                link,
                _clean(r["THUMBNAIL_BIG"]),
                _bool_to_int(r["MUSTPLAY_FLAG"]),
                _clean(r["SCORE_META"]),
                _clean(r["NO_OF_REVIEWS_CRITICS"]),
                _clean(r["SCORE_USER"]),
                _clean(r["NO_OF_REVIEWS_USERS"]),
                now,
            )
        )
    conn.executemany(
        """
        INSERT INTO fact_popularity (
            url_metacritic, thumbnail, mustplay_flag, score_meta,
            no_of_critic_reviews, score_user, no_of_user_reviews, updated_at
        ) VALUES (?,?,?,?,?,?,?,?)
        ON CONFLICT(url_metacritic) DO UPDATE SET
            thumbnail=excluded.thumbnail, mustplay_flag=excluded.mustplay_flag,
            score_meta=excluded.score_meta, no_of_critic_reviews=excluded.no_of_critic_reviews,
            score_user=excluded.score_user, no_of_user_reviews=excluded.no_of_user_reviews,
            updated_at=excluded.updated_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def seed_fact_playtime(conn: sqlite3.Connection, fact_playtime: pd.DataFrame) -> int:
    now = UTC_NOW()
    rows = []
    for _, r in fact_playtime.iterrows():
        link = _clean(r["HLTB_LINK"])
        if link is None:
            continue
        rows.append(
            (
                link,
                _clean(r["MAINSTORY_AVG"]),
                _clean(r["EXTRA_AVG"]),
                _clean(r["COMPLETIONIST_AVG"]),
                _clean(r["ALLSTYLES_AVG"]),
                now,
            )
        )
    conn.executemany(
        """
        INSERT INTO fact_playtime (
            url_hltb, playtime_main, playtime_extra, playtime_full, playtime_avg, updated_at
        ) VALUES (?,?,?,?,?,?)
        ON CONFLICT(url_hltb) DO UPDATE SET
            playtime_main=excluded.playtime_main, playtime_extra=excluded.playtime_extra,
            playtime_full=excluded.playtime_full, playtime_avg=excluded.playtime_avg,
            updated_at=excluded.updated_at
        """,
        rows,
    )
    conn.commit()
    return len(rows)


def seed_games_and_crosswalk(conn: sqlite3.Connection) -> int:
    """Create one `games` row per stg_legacy row (1:1, pre-build), plus vetted
    crosswalk entries for Metacritic/HLTB parsed from the seeded URLs."""
    now = UTC_NOW()
    legacy_rows = conn.execute("SELECT * FROM stg_legacy").fetchall()
    count = 0
    for r in legacy_rows:
        platform_list, platform_count = _platform_list_and_count(r["platform_long"])
        genre = r["genre_main"]
        cur = conn.execute(
            """
            INSERT INTO games (
                legacy_gnv_id, game_title, first_released, url_wikipedia, url_metacritic,
                url_hltb, game_synopsis, esrb_rating, platform_list, platform_count,
                developer, publisher, genre, origin, created_at, updated_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'seed',?,?)
            """,
            (
                r["legacy_gnv_id"],
                r["game_title"],
                r["first_released"],
                r["url_wikipedia"],
                r["url_metacritic"],
                r["url_hltb"],
                r["game_synopsis"],
                r["esrb_rating"],
                platform_list,
                platform_count,
                r["developer"],
                r["publisher"],
                genre,
                now,
                now,
            ),
        )
        game_uid = cur.lastrowid
        count += 1

        for field_name, value in [
            ("game_title", r["game_title"]),
            ("first_released", r["first_released"]),
            ("game_synopsis", r["game_synopsis"]),
            ("esrb_rating", r["esrb_rating"]),
            ("developer", r["developer"]),
            ("publisher", r["publisher"]),
            ("genre", genre),
        ]:
            if value is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO field_locks (game_uid, field) VALUES (?, ?)",
                    (game_uid, field_name),
                )

        mc_slug = parse_metacritic_slug(r["url_metacritic"])
        if mc_slug:
            conn.execute(
                """
                INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at)
                VALUES (?, 'metacritic', ?, 'accepted', 1.0, 'seed_url', ?)
                ON CONFLICT(source, source_id) DO NOTHING
                """,
                (game_uid, mc_slug, now),
            )

        hltb_id = parse_hltb_id(r["url_hltb"])
        if hltb_id:
            conn.execute(
                """
                INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at)
                VALUES (?, 'hltb', ?, 'accepted', 1.0, 'seed_url', ?)
                ON CONFLICT(source, source_id) DO NOTHING
                """,
                (game_uid, hltb_id, now),
            )

    conn.commit()
    return count


def set_next_gnv_seq_placeholder(conn: sqlite3.Connection) -> None:
    """Informational only pre-build: golden-set build recomputes this from
    scratch (sequential 1..N ordered by FIRST_RELEASED)."""
    from scripts.db import set_meta

    set_meta(conn, "next_gnv_seq", 1)
    set_meta(conn, "seeded_at", UTC_NOW())


def run_seed(conn: sqlite3.Connection, xlsx_path: Path) -> dict:
    sheets = load_legacy_workbook(xlsx_path)
    n_legacy = seed_stg_legacy(conn, sheets["masterlist"])
    n_pop = seed_fact_popularity(conn, sheets["fact_metascore"])
    n_play = seed_fact_playtime(conn, sheets["fact_playtime"])
    n_games = seed_games_and_crosswalk(conn)
    set_next_gnv_seq_placeholder(conn)
    return {
        "stg_legacy_rows": n_legacy,
        "fact_popularity_rows": n_pop,
        "fact_playtime_rows": n_play,
        "games_rows": n_games,
    }
