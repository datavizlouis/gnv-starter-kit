"""Write the 4-sheet GNV Masterlist.xlsx from SQLite + emit a run report."""

from __future__ import annotations

import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

GAME_DETAILS_COLUMNS = [
    "GNV_ID",
    "GAME_TITLE",
    "FIRST_RELEASED",
    "IGDB_ID",
    "URL_IGDB",
    "URL_YOUTUBE",
    "URL_WIKIPEDIA",
    "URL_METACRITIC",
    "URL_HLTB",
    "URL_STEAMID",
    "GAME_SYNOPSIS",
    "ESRB_RATING",
    "PLATFORM_LIST",
    "PLATFORM_COUNT",
    "DEVELOPER",
    "PUBLISHER",
    "GENRE",
]

# One row per scored (kept) game, keyed by GNV_ID -- joins directly back to
# GAME_DETAILS. Critic and user metrics are each independently sourced from
# whichever of Metacritic/IGDB has more reviews for that specific metric (see
# scripts.merge.merge_popularity_facts), so SCORE_META_SOURCE and
# SCORE_USER_SOURCE can differ on the same row.
POPULARITY_COLUMNS = [
    "GNV_ID",
    "THUMBNAIL",
    "MUSTPLAY_FLAG",
    "SCORE_META",
    "NO_OF_CRITIC_REVIEWS",
    "SCORE_META_SOURCE",
    "SCORE_USER",
    "NO_OF_USER_REVIEWS",
    "SCORE_USER_SOURCE",
]

PLAYTIME_COLUMNS = [
    "GNV_ID",
    "PLAYTIME_MAIN",
    "PLAYTIME_MAIN_COUNT",
    "PLAYTIME_EXTRA",
    "PLAYTIME_EXTRA_COUNT",
    "PLAYTIME_FULL",
    "PLAYTIME_FULL_COUNT",
    "PLAYTIME_AVG",
    "PLAYTIME_AVG_COUNT",
    "PLAYTIME_COOP",
    "PLAYTIME_COOP_COUNT",
    "PLAYTIME_MP",
    "PLAYTIME_MP_COUNT",
]

STEAM_SENTIMENT_COLUMNS = [
    "GNV_ID",
    "STEAM_SENTIMENT",
    "STEAM_REVIEWS",
    "STEAM_POSITIVE_REVIEWS",
    "STEAM_NEGATIVE_REVIEWS",
]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def build_game_details_frame(conn: sqlite3.Connection) -> pd.DataFrame:
    rows = conn.execute(
        """
        SELECT
            COALESCE(gnv_id, legacy_gnv_id) AS GNV_ID,
            game_title AS GAME_TITLE,
            first_released AS FIRST_RELEASED,
            igdb_id AS IGDB_ID,
            url_igdb AS URL_IGDB,
            url_youtube AS URL_YOUTUBE,
            url_wikipedia AS URL_WIKIPEDIA,
            url_metacritic AS URL_METACRITIC,
            url_hltb AS URL_HLTB,
            url_steamid AS URL_STEAMID,
            game_synopsis AS GAME_SYNOPSIS,
            esrb_rating AS ESRB_RATING,
            platform_list AS PLATFORM_LIST,
            platform_count AS PLATFORM_COUNT,
            developer AS DEVELOPER,
            publisher AS PUBLISHER,
            genre AS GENRE
        FROM games
        WHERE gnv_id IS NOT NULL OR build_status IS NULL
        ORDER BY GNV_ID
        """
    ).fetchall()
    df = pd.DataFrame([dict(r) for r in rows], columns=GAME_DETAILS_COLUMNS)
    if not df.empty:
        df["FIRST_RELEASED"] = pd.to_datetime(df["FIRST_RELEASED"], errors="coerce")
        df["PLATFORM_COUNT"] = df["PLATFORM_COUNT"].astype("Int64")
        df["IGDB_ID"] = df["IGDB_ID"].astype("Int64")
    return df


def build_popularity_frame(conn: sqlite3.Connection) -> pd.DataFrame:
    rows = conn.execute(
        """
        SELECT
            COALESCE(g.gnv_id, g.legacy_gnv_id) AS GNV_ID,
            fp.thumbnail AS THUMBNAIL,
            fp.mustplay_flag AS MUSTPLAY_FLAG,
            fp.score_meta AS SCORE_META,
            fp.no_of_critic_reviews AS NO_OF_CRITIC_REVIEWS,
            fp.score_meta_source AS SCORE_META_SOURCE,
            fp.score_user AS SCORE_USER,
            fp.no_of_user_reviews AS NO_OF_USER_REVIEWS,
            fp.score_user_source AS SCORE_USER_SOURCE
        FROM fact_popularity fp
        JOIN games g ON g.game_uid = fp.game_uid
        WHERE g.gnv_id IS NOT NULL OR g.build_status IS NULL
        ORDER BY GNV_ID
        """
    ).fetchall()
    df = pd.DataFrame([dict(r) for r in rows], columns=POPULARITY_COLUMNS)
    if not df.empty:
        df["MUSTPLAY_FLAG"] = df["MUSTPLAY_FLAG"].astype("Int64").astype("boolean")
        for col in ("SCORE_META", "NO_OF_CRITIC_REVIEWS", "NO_OF_USER_REVIEWS"):
            df[col] = df[col].astype("Int64")
    return df


def build_playtime_frame(conn: sqlite3.Connection) -> pd.DataFrame:
    rows = conn.execute(
        """
        SELECT
            COALESCE(g.gnv_id, g.legacy_gnv_id) AS GNV_ID,
            fp.playtime_main AS PLAYTIME_MAIN, fp.playtime_main_count AS PLAYTIME_MAIN_COUNT,
            fp.playtime_extra AS PLAYTIME_EXTRA, fp.playtime_extra_count AS PLAYTIME_EXTRA_COUNT,
            fp.playtime_full AS PLAYTIME_FULL, fp.playtime_full_count AS PLAYTIME_FULL_COUNT,
            fp.playtime_avg AS PLAYTIME_AVG, fp.playtime_avg_count AS PLAYTIME_AVG_COUNT,
            fp.playtime_coop AS PLAYTIME_COOP, fp.playtime_coop_count AS PLAYTIME_COOP_COUNT,
            fp.playtime_mp AS PLAYTIME_MP, fp.playtime_mp_count AS PLAYTIME_MP_COUNT
        FROM fact_playtime fp
        JOIN games g ON g.game_uid = fp.game_uid
        WHERE g.gnv_id IS NOT NULL OR g.build_status IS NULL
        ORDER BY GNV_ID
        """
    ).fetchall()
    df = pd.DataFrame([dict(r) for r in rows], columns=PLAYTIME_COLUMNS)
    if not df.empty:
        for col in (
            "PLAYTIME_MAIN_COUNT", "PLAYTIME_EXTRA_COUNT", "PLAYTIME_FULL_COUNT", "PLAYTIME_AVG_COUNT",
            "PLAYTIME_COOP_COUNT", "PLAYTIME_MP_COUNT",
        ):
            df[col] = df[col].astype("Int64")
    return df


def build_steam_sentiment_frame(conn: sqlite3.Connection) -> pd.DataFrame:
    rows = conn.execute(
        """
        SELECT
            COALESCE(g.gnv_id, g.legacy_gnv_id) AS GNV_ID,
            fss.steam_sentiment AS STEAM_SENTIMENT,
            fss.steam_reviews AS STEAM_REVIEWS,
            fss.steam_positive_reviews AS STEAM_POSITIVE_REVIEWS,
            fss.steam_negative_reviews AS STEAM_NEGATIVE_REVIEWS
        FROM fact_steam_sentiment fss
        JOIN games g ON g.game_uid = fss.game_uid
        WHERE g.gnv_id IS NOT NULL OR g.build_status IS NULL
        ORDER BY GNV_ID
        """
    ).fetchall()
    df = pd.DataFrame([dict(r) for r in rows], columns=STEAM_SENTIMENT_COLUMNS)
    if not df.empty:
        for col in ("STEAM_REVIEWS", "STEAM_POSITIVE_REVIEWS", "STEAM_NEGATIVE_REVIEWS"):
            df[col] = df[col].astype("Int64")
    return df


def backup_existing(output_path: Path, backups_dir: Path) -> Path | None:
    if not output_path.exists():
        return None
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%dT%H%M%S")
    dest = backups_dir / f"{output_path.stem}_{stamp}{output_path.suffix}"
    shutil.copy2(output_path, dest)
    return dest


def _disable_accidental_formulas(writer: pd.ExcelWriter) -> None:
    """Source text (game synopses, titles) can legitimately start with "="
    (e.g. a synopsis using "=SECTION=" headers) -- openpyxl's cell.value
    setter treats any string starting with "=" as a formula regardless of
    whether the rest parses as one, writing it into the XML as a formula
    cell. Excel then can't evaluate the "formula" (it's just English text)
    and silently strips it on open ("Removed Records: Formula from
    /xl/worksheets/sheetN.xml"), losing that cell's content entirely.
    Force every such cell back to a plain string type post-write so the
    literal text (leading "=" included) is preserved as data, not code."""
    for ws in writer.sheets.values():
        for row in ws.iter_rows():
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"


def export_workbook(
    conn: sqlite3.Connection,
    output_path: Path,
    backups_dir: Path,
) -> dict:
    game_details = build_game_details_frame(conn)
    popularity = build_popularity_frame(conn)
    playtime = build_playtime_frame(conn)
    steam_sentiment = build_steam_sentiment_frame(conn)

    backup_path = backup_existing(output_path, backups_dir)

    tmp_path = output_path.with_suffix(".tmp.xlsx")
    try:
        with pd.ExcelWriter(tmp_path, engine="openpyxl") as writer:
            game_details.to_excel(writer, sheet_name="GAME_DETAILS", index=False)
            popularity.to_excel(writer, sheet_name="POPULARITY", index=False)
            playtime.to_excel(writer, sheet_name="PLAYTIME", index=False)
            steam_sentiment.to_excel(writer, sheet_name="STEAM_SENTIMENT", index=False)
            _disable_accidental_formulas(writer)
    except PermissionError as e:
        raise PermissionError(
            f"Could not write {tmp_path} — is '{output_path.name}' open in Excel? Close it and retry."
        ) from e

    try:
        tmp_path.replace(output_path)
    except PermissionError as e:
        raise PermissionError(
            f"Could not replace {output_path} — is it open in Excel? Close it and retry. "
            f"The freshly built workbook is at {tmp_path} in the meantime."
        ) from e

    return {
        "game_details_rows": len(game_details),
        "popularity_rows": len(popularity),
        "playtime_rows": len(playtime),
        "steam_sentiment_rows": len(steam_sentiment),
        "backup_path": str(backup_path) if backup_path else None,
        "exported_at": _now_iso(),
    }


def write_run_report(reports_dir: Path, stats: dict, extra_lines: list[str] | None = None) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    path = reports_dir / f"run_{stamp}.md"
    lines = [f"# GNV pipeline run — {stats.get('exported_at', _now_iso())}", ""]
    for k, v in stats.items():
        lines.append(f"- **{k}**: {v}")
    if extra_lines:
        lines.append("")
        lines.extend(extra_lines)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
