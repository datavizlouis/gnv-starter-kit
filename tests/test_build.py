import sqlite3
import unittest

from scripts.build import (
    Classification,
    apply_build,
    assign_gnv_ids,
    classify_games,
    compute_consensus,
)
from scripts.config import Config
from scripts.db import init_db

EDITION_SUFFIXES = ["game of the year edition", "goty edition", "goty", "definitive edition"]


def _config():
    return Config(raw={"editions": {"suffixes": EDITION_SUFFIXES}})


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_game(conn, title, released, platform_list=None, developer=None, publisher=None,
                  genre=None, synopsis=None, esrb=None, legacy_id=None,
                  url_metacritic=None, url_hltb=None, url_wikipedia=None, url_steamid=None,
                  origin="seed"):
    cur = conn.execute(
        """
        INSERT INTO games (
            legacy_gnv_id, game_title, first_released, platform_list, developer, publisher,
            genre, game_synopsis, esrb_rating, url_metacritic, url_hltb, url_wikipedia, url_steamid,
            origin, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-01-01', '2026-01-01')
        """,
        (legacy_id, title, released, platform_list, developer, publisher, genre, synopsis,
         esrb, url_metacritic, url_hltb, url_wikipedia, url_steamid, origin),
    )
    conn.commit()
    return cur.lastrowid


def _insert_igdb(conn, igdb_id, name, category=0, parent_igdb_id=None, first_release_date=None,
                  platforms=None, genres=None, developer=None, publisher=None, summary=None,
                  trailer_youtube_id=None, slug=None, esrb=None):
    conn.execute(
        """
        INSERT INTO stg_igdb (
            igdb_id, name, slug, category, parent_igdb_id, first_release_date, platforms,
            genres, developer, publisher, summary, trailer_youtube_id, esrb
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (igdb_id, name, slug, category, parent_igdb_id, first_release_date, platforms, genres,
         developer, publisher, summary, trailer_youtube_id, esrb),
    )
    conn.commit()


def _link_igdb(conn, game_uid, igdb_id, status="accepted"):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'igdb', ?, ?, 1.0, 'seed_url', '2026-01-01')",
        (game_uid, str(igdb_id), status),
    )
    conn.commit()


def _insert_steam(conn, appid, name, type_="game", genres=None, platforms=None):
    conn.execute(
        "INSERT INTO stg_steam (appid, name, type, genres, platforms) VALUES (?, ?, ?, ?, ?)",
        (appid, name, type_, genres, platforms),
    )
    conn.commit()


def _link_steam(conn, game_uid, appid, status="accepted"):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'steam', ?, ?, 1.0, 'igdb_external', '2026-01-01')",
        (game_uid, str(appid), status),
    )
    conn.commit()


def _insert_metacritic(conn, slug, platforms=None, esrb=None):
    conn.execute(
        "INSERT INTO stg_metacritic (slug, platforms, esrb) VALUES (?, ?, ?)",
        (slug, platforms, esrb),
    )
    conn.commit()


def _link_metacritic(conn, game_uid, slug, status="accepted"):
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'metacritic', ?, ?, 1.0, 'test', '2026-01-01')",
        (game_uid, slug, status),
    )
    conn.commit()


class TestClassifyGamesDrop(unittest.TestCase):
    def test_mod_is_dropped(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game: Total Overhaul Mod", "2020-01-01")
        _insert_igdb(conn, 100, "Some Game: Total Overhaul Mod", category=5)  # mod
        _link_igdb(conn, uid, 100)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "drop")
        self.assertIn("mod", classifications[uid].reason)

    def test_dlc_addon_is_kept(self):
        # 2026-07-19: dlc_addon moved from DROP to KEEP at the build layer —
        # discover.py's own gates (own quality signal or a corroborated
        # time-to-beat estimate, minus cosmetic-content exclusion) already
        # decide which specific DLC rows are worth admitting; by the time a
        # dlc_addon row reaches `games`, it was deliberately let in and must
        # not be dropped again here.
        conn = _make_conn()
        uid = _insert_game(conn, "Fallout: New Vegas - Old World Blues", "2011-07-19")
        _insert_igdb(conn, 101, "Fallout: New Vegas - Old World Blues", category=1)  # dlc_addon
        _link_igdb(conn, uid, 101)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")

    def test_expansion_is_kept(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Warcraft III: The Frozen Throne", "2003-07-01")
        _insert_igdb(conn, 102, "Warcraft III: The Frozen Throne", category=2)  # expansion
        _link_igdb(conn, uid, 102)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")

    def test_episode_is_kept(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Deltarune: Chapter 1", "2018-10-31")
        _insert_igdb(conn, 103, "Deltarune: Chapter 1", category=6)  # episode
        _link_igdb(conn, uid, 103)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")

    def test_bundle_is_dropped(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Game A + Game B Bundle", "2020-01-01")
        _insert_igdb(conn, 101, "Game A + Game B Bundle", category=3)  # bundle
        _link_igdb(conn, uid, 101)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "drop")
        self.assertIn("bundle", classifications[uid].reason)

    def test_main_game_is_kept(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_igdb(conn, 102, "Some Game", category=0)  # main_game
        _link_igdb(conn, uid, 102)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")

    def test_igdb_main_game_not_overridden_by_odd_steam_type(self):
        # Regression: confirmed live with "Two Worlds" (Steam appid 1920) —
        # Steam classifies its own appid as type='advertising' even though
        # IGDB confirms it's a genuine main_game. A weaker/noisier secondary
        # signal (Steam type) must never override a decisive IGDB category.
        conn = _make_conn()
        uid = _insert_game(conn, "Two Worlds", "2007-01-01")
        _insert_igdb(conn, 103, "Two Worlds", category=0)  # main_game
        _link_igdb(conn, uid, 103)
        _insert_steam(conn, 1920, "Two Worlds", type_="advertising")
        _link_steam(conn, uid, 1920)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")

    def test_odd_steam_type_still_drops_when_no_igdb_signal(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Ad Page", "2020-01-01")
        _insert_steam(conn, 104, "Some Ad Page", type_="advertising")
        _link_steam(conn, uid, 104)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "drop")
        self.assertIn("steam_type=advertising", classifications[uid].reason)

    def test_steam_origin_row_with_game_type_kept(self):
        # Residual admission (2026-07-19): a Steam-only game with no IGDB
        # entry at all must survive classify_games as 'keep', not be
        # mistaken for noise just because it has no IGDB signal.
        conn = _make_conn()
        uid = _insert_game(conn, "Steam Only Indie", "2022-01-01", origin="steam")
        _insert_steam(conn, 105, "Steam Only Indie", type_="game")
        _link_steam(conn, uid, 105)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")

    def test_linkless_metacritic_origin_row_kept(self):
        # A residual-admitted Metacritic-origin row carries no igdb AND no
        # steam crosswalk at all -- must still fall through to 'keep'
        # rather than being dropped for lacking an IGDB signal.
        conn = _make_conn()
        uid = _insert_game(conn, "MC Only Indie", "2021-01-01", origin="metacritic")

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "keep")
        self.assertEqual(classifications[uid].reason, "no drop/collapse signal")


class TestClassifyGamesCollapse(unittest.TestCase):
    def test_port_collapses_into_parent_via_igdb(self):
        conn = _make_conn()
        base_uid = _insert_game(conn, "Some Game", "2018-01-01", platform_list="PC")
        port_uid = _insert_game(conn, "Some Game", "2020-01-01", platform_list="Nintendo Switch")
        _insert_igdb(conn, 200, "Some Game", category=0)  # base main_game
        _insert_igdb(conn, 201, "Some Game", category=11, parent_igdb_id=200)  # port
        _link_igdb(conn, base_uid, 200)
        _link_igdb(conn, port_uid, 201)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[base_uid].action, "keep")
        self.assertEqual(classifications[port_uid].action, "collapse")
        self.assertEqual(classifications[port_uid].target_uid, base_uid)

    def test_expanded_game_collapses_as_edition_not_kept(self):
        # Regression: expanded_game (10) must collapse into its parent, not
        # be kept as its own row — live IGDB evidence shows it's used for
        # "Special/Anniversary/Enhanced Edition" repackagings.
        conn = _make_conn()
        base_uid = _insert_game(conn, "Children of the Nile", "2004-01-01")
        edition_uid = _insert_game(conn, "Children of the Nile: Enhanced Edition", "2014-01-01")
        _insert_igdb(conn, 300, "Children of the Nile", category=0)
        _insert_igdb(conn, 301, "Children of the Nile: Enhanced Edition", category=10, parent_igdb_id=300)
        _link_igdb(conn, base_uid, 300)
        _link_igdb(conn, edition_uid, 301)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[edition_uid].action, "collapse")
        self.assertEqual(classifications[edition_uid].target_uid, base_uid)

    def test_collapse_target_not_in_masterlist_falls_back_to_keep(self):
        conn = _make_conn()
        port_uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_igdb(conn, 400, "Some Game", category=11, parent_igdb_id=999999)  # parent not linked
        _link_igdb(conn, port_uid, 400)

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[port_uid].action, "keep")


class TestClassifyGamesHumanReview(unittest.TestCase):
    """A manual duplicate-review decision (human_review table) must win over
    the automated heuristic, and must survive re-classification since
    classify_games() has no other way to recognize e.g. two distinct IGDB
    entries sharing an identical title with no parent_igdb_id link."""

    def test_human_drop_overrides_default_keep(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Bomberman GB", "1994-01-01")
        _insert_igdb(conn, 500, "Bomberman GB", category=0)  # ordinary main_game, no drop signal
        _link_igdb(conn, uid, 500)
        conn.execute(
            "INSERT INTO human_review (game_uid, action, reason, decided_at) VALUES (?, 'drop', 'user manual review', '2026-07-21')",
            (uid,),
        )
        conn.commit()

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "drop")
        self.assertEqual(classifications[uid].reason, "user manual review")

    def test_human_collapse_overrides_default_keep(self):
        conn = _make_conn()
        survivor_uid = _insert_game(conn, "King's Field", "1994-01-01")
        dup_uid = _insert_game(conn, "King's Field", "1995-01-01")
        _insert_igdb(conn, 501, "King's Field", category=0)
        _insert_igdb(conn, 502, "King's Field", category=0)
        _link_igdb(conn, survivor_uid, 501)
        _link_igdb(conn, dup_uid, 502)
        conn.execute(
            "INSERT INTO human_review (game_uid, action, target_uid, reason, decided_at) "
            "VALUES (?, 'collapse', ?, 'user manual review: duplicate', '2026-07-21')",
            (dup_uid, survivor_uid),
        )
        conn.commit()

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[dup_uid].action, "collapse")
        self.assertEqual(classifications[dup_uid].target_uid, survivor_uid)
        self.assertEqual(classifications[survivor_uid].action, "keep")

    def test_human_review_overrides_automated_drop_too(self):
        # A human 'drop' decision should win even over a row that would
        # otherwise have been auto-dropped for an unrelated reason -- the
        # override always short-circuits before the category/type checks.
        conn = _make_conn()
        uid = _insert_game(conn, "Some Mod", "2020-01-01")
        _insert_igdb(conn, 503, "Some Mod", category=5)  # mod -> would auto-drop
        _link_igdb(conn, uid, 503)
        conn.execute(
            "INSERT INTO human_review (game_uid, action, reason, decided_at) VALUES (?, 'drop', 'human reason', '2026-07-21')",
            (uid,),
        )
        conn.commit()

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[uid].action, "drop")
        self.assertEqual(classifications[uid].reason, "human reason")

    def test_title_edition_suffix_fallback_without_igdb(self):
        conn = _make_conn()
        base_uid = _insert_game(conn, "Divinity Original Sin 2", "2017-09-14")
        edition_uid = _insert_game(conn, "Divinity Original Sin 2 Definitive Edition", "2018-08-31")

        classifications = classify_games(conn, _config())
        self.assertEqual(classifications[base_uid].action, "keep")
        self.assertEqual(classifications[edition_uid].action, "collapse")
        self.assertEqual(classifications[edition_uid].target_uid, base_uid)
        self.assertEqual(classifications[edition_uid].edition_name, "definitive edition")


class TestComputeConsensus(unittest.TestCase):
    def test_title_prefers_igdb_over_legacy(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Legacy Title", "2020-01-01")
        _insert_igdb(conn, 500, "IGDB Title", category=0)
        _link_igdb(conn, uid, 500)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertEqual(consensus[uid]["game_title"], "IGDB Title")

    def test_igdb_id_and_url_populated_from_accepted_link(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Half-Life 2", "2004-11-16")
        _insert_igdb(conn, 233, "Half-Life 2", category=0, slug="half-life-2")
        _link_igdb(conn, uid, 233)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertEqual(consensus[uid]["igdb_id"], 233)
        self.assertEqual(consensus[uid]["url_igdb"], "https://www.igdb.com/games/half-life-2")

    def test_igdb_id_and_url_null_without_igdb_link(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertIsNone(consensus[uid]["igdb_id"])
        self.assertIsNone(consensus[uid]["url_igdb"])

    def test_steam_origin_row_carries_url_steamid_through_with_no_igdb(self):
        # Residual-admitted Steam-only game: no igdb link at all, but the
        # url_steamid admit_residuals wrote must survive build untouched.
        conn = _make_conn()
        uid = _insert_game(
            conn, "Steam Only Indie", "2022-01-01", origin="steam",
            url_steamid="https://store.steampowered.com/app/999001",
        )

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertIsNone(consensus[uid]["igdb_id"])
        self.assertEqual(consensus[uid]["url_steamid"], "https://store.steampowered.com/app/999001")

    def test_linkless_metacritic_origin_row_carries_url_metacritic_through(self):
        conn = _make_conn()
        uid = _insert_game(
            conn, "MC Only Indie", "2021-01-01", origin="metacritic",
            url_metacritic="https://www.metacritic.com/game/mc-only-indie/",
        )

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertIsNone(consensus[uid]["igdb_id"])
        self.assertEqual(consensus[uid]["url_metacritic"], "https://www.metacritic.com/game/mc-only-indie/")

    def test_genre_mapped_to_canonical_vocabulary(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01", genre="RPG")
        _insert_igdb(conn, 501, "Some Game", category=0, genres="Role-playing (RPG)|Shooter")
        _link_igdb(conn, uid, 501)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        genres = set(consensus[uid]["genre"].split("|"))
        self.assertEqual(genres, {"RPG", "Shooter"})

    def test_platform_union_includes_collapsed_port(self):
        conn = _make_conn()
        base_uid = _insert_game(conn, "Some Game", "2018-01-01", platform_list="PC")
        port_uid = _insert_game(conn, "Some Game", "2020-01-01", platform_list="Nintendo Switch")
        _insert_igdb(conn, 600, "Some Game", category=0)
        _insert_igdb(conn, 601, "Some Game", category=11, parent_igdb_id=600)
        _link_igdb(conn, base_uid, 600)
        _link_igdb(conn, port_uid, 601)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        platforms = set(consensus[base_uid]["platform_list"].split("|"))
        self.assertEqual(platforms, {"PC", "Nintendo Switch"})
        self.assertEqual(consensus[base_uid]["platform_count"], 2)

    def test_genre_includes_steam_genres(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_steam(conn, 900, "Some Game", genres="Strategy|Simulation")
        _link_steam(conn, uid, 900)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        genres = set(consensus[uid]["genre"].split("|"))
        self.assertEqual(genres, {"Strategy", "Simulation"})

    def test_platform_includes_metacritic_and_steam(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_metacritic(conn, "some-game-slug", platforms="PlayStation 5")
        _link_metacritic(conn, uid, "some-game-slug")
        _insert_steam(conn, 900, "Some Game", platforms="windows|linux")
        _link_steam(conn, uid, 900)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        platforms = set(consensus[uid]["platform_list"].split("|"))
        self.assertEqual(platforms, {"PlayStation 5", "PC", "Linux"})

    def test_esrb_prefers_metacritic_then_igdb_then_legacy(self):
        conn = _make_conn()
        uid = _insert_game(conn, "IGDB Fallback Game", "2020-01-01", esrb=None)
        _insert_igdb(conn, 501, "IGDB Fallback Game", category=0, esrb="M")
        _link_igdb(conn, uid, 501)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertEqual(consensus[uid]["esrb_rating"], "M")

    def test_esrb_metacritic_wins_over_igdb(self):
        conn = _make_conn()
        uid = _insert_game(conn, "Some Game", "2020-01-01")
        _insert_igdb(conn, 502, "Some Game", category=0, esrb="M")
        _link_igdb(conn, uid, 502)
        _insert_metacritic(conn, "some-game-slug", esrb="T")
        _link_metacritic(conn, uid, "some-game-slug")

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertEqual(consensus[uid]["esrb_rating"], "T")

    def test_synopsis_gets_also_released_as_suffix(self):
        conn = _make_conn()
        base_uid = _insert_game(
            conn, "Divinity Original Sin 2", "2017-09-14",
            synopsis="A" * 100,
        )
        _insert_game(conn, "Divinity Original Sin 2 Definitive Edition", "2018-08-31")

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertIn("Also released as: definitive edition.", consensus[base_uid]["game_synopsis"])

    def test_first_released_is_min_across_base_and_collapsed(self):
        conn = _make_conn()
        # Base row has the LATER date; collapsed port has the EARLIER date —
        # consensus should take the earliest across both.
        base_uid = _insert_game(conn, "Some Game", "2020-06-01")
        port_uid = _insert_game(conn, "Some Game", "2019-01-01")
        _insert_igdb(conn, 700, "Some Game", category=0)
        _insert_igdb(conn, 701, "Some Game", category=11, parent_igdb_id=700)
        _link_igdb(conn, base_uid, 700)
        _link_igdb(conn, port_uid, 701)

        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        self.assertEqual(consensus[base_uid]["first_released"], "2019-01-01")


class TestAssignGnvIds(unittest.TestCase):
    def test_ordered_by_first_released(self):
        consensus = {
            1: {"first_released": "2020-01-01"},
            2: {"first_released": "1995-06-15"},
            3: {"first_released": "2010-03-01"},
        }
        ids = assign_gnv_ids(consensus)
        self.assertEqual(ids[2], "GNV_ID_00000001")
        self.assertEqual(ids[3], "GNV_ID_00000002")
        self.assertEqual(ids[1], "GNV_ID_00000003")

    def test_null_dates_sort_last(self):
        consensus = {
            1: {"first_released": None},
            2: {"first_released": "1995-06-15"},
        }
        ids = assign_gnv_ids(consensus)
        self.assertEqual(ids[2], "GNV_ID_00000001")
        self.assertEqual(ids[1], "GNV_ID_00000002")


class TestApplyBuild(unittest.TestCase):
    def _run_full_build(self, conn):
        classifications = classify_games(conn, _config())
        consensus = compute_consensus(conn, _config(), classifications)
        keep_uids = [uid for uid, c in classifications.items() if c.action == "keep"]
        gnv_ids = assign_gnv_ids({uid: consensus[uid] for uid in keep_uids})
        apply_build(conn, classifications, consensus, gnv_ids)
        return gnv_ids

    def test_rerun_with_reshuffled_order_does_not_violate_unique_constraint(self):
        """Regression test: a second apply_build call whose GNV_ID order
        differs from the first (e.g. a previously-undated game gains a date
        and moves earlier in the sequence) must not hit a transient UNIQUE
        constraint violation from row-by-row reassignment."""
        conn = _make_conn()
        uid_a = _insert_game(conn, "Game A", "2020-01-01")
        uid_b = _insert_game(conn, "Game B", None)  # undated -> sorts last initially
        uid_c = _insert_game(conn, "Game C", "2021-01-01")

        self._run_full_build(conn)
        row_b = conn.execute("SELECT gnv_id FROM games WHERE game_uid=?", (uid_b,)).fetchone()
        self.assertEqual(row_b["gnv_id"], "GNV_ID_00000003")  # undated sorts last

        # Game B gains an early date (e.g. HLTB backfill) -- should now sort
        # FIRST, forcing every other kept row's GNV_ID to shift.
        conn.execute("UPDATE games SET first_released='2019-01-01' WHERE game_uid=?", (uid_b,))
        conn.commit()

        self._run_full_build(conn)  # must not raise IntegrityError
        rows = {
            r["game_uid"]: r["gnv_id"]
            for r in conn.execute("SELECT game_uid, gnv_id FROM games").fetchall()
        }
        self.assertEqual(rows[uid_b], "GNV_ID_00000001")
        self.assertEqual(rows[uid_a], "GNV_ID_00000002")
        self.assertEqual(rows[uid_c], "GNV_ID_00000003")
        # every kept row still has a distinct, non-null gnv_id
        all_ids = list(rows.values())
        self.assertEqual(len(all_ids), len(set(all_ids)))
        self.assertNotIn(None, all_ids)


if __name__ == "__main__":
    unittest.main()
