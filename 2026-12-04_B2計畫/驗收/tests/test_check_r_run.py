#!/usr/bin/env python3
"""Unit tests for check_r_run.py (BDD -> TDD).

Runs check_r_run.py as a subprocess using Python -I -B with PYTHONDONTWRITEBYTECODE=1
and verifies pass paths, parameter errors, and all failure paths using realistic
R-run and batch-ledger fixtures in temporary directories.

Usage:
  python3 -I -B 2026-12-04_B2計畫/驗收/tests/test_check_r_run.py -v
  python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/驗收/tests -p 'test_*.py' -v
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ACCEPT_DIR = HERE.parent
SCRIPT_PATH = ACCEPT_DIR / "check_r_run.py"

DEFAULT_RUN_ID = "R-20261209-150000"
DEFAULT_BATCH_ID = "b2r-batch-20261209-01"


def run_cli(*args: str):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    data = None
    if proc.stdout.strip():
        data = json.loads(proc.stdout)
    return proc.returncode, data, proc.stderr


def build_valid_summary(run_id: str, batch_id: str) -> dict:
    return {
        "run": run_id,
        "階段": "R（失敗路徑演練）",
        "退出碼": {
            "原始": 99,
            "最終": 99,
            "說明": "R 全程完成時原始退出碼應為 99（R5 刻意失敗）",
        },
        "前置": {"結果": "通過", "失敗步驟": [], "未執行步驟": [], "步驟": []},
        "串接": {"結果": "通過", "失敗步驟": [], "未執行步驟": [], "步驟": []},
        "格式": {"結果": "不適用", "說明": "R 階段只送合成短任務"},
        "證據保存": {"結果": "通過", "失敗步驟": [], "未執行步驟": [], "步驟": []},
        "清理": {
            "結果": "通過",
            "R5 刻意失敗是否在 Ollama 與容器都運作中觸發": True,
            "清理失敗旗標": 0,
            "失敗步驟": [],
            "步驟": [],
        },
        "授權": {"batch_id": batch_id, "seq": 1, "max_runs": 2, "auth_sha256": "a" * 64},
        "環境": {"env_id": "e" * 64, "environment": {"model": "qwen3.6:35b-mlx"}},
        "R 整體": "通過（仍須交使用者審查，不會自動進入 F）",
    }


def build_valid_steps(*, include_info_failures: bool = False) -> list[dict]:
    rows = [
        {"group": "前置", "step": "R-auth", "kind": "gate", "ok": True, "detail": "批次授權檢查通過", "at": "15:00:01"},
        {"group": "前置", "step": "R0", "kind": "gate", "ok": True, "detail": "前置檢查通過", "at": "15:00:05"},
        {"group": "串接", "step": "R1", "kind": "gate", "ok": True, "detail": "Ollama HTTP 200", "at": "15:00:15"},
        {
            "group": "串接",
            "step": "R2",
            "kind": "gate",
            "ok": True,
            "detail": "容器 abcdef123456 已啟動；UI 回 200、容器能連 Ollama、doctor 沒有基準以外的 finding、已初始化主工作階段 agent:probe:main",
            "at": "15:00:35",
        },
        {"group": "串接", "step": "R3", "kind": "gate", "ok": True, "detail": "瀏覽器程式已送件並取得回覆", "at": "15:01:20"},
        {"group": "證據保存", "step": "R4-M1", "kind": "info", "ok": True, "detail": "export-trajectory ok", "at": "15:01:30"},
    ]
    if include_info_failures:
        rows.extend([
            {"group": "證據保存", "step": "R4-M2", "kind": "info", "ok": False, "detail": "SQLite 候選證據未通過（只記錄）", "at": "15:01:32"},
            {"group": "證據保存", "step": "R4-gateway-turn", "kind": "info", "ok": False, "detail": "只記錄", "at": "15:01:33"},
        ])
    rows.extend([
        {"group": "證據保存", "step": "R4", "kind": "gate", "ok": True, "detail": "export-trajectory=1", "at": "15:01:35"},
        {"group": "串接", "step": "R4-reply", "kind": "gate", "ok": True, "detail": "正規化後全文相同", "at": "15:01:36"},
        {"group": "清理", "step": "R5", "kind": "gate", "ok": True, "detail": "刻意以 99 結束", "at": "15:01:40"},
    ])
    return rows


def build_valid_cleanup_report() -> list[dict]:
    return [
        {"step": "browser", "ok": True, "detail": "已確認本次的瀏覽器程序都已退出"},
        {"step": "browser", "ok": True, "detail": "資料目錄已刪除"},
        {"step": "diag", "ok": True, "detail": "saved: gateway.log process-tree lab.tar"},
        {"step": "container", "ok": True, "detail": "removed abcdef123456 (state was running)"},
        {"step": "mask", "ok": True, "detail": "{\"scanned\": 5, \"masked\": [], \"unmaskable\": []}"},
        {"step": "token", "ok": True, "detail": "token file removed"},
        {"step": "procs", "ok": True, "detail": "no ollama/runner processes"},
        {"step": "port 11439", "ok": True, "detail": "not listening"},
        {"step": "port 18960", "ok": True, "detail": "not listening"},
        {"step": "container-final", "ok": True, "detail": "absent by name and by label"},
        {"step": "exit", "ok": True, "detail": "orig=99 final=99 cleanup_failed=0"},
        {"step": "auth-close", "ok": True, "detail": "批次帳冊的結束紀錄已寫入"},
    ]


def build_valid_ledger_rows(run_id: str) -> list[dict]:
    return [
        {
            "event": "start",
            "run_id": run_id,
            "at": "2026-12-09T15:00:01+08:00",
            "auth_sha256": "a" * 64,
            "env_id": "e" * 64,
            "executor": "agent",
            "seq": 1,
        },
        {
            "event": "end",
            "run_id": run_id,
            "at": "2026-12-09T15:02:00+08:00",
            "orig": 99,
            "final": 99,
            "cleanup_failed": 0,
            "ui_exit": 0,
            "verdict": "通過（仍須交使用者審查，不會自動進入 F）",
            "stop_batch": None,
        },
    ]


def create_valid_fixture(
    root: pathlib.Path,
    run_id: str = DEFAULT_RUN_ID,
    batch_id: str = DEFAULT_BATCH_ID,
    *,
    include_info_failures: bool = False,
) -> tuple[pathlib.Path, pathlib.Path]:
    run_dir = root / "runs" / run_id
    batch_dir = root / "batches" / batch_id
    ev_dir = run_dir / "evidence"
    r3_ui = ev_dir / "R3-ui"
    r4_dir = ev_dir / "R4"
    m1_dir = r4_dir / "m1-trajectory" / "trajectory-exports" / "openclaw-trajectory-test"
    r3_ui.mkdir(parents=True, exist_ok=True)
    m1_dir.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(parents=True, exist_ok=True)

    nonce = f"B2R-{run_id[2:]}" if run_id.startswith("R-") else "B2R-test"
    session_key = "agent:probe:acp:12345678-1234-4123-8123-1234567890ab"
    session_id = "11111111-2222-4333-8444-555555555555"
    reply_body = f"1. 今天下午三點開會。\n{nonce}"

    (run_dir / "summary.json").write_text(
        json.dumps(build_valid_summary(run_id, batch_id), ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    (run_dir / "steps.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in build_valid_steps(include_info_failures=include_info_failures)) + "\n",
        encoding="utf-8",
    )
    (run_dir / "cleanup-report.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in build_valid_cleanup_report()) + "\n",
        encoding="utf-8",
    )
    (ev_dir / "R2-session-create-check.json").write_text(
        json.dumps({"valid": True, "ok": True, "key": "agent:probe:main", "sessionId": "sid-123", "problems": []}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (r4_dir / "session-key.txt").write_text(session_key + "\n", encoding="utf-8")
    (r4_dir / "reply-check.json").write_text(
        json.dumps({
            "kind": "gateway-reply",
            "ok": True,
            "bundle": "trajectory-exports/openclaw-trajectory-test",
            "gateway_reply": reply_body,
            "exact_equal": True,
            "normalized_equal": True,
            "problems": [],
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (m1_dir / "manifest.json").write_text(
        json.dumps({
            "traceSchema": "openclaw-trajectory",
            "schemaVersion": 1,
            "sessionId": session_id,
            "sessionKey": session_key,
            "eventCount": 3,
        }) + "\n",
        encoding="utf-8",
    )
    events = [
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "runtime", "type": "session.started", "seq": 1, "sourceSeq": 1},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "user.message", "seq": 2, "sourceSeq": 1, "entryId": "e1", "data": {"message": {"role": "user", "content": f"請整理並寫出代碼 {nonce}"}}},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "assistant.message", "seq": 3, "sourceSeq": 2, "entryId": "e2", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": reply_body}]}}},
    ]
    (m1_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    (r3_ui / "result.json").write_text(
        json.dumps({
            "exit_code": 0,
            "failed_step": None,
            "error": None,
            "spawn": {"session_key": session_key},
            "task": {"nonce": nonce, "acpx_session_id": session_id, "acpx_record_id": session_key},
            "token_checks": {
                "url_hash_contains_token": False,
                "reply": False,
                "page_text": False,
                "input_values": False,
                "aria_snapshot": False,
                "chat_html": False,
                "leak_found": False,
            },
            "browser": {"closed_confirmed": True, "leftover_pids": []},
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (r3_ui / "reply.txt").write_text(reply_body + "\n", encoding="utf-8")
    (batch_dir / "ledger.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in build_valid_ledger_rows(run_id)) + "\n",
        encoding="utf-8",
    )
    return run_dir, batch_dir


class TestCheckRRun(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="test-check-r-run-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 1. 完整通過的 R run → exit 0、ok=True、problems=[]、--out 寫出合法 JSON
    def test_valid_r_run_passes_and_writes_out(self):
        run_dir, batch_dir = create_valid_fixture(self.tmp, include_info_failures=True)
        out_path = self.tmp / "out" / "r-verify.json"
        rc, data, stderr = run_cli("--run", str(run_dir), "--batch", str(batch_dir), "--out", str(out_path))
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])
        self.assertTrue(all(data["checks"].values()))
        self.assertTrue(out_path.is_file())
        written = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(written, data)

    # 2. summary.json 任一組失敗或 R 整體不通過 / run 名稱不符 → exit 1
    def test_summary_group_or_overall_failures(self):
        for group_name in ("前置", "串接", "證據保存", "清理"):
            with self.subTest(group=group_name, case="verdict_fail"):
                sub = self.tmp / f"g-{group_name}-v"
                run_dir, batch_dir = create_valid_fixture(sub)
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                summary[group_name]["結果"] = "不通過"
                (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["run_and_summary"])

            with self.subTest(group=group_name, case="failed_steps_nonempty"):
                sub = self.tmp / f"g-{group_name}-f"
                run_dir, batch_dir = create_valid_fixture(sub)
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                summary[group_name]["失敗步驟"] = ["X"]
                (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])

        for group_name in ("前置", "串接", "證據保存"):
            with self.subTest(group=group_name, case="missing_steps_nonempty"):
                sub = self.tmp / f"g-{group_name}-m"
                run_dir, batch_dir = create_valid_fixture(sub)
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                summary[group_name]["未執行步驟"] = ["R0"]
                (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])

        with self.subTest(case="overall_not_pass"):
            sub = self.tmp / "overall-fail"
            run_dir, batch_dir = create_valid_fixture(sub)
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            summary["R 整體"] = "不通過"
            (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])

        with self.subTest(case="bad_run_dir_name"):
            sub = self.tmp / "bad-name"
            run_dir, batch_dir = create_valid_fixture(sub, run_id="F-20261209-150000")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])

        with self.subTest(case="summary_run_mismatch"):
            sub = self.tmp / "run-mismatch"
            run_dir, batch_dir = create_valid_fixture(sub)
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            summary["run"] = "R-20261209-999999"
            (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])

    # 3. 退出碼非 99 → exit 1
    def test_summary_non_99_exit_codes_fail(self):
        for orig, final in ((1, 1), (99, 70), (0, 0), (True, 99)):
            with self.subTest(orig=orig, final=final):
                sub = self.tmp / f"rc-{orig}-{final}"
                run_dir, batch_dir = create_valid_fixture(sub)
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                summary["退出碼"]["原始"] = orig
                summary["退出碼"]["最終"] = final
                (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["run_and_summary"])

    # 4. cleanup-report.jsonl 含 cleanup_failed=1 / ok:false / 殘留 token 或 browser-profile → exit 1
    def test_cleanup_failures_and_residues(self):
        with self.subTest(case="cleanup_failed_1"):
            sub = self.tmp / "cf-1"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_cleanup_report()
            rows[-2]["detail"] = "orig=99 final=99 cleanup_failed=1"
            (run_dir / "cleanup-report.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup"])

        with self.subTest(case="missing_auth_close_or_container_final"):
            for drop_step in ("auth-close", "container-final"):
                sub = self.tmp / f"drop-{drop_step}"
                run_dir, batch_dir = create_valid_fixture(sub)
                rows = [r for r in build_valid_cleanup_report() if r["step"] != drop_step]
                (run_dir / "cleanup-report.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["cleanup"])

        with self.subTest(case="ok_false_row"):
            sub = self.tmp / "ok-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_cleanup_report()
            rows[2] = {"step": "diag", "ok": False, "detail": "non-blocking: failed"}
            (run_dir / "cleanup-report.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup"])

        with self.subTest(case="last_row_not_exit"):
            sub = self.tmp / "no-exit"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_cleanup_report()[:-1]
            (run_dir / "cleanup-report.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup"])

        with self.subTest(case="leftover_token"):
            sub = self.tmp / "leftover-token"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "token").write_text("secret-token\n", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup"])

        with self.subTest(case="leftover_browser_profile"):
            sub = self.tmp / "leftover-profile"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "browser-profile").mkdir()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup"])

    # 5. R4/reply-check.json ok=false / normalized_equal=false / 缺檔 / m1-trajectory 空 / reply.txt 空 → exit 1
    def test_reply_check_and_evidence_artifacts(self):
        with self.subTest(case="reply_check_ok_false"):
            sub = self.tmp / "rc-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            p = run_dir / "evidence" / "R4" / "reply-check.json"
            obj = json.loads(p.read_text(encoding="utf-8"))
            obj["ok"] = False
            p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_ui"])

        with self.subTest(case="mismatched_reply_despite_stale_reply_check_json"):
            sub = self.tmp / "rc-stale-mismatch"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "evidence" / "R3-ui" / "reply.txt").write_text("完全不同的回覆內容\n", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["evidence_and_ui"])

        with self.subTest(case="tampered_trajectory_despite_stale_reply_check_json"):
            sub = self.tmp / "rc-stale-traj"
            run_dir, batch_dir = create_valid_fixture(sub)
            evf = run_dir / "evidence" / "R4" / "m1-trajectory" / "trajectory-exports" / "openclaw-trajectory-test" / "events.jsonl"
            evf.write_text(evf.read_text(encoding="utf-8").replace("今天下午三點開會。", "被竄改的內容。"), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["evidence_and_ui"])

        with self.subTest(case="reply_check_normalized_equal_false"):
            sub = self.tmp / "rc-norm-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            p = run_dir / "evidence" / "R4" / "reply-check.json"
            obj = json.loads(p.read_text(encoding="utf-8"))
            obj["normalized_equal"] = False
            p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_ui"])

        with self.subTest(case="reply_check_missing"):
            sub = self.tmp / "rc-missing"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "evidence" / "R4" / "reply-check.json").unlink()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_ui"])

        with self.subTest(case="reply_txt_empty"):
            sub = self.tmp / "reply-empty"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "evidence" / "R3-ui" / "reply.txt").write_text("   \n", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_ui"])

        with self.subTest(case="m1_trajectory_empty"):
            sub = self.tmp / "m1-empty"
            run_dir, batch_dir = create_valid_fixture(sub)
            shutil.rmtree(run_dir / "evidence" / "R4" / "m1-trajectory")
            (run_dir / "evidence" / "R4" / "m1-trajectory").mkdir()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_ui"])

    # 6. R2-session-create-check.json 缺檔 / ok=false / valid=false 或 R2 detail 不含主工作階段初始化 → exit 1
    def test_r2_session_create_checks(self):
        with self.subTest(case="missing"):
            sub = self.tmp / "r2-missing"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "evidence" / "R2-session-create-check.json").unlink()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["steps"])

        with self.subTest(case="ok_false"):
            sub = self.tmp / "r2-ok-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            p = run_dir / "evidence" / "R2-session-create-check.json"
            p.write_text(json.dumps({"valid": True, "ok": False, "key": "agent:probe:main"}), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["steps"])

        with self.subTest(case="valid_false"):
            sub = self.tmp / "r2-valid-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            p = run_dir / "evidence" / "R2-session-create-check.json"
            p.write_text(json.dumps({"valid": False, "ok": True, "key": "agent:probe:main"}), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["steps"])

        with self.subTest(case="r2_step_detail_missing_main_session"):
            sub = self.tmp / "r2-detail"
            run_dir, batch_dir = create_valid_fixture(sub)
            steps = build_valid_steps()
            for s in steps:
                if s["step"] == "R2":
                    s["detail"] = "容器已啟動；doctor ok"
            (run_dir / "steps.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in steps) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["steps"])

    # 7. steps.jsonl 缺必要步驟或某 gate 步驟 ok=false → exit 1
    def test_steps_missing_or_failed_gate(self):
        for missing_step in ("R4-reply", "R5", "R-auth"):
            with self.subTest(missing=missing_step):
                sub = self.tmp / f"missing-{missing_step}"
                run_dir, batch_dir = create_valid_fixture(sub)
                steps = [s for s in build_valid_steps() if s["step"] != missing_step]
                (run_dir / "steps.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in steps) + "\n", encoding="utf-8"
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["steps"])

        with self.subTest(case="gate_ok_false"):
            sub = self.tmp / "gate-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            steps = build_valid_steps()
            for s in steps:
                if s["step"] == "R3":
                    s["ok"] = False
            (run_dir / "steps.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in steps) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["steps"])

    # 8. ledger.jsonl 缺 end / stop_batch 非 null / cleanup_failed=1 / orig!=99 / 禁止的舊批次名 → exit 1
    def test_ledger_validation_failures(self):
        with self.subTest(case="missing_end"):
            sub = self.tmp / "ledger-no-end"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = [r for r in build_valid_ledger_rows(run_dir.name) if r["event"] != "end"]
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["ledger"])

        with self.subTest(case="end_before_start"):
            sub = self.tmp / "ledger-order"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = list(reversed(build_valid_ledger_rows(run_dir.name)))
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["ledger"])

        with self.subTest(case="stop_batch_non_null"):
            sub = self.tmp / "ledger-stop"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_ledger_rows(run_dir.name)
            rows[1]["stop_batch"] = "ui_exit=41"
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["ledger"])

        with self.subTest(case="cleanup_failed_1"):
            sub = self.tmp / "ledger-cf1"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_ledger_rows(run_dir.name)
            rows[1]["cleanup_failed"] = 1
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["ledger"])

        with self.subTest(case="orig_not_99"):
            sub = self.tmp / "ledger-orig1"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_ledger_rows(run_dir.name)
            rows[1]["orig"] = 1
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["ledger"])

        for old_batch in ("b2r-batch-20261206-01", "b2r-batch-20261206-02", "b2r-batch-20261206-03"):
            with self.subTest(protected_batch=old_batch):
                sub = self.tmp / f"prot-{old_batch}"
                run_dir, batch_dir = create_valid_fixture(sub, batch_id=old_batch)
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["ledger"])

    # 9. R3-ui/result.json leak_found=true / closed_confirmed=false / leftover_pids 非空 / exit_code!=0 → exit 1
    def test_ui_result_failures(self):
        cases = [
            ("leak_found", lambda r: r["token_checks"].__setitem__("leak_found", True)),
            ("closed_confirmed_false", lambda r: r["browser"].__setitem__("closed_confirmed", False)),
            ("leftover_pids", lambda r: r["browser"].__setitem__("leftover_pids", [12345])),
            ("exit_code_nonzero", lambda r: r.__setitem__("exit_code", 41)),
        ]
        for label, mutator in cases:
            with self.subTest(case=label):
                sub = self.tmp / f"ui-{label}"
                run_dir, batch_dir = create_valid_fixture(sub)
                p = run_dir / "evidence" / "R3-ui" / "result.json"
                obj = json.loads(p.read_text(encoding="utf-8"))
                mutator(obj)
                p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["evidence_and_ui"])

    # 10. 缺少必要參數 → exit 2；損毀 JSON → exit 1
    def test_missing_args_exit_2_and_corrupt_json_exit_1(self):
        for args in ((), ("--run", str(self.tmp)), ("--batch", str(self.tmp)), ("--run", " ", "--batch", str(self.tmp))):
            with self.subTest(args=args):
                rc, data, _ = run_cli(*args)
                self.assertEqual(rc, 2)
                self.assertIsNone(data)

        targets = [
            "summary.json",
            "steps.jsonl",
            "cleanup-report.jsonl",
            "evidence/R2-session-create-check.json",
            "evidence/R4/reply-check.json",
            "evidence/R3-ui/result.json",
        ]
        for rel in targets:
            with self.subTest(corrupt=rel):
                sub = self.tmp / f"corrupt-{rel.replace('/', '_')}"
                run_dir, batch_dir = create_valid_fixture(sub)
                (run_dir / rel).write_text("{corrupt-json", encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])

        with self.subTest(corrupt="ledger.jsonl"):
            sub = self.tmp / "corrupt-ledger"
            run_dir, batch_dir = create_valid_fixture(sub)
            (batch_dir / "ledger.jsonl").write_text("{corrupt-json\n", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["ledger"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
