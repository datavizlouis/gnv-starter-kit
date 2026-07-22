import unittest

from scripts.sources.igdb import _esrb_label_from_age_ratings, parse_igdb_game


def _igdb_game(platforms):
    return {
        "id": 1020,
        "name": "Grand Theft Auto V",
        "slug": "grand-theft-auto-v",
        "url": "https://www.igdb.com/games/grand-theft-auto-v",
        "first_release_date": 1379635200,
        "platforms": [{"name": p} for p in platforms],
    }


class TestParseIgdbGamePlatforms(unittest.TestCase):
    def test_platform_name_containing_pipe_is_sanitized_before_join(self):
        # IGDB's own platform name for the combined SKU is "Xbox Series X|S"
        # (Microsoft's official branding), which collides with our "|"
        # list-join delimiter. A naive join would let a later `split("|")`
        # shatter it into two bogus tokens ("Xbox Series X" and "S").
        game = _igdb_game(["Xbox Series X|S", "PC (Microsoft Windows)", "PlayStation 5"])
        parsed = parse_igdb_game(game)
        tokens = parsed["platforms"].split("|")
        self.assertEqual(
            tokens, ["Xbox Series X/S", "PC (Microsoft Windows)", "PlayStation 5"]
        )
        self.assertNotIn("S", tokens)

    def test_platforms_without_pipe_are_unaffected(self):
        game = _igdb_game(["PC (Microsoft Windows)", "Mac", "Xbox 360"])
        parsed = parse_igdb_game(game)
        self.assertEqual(parsed["platforms"], "PC (Microsoft Windows)|Mac|Xbox 360")


class TestEsrbLabelFromAgeRatings(unittest.TestCase):
    def test_extracts_esrb_label_ignoring_other_organizations(self):
        # organization 6 = CLASS_IND, 2 = PEGI, 1 = ESRB, 4 = USK, 7 = ACB --
        # only the ESRB (1) entry should surface, mapped to its letter code.
        age_ratings = [
            {"id": 123634, "organization": 6, "rating_category": 33},
            {"id": 129407, "organization": 2, "rating_category": 11},
            {"id": 5855, "organization": 1, "rating_category": 6},
            {"id": 240027, "organization": 4, "rating_category": 21},
            {"id": 240028, "organization": 7, "rating_category": 37},
        ]
        self.assertEqual(_esrb_label_from_age_ratings(age_ratings), "M")

    def test_no_esrb_entry_returns_none(self):
        age_ratings = [{"id": 1, "organization": 2, "rating_category": 11}]
        self.assertIsNone(_esrb_label_from_age_ratings(age_ratings))

    def test_none_or_empty_returns_none(self):
        self.assertIsNone(_esrb_label_from_age_ratings(None))
        self.assertIsNone(_esrb_label_from_age_ratings([]))

    def test_all_esrb_categories_map_to_expected_labels(self):
        expected = {1: "RP", 2: "EC", 3: "E", 4: "E10+", 5: "T", 6: "M", 7: "AO"}
        for category, label in expected.items():
            age_ratings = [{"id": 1, "organization": 1, "rating_category": category}]
            self.assertEqual(_esrb_label_from_age_ratings(age_ratings), label)

    def test_parse_igdb_game_uses_clean_esrb_label(self):
        game = {
            "id": 1,
            "name": "Thief II: The Metal Age",
            "age_ratings": [{"id": 5855, "organization": 1, "rating_category": 6}],
        }
        parsed = parse_igdb_game(game)
        self.assertEqual(parsed["esrb"], "M")


if __name__ == "__main__":
    unittest.main()
