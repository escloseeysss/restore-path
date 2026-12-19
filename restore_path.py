"""Plan a SQL Server restore drill from a normalized inventory. No database access."""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


class NoPath(Exception):
    """The input is valid but cannot establish a path to the target."""


def utc(value: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z", value
    ):
        raise ValueError("expected a UTC timestamp such as 2026-03-08T02:12:00Z")
    return datetime.fromisoformat(value)


def lsn(value: str) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,24}", value):
        raise ValueError("LSNs must be positive decimal strings of up to 25 digits")
    return int(value)


def unique_keys(pairs: list[tuple]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


@dataclass(frozen=True)
class Backup:
    id: str
    kind: str
    database: str
    fork: str
    finished_at: datetime
    last_lsn: int
    first_lsn: int | None = None
    last_valid_restore_time: datetime | None = None
    checkpoint_lsn: int | None = None
    base_id: str | None = None
    base_lsn: int | None = None


def parse_row(row: dict) -> Backup:
    common = {"id", "kind", "database", "fork", "finished_at", "last_lsn"}
    extra = {
        "full": {"checkpoint_lsn"},
        "diff": {"base_id", "base_lsn"},
        "log": {"first_lsn", "last_valid_restore_time"},
    }
    if not isinstance(row, dict) or row.get("kind") not in ("full", "diff", "log"):
        raise ValueError("expected a full, diff or log backup")
    fields = common | extra[row["kind"]]
    if set(row) != fields:
        raise ValueError(f"missing or unexpected fields {sorted(fields ^ set(row))}")

    values = {}
    for name, value in row.items():
        if name.endswith("_lsn"):
            values[name] = lsn(value)
        elif name in ("finished_at", "last_valid_restore_time"):
            values[name] = utc(value)
        elif isinstance(value, str) and value.isprintable() and value.strip() == value and value:
            values[name] = value
        else:
            raise ValueError(f"invalid {name}")
    backup = Backup(**values)
    for lower in (backup.first_lsn, backup.checkpoint_lsn, backup.base_lsn):
        if lower is not None and lower >= backup.last_lsn:
            raise ValueError("expected the starting or base LSN to precede last_lsn")
    if backup.kind == "log" and backup.last_valid_restore_time > backup.finished_at:
        raise ValueError("last_valid_restore_time exceeds finished_at")
    return backup


def inventory(text: str) -> list[Backup]:
    rows = json.loads(text, object_pairs_hook=unique_keys)
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty array of backup sets")
    backups = []
    seen = set()
    for index, row in enumerate(rows):
        try:
            backup = parse_row(row)
        except ValueError as exc:
            raise ValueError(f"row {index + 1}: {exc}") from exc
        if backup.id in seen:
            raise ValueError(f"duplicate backup ID {backup.id!r}")
        seen.add(backup.id)
        backups.append(backup)
    if len({(b.database, b.fork) for b in backups}) != 1:
        raise ValueError("inventory must contain one database and one recovery fork")

    logs = sorted((b for b in backups if b.kind == "log"), key=lambda b: b.last_lsn)
    for prev, curr in zip(logs, logs[1:]):
        if curr.last_valid_restore_time < prev.last_valid_restore_time or (
            curr.last_lsn == prev.last_lsn
            and curr.last_valid_restore_time != prev.last_valid_restore_time
        ):
            raise ValueError(f"conflicting log times for {prev.id} and {curr.id}")
    return backups


def data_path(backups: list[Backup], target: datetime) -> list[Backup]:
    fulls = {b.id: b for b in backups if b.kind == "full" and b.finished_at < target}
    if not fulls:
        raise NoPath("no full backup finished before the target")
    candidates = [[full] for full in fulls.values()]
    for diff in backups:
        if diff.kind != "diff" or diff.finished_at >= target:
            continue
        full = fulls.get(diff.base_id)
        if full and (
            full.checkpoint_lsn == diff.base_lsn
            and full.last_lsn < diff.last_lsn
            and full.finished_at <= diff.finished_at
        ):
            candidates.append([full, diff])

    return max(candidates, key=lambda p: (p[-1].last_lsn, -len(p), p[-1].id))


def plan(backups: list[Backup], target: datetime) -> list[Backup]:
    path = data_path(backups, target)
    logs = sorted(
        (b for b in backups if b.kind == "log"),
        key=lambda b: (b.first_lsn, b.id),
    )
    cursor = path[-1].last_lsn
    index = 0
    while True:
        # A log reaching farther subsumes every shorter interval covering this cursor.
        best = None
        while index < len(logs) and logs[index].first_lsn <= cursor:
            log = logs[index]
            index += 1
            if log.last_lsn > cursor and (best is None or log.last_lsn > best.last_lsn):
                best = log
        if best is None:
            if index < len(logs):
                raise NoPath(f"LSN gap [{cursor}, {logs[index].first_lsn}) before {logs[index].id}")
            raise NoPath(f"logs exhausted at LSN {cursor} without proving target coverage")
        path.append(best)
        if best.last_valid_restore_time > target:
            return path
        cursor = best.last_lsn


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path, help="normalized JSON backup sets")
    parser.add_argument("--at", required=True, help="UTC target, e.g. 2026-03-08T02:12:00Z")
    parser.add_argument(
        "--exclude", metavar="BACKUP_ID", action="append", default=[],
        help="simulate an unavailable backup set (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args()
    excluded = set(args.exclude)
    drill = {"excluded": sorted(excluded)} if excluded else {}
    try:
        target = utc(args.at)
        backups = inventory(args.inventory.read_text(encoding="utf-8"))
        if excluded:
            unknown = excluded.difference(b.id for b in backups)
            if unknown:
                raise ValueError(f"unknown backup IDs: {', '.join(map(repr, sorted(unknown)))}")
            backups = [b for b in backups if b.id not in excluded]
            if not backups:
                raise NoPath("all backup sets were excluded")
        path = plan(backups, target)
    except (OSError, ValueError, NoPath) as exc:
        status = "no_path" if isinstance(exc, NoPath) else "invalid_input"
        if args.json:
            print(json.dumps({"status": status, "reason": str(exc), **drill}))
        else:
            print(f"{status}: {exc}", file=sys.stderr)
            if excluded and status == "no_path":
                print(f"Excluded: {', '.join(sorted(excluded))}", file=sys.stderr)
        return 1 if status == "no_path" else 2

    if args.json:
        print(json.dumps({
            "status": "candidate",
            "database": path[0].database,
            "fork": path[0].fork,
            "target": args.at,
            "steps": [
                {"id": b.id, "kind": b.kind, "last_lsn": str(b.last_lsn)} for b in path
            ],
            "last_valid_restore_time": path[-1].last_valid_restore_time.isoformat(),
            **drill,
        }, indent=2))
    else:
        print(f"Candidate  {path[0].database} / {path[0].fork}  @ {args.at}")
        if excluded:
            print(f"Excluded: {', '.join(sorted(excluded))}")
        for step, backup in enumerate(path, 1):
            print(f"{step:>2}  {backup.kind:<4}  {backup.id:<16}  next LSN {backup.last_lsn}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
