# Discovery gate report — 2026-07-20T14:55:10

- Pool (IGDB row-identity categories): 334085
- **Eligible for admission: 120647**
- Already admitted: 0

## Gates
- metacritic (critic OR user score matched): 19239
  - slug matched but neither score present (link kept, no gate): 87519
  - ambiguous fuzzy matches (pending, report-only): 13471
- wikidata/wikipedia presence: 105656
  - lost the one-winner-per-page/QID tiebreak (shared_page, never a gate pass): 3838
- steam (>= 100 reviews; NULL/'game'/'unavailable' type): 20084
  - steam appids awaiting review sweep: 397
- igdb (own rating or aggregated_rating present at all, no external match needed): 37303
- playtime (dlc_addon only, >= 2hrs from corroborated IGDB time-to-beat data): 47

## Gate overlap (eligible rows)
- wikidata: 71884
- wikidata|igdb: 10220
- metacritic|wikidata|igdb: 6301
- igdb: 6211
- metacritic|wikidata|steam|igdb: 5560
- wikidata|steam: 4512
- wikidata|steam|igdb: 4011
- steam: 2757
- metacritic|wikidata: 2252
- metacritic: 2035
- steam|igdb: 1800
- metacritic|igdb: 1662
- metacritic|wikidata|steam: 692
- metacritic|steam|igdb: 537
- metacritic|steam: 166
- metacritic|igdb|playtime: 27
- steam|igdb|playtime: 9
- igdb|playtime: 5
- metacritic|steam|igdb|playtime: 3
- metacritic|wikidata|igdb|playtime: 2
- metacritic|wikidata|steam|igdb|playtime: 1

## By category (pool / eligible)
- main_game: 308512 / 115516
- dlc_addon: 17508 / 1347
- expansion: 1720 / 814
- standalone_expansion: 479 / 267
- episode: 943 / 225
- remake: 1453 / 702
- remaster: 1359 / 775
- expanded_game: 2111 / 1001

## Exclusions
- no_gate: 212212
- no_date: 1204
- cosmetic_dlc_excluded: 21
- pre_min_year: 1

## Sample eligible rows (newest first)
- 'The Wolf Among Us 2' (2027) — gates: wikidata
- 'Fable' (2027) — gates: wikidata
- 'The Backworld' (2027) — gates: wikidata
- 'Marvel 1943: Rise of Hydra' (2027) — gates: wikidata
- 'Forge of the Fae' (2027) — gates: wikidata
- 'Clockwork Revolution' (2027) — gates: wikidata
- 'Kidbash: Super Legend' (2027) — gates: igdb
- 'Exodus' (2027) — gates: wikidata
- 'Silent Planet: Elegy of a Dying World' (2027) — gates: wikidata
- 'LavaLoop' (2027) — gates: wikidata
- 'Persona 4 Revival' (2027) — gates: wikidata
- 'Pokémon Waves' (2027) — gates: wikidata
- 'Metro 2039' (2027) — gates: wikidata
- 'Final Fantasy VII Revelation' (2027) — gates: wikidata
- 'Senua' (2027) — gates: wikidata
- 'Danganronpa 2x2' (2027) — gates: wikidata
- 'Renegade X' (2026) — gates: wikidata|igdb
- 'Mewgenics' (2026) — gates: metacritic|wikidata|steam|igdb
- 'Angels Fall First' (2026) — gates: wikidata|steam|igdb
- 'Hot Dogs, Horseshoes & Hand Grenades' (2026) — gates: steam|igdb