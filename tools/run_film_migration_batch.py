"""Safe command-line entry point for the existing B3 FilmDocument migration batch.

This exposes the existing coordinator; it does not implement a second migration
path. Dry-run is the default. Applying changes always requires --apply.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable


def _variant_choice(value: str) -> tuple[str, str]:
    project_id, separator, variant_id = value.partition("=")
    if not separator or not project_id.strip() or not variant_id.strip():
        raise argparse.ArgumentTypeError("variant must use PROJECT_ID=VARIANT_ID")
    return project_id.strip(), variant_id.strip()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run B3 FilmDocument migration. Read-only dry-run is the default."
    )
    parser.add_argument(
        "--storage-root", required=True, type=Path,
        help="Existing composer storage root; it must match the configured storage root.",
    )
    parser.add_argument("--apply", action="store_true",
                        help="Apply the migration plan. Omitted means read-only dry-run.")
    parser.add_argument("--accept-warnings", action="store_true",
                        help="Explicitly accept migration warnings for this batch.")
    parser.add_argument("--project-id", action="append", default=[],
                        help="Process one project (repeatable); partial runs cannot claim global completion.")
    parser.add_argument("--variant", action="append", type=_variant_choice, default=[],
                        metavar="PROJECT_ID=VARIANT_ID",
                        help="Select a source Variant for one project (repeatable).")
    parser.add_argument("--include-ids", action="store_true",
                        help="Include actual local project IDs; omitted reports use redacted tokens.")
    parser.add_argument("--output", type=Path,
                        help="Optional JSON report path, restricted to VIDEO_DIRECTOR_RUN_TEMP.")
    return parser


def main(argv: list[str] | None = None, *,
         runner: Callable[..., dict[str, Any]] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.accept_warnings and not args.apply:
        parser.error("--accept-warnings requires --apply")
    if args.accept_warnings and len(set(args.project_id)) != 1:
        parser.error("--accept-warnings requires exactly one --project-id; review each project separately")
    if args.accept_warnings and len(set(args.project_id)) != 1:
        parser.error("--accept-warnings requires exactly one --project-id; review each project separately")

    variant_choices: dict[str, str] = {}
    for project_id, variant_id in args.variant:
        if project_id in variant_choices:
            parser.error(f"duplicate --variant for project {project_id}")
        variant_choices[project_id] = variant_id

    storage_root = args.storage_root.expanduser()
    # Do not rewrite VIDEO_DIRECTOR_STORAGE_ROOT here. The coordinator must
    # compare the explicit argument with the user's configured root and reject
    # a mismatch; overriding the environment would defeat that safety check.

    if runner is None:
        repository_root = Path(__file__).resolve().parents[1]
        if str(repository_root) not in sys.path:
            sys.path.insert(0, str(repository_root))
        from video_director.film_migration_batch import run_film_migration_batch
        runner = run_film_migration_batch

    try:
        report = runner(
            storage_root,
            apply=args.apply,
            accept_warnings=args.accept_warnings,
            variant_choices=variant_choices,
            project_ids=args.project_id or None,
            include_ids=args.include_ids,
        )
    except Exception as exc:  # noqa: BLE001 - do not leak private paths/content.
        payload = {
            "ok": False,
            "error_code": getattr(exc, "code", "MIGRATION_BATCH_FAILED"),
            "error_type": type(exc).__name__,
        }
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 2

    if args.output is not None:
        try:
            from tools.audit_film_project_migrations import _write_report
            _write_report(args.output, report)
        except (OSError, ValueError):
            sys.stderr.write('{"ok":false,"error_code":"MIGRATION_REPORT_WRITE_FAILED"}\n')
            return 2

    sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    # A partial selection may complete successfully while global classification
    # remains false. Never hide an incomplete census or UNKNOWN behind exit 0.
    if report.get("inventory_complete") is not True:
        return 2
    unknown_count = report.get("unknown_count")
    if not isinstance(unknown_count, int) or isinstance(unknown_count, bool) or unknown_count != 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
