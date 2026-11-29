import argparse
import logging
from collections.abc import Sequence

import uvicorn

from ortopol import __version__, housekeeping
from ortopol.config import get_settings
from ortopol.db import connect
from ortopol.db.locks import NAMESPACE, LockKey
from ortopol.db.migrate import migrate as apply_migrations
from ortopol.reaper import reap as reap_once
from ortopol.worker import Worker

log = logging.getLogger("ortopol.cli")


def _configure_logging() -> None:
    """Plain text to stderr, for the long-running and scheduled commands.

    Interactive commands (``migrate``, ``reprocess``) print their answer instead:
    that is output, not a log. Plain text with ids in the messages (2026-11-28);
    a JSON formatter can come later without touching call sites.
    """
    logging.basicConfig(
        level=get_settings().log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def serve(args: argparse.Namespace) -> int:
    """Run the FastAPI application."""
    uvicorn.run(
        "ortopol.api:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        log_level=args.log_level,
        reload=args.reload,
    )
    return 0


def migrate(args: argparse.Namespace) -> int:
    """Apply pending schema migrations."""
    settings = get_settings()
    with connect(
        settings, application_name="ortopol-migrate", register_geometry=False
    ) as conn:
        pending = apply_migrations(conn, dry_run=args.dry_run)
    verb = "pending" if args.dry_run else "applied"
    for m in pending:
        print(f"{verb} {m.version:04d}_{m.name}")
    if not pending:
        print("schema is up to date")
    return 0


def worker(args: argparse.Namespace) -> int:
    """Run an ingest worker: claim a sheet, download, convert, publish, repeat.

    Each process converts one sheet at a time; parallelism comes from running
    more processes (docs/architecture.md, "Running workers"). Stops cleanly on
    SIGTERM, SIGINT or SIGHUP; exits non-zero when it can't go on, expecting its
    supervisor to start it again.
    """
    _configure_logging()
    return Worker(get_settings()).run()


def sync(args: argparse.Namespace) -> int:
    """Refresh the sheet catalog from the GUGiK WFS services."""
    raise NotImplementedError


def reprocess(args: argparse.Namespace) -> int:
    """Mark sheets for re-conversion, e.g. after changing COG settings."""
    raise NotImplementedError


def reap(args: argparse.Namespace) -> int:
    """Terminate hung ingest workers and remove dead ones; run once a minute (D39).

    Silent when there is nothing to do, so cron mails only when it acted.
    """
    _configure_logging()
    with connect(get_settings(), application_name="ortopol-reap") as conn:
        got = conn.execute(
            "SELECT pg_try_advisory_lock(%s, %s)", (NAMESPACE, LockKey.REAP)
        ).fetchone()[0]
        if not got:
            # A run outlasting the minute to the next one is worth knowing about.
            log.warning("another reaper is still running; skipping this run")
            return 0
        reap_once(conn)
    return 0


def gc(args: argparse.Namespace) -> int:
    """Delete replaced and orphaned COGs and dead workers' scratch; run daily.

    Silent when there is nothing to do. ``--dry-run`` prints what would go.
    Exits 1 when the brake stopped it or a file couldn't be deleted.
    """
    _configure_logging()
    settings = get_settings()
    with connect(settings, application_name="ortopol-gc") as conn:
        got = conn.execute(
            "SELECT pg_try_advisory_lock(%s, %s)", (NAMESPACE, LockKey.GC)
        ).fetchone()[0]
        if not got:
            log.warning("another gc is still running; skipping this run")
            return 0
        report = housekeeping.run(
            conn, settings, dry_run=args.dry_run, force=args.force
        )
    if args.dry_run:
        p = report.plan
        for rel, size in p.delete:
            print(f"would delete {rel} ({size} bytes)")
        for path in report.scratch:
            print(f"would delete scratch {path}")
        print(
            f"{len(p.delete)} files, {p.bytes / 1e9:.1f} GB, of {p.cogs_on_disk}"
            f" COGs on disk; {len(report.scratch)} scratch directories"
        )
    return 1 if report.braked or report.failed else 0


def build_parser() -> argparse.ArgumentParser:
    settings = get_settings()

    parser = argparse.ArgumentParser(prog="ortopol", description=__doc__)
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    serve_parser = subparsers.add_parser("serve", help=serve.__doc__)
    serve_parser.add_argument("--host", default=settings.host)
    serve_parser.add_argument("--port", type=int, default=settings.port)
    serve_parser.add_argument("--log-level", default=settings.log_level)
    serve_parser.add_argument(
        "--reload", action="store_true", help="restart on code changes (development)"
    )
    serve_parser.set_defaults(func=serve)

    migrate_parser = subparsers.add_parser("migrate", help=migrate.__doc__)
    migrate_parser.add_argument(
        "--dry-run", action="store_true", help="list pending migrations only"
    )
    migrate_parser.set_defaults(func=migrate)

    worker_parser = subparsers.add_parser("worker", help=worker.__doc__)
    worker_parser.set_defaults(func=worker)

    sync_parser = subparsers.add_parser("sync", help=sync.__doc__)
    sync_parser.add_argument(
        "--full",
        action="store_true",
        help="re-sweep every layer instead of resuming from the stored watermark",
    )
    sync_parser.add_argument(
        "--layer", action="append", help="limit to this layer (repeatable)"
    )
    sync_parser.set_defaults(func=sync)

    reprocess_parser = subparsers.add_parser("reprocess", help=reprocess.__doc__)
    reprocess_parser.add_argument(
        "--stale-profile",
        action="store_true",
        help="select sheets whose profile_version differs from the current one",
    )
    reprocess_parser.add_argument(
        "--failed",
        action="store_true",
        help="put failed sheets back to pending with attempts reset (D11)",
    )
    reprocess_parser.add_argument("--year", type=int, action="append")
    reprocess_parser.add_argument("--dry-run", action="store_true")
    reprocess_parser.set_defaults(func=reprocess)

    reap_parser = subparsers.add_parser("reap", help=reap.__doc__)
    reap_parser.set_defaults(func=reap)

    gc_parser = subparsers.add_parser("gc", help=gc.__doc__)
    gc_parser.add_argument(
        "--dry-run", action="store_true", help="list what would be deleted only"
    )
    gc_parser.add_argument(
        "--force",
        action="store_true",
        help="delete even when it is more than a quarter of the COGs on disk",
    )
    gc_parser.set_defaults(func=gc)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)
