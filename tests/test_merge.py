import sqlite3
import unittest

from scripts.db import init_db
from scripts.merge import merge_playtime_facts, merge_popularity_facts, merge_steam_sentiment_facts


def _make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_db(conn)
    return conn


def _insert_game(conn, title="Some Game", igdb_id=None, build_status=None, gnv_id=None):
    cur = conn.execute(
        """
        INSERT INTO games (game_title, first_released, igdb_id, build_status, gnv_id, origin, created_at, updated_at)
        VALUES (?, '2020-01-01', ?, ?, ?, 'seed', '2026-01-01', '2026-01-01')
        """,
        (title, igdb_id, build_status, gnv_id),
    )
    conn.commit()
    return cur.lastrowid


def _insert_metacritic(conn, game_uid, slug, score_meta=None, n_critic=None, score_user=None, n_user=None,
                        mustplay=0, thumb="mc-thumb.jpg"):
    conn.execute(
        """
        INSERT INTO stg_metacritic (slug, score_meta, n_critic_reviews, score_user, n_user_reviews, mustplay, thumb_big)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (slug, score_meta, n_critic, score_user, n_user, mustplay, thumb),
    )
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'metacritic', ?, 'accepted', 1.0, 'test', '2026-01-01')",
        (game_uid, slug),
    )
    conn.commit()


def _insert_igdb_stg(conn, igdb_id, aggregated_rating=None, aggregated_rating_count=None,
                      rating=None, rating_count=None, cover_url="igdb-cover.jpg"):
    conn.execute(
        """
        INSERT INTO stg_igdb (igdb_id, name, aggregated_rating, aggregated_rating_count, rating, rating_count, cover_url)
        VALUES (?, 'x', ?, ?, ?, ?, ?)
        """,
        (igdb_id, aggregated_rating, aggregated_rating_count, rating, rating_count, cover_url),
    )
    conn.commit()


def _insert_steam(conn, game_uid, appid, header_image="steam-header.jpg", total_reviews=None,
                   review_score_desc=None, total_positive=None, total_negative=None):
    conn.execute(
        """
        INSERT INTO stg_steam (appid, header_image, total_reviews, review_score_desc, total_positive, total_negative)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (appid, header_image, total_reviews, review_score_desc, total_positive, total_negative),
    )
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'steam', ?, 'accepted', 1.0, 'test', '2026-01-01')",
        (game_uid, str(appid)),
    )
    conn.commit()


def _insert_hltb(conn, game_uid, hltb_id, main_avg=None, main_count=None, extra_avg=None, extra_count=None,
                  comp_avg=None, comp_count=None, allstyles_avg=None, allstyles_count=None,
                  coop_avg=None, coop_count=None, mp_avg=None, mp_count=None):
    conn.execute(
        """
        INSERT INTO stg_hltb (
            hltb_id, main_avg, main_count, extra_avg, extra_count, comp_avg, comp_count,
            allstyles_avg, allstyles_count, coop_avg, coop_count, mp_avg, mp_count
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (hltb_id, main_avg, main_count, extra_avg, extra_count, comp_avg, comp_count,
         allstyles_avg, allstyles_count, coop_avg, coop_count, mp_avg, mp_count),
    )
    conn.execute(
        "INSERT INTO crosswalk (game_uid, source, source_id, status, confidence, method, decided_at) "
        "VALUES (?, 'hltb', ?, 'accepted', 1.0, 'test', '2026-01-01')",
        (game_uid, str(hltb_id)),
    )
    conn.commit()


def _fetch(conn, game_uid):
    row = conn.execute("SELECT * FROM fact_popularity WHERE game_uid=?", (game_uid,)).fetchone()
    return dict(row) if row else None


class TestMergePopularityFacts(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()

    def test_metacritic_only_uses_its_own_data_and_mustplay(self):
        uid = _insert_game(self.conn)
        # score_meta=92 (>=90) with n_critic=40 (>=15) qualifies for must-play
        # under Metacritic's own published rule (see scripts.merge._is_mustplay).
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=92, n_critic=40,
                            score_user=7.5, n_user=200, thumb="mc.jpg")

        n = merge_popularity_facts(self.conn)
        self.assertEqual(n, 1)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta"], 92)
        self.assertEqual(row["no_of_critic_reviews"], 40)
        self.assertEqual(row["score_meta_source"], "metacritic")
        self.assertEqual(row["score_user"], 7.5)
        self.assertEqual(row["no_of_user_reviews"], 200)
        self.assertEqual(row["score_user_source"], "metacritic")
        self.assertEqual(row["mustplay_flag"], 1)
        self.assertEqual(row["thumbnail"], "mc.jpg")

    def test_mustplay_false_when_score_qualifies_but_reviews_too_few(self):
        uid = _insert_game(self.conn)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=91, n_critic=10, score_user=7.5, n_user=200)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["mustplay_flag"], 0)

    def test_mustplay_false_when_reviews_qualify_but_score_too_low(self):
        uid = _insert_game(self.conn)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=89, n_critic=50, score_user=7.5, n_user=200)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["mustplay_flag"], 0)

    def test_igdb_only_normalizes_scores_and_forces_mustplay_false(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=82.4, aggregated_rating_count=30,
                          rating=88.0, rating_count=150, cover_url="cover.jpg")

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta"], 82)  # rounded
        self.assertEqual(row["no_of_critic_reviews"], 30)
        self.assertEqual(row["score_meta_source"], "igdb")
        self.assertEqual(row["score_user"], 8.8)  # 88/10
        self.assertEqual(row["no_of_user_reviews"], 150)
        self.assertEqual(row["score_user_source"], "igdb")
        self.assertEqual(row["mustplay_flag"], 0)
        self.assertEqual(row["thumbnail"], "cover.jpg")

    def test_igdb_zero_review_count_treated_as_no_data_even_with_nonzero_score(self):
        """IGDB sometimes reports a nonzero rating/aggregated_rating with a
        review count of exactly 0 (e.g. rating=75.3, rating_count=0) -- a
        score backed by zero real reviews is meaningless and must not be
        surfaced as if it were real data."""
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=0.0, aggregated_rating_count=0,
                          rating=75.3, rating_count=0, cover_url="cover.jpg")

        n = merge_popularity_facts(self.conn)
        self.assertEqual(n, 1)  # row still written (thumbnail/mustplay), just with null scores
        row = _fetch(self.conn, uid)
        self.assertIsNone(row["score_meta"])
        self.assertIsNone(row["score_user"])
        self.assertIsNone(row["score_meta_source"])
        self.assertIsNone(row["score_user_source"])

    def test_igdb_zero_review_count_falls_back_to_metacritic(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=85, n_critic=20, score_user=7.0, n_user=40)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=0.0, aggregated_rating_count=0,
                          rating=75.3, rating_count=0)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta_source"], "metacritic")
        self.assertEqual(row["score_user_source"], "metacritic")

    def test_both_present_metacritic_wins_both_metrics_on_higher_reviews(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=100, score_user=8.0, n_user=500)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=70.0, aggregated_rating_count=10,
                          rating=60.0, rating_count=20)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta_source"], "metacritic")
        self.assertEqual(row["score_user_source"], "metacritic")
        self.assertEqual(row["score_meta"], 90)
        self.assertEqual(row["score_user"], 8.0)

    def test_both_present_mixed_sources_per_metric(self):
        """IGDB has more critic reviews, Metacritic has more user reviews --
        the row should mix: critic from IGDB, user from Metacritic."""
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=5, score_user=8.0, n_user=1000)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=75.0, aggregated_rating_count=200,
                          rating=60.0, rating_count=3)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta_source"], "igdb")
        self.assertEqual(row["score_meta"], 75)
        self.assertEqual(row["no_of_critic_reviews"], 200)
        self.assertEqual(row["score_user_source"], "metacritic")
        self.assertEqual(row["score_user"], 8.0)
        self.assertEqual(row["no_of_user_reviews"], 1000)
        # mustplay always Metacritic's when Metacritic is present, regardless
        # of which source won the score metrics
        self.assertEqual(row["mustplay_flag"], 0)

    def test_mustplay_always_metacritic_even_when_igdb_wins_both_metrics(self):
        uid = _insert_game(self.conn, igdb_id=500)
        # n_critic=20 (>=15) so this still qualifies for must-play even though
        # IGDB's far larger review counts win both score metrics below.
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=20, score_user=8.0, n_user=20)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=70.0, aggregated_rating_count=500,
                          rating=60.0, rating_count=500)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta_source"], "igdb")
        self.assertEqual(row["score_user_source"], "igdb")
        self.assertEqual(row["mustplay_flag"], 1)

    def test_tie_in_review_counts_metacritic_wins(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=50, score_user=8.0, n_user=50)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=70.0, aggregated_rating_count=50,
                          rating=60.0, rating_count=50)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta_source"], "metacritic")
        self.assertEqual(row["score_user_source"], "metacritic")

    def test_metacritic_present_but_missing_user_score_falls_back_to_igdb_for_user_only(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=100, score_user=None, n_user=None)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=70.0, aggregated_rating_count=10,
                          rating=60.0, rating_count=20)

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta_source"], "metacritic")
        self.assertEqual(row["score_meta"], 90)
        self.assertEqual(row["score_user_source"], "igdb")
        self.assertEqual(row["score_user"], 6.0)

    def test_neither_source_present_writes_no_row(self):
        _insert_game(self.conn)
        n = merge_popularity_facts(self.conn)
        self.assertEqual(n, 0)

    def test_dropped_game_excluded_even_with_metacritic_data(self):
        uid = _insert_game(self.conn, build_status="dropped")
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=10, score_user=8.0, n_user=10)

        n = merge_popularity_facts(self.conn)
        self.assertEqual(n, 0)
        self.assertIsNone(_fetch(self.conn, uid))

    def test_thumbnail_falls_back_to_steam_when_metacritic_and_igdb_have_none(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=10, score_user=8.0, n_user=10, thumb=None)
        _insert_igdb_stg(self.conn, 500, aggregated_rating=70.0, aggregated_rating_count=5,
                          rating=60.0, rating_count=5, cover_url=None)
        _insert_steam(self.conn, uid, 12345, header_image="steam-header.jpg")

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["thumbnail"], "steam-header.jpg")

    def test_metacritic_thumbnail_preferred_over_igdb_and_steam(self):
        uid = _insert_game(self.conn, igdb_id=500)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=90, n_critic=10, score_user=8.0, n_user=10,
                            thumb="mc.jpg")
        _insert_igdb_stg(self.conn, 500, aggregated_rating=70.0, aggregated_rating_count=5,
                          rating=60.0, rating_count=5, cover_url="igdb.jpg")
        _insert_steam(self.conn, uid, 12345, header_image="steam-header.jpg")

        merge_popularity_facts(self.conn)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["thumbnail"], "mc.jpg")

    def test_rerun_updates_existing_row_via_upsert(self):
        uid = _insert_game(self.conn)
        _insert_metacritic(self.conn, uid, "slug-1", score_meta=70, n_critic=10, score_user=6.0, n_user=10)
        merge_popularity_facts(self.conn)
        self.conn.execute("UPDATE stg_metacritic SET score_meta=95 WHERE slug='slug-1'")
        self.conn.commit()

        merge_popularity_facts(self.conn)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM fact_popularity").fetchone()[0], 1)
        row = _fetch(self.conn, uid)
        self.assertEqual(row["score_meta"], 95)


class TestMergeSteamSentimentFacts(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()

    def _fetch_sentiment(self, game_uid):
        row = self.conn.execute(
            "SELECT * FROM fact_steam_sentiment WHERE game_uid=?", (game_uid,)
        ).fetchone()
        return dict(row) if row else None

    def test_low_review_count_placeholder_normalized_to_mixed(self):
        for n in (1, 5, 9):
            uid = _insert_game(self.conn, title=f"Game {n}")
            _insert_steam(self.conn, uid, 1000 + n, total_reviews=n, review_score_desc=f"{n} user reviews",
                          total_positive=n - 1, total_negative=1)
            merge_steam_sentiment_facts(self.conn)
            row = self._fetch_sentiment(uid)
            self.assertEqual(row["steam_sentiment"], "Mixed")

    def test_real_sentiment_labels_pass_through_unchanged(self):
        for label in ("Positive", "Very Positive", "Mixed", "Mostly Negative", "Overwhelmingly Positive"):
            uid = _insert_game(self.conn, title=label)
            _insert_steam(self.conn, uid, hash(label) % 100000, total_reviews=500, review_score_desc=label,
                          total_positive=400, total_negative=100)
            merge_steam_sentiment_facts(self.conn)
            row = self._fetch_sentiment(uid)
            self.assertEqual(row["steam_sentiment"], label)

    def test_writes_sentiment_and_positive_negative_counts(self):
        uid = _insert_game(self.conn)
        _insert_steam(self.conn, uid, 100, total_reviews=61825, review_score_desc="Overwhelmingly Positive",
                      total_positive=60164, total_negative=1661)

        n = merge_steam_sentiment_facts(self.conn)
        self.assertEqual(n, 1)
        row = self._fetch_sentiment(uid)
        self.assertEqual(row["steam_sentiment"], "Overwhelmingly Positive")
        self.assertEqual(row["steam_reviews"], 61825)
        self.assertEqual(row["steam_positive_reviews"], 60164)
        self.assertEqual(row["steam_negative_reviews"], 1661)

    def test_no_row_when_never_review_swept(self):
        uid = _insert_game(self.conn)
        _insert_steam(self.conn, uid, 100, total_reviews=None)

        n = merge_steam_sentiment_facts(self.conn)
        self.assertEqual(n, 0)
        self.assertIsNone(self._fetch_sentiment(uid))

    def test_dropped_game_excluded(self):
        uid = _insert_game(self.conn, build_status="dropped")
        _insert_steam(self.conn, uid, 100, total_reviews=500, review_score_desc="Positive",
                      total_positive=400, total_negative=100)

        n = merge_steam_sentiment_facts(self.conn)
        self.assertEqual(n, 0)
        self.assertIsNone(self._fetch_sentiment(uid))

    def test_rerun_updates_existing_row_via_upsert(self):
        uid = _insert_game(self.conn)
        _insert_steam(self.conn, uid, 100, total_reviews=100, review_score_desc="Mixed",
                      total_positive=60, total_negative=40)
        merge_steam_sentiment_facts(self.conn)

        self.conn.execute("UPDATE stg_steam SET total_reviews=200, total_positive=180, total_negative=20, "
                           "review_score_desc='Very Positive' WHERE appid=100")
        self.conn.commit()
        merge_steam_sentiment_facts(self.conn)

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM fact_steam_sentiment").fetchone()[0], 1)
        row = self._fetch_sentiment(uid)
        self.assertEqual(row["steam_reviews"], 200)
        self.assertEqual(row["steam_positive_reviews"], 180)
        self.assertEqual(row["steam_sentiment"], "Very Positive")


class TestMergePlaytimeFacts(unittest.TestCase):
    def setUp(self):
        self.conn = _make_conn()

    def _fetch_playtime(self, game_uid):
        row = self.conn.execute(
            "SELECT * FROM fact_playtime WHERE game_uid=?", (game_uid,)
        ).fetchone()
        return dict(row) if row else None

    def test_writes_averages_counts_and_coop_mp(self):
        uid = _insert_game(self.conn)
        _insert_hltb(
            self.conn, uid, 500, main_avg=10.5, main_count=42, extra_avg=15.0, extra_count=30,
            comp_avg=25.0, comp_count=10, allstyles_avg=18.0, allstyles_count=5,
            coop_avg=6.0, coop_count=3, mp_avg=12.0, mp_count=8,
        )

        n = merge_playtime_facts(self.conn)
        self.assertEqual(n, 1)
        row = self._fetch_playtime(uid)
        self.assertEqual(row["playtime_main"], 10.5)
        self.assertEqual(row["playtime_main_count"], 42)
        self.assertEqual(row["playtime_extra"], 15.0)
        self.assertEqual(row["playtime_extra_count"], 30)
        self.assertEqual(row["playtime_full"], 25.0)
        self.assertEqual(row["playtime_full_count"], 10)
        self.assertEqual(row["playtime_avg"], 18.0)
        self.assertEqual(row["playtime_avg_count"], 5)
        self.assertEqual(row["playtime_coop"], 6.0)
        self.assertEqual(row["playtime_coop_count"], 3)
        self.assertEqual(row["playtime_mp"], 12.0)
        self.assertEqual(row["playtime_mp_count"], 8)

    def test_no_hltb_link_no_row(self):
        _insert_game(self.conn)
        n = merge_playtime_facts(self.conn)
        self.assertEqual(n, 0)

    def test_dropped_game_excluded(self):
        uid = _insert_game(self.conn, build_status="dropped")
        _insert_hltb(self.conn, uid, 500, main_avg=10.0, main_count=5)

        n = merge_playtime_facts(self.conn)
        self.assertEqual(n, 0)
        self.assertIsNone(self._fetch_playtime(uid))

    def test_rerun_updates_existing_row_via_upsert(self):
        uid = _insert_game(self.conn)
        _insert_hltb(self.conn, uid, 500, main_avg=10.0, main_count=5)
        merge_playtime_facts(self.conn)

        self.conn.execute("UPDATE stg_hltb SET main_avg=20.0, main_count=50 WHERE hltb_id=500")
        self.conn.commit()
        merge_playtime_facts(self.conn)

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM fact_playtime").fetchone()[0], 1)
        row = self._fetch_playtime(uid)
        self.assertEqual(row["playtime_main"], 20.0)
        self.assertEqual(row["playtime_main_count"], 50)


if __name__ == "__main__":
    unittest.main()
