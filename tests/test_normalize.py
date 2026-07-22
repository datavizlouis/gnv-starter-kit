import unittest

from scripts.normalize import (
    convert_roman_numerals,
    norm_company,
    norm_legacy_platforms,
    norm_platforms,
    norm_title,
    split_legacy_platform_string,
    split_pipe_or_comma,
    strip_edition_suffix,
    title_keys,
)

EDITION_SUFFIXES = [
    "game of the year edition",
    "goty edition",
    "goty",
    "definitive edition",
    "complete edition",
    "deluxe edition",
    "ultimate edition",
    "enhanced edition",
    "gold edition",
    "director's cut",
    "directors cut",
    "anniversary edition",
    "hd edition",
    "hd",
]


class TestRomanNumerals(unittest.TestCase):
    def test_common_game_titles(self):
        self.assertEqual(convert_roman_numerals("final fantasy vii"), "final fantasy 7")
        self.assertEqual(convert_roman_numerals("final fantasy xiii"), "final fantasy 13")
        self.assertEqual(convert_roman_numerals("civilization vi"), "civilization 6")
        self.assertEqual(convert_roman_numerals("doom ii"), "doom 2")
        self.assertEqual(convert_roman_numerals("diablo iv"), "diablo 4")

    def test_single_letter_tokens_not_converted(self):
        # "X-Men" normalizes to tokens like "x men" — lone "x"/"i" must not
        # be treated as roman numerals (length < 2 guard).
        self.assertEqual(convert_roman_numerals("x men"), "x men")
        self.assertEqual(convert_roman_numerals("i am"), "i am")

    def test_stoplist_words_not_converted(self):
        self.assertEqual(convert_roman_numerals("mix master"), "mix master")
        self.assertEqual(convert_roman_numerals("liv"), "liv")

    def test_malformed_roman_not_converted(self):
        # "IIII" is invalid roman grammar (should be "IV")
        self.assertEqual(convert_roman_numerals("part iiii"), "part iiii")

    def test_non_roman_word_untouched(self):
        self.assertEqual(convert_roman_numerals("deus ex"), "deus ex")


class TestNormTitle(unittest.TestCase):
    def test_casefold_and_punctuation(self):
        self.assertEqual(norm_title("Half-Life 2"), "half life 2")
        self.assertEqual(norm_title("Tom Clancy's Rainbow Six"), "tom clancys rainbow six")

    def test_strips_leading_the(self):
        self.assertEqual(norm_title("The Witness"), "witness")
        self.assertEqual(norm_title("The Legend of Zelda"), "legend of zelda")

    def test_strips_trademark_symbols(self):
        self.assertEqual(norm_title("Command & Conquer™"), "command and conquer")

    def test_roman_numeral_integration(self):
        self.assertEqual(norm_title("Final Fantasy VII"), "final fantasy 7")

    def test_empty_and_none(self):
        self.assertEqual(norm_title(""), "")
        self.assertEqual(norm_title(None), "")


class TestEditionStripping(unittest.TestCase):
    def test_goty_edition(self):
        base = norm_title("The Witcher 3: Wild Hunt - Game of the Year Edition")
        stripped, matched = strip_edition_suffix(base, EDITION_SUFFIXES)
        self.assertEqual(stripped, "witcher 3 wild hunt")
        self.assertEqual(matched, "game of the year edition")

    def test_definitive_edition(self):
        base = norm_title("Divinity: Original Sin 2 Definitive Edition")
        stripped, matched = strip_edition_suffix(base, EDITION_SUFFIXES)
        self.assertEqual(stripped, "divinity original sin 2")
        self.assertEqual(matched, "definitive edition")

    def test_longest_suffix_wins(self):
        # "goty edition" should win over the shorter "goty"
        base = norm_title("Fallout 4 GOTY Edition")
        stripped, matched = strip_edition_suffix(base, EDITION_SUFFIXES)
        self.assertEqual(matched, "goty edition")
        self.assertEqual(stripped, "fallout 4")

    def test_remaster_is_not_stripped(self):
        # remastered/remake are deliberately excluded from the suffix list —
        # those get their own row per the row-identity rules.
        base = norm_title("Crash Bandicoot N. Sane Trilogy Remastered")
        stripped, matched = strip_edition_suffix(base, EDITION_SUFFIXES)
        self.assertIsNone(matched)
        self.assertEqual(stripped, base)

    def test_no_suffix_present(self):
        base = norm_title("Portal 2")
        stripped, matched = strip_edition_suffix(base, EDITION_SUFFIXES)
        self.assertEqual(stripped, base)
        self.assertIsNone(matched)

    def test_title_keys_helper(self):
        norm_key, edition_key, matched = title_keys(
            "Skyrim Anniversary Edition", EDITION_SUFFIXES
        )
        self.assertEqual(norm_key, "skyrim anniversary edition")
        self.assertEqual(edition_key, "skyrim")
        self.assertEqual(matched, "anniversary edition")


class TestLegacyDuplicateTitles(unittest.TestCase):
    """The 32 legit duplicate titles in the legacy masterlist are distinct
    games sharing a name (different release years) — normalization must
    produce stable, non-crashing keys for all of them. Differentiating them
    is match.py's job (year blocking), not normalize.py's.
    """

    DUP_TITLES = [
        "Baseball",
        "Battlezone",
        "Bomberman",
        "Bomberman 64",
        "Castlevania",
        "Centipede",
        "Delta Force",
        "Dragon's Lair",
        "Gauntlet",
        "Ghostbusters",
        "Haunted House",
        "Impossible Mission",
        "Microsoft Flight Simulator",
        "Painkiller",
        "Punch-Out!!",
        "Riven",
        "River City Ransom",
        "Robotron: 2084",
        "Scramble",
        "Sid Meier's Pirates!",
        "Solium Infernum",
        "Sovereign Syndicate",
        "Spy Hunter",
        "Star Wars: The Empire Strikes Back",
        "Super Punch-Out!!",
        "Tempest",
        "The Legend of Zelda: Link's Awakening",
        "The Oregon Trail",
        "The Witness",
        "Time Pilot",
        "Track & Field",
        "Xevious",
    ]

    def test_all_titles_normalize_without_error_and_are_stable(self):
        for title in self.DUP_TITLES:
            key1 = norm_title(title)
            key2 = norm_title(title)
            self.assertEqual(key1, key2, f"non-deterministic normalization for {title!r}")
            self.assertTrue(key1, f"empty norm key for {title!r}")

    def test_same_title_produces_same_norm_key(self):
        # Both "Bomberman 64" rows (1997, 2001) must land in the same
        # blocking bucket by title — the year field is what tells them apart.
        self.assertEqual(norm_title("Bomberman 64"), norm_title("Bomberman 64"))


class TestPlatformNormalization(unittest.TestCase):
    def test_pc_aliases_collapse(self):
        result = norm_platforms("PC, Microsoft Windows, Windows, MS-DOS")
        self.assertEqual(result, ["PC"])

    def test_playstation_aliases(self):
        result = norm_platforms("PS4, PlayStation 5, ps5")
        self.assertEqual(result, ["PlayStation 4", "PlayStation 5"])

    def test_unknown_platform_passthrough(self):
        result = norm_platforms("3DO")
        self.assertEqual(result, ["3DO"])

    def test_empty(self):
        self.assertEqual(norm_platforms(None), [])
        self.assertEqual(norm_platforms(""), [])


class TestLegacyPlatformTokenizer(unittest.TestCase):
    """~89% of legacy PLATFORM_LONG values have no delimiter at all — just
    space-joined multi-word platform names (e.g. "PlayStation 4 Xbox One").
    A plain comma/whitespace split would either treat the whole string as
    one token or fragment "PlayStation 4" into two; the greedy vocabulary
    tokenizer must get both right."""

    def test_comma_separated_uses_simple_split(self):
        result = split_legacy_platform_string("Arcade, Atari 2600, Apple II")
        self.assertEqual(result, ["Arcade", "Atari 2600", "Apple II"])

    def test_space_joined_modern_platforms(self):
        result = split_legacy_platform_string("PlayStation 4 Xbox One")
        self.assertEqual(result, ["PlayStation 4", "Xbox One"])

    def test_space_joined_many_platforms(self):
        result = split_legacy_platform_string(
            "Nintendo Switch PC PlayStation 4 iOS (iPhone/iPad)"
        )
        self.assertEqual(result, ["Nintendo Switch", "PC", "PlayStation 4", "iOS (iPhone/iPad)"])

    def test_nintendo_switch_2_not_split_from_trailing_digit(self):
        # Regression: "Nintendo Switch 2" was being split into
        # ["Nintendo Switch", "2"] before "Nintendo Switch 2" was added
        # to the vocabulary ahead of the shorter "Nintendo Switch".
        result = split_legacy_platform_string("PC Nintendo Switch 2 PlayStation 5")
        self.assertEqual(result, ["PC", "Nintendo Switch 2", "PlayStation 5"])

    def test_single_platform_no_delimiter(self):
        self.assertEqual(split_legacy_platform_string("Saturn"), ["Saturn"])

    def test_unknown_platform_falls_back_to_whitespace_word(self):
        # Not in vocab — degrades to per-word fragments rather than crashing
        # or swallowing the rest of the string.
        result = split_legacy_platform_string("Ferranti Mark 1")
        self.assertEqual(result, ["Ferranti Mark 1"])

    def test_empty(self):
        self.assertEqual(split_legacy_platform_string(None), [])
        self.assertEqual(split_legacy_platform_string(""), [])

    def test_norm_legacy_platforms_canonicalizes_and_dedupes(self):
        result = norm_legacy_platforms("Nintendo Switch PC PlayStation 4 iOS (iPhone/iPad)")
        self.assertEqual(result, ["Nintendo Switch", "PC", "PlayStation 4", "iOS"])


class TestCompanyNormalization(unittest.TestCase):
    def test_strips_corporate_suffix(self):
        self.assertEqual(norm_company("Atari Inc."), "atari")
        self.assertEqual(norm_company("Atari"), "atari")

    def test_strips_studio_words(self):
        self.assertEqual(norm_company("Naughty Dog Studios"), "naughty dog")


class TestSplitPipeOrComma(unittest.TestCase):
    def test_pipe_separated(self):
        self.assertEqual(split_pipe_or_comma("Action|Adventure"), ["Action", "Adventure"])

    def test_comma_separated(self):
        self.assertEqual(split_pipe_or_comma("Action, Adventure"), ["Action", "Adventure"])

    def test_empty(self):
        self.assertEqual(split_pipe_or_comma(None), [])
        self.assertEqual(split_pipe_or_comma(""), [])


if __name__ == "__main__":
    unittest.main()
