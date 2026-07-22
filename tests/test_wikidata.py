import json
import sqlite3
import unittest
from unittest.mock import MagicMock, patch

from scripts.config import Config
from scripts.db import init_db
from scripts.sources.wikidata import (
    _parse_binding,
    refresh_stale_no_date_rows,
    upsert_stg_wikidata_discovery,
)


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _make_config():
    return Config(raw={"rate_limits": {"wikidata_sparql": 1000}})


def _sparql_response(bindings):
    resp = MagicMock()
    resp.json.return_value = {"results": {"bindings": bindings}}
    resp.raise_for_status = lambda: None
    return resp


def _binding(qid="Q123", title="Portal 2", pubdate="2011-04-19T00:00:00Z"):
    return {
        "item": {"value": f"http://www.wikidata.org/entity/{qid}"},
        "itemLabel": {"value": title},
        "minpubdate": {"value": pubdate},
    }


class TestWikidataRawJsonCaching(unittest.TestCase):
    def test_parse_binding_carries_raw_json(self):
        b = _binding()
        parsed = _parse_binding(b)
        self.assertEqual(json.loads(parsed["raw_json"]), b)

    def test_upsert_persists_raw_json(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        init_db(conn)

        b = _binding()
        upsert_stg_wikidata_discovery(conn, [_parse_binding(b)])

        row = conn.execute("SELECT raw_json FROM stg_wikidata WHERE qid='Q123'").fetchone()
        self.assertIsNotNone(row["raw_json"])
        self.assertEqual(json.loads(row["raw_json"]), b)


class TestParseBindingTitleFallback(unittest.TestCase):
    def test_label_falling_back_to_qid_prefers_enwiki_title(self):
        b = _binding(qid="Q6023299", title="Q6023299")
        b["wikiurl"] = {"value": "https://en.wikipedia.org/wiki/Indiana_Jones_and_the_Temple_of_Doom_(1985_video_game)"}
        parsed = _parse_binding(b)
        self.assertEqual(parsed["title"], "Indiana Jones and the Temple of Doom (1985 video game)")

    def test_label_falling_back_to_qid_with_no_enwiki_title_keeps_qid(self):
        b = _binding(qid="Q999", title="Q999")
        parsed = _parse_binding(b)
        self.assertEqual(parsed["title"], "Q999")

    def test_real_label_is_untouched(self):
        b = _binding(qid="Q123", title="Portal 2")
        parsed = _parse_binding(b)
        self.assertEqual(parsed["title"], "Portal 2")


class TestRefreshStaleNoDateRows(unittest.TestCase):
    def test_qid_that_gained_a_pubdate_is_updated(self):
        conn = _make_conn()
        conn.execute(
            "INSERT INTO stg_wikidata (qid, title, pub_date, fetched_at) VALUES (?, ?, NULL, ?)",
            ("Q125117412", "Final Fantasy XIV: Dawntrail", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()

        resp = _sparql_response(
            [
                {
                    "item": {"value": "http://www.wikidata.org/entity/Q125117412"},
                    "minpubdate": {"value": "2024-06-28T00:00:00Z"},
                }
            ]
        )
        with patch("scripts.sources.wikidata.request_with_retry", return_value=resp):
            stats = refresh_stale_no_date_rows(conn, _make_config())

        self.assertEqual(stats["wikidata_stale_checked"], 1)
        self.assertEqual(stats["wikidata_stale_updated"], 1)
        row = conn.execute("SELECT pub_date FROM stg_wikidata WHERE qid='Q125117412'").fetchone()
        self.assertEqual(row["pub_date"], "2024-06-28")

    def test_qid_still_without_a_pubdate_is_left_alone(self):
        conn = _make_conn()
        conn.execute(
            "INSERT INTO stg_wikidata (qid, title, pub_date, fetched_at) VALUES (?, ?, NULL, ?)",
            ("Q999", "Unannounced Game", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()

        resp = _sparql_response([])  # still no P577 -> no binding returned
        with patch("scripts.sources.wikidata.request_with_retry", return_value=resp):
            stats = refresh_stale_no_date_rows(conn, _make_config())

        self.assertEqual(stats["wikidata_stale_checked"], 1)
        self.assertEqual(stats["wikidata_stale_updated"], 0)
        row = conn.execute("SELECT pub_date FROM stg_wikidata WHERE qid='Q999'").fetchone()
        self.assertIsNone(row["pub_date"])

    def test_rows_with_an_existing_pubdate_are_not_rechecked(self):
        conn = _make_conn()
        conn.execute(
            "INSERT INTO stg_wikidata (qid, title, pub_date, fetched_at) VALUES (?, ?, ?, ?)",
            ("Q1", "Already Dated", "2020-01-01", "2026-01-01T00:00:00+00:00"),
        )
        conn.commit()

        with patch("scripts.sources.wikidata.request_with_retry") as mock_req:
            stats = refresh_stale_no_date_rows(conn, _make_config())

        mock_req.assert_not_called()
        self.assertEqual(stats["wikidata_stale_checked"], 0)

    def test_batches_qids_across_multiple_sparql_calls(self):
        conn = _make_conn()
        for i in range(3):
            conn.execute(
                "INSERT INTO stg_wikidata (qid, title, pub_date, fetched_at) VALUES (?, ?, NULL, ?)",
                (f"Q{i}", f"Game {i}", "2026-01-01T00:00:00+00:00"),
            )
        conn.commit()

        resp = _sparql_response([])
        with patch("scripts.sources.wikidata.request_with_retry", return_value=resp) as mock_req:
            stats = refresh_stale_no_date_rows(conn, _make_config(), batch_size=1)

        self.assertEqual(mock_req.call_count, 3)
        self.assertEqual(stats["wikidata_stale_checked"], 3)


if __name__ == "__main__":
    unittest.main()
