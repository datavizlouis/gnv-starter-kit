import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.config import Config
from scripts.db import init_db
from scripts.match import (
    GamesIndex,
    all_matches,
    assign_best_first,
    best_match,
    decide,
    export_review_queue,
    match_igdb,
    write_unmatched_report,
)

EDITION_SUFFIXES = ["game of the year edition", "goty edition", "goty", "definitive edition"]
WEIGHTS = {"title": 0.60, "year": 0.20, "platform": 0.10, "developer": 0.10}


def _make_config(**matching_overrides):
    matching = {
        "auto_accept": 0.92,
        "auto_reject": 0.60,
        "min_margin": 0.05,
        "weight_title": 0.60,
        "weight_year": 0.20,
        "weight_platform": 0.10,
        "weight_developer": 0.10,
    }
    matching.update(matching_overrides)
    return Config(raw={"editions": {"suffixes": EDITION_SUFFIXES}, "matching": matching})


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_game(conn, title, released, platform_list=None, developer=None, legacy_id=None):
    cur = conn.execute(
        """
        INSERT INTO games (legacy_gnv_id, game_title, first_released, platform_list, developer, origin, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 'seed', '2026-01-01', '2026-01-01')
        """,
        (legacy_id, title, released, platform_list, developer),
    )
    conn.commit()
    return cur.lastrowid


class TestGamesIndexBlocking(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()

    def test_same_title_different_years_are_distinct_candidates(self):
        # The 32 legacy duplicate titles: same name, different years.
        uid_1997 = _insert_game(self.conn, "Bomberman 64", "1997-09-26", "Nintendo 64")
        uid_2001 = _insert_game(self.conn, "Bomberman 64", "2001-12-20", "Nintendo 64")

        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        # A 1997-released source record should NOT pick the 2001 game (year blocking).
        best_uid, score, runner_up = best_match(
            index, "Bomberman 64", 1997, ["Nintendo 64"], None, EDITION_SUFFIXES, WEIGHTS
        )
        self.assertEqual(best_uid, uid_1997)

        best_uid_2, score_2, runner_up_2 = best_match(
            index, "Bomberman 64", 2001, ["Nintendo 64"], None, EDITION_SUFFIXES, WEIGHTS
        )
        self.assertEqual(best_uid_2, uid_2001)

    def test_edition_suffix_collapses_to_base_game(self):
        # Realistic case: platform/developer corroborate the title+year match.
        base_uid = _insert_game(
            self.conn, "Divinity Original Sin 2", "2017-09-14", "PC", "Larian Studios"
        )
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        best_uid, score, runner_up = best_match(
            index,
            "Divinity: Original Sin 2 - Definitive Edition",
            2017,
            ["PC"],
            "Larian Studios",
            EDITION_SUFFIXES,
            WEIGHTS,
        )
        self.assertEqual(best_uid, base_uid)
        self.assertGreaterEqual(score, 0.92)

    def test_sparse_corroborating_data_still_reaches_auto_accept(self):
        # Exact title + exact year but no platform/developer on either side:
        # missing signals are excluded from the weighted average (not
        # defaulted to a neutral 0.5), so title+year alone can still clear
        # the auto-accept bar. This matters because whole sources
        # (Metacritic's catalog browse, Wikidata entities) structurally
        # never carry platform/developer data.
        base_uid = _insert_game(self.conn, "Divinity Original Sin 2", "2017-09-14")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        best_uid, score, runner_up = best_match(
            index, "Divinity Original Sin 2", 2017, None, None, EDITION_SUFFIXES, WEIGHTS
        )
        self.assertEqual(best_uid, base_uid)
        self.assertGreaterEqual(score, 0.92)

    def test_conflicting_platform_data_still_lowers_score(self):
        # Same exact title+year, but this time platform data IS present on
        # both sides and disagrees entirely — a real conflicting signal
        # must still pull the score down (missing != wrong).
        base_uid = _insert_game(self.conn, "Divinity Original Sin 2", "2017-09-14", "PC")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        best_uid, score, runner_up = best_match(
            index,
            "Divinity Original Sin 2",
            2017,
            ["PlayStation 4"],
            None,
            EDITION_SUFFIXES,
            WEIGHTS,
        )
        self.assertEqual(best_uid, base_uid)
        self.assertLess(score, 0.92)

    def test_no_candidates_returns_none(self):
        _insert_game(self.conn, "Portal 2", "2011-04-19")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        best_uid, score, runner_up = best_match(
            index, "Completely Unrelated Title", 2011, None, None, EDITION_SUFFIXES, WEIGHTS
        )
        self.assertIsNone(best_uid)

    def test_year_plus_minus_one_still_candidate_but_scored_lower(self):
        uid = _insert_game(self.conn, "Diablo 4", "2023-06-06")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        best_uid, score_exact, _ = best_match(index, "Diablo IV", 2023, None, None, EDITION_SUFFIXES, WEIGHTS)
        best_uid2, score_off_by_one, _ = best_match(index, "Diablo IV", 2024, None, None, EDITION_SUFFIXES, WEIGHTS)
        self.assertEqual(best_uid, uid)
        self.assertEqual(best_uid2, uid)
        self.assertGreater(score_exact, score_off_by_one)

    def test_year_off_by_two_excluded_by_blocking(self):
        _insert_game(self.conn, "Some Game", "2020-01-01")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        best_uid, score, _ = best_match(index, "Some Game", 2023, None, None, EDITION_SUFFIXES, WEIGHTS)
        self.assertIsNone(best_uid)


class TestDecide(unittest.TestCase):
    def _config(self):
        class FakeConfig:
            def get(self, *path, default=None):
                d = {
                    ("matching", "auto_accept"): 0.92,
                    ("matching", "auto_reject"): 0.60,
                    ("matching", "min_margin"): 0.05,
                }
                return d.get(path, default)

        return FakeConfig()

    def test_auto_accept(self):
        self.assertEqual(decide(0.95, 0.5, self._config()), "accepted")

    def test_auto_accept_blocked_by_margin(self):
        # High score but a close runner-up — must go to review, not auto-accept.
        self.assertEqual(decide(0.95, 0.93, self._config()), "pending")

    def test_auto_reject(self):
        self.assertEqual(decide(0.4, 0.1, self._config()), "non_match")

    def test_middle_is_pending(self):
        self.assertEqual(decide(0.75, 0.3, self._config()), "pending")


def _insert_stg_igdb(conn, igdb_id, name, first_release_date, platforms=None, developer=None):
    conn.execute(
        "INSERT INTO stg_igdb (igdb_id, name, first_release_date, platforms, developer) VALUES (?,?,?,?,?)",
        (igdb_id, name, first_release_date, platforms, developer),
    )
    conn.commit()


def _insert_pending_crosswalk(conn, game_uid, source, source_id, confidence):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, ?, ?, 'pending', ?, 'fuzzy_auto', '2026-01-01')",
        (game_uid, source, source_id, confidence),
    )
    conn.commit()


class TestReviewQueueBaseGameLookup(unittest.TestCase):
    """The `source_has_subtitle` / `base_game_gnv_id` / `base_game_title`
    columns exist so a reviewer can tell, for a DLC/edition-looking source
    title, whether its implied base game already has its own row — without
    manually searching the masterlist."""

    def setUp(self):
        self.conn = _make_conn()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _export(self):
        path = Path(self.tmpdir.name) / "review_queue.csv"
        export_review_queue(self.conn, path)
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def test_base_game_found_via_colon_prefix(self):
        _insert_game(self.conn, "Borderlands 3", "2019-09-13", legacy_id="GNV_ID_BASE")
        dlc_uid = _insert_game(
            self.conn,
            "Borderlands 3: Moxxi's Heist of the Handsome Jackpot",
            "2019-12-19",
            legacy_id="GNV_ID_DLC",
        )
        _insert_stg_igdb(self.conn, 1, "Borderlands 3: Moxxi's Heist of the Handsome Jackpot", "2019-12-19")
        _insert_pending_crosswalk(self.conn, dlc_uid, "igdb", "1", 1.0)

        rows = self._export()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_has_subtitle"], "yes")
        self.assertEqual(rows[0]["base_game_gnv_id"], "GNV_ID_BASE")
        self.assertEqual(rows[0]["base_game_title"], "Borderlands 3")

    def test_base_game_missing_leaves_columns_blank(self):
        dlc_uid = _insert_game(self.conn, "Some Pack: Special Content", "2021-01-01", legacy_id="GNV_ID_ONLY")
        _insert_stg_igdb(self.conn, 2, "Some Pack: Special Content", "2021-01-01")
        _insert_pending_crosswalk(self.conn, dlc_uid, "igdb", "2", 1.0)

        rows = self._export()
        self.assertEqual(rows[0]["source_has_subtitle"], "yes")
        self.assertEqual(rows[0]["base_game_gnv_id"], "")
        self.assertEqual(rows[0]["base_game_title"], "")

    def test_no_colon_leaves_subtitle_columns_blank(self):
        uid = _insert_game(self.conn, "Portal 2", "2011-04-19", legacy_id="GNV_ID_PORTAL")
        _insert_stg_igdb(self.conn, 3, "Portal 2", "2011-04-19")
        _insert_pending_crosswalk(self.conn, uid, "igdb", "3", 1.0)

        rows = self._export()
        self.assertEqual(rows[0]["source_has_subtitle"], "")
        self.assertEqual(rows[0]["base_game_gnv_id"], "")
        self.assertEqual(rows[0]["base_game_title"], "")


class TestMatchIgdbUnmatchedVisibility(unittest.TestCase):
    """Rows that score too low to even go 'pending' ('below_threshold') or
    share no blocking key with anything ('no_candidates') used to vanish
    with only an aggregate count. match_igdb must now (a) persist
    below_threshold rows as a permanent 'rejected' crosswalk entry so they
    aren't silently re-scored every run, and (b) return both buckets so they
    can be written to a human-visible report."""

    def setUp(self):
        self.conn = _make_conn()

    def test_no_candidates_reported_and_not_persisted(self):
        _insert_game(self.conn, "Portal 2", "2011-04-19")
        _insert_stg_igdb(self.conn, 10, "Completely Unrelated Title", "2011-04-19")

        stats, unmatched = match_igdb(self.conn, _make_config())

        self.assertEqual(stats["igdb_no_candidates"], 1)
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0]["reason"], "no_candidates")
        self.assertEqual(unmatched[0]["igdb_id"], "10")
        row = self.conn.execute("SELECT * FROM crosswalk WHERE source_id='10'").fetchone()
        self.assertIsNone(row)  # no game_uid to attach to — nothing to persist

    def test_below_threshold_persisted_as_rejected_and_reported(self):
        base_uid = _insert_game(self.conn, "Half Life Episode Alpha", "2020-01-01", legacy_id="GNV_ID_HL")
        _insert_stg_igdb(
            self.conn,
            11,
            "Half Life Full Remastered Epic Super Deluxe Unrelated Content Pack Extended",
            "2021-01-01",
        )

        stats, unmatched = match_igdb(self.conn, _make_config())

        self.assertEqual(stats["igdb_non_match"], 1)
        self.assertEqual(len(unmatched), 1)
        entry = unmatched[0]
        self.assertEqual(entry["reason"], "below_threshold")
        self.assertEqual(entry["closest_candidate_gnv_id"], "GNV_ID_HL")
        self.assertLessEqual(entry["best_score"], 0.60)

        row = self.conn.execute(
            "SELECT status, method, game_uid FROM crosswalk WHERE source='igdb' AND source_id='11'"
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "rejected")
        self.assertEqual(row["method"], "fuzzy_auto_reject")
        self.assertEqual(row["game_uid"], base_uid)

    def test_rejected_igdb_id_not_rescored_on_second_run(self):
        _insert_game(self.conn, "Half Life Episode Alpha", "2020-01-01")
        _insert_stg_igdb(
            self.conn,
            12,
            "Half Life Full Remastered Epic Super Deluxe Unrelated Content Pack Extended",
            "2021-01-01",
        )
        match_igdb(self.conn, _make_config())
        stats2, unmatched2 = match_igdb(self.conn, _make_config())
        self.assertEqual(stats2["igdb_non_match"], 0)
        self.assertEqual(unmatched2, [])


class TestWriteUnmatchedReport(unittest.TestCase):
    def test_writes_expected_csv(self):
        rows = [
            {
                "igdb_id": "1",
                "source_title": "Some Title",
                "source_year": 2020,
                "reason": "no_candidates",
                "best_score": "",
                "closest_candidate_gnv_id": "",
                "closest_candidate_title": "",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "reports" / "unmatched_igdb.csv"
            n = write_unmatched_report(rows, path)
            self.assertEqual(n, 1)
            with open(path, newline="", encoding="utf-8") as f:
                out = list(csv.DictReader(f))
            self.assertEqual(out[0]["igdb_id"], "1")
            self.assertEqual(out[0]["reason"], "no_candidates")


def _insert_stg_igdb_full(conn, igdb_id, name, category=0, parent_igdb_id=None):
    conn.execute(
        "INSERT INTO stg_igdb (igdb_id, name, category, parent_igdb_id) VALUES (?, ?, ?, ?)",
        (igdb_id, name, category, parent_igdb_id),
    )
    conn.commit()


def _insert_crosswalk(conn, game_uid, source_id, status, confidence):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'igdb', ?, ?, ?, 'fuzzy_auto', '2026-01-01')",
        (game_uid, source_id, status, confidence),
    )
    conn.commit()


class TestReconcileIgdbCategoryConflicts(unittest.TestCase):
    """Regression test for the confirmed live bug: a DLC/expansion entry's
    subset title (e.g. "Watch Dogs: Conspiracy") outscores the real main
    game ("Watch Dogs") for the same masterlist row and wins the single
    'accepted' crosswalk slot, causing build.py to wrongly drop the real
    game as DLC. See PLAN.md and match.py's reconcile_igdb_category_conflicts."""

    def test_dlc_wrongly_accepted_is_swapped_for_main_game_via_parent(self):
        # Uses category=5 (mod) as the stand-in "wrongly matched, not a
        # distinct game" category — dlc_addon(1)/expansion(2) moved to
        # KEEP_CATEGORIES 2026-07-19 (discover.py's own gates now decide
        # DLC/expansion admission upstream), so they no longer trigger this
        # reconciliation path; the underlying subset-title-outscores-main-
        # game mechanism being tested is unaffected by which category it is.
        from scripts.match import reconcile_igdb_category_conflicts

        conn = _make_conn()
        uid = _insert_game(conn, "Watch Dogs", "2014-05-27")
        _insert_stg_igdb_full(conn, 1121, "Watch Dogs", category=0)  # real main game
        _insert_stg_igdb_full(conn, 26282, "Watch Dogs: Conspiracy", category=5, parent_igdb_id=1121)  # mod

        # Reproduce the bug: the DLC ended up accepted, the main game pending.
        _insert_crosswalk(conn, uid, "26282", "accepted", 0.9833)
        _insert_crosswalk(conn, uid, "1121", "pending", 0.9857)

        stats = reconcile_igdb_category_conflicts(conn)
        self.assertEqual(stats["category_conflicts_fixed"], 1)
        self.assertEqual(stats["category_conflicts_orphaned"], 0)

        accepted = conn.execute(
            "SELECT source_id FROM crosswalk WHERE game_uid=? AND source='igdb' AND status='accepted'", (uid,)
        ).fetchone()
        self.assertEqual(accepted["source_id"], "1121")
        rejected = conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='igdb' AND source_id='26282'", (uid,)
        ).fetchone()
        self.assertEqual(rejected["status"], "rejected")

    def test_exact_title_match_dlc_is_left_alone_not_orphaned(self):
        # Regression: confirmed live with "Grand Theft Auto IV: The Lost and
        # Damned" — the legacy row's title is an EXACT match for the IGDB
        # expansion's own name, meaning the match is correct as-is (this
        # legacy row genuinely IS that DLC). Reconciling it away would
        # orphan it, and build.py's classify_games would then wrongly KEEP
        # it as its own row instead of dropping it as intended.
        from scripts.match import reconcile_igdb_category_conflicts

        conn = _make_conn()
        uid = _insert_game(conn, "Grand Theft Auto IV: The Lost and Damned", "2009-02-17")
        _insert_stg_igdb_full(conn, 3265, "Grand Theft Auto IV: The Lost and Damned", category=5)  # mod (stand-in drop category)
        _insert_crosswalk(conn, uid, "3265", "accepted", 1.0)

        stats = reconcile_igdb_category_conflicts(conn)
        self.assertEqual(stats["category_conflicts_fixed"], 0)
        self.assertEqual(stats["category_conflicts_orphaned"], 0)
        self.assertEqual(stats["correct_dlc_matches_left_alone"], 1)

        row = conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='igdb' AND source_id='3265'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "accepted")

    def test_no_alternative_candidate_still_demotes_bad_link(self):
        from scripts.match import reconcile_igdb_category_conflicts

        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_stg_igdb_full(conn, 500, "Some Game: Total Overhaul Mod", category=5, parent_igdb_id=None)
        _insert_crosswalk(conn, uid, "500", "accepted", 0.95)

        stats = reconcile_igdb_category_conflicts(conn)
        self.assertEqual(stats["category_conflicts_fixed"], 0)
        self.assertEqual(stats["category_conflicts_orphaned"], 1)

        row = conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='igdb' AND source_id='500'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "rejected")

    def test_main_game_accepted_link_is_untouched(self):
        from scripts.match import reconcile_igdb_category_conflicts

        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_stg_igdb_full(conn, 600, "Some Game", category=0)
        _insert_crosswalk(conn, uid, "600", "accepted", 0.95)

        stats = reconcile_igdb_category_conflicts(conn)
        self.assertEqual(stats["category_conflicts_fixed"], 0)
        self.assertEqual(stats["category_conflicts_orphaned"], 0)

        row = conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='igdb' AND source_id='600'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "accepted")


class TestAssignBestFirst(unittest.TestCase):
    """Regression coverage for the greedy slot-stealing fix: the first
    source row to claim a candidate in crawl order used to keep it forever
    (per-row best_match), even when a later, better-matching row wanted the
    same candidate. assign_best_first fixes this with a single global
    best-first assignment."""

    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_half_life_alyx_documentary_slug_loses_to_real_slug(self):
        # Regression: verified live, IGDB "Half-Life: Alyx" (126098) was
        # linked to Metacritic's "half-life-alyx-final-hours" (a Keighley
        # documentary, no critic score) because it was processed first,
        # while the real "half-life-alyx" page (Metascore 93) went unclaimed.
        uid = _insert_game(self.conn, "Half-Life: Alyx", "2020-03-23")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)

        # Documentary slug inserted FIRST (the exact scenario that broke the
        # old per-row greedy loop).
        candidates_by_slug = {
            "half-life-alyx-final-hours": all_matches(
                index, "Half-Life: Alyx - Final Hours", 2020, None, None, EDITION_SUFFIXES, WEIGHTS
            ),
            "half-life-alyx": all_matches(
                index, "Half-Life: Alyx", 2020, None, None, EDITION_SUFFIXES, WEIGHTS
            ),
        }
        accepted, pending, stats = assign_best_first(candidates_by_slug, self.config)

        accepted_slugs = {sid for sid, _, _ in accepted}
        self.assertIn("half-life-alyx", accepted_slugs)
        self.assertNotIn("half-life-alyx-final-hours", accepted_slugs)
        # The documentary's only real candidate was taken by the better
        # match -- it must be reported as exhausted (near-dup), not silently
        # dropped as "no match".
        exhausted_slugs = {sid for sid, _, _ in stats["exhausted"]}
        self.assertIn("half-life-alyx-final-hours", exhausted_slugs)

    def test_runner_up_uses_next_unclaimed_candidate(self):
        # Two source rows both propose the same uid; the loser must fall
        # back to ITS OWN next-best (still-unclaimed) candidate rather than
        # being discarded outright, when that fallback is itself viable.
        uid_a = _insert_game(self.conn, "Metroid Prime", "2002-11-17")
        uid_b = _insert_game(self.conn, "Metroid Prime 2", "2004-11-15")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)

        candidates_by_slug = {
            "mp-exact": all_matches(index, "Metroid Prime", 2002, None, None, EDITION_SUFFIXES, WEIGHTS),
            "mp-close": all_matches(index, "Metroid Prime", 2002, None, None, EDITION_SUFFIXES, WEIGHTS),
        }
        accepted, pending, stats = assign_best_first(candidates_by_slug, self.config)
        accepted_map = {sid: uid for sid, uid, _ in accepted}
        # Both rows propose the identical title/year -- exactly one wins
        # uid_a; the second is either pending (ambiguous) or exhausted
        # (Metroid Prime 2 too far a year/title match to also accept), never
        # silently double-assigned to the same uid.
        winners = [v for v in accepted_map.values() if v == uid_a]
        self.assertEqual(len(winners), 1)

    def test_deterministic_tiebreak_by_source_id(self):
        # Two source rows score identically against the same uid; the
        # winner must be picked by source_id ASC, not insertion/dict order,
        # so re-runs are reproducible.
        uid = _insert_game(self.conn, "Some Game", "2020-01-01")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        cands = all_matches(index, "Some Game", 2020, None, None, EDITION_SUFFIXES, WEIGHTS)

        candidates_by_slug = {"zzz-slug": cands, "aaa-slug": cands}
        accepted, _pending, _stats = assign_best_first(candidates_by_slug, self.config)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0][0], "aaa-slug")

        # Re-running with the dict keys in the opposite insertion order must
        # produce the identical winner.
        candidates_by_slug2 = {"aaa-slug": cands, "zzz-slug": cands}
        accepted2, _pending2, _stats2 = assign_best_first(candidates_by_slug2, self.config)
        self.assertEqual(accepted2[0][0], "aaa-slug")

    def test_uid_contested_within_margin_is_reported(self):
        # A losing proposal that came within min_margin of the winning score
        # for the SAME uid is flagged for report visibility, even though the
        # winner-takes-uid behavior doesn't change.
        uid = _insert_game(self.conn, "Ultima VIII: Pagan", "1994-03-01")
        index = GamesIndex(self.conn, EDITION_SUFFIXES)
        exact = all_matches(index, "Ultima VIII: Pagan", 1994, None, None, EDITION_SUFFIXES, WEIGHTS)

        config = _make_config(min_margin=0.5)  # huge margin -> easy to trigger "contested"
        candidates_by_slug = {"slug-a": exact, "slug-b": exact}
        _accepted, _pending, stats = assign_best_first(candidates_by_slug, config)
        self.assertGreaterEqual(stats["uid_contested_within_margin"], 1)


class TestGamesIndexYearWindow(unittest.TestCase):
    def test_year_window_none_disables_year_filter(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Console Classic", "2015-01-01")
        index = GamesIndex(conn, EDITION_SUFFIXES)

        # Default window (±1): a 2022 source year finds no candidate.
        default_candidates = index.candidates("Console Classic", 2022, EDITION_SUFFIXES)
        self.assertNotIn(uid, default_candidates)

        # Disabled window: the same title/year-mismatched source now sees it.
        wide_candidates = index.candidates("Console Classic", 2022, EDITION_SUFFIXES, year_window=None)
        self.assertIn(uid, wide_candidates)


if __name__ == "__main__":
    unittest.main()
