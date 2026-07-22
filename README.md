# Welcome to #GamesNightViz - Press Start to Viz

A 124k-title video game masterlist (`GNV Masterlist.xlsx`, 4 sheets) built from a union of four independent data sources, coalesced around IGDB as the identity spine. This document explains where the data comes from, what assumptions and fixes shaped it, exactly which games get in and which don't, and what every column means.

[![PressStart dashboard preview](https://public.tableau.com/static/images/Ga/GamesNightViz-StarterKit2026Version/PressStart/1.png)](https://public.tableau.com/app/profile/louisyu/viz/GamesNightViz-StarterKit2026Version/PressStart)

**[Visit the Tableau Public dashboard](https://public.tableau.com/app/profile/louisyu/viz/GamesNightViz-StarterKit2026Version/PressStart)**

**[Visit the #GamesNightViz blog](https://gamesnightviz.webflow.io/)**

---

## 1. Data sources & methodology

Every source is a Python fetcher in `scripts/sources/`, writing into its own `stg_*` staging table in SQLite (`gnv.db`). Nothing talks to another source's table directly — all cross-source linking happens later, in a `crosswalk` table (`game_uid`, `source`, `source_id`, `status`, `confidence`, `method`).

| Source | Endpoint(s) | Auth | What it gives us |
|---|---|---|---|
| **IGDB** | `api.igdb.com/v4/games` (Twitch OAuth client-credentials) | Client ID/secret | The identity spine: title, release date, platforms, genres, developer/publisher, ESRB (age_ratings), Steam appid, Wikipedia URL, cover/trailer, `rating`/`aggregated_rating` (user/critic scores), `game_type` + `parent_game` (row-identity signal) |
| **Metacritic** | `backend.metacritic.com/composer/.../{slug}/web` (per-game detail) + `.../finder/...` (catalog browse, for discovery) | None (unofficial JSON backend) | Critic score + review count, user score + review count, must-play eligibility inputs, developer/publisher, genres, ESRB, thumbnail, synopsis |
| **Wikidata** | `query.wikidata.org/sparql` (bulk discovery, year-chunked) + `www.wikidata.org/w/api.php` `wbgetentities` (URL→QID resolution) | None | Publication date, Wikipedia article title, Steam appid (P1733) — used mainly as a corroboration/admission gate, not a rich data source |
| **Steam** | `store.steampowered.com/api/appdetails`, `/appreviews/{appid}`, `api.steampowered.com/IStoreService/GetAppList/v1` (full catalog enumeration) | None for appdetails/appreviews; API key for GetAppList | Developer/publisher, genres, platforms, header image, review count + sentiment label + positive/negative counts |
| **HowLongToBeat** | `howlongtobeatpy` (live title search) + a third-party Kaggle bulk CSV dump of HLTB's catalog | None | Average completion times (main/main+extra/completionist/all-styles), submission counts, co-op/multiplayer time |
| **Legacy Excel workbook** | — | — | Retired as of 2026-07-18 as the source of truth; its hand-vetted URL pairs (Metacritic/HLTB/Steam links a human had already verified) were salvaged into a `legacy_links` table and fed in as high-confidence (1.0) crosswalk seeds so that manual work wasn't thrown away |

Every fetcher is rate-limited (`scripts/config.toml [rate_limits]`, requests/sec) and resumable — a `fetched_at` timestamp per row means a killed run picks back up without re-fetching completed work. Several fetches (HLTB discovery, the Steam review backfill) support N concurrent worker threads, each with its own rate limiter, while a single thread performs all SQLite writes (sqlite3 connections aren't thread-safe).

---

## 2. Rules of admission (who gets a row at all)

The masterlist is a **union of four golden sets**, coalesced around IGDB as the spine rather than kept as four separate tables:

### 2a. The IGDB pool (the spine)

Every IGDB game whose `game_type` is one of `main_game, dlc_addon, expansion, standalone_expansion, episode, remake, remaster, expanded_game` enters a candidate pool. From there, **any one** of four gates admits it (`dlc_addon` is the exception — see below):

- **Metacritic gate** — a Metacritic page with a critic score OR a user score (either alone counts as real corroboration).
- **Wikidata gate** — a Wikipedia/Wikidata presence: IGDB's own Wikipedia link, a Wikidata entity sharing the same Steam appid (P1733), or a fuzzy title match. A wiki page anchors at most one pool row — a losing candidate (e.g. "Code Vein: Deluxe Edition" riding the base game's article) is marked `shared_page`, never a pass.
- **Steam gate** — ≥ `steam_min_reviews` (100) Steam user reviews, and Steam's own `type` isn't something disqualifying.
- **IGDB gate** — IGDB's own `rating` or `aggregated_rating` is non-null at all (no minimum review count — coverage only grows, since games that also clear another gate re-enter through it regardless).
- **DLC-only playtime gate** — `dlc_addon` never blanket-admits. It only passes via one of the gates above (same bar as everything else) or a corroborated HowLongToBeat estimate (≥2 hours "normally" playtime from ≥2 submissions — single-submission HLTB entries are noisy enough to be unreliable). A title containing a cosmetic keyword (`skin pack`, `soundtrack`, `emote pack`, …) is excluded regardless of any gate.

### 2b. Residual admission (games IGDB never surfaced at all)

A Metacritic/Wikidata/Steam entry with no IGDB candidate at all doesn't just disappear — it goes through a separate residual pipeline:

1. **Match against already-admitted games** (best-first assignment, not greedy first-claim — a earlier bug let the first source row to claim an IGDB candidate keep it forever even if a better-scoring row showed up later).
2. **Title heuristics** on the leftovers: cosmetic-keyword exclusion, bundle-keyword routing to human review (`trilogy`, `collection`, `anthology`, …), edition-suffix collapse, colon-prefix "port" review routing, date exclusions.
3. **Wide-year duplicate pass** — re-matches on title alone (year filter disabled, high bar) to catch console/PC release-date skew a normal ±1-year window would hide. Review-only, never auto-merges.
4. **Cross-residual clustering** — an indie game with a Metacritic page and a Steam page but no IGDB entry becomes **one** new row, not two.
5. Whatever survives becomes its own `games` row with `origin` set to `metacritic`/`wikidata`/`steam`.

### 2c. Row identity: keep / drop / collapse

Every candidate row (IGDB-admitted or residual) gets classified:

- **Drop** — IGDB categories that are never their own row (`bundle`, `mod`, `season`, `port`, `fork`, `pack`, `update`), or a Steam `type` that isn't a game, when there's no IGDB signal at all.
- **Collapse** — IGDB categories that represent an *edition* of something already in the masterlist (`expanded_game`, and any category whose `parent_game` points at an already-admitted row), or a title matching a known edition suffix (`game of the year edition`, `deluxe edition`, `director's cut`, …) once the base title is already present. A collapsed row isn't deleted — it stays in the database (`build_status='collapsed'`), just excluded from the export.
- **Keep** — everything else gets its own row and a GNV_ID.

A `human_review` table lets a manual duplicate/bad-admission decision permanently override the automated heuristic (see §3, "Duplicate-row cleanup") — it's checked first on every rebuild so a human call is never silently recomputed away.

**GNV_IDs are assigned in release-date order** at build time (`GNV_ID_00000001` = earliest game), the one step in the whole pipeline that isn't idempotent between builds — a rebuild can renumber IDs if new dates arrive (e.g. a Wikidata backfill giving a previously-undated game a real release date shifts its position).

---

## 3. Assumptions & data fixes made along the way

These are the deliberate design decisions and bugs found/fixed while building this masterlist — included so a future reviewer understands *why* the data looks the way it does, not just what it looks like.

- **Field coalescing precedence.** Where multiple sources have the same field, priority order is generally: existing/legacy value (if hand-seeded) → IGDB → Metacritic → Steam → Wikidata, with genre/platform/developer/publisher unioned across all available sources rather than picked from just one (a game can be tagged `Action|RPG` because IGDB said "Action" and Steam said "RPG").
- **Genre normalization.** Raw genre tags from IGDB/Metacritic/Steam are mapped onto a fixed 22-value canonical vocabulary (inherited from the original legacy workbook's `GENRE_MAIN` column) — e.g. Metacritic's "2D Fighting"/"3D Fighting" both become `Fighting`, "MMORPG" becomes `MMO`. Tags that aren't really genres (`Indie`, `Compilation`, `Early Access`, `Gore`) are dropped rather than forced into a bucket. The map was extended mid-build after finding 88 distinct unmapped tags silently dropping genre data for 6,680 games.
- **ESRB rating bug.** IGDB's `age_ratings` field lists *every* ratings organization (ESRB, PEGI, CERO, USK, GRAC, CLASS_IND, ACB) on one game — an early version of the pipeline JSON-dumped the whole array into `ESRB_RATING` whenever a game had no Metacritic rating but any IGDB rating entry at all, producing garbage like `[{"id": 100014, "organization": 3, "rating_category": 13}]` for CERO/PEGI-only games. Fixed by looking up IGDB's own `age_rating_categories` reference table, filtering to organization=ESRB only, and mapping to the letter grade (RP/EC/E/E10+/T/M/AO). Already-corrupted values that had leaked into the live table from the buggy version were scrubbed.
- **Popularity: independent per-metric source selection.** Critic score and user score are sourced *independently* — a game can show a Metacritic critic score alongside an IGDB user score on the same row, whichever source has the higher backing review count for that specific metric. Must-play is always sourced from Metacritic's own criteria (see below), never IGDB.
- **Must-play formula, derived not scraped.** Metacritic's "Must-Play" badge criteria (Metascore ≥ 90 AND ≥ 15 critic reviews) is applied directly from cached score/review-count data rather than re-fetching detail pages a second time — verified against 12 live games at every boundary condition (exactly 90, exactly 14 vs. 15 reviews) with a 100% match against the real badge before trusting it at scale.
- **A `count > 0` guard on review counts.** IGDB sometimes reports a non-null score with a review count of exactly 0 — that's not real data and is now excluded from both the popularity scores and must-play eligibility (previously inflated must-play-eligible counts by including these).
- **Steam Sentiment "N user reviews" normalization.** Steam's API doesn't assign a sentiment label below 10 total reviews — it returns literal text like `"3 user reviews"` instead. Normalized to `Mixed` (affected ~32% of Steam Sentiment rows before the fix).
- **Steam Sentiment positive/negative backfill.** ~23,000 rows had a sentiment label and total review count but no positive/negative split — they were fetched by an older version of the Steam appreviews parser, before positive/negative counts were captured. Backfilled via a targeted concurrent re-fetch (8 worker threads) rather than a full Steam re-crawl.
- **HowLongToBeat: tiered matching, not one-shot.** HLTB has no browse/list API, so linking is layered: (1) legacy hand-vetted URLs salvaged as seeds, (2) a third-party bulk Kaggle CSV dump matched locally by exact Steam-appid join then title+year fuzzy match (checks HLTB's *entire* catalog, not just live search's top-20 results), (3) live title search for anything the dump missed, (4) titles matching ≥0.95 similarity but failing only the release-year check are auto-promoted rather than left in manual review (a near-exact title match is far more likely to be a real match tripped up by inconsistent release-date metadata than a genuine mismatch), (5) the remaining genuinely ambiguous 0.80–0.95 band is exported to a CSV for a human accept/reject decision.
- **Wikidata staleness fix.** A one-time SPARQL sweep for games with no publication date (`pub_date IS NULL`) was never revisited — an entity that later gained a real date on Wikidata stayed stuck showing no date forever. Fixed with a small targeted recheck (batch just the already-NULL QIDs) rather than re-running the expensive full sweep.
- **Duplicate-row cleanup (union-of-four admission gap).** Found and fixed a real gap in the residual-admission cascade: a game already admitted via the IGDB spine could *also* get a second, mostly-empty row admitted later via the Wikidata residual path (the residual matcher runs against a snapshot of already-admitted games, so ordering/timing gaps let some slip through). 17 confirmed exact-title duplicates were collapsed into their fully-populated sibling; 2 further rows turned out to be Wikidata's entity for a manga/anime *franchise* rather than any specific game and were dropped entirely; 4 more were left as genuinely unresolvable (either the real title is too ambiguous to auto-pick, e.g. "Barbarian" matching 6 unrelated games across 4 decades, or their only IGDB counterpart had already been deliberately dropped by an earlier human review for the same reason) — later dropped by explicit decision.
- **Export-time orphan filter.** A game dropped/collapsed *after* its Popularity/Playtime/Steam Sentiment fact row was already written (the merge step only ever inserts/updates, never deletes) could leak into the workbook with a blank GNV_ID. Fixed by adding the same "must still be a kept row" filter the Game Details sheet already had to the other three sheets.

---

## 4. Coverage per pillar & what was discarded

**Funnel:** 127,647 total candidates considered → **123,979 kept** (their own row + GNV_ID) · 1,627 collapsed into a sibling · 2,041 dropped entirely.

**Collapse reasons:** 723 IGDB "expanded_game" editions · 467 title-based edition-suffix matches · 347 exact title+date collisions caught by residual clustering · 90 human-reviewed duplicates (73 from earlier review passes, 17 from the 2026-07-22 Wikidata-duplicate cleanup).

**Drop reasons:** 2,035 excluded as an ambiguous duplicate-title group with no single confident survivor (human-reviewed) · 6 Wikidata admissions that turned out not to be a specific game at all.

**Admission path (of the 123,979 kept rows):**

| Origin | Rows | % |
|---|---:|---:|
| IGDB pool (the spine) | 117,740 | 95.0% |
| Metacritic residual | 3,188 | 2.6% |
| Wikidata residual | 2,310 | 1.9% |
| Steam residual (Steam-only games) | 741 | 0.6% |

**Source link coverage (of 123,979 kept games):**

| Source | Games linked | % |
|---|---:|---:|
| IGDB | 117,740 | 95.0% |
| Wikidata | 103,276 | 83.3% |
| Steam | 88,030 | 71.0% |
| Metacritic | 78,275 | 63.1% |
| HowLongToBeat | 70,248 | 56.7% |

### GAME_DETAILS (123,979 rows)

| Field | Filled | % |
|---|---:|---:|
| GAME_TITLE | 123,979 | 100.0% |
| FIRST_RELEASED | 123,974 | 100.0% |
| PLATFORM_LIST | 115,701 | 93.3% |
| GENRE | 115,242 | 93.0% |
| GAME_SYNOPSIS | 119,783 | 96.6% |
| URL_IGDB / IGDB_ID | 117,740 | 95.0% |
| URL_STEAMID | 88,037 | 71.0% |
| URL_METACRITIC | 78,334 | 63.2% |
| URL_HLTB | 70,248 | 56.7% |
| URL_YOUTUBE | 42,938 | 34.6% |
| PUBLISHER | 65,238 | 52.6% |
| DEVELOPER | 64,116 | 51.7% |
| URL_WIKIPEDIA | 29,441 | 23.7% |
| ESRB_RATING | 33,898 | 27.3% |

Genre/platform gaps (~7%) are real sparsity — checked every null row against every linked source and found no unused data sitting uncoalesced. Developer/publisher/ESRB gaps are also genuine sparsity: the long tail of small/indie/mobile titles admitted through the discovery pipeline simply never had that metadata recorded by any of the four sources.

### POPULARITY (120,928 rows — every kept game with an IGDB or Metacritic link)

| Field | Filled | % |
|---|---:|---:|
| THUMBNAIL | 119,965 | 99.2% |
| MUSTPLAY_FLAG | 120,928 | 100.0% (263 true) |
| SCORE_META / NO_OF_CRITIC_REVIEWS | 20,891 | 17.3% |
| SCORE_USER / NO_OF_USER_REVIEWS | 21,561 | 17.8% |

Score source split: critic scores come from Metacritic 15,935 times vs. IGDB 4,956 times; user scores come from IGDB 21,560 times vs. Metacritic just once (IGDB's community rating pool is simply larger than Metacritic's user-review counts across this catalog). The low fill rate isn't a bug — 87.8% of IGDB-linked games have zero backing critic reviews on IGDB itself, and 69.5% of Metacritic-linked games have zero critic reviews there; most of the masterlist's long tail never received professional or substantial community review coverage.

### PLAYTIME (70,217 rows — every kept game with an accepted HowLongToBeat link)

| Field | Filled (of 70,217) | % |
|---|---:|---:|
| PLAYTIME_AVG (all styles) | 38,192 | 54.4% |
| PLAYTIME_MAIN | 31,815 | 45.3% |
| PLAYTIME_FULL (completionist) | 26,319 | 37.5% |
| PLAYTIME_EXTRA (main+extras) | 23,228 | 33.1% |
| PLAYTIME_COOP | 2,923 | 4.2% |
| PLAYTIME_MP | 2,070 | 2.9% |

Coverage against the whole masterlist is 56.6% (70,217 / 123,979) — this tracks the HLTB link rate exactly, not a separate gap. Within a linked game, not every playtime bucket is guaranteed either — some HLTB pages simply have no community submissions yet for a given category (rarest for co-op/multiplayer, which most games don't have at all).

### STEAM_SENTIMENT (82,825 rows — every kept game with an accepted Steam link and a review count)

| Field | Filled | % |
|---|---:|---:|
| STEAM_SENTIMENT / STEAM_REVIEWS | 82,825 | 100.0% |
| STEAM_POSITIVE_REVIEWS / STEAM_NEGATIVE_REVIEWS | 82,825 | 100.0% |

> The 2026-07-22 concurrent backfill (8 workers, 23,380 stale rows re-fetched, 0 errors/not-found) closed the positive/negative gap completely. Sentiment label distribution: Mixed 39,013 · Very Positive 14,087 · Positive 11,266 · Mostly Positive 9,075 · No user reviews 5,751 · Mostly Negative 2,073 · Overwhelmingly Positive 1,177 · Negative 298 · Very Negative 75 · Overwhelmingly Negative 10.

---

## 5. Data dictionary

### GAME_DETAILS

| Column | Description | Sample value |
|---|---|---|
| GNV_ID | Stable masterlist primary key, assigned in release-date order | `GNV_ID_00014816` |
| GAME_TITLE | Display title, edition suffixes stripped (e.g. "X: Deluxe Edition" → "X") | `Wizardry 8` |
| FIRST_RELEASED | Earliest release date across all linked sources | `2001-11-14` |
| IGDB_ID | IGDB's internal numeric game ID | `939` |
| URL_IGDB | Canonical IGDB game page | `https://www.igdb.com/games/wizardry-8` |
| URL_YOUTUBE | Trailer link (IGDB's linked video, if any) | `https://youtube.com/watch?v=fh5VsFm80dE` |
| URL_WIKIPEDIA | English Wikipedia article | `https://en.wikipedia.org/wiki/Wizardry_8` |
| URL_METACRITIC | Metacritic game page | `https://www.metacritic.com/game/wizardry-8/` |
| URL_HLTB | HowLongToBeat game page | `https://howlongtobeat.com/game/11228` |
| URL_STEAMID | Steam store page | `https://store.steampowered.com/app/245450` |
| GAME_SYNOPSIS | Longest non-trivial description across IGDB/Steam/Metacritic/legacy | `An epic fantasy RPG that picks up where "Wizardry 7" left off...` |
| ESRB_RATING | ESRB letter grade only (RP/EC/E/E10+/T/M/AO), Metacritic-first then IGDB | `T` |
| PLATFORM_LIST | Pipe-joined, deduplicated, union of every linked source's platform list | `PC\|Mac` |
| PLATFORM_COUNT | Count of distinct platforms in PLATFORM_LIST | `2` |
| DEVELOPER | Pipe-joined union of developer names across sources | `Sir-Tech Canada` |
| PUBLISHER | Pipe-joined union of publisher names across sources | `Nightdive Studios\|Sir-tech Software` |
| GENRE | Pipe-joined, canonicalized union of genre tags | `Adventure\|RPG` |

### POPULARITY

| Column | Description | Sample value |
|---|---|---|
| GNV_ID | Joins back to GAME_DETAILS | `GNV_ID_00010840` |
| THUMBNAIL | Cover/box-art image URL (Metacritic preferred, IGDB/Steam fallback) | `https://www.metacritic.com/a/img/catalog/provider/6/12/6-1-786-52.jpg` |
| MUSTPLAY_FLAG | True iff Metacritic score ≥ 90 AND ≥ 15 critic reviews | `TRUE` |
| SCORE_META | Critic score (0-100 scale), from whichever of Metacritic/IGDB has more critic reviews | `92` |
| NO_OF_CRITIC_REVIEWS | Backing critic review count for SCORE_META | `20` |
| SCORE_META_SOURCE | Which source SCORE_META came from: `metacritic` or `igdb` | `metacritic` |
| SCORE_USER | User/community score, from whichever source has more user reviews (note: IGDB's 0-100 scale is not the same as Metacritic's 0-10 scale — check SCORE_USER_SOURCE before comparing rows) | `8.6` |
| NO_OF_USER_REVIEWS | Backing user review count for SCORE_USER | `192` |
| SCORE_USER_SOURCE | Which source SCORE_USER came from: `metacritic` or `igdb` | `igdb` |

### PLAYTIME

| Column | Description | Sample value |
|---|---|---|
| GNV_ID | Joins back to GAME_DETAILS | `GNV_ID_00000013` |
| PLAYTIME_MAIN | Avg. hours to finish the main story only | `10.0` |
| PLAYTIME_MAIN_COUNT | Submissions backing PLAYTIME_MAIN | `1` |
| PLAYTIME_EXTRA | Avg. hours for main story + extra/side content | `12.0` |
| PLAYTIME_EXTRA_COUNT | Submissions backing PLAYTIME_EXTRA | `1` |
| PLAYTIME_FULL | Avg. hours for 100%/completionist play | `23.82` |
| PLAYTIME_FULL_COUNT | Submissions backing PLAYTIME_FULL | `7` |
| PLAYTIME_AVG | Avg. hours across all play styles combined | `20.15` |
| PLAYTIME_AVG_COUNT | Submissions backing PLAYTIME_AVG | `9` |
| PLAYTIME_COOP | Avg. hours of co-op play, where tracked | `0.08` |
| PLAYTIME_COOP_COUNT | Submissions backing PLAYTIME_COOP | `1` |
| PLAYTIME_MP | Avg. hours of competitive multiplayer, where tracked | `0.06` |
| PLAYTIME_MP_COUNT | Submissions backing PLAYTIME_MP | `2` |

### STEAM_SENTIMENT

| Column | Description | Sample value |
|---|---|---|
| GNV_ID | Joins back to GAME_DETAILS | `GNV_ID_00123979` |
| STEAM_SENTIMENT | Steam's review-summary label (`Overwhelming Positive` … `Overwhelming Negative`, or `Mixed` for the sub-10-review cases Steam itself doesn't label) | `Very Positive` |
| STEAM_REVIEWS | Total Steam review count | `292` |
| STEAM_POSITIVE_REVIEWS | Positive review count | `248` |
| STEAM_NEGATIVE_REVIEWS | Negative review count | `44` |
