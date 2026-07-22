"""Golden-set build: row-identity rules, field consensus, GNV_ID assignment.

From-scratch scope (user decision, 2026-07-18): the `games` table is
populated by discovery admission (discover.py) — quality-gated IGDB entries
only; the legacy workbook is retired. This module classifies those rows,
computes field consensus across the linked sources, and assigns GNV_IDs in
release-date order (the one irreversible step, gated behind --dry-run).

Row-identity rules use IGDB's `game_type` + `parent_game` as the primary
signal (verified live: `parent_game` reliably links ports/DLC/editions back
to their base game — see PLAN.md's note on `expanded_game` really meaning
"edition", not "distinct remaster" as originally assumed), Steam's `type`
as a secondary signal, and title-based edition-suffix detection as the
fallback.
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field

from scripts.config import Config
from scripts.db import set_meta
from scripts.match import GamesIndex
from scripts.normalize import (
    map_to_canonical_genre,
    norm_platform_token,
    norm_title,
    split_pipe_or_comma,
    strip_edition_suffix,
)
from scripts.sources.base import now_iso
from scripts.sources.igdb import CATEGORY_NAMES, COLLAPSE_CATEGORIES, DROP_CATEGORIES


@dataclass
class Classification:
    game_uid: int
    action: str  # 'keep' | 'drop' | 'collapse'
    reason: str
    target_uid: int | None = None
    edition_name: str | None = None


@dataclass
class BuildReport:
    dry_run: bool
    total_games: int = 0
    n_kept: int = 0
    n_dropped: int = 0
    n_collapsed: int = 0
    drop_reasons: dict = field(default_factory=dict)  # reason -> count
    collapse_samples: list = field(default_factory=list)
    drop_samples: list = field(default_factory=list)
    possible_duplicates: list = field(default_factory=list)
    field_fill_stats: dict = field(default_factory=dict)
    gnv_id_range: tuple = (None, None)
    reconcile_stats: dict = field(default_factory=dict)
    link_coverage: dict = field(default_factory=dict)  # kept rows lacking each source link


# ---------------------------------------------------------------------------
# Bulk preloading helpers
# ---------------------------------------------------------------------------


def _load_igdb_accepted(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT cw.game_uid, si.* FROM crosswalk cw
        JOIN stg_igdb si ON si.igdb_id = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'igdb' AND cw.status = 'accepted'
        """
    ).fetchall()
    return {r["game_uid"]: dict(r) for r in rows}


def _load_steam_accepted(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT cw.game_uid, ss.* FROM crosswalk cw
        JOIN stg_steam ss ON ss.appid = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'steam' AND cw.status = 'accepted'
        """
    ).fetchall()
    return {r["game_uid"]: dict(r) for r in rows}


def _load_metacritic_accepted(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT cw.game_uid, sm.* FROM crosswalk cw
        JOIN stg_metacritic sm ON sm.slug = cw.source_id
        WHERE cw.source = 'metacritic' AND cw.status = 'accepted'
        """
    ).fetchall()
    return {r["game_uid"]: dict(r) for r in rows}


def _load_wikidata_accepted(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT cw.game_uid, sw.* FROM crosswalk cw
        JOIN stg_wikidata sw ON sw.qid = cw.source_id
        WHERE cw.source = 'wikidata' AND cw.status = 'accepted'
        """
    ).fetchall()
    return {r["game_uid"]: dict(r) for r in rows}


def _load_hltb_accepted(conn: sqlite3.Connection) -> dict[int, dict]:
    rows = conn.execute(
        """
        SELECT cw.game_uid, sh.* FROM crosswalk cw
        JOIN stg_hltb sh ON sh.hltb_id = CAST(cw.source_id AS INTEGER)
        WHERE cw.source = 'hltb' AND cw.status = 'accepted'
        """
    ).fetchall()
    return {r["game_uid"]: dict(r) for r in rows}


def _load_igdb_id_to_uid(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute(
        "SELECT source_id, game_uid FROM crosswalk WHERE source = 'igdb' AND status = 'accepted'"
    ).fetchall()
    return {int(r["source_id"]): r["game_uid"] for r in rows}


def _load_accepted_source_ids(conn: sqlite3.Connection, source: str) -> dict[int, str]:
    """game_uid -> accepted source_id, straight from the crosswalk (no staging
    join — a link whose staging row hasn't been fetched yet still yields a
    URL)."""
    rows = conn.execute(
        "SELECT game_uid, source_id FROM crosswalk WHERE source = ? AND status = 'accepted'",
        (source,),
    ).fetchall()
    return {r["game_uid"]: r["source_id"] for r in rows}


# ---------------------------------------------------------------------------
# Step 1: row-identity classification
# ---------------------------------------------------------------------------


def _find_edition_base(index: GamesIndex, self_uid: int, stripped_title: str, self_year: int | None) -> int | None:
    candidates = [c for c in index.by_norm_key.get(stripped_title, []) if c != self_uid]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    with_year = [(c, index.by_uid[c]["_year"]) for c in candidates]
    with_year = [(c, y) for c, y in with_year if y is not None]
    if with_year and self_year is not None:
        with_year.sort(key=lambda cy: abs(cy[1] - self_year))
        return with_year[0][0]
    return candidates[0]


def classify_games(conn: sqlite3.Connection, config: Config) -> dict[int, Classification]:
    edition_suffixes = config.edition_suffixes
    igdb_by_uid = _load_igdb_accepted(conn)
    steam_by_uid = _load_steam_accepted(conn)
    igdb_id_to_uid = _load_igdb_id_to_uid(conn)
    index = GamesIndex(conn, edition_suffixes)
    human_by_uid = {r["game_uid"]: r for r in conn.execute("SELECT * FROM human_review")}

    games = conn.execute("SELECT game_uid, game_title FROM games").fetchall()
    classifications: dict[int, Classification] = {}

    for g in games:
        uid = g["game_uid"]

        # A manual duplicate-review decision always wins over the automated
        # heuristic below -- checked first so a human override survives every
        # future build re-run instead of being silently recomputed away.
        hr = human_by_uid.get(uid)
        if hr is not None:
            if hr["action"] == "drop":
                classifications[uid] = Classification(uid, "drop", hr["reason"] or "human_review")
            else:  # collapse
                classifications[uid] = Classification(
                    uid, "collapse", hr["reason"] or "human_review", target_uid=hr["target_uid"],
                )
            continue

        igdb = igdb_by_uid.get(uid)
        steam = steam_by_uid.get(uid)

        if igdb is not None:
            category = igdb["category"]
            cat_name = CATEGORY_NAMES.get(category, str(category))

            if category in DROP_CATEGORIES:
                classifications[uid] = Classification(uid, "drop", f"igdb_category={cat_name}")
                continue

            if category in COLLAPSE_CATEGORIES:
                parent_igdb_id = igdb.get("parent_igdb_id")
                target_uid = igdb_id_to_uid.get(parent_igdb_id) if parent_igdb_id else None
                if target_uid and target_uid != uid:
                    classifications[uid] = Classification(
                        uid, "collapse", f"igdb_category={cat_name}, parent_igdb_id={parent_igdb_id}",
                        target_uid=target_uid,
                    )
                else:
                    classifications[uid] = Classification(
                        uid, "keep",
                        f"igdb_category={cat_name} but parent game not in masterlist — kept standalone",
                    )
                continue
            # KEEP_CATEGORIES (or an unrecognized value): IGDB already
            # confirms/doesn't contradict that this is a distinct game, so
            # skip the noisier Steam-type check entirely (a mismatched or
            # oddly-categorized Steam appid — e.g. type='advertising' on an
            # otherwise perfectly legitimate main game — must not override
            # an IGDB main_game classification) and fall through only to the
            # title-based edition check below as a secondary safety net.
        elif steam is not None and steam.get("type") not in (None, "game"):
            # No IGDB signal at all: Steam's own type is the next-best
            # signal for drop detection.
            classifications[uid] = Classification(uid, "drop", f"steam_type={steam['type']}")
            continue

        norm_key = index.by_uid[uid]["_norm_key"]
        stripped, matched_suffix = strip_edition_suffix(norm_key, edition_suffixes)
        if matched_suffix:
            self_year = index.by_uid[uid]["_year"]
            target_uid = _find_edition_base(index, uid, stripped, self_year)
            if target_uid:
                classifications[uid] = Classification(
                    uid, "collapse", f"title edition suffix '{matched_suffix}'",
                    target_uid=target_uid, edition_name=matched_suffix,
                )
                continue

        classifications[uid] = Classification(uid, "keep", "no drop/collapse signal")

    return classifications


def find_possible_duplicates(conn: sqlite3.Connection, classifications: dict[int, Classification]) -> list[dict]:
    """Report-only: exact (title, release date) collisions among rows that
    survived as 'keep' with no collapse signal — flagged for manual review,
    never auto-merged (the heuristic is too thin to act on automatically)."""
    keep_uids = {c.game_uid for c in classifications.values() if c.action == "keep"}
    if not keep_uids:
        return []
    # Filter in Python rather than a SQL IN(...) with one placeholder per
    # uid -- at masterlist scale (100k+ kept rows) that blows past SQLite's
    # default variable limit (999).
    rows = [
        r for r in conn.execute("SELECT game_uid, game_title, first_released, legacy_gnv_id FROM games").fetchall()
        if r["game_uid"] in keep_uids
    ]

    by_key: dict[tuple, list] = {}
    for r in rows:
        key = (norm_title(r["game_title"]), r["first_released"])
        by_key.setdefault(key, []).append(dict(r))

    duplicates = []
    for key, group in by_key.items():
        if len(group) > 1:
            duplicates.append({"title": key[0], "first_released": key[1], "rows": group})
    return duplicates


# ---------------------------------------------------------------------------
# Step 2: field consensus for surviving ('keep') rows
# ---------------------------------------------------------------------------


def _resolve_root_target(classifications: dict[int, Classification], uid: int, _seen: set | None = None) -> int:
    """Follow collapse chains (A -> B -> C) to the ultimate surviving row."""
    _seen = _seen or set()
    c = classifications.get(uid)
    if c is None or c.action != "collapse" or c.target_uid is None or uid in _seen:
        return uid
    _seen.add(uid)
    return _resolve_root_target(classifications, c.target_uid, _seen)


def _group_collapsed_by_target(classifications: dict[int, Classification]) -> dict[int, list[Classification]]:
    groups: dict[int, list[Classification]] = defaultdict(list)
    for c in classifications.values():
        if c.action == "collapse":
            root = _resolve_root_target(classifications, c.game_uid)
            groups[root].append(c)
    return groups


def _first_non_null(*vals):
    for v in vals:
        if v:
            return v
    return None


def _strip_suffix_from_display(title: str, matched_suffix: str) -> str:
    """Case-preserving suffix strip from the ORIGINAL title (strip_edition_
    suffix operates on an already-lowercased norm_title string and would
    mangle display casing/punctuation if applied directly to the display
    title)."""
    pattern = re.compile(r"[\s:\-–—]*" + re.escape(matched_suffix) + r"\s*$", re.IGNORECASE)
    stripped = pattern.sub("", title).strip()
    return stripped or title


def _pick_title(legacy: dict, igdb: dict | None, metacritic: dict | None, wikidata: dict | None,
                 steam: dict | None, hltb: dict | None) -> str:
    return _first_non_null(
        igdb.get("name") if igdb else None,
        metacritic.get("title") if metacritic else None,
        legacy["game_title"],
        wikidata.get("title") if wikidata else None,
        steam.get("name") if steam else None,
        hltb.get("title") if hltb else None,
    )


def _pick_synopsis(legacy: dict, igdb: dict | None, metacritic: dict | None, steam: dict | None) -> str | None:
    candidates = [
        igdb.get("summary") if igdb else None,
        steam.get("short_description") if steam else None,
        metacritic.get("description") if metacritic else None,
        legacy["game_synopsis"],
    ]
    non_trivial = [c for c in candidates if c and len(c) >= 80]
    if non_trivial:
        return min(non_trivial, key=len)
    for c in candidates:
        if c:
            return c
    return None


def _pick_esrb(legacy: dict, metacritic: dict | None, igdb: dict | None) -> str | None:
    return _first_non_null(
        metacritic.get("esrb") if metacritic else None,
        igdb.get("esrb") if igdb else None,
        legacy["esrb_rating"],
    )


def _collect_min_date(*dates) -> str | None:
    valid = [d for d in dates if d]
    return min(valid) if valid else None


def _collect_genres(*genre_strings) -> str | None:
    canon: set[str] = set()
    for gs in genre_strings:
        for tok in split_pipe_or_comma(gs):
            mapped = map_to_canonical_genre(tok)
            if mapped:
                canon.add(mapped)
    return "|".join(sorted(canon)) if canon else None


def _collect_companies(*company_strings) -> str | None:
    seen: dict[str, str] = {}
    for cs in company_strings:
        for tok in split_pipe_or_comma(cs):
            key = tok.strip().casefold()
            if key and key not in seen:
                seen[key] = tok.strip()
    return "|".join(sorted(seen.values(), key=str.casefold)) if seen else None


def _collect_platforms(*platform_strings) -> tuple[str | None, int]:
    tokens: dict[str, None] = {}
    for ps in platform_strings:
        for tok in split_pipe_or_comma(ps):
            canon = norm_platform_token(tok)
            tokens.setdefault(canon, None)
    return ("|".join(tokens.keys()) if tokens else None, len(tokens))


def compute_consensus(conn: sqlite3.Connection, config: Config, classifications: dict[int, Classification]) -> dict[int, dict]:
    igdb_by_uid = _load_igdb_accepted(conn)
    steam_by_uid = _load_steam_accepted(conn)
    metacritic_by_uid = _load_metacritic_accepted(conn)
    wikidata_by_uid = _load_wikidata_accepted(conn)
    hltb_by_uid = _load_hltb_accepted(conn)
    mc_slug_by_uid = _load_accepted_source_ids(conn, "metacritic")
    hltb_id_by_uid = _load_accepted_source_ids(conn, "hltb")
    steam_appid_by_uid = _load_accepted_source_ids(conn, "steam")
    edition_suffixes = config.edition_suffixes

    keep_uids = [c.game_uid for c in classifications.values() if c.action == "keep"]
    collapsed_groups = _group_collapsed_by_target(classifications)
    legacy_rows = {r["game_uid"]: dict(r) for r in conn.execute("SELECT * FROM games").fetchall()}

    consensus: dict[int, dict] = {}
    for uid in keep_uids:
        legacy = legacy_rows[uid]
        igdb = igdb_by_uid.get(uid)
        steam = steam_by_uid.get(uid)
        metacritic = metacritic_by_uid.get(uid)
        wikidata = wikidata_by_uid.get(uid)
        hltb = hltb_by_uid.get(uid)

        collapsed = collapsed_groups.get(uid, [])
        collapsed_legacy_rows = [legacy_rows[c.game_uid] for c in collapsed]

        title = _pick_title(legacy, igdb, metacritic, wikidata, steam, hltb)
        title_norm = norm_title(title)
        stripped, matched_suffix = strip_edition_suffix(title_norm, edition_suffixes)
        editions: list[str] = []
        if matched_suffix:
            title_display = _strip_suffix_from_display(title, matched_suffix)
            editions.append(matched_suffix)
        else:
            title_display = title

        for c in collapsed:
            if c.edition_name:
                editions.append(c.edition_name)
            else:
                collapsed_igdb = igdb_by_uid.get(c.game_uid)
                if collapsed_igdb and collapsed_igdb.get("name") and collapsed_igdb["name"] != title_display:
                    editions.append(collapsed_igdb["name"])
        editions = list(dict.fromkeys(editions))  # dedupe, preserve order

        dates = [lr["first_released"] for lr in [legacy] + collapsed_legacy_rows]
        dates.append(igdb["first_release_date"] if igdb else None)
        dates.append(metacritic["release_date"] if metacritic else None)
        dates.append(steam["release_date"] if steam else None)
        dates.append(wikidata["pub_date"] if wikidata else None)
        first_released = _collect_min_date(*dates)
        if not first_released and hltb and hltb.get("release_year"):
            first_released = f"{hltb['release_year']}-01-01"

        igdb_id = igdb.get("igdb_id") if igdb else None
        url_igdb = None
        if igdb:
            url_igdb = igdb.get("url") or (
                f"https://www.igdb.com/games/{igdb['slug']}" if igdb.get("slug") else None
            )

        url_youtube = None
        if igdb and igdb.get("trailer_youtube_id"):
            url_youtube = f"https://youtube.com/watch?v={igdb['trailer_youtube_id']}"

        url_wikipedia = legacy["url_wikipedia"]
        if not url_wikipedia and wikidata and wikidata.get("enwiki_title"):
            url_wikipedia = f"https://en.wikipedia.org/wiki/{wikidata['enwiki_title'].replace(' ', '_')}"

        # Source URLs: an existing games-row value (e.g. seeded) wins; else
        # derive from the accepted crosswalk (PLAN field-derivation rules) —
        # for discovery-origin rows the crosswalk is the only source.
        url_metacritic = legacy["url_metacritic"]
        if not url_metacritic:
            if metacritic and metacritic.get("url"):
                url_metacritic = metacritic["url"]
            elif uid in mc_slug_by_uid:
                url_metacritic = f"https://www.metacritic.com/game/{mc_slug_by_uid[uid]}/"
        url_hltb = legacy["url_hltb"]
        if not url_hltb:
            if hltb and hltb.get("url"):
                url_hltb = hltb["url"]
            elif uid in hltb_id_by_uid:
                url_hltb = f"https://howlongtobeat.com/game/{hltb_id_by_uid[uid]}"
        url_steamid = legacy["url_steamid"]
        if not url_steamid and uid in steam_appid_by_uid:
            url_steamid = f"https://store.steampowered.com/app/{steam_appid_by_uid[uid]}"

        synopsis = _pick_synopsis(legacy, igdb, metacritic, steam)
        if editions:
            also_released = "Also released as: " + " | ".join(editions) + "."
            synopsis = f"{synopsis}\n\n{also_released}" if synopsis else also_released

        platform_list, platform_count = _collect_platforms(
            legacy["platform_list"],
            *[lr["platform_list"] for lr in collapsed_legacy_rows],
            igdb["platforms"] if igdb else None,
            metacritic["platforms"] if metacritic else None,
            steam["platforms"] if steam else None,
        )

        consensus[uid] = {
            "game_title": title_display,
            "first_released": first_released,
            "igdb_id": igdb_id,
            "url_igdb": url_igdb,
            "url_youtube": url_youtube,
            "url_wikipedia": url_wikipedia,
            "url_metacritic": url_metacritic,
            "url_hltb": url_hltb,
            "url_steamid": url_steamid,
            "game_synopsis": synopsis,
            "esrb_rating": _pick_esrb(legacy, metacritic, igdb),
            "platform_list": platform_list,
            "platform_count": platform_count,
            "developer": _collect_companies(
                igdb["developer"] if igdb else None,
                metacritic["developer"] if metacritic else None,
                steam["developers"] if steam else None,
                legacy["developer"],
            ),
            "publisher": _collect_companies(
                igdb["publisher"] if igdb else None,
                metacritic["publisher"] if metacritic else None,
                steam["publishers"] if steam else None,
                legacy["publisher"],
            ),
            "genre": _collect_genres(
                igdb["genres"] if igdb else None,
                metacritic["genres"] if metacritic else None,
                steam["genres"] if steam else None,
                legacy["genre"],
            ),
            "editions": "|".join(editions) if editions else None,
        }

    return consensus


# ---------------------------------------------------------------------------
# Step 3: GNV_ID assignment
# ---------------------------------------------------------------------------


def assign_gnv_ids(consensus: dict[int, dict], start_seq: int = 1) -> dict[int, str]:
    ordered = sorted(
        consensus.keys(),
        key=lambda uid: (consensus[uid]["first_released"] or "9999-99-99", uid),
    )
    return {uid: f"GNV_ID_{start_seq + i:08d}" for i, uid in enumerate(ordered)}


# ---------------------------------------------------------------------------
# Step 4: report + orchestration
# ---------------------------------------------------------------------------


def _sample(items, n=20):
    return items[:n]


def build_report_text(report: "BuildReport") -> str:
    lines = [
        f"# Golden-set build report ({'DRY RUN' if report.dry_run else 'APPLIED'})",
        "",
        f"- IGDB category-conflict reconciliation: {report.reconcile_stats.get('category_conflicts_fixed', 0)} fixed, "
        f"{report.reconcile_stats.get('category_conflicts_orphaned', 0)} orphaned (bad link removed, no replacement found)",
        f"- Total games considered: {report.total_games}",
        f"- Kept (own row): {report.n_kept}",
        f"- Dropped (excluded): {report.n_dropped}",
        f"- Collapsed (merged into another row): {report.n_collapsed}",
        f"- GNV_ID range assigned: {report.gnv_id_range[0]} .. {report.gnv_id_range[1]}",
        "",
        "## Drop reasons",
    ]
    for reason, count in sorted(report.drop_reasons.items(), key=lambda kv: -kv[1]):
        lines.append(f"- {reason}: {count}")

    lines.append("")
    lines.append("## Sample drops (first 20)")
    for d in report.drop_samples:
        lines.append(f"- [{d['legacy_gnv_id']}] {d['game_title']!r} — {d['reason']}")

    lines.append("")
    lines.append("## Sample collapses (first 20)")
    for c in report.collapse_samples:
        lines.append(
            f"- [{c['legacy_gnv_id']}] {c['game_title']!r} -> merged into "
            f"[{c['target_legacy_gnv_id']}] {c['target_game_title']!r} ({c['reason']})"
        )

    lines.append("")
    lines.append(f"## Possible duplicates NOT auto-merged ({len(report.possible_duplicates)} groups — needs manual review)")
    for dup in report.possible_duplicates[:20]:
        rows_desc = ", ".join(f"[{r['legacy_gnv_id']}] {r['game_title']!r}" for r in dup["rows"])
        lines.append(f"- {dup['first_released']}: {rows_desc}")

    if report.link_coverage:
        lines.append("")
        lines.append("## Source-link coverage among kept rows")
        for k, v in report.link_coverage.items():
            lines.append(f"- {k}: {v}")

    return "\n".join(lines)


def run_build(conn: sqlite3.Connection, config: Config, dry_run: bool = True) -> tuple["BuildReport", str]:
    # Defensive: category-conflict reconciliation (see match.py) should
    # normally run as part of `scripts match`, but this classification step is
    # irreversible-adjacent enough that we don't want to trust the caller
    # remembered to. Idempotent — a no-op if already reconciled.
    from scripts.match import reconcile_igdb_category_conflicts

    reconcile_stats = reconcile_igdb_category_conflicts(conn)

    classifications = classify_games(conn, config)
    consensus = compute_consensus(conn, config, classifications)
    gnv_ids = assign_gnv_ids(consensus)
    duplicates = find_possible_duplicates(conn, classifications)

    legacy_rows = {r["game_uid"]: dict(r) for r in conn.execute("SELECT game_uid, legacy_gnv_id, game_title FROM games").fetchall()}

    report = BuildReport(dry_run=dry_run)
    report.reconcile_stats = reconcile_stats
    report.total_games = len(classifications)
    report.n_kept = sum(1 for c in classifications.values() if c.action == "keep")
    report.n_dropped = sum(1 for c in classifications.values() if c.action == "drop")
    report.n_collapsed = sum(1 for c in classifications.values() if c.action == "collapse")

    for c in classifications.values():
        if c.action == "drop":
            report.drop_reasons[c.reason] = report.drop_reasons.get(c.reason, 0) + 1

    drop_list = [
        {"legacy_gnv_id": legacy_rows[c.game_uid]["legacy_gnv_id"], "game_title": legacy_rows[c.game_uid]["game_title"], "reason": c.reason}
        for c in classifications.values() if c.action == "drop"
    ]
    report.drop_samples = _sample(drop_list)

    collapse_list = [
        {
            "legacy_gnv_id": legacy_rows[c.game_uid]["legacy_gnv_id"],
            "game_title": legacy_rows[c.game_uid]["game_title"],
            "target_legacy_gnv_id": legacy_rows[c.target_uid]["legacy_gnv_id"],
            "target_game_title": legacy_rows[c.target_uid]["game_title"],
            "reason": c.reason,
        }
        for c in classifications.values() if c.action == "collapse"
    ]
    report.collapse_samples = _sample(collapse_list)
    report.possible_duplicates = duplicates

    keep_uids = {c.game_uid for c in classifications.values() if c.action == "keep"}
    n_keep = len(keep_uids) or 1
    for source in ("metacritic", "hltb", "steam", "wikidata"):
        linked = {
            r["game_uid"]
            for r in conn.execute(
                "SELECT game_uid FROM crosswalk WHERE source = ? AND status = 'accepted'", (source,)
            )
        }
        missing = len(keep_uids - linked)
        report.link_coverage[f"kept rows without {source} link"] = (
            f"{missing} ({missing * 100 // n_keep}%)"
        )

    if gnv_ids:
        ordered_ids = sorted(gnv_ids.values())
        report.gnv_id_range = (ordered_ids[0], ordered_ids[-1])

    report_text = build_report_text(report)

    if not dry_run:
        apply_build(conn, classifications, consensus, gnv_ids)

    return report, report_text


def apply_build(
    conn: sqlite3.Connection,
    classifications: dict[int, Classification],
    consensus: dict[int, dict],
    gnv_ids: dict[int, str],
) -> None:
    now = now_iso()
    # A re-build can reshuffle GNV_ID order (e.g. a previously-undated game
    # gains a first_released via HLTB backfill and moves earlier in the
    # sequence) -- clear every row's gnv_id first (only 'keep' rows ever
    # carry one) so the per-row UPDATE loop below never transiently collides
    # with another row's not-yet-updated old value under the UNIQUE
    # constraint. A single unconditional UPDATE avoids the SQL variable-
    # count limit a parameterized WHERE game_uid IN (...) would hit at
    # this scale (100k+ rows).
    conn.execute("UPDATE games SET gnv_id=NULL")
    for uid, c in classifications.items():
        if c.action == "drop":
            conn.execute(
                "UPDATE games SET build_status='dropped', build_reason=?, updated_at=? WHERE game_uid=?",
                (c.reason, now, uid),
            )
        elif c.action == "collapse":
            conn.execute(
                "UPDATE games SET build_status='collapsed', build_reason=?, collapsed_into_uid=?, updated_at=? WHERE game_uid=?",
                (c.reason, c.target_uid, now, uid),
            )
        else:  # keep
            f = consensus[uid]
            conn.execute(
                """
                UPDATE games SET
                    gnv_id=?, game_title=?, first_released=?, igdb_id=?, url_igdb=?, url_youtube=?, url_wikipedia=?,
                    url_metacritic=?, url_hltb=?, url_steamid=?, game_synopsis=?, esrb_rating=?,
                    platform_list=?, platform_count=?, developer=?, publisher=?, genre=?, editions=?,
                    build_status='kept', build_reason=?, updated_at=?
                WHERE game_uid=?
                """,
                (
                    gnv_ids[uid], f["game_title"], f["first_released"], f["igdb_id"], f["url_igdb"],
                    f["url_youtube"], f["url_wikipedia"],
                    f["url_metacritic"], f["url_hltb"], f["url_steamid"], f["game_synopsis"], f["esrb_rating"],
                    f["platform_list"], f["platform_count"], f["developer"], f["publisher"], f["genre"], f["editions"],
                    c.reason, now, uid,
                ),
            )
    conn.commit()
    set_meta(conn, "next_gnv_seq", len(gnv_ids) + 1)
    set_meta(conn, "golden_set_built_at", now)
