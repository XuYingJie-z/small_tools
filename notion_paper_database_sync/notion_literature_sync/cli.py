from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import shlex
from collections.abc import Sequence
from dataclasses import asdict, fields
from pathlib import Path

from .notion_api import NotionAPI, notion_id
from .sync import ReportRow, SyncReport, run_sync

_CONFIG_KEYS = ("NOTION_TOKEN", "LAB_DATA_SOURCE_ID", "LITERATURE_DATA_SOURCE_ID")


def _load_config() -> dict[str, str]:
    exported = {key: os.environ[key] for key in _CONFIG_KEYS if key in os.environ}
    if len(exported) == len(_CONFIG_KEYS):
        return exported
    try:
        lines = Path(".env").read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return exported
    values: dict[str, str] = {}
    for line in lines:
        key, separator, value = line.strip().removeprefix("export ").partition("=")
        key = key.strip()
        if separator and key in _CONFIG_KEYS and key not in exported:
            parts = shlex.split(value, comments=True)
            if len(parts) > 1:
                raise ValueError(f"Expected a single value for {key}")
            values[key] = parts[0] if parts else ""
    return values | exported


def _write_report(path: Path, report: SyncReport) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
        if path.suffix.lower() == ".json":
            json.dump(
                asdict(report) | {"summary": report.summary()}, output, ensure_ascii=False, indent=2
            )
            output.write("\n")
            return
        writer = csv.DictWriter(output, fieldnames=[item.name for item in fields(ReportRow)])
        writer.writeheader()
        for row in report.rows:
            record = asdict(row)
            for key in ("candidates", "existing_page_ids"):
                record[key] = json.dumps(record[key], ensure_ascii=False)
            writer.writerow(record)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync Notion literature mentions in Lab pages.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview proposed changes (default).")
    mode.add_argument(
        "--apply", action="store_true", help="Apply unambiguous changes and save backups."
    )
    parser.add_argument("--lab", help="Scan the Lab page(s) with this exact PI title.")
    parser.add_argument("--report", type=Path, help="Write a detailed .json or .csv report.")
    args = parser.parse_args(argv)

    if args.report and args.report.suffix.lower() not in {".json", ".csv"}:
        parser.error("--report expects a .json or .csv path")
    lab = args.lab.strip() if args.lab is not None else None
    if lab == "":
        parser.error("--lab expects a non-empty PI title")
    try:
        config = _load_config()
    except (OSError, ValueError) as exc:
        parser.error(f"could not load .env ({exc})")
    token = config.get("NOTION_TOKEN", "").strip()
    lab_source = notion_id(config.get("LAB_DATA_SOURCE_ID", "").strip())
    literature_source = notion_id(config.get("LITERATURE_DATA_SOURCE_ID", "").strip())
    if not token:
        parser.error("set NOTION_TOKEN in .env or in the environment")
    if not lab_source or not literature_source or lab_source == literature_source:
        parser.error("set distinct UUIDs for LAB_DATA_SOURCE_ID and LITERATURE_DATA_SOURCE_ID")

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    report = run_sync(NotionAPI(token), lab_source, literature_source, lab=lab, apply=args.apply)
    print(f"Notion literature sync ({report.mode})")
    for metric, count in report.summary().items():
        print(f"  {metric} = {count}")
    backups = {Path(row.backup_file).parent for row in report.rows if row.backup_file}
    for directory in sorted(backups):
        print(f"  backups = {directory}")
    if args.report:
        try:
            _write_report(args.report, report)
        except OSError as exc:
            logging.error("Could not write report to %s (%s)", args.report, exc)
            return 1
        print(f"  report = {args.report}")
    return 1 if report.api_errors or report.local_errors else 0
