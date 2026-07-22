"""Discovery: the IGDB-spine pool + residual admission for the other three
golden sets (2026-07-19 union-of-four-golden-sets redesign — see
UNION_REBUILD_PLAN.md).

The pool is every IGDB game in one of the row-identity categories (config
[discovery] igdb_categories: main_game, dlc_addon, expansion, standalone_
expansion, episode, remake, remaster, expanded_game). Four quality gates
decide admission (any one suffices, except dlc_addon — see below):

- metacritic: a Metacritic page with a critic score OR a user score (either
  is real external corroboration; requiring both would exclude games like
  "Meccha Chameleon" that have user reviews but no aggregated critic score
  yet), matched either via the salvaged legacy link pairs (confidence 1.0)
  or fuzzy catalog matching via best-first assignment (assign_best_first in
  match.py — fixes the greedy slot-stealing bug where the first source row
  to claim an IGDB candidate in crawl order kept it forever).
- wikidata:   a Wikipedia/Wikidata presence — IGDB's own Wikipedia link, a
  Wikidata entity sharing the Steam appid (P1733), or a fuzzy Wikidata title
  match. A wiki page/QID anchors at most one pool row (_pick_page_winner);
  losers are marked 'shared_page', never a gate pass (e.g. "Code Vein:
  Deluxe Edition" no longer passes by riding the base game's article).
- steam:      >= [discovery] steam_min_reviews Steam user reviews (from the
  appreviews sweep in sources/steam.py) AND stg_steam.type is NULL, 'game',
  or 'unavailable' (a delisted-but-reviewed game still counts — IGDB's own
  category already vets this pool row's identity).
- igdb:       IGDB's own `rating` or `aggregated_rating` is non-null at all
  (own_rating_count threshold retired 2026-07-19 — coverage only grows:
  games that also clear Metacritic/Wikidata/Steam re-enter via those sets
  regardless of this gate).
- playtime (dlc_addon only): IGDB's game_time_to_beats data (HLTB-sourced)
  shows >= [discovery] dlc_min_hours of "normally" playtime from >=
  [discovery] dlc_min_submissions corroborating submissions. Sparse/noisy at
  low submission counts (verified live: a single-submission entry can be
  wildly inflated), hence the submission-count floor.

dlc_addon (category 1) is never blanket-admitted: it only passes via its own
metacritic/wikidata/steam/igdb gate (same bar as everything else) or the
playtime gate above, and a title matching [discovery] dlc_cosmetic_keywords
forces exclusion regardless (cosmetic content isn't "significant new
content" even with reviews on the base game's page). expansion/episode join
the pool unconditionally like main_game — they still need to clear one of
the gates like anything else, but aren't singled out with an extra bar the
way dlc_addon is (a Telltale episode or a Warcraft III expansion pack is
already understood to be substantial, standalone content).

`admit` creates one `games` row per eligible pool entry (origin='igdb') plus
its accepted crosswalks. Games IGDB never surfaced at all (Metacritic/
Wikidata/Steam entries with no IGDB candidate) are handled separately by the
residual-admission pipeline below (build_residual_pool / process_residuals /
admit_residuals) — build.py takes both over from there (row-identity rules,
consensus, GNV_ID assignment).
"""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from datetime import datetime

from rapidfuzz import fuzz

from scripts.config import Config
from scripts.match import (
    GamesIndex,
    _colon_prefix,
    _weights,
    _write_crosswalk,
    _year_from_iso,
    all_matches,
    assign_best_first,
    score_match,
)
from scripts.normalize import map_to_canonical_genre, norm_platforms, norm_title, split_pipe_or_comma, title_keys
from scripts.sources.base import now_iso
from scripts.sources.igdb import (
    CATEGORY_EPISODE,
    CATEGORY_EXPANDED_GAME,
    CATEGORY_EXPANSION,
    CATEGORY_MAIN_GAME,
    CATEGORY_NAMES,
    CATEGORY_REMAKE,
    CATEGORY_REMASTER,
    CATEGORY_STANDALONE_EXPANSION,
)
from scripts.sources.wikidata import extract_enwiki_title

CATEGORY_DLC_ADDON = 1

# main, dlc_addon(conditional), expansion, standalone_exp, episode, remake,
# remaster, expanded_game
DEFAULT_POOL_CATEGORIES = [0, 1, 2, 4, 6, 8, 9, 10]


def _pool_categories(config: Config) -> list[int]:
    return config.get("discovery", "igdb_categories", default=DEFAULT_POOL_CATEGORIES)


# ---------------------------------------------------------------------------
# Pool construction
# ---------------------------------------------------------------------------


def build_discovery_pool(conn: sqlite3.Connection, config: Config) -> dict:
    """(Re)populate discovery_pool from stg_igdb. Idempotent: existing gate
    results and admission stamps are preserved; only the descriptive columns
    are refreshed."""
    cats = _pool_categories(config)
    placeholders = ",".join("?" * len(cats))
    now = now_iso()
    cur = conn.execute(
        f"""
        INSERT INTO discovery_pool (igdb_id, name, year, category, steam_appid, updated_at)
        SELECT igdb_id, name, CAST(substr(first_release_date, 1, 4) AS INTEGER), category, steam_appid, ?
        FROM stg_igdb
        WHERE category IN ({placeholders}) AND name IS NOT NULL
        ON CONFLICT(igdb_id) DO UPDATE SET
            name=excluded.name,
            year=COALESCE(excluded.year, year),
            category=excluded.category,
            steam_appid=excluded.steam_appid,
            updated_at=excluded.updated_at
        """,
        [now, *cats],
    )
    # Entries that changed category out of the pool (IGDB recategorized) and
    # were never admitted are stale — remove them.
    removed = conn.execute(
        f"""
        DELETE FROM discovery_pool
        WHERE admitted_game_uid IS NULL
          AND igdb_id IN (
              SELECT dp.igdb_id FROM discovery_pool dp
              JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
              WHERE si.category NOT IN ({placeholders})
          )
        """,
        cats,
    ).rowcount
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM discovery_pool").fetchone()[0]
    return {"pool_rows": total, "pool_upserted": cur.rowcount, "pool_removed_stale": removed}


def _pool_index(conn: sqlite3.Connection, config: Config) -> GamesIndex:
    """Blocking index over the pool, keyed by igdb_id, for source->IGDB fuzzy
    matching. Reuses the exact same scorer/thresholds as legacy matching."""
    rows = conn.execute(
        """
        SELECT dp.igdb_id AS game_uid, dp.name AS game_title,
               si.first_release_date AS first_released,
               si.platforms AS platform_list, si.developer AS developer
        FROM discovery_pool dp
        JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
        """
    ).fetchall()
    return GamesIndex.from_rows((dict(r) for r in rows), config.edition_suffixes)


def _category_priority(category: int | None) -> int:
    """Lower = wins. Used to pick one winner among pool rows that share the
    same Wikipedia page or the same Wikidata P1733 Steam appid (2026-07-19
    decision: a wiki/QID page anchors at most one row)."""
    if category == CATEGORY_MAIN_GAME:
        return 0
    if category in (CATEGORY_REMAKE, CATEGORY_REMASTER, CATEGORY_STANDALONE_EXPANSION, CATEGORY_EXPANDED_GAME):
        return 1
    if category in (CATEGORY_EXPANSION, CATEGORY_EPISODE):
        return 2
    if category == CATEGORY_DLC_ADDON:
        return 3
    return 4


def _pick_page_winner(candidates: list[dict], page_title: str | None) -> int:
    """One winner among pool rows (each a dict with igdb_id/name/category/
    parent_igdb_id) all pointing at the same wiki page or QID: (a) exact
    norm_title match to the page's own title, else (b) category priority
    main_game > remake/remaster/standalone/expanded > expansion/episode >
    dlc, else (c) parent_igdb_id IS NULL, else (d) lowest igdb_id."""
    page_norm = norm_title(page_title) if page_title else None
    pool = candidates
    if page_norm:
        exact = [c for c in candidates if norm_title(c["name"]) == page_norm]
        if exact:
            pool = exact
    pool = sorted(
        pool,
        key=lambda c: (_category_priority(c["category"]), 0 if c["parent_igdb_id"] is None else 1, c["igdb_id"]),
    )
    return pool[0]["igdb_id"]


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------


def gate_metacritic(conn: sqlite3.Connection, config: Config, index: GamesIndex | None = None) -> dict:
    """Assign Metacritic slugs to pool rows: legacy link pairs first
    (confidence 1.0), then fuzzy matching of the enumerated catalog against
    the pool. Each slug goes to at most one pool row; ambiguous fuzzy matches
    are stored as 'pending' for report visibility and never count as a gate
    pass."""
    now = now_iso()

    n_legacy = conn.execute(
        """
        UPDATE discovery_pool SET
            gate_metacritic_slug = (SELECT ll.source_id FROM legacy_links ll
                                    WHERE ll.igdb_id = discovery_pool.igdb_id AND ll.source = 'metacritic'),
            gate_metacritic_status = 'accepted',
            gate_metacritic_confidence = 1.0,
            updated_at = ?
        WHERE gate_metacritic_status IS NULL
          AND EXISTS (SELECT 1 FROM legacy_links ll
                      WHERE ll.igdb_id = discovery_pool.igdb_id AND ll.source = 'metacritic')
        """,
        (now,),
    ).rowcount

    weights = _weights(config)
    suffixes = config.edition_suffixes
    if index is None:
        index = _pool_index(conn, config)

    taken_slugs = {
        r["gate_metacritic_slug"]
        for r in conn.execute(
            "SELECT gate_metacritic_slug FROM discovery_pool WHERE gate_metacritic_slug IS NOT NULL"
        )
    }
    # Pool rows that already have an accepted slug are answered; assign_best_
    # first uses this to make any competing proposal for the same igdb_id
    # advance to its own next-best candidate instead of being lost. Admitted
    # rows are included even without an accepted metacritic status (e.g.
    # admitted via a different gate) — once admitted, admit() has already
    # used this row's gate columns to write its crosswalk, so no later gate
    # pass may touch it again without the crosswalk silently drifting out
    # of sync.
    taken_igdb_ids = {
        r["igdb_id"]
        for r in conn.execute(
            "SELECT igdb_id FROM discovery_pool WHERE gate_metacritic_status = 'accepted' OR admitted_game_uid IS NOT NULL"
        )
    }

    mc_rows = conn.execute(
        "SELECT slug, title, release_date, platforms, developer FROM stg_metacritic WHERE title IS NOT NULL"
    ).fetchall()

    candidates_by_slug: dict[str, list[tuple[int, float]]] = {}
    n_no_candidates = 0
    for i, r in enumerate(mc_rows, start=1):
        if r["slug"] in taken_slugs:
            continue
        src_year = _year_from_iso(r["release_date"])
        src_platforms = norm_platforms(r["platforms"], sep="|") if r["platforms"] else None
        scored = all_matches(index, r["title"], src_year, src_platforms, r["developer"], suffixes, weights)
        if not scored:
            n_no_candidates += 1
        else:
            candidates_by_slug[r["slug"]] = scored
        if i % 20000 == 0:
            print(f"  ...{i}/{len(mc_rows)} Metacritic catalog rows scored so far", flush=True)

    accepted, pending, assign_stats = assign_best_first(
        candidates_by_slug, config, taken_uids=taken_igdb_ids, taken_source_ids=taken_slugs
    )

    for slug, igdb_id, score in accepted:
        conn.execute(
            """
            UPDATE discovery_pool SET gate_metacritic_slug=?, gate_metacritic_status='accepted',
                gate_metacritic_confidence=?, updated_at=? WHERE igdb_id=?
            """,
            (slug, score, now, igdb_id),
        )
    for slug, igdb_id, score in pending:
        # Report-only: don't overwrite an existing accepted/pending value.
        conn.execute(
            """
            UPDATE discovery_pool SET gate_metacritic_slug=?, gate_metacritic_status='pending',
                gate_metacritic_confidence=?, updated_at=?
            WHERE igdb_id=? AND gate_metacritic_status IS NULL
            """,
            (slug, score, now, igdb_id),
        )

    conn.commit()
    return {
        "mc_gate_legacy_links": n_legacy,
        "mc_gate_fuzzy_accepted": len(accepted),
        "mc_gate_fuzzy_pending": len(pending),
        # No candidate at all above auto_reject for this catalog row.
        "mc_gate_no_match": n_no_candidates,
        # Had a viable candidate, but every one of them was claimed by a
        # higher-scoring proposal first (best-first assignment exhausted the
        # row's list) — should be rare; nonzero mainly for genuinely
        # contested titles with several real editions in the catalog.
        "mc_gate_exhausted_by_better_claim": assign_stats["assign_exhausted"],
        "mc_gate_uid_contested_within_margin": assign_stats["uid_contested_within_margin"],
        "mc_gate_catalog_considered": len(mc_rows),
    }


def gate_wikidata(conn: sqlite3.Connection, config: Config, index: GamesIndex | None = None) -> dict:
    """Wikipedia/Wikidata presence gate, deterministic first:
    1. IGDB's own wikipedia_url counts as presence outright — one winner per
       (casefolded) wiki page (2026-07-19 decision: a shared page, e.g. an
       edition row riding the base game's article, anchors at most one row).
    2. Wikidata P1733 steam appid == pool steam appid -> QID (0.99) — same
       one-winner-per-page rule when several pool rows share an appid.
    3. (folded into 1) Wikidata enwiki sitelink title == wikipedia_url title.
    4. Fuzzy Wikidata title+year match via best-first assignment (thresholded,
       pending never passes).
    Losing rows in 1/2 get status 'shared_page' — report-visible, never a
    gate pass, and never re-considered by the fuzzy step (their status is no
    longer NULL).
    """
    now = now_iso()
    n_wiki_url, n_shared_wiki = _gate_wikidata_wiki_url(conn, now)
    n_appid, n_shared_appid = _gate_wikidata_p1733(conn, now)
    conn.commit()

    # 4: fuzzy fallback for Wikidata entities not linked yet, best-first.
    weights = _weights(config)
    suffixes = config.edition_suffixes
    if index is None:
        index = _pool_index(conn, config)
    taken_qids = {
        r["gate_wikidata_qid"]
        for r in conn.execute(
            "SELECT gate_wikidata_qid FROM discovery_pool WHERE gate_wikidata_qid IS NOT NULL"
        )
    }
    # Includes admitted rows regardless of their own gate_wikidata_status —
    # see the matching comment in gate_metacritic.
    taken_igdb_ids = {
        r["igdb_id"]
        for r in conn.execute(
            "SELECT igdb_id FROM discovery_pool WHERE gate_wikidata_status = 'accepted' OR admitted_game_uid IS NOT NULL"
        )
    }
    wd_rows = conn.execute(
        "SELECT qid, title, pub_date FROM stg_wikidata WHERE title IS NOT NULL"
    ).fetchall()

    candidates_by_qid: dict[str, list[tuple[int, float]]] = {}
    for r in wd_rows:
        if r["qid"] in taken_qids:
            continue
        src_year = _year_from_iso(r["pub_date"])
        scored = all_matches(index, r["title"], src_year, None, None, suffixes, weights)
        if scored:
            candidates_by_qid[r["qid"]] = scored

    accepted, pending, assign_stats = assign_best_first(
        candidates_by_qid, config, taken_uids=taken_igdb_ids, taken_source_ids=taken_qids
    )
    for qid, igdb_id, score in accepted:
        conn.execute(
            """
            UPDATE discovery_pool SET gate_wikidata_qid=?, gate_wikidata_status='accepted',
                gate_wikidata_confidence=?, updated_at=? WHERE igdb_id=?
            """,
            (qid, score, now, igdb_id),
        )
    for qid, igdb_id, score in pending:
        conn.execute(
            """
            UPDATE discovery_pool SET gate_wikidata_qid=?, gate_wikidata_status='pending',
                gate_wikidata_confidence=?, updated_at=?
            WHERE igdb_id=? AND gate_wikidata_status IS NULL
            """,
            (qid, score, now, igdb_id),
        )

    conn.commit()
    return {
        "wd_gate_wikipedia_url": n_wiki_url,
        "wd_gate_wikipedia_url_shared_page_losers": n_shared_wiki,
        "wd_gate_steam_appid": n_appid,
        "wd_gate_steam_appid_shared_page_losers": n_shared_appid,
        "wd_gate_fuzzy_accepted": len(accepted),
        "wd_gate_fuzzy_pending": len(pending),
        "wd_gate_uid_contested_within_margin": assign_stats["uid_contested_within_margin"],
        "wd_gate_entities_considered": len(wd_rows),
    }


def _split_incumbents(cands: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split a page/appid's competing pool rows into (incumbents, undecided).

    An incumbent already holds a definitive claim on this page — either its
    gate_wikidata_status is 'accepted' from an earlier pass, or it's already
    admitted (whose gate columns admit() already used to write a crosswalk
    and must not change post-admission). Only 'undecided' rows are eligible
    to be written by this pass.

    This matters for `--reset`: reset only NULLs gate columns on non-admitted
    rows, so an admitted (or otherwise already-accepted) row's claim on a
    page is invisible to a naive `WHERE gate_wikidata_status IS NULL` requery
    — without this split, a previously-losing competitor would see an empty
    field and win the page by default on the next gates run, silently
    reintroducing a second row for a page that's supposed to have exactly
    one winner."""
    incumbents = [c for c in cands if c["gate_wikidata_status"] == "accepted" or c["admitted_game_uid"] is not None]
    undecided = [c for c in cands if c["gate_wikidata_status"] is None and c["admitted_game_uid"] is None]
    return incumbents, undecided


def _gate_wikidata_wiki_url(conn: sqlite3.Connection, now: str) -> tuple[int, int]:
    """Step 1: pool rows whose IGDB entry carries a Wikipedia URL, one winner
    per casefolded page title."""
    wd_by_enwiki: dict[str, str] = {}
    for r in conn.execute("SELECT qid, enwiki_title FROM stg_wikidata WHERE enwiki_title IS NOT NULL ORDER BY qid ASC"):
        wd_by_enwiki.setdefault(r["enwiki_title"].casefold(), r["qid"])

    # ALL rows carrying this page (not just undecided ones) so an admitted
    # or already-accepted row still counts as the page's incumbent winner —
    # see _split_incumbents.
    rows = conn.execute(
        """
        SELECT dp.igdb_id, dp.gate_wikidata_status, dp.admitted_game_uid,
               si.wikipedia_url, si.name, si.category, si.parent_igdb_id
        FROM discovery_pool dp
        JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
        WHERE si.wikipedia_url IS NOT NULL
        """
    ).fetchall()

    by_page: dict[str, list[dict]] = defaultdict(list)
    title_by_page: dict[str, str] = {}
    for r in rows:
        title = extract_enwiki_title(r["wikipedia_url"])
        if not title:
            continue
        key = title.casefold()
        by_page[key].append(dict(r))
        title_by_page[key] = title

    n_winners = n_losers = 0
    for key, cands in by_page.items():
        incumbents, undecided = _split_incumbents(cands)
        if not undecided:
            continue
        if incumbents:
            # Page already has a winner (possibly admitted) — every
            # undecided competitor loses, no new winner to pick.
            for c in undecided:
                conn.execute(
                    "UPDATE discovery_pool SET gate_wikidata_status='shared_page', updated_at=? WHERE igdb_id=?",
                    (now, c["igdb_id"]),
                )
                n_losers += 1
            continue
        winner_id = _pick_page_winner(undecided, title_by_page[key]) if len(undecided) > 1 else undecided[0]["igdb_id"]
        qid = wd_by_enwiki.get(key)
        for c in undecided:
            if c["igdb_id"] == winner_id:
                conn.execute(
                    """
                    UPDATE discovery_pool SET gate_wikidata_qid=?, gate_wikidata_status='accepted',
                        gate_wikidata_confidence=0.99, updated_at=? WHERE igdb_id=?
                    """,
                    (qid, now, c["igdb_id"]),
                )
                n_winners += 1
            else:
                conn.execute(
                    "UPDATE discovery_pool SET gate_wikidata_status='shared_page', updated_at=? WHERE igdb_id=?",
                    (now, c["igdb_id"]),
                )
                n_losers += 1
    return n_winners, n_losers


def _gate_wikidata_p1733(conn: sqlite3.Connection, now: str) -> tuple[int, int]:
    """Step 2: Wikidata P1733 steam appid == pool steam appid. Restricted to
    WD entities that themselves carry an enwiki page (keeps this step's
    uniqueness consistent with step 1's per-page winner rule); one winner
    per shared appid via the same cascade (see _split_incumbents for why
    already-decided rows still participate).

    A QID can win here even though step 1 (_gate_wikidata_wiki_url) already
    gave it to a *different* pool row entirely — e.g. an original game wins
    its Wikipedia page via its own IGDB wikipedia_url in step 1, while a
    remaster/remake with no wikipedia_url of its own shares that same QID's
    P1733 steam appid and would otherwise win it again here. Step 1's
    incumbents are only visible to _split_incumbents when they happen to
    share *this* appid, which an original with no steam_appid at all
    wouldn't. `claimed_qids` closes that gap by checking step 1's (and
    earlier iterations of this same step's) winners globally, one page still
    anchoring at most one row (2026-07-20 fix)."""
    appid_to_wd: dict[str, tuple[str, str]] = {}
    for r in conn.execute(
        "SELECT steam_appid, qid, title FROM stg_wikidata "
        "WHERE steam_appid IS NOT NULL AND enwiki_title IS NOT NULL ORDER BY qid ASC"
    ):
        appid_to_wd.setdefault(r["steam_appid"], (r["qid"], r["title"]))

    rows = conn.execute(
        """
        SELECT dp.igdb_id, dp.steam_appid, dp.gate_wikidata_status, dp.admitted_game_uid,
               si.name, si.category, si.parent_igdb_id
        FROM discovery_pool dp
        JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
        WHERE dp.steam_appid IS NOT NULL
        """
    ).fetchall()

    by_appid: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["steam_appid"] in appid_to_wd:
            by_appid[r["steam_appid"]].append(dict(r))

    claimed_qids = {
        r[0] for r in conn.execute(
            "SELECT gate_wikidata_qid FROM discovery_pool WHERE gate_wikidata_qid IS NOT NULL"
        )
    }

    n_winners = n_losers = 0
    for appid, cands in by_appid.items():
        incumbents, undecided = _split_incumbents(cands)
        if not undecided:
            continue
        qid, wd_title = appid_to_wd[appid]
        if incumbents or qid in claimed_qids:
            for c in undecided:
                conn.execute(
                    "UPDATE discovery_pool SET gate_wikidata_status='shared_page', updated_at=? WHERE igdb_id=?",
                    (now, c["igdb_id"]),
                )
                n_losers += 1
            continue
        winner_id = _pick_page_winner(undecided, wd_title) if len(undecided) > 1 else undecided[0]["igdb_id"]
        for c in undecided:
            if c["igdb_id"] == winner_id:
                conn.execute(
                    """
                    UPDATE discovery_pool SET gate_wikidata_qid=?, gate_wikidata_status='accepted',
                        gate_wikidata_confidence=0.99, updated_at=? WHERE igdb_id=?
                    """,
                    (qid, now, c["igdb_id"]),
                )
                n_winners += 1
                claimed_qids.add(qid)
            else:
                conn.execute(
                    "UPDATE discovery_pool SET gate_wikidata_status='shared_page', updated_at=? WHERE igdb_id=?",
                    (now, c["igdb_id"]),
                )
                n_losers += 1
    return n_winners, n_losers


def gate_steam(conn: sqlite3.Connection) -> dict:
    """Copy fetched review counts from stg_steam into the pool."""
    n = conn.execute(
        """
        UPDATE discovery_pool SET
            gate_steam_reviews = (SELECT ss.total_reviews FROM stg_steam ss
                                  WHERE ss.appid = CAST(discovery_pool.steam_appid AS INTEGER)),
            updated_at = ?
        WHERE steam_appid IS NOT NULL
          AND EXISTS (SELECT 1 FROM stg_steam ss
                      WHERE ss.appid = CAST(discovery_pool.steam_appid AS INTEGER)
                        AND ss.appreviews_fetched_at IS NOT NULL)
        """,
        (now_iso(),),
    ).rowcount
    conn.commit()
    return {"steam_gate_reviews_copied": n}


def evaluate_eligibility(conn: sqlite3.Connection, config: Config) -> dict:
    """Combine gate results into gates/eligible/exclude_reason.

    metacritic passes on EITHER a critic score OR a user score (mere page
    presence with neither still doesn't count). wikidata/steam/igdb are
    independent OR'd signals. dlc_addon rows additionally get a "playtime"
    gate (own time-to-beat data) — but a cosmetic-keyword title match forces
    exclusion for dlc_addon regardless of which gates would otherwise pass.
    """
    min_year = config.get("discovery", "min_year", default=1950)
    steam_min = config.get("discovery", "steam_min_reviews", default=100)
    dlc_min_seconds = config.get("discovery", "dlc_min_hours", default=2) * 3600
    dlc_min_submissions = config.get("discovery", "dlc_min_submissions", default=2)
    cosmetic_keywords = [
        kw.casefold() for kw in config.get("discovery", "dlc_cosmetic_keywords", default=[])
    ]
    now = now_iso()

    rows = conn.execute(
        """
        SELECT dp.igdb_id, dp.year, dp.category, dp.name,
               dp.gate_metacritic_status, dp.gate_wikidata_status,
               dp.gate_steam_reviews, dp.gate_metacritic_slug,
               sm.score_meta, sm.score_user, sm.release_date AS mc_date,
               sw.pub_date AS wd_date,
               si.rating, si.aggregated_rating,
               si.time_to_beat_normally, si.time_to_beat_count,
               ss.type AS steam_type
        FROM discovery_pool dp
        JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
        LEFT JOIN stg_metacritic sm ON sm.slug = dp.gate_metacritic_slug
            AND dp.gate_metacritic_status = 'accepted'
        LEFT JOIN stg_wikidata sw ON sw.qid = dp.gate_wikidata_qid
            AND dp.gate_wikidata_status = 'accepted'
        LEFT JOIN stg_steam ss ON ss.appid = CAST(dp.steam_appid AS INTEGER)
        """
    ).fetchall()

    updates = []
    counts = {
        "eligible": 0, "no_gate": 0, "no_date": 0, "pre_min_year": 0,
        "cosmetic_dlc_excluded": 0,
    }
    for r in rows:
        gates = []
        if r["gate_metacritic_status"] == "accepted" and (
            r["score_meta"] is not None or r["score_user"] is not None
        ):
            gates.append("metacritic")
        if r["gate_wikidata_status"] == "accepted":
            gates.append("wikidata")
        # 'unavailable' (delisted store page, e.g. pulled after launch) is
        # treated like NULL here: IGDB's own category already vets this pool
        # row's identity, and reviews already fetched prove real traction —
        # only a strict 'game' is required for *residual* Steam admissions,
        # which have no other identity signal (2026-07-19 decision).
        if (
            r["gate_steam_reviews"] is not None and r["gate_steam_reviews"] >= steam_min
            and r["steam_type"] in (None, "game", "unavailable")
        ):
            gates.append("steam")
        # Any own IGDB score at all (own_rating_count threshold retired
        # 2026-07-19 — coverage only grows: games that also clear a
        # Metacritic/Wikidata/Steam gate re-enter via those sets regardless).
        if r["rating"] is not None or r["aggregated_rating"] is not None:
            gates.append("igdb")

        is_dlc = r["category"] == CATEGORY_DLC_ADDON
        if is_dlc and (
            r["time_to_beat_count"] is not None and r["time_to_beat_count"] >= dlc_min_submissions
            and r["time_to_beat_normally"] is not None and r["time_to_beat_normally"] >= dlc_min_seconds
        ):
            gates.append("playtime")

        year = r["year"] or _year_from_iso(r["mc_date"]) or _year_from_iso(r["wd_date"])

        name_cf = (r["name"] or "").casefold()
        is_cosmetic_dlc = is_dlc and any(kw in name_cf for kw in cosmetic_keywords)

        if is_cosmetic_dlc:
            eligible, reason = 0, "cosmetic_dlc_excluded"
        elif not gates:
            eligible, reason = 0, "no_gate"
        elif year is None:
            eligible, reason = 0, "no_date"
        elif year < min_year:
            eligible, reason = 0, "pre_min_year"
        else:
            eligible, reason = 1, None
        counts["eligible" if eligible else reason] += 1
        updates.append(("|".join(gates) or None, eligible, reason, year, now, r["igdb_id"]))

    conn.executemany(
        """
        UPDATE discovery_pool SET gates=?, eligible=?, exclude_reason=?, year=?, updated_at=?
        WHERE igdb_id=?
        """,
        updates,
    )
    conn.commit()
    return {f"pool_{k}": v for k, v in counts.items()}


def reset_gates(conn: sqlite3.Connection) -> dict:
    """NULL every gate/eligibility column on rows that haven't been admitted
    yet, so a matcher or gate-definition change actually re-decides them
    instead of the gate functions' own idempotency (`WHERE gate_X_status IS
    NULL`) silently no-op-ing on stale results. Never touches
    admitted_game_uid or hltb_search_attempted_at."""
    now = now_iso()
    n = conn.execute(
        """
        UPDATE discovery_pool SET
            gate_metacritic_slug=NULL, gate_metacritic_status=NULL, gate_metacritic_confidence=NULL,
            gate_wikidata_qid=NULL, gate_wikidata_status=NULL, gate_wikidata_confidence=NULL,
            gate_steam_reviews=NULL, gates=NULL, eligible=NULL, exclude_reason=NULL,
            updated_at=?
        WHERE admitted_game_uid IS NULL
        """,
        (now,),
    ).rowcount
    conn.commit()
    return {"gates_reset_rows": n}


def run_gates(conn: sqlite3.Connection, config: Config, reset: bool = False, steam_only: bool = False) -> dict:
    """scripts discover gates: pool + all gates + eligibility, one pass.

    `steam_only=True` skips the pool rebuild and the slow Metacritic/
    Wikidata fuzzy passes, re-copying only Steam review counts and
    re-evaluating eligibility — the cheap re-run needed after a Steam
    catalog sweep fills in review data the initial pass didn't have yet.
    Without this second pass, pool rows whose only qualifying signal is
    Steam reviews fetched after the first `gates` run are silently never
    re-considered before `admit` (see UNION_REBUILD_PLAN.md run order).
    """
    stats: dict = {}
    if reset:
        stats.update(reset_gates(conn))
    elif not steam_only:
        stale = conn.execute(
            "SELECT COUNT(*) FROM discovery_pool "
            "WHERE gate_metacritic_status IS NOT NULL OR gate_wikidata_status IS NOT NULL"
        ).fetchone()[0]
        if stale:
            print(
                f"WARNING: {stale} pool rows already carry gate results from a previous run. "
                "gate_metacritic/gate_wikidata only touch rows with a NULL status, so if the "
                "matcher or gate logic changed since that run, pass --reset or these rows will "
                "be silently skipped.",
                flush=True,
            )

    if steam_only:
        stats.update(gate_steam(conn))
        stats.update(evaluate_eligibility(conn, config))
        return stats

    stats.update(build_discovery_pool(conn, config))
    index = _pool_index(conn, config)
    stats.update(gate_metacritic(conn, config, index))
    stats.update(gate_wikidata(conn, config, index))
    stats.update(gate_steam(conn))
    stats.update(evaluate_eligibility(conn, config))
    return stats


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def discovery_report_text(conn: sqlite3.Connection, config: Config) -> str:
    steam_min = config.get("discovery", "steam_min_reviews", default=100)
    dlc_min_hours = config.get("discovery", "dlc_min_hours", default=2)

    def one(sql, *params):
        return conn.execute(sql, params).fetchone()[0]

    total = one("SELECT COUNT(*) FROM discovery_pool")
    eligible = one("SELECT COUNT(*) FROM discovery_pool WHERE eligible = 1")
    admitted = one("SELECT COUNT(*) FROM discovery_pool WHERE admitted_game_uid IS NOT NULL")
    n_mc = one("SELECT COUNT(*) FROM discovery_pool WHERE gates LIKE ?", "%metacritic%")
    n_mc_unscored = one(
        "SELECT COUNT(*) FROM discovery_pool dp "
        "JOIN stg_metacritic sm ON sm.slug = dp.gate_metacritic_slug "
        "WHERE dp.gate_metacritic_status = 'accepted' AND sm.score_meta IS NULL AND sm.score_user IS NULL"
    )
    n_mc_pending = one("SELECT COUNT(*) FROM discovery_pool WHERE gate_metacritic_status = 'pending'")
    n_wd = one("SELECT COUNT(*) FROM discovery_pool WHERE gates LIKE ?", "%wikidata%")
    n_wd_shared_page = one("SELECT COUNT(*) FROM discovery_pool WHERE gate_wikidata_status = 'shared_page'")
    n_steam = one("SELECT COUNT(*) FROM discovery_pool WHERE gates LIKE ?", "%steam%")
    n_igdb = one("SELECT COUNT(*) FROM discovery_pool WHERE gates LIKE ?", "%igdb%")
    n_playtime = one("SELECT COUNT(*) FROM discovery_pool WHERE gates LIKE ?", "%playtime%")
    n_steam_pendingfetch = one(
        "SELECT COUNT(DISTINCT dp.steam_appid) FROM discovery_pool dp "
        "LEFT JOIN stg_steam ss ON ss.appid = CAST(dp.steam_appid AS INTEGER) "
        "WHERE dp.steam_appid IS NOT NULL AND ss.appreviews_fetched_at IS NULL "
        "AND COALESCE(dp.gate_metacritic_status, '') != 'accepted' "
        "AND COALESCE(dp.gate_wikidata_status, '') != 'accepted'"
    )

    lines = [
        f"# Discovery gate report — {datetime.now().isoformat(timespec='seconds')}",
        "",
        f"- Pool (IGDB row-identity categories): {total}",
        f"- **Eligible for admission: {eligible}**",
        f"- Already admitted: {admitted}",
        "",
        "## Gates",
        f"- metacritic (critic OR user score matched): {n_mc}",
        f"  - slug matched but neither score present (link kept, no gate): {n_mc_unscored}",
        f"  - ambiguous fuzzy matches (pending, report-only): {n_mc_pending}",
        f"- wikidata/wikipedia presence: {n_wd}",
        f"  - lost the one-winner-per-page/QID tiebreak (shared_page, never a gate pass): {n_wd_shared_page}",
        f"- steam (>= {steam_min} reviews; NULL/'game'/'unavailable' type): {n_steam}",
        f"  - steam appids awaiting review sweep: {n_steam_pendingfetch}",
        f"- igdb (own rating or aggregated_rating present at all, no external match needed): {n_igdb}",
        f"- playtime (dlc_addon only, >= {dlc_min_hours}hrs from corroborated IGDB time-to-beat data): {n_playtime}",
        "",
        "## Gate overlap (eligible rows)",
    ]
    for combo, n in conn.execute(
        "SELECT gates, COUNT(*) FROM discovery_pool WHERE eligible = 1 GROUP BY gates ORDER BY 2 DESC"
    ).fetchall():
        lines.append(f"- {combo}: {n}")

    lines += ["", "## By category (pool / eligible)"]
    for cat, name in sorted(CATEGORY_NAMES.items()):
        cat_total = one("SELECT COUNT(*) FROM discovery_pool WHERE category=?", cat)
        if cat_total == 0:
            continue
        cat_eligible = one("SELECT COUNT(*) FROM discovery_pool WHERE category=? AND eligible=1", cat)
        lines.append(f"- {name}: {cat_total} / {cat_eligible}")

    lines += ["", "## Exclusions"]
    for reason, n in conn.execute(
        "SELECT exclude_reason, COUNT(*) FROM discovery_pool WHERE eligible = 0 AND exclude_reason IS NOT NULL "
        "GROUP BY exclude_reason ORDER BY 2 DESC"
    ).fetchall():
        lines.append(f"- {reason}: {n}")

    lines += ["", "## Sample eligible rows (newest first)"]
    for r in conn.execute(
        "SELECT name, year, gates FROM discovery_pool WHERE eligible = 1 ORDER BY year DESC, igdb_id LIMIT 20"
    ).fetchall():
        lines.append(f"- {r['name']!r} ({r['year']}) — gates: {r['gates']}")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def admit(conn: sqlite3.Connection, config: Config, dry_run: bool = False) -> dict:
    """Create `games` rows + accepted crosswalks for eligible, not-yet-admitted
    pool entries. Idempotent: admitted rows are stamped and skipped on re-run."""
    rows = conn.execute(
        """
        SELECT dp.igdb_id, dp.gates, dp.steam_appid,
               dp.gate_metacritic_slug, dp.gate_metacritic_status, dp.gate_metacritic_confidence,
               dp.gate_wikidata_qid, dp.gate_wikidata_status, dp.gate_wikidata_confidence,
               si.name, si.slug, si.url, si.first_release_date, si.platforms, si.genres,
               si.summary, si.developer, si.publisher, si.wikipedia_url, si.trailer_youtube_id
        FROM discovery_pool dp
        JOIN stg_igdb si ON si.igdb_id = dp.igdb_id
        WHERE dp.eligible = 1 AND dp.admitted_game_uid IS NULL
        """
    ).fetchall()

    if dry_run:
        return {"would_admit": len(rows), "dry_run": True}

    hltb_links = {
        r["igdb_id"]: r["source_id"]
        for r in conn.execute("SELECT igdb_id, source_id FROM legacy_links WHERE source = 'hltb'")
    }

    now = now_iso()
    n_admitted = 0
    n_cw_skipped = 0
    for r in rows:
        url_igdb = r["url"] or (f"https://www.igdb.com/games/{r['slug']}" if r["slug"] else None)
        platform_list = r["platforms"]
        platform_count = len([p for p in (platform_list or "").split("|") if p]) or None
        cur = conn.execute(
            """
            INSERT INTO games (
                game_title, first_released, igdb_id, url_igdb, url_youtube, url_wikipedia,
                game_synopsis, platform_list, platform_count, developer, publisher, genre,
                origin, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'igdb', ?, ?)
            """,
            (
                r["name"], r["first_release_date"], r["igdb_id"], url_igdb,
                f"https://youtube.com/watch?v={r['trailer_youtube_id']}" if r["trailer_youtube_id"] else None,
                r["wikipedia_url"], r["summary"], platform_list, platform_count,
                r["developer"], r["publisher"], r["genres"], now, now,
            ),
        )
        uid = cur.lastrowid

        if not _write_crosswalk(conn, uid, "igdb", str(r["igdb_id"]), "accepted", 1.0, "backbone"):
            n_cw_skipped += 1
        if r["steam_appid"]:
            if not _write_crosswalk(conn, uid, "steam", str(r["steam_appid"]), "accepted", 0.99, "igdb_external"):
                n_cw_skipped += 1
        if r["gate_metacritic_status"] == "accepted" and r["gate_metacritic_slug"]:
            conf = r["gate_metacritic_confidence"] or 0.9
            method = "seed_link" if conf >= 1.0 else "discovery_fuzzy"
            if not _write_crosswalk(conn, uid, "metacritic", r["gate_metacritic_slug"], "accepted", conf, method):
                n_cw_skipped += 1
        if r["gate_wikidata_status"] == "accepted" and r["gate_wikidata_qid"]:
            if not _write_crosswalk(
                conn, uid, "wikidata", r["gate_wikidata_qid"], "accepted",
                r["gate_wikidata_confidence"] or 0.9, "discovery_gate",
            ):
                n_cw_skipped += 1
        hltb_id = hltb_links.get(r["igdb_id"])
        if hltb_id:
            if not _write_crosswalk(conn, uid, "hltb", str(hltb_id), "accepted", 1.0, "seed_link"):
                n_cw_skipped += 1

        conn.execute(
            "UPDATE discovery_pool SET admitted_game_uid=?, updated_at=? WHERE igdb_id=?",
            (uid, now, r["igdb_id"]),
        )
        n_admitted += 1
        if n_admitted % 5000 == 0:
            conn.commit()
            print(f"  ...{n_admitted}/{len(rows)} admitted so far", flush=True)

    conn.commit()
    return {
        "admitted": n_admitted,
        "crosswalk_conflicts_skipped": n_cw_skipped,
        "games_total": conn.execute("SELECT COUNT(*) FROM games").fetchone()[0],
    }


# ---------------------------------------------------------------------------
# Residuals: sets 2-4 admitted as their own rows when IGDB never surfaced
# them at all (2026-07-19 union-of-four-golden-sets redesign). Run AFTER
# pool `admit` — see UNION_REBUILD_PLAN.md for the full run order.
# ---------------------------------------------------------------------------

_RESIDUAL_SOURCE_TABLES = {
    # source -> (staging table, join column, title column, date column)
    "metacritic": ("stg_metacritic", "slug", "title", "release_date"),
    "wikidata": ("stg_wikidata", "qid", "title", "pub_date"),
    "steam": ("stg_steam", "appid", "name", "release_date"),
}

_RESIDUAL_CLUSTER_PRECEDENCE = {"metacritic": 0, "steam": 1, "wikidata": 2}


def build_residual_pool(conn: sqlite3.Connection, config: Config) -> dict:
    """(Re)populate residual_pool from scored MC slugs / enwiki-paged
    Wikidata QIDs / Steam catalog appids that never claimed (or were matched
    onto) a pool row. Run AFTER `scripts discover admit` — the crosswalk written
    there, plus the discovery_pool gate columns, are how membership excludes
    anything already folded into the IGDB spine. Idempotent: existing
    status/exclude_reason/matched_game_uid survive a re-run; only the
    descriptive title/year columns refresh."""
    now = now_iso()
    steam_min = config.get("discovery", "steam_min_reviews", default=100)

    n_mc = conn.execute(
        """
        INSERT INTO residual_pool (source, source_id, title, year, updated_at)
        SELECT 'metacritic', sm.slug, sm.title, CAST(substr(sm.release_date, 1, 4) AS INTEGER), ?
        FROM stg_metacritic sm
        WHERE (sm.score_meta IS NOT NULL OR sm.score_user IS NOT NULL)
          AND sm.slug NOT IN (SELECT source_id FROM crosswalk WHERE source = 'metacritic')
          AND sm.slug NOT IN (
              SELECT gate_metacritic_slug FROM discovery_pool WHERE gate_metacritic_slug IS NOT NULL
          )
        ON CONFLICT(source, source_id) DO UPDATE SET
            title=excluded.title, year=COALESCE(excluded.year, residual_pool.year), updated_at=excluded.updated_at
        """,
        (now,),
    ).rowcount

    n_wd = conn.execute(
        """
        INSERT INTO residual_pool (source, source_id, title, year, updated_at)
        SELECT 'wikidata', sw.qid, sw.title, CAST(substr(sw.pub_date, 1, 4) AS INTEGER), ?
        FROM stg_wikidata sw
        WHERE sw.enwiki_title IS NOT NULL
          AND sw.qid NOT IN (SELECT source_id FROM crosswalk WHERE source = 'wikidata')
          AND sw.qid NOT IN (
              SELECT gate_wikidata_qid FROM discovery_pool WHERE gate_wikidata_qid IS NOT NULL
          )
        ON CONFLICT(source, source_id) DO UPDATE SET
            title=excluded.title, year=COALESCE(excluded.year, residual_pool.year), updated_at=excluded.updated_at
        """,
        (now,),
    ).rowcount

    # Residual Steam admissions require type='game' strictly (unlike the
    # pool gate, nothing else vets a residual row's identity).
    n_steam = conn.execute(
        """
        INSERT INTO residual_pool (source, source_id, title, year, updated_at)
        SELECT 'steam', CAST(ss.appid AS TEXT), ss.name, CAST(substr(ss.release_date, 1, 4) AS INTEGER), ?
        FROM stg_steam ss
        WHERE ss.type = 'game' AND ss.total_reviews >= ?
          AND CAST(ss.appid AS TEXT) NOT IN (SELECT source_id FROM crosswalk WHERE source = 'steam')
          AND ss.appid NOT IN (
              SELECT CAST(steam_appid AS INTEGER) FROM discovery_pool WHERE steam_appid IS NOT NULL
          )
        ON CONFLICT(source, source_id) DO UPDATE SET
            title=excluded.title, year=COALESCE(excluded.year, residual_pool.year), updated_at=excluded.updated_at
        """,
        (now, steam_min),
    ).rowcount

    conn.commit()
    return {
        "residual_mc_added_or_refreshed": n_mc,
        "residual_wd_added_or_refreshed": n_wd,
        "residual_steam_added_or_refreshed": n_steam,
        "residual_pool_total": conn.execute("SELECT COUNT(*) FROM residual_pool").fetchone()[0],
    }


def _residual_match_candidates(
    conn: sqlite3.Connection, source: str, index: GamesIndex, weights: dict, suffixes: list[str]
) -> dict[str, list[tuple[int, float]]]:
    """all_matches() candidate lists for undecided residual_pool rows of one
    source, keyed by source_id. Steam residuals carry developer via
    stg_steam.developers but no platform list at this stage (appdetails may
    not be fetched yet for pure-appreviews-sweep rows)."""
    tbl, join_col, title_col, date_col = _RESIDUAL_SOURCE_TABLES[source]
    cast_id = f"CAST(rp.source_id AS INTEGER)" if source == "steam" else "rp.source_id"
    extra_cols = ""
    if source == "metacritic":
        extra_cols = ", s.platforms AS platforms, s.developer AS developer"
    elif source == "steam":
        extra_cols = ", NULL AS platforms, s.developers AS developer"
    else:
        extra_cols = ", NULL AS platforms, NULL AS developer"

    rows = conn.execute(
        f"""
        SELECT rp.source_id, s.{title_col} AS title, s.{date_col} AS date{extra_cols}
        FROM residual_pool rp JOIN {tbl} s ON s.{join_col} = {cast_id}
        WHERE rp.source = ? AND rp.status IS NULL
        """,
        (source,),
    ).fetchall()

    candidates: dict[str, list[tuple[int, float]]] = {}
    for r in rows:
        if not r["title"]:
            continue
        src_year = _year_from_iso(r["date"])
        src_platforms = norm_platforms(r["platforms"], sep="|") if r["platforms"] else None
        scored = all_matches(index, r["title"], src_year, src_platforms, r["developer"], suffixes, weights)
        if scored:
            candidates[r["source_id"]] = scored
    return candidates


def _residual_genres(raw: str | None) -> str | None:
    canon: set[str] = set()
    for tok in split_pipe_or_comma(raw):
        mapped = map_to_canonical_genre(tok)
        if mapped:
            canon.add(mapped)
    return "|".join(sorted(canon)) if canon else None


def process_residuals(conn: sqlite3.Connection, config: Config) -> dict:
    """The full residual cascade, run after `build_residual_pool`:
    1. Match survivors against admitted `games` via best-first assignment.
       Near-dups of an already-answered target are routed to
       'pending_review' WITHOUT ever touching the crosswalk (this is how
       e.g. a documentary-page Metacritic slug for an already-admitted game
       is kept from creating a duplicate row or corrupting its crosswalk).
    2. Title heuristics on remaining survivors: cosmetic-keyword exclusion,
       bundle-keyword review routing, edition-suffix collapse, colon-prefix
       port review routing, date exclusions.
    3. Wide-year duplicate pass (year filter disabled, high title-only bar) —
       review-only, catches console/PC release-date skew the normal ±1 year
       window would hide.
    4. Cross-residual clustering among final survivors (an indie with an MC
       page and a Steam page but no IGDB entry becomes ONE new row).
    """
    suffixes = config.edition_suffixes
    weights = _weights(config)
    now = now_iso()
    index = GamesIndex(conn, suffixes)  # over admitted `games`

    stats: dict = {}
    for source in ("metacritic", "wikidata", "steam"):
        taken_uids = {
            r["game_uid"]
            for r in conn.execute("SELECT game_uid FROM crosswalk WHERE source=? AND status='accepted'", (source,))
        }
        taken_source_ids = {
            r["source_id"]
            for r in conn.execute(
                "SELECT source_id FROM residual_pool WHERE source=? AND status IS NOT NULL", (source,)
            )
        }
        candidates = _residual_match_candidates(conn, source, index, weights, suffixes)
        accepted, pending, assign_stats = assign_best_first(
            candidates, config, taken_uids=taken_uids, taken_source_ids=taken_source_ids
        )

        for sid, uid, score in accepted:
            _write_crosswalk(conn, uid, source, sid, "accepted", score, "residual_match")
            conn.execute(
                "UPDATE residual_pool SET status='matched_existing', matched_game_uid=?, confidence=?, updated_at=? "
                "WHERE source=? AND source_id=?",
                (uid, score, now, source, sid),
            )
        for sid, uid, score in pending:
            conn.execute(
                "UPDATE residual_pool SET status='pending_review', matched_game_uid=?, confidence=?, updated_at=? "
                "WHERE source=? AND source_id=?",
                (uid, score, now, source, sid),
            )
        # Exhausted: this row's only real candidate(s) were already claimed
        # by a different (correct) proposal — almost always a near-dup of
        # whatever won (e.g. a documentary-page Metacritic slug losing to
        # the real game's slug during pool admission). MUST go to review,
        # never silently fall through to become its own admitted row (see
        # assign_best_first's docstring — critical hole #2).
        for sid, uid, score in assign_stats["exhausted"]:
            conn.execute(
                "UPDATE residual_pool SET status='pending_review', matched_game_uid=?, confidence=?, updated_at=? "
                "WHERE source=? AND source_id=?",
                (uid, score, now, source, sid),
            )
        stats[f"residual_{source}_matched_existing"] = len(accepted)
        stats[f"residual_{source}_pending_review"] = len(pending)
        stats[f"residual_{source}_exhausted_to_review"] = len(assign_stats["exhausted"])
        stats[f"residual_{source}_uid_contested_within_margin"] = assign_stats["uid_contested_within_margin"]
    conn.commit()

    stats.update(_residual_title_heuristics(conn, config, now))
    stats.update(_residual_wide_year_pass(conn, config, index, weights, suffixes, now))
    stats.update(_residual_cluster(conn, config, now))
    return stats


def _residual_title_heuristics(conn: sqlite3.Connection, config: Config, now: str) -> dict:
    min_year = config.get("discovery", "min_year", default=1950)
    bundle_keywords = [kw.casefold() for kw in config.get("discovery", "bundle_keywords", default=[])]
    cosmetic_keywords = [kw.casefold() for kw in config.get("discovery", "dlc_cosmetic_keywords", default=[])]
    edition_suffixes = config.edition_suffixes

    games_by_edition_key: dict[str, dict] = {}
    for r in conn.execute("SELECT game_uid, game_title FROM games"):
        _, edition_key, _ = title_keys(r["game_title"], edition_suffixes)
        games_by_edition_key.setdefault(edition_key, {"game_uid": r["game_uid"], "game_title": r["game_title"]})
    games_by_norm: dict[str, dict] = {}
    for r in conn.execute("SELECT game_uid, game_title FROM games"):
        key = norm_title(r["game_title"])
        games_by_norm.setdefault(key, {"game_uid": r["game_uid"], "game_title": r["game_title"]})

    rows = conn.execute("SELECT source, source_id, title, year FROM residual_pool WHERE status IS NULL").fetchall()

    counts = {
        "residual_cosmetic_excluded": 0, "residual_bundle_review": 0,
        "residual_edition_collapsed": 0, "residual_colon_prefix_review": 0,
        "residual_no_date_excluded": 0, "residual_pre_min_year_excluded": 0,
    }
    for r in rows:
        title = r["title"] or ""
        name_cf = title.casefold()
        source, source_id = r["source"], r["source_id"]

        if any(kw in name_cf for kw in cosmetic_keywords):
            conn.execute(
                "UPDATE residual_pool SET status='excluded', exclude_reason='cosmetic_keyword', updated_at=? "
                "WHERE source=? AND source_id=?",
                (now, source, source_id),
            )
            counts["residual_cosmetic_excluded"] += 1
            continue

        if any(kw in name_cf for kw in bundle_keywords):
            conn.execute(
                "UPDATE residual_pool SET status='pending_review', exclude_reason='bundle_keyword', updated_at=? "
                "WHERE source=? AND source_id=?",
                (now, source, source_id),
            )
            counts["residual_bundle_review"] += 1
            continue

        _, edition_key, matched_suffix = title_keys(title, edition_suffixes)
        if matched_suffix and edition_key in games_by_edition_key:
            target = games_by_edition_key[edition_key]
            _write_crosswalk(conn, target["game_uid"], source, source_id, "accepted", 0.95, "residual_edition_collapse")
            conn.execute(
                "UPDATE residual_pool SET status='matched_existing', matched_game_uid=?, confidence=0.95, updated_at=? "
                "WHERE source=? AND source_id=?",
                (target["game_uid"], now, source, source_id),
            )
            counts["residual_edition_collapsed"] += 1
            continue

        prefix = _colon_prefix(title)
        prefix_key = norm_title(prefix) if prefix else None
        if prefix_key and prefix_key in games_by_norm:
            target = games_by_norm[prefix_key]
            conn.execute(
                "UPDATE residual_pool SET status='pending_review', matched_game_uid=?, "
                "exclude_reason='colon_prefix_port', updated_at=? WHERE source=? AND source_id=?",
                (target["game_uid"], now, source, source_id),
            )
            counts["residual_colon_prefix_review"] += 1
            continue

        if r["year"] is None:
            conn.execute(
                "UPDATE residual_pool SET status='excluded', exclude_reason='no_date', updated_at=? "
                "WHERE source=? AND source_id=?",
                (now, source, source_id),
            )
            counts["residual_no_date_excluded"] += 1
            continue
        if r["year"] < min_year:
            conn.execute(
                "UPDATE residual_pool SET status='excluded', exclude_reason='pre_min_year', updated_at=? "
                "WHERE source=? AND source_id=?",
                (now, source, source_id),
            )
            counts["residual_pre_min_year_excluded"] += 1
            continue

    conn.commit()
    return counts


def _residual_wide_year_pass(
    conn: sqlite3.Connection, config: Config, index: GamesIndex, weights: dict, suffixes: list[str], now: str
) -> dict:
    """Re-match remaining survivors against admitted games with the year
    filter disabled, at a high title-only similarity bar — catches console/
    PC release-date skew the default +/-1 year window hides (e.g. an MC page
    dated to a 2015 console release for a game admitted under its 2017 Steam
    PC date). Review-only: never auto-accepted regardless of score, same
    strictness rationale as hltb.py's own title-search auto-accept guard
    (plain ratio, not token_set_ratio, so 'X: Foo Pack' doesn't score 1.0
    against base game 'X')."""
    bar = config.get("discovery", "wide_year_dup_title_bar", default=0.95)
    n_flagged = 0
    for source, (tbl, join_col, title_col, _date_col) in _RESIDUAL_SOURCE_TABLES.items():
        cast_id = "CAST(rp.source_id AS INTEGER)" if source == "steam" else "rp.source_id"
        rows = conn.execute(
            f"""
            SELECT rp.source_id, s.{title_col} AS title
            FROM residual_pool rp JOIN {tbl} s ON s.{join_col} = {cast_id}
            WHERE rp.source = ? AND rp.status IS NULL
            """,
            (source,),
        ).fetchall()
        for r in rows:
            if not r["title"]:
                continue
            candidate_uids = index.candidates(r["title"], None, suffixes, year_window=None)
            best_uid, best_sim = None, 0.0
            src_norm = norm_title(r["title"])
            for uid in candidate_uids:
                sim = fuzz.ratio(src_norm, index.by_uid[uid]["_norm_key"]) / 100.0
                if sim > best_sim:
                    best_uid, best_sim = uid, sim
            if best_uid is not None and best_sim >= bar:
                conn.execute(
                    """
                    UPDATE residual_pool SET status='pending_review', matched_game_uid=?, confidence=?,
                        exclude_reason='possible_year_skew_dup', updated_at=?
                    WHERE source=? AND source_id=?
                    """,
                    (best_uid, best_sim, now, source, r["source_id"]),
                )
                n_flagged += 1
    conn.commit()
    return {"residual_wide_year_dup_flagged": n_flagged}


def _residual_cluster(conn: sqlite3.Connection, config: Config, now: str) -> dict:
    """Group remaining survivors that are actually the same game across
    sources (e.g. an indie with an MC page and a Steam page but no IGDB
    entry at all) into one cluster; the highest-precedence member (metacritic
    > steam > wikidata) becomes the 'new_row' head, the rest 'clustered'.

    Includes both plain undecided rows (status IS NULL) and rows a human
    explicitly confirmed via the residual review CSV ('human_confirmed_new')
    — see apply_residual_reviews for why those must NOT be reset to NULL and
    re-run through the earlier heuristic steps."""
    edition_suffixes = config.edition_suffixes
    weights = _weights(config)
    auto_accept = config.get("matching", "auto_accept", default=0.92)

    survivors: list[dict] = []
    for source, (tbl, join_col, title_col, date_col) in _RESIDUAL_SOURCE_TABLES.items():
        cast_id = "CAST(rp.source_id AS INTEGER)" if source == "steam" else "rp.source_id"
        rows = conn.execute(
            f"""
            SELECT rp.source_id, s.{title_col} AS title, s.{date_col} AS date
            FROM residual_pool rp JOIN {tbl} s ON s.{join_col} = {cast_id}
            WHERE rp.source = ? AND (rp.status IS NULL OR rp.status = 'human_confirmed_new')
            """,
            (source,),
        ).fetchall()
        for r in rows:
            if not r["title"]:
                continue
            survivors.append({
                "game_uid": f"{source}:{r['source_id']}", "source": source, "source_id": r["source_id"],
                "game_title": r["title"], "first_released": r["date"],
                "platform_list": None, "developer": None,
            })

    if not survivors:
        return {"residual_clusters": 0, "residual_new_rows": 0}

    index = GamesIndex.from_rows(survivors, edition_suffixes)
    by_key = {s["game_uid"]: s for s in survivors}

    visited: set[str] = set()
    n_clusters = n_new = 0
    for s in survivors:
        uid = s["game_uid"]
        if uid in visited:
            continue
        src_year = _year_from_iso(s["first_released"])
        candidate_uids = [
            c for c in index.candidates(s["game_title"], src_year, edition_suffixes) if c != uid and c not in visited
        ]
        cluster_members = [
            c for c in candidate_uids
            if score_match(s["game_title"], src_year, None, None, index.by_uid[c], edition_suffixes, weights) >= auto_accept
        ]
        group = [uid] + cluster_members
        visited.update(group)

        group_rows = sorted((by_key[g] for g in group), key=lambda g: _RESIDUAL_CLUSTER_PRECEDENCE.get(g["source"], 99))
        head = group_rows[0]

        if len(group) == 1:
            conn.execute(
                "UPDATE residual_pool SET status='new_row', updated_at=? WHERE source=? AND source_id=?",
                (now, head["source"], head["source_id"]),
            )
            n_new += 1
        else:
            n_clusters += 1
            n_new += 1
            for member in group_rows:
                is_head = member is head
                conn.execute(
                    """
                    UPDATE residual_pool SET status=?, cluster_source=?, cluster_source_id=?, updated_at=?
                    WHERE source=? AND source_id=?
                    """,
                    (
                        "new_row" if is_head else "clustered",
                        head["source"], head["source_id"], now,
                        member["source"], member["source_id"],
                    ),
                )
    conn.commit()
    return {"residual_clusters": n_clusters, "residual_new_rows": n_new}


def _residual_field_mapping(conn: sqlite3.Connection, source: str, source_id: str) -> dict | None:
    """Origin-specific field mapping for admitting one residual row as a
    `games` row (2026-07-19 decision, UNION_REBUILD_PLAN.md step 5)."""
    if source == "metacritic":
        r = conn.execute("SELECT * FROM stg_metacritic WHERE slug=?", (source_id,)).fetchone()
        if not r:
            return None
        platforms = norm_platforms(r["platforms"], sep="|") if r["platforms"] else []
        return {
            "game_title": r["title"], "first_released": r["release_date"],
            "url_metacritic": r["url"] or f"https://www.metacritic.com/game/{source_id}/",
            "game_synopsis": r["description"], "esrb_rating": r["esrb"],
            "platform_list": "|".join(platforms) or None, "platform_count": len(platforms) or None,
            "developer": r["developer"], "publisher": r["publisher"], "genre": _residual_genres(r["genres"]),
        }
    if source == "steam":
        r = conn.execute("SELECT * FROM stg_steam WHERE appid=?", (int(source_id),)).fetchone()
        if not r:
            return None
        return {
            "game_title": r["name"], "first_released": r["release_date"],
            "url_steamid": f"https://store.steampowered.com/app/{source_id}",
            "game_synopsis": r["short_description"],
            "developer": r["developers"], "publisher": r["publishers"], "genre": _residual_genres(r["genres"]),
        }
    if source == "wikidata":
        r = conn.execute("SELECT * FROM stg_wikidata WHERE qid=?", (source_id,)).fetchone()
        if not r:
            return None
        url_wp = f"https://en.wikipedia.org/wiki/{r['enwiki_title'].replace(' ', '_')}" if r["enwiki_title"] else None
        return {
            "game_title": r["title"], "first_released": r["pub_date"], "url_wikipedia": url_wp,
            "developer": r["developer"], "publisher": r["publisher"], "genre": _residual_genres(r["genres"]),
            "_steam_appid": r["steam_appid"],
        }
    return None


def _merge_pipe_field(existing: str | None, new: str | None) -> str | None:
    if not new:
        return existing
    seen: dict[str, None] = {}
    for tok in split_pipe_or_comma(existing):
        seen.setdefault(tok, None)
    for tok in split_pipe_or_comma(new):
        seen.setdefault(tok, None)
    return "|".join(seen.keys()) if seen else None


def _fill_residual_member_fields(conn: sqlite3.Connection, uid: int, member_fields: dict, now: str) -> None:
    """Backfill the head row's still-NULL fields from a clustered member's
    own source data (fill-if-null for URLs/synopsis/ESRB, additive union for
    developer/publisher/genre, earliest-date for first_released)."""
    if not member_fields:
        return
    current = conn.execute("SELECT * FROM games WHERE game_uid=?", (uid,)).fetchone()
    if current is None:
        return
    updates: dict = {}
    for url_field in ("url_wikipedia", "url_metacritic", "url_steamid"):
        if current[url_field] is None and member_fields.get(url_field):
            updates[url_field] = member_fields[url_field]
    if current["game_synopsis"] is None and member_fields.get("game_synopsis"):
        updates["game_synopsis"] = member_fields["game_synopsis"]
    if current["esrb_rating"] is None and member_fields.get("esrb_rating"):
        updates["esrb_rating"] = member_fields["esrb_rating"]
    for company_field in ("developer", "publisher"):
        merged = _merge_pipe_field(current[company_field], member_fields.get(company_field))
        if merged != current[company_field]:
            updates[company_field] = merged
    merged_genre = _merge_pipe_field(current["genre"], member_fields.get("genre"))
    if merged_genre != current["genre"]:
        updates["genre"] = merged_genre
    if member_fields.get("first_released"):
        if not current["first_released"] or member_fields["first_released"] < current["first_released"]:
            updates["first_released"] = member_fields["first_released"]

    if updates:
        set_clause = ", ".join(f"{k}=?" for k in updates)
        conn.execute(f"UPDATE games SET {set_clause}, updated_at=? WHERE game_uid=?", (*updates.values(), now, uid))


def admit_residuals(conn: sqlite3.Connection, config: Config, dry_run: bool = False) -> dict:
    """One `games` row per 'new_row' cluster head (never a 'pending_review'
    row — that's the whole point of routing near-dups there instead).
    Idempotent: rows already carrying admitted_game_uid are skipped."""
    heads = conn.execute(
        "SELECT source, source_id FROM residual_pool WHERE status='new_row' AND admitted_game_uid IS NULL"
    ).fetchall()

    if dry_run:
        return {"would_admit_residuals": len(heads)}

    now = now_iso()
    n_admitted = 0
    for h in heads:
        source, source_id = h["source"], h["source_id"]
        fields = _residual_field_mapping(conn, source, source_id)
        if fields is None:
            continue

        cur = conn.execute(
            """
            INSERT INTO games (
                game_title, first_released, url_wikipedia, url_metacritic, url_steamid,
                game_synopsis, esrb_rating, platform_list, platform_count, developer, publisher, genre,
                origin, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fields["game_title"], fields["first_released"], fields.get("url_wikipedia"),
                fields.get("url_metacritic"), fields.get("url_steamid"), fields.get("game_synopsis"),
                fields.get("esrb_rating"), fields.get("platform_list"), fields.get("platform_count"),
                fields.get("developer"), fields.get("publisher"), fields.get("genre"),
                source, now, now,
            ),
        )
        uid = cur.lastrowid
        _write_crosswalk(conn, uid, source, source_id, "accepted", 1.0, "residual_admit")
        # WD's P1733 steam_appid becomes a steam crosswalk too, when free.
        wd_appid = fields.get("_steam_appid")
        if wd_appid:
            _write_crosswalk(conn, uid, "steam", str(wd_appid), "accepted", 0.9, "residual_wd_p1733")
        conn.execute(
            "UPDATE residual_pool SET admitted_game_uid=?, updated_at=? WHERE source=? AND source_id=?",
            (uid, now, source, source_id),
        )

        members = conn.execute(
            "SELECT source, source_id FROM residual_pool WHERE status='clustered' "
            "AND cluster_source=? AND cluster_source_id=?",
            (source, source_id),
        ).fetchall()
        for m in members:
            m_fields = _residual_field_mapping(conn, m["source"], m["source_id"]) or {}
            _write_crosswalk(conn, uid, m["source"], m["source_id"], "accepted", 0.95, "residual_cluster_member")
            m_wd_appid = m_fields.get("_steam_appid")
            if m_wd_appid:
                _write_crosswalk(conn, uid, "steam", str(m_wd_appid), "accepted", 0.9, "residual_wd_p1733")
            _fill_residual_member_fields(conn, uid, m_fields, now)
            conn.execute(
                "UPDATE residual_pool SET admitted_game_uid=?, updated_at=? WHERE source=? AND source_id=?",
                (uid, now, m["source"], m["source_id"]),
            )

        n_admitted += 1
        if n_admitted % 2000 == 0:
            conn.commit()
            print(f"  ...{n_admitted}/{len(heads)} residual rows admitted so far", flush=True)

    conn.commit()
    return {
        "residual_admitted": n_admitted,
        "games_total": conn.execute("SELECT COUNT(*) FROM games").fetchone()[0],
    }


# ---------------------------------------------------------------------------
# Residual review CSV (dedicated — never touches the main review_queue.csv
# or the crosswalk; see UNION_REBUILD_PLAN.md critical hole #2)
# ---------------------------------------------------------------------------

RESIDUAL_REVIEW_FIELDS = [
    "source", "source_id", "title", "year", "exclude_reason",
    "candidate_game_uid", "candidate_gnv_id", "candidate_title", "confidence",
    "decision",
]


def export_residual_review(conn: sqlite3.Connection, path) -> int:
    """One row per residual_pool entry needing a human decision. `decision`
    column: 'dup' (excluded permanently, no row/link ever created) | 'new'
    (sent back to the survivor pool for the next residuals/admit-residuals
    pass). Blank rows are left for later."""
    rows = conn.execute(
        """
        SELECT rp.source, rp.source_id, rp.title, rp.year, rp.exclude_reason,
               rp.matched_game_uid, rp.confidence,
               g.game_title AS candidate_title, COALESCE(g.gnv_id, g.legacy_gnv_id) AS candidate_gnv_id
        FROM residual_pool rp
        LEFT JOIN games g ON g.game_uid = rp.matched_game_uid
        WHERE rp.status = 'pending_review'
        ORDER BY rp.source, rp.confidence DESC
        """
    ).fetchall()

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=RESIDUAL_REVIEW_FIELDS)
        writer.writeheader()
        for r in rows:
            writer.writerow({
                "source": r["source"], "source_id": r["source_id"], "title": r["title"], "year": r["year"],
                "exclude_reason": r["exclude_reason"] or "near_dup_of_answered",
                "candidate_game_uid": r["matched_game_uid"], "candidate_gnv_id": r["candidate_gnv_id"],
                "candidate_title": r["candidate_title"],
                "confidence": round(r["confidence"], 3) if r["confidence"] is not None else None,
                "decision": "",
            })
    return len(rows)


def apply_residual_reviews(conn: sqlite3.Connection, path) -> dict:
    """Apply human decisions from a reviewed residual_review.csv.

    'dup' -> permanently excluded (no row, no link, ever).
    'new' -> status='human_confirmed_new', NOT reset to plain NULL. A row
    only reaches review because some heuristic flagged it (bundle_keyword,
    colon_prefix_port, possible_year_skew_dup, a near-dup match) — if it were
    cleared back to undecided, the very next `scripts discover residuals` run
    would re-run that same deterministic heuristic against the same title
    and re-flag it, silently undoing the human's decision forever. The
    'human_confirmed_new' status is skipped by every re-matching/heuristic
    step (they all filter `status IS NULL`) but IS picked up by clustering
    (`_residual_cluster`), so the row proceeds straight to becoming its own
    new_row or joining a cluster on the next `admit-residuals` pass.

    Blank rows are skipped.
    """
    now = now_iso()
    n_dup = n_new = n_skipped = 0
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            decision = (row.get("decision") or "").strip().lower()
            if not decision:
                n_skipped += 1
                continue
            source, source_id = row["source"], row["source_id"]
            if decision == "dup":
                conn.execute(
                    "UPDATE residual_pool SET status='excluded', exclude_reason='human_dup', updated_at=? "
                    "WHERE source=? AND source_id=?",
                    (now, source, source_id),
                )
                n_dup += 1
            elif decision == "new":
                conn.execute(
                    "UPDATE residual_pool SET status='human_confirmed_new', exclude_reason=NULL, "
                    "matched_game_uid=NULL, confidence=NULL, updated_at=? WHERE source=? AND source_id=?",
                    (now, source, source_id),
                )
                n_new += 1
    conn.commit()
    return {
        "residual_review_dup": n_dup,
        "residual_review_new": n_new,
        "residual_review_skipped_blank": n_skipped,
    }


def residual_report_text(conn: sqlite3.Connection, config: Config) -> str:
    def one(sql, *params):
        return conn.execute(sql, params).fetchone()[0]

    total = one("SELECT COUNT(*) FROM residual_pool")
    n_new_rows = one("SELECT COUNT(*) FROM residual_pool WHERE status='new_row'")
    n_admitted = one("SELECT COUNT(*) FROM residual_pool WHERE admitted_game_uid IS NOT NULL")
    n_pending_review = one("SELECT COUNT(*) FROM residual_pool WHERE status='pending_review'")

    lines = [
        f"# Residual admission report — {datetime.now().isoformat(timespec='seconds')}",
        "",
        f"- Residual pool total: {total}",
        f"- **New rows (cluster heads — will admit as their own game): {n_new_rows}**",
        f"- Already admitted: {n_admitted}",
        f"- **Pending human review: {n_pending_review}** (see residual_review.csv)",
        "",
        "## By status",
    ]
    for status, n in conn.execute(
        "SELECT status, COUNT(*) FROM residual_pool GROUP BY status ORDER BY 2 DESC"
    ).fetchall():
        lines.append(f"- {status or '(undecided)'}: {n}")

    lines += ["", "## By source / status"]
    for source, status, n in conn.execute(
        "SELECT source, status, COUNT(*) FROM residual_pool GROUP BY source, status ORDER BY source, 3 DESC"
    ).fetchall():
        lines.append(f"- {source} / {status or '(undecided)'}: {n}")

    lines += ["", "## Exclusion / review reasons"]
    for reason, n in conn.execute(
        "SELECT exclude_reason, COUNT(*) FROM residual_pool WHERE exclude_reason IS NOT NULL "
        "GROUP BY exclude_reason ORDER BY 2 DESC"
    ).fetchall():
        lines.append(f"- {reason}: {n}")

    lines += ["", "## Sample new rows (first 20)"]
    for r in conn.execute(
        "SELECT source, source_id, title, year FROM residual_pool WHERE status='new_row' ORDER BY year DESC LIMIT 20"
    ).fetchall():
        lines.append(f"- [{r['source']}:{r['source_id']}] {r['title']!r} ({r['year']})")

    lines += ["", "## Sample pending review (first 20)"]
    for r in conn.execute(
        "SELECT source, source_id, title, year, exclude_reason, matched_game_uid, confidence "
        "FROM residual_pool WHERE status='pending_review' ORDER BY confidence DESC LIMIT 20"
    ).fetchall():
        score = round(r["confidence"], 3) if r["confidence"] is not None else None
        lines.append(
            f"- [{r['source']}:{r['source_id']}] {r['title']!r} ({r['year']}) — "
            f"{r['exclude_reason'] or 'near_dup_of_answered'}, candidate game_uid={r['matched_game_uid']}, score={score}"
        )

    return "\n".join(lines)
