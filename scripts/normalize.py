"""Pure normalization helpers used by matching, build, and merge.

Everything here is a pure function over strings/lists — no I/O, no DB access —
so it can be unit tested in isolation and reused identically across the
matching engine, the golden-set build, and the quarterly refresh.
"""

from __future__ import annotations

import re
import unicodedata

# ---------------------------------------------------------------------------
# Title normalization
# ---------------------------------------------------------------------------

_TM_CHARS = "™®©"  # ™ ® ©
_APOSTROPHE_RE = re.compile(r"['’‘`]")  # ' ’ ‘ `
_PUNCT_RE = re.compile(r"[^\w\s]", re.UNICODE)
_WS_RE = re.compile(r"\s+")
_LEADING_THE_RE = re.compile(r"^the\s+")

# Strict roman-numeral grammar (rejects malformed strings like "IIII").
_ROMAN_GRAMMAR_RE = re.compile(
    r"^M{0,4}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$"
)
_ROMAN_ONLY_CHARS_RE = re.compile(r"^[MDCLXVI]+$")

# Grammatically-valid roman strings that are also common English words/tokens
# (e.g. "MIX" parses as M + IX = 1009). Left un-converted.
_ROMAN_STOPLIST = {"mix", "liv", "dix"}

_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def strip_diacritics(s: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c)
    )


def _is_convertible_roman(token: str) -> bool:
    if len(token) < 2:
        return False
    upper = token.upper()
    if upper.lower() in _ROMAN_STOPLIST:
        return False
    if not _ROMAN_ONLY_CHARS_RE.match(upper):
        return False
    return bool(_ROMAN_GRAMMAR_RE.match(upper))


def _roman_to_int(token: str) -> int:
    upper = token.upper()
    total = 0
    prev = 0
    for ch in reversed(upper):
        val = _ROMAN_VALUES[ch]
        if val < prev:
            total -= val
        else:
            total += val
            prev = val
    return total


def convert_roman_numerals(text: str) -> str:
    """Convert standalone roman-numeral tokens to arabic digits.

    Operates one direction only (roman -> arabic) so both sides of a match
    land on the same key, e.g. "Final Fantasy VII" -> "Final Fantasy 7".
    """
    tokens = text.split(" ")
    out = []
    for tok in tokens:
        if _is_convertible_roman(tok):
            out.append(str(_roman_to_int(tok)))
        else:
            out.append(tok)
    return " ".join(out)


def norm_title(s: str | None) -> str:
    """Casefold, strip diacritics/trademark marks/punctuation, drop leading 'the'."""
    if not s:
        return ""
    for ch in _TM_CHARS:
        s = s.replace(ch, "")
    s = strip_diacritics(s)
    s = s.replace("&", " and ")
    s = _APOSTROPHE_RE.sub("", s)
    s = s.casefold()
    s = _PUNCT_RE.sub(" ", s)
    s = _WS_RE.sub(" ", s).strip()
    s = _LEADING_THE_RE.sub("", s)
    s = convert_roman_numerals(s)
    return s


def strip_edition_suffix(norm_title_str: str, suffixes: list[str]) -> tuple[str, str | None]:
    """Strip a configured edition suffix from an already-`norm_title`'d string.

    Returns (stripped_title, matched_suffix_display_or_None). Longest suffixes
    are tried first so e.g. "goty edition" wins over the shorter "goty".
    """
    ordered = sorted(suffixes, key=len, reverse=True)
    for suffix in ordered:
        suffix_norm = norm_title(suffix)
        if not suffix_norm:
            continue
        pattern = r"(?:^|\s)" + re.escape(suffix_norm) + r"$"
        m = re.search(pattern, norm_title_str)
        if m:
            stripped = norm_title_str[: m.start()].strip()
            if stripped:
                return stripped, suffix
    return norm_title_str, None


def title_keys(title: str, edition_suffixes: list[str]) -> tuple[str, str, str | None]:
    """Return (norm_key, edition_stripped_key, matched_edition_suffix)."""
    norm_key = norm_title(title)
    edition_stripped_key, matched = strip_edition_suffix(norm_key, edition_suffixes)
    return norm_key, edition_stripped_key, matched


# ---------------------------------------------------------------------------
# Platform normalization
# ---------------------------------------------------------------------------

# Canonical platform names the pipeline standardizes on. Extended as new
# sources (Steam, IGDB) surface additional vocab in later phases.
_PLATFORM_ALIASES: dict[str, str] = {
    "pc": "PC",
    "windows": "PC",
    "microsoft windows": "PC",
    "pc (microsoft windows)": "PC",  # IGDB's platform name for PC
    "win": "PC",
    "ibm pc": "PC",
    "ms-dos": "PC",
    "msdos": "PC",
    "dos": "PC",
    "mac": "Mac",
    "macintosh": "Mac",
    "mac os": "Mac",
    "mac os x": "Mac",
    "macos": "Mac",
    "os x": "Mac",
    "linux": "Linux",
    "nintendo switch 2": "Nintendo Switch 2",
    "nintendo switch": "Nintendo Switch",
    "switch": "Nintendo Switch",
    "nsw": "Nintendo Switch",
    "ns": "Nintendo Switch",
    "playstation": "PlayStation",
    "ps1": "PlayStation",
    "ps2": "PlayStation 2",
    "ps3": "PlayStation 3",
    "ps4": "PlayStation 4",
    "ps5": "PlayStation 5",
    "playstation 4": "PlayStation 4",
    "playstation 5": "PlayStation 5",
    "playstation vita": "PlayStation Vita",
    "ps vita": "PlayStation Vita",
    "psp": "PSP",
    "ps portable": "PSP",
    "playstation portable": "PSP",
    "xbox": "Xbox",
    "xbox 360": "Xbox 360",
    "xbox one": "Xbox One",
    "xbox series x": "Xbox Series X/S",
    "xbox series x/s": "Xbox Series X/S",
    "xbox series s": "Xbox Series X/S",
    "xsx": "Xbox Series X/S",
    "xsx/s": "Xbox Series X/S",
    "xbo": "Xbox One",
    "s": "Xbox Series X/S",  # IGDB's platforms field lists Xbox Series S as bare "S"
    "arcade": "Arcade",
    "mobile phone": "Mobile",
    "mobile": "Mobile",
    "ios (iphone/ipad)": "iOS",
    "ios": "iOS",
    "android": "Android",
    "ds": "Nintendo DS",
    "nintendo ds": "Nintendo DS",
    "3ds": "Nintendo 3DS",
    "nintendo 3ds": "Nintendo 3DS",
    "snes": "SNES",
    "super nes": "SNES",
    "super nintendo": "SNES",
    "super nintendo entertainment system": "SNES",
    "super famicom": "SNES",
    "nes": "NES",
    "famicom": "NES",
    "family computer": "NES",
    "nintendo entertainment system": "NES",
    "gamecube": "GameCube",
    "nintendo gamecube": "GameCube",
    "genesis": "Genesis",
    "sega genesis": "Genesis",
    "mega drive": "Genesis",
    "sega mega drive/genesis": "Genesis",
    "saturn": "Saturn",
    "sega saturn": "Saturn",
    "game gear": "Game Gear",
    "sega game gear": "Game Gear",
    "master system": "Master System",
    "sega master system/mark iii": "Master System",
    "sega cd": "Sega CD",
    "sega 32x": "Sega 32X",
    "turbografx-16": "TurboGrafx-16",
    "pc engine": "TurboGrafx-16",
    "turbografx-16/pc engine": "TurboGrafx-16",
    "meta quest": "Meta Quest",
    "quest": "Meta Quest",
    "oculus quest": "Meta Quest",
    "google stadia": "Google Stadia",
    "stadia": "Google Stadia",
}


# Known platform display names, used to greedily tokenize PLATFORM_LONG
# strings that have no delimiter at all (~89% of the legacy dataset's
# non-null values — multi-word platform names simply space-joined, e.g.
# "PlayStation 4 Xbox One Nintendo Switch"). Longest names are tried first
# so e.g. "Xbox Series X/S" wins over the shorter "Xbox".
_KNOWN_PLATFORM_NAMES = [
    "iOS (iPhone/iPad)",
    "Xbox Series X/S",
    "Xbox Series X",
    "Xbox Series S",
    "Xbox 360",
    "Xbox One",
    "PlayStation Vita",
    "PlayStation 5",
    "PlayStation 4",
    "PlayStation 3",
    "PlayStation 2",
    "PlayStation",
    "PS Vita",
    "PSP",
    "Nintendo Switch 2",
    "Nintendo Switch",
    "Nintendo 64",
    "Nintendo Entertainment System",
    "Wii U",
    "Wii",
    "GameCube",
    "Game Boy Advance",
    "Game Boy Color",
    "Game Boy",
    "Virtual Boy",
    "3DS",
    "DS",
    "NES",
    "SNES",
    "Sega Genesis",
    "Genesis",
    "Sega CD",
    "Sega 32X",
    "Sega Saturn",
    "Saturn",
    "Dreamcast",
    "Master System",
    "Game Gear",
    "Atari 2600",
    "Atari 5200",
    "Atari 7800",
    "Atari 8-bit",
    "Atari Lynx",
    "Atari ST",
    "Commodore 64",
    "Amiga",
    "Amstrad CPC",
    "ZX Spectrum",
    "MSX",
    "MS-DOS",
    "TI-99/4A",
    "BBC Micro",
    "Apple IIGS",
    "Apple II",
    "ColecoVision",
    "Intellivision",
    "Vectrex",
    "3DO",
    "NeoGeo",
    "TurboGrafx-16",
    "PC Engine",
    "Arcade",
    "Mobile",
    "Xbox",
    "PC",
    "Mac",
    "Linux",
    "iOS",
    "Android",
    "Microsoft Windows",
    "Windows",
    "IBM PC",
    "Nintendo DS",
    "Nintendo 3DS",
    "PS Portable",
    "Mac OS X",
    "Mac OS",
    "macOS",
    "OS X",
    "Super NES",
    "Super Nintendo",
    "Meta Quest",
    "Google Stadia",
    "Famicom Disk System",
    "Famicom",
    "FM Towns",
    "Sharp X1",
    "Windows 95",
    "Ferranti Mark 1",
    "Bertie the Brain",
    "DuMont Lab Oscilloscope Type 304-A",
]
_KNOWN_PLATFORM_NAMES.sort(key=len, reverse=True)


def _greedy_tokenize_platforms(raw: str) -> list[str]:
    """Best-effort split of a delimiter-less platform string using the known
    vocabulary above. Any unrecognized stretch degrades to whitespace-split
    fragments rather than swallowing the whole string as one bogus token."""
    tokens: list[str] = []
    text = raw.strip()
    while text:
        matched = None
        for name in _KNOWN_PLATFORM_NAMES:
            if text[: len(name)].casefold() == name.casefold():
                remainder = text[len(name) :]
                if remainder == "" or remainder[0].isspace():
                    matched = name
                    break
        if matched:
            tokens.append(matched)
            text = text[len(matched) :].lstrip()
        else:
            # Fall back to a single whitespace-delimited word so an unknown
            # platform name doesn't silently absorb the rest of the string.
            parts = text.split(None, 1)
            tokens.append(parts[0])
            text = parts[1] if len(parts) > 1 else ""
    return tokens


def norm_platform_token(token: str) -> str:
    """Map one raw platform token to a canonical display name.

    Unrecognized tokens are returned title-cased and stripped, unchanged —
    the alias map grows as new sources are integrated rather than dropping
    unknown platforms silently.
    """
    cleaned = _WS_RE.sub(" ", token.strip())
    key = cleaned.casefold()
    if key in _PLATFORM_ALIASES:
        return _PLATFORM_ALIASES[key]
    return cleaned


def split_platform_list(raw: str | None, sep: str = ",") -> list[str]:
    if not raw:
        return []
    return [p.strip() for p in raw.split(sep) if p.strip()]


def split_legacy_platform_string(raw: str | None) -> list[str]:
    """Split a legacy PLATFORM_LONG value, which is comma-separated in
    ~11% of rows but simply space-joined multi-word platform names with
    no delimiter at all in the rest (e.g. "PlayStation 4 Xbox One") — a
    plain whitespace split would wrongly fragment "PlayStation 4" into
    two tokens, so the no-comma case uses vocabulary-based greedy
    tokenization instead. Only used for this one legacy field; other
    sources (IGDB, Steam, ...) already emit one clean delimiter."""
    if not raw:
        return []
    if "," in raw:
        return split_platform_list(raw, sep=",")
    return _greedy_tokenize_platforms(raw)


def norm_platforms(raw: str | None, sep: str = ",") -> list[str]:
    """Parse + canonicalize a raw platform string into a deduped, ordered list."""
    seen: dict[str, None] = {}
    for token in split_platform_list(raw, sep=sep):
        canon = norm_platform_token(token)
        seen.setdefault(canon, None)
    return list(seen.keys())


def norm_legacy_platforms(raw: str | None) -> list[str]:
    """Same as `norm_platforms`, but for legacy PLATFORM_LONG values that may
    have no delimiter at all (see `split_legacy_platform_string`)."""
    seen: dict[str, None] = {}
    for token in split_legacy_platform_string(raw):
        canon = norm_platform_token(token)
        seen.setdefault(canon, None)
    return list(seen.keys())


# ---------------------------------------------------------------------------
# Company (developer/publisher) normalization — for similarity scoring only
# ---------------------------------------------------------------------------

_COMPANY_SUFFIXES = {
    "inc",
    "incorporated",
    "ltd",
    "limited",
    "llc",
    "co",
    "corp",
    "corporation",
    "entertainment",
    "games",
    "interactive",
    "studios",
    "studio",
    "software",
}


def norm_company(s: str | None) -> str:
    """Casefold + strip common corporate suffix tokens, for similarity only.

    Never used for display — only to compare e.g. "Atari Inc." with "Atari".
    """
    if not s:
        return ""
    base = norm_title(s)
    tokens = [t for t in base.split(" ") if t and t not in _COMPANY_SUFFIXES]
    return " ".join(tokens)


# ---------------------------------------------------------------------------
# Genre normalization
# ---------------------------------------------------------------------------


def norm_genre_token(s: str) -> str:
    return _WS_RE.sub(" ", s.strip()).title()


# Canonical genre vocabulary = the 22 distinct values already in the legacy
# GENRE_MAIN column (an established taxonomy, not invented here). IGDB and
# Metacritic genre tags are mapped onto it; a token mapping to None (Indie,
# Compilation, Application) isn't a genre and is dropped from consensus
# rather than forced into an ill-fitting bucket.
CANONICAL_GENRES = [
    "Casual", "Simulation", "Adventure", "Platformer", "Action", "Shooter",
    "Action-adventure", "RPG", "Sports", "Action RPG", "FPS",
    "Real-time Strategy", "Tactical role-playing", "Fighting", "Survival",
    "Puzzle", "Racing", "Strategy", "Party", "MMO", "Battle Royale", "Stealth",
]

_GENRE_MAP: dict[str, str | None] = {
    # IGDB genre tags
    "adventure": "Adventure",
    "arcade": "Action",
    "card & board game": "Casual",
    "fighting": "Fighting",
    "hack and slash/beat 'em up": "Action",
    "indie": None,
    "moba": "Real-time Strategy",
    "music": "Party",
    "pinball": "Casual",
    "platform": "Platformer",
    "point-and-click": "Adventure",
    "puzzle": "Puzzle",
    "quiz/trivia": "Party",
    "racing": "Racing",
    "real time strategy (rts)": "Real-time Strategy",
    "role-playing (rpg)": "RPG",
    "shooter": "Shooter",
    "simulator": "Simulation",
    "sport": "Sports",
    "strategy": "Strategy",
    "tactical": "Tactical role-playing",
    "turn-based strategy (tbs)": "Strategy",
    "visual novel": "Adventure",
    # Metacritic genre tags
    "2d beat-'em-up": "Action",
    "2d platformer": "Platformer",
    "3d beat-'em-up": "Action",
    "3d platformer": "Platformer",
    "action": "Action",
    "action adventure": "Action-adventure",
    "action puzzle": "Puzzle",
    "action rpg": "Action RPG",
    "aircraft combat sim": "Simulation",
    "application": None,
    "auto racing": "Racing",
    "auto racing sim": "Racing",
    "command rts": "Real-time Strategy",
    "compilation": None,
    "fps": "FPS",
    "first-person adventure": "Adventure",
    "golf": "Sports",
    "hockey": "Sports",
    "horizontal shoot-'em-up": "Shooter",
    "jrpg": "RPG",
    "management": "Simulation",
    "matching puzzle": "Puzzle",
    "metroidvania": "Action-adventure",
    "open-world action": "Action",
    "party": "Party",
    "point-and-click ": "Adventure",
    "real-time strategy": "Real-time Strategy",
    "rhythm": "Party",
    "skiing": "Sports",
    "soccer sim": "Sports",
    "sports": "Sports",
    "strategy": "Strategy",
    "survival": "Survival",
    "third person shooter": "Shooter",
    "third-person adventure": "Adventure",
    "top-down shoot-'em-up": "Shooter",
    "vehicle combat sim": "Simulation",
    "vertical shoot-'em-up": "Shooter",
    "visual novel": "Adventure",
    # Steam genre tags + more Metacritic sub-genre tags not covered above --
    # surveyed 2026-07-22 against every genre token actually present in
    # stg_igdb/stg_metacritic/stg_steam (88 distinct unmapped tokens, 6,680
    # kept games with real genre data that was silently dropped because none
    # of their tokens matched _GENRE_MAP).
    "2d fighting": "Fighting",
    "3d fighting": "Fighting",
    "4x strategy": "Strategy",
    "aircraft sim": "Simulation",
    "arcade racing": "Racing",
    "artillery": "Strategy",
    "athletics": "Sports",
    "baseball": "Sports",
    "baseball sim": "Sports",
    "basketball": "Sports",
    "basketball sim": "Sports",
    "billiards": "Sports",
    "biking": "Sports",
    "board": "Casual",
    "bowling": "Sports",
    "card battle": "Casual",
    "combat sport": "Sports",
    "cricket": "Sports",
    "dancing": "Party",
    "defense": "Strategy",
    "exercise": "Sports",
    "fishing": "Sports",
    "football": "Sports",
    "football sim": "Sports",
    "free to play": None,
    "future racing": "Racing",
    "future sport": "Sports",
    "golf sim": "Sports",
    "hidden object": "Puzzle",
    "hockey sim": "Sports",
    "horse racing": "Racing",
    "hunting": "Sports",
    "individual sports": "Sports",
    "light gun": "Shooter",
    "linear action adventure": "Action-adventure",
    "logic puzzle": "Puzzle",
    "marine combat sim": "Simulation",
    "marine sim": "Simulation",
    "massively multiplayer": "MMO",
    "mmorpg": "MMO",
    "racing sim": "Racing",
    "rail shooter": "Shooter",
    "real-time tactics": "Real-time Strategy",
    "roguelike": "Action",
    "sandbox": "Simulation",
    "skating": "Sports",
    "soccer": "Sports",
    "soccer management": "Sports",
    "space combat sim": "Simulation",
    "space sim": "Simulation",
    "stacking puzzle": "Puzzle",
    "surfing": "Sports",
    "tactical fps": "FPS",
    "tactical third person shooter": "Shooter",
    "team sports": "Sports",
    "tennis": "Sports",
    "text adventure": "Adventure",
    "train sim": "Simulation",
    "trainer rpg": "RPG",
    "trivia": "Party",
    "turn-based strategy": "Strategy",
    "turn-based tactics": "Strategy",
    "tycoon": "Simulation",
    "vehicle sim": "Simulation",
    "virtual career": "Simulation",
    "virtual life": "Simulation",
    "virtual pet": "Simulation",
    "volleyball": "Sports",
    "western rpg": "RPG",
    "wrestling": "Sports",
    # Not real genres -- non-genre catalog/business/content tags, correctly
    # excluded rather than forced into a bucket.
    "console": None,
    "demo disc": None,
    "design & illustration": None,
    "audio production": None,
    "early access": None,
    "edutainment": None,
    "education": None,
    "gore": None,
    "hardware": None,
    "miscellaneous": None,
    "utilities": None,
    "violent": None,
    # Legacy GENRE_MAIN values map to themselves (already canonical)
    **{g.casefold(): g for g in CANONICAL_GENRES},
}


def map_to_canonical_genre(raw: str) -> str | None:
    """Map a raw genre tag from any source onto the canonical vocabulary.
    Returns None for tags that aren't really genres (Indie, Compilation, ...)
    or are simply unrecognized — those are excluded from consensus rather
    than forced into a bucket."""
    if not raw:
        return None
    return _GENRE_MAP.get(raw.strip().casefold())


def split_pipe_or_comma(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[|,]", raw)
    return [p.strip() for p in parts if p.strip()]
