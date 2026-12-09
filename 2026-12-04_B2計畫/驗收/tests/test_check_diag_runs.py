#!/usr/bin/env python3
"""Unit tests for check_diag_runs.py (BDD -> TDD).

Runs check_diag_runs.py as a subprocess using Python -I with PYTHONDONTWRITEBYTECODE=1
and verifies pass paths and all failure paths without touching any network ports.

Usage:
  PYTHONDONTWRITEBYTECODE=1 /opt/homebrew/bin/python3 -I 2026-12-04_B2計畫/驗收/tests/test_check_diag_runs.py
"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ACCEPT_DIR = HERE.parent
SCRIPT_PATH = ACCEPT_DIR / "check_diag_runs.py"


def run_cli(*args: str):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    data = None
    if proc.stdout.strip():
        data = json.loads(proc.stdout)
    return proc.returncode, data, proc.stderr


def make_clean_token_checks():
    return {
        "url_hash_contains_token": False,
        "reply": False,
        "page_text": False,
        "input_values": False,
        "aria_snapshot": False,
        "chat_html": False,
        "leak_found": False,
    }


def make_valid_run(
    base_dir: pathlib.Path,
    run_id: str,
    scenario: str = "S1",
    *,
    orig: int = 0,
    final: int = 0,
    cleanup_failed: int = 0,
    probe_rc: int = 0,
    s2: str = "-",
    r4_failed: int = 0,
    token_scan_failed: int = 0,
    info_failures: str = "",
    include_mask: bool = True,
    include_probe_result: bool = True,
    non_blocking_diag: bool = False,
) -> pathlib.Path:
    run_dir = base_dir / run_id
    ev_dir = run_dir / "evidence"
    probe_dir = ev_dir / "probe"
    chk_dir = run_dir / "cleanup-check"
    probe_dir.mkdir(parents=True, exist_ok=True)
    chk_dir.mkdir(parents=True, exist_ok=True)

    summary = {
        "run": run_id,
        "scenario": scenario,
        "orig": orig,
        "final": final,
        "cleanup_failed": cleanup_failed,
        "probe_rc": probe_rc,
        "s2": s2,
        "r4_failed": r4_failed,
        "token_scan_failed": token_scan_failed,
        "info_failures": info_failures,
    }
    (run_dir / "run-summary.json").write_text(
        json.dumps(summary, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    report_rows = [
        {"step": "browser", "ok": True, "detail": "已確認本次的瀏覽器程序都已退出"},
    ]
    if non_blocking_diag:
        report_rows.append(
            {"step": "diag", "ok": False, "detail": "non-blocking: saved: gateway.log failed: lab.tar"}
        )
    else:
        report_rows.append(
            {"step": "diag", "ok": True, "detail": "saved: gateway.log process-tree lab.tar"}
        )
    report_rows.extend([
        {"step": "container", "ok": True, "detail": "removed abcdef123456"},
        {"step": "mask", "ok": True, "detail": "{'scanned': 5, 'masked': [], 'unmaskable': []}"},
        {"step": "token", "ok": True, "detail": "token file removed"},
        {"step": "procs", "ok": True, "detail": "no ollama/runner processes"},
        {"step": "port 11439", "ok": True, "detail": "not listening"},
        {"step": "port 18960", "ok": True, "detail": "not listening"},
        {"step": "container-final", "ok": True, "detail": "absent by name and by label"},
        {"step": "exit", "ok": True, "detail": f"orig={orig} final={final} cleanup_failed={cleanup_failed}"},
    ])
    (run_dir / "cleanup-report.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in report_rows) + "\n",
        encoding="utf-8",
    )

    judge = {
        "scenario": scenario,
        "timeline_error": None,
        "messages": [],
        "missing_kinds": [],
        "s2_init": None,
        "q_ab": None,
        "q_c": None,
        "q_d": {"result": "成立", "reason": None},
    }
    (ev_dir / "judge.json").write_text(
        json.dumps(judge, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    if include_mask:
        mask_data = {"scanned": 4, "masked": [], "unmaskable": []}
        (chk_dir / "mask.json").write_text(
            json.dumps(mask_data, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    if include_probe_result:
        probe_res = {
            "spawn": {"session_key": "agent:probe:acp:1234"},
            "task": {"acpx_record_id": "rec-1", "acpx_session_id": "sid-1"},
            "exit_code": probe_rc,
            "token_checks": make_clean_token_checks(),
        }
        (probe_dir / "result.json").write_text(
            json.dumps(probe_res, ensure_ascii=False) + "\n", encoding="utf-8"
        )

    return run_dir


class TestCheckDiagRuns(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / ".scratch" / "b2-diag" / "runs"
        self.runs_dir.mkdir(parents=True)

    # ------------------------------------------------------------------
    # Pass paths
    # ------------------------------------------------------------------

    def test_single_valid_run_passes_and_emits_expected_fields(self):
        run_dir = make_valid_run(self.runs_dir, "D-S1-20261208-100000", "S1")
        rc, data, stderr = run_cli(
            "--runs-glob", str(self.runs_dir / "D-*"),
        )
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])
        self.assertEqual(data["run_count"], 1)
        self.assertEqual(data["scenario_counts"], {"S1": 1, "S2": 0, "S3": 0})
        self.assertEqual(len(data["runs"]), 1)
        item = data["runs"][0]
        for key in ("run", "scenario", "orig", "final", "cleanup_failed", "probe_rc", "s2", "r4_failed", "judge_path"):
            self.assertIn(key, item)
        self.assertEqual(item["run"], "D-S1-20261208-100000")
        self.assertEqual(item["scenario"], "S1")
        self.assertEqual(item["orig"], 0)
        self.assertEqual(item["final"], 0)
        self.assertEqual(item["cleanup_failed"], 0)
        self.assertEqual(item["probe_rc"], 0)
        self.assertEqual(item["s2"], "-")
        self.assertEqual(item["r4_failed"], 0)
        self.assertEqual(pathlib.Path(item["judge_path"]), run_dir / "evidence" / "judge.json")

    def test_six_runs_across_scenarios_with_relative_glob_nonblocking_and_diag_outcomes_pass(self):
        # 2x S1, 2x S2, 2x S3; includes non-blocking diag failure, masked text file,
        # probe_rc=60 (orig=60, final=60), and r4_failed=1 (orig=72, final=72).
        specs = [
            ("D-S2-20261208-100001", "S2", dict(s2="accepted", non_blocking_diag=True)),
            ("D-S3-20261208-100002", "S3", dict(orig=60, final=60, probe_rc=60)),
            ("D-S1-20261208-100003", "S1", dict(orig=72, final=72, r4_failed=1)),
            ("D-S2-20261208-100004", "S2", dict(s2="rejected", orig=68, final=68, include_mask=False, include_probe_result=False)),
            ("D-S3-20261208-100005", "S3", dict()),
            ("D-S1-20261208-100006", "S1", dict()),
        ]
        for rid, scen, kw in specs:
            d = make_valid_run(self.runs_dir, rid, scen, **kw)
            if rid == "D-S1-20261208-100006":
                # masked text files are already cleared; unmaskable is still empty
                (d / "cleanup-check" / "mask.json").write_text(
                    json.dumps({"scanned": 12, "masked": [str(d / "evidence" / "gateway.log")], "unmaskable": []}),
                    encoding="utf-8",
                )

        rc, data, stderr = run_cli(
            "--runs-glob", ".scratch/b2-diag/runs/D-*",
            "--root", str(self.tmp),
            "--min-runs", "1",
            "--max-runs", "6",
        )
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["run_count"], 6)
        self.assertEqual(data["scenario_counts"], {"S1": 2, "S2": 2, "S3": 2})
        self.assertEqual([r["run"] for r in data["runs"]], sorted(s[0] for s in specs))

    # ------------------------------------------------------------------
    # Global count / scenario / uniqueness failures
    # ------------------------------------------------------------------

    def test_no_matching_runs_fails(self):
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["run_count"], 0)
        self.assertTrue(data["problems"])

    def test_below_min_runs_fails(self):
        make_valid_run(self.runs_dir, "D-S1-20261208-100000", "S1")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"), "--min-runs", "2")
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_exceeds_max_runs_fails(self):
        for i in range(1, 8):
            scen = ("S1", "S2", "S3")[(i - 1) % 3]
            make_valid_run(self.runs_dir, f"D-{scen}-20261208-10000{i}", scen)
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"), "--max-runs", "6")
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["run_count"], 7)

    def test_single_scenario_more_than_two_fails(self):
        for i in range(1, 4):
            make_valid_run(self.runs_dir, f"D-S1-20261208-10000{i}", "S1")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertEqual(data["scenario_counts"]["S1"], 3)

    def test_duplicate_directory_names_fail(self):
        sub_a = self.runs_dir / "batch_a"
        sub_b = self.runs_dir / "batch_b"
        make_valid_run(sub_a, "D-S1-20261208-100001", "S1")
        make_valid_run(sub_b, "D-S1-20261208-100001", "S1")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "batch_*" / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_duplicate_run_id_in_summary_fails(self):
        d1 = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")
        d2 = make_valid_run(self.runs_dir, "D-S1-20261208-100002", "S1")
        s2 = json.loads((d2 / "run-summary.json").read_text(encoding="utf-8"))
        s2["run"] = "D-S1-20261208-100001"
        (d2 / "run-summary.json").write_text(json.dumps(s2), encoding="utf-8")
        # Ensure judge exists in d1 & d2
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    # ------------------------------------------------------------------
    # run-summary.json failures
    # ------------------------------------------------------------------

    def test_cleanup_failed_nonzero_fails(self):
        make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1", cleanup_failed=1)
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_token_scan_failed_nonzero_fails(self):
        make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1", token_scan_failed=1)
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_forbidden_orig_and_final_codes_fail(self):
        cases = [
            (63, 63),
            (65, 65),
            (67, 67),
            (0, 70),
            (70, 70),
        ]
        for orig, final in cases:
            with self.subTest(orig=orig, final=final):
                tmp_sub = self.tmp / f"case_{orig}_{final}"
                tmp_sub.mkdir()
                make_valid_run(tmp_sub, "D-S1-20261208-100001", "S1", orig=orig, final=final)
                rc, data, _ = run_cli("--runs-glob", str(tmp_sub / "D-*"))
                self.assertEqual(rc, 1, f"expected failure for orig={orig} final={final}, got {data}")
                self.assertFalse(data["ok"])

    def test_missing_or_corrupt_run_summary_fails(self):
        d1 = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")
        (d1 / "run-summary.json").unlink()
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        (d1 / "run-summary.json").write_text("{broken json", encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    # ------------------------------------------------------------------
    # cleanup-report.jsonl failures
    # ------------------------------------------------------------------

    def test_cleanup_report_blocking_ok_false_fails(self):
        d = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")
        rows = [
            {"step": "container", "ok": False, "detail": "still present: abc123"},
            {"step": "exit", "ok": True, "detail": "orig=0 final=0 cleanup_failed=0"},
        ]
        (d / "cleanup-report.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_cleanup_report_missing_or_bad_exit_line_fails(self):
        d = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")

        # Last line is not exit
        rows = [
            {"step": "exit", "ok": True, "detail": "orig=0 final=0 cleanup_failed=0"},
            {"step": "procs", "ok": True, "detail": "no procs"},
        ]
        (d / "cleanup-report.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # Last line exit has cleanup_failed=1
        rows = [{"step": "exit", "ok": True, "detail": "orig=0 final=70 cleanup_failed=1"}]
        (d / "cleanup-report.jsonl").write_text(json.dumps(rows[0]) + "\n", encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # Corrupted JSONL line
        (d / "cleanup-report.jsonl").write_text(
            '{"step":"exit","ok":true,"detail":"cleanup_failed=0"}\n{not json\n', encoding="utf-8"
        )
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # Missing file
        (d / "cleanup-report.jsonl").unlink()
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    # ------------------------------------------------------------------
    # evidence/judge.json failures
    # ------------------------------------------------------------------

    def test_missing_or_corrupt_judge_json_fails(self):
        d = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")
        (d / "evidence" / "judge.json").unlink()
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        (d / "evidence" / "judge.json").write_text("{invalid json", encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # Scenario mismatch in judge.json
        (d / "evidence" / "judge.json").write_text(json.dumps({"scenario": "S2"}), encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    # ------------------------------------------------------------------
    # cleanup-check/mask.json failures
    # ------------------------------------------------------------------

    def test_mask_json_unmaskable_or_corrupt_fails(self):
        d = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")
        (d / "cleanup-check" / "mask.json").write_text(
            json.dumps({"scanned": 3, "masked": [], "unmaskable": ["evidence/diag/lab.tar"]}),
            encoding="utf-8",
        )
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        (d / "cleanup-check" / "mask.json").write_text("not-json", encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    # ------------------------------------------------------------------
    # evidence/probe/result.json token_checks failures
    # ------------------------------------------------------------------

    def test_probe_result_token_checks_leak_or_error_fails(self):
        d = make_valid_run(self.runs_dir, "D-S1-20261208-100001", "S1")
        res_path = d / "evidence" / "probe" / "result.json"

        # leak_found: true
        tc = make_clean_token_checks()
        tc["leak_found"] = True
        tc["page_text"] = True
        res_path.write_text(json.dumps({"exit_code": 0, "token_checks": tc}), encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # dom_files_skipped_token > 0
        tc = make_clean_token_checks()
        tc["dom_files_skipped_token"] = 1
        res_path.write_text(json.dumps({"exit_code": 0, "token_checks": tc}), encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # grab error during token_checks
        tc = make_clean_token_checks()
        tc["page_text_error"] = "timeout"
        res_path.write_text(json.dumps({"exit_code": 0, "token_checks": tc}), encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # Corrupt result.json
        res_path.write_text("{corrupt", encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # url_hash_contains_token: true
        tc = make_clean_token_checks()
        tc["url_hash_contains_token"] = True
        res_path.write_text(json.dumps({"exit_code": 0, "token_checks": tc}), encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # token_checks.ok = false
        res_path.write_text(json.dumps({"exit_code": 0, "token_checks": {"ok": False}}), encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_invalid_scenario_and_non_dir_match_fail(self):
        make_valid_run(self.runs_dir, "D-S4-20261208-100001", "S4")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        # Non-directory match
        bad_file = self.runs_dir / "D-S1-not-a-dir"
        bad_file.write_text("oops", encoding="utf-8")
        rc, data, _ = run_cli("--runs-glob", str(self.runs_dir / "D-S1-not*"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
