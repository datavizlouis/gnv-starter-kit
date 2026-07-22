import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts.config import Config
from scripts.db import init_db
from scripts.discover import (
    admit_residuals,
    apply_residual_reviews,
    build_residual_pool,
    export_residual_review,
    process_residuals,
    residual_report_text,
)

EDITION_SUFFIXES = ["deluxe edition", "game of the year edition"]


def _make_config(**discovery_overrides):
    discovery = {
        "steam_min_reviews": 100,
        "min_year": 1950,
        "bundle_keywords": ["trilogy", "collection"],
        "dlc_cosmetic_keywords": ["skin pack"],
        "wide_year_dup_title_bar": 0.95,
    }
    discovery.update(discovery_overrides)
    return Config(
        raw={
            "editions": {"suffixes": EDITION_SUFFIXES},
            "discovery": discovery,
            "matching": {
                "auto_accept": 0.92, "auto_reject": 0.60, "min_margin": 0.05,
                "weight_title": 0.60, "weight_year": 0.20, "weight_platform": 0.10, "weight_developer": 0.10,
            },
        }
    )


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_game(conn, uid, title, released, origin="igdb"):
    conn.execute(
        "INSERT INTO games (game_uid, game_title, first_released, origin, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, '2026-01-01', '2026-01-01')",
        (uid, title, released, origin),
    )
    conn.commit()


def _accept_crosswalk(conn, game_uid, source, source_id):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, ?, ?, 'accepted', 1.0, 'test_setup', '2026-01-01')",
        (game_uid, source, source_id),
    )
    conn.commit()


class TestBuildResidualPool(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_scored_mc_slug_with_no_claim_becomes_residual(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('unclaimed', 'Unclaimed Game', '2020-01-01', 80)"
        )
        self.conn.commit()
        stats = build_residual_pool(self.conn, self.config)
        self.assertEqual(stats["residual_mc_added_or_refreshed"], 1)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source_id='unclaimed'").fetchone()
        self.assertEqual(row["source"], "metacritic")
        self.assertIsNone(row["status"])

    def test_mc_slug_with_accepted_crosswalk_excluded(self):
        _insert_game(self.conn, 1, "Claimed Game", "2020-01-01")
        _accept_crosswalk(self.conn, 1, "metacritic", "claimed")
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('claimed', 'Claimed Game', '2020-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source_id='claimed'").fetchone()
        self.assertIsNone(row)

    def test_mc_slug_claimed_by_pool_gate_excluded_even_without_crosswalk(self):
        # A pool row that holds this slug via gate_metacritic_slug but never
        # admitted (e.g. excluded for cosmetic_dlc/no_date) still "owns" the
        # slug -- it must not ALSO become a residual candidate.
        self.conn.execute(
            "INSERT INTO discovery_pool (igdb_id, gate_metacritic_slug, gate_metacritic_status) "
            "VALUES (1, 'spoken-for', 'accepted')"
        )
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('spoken-for', 'Spoken For', '2020-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source_id='spoken-for'").fetchone()
        self.assertIsNone(row)

    def test_unscored_mc_slug_never_becomes_residual(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date) VALUES ('no-score', 'No Score', '2020-01-01')"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source_id='no-score'").fetchone()
        self.assertIsNone(row)

    def test_wikidata_enwiki_paged_qid_unclaimed_becomes_residual(self):
        self.conn.execute(
            "INSERT INTO stg_wikidata (qid, title, enwiki_title, pub_date) "
            "VALUES ('Q1', 'Some Indie', 'Some Indie', '2019-05-01')"
        )
        self.conn.commit()
        stats = build_residual_pool(self.conn, self.config)
        self.assertEqual(stats["residual_wd_added_or_refreshed"], 1)

    def test_wikidata_qid_without_enwiki_page_never_becomes_residual(self):
        self.conn.execute(
            "INSERT INTO stg_wikidata (qid, title, pub_date) VALUES ('Q2', 'No Page', '2019-05-01')"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source='wikidata'").fetchone()
        self.assertIsNone(row)

    def test_steam_game_type_above_threshold_becomes_residual(self):
        self.conn.execute(
            "INSERT INTO stg_steam (appid, name, type, release_date, total_reviews) "
            "VALUES (100, 'Steam Only Game', 'game', '2021-01-01', 500)"
        )
        self.conn.commit()
        stats = build_residual_pool(self.conn, self.config)
        self.assertEqual(stats["residual_steam_added_or_refreshed"], 1)

    def test_steam_non_game_type_never_becomes_residual(self):
        # Residual Steam admission requires type='game' STRICTLY (unlike the
        # pool gate, nothing else vets a residual row's identity).
        self.conn.execute(
            "INSERT INTO stg_steam (appid, name, type, release_date, total_reviews) "
            "VALUES (101, 'A Soundtrack', 'dlc', '2021-01-01', 500)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source='steam'").fetchone()
        self.assertIsNone(row)

    def test_steam_appid_already_in_pool_excluded(self):
        self.conn.execute("INSERT INTO discovery_pool (igdb_id, steam_appid) VALUES (1, '102')")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, name, type, release_date, total_reviews) "
            "VALUES (102, 'Pool Game', 'game', '2021-01-01', 500)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM residual_pool WHERE source='steam'").fetchone()
        self.assertIsNone(row)

    def test_is_idempotent_and_preserves_existing_status(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('slug-a', 'Slug A', '2020-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        self.conn.execute("UPDATE residual_pool SET status='excluded', exclude_reason='human_dup' WHERE source_id='slug-a'")
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        row = self.conn.execute("SELECT status, exclude_reason FROM residual_pool WHERE source_id='slug-a'").fetchone()
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["exclude_reason"], "human_dup")


class TestProcessResidualsCascade(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_near_dup_of_answered_target_routed_to_review_crosswalk_untouched(self):
        # The exact Half-Life: Alyx scenario, one layer up: an admitted game
        # already holds its correct metacritic crosswalk (as pool admission
        # would have written); a documentary-page slug (never claimed by the
        # pool matcher, since its only candidate was taken) must be routed
        # to pending_review, NEVER accepted as a second link or a new row.
        _insert_game(self.conn, 1, "Half-Life: Alyx", "2020-03-23")
        _accept_crosswalk(self.conn, 1, "metacritic", "half-life-alyx")
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_user) "
            "VALUES ('half-life-alyx-final-hours', 'Half-Life: Alyx - Final Hours', '2020-03-23', 8.0)"
        )
        self.conn.commit()

        build_residual_pool(self.conn, self.config)
        stats = process_residuals(self.conn, self.config)
        self.assertEqual(stats["residual_metacritic_exhausted_to_review"], 1)

        row = self.conn.execute(
            "SELECT status, matched_game_uid FROM residual_pool WHERE source_id='half-life-alyx-final-hours'"
        ).fetchone()
        self.assertEqual(row["status"], "pending_review")
        self.assertEqual(row["matched_game_uid"], 1)
        cw = self.conn.execute(
            "SELECT * FROM crosswalk WHERE source='metacritic' AND source_id='half-life-alyx-final-hours'"
        ).fetchall()
        self.assertEqual(len(cw), 0)

    def test_low_confidence_pending_match_also_never_touches_crosswalk(self):
        _insert_game(self.conn, 1, "Some Game", "2020-01-01")
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('somewhat-similar', 'Some Other Game', '2020-06-01', 70)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        cw = self.conn.execute(
            "SELECT * FROM crosswalk WHERE source='metacritic' AND source_id='somewhat-similar'"
        ).fetchall()
        self.assertEqual(len(cw), 0)

    def test_cosmetic_keyword_excluded_outright(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_user) "
            "VALUES ('cosmetic-dlc', 'Some Game: Skin Pack', '2021-01-01', 7.0)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        stats = process_residuals(self.conn, self.config)
        self.assertEqual(stats["residual_cosmetic_excluded"], 1)
        row = self.conn.execute("SELECT status, exclude_reason FROM residual_pool WHERE source_id='cosmetic-dlc'").fetchone()
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["exclude_reason"], "cosmetic_keyword")

    def test_bundle_keyword_routed_to_review_not_excluded(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('mega-trilogy', 'Mega Trilogy', '2015-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        stats = process_residuals(self.conn, self.config)
        self.assertEqual(stats["residual_bundle_review"], 1)
        row = self.conn.execute("SELECT status, exclude_reason FROM residual_pool WHERE source_id='mega-trilogy'").fetchone()
        self.assertEqual(row["status"], "pending_review")
        self.assertEqual(row["exclude_reason"], "bundle_keyword")

    def test_edition_suffix_collapses_onto_existing_row(self):
        _insert_game(self.conn, 1, "Some RPG", "2018-06-01")
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('some-rpg-deluxe', 'Some RPG: Deluxe Edition', '2018-06-01', 88)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        row = self.conn.execute("SELECT status, matched_game_uid FROM residual_pool WHERE source_id='some-rpg-deluxe'").fetchone()
        self.assertEqual(row["status"], "matched_existing")
        self.assertEqual(row["matched_game_uid"], 1)
        cw = self.conn.execute(
            "SELECT * FROM crosswalk WHERE source='metacritic' AND source_id='some-rpg-deluxe' AND status='accepted'"
        ).fetchall()
        self.assertEqual(len(cw), 1)

    def test_no_date_and_pre_min_year_excluded(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, score_meta) VALUES ('no-date', 'No Date Game', 80)"
        )
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('ancient', 'Ancient Game', '1940-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        r1 = self.conn.execute("SELECT exclude_reason FROM residual_pool WHERE source_id='no-date'").fetchone()
        r2 = self.conn.execute("SELECT exclude_reason FROM residual_pool WHERE source_id='ancient'").fetchone()
        self.assertEqual(r1["exclude_reason"], "no_date")
        self.assertEqual(r2["exclude_reason"], "pre_min_year")

    def test_cross_source_clustering_indie_with_mc_and_steam_pages(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('indie-gem', 'Indie Gem', '2022-05-05', 85)"
        )
        self.conn.execute(
            "INSERT INTO stg_steam (appid, name, type, release_date, total_reviews) "
            "VALUES (999001, 'Indie Gem', 'game', '2022-05-06', 500)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        stats = process_residuals(self.conn, self.config)
        self.assertEqual(stats["residual_clusters"], 1)
        self.assertEqual(stats["residual_new_rows"], 1)

        head = self.conn.execute("SELECT status FROM residual_pool WHERE source_id='indie-gem'").fetchone()
        member = self.conn.execute("SELECT status, cluster_source, cluster_source_id FROM residual_pool WHERE source_id='999001'").fetchone()
        self.assertEqual(head["status"], "new_row")
        self.assertEqual(member["status"], "clustered")
        self.assertEqual(member["cluster_source"], "metacritic")
        self.assertEqual(member["cluster_source_id"], "indie-gem")

    def test_genuinely_solo_survivor_becomes_new_row(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('solo-indie', 'Solo Indie', '2022-01-01', 85)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        row = self.conn.execute("SELECT status FROM residual_pool WHERE source_id='solo-indie'").fetchone()
        self.assertEqual(row["status"], "new_row")


class TestAdmitResiduals(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_dry_run_writes_nothing(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('solo-indie', 'Solo Indie', '2022-01-01', 85)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        stats = admit_residuals(self.conn, self.config, dry_run=True)
        self.assertEqual(stats["would_admit_residuals"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM games").fetchone()[0], 0)

    def test_metacritic_field_mapping(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta, developer, publisher, "
            "genres, esrb, description, platforms, url) VALUES "
            "('solo-mc', 'Solo MC Game', '2022-01-01', 85, 'Dev Co', 'Pub Co', 'RPG', 'T', "
            "'A synopsis.', 'PC', 'https://www.metacritic.com/game/solo-mc/')"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        admit_residuals(self.conn, self.config)

        g = self.conn.execute("SELECT * FROM games WHERE game_title='Solo MC Game'").fetchone()
        self.assertIsNotNone(g)
        self.assertEqual(g["origin"], "metacritic")
        self.assertEqual(g["url_metacritic"], "https://www.metacritic.com/game/solo-mc/")
        self.assertEqual(g["developer"], "Dev Co")
        self.assertEqual(g["game_synopsis"], "A synopsis.")
        cw = self.conn.execute(
            "SELECT * FROM crosswalk WHERE game_uid=? AND source='metacritic' AND status='accepted'", (g["game_uid"],)
        ).fetchall()
        self.assertEqual(len(cw), 1)

    def test_steam_field_mapping(self):
        self.conn.execute(
            "INSERT INTO stg_steam (appid, name, type, release_date, total_reviews, developers, publishers, "
            "genres, short_description) VALUES "
            "(777001, 'Solo Steam Game', 'game', '2022-01-01', 500, 'Dev Co', 'Pub Co', 'Action', 'A blurb.')"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        admit_residuals(self.conn, self.config)

        g = self.conn.execute("SELECT * FROM games WHERE game_title='Solo Steam Game'").fetchone()
        self.assertIsNotNone(g)
        self.assertEqual(g["origin"], "steam")
        self.assertEqual(g["url_steamid"], "https://store.steampowered.com/app/777001")

    def test_wikidata_field_mapping_and_p1733_steam_crosswalk(self):
        self.conn.execute(
            "INSERT INTO stg_wikidata (qid, title, pub_date, enwiki_title, steam_appid, developer, publisher) "
            "VALUES ('Q99', 'Solo WD Game', '2019-05-01', 'Solo WD Game', '888001', 'Dev Co', 'Pub Co')"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        admit_residuals(self.conn, self.config)

        g = self.conn.execute("SELECT * FROM games WHERE game_title='Solo WD Game'").fetchone()
        self.assertIsNotNone(g)
        self.assertEqual(g["origin"], "wikidata")
        self.assertEqual(g["url_wikipedia"], "https://en.wikipedia.org/wiki/Solo_WD_Game")
        cw_steam = self.conn.execute(
            "SELECT * FROM crosswalk WHERE game_uid=? AND source='steam' AND source_id='888001' AND status='accepted'",
            (g["game_uid"],),
        ).fetchall()
        self.assertEqual(len(cw_steam), 1)

    def test_cluster_member_backfills_head_missing_fields(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('indie-gem', 'Indie Gem', '2022-05-05', 85)"
        )
        self.conn.execute(
            "INSERT INTO stg_steam (appid, name, type, release_date, total_reviews) "
            "VALUES (999001, 'Indie Gem', 'game', '2022-05-06', 500)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        admit_residuals(self.conn, self.config)

        g = self.conn.execute("SELECT * FROM games WHERE game_title='Indie Gem'").fetchone()
        self.assertIsNotNone(g)
        self.assertEqual(g["origin"], "metacritic")  # metacritic precedence over steam
        self.assertEqual(g["url_steamid"], "https://store.steampowered.com/app/999001")  # backfilled from member
        sources = {
            r["source"]
            for r in self.conn.execute("SELECT source FROM crosswalk WHERE game_uid=?", (g["game_uid"],))
        }
        self.assertEqual(sources, {"metacritic", "steam"})

    def test_is_idempotent(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('solo-indie', 'Solo Indie', '2022-01-01', 85)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        admit_residuals(self.conn, self.config)
        stats2 = admit_residuals(self.conn, self.config)
        self.assertEqual(stats2["residual_admitted"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM games").fetchone()[0], 1)


class TestResidualReviewRoundTrip(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def _write_decision(self, path, source_id, decision):
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        for row in rows:
            if row["source_id"] == source_id:
                row["decision"] = decision
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

    def test_dup_decision_permanently_excludes(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('mega-trilogy', 'Mega Trilogy', '2015-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "residual_review.csv"
            export_residual_review(self.conn, path)
            self._write_decision(path, "mega-trilogy", "dup")
            stats = apply_residual_reviews(self.conn, path)
            self.assertEqual(stats["residual_review_dup"], 1)

        row = self.conn.execute("SELECT status, exclude_reason FROM residual_pool WHERE source_id='mega-trilogy'").fetchone()
        self.assertEqual(row["status"], "excluded")
        self.assertEqual(row["exclude_reason"], "human_dup")

        # Must never be resurrected as a candidate by a later rebuild.
        build_residual_pool(self.conn, self.config)
        row2 = self.conn.execute("SELECT status FROM residual_pool WHERE source_id='mega-trilogy'").fetchone()
        self.assertEqual(row2["status"], "excluded")

    def test_new_decision_survives_cascade_rerun_and_admits(self):
        # Regression: a naive reset-to-NULL would let the SAME deterministic
        # heuristic (bundle_keyword) re-flag this row on the very next
        # cascade run, permanently undoing the human's decision.
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('mega-trilogy', 'Mega Trilogy', '2015-01-01', 80)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "residual_review.csv"
            export_residual_review(self.conn, path)
            self._write_decision(path, "mega-trilogy", "new")
            apply_residual_reviews(self.conn, path)

        row = self.conn.execute("SELECT status FROM residual_pool WHERE source_id='mega-trilogy'").fetchone()
        self.assertEqual(row["status"], "human_confirmed_new")

        process_residuals(self.conn, self.config)
        row2 = self.conn.execute("SELECT status FROM residual_pool WHERE source_id='mega-trilogy'").fetchone()
        self.assertEqual(row2["status"], "new_row")

        admit_residuals(self.conn, self.config)
        g = self.conn.execute("SELECT * FROM games WHERE game_title='Mega Trilogy'").fetchone()
        self.assertIsNotNone(g)

    def test_residual_report_text_runs_without_error(self):
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) "
            "VALUES ('solo-indie', 'Solo Indie', '2022-01-01', 85)"
        )
        self.conn.commit()
        build_residual_pool(self.conn, self.config)
        process_residuals(self.conn, self.config)
        text = residual_report_text(self.conn, self.config)
        self.assertIn("Residual admission report", text)
        self.assertIn("Solo Indie", text)


if __name__ == "__main__":
    unittest.main()
