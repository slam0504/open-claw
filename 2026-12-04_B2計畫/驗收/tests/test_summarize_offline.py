#!/usr/bin/env python3
"""Unit tests for summarize_offline.py (BDD -> TDD).

Runs summarize_offline.py against isolated temporary fixtures and performs
read-only verification against historical M9 data when present.

Usage:
  /opt/homebrew/bin/python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/驗收/tests -p 'test_summarize_offline.py' -v
"""
# @bdd-scenario: UC-5
import hashlib
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ACCEPT_DIR = HERE.parent
PLAN_DIR = ACCEPT_DIR.parent
ROOT_DIR = PLAN_DIR.parent
SCRIPT_PATH = ACCEPT_DIR / "summarize_offline.py"
M9_SUMMARY_PATH = ROOT_DIR / ".scratch" / "b2-final" / "m9-runs" / "offline-all-summary.json"
M9_STEPS_PATH = ROOT_DIR / ".scratch" / "b2-final" / "m9-runs" / "run-meta" / "step-results.jsonl"

SUITES_14 = (
    "syntax_check",
    "cleanup_tests",
    "fcheck_tests",
    "check_clean_env_tests",
    "check_diag_runs_tests",
    "run_all_offline_unit_tests",
    "diag_judge_tests",
    "sqlite_query_tests",
    "diag_offline_tests",
    "diag_probe_tests",
    "diag_e2e_offline_tests",
    "ui_driver_tests",
    "b2_offline_tests",
    "e2e_offline_tests",
)
SUITES_17 = SUITES_14 + (
    "check_r_run_tests",
    "check_f_run_tests",
    "check_all_ac_tests",
)


def _load_module():
    spec = importlib.util.spec_from_file_location("_test_summarize_offline_mod", str(SCRIPT_PATH))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_summarize_offline_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )


def _write_offline_fixture(
    base_dir: pathlib.Path,
    suites: tuple[str, ...],
    rc_overrides: dict[str, int] | None = None,
    *,
    summary_rc_overrides: dict[str, int] | None = None,
    jsonl_rc_overrides: dict[str, int] | None = None,
    jsonl_suites: tuple[str, ...] | None = None,
) -> tuple[pathlib.Path, pathlib.Path]:
    """建立合成的 offline-all-summary.json 與 run-meta/step-results.jsonl。"""
    rc_map = rc_overrides or {}
    sum_rc_map = {**rc_map, **(summary_rc_overrides or {})}
    row_rc_map = {**rc_map, **(jsonl_rc_overrides or {})}

    steps = []
    suite_results = {}
    failed_steps = []
    for name in suites:
        rc = sum_rc_map.get(name, 0)
        ok = rc == 0
        if not ok:
            failed_steps.append(name)
        steps.append(
            {
                "name": name,
                "cmd": f"/bin/echo {name}",
                "rc": rc,
                "ok": ok,
                "elapsed_s": 0.1,
                "log": str(base_dir / "logs" / f"{name}.log"),
            }
        )
        suite_results[name] = {"ok": ok, "rc": rc}

    summary = {
        "all_ok": len(steps) > 0 and len(failed_steps) == 0,
        "total": len(steps),
        "passed": len(steps) - len(failed_steps),
        "failed": len(failed_steps),
        "failed_steps": failed_steps,
        "suite_results": suite_results,
        "steps": steps,
    }
    summary_path = base_dir / "offline-all-summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    steps_path = base_dir / "run-meta" / "step-results.jsonl"
    steps_path.parent.mkdir(parents=True, exist_ok=True)
    target_jsonl_suites = jsonl_suites if jsonl_suites is not None else suites
    jsonl_lines = []
    for name in target_jsonl_suites:
        rc = row_rc_map.get(name, 0)
        jsonl_lines.append(
            json.dumps(
                {
                    "name": name,
                    "cmd": f"/bin/echo {name}",
                    "rc": rc,
                    "ok": rc == 0,
                    "elapsed_s": 0.1,
                    "log": str(base_dir / "logs" / f"{name}.log"),
                },
                ensure_ascii=False,
            )
        )
    steps_path.write_text("\n".join(jsonl_lines) + "\n", encoding="utf-8")
    return summary_path, steps_path


class TestSummarizeOffline(unittest.TestCase):
    """summarize_offline.py 單元測試（UC-5）。"""

    # @bdd-scenario: UC-5
    def test_consistent_14_suites_pass_compact_json_and_sha256(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, steps_path = _write_offline_fixture(pathlib.Path(tmp), SUITES_14)
            proc = _run_cli("--summary", str(summary_path))
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(proc.stderr, "")

            raw_out = proc.stdout.rstrip("\n")
            self.assertNotIn("\n", raw_out)
            self.assertNotIn(": ", raw_out)
            self.assertNotIn(", ", raw_out)

            data = json.loads(raw_out)
            self.assertEqual(data["total"], 14)
            self.assertEqual(data["failed"], [])
            self.assertIs(data["steps_verified"], True)
            self.assertEqual(
                data["suites"],
                [{"name": name, "exit_code": 0} for name in SUITES_14],
            )
            self.assertEqual(
                data["sources"],
                [
                    {"path": str(summary_path), "sha256": _sha256_file(summary_path)},
                    {"path": str(steps_path), "sha256": _sha256_file(steps_path)},
                ],
            )

    # @bdd-scenario: UC-5
    def test_consistent_17_suites_pass_and_out_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            summary_path, steps_path = _write_offline_fixture(tmp_dir, SUITES_17)
            out_path = tmp_dir / "nested" / "brief.json"
            proc = _run_cli(
                "--summary",
                str(summary_path),
                "--steps",
                str(steps_path),
                "--out",
                str(out_path),
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertTrue(out_path.exists())
            file_text = out_path.read_text(encoding="utf-8")
            self.assertEqual(file_text, proc.stdout)
            self.assertEqual(len(file_text.splitlines()), 1)

            data = json.loads(file_text)
            self.assertEqual(data["total"], 17)
            self.assertEqual(data["failed"], [])
            self.assertIs(data["steps_verified"], True)
            self.assertEqual(len(data["suites"]), 17)
            self.assertEqual(data["sources"][0]["sha256"], _sha256_file(summary_path))
            self.assertEqual(data["sources"][1]["sha256"], _sha256_file(steps_path))

    # @bdd-scenario: UC-5
    def test_consistent_failure_suite_reported_when_both_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, _ = _write_offline_fixture(
                pathlib.Path(tmp),
                SUITES_14,
                rc_overrides={"cleanup_tests": 2, "b2_offline_tests": 1},
            )
            proc = _run_cli("--summary", str(summary_path))
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["total"], 14)
            self.assertEqual(data["failed"], ["cleanup_tests", "b2_offline_tests"])
            self.assertIs(data["steps_verified"], True)
            by_name = {item["name"]: item["exit_code"] for item in data["suites"]}
            self.assertEqual(by_name["cleanup_tests"], 2)
            self.assertEqual(by_name["b2_offline_tests"], 1)

    # @bdd-scenario: UC-5
    def test_missing_step_in_jsonl_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, _ = _write_offline_fixture(
                pathlib.Path(tmp),
                SUITES_14,
                jsonl_suites=SUITES_14[:-1],
            )
            proc = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertIn("缺少步驟", proc.stderr)
            self.assertIn(SUITES_14[-1], proc.stderr)

    # @bdd-scenario: UC-5
    def test_extra_step_in_jsonl_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, _ = _write_offline_fixture(
                pathlib.Path(tmp),
                SUITES_14,
                jsonl_suites=SUITES_14 + ("unexpected_extra_suite",),
            )
            proc = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertIn("含多餘步驟", proc.stderr)
            self.assertIn("unexpected_extra_suite", proc.stderr)

    # @bdd-scenario: UC-5
    def test_duplicate_step_in_jsonl_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, _ = _write_offline_fixture(
                pathlib.Path(tmp),
                SUITES_14,
                jsonl_suites=SUITES_14[:-1] + (SUITES_14[0],),
            )
            proc = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertIn("重複出現步驟", proc.stderr)
            self.assertIn(SUITES_14[0], proc.stderr)

    # @bdd-scenario: UC-5
    def test_order_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            swapped = (SUITES_14[1], SUITES_14[0]) + SUITES_14[2:]
            summary_path, _ = _write_offline_fixture(
                pathlib.Path(tmp),
                SUITES_14,
                jsonl_suites=swapped,
            )
            proc = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertIn("順序不一致", proc.stderr)

    # @bdd-scenario: UC-5
    def test_mismatched_rc_between_summary_and_jsonl_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, _ = _write_offline_fixture(
                pathlib.Path(tmp),
                SUITES_14,
                jsonl_rc_overrides={"fcheck_tests": 1},
            )
            proc = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, "")
            self.assertIn("fcheck_tests", proc.stderr)
            self.assertIn("不一致", proc.stderr)

    # @bdd-scenario: UC-5
    def test_missing_or_invalid_inputs_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = pathlib.Path(tmp)
            missing_summary = tmp_dir / "missing-summary.json"
            proc1 = _run_cli("--summary", str(missing_summary))
            self.assertNotEqual(proc1.returncode, 0)
            self.assertIn("缺少檔案", proc1.stderr)

            summary_path, steps_path = _write_offline_fixture(tmp_dir, SUITES_14)
            steps_path.unlink()
            proc2 = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc2.returncode, 0)
            self.assertIn("缺少檔案", proc2.stderr)

            steps_path.write_text("{bad json\n", encoding="utf-8")
            proc3 = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc3.returncode, 0)
            self.assertIn("不是合法 JSON", proc3.stderr)

            summary_path.write_text("{bad json\n", encoding="utf-8")
            proc4 = _run_cli("--summary", str(summary_path))
            self.assertNotEqual(proc4.returncode, 0)
            self.assertIn("不是合法 JSON", proc4.stderr)

    # @bdd-scenario: UC-5
    def test_cli_help_and_bad_args(self):
        proc_help = _run_cli("--help")
        self.assertEqual(proc_help.returncode, 0)
        self.assertIn("--summary", proc_help.stdout)

        proc_missing = _run_cli()
        self.assertEqual(proc_missing.returncode, 2)

    # @bdd-scenario: UC-5
    def test_pure_functions_direct_api(self):
        mod = _load_module()
        with tempfile.TemporaryDirectory() as tmp:
            summary_path, steps_path = _write_offline_fixture(pathlib.Path(tmp), SUITES_14)
            payload = mod.build_compact_summary(summary_path, steps_path)
            rendered = mod.format_compact_json(payload)
            self.assertNotIn("\n", rendered)
            self.assertEqual(payload["total"], 14)
            self.assertIs(payload["steps_verified"], True)

    # @bdd-scenario: UC-5
    def test_historical_m9_readonly_verification(self):
        if not M9_SUMMARY_PATH.exists() or not M9_STEPS_PATH.exists():
            self.skipTest("未驗證：本機缺 .scratch 歷史 M9 摘要")

        proc = _run_cli("--summary", str(M9_SUMMARY_PATH))
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        raw_out = proc.stdout.rstrip("\n")
        self.assertNotIn("\n", raw_out)
        data = json.loads(raw_out)
        self.assertEqual(data["total"], 14)
        self.assertEqual(data["failed"], [])
        self.assertIs(data["steps_verified"], True)
        self.assertEqual(len(data["suites"]), 14)
        self.assertEqual(
            data["sources"],
            [
                {"path": str(M9_SUMMARY_PATH), "sha256": _sha256_file(M9_SUMMARY_PATH)},
                {"path": str(M9_STEPS_PATH), "sha256": _sha256_file(M9_STEPS_PATH)},
            ],
        )


if __name__ == "__main__":
    unittest.main()
