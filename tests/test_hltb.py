import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from scripts.config import Config
from scripts.db import init_db
from scripts.sources import hltb

DUMP_FIELDS = [
    "game_game_id", "game_game_name", "game_release_world", "game_profile_platform",
    "game_comp_main", "game_comp_main_count", "game_comp_plus", "game_comp_plus_count",
    "game_comp_100", "game_comp_100_count", "game_comp_all", "game_comp_all_count",
    "game_invested_co", "game_invested_co_count", "game_invested_mp", "game_invested_mp_count",
    "game_profile_steam", "game_added_stats",
]


def _dump_row(game_id, name, released="2020-01-01", platforms="PC, Xbox", main=3600, plus=7200,
              comp100=10800, comp_all=5400, steam=0, added="2025-02-01 00:00:00",
              main_count=0, plus_count=0, comp100_count=0, comp_all_count=0,
              invested_co=0, invested_co_count=0, invested_mp=0, invested_mp_count=0):
    return {
        "game_game_id": str(game_id),
        "game_game_name": name,
        "game_release_world": released,
        "game_profile_platform": platforms,
        "game_comp_main": str(main),
        "game_comp_main_count": str(main_count),
        "game_comp_plus": str(plus),
        "game_comp_plus_count": str(plus_count),
        "game_comp_100": str(comp100),
        "game_comp_100_count": str(comp100_count),
        "game_comp_all": str(comp_all),
        "game_comp_all_count": str(comp_all_count),
        "game_invested_co": str(invested_co),
        "game_invested_co_count": str(invested_co_count),
        "game_invested_mp": str(invested_mp),
        "game_invested_mp_count": str(invested_mp_count),
        "game_profile_steam": str(steam),
        "game_added_stats": added,
    }


def _write_dump_csv(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=DUMP_FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_game(conn, title, released, game_uid=None):
    cur = conn.execute(
        """
        INSERT INTO games (game_uid, game_title, first_released, origin, created_at, updated_at)
        VALUES (?, ?, ?, 'seed', '2026-01-01', '2026-01-01')
        """,
        (game_uid, title, released),
    )
    conn.commit()
    return cur.lastrowid


def _insert_steam_crosswalk(conn, game_uid, appid):
    conn.execute(
        """
        INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at)
        VALUES (?, 'steam', ?, 'accepted', 0.99, 'test', '2026-01-01')
        """,
        (game_uid, str(appid)),
    )
    conn.commit()


class TestHltbSessionCache(unittest.TestCase):
    def setUp(self):
        hltb.uninstall_hltb_session_cache()
        hltb._hltb_session_cache.update(
            search_url=None, auth_struct=None, user_agent=None, fetched_at=0.0, uses=0
        )

    def tearDown(self):
        hltb.uninstall_hltb_session_cache()

    def _mock_response(self, status_code=200, text="ok"):
        resp = MagicMock()
        resp.status_code = status_code
        resp.text = text
        return resp

    @patch.object(hltb._hltb_http_session, "post")
    @patch("scripts.sources.hltb.HTMLRequests.send_website_get_auth_token")
    @patch("scripts.sources.hltb.HTMLRequests.send_website_request_getcode")
    def test_reuses_cached_session_across_calls(self, mock_getcode, mock_auth, mock_post):
        search_info = MagicMock(search_url="api/s")
        mock_getcode.return_value = search_info
        mock_auth.return_value = MagicMock(auth_token="tok", auth_key="k", auth_value="v")
        mock_post.return_value = self._mock_response()

        hltb.install_hltb_session_cache()
        for title in ("Half-Life 2", "Portal", "Celeste"):
            result = hltb.HTMLRequests.send_web_request(title)
            self.assertEqual(result, "ok")

        # one scrape + one auth-token fetch total, not one per search
        self.assertEqual(mock_getcode.call_count, 1)
        self.assertEqual(mock_auth.call_count, 1)
        self.assertEqual(mock_post.call_count, 3)

    @patch.object(hltb._hltb_http_session, "post")
    @patch("scripts.sources.hltb.HTMLRequests.send_website_get_auth_token")
    @patch("scripts.sources.hltb.HTMLRequests.send_website_request_getcode")
    def test_refreshes_session_after_max_uses(self, mock_getcode, mock_auth, mock_post):
        search_info = MagicMock(search_url="api/s")
        mock_getcode.return_value = search_info
        mock_auth.return_value = MagicMock(auth_token="tok", auth_key="k", auth_value="v")
        mock_post.return_value = self._mock_response()

        hltb.install_hltb_session_cache()
        hltb._HLTB_SESSION_CACHE_MAX_USES = 2
        try:
            for _ in range(3):
                hltb.HTMLRequests.send_web_request("Some Game")
            # 3rd call exceeds the max-uses budget of 2, forcing one re-scrape
            self.assertEqual(mock_getcode.call_count, 2)
        finally:
            hltb._HLTB_SESSION_CACHE_MAX_USES = 200

    @patch.object(hltb._hltb_http_session, "post")
    @patch("scripts.sources.hltb.HTMLRequests.send_website_get_auth_token")
    @patch("scripts.sources.hltb.HTMLRequests.send_website_request_getcode")
    def test_refreshes_and_retries_on_non_200(self, mock_getcode, mock_auth, mock_post):
        search_info = MagicMock(search_url="api/s")
        mock_getcode.return_value = search_info
        mock_auth.return_value = MagicMock(auth_token="tok", auth_key="k", auth_value="v")
        mock_post.side_effect = [self._mock_response(status_code=401), self._mock_response(status_code=200)]

        hltb.install_hltb_session_cache()
        result = hltb.HTMLRequests.send_web_request("Some Game")

        self.assertEqual(result, "ok")
        # stale session forced a second scrape+auth fetch before the retry
        self.assertEqual(mock_getcode.call_count, 2)
        self.assertEqual(mock_post.call_count, 2)


class TestParseDumpRow(unittest.TestCase):
    def test_converts_seconds_to_hours_and_zero_to_none(self):
        row = _dump_row(1, "Some Game", main=3600, plus=0, comp100=10800, comp_all=0)
        parsed = hltb._parse_dump_row(row)
        self.assertEqual(parsed["main_avg"], 1.0)
        self.assertIsNone(parsed["extra_avg"])
        self.assertEqual(parsed["comp_avg"], 3.0)
        self.assertIsNone(parsed["allstyles_avg"])

    def test_parses_release_year_and_treats_zero_date_as_none(self):
        row = _dump_row(1, "Some Game", released="1997-07-04")
        self.assertEqual(hltb._parse_dump_row(row)["release_year"], 1997)
        row2 = _dump_row(2, "Unreleased Game", released="0000-00-00")
        self.assertIsNone(hltb._parse_dump_row(row2)["release_year"])

    def test_steam_appid_zero_becomes_none(self):
        row = _dump_row(1, "Some Game", steam=0)
        self.assertIsNone(hltb._parse_dump_row(row)["steam_appid"])
        row2 = _dump_row(2, "Some Game", steam=211740)
        self.assertEqual(hltb._parse_dump_row(row2)["steam_appid"], 211740)

    def test_platforms_pipe_joined(self):
        row = _dump_row(1, "Some Game", platforms="PC, Xbox Series X/S")
        self.assertEqual(hltb._parse_dump_row(row)["platforms"], "PC|Xbox Series X/S")

    def test_extracts_submission_counts_and_coop_mp_time(self):
        row = _dump_row(
            1, "Some Game", main=36000, main_count=42, plus_count=30, comp100_count=10, comp_all_count=5,
            invested_co=7200, invested_co_count=3, invested_mp=18000, invested_mp_count=8,
        )
        parsed = hltb._parse_dump_row(row)
        self.assertEqual(parsed["main_count"], 42)
        self.assertEqual(parsed["extra_count"], 30)
        self.assertEqual(parsed["comp_count"], 10)
        self.assertEqual(parsed["allstyles_count"], 5)
        self.assertEqual(parsed["coop_avg"], 2.0)
        self.assertEqual(parsed["coop_count"], 3)
        self.assertEqual(parsed["mp_avg"], 5.0)
        self.assertEqual(parsed["mp_count"], 8)

    def test_zero_counts_and_zero_coop_mp_time_become_none(self):
        row = _dump_row(1, "Some Game")  # all counts/coop/mp default to 0
        parsed = hltb._parse_dump_row(row)
        self.assertIsNone(parsed["main_count"])
        self.assertIsNone(parsed["coop_avg"])
        self.assertIsNone(parsed["coop_count"])
        self.assertIsNone(parsed["mp_avg"])
        self.assertIsNone(parsed["mp_count"])


class TestLoadKaggleHltbDump(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def _csv_path(self, rows):
        path = f"{self.tmpdir.name}/dump.csv"
        _write_dump_csv(path, rows)
        return path

    def test_loads_rows_into_stg_hltb(self):
        path = self._csv_path([_dump_row(1, "Half-Life 2", steam=220), _dump_row(2, "Portal")])
        stats = hltb.load_kaggle_hltb_dump(self.conn, path)
        self.assertEqual(stats["hltb_dump_loaded"], 2)
        row = self.conn.execute("SELECT * FROM stg_hltb WHERE hltb_id=1").fetchone()
        self.assertEqual(row["title"], "Half-Life 2")
        self.assertEqual(row["steam_appid"], 220)

    def test_does_not_overwrite_a_fresher_live_fetch(self):
        hltb.upsert_stg_hltb(self.conn, {
            "hltb_id": 1, "title": "Live Fetched Title", "release_year": 2020, "platforms": "PC",
            "main_avg": 5.0, "extra_avg": None, "comp_avg": None, "allstyles_avg": None,
            "steam_appid": None, "url": "https://howlongtobeat.com/game/1",
            "raw_json": "{}", "fetched_at": "2026-06-01T00:00:00",
        })
        self.conn.commit()
        path = self._csv_path([_dump_row(1, "Stale Dump Title", added="2025-02-01 00:00:00")])
        stats = hltb.load_kaggle_hltb_dump(self.conn, path)
        self.assertEqual(stats["hltb_dump_skipped_stale"], 1)
        row = self.conn.execute("SELECT title FROM stg_hltb WHERE hltb_id=1").fetchone()
        self.assertEqual(row["title"], "Live Fetched Title")


class TestMatchHltbFromDump(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = Config()

    def _load_dump(self, rows):
        with tempfile.TemporaryDirectory() as d:
            path = f"{d}/dump.csv"
            _write_dump_csv(path, rows)
            hltb.load_kaggle_hltb_dump(self.conn, path)

    def test_accepts_via_exact_steam_appid_join(self):
        uid = _insert_game(self.conn, "Some Odd Title Spelling", "2020-01-01")
        _insert_steam_crosswalk(self.conn, uid, 211740)
        self._load_dump([_dump_row(1, "Completely Different HLTB Title", steam=211740)])

        stats = hltb.match_hltb_from_dump(self.conn, self.config)
        self.assertEqual(stats["hltb_dump_match_accepted_via_steam_appid"], 1)
        row = self.conn.execute(
            "SELECT * FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "accepted")
        self.assertEqual(row["source_id"], "1")

    def test_ambiguous_steam_appid_falls_back_to_title_match(self):
        uid = _insert_game(self.conn, "Portal", "2020-01-01")
        _insert_steam_crosswalk(self.conn, uid, 999)
        self._load_dump([
            _dump_row(1, "Portal", released="2020-01-01", steam=999),
            _dump_row(2, "Some Unrelated Game", released="2020-01-01", steam=999),
        ])

        stats = hltb.match_hltb_from_dump(self.conn, self.config)
        self.assertEqual(stats["hltb_dump_match_accepted_via_steam_appid"], 0)
        self.assertEqual(stats["hltb_dump_match_accepted_via_title"], 1)
        row = self.conn.execute(
            "SELECT source_id FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertEqual(row["source_id"], "1")

    def test_accepts_via_title_and_year_match(self):
        uid = _insert_game(self.conn, "Celeste", "2018-01-25")
        self._load_dump([_dump_row(1, "Celeste", released="2018-01-25")])

        stats = hltb.match_hltb_from_dump(self.conn, self.config)
        self.assertEqual(stats["hltb_dump_match_accepted_via_title"], 1)
        row = self.conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "accepted")

    def test_review_band_similarity_goes_pending(self):
        uid = _insert_game(self.conn, "Celeste Classic Redux", "2018-01-25")
        self._load_dump([_dump_row(1, "Celeste Classic", released="2018-01-25")])

        stats = hltb.match_hltb_from_dump(self.conn, self.config)
        self.assertEqual(stats["hltb_dump_match_pending"], 1)
        row = self.conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "pending")

    def test_no_match_leaves_game_unresolved_and_unstamped(self):
        uid = _insert_game(self.conn, "Totally Obscure Unmatched Game", "2020-01-01")
        self._load_dump([_dump_row(1, "Nothing Alike", released="1990-01-01")])

        stats = hltb.match_hltb_from_dump(self.conn, self.config)
        self.assertEqual(stats["hltb_dump_match_left_for_live_search"], 1)
        row = self.conn.execute(
            "SELECT * FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertIsNone(row)
        game_row = self.conn.execute(
            "SELECT hltb_search_attempted_at FROM games WHERE game_uid=?", (uid,)
        ).fetchone()
        self.assertIsNone(game_row["hltb_search_attempted_at"])

    def test_skips_games_already_linked(self):
        uid = _insert_game(self.conn, "Already Linked Game", "2020-01-01")
        self.conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (?, 'hltb', '999', 'accepted', 1.0, 'legacy', '2026-01-01')",
            (uid,),
        )
        self.conn.commit()
        self._load_dump([_dump_row(1, "Already Linked Game", released="2020-01-01")])

        stats = hltb.match_hltb_from_dump(self.conn, self.config)
        self.assertEqual(stats["hltb_dump_match_targets"], 0)


def _insert_pending_hltb_crosswalk(conn, game_uid, source_id, confidence, method="hltb_search"):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'hltb', ?, 'pending', ?, ?, '2026-01-01')",
        (game_uid, str(source_id), confidence, method),
    )
    conn.commit()


class TestPromoteYearMismatchPendingHltb(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = Config()

    def test_high_confidence_pending_row_is_promoted(self):
        uid = _insert_game(self.conn, "Radiant", "2020-01-01")
        _insert_pending_hltb_crosswalk(self.conn, uid, 1, confidence=1.0, method="hltb_dump_title")

        stats = hltb.promote_year_mismatch_pending_hltb(self.conn, self.config)
        self.assertEqual(stats["hltb_pending_year_mismatch_promoted"], 1)
        row = self.conn.execute(
            "SELECT status, method FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "accepted")
        self.assertEqual(row["method"], "hltb_dump_title_year_override")

    def test_low_confidence_pending_row_is_left_alone(self):
        uid = _insert_game(self.conn, "Gem Master", "2020-01-01")
        _insert_pending_hltb_crosswalk(self.conn, uid, 1, confidence=0.80)

        stats = hltb.promote_year_mismatch_pending_hltb(self.conn, self.config)
        self.assertEqual(stats["hltb_pending_year_mismatch_promoted"], 0)
        row = self.conn.execute(
            "SELECT status FROM crosswalk WHERE game_uid=? AND source='hltb'", (uid,)
        ).fetchone()
        self.assertEqual(row["status"], "pending")

    def test_already_accepted_rows_are_untouched(self):
        uid = _insert_game(self.conn, "Already Accepted", "2020-01-01")
        self.conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (?, 'hltb', '5', 'accepted', 1.0, 'hltb_search', '2026-01-01')",
            (uid,),
        )
        self.conn.commit()

        stats = hltb.promote_year_mismatch_pending_hltb(self.conn, self.config)
        self.assertEqual(stats["hltb_pending_year_mismatch_promoted"], 0)

    def test_custom_search_min_from_config(self):
        uid = _insert_game(self.conn, "Threshold Game", "2020-01-01")
        _insert_pending_hltb_crosswalk(self.conn, uid, 1, confidence=0.90)

        config = Config(raw={"discovery": {"hltb_search_min": 0.85}})
        stats = hltb.promote_year_mismatch_pending_hltb(self.conn, config)
        self.assertEqual(stats["hltb_pending_year_mismatch_promoted"], 1)


def _fake_entry(game_id, name, year):
    e = MagicMock()
    e.game_id = game_id
    e.game_name = name
    e.release_world = year
    e.profile_platforms = None
    e.main_story = None
    e.main_extra = None
    e.completionist = None
    e.all_styles = None
    e.coop_time = None
    e.mp_time = None
    e.game_web_link = f"https://howlongtobeat.com/game/{game_id}"
    e.json_content = {"profile_steam": 0}
    return e


class TestDiscoverHltbConcurrent(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()
        self.config = Config()

    def test_processes_all_targets_and_stamps_attempted(self):
        uid1 = _insert_game(self.conn, "Celeste", "2018-01-25")
        uid2 = _insert_game(self.conn, "Portal", "2007-10-09")
        uid3 = _insert_game(self.conn, "Totally Obscure Game", "2020-01-01")

        def fake_search(title):
            if title == "Celeste":
                return [_fake_entry(1, "Celeste", 2018)]
            if title == "Portal":
                return [_fake_entry(2, "Portal", 2007)]
            return []

        with patch.object(hltb._hltb_client, "search", side_effect=fake_search):
            stats = hltb.discover_hltb_concurrent(self.conn, self.config, n_workers=3)

        self.assertEqual(stats["hltb_search_total_considered"], 3)
        self.assertEqual(stats["hltb_search_accepted"], 2)
        self.assertEqual(stats["hltb_search_missed"], 1)
        for uid in (uid1, uid2, uid3):
            row = self.conn.execute(
                "SELECT hltb_search_attempted_at FROM games WHERE game_uid=?", (uid,)
            ).fetchone()
            self.assertIsNotNone(row["hltb_search_attempted_at"])

    def test_worker_error_is_counted_and_does_not_block_other_targets(self):
        uid1 = _insert_game(self.conn, "Errors Out", "2020-01-01")
        uid2 = _insert_game(self.conn, "Celeste", "2018-01-25")

        def fake_search(title):
            if title == "Errors Out":
                raise RuntimeError("boom")
            return [_fake_entry(1, "Celeste", 2018)]

        with patch.object(hltb._hltb_client, "search", side_effect=fake_search):
            stats = hltb.discover_hltb_concurrent(self.conn, self.config, n_workers=2)

        self.assertEqual(stats["hltb_search_errors"], 1)
        self.assertEqual(stats["hltb_search_accepted"], 1)
        for uid in (uid1, uid2):
            row = self.conn.execute(
                "SELECT hltb_search_attempted_at FROM games WHERE game_uid=?", (uid,)
            ).fetchone()
            self.assertIsNotNone(row["hltb_search_attempted_at"])

    def test_matches_single_threaded_discover_hltb_scoring(self):
        """Same target + same canned results, both entry points -- should
        reach the identical accept/pending/miss outcome since they share
        `_apply_hltb_search_result`."""
        _insert_game(self.conn, "Celeste Classic Redux", "2018-01-25")

        def fake_search(_title):
            return [_fake_entry(1, "Celeste Classic", 2018)]

        with patch.object(hltb._hltb_client, "search", side_effect=fake_search):
            stats = hltb.discover_hltb_concurrent(self.conn, self.config, n_workers=2)
        self.assertEqual(stats["hltb_search_pending"], 1)


class TestHltbPendingReviewRoundTrip(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()

    def _write_decision(self, path, hltb_id, decision):
        with open(path, newline="", encoding="utf-8") as f:
            rows = list(csv.DictReader(f))
        for row in rows:
            if row["hltb_id"] == hltb_id:
                row["decision"] = decision
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)

    def _insert_pending(self, title, hltb_id, hltb_title, confidence=0.85):
        uid = _insert_game(self.conn, title, "2020-01-01")
        self.conn.execute(
            "INSERT INTO stg_hltb (hltb_id, title, release_year, url) VALUES (?, ?, 2020, ?)",
            (hltb_id, hltb_title, f"https://howlongtobeat.com/game/{hltb_id}"),
        )
        _insert_pending_hltb_crosswalk(self.conn, uid, hltb_id, confidence)
        return uid

    def test_export_writes_one_row_per_pending_entry(self):
        self._insert_pending("Celeste Classic Redux", 1, "Celeste Classic", confidence=0.85)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hltb_pending_review.csv"
            n = hltb.export_hltb_pending_review(self.conn, path)
            self.assertEqual(n, 1)
            with open(path, newline="", encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["hltb_title"], "Celeste Classic")
            self.assertEqual(rows[0]["confidence"], "0.85")
            self.assertEqual(rows[0]["decision"], "")

    def test_export_excludes_accepted_and_rejected_rows(self):
        self._insert_pending("Still Pending Game", 1, "Still Pending Game")
        uid2 = _insert_game(self.conn, "Already Accepted Game", "2020-01-01")
        self.conn.execute(
            "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
            "VALUES (?, 'hltb', '2', 'accepted', 1.0, 'hltb_search', '2026-01-01')",
            (uid2,),
        )
        self.conn.commit()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hltb_pending_review.csv"
            n = hltb.export_hltb_pending_review(self.conn, path)
            self.assertEqual(n, 1)

    def test_accept_decision_promotes_to_accepted(self):
        self._insert_pending("Some Game", 1, "Some Game")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hltb_pending_review.csv"
            hltb.export_hltb_pending_review(self.conn, path)
            self._write_decision(path, "1", "accept")
            stats = hltb.apply_hltb_pending_reviews(self.conn, path)
            self.assertEqual(stats["hltb_review_accepted"], 1)
        row = self.conn.execute("SELECT status FROM crosswalk WHERE source='hltb' AND source_id='1'").fetchone()
        self.assertEqual(row["status"], "accepted")

    def test_reject_decision_permanently_rejects(self):
        self._insert_pending("Some Other Game", 1, "Some Other Game")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hltb_pending_review.csv"
            hltb.export_hltb_pending_review(self.conn, path)
            self._write_decision(path, "1", "reject")
            stats = hltb.apply_hltb_pending_reviews(self.conn, path)
            self.assertEqual(stats["hltb_review_rejected"], 1)
        row = self.conn.execute("SELECT status FROM crosswalk WHERE source='hltb' AND source_id='1'").fetchone()
        self.assertEqual(row["status"], "rejected")

    def test_blank_decision_is_skipped(self):
        self._insert_pending("Undecided Game", 1, "Undecided Game")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "hltb_pending_review.csv"
            hltb.export_hltb_pending_review(self.conn, path)
            stats = hltb.apply_hltb_pending_reviews(self.conn, path)
            self.assertEqual(stats["hltb_review_skipped_blank"], 1)
        row = self.conn.execute("SELECT status FROM crosswalk WHERE source='hltb' AND source_id='1'").fetchone()
        self.assertEqual(row["status"], "pending")


if __name__ == "__main__":
    unittest.main()
