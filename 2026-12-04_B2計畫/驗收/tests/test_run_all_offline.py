#!/usr/bin/env python3
"""Unit tests for 2026-12-04_B2計畫/驗收/run_all_offline.sh (BDD -> TDD).

Tests syntax, built-in 17-step manifest completeness, custom step pass/fail/pipeline
exit-code propagation, and two-run consistency comparison without triggering recursive
full-suite execution.

Usage:
  PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
  PYTHONDONTWRITEBYTECODE=1 /opt/homebrew/bin/python3 -I -B -m unittest discover \
  -s 2026-12-04_B2計畫/驗收/tests -p 'test_run_all_offline.py' -v
"""
import json
import os
import pathlib
import stat
import subprocess
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ACCEPT_DIR = HERE.parent
PLAN_DIR = ACCEPT_DIR.parent
SCRIPT_PATH = ACCEPT_DIR / "run_all_offline.sh"

EXPECTED_STEP_NAMES = [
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
    "check_r_run_tests",
    "check_f_run_tests",
    "check_all_ac_tests",
]

EXPECTED_SYNTAX_FILES = [
    "b2.sh",
    "診斷/b2_diag.sh",
    "清理保護最小測試/b2_cleanup_lib.zsh",
    "b2離線測試/fake_docker.zsh",
    "驗收/run_all_offline.sh",
    "ui-driver/b2_ui_driver.mjs",
    "ui-driver/fake-ui/fake_gateway.mjs",
    "F階段/b2_f4_close.mjs",
    "診斷/b2_diag_probe.mjs",
    "診斷/sqlite_query.mjs",
    "b2_tools.py",
    "F階段/b2_fcheck.py",
    "端到端離線測試/run_e2e_tests.py",
    "驗收/check_clean_env.py",
    "驗收/check_diag_runs.py",
]


def clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("B2_OFFLINE_")
    }
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


def run_script(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["/bin/zsh", str(SCRIPT_PATH), *args],
        env=clean_env(env_extra),
        capture_output=True,
        text=True,
        timeout=30,
    )


class TestRunAllOffline(unittest.TestCase):
    def test_script_exists_executable_and_zsh_syntax_valid(self):
        self.assertTrue(SCRIPT_PATH.is_file(), f"找不到腳本：{SCRIPT_PATH}")
        mode = SCRIPT_PATH.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), "run_all_offline.sh 必須具備可執行權限 (chmod +x)")
        proc = subprocess.run(["/bin/zsh", "-n", str(SCRIPT_PATH)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, f"zsh -n 失敗：{proc.stderr}")

    def test_builtin_manifest_contains_all_17_steps_and_syntax_targets(self):
        with tempfile.TemporaryDirectory() as td:
            manifest_path = pathlib.Path(td) / "manifest.json"
            proc = run_script(env_extra={"B2_OFFLINE_DRY_MANIFEST": str(manifest_path)})
            self.assertEqual(proc.returncode, 0, f"dry manifest 失敗：{proc.stderr}")
            self.assertTrue(manifest_path.is_file())

            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            steps = data.get("steps")
            self.assertIsInstance(steps, list)
            self.assertEqual(len(steps), 17)
            names = [s["name"] for s in steps]
            self.assertEqual(names, EXPECTED_STEP_NAMES)

            by_name = {s["name"]: s["cmd"] for s in steps}
            syntax_cmd = by_name["syntax_check"]
            self.assertIn("/bin/zsh -n", syntax_cmd)
            self.assertIn("/opt/homebrew/bin/node --check", syntax_cmd)
            self.assertIn("-m py_compile", syntax_cmd)
            for rel in EXPECTED_SYNTAX_FILES:
                target = PLAN_DIR / rel
                self.assertIn(rel, syntax_cmd, f"syntax_check 缺少檔案：{rel}")
                self.assertTrue(target.is_file(), f"syntax_check 目標檔案不存在：{target}")

            self.assertIn("清理保護最小測試/run_tests.py", by_name["cleanup_tests"])
            self.assertIn("F階段/tests", by_name["fcheck_tests"])
            self.assertIn("test_check_clean_env.py", by_name["check_clean_env_tests"])
            self.assertIn("test_check_diag_runs.py", by_name["check_diag_runs_tests"])
            self.assertIn("test_run_all_offline.py", by_name["run_all_offline_unit_tests"])
            self.assertIn("test_diag_judge.py", by_name["diag_judge_tests"])
            self.assertIn("test_sqlite_query.py", by_name["sqlite_query_tests"])
            self.assertIn("診斷/tests/run_diag_offline_tests.py", by_name["diag_offline_tests"])
            self.assertIn("診斷/tests/run_probe_tests.py", by_name["diag_probe_tests"])
            self.assertIn("診斷/tests/run_diag_e2e_offline_test.py", by_name["diag_e2e_offline_tests"])
            self.assertIn("ui-driver/run_driver_tests.py", by_name["ui_driver_tests"])
            self.assertIn("b2離線測試/run_offline_tests.py", by_name["b2_offline_tests"])
            self.assertIn("端到端離線測試/run_e2e_tests.py", by_name["e2e_offline_tests"])
            self.assertIn("test_check_r_run.py", by_name["check_r_run_tests"])
            self.assertIn("test_check_f_run.py", by_name["check_f_run_tests"])
            self.assertIn("test_check_all_ac.py", by_name["check_all_ac_tests"])

    # @bdd-scenario: UC-4
    def test_builtin_manifest_includes_three_new_acceptance_suites_in_fixed_order(self):
        with tempfile.TemporaryDirectory() as td:
            manifest_path = pathlib.Path(td) / "manifest.json"
            proc = run_script(env_extra={"B2_OFFLINE_DRY_MANIFEST": str(manifest_path)})
            self.assertEqual(proc.returncode, 0, f"dry manifest 失敗：{proc.stderr}")
            steps = json.loads(manifest_path.read_text(encoding="utf-8"))["steps"]
            names = [s["name"] for s in steps]
            expected_tail = ["check_r_run_tests", "check_f_run_tests", "check_all_ac_tests"]
            self.assertEqual(len(steps), 17)
            self.assertEqual(names[-3:], expected_tail)
            by_name = {s["name"]: s["cmd"] for s in steps}
            self.assertIn("test_check_r_run.py", by_name["check_r_run_tests"])
            self.assertIn("test_check_f_run.py", by_name["check_f_run_tests"])
            self.assertIn("test_check_all_ac.py", by_name["check_all_ac_tests"])

    def test_custom_steps_all_pass_returns_0_and_writes_summary(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            steps_json = base / "steps.json"
            out_json = base / "out" / "summary.json"
            steps_json.write_text(
                json.dumps(
                    [
                        {"name": "step_a", "cmd": "print -r -- alpha_ok"},
                        {"name": "step_b", "cmd": "print -r -- beta_ok"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            proc = run_script("--steps-json", str(steps_json), "--out", str(out_json))
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertTrue(out_json.is_file())

            summary = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertTrue(summary["all_ok"])
            self.assertEqual(summary["total"], 2)
            self.assertEqual(summary["passed"], 2)
            self.assertEqual(summary["failed"], 0)
            self.assertEqual(summary["failed_steps"], [])
            self.assertEqual(
                summary["suite_results"],
                {"step_a": {"ok": True, "rc": 0}, "step_b": {"ok": True, "rc": 0}},
            )
            self.assertEqual(len(summary["steps"]), 2)
            for st in summary["steps"]:
                self.assertTrue(pathlib.Path(st["log"]).is_file())
                self.assertIsInstance(st["elapsed_s"], (int, float))

    def test_middle_step_failure_propagates_nonzero_and_records_exact_step(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            steps_json = base / "steps.json"
            out_json = base / "out" / "summary.json"
            steps_json.write_text(
                json.dumps(
                    [
                        {"name": "step_first", "cmd": "print -r -- first_ok"},
                        {"name": "step_middle_fail", "cmd": "print -u2 -- boom_middle; exit 7"},
                        {"name": "step_last", "cmd": "print -r -- last_ok"},
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            proc = run_script(
                env_extra={
                    "B2_OFFLINE_STEPS_FILE": str(steps_json),
                    "B2_OFFLINE_OUT_JSON": str(out_json),
                }
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(proc.returncode, 1)
            self.assertTrue(out_json.is_file())

            summary = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertFalse(summary["all_ok"])
            self.assertEqual(summary["total"], 3)
            self.assertEqual(summary["passed"], 2)
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(summary["failed_steps"], ["step_middle_fail"])
            self.assertEqual(
                summary["suite_results"],
                {
                    "step_first": {"ok": True, "rc": 0},
                    "step_middle_fail": {"ok": False, "rc": 7},
                    "step_last": {"ok": True, "rc": 0},
                },
            )
            by_name = {s["name"]: s for s in summary["steps"]}
            self.assertIn("boom_middle", pathlib.Path(by_name["step_middle_fail"]["log"]).read_text(encoding="utf-8"))

    def test_pipeline_and_stderr_failure_not_swallowed_by_tee(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            steps_json = base / "steps.json"
            out_json = base / "out" / "summary.json"
            steps_json.write_text(
                json.dumps(
                    [
                        {
                            "name": "pipe_fail_step",
                            "cmd": "(print -r -- piped_stdout; print -u2 -- piped_stderr; exit 5) | /bin/cat",
                        },
                        {
                            "name": "ok_after_pipe",
                            "cmd": "print -r -- after_ok",
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            proc = run_script("--steps-json", str(steps_json), "--out", str(out_json))
            self.assertNotEqual(proc.returncode, 0)
            summary = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertFalse(summary["all_ok"])
            self.assertEqual(summary["failed_steps"], ["pipe_fail_step"])
            self.assertEqual(summary["suite_results"]["pipe_fail_step"], {"ok": False, "rc": 5})
            self.assertEqual(summary["suite_results"]["ok_after_pipe"], {"ok": True, "rc": 0})
            log_text = pathlib.Path(summary["steps"][0]["log"]).read_text(encoding="utf-8")
            self.assertIn("piped_stdout", log_text)
            self.assertIn("piped_stderr", log_text)

    def test_empty_custom_steps_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            steps_json = base / "empty.json"
            out_json = base / "out" / "summary.json"
            steps_json.write_text("[]", encoding="utf-8")
            proc = run_script("--steps-json", str(steps_json), "--out", str(out_json))
            self.assertEqual(proc.returncode, 2)

    def test_compare_two_runs_consistency(self):
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            steps_ok = base / "steps_ok.json"
            steps_ok.write_text(
                json.dumps(
                    [
                        {"name": "s1", "cmd": "print -r -- ok1"},
                        {"name": "s2", "cmd": "print -r -- ok2"},
                    ]
                ),
                encoding="utf-8",
            )
            out1 = base / "r1" / "summary.json"
            out2 = base / "r2" / "summary.json"
            self.assertEqual(run_script("--steps-json", str(steps_ok), "--out", str(out1)).returncode, 0)
            self.assertEqual(run_script("--steps-json", str(steps_ok), "--out", str(out2)).returncode, 0)

            # 1) 兩次皆通過且集合相同 → 一致 (exit 0)
            cmp_ok = run_script("--compare", str(out1), str(out2))
            self.assertEqual(cmp_ok.returncode, 0, cmp_ok.stdout + cmp_ok.stderr)
            j_ok = json.loads(cmp_ok.stdout)
            self.assertTrue(j_ok["consistent"])
            self.assertEqual(j_ok["total_steps"], 2)
            self.assertEqual(j_ok["reasons"], [])

            # 2) 第二次其中一項失敗 → 不一致 (exit 1)
            steps_fail = base / "steps_fail.json"
            steps_fail.write_text(
                json.dumps(
                    [
                        {"name": "s1", "cmd": "print -r -- ok1"},
                        {"name": "s2", "cmd": "exit 1"},
                    ]
                ),
                encoding="utf-8",
            )
            out_fail1 = base / "rf1" / "summary.json"
            out_fail2 = base / "rf2" / "summary.json"
            self.assertEqual(run_script("--steps-json", str(steps_fail), "--out", str(out_fail1)).returncode, 1)
            self.assertEqual(run_script("--steps-json", str(steps_fail), "--out", str(out_fail2)).returncode, 1)

            cmp_diff = run_script("--compare", str(out1), str(out_fail1))
            self.assertEqual(cmp_diff.returncode, 1)
            j_diff = json.loads(cmp_diff.stdout)
            self.assertFalse(j_diff["consistent"])
            self.assertTrue(any("s2" in r for r in j_diff["reasons"]))

            # 3) 兩次皆有失敗（即使失敗集合相同）→ 不一致 (exit 1)
            cmp_both_fail = run_script("--compare", str(out_fail1), str(out_fail2))
            self.assertEqual(cmp_both_fail.returncode, 1)
            j_bf = json.loads(cmp_both_fail.stdout)
            self.assertFalse(j_bf["consistent"])
            self.assertTrue(any("all_ok" in r for r in j_bf["reasons"]))

            # 4) 步驟集合不同 → 不一致 (exit 1)
            steps_extra = base / "steps_extra.json"
            steps_extra.write_text(
                json.dumps(
                    [
                        {"name": "s1", "cmd": "print -r -- ok1"},
                        {"name": "s2", "cmd": "print -r -- ok2"},
                        {"name": "s3", "cmd": "print -r -- ok3"},
                    ]
                ),
                encoding="utf-8",
            )
            out_extra = base / "re" / "summary.json"
            self.assertEqual(run_script("--steps-json", str(steps_extra), "--out", str(out_extra)).returncode, 0)
            cmp_extra = run_script("--compare", str(out1), str(out_extra))
            self.assertEqual(cmp_extra.returncode, 1)
            self.assertFalse(json.loads(cmp_extra.stdout)["consistent"])


if __name__ == "__main__":
    unittest.main()
