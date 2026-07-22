"""CLI entry point: python -m scripts <command>."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime

from scripts import config as cfg
from scripts.db import get_connection, init_db


def cmd_init(args: argparse.Namespace) -> None:
    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    conn.close()
    print(f"Initialized schema at {cfg.DB_PATH}")


def cmd_seed(args: argparse.Namespace) -> None:
    from scripts.seed import run_seed

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)  # idempotent; safe if `scripts init` wasn't run first
    stats = run_seed(conn, cfg.LEGACY_XLSX_PATH)
    conn.close()
    print("Seed complete:")
    for k, v in stats.items():
        print(f"  {k}: {v}")


def cmd_export(args: argparse.Namespace) -> None:
    from scripts.export import export_workbook, write_run_report

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    stats = export_workbook(conn, cfg.EXPORT_XLSX_PATH, cfg.BACKUPS_DIR)
    conn.close()
    report_path = write_run_report(cfg.REPORTS_DIR, stats)
    print("Export complete:")
    for k, v in stats.items():
        print(f"  {k}: {v}")
    print(f"Report written to {report_path}")


def cmd_fetch(args: argparse.Namespace) -> None:
    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    config = cfg.load_config()

    if args.source in ("igdb", "all"):
        if getattr(args, "time_to_beat", False):
            from scripts.sources.igdb import fetch_time_to_beats

            cats = config.get("discovery", "igdb_categories", default=[0, 1, 2, 4, 6, 8, 9, 10])
            dlc_cat = 1  # CATEGORY_DLC_ADDON
            ids = [
                r[0] for r in conn.execute(
                    "SELECT igdb_id FROM stg_igdb WHERE category = ?", (dlc_cat,)
                ).fetchall()
            ] if dlc_cat in cats else []
            stats = fetch_time_to_beats(conn, config, ids)
            print("IGDB time-to-beat fetch:")
            for k, v in stats.items():
                print(f"  {k}: {v}")
        else:
            from scripts.sources.igdb import fetch_igdb

            stats = fetch_igdb(conn, config, full=args.full, year=args.year, limit=args.limit)
            print("IGDB fetch:")
            for k, v in stats.items():
                print(f"  {k}: {v}")

    if args.source in ("wikidata", "all"):
        from scripts.sources.wikidata import (
            fetch_wikidata_full,
            refresh_stale_no_date_rows,
            resolve_wikipedia_crosswalk,
        )

        if getattr(args, "refresh_stale", False):
            stats = refresh_stale_no_date_rows(conn, config)
            print("Wikidata stale no-date recheck:")
            for k, v in stats.items():
                print(f"  {k}: {v}")
        else:
            stats = resolve_wikipedia_crosswalk(conn, config)
            print("Wikidata QID resolution:")
            for k, v in stats.items():
                if k == "wikidata_unresolved_titles":
                    continue
                print(f"  {k}: {v}")
            unresolved = stats.get("wikidata_unresolved_titles") or []
            if unresolved:
                print(f"  ({len(unresolved)} unresolved titles — see report for the first 20)")

            if args.full or args.year:
                stats2 = fetch_wikidata_full(conn, config, year=args.year, limit=args.limit)
                print("Wikidata SPARQL discovery pull:")
                for k, v in stats2.items():
                    print(f"  {k}: {v}")

    if args.source in ("metacritic", "all"):
        if getattr(args, "catalog", False):
            from scripts.sources.metacritic import fetch_metacritic_catalog

            stats = fetch_metacritic_catalog(conn, config, year=args.year, limit=args.limit)
            print("Metacritic catalog enumeration:")
        else:
            from scripts.sources.metacritic import refresh_metacritic

            stats = refresh_metacritic(
                conn, config, limit=args.limit, year=args.year, thin_only=getattr(args, "thin_only", False)
            )
            print("Metacritic refresh:")
        for k, v in stats.items():
            print(f"  {k}: {v}")

    if args.source in ("hltb", "all"):
        if getattr(args, "load_dump", None):
            from scripts.sources.hltb import load_kaggle_hltb_dump

            stats = load_kaggle_hltb_dump(conn, args.load_dump, limit=args.limit)
            print("HLTB dump load:")
        elif getattr(args, "match_from_dump", False):
            from scripts.sources.hltb import match_hltb_from_dump

            stats = match_hltb_from_dump(conn, config, limit=args.limit)
            print("HLTB local dump match:")
        elif getattr(args, "promote_year_mismatch", False):
            from scripts.sources.hltb import promote_year_mismatch_pending_hltb

            stats = promote_year_mismatch_pending_hltb(conn, config)
            print("HLTB pending year-mismatch promotion:")
        elif getattr(args, "export_review", False):
            from scripts.sources.hltb import export_hltb_pending_review

            n = export_hltb_pending_review(conn, cfg.HLTB_PENDING_REVIEW_PATH)
            stats = {"hltb_pending_review_rows_written": n, "path": cfg.HLTB_PENDING_REVIEW_PATH}
            print("HLTB pending review CSV:")
        elif getattr(args, "apply_review", False):
            from scripts.sources.hltb import apply_hltb_pending_reviews

            stats = apply_hltb_pending_reviews(conn, cfg.HLTB_PENDING_REVIEW_PATH)
            print("Applied HLTB pending review decisions:")
        elif getattr(args, "discover", False):
            if getattr(args, "workers", 1) > 1:
                from scripts.sources.hltb import discover_hltb_concurrent

                stats = discover_hltb_concurrent(conn, config, limit=args.limit, n_workers=args.workers)
                print(f"HLTB title-search discovery ({args.workers} workers):")
            else:
                from scripts.sources.hltb import discover_hltb

                stats = discover_hltb(conn, config, limit=args.limit)
                print("HLTB title-search discovery:")
        else:
            from scripts.sources.hltb import refresh_hltb

            stats = refresh_hltb(conn, config, limit=args.limit, year=args.year)
            print("HLTB refresh:")
        for k, v in stats.items():
            print(f"  {k}: {v}")

    if args.source in ("steam", "all"):
        if getattr(args, "applist", False):
            from scripts.sources.steam import fetch_steam_applist

            stats = fetch_steam_applist(conn, config)
            print("Steam applist enumeration:")
        elif getattr(args, "catalog_reviews", False):
            from scripts.sources.steam import fetch_catalog_appreviews

            stats = fetch_catalog_appreviews(conn, config, limit=args.limit)
            print("Steam catalog review sweep:")
        elif getattr(args, "details_for_eligible", False):
            from scripts.sources.steam import fetch_details_for_review_passers

            stats = fetch_details_for_review_passers(conn, config, limit=args.limit)
            print("Steam residual-candidate appdetails fetch:")
        elif getattr(args, "discovery_reviews", False):
            from scripts.sources.steam import fetch_discovery_appreviews

            stats = fetch_discovery_appreviews(conn, config, limit=args.limit)
            print("Steam discovery review sweep:")
        elif getattr(args, "backfill_review_breakdown", False):
            from scripts.sources.steam import backfill_review_breakdown_concurrent

            stats = backfill_review_breakdown_concurrent(
                conn, config, limit=args.limit, n_workers=args.workers
            )
            print(f"Steam review-breakdown backfill ({args.workers} workers):")
        else:
            from scripts.sources.steam import refresh_steam

            stats = refresh_steam(conn, config, limit=args.limit, full=args.full)
            print("Steam refresh:")
        for k, v in stats.items():
            print(f"  {k}: {v}")

    conn.close()


def cmd_merge(args: argparse.Namespace) -> None:
    from scripts.merge import (
        fill_steam_urls,
        merge_playtime_facts,
        merge_popularity_facts,
        merge_steam_sentiment_facts,
    )

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    n_pop = merge_popularity_facts(conn)
    n_play = merge_playtime_facts(conn)
    n_steam_urls = fill_steam_urls(conn)
    n_steam_sentiment = merge_steam_sentiment_facts(conn)
    conn.close()
    print("Merge complete:")
    print(f"  popularity facts updated: {n_pop}")
    print(f"  playtime facts updated: {n_play}")
    print(f"  games.url_steamid filled: {n_steam_urls}")
    print(f"  steam sentiment facts updated: {n_steam_sentiment}")


def cmd_build(args: argparse.Namespace) -> None:
    from scripts.build import run_build

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    config = cfg.load_config()
    report, report_text = run_build(conn, config, dry_run=args.dry_run)
    conn.close()

    cfg.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    suffix = "dryrun" if args.dry_run else "applied"
    report_path = cfg.REPORTS_DIR / f"build_{suffix}_{stamp}.md"
    report_path.write_text(report_text, encoding="utf-8")

    print(report_text)
    print()
    print(f"Full report written to {report_path}")
    if args.dry_run:
        print("\nThis was a DRY RUN — no changes were written to the database.")
    else:
        print("\nBuild APPLIED — games table updated, GNV_IDs assigned.")


def cmd_match(args: argparse.Namespace) -> None:
    from scripts.match import (
        apply_review_decisions,
        export_review_queue,
        match_igdb,
        propagate_steam_from_igdb,
        propagate_wikipedia_from_igdb,
        reconcile_igdb_category_conflicts,
        write_unmatched_report,
    )

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    config = cfg.load_config()

    if args.apply_reviews:
        stats = apply_review_decisions(conn, cfg.PROJECT_ROOT / args.apply_reviews)
        print("Applied review decisions:")
        for k, v in stats.items():
            print(f"  {k}: {v}")
        conn.close()
        return

    stats, unmatched_rows = match_igdb(conn, config)
    print("IGDB matching:")
    for k, v in stats.items():
        print(f"  {k}: {v}")

    n_unmatched = write_unmatched_report(unmatched_rows, cfg.UNMATCHED_REPORT_PATH)
    print(f"Unmatched IGDB titles (never reach the review queue): {n_unmatched} rows written to {cfg.UNMATCHED_REPORT_PATH}")

    stats_reconcile = reconcile_igdb_category_conflicts(conn)
    print("IGDB category-conflict reconciliation (DLC/bundle wrongly beating the main game):")
    for k, v in stats_reconcile.items():
        print(f"  {k}: {v}")

    stats2 = propagate_steam_from_igdb(conn)
    print("Steam crosswalk propagation:")
    for k, v in stats2.items():
        print(f"  {k}: {v}")

    stats3 = propagate_wikipedia_from_igdb(conn, config)
    print("Wikipedia gap-fill from IGDB:")
    for k, v in stats3.items():
        print(f"  {k}: {v}")

    n_pending = export_review_queue(conn, cfg.REVIEW_QUEUE_PATH)
    print(f"Review queue: {n_pending} pending rows written to {cfg.REVIEW_QUEUE_PATH}")

    conn.close()


def cmd_rebuild_reset(args: argparse.Namespace) -> None:
    from scripts.reset import run_rebuild_reset

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)  # ensure legacy_links/discovery_pool exist before extraction
    stats = run_rebuild_reset(conn, cfg.DB_PATH, cfg.BACKUPS_DIR, cfg.REVIEW_QUEUE_PATH)
    conn.close()
    print("Rebuild reset complete:")
    for k, v in stats.items():
        print(f"  {k}: {v}")


def _print_stats(stats: dict) -> None:
    for k, v in stats.items():
        if isinstance(v, list):  # sample lists (e.g. uid_contested_samples) — skip in terse output
            continue
        print(f"  {k}: {v}")


def cmd_discover(args: argparse.Namespace) -> None:
    from scripts.discover import (
        admit,
        admit_residuals,
        apply_residual_reviews,
        build_residual_pool,
        discovery_report_text,
        export_residual_review,
        process_residuals,
        residual_report_text,
        run_gates,
    )

    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    config = cfg.load_config()

    if args.action == "gates":
        stats = run_gates(conn, config, reset=args.reset, steam_only=args.steam_only)
        print("Discovery gates:")
        _print_stats(stats)
    elif args.action == "report":
        text = discovery_report_text(conn, config)
        cfg.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        path = cfg.REPORTS_DIR / f"discovery_report_{stamp}.md"
        path.write_text(text, encoding="utf-8")
        print(text)
        print(f"\nFull report written to {path}")
    elif args.action == "admit":
        stats = admit(conn, config, dry_run=args.dry_run)
        print("Discovery admission:" + (" (DRY RUN)" if args.dry_run else ""))
        _print_stats(stats)
    elif args.action == "residuals":
        stats = build_residual_pool(conn, config)
        print("Residual pool build:")
        _print_stats(stats)
        stats2 = process_residuals(conn, config)
        print("Residual cascade:")
        _print_stats(stats2)
        n_review = export_residual_review(conn, cfg.RESIDUAL_REVIEW_PATH)
        print(f"Residual review CSV: {n_review} rows written to {cfg.RESIDUAL_REVIEW_PATH}")
        text = residual_report_text(conn, config)
        cfg.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        path = cfg.REPORTS_DIR / f"residual_report_{stamp}.md"
        path.write_text(text, encoding="utf-8")
        print(text)
        print(f"\nFull report written to {path}")
    elif args.action == "admit-residuals":
        stats = admit_residuals(conn, config, dry_run=args.dry_run)
        print("Residual admission:" + (" (DRY RUN)" if args.dry_run else ""))
        _print_stats(stats)
    elif args.action == "apply-residual-reviews":
        stats = apply_residual_reviews(conn, cfg.RESIDUAL_REVIEW_PATH)
        print("Applied residual review decisions:")
        _print_stats(stats)

    conn.close()


def cmd_status(args: argparse.Namespace) -> None:
    conn = get_connection(cfg.DB_PATH)
    init_db(conn)
    tables = [
        "games",
        "crosswalk",
        "stg_legacy",
        "stg_igdb",
        "stg_wikidata",
        "stg_metacritic",
        "stg_hltb",
        "stg_steam",
        "fact_popularity",
        "fact_playtime",
        "fact_steam_sentiment",
        "discovery_pool",
        "residual_pool",
        "legacy_links",
    ]
    for t in tables:
        try:
            count = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            print(f"  {t}: {count}")
        except Exception as e:  # table may not exist if init wasn't run
            print(f"  {t}: <error: {e}>")
    conn.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scripts", description="GNV Masterlist pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Create the SQLite schema").set_defaults(func=cmd_init)
    sub.add_parser(
        "seed", help="One-time import of the legacy xlsx into SQLite"
    ).set_defaults(func=cmd_seed)
    sub.add_parser(
        "export", help="Regenerate GNV Masterlist.xlsx from SQLite"
    ).set_defaults(func=cmd_export)
    fetch_p = sub.add_parser("fetch", help="Fetch data from a source into staging")
    fetch_p.add_argument("source", choices=["igdb", "wikidata", "metacritic", "hltb", "steam", "all"])
    fetch_p.add_argument("--full", action="store_true", help="Ignore incremental cursor")
    fetch_p.add_argument(
        "--refresh-stale", dest="refresh_stale", action="store_true",
        help="wikidata: recheck stg_wikidata rows with pub_date IS NULL for a P577 claim gained since",
    )
    fetch_p.add_argument("--year", type=int, default=None, help="Restrict to one release year (dry runs)")
    fetch_p.add_argument("--limit", type=int, default=None, help="Cap total rows fetched (dry runs)")
    fetch_p.add_argument(
        "--catalog", action="store_true",
        help="metacritic: enumerate the full games catalog (discovery) instead of refreshing known slugs",
    )
    fetch_p.add_argument(
        "--thin-only", dest="thin_only", action="store_true",
        help="metacritic: skip slugs that already have composer detail (platforms/developer/publisher); "
             "only fetch rows still carrying finder-only fields",
    )
    fetch_p.add_argument(
        "--discovery-reviews", action="store_true", dest="discovery_reviews",
        help="steam: review-count sweep over discovery-pool appids (popularity-ordered, resumable)",
    )
    fetch_p.add_argument(
        "--backfill-review-breakdown", dest="backfill_review_breakdown", action="store_true",
        help="steam: re-fetch appreviews for kept games whose stg_steam row has a sentiment label "
             "but no positive/negative breakdown (stale pre-total_positive/total_negative fetch); "
             "combine with --workers N for concurrency",
    )
    fetch_p.add_argument(
        "--applist", action="store_true",
        help="steam: full catalog enumeration via IStoreService/GetAppList/v1 (needs STEAM_API_KEY) — "
             "the only way Steam-only games enter the masterlist",
    )
    fetch_p.add_argument(
        "--catalog-reviews", dest="catalog_reviews", action="store_true",
        help="steam: review-count sweep over the full applist catalog (resumable, 1-3 days at ~1 req/s)",
    )
    fetch_p.add_argument(
        "--details-for-eligible", dest="details_for_eligible", action="store_true",
        help="steam: appdetails for residual candidates only (>= steam_min_reviews, not already in the "
             "IGDB pool or crosswalk)",
    )
    fetch_p.add_argument(
        "--discover", action="store_true",
        help="hltb: title-search admitted games with no HLTB link yet",
    )
    fetch_p.add_argument(
        "--workers", type=int, default=1,
        help="hltb --discover / steam --backfill-review-breakdown: run N concurrent workers "
             "(each self-throttled at the configured per-source rate) instead of a single-threaded loop",
    )
    fetch_p.add_argument(
        "--load-dump", dest="load_dump", metavar="CSV_PATH", default=None,
        help="hltb: bulk-load a third-party HLTB catalog scrape (Kaggle-style CSV, same JSON shape "
             "as HLTB's own game-detail pages) into stg_hltb",
    )
    fetch_p.add_argument(
        "--match-from-dump", dest="match_from_dump", action="store_true",
        help="hltb: resolve HLTB links locally against the loaded stg_hltb dump (Steam-appid exact "
             "join, then title+year fuzzy match) before falling back to live --discover",
    )
    fetch_p.add_argument(
        "--promote-year-mismatch", dest="promote_year_mismatch", action="store_true",
        help="hltb: auto-accept 'pending' crosswalk rows whose title match alone cleared the "
             "auto-accept bar but were held back only by a release-year mismatch",
    )
    fetch_p.add_argument(
        "--export-review", dest="export_review", action="store_true",
        help="hltb: write the remaining 'pending' crosswalk rows (0.80-0.95 similarity band) to "
             "hltb_pending_review.csv for a human accept/reject decision",
    )
    fetch_p.add_argument(
        "--apply-review", dest="apply_review", action="store_true",
        help="hltb: apply human accept/reject decisions from a reviewed hltb_pending_review.csv",
    )
    fetch_p.add_argument(
        "--time-to-beat", dest="time_to_beat", action="store_true",
        help="igdb: fetch game_time_to_beats data for dlc_addon pool rows (DLC content-length gate)",
    )
    fetch_p.set_defaults(func=cmd_fetch)

    match_p = sub.add_parser("match", help="Run entity resolution against `games`")
    match_p.add_argument(
        "--apply-reviews", default=None, metavar="CSV_PATH",
        help="Apply human decisions from a reviewed review_queue.csv instead of matching",
    )
    match_p.set_defaults(func=cmd_match)

    build_p = sub.add_parser("build", help="Golden-set build: row-identity rules, consensus, GNV_ID assignment")
    build_p.add_argument("--dry-run", action="store_true", help="Report only — no database changes")
    build_p.set_defaults(func=cmd_build)

    sub.add_parser(
        "merge", help="Merge refreshed source data into fact_popularity/fact_playtime"
    ).set_defaults(func=cmd_merge)

    sub.add_parser(
        "rebuild-reset",
        help="One-time from-scratch reset: backup DB, salvage legacy link pairs, clear games/crosswalk/facts",
    ).set_defaults(func=cmd_rebuild_reset)

    discover_p = sub.add_parser(
        "discover", help="Union-of-four-golden-sets discovery: IGDB pool gates + residual admission"
    )
    discover_p.add_argument(
        "action",
        choices=["gates", "report", "admit", "residuals", "admit-residuals", "apply-residual-reviews"],
    )
    discover_p.add_argument(
        "--dry-run", action="store_true", help="admit/admit-residuals: count only, no database changes"
    )
    discover_p.add_argument(
        "--reset", action="store_true",
        help="gates: NULL all gate/eligibility columns on non-admitted pool rows before re-running "
             "(required after a matcher or gate-definition change — see run_gates' own staleness warning)",
    )
    discover_p.add_argument(
        "--steam-only", dest="steam_only", action="store_true",
        help="gates: skip the pool rebuild + Metacritic/Wikidata fuzzy passes; only re-copy Steam review "
             "counts and re-evaluate eligibility — the cheap re-run needed after a Steam catalog sweep "
             "fills in review data the initial gates pass didn't have yet",
    )
    discover_p.set_defaults(func=cmd_discover)

    sub.add_parser("status", help="Show row counts per table").set_defaults(func=cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
