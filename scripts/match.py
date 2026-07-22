"""Entity resolution: match staging records from each source against the
canonical `games` table, with deterministic crosswalks first and fuzzy
title/year/platform/developer scoring as the fallback (PLAN.md Section 3).
"""

from __future__ import annotations

import csv
import sqlite3
from collections import defaultdict
from datetime import date

from rapidfuzz import fuzz

from scripts.config import Config
from scripts.normalize import norm_company, norm_platforms, norm_title, title_keys
from scripts.sources.base import now_iso
from scripts.sources.igdb import DROP_CATEGORIES, KEEP_CATEGORIES

STEAM_URL_PREFIX = "https://store.steampowered.com/app/"


def _year_from_iso(iso_date: str | None) -> int | None:
    if not iso_date:
        return None
    try:
        return int(str(iso_date)[:4])
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# In-memory blocking index over `games`
# ---------------------------------------------------------------------------


class GamesIndex:
    def __init__(self, conn: sqlite3.Connection, edition_suffixes: list[str]):
        rows = conn.execute("SELECT * FROM games").fetchall()
        self._ingest((dict(r) for r in rows), edition_suffixes)

    @classmethod
    def from_rows(cls, rows, edition_suffixes: list[str]) -> "GamesIndex":
        """Alternate constructor over arbitrary row dicts (e.g. the discovery
        pool indexed by igdb_id) instead of the `games` table. Each row needs
        the same keys the games-table path uses: game_uid, game_title,
        first_released, platform_list, developer."""
        self = cls.__new__(cls)
        self._ingest(rows, edition_suffixes)
        return self

    def _ingest(self, rows, edition_suffixes: list[str]) -> None:
        self.by_uid: dict[int, dict] = {}
        self.by_norm_key: dict[str, list[int]] = defaultdict(list)
        self.by_edition_key: dict[str, list[int]] = defaultdict(list)
        self.by_prefix: dict[str, list[int]] = defaultdict(list)

        for d in rows:
            norm_key, edition_key, _ = title_keys(d["game_title"], edition_suffixes)
            d["_norm_key"] = norm_key
            d["_edition_key"] = edition_key
            d["_year"] = _year_from_iso(d["first_released"])
            d["_platforms"] = set(norm_platforms(d["platform_list"], sep="|")) if d["platform_list"] else set()
            d["_developer_norm"] = norm_company(d["developer"])
            uid = d["game_uid"]
            self.by_uid[uid] = d
            self.by_norm_key[norm_key].append(uid)
            self.by_edition_key[edition_key].append(uid)
            prefix = " ".join(norm_key.split(" ")[:2])
            if prefix:
                self.by_prefix[prefix].append(uid)

    def candidates(
        self, title: str, year: int | None, edition_suffixes: list[str],
        year_window: int | None = 1,
    ) -> list[int]:
        """`year_window=None` disables the year filter entirely — used by the
        residual wide-year duplicate pass to catch console/PC port-date skew
        that the default ±1 window would hide."""
        norm_key, edition_key, _ = title_keys(title, edition_suffixes)
        prefix = " ".join(norm_key.split(" ")[:2])
        uids = set(self.by_norm_key.get(norm_key, []))
        uids |= set(self.by_edition_key.get(edition_key, []))
        if prefix:
            uids |= set(self.by_prefix.get(prefix, []))

        out = []
        for uid in uids:
            gy = self.by_uid[uid]["_year"]
            if (
                year_window is not None and year is not None and gy is not None
                and abs(year - gy) > year_window
            ):
                continue
            out.append(uid)
        return out


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def score_match(
    src_title: str,
    src_year: int | None,
    src_platforms: list[str] | None,
    src_developer: str | None,
    game: dict,
    edition_suffixes: list[str],
    weights: dict[str, float],
) -> float:
    """Weighted average over whichever signals are actually available on
    both sides. Title is always present; year/platform/developer are each
    dropped from both the numerator and the denominator when missing on
    either side, rather than defaulting to a neutral 0.5 — some sources
    (Metacritic's catalog browse, Wikidata entities) structurally never
    carry platform/developer, and a fixed neutral default would otherwise
    cap even an exact title+year match below the auto-accept bar. A signal
    that IS present but conflicts (wrong platform, different studio) still
    pulls the score down for real."""
    norm1, edk1, _ = title_keys(src_title, edition_suffixes)
    norm2, edk2 = game["_norm_key"], game["_edition_key"]
    combos = [(norm1, norm2), (norm1, edk2), (edk1, norm2), (edk1, edk2)]
    title_sim = max(fuzz.token_set_ratio(a, b) for a, b in combos) / 100.0

    weighted_sum = weights["title"] * title_sim
    total_weight = weights["title"]

    gy = game["_year"]
    if src_year is not None and gy is not None:
        diff = abs(src_year - gy)
        year_score = 1.0 if diff == 0 else (0.7 if diff == 1 else 0.0)
        weighted_sum += weights["year"] * year_score
        total_weight += weights["year"]

    game_platforms = game["_platforms"]
    src_platforms_set = set(src_platforms or [])
    if src_platforms_set and game_platforms:
        inter = len(src_platforms_set & game_platforms)
        union = len(src_platforms_set | game_platforms)
        platform_score = inter / union
        weighted_sum += weights["platform"] * platform_score
        total_weight += weights["platform"]

    if src_developer and game["_developer_norm"]:
        dev_score = fuzz.token_set_ratio(norm_company(src_developer), game["_developer_norm"]) / 100.0
        weighted_sum += weights["developer"] * dev_score
        total_weight += weights["developer"]

    return weighted_sum / total_weight


def all_matches(
    index: GamesIndex,
    src_title: str,
    src_year: int | None,
    src_platforms: list[str] | None,
    src_developer: str | None,
    edition_suffixes: list[str],
    weights: dict[str, float],
) -> list[tuple[int, float]]:
    """All blocking candidates scored, sorted score DESC (uid ASC on ties so
    the ordering — and everything downstream, e.g. assign_best_first — is
    deterministic across runs)."""
    candidate_uids = index.candidates(src_title, src_year, edition_suffixes)
    scored = [
        (uid, score_match(src_title, src_year, src_platforms, src_developer, index.by_uid[uid], edition_suffixes, weights))
        for uid in candidate_uids
    ]
    scored.sort(key=lambda t: (-t[1], t[0]))
    return scored


def best_match(
    index: GamesIndex,
    src_title: str,
    src_year: int | None,
    src_platforms: list[str] | None,
    src_developer: str | None,
    edition_suffixes: list[str],
    weights: dict[str, float],
) -> tuple[int | None, float, float]:
    """Returns (best_game_uid_or_None, best_score, runner_up_score)."""
    scored = all_matches(index, src_title, src_year, src_platforms, src_developer, edition_suffixes, weights)
    if not scored:
        return None, 0.0, 0.0
    best_uid, best_score = scored[0]
    runner_up = scored[1][1] if len(scored) > 1 else 0.0
    return best_uid, best_score, runner_up


def assign_best_first(
    candidates_by_source_id: dict,
    config: Config,
    taken_uids: set | None = None,
    taken_source_ids: set | None = None,
) -> tuple[list[tuple], list[tuple], dict]:
    """Global one-to-one assignment of source rows to target uids, best score
    first — the fix for the greedy slot-stealing bug where the first source
    row to claim a uid in crawl order kept it forever (verified victim:
    Metacritic's 'half-life-alyx-final-hours' documentary page beat the real
    'half-life-alyx' slug to IGDB's Half-Life: Alyx).

    `candidates_by_source_id`: source_id -> list of (uid, score), sorted
    score DESC (all_matches output). `taken_uids`/`taken_source_ids` seed
    claims made by earlier deterministic steps (legacy links, P1733, ...).

    All proposals above auto_reject go into one max-heap. Popping best-first:
    if the uid is already claimed, the source row advances to its next
    unclaimed candidate and re-enters the heap; otherwise decide() runs with
    runner-up = the row's next-best still-unclaimed candidate. 'accepted'
    claims both sides; 'pending' is recorded report-only (the row stops —
    ambiguity is its answer, same as the old per-row behavior).

    Returns (accepted, pending, stats) where accepted/pending are lists of
    (source_id, uid, score). stats counts uid contests decided within
    min_margin — a new failure mode vs the per-row code (the winner takes the
    uid with no ambiguity flag), surfaced for report visibility.
    """
    import heapq

    auto_reject = config.get("matching", "auto_reject", default=0.60)
    min_margin = config.get("matching", "min_margin", default=0.05)
    taken_uids = set(taken_uids or ())
    taken_source_ids = set(taken_source_ids or ())

    # Per source row: its candidate list (filtered to > auto_reject) and a
    # cursor into it. Heap entries carry the cursor position so a stale entry
    # (row already advanced past it) can be detected and dropped.
    rows: dict = {}
    heap: list[tuple] = []
    for sid, cands in candidates_by_source_id.items():
        if sid in taken_source_ids:
            continue
        cands = [(uid, score) for uid, score in cands if score > auto_reject]
        if not cands:
            continue
        rows[sid] = {"cands": cands, "pos": 0}
        uid, score = cands[0]
        heapq.heappush(heap, (-score, str(sid), sid, 0))

    accepted: list[tuple] = []
    pending: list[tuple] = []
    # (sid, uid, score) for rows whose every candidate above auto_reject was
    # claimed by someone else — reported separately from "no candidate at
    # all" because it's often a genuine near-duplicate of whatever won (e.g.
    # a documentary-page Metacritic slug losing to the real game's slug):
    # callers that admit unmatched source rows as new records (the residual
    # pipeline) MUST treat these as review candidates, not as "no match,
    # safe to admit as new" — otherwise the near-dup silently becomes a
    # second row for the same game once its one real candidate is already
    # taken by the correct claim.
    exhausted: list[tuple] = []
    won_score_by_uid: dict = {}
    n_contested = 0
    contested_samples: list[tuple] = []

    def _advance(sid) -> None:
        """Move a row's cursor to its next unclaimed candidate (if any) and
        re-push; rows that run out are recorded in `exhausted` against the
        best candidate they had (almost always the one that beat them)."""
        row = rows[sid]
        pos = row["pos"] + 1
        while pos < len(row["cands"]) and row["cands"][pos][0] in taken_uids:
            pos += 1
        row["pos"] = pos
        if pos < len(row["cands"]):
            uid, score = row["cands"][pos]
            heapq.heappush(heap, (-score, str(sid), sid, pos))
        else:
            best_uid, best_score = row["cands"][0]
            exhausted.append((sid, best_uid, best_score))

    while heap:
        neg_score, _, sid, pos = heapq.heappop(heap)
        row = rows[sid]
        if pos != row["pos"]:
            continue  # stale entry; the row already advanced
        uid, score = row["cands"][pos]
        if uid in taken_uids:
            if uid in won_score_by_uid and won_score_by_uid[uid] - score < min_margin:
                n_contested += 1
                if len(contested_samples) < 20:
                    contested_samples.append((sid, uid, score, won_score_by_uid[uid]))
            _advance(sid)
            continue

        runner_up = 0.0
        for next_uid, next_score in row["cands"][pos + 1:]:
            if next_uid not in taken_uids:
                runner_up = next_score
                break

        decision = decide(score, runner_up, config)
        if decision == "accepted":
            accepted.append((sid, uid, score))
            taken_uids.add(uid)
            taken_source_ids.add(sid)
            won_score_by_uid[uid] = score
        elif decision == "pending":
            pending.append((sid, uid, score))
        # non_match can't occur: proposals were filtered to > auto_reject.

    stats = {
        "assign_accepted": len(accepted),
        "assign_pending": len(pending),
        "assign_exhausted": len(exhausted),
        "exhausted": exhausted,
        "uid_contested_within_margin": n_contested,
        "uid_contested_samples": contested_samples,
    }
    return accepted, pending, stats


def decide(best_score: float, runner_up: float, config: Config) -> str:
    auto_accept = config.get("matching", "auto_accept", default=0.92)
    auto_reject = config.get("matching", "auto_reject", default=0.60)
    min_margin = config.get("matching", "min_margin", default=0.05)

    if best_score >= auto_accept and (best_score - runner_up) >= min_margin:
        return "accepted"
    if best_score <= auto_reject:
        return "non_match"
    return "pending"


def _weights(config: Config) -> dict[str, float]:
    return {
        "title": config.get("matching", "weight_title", default=0.60),
        "year": config.get("matching", "weight_year", default=0.20),
        "platform": config.get("matching", "weight_platform", default=0.10),
        "developer": config.get("matching", "weight_developer", default=0.10),
    }


def _write_crosswalk(
    conn: sqlite3.Connection,
    game_uid: int,
    source: str,
    source_id: str,
    status: str,
    confidence: float,
    method: str,
) -> bool:
    """Returns True iff a row was actually inserted (False on either
    conflict — already linked to a different game/source pair, or a second
    'accepted' proposal for a game/source that already has one)."""
    cur = conn.execute(
        """
        INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(source, source_id) DO NOTHING
        ON CONFLICT(game_uid, source) WHERE status='accepted' DO NOTHING
        """,
        (game_uid, source, source_id, status, confidence, method, now_iso()),
    )
    return cur.rowcount > 0


def _already_linked_source_ids(conn: sqlite3.Connection, source: str) -> set[str]:
    rows = conn.execute("SELECT source_id FROM crosswalk WHERE source = ?", (source,)).fetchall()
    return {r["source_id"] for r in rows}


# ---------------------------------------------------------------------------
# IGDB matching (the backbone — run before any other source)
# ---------------------------------------------------------------------------


def match_igdb(conn: sqlite3.Connection, config: Config) -> tuple[dict, list[dict]]:
    """Returns (stats, unmatched_rows). unmatched_rows covers IGDB titles that
    never reach review_queue.csv today — scored too low to even go 'pending'
    ('below_threshold'), or shared no blocking key with any games row at all
    ('no_candidates') — so a DLC/expansion title whose base game isn't in the
    masterlist doesn't just silently vanish; see write_unmatched_report()."""
    edition_suffixes = config.edition_suffixes
    weights = _weights(config)
    index = GamesIndex(conn, edition_suffixes)

    already_linked = _already_linked_source_ids(conn, "igdb")
    accepted_game_uids = {
        row["game_uid"]
        for row in conn.execute("SELECT game_uid FROM crosswalk WHERE source='igdb' AND status='accepted'")
    }
    igdb_rows = conn.execute(
        "SELECT igdb_id, name, first_release_date, platforms, developer FROM stg_igdb"
    ).fetchall()

    n_accepted = n_pending = n_non_match = n_no_candidates = n_redundant = 0
    unmatched_rows: list[dict] = []
    for r in igdb_rows:
        igdb_id = str(r["igdb_id"])
        if igdb_id in already_linked:
            continue
        if not r["name"]:
            continue

        src_year = _year_from_iso(r["first_release_date"])
        src_platforms = norm_platforms(r["platforms"], sep="|")

        best_uid, best_score, runner_up = best_match(
            index, r["name"], src_year, src_platforms, r["developer"], edition_suffixes, weights
        )
        if best_uid is None:
            n_no_candidates += 1
            unmatched_rows.append(
                {
                    "igdb_id": igdb_id,
                    "source_title": r["name"],
                    "source_year": src_year,
                    "reason": "no_candidates",
                    "best_score": "",
                    "closest_candidate_gnv_id": "",
                    "closest_candidate_title": "",
                }
            )
            continue

        if best_uid in accepted_game_uids:
            # Some other IGDB entry already has the accepted link to this
            # game. Whatever this row's own score would be, proposing it
            # against an already-answered game is redundant catalog noise
            # (an edition/SKU variant), not a genuine second opinion worth
            # reviewing — skip rather than cluttering the review queue.
            n_redundant += 1
            continue

        decision = decide(best_score, runner_up, config)
        if decision == "accepted":
            inserted = _write_crosswalk(conn, best_uid, "igdb", igdb_id, "accepted", best_score, "fuzzy_auto")
            if inserted:
                n_accepted += 1
                accepted_game_uids.add(best_uid)
            else:
                n_redundant += 1
        elif decision == "pending":
            _write_crosswalk(conn, best_uid, "igdb", igdb_id, "pending", best_score, "fuzzy_auto")
            n_pending += 1
        else:
            n_non_match += 1
            # Persist as a permanent negative memory (same as a human
            # reject) so this igdb_id isn't silently re-scored forever, and
            # record the closest candidate so a human can sanity-check
            # whether its base game is already in the masterlist.
            _write_crosswalk(conn, best_uid, "igdb", igdb_id, "rejected", best_score, "fuzzy_auto_reject")
            cand = index.by_uid[best_uid]
            unmatched_rows.append(
                {
                    "igdb_id": igdb_id,
                    "source_title": r["name"],
                    "source_year": src_year,
                    "reason": "below_threshold",
                    "best_score": round(best_score, 3),
                    "closest_candidate_gnv_id": cand.get("gnv_id") or cand.get("legacy_gnv_id") or "",
                    "closest_candidate_title": cand.get("game_title") or "",
                }
            )

    conn.commit()
    stats = {
        "igdb_matched_accepted": n_accepted,
        "igdb_matched_pending": n_pending,
        "igdb_non_match": n_non_match,
        "igdb_no_candidates": n_no_candidates,
        "igdb_redundant_edition_skipped": n_redundant,
        "igdb_total_considered": len(igdb_rows),
    }
    return stats, unmatched_rows


UNMATCHED_REPORT_FIELDS = [
    "igdb_id",
    "source_title",
    "source_year",
    "reason",
    "best_score",
    "closest_candidate_gnv_id",
    "closest_candidate_title",
]


def write_unmatched_report(rows: list[dict], path) -> int:
    """CSV audit list for IGDB titles that never reach review_queue.csv —
    the 'below_threshold' and 'no_candidates' buckets from match_igdb(). Not
    a decision file (nothing here is applied back); just visibility so a
    DLC/expansion title with no matching base game in the masterlist doesn't
    disappear without a trace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=UNMATCHED_REPORT_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    return len(rows)


def propagate_steam_from_igdb(conn: sqlite3.Connection) -> dict:
    """Accepted IGDB matches whose IGDB row carries a Steam appid become
    accepted GNV<->Steam crosswalk entries (confidence 0.99, no fuzzing)."""
    rows = conn.execute(
        """
        SELECT cw.game_uid, si.steam_appid
        FROM crosswalk cw
        JOIN stg_igdb si ON si.igdb_id = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'igdb' AND cw.status = 'accepted' AND si.steam_appid IS NOT NULL
        """
    ).fetchall()
    n = 0
    for r in rows:
        _write_crosswalk(conn, r["game_uid"], "steam", str(r["steam_appid"]), "accepted", 0.99, "igdb_external")
        n += 1
    conn.commit()
    return {"steam_crosswalks_from_igdb": n}


def propagate_wikipedia_from_igdb(conn: sqlite3.Connection, config: Config) -> dict:
    """Fill games.url_wikipedia + wikidata crosswalk for accepted IGDB matches
    where the game had no seeded Wikipedia URL, using IGDB's websites field."""
    from scripts.sources.base import RateLimiter, get_session
    from scripts.sources.wikidata import extract_enwiki_title, resolve_titles_to_qids

    rows = conn.execute(
        """
        SELECT cw.game_uid, si.wikipedia_url
        FROM crosswalk cw
        JOIN stg_igdb si ON si.igdb_id = CAST(cw.source_id AS INTEGER)
        JOIN games g ON g.game_uid = cw.game_uid
        WHERE cw.source = 'igdb' AND cw.status = 'accepted'
          AND si.wikipedia_url IS NOT NULL AND g.url_wikipedia IS NULL
        """
    ).fetchall()

    title_to_uids: dict[str, list[int]] = defaultdict(list)
    title_to_url: dict[str, str] = {}
    for r in rows:
        title = extract_enwiki_title(r["wikipedia_url"])
        if not title:
            continue
        title_to_uids[title].append(r["game_uid"])
        title_to_url[title] = r["wikipedia_url"]

    if not title_to_uids:
        return {"wikipedia_filled_from_igdb": 0}

    rate_limiter = RateLimiter(config.get("rate_limits", "wikidata_api", default=2.0))
    session = get_session()
    resolved, _unresolved = resolve_titles_to_qids(session, rate_limiter, list(title_to_uids.keys()))

    now = now_iso()
    n_filled = 0
    for title, uids in title_to_uids.items():
        qid = resolved.get(title.casefold())
        for uid in uids:
            conn.execute(
                "UPDATE games SET url_wikipedia = ?, updated_at = ? WHERE game_uid = ?",
                (title_to_url[title], now, uid),
            )
            n_filled += 1
            if qid:
                conn.execute(
                    """
                    INSERT INTO stg_wikidata (qid, title, enwiki_title, fetched_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(qid) DO UPDATE SET enwiki_title=excluded.enwiki_title, fetched_at=excluded.fetched_at
                    """,
                    (qid, title, title, now),
                )
                _write_crosswalk(conn, uid, "wikidata", qid, "accepted", 0.95, "igdb_websites")

    conn.commit()
    return {"wikipedia_filled_from_igdb": n_filled}


def reconcile_igdb_category_conflicts(conn: sqlite3.Connection) -> dict:
    """Fix cases where a DLC/expansion/bundle IGDB entry won the single
    'accepted' crosswalk slot for a game_uid ahead of the true main-game
    entry.

    Root cause: each IGDB row independently searches for its own best-
    matching `games` row. A DLC/expansion titled "X: Foo Pack" shares its
    first two tokens with a masterlist row titled just "X", so blocking
    treats them as candidates for the same target — and rapidfuzz's
    token_set_ratio scores subset titles very high (X's tokens are a subset
    of "X: Foo Pack"'s), so the DLC entry can outright out-decide the real
    "X" entry for that slot depending on processing order and each row's own
    runner-up margin. Confirmed live: "Red Dead Redemption", "Watch Dogs",
    "Mafia II", and "The Legend of Zelda: Breath of the Wild" all had this
    happen (see PLAN.md).

    For every game_uid whose accepted IGDB link has a non-main category,
    first check whether the legacy row's own title is an exact (normalized)
    match for that IGDB entry's own name — if so, the match is correct as-is
    (the legacy row genuinely *is* that DLC/expansion, e.g. "Grand Theft
    Auto IV: The Lost and Damned") and must be left alone so build.py drops
    it as intended; reconciling it away would wrongly resurrect a DLC as a
    "kept" game. Only when the titles *don't* match closely — the real
    false-positive case, e.g. legacy "Red Dead Redemption" auto-matched to
    IGDB's "Red Dead Redemption: Legends and Killers" DLC — do we look for a
    same-game_uid candidate (any status) that IS main-game-like, preferring
    the bad entry's own `parent_game`, and swap: demote the bad link to
    rejected, promote the good one to accepted. If no such candidate exists,
    still demote the bad link (leaving the game with no IGDB link is safer
    than keeping a wrong one) and count it as orphaned.
    """
    drop_placeholders = ",".join(str(c) for c in DROP_CATEGORIES)
    keep_placeholders = ",".join(str(c) for c in KEEP_CATEGORIES)

    rows = conn.execute(
        f"""
        SELECT cw.game_uid, cw.source_id AS bad_igdb_id, si.category, si.parent_igdb_id,
               si.name AS igdb_name, g.game_title AS legacy_title
        FROM crosswalk cw
        JOIN stg_igdb si ON si.igdb_id = CAST(cw.source_id AS INTEGER)
        JOIN games g ON g.game_uid = cw.game_uid
        WHERE cw.source = 'igdb' AND cw.status = 'accepted'
          AND si.category IN ({drop_placeholders})
        """
    ).fetchall()

    now = now_iso()
    n_fixed = n_orphaned = n_correct_dlc_match = 0

    for r in rows:
        if norm_title(r["legacy_title"]) == norm_title(r["igdb_name"]):
            # Exact title match: the legacy row genuinely is this DLC/
            # expansion/bundle. Leave it accepted so build.py drops it.
            n_correct_dlc_match += 1
            continue

        uid = r["game_uid"]
        bad_id = r["bad_igdb_id"]
        parent_id = r["parent_igdb_id"]

        candidate_igdb_id = None
        if parent_id:
            pr = conn.execute(
                "SELECT source_id FROM crosswalk WHERE game_uid=? AND source='igdb' AND source_id=?",
                (uid, str(parent_id)),
            ).fetchone()
            if pr:
                candidate_igdb_id = pr["source_id"]

        if not candidate_igdb_id:
            alt = conn.execute(
                f"""
                SELECT cw2.source_id FROM crosswalk cw2
                JOIN stg_igdb si2 ON si2.igdb_id = CAST(cw2.source_id AS INTEGER)
                WHERE cw2.game_uid=? AND cw2.source='igdb' AND cw2.source_id != ?
                  AND si2.category IN ({keep_placeholders})
                ORDER BY cw2.confidence DESC
                LIMIT 1
                """,
                (uid, bad_id),
            ).fetchone()
            if alt:
                candidate_igdb_id = alt["source_id"]

        conn.execute(
            "UPDATE crosswalk SET status='rejected', method='category_reconciliation', decided_at=? "
            "WHERE game_uid=? AND source='igdb' AND source_id=?",
            (now, uid, bad_id),
        )
        if candidate_igdb_id:
            conn.execute(
                "UPDATE crosswalk SET status='accepted', method='category_reconciliation', decided_at=? "
                "WHERE game_uid=? AND source='igdb' AND source_id=?",
                (now, uid, candidate_igdb_id),
            )
            n_fixed += 1
        else:
            n_orphaned += 1

    conn.commit()
    return {
        "category_conflicts_fixed": n_fixed,
        "category_conflicts_orphaned": n_orphaned,
        "correct_dlc_matches_left_alone": n_correct_dlc_match,
    }


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

REVIEW_QUEUE_FIELDS = [
    "source",
    "source_id",
    "source_title",
    "source_year",
    "candidate_game_uid",
    "candidate_gnv_id",
    "candidate_title",
    "candidate_year",
    "score",
    "other_candidate_count",
    "source_has_subtitle",
    "base_game_gnv_id",
    "base_game_title",
    "decision",
]


def _colon_prefix(title: str | None) -> str | None:
    """Text before the first colon, e.g. 'Borderlands 3' from
    'Borderlands 3: Moxxi's Heist...'. None if there's no colon at all —
    most main-game titles use colons too, so this is just a lookup key,
    not a DLC/edition classifier."""
    if not title or ":" not in title:
        return None
    prefix = title.split(":", 1)[0].strip()
    return prefix or None


def _base_title_index(conn: sqlite3.Connection) -> dict[str, dict]:
    """norm_title(game_title) -> {gnv_id, game_title} for every `games` row,
    first-seen-wins. Used to check whether the part of a source title before
    a colon already has its own row in the masterlist (a DLC/edition-pack
    title's implied base game)."""
    out: dict[str, dict] = {}
    rows = conn.execute("SELECT game_title, gnv_id, legacy_gnv_id FROM games").fetchall()
    for r in rows:
        key = norm_title(r["game_title"])
        if key not in out:
            out[key] = {"gnv_id": r["gnv_id"] or r["legacy_gnv_id"], "game_title": r["game_title"]}
    return out

# Where to look up a source's own title/year, per source, for review-queue
# rendering.
_SOURCE_LOOKUP = {
    "igdb": ("SELECT name, first_release_date FROM stg_igdb WHERE igdb_id = ?", "name", "first_release_date"),
    "metacritic": ("SELECT title, release_date FROM stg_metacritic WHERE slug = ?", "title", "release_date"),
    "hltb": (
        "SELECT title, CASE WHEN release_year IS NULL THEN NULL ELSE release_year || '-01-01' END AS release_date "
        "FROM stg_hltb WHERE hltb_id = ?",
        "title", "release_date",
    ),
    "wikidata": ("SELECT title, pub_date FROM stg_wikidata WHERE qid = ?", "title", "pub_date"),
    "steam": ("SELECT name, release_date FROM stg_steam WHERE appid = ?", "name", "release_date"),
}


def export_review_queue(conn: sqlite3.Connection, path) -> int:
    """One row per (source, game) that still needs a decision — the single
    highest-confidence pending candidate. Excludes games that already have
    an *accepted* link for that source (a lower-scoring pending proposal
    against an already-answered game is noise, not something to review).
    Other, lower-scoring pending proposals for the same game+source are
    collapsed into `other_candidate_count` rather than each getting their
    own row; if you reject the shown candidate, re-run this export to surface
    the next-best one."""
    rows = conn.execute(
        """
        WITH ranked AS (
            SELECT cw.*,
                   ROW_NUMBER() OVER (
                       PARTITION BY cw.source, cw.game_uid
                       ORDER BY cw.confidence DESC, cw.source_id ASC
                   ) AS rn,
                   COUNT(*) OVER (PARTITION BY cw.source, cw.game_uid) AS candidate_count
            FROM crosswalk cw
            WHERE cw.status = 'pending'
              AND NOT EXISTS (
                  SELECT 1 FROM crosswalk a
                  WHERE a.source = cw.source AND a.game_uid = cw.game_uid AND a.status = 'accepted'
              )
        )
        SELECT r.source, r.source_id, r.game_uid, r.confidence, r.candidate_count,
               g.game_title AS candidate_title, g.first_released AS candidate_released,
               COALESCE(g.gnv_id, g.legacy_gnv_id) AS candidate_gnv_id
        FROM ranked r
        JOIN games g ON g.game_uid = r.game_uid
        WHERE r.rn = 1
        ORDER BY r.source, r.confidence DESC
        """
    ).fetchall()

    base_index = _base_title_index(conn)

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=REVIEW_QUEUE_FIELDS)
        writer.writeheader()
        for r in rows:
            src_title, src_year = None, None
            lookup = _SOURCE_LOOKUP.get(r["source"])
            if lookup:
                sql, title_col, date_col = lookup
                sr = conn.execute(sql, (r["source_id"],)).fetchone()
                if sr:
                    src_title = sr[title_col]
                    src_year = _year_from_iso(sr[date_col])

            prefix = _colon_prefix(src_title)
            base_match = base_index.get(norm_title(prefix)) if prefix else None

            writer.writerow(
                {
                    "source": r["source"],
                    "source_id": r["source_id"],
                    "source_title": src_title,
                    "source_year": src_year,
                    "candidate_game_uid": r["game_uid"],
                    "candidate_gnv_id": r["candidate_gnv_id"],
                    "candidate_title": r["candidate_title"],
                    "candidate_year": _year_from_iso(r["candidate_released"]),
                    "score": round(r["confidence"], 3) if r["confidence"] is not None else None,
                    "other_candidate_count": r["candidate_count"] - 1,
                    "source_has_subtitle": "yes" if prefix else "",
                    "base_game_gnv_id": base_match["gnv_id"] if base_match else "",
                    "base_game_title": base_match["game_title"] if base_match else "",
                    "decision": "",
                }
            )
    return len(rows)


def apply_review_decisions(conn: sqlite3.Connection, path) -> dict:
    """decision column: 'accept' | 'reject' | 'new' (blank rows are skipped)."""
    n_accept = n_reject = n_new = n_skipped = n_accept_blocked = 0
    now = now_iso()
    with open(path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            decision = (row.get("decision") or "").strip().lower()
            if not decision:
                n_skipped += 1
                continue
            source, source_id = row["source"], row["source_id"]
            if decision == "accept":
                # Guard against ux_crosswalk_accepted: a stale CSV (or a
                # hand-edited row) could target a game that already gained
                # an accepted link for this source since the queue was
                # exported — that UPDATE would collide with the partial
                # unique index. Skip with a warning instead of crashing.
                game_uid = row.get("candidate_game_uid")
                if game_uid:
                    already = conn.execute(
                        "SELECT 1 FROM crosswalk WHERE source=? AND game_uid=? AND status='accepted' AND source_id!=?",
                        (source, int(game_uid), source_id),
                    ).fetchone()
                    if already:
                        print(
                            f"  WARNING: skipping accept for {source}:{source_id} -> game_uid={game_uid} "
                            f"— that game already has an accepted {source} link. Re-export the review queue."
                        )
                        n_accept_blocked += 1
                        continue
                conn.execute(
                    "UPDATE crosswalk SET status='accepted', method='human', decided_at=? "
                    "WHERE source=? AND source_id=?",
                    (now, source, source_id),
                )
                n_accept += 1
                # Any other still-pending proposals for this same game+source
                # are now moot — the human's accept already answered the
                # question, so don't leave them to clutter future exports.
                game_uid = row.get("candidate_game_uid")
                if game_uid:
                    conn.execute(
                        """
                        UPDATE crosswalk SET status='rejected', method='human_implied_reject', decided_at=?
                        WHERE source=? AND game_uid=? AND source_id!=? AND status='pending'
                        """,
                        (now, source, int(game_uid), source_id),
                    )
            elif decision == "reject":
                conn.execute(
                    "UPDATE crosswalk SET status='rejected', method='human_rejected', decided_at=? "
                    "WHERE source=? AND source_id=?",
                    (now, source, source_id),
                )
                n_reject += 1
            elif decision == "new":
                # Genuinely new game: reject this candidate link; discovery
                # clustering (Phase 4) will admit it as its own row.
                conn.execute(
                    "UPDATE crosswalk SET status='rejected', method='human_rejected_new', decided_at=? "
                    "WHERE source=? AND source_id=?",
                    (now, source, source_id),
                )
                n_new += 1
    conn.commit()
    return {
        "applied_accept": n_accept,
        "applied_reject": n_reject,
        "applied_new": n_new,
        "skipped_blank": n_skipped,
        "accept_blocked_already_answered": n_accept_blocked,
    }
