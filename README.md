![Restore Path](assets/cover.svg)

[![CI](https://github.com/escloseeysss/restore-path/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/escloseeysss/restore-path/actions/workflows/ci.yml)

Plan a SQL Server point-in-time restore from a JSON inventory and find gaps in the transaction log chain.

## Try a restore drill

The synthetic ledger database has a midnight full backup, a 02:00 differential and two log backups. Can the chain reach **02:12 UTC**?

```sh
python3 restore_path.py examples/ledger.json --at 2026-03-08T02:12:00Z
```

```text
Candidate  ledger / main  @ 2026-03-08T02:12:00Z
 1  full  full-0000         next LSN 50000000005000001
 2  diff  diff-0200         next LSN 50000000022000001
 3  log   log-0210          next LSN 50000000029000001
 4  log   log-0220          next LSN 50000000037000001
```

Simulate losing the 02:10 backup without editing the inventory. This reproduces the gap in [gap.json](examples/gap.json).

```sh
python3 restore_path.py examples/ledger.json --at 2026-03-08T02:12:00Z --exclude log-0210 --json
```

```json
{"status": "no_path", "reason": "LSN gap [50000000022000001, 50000000029000001) before log-0220", "excluded": ["log-0210"]}
```

Repeat `--exclude BACKUP_ID` to simulate multiple losses. The planner validates the entire inventory first. Unknown IDs produce `invalid_input`. Excluding all sets produces `no_path`.

Exit codes are `0` for a candidate, `1` for an incomplete path and `2` for invalid input. Run `make test` with Python 3.11+ and the standard library.

## How the planner decides

1. Choose the most advanced data backup that finished before the target. A differential must reference a full backup by both ID and checkpoint LSN.
2. Starting at the next required log sequence number (LSN), choose the log that reaches farthest while satisfying `first_lsn <= required < last_lsn`. Overlap is fine. A gap stops the plan.
3. Stop when a log's `last_valid_restore_time` is **strictly later** than the target. A backup's finish time alone cannot establish log coverage. This follows the SQL Server 2022+ [backupset field definitions](https://learn.microsoft.com/en-us/sql/relational-databases/system-tables/backupset-transact-sql).

## Inventory contract

Use [ledger.json](examples/ledger.json) as the schema example. Each row represents one complete backup set. Use decimal strings for LSNs to preserve precision and UTC timestamps ending in `Z`. The loader rejects mixed database identities, mixed recovery forks, duplicate IDs and unknown fields.

| Kind | Additional fields |
| --- | --- |
| All | `id`, `kind`, `database`, `fork`, `finished_at`, `last_lsn` |
| Full | `checkpoint_lsn` |
| Differential | `base_id`, `base_lsn` |
| Log | `first_lsn`, `last_valid_restore_time` |

This offline model assumes trusted metadata, stable database and fork identifiers, full recovery, single-base differentials and complete, undamaged backup sets. Exclude copy-only sets, bulk-logged changes and fork transitions. The planner never connects to SQL Server. Validate media, keys and tail-log requirements separately, then confirm recovery with an [isolated restore drill](https://learn.microsoft.com/en-us/sql/relational-databases/backup-restore/restore-a-sql-server-database-to-a-point-in-time-full-recovery-model).
