import sqlite3
import unittest
from unittest.mock import MagicMock, patch

from scripts.config import Config, Secrets
from scripts.db import init_db
from scripts.discover import build_discovery_pool
from scripts.sources.steam import (
    backfill_review_breakdown_concurrent,
    fetch_appdetails,
    fetch_appdetails_for_appids,
    fetch_appreviews,
    fetch_catalog_appreviews,
    fetch_details_for_review_passers,
    fetch_discovery_appreviews,
    fetch_steam_applist,
    refresh_steam,
    upsert_appreviews_only,
)

EDITION_SUFFIXES = ["game of the year edition", "definitive edition"]


def _make_config(**discovery_overrides):
    discovery = {"steam_min_reviews": 500, "min_year": 1950, "igdb_categories": [0, 4, 8, 9, 10]}
    discovery.update(discovery_overrides)
    return Config(
        raw={
            "editions": {"suffixes": EDITION_SUFFIXES},
            "discovery": discovery,
            "rate_limits": {"steam_appreviews": 1000},
        }
    )


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_stg_igdb(conn, igdb_id, name, steam_appid, category=0, date="2020-01-01"):
    conn.execute(
        """
        INSERT INTO stg_igdb (igdb_id, name, category, first_release_date, steam_appid)
        VALUES (?, ?, ?, ?, ?)
        """,
        (igdb_id, name, category, date, steam_appid),
    )
    conn.commit()


class TestFetchDiscoveryAppreviews(unittest.TestCase):
    def test_multiple_unfetched_appids_are_all_selected_not_collapsed(self):
        # Regression test: a naive `GROUP BY appid` is ambiguous between the
        # SELECT alias (CAST(dp.steam_appid AS INTEGER)) and stg_steam's own
        # `appid` column brought in via the LEFT JOIN. Since that joined
        # column is NULL for every appid that has never been fetched, an
        # unqualified GROUP BY collapses all of them into a single NULL
        # group instead of one group per appid.
        conn = _make_conn()
        for i, appid in enumerate([100, 200, 300], start=1):
            _insert_stg_igdb(conn, i, f"Game {i}", steam_appid=str(appid))
        build_discovery_pool(conn, _make_config())

        with patch(
            "scripts.sources.steam.fetch_appreviews",
            return_value={"total_reviews": 42, "review_score_desc": "Positive"},
        ) as mock_fetch:
            stats = fetch_discovery_appreviews(conn, _make_config())

        self.assertEqual(stats["steam_discovery_total_considered"], 3)
        self.assertEqual(stats["steam_discovery_reviews_ok"], 3)
        self.assertEqual(mock_fetch.call_count, 3)
        fetched_appids = {call.args[-1] for call in mock_fetch.call_args_list}
        self.assertEqual(fetched_appids, {100, 200, 300})

    def test_already_fetched_appid_is_not_refetched(self):
        conn = _make_conn()
        _insert_stg_igdb(conn, 1, "Game 1", steam_appid="100")
        _insert_stg_igdb(conn, 2, "Game 2", steam_appid="200")
        build_discovery_pool(conn, _make_config())
        conn.execute(
            "INSERT INTO stg_steam (appid, total_reviews, appreviews_fetched_at) VALUES (100, 10, '2026-01-01')"
        )
        conn.commit()

        with patch(
            "scripts.sources.steam.fetch_appreviews",
            return_value={"total_reviews": 42, "review_score_desc": "Positive"},
        ) as mock_fetch:
            stats = fetch_discovery_appreviews(conn, _make_config())

        self.assertEqual(stats["steam_discovery_total_considered"], 1)
        mock_fetch.assert_called_once()
        self.assertEqual(mock_fetch.call_args.args[-1], 200)

    def test_raw_json_is_cached_without_clobbering_appdetails(self):
        # Regression test: the discovery sweep must cache the raw appreviews
        # payload (so a future parser fix can re-derive fields without
        # re-fetching ~70k appids) into its own column, not overwrite an
        # existing row's appdetails `raw_json`.
        conn = _make_conn()
        conn.execute(
            "INSERT INTO stg_steam (appid, name, raw_json, appdetails_fetched_at) "
            "VALUES (100, 'Some Game', '{\"from\": \"appdetails\"}', '2026-01-01')"
        )
        conn.commit()

        upsert_appreviews_only(
            conn, 100, {"total_reviews": 42, "review_score_desc": "Positive", "raw_json": '{"from": "appreviews"}'}
        )
        conn.commit()

        row = conn.execute("SELECT raw_json, raw_json_reviews FROM stg_steam WHERE appid=100").fetchone()
        self.assertEqual(row["raw_json"], '{"from": "appdetails"}')
        self.assertEqual(row["raw_json_reviews"], '{"from": "appreviews"}')

    def test_gated_appid_is_excluded_from_sweep(self):
        conn = _make_conn()
        _insert_stg_igdb(conn, 1, "Game 1", steam_appid="100")
        build_discovery_pool(conn, _make_config())
        conn.execute(
            "UPDATE discovery_pool SET gate_metacritic_status='accepted' WHERE igdb_id=1"
        )
        conn.commit()

        with patch("scripts.sources.steam.fetch_appreviews") as mock_fetch:
            stats = fetch_discovery_appreviews(conn, _make_config())

        self.assertEqual(stats["steam_discovery_total_considered"], 0)
        mock_fetch.assert_not_called()


def _config_with_key(**rate_overrides):
    rates = {"steam_appdetails": 1000, "steam_appreviews": 1000}
    rates.update(rate_overrides)
    return Config(raw={"rate_limits": rates, "discovery": {"steam_min_reviews": 100}}, secrets=Secrets(steam_api_key="TESTKEY"))


class TestFetchSteamApplist(unittest.TestCase):
    def test_missing_api_key_raises(self):
        conn = _make_conn()
        config = Config(raw={"rate_limits": {"steam_appdetails": 1000}}, secrets=Secrets(steam_api_key=None))
        with self.assertRaises(RuntimeError):
            fetch_steam_applist(conn, config)

    def test_paginates_until_have_more_results_false(self):
        conn = _make_conn()
        config = _config_with_key()

        page1 = MagicMock()
        page1.json.return_value = {
            "response": {
                "apps": [{"appid": 10, "name": "Game Ten"}, {"appid": 20, "name": "Game Twenty"}],
                "have_more_results": True, "last_appid": 20,
            }
        }
        page1.raise_for_status = lambda: None
        page2 = MagicMock()
        page2.json.return_value = {"response": {"apps": [{"appid": 30, "name": "Game Thirty"}], "have_more_results": False}}
        page2.raise_for_status = lambda: None

        with patch("scripts.sources.steam.request_with_retry", side_effect=[page1, page2]):
            stats = fetch_steam_applist(conn, config)

        self.assertEqual(stats["steam_applist_rows"], 3)
        self.assertEqual(stats["steam_applist_pages"], 2)
        rows = conn.execute("SELECT appid, name FROM stg_steam ORDER BY appid").fetchall()
        self.assertEqual([r["appid"] for r in rows], [10, 20, 30])
        for r in rows:
            self.assertIsNotNone(r["name"])

    def test_completed_sweep_short_circuits_without_http_call(self):
        conn = _make_conn()
        config = _config_with_key()
        page = MagicMock()
        page.json.return_value = {"response": {"apps": [], "have_more_results": False}}
        page.raise_for_status = lambda: None

        with patch("scripts.sources.steam.request_with_retry", return_value=page):
            fetch_steam_applist(conn, config)

        with patch("scripts.sources.steam.request_with_retry") as mock_req:
            stats = fetch_steam_applist(conn, config)
        mock_req.assert_not_called()
        self.assertEqual(stats["steam_applist_rows"], 0)

    def test_existing_name_not_clobbered_by_a_later_sweep(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute("INSERT INTO stg_steam (appid, name) VALUES (10, 'Hand-Curated Name')")
        conn.commit()

        page = MagicMock()
        page.json.return_value = {"response": {"apps": [{"appid": 10, "name": "Applist Name"}], "have_more_results": False}}
        page.raise_for_status = lambda: None
        with patch("scripts.sources.steam.request_with_retry", return_value=page):
            fetch_steam_applist(conn, config)

        row = conn.execute("SELECT name FROM stg_steam WHERE appid=10").fetchone()
        self.assertEqual(row["name"], "Hand-Curated Name")


class TestFetchCatalogAppreviews(unittest.TestCase):
    def test_sweeps_all_seen_appids_missing_reviews(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute("INSERT INTO stg_steam (appid, name, seen_in_applist_at) VALUES (1, 'A', '2026-01-01')")
        conn.execute("INSERT INTO stg_steam (appid, name, seen_in_applist_at) VALUES (2, 'B', '2026-01-01')")
        # Never seen in applist -- must be excluded (it's a targeted-fetch appid, not a catalog one).
        conn.execute("INSERT INTO stg_steam (appid, name) VALUES (3, 'C')")
        conn.commit()

        with patch(
            "scripts.sources.steam.fetch_appreviews", return_value={"total_reviews": 50, "review_score_desc": "Mixed"}
        ) as mock_fetch:
            stats = fetch_catalog_appreviews(conn, config)

        self.assertEqual(stats["steam_catalog_total_considered"], 2)
        self.assertEqual(mock_fetch.call_count, 2)

    def test_not_found_stub_prevents_refetch(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute("INSERT INTO stg_steam (appid, seen_in_applist_at) VALUES (1, '2026-01-01')")
        conn.commit()
        with patch("scripts.sources.steam.fetch_appreviews", return_value=None):
            fetch_catalog_appreviews(conn, config)
        row = conn.execute("SELECT appreviews_fetched_at FROM stg_steam WHERE appid=1").fetchone()
        self.assertIsNotNone(row["appreviews_fetched_at"])

        with patch("scripts.sources.steam.fetch_appreviews") as mock_fetch:
            fetch_catalog_appreviews(conn, config)
        mock_fetch.assert_not_called()


class TestFetchDetailsForReviewPassers(unittest.TestCase):
    def test_only_residual_candidates_targeted(self):
        conn = _make_conn()
        config = _config_with_key()
        # Passes threshold, no details yet, NOT a pool appid, NOT an accepted crosswalk -> residual candidate.
        conn.execute("INSERT INTO stg_steam (appid, total_reviews) VALUES (100, 500)")
        # Passes threshold but IS a pool appid -> excluded.
        conn.execute("INSERT INTO discovery_pool (igdb_id, steam_appid) VALUES (1, '200')")
        conn.execute("INSERT INTO stg_steam (appid, total_reviews) VALUES (200, 500)")
        # Passes threshold but already has an accepted steam crosswalk -> excluded.
        conn.execute(
            "INSERT INTO games (game_uid, game_title, origin) VALUES (1, 'X', 'igdb')"
        )
        conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (1, 'steam', '300', 'accepted', 0.9, 'x', '2026-01-01')"
        )
        conn.execute("INSERT INTO stg_steam (appid, total_reviews) VALUES (300, 500)")
        # Below threshold -> excluded.
        conn.execute("INSERT INTO stg_steam (appid, total_reviews) VALUES (400, 10)")
        conn.commit()

        with patch(
            "scripts.sources.steam.fetch_appdetails",
            return_value={
                "appid": 100, "name": "Residual Candidate", "type": "game", "release_date": "2020-01-01",
                "developers": None, "publishers": None, "genres": None, "short_description": None, "raw_json": "{}",
            },
        ) as mock_details:
            stats = fetch_details_for_review_passers(conn, config)

        self.assertEqual(stats["steam_details_for_review_considered"], 1)
        mock_details.assert_called_once()
        self.assertEqual(mock_details.call_args.args[-1], 100)


class TestFetchAppdetailsHeaderImage(unittest.TestCase):
    def test_parses_header_image_from_response(self):
        session = MagicMock()
        session.request.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "100": {
                    "success": True,
                    "data": {
                        "name": "Some Game", "type": "game", "release_date": {"date": "1 Jan, 2020"},
                        "developers": [], "publishers": [], "genres": [], "short_description": "",
                        "header_image": "https://example.com/header.jpg",
                    },
                }
            },
        )
        rate_limiter = MagicMock()
        rate_limiter.acquire = lambda: None
        details = fetch_appdetails(session, rate_limiter, 100)
        self.assertEqual(details["header_image"], "https://example.com/header.jpg")


class TestFetchAppreviewsPositiveNegative(unittest.TestCase):
    def test_parses_total_positive_and_negative_from_response(self):
        session = MagicMock()
        session.request.return_value = MagicMock(
            status_code=200,
            json=lambda: {
                "success": 1,
                "query_summary": {
                    "total_reviews": 61825, "review_score_desc": "Overwhelmingly Positive",
                    "total_positive": 60164, "total_negative": 1661,
                },
            },
        )
        rate_limiter = MagicMock()
        rate_limiter.acquire = lambda: None
        reviews = fetch_appreviews(session, rate_limiter, 100)
        self.assertEqual(reviews["total_positive"], 60164)
        self.assertEqual(reviews["total_negative"], 1661)

    def test_upsert_appreviews_only_writes_positive_and_negative(self):
        conn = _make_conn()
        upsert_appreviews_only(conn, 100, {
            "total_reviews": 10, "review_score_desc": "Positive",
            "total_positive": 8, "total_negative": 2, "raw_json": "{}",
        })
        row = conn.execute("SELECT total_positive, total_negative FROM stg_steam WHERE appid=100").fetchone()
        self.assertEqual(row["total_positive"], 8)
        self.assertEqual(row["total_negative"], 2)

    def test_refresh_steam_combined_fetch_writes_positive_and_negative(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute(
            "INSERT INTO games (game_uid, game_title, origin) VALUES (1, 'X', 'igdb')"
        )
        conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (1, 'steam', '100', 'accepted', 0.9, 'x', '2026-01-01')"
        )
        conn.commit()

        with patch(
            "scripts.sources.steam.fetch_appdetails",
            return_value={
                "appid": 100, "name": "X", "type": "game", "release_date": "2020-01-01",
                "developers": None, "publishers": None, "genres": None, "short_description": None, "raw_json": "{}",
            },
        ), patch(
            "scripts.sources.steam.fetch_appreviews",
            return_value={
                "total_reviews": 10, "review_score_desc": "Positive",
                "total_positive": 8, "total_negative": 2, "raw_json": "{}",
            },
        ):
            refresh_steam(conn, config)

        row = conn.execute("SELECT total_positive, total_negative FROM stg_steam WHERE appid=100").fetchone()
        self.assertEqual(row["total_positive"], 8)
        self.assertEqual(row["total_negative"], 2)


class TestFetchAppdetailsForAppids(unittest.TestCase):
    def test_fetches_and_upserts_each_appid(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute("INSERT INTO stg_steam (appid, total_reviews, review_score_desc) VALUES (100, 500, 'Very Positive')")
        conn.commit()

        with patch(
            "scripts.sources.steam.fetch_appdetails",
            return_value={
                "appid": 100, "name": "X", "type": "game", "release_date": "2020-01-01",
                "developers": None, "publishers": None, "genres": None, "short_description": None,
                "header_image": "https://example.com/header.jpg", "raw_json": "{}",
            },
        ):
            stats = fetch_appdetails_for_appids(conn, config, [100])

        self.assertEqual(stats["steam_targeted_appdetails_ok"], 1)
        row = conn.execute("SELECT header_image, total_reviews, review_score_desc FROM stg_steam WHERE appid=100").fetchone()
        self.assertEqual(row["header_image"], "https://example.com/header.jpg")
        # existing review-sweep data must survive (COALESCE guards in upsert_stg_steam)
        self.assertEqual(row["total_reviews"], 500)
        self.assertEqual(row["review_score_desc"], "Very Positive")

    def test_not_found_appid_gets_stubbed_not_retried(self):
        conn = _make_conn()
        config = _config_with_key()

        with patch("scripts.sources.steam.fetch_appdetails", return_value=None):
            stats = fetch_appdetails_for_appids(conn, config, [999])

        self.assertEqual(stats["steam_targeted_appdetails_not_found"], 1)
        row = conn.execute("SELECT appdetails_fetched_at FROM stg_steam WHERE appid=999").fetchone()
        self.assertIsNotNone(row["appdetails_fetched_at"])


class TestRefreshSteamWidenedTarget(unittest.TestCase):
    def test_fetches_only_the_missing_half(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute("INSERT INTO games (game_uid, game_title, origin) VALUES (1, 'Code Vein II', 'igdb')")
        conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (1, 'steam', '555', 'accepted', 0.99, 'igdb_external', '2026-01-01')"
        )
        conn.execute("INSERT INTO stg_steam (appid, name, type, appdetails_fetched_at) VALUES (555, 'Code Vein II', 'game', '2026-01-01')")
        conn.commit()

        with patch("scripts.sources.steam.fetch_appdetails") as mock_details, patch(
            "scripts.sources.steam.fetch_appreviews", return_value={"total_reviews": 777, "review_score_desc": "Positive"}
        ) as mock_reviews:
            stats = refresh_steam(conn, config)

        self.assertEqual(stats["steam_refreshed"], 1)
        mock_details.assert_not_called()
        mock_reviews.assert_called_once()
        row = conn.execute("SELECT total_reviews, name FROM stg_steam WHERE appid=555").fetchone()
        self.assertEqual(row["total_reviews"], 777)
        self.assertEqual(row["name"], "Code Vein II")

    def test_row_with_both_halves_already_present_is_not_targeted(self):
        conn = _make_conn()
        config = _config_with_key()
        conn.execute("INSERT INTO games (game_uid, game_title, origin) VALUES (1, 'Complete Game', 'igdb')")
        conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (1, 'steam', '600', 'accepted', 0.99, 'igdb_external', '2026-01-01')"
        )
        conn.execute(
            "INSERT INTO stg_steam (appid, name, type, total_reviews, appdetails_fetched_at, appreviews_fetched_at) "
            "VALUES (600, 'Complete Game', 'game', 100, '2026-01-01', '2026-01-01')"
        )
        conn.commit()

        with patch("scripts.sources.steam.fetch_appdetails") as mock_details:
            stats = refresh_steam(conn, config)
        self.assertEqual(stats["steam_total_considered"], 0)
        mock_details.assert_not_called()


def _insert_kept_steam_game(conn, game_uid, appid, total_reviews=100, total_positive=None,
                             review_score_desc="Very Positive", build_status="kept"):
    conn.execute(
        "INSERT INTO games (game_uid, game_title, origin, build_status) VALUES (?, ?, 'igdb', ?)",
        (game_uid, f"Game {game_uid}", build_status),
    )
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'steam', ?, 'accepted', 0.9, 'x', '2026-01-01')",
        (game_uid, str(appid)),
    )
    conn.execute(
        "INSERT INTO stg_steam (appid, total_reviews, total_positive, review_score_desc, appreviews_fetched_at) "
        "VALUES (?, ?, ?, ?, '2026-01-01')",
        (appid, total_reviews, total_positive, review_score_desc),
    )
    conn.commit()


class TestBackfillReviewBreakdownConcurrent(unittest.TestCase):
    def test_targets_only_kept_games_missing_the_breakdown(self):
        conn = _make_conn()
        config = _config_with_key()
        _insert_kept_steam_game(conn, 1, 100, total_positive=None)  # stale, needs backfill
        _insert_kept_steam_game(conn, 2, 200, total_positive=90)  # already complete
        _insert_kept_steam_game(conn, 3, 300, total_positive=None, build_status="dropped")  # not kept

        with patch(
            "scripts.sources.steam.fetch_appreviews",
            return_value={"total_reviews": 100, "review_score_desc": "Very Positive",
                           "total_positive": 95, "total_negative": 5},
        ) as mock_fetch:
            stats = backfill_review_breakdown_concurrent(conn, config, n_workers=2)

        self.assertEqual(stats["steam_review_backfill_total_considered"], 1)
        self.assertEqual(stats["steam_review_backfill_ok"], 1)
        mock_fetch.assert_called_once()
        row = conn.execute("SELECT total_positive, total_negative FROM stg_steam WHERE appid=100").fetchone()
        self.assertEqual(row["total_positive"], 95)
        self.assertEqual(row["total_negative"], 5)

    def test_not_found_appid_is_stubbed_and_counted(self):
        conn = _make_conn()
        config = _config_with_key()
        _insert_kept_steam_game(conn, 1, 100, total_positive=None)

        with patch("scripts.sources.steam.fetch_appreviews", return_value=None):
            stats = backfill_review_breakdown_concurrent(conn, config, n_workers=2)

        self.assertEqual(stats["steam_review_backfill_not_found"], 1)
        row = conn.execute("SELECT appreviews_fetched_at FROM stg_steam WHERE appid=100").fetchone()
        self.assertIsNotNone(row["appreviews_fetched_at"])

    def test_worker_error_is_counted_and_does_not_block_others(self):
        conn = _make_conn()
        config = _config_with_key()
        _insert_kept_steam_game(conn, 1, 100, total_positive=None)
        _insert_kept_steam_game(conn, 2, 200, total_positive=None)

        def fake_fetch(session, limiter, appid):
            if appid == 100:
                raise RuntimeError("boom")
            return {"total_reviews": 10, "review_score_desc": "Mixed", "total_positive": 6, "total_negative": 4}

        with patch("scripts.sources.steam.fetch_appreviews", side_effect=fake_fetch):
            stats = backfill_review_breakdown_concurrent(conn, config, n_workers=2)

        self.assertEqual(stats["steam_review_backfill_errors"], 1)
        self.assertEqual(stats["steam_review_backfill_ok"], 1)
        self.assertEqual(stats["steam_review_backfill_total_considered"], 2)

    def test_no_targets_when_nothing_is_stale(self):
        conn = _make_conn()
        config = _config_with_key()
        _insert_kept_steam_game(conn, 1, 100, total_positive=90)

        with patch("scripts.sources.steam.fetch_appreviews") as mock_fetch:
            stats = backfill_review_breakdown_concurrent(conn, config, n_workers=2)

        self.assertEqual(stats["steam_review_backfill_total_considered"], 0)
        mock_fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
