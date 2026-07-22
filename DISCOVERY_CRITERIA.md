# GNV Masterlist — Discovery Criteria & Decisions

> Reference document: what gets a row in the golden set, why, and the decisions behind it. Companion to [PLAN.md](archive/PLAN.md) (the build design) — this doc is the "why does game X appear/not appear" answer. Snapshot as of 2026-07-19 (post gate-tuning pass), pool size 334,085 / eligible 49,254. Regenerate the numbers by re-running `scripts discover gates` + `scripts discover report`; the criteria themselves are stable until next revised.

## 1. Overview

The golden set is built **from scratch from IGDB** (not seeded from the old hand-curated Excel — see §8). Every candidate row starts as an IGDB game; two filters then decide what actually gets in:

1. **Row-identity filter** — is this even a "game" in the sense we want a row for (not a bundle, not a port, not a mod)?
2. **Quality gate** — does this game have *any* external corroboration that it's a real, notable release (a Metacritic score, a Wikipedia/Wikidata entry, meaningful Steam traction, IGDB's own rating traction, or — for DLC specifically — a substantial, corroborated playtime)?

## 2. Row-identity filter: what enters the candidate pool

IGDB tags every entry with a `category`. Eight categories enter the pool (expanded 2026-07-19 — see §8):

| Code | Category | In pool? |
|---|---|---|
| 0 | `main_game` | ✅ |
| 1 | `dlc_addon` | ✅ **conditionally** — only admitted via its own quality gate or a corroborated time-to-beat estimate; never blanket-included (§4e) |
| 2 | `expansion` | ✅ (added 2026-07-19 — e.g. "Warcraft III: The Frozen Throne" is substantial, standalone content) |
| 4 | `standalone_expansion` | ✅ |
| 6 | `episode` | ✅ (added 2026-07-19 — e.g. each Telltale chapter tells part of the whole story) |
| 8 | `remake` | ✅ |
| 9 | `remaster` | ✅ |
| 10 | `expanded_game` | ✅ |
| 3 | `bundle` | ❌ excluded |
| 5 | `mod` | ❌ excluded |
| 7 | `season` | ❌ excluded |
| 11 | `port` | ❌ excluded from the pool (collapses into its base game later at `build`, doesn't get its own row) |
| 12 | `fork` | ❌ excluded |
| 13 | `pack` | ❌ excluded |
| 14 | `update` | ❌ excluded |

This filter takes IGDB's 369,995 total titles down to **334,085** candidates. Config: `[discovery] igdb_categories` in `config.toml`.

**Important**: `dlc_addon` joining the pool does *not* mean "all DLC is in." Every dlc_addon row still has to independently clear the same admission bar as everything else (§4e) — of 17,508 dlc_addon pool candidates, only 1,031 (6%) are eligible.

**20 examples of category-excluded titles** (categories that remain fully excluded, 2–3 per category, most popular by IGDB rating count):

| Category | Title | Release date |
|---|---|---|
| bundle | Mass Effect Trilogy | 2012-11-06 |
| bundle | The Witcher 3: Wild Hunt – Game of the Year Edition | 2016-08-29 |
| bundle | Portal (2007) + Portal 2 bundle-style listing | — |
| mod | S.T.A.L.K.E.R. G.A.M.M.A. | 2018-05-11 |
| mod | S.T.A.L.K.E.R.: Anomaly | 2018-05-11 |
| season | Championship Manager: Season 03/04 | 2003-11-21 |
| season | Championship Manager: Season 99/00 | 1999-12-31 |
| port | Rayman Legends | 2013-08-30 |
| port | Super Mario Bros. 2 | 1988-10-09 |
| port | Half-Life: Source | 2004 |
| fork | Predecessor | 2024-08-20 |
| fork | APB Reloaded | 2011-12-07 |
| pack | The Sims 3: High-End Loft Stuff | 2010-02-02 |
| pack | The Sims 3: Outdoor Living Stuff | 2011-02-01 |
| pack | Dynasty Warriors 8: Xtreme Legends – Powerful Weapon Pack | — |
| update | FTL: Advanced Edition | 2014-04-03 |
| update | Sekiro: Shadows Die Twice – Game of the Year Edition | 2020-10-28 |
| update | The Sims 4: Legacy Edition | 2019 |
| bundle | GTA: The Trilogy – The Definitive Edition | — |
| mod | Doom: The Golden Souls | — |

Note: these aren't "lost" — GOTY/Definitive editions, ports, and standalone expansions still influence the base game's row (platform list, "Also released as:" synopsis suffix) once `build` runs; they just don't get a *separate* row of their own.

## 3. The admission quality gate

A game is admitted if it passes **at least one** of five independent gates (any one suffices) — except `dlc_addon`, which has an extra bar layered on top (§4e):

> **Metacritic score (critic OR user)** OR **Wikipedia/Wikidata entry** OR **≥100 Steam user reviews** OR **IGDB's own rating_count/aggregated_rating_count ≥5** OR **(dlc_addon only) a corroborated ≥2hr time-to-beat estimate**

Rationale: IGDB's raw catalog includes a large volume of mobile/itch.io/asset-flip/shovelware titles that were never reviewed, never wrote up on Wikipedia, and never got Steam traction. The gate is a notability filter, not a curation of "good" games — a poorly-reviewed game with a Metacritic score still passes; an unremarked-upon game does not, regardless of quality.

Result: **49,254 / 334,085 (15%) pass at least one gate.**

## 4a. Gate 1 — Metacritic (critic score OR user score)

**Rule** (loosened 2026-07-19 — see §8): the game must be linked to a Metacritic page with **either** a critic score **or** a user score. Requiring both (the original rule) wrongly excluded real, played games like "Meccha Chameleon" that have user reviews but Metacritic never assembled an aggregate critic score for. Merely appearing in Metacritic's catalog with *neither* score present still doesn't count — Metacritic tracks far more games than it ever scores at all (see §7).

**How the link is made**: (a) a hand-vetted link salvaged from the legacy Excel (confidence 1.0), or (b) a fuzzy title+year match against Metacritic's full enumerated catalog (162,830 rows), auto-accepted at ≥0.92 confidence.

**Result**: 18,934 games pass this gate.

**20 examples — high critic score** (unchanged top end from before the loosening):

| Title | Year | Score | Critic reviews |
|---|---|---|---|
| Super Mario Galaxy 2 | 2010 | 98 | 87 |
| Grand Theft Auto IV | 2008 | 98 | 86 |
| SoulCalibur | 1998 | 98 | 24 |
| Super Mario Odyssey | 2017 | 97 | 124 |
| The Legend of Zelda: Breath of the Wild | 2017 | 97 | 117 |
| Red Dead Redemption 2 | 2018 | 97 | 109 |
| Super Mario Galaxy | 2007 | 97 | 73 |
| Metroid Prime | 2002 | 97 | 70 |
| Halo: Combat Evolved | 2001 | 97 | 68 |
| Grand Theft Auto V: Special Edition | 2013 | 97 | 66 |
| The Legend of Zelda: Tears of the Kingdom | 2023 | 96 | 156 |
| Baldur's Gate III | 2023 | 96 | 119 |
| Uncharted 2: Among Thieves | 2009 | 96 | 105 |
| Elden Ring | 2022 | 96 | 93 |
| The Elder Scrolls V: Skyrim | 2011 | 96 | 89 |

**New — 10 examples that only pass because of the user-score loosening** (no critic score exists, user score does):

| Title | Year | User score | Metacritic page |
|---|---|---|---|
| Iggy's Reckin' Balls | 1998 | 10.0 | metacritic.com/game/iggys-reckin-balls |
| Doshin the Giant | 2002 | 10.0 | metacritic.com/game/doshin-the-giant |
| Meccha Chameleon | 2019 | 7.8 | metacritic.com/game/meccha-chameleon (the case that prompted this change) |
| Chameleon Twist 2 | 1998 | 10.0 | metacritic.com/game/chameleon-twist-2 |
| Xia-Xia | 2012 | 10.0 | metacritic.com/game/xia-xia |
| Arthur! Ready to Race | 2000 | 10.0 | metacritic.com/game/arthur-ready-to-race |
| Submachine: Legacy | 2023 | 10.0 | metacritic.com/game/submachine-legacy |
| Urban Lockdown | 2018 | 10.0 | metacritic.com/game/urban-lockdown |
| Square Rounds | 2022 | 10.0 | metacritic.com/game/square-rounds |
| Living World Racing | 2006 | 10.0 | metacritic.com/game/living-world-racing |

## 4b. Gate 2 — Wikidata / Wikipedia

**Rule** (unchanged): the game has a Wikipedia article, established via any of: IGDB's own Wikipedia link, a Wikidata entity sharing the same Steam appid (property P1733), an enwiki-sitelink title match, or a fuzzy title+year match against Wikidata's full SPARQL-queried catalog (19,224 entities).

**Result**: 31,363 games pass this gate (17,361 via Wikidata/Wikipedia alone with no other gate — still the single largest source).

**20 examples** (highest IGDB popularity — unchanged by this session's tuning):

| Title | Year | Wikipedia |
|---|---|---|
| Grand Theft Auto V | 2013 | en.wikipedia.org/wiki/Grand_Theft_Auto_V |
| The Witcher 3: Wild Hunt | 2015 | en.wikipedia.org/wiki/The_Witcher_3:_Wild_Hunt |
| Portal 2 | 2011 | en.wikipedia.org/wiki/Portal_2 |
| The Elder Scrolls V: Skyrim | 2011 | en.wikipedia.org/wiki/The_Elder_Scrolls_V:_Skyrim |
| Grand Theft Auto: San Andreas | 2004 | en.wikipedia.org/wiki/Grand_Theft_Auto:_San_Andreas |
| Portal | 2007 | en.wikipedia.org/wiki/Portal_(video_game) |
| Red Dead Redemption 2 | 2018 | en.wikipedia.org/wiki/Red_Dead_Redemption_2 |
| The Last of Us | 2013 | en.wikipedia.org/wiki/The_Last_of_Us |
| God of War (2018) | 2018 | en.wikipedia.org/wiki/God_of_War_(2018_video_game) |
| Half-Life 2 | 2004 | en.wikipedia.org/wiki/Half-Life_2 |
| BioShock | 2007 | en.wikipedia.org/wiki/BioShock |
| Assassin's Creed II | 2009 | en.wikipedia.org/wiki/Assassin's_Creed_II |
| Grand Theft Auto: Vice City | 2002 | en.wikipedia.org/wiki/Grand_Theft_Auto:_Vice_City |
| Half-Life | 1998 | en.wikipedia.org/wiki/Half-Life_(video_game) |
| Mass Effect 2 | 2010 | en.wikipedia.org/wiki/Mass_Effect_2 |
| BioShock Infinite | 2013 | en.wikipedia.org/wiki/BioShock_Infinite |
| Batman: Arkham City | 2011 | en.wikipedia.org/wiki/Batman:_Arkham_City |
| Uncharted 4: A Thief's End | 2016 | en.wikipedia.org/wiki/Uncharted_4:_A_Thief's_End |
| Batman: Arkham Asylum | 2009 | en.wikipedia.org/wiki/Batman:_Arkham_Asylum |
| Dispatch: Episode 1 – Pivot | 2025 | (new: an `episode` category example now in-pool) |

## 4c. Gate 3 — Steam (≥100 user reviews, loosened from ≥500)

**Rule** (loosened 2026-07-19 — see §8): the game's Steam appid (propagated deterministically from IGDB's own `external_games` field) has at least **100** total user reviews. Threshold sensitivity was checked before changing it: at ≥500, only 1,962 games cleared the bar; ≥300 added 957 more; ≥200 added another 943; ≥100 added another 2,247 on top of that — 100 was chosen as a meaningful loosening while still requiring a real, sizeable player base.

**Result**: 6,135 games pass this gate (5,050 via Steam alone).

**20 examples spanning the full range** (10 highest, 10 near the new lower boundary — the ≥500 set is unchanged from before, so only the newly-captured 100–499 band is shown fresh):

| Title | Year | Steam reviews |
|---|---|---|
| Counter-Strike 2 | 2023 | 2,574,153 |
| Dota 2 | 2013 | 832,632 |
| Team Fortress 2 | 2007 | 738,318 |
| Left 4 Dead 2 | 2009 | 316,372 |
| Portal 2 | 2011 | 209,655 |
| Half-Life 2 | 2004 | 122,261 |
| Half-Life | 1998 | 79,129 |
| Stick Fight: The Game | 2017 | 66,378 |
| Counter-Strike: Source | 2004 | 66,013 |
| The Isle | 2015 | 64,695 |
| MarZ: Tactical Base Defense | 2017 | 499 (previously just under the old bar) |
| Fap Goddess | 2022 | 499 |
| The Enchanted Cave 2 | 2015 | 498 |
| Revhead | 2017 | 498 |
| Atomic Society | 2018 | 498 |
| Battle vs. Chess | 2007 | 497 |
| Just Ignore Them | 2017 | 496 |
| TheWaveVR | 2017 | 495 |
| The Last Door: Season 2 – Collector's Edition | 2016 | 494 |
| Breach | 2019 | 494 |

## 4d. Gate 4 — IGDB's own rating (new, 2026-07-19)

**Rule**: no external match at all, but IGDB's own `rating_count` (user ratings) or `aggregated_rating_count` (critic ratings) is ≥5. This catches real, recognizable games whose *specific IGDB entry* (often an older console port or a re-release) never got its own Metacritic/Wikidata/Steam match, without blanket-admitting shovelware. Threshold was picked after sampling: at ≥20 the sample was unambiguously legitimate (Resident Evil 4, L.A. Noire); down to ≥5 it stayed clean (Mega Man Star Force 2, BlazBlue: Chrono Phantasma), and mobile-platform share held flat around 18–24% across all thresholds tested rather than spiking at the low end.

**Result**: 16,618 games pass this gate (2,108 via IGDB alone).

**20 examples**:

| Title | Year | IGDB rating | Rating count |
|---|---|---|---|
| Resident Evil 4 | 2005 | 87.8 | 184 |
| Red Dead Redemption: Undead Nightmare | 2010 | 84.4 | 182 |
| BioShock Infinite: Burial at Sea – Episode 1 | 2013 | 83.8 | 135 |
| Naruto Shippuden: Ultimate Ninja Storm 3 | 2013 | 74.7 | 126 |
| Elden Ring: Shadow of the Erdtree | 2024 | 86.4 | 122 |
| Dragon Ball Z: Budokai Tenkaichi 2 | 2006 | 79.2 | 115 |
| Plants vs. Zombies 2: It's About Time | 2013 | 71.8 | 114 |
| Tomb Raider: The Angel of Darkness | 2003 | 62.1 | 113 |
| Assassin's Creed III Remastered | 2019 | 77.4 | 108 |
| The Need for Speed (1994) | 1994 | 72.0 | 101 |
| Punch Club | 2016 | 74.7 | 91 |
| Sunflower Land | 2022 | 91.6 | 91 |
| L.A. Noire | 2017 | 85.5 | 70 |
| Kingdom Two Crowns | 2018 | 83.0 | 68 |
| Super Mario RPG (2023) | 2023 | 76.5 | 65 |
| Marble Racing Manager | 2025 | 87.9 | 62 |
| Mass Effect 2: Zaeed – The Price of Revenge | 2010 | 80.4 | 60 |
| Aquapark.io | 2019 | 72.0 | 59 |
| Dr. Robotnik's Mean Bean Machine | 1993 | 62.6 | 57 |
| Temple Run 2 | 2013 | 71.9 | 57 |

## 4e. Gate 5 — DLC playtime (new, 2026-07-19, dlc_addon only)

**Rule**: `dlc_addon` never gets a blanket pass. It's admitted only if it clears **one of the four gates above on its own merits** (§4a–4d) **or** IGDB's `game_time_to_beats` data (HLTB-sourced) shows ≥2 hours of "normally" playtime corroborated by ≥2 separate submissions. The 2-submission floor exists because this data is sparse and noisy at low counts — verified live that a single-submission entry (Skyrim's Hearthfire DLC) reported an absurd ~110-hour "normally" time. On top of all of that, any dlc_addon title matching a cosmetic-keyword blocklist (`skin pack`, `cosmetic`, `outfit pack`, `costume pack`, `weapon pack`, `soundtrack`, `artbook`, `digital deluxe upgrade`, etc.) is force-excluded regardless of which gates it would otherwise pass — cosmetic content isn't "significant new content" even with reviews on the base game's page.

**Coverage caveat**: IGDB's time-to-beat data only exists for 375 of the 17,508 dlc_addon entries at all (~2%) — even genuinely substantial, well-known DLC (Dawnguard, Knife of Dunwall, Lair of the Shadow Broker) has none. Most eligible DLC therefore gets in via its own gate (§4a–4d), not this one.

**Result**: 47 games pass via the playtime gate specifically; 1,031 dlc_addon titles are eligible in total; 21 were force-excluded by the cosmetic-keyword filter.

**20 examples — admitted via the playtime gate** (all ≥2 corroborating submissions):

| Title | Year | "Normally" playtime | Submissions |
|---|---|---|---|
| God of War Ragnarök: Valhalla | 2023 | 23.0 hrs | 2 |
| Borderlands 2: Tiny Tina's Assault on Dragon Keep | 2013 | 16.75 hrs | 4 |
| Borderlands: The Secret Armory of General Knoxx | 2010 | 12.0 hrs | 2 |
| BioShock Infinite: Clash in the Clouds | 2013 | 10.0 hrs | 2 |
| Borderlands 2: Captain Scarlett and Her Pirate's Booty | 2012 | 9.0 hrs | 2 |
| Dragon Age: Inquisition – Jaws of Hakkon | 2015 | 7.0 hrs | 2 |
| Assassin's Creed Unity: Dead Kings | 2015 | 6.1 hrs | 2 |
| Final Fantasy VII Remake: Episode Intermission | 2021 | 5.3 hrs | 3 |
| Final Fantasy XV: Episode Ardyn | 2019 | 5.0 hrs | 2 |
| BioShock 2: Minerva's Den | 2010 | 4.1 hrs | 3 |
| Fallout: New Vegas – Dead Money | 2010 | 4.5 hrs | 2 |
| Far Cry 5: Hours of Darkness | 2018 | 4.2 hrs | 3 |
| The Evil Within: The Assignment | 2015 | 3.5 hrs | 2 |
| Resident Evil Village: Shadows of Rose | 2022 | 3.3 hrs | 6 |
| Fallout: New Vegas – Honest Hearts | 2011 | 3.1 hrs | 2 |
| Golden Idol Mysteries: The Spider of Lanka | 2023 | 3.0 hrs | 3 |
| Outlast: Whistleblower | 2014 | 2.8 hrs | 3 |
| Dragon Age: Origins – Leliana's Song | 2010 | 2.5 hrs | 2 |
| Batman: Arkham Knight – A Matter of Family | 2015 | 2.0 hrs | 2 |
| Resident Evil 7: Biohazard – End of Zoe | 2017 | 2.0 hrs | 2 |

**20 examples — cosmetic-keyword excluded** (all 21, shown in full):

| Title | Matched keyword |
|---|---|
| Bassmaster Fishing 2022: Retro Cosmetic Pack Season Pass | cosmetic |
| Blood Code: Costume Pack | costume pack |
| Daemon X Machina: The Witcher Costume Pack | costume pack |
| Digimon Story: Time Stranger – Costume Pack | costume pack |
| Dynasty Warriors 8: Xtreme Legends Complete Edition – Powerful Weapon Pack | weapon pack |
| Gravity Rush: Maid Costume Pack | costume pack |
| Gravity Rush: Spy Costume Pack | costume pack |
| Injustice: Gods Among Us – Arkham City Skin Pack | skin pack |
| Injustice: Gods Among Us – Flashpoint Skin Pack | skin pack |
| Killing Floor: Camo Weapon Pack | weapon pack (would otherwise pass via wikidata) |
| Killing Floor: Community Weapon Pack | weapon pack (would otherwise pass via wikidata) |
| Killing Floor: Golden Weapon Pack 2 | weapon pack (would otherwise pass via wikidata) |
| Monster Hunter: World – Iceborne: Complete Handler Costume Pack | costume pack |
| RealRTCW: Agency Weapon Pack | weapon pack |
| Sniper Elite 5: Conqueror Mission, Weapon and Skin Pack | weapon pack / skin pack |
| Sniper Elite 5: Kraken Awakes – Mission, Weapon and Skin Pack | weapon pack / skin pack |
| Sniper Elite 5: Landing Force Mission and Weapon Pack | weapon pack |
| Sniper Elite 5: Rough Landing – Mission and Weapon Pack | weapon pack |
| Sniper Elite: Resistance – Mud and Thunder Mission, Weapons and Skin Pack | weapon pack / skin pack |
| Sonic X Shadow Generations: Digital Deluxe Upgrade | digital deluxe upgrade |
| The Surge 2: Future Shock Weapon Pack | weapon pack |

(Note the three Killing Floor weapon packs — they'd otherwise have passed the Wikidata gate, which is exactly the point of the cosmetic override: existing external attention doesn't override "this is cosmetic content," per the confirmed decision.)

**10 examples — expansion/episode admitted via their own gate** (not blanket-included, still cleared a real bar):

| Title | Year | Gates |
|---|---|---|
| World of Warcraft: Midnight | 2026 | metacritic |
| Dave the Diver: In the Jungle | 2026 | metacritic, wikidata |
| Diablo IV: Lord of Hatred | 2026 | metacritic |
| Fortnite: Save the World | 2026 | wikidata |
| Doom: The Dark Ages – Revelations | 2026 | metacritic, igdb |
| Deltarune: Chapter 5 | 2026 | metacritic, igdb |
| Scarlet Hollow: Episode 5 | 2026 | metacritic |
| Deltarune: Chapter 3 | 2025 | wikidata, igdb |
| Dispatch: Episode 1 – Pivot | 2025 | wikidata |
| Scarlet Hollow: Episode 1 | 2021 | wikidata |

## 5. Why the other 284,396 games don't make the cut

Each gate was actually checked for these games — this is not a coverage gap, it's the gates correctly not firing:

| Reason | Count |
|---|---|
| Has a Metacritic page, but neither score is present | 90,509 |
| Has a Steam page with 0 reviews (or delisted/unavailable) | 107,564 |
| Has a Steam page with 1–99 reviews | 30,565 |
| Wikidata candidate found but too ambiguous to auto-accept | 529 |
| **No footprint anywhere** — no Steam page, no Metacritic page, no Wikipedia/Wikidata entry, no meaningful IGDB rating | 122,277 |

(Categories overlap, so this doesn't sum to 284,396.)

**By decade**, exclusions still skew heavily toward recent, high-volume, low-attention releases: 2020s = 114,522 (40%), 2010s = 58,679 (21%), vs. ~500 combined for everything before 1980. Loosening the gates didn't change this shape — it just pulled in more of the legitimately-notable games that were previously sitting just outside the old, stricter bars.

## 6. Key decisions made this rebuild (chronological)

1. **From-scratch IGDB pivot** (2026-07-18): the golden set is built entirely from IGDB, not seeded from the legacy Excel. Two carve-outs: (a) the ~12,068 already-verified legacy↔IGDB↔Metacritic/HLTB link pairs are reused as high-confidence crosswalks (`legacy_links` table); (b) the ~1,343 legacy games with no IGDB match are dropped.
2. **Original quality gate confirmed**: Metacritic score OR Wikipedia/Wikidata OR ≥500 Steam reviews. Landed at 37,729 eligible.
3. **Full Steam review-count sweep run to completion** before the (irreversible) GNV_ID freeze — 70,338 appids fetched, 0 errors.
4. **Legacy field-lock policy**: dropped entirely (no legacy rows to lock in the first place).
5. **Scorer renormalization bug found and fixed**: missing platform/developer signals defaulted to a neutral 0.5 instead of being excluded, capping even perfect title+year matches below the 0.92 auto-accept bar — structural for Metacritic/Wikidata data. Fixed; Metacritic auto-accepts went from 1 to tens of thousands.
6. **Metacritic catalog pagination-drift bug found and fixed**: offset pagination against Metacritic's live, mutating recent-release data silently skipped ~14% of the most recent year (caught via a missing Pragmata review). Fixed by re-crawling 2025–2026 uncontended.
7. **IGDB platform-name delimiter collision found and fixed**: `"Xbox Series X|S"` collided with the `|` list-join delimiter. Fixed at the source and backfilled.
8. **Raw JSON caching**: every source now caches its raw API response per row going forward (Wikidata and the Steam discovery sweep were missing this; no backfill of already-fetched rows, by decision).
9. **CLI schema-migration gap fixed**: only 3 of 10 CLI commands applied pending schema migrations; now all of them do.
10. **Gate-tuning pass** (2026-07-19, this update): five changes made together, each backed by data investigated before implementation —
    - Metacritic loosened to critic-score-OR-user-score (was critic-score-only), fixing exclusions like "Meccha Chameleon."
    - `expansion`(2) and `episode`(6) added to the pool unconditionally (still gated like everything else) — "Warcraft III: The Frozen Throne" and Telltale-style episodes are substantial standalone content, not throwaway DLC.
    - `dlc_addon`(1) added to the pool **conditionally**: admitted only via its own gate or a corroborated (≥2 submissions) ≥2hr time-to-beat estimate, with a cosmetic-keyword blocklist forcing exclusion regardless. Required adding a new IGDB `game_time_to_beats` fetch (`scripts fetch igdb --time-to-beat`) — probed live first; confirmed the data exists but is sparse (~2% coverage on dlc_addon) and can be badly noisy at low submission counts.
    - New IGDB-alone gate (own rating_count/aggregated_rating_count ≥5) added — validated against real samples (Resident Evil 4, L.A. Noire, BlazBlue) before picking the threshold, and checked mobile-platform share didn't spike at lower thresholds.
    - Steam threshold loosened 500 → 100, after checking the actual sensitivity curve (500→300→200→100→50→20) rather than picking a number blind.
    - Side effect requiring a fix: `build.py`'s row-identity classifier still had dlc_addon/expansion/episode in its category `DROP_CATEGORIES`, which would have silently deleted these rows again during `scripts build` even after discover.py admitted them. Moved to `KEEP_CATEGORIES` — the two-layer division of responsibility is now: discover.py's gates decide *which* dlc_addon/expansion/episode rows are worth creating at all; build.py just keeps whatever's already there.
11. **Supplemental Steam sweep** (2026-07-19): the category expansion added ~20,171 new pool rows (dlc_addon/expansion/episode), of which 13,638 Steam appids had never been swept (they weren't in the pool during the original sweep). Ran to close the gap.

## 7. Current numbers snapshot (2026-07-19, post gate-tuning)

- IGDB total: 369,995 → pool: 334,085 → eligible: **49,254** (up from 37,729 pre-tuning)
- By category (pool / eligible): main_game 308,512/44,672 · dlc_addon 17,508/1,031 · expansion 1,720/731 · episode 943/234 · standalone_expansion 479/224 · remake 1,453/663 · remaster 1,359/687 · expanded_game 2,111/1,012
- Gate pass counts: metacritic 18,934 · wikidata 31,363 · steam 6,135 · igdb (new) 16,618 · playtime (new, dlc-only) 47 · cosmetic-excluded (new) 21
- Nothing has been admitted to `games` yet — this is still the pre-admission candidate pool (`scripts discover admit` is the next step, pending review).
