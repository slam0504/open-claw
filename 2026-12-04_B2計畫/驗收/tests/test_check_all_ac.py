#!/usr/bin/env python3
"""Unit tests for check_all_ac.py (BDD -> TDD).

Runs check_all_ac.py as a subprocess using Python -I -B with PYTHONDONTWRITEBYTECODE=1
against isolated temporary fixtures covering AC-1 through AC-6 pass paths, parameter
errors, and every required failure path without touching live ports or Docker.

Usage:
  python3 -I -B 2026-12-04_B2計畫/驗收/tests/test_check_all_ac.py -v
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
SCRIPT_PATH = ACCEPT_DIR / "check_all_ac.py"
TOOLS_PATH = PLAN_DIR / "b2_tools.py"
FCHECK_PATH = PLAN_DIR / "F階段" / "b2_fcheck.py"
Q4_DOC_PATH = PLAN_DIR / "Q4_第一筆任務草稿.md"
VALID_REPLY_FIXTURE = PLAN_DIR / "F階段" / "tests" / "fixtures" / "valid_reply.txt"

Q4_TASK_SHA256 = "f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5"
EXPECTED_MODEL = "qwen3.6:35b-mlx"
REQUIRED_OFFLINE_SUITES_14 = (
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
REQUIRED_OFFLINE_SUITES_17 = REQUIRED_OFFLINE_SUITES_14 + (
    "check_r_run_tests",
    "check_f_run_tests",
    "check_all_ac_tests",
)
REQUIRED_OFFLINE_SUITES = REQUIRED_OFFLINE_SUITES_14
MILESTONE_AUDITS = (
    ("M1", "audit-m1-r2.md"),
    ("M2", "audit-m2-r1.md"),
    ("M3", "audit-m3-r1.md"),
    ("M4", "audit-m4-r2.md"),
    ("M5", "audit-m5-r3.md"),
    ("M6", "audit-m6-r2.md"),
    ("M7", "audit-m7-r2.md"),
    ("M8", "audit-m8-r1.md"),
)
DEFAULT_REVISION_AUDITS = (
    "audit-m2-sqlite-rev-r2.md",
    "audit-m2-diag-rev-r2.md",
    "audit-m3-design-r2.md",
    "audit-m8-f4-rev-r2.md",
)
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


def _load_b2_fcheck():
    spec = importlib.util.spec_from_file_location("_test_all_ac_b2_fcheck", str(FCHECK_PATH))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_all_ac_b2_fcheck"] = mod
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
        timeout=60,
    )
    data = None
    if proc.stdout.strip():
        data = json.loads(proc.stdout)
    return proc.returncode, data, proc.stderr


def build_diag_fixtures(base_dir: pathlib.Path) -> tuple[str, pathlib.Path]:
    """建立合法 6 筆診斷目錄、diag-conclusion.md 與 m2-runs/summarize-S2.json。"""
    diag_runs_dir = base_dir / "diag-runs"
    diag_runs_dir.mkdir(parents=True, exist_ok=True)
    scenarios = ["S2", "S3", "S1", "S2", "S3", "S1"]
    for idx, scen in enumerate(scenarios, start=1):
        run_id = f"D-{scen}-20261209-08000{idx}"
        rdir = diag_runs_dir / run_id
        (rdir / "evidence").mkdir(parents=True, exist_ok=True)
        orig = 0 if scen == "S2" else 60
        summary = {
            "run": run_id,
            "scenario": scen,
            "orig": orig,
            "final": orig,
            "cleanup_failed": 0,
            "probe_rc": orig,
            "s2": "accepted" if scen == "S2" else "-",
            "r4_failed": 0 if orig == 0 else 1,
            "token_scan_failed": 0,
        }
        (rdir / "run-summary.json").write_text(json.dumps(summary) + "\n", encoding="utf-8")
        cleanup_rows = [
            {"step": "browser", "ok": True, "detail": "closed"},
            {"step": "exit", "ok": True, "detail": f"orig={orig} final={orig} cleanup_failed=0"},
        ]
        (rdir / "cleanup-report.jsonl").write_text(
            "\n".join(json.dumps(r) for r in cleanup_rows) + "\n",
            encoding="utf-8",
        )
        (rdir / "evidence" / "judge.json").write_text(
            json.dumps({"scenario": scen, "run": run_id}) + "\n",
            encoding="utf-8",
        )

    final_dir = base_dir / "b2-final"
    m2_dir = final_dir / "m2-runs"
    m2_dir.mkdir(parents=True, exist_ok=True)
    conc_path = final_dir / "diag-conclusion.md"
    conc_path.write_text("# M2 診斷結論報告\n\n- **VERDICT: PROCEED**\n- 採用方向：S2\n", encoding="utf-8")
    (m2_dir / "summarize-S2.json").write_text(
        json.dumps({"scenario": "S2", "q_ab": {"question": "Q-A", "result": "成立"}}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return str(diag_runs_dir / "D-S*-20261209-08000*"), conc_path


def build_offline_fixtures(
    base_dir: pathlib.Path,
    *,
    suites: tuple[str, ...] = REQUIRED_OFFLINE_SUITES_14,
    with_step_results: bool = True,
    target_dir_name: str = "m9-runs",
) -> pathlib.Path:
    """建立離線全回歸摘要與可選 run-meta/step-results.jsonl。"""
    m9_dir = base_dir / target_dir_name
    m9_dir.mkdir(parents=True, exist_ok=True)
    suite_results = {name: {"ok": True, "rc": 0} for name in suites}
    steps = [
        {"name": name, "cmd": f"echo {name}", "rc": 0, "ok": True, "elapsed_s": 0.1, "log": f"{name}.log"}
        for name in suites
    ]
    count = len(suites)
    summary_path = m9_dir / "offline-all-summary.json"
    summary_path.write_text(
        json.dumps(
            {
                "all_ok": True,
                "total": count,
                "passed": count,
                "failed": 0,
                "failed_steps": [],
                "suite_results": suite_results,
                "steps": steps,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if with_step_results:
        meta_dir = m9_dir / "run-meta"
        meta_dir.mkdir(parents=True, exist_ok=True)
        (meta_dir / "step-results.jsonl").write_text(
            "\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n",
            encoding="utf-8",
        )
    return summary_path


def build_r_fixtures(base_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """建立最小合法 R run 與 R batch 夾具。"""
    run_id = "R-20261209-150000"
    batch_id = "b2r-batch-20261209-99"
    run_dir = base_dir / "b2" / "runs" / run_id
    batch_dir = base_dir / "b2" / "batches" / batch_id
    ev_dir = run_dir / "evidence"
    r3_ui = ev_dir / "R3-ui"
    r4_dir = ev_dir / "R4"
    m1_dir = r4_dir / "m1-trajectory" / "trajectory-exports" / "openclaw-trajectory-test"
    r3_ui.mkdir(parents=True, exist_ok=True)
    m1_dir.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(parents=True, exist_ok=True)

    nonce = f"B2R-{run_id[2:]}"
    session_key = "agent:probe:acp:12345678-1234-4123-8123-1234567890ab"
    session_id = "11111111-2222-4333-8444-555555555555"
    reply_body = f"1. 今天下午三點開會。\n{nonce}"

    (run_dir / "summary.json").write_text(
        json.dumps(
            {
                "run": run_id,
                "階段": "R（失敗路徑演練）",
                "退出碼": {"原始": 99, "最終": 99},
                "前置": {"結果": "通過", "失敗步驟": [], "未執行步驟": []},
                "串接": {"結果": "通過", "失敗步驟": [], "未執行步驟": []},
                "格式": {"結果": "不適用"},
                "證據保存": {"結果": "通過", "失敗步驟": [], "未執行步驟": []},
                "清理": {"結果": "通過", "失敗步驟": [], "清理失敗旗標": 0},
                "授權": {"batch_id": batch_id},
                "R 整體": "通過（測試夾具）",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    steps = [
        {"step": "R-auth", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "R0", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "R1", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "R2", "kind": "gate", "ok": True, "detail": "已初始化主工作階段 agent:probe:main"},
        {"step": "R3", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "R4", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "R4-reply", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "R5", "kind": "gate", "ok": True, "detail": "ok"},
    ]
    (run_dir / "steps.jsonl").write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
    cleanup = [
        {"step": "browser", "ok": True, "detail": "closed"},
        {"step": "mask", "ok": True, "detail": "masked=[]"},
        {"step": "token", "ok": True, "detail": "removed"},
        {"step": "procs", "ok": True, "detail": "none"},
        {"step": "port 11439", "ok": True, "detail": "free"},
        {"step": "port 18960", "ok": True, "detail": "free"},
        {"step": "container-final", "ok": True, "detail": "absent"},
        {"step": "exit", "ok": True, "detail": "orig=99 final=99 cleanup_failed=0"},
        {"step": "auth-close", "ok": True, "detail": "closed"},
    ]
    (run_dir / "cleanup-report.jsonl").write_text("\n".join(json.dumps(c) for c in cleanup) + "\n", encoding="utf-8")
    (ev_dir / "R2-session-create-check.json").write_text(
        json.dumps({"ok": True, "valid": True, "key": "agent:probe:main"}) + "\n",
        encoding="utf-8",
    )
    (r4_dir / "session-key.txt").write_text(session_key + "\n", encoding="utf-8")
    (r4_dir / "reply-check.json").write_text(
        json.dumps({"ok": True, "normalized_equal": True, "problems": []}) + "\n",
        encoding="utf-8",
    )
    (m1_dir / "manifest.json").write_text(
        json.dumps(
            {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "eventCount": 3}
        )
        + "\n",
        encoding="utf-8",
    )
    events = [
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "runtime", "type": "session.started", "seq": 1, "sourceSeq": 1},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "user.message", "seq": 2, "sourceSeq": 1, "entryId": "e1", "data": {"message": {"role": "user", "content": f"請整理 {nonce}"}}},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "assistant.message", "seq": 3, "sourceSeq": 2, "entryId": "e2", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": reply_body}]}}},
    ]
    (m1_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    (r3_ui / "result.json").write_text(
        json.dumps(
            {
                "exit_code": 0,
                "spawn": {"session_key": session_key},
                "task": {"nonce": nonce, "acpx_session_id": session_id, "acpx_record_id": session_key},
                "token_checks": {"leak_found": False},
                "browser": {"closed_confirmed": True, "leftover_pids": []},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (r3_ui / "reply.txt").write_text(reply_body + "\n", encoding="utf-8")
    ledger = [
        {"event": "start", "run_id": run_id, "seq": 1},
        {"event": "end", "run_id": run_id, "orig": 99, "final": 99, "cleanup_failed": 0, "ui_exit": 0, "stop_batch": None, "verdict": "通過"},
    ]
    (batch_dir / "ledger.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ledger) + "\n", encoding="utf-8")
    return run_dir, batch_dir


def _write_tree_sha(root_dir: pathlib.Path, sha_file: pathlib.Path) -> None:
    lines = []
    for p in sorted(root_dir.rglob("*")):
        if p.is_file():
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            lines.append(f"{digest}  {p.relative_to(root_dir)}")
    sha_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_f_fixtures(base_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """建立最小合法 F run、F batch 與 B2_F驗收報告.md 夾具。"""
    run_id = "F-20261209-160000"
    batch_id = "b2f-batch-20261209-99"
    run_dir = base_dir / "b2" / "runs" / run_id
    batch_dir = base_dir / "b2" / "batches" / batch_id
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

    task_file = ev_dir / "F2.task.txt"
    ext = subprocess.run(
        [sys.executable, "-I", "-B", str(TOOLS_PATH), "extract-q4-task", str(Q4_DOC_PATH), str(task_file)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if ext.returncode != 0:
        raise RuntimeError(f"extract-q4-task failed: {ext.stdout} {ext.stderr}")
    task_text = task_file.read_text(encoding="utf-8")

    reply_bytes = VALID_REPLY_FIXTURE.read_bytes()
    reply_text = reply_bytes.decode("utf-8")
    (f2_ui / "reply.txt").write_bytes(reply_bytes)

    b2_fcheck = _load_b2_fcheck()
    charset, csha, q4sha = b2_fcheck.load_q4_charset(Q4_DOC_PATH)
    fmt_obj = b2_fcheck.evaluate_reply(reply_bytes, charset, csha, q4sha)
    (ev_dir / "F2-format.json").write_text(json.dumps(fmt_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    (run_dir / "summary.json").write_text(
        json.dumps(
            {
                "run": run_id,
                "階段": "F（正式任務）",
                "退出碼": {"原始": 0, "最終": 0},
                "前置": {"結果": "通過", "失敗步驟": [], "未執行步驟": []},
                "串接": {"結果": "通過", "失敗步驟": [], "未執行步驟": []},
                "格式": {"結果": "通過", "失敗項目": []},
                "證據保存": {"結果": "通過", "失敗步驟": [], "未執行步驟": []},
                "清理": {"結果": "通過", "F4_acp_close_回收通過": True, "清理失敗旗標": 0, "失敗步驟": []},
                "授權": {"batch_id": batch_id},
                "F 整體": "通過",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (run_dir / "env.json").write_text(
        json.dumps(
            {
                "stage": "F",
                "files": {rel: f"{idx:064x}" for idx, rel in enumerate(EXPECTED_AUTH_FILES_F, start=1)},
                "environment": {"model": EXPECTED_MODEL},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    steps = [
        {"step": "F-auth", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F0", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F1-ollama", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F1-container", "kind": "gate", "ok": True, "detail": "已初始化主工作階段 agent:probe:main"},
        {"step": "F2", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F2-format", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F3", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F3-reply", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F4", "kind": "gate", "ok": True, "detail": "ok"},
        {"step": "F5", "kind": "gate", "ok": True, "detail": "ok"},
    ]
    (run_dir / "steps.jsonl").write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
    cleanup = [
        {"step": "browser", "ok": True, "detail": "closed"},
        {"step": "f4-browser", "ok": True, "detail": "closed"},
        {"step": "mask", "ok": True, "detail": "masked=[]"},
        {"step": "token", "ok": True, "detail": "removed"},
        {"step": "procs", "ok": True, "detail": "none"},
        {"step": "port 11439", "ok": True, "detail": "free"},
        {"step": "port 18960", "ok": True, "detail": "free"},
        {"step": "container-final", "ok": True, "detail": "absent"},
        {"step": "exit", "ok": True, "detail": "orig=0 final=0 cleanup_failed=0"},
        {"step": "auth-close", "ok": True, "detail": "closed"},
    ]
    (run_dir / "cleanup-report.jsonl").write_text("\n".join(json.dumps(c) for c in cleanup) + "\n", encoding="utf-8")
    (ev_dir / "F1-session-create-check.json").write_text(
        json.dumps({"ok": True, "valid": True, "key": "agent:probe:main"}) + "\n",
        encoding="utf-8",
    )
    (f2_ui / "result.json").write_text(
        json.dumps(
            {
                "exit_code": 0,
                "spawn": {"session_key": session_key},
                "task": {"task_sha256": Q4_TASK_SHA256, "acpx_session_id": session_id, "acpx_record_id": session_key},
                "token_checks": {"leak_found": False},
                "browser": {"closed_confirmed": True, "leftover_pids": []},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    session_rows = [
        {"type": "user", "isSidechain": False, "sessionId": session_id, "message": {"role": "user", "content": task_text}},
        {
            "type": "assistant",
            "isSidechain": False,
            "sessionId": session_id,
            "message": {
                "id": "msg_f2_1",
                "role": "assistant",
                "model": EXPECTED_MODEL,
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": reply_text.strip()}],
            },
        },
    ]
    session_jsonl_text = "\n".join(json.dumps(r, ensure_ascii=False) for r in session_rows) + "\n"
    (f2_sess_attempt / f"{session_id}.jsonl").write_text(session_jsonl_text, encoding="utf-8")
    (f3_dir / "session-key.txt").write_text(session_key + "\n", encoding="utf-8")
    (f3_dir / "process-tree.txt").write_text("PID CMD\n1 node\n", encoding="utf-8")
    (f3_dir / "gateway.log").write_text("gateway ready\n", encoding="utf-8")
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
    (m3_dir / f"{session_id}.jsonl").write_text(
        session_jsonl_text,
        encoding="utf-8",
    )
    _write_tree_sha(m3_root, f3_dir / "m3-claude-jsonl.container.sha")
    (m1_dir / "manifest.json").write_text(
        json.dumps({"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "eventCount": 3}) + "\n",
        encoding="utf-8",
    )
    events = [
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "runtime", "type": "session.started", "seq": 1, "sourceSeq": 1},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "user.message", "seq": 2, "sourceSeq": 1, "entryId": "e1", "data": {"message": {"role": "user", "content": task_text}}},
        {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": session_id, "sessionKey": session_key, "source": "transcript", "type": "assistant.message", "seq": 3, "sourceSeq": 2, "entryId": "e2", "data": {"message": {"role": "assistant", "content": [{"type": "text", "text": reply_text.strip()}]}}},
    ]
    (m1_dir / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    _write_tree_sha(m1_root, f3_dir / "m1-trajectory.container.sha")
    (f3_dir / "reply-check.json").write_text(
        json.dumps({"ok": True, "normalized_equal": True, "problems": []}) + "\n",
        encoding="utf-8",
    )
    (ev_dir / "F4-acp-close.json").write_text(
        json.dumps(
            {
                "schema": "b2f-close-v1",
                "ok": True,
                "exit_code": 0,
                "closed_confirmed": True,
                "reply_text": f"✅ Closed ACP session {session_key}. Removed 1 binding.",
                "error": None,
                "token_checks": {"leak_found": False},
                "browser": {"closed_confirmed": True, "leftover_pids": []},
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    (ev_dir / "F4-scan-token.json").write_text(json.dumps({"hits": [], "unreadable": []}) + "\n", encoding="utf-8")
    (ev_dir / "F4-process-tree.txt").write_text("  PID  PPID STAT USER COMMAND\n    1     0 Ss   node /app/dist/index.js\n", encoding="utf-8")
    (ev_dir / "F4-proc-scan.txt").write_text("1 0 S node /app/dist/index.js\n", encoding="utf-8")
    (ev_dir / "F4-close-check.json").write_text(
        json.dumps(
            {"ok": True, "valid": True, "rpc_ok": True, "no_claude_procs": True, "no_acpx_procs": True, "no_zombie_procs": True, "problems": []}
        )
        + "\n",
        encoding="utf-8",
    )
    ledger = [
        {"event": "start", "run_id": run_id, "stage": "F", "seq": 1},
        {"event": "end", "run_id": run_id, "stage": "F", "orig": 0, "final": 0, "cleanup_failed": 0, "ui_exit": 0, "stop_batch": None, "verdict": "通過"},
    ]
    (batch_dir / "ledger.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in ledger) + "\n", encoding="utf-8")

    report_path = base_dir / "B2_F驗收報告.md"
    report_path.write_text(
        "# B2 F 正式任務驗收報告\n\n"
        "## 二、四項自動化驗收結果\n\n"
        "### 1. 串接：**通過**\n"
        "### 2. 格式（C1–C7）：**通過**\n"
        "### 3. 證據保存：**通過**\n"
        "### 4. 清理：**通過**\n\n"
        "## 三、待使用者人工驗收之回覆原文\n\n"
        f"```markdown\n{reply_text}\n```\n\n"
        "## 四、內容驗收重點 1–8（待使用者人工驗收，不納入程式通過判定）\n\n"
        "- [ ] 1. 人工確認\n",
        encoding="utf-8",
    )
    return run_dir, batch_dir, report_path


def build_clean_and_protected_fixtures(base_dir: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """建立清潔狀態與受保護資源測試 JSON 及 baseline。"""
    clean_json = base_dir / "clean.json"
    protected_json = base_dir / "protected.json"
    baseline_json = base_dir / "protected-baseline.json"
    clean_json.write_text(
        json.dumps(
            {
                "command": "clean",
                "ok": True,
                "checks": {
                    "no_model_procs": True,
                    "no_stale_chrome": True,
                    "port_11439_free": True,
                    "port_18960_free": True,
                    "docker_containers": True,
                },
                "problems": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    protected_json.write_text(
        json.dumps(
            {
                "command": "protected",
                "ok": True,
                "checks": {"baseline_valid": True, "container": True, "runs": True, "ledgers": True},
                "diffs": [],
                "problems": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    baseline_json.write_text(json.dumps({"schema": "b2-protected-baseline-v1"}) + "\n", encoding="utf-8")
    return baseline_json, clean_json, protected_json


def build_audit_fixtures(base_dir: pathlib.Path) -> pathlib.Path:
    """建立 M1–M8 全部通過之審計報告目錄（不含 audit-final.md）。"""
    audit_dir = base_dir / "audits"
    audit_dir.mkdir(parents=True, exist_ok=True)
    for milestone, filename in MILESTONE_AUDITS:
        (audit_dir / filename).write_text(f"# {milestone} 審計報告\n\n審計結論：通過\n", encoding="utf-8")
    return audit_dir


class TestCheckAllAC(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="test-check-all-ac-"))
        self.diag_glob, self.diag_conclusion = build_diag_fixtures(self.tmp)
        self.offline_summary = build_offline_fixtures(self.tmp, with_step_results=True)
        self.r_run, self.r_batch = build_r_fixtures(self.tmp)
        self.f_run, self.f_batch, self.f_report = build_f_fixtures(self.tmp)
        self.baseline, self.clean_json, self.protected_json = build_clean_and_protected_fixtures(self.tmp)
        self.audit_dir = build_audit_fixtures(self.tmp)
        self.out_path = self.tmp / "out" / "ac-matrix.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _base_args(self) -> list[str]:
        return [
            "--out", str(self.out_path),
            "--diag-glob", self.diag_glob,
            "--diag-conclusion", str(self.diag_conclusion),
            "--offline-summary", str(self.offline_summary),
            "--r-run", str(self.r_run),
            "--r-batch", str(self.r_batch),
            "--f-run", str(self.f_run),
            "--f-batch", str(self.f_batch),
            "--f-report", str(self.f_report),
            "--baseline", str(self.baseline),
            "--audit-dir", str(self.audit_dir),
            "--skip-live-clean",
            "--clean-json", str(self.clean_json),
            "--protected-json", str(self.protected_json),
        ]

    def _assert_only_failed(self, data: dict, failed_ac: str):
        self.assertFalse(data["overall_ok"])
        for ac_id in ("AC-1", "AC-2", "AC-3", "AC-4", "AC-5", "AC-6"):
            if ac_id == failed_ac:
                self.assertFalse(data["ac"][ac_id]["ok"], f"expected {ac_id} to fail: {data['ac'][ac_id]}")
            else:
                self.assertTrue(data["ac"][ac_id]["ok"], f"expected {ac_id} to stay ok: {data['ac'][ac_id]}")

    # 1. AC-1..AC-6 全部通過（含 --out 寫檔，以及 --require-final-audit 通過路徑）
    def test_all_ac_pass_and_writes_out(self):
        rc, data, stderr = run_cli(*self._base_args())
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["overall_ok"])
        self.assertEqual(data["problems"], [])
        for ac_id in ("AC-1", "AC-2", "AC-3", "AC-4", "AC-5", "AC-6"):
            self.assertTrue(data["ac"][ac_id]["ok"], f"{ac_id} failed: {data['ac'][ac_id]}")
        self.assertFalse(data["ac"]["AC-6"]["final_audit_present"])
        self.assertTrue(data["ac"]["AC-2"]["details"]["step_results_checked"])
        self.assertTrue(self.out_path.is_file())
        self.assertEqual(json.loads(self.out_path.read_text(encoding="utf-8")), data)

        # 加入通過的 audit-final.md 並啟用 --require-final-audit
        (self.audit_dir / "audit-final.md").write_text("# Final Audit\n\n審計結論：通過\n", encoding="utf-8")
        rc2, data2, stderr2 = run_cli(*self._base_args(), "--require-final-audit")
        self.assertEqual(rc2, 0, f"stderr={stderr2} data={data2}")
        self.assertTrue(data2["overall_ok"])
        self.assertTrue(data2["ac"]["AC-6"]["final_audit_present"])
        self.assertTrue(data2["ac"]["AC-6"]["final_audit_ok"])

    # 2. AC-1 失敗（缺 VERDICT: PROCEED、診斷目錄不足 6 筆、summarize-S2 未成立）
    def test_ac1_failures(self):
        with self.subTest(case="missing_proceed"):
            self.diag_conclusion.write_text("# M2\n\n- VERDICT: STOP\n", encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-1")
            self.diag_conclusion.write_text("# M2\n\n- **VERDICT: PROCEED**\n", encoding="utf-8")

        with self.subTest(case="fewer_than_6_diag_runs"):
            shutil.rmtree(self.tmp / "diag-runs" / "D-S1-20261209-080006")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-1")

        with self.subTest(case="summarize_s2_not_established"):
            _, self.diag_conclusion = build_diag_fixtures(self.tmp / "sub2")
            s2_path = self.diag_conclusion.parent / "m2-runs" / "summarize-S2.json"
            s2_path.write_text(json.dumps({"scenario": "S2", "q_ab": {"result": "證據不足"}}, ensure_ascii=False), encoding="utf-8")
            args = self._base_args()
            args[args.index("--diag-glob") + 1] = str(self.tmp / "sub2" / "diag-runs" / "D-S*-20261209-08000*")
            args[args.index("--diag-conclusion") + 1] = str(self.diag_conclusion)
            rc, data, _ = run_cli(*args)
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-1")

    # 3. AC-2 失敗（檔案不存在、少 1 套、某套 rc=1、step-results.jsonl 不一致）
    def test_ac2_failures(self):
        orig_text = self.offline_summary.read_text(encoding="utf-8")

        with self.subTest(case="missing_offline_summary"):
            args = self._base_args()
            args[args.index("--offline-summary") + 1] = str(self.tmp / "nonexistent-summary.json")
            rc, data, _ = run_cli(*args)
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")

        with self.subTest(case="missing_one_suite"):
            obj = json.loads(orig_text)
            obj["total"] = 13
            obj["passed"] = 13
            del obj["suite_results"]["e2e_offline_tests"]
            self.offline_summary.write_text(json.dumps(obj), encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")

        with self.subTest(case="suite_rc_nonzero"):
            obj = json.loads(orig_text)
            obj["suite_results"]["ui_driver_tests"] = {"ok": False, "rc": 1}
            self.offline_summary.write_text(json.dumps(obj), encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")

        with self.subTest(case="step_results_mismatch"):
            self.offline_summary.write_text(orig_text, encoding="utf-8")
            sr_path = self.offline_summary.parent / "run-meta" / "step-results.jsonl"
            lines = sr_path.read_text(encoding="utf-8").splitlines()
            sr_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")

    # 4. AC-3 失敗（無效 R run 目錄）
    def test_ac3_failure_invalid_r_run(self):
        (self.r_run / "summary.json").unlink()
        rc, data, _ = run_cli(*self._base_args())
        self.assertEqual(rc, 1)
        self._assert_only_failed(data, "AC-3")

    # 5. AC-4 失敗（報告與 reply.txt 原文不符、缺結論或人工區段、無效 F run）
    def test_ac4_failures(self):
        orig_report = self.f_report.read_text(encoding="utf-8")

        with self.subTest(case="reply_mismatch_in_report"):
            self.f_report.write_text(orig_report.replace("青禾設計", "藍天設計"), encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-4")
            self.assertFalse(data["ac"]["AC-4"]["details"]["reply_exact_match"])

        with self.subTest(case="missing_automated_conclusion"):
            self.f_report.write_text(orig_report.replace("### 4. 清理：**通過**", "### 4. 清理：**不通過**"), encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-4")
            self.assertFalse(data["ac"]["AC-4"]["details"]["automated_conclusions"]["清理"])

        with self.subTest(case="missing_human_acceptance_section"):
            self.f_report.write_text(orig_report.replace("待使用者人工驗收", "其他章節"), encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-4")
            self.assertFalse(data["ac"]["AC-4"]["details"]["human_acceptance_section"])

        with self.subTest(case="invalid_f_run"):
            self.f_report.write_text(orig_report, encoding="utf-8")
            (self.f_run / "evidence" / "F2-format.json").unlink()
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-4")

    # 6. AC-5 失敗（clean 或 protected 回傳 ok=false / diffs 非空）
    def test_ac5_failures(self):
        with self.subTest(case="clean_not_ok"):
            self.clean_json.write_text(json.dumps({"command": "clean", "ok": False, "problems": ["port busy"]}), encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-5")

        with self.subTest(case="protected_has_diffs"):
            self.clean_json.write_text(json.dumps({"command": "clean", "ok": True, "problems": []}), encoding="utf-8")
            self.protected_json.write_text(
                json.dumps({"command": "protected", "ok": False, "diffs": [{"target": "run:x"}], "problems": ["drift"]}),
                encoding="utf-8",
            )
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-5")

    # 7. AC-6 失敗（某里程碑最後一行不是「審計結論：通過」、或啟用 --require-final-audit 但缺／未通過）
    def test_ac6_failures(self):
        with self.subTest(case="milestone_wrong_verdict"):
            m5_path = self.audit_dir / "audit-m5-r3.md"
            m5_path.write_text("# M5\n\n審計結論：需修正\n", encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args())
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-6")
            m5_path.write_text("# M5\n\n審計結論：通過\n", encoding="utf-8")

        with self.subTest(case="require_final_audit_missing"):
            rc, data, _ = run_cli(*self._base_args(), "--require-final-audit")
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-6")
            self.assertFalse(data["ac"]["AC-6"]["final_audit_present"])

        with self.subTest(case="require_final_audit_not_pass"):
            (self.audit_dir / "audit-final.md").write_text("# Final\n\n審計結論：需修正\n", encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args(), "--require-final-audit")
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-6")
            self.assertTrue(data["ac"]["AC-6"]["final_audit_present"])
            self.assertFalse(data["ac"]["AC-6"]["final_audit_ok"])

    # 8. CLI 參數錯誤回傳 exit 2
    def test_cli_arg_errors_return_exit_2(self):
        rc1, _, _ = run_cli("--skip-live-clean")
        self.assertEqual(rc1, 2)

        rc2, _, _ = run_cli("--clean-json", str(self.clean_json))
        self.assertEqual(rc2, 2)

        rc3, _, _ = run_cli(*self._base_args(), "--out", "   ")
        self.assertEqual(rc3, 2)

        rc4, _, _ = run_cli(*self._base_args(), "--revision-audits", "   ")
        self.assertEqual(rc4, 2)

        rc5, _, _ = run_cli(*self._base_args(), "--revision-audits", "a.md,")
        self.assertEqual(rc5, 2)

    # @bdd-scenario: UC-3
    def _populate_strict_final_audits(self) -> None:
        (self.audit_dir / "audit-final.md").write_text("# Final Audit\n\n審計結論：通過\n", encoding="utf-8")
        for rev_file in DEFAULT_REVISION_AUDITS:
            (self.audit_dir / rev_file).write_text(f"# {rev_file}\n\n審計結論：通過\n", encoding="utf-8")

    # @bdd-scenario: UC-3
    def test_strict_final_pass_and_offline_replay_mode_marker(self):
        self._populate_strict_final_audits()
        rc, data, stderr = run_cli(*self._base_args(), "--strict-final")
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["overall_ok"])
        self.assertTrue(data["strict_final"])
        self.assertEqual(data["mode"], "offline-replay")
        self.assertEqual(data["ac"]["AC-5"]["details"]["mode"], "offline-replay")
        self.assertEqual(data["ac"]["AC-2"]["details"]["suite_profile"], "14-legacy")
        self.assertTrue(data["ac"]["AC-2"]["details"]["step_results_checked"])
        self.assertTrue(data["ac"]["AC-6"]["final_audit_ok"])
        self.assertTrue(data["ac"]["AC-6"]["revision_audits_pass"])

    # @bdd-scenario: UC-3
    def test_strict_final_failures_missing_artifacts(self):
        self._populate_strict_final_audits()

        with self.subTest(case="missing_step_results"):
            sr_path = self.offline_summary.parent / "run-meta" / "step-results.jsonl"
            backup = sr_path.read_text(encoding="utf-8")
            sr_path.unlink()
            rc, data, _ = run_cli(*self._base_args(), "--strict-final")
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")
            self.assertFalse(data["ac"]["AC-2"]["details"]["step_results_checked"])
            self.assertTrue(
                any("step-results.jsonl" in p for p in data["ac"]["AC-2"]["problems"]),
                data["ac"]["AC-2"]["problems"],
            )
            sr_path.write_text(backup, encoding="utf-8")

        with self.subTest(case="missing_final_audit"):
            final_path = self.audit_dir / "audit-final.md"
            final_path.unlink()
            rc, data, _ = run_cli(*self._base_args(), "--strict-final")
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-6")
            self.assertFalse(data["ac"]["AC-6"]["final_audit_present"])
            self.assertTrue(
                any("audit-final.md" in p for p in data["ac"]["AC-6"]["problems"]),
                data["ac"]["AC-6"]["problems"],
            )
            final_path.write_text("# Final Audit\n\n審計結論：通過\n", encoding="utf-8")

        with self.subTest(case="missing_one_revision_audit"):
            target_rev = DEFAULT_REVISION_AUDITS[2]
            rev_path = self.audit_dir / target_rev
            rev_path.unlink()
            rc, data, _ = run_cli(*self._base_args(), "--strict-final")
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-6")
            self.assertFalse(data["ac"]["AC-6"]["revision_audits_pass"])
            self.assertTrue(
                any(target_rev in p for p in data["ac"]["AC-6"]["problems"]),
                data["ac"]["AC-6"]["problems"],
            )
            rev_path.write_text(f"# {target_rev}\n\n審計結論：通過\n", encoding="utf-8")

        with self.subTest(case="revision_audit_not_passed"):
            target_rev = DEFAULT_REVISION_AUDITS[0]
            rev_path = self.audit_dir / target_rev
            rev_path.write_text(f"# {target_rev}\n\n審計結論：需修正\n", encoding="utf-8")
            rc, data, _ = run_cli(*self._base_args(), "--strict-final")
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-6")
            self.assertTrue(
                any(target_rev in p for p in data["ac"]["AC-6"]["problems"]),
                data["ac"]["AC-6"]["problems"],
            )
            rev_path.write_text(f"# {target_rev}\n\n審計結論：通過\n", encoding="utf-8")

        with self.subTest(case="custom_revision_audits_override"):
            (self.audit_dir / "custom-rev-1.md").write_text("# c1\n\n審計結論：通過\n", encoding="utf-8")
            rc_fail, data_fail, _ = run_cli(
                *self._base_args(),
                "--strict-final",
                "--revision-audits",
                "custom-rev-1.md,custom-rev-2.md",
            )
            self.assertEqual(rc_fail, 1)
            self._assert_only_failed(data_fail, "AC-6")
            self.assertTrue(
                any("custom-rev-2.md" in p for p in data_fail["ac"]["AC-6"]["problems"]),
                data_fail["ac"]["AC-6"]["problems"],
            )

            (self.audit_dir / "custom-rev-2.md").write_text("# c2\n\n審計結論：通過\n", encoding="utf-8")
            rc_ok, data_ok, _ = run_cli(
                *self._base_args(),
                "--strict-final",
                "--revision-audits",
                "custom-rev-1.md",
                "--revision-audits",
                "custom-rev-2.md",
            )
            self.assertEqual(rc_ok, 0, data_ok)
            self.assertTrue(data_ok["overall_ok"])
            self.assertEqual(data_ok["revision_audits"], ["custom-rev-1.md", "custom-rev-2.md"])

    # @bdd-scenario: UC-3
    def test_default_mode_backward_compatible_without_step_results_or_final_audits(self):
        sr_path = self.offline_summary.parent / "run-meta" / "step-results.jsonl"
        sr_path.unlink()
        rc, data, stderr = run_cli(*self._base_args())
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["overall_ok"])
        self.assertFalse(data["strict_final"])
        self.assertFalse(data["ac"]["AC-2"]["details"]["step_results_checked"])
        self.assertFalse(data["ac"]["AC-6"]["final_audit_present"])

    # @bdd-scenario: UC-4
    def test_ac2_suite_profiles_14_legacy_17_full_and_invalid_sets(self):
        with self.subTest(case="accept_14_legacy"):
            rc, data, stderr = run_cli(*self._base_args())
            self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
            self.assertEqual(data["ac"]["AC-2"]["details"]["suite_profile"], "14-legacy")

        with self.subTest(case="accept_17_full"):
            summary_17 = build_offline_fixtures(
                self.tmp,
                suites=REQUIRED_OFFLINE_SUITES_17,
                with_step_results=True,
                target_dir_name="m9-runs-17",
            )
            args = self._base_args()
            args[args.index("--offline-summary") + 1] = str(summary_17)
            rc, data, stderr = run_cli(*args)
            self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
            self.assertTrue(data["overall_ok"])
            self.assertEqual(data["ac"]["AC-2"]["details"]["suite_profile"], "17-full")
            self.assertEqual(data["ac"]["AC-2"]["details"]["step_results_count"], 17)

        with self.subTest(case="reject_15_suites_partial_set"):
            summary_15 = build_offline_fixtures(
                self.tmp,
                suites=REQUIRED_OFFLINE_SUITES_14 + ("check_r_run_tests",),
                with_step_results=True,
                target_dir_name="m9-runs-15",
            )
            args = self._base_args()
            args[args.index("--offline-summary") + 1] = str(summary_15)
            rc, data, _ = run_cli(*args)
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")
            self.assertIsNone(data["ac"]["AC-2"]["details"]["suite_profile"])
            self.assertTrue(
                any("不符合 14-legacy 或 17-full" in p for p in data["ac"]["AC-2"]["problems"]),
                data["ac"]["AC-2"]["problems"],
            )

        with self.subTest(case="reject_wrong_suite_name_even_if_count_14"):
            wrong_14 = REQUIRED_OFFLINE_SUITES_14[:-1] + ("wrong_suite_name",)
            summary_wrong = build_offline_fixtures(
                self.tmp,
                suites=wrong_14,
                with_step_results=True,
                target_dir_name="m9-runs-wrong",
            )
            args = self._base_args()
            args[args.index("--offline-summary") + 1] = str(summary_wrong)
            rc, data, _ = run_cli(*args)
            self.assertEqual(rc, 1)
            self._assert_only_failed(data, "AC-2")
            self.assertIsNone(data["ac"]["AC-2"]["details"]["suite_profile"])
            self.assertIn("e2e_offline_tests", data["ac"]["AC-2"]["details"]["missing_suites"])
            self.assertIn("wrong_suite_name", data["ac"]["AC-2"]["details"]["extra_suites"])
            self.assertTrue(
                any("不符合 14-legacy 或 17-full" in p for p in data["ac"]["AC-2"]["problems"]),
                data["ac"]["AC-2"]["problems"],
            )


if __name__ == "__main__":
    unittest.main()
