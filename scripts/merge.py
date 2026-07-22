"""Merge refreshed source data into the canonical tables.

Phase 2 scope: the two fact tables (POPULARITY, PLAYTIME) are always-
refreshed — no precedence rules needed, just copy the latest fetch in,
keyed by the game's existing url_metacritic/url_hltb. Field-precedence
rules for the `games` table itself (locked-once-set vs fill-if-null vs
platform-additive) are a Phase 4/5 concern, added here later.
"""

from __future__ import annotations

import re
import sqlite3

from scripts.sources.base import now_iso

# Steam's appreviews endpoint doesn't assign a real sentiment label below 10
# total reviews -- review_score_desc is literally "N user reviews" (N 1-9)
# instead. Treated as "Mixed" here rather than surfaced verbatim.
_STEAM_LOW_REVIEW_COUNT_RE = re.compile(r"^\d+ user reviews?$")


def _normalize_steam_sentiment(review_score_desc: str | None) -> str | None:
    if review_score_desc and _STEAM_LOW_REVIEW_COUNT_RE.match(review_score_desc):
        return "Mixed"
    return review_score_desc


_MUSTPLAY_MIN_SCORE = 90
_MUSTPLAY_MIN_CRITIC_REVIEWS = 15


def _is_mustplay(score_meta, n_critic_reviews) -> bool:
    """Metacritic's own published criterion for the "Must-Play" badge:
    Metascore >= 90 with >= 15 critic reviews. Verified live against 12
    real games spanning every boundary (score exactly 90, 15 vs 14 critic
    reviews, high score with too few reviews) -- all 12 matched the actual
    mustPlay flag from Metacritic's detail endpoint, so this is computed
    directly from data we already have (score_meta/n_critic_reviews are
    present even in the thin catalog-enumeration rows) instead of requiring
    a ~79k-row, ~33-hour composer-detail re-fetch just for this flag."""
    return score_meta is not None and n_critic_reviews is not None \
        and score_meta >= _MUSTPLAY_MIN_SCORE and n_critic_reviews >= _MUSTPLAY_MIN_CRITIC_REVIEWS


def _pick_popularity_metric(
    mc_score, mc_count, igdb_score, igdb_count, mc_present: bool, igdb_present: bool,
) -> tuple:
    """One metric (critic or user), scored+counted independently: if both
    sides actually have a score+count pair, the side with more reviews wins
    (Metacritic wins ties); otherwise whichever single side has it is used.
    A count of exactly 0 (IGDB reports this — sometimes even with a nonzero
    score attached, which is meaningless with no reviews behind it) counts
    as no data, same as a NULL count. Returns (score, count, source | None)."""
    mc_has = mc_present and mc_score is not None and mc_count is not None and mc_count > 0
    igdb_has = igdb_present and igdb_score is not None and igdb_count is not None and igdb_count > 0

    if mc_has and igdb_has:
        if igdb_count > mc_count:
            return igdb_score, igdb_count, "igdb"
        return mc_score, mc_count, "metacritic"
    if mc_has:
        return mc_score, mc_count, "metacritic"
    if igdb_has:
        return igdb_score, igdb_count, "igdb"
    return None, None, None


def merge_popularity_facts(conn: sqlite3.Connection) -> int:
    """POPULARITY, one row per kept game (game_uid), combining Metacritic and
    IGDB independently for the critic metric and the user metric:

    - Only one source present -> that source's score+count for both metrics;
      IGDB-only games get MUSTPLAY_FLAG=False (IGDB has no equivalent flag).
    - Both present -> for each metric separately, the source with more
      reviews wins (so a game can end up with e.g. Metacritic's user score
      alongside IGDB's critic score); MUSTPLAY_FLAG always comes from
      Metacritic's own critic score/review count when Metacritic is present
      (see _is_mustplay), regardless of which source won SCORE_META.

    IGDB's 0-100 aggregated_rating/rating are normalized to Metacritic's
    scales (critic stays 0-100 rounded to int; user becomes 0-10, one
    decimal) before comparison so the two sources' scores are comparable.

    THUMBNAIL falls back Metacritic -> IGDB -> Steam header image (Steam
    plays no part in the score/mustplay rules -- it's a last-resort image
    source only, for games whose Metacritic/IGDB rows carry no image).
    """
    rows = conn.execute(
        """
        SELECT
            g.game_uid,
            (cm.source_id IS NOT NULL) AS mc_present, sm.thumb_big AS mc_thumb,
            sm.score_meta AS mc_score_meta, sm.n_critic_reviews AS mc_n_critic,
            sm.score_user AS mc_score_user, sm.n_user_reviews AS mc_n_user,
            (g.igdb_id IS NOT NULL) AS igdb_present, si.cover_url AS igdb_thumb,
            si.aggregated_rating AS igdb_score_meta_raw, si.aggregated_rating_count AS igdb_n_critic,
            si.rating AS igdb_score_user_raw, si.rating_count AS igdb_n_user,
            ss.header_image AS steam_thumb
        FROM games g
        LEFT JOIN crosswalk cm ON cm.game_uid = g.game_uid AND cm.source = 'metacritic' AND cm.status = 'accepted'
        LEFT JOIN stg_metacritic sm ON sm.slug = cm.source_id
        LEFT JOIN stg_igdb si ON si.igdb_id = g.igdb_id
        LEFT JOIN crosswalk cs ON cs.game_uid = g.game_uid AND cs.source = 'steam' AND cs.status = 'accepted'
        LEFT JOIN stg_steam ss ON ss.appid = CAST(cs.source_id AS INTEGER)
        WHERE COALESCE(g.build_status, 'kept') = 'kept'
        """
    ).fetchall()

    now = now_iso()
    n_written = 0
    for r in rows:
        mc_present, igdb_present = bool(r["mc_present"]), bool(r["igdb_present"])
        if not mc_present and not igdb_present:
            continue

        igdb_score_meta = round(r["igdb_score_meta_raw"]) if r["igdb_score_meta_raw"] is not None else None
        igdb_score_user = round(r["igdb_score_user_raw"] / 10.0, 1) if r["igdb_score_user_raw"] is not None else None

        score_meta, no_of_critic_reviews, score_meta_source = _pick_popularity_metric(
            r["mc_score_meta"], r["mc_n_critic"], igdb_score_meta, r["igdb_n_critic"], mc_present, igdb_present,
        )
        score_user, no_of_user_reviews, score_user_source = _pick_popularity_metric(
            r["mc_score_user"], r["mc_n_user"], igdb_score_user, r["igdb_n_user"], mc_present, igdb_present,
        )
        mustplay_flag = int(mc_present and _is_mustplay(r["mc_score_meta"], r["mc_n_critic"]))
        thumbnail = r["mc_thumb"] or r["igdb_thumb"] or r["steam_thumb"]

        conn.execute(
            """
            INSERT INTO fact_popularity (
                game_uid, thumbnail, mustplay_flag, score_meta, no_of_critic_reviews, score_meta_source,
                score_user, no_of_user_reviews, score_user_source, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_uid) DO UPDATE SET
                thumbnail=excluded.thumbnail, mustplay_flag=excluded.mustplay_flag,
                score_meta=excluded.score_meta, no_of_critic_reviews=excluded.no_of_critic_reviews,
                score_meta_source=excluded.score_meta_source, score_user=excluded.score_user,
                no_of_user_reviews=excluded.no_of_user_reviews, score_user_source=excluded.score_user_source,
                updated_at=excluded.updated_at
            """,
            (r["game_uid"], thumbnail, mustplay_flag, score_meta, no_of_critic_reviews, score_meta_source,
             score_user, no_of_user_reviews, score_user_source, now),
        )
        n_written += 1

    conn.commit()
    return n_written


def merge_playtime_facts(conn: sqlite3.Connection) -> int:
    """PLAYTIME, one row per kept game (game_uid) with an accepted HLTB link.
    Each of the 4 averages carries its own submission count alongside it (a
    confidence/sample-size signal); co-op and multiplayer time are a distinct
    signal from single-player length. All already present in the HLTB
    payload we fetch (live search result or the bulk dump's raw CSV row)."""
    rows = conn.execute(
        """
        SELECT g.game_uid, sh.main_avg, sh.main_count, sh.extra_avg, sh.extra_count,
               sh.comp_avg, sh.comp_count, sh.allstyles_avg, sh.allstyles_count,
               sh.coop_avg, sh.coop_count, sh.mp_avg, sh.mp_count
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        JOIN stg_hltb sh ON sh.hltb_id = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'hltb' AND cw.status = 'accepted'
          AND COALESCE(g.build_status, 'kept') = 'kept'
        """
    ).fetchall()

    now = now_iso()
    for r in rows:
        conn.execute(
            """
            INSERT INTO fact_playtime (
                game_uid, playtime_main, playtime_main_count, playtime_extra, playtime_extra_count,
                playtime_full, playtime_full_count, playtime_avg, playtime_avg_count,
                playtime_coop, playtime_coop_count, playtime_mp, playtime_mp_count, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_uid) DO UPDATE SET
                playtime_main=excluded.playtime_main, playtime_main_count=excluded.playtime_main_count,
                playtime_extra=excluded.playtime_extra, playtime_extra_count=excluded.playtime_extra_count,
                playtime_full=excluded.playtime_full, playtime_full_count=excluded.playtime_full_count,
                playtime_avg=excluded.playtime_avg, playtime_avg_count=excluded.playtime_avg_count,
                playtime_coop=excluded.playtime_coop, playtime_coop_count=excluded.playtime_coop_count,
                playtime_mp=excluded.playtime_mp, playtime_mp_count=excluded.playtime_mp_count,
                updated_at=excluded.updated_at
            """,
            (
                r["game_uid"], r["main_avg"], r["main_count"], r["extra_avg"], r["extra_count"],
                r["comp_avg"], r["comp_count"], r["allstyles_avg"], r["allstyles_count"],
                r["coop_avg"], r["coop_count"], r["mp_avg"], r["mp_count"], now,
            ),
        )
    conn.commit()
    return len(rows)


def fill_steam_urls(conn: sqlite3.Connection) -> int:
    """Set games.url_steamid from accepted Steam crosswalk links (fill-if-null
    per PLAN.md — never overwrites an existing value)."""
    rows = conn.execute(
        """
        SELECT g.game_uid, cw.source_id AS appid
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        WHERE cw.source = 'steam' AND cw.status = 'accepted' AND g.url_steamid IS NULL
        """
    ).fetchall()

    now = now_iso()
    for r in rows:
        url = f"https://store.steampowered.com/app/{r['appid']}"
        conn.execute(
            "UPDATE games SET url_steamid = ?, updated_at = ? WHERE game_uid = ?",
            (url, now, r["game_uid"]),
        )
    conn.commit()
    return len(rows)


def merge_steam_sentiment_facts(conn: sqlite3.Connection) -> int:
    """STEAM_SENTIMENT, one row per kept game (game_uid) with an accepted
    Steam link that has been review-swept."""
    rows = conn.execute(
        """
        SELECT g.game_uid, ss.review_score_desc, ss.total_reviews, ss.total_positive, ss.total_negative
        FROM crosswalk cw
        JOIN games g ON g.game_uid = cw.game_uid
        JOIN stg_steam ss ON ss.appid = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'steam' AND cw.status = 'accepted'
          AND COALESCE(g.build_status, 'kept') = 'kept'
          AND ss.total_reviews IS NOT NULL
        """
    ).fetchall()

    now = now_iso()
    for r in rows:
        conn.execute(
            """
            INSERT INTO fact_steam_sentiment (
                game_uid, steam_sentiment, steam_reviews, steam_positive_reviews, steam_negative_reviews, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_uid) DO UPDATE SET
                steam_sentiment=excluded.steam_sentiment, steam_reviews=excluded.steam_reviews,
                steam_positive_reviews=excluded.steam_positive_reviews,
                steam_negative_reviews=excluded.steam_negative_reviews,
                updated_at=excluded.updated_at
            """,
            (r["game_uid"], _normalize_steam_sentiment(r["review_score_desc"]), r["total_reviews"],
             r["total_positive"], r["total_negative"], now),
        )
    conn.commit()
    return len(rows)
