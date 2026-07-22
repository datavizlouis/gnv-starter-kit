"""One-time rebuild reset for the from-scratch IGDB golden set (2026-07-18).

Retires the legacy-seeded canonical layer: after backing up the whole DB and
salvaging the hand-vetted IGDB<->Metacritic/HLTB link pairs into
`legacy_links`, it clears `games`, `crosswalk`, the fact tables, field locks
and the on-disk review queue. All `stg_*` staging tables and fetch cursors
are kept — 370k IGDB rows and 19k Wikidata rows are reusable as-is.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path


def extract_legacy_links(conn: sqlite3.Connection) -> int:
    """Join each legacy game's accepted IGDB crosswalk against its accepted
    Metacritic/HLTB crosswalks -> (igdb_id, source, source_id) pairs. These
    URLs were hand-vetted in the legacy workbook (seeded at confidence 1.0),
    so the pairs are trustworthy even though the legacy rows themselves are
    being retired."""
    cur = conn.execute(
        """
        INSERT OR REPLACE INTO legacy_links (igdb_id, source, source_id, legacy_gnv_id)
        SELECT CAST(ci.source_id AS INTEGER), co.source, co.source_id, g.legacy_gnv_id
        FROM crosswalk ci
        JOIN crosswalk co ON co.game_uid = ci.game_uid
            AND co.source IN ('metacritic', 'hltb') AND co.status = 'accepted'
        JOIN games g ON g.game_uid = ci.game_uid
        WHERE ci.source = 'igdb' AND ci.status = 'accepted'
        """
    )
    return cur.rowcount


def run_rebuild_reset(
    conn: sqlite3.Connection,
    db_path: Path,
    backups_dir: Path,
    review_queue_path: Path,
) -> dict:
    stats: dict = {}

    # 1. Full DB backup (VACUUM INTO is transactionally consistent even with
    #    WAL, unlike a raw file copy).
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%dT%H%M%S")
    backup_path = backups_dir / f"{db_path.stem}_prereset_{stamp}{db_path.suffix}"
    print(f"Backing up {db_path.name} -> {backup_path} (may take a minute)...", flush=True)
    conn.execute("VACUUM INTO ?", (str(backup_path),))
    stats["backup_path"] = str(backup_path)

    # 2. Salvage the verified link pairs before the crosswalk is cleared.
    n_links = extract_legacy_links(conn)
    stats["legacy_links_extracted"] = n_links
    for source in ("metacritic", "hltb"):
        stats[f"legacy_links_{source}"] = conn.execute(
            "SELECT COUNT(*) FROM legacy_links WHERE source = ?", (source,)
        ).fetchone()[0]

    # 3. Clear the canonical layer. Staging + fetch_state are kept.
    for table in (
        "games",
        "crosswalk",
        "field_locks",
        "title_index",
        "fact_popularity",
        "fact_playtime",
        "fact_steam_sentiment",
        "discovery_pool",
        "residual_pool",
    ):
        n = conn.execute(f"DELETE FROM {table}").rowcount
        stats[f"cleared_{table}"] = n
    conn.execute("DELETE FROM sqlite_sequence WHERE name = 'games'")
    conn.execute("DELETE FROM meta WHERE key IN ('next_gnv_seq', 'golden_set_built_at')")
    conn.commit()

    # 4. The review queue on disk refers to cleared crosswalk rows.
    if review_queue_path.exists():
        review_queue_path.unlink()
        stats["review_queue_deleted"] = str(review_queue_path)

    return stats
