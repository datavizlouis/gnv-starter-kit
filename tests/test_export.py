import sqlite3
import tempfile
import unittest
from pathlib import Path

import openpyxl

from scripts.db import init_db
from scripts.export import (
    build_playtime_frame,
    build_popularity_frame,
    build_steam_sentiment_frame,
    export_workbook,
)


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_game(conn, game_uid, gnv_id=None, build_status="kept"):
    conn.execute(
        "INSERT INTO games (game_uid, game_title, gnv_id, build_status) VALUES (?, ?, ?, ?)",
        (game_uid, f"Game {game_uid}", gnv_id, build_status),
    )


class TestExportFramesExcludeNonKeptGames(unittest.TestCase):
    """Regression: a game's fact_* row can be written while it's still
    'kept', then later get dropped/collapsed by a human_review decision on a
    later `scripts build` -- since merge never deletes the now-orphaned fact row,
    the export frames must filter it back out themselves (mirroring
    build_game_details_frame's own WHERE clause) instead of leaking a row
    with a blank GNV_ID into the workbook."""

    def setUp(self):
        self.conn = _make_conn()

    def test_popularity_frame_excludes_dropped_and_collapsed_games(self):
        _insert_game(self.conn, 1, gnv_id="GNV_ID_00000001", build_status="kept")
        _insert_game(self.conn, 2, gnv_id=None, build_status="dropped")
        _insert_game(self.conn, 3, gnv_id=None, build_status="collapsed")
        for uid in (1, 2, 3):
            self.conn.execute(
                "INSERT INTO fact_popularity (game_uid, score_meta) VALUES (?, 80)", (uid,)
            )
        self.conn.commit()

        df = build_popularity_frame(self.conn)
        self.assertEqual(list(df["GNV_ID"]), ["GNV_ID_00000001"])

    def test_playtime_frame_excludes_dropped_and_collapsed_games(self):
        _insert_game(self.conn, 1, gnv_id="GNV_ID_00000001", build_status="kept")
        _insert_game(self.conn, 2, gnv_id=None, build_status="dropped")
        _insert_game(self.conn, 3, gnv_id=None, build_status="collapsed")
        for uid in (1, 2, 3):
            self.conn.execute(
                "INSERT INTO fact_playtime (game_uid, playtime_main) VALUES (?, 5.0)", (uid,)
            )
        self.conn.commit()

        df = build_playtime_frame(self.conn)
        self.assertEqual(list(df["GNV_ID"]), ["GNV_ID_00000001"])

    def test_steam_sentiment_frame_excludes_dropped_and_collapsed_games(self):
        _insert_game(self.conn, 1, gnv_id="GNV_ID_00000001", build_status="kept")
        _insert_game(self.conn, 2, gnv_id=None, build_status="dropped")
        _insert_game(self.conn, 3, gnv_id=None, build_status="collapsed")
        for uid in (1, 2, 3):
            self.conn.execute(
                "INSERT INTO fact_steam_sentiment (game_uid, steam_sentiment) VALUES (?, 'Positive')", (uid,)
            )
        self.conn.commit()

        df = build_steam_sentiment_frame(self.conn)
        self.assertEqual(list(df["GNV_ID"]), ["GNV_ID_00000001"])

    def test_legacy_seeded_row_with_null_build_status_is_still_included(self):
        # A pre-build legacy row (build_status not yet assigned) must still
        # export via its legacy_gnv_id, same as build_game_details_frame.
        self.conn.execute(
            "INSERT INTO games (game_uid, game_title, legacy_gnv_id, build_status) "
            "VALUES (1, 'Legacy Game', 'GNV_ID_00000099', NULL)"
        )
        self.conn.execute("INSERT INTO fact_popularity (game_uid, score_meta) VALUES (1, 80)")
        self.conn.commit()

        df = build_popularity_frame(self.conn)
        self.assertEqual(list(df["GNV_ID"]), ["GNV_ID_00000099"])


class TestExportWorkbookFormulaInjection(unittest.TestCase):
    """Regression: a game synopsis (or title/developer/publisher) that
    legitimately starts with "=" (e.g. "=GAME SUMMARY=..." section headers)
    makes openpyxl write that cell as a formula, which Excel can't evaluate
    and silently strips on open ("Removed Records: Formula from
    /xl/worksheets/sheet1.xml"), losing the text entirely."""

    def test_leading_equals_synopsis_survives_as_plain_text(self):
        conn = _make_conn()
        synopsis = "=GAME SUMMARY=\nSome real description text."
        conn.execute(
            "INSERT INTO games (game_uid, game_title, gnv_id, build_status, game_synopsis) "
            "VALUES (1, 'Some Game', 'GNV_ID_00000001', 'kept', ?)",
            (synopsis,),
        )
        conn.commit()

        with tempfile.TemporaryDirectory() as td:
            output_path = Path(td) / "GNV Masterlist.xlsx"
            backups_dir = Path(td) / "backups"
            export_workbook(conn, output_path, backups_dir)

            wb = openpyxl.load_workbook(output_path)
            ws = wb["GAME_DETAILS"]
            header = [c.value for c in next(ws.iter_rows(min_row=1, max_row=1))]
            synopsis_col = header.index("GAME_SYNOPSIS") + 1
            cell = ws.cell(row=2, column=synopsis_col)
            self.assertNotEqual(cell.data_type, "f")
            self.assertEqual(cell.value, synopsis)


if __name__ == "__main__":
    unittest.main()
