import json
import subprocess
import sys
import unittest
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory

from restore_path import NoPath, inventory, plan, utc

ROOT = Path(__file__).resolve().parents[1]
DEMO = (ROOT / "examples/ledger.json").read_text()
TARGET = "2026-03-08T02:12:00Z"


def steps(rows, at=TARGET):
    return [b.id for b in plan(inventory(json.dumps(rows)), utc(at))]


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.rows = json.loads(DEMO)
        self.full, self.diff, self.early, self.late = self.rows

    def test_inventory_order_is_irrelevant(self):
        expected = ["full-0000", "diff-0200", "log-0210", "log-0220"]
        for rows in permutations(self.rows):
            self.assertEqual(steps(rows), expected)

    def test_full_and_overlapping_log_suffice(self):
        self.late["first_lsn"] = self.full["last_lsn"]
        self.assertEqual(steps([self.full, self.late]), ["full-0000", "log-0220"])

    def test_wrong_differential_base_does_not_bridge_gap(self):
        for field in ("base_lsn", "base_id"):
            row = dict(self.diff, **{field: "123"})
            with self.subTest(field=field), self.assertRaisesRegex(NoPath, "LSN gap"):
                steps([self.full, row, self.early, self.late])

    def test_a_missing_full_cannot_be_substituted(self):
        with self.assertRaisesRegex(NoPath, "no full"):
            steps(self.rows[1:])

    def test_overlapping_log_reaching_farthest_wins(self):
        wide = dict(self.late, id="wide", first_lsn=self.early["first_lsn"])
        self.assertEqual(steps([*self.rows, wide]), ["full-0000", "diff-0200", "wide"])

    def test_a_log_ending_at_cursor_does_not_cover_it(self):
        self.early["last_lsn"] = self.diff["last_lsn"]
        with self.assertRaisesRegex(NoPath, "LSN gap"):
            steps(self.rows)

    def test_target_at_upper_bound_requires_another_log(self):
        at = self.early["last_valid_restore_time"]
        self.assertEqual(steps(self.rows, at)[-1], "log-0220")
        with self.assertRaisesRegex(NoPath, "exhausted"):
            steps(self.rows[:-1], at)

    def test_stop_at_first_proven_bound(self):
        self.assertEqual(steps(self.rows, "2026-03-08T02:09:56Z")[-1], "log-0210")

    def test_finish_time_is_not_log_coverage(self):
        with self.assertRaisesRegex(NoPath, "exhausted"):
            steps(self.rows, "2026-03-08T02:20:00Z")

    def test_data_backup_must_finish_before_target(self):
        with self.assertRaisesRegex(NoPath, "LSN gap"):
            steps(self.rows, self.diff["finished_at"])
        with self.assertRaisesRegex(NoPath, "no full"):
            steps(self.rows, self.full["finished_at"])


class ValidationTests(unittest.TestCase):
    def test_mixed_sources_and_invalid_metadata(self):
        for change in (
            {"database": "other"},
            {"fork": "branch"},
            {"id": "log-0210"},
            {"id": "bad\nname"},
            {"first_lsn": True},
            {"first_lsn": 100},
            {"first_lsn": "12.5"},
            {"first_lsn": "1" * 26},
            {"last_lsn": "1"},
            {"finished_at": "2026-03-08T02:20:00"},
            {"last_valid_restore_time": None},
            {"last_valid_restore_time": "2026-03-08T02:01:00Z"},
            {"last_valid_restore_time": "2026-03-08T02:29:00Z"},
            {"has_bulk_logged_data": True},
            {"kind": "snapshot"},
        ):
            rows = json.loads(DEMO)
            rows[-1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                inventory(json.dumps(rows))

    def test_invalid_json_and_duplicate_keys(self):
        for text in ("{", "[]", "true", '[{"id": 1, "id": 2}]'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                inventory(text)

    def test_missing_time_bound_is_fatal(self):
        rows = json.loads(DEMO)
        del rows[-1]["last_valid_restore_time"]
        with self.assertRaisesRegex(ValueError, "last_valid_restore_time"):
            inventory(json.dumps(rows))


class CliTests(unittest.TestCase):
    def run_cli(self, filename, *options):
        return subprocess.run(
            [sys.executable, "restore_path.py", filename, "--at", TARGET, *options],
            cwd=ROOT, text=True, capture_output=True,
        )

    def test_json_and_exit_codes(self):
        for path, code, status in (
            ("examples/ledger.json", 0, "candidate"),
            ("examples/gap.json", 1, "no_path"),
            ("missing.json", 2, "invalid_input"),
        ):
            with self.subTest(path=path):
                result = self.run_cli(path, "--json")
                self.assertEqual(result.returncode, code)
                self.assertEqual(result.stderr, "")
                data = json.loads(result.stdout)
                self.assertEqual(data["status"], status)
                self.assertNotIn("excluded", data)
                if code == 0:
                    self.assertEqual(data["steps"][-1]["last_lsn"], "50000000037000001")
                else:
                    self.assertNotIn("steps", data)

    def test_human_error_contains_missing_interval(self):
        result = self.run_cli("examples/gap.json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("[50000000022000001, 50000000029000001)", result.stderr)

    def test_exclusion_reproduces_gap_fixture(self):
        result = self.run_cli("examples/ledger.json", "--exclude", "log-0210", "--json")
        gap = self.run_cli("examples/gap.json", "--json")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout), {
            **json.loads(gap.stdout), "excluded": ["log-0210"],
        })

    def test_repeated_exclusions_report_all_unavailable(self):
        flags = [arg for row in json.loads(DEMO) for arg in ("--exclude", row["id"])]
        result = self.run_cli("examples/ledger.json", *flags, "--exclude", "log-0210", "--json")
        self.assertEqual(result.returncode, 1)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "no_path")
        self.assertIn("all backup sets", data["reason"])
        self.assertEqual(data["excluded"], ["diff-0200", "full-0000", "log-0210", "log-0220"])

    def test_unknown_id_is_an_input_error(self):
        result = self.run_cli("examples/ledger.json", "--exclude", "typo", "--json")
        self.assertEqual(result.returncode, 2)
        data = json.loads(result.stdout)
        self.assertEqual(data["status"], "invalid_input")
        self.assertIn("typo", data["reason"])

    def test_excluded_rows_are_still_validated(self):
        rows = json.loads(DEMO)
        rows[-1]["fork"] = "other"
        with TemporaryDirectory() as folder:
            path = Path(folder) / "mixed.json"
            path.write_text(json.dumps(rows))
            result = self.run_cli(path, "--exclude", "log-0220", "--json")
        self.assertEqual(result.returncode, 2)
        self.assertIn("recovery fork", json.loads(result.stdout)["reason"])

    def test_can_use_alternative_log_without_modifying_input(self):
        rows = json.loads(DEMO)
        rows.append(dict(rows[-1], id="spare"))
        with TemporaryDirectory() as folder:
            path = Path(folder) / "spare.json"
            path.write_text(json.dumps(rows))
            result = self.run_cli(path, "--exclude", "log-0220", "--json")
            self.assertEqual(path.read_text(), json.dumps(rows))
        self.assertEqual(result.returncode, 0)
        data = json.loads(result.stdout)
        self.assertEqual(data["excluded"], ["log-0220"])
        self.assertEqual(data["steps"][-1]["id"], "spare")
