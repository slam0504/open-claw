#!/usr/bin/env python3
"""Unit tests for check_f_run.py (BDD -> TDD).

Runs check_f_run.py as a subprocess using Python -I -B with PYTHONDONTWRITEBYTECODE=1
and verifies pass paths, independent re-runs (anti-cheat cases), parameter errors,
and all failure paths using realistic F-run and F-batch fixtures built from the
real Q4 valid_reply.txt and b2_tools.py extract-q4-task.

Usage:
  python3 -I -B 2026-12-04_B2計畫/驗收/tests/test_check_f_run.py -v
  python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/驗收/tests -p 'test_*.py' -v
"""
import hashlib
import importlib.util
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
PLAN_DIR = ACCEPT_DIR.parent
SCRIPT_PATH = ACCEPT_DIR / "check_f_run.py"
TOOLS_PATH = PLAN_DIR / "b2_tools.py"
FCHECK_PATH = PLAN_DIR / "F階段" / "b2_fcheck.py"
Q4_DOC_PATH = PLAN_DIR / "Q4_第一筆任務草稿.md"
Q4_V4_DOC_PATH = PLAN_DIR / "Q4_第一筆任務草稿_v4.md"
VALID_REPLY_FIXTURE = PLAN_DIR / "F階段" / "tests" / "fixtures" / "valid_reply.txt"

Q4_TASK_SHA256 = "f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5"
Q4_V4_TASK_SHA256 = "c09bb2cd8f555dd8bf3d6579d1dd785f5c8211badc6f2b45329a9cb7aa0e0aac"
EXPECTED_MODEL = "qwen3.6:35b-mlx"
REPO_ROOT = PLAN_DIR.parent
HISTORICAL_RUNS_ROOT = REPO_ROOT / ".scratch" / "b2" / "runs"
DEFAULT_RUN_ID = "F-20261209-160000"
DEFAULT_BATCH_ID = "b2f-batch-20261209-01"
EXPECTED_AUTH_FILES_F = (
    "b2.sh",
    "b2_tools.py",
    "清理保護最小測試/b2_cleanup_lib.zsh",
    "ui-driver/b2_ui_driver.mjs",
    "ui-driver/package-lock.json",
    "F階段/b2_fcheck.py",
    "F階段/b2_f4_close.mjs",
    "Q4_第一筆任務草稿.md",
)
EXPECTED_AUTH_FILES_F_V4 = (
    "b2.sh",
    "b2_tools.py",
    "清理保護最小測試/b2_cleanup_lib.zsh",
    "ui-driver/b2_ui_driver.mjs",
    "ui-driver/package-lock.json",
    "F階段/b2_fcheck.py",
    "F階段/b2_f4_close.mjs",
    "Q4_第一筆任務草稿_v4.md",
)


def _load_b2_fcheck():
    spec = importlib.util.spec_from_file_location("_test_b2_fcheck", str(FCHECK_PATH))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_b2_fcheck"] = mod
    spec.loader.exec_module(mod)
    return mod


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
        "階段": "F（正式任務）",
        "退出碼": {
            "原始": 0,
            "最終": 0,
            "說明": "F 全程完成且各檢核通過時原始與最終退出碼應為 0",
        },
        "前置": {"結果": "通過", "失敗步驟": [], "未執行步驟": [], "步驟": []},
        "串接": {"結果": "通過", "失敗步驟": [], "未執行步驟": [], "步驟": []},
        "格式": {
            "結果": "通過",
            "checks": {},
            "charset_len": 440,
            "charset_sha256": "4f45712360bade79cd35bd32e3660b7577e3e18e20429a450e012cbfb9bb6180",
            "c7_hits": [],
            "失敗項目": [],
            "步驟": [],
        },
        "證據保存": {"結果": "通過", "失敗步驟": [], "未執行步驟": [], "步驟": []},
        "清理": {
            "結果": "通過",
            "F4_acp_close_回收通過": True,
            "F4_close_check": {"ok": True, "valid": True},
            "清理失敗旗標": 0,
            "失敗步驟": [],
            "步驟": [],
        },
        "授權": {"batch_id": batch_id, "seq": 1, "max_runs": 3, "auth_sha256": "a" * 64},
        "環境": {"env_id": "e" * 64, "environment": {"model": "qwen3.6:35b-mlx"}},
        "F 整體": "通過",
    }


def build_valid_steps(*, include_info_failures: bool = False) -> list[dict]:
    rows = [
        {"group": "前置", "step": "F-auth", "kind": "gate", "ok": True, "detail": "批次授權檢查通過", "at": "16:00:01"},
        {"group": "前置", "step": "F0", "kind": "gate", "ok": True, "detail": "前置檢查通過", "at": "16:00:05"},
        {"group": "串接", "step": "F1-ollama", "kind": "gate", "ok": True, "detail": "Ollama HTTP 200", "at": "16:00:15"},
        {
            "group": "串接",
            "step": "F1-container",
            "kind": "gate",
            "ok": True,
            "detail": "容器 abcdef123456 已啟動；UI 回 200、容器能連 Ollama、doctor 沒有基準以外的 finding、已初始化主工作階段 agent:probe:main",
            "at": "16:00:35",
        },
        {"group": "串接", "step": "F2", "kind": "gate", "ok": True, "detail": "瀏覽器程式已送出 Q4 任務並取得回覆", "at": "16:01:20"},
        {"group": "格式", "step": "F2-format", "kind": "gate", "ok": True, "detail": "Q4 回覆通過 C1–C7 全部格式檢查", "at": "16:01:22"},
        {"group": "證據保存", "step": "F3-M1", "kind": "info", "ok": True, "detail": "export-trajectory ok", "at": "16:01:30"},
    ]
    if include_info_failures:
        rows.extend([
            {"group": "證據保存", "step": "F3-M2", "kind": "info", "ok": False, "detail": "SQLite 候選證據未通過（只記錄）", "at": "16:01:32"},
            {"group": "證據保存", "step": "F3-gateway-turn", "kind": "info", "ok": False, "detail": "只記錄", "at": "16:01:33"},
        ])
    rows.extend([
        {"group": "證據保存", "step": "F3", "kind": "gate", "ok": True, "detail": "F3 必要證據保存完成", "at": "16:01:35"},
        {"group": "串接", "step": "F3-reply", "kind": "gate", "ok": True, "detail": "正規化後全文相同", "at": "16:01:36"},
        {"group": "清理", "step": "F4", "kind": "gate", "ok": True, "detail": "F4 /acp close RPC 成功且容器內無 claude／acpx／Z 殭屍程序", "at": "16:01:40"},
        {"group": "清理", "step": "F5", "kind": "gate", "ok": True, "detail": "F 階段完成所有步驟與 /acp close 回收", "at": "16:01:42"},
    ])
    return rows


def build_valid_cleanup_report() -> list[dict]:
    return [
        {"step": "browser", "ok": True, "detail": "已確認本次的瀏覽器程序都已退出"},
        {"step": "browser", "ok": True, "detail": "資料目錄已刪除"},
        {"step": "f4-browser", "ok": True, "detail": "已確認本次的瀏覽器程序都已退出"},
        {"step": "f4-browser", "ok": True, "detail": "資料目錄已刪除"},
        {"step": "diag", "ok": True, "detail": "saved: gateway.log process-tree lab.tar"},
        {"step": "container", "ok": True, "detail": "removed abcdef123456 (state was running)"},
        {"step": "mask", "ok": True, "detail": "{\"scanned\": 5, \"masked\": [], \"unmaskable\": []}"},
        {"step": "token", "ok": True, "detail": "token file removed"},
        {"step": "procs", "ok": True, "detail": "no ollama/runner processes"},
        {"step": "port 11439", "ok": True, "detail": "not listening"},
        {"step": "port 18960", "ok": True, "detail": "not listening"},
        {"step": "container-final", "ok": True, "detail": "absent by name and by label"},
        {"step": "exit", "ok": True, "detail": "orig=0 final=0 cleanup_failed=0"},
        {"step": "auth-close", "ok": True, "detail": "批次帳冊的結束紀錄已寫入"},
    ]


def build_valid_ledger_rows(run_id: str) -> list[dict]:
    return [
        {
            "event": "start",
            "run_id": run_id,
            "at": "2026-12-09T16:00:01+08:00",
            "auth_sha256": "a" * 64,
            "env_id": "e" * 64,
            "executor": "agent",
            "seq": 1,
        },
        {
            "event": "end",
            "run_id": run_id,
            "at": "2026-12-09T16:02:00+08:00",
            "orig": 0,
            "final": 0,
            "cleanup_failed": 0,
            "ui_exit": 0,
            "verdict": "通過",
            "stop_batch": None,
        },
    ]


def _write_tree_sha(root_dir: pathlib.Path, sha_file: pathlib.Path) -> None:
    lines = []
    for p in sorted(root_dir.rglob("*")):
        if p.is_file():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            lines.append(f"{digest}  {p.relative_to(root_dir)}")
    sha_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _build_session_jsonl_text(
    session_id: str,
    task_text: str,
    reply_body: str,
    *,
    model: str | None = EXPECTED_MODEL,
    fragment_models: list[str | None] | None = None,
) -> str:
    rows = [
        {
            "type": "user",
            "isSidechain": False,
            "sessionId": session_id,
            "message": {"role": "user", "content": task_text},
        }
    ]
    if fragment_models is not None:
        mid = "msg_f2_multi"
        for idx, frag_model in enumerate(fragment_models):
            is_last = idx == len(fragment_models) - 1
            msg: dict = {
                "id": mid,
                "role": "assistant",
                "stop_reason": "end_turn" if is_last else None,
                "content": [{"type": "text", "text": reply_body if is_last else ""}],
            }
            if frag_model is not None:
                msg["model"] = frag_model
            rows.append({
                "type": "assistant",
                "isSidechain": False,
                "sessionId": session_id,
                "message": msg,
            })
    else:
        msg = {
            "id": "msg_f2_1",
            "role": "assistant",
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": reply_body}],
        }
        if model is not None:
            msg["model"] = model
        rows.append({
            "type": "assistant",
            "isSidechain": False,
            "sessionId": session_id,
            "message": msg,
        })
    return "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"


def create_valid_fixture(
    root: pathlib.Path,
    run_id: str = DEFAULT_RUN_ID,
    batch_id: str = DEFAULT_BATCH_ID,
    *,
    include_info_failures: bool = False,
    q4_version: str = "v3",
) -> tuple[pathlib.Path, pathlib.Path]:
    run_dir = root / "runs" / run_id
    batch_dir = root / "batches" / batch_id
    ev_dir = run_dir / "evidence"
    f2_ui = ev_dir / "F2-ui"
    f2_sess_attempt = ev_dir / "F2-session" / "attempt-1"
    f3_dir = ev_dir / "F3"
    m1_root = f3_dir / "m1-trajectory"
    m1_dir = m1_root / "trajectory-exports" / "openclaw-trajectory-test"
    m3_root = f3_dir / "m3-claude-jsonl"
    m3_dir = m3_root / "projects" / "-tmp-lab-work"
    f2_ui.mkdir(parents=True, exist_ok=True)
    f2_sess_attempt.mkdir(parents=True, exist_ok=True)
    m1_dir.mkdir(parents=True, exist_ok=True)
    m3_dir.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(parents=True, exist_ok=True)

    session_key = "agent:probe:acp:12345678-1234-4123-8123-1234567890ab"
    session_id = "11111111-2222-4333-8444-555555555555"
    q4_doc = Q4_V4_DOC_PATH if q4_version == "v4" else Q4_DOC_PATH
    task_sha256 = Q4_V4_TASK_SHA256 if q4_version == "v4" else Q4_TASK_SHA256
    expected_auth_files = EXPECTED_AUTH_FILES_F_V4 if q4_version == "v4" else EXPECTED_AUTH_FILES_F

    # 使用真實 b2_tools.py extract-q4-task 產出 evidence/F2.task.txt
    task_file = ev_dir / "F2.task.txt"
    ext = subprocess.run(
        [sys.executable, "-I", "-B", str(TOOLS_PATH), "extract-q4-task", str(q4_doc), str(task_file), "--q4-version", q4_version],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if ext.returncode != 0:
        raise RuntimeError(f"extract-q4-task failed: {ext.stdout} {ext.stderr}")
    task_text = task_file.read_text(encoding="utf-8")
    if q4_version == "v4":
        (ev_dir / "F2-task-meta.json").write_text(ext.stdout, encoding="utf-8")

    # 使用真實 F階段/tests/fixtures/valid_reply.txt 並執行 b2_fcheck 產出 F2-format.json
    reply_bytes = VALID_REPLY_FIXTURE.read_bytes()
    reply_body = reply_bytes.decode("utf-8").strip()
    (f2_ui / "reply.txt").write_bytes(reply_bytes)

    b2_fcheck = _load_b2_fcheck()
    charset, csha, q4sha = b2_fcheck.load_q4_charset(q4_doc)
    fmt_obj = b2_fcheck.evaluate_reply(reply_bytes, charset, csha, q4sha)
    (ev_dir / "F2-format.json").write_text(
        json.dumps(fmt_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    (run_dir / "summary.json").write_text(
        json.dumps(build_valid_summary(run_id, batch_id), ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    env_payload = {
        "stage": "F",
        "files": {rel: f"{idx:064x}" for idx, rel in enumerate(expected_auth_files, start=1)},
        "environment": {"model": "qwen3.6:35b-mlx"},
        "env_id": "e" * 16,
    }
    if q4_version == "v4":
        env_payload["q4_version"] = "v4"
    (run_dir / "env.json").write_text(
        json.dumps(env_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    if q4_version == "v4":
        (run_dir / "auth.json").write_text(
            json.dumps(
                {
                    "stage": "F",
                    "q4_version": "v4",
                    "batch_id": batch_id,
                    "files": env_payload["files"],
                    "environment": env_payload["environment"],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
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
    (ev_dir / "F1-session-create-check.json").write_text(
        json.dumps({"valid": True, "ok": True, "key": "agent:probe:main", "sessionId": "sid-123", "problems": []}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    # F2-ui/result.json
    (f2_ui / "result.json").write_text(
        json.dumps({
            "exit_code": 0,
            "failed_step": None,
            "error": None,
            "spawn": {"session_key": session_key},
            "task": {
                "nonce": None,
                "task_sha256": task_sha256,
                "acpx_session_id": session_id,
                "acpx_record_id": session_key,
            },
            "token_checks": {"leak_found": False},
            "browser": {"closed_confirmed": True, "leftover_pids": []},
        }, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # F2-session attempt-1 JSONL
    session_jsonl_text = _build_session_jsonl_text(session_id, task_text, reply_body)
    (f2_sess_attempt / f"{session_id}.jsonl").write_text(session_jsonl_text, encoding="utf-8")
    (f2_sess_attempt / "check.json").write_text(
        json.dumps(
            {
                "ok": True,
                "problems": [],
                "model": EXPECTED_MODEL,
                "expected_model": EXPECTED_MODEL,
                "model_check": "ok",
                "stop_reason": "end_turn",
                "normalized_equal": True,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    # F3 trajectory & evidence
    (f3_dir / "session-key.txt").write_text(session_key + "\n", encoding="utf-8")
    (f3_dir / "process-tree.txt").write_text("  PID  PPID STAT USER COMMAND\n    1     0 Ss   node node /app/dist/index.js\n", encoding="utf-8")
    (f3_dir / "gateway.log").write_text("[gateway] listening on 18960\n", encoding="utf-8")
    (f3_dir / "ollama.log").write_text(
        "\n".join(
            [
                'time=2026-12-09T16:00:00.000+08:00 level=INFO source=routes.go:2574 msg="Listening on 127.0.0.1:11439"',
                '[GIN] 2026/12/09 - 16:00:15 | 200 |    7.19s |       127.0.0.1 | POST     "/v1/messages"',
                '[GIN] 2026/12/09 - 16:01:10 | 200 |   14.49s |       127.0.0.1 | POST     "/v1/messages?beta=true"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (m3_dir / f"{session_id}.jsonl").write_text(session_jsonl_text, encoding="utf-8")
    _write_tree_sha(m3_root, f3_dir / "m3-claude-jsonl.container.sha")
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
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "user.message", "seq": 2, "sourceSeq": 1, "entryId": "e1", "data": {"message": {"role": "user", "content": task_text}}},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "assistant.message", "seq": 3, "sourceSeq": 2, "entryId": "e2", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": reply_body}]}}},
    ]
    (m1_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    _write_tree_sha(m1_root, f3_dir / "m1-trajectory.container.sha")
    (f3_dir / "reply-check.json").write_text(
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

    # F4 close artifacts (b2_f4_close.mjs webchat contract)
    (ev_dir / "F4-acp-close.json").write_text(
        json.dumps(
            {
                "schema": "b2f-close-v1",
                "ok": True,
                "exit_code": 0,
                "closed_confirmed": True,
                "reply_text": f"✅ Closed ACP session {session_key}. Removed 1 binding.",
                "session_key": session_key,
                "failed_step": None,
                "error": None,
                "steps": {},
                "browser": {"closed_confirmed": True, "leftover_pids": []},
                "token_checks": {"leak_found": False, "url_hash_contains_token": False},
                "artifacts": ["browser.json", "reply.txt", "page.aria.yml", "chat-log.html", "page.png"],
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (ev_dir / "F4-scan-token.json").write_text(
        json.dumps({"scanned": 6, "hits": [], "missing": [], "unreadable": []}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (ev_dir / "F4-process-tree.txt").write_text(
        "  PID  PPID STAT USER COMMAND\n    1     0 Ss   node node /app/dist/index.js gateway run --port 18960\n",
        encoding="utf-8",
    )
    (ev_dir / "F4-proc-scan.txt").write_text(
        "1 0 S node /app/dist/index.js gateway run --port 18960\n",
        encoding="utf-8",
    )
    (ev_dir / "F4-close-check.json").write_text(
        json.dumps({
            "ok": True,
            "valid": True,
            "rpc_ok": True,
            "top_ok": True,
            "proc_ok": True,
            "no_claude_procs": True,
            "no_acpx_procs": True,
            "no_zombie_procs": True,
            "problems": [],
        }, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    (batch_dir / "ledger.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in build_valid_ledger_rows(run_id)) + "\n",
        encoding="utf-8",
    )
    return run_dir, batch_dir


class TestCheckFRun(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="test-check-f-run-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    # 1. 完整通過的 F run → exit 0、ok=True、problems=[]、--out 寫出合法 JSON（含自動推導 --batch 與顯式 --batch）
    def test_valid_f_run_passes_auto_and_explicit_batch_and_writes_out(self):
        run_dir, batch_dir = create_valid_fixture(self.tmp, include_info_failures=True)
        out_path = self.tmp / "out" / "f-verify.json"

        with self.subTest(mode="explicit_batch"):
            rc, data, stderr = run_cli("--run", str(run_dir), "--batch", str(batch_dir), "--out", str(out_path))
            self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
            self.assertTrue(data["ok"])
            self.assertEqual(data["problems"], [])
            self.assertEqual(set(data["checks"].keys()), {
                "run_and_summary",
                "steps",
                "format_c1_c7",
                "evidence_and_reply",
                "f4_close",
                "cleanup_and_ledger",
            })
            self.assertTrue(all(data["checks"].values()))
            self.assertIn("uncertainty_note", data.get("details", {}).get("ollama_log", {}))
            self.assertEqual(data["details"]["ollama_log"]["http_200_messages_count"], 2)
            self.assertTrue(out_path.is_file())
            self.assertEqual(json.loads(out_path.read_text(encoding="utf-8")), data)

        with self.subTest(mode="auto_derived_batch"):
            rc, data, stderr = run_cli("--run", str(run_dir))
            self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
            self.assertTrue(data["ok"])
            self.assertEqual(data["batch_id"], batch_dir.name)
            self.assertEqual(data["problems"], [])

    # 2. summary.json 任一組不通過或退出碼非 0 → exit 1
    def test_summary_failures_and_nonzero_exit_codes(self):
        for group_name in ("前置", "串接", "格式", "證據保存", "清理"):
            with self.subTest(group=group_name, case="verdict_fail"):
                sub = self.tmp / f"g-{group_name}-v"
                run_dir, batch_dir = create_valid_fixture(sub)
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                summary[group_name]["結果"] = "不通過"
                (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["run_and_summary"])

        with self.subTest(case="format_failed_items_nonempty"):
            sub = self.tmp / "fmt-items"
            run_dir, batch_dir = create_valid_fixture(sub)
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            summary["格式"]["失敗項目"] = ["C7"]
            (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["run_and_summary"])

        for orig, final in ((1, 1), (0, 70), (99, 99), (False, 0)):
            with self.subTest(orig=orig, final=final):
                sub = self.tmp / f"rc-{orig}-{final}"
                run_dir, batch_dir = create_valid_fixture(sub)
                summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
                summary["退出碼"]["原始"] = orig
                summary["退出碼"]["最終"] = final
                (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["run_and_summary"])

        with self.subTest(case="wrong_stage_or_overall"):
            sub = self.tmp / "wrong-stage"
            run_dir, batch_dir = create_valid_fixture(sub)
            summary = json.loads((run_dir / "summary.json").read_text(encoding="utf-8"))
            summary["F 整體"] = "不通過"
            (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["run_and_summary"])

        with self.subTest(case="bad_run_dir_name"):
            sub = self.tmp / "bad-run-name"
            run_dir, batch_dir = create_valid_fixture(sub, run_id="R-20261209-160000")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["run_and_summary"])

        with self.subTest(case="env_json_missing_8th_file_f4_close_driver"):
            sub = self.tmp / "env-7files"
            run_dir, batch_dir = create_valid_fixture(sub)
            env_p = run_dir / "env.json"
            env_d = json.loads(env_p.read_text(encoding="utf-8"))
            env_d["files"].pop("F階段/b2_f4_close.mjs")
            env_p.write_text(json.dumps(env_d, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["run_and_summary"])

    # 3. 反作弊反例 1：F2-format.json 仍寫 pass:true，但 reply.txt 被改含 440 字表簡體字（如 为）或刪去 -
    def test_anticheat_1_tampered_reply_caught_by_independent_b2_fcheck(self):
        for label, mutator, update_sha in [
            ("simplified_char_stale_json", lambda s: s.replace("預約工具", "預約工具为", 1), False),
            ("simplified_char_forged_sha", lambda s: s.replace("預約工具", "預約工具为", 1), True),
            ("missing_bullet_forged_sha", lambda s: s.replace("- 會議開始後", "會議開始後", 1), True),
        ]:
            with self.subTest(case=label):
                sub = self.tmp / f"ac1-{label}"
                run_dir, batch_dir = create_valid_fixture(sub)
                reply_p = run_dir / "evidence" / "F2-ui" / "reply.txt"
                new_text = mutator(reply_p.read_text(encoding="utf-8"))
                new_bytes = new_text.encode("utf-8")
                reply_p.write_bytes(new_bytes)
                # 同步修改 trajectory 與 reply-check，確保單靠 format_c1_c7 就能獨立攔截
                ev_p = run_dir / "evidence" / "F3" / "m1-trajectory" / "trajectory-exports" / "openclaw-trajectory-test" / "events.jsonl"
                ev_lines = ev_p.read_text(encoding="utf-8").splitlines()
                last = json.loads(ev_lines[-1])
                last["data"]["message"]["content"][0]["text"] = new_text.strip()
                ev_lines[-1] = json.dumps(last, ensure_ascii=False)
                ev_p.write_text("\n".join(ev_lines) + "\n", encoding="utf-8")
                if update_sha:
                    fmt_p = run_dir / "evidence" / "F2-format.json"
                    fmt = json.loads(fmt_p.read_text(encoding="utf-8"))
                    fmt["reply_sha256"] = hashlib.sha256(new_bytes).hexdigest()
                    fmt_p.write_text(json.dumps(fmt, ensure_ascii=False), encoding="utf-8")

                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["format_c1_c7"])

    # 4. 反作弊反例 2：F3/reply-check.json 仍寫 ok:true，但 reply.txt 或 events.jsonl 被改致不一致
    def test_anticheat_2_reply_mismatch_caught_by_independent_check_gateway_reply(self):
        with self.subTest(case="tampered_reply_txt"):
            sub = self.tmp / "ac2-reply"
            run_dir, batch_dir = create_valid_fixture(sub)
            valid_text = VALID_REPLY_FIXTURE.read_text(encoding="utf-8")
            tampered_text = valid_text.replace("會議室預約工具", "會議室管理系統")
            tampered_bytes = tampered_text.encode("utf-8")
            (run_dir / "evidence" / "F2-ui" / "reply.txt").write_bytes(tampered_bytes)
            fmt_p = run_dir / "evidence" / "F2-format.json"
            fmt = json.loads(fmt_p.read_text(encoding="utf-8"))
            fmt["reply_sha256"] = hashlib.sha256(tampered_bytes).hexdigest()
            fmt_p.write_text(json.dumps(fmt, ensure_ascii=False), encoding="utf-8")

            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["evidence_and_reply"])

        with self.subTest(case="tampered_events_jsonl"):
            sub = self.tmp / "ac2-events"
            run_dir, batch_dir = create_valid_fixture(sub)
            ev_p = run_dir / "evidence" / "F3" / "m1-trajectory" / "trajectory-exports" / "openclaw-trajectory-test" / "events.jsonl"
            ev_p.write_text(ev_p.read_text(encoding="utf-8").replace("會議室預約工具", "遭到竄改的內容"), encoding="utf-8")

            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["evidence_and_reply"])

    # 5. 反作弊反例 3：F4-close-check.json 仍寫 ok:true，但 F4-process-tree.txt / F4-proc-scan.txt 含殘留 claude / Z / ?
    def test_anticheat_3_f4_leaks_caught_by_independent_check_f_close(self):
        cases = [
            ("top_claude", "F4-process-tree.txt", "  123     1 S    node claude --print\n"),
            ("top_zombie", "F4-process-tree.txt", "  124     1 Z    node [defunct]\n"),
            ("proc_claude", "F4-proc-scan.txt", "123 1 S claude --print\n"),
            ("proc_zombie", "F4-proc-scan.txt", "124 1 Z [sh]\n"),
            ("proc_unknown_state", "F4-proc-scan.txt", "125 1 ? node /app/worker.js\n"),
        ]
        for label, rel_name, extra_line in cases:
            with self.subTest(case=label):
                sub = self.tmp / f"ac3-{label}"
                run_dir, batch_dir = create_valid_fixture(sub)
                target = run_dir / "evidence" / rel_name
                target.write_text(target.read_text(encoding="utf-8") + extra_line, encoding="utf-8")

                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["f4_close"])

        # 反作弊反例 3b：F4-close-check.json 仍寫 ok:true，但 F4-acp-close.json 被竄改為舊 RPC / 拒絕回覆 / token 外洩 / exit_code!=0
        f4_json_cases = [
            ("old_cli_rpc_shape", {"ok": True, "runId": "b2f-close-test", "status": "ok"}),
            ("missing_closed_phrase", {
                "schema": "b2f-close-v1", "ok": True, "exit_code": 0, "closed_confirmed": True,
                "reply_text": "This /acp action requires operator.admin on the internal channel.",
                "error": None, "browser": {"closed_confirmed": True, "leftover_pids": []},
                "token_checks": {"leak_found": False},
            }),
            ("closed_confirmed_false", {
                "schema": "b2f-close-v1", "ok": True, "exit_code": 0, "closed_confirmed": False,
                "reply_text": "✅ Closed ACP session agent:probe:acp:1. Removed 1 binding.",
                "error": None, "browser": {"closed_confirmed": True, "leftover_pids": []},
                "token_checks": {"leak_found": False},
            }),
            ("token_leak_true", {
                "schema": "b2f-close-v1", "ok": True, "exit_code": 0, "closed_confirmed": True,
                "reply_text": "✅ Closed ACP session agent:probe:acp:1. Removed 1 binding.",
                "error": None, "browser": {"closed_confirmed": True, "leftover_pids": []},
                "token_checks": {"leak_found": True},
            }),
            ("exit_code_43", {
                "schema": "b2f-close-v1", "ok": False, "exit_code": 43, "closed_confirmed": False,
                "reply_text": "This /acp action requires operator.admin on the internal channel.",
                "error": "denied", "browser": {"closed_confirmed": True, "leftover_pids": []},
                "token_checks": {"leak_found": False},
            }),
        ]
        for label, payload in f4_json_cases:
            with self.subTest(case=f"f4_json_{label}"):
                sub = self.tmp / f"ac3b-{label}"
                run_dir, batch_dir = create_valid_fixture(sub)
                (run_dir / "evidence" / "F4-acp-close.json").write_text(
                    json.dumps(payload, ensure_ascii=False), encoding="utf-8"
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["f4_close"])

        with self.subTest(case="f4_scan_token_hits_nonempty"):
            sub = self.tmp / "ac3b-scan-hits"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "evidence" / "F4-scan-token.json").write_text(
                json.dumps({"scanned": 6, "hits": ["evidence/F4-ui/page.aria.yml"], "missing": [], "unreadable": []}),
                encoding="utf-8",
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["f4_close"])

    # 6. F3 任一必要證據缺失或為空 → exit 1
    def test_f3_missing_or_empty_evidence_fails(self):
        for rel in (
            "evidence/F3/process-tree.txt",
            "evidence/F3/gateway.log",
            "evidence/F3/ollama.log",
            "evidence/F3/session-key.txt",
            "evidence/F3/reply-check.json",
        ):
            for mode in ("missing", "empty"):
                with self.subTest(file=rel, mode=mode):
                    sub = self.tmp / f"f3-{pathlib.Path(rel).name}-{mode}"
                    run_dir, batch_dir = create_valid_fixture(sub)
                    p = run_dir / rel
                    if mode == "missing":
                        p.unlink()
                    else:
                        p.write_text("   \n", encoding="utf-8")
                    rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                    self.assertEqual(rc, 1)
                    self.assertFalse(data["checks"]["evidence_and_reply"])

        with self.subTest(case="m3_claude_jsonl_empty_dir"):
            sub = self.tmp / "f3-m3-empty"
            run_dir, batch_dir = create_valid_fixture(sub)
            shutil.rmtree(run_dir / "evidence" / "F3" / "m3-claude-jsonl")
            (run_dir / "evidence" / "F3" / "m3-claude-jsonl").mkdir()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_reply"])

        with self.subTest(case="m3_claude_jsonl_empty_file"):
            sub = self.tmp / "f3-m3-blank-file"
            run_dir, batch_dir = create_valid_fixture(sub)
            for jf in (run_dir / "evidence" / "F3" / "m3-claude-jsonl").rglob("*.jsonl"):
                jf.write_text("", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_reply"])

        with self.subTest(case="f2_task_sha_mismatch"):
            sub = self.tmp / "f2-task-bad"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "evidence" / "F2.task.txt").write_text("tampered task\n", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["evidence_and_reply"])

    # 7. cleanup-report.jsonl 含 cleanup_failed=1 / 缺 auth-close / ok:false 列 / 殘留 token 或 browser-profile → exit 1
    def test_cleanup_failures_and_residues(self):
        with self.subTest(case="cleanup_failed_1"):
            sub = self.tmp / "cl-cf1"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_cleanup_report()
            rows[-2]["detail"] = "orig=0 final=0 cleanup_failed=1"
            (run_dir / "cleanup-report.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="missing_auth_close"):
            sub = self.tmp / "cl-no-auth-close"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_cleanup_report()[:-1]
            (run_dir / "cleanup-report.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="ok_false_row"):
            sub = self.tmp / "cl-ok-false"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_cleanup_report()
            rows[2] = {"step": "diag", "ok": False, "detail": "non-blocking: failed"}
            (run_dir / "cleanup-report.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="leftover_token"):
            sub = self.tmp / "cl-token"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "token").write_text("secret\n", encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="leftover_browser_profile"):
            sub = self.tmp / "cl-profile"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "browser-profile").mkdir()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="leftover_f4_browser_profile"):
            sub = self.tmp / "cl-f4-profile"
            run_dir, batch_dir = create_valid_fixture(sub)
            (run_dir / "f4-browser-profile").mkdir()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

    # 8. F 帳冊缺 end、stop_batch 非 null、stage != "F" 或誤用 b2r-batch-* 目錄 → exit 1
    def test_f_ledger_failures(self):
        with self.subTest(case="missing_end"):
            sub = self.tmp / "led-no-end"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = [r for r in build_valid_ledger_rows(run_dir.name) if r["event"] != "end"]
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="stop_batch_non_null"):
            sub = self.tmp / "led-stop"
            run_dir, batch_dir = create_valid_fixture(sub)
            rows = build_valid_ledger_rows(run_dir.name)
            rows[1]["stop_batch"] = "清理失敗"
            (batch_dir / "ledger.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        for idx_name, idx in (("start_stage_R", 0), ("end_stage_R", 1)):
            with self.subTest(case=idx_name):
                sub = self.tmp / f"led-{idx_name}"
                run_dir, batch_dir = create_valid_fixture(sub)
                rows = build_valid_ledger_rows(run_dir.name)
                rows[idx]["stage"] = "R"
                (batch_dir / "ledger.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="r_batch_dir_forbidden"):
            sub = self.tmp / "led-r-batch"
            run_dir, batch_dir = create_valid_fixture(sub, batch_id="b2r-batch-20261209-99")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

        with self.subTest(case="explicit_batch_mismatch_with_summary"):
            sub = self.tmp / "led-mismatch"
            run_dir, batch_dir = create_valid_fixture(sub)
            other_batch = self.tmp / "led-mismatch" / "batches" / "b2f-batch-other"
            other_batch.mkdir(parents=True)
            (other_batch / "ledger.jsonl").write_text((batch_dir / "ledger.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(other_batch))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

    # 9. steps.jsonl 缺必要 gate（如 F4 或 F2-format）或 F1-session-create-check.json 失敗 → exit 1
    def test_steps_and_session_create_failures(self):
        for missing_step in ("F4", "F2-format", "F-auth", "F5"):
            with self.subTest(missing=missing_step):
                sub = self.tmp / f"step-missing-{missing_step}"
                run_dir, batch_dir = create_valid_fixture(sub)
                steps = [s for s in build_valid_steps() if s["step"] != missing_step]
                (run_dir / "steps.jsonl").write_text(
                    "\n".join(json.dumps(r, ensure_ascii=False) for r in steps) + "\n", encoding="utf-8"
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["steps"])

        with self.subTest(case="f1_container_missing_main_session_detail"):
            sub = self.tmp / "step-f1-detail"
            run_dir, batch_dir = create_valid_fixture(sub)
            steps = build_valid_steps()
            for s in steps:
                if s["step"] == "F1-container":
                    s["detail"] = "容器已啟動；doctor ok"
            (run_dir / "steps.jsonl").write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in steps) + "\n", encoding="utf-8"
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["steps"])

        for bad_sess in (
            {"valid": True, "ok": False, "key": "agent:probe:main"},
            {"valid": False, "ok": True, "key": "agent:probe:main"},
        ):
            with self.subTest(case=f"session_check_{bad_sess}"):
                sub = self.tmp / f"sess-{bad_sess['ok']}-{bad_sess['valid']}"
                run_dir, batch_dir = create_valid_fixture(sub)
                (run_dir / "evidence" / "F1-session-create-check.json").write_text(
                    json.dumps(bad_sess), encoding="utf-8"
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["steps"])

    # 10. 參數錯誤（exit 2）與損毀 JSON（exit 1）
    def test_missing_args_exit_2_and_corrupt_json_exit_1(self):
        for args in ((), ("--batch", str(self.tmp)), ("--run", " "), ("--run", str(self.tmp), "--q4-doc", " ")):
            with self.subTest(args=args):
                rc, data, _ = run_cli(*args)
                self.assertEqual(rc, 2)
                self.assertIsNone(data)

        targets = [
            "summary.json",
            "steps.jsonl",
            "cleanup-report.jsonl",
            "evidence/F1-session-create-check.json",
            "evidence/F2-format.json",
            "evidence/F2-ui/result.json",
            "evidence/F3/reply-check.json",
            "evidence/F4-close-check.json",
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
            self.assertFalse(data["checks"]["cleanup_and_ledger"])

    # @bdd-scenario: UC-2
    def test_uc2_strengthened_reverification_negative_cases(self):
        # 1) m3-claude-jsonl 僅含 {}（即使同步更新 .container.sha 仍必遭 check_claude_jsonl 拒絕）
        with self.subTest(case="m3_claude_jsonl_empty_object"):
            sub = self.tmp / "uc2-m3-empty-obj"
            run_dir, batch_dir = create_valid_fixture(sub)
            m3_root = run_dir / "evidence" / "F3" / "m3-claude-jsonl"
            for jf in m3_root.rglob("*.jsonl"):
                jf.write_text("{}\n", encoding="utf-8")
            _write_tree_sha(m3_root, run_dir / "evidence" / "F3" / "m3-claude-jsonl.container.sha")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["evidence_and_reply"])
            self.assertTrue(
                any("m3-claude-jsonl" in p and "user 訊息應剛好 1 則，實際 0 則" in p for p in data["problems"]),
                f"problems={data['problems']}",
            )

        # 1b) m1-trajectory / m3-claude-jsonl .container.sha 雜湊不符必拒
        for sha_name, target_rel in (
            ("m1-trajectory.container.sha", "m1-trajectory"),
            ("m3-claude-jsonl.container.sha", "m3-claude-jsonl"),
        ):
            with self.subTest(case=f"sha_mismatch_{sha_name}"):
                sub = self.tmp / f"uc2-sha-{target_rel}"
                run_dir, batch_dir = create_valid_fixture(sub)
                sha_path = run_dir / "evidence" / "F3" / sha_name
                sha_path.write_text("0" * 64 + "  missing-file.json\n", encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["evidence_and_reply"])
                self.assertTrue(
                    any(sha_name in p and "雜湊驗證未通過" in p for p in data["problems"]),
                    f"problems={data['problems']}",
                )

        # 2) ollama.log 僅含 no events（或僅有健康檢查 1 筆請求）必拒
        for label, content, expected_snippet in (
            ("no_events", "no events\n", "no events"),
            ("healthcheck_only", '[GIN] 2026/12/09 - 16:00:15 | 200 | 7.19s | 127.0.0.1 | POST "/v1/messages"\n', "僅 1 筆"),
        ):
            with self.subTest(case=f"ollama_{label}"):
                sub = self.tmp / f"uc2-ollama-{label}"
                run_dir, batch_dir = create_valid_fixture(sub)
                (run_dir / "evidence" / "F3" / "ollama.log").write_text(content, encoding="utf-8")
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["evidence_and_reply"])
                self.assertTrue(
                    any("ollama.log" in p and expected_snippet in p for p in data["problems"]),
                    f"problems={data['problems']}",
                )

        # 3) F2-format.json 缺少 C7.charset 必拒
        with self.subTest(case="f2_format_missing_c7_charset"):
            sub = self.tmp / "uc2-missing-c7-charset"
            run_dir, batch_dir = create_valid_fixture(sub)
            fmt_p = run_dir / "evidence" / "F2-format.json"
            fmt = json.loads(fmt_p.read_text(encoding="utf-8"))
            fmt["checks"]["C7"].pop("charset", None)
            fmt_p.write_text(json.dumps(fmt, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["format_c1_c7"])
            self.assertTrue(
                any("C7" in p and "charset" in p for p in data["problems"]),
                f"problems={data['problems']}",
            )

        # 4) F2-format.json 竄改 C4.item_count=7 且保留 pass=True 必拒
        with self.subTest(case="f2_format_tampered_c4_item_count"):
            sub = self.tmp / "uc2-tamper-c4-count"
            run_dir, batch_dir = create_valid_fixture(sub)
            fmt_p = run_dir / "evidence" / "F2-format.json"
            fmt = json.loads(fmt_p.read_text(encoding="utf-8"))
            fmt["checks"]["C4"]["item_count"] = 7
            fmt["checks"]["C4"]["pass"] = True
            fmt["pass"] = True
            fmt_p.write_text(json.dumps(fmt, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["format_c1_c7"])
            self.assertTrue(
                any("C4.item_count=7" in p for p in data["problems"]),
                f"problems={data['problems']}",
            )

        # 5) F2-session 錯模型／缺模型／片段模型矛盾必拒
        for label, model_arg, frag_arg, expected_tag in (
            ("wrong_model", "offline-other-model", None, "model_check='mismatch'"),
            ("missing_model", None, None, "model_check='missing'"),
            ("conflicting_model", EXPECTED_MODEL, [EXPECTED_MODEL, "offline-other-model"], "model_check='conflict'"),
        ):
            with self.subTest(case=f"f2_session_{label}"):
                sub = self.tmp / f"uc2-sess-{label}"
                run_dir, batch_dir = create_valid_fixture(sub)
                ui_res = json.loads((run_dir / "evidence" / "F2-ui" / "result.json").read_text(encoding="utf-8"))
                sid = ui_res["task"]["acpx_session_id"]
                task_text = (run_dir / "evidence" / "F2.task.txt").read_text(encoding="utf-8")
                reply_body = (run_dir / "evidence" / "F2-ui" / "reply.txt").read_text(encoding="utf-8").strip()
                sess_p = run_dir / "evidence" / "F2-session" / "attempt-1" / f"{sid}.jsonl"
                sess_p.write_text(
                    _build_session_jsonl_text(
                        sid,
                        task_text,
                        reply_body,
                        model=model_arg,
                        fragment_models=frag_arg,
                    ),
                    encoding="utf-8",
                )
                rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["evidence_and_reply"])
                self.assertTrue(
                    any("F2-session" in p and expected_tag in p for p in data["problems"]),
                    f"problems={data['problems']}",
                )

    # @bdd-scenario: UC-2
    def test_uc2_m3_claude_jsonl_user_only_without_assistant_reply_fails(self):
        sub = self.tmp / "uc2-m3-user-only"
        run_dir, batch_dir = create_valid_fixture(sub)
        ui_res = json.loads((run_dir / "evidence" / "F2-ui" / "result.json").read_text(encoding="utf-8"))
        sid = ui_res["task"]["acpx_session_id"]
        task_text = (run_dir / "evidence" / "F2.task.txt").read_text(encoding="utf-8")
        m3_root = run_dir / "evidence" / "F3" / "m3-claude-jsonl"
        m3_jsonl = next(m3_root.rglob(f"{sid}.jsonl"))
        user_only_row = {
            "type": "user",
            "isSidechain": False,
            "sessionId": sid,
            "message": {"role": "user", "content": task_text},
        }
        m3_jsonl.write_text(json.dumps(user_only_row, ensure_ascii=False) + "\n", encoding="utf-8")
        _write_tree_sha(m3_root, run_dir / "evidence" / "F3" / "m3-claude-jsonl.container.sha")

        rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["evidence_and_reply"])
        self.assertTrue(
            any("m3-claude-jsonl" in p and "end_turn" in p for p in data["problems"]),
            f"problems={data['problems']}",
        )

    # @bdd-scenario: UC-2
    def test_uc2_m3_claude_jsonl_session_id_mismatch_fails(self):
        sub = self.tmp / "uc2-m3-other-session"
        run_dir, batch_dir = create_valid_fixture(sub)
        ui_res = json.loads((run_dir / "evidence" / "F2-ui" / "result.json").read_text(encoding="utf-8"))
        sid = ui_res["task"]["acpx_session_id"]
        task_text = (run_dir / "evidence" / "F2.task.txt").read_text(encoding="utf-8")
        reply_body = (run_dir / "evidence" / "F2-ui" / "reply.txt").read_text(encoding="utf-8").strip()
        m3_root = run_dir / "evidence" / "F3" / "m3-claude-jsonl"
        m3_jsonl = next(m3_root.rglob(f"{sid}.jsonl"))
        m3_jsonl.write_text(
            _build_session_jsonl_text("other-session", task_text, reply_body),
            encoding="utf-8",
        )
        _write_tree_sha(m3_root, run_dir / "evidence" / "F3" / "m3-claude-jsonl.container.sha")

        rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["evidence_and_reply"])
        self.assertTrue(
            any("m3-claude-jsonl" in p and "sessionId" in p for p in data["problems"]),
            f"problems={data['problems']}",
        )

    # @bdd-scenario: UC-2
    def test_uc2_historical_four_f_runs_preserve_verdicts(self):
        if not HISTORICAL_RUNS_ROOT.is_dir():
            self.skipTest("未驗證：本機缺 .scratch 歷史 F 執行證據")

        expected_runs = ("F-20261209-154118", "F-20261209-170134", "F-20261209-172553", "F-20261209-172844")
        if not all((HISTORICAL_RUNS_ROOT / rid).is_dir() for rid in expected_runs):
            self.skipTest("未驗證：本機缺 .scratch 歷史 F 執行證據")

        with self.subTest(run_id="F-20261209-154118"):
            rc, data, stderr = run_cli("--run", str(HISTORICAL_RUNS_ROOT / "F-20261209-154118"))
            self.assertEqual(rc, 1, stderr)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["format_c1_c7"])
            self.assertFalse(data["checks"]["f4_close"])
            self.assertTrue(data["checks"]["evidence_and_reply"], f"problems={data['problems']}")
            self.assertTrue(any("C4" in p for p in data["problems"]))
            self.assertTrue(any("F4" in p for p in data["problems"]))

        for rid in ("F-20261209-170134", "F-20261209-172553"):
            with self.subTest(run_id=rid):
                rc, data, stderr = run_cli("--run", str(HISTORICAL_RUNS_ROOT / rid))
                self.assertEqual(rc, 1, stderr)
                self.assertFalse(data["ok"])
                self.assertFalse(data["checks"]["format_c1_c7"])
                self.assertTrue(data["checks"]["f4_close"], f"problems={data['problems']}")
                self.assertTrue(data["checks"]["evidence_and_reply"], f"problems={data['problems']}")
                self.assertTrue(any("C4" in p for p in data["problems"]))
                self.assertFalse(
                    any(
                        "cleanup_failed=1" in p or "清理失敗旗標" in p or "殘留" in p or "缺少必要清理步驟" in p
                        for p in data["problems"]
                    ),
                    f"problems={data['problems']}",
                )

        with self.subTest(run_id="F-20261209-172844"):
            rc, data, stderr = run_cli("--run", str(HISTORICAL_RUNS_ROOT / "F-20261209-172844"))
            self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
            self.assertTrue(data["ok"])
            self.assertTrue(all(data["checks"].values()))
            self.assertEqual(data["problems"], [])
            self.assertIn("uncertainty_note", data.get("details", {}).get("ollama_log", {}))

    # @bdd-scenario: UC-41
    def test_uc41_v4_f_run_passes_and_rejects_mismatches(self):
        with self.subTest(case="valid_v4_run_passes"):
            sub = self.tmp / "uc41-v4-ok"
            run_dir, batch_dir = create_valid_fixture(sub, q4_version="v4")
            rc, data, stderr = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
            self.assertTrue(data["ok"])
            self.assertEqual(data["q4_version"], "v4")
            self.assertEqual(data["q4_doc"], str(Q4_V4_DOC_PATH.resolve()))
            self.assertTrue(all(data["checks"].values()))
            self.assertEqual(data["problems"], [])

        with self.subTest(case="v4_task_meta_with_v3_env_fails"):
            sub = self.tmp / "uc41-v4-meta-v3-env"
            run_dir, batch_dir = create_valid_fixture(sub, q4_version="v4")
            env_p = run_dir / "env.json"
            env_d = json.loads(env_p.read_text(encoding="utf-8"))
            env_d["files"].pop("Q4_第一筆任務草稿_v4.md", None)
            env_d["files"]["Q4_第一筆任務草稿.md"] = "9" * 64
            env_p.write_text(json.dumps(env_d, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["run_and_summary"])

        with self.subTest(case="v4_env_with_v3_task_fails"):
            sub = self.tmp / "uc41-v4-env-v3-task"
            run_dir, batch_dir = create_valid_fixture(sub, q4_version="v4")
            v3_task = run_dir / "evidence" / "F2.task.txt"
            subprocess.run(
                [sys.executable, "-I", "-B", str(TOOLS_PATH), "extract-q4-task", str(Q4_DOC_PATH), str(v3_task)],
                check=True,
                capture_output=True,
            )
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["evidence_and_reply"])

        with self.subTest(case="v4_run_with_explicit_v3_q4_doc_fails"):
            sub = self.tmp / "uc41-v4-explicit-v3-doc"
            run_dir, batch_dir = create_valid_fixture(sub, q4_version="v4")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir), "--q4-doc", str(Q4_DOC_PATH))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["format_c1_c7"])

        with self.subTest(case="v4_auth_missing_q4_version_fails"):
            sub = self.tmp / "uc41-v4-auth-no-ver"
            run_dir, batch_dir = create_valid_fixture(sub, q4_version="v4")
            auth_p = run_dir / "auth.json"
            auth_d = json.loads(auth_p.read_text(encoding="utf-8"))
            auth_d.pop("q4_version", None)
            auth_p.write_text(json.dumps(auth_d, ensure_ascii=False), encoding="utf-8")
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["run_and_summary"])

        with self.subTest(case="v4_missing_auth_json_fails"):
            sub = self.tmp / "uc41-v4-missing-auth"
            run_dir, batch_dir = create_valid_fixture(sub, q4_version="v4")
            (run_dir / "auth.json").unlink()
            rc, data, _ = run_cli("--run", str(run_dir), "--batch", str(batch_dir))
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["run_and_summary"])
            self.assertTrue(any("缺少 auth.json" in p for p in data["problems"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
