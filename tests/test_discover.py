import sqlite3
import unittest

from scripts.config import Config
from scripts.db import init_db
from scripts.discover import (
    admit,
    build_discovery_pool,
    evaluate_eligibility,
    gate_metacritic,
    gate_steam,
    gate_wikidata,
    run_gates,
)
from scripts.match import GamesIndex
from scripts.reset import extract_legacy_links

EDITION_SUFFIXES = ["game of the year edition", "definitive edition"]


def _make_config(**discovery_overrides):
    discovery = {
        "steam_min_reviews": 500,
        "min_year": 1950,
        "igdb_categories": [0, 4, 8, 9, 10],
    }
    discovery.update(discovery_overrides)
    return Config(
        raw={
            "editions": {"suffixes": EDITION_SUFFIXES},
            "discovery": discovery,
            "matching": {
                "auto_accept": 0.92,
                "auto_reject": 0.60,
                "min_margin": 0.05,
                "weight_title": 0.60,
                "weight_year": 0.20,
                "weight_platform": 0.10,
                "weight_developer": 0.10,
            },
        }
    )


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_stg_igdb(conn, igdb_id, name, category=0, date=None, steam_appid=None,
                     wikipedia_url=None, platforms=None, developer=None, slug=None, url=None,
                     rating_count=None, aggregated_rating_count=None,
                     rating=None, aggregated_rating=None,
                     time_to_beat_normally=None, time_to_beat_count=None,
                     parent_igdb_id=None):
    conn.execute(
        """
        INSERT INTO stg_igdb (igdb_id, name, category, first_release_date, steam_appid,
                              wikipedia_url, platforms, developer, slug, url,
                              rating_count, aggregated_rating_count, rating, aggregated_rating,
                              time_to_beat_normally, time_to_beat_count, parent_igdb_id)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (igdb_id, name, category, date, steam_appid, wikipedia_url, platforms, developer, slug, url,
         rating_count, aggregated_rating_count, rating, aggregated_rating,
         time_to_beat_normally, time_to_beat_count, parent_igdb_id),
    )
    conn.commit()


class TestPoolBuild(unittest.TestCase):
    def test_only_main_family_categories_enter_pool(self):
        conn = _make_conn()
        _insert_stg_igdb(conn, 1, "Main Game", category=0)
        _insert_stg_igdb(conn, 2, "Some DLC", category=1)
        _insert_stg_igdb(conn, 3, "A Remake", category=8)
        _insert_stg_igdb(conn, 4, "A Bundle", category=3)

        stats = build_discovery_pool(conn, _make_config())
        self.assertEqual(stats["pool_rows"], 2)
        ids = {r["igdb_id"] for r in conn.execute("SELECT igdb_id FROM discovery_pool")}
        self.assertEqual(ids, {1, 3})

    def test_dlc_expansion_episode_enter_pool_with_default_categories(self):
        # 2026-07-19 decision: dlc_addon/expansion/episode join the pool
        # (admission is still gated separately — see TestEligibility).
        conn = _make_conn()
        _insert_stg_igdb(conn, 1, "Main Game", category=0)
        _insert_stg_igdb(conn, 2, "Some DLC", category=1)
        _insert_stg_igdb(conn, 3, "Some Expansion", category=2)
        _insert_stg_igdb(conn, 4, "Some Episode", category=6)
        _insert_stg_igdb(conn, 5, "A Bundle", category=3)  # still excluded

        stats = build_discovery_pool(conn, _make_config(igdb_categories=[0, 1, 2, 4, 6, 8, 9, 10]))
        ids = {r["igdb_id"] for r in conn.execute("SELECT igdb_id FROM discovery_pool")}
        self.assertEqual(ids, {1, 2, 3, 4})

    def test_pool_rebuild_preserves_gate_results(self):
        conn = _make_conn()
        _insert_stg_igdb(conn, 1, "Main Game", category=0, date="2020-05-01")
        config = _make_config()
        build_discovery_pool(conn, config)
        conn.execute(
            "UPDATE discovery_pool SET gate_steam_reviews = 1234 WHERE igdb_id = 1"
        )
        conn.commit()
        build_discovery_pool(conn, config)
        row = conn.execute("SELECT gate_steam_reviews, year FROM discovery_pool WHERE igdb_id = 1").fetchone()
        self.assertEqual(row["gate_steam_reviews"], 1234)
        self.assertEqual(row["year"], 2020)


class TestGates(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_legacy_link_passes_metacritic_gate(self):
        _insert_stg_igdb(self.conn, 1, "Half-Life 2", date="2004-11-16")
        self.conn.execute(
            "INSERT INTO legacy_links (igdb_id, source, source_id) VALUES (1, 'metacritic', 'half-life-2')"
        )
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, score_meta) VALUES ('half-life-2', 'Half-Life 2', 96)"
        )
        build_discovery_pool(self.conn, self.config)
        gate_metacritic(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM discovery_pool WHERE igdb_id = 1").fetchone()
        self.assertEqual(row["gate_metacritic_slug"], "half-life-2")
        self.assertEqual(row["gate_metacritic_status"], "accepted")
        self.assertEqual(row["gate_metacritic_confidence"], 1.0)

    def test_fuzzy_metacritic_match_assigns_slug(self):
        _insert_stg_igdb(
            self.conn, 2, "Divinity Original Sin 2", date="2017-09-14",
            platforms="PC", developer="Larian Studios",
        )
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, platforms, developer, score_meta) "
            "VALUES ('divinity-original-sin-ii', 'Divinity: Original Sin II', '2017-09-14', 'PC', 'Larian Studios', 93)"
        )
        build_discovery_pool(self.conn, self.config)
        stats = gate_metacritic(self.conn, self.config)
        self.assertEqual(stats["mc_gate_fuzzy_accepted"], 1)
        row = self.conn.execute("SELECT * FROM discovery_pool WHERE igdb_id = 2").fetchone()
        self.assertEqual(row["gate_metacritic_slug"], "divinity-original-sin-ii")
        self.assertEqual(row["gate_metacritic_status"], "accepted")

    def test_wikipedia_url_alone_passes_wikidata_gate(self):
        _insert_stg_igdb(
            self.conn, 3, "Obscure But Notable", date="2011-01-01",
            wikipedia_url="https://en.wikipedia.org/wiki/Obscure_But_Notable",
        )
        build_discovery_pool(self.conn, self.config)
        stats = gate_wikidata(self.conn, self.config)
        self.assertEqual(stats["wd_gate_wikipedia_url"], 1)
        row = self.conn.execute("SELECT * FROM discovery_pool WHERE igdb_id = 3").fetchone()
        self.assertEqual(row["gate_wikidata_status"], "accepted")
        self.assertIsNone(row["gate_wikidata_qid"])  # no matching wikidata entity staged

    def test_shared_steam_appid_matches_wikidata_entity(self):
        _insert_stg_igdb(self.conn, 4, "Appid Game", date="2015-01-01", steam_appid="440")
        self.conn.execute(
            "INSERT INTO stg_wikidata (qid, title, steam_appid) VALUES ('Q1234', 'Appid Game', '440')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM discovery_pool WHERE igdb_id = 4").fetchone()
        self.assertEqual(row["gate_wikidata_qid"], "Q1234")
        self.assertEqual(row["gate_wikidata_status"], "accepted")

    def test_steam_gate_copies_review_counts(self):
        _insert_stg_igdb(self.conn, 5, "Steam Hit", date="2018-01-01", steam_appid="777")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (777, 9001, '2026-01-01')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_steam(self.conn)
        row = self.conn.execute("SELECT gate_steam_reviews FROM discovery_pool WHERE igdb_id = 5").fetchone()
        self.assertEqual(row["gate_steam_reviews"], 9001)


class TestEligibility(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def _eligibility(self, igdb_id):
        return self.conn.execute(
            "SELECT gates, eligible, exclude_reason, year FROM discovery_pool WHERE igdb_id = ?",
            (igdb_id,),
        ).fetchone()

    def test_gate_or_logic_and_exclusions(self):
        # 1: steam gate passes (>=500)
        _insert_stg_igdb(self.conn, 1, "Steam Game", date="2018-01-01", steam_appid="1")
        self.conn.execute("INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (1, 501, 'x')")
        # 2: steam reviews below threshold -> no gate
        _insert_stg_igdb(self.conn, 2, "Small Game", date="2018-01-01", steam_appid="2")
        self.conn.execute("INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (2, 499, 'x')")
        # 3: wikipedia gate but no date anywhere -> no_date
        _insert_stg_igdb(self.conn, 3, "Undated", wikipedia_url="https://en.wikipedia.org/wiki/Undated")
        # 4: wikipedia gate but pre-min_year
        _insert_stg_igdb(self.conn, 4, "Ancient", date="1948-01-01",
                         wikipedia_url="https://en.wikipedia.org/wiki/Ancient")
        # 5: no gates at all
        _insert_stg_igdb(self.conn, 5, "Nobody Cares", date="2018-01-01")

        build_discovery_pool(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, self.config)

        self.assertEqual((self._eligibility(1)["eligible"], self._eligibility(1)["gates"]), (1, "steam"))
        self.assertEqual((self._eligibility(2)["eligible"], self._eligibility(2)["exclude_reason"]), (0, "no_gate"))
        self.assertEqual(self._eligibility(3)["exclude_reason"], "no_date")
        self.assertEqual(self._eligibility(4)["exclude_reason"], "pre_min_year")
        self.assertEqual(self._eligibility(5)["exclude_reason"], "no_gate")

    def test_unscored_metacritic_slug_does_not_count_as_gate(self):
        _insert_stg_igdb(self.conn, 6, "Unscored Page", date="2019-01-01")
        self.conn.execute("INSERT INTO legacy_links (igdb_id, source, source_id) VALUES (6, 'metacritic', 'unscored')")
        self.conn.execute("INSERT INTO stg_metacritic (slug, title, score_meta) VALUES ('unscored', 'Unscored Page', NULL)")
        build_discovery_pool(self.conn, self.config)
        gate_metacritic(self.conn, self.config)
        evaluate_eligibility(self.conn, self.config)
        row = self.conn.execute("SELECT * FROM discovery_pool WHERE igdb_id = 6").fetchone()
        self.assertEqual(row["gate_metacritic_status"], "accepted")  # link kept
        self.assertEqual(row["exclude_reason"], "no_gate")           # but no gate pass

    def test_date_backfilled_from_metacritic(self):
        _insert_stg_igdb(self.conn, 7, "No IGDB Date")
        self.conn.execute("INSERT INTO legacy_links (igdb_id, source, source_id) VALUES (7, 'metacritic', 'nid')")
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, release_date, score_meta) VALUES ('nid', 'No IGDB Date', '2012-03-04', 80)"
        )
        build_discovery_pool(self.conn, self.config)
        gate_metacritic(self.conn, self.config)
        evaluate_eligibility(self.conn, self.config)
        row = self.conn.execute("SELECT eligible, year FROM discovery_pool WHERE igdb_id = 7").fetchone()
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(row["year"], 2012)

    def test_metacritic_user_score_alone_counts_as_gate(self):
        # Regression: "Meccha Chameleon" — matched a real Metacritic page
        # with a user score but no aggregated critic score. 2026-07-19
        # decision: either score is real external corroboration.
        _insert_stg_igdb(self.conn, 8, "Meccha Chameleon", date="2019-01-01")
        self.conn.execute("INSERT INTO legacy_links (igdb_id, source, source_id) VALUES (8, 'metacritic', 'mc')")
        self.conn.execute(
            "INSERT INTO stg_metacritic (slug, title, score_meta, score_user) VALUES ('mc', 'Meccha Chameleon', NULL, 7.8)"
        )
        build_discovery_pool(self.conn, self.config)
        gate_metacritic(self.conn, self.config)
        evaluate_eligibility(self.conn, self.config)
        row = self._eligibility(8)
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(row["gates"], "metacritic")

    def test_igdb_own_score_gate(self):
        # 2026-07-19: igdb_rating_min_count retired -- any own score (rating
        # OR aggregated_rating) present at all now passes, no count floor.
        config = _make_config()
        _insert_stg_igdb(self.conn, 9, "Console Port With No External Match",
                         date="2005-01-01", rating=72.0)
        build_discovery_pool(self.conn, config)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute(
            "SELECT gates, eligible FROM discovery_pool WHERE igdb_id = 9"
        ).fetchone()
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(row["gates"], "igdb")

    def test_igdb_aggregated_rating_alone_also_passes(self):
        config = _make_config()
        _insert_stg_igdb(self.conn, 11, "Critic Rated Only", date="2005-01-01", aggregated_rating=80.0)
        build_discovery_pool(self.conn, config)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute(
            "SELECT gates, eligible FROM discovery_pool WHERE igdb_id = 11"
        ).fetchone()
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(row["gates"], "igdb")

    def test_igdb_no_own_score_no_gate(self):
        # rating_count alone (no rating/aggregated_rating value) no longer
        # qualifies -- the count-based gate was retired entirely.
        config = _make_config()
        _insert_stg_igdb(self.conn, 10, "Rated By Nobody", date="2005-01-01", rating_count=10)
        build_discovery_pool(self.conn, config)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute(
            "SELECT exclude_reason FROM discovery_pool WHERE igdb_id = 10"
        ).fetchone()
        self.assertEqual(row["exclude_reason"], "no_gate")

    def test_dlc_playtime_gate_admits_with_enough_corroborated_hours(self):
        config = _make_config(
            igdb_categories=[0, 1], dlc_min_hours=2, dlc_min_submissions=2,
        )
        _insert_stg_igdb(
            self.conn, 11, "Old World Blues", category=1, date="2011-07-19",
            time_to_beat_normally=16320, time_to_beat_count=2,  # 4.5hrs, 2 submissions
        )
        build_discovery_pool(self.conn, config)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute("SELECT gates, eligible FROM discovery_pool WHERE igdb_id = 11").fetchone()
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(row["gates"], "playtime")

    def test_dlc_playtime_gate_rejects_single_noisy_submission(self):
        # Regression: verified live that a single IGDB game_time_to_beats
        # submission can be wildly inflated (Skyrim's Hearthfire DLC showed
        # ~110 "normally" hours from count=1). dlc_min_submissions guards
        # against exactly this.
        config = _make_config(
            igdb_categories=[0, 1], dlc_min_hours=2, dlc_min_submissions=2,
        )
        _insert_stg_igdb(
            self.conn, 12, "Hearthfire", category=1, date="2012-09-04",
            time_to_beat_normally=396000, time_to_beat_count=1,
        )
        build_discovery_pool(self.conn, config)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute("SELECT exclude_reason FROM discovery_pool WHERE igdb_id = 12").fetchone()
        self.assertEqual(row["exclude_reason"], "no_gate")

    def test_dlc_own_gate_admits_without_playtime_data(self):
        # DLC can also get in via the SAME gates as anything else (its own
        # Metacritic/Wikidata/Steam/IGDB signal), not just the playtime gate.
        config = _make_config(igdb_categories=[0, 1], steam_min_reviews=100)
        _insert_stg_igdb(self.conn, 13, "Blood and Wine", category=1, date="2016-05-31", steam_appid="13")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (13, 500, 'x')"
        )
        build_discovery_pool(self.conn, config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute("SELECT gates, eligible FROM discovery_pool WHERE igdb_id = 13").fetchone()
        self.assertEqual(row["eligible"], 1)
        self.assertEqual(row["gates"], "steam")

    def test_dlc_cosmetic_keyword_forces_exclusion_despite_gate_pass(self):
        config = _make_config(
            igdb_categories=[0, 1], steam_min_reviews=100,
            dlc_cosmetic_keywords=["weapon pack", "skin pack"],
        )
        _insert_stg_igdb(self.conn, 14, "Some Game: Weapon Pack", category=1,
                         date="2020-01-01", steam_appid="14")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (14, 1000, 'x')"
        )
        build_discovery_pool(self.conn, config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, config)
        row = self.conn.execute("SELECT eligible, exclude_reason FROM discovery_pool WHERE igdb_id = 14").fetchone()
        self.assertEqual(row["eligible"], 0)
        self.assertEqual(row["exclude_reason"], "cosmetic_dlc_excluded")

    def test_expansion_and_episode_still_require_a_gate(self):
        # Expansion/episode join the pool unconditionally (unlike dlc_addon),
        # but still need to clear a gate like any other pool category — no
        # blanket admission just for being in one of these categories.
        config = _make_config(igdb_categories=[0, 2, 6])
        _insert_stg_igdb(self.conn, 15, "Obscure Expansion Pack", category=2, date="2005-01-01")
        _insert_stg_igdb(self.conn, 16, "Obscure Episode", category=6, date="2005-01-01")
        build_discovery_pool(self.conn, config)
        evaluate_eligibility(self.conn, config)
        for igdb_id in (15, 16):
            row = self.conn.execute(
                "SELECT exclude_reason FROM discovery_pool WHERE igdb_id = ?", (igdb_id,)
            ).fetchone()
            self.assertEqual(row["exclude_reason"], "no_gate")


class TestSteamTypeGate(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config(steam_min_reviews=100)

    def _steam_gate(self, igdb_id):
        return self.conn.execute(
            "SELECT gates, eligible FROM discovery_pool WHERE igdb_id=?", (igdb_id,)
        ).fetchone()

    def test_null_type_passes(self):
        _insert_stg_igdb(self.conn, 1, "No Details Yet", date="2020-01-01", steam_appid="1")
        self.conn.execute("INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (1, 500, 'x')")
        build_discovery_pool(self.conn, self.config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, self.config)
        self.assertEqual(self._steam_gate(1)["gates"], "steam")

    def test_game_type_passes(self):
        _insert_stg_igdb(self.conn, 2, "A Real Game", date="2020-01-01", steam_appid="2")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, type, total_reviews, appreviews_fetched_at) VALUES (2, 'game', 500, 'x')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, self.config)
        self.assertEqual(self._steam_gate(2)["gates"], "steam")

    def test_unavailable_type_still_passes_for_pool_rows(self):
        # 2026-07-19 decision: a delisted-but-reviewed game still counts for
        # POOL rows -- IGDB's own category already vets this row's identity.
        _insert_stg_igdb(self.conn, 3, "Delisted Classic", date="2020-01-01", steam_appid="3")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, type, total_reviews, appreviews_fetched_at) VALUES (3, 'unavailable', 500, 'x')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, self.config)
        self.assertEqual(self._steam_gate(3)["gates"], "steam")

    def test_dlc_type_does_not_pass(self):
        _insert_stg_igdb(self.conn, 4, "Actually A DLC Appid", date="2020-01-01", steam_appid="4")
        self.conn.execute(
            "INSERT INTO stg_steam (appid, type, total_reviews, appreviews_fetched_at) VALUES (4, 'dlc', 500, 'x')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_steam(self.conn)
        evaluate_eligibility(self.conn, self.config)
        row = self._steam_gate(4)
        self.assertNotIn("steam", (row["gates"] or "").split("|"))


class TestWikiPageUniqueness(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_main_game_wins_shared_wikipedia_page_over_edition(self):
        _insert_stg_igdb(
            self.conn, 1, "Code Vein", category=0, date="2019-09-27",
            wikipedia_url="https://en.wikipedia.org/wiki/Code_Vein",
        )
        _insert_stg_igdb(
            self.conn, 2, "Code Vein: Deluxe Edition", category=10, date="2019-09-27",
            wikipedia_url="https://en.wikipedia.org/wiki/Code_Vein", parent_igdb_id=1,
        )
        build_discovery_pool(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        r1 = self.conn.execute("SELECT gate_wikidata_status FROM discovery_pool WHERE igdb_id=1").fetchone()
        r2 = self.conn.execute("SELECT gate_wikidata_status FROM discovery_pool WHERE igdb_id=2").fetchone()
        self.assertEqual(r1["gate_wikidata_status"], "accepted")
        self.assertEqual(r2["gate_wikidata_status"], "shared_page")

    def test_exact_title_match_wins_over_category_priority(self):
        # A remaster whose title is an EXACT match for the shared page beats
        # a main_game whose own title differs from the page's title.
        _insert_stg_igdb(
            self.conn, 10, "Some Game (2010 version)", category=0, date="2010-01-01",
            wikipedia_url="https://en.wikipedia.org/wiki/Some_Game",
        )
        _insert_stg_igdb(
            self.conn, 11, "Some Game", category=9, date="2020-01-01",
            wikipedia_url="https://en.wikipedia.org/wiki/Some_Game",
        )
        build_discovery_pool(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        r10 = self.conn.execute("SELECT gate_wikidata_status FROM discovery_pool WHERE igdb_id=10").fetchone()
        r11 = self.conn.execute("SELECT gate_wikidata_status FROM discovery_pool WHERE igdb_id=11").fetchone()
        self.assertEqual(r11["gate_wikidata_status"], "accepted")
        self.assertEqual(r10["gate_wikidata_status"], "shared_page")

    def test_shared_p1733_steam_appid_one_winner(self):
        _insert_stg_igdb(self.conn, 20, "Base Game", category=0, date="2018-01-01", steam_appid="500")
        _insert_stg_igdb(
            self.conn, 21, "Base Game: GOTY", category=10, date="2018-01-01", steam_appid="500", parent_igdb_id=20
        )
        self.conn.execute(
            "INSERT INTO stg_wikidata (qid, title, steam_appid, enwiki_title) VALUES "
            "('Q1', 'Base Game', '500', 'Base Game')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        r20 = self.conn.execute("SELECT gate_wikidata_status, gate_wikidata_qid FROM discovery_pool WHERE igdb_id=20").fetchone()
        r21 = self.conn.execute("SELECT gate_wikidata_status FROM discovery_pool WHERE igdb_id=21").fetchone()
        self.assertEqual(r20["gate_wikidata_status"], "accepted")
        self.assertEqual(r20["gate_wikidata_qid"], "Q1")
        self.assertEqual(r21["gate_wikidata_status"], "shared_page")

    def test_p1733_step_does_not_reclaim_a_qid_step1_already_won(self):
        # Regression: an original game wins its QID via its own IGDB
        # wikipedia_url (step 1); a remaster with no wikipedia_url of its own
        # must not also win that SAME QID via a shared P1733 steam appid
        # (step 2) just because it isn't in step 1's incumbent's appid group.
        _insert_stg_igdb(
            self.conn, 40, "Old Game", category=0, date="2003-01-01",
            wikipedia_url="https://en.wikipedia.org/wiki/Old_Game",
        )
        _insert_stg_igdb(
            self.conn, 41, "Old Game Remaster", category=9, date="2025-01-01", steam_appid="700",
        )
        self.conn.execute(
            "INSERT INTO stg_wikidata (qid, title, steam_appid, enwiki_title) VALUES "
            "('Q99', 'Old Game', '700', 'Old Game')"
        )
        build_discovery_pool(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        r40 = self.conn.execute("SELECT gate_wikidata_status, gate_wikidata_qid FROM discovery_pool WHERE igdb_id=40").fetchone()
        r41 = self.conn.execute("SELECT gate_wikidata_status, gate_wikidata_qid FROM discovery_pool WHERE igdb_id=41").fetchone()
        self.assertEqual(r40["gate_wikidata_status"], "accepted")
        self.assertEqual(r40["gate_wikidata_qid"], "Q99")
        self.assertEqual(r41["gate_wikidata_status"], "shared_page")
        self.assertIsNone(r41["gate_wikidata_qid"])

    def test_reset_does_not_let_losing_competitor_flip_once_rival_admitted(self):
        # Regression: an admitted incumbent's own claim on a page must still
        # block a losing competitor from winning by default after --reset,
        # even though reset only NULLs non-admitted rows' gate columns.
        _insert_stg_igdb(
            self.conn, 30, "Code Vein", category=0, date="2019-09-27",
            wikipedia_url="https://en.wikipedia.org/wiki/Code_Vein_2",
        )
        _insert_stg_igdb(
            self.conn, 31, "Code Vein: Deluxe Edition", category=10, date="2019-09-27",
            wikipedia_url="https://en.wikipedia.org/wiki/Code_Vein_2", parent_igdb_id=30,
        )
        run_gates(self.conn, self.config)
        self.conn.execute("UPDATE discovery_pool SET admitted_game_uid=999 WHERE igdb_id=30")
        self.conn.commit()

        run_gates(self.conn, self.config, reset=True)
        r31 = self.conn.execute("SELECT gate_wikidata_status FROM discovery_pool WHERE igdb_id=31").fetchone()
        self.assertEqual(r31["gate_wikidata_status"], "shared_page")


class TestResetAndSteamOnly(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()

    def test_reset_gates_scope(self):
        from scripts.discover import reset_gates

        _insert_stg_igdb(self.conn, 1, "Admitted Row", date="2020-01-01")
        _insert_stg_igdb(self.conn, 2, "Non Admitted Row", date="2020-01-01")
        run_gates(self.conn, self.config)
        self.conn.execute(
            "UPDATE discovery_pool SET admitted_game_uid=42, hltb_search_attempted_at='2026-01-01' WHERE igdb_id=1"
        )
        self.conn.commit()

        reset_gates(self.conn)
        r1 = self.conn.execute(
            "SELECT admitted_game_uid, hltb_search_attempted_at, gate_metacritic_status, "
            "gate_wikidata_status, gate_steam_reviews, gates, eligible, exclude_reason "
            "FROM discovery_pool WHERE igdb_id=1"
        ).fetchone()
        r2 = self.conn.execute(
            "SELECT gate_metacritic_status, gate_wikidata_status, gate_steam_reviews, "
            "gates, eligible, exclude_reason FROM discovery_pool WHERE igdb_id=2"
        ).fetchone()
        # Admitted row: identity columns survive untouched.
        self.assertEqual(r1["admitted_game_uid"], 42)
        self.assertEqual(r1["hltb_search_attempted_at"], "2026-01-01")
        # But reset_gates NULLs admitted rows' gate columns too (they're
        # WHERE admitted_game_uid IS NULL-excluded from re-computation, not
        # protected from the reset itself) -- wait, admitted rows ARE
        # excluded from reset_gates' UPDATE entirely (WHERE admitted_game_uid
        # IS NULL), so r1's gate columns must be unchanged from before reset.
        self.assertIsNotNone(r1["eligible"])
        # Non-admitted row: every gate/eligibility column is cleared.
        for col in ("gate_metacritic_status", "gate_wikidata_status", "gate_steam_reviews", "gates", "eligible", "exclude_reason"):
            self.assertIsNone(r2[col], f"{col} should be NULL after reset for a non-admitted row")

    def test_run_gates_reset_reruns_full_pipeline_after_clearing(self):
        _insert_stg_igdb(self.conn, 1, "Admitted Row", date="2020-01-01")
        _insert_stg_igdb(self.conn, 2, "Non Admitted Row", date="2020-01-01")
        run_gates(self.conn, self.config)
        self.conn.execute(
            "UPDATE discovery_pool SET admitted_game_uid=42, hltb_search_attempted_at='2026-01-01' WHERE igdb_id=1"
        )
        self.conn.commit()

        # run_gates(reset=True) clears then immediately re-runs the full
        # pipeline in the same call -- the non-admitted row lands back at
        # its correct eligibility (0/no_gate here), not stuck at NULL.
        run_gates(self.conn, self.config, reset=True)
        r1 = self.conn.execute(
            "SELECT admitted_game_uid, hltb_search_attempted_at FROM discovery_pool WHERE igdb_id=1"
        ).fetchone()
        r2 = self.conn.execute("SELECT eligible, exclude_reason FROM discovery_pool WHERE igdb_id=2").fetchone()
        self.assertEqual(r1["admitted_game_uid"], 42)
        self.assertEqual(r1["hltb_search_attempted_at"], "2026-01-01")
        self.assertEqual(r2["eligible"], 0)
        self.assertEqual(r2["exclude_reason"], "no_gate")

    def test_steam_only_skips_pool_rebuild_and_fuzzy_gates(self):
        _insert_stg_igdb(self.conn, 1, "Steam Only Target", date="2020-01-01", steam_appid="1")
        run_gates(self.conn, self.config)
        # Simulate the catalog sweep landing review data AFTER the first pass.
        self.conn.execute(
            "INSERT INTO stg_steam (appid, type, total_reviews, appreviews_fetched_at) VALUES (1, 'game', 500, 'x')"
        )
        self.conn.commit()
        before = self.conn.execute("SELECT eligible FROM discovery_pool WHERE igdb_id=1").fetchone()
        self.assertEqual(before["eligible"], 0)  # no gate cleared it yet

        stats = run_gates(self.conn, self.config, steam_only=True)
        self.assertNotIn("mc_gate_fuzzy_accepted", stats)  # fuzzy passes skipped
        after = self.conn.execute("SELECT eligible, gates FROM discovery_pool WHERE igdb_id=1").fetchone()
        self.assertEqual(after["eligible"], 1)
        self.assertEqual(after["gates"], "steam")


class TestAdmission(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = _make_config()
        _insert_stg_igdb(
            self.conn, 1, "Admitted Game", date="2018-05-05", steam_appid="42",
            wikipedia_url="https://en.wikipedia.org/wiki/Admitted_Game",
            platforms="PC|PlayStation 4", developer="Dev Co",
            slug="admitted-game", url="https://www.igdb.com/games/admitted-game",
        )
        self.conn.execute("INSERT INTO legacy_links (igdb_id, source, source_id) VALUES (1, 'hltb', '555')")
        self.conn.execute("INSERT INTO legacy_links (igdb_id, source, source_id) VALUES (1, 'metacritic', 'admitted-game')")
        self.conn.execute("INSERT INTO stg_metacritic (slug, title, score_meta) VALUES ('admitted-game', 'Admitted Game', 85)")
        build_discovery_pool(self.conn, self.config)
        gate_metacritic(self.conn, self.config)
        gate_wikidata(self.conn, self.config)
        evaluate_eligibility(self.conn, self.config)

    def test_dry_run_writes_nothing(self):
        stats = admit(self.conn, self.config, dry_run=True)
        self.assertEqual(stats["would_admit"], 1)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM games").fetchone()[0], 0)

    def test_admit_creates_game_row_and_crosswalks(self):
        stats = admit(self.conn, self.config)
        self.assertEqual(stats["admitted"], 1)
        g = self.conn.execute("SELECT * FROM games").fetchone()
        self.assertEqual(g["game_title"], "Admitted Game")
        self.assertEqual(g["origin"], "igdb")
        self.assertEqual(g["igdb_id"], 1)
        self.assertEqual(g["url_igdb"], "https://www.igdb.com/games/admitted-game")
        self.assertEqual(g["platform_count"], 2)

        links = {
            (r["source"], r["source_id"], r["status"])
            for r in self.conn.execute("SELECT source, source_id, status FROM crosswalk WHERE game_uid = ?", (g["game_uid"],))
        }
        self.assertIn(("igdb", "1", "accepted"), links)
        self.assertIn(("steam", "42", "accepted"), links)
        self.assertIn(("metacritic", "admitted-game", "accepted"), links)
        self.assertIn(("hltb", "555", "accepted"), links)

        pool = self.conn.execute("SELECT admitted_game_uid FROM discovery_pool WHERE igdb_id = 1").fetchone()
        self.assertEqual(pool["admitted_game_uid"], g["game_uid"])

    def test_admit_is_idempotent(self):
        admit(self.conn, self.config)
        stats2 = admit(self.conn, self.config)
        self.assertEqual(stats2["admitted"], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM games").fetchone()[0], 1)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM crosswalk WHERE source='igdb'").fetchone()[0], 1
        )


class TestGamesIndexFromRows(unittest.TestCase):
    def test_parity_with_games_table_constructor(self):
        conn = _make_conn()
        conn.execute(
            "INSERT INTO games (game_uid, game_title, first_released, platform_list, developer, origin) "
            "VALUES (7, 'Portal 2', '2011-04-19', 'PC|Xbox 360', 'Valve', 'seed')"
        )
        conn.commit()
        via_table = GamesIndex(conn, EDITION_SUFFIXES)
        via_rows = GamesIndex.from_rows(
            [{
                "game_uid": 7, "game_title": "Portal 2", "first_released": "2011-04-19",
                "platform_list": "PC|Xbox 360", "developer": "Valve",
            }],
            EDITION_SUFFIXES,
        )
        self.assertEqual(set(via_table.by_uid), set(via_rows.by_uid))
        self.assertEqual(dict(via_table.by_norm_key), dict(via_rows.by_norm_key))
        self.assertEqual(dict(via_table.by_edition_key), dict(via_rows.by_edition_key))
        self.assertEqual(dict(via_table.by_prefix), dict(via_rows.by_prefix))
        for key in ("_norm_key", "_edition_key", "_year", "_platforms", "_developer_norm"):
            self.assertEqual(via_table.by_uid[7][key], via_rows.by_uid[7][key])


class TestSteamUnavailableStub(unittest.TestCase):
    def test_stub_prevents_refetch(self):
        from scripts.sources.steam import _insert_unavailable_stub

        conn = _make_conn()
        _insert_unavailable_stub(conn, 999, "appreviews")
        row = conn.execute("SELECT * FROM stg_steam WHERE appid = 999").fetchone()
        self.assertEqual(row["type"], "unavailable")
        self.assertIsNotNone(row["appreviews_fetched_at"])
        self.assertIsNone(row["appdetails_fetched_at"])

        # A later appdetails stub on the same row stamps the other column
        # without erasing the first.
        _insert_unavailable_stub(conn, 999, "appdetails")
        row = conn.execute("SELECT * FROM stg_steam WHERE appid = 999").fetchone()
        self.assertIsNotNone(row["appreviews_fetched_at"])
        self.assertIsNotNone(row["appdetails_fetched_at"])


class TestLegacyLinkExtraction(unittest.TestCase):
    def test_extracts_igdb_to_metacritic_and_hltb_pairs(self):
        conn = _make_conn()
        conn.execute(
            "INSERT INTO games (game_uid, legacy_gnv_id, game_title, origin) VALUES (1, 'GNV_OLD_1', 'Half-Life 2', 'seed')"
        )
        for source, source_id in (("igdb", "233"), ("metacritic", "half-life-2"), ("hltb", "4256"), ("wikidata", "Q193581")):
            conn.execute(
                "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method) "
                "VALUES (1, ?, ?, 'accepted', 1.0, 'seed_url')",
                (source, source_id),
            )
        # A rejected metacritic link on another game must NOT be extracted.
        conn.execute(
            "INSERT INTO games (game_uid, legacy_gnv_id, game_title, origin) VALUES (2, 'GNV_OLD_2', 'Other', 'seed')"
        )
        conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method) VALUES (2, 'igdb', '999', 'accepted', 1.0, 'x')"
        )
        conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method) VALUES (2, 'metacritic', 'other', 'rejected', 0.5, 'x')"
        )
        conn.commit()

        extract_legacy_links(conn)
        links = {
            (r["igdb_id"], r["source"], r["source_id"], r["legacy_gnv_id"])
            for r in conn.execute("SELECT * FROM legacy_links")
        }
        self.assertEqual(
            links,
            {
                (233, "metacritic", "half-life-2", "GNV_OLD_1"),
                (233, "hltb", "4256", "GNV_OLD_1"),
            },
        )


if __name__ == "__main__":
    unittest.main()
