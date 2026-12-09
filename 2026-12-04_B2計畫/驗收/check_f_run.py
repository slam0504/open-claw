#!/usr/bin/env python3
"""check_f_run.py — B2 真實 F 階段執行結果自動化驗收腳本。

純 Python 標準庫實作，不修改受檢目錄、不觸碰網路連接埠或 Docker。
獨立重跑 b2_fcheck（C1–C7）、b2_tools.check_gateway_reply 與 b2_tools.check_f_close，
絕不單憑舊結果 JSON 放行。
輸出結構化 JSON 至 stdout（並可透過 --out 寫檔）；
全部通過回傳 exit 0，任一必要檢核不通過回傳 exit 1，參數錯誤回傳 exit 2。

用法：
  check_f_run.py --run <run_dir> [--batch <batch_dir>] [--q4-doc <path>] [--out <json_path>]
"""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import re
import sys

ACCEPT_DIR = pathlib.Path(__file__).resolve().parent
PLAN_DIR = ACCEPT_DIR.parent
TOOLS_PATH = PLAN_DIR / "b2_tools.py"
FCHECK_PATH = PLAN_DIR / "F階段" / "b2_fcheck.py"
DEFAULT_Q4_DOC = PLAN_DIR / "Q4_第一筆任務草稿.md"

_B2_TOOLS_MOD = None
_B2_FCHECK_MOD = None

RUN_DIR_RE = re.compile(r"^F-\d{8}-\d{6}$")
BATCH_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
REQUIRED_GATE_STEPS = (
    "F-auth",
    "F0",
    "F1-ollama",
    "F1-container",
    "F2",
    "F2-format",
    "F3",
    "F3-reply",
    "F4",
    "F5",
)
REQUIRED_MAIN_SESSION_TEXT = "已初始化主工作階段 agent:probe:main"
C1_C7_KEYS = ("C1", "C2", "C3", "C4", "C5", "C6", "C7")
EXPECTED_CHARSET_LEN = 440
EXPECTED_CHARSET_SHA256 = "4f45712360bade79cd35bd32e3660b7577e3e18e20429a450e012cbfb9bb6180"
Q4_TASK_SHA256 = "f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5"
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
F_CLOSE_REPLY_RE = re.compile(r"\bClosed ACP session\b")
HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}$")
PROTECTED_R_BATCH_IDS = frozenset({
    "b2r-batch-20261206-01",
    "b2r-batch-20261206-02",
    "b2r-batch-20261206-03",
    "b2r-batch-20261209-04",
})

EXIT_ORIG_0_RE = re.compile(r"(?:^|\s)orig=0(?:\s|$)")
EXIT_FINAL_0_RE = re.compile(r"(?:^|\s)final=0(?:\s|$)")
EXIT_CLEANUP_ZERO_RE = re.compile(r"(?:^|\s)cleanup_failed=0(?:\s|$)")


def _load_module(mod_name: str, path: pathlib.Path):
    """以 importlib 唯讀載入指定 Python 模組。"""
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"無法載入模組：{path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def load_b2_tools():
    """載入 b2_tools.py，供獨立重跑 check_gateway_reply 與 check_f_close。"""
    global _B2_TOOLS_MOD
    if _B2_TOOLS_MOD is None:
        _B2_TOOLS_MOD = _load_module("_b2_tools_f_recheck", TOOLS_PATH)
    return _B2_TOOLS_MOD


def load_b2_fcheck():
    """載入 F階段/b2_fcheck.py，供獨立重跑 C1–C7 格式檢核（不寫磁碟）。"""
    global _B2_FCHECK_MOD
    if _B2_FCHECK_MOD is None:
        _B2_FCHECK_MOD = _load_module("_b2_fcheck_recheck", FCHECK_PATH)
    return _B2_FCHECK_MOD


def is_strict_int(value) -> bool:
    """回傳 value 是否為整數（排除布林值）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def load_json_dict(path: pathlib.Path, label: str, problems: list[str]) -> dict | None:
    """讀取 JSON 檔並驗證最外層為物件；失敗時將原因加入 problems。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"缺少檔案：{label}")
        return None
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 {label}：{exc}")
        return None
    try:
        obj = json.loads(text)
    except ValueError as exc:
        problems.append(f"{label} 不是合法 JSON：{exc}")
        return None
    if not isinstance(obj, dict):
        problems.append(f"{label} 最外層必須是 JSON 物件")
        return None
    return obj


def load_jsonl_dicts(path: pathlib.Path, label: str, problems: list[str]) -> list[dict] | None:
    """讀取 JSONL 檔，驗證每行皆為合法 JSON 物件且不可有空白行。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"缺少檔案：{label}")
        return None
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 {label}：{exc}")
        return None

    lines = text.splitlines()
    if not lines:
        problems.append(f"{label} 為空")
        return None

    rows: list[dict] = []
    valid = True
    for idx, line in enumerate(lines, start=1):
        if not line.strip():
            problems.append(f"{label} 第 {idx} 行為空白行")
            valid = False
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            problems.append(f"{label} 第 {idx} 行不是合法 JSON：{exc}")
            valid = False
            continue
        if not isinstance(row, dict):
            problems.append(f"{label} 第 {idx} 行最外層必須是 JSON 物件")
            valid = False
            continue
        rows.append(row)
    return rows if valid else None


def _check_empty_list_field(grp: dict, group_name: str, field: str, problems: list[str]) -> None:
    val = grp.get(field)
    if not isinstance(val, list) or val:
        problems.append(f"summary.json 的「{group_name}」{field}必須為空陣列，實際為 {val!r}")


def validate_run_and_summary(run_dir: pathlib.Path, problems: list[str]) -> tuple[bool, dict | None]:
    """核對 F run 目錄與 summary.json，並回傳 (是否通過, summary 物件)。"""
    before = len(problems)
    if not run_dir.is_dir():
        problems.append(f"run_dir 不存在或不是目錄：{run_dir}")
        return False, None
    if not RUN_DIR_RE.fullmatch(run_dir.name):
        problems.append(f"run_dir 名稱不符合 F-YYYYMMDD-HHMMSS：{run_dir.name!r}")

    summary = load_json_dict(run_dir / "summary.json", "summary.json", problems)
    if summary is None:
        return False, None

    if summary.get("run") != run_dir.name:
        problems.append(f"summary.json 的 run={summary.get('run')!r} 與目錄名稱 {run_dir.name!r} 不符")

    if summary.get("階段") != "F（正式任務）":
        problems.append(f"summary.json 的「階段」必須為 'F（正式任務）'，實際為 {summary.get('階段')!r}")

    if summary.get("F 整體") != "通過":
        problems.append(f"summary.json 的「F 整體」必須為 '通過'，實際為 {summary.get('F 整體')!r}")

    exit_codes = summary.get("退出碼")
    if not isinstance(exit_codes, dict):
        problems.append("summary.json 缺少有效的「退出碼」物件")
    else:
        for key in ("原始", "最終"):
            val = exit_codes.get(key)
            if not is_strict_int(val) or val != 0:
                problems.append(f"summary.json 退出碼.{key} 必須為 0，實際為 {val!r}")

    for group_name in ("前置", "串接", "格式", "證據保存", "清理"):
        grp = summary.get(group_name)
        if not isinstance(grp, dict):
            problems.append(f"summary.json 缺少「{group_name}」組物件")
            continue
        if grp.get("結果") != "通過":
            problems.append(f"summary.json 的「{group_name}」結果必須為「通過」，實際為 {grp.get('結果')!r}")

        if group_name == "格式":
            _check_empty_list_field(grp, group_name, "失敗項目", problems)
            if "失敗步驟" in grp:
                _check_empty_list_field(grp, group_name, "失敗步驟", problems)
            if "未執行步驟" in grp:
                _check_empty_list_field(grp, group_name, "未執行步驟", problems)
        elif group_name == "清理":
            _check_empty_list_field(grp, group_name, "失敗步驟", problems)
            if "未執行步驟" in grp:
                _check_empty_list_field(grp, group_name, "未執行步驟", problems)
            if "清理失敗旗標" in grp:
                cf = grp.get("清理失敗旗標")
                if not is_strict_int(cf) or cf != 0:
                    problems.append(f"summary.json 的「清理」清理失敗旗標必須為 0，實際為 {cf!r}")
            if "F4_acp_close_回收通過" in grp and grp.get("F4_acp_close_回收通過") is not True:
                problems.append(
                    f"summary.json 的「清理」F4_acp_close_回收通過必須為 true，實際為 {grp.get('F4_acp_close_回收通過')!r}"
                )
        else:
            _check_empty_list_field(grp, group_name, "失敗步驟", problems)
            _check_empty_list_field(grp, group_name, "未執行步驟", problems)

    env_obj = load_json_dict(run_dir / "env.json", "env.json", problems)
    if env_obj is not None:
        if env_obj.get("stage") != "F":
            problems.append(f"env.json 的 stage 必須為 'F'，實際為 {env_obj.get('stage')!r}")
        files_map = env_obj.get("files")
        if not isinstance(files_map, dict):
            problems.append("env.json 缺少有效的 files 物件")
        else:
            missing_f = sorted(set(EXPECTED_AUTH_FILES_F) - set(files_map))
            extra_f = sorted(set(files_map) - set(EXPECTED_AUTH_FILES_F))
            if missing_f or extra_f:
                problems.append(
                    f"env.json files 必須剛好鎖定 8 檔（缺少={missing_f}、多出={extra_f}）"
                )
            for rel, digest in files_map.items():
                if not isinstance(digest, str) or not HEX64_LOWER_RE.fullmatch(digest):
                    problems.append(f"env.json files[{rel!r}] 雜湊格式不合法：{digest!r}")

    return len(problems) == before, summary


def validate_steps(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 steps.jsonl 必要閘門與 F1-container 主工作階段初始化證據。"""
    before = len(problems)
    rows = load_jsonl_dicts(run_dir / "steps.jsonl", "steps.jsonl", problems)
    if rows is not None:
        gate_rows: dict[str, list[dict]] = {}
        for idx, row in enumerate(rows, start=1):
            step = row.get("step")
            kind = row.get("kind")
            ok = row.get("ok")
            if not isinstance(step, str) or not step:
                problems.append(f"steps.jsonl 第 {idx} 行缺少有效的 step")
                continue
            if not isinstance(kind, str) or kind not in ("gate", "info"):
                problems.append(f"steps.jsonl 第 {idx} 行（step={step!r}）kind 不合法：{kind!r}")
            if not isinstance(ok, bool):
                problems.append(f"steps.jsonl 第 {idx} 行（step={step!r}）ok 必須為布林值：{ok!r}")
            if kind == "gate":
                gate_rows.setdefault(step, []).append(row)
                if ok is not True:
                    problems.append(f"steps.jsonl 閘門步驟 {step!r} 第 {idx} 行 ok={ok!r}（必須為 true）")

        for req in REQUIRED_GATE_STEPS:
            matched = gate_rows.get(req, [])
            if not matched:
                problems.append(f"steps.jsonl 缺少必要閘門步驟：{req}")
            elif not any(r.get("ok") is True for r in matched):
                problems.append(f"steps.jsonl 必要閘門步驟 {req} 未通過")

        f1_rows = gate_rows.get("F1-container", [])
        if f1_rows and not any(
            isinstance(r.get("detail"), str) and REQUIRED_MAIN_SESSION_TEXT in r["detail"]
            for r in f1_rows
        ):
            problems.append(
                f"steps.jsonl 的 F1-container 步驟細節未含「{REQUIRED_MAIN_SESSION_TEXT}」"
            )

    sess_chk = load_json_dict(
        run_dir / "evidence" / "F1-session-create-check.json",
        "evidence/F1-session-create-check.json",
        problems,
    )
    if sess_chk is not None:
        if sess_chk.get("ok") is not True:
            problems.append(f"evidence/F1-session-create-check.json 的 ok 必須為 true，實際為 {sess_chk.get('ok')!r}")
        if sess_chk.get("valid") is not True:
            problems.append(
                f"evidence/F1-session-create-check.json 的 valid 必須為 true，實際為 {sess_chk.get('valid')!r}"
            )
        if "key" in sess_chk and sess_chk.get("key") != "agent:probe:main":
            problems.append(
                f"evidence/F1-session-create-check.json 的 key 必須為 'agent:probe:main'，實際為 {sess_chk.get('key')!r}"
            )

    return len(problems) == before


def _validate_c1_c7_payload(obj: dict, label: str, problems: list[str]) -> bool:
    """檢查 b2f-format-v1 格式檢核 JSON 結構與 C1–C7 通過條件。"""
    before = len(problems)
    if obj.get("schema") != "b2f-format-v1":
        problems.append(f"{label} 的 schema 必須為 'b2f-format-v1'，實際為 {obj.get('schema')!r}")
    if obj.get("pass") is not True:
        problems.append(f"{label} 的 pass 必須為 true，實際為 {obj.get('pass')!r}")

    checks = obj.get("checks")
    if not isinstance(checks, dict):
        problems.append(f"{label} 缺少有效的 checks 物件")
        return False

    for key in C1_C7_KEYS:
        item = checks.get(key)
        if not isinstance(item, dict) or item.get("pass") is not True:
            got = item.get("pass") if isinstance(item, dict) else None
            problems.append(f"{label} checks.{key}.pass 必須為 true，實際為 {got!r}")

    c7 = checks.get("C7")
    if isinstance(c7, dict):
        clen = c7.get("charset_len")
        if not is_strict_int(clen) or clen != EXPECTED_CHARSET_LEN:
            problems.append(f"{label} checks.C7.charset_len 必須為 {EXPECTED_CHARSET_LEN}，實際為 {clen!r}")
        csha = c7.get("charset_sha256")
        if csha != EXPECTED_CHARSET_SHA256:
            problems.append(
                f"{label} checks.C7.charset_sha256 不符核定值：預期 {EXPECTED_CHARSET_SHA256}，實際 {csha!r}"
            )
        hits = c7.get("hits")
        if not isinstance(hits, list) or hits:
            problems.append(f"{label} checks.C7.hits 必須為空陣列，實際為 {hits!r}")

    return len(problems) == before


def validate_format_c1_c7(run_dir: pathlib.Path, q4_doc_path: pathlib.Path, problems: list[str]) -> bool:
    """核對已保存的 F2-format.json 並透過 importlib 獨立重算 reply.txt 的 C1–C7。"""
    before = len(problems)
    ev_dir = run_dir / "evidence"
    fmt_obj = load_json_dict(ev_dir / "F2-format.json", "evidence/F2-format.json", problems)
    if fmt_obj is not None:
        _validate_c1_c7_payload(fmt_obj, "evidence/F2-format.json", problems)

    reply_path = ev_dir / "F2-ui" / "reply.txt"
    if not reply_path.is_file():
        problems.append("C1–C7 重驗無法讀取：缺少 evidence/F2-ui/reply.txt")
        return False

    try:
        raw_reply_bytes = reply_path.read_bytes()
        raw_reply_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"C1–C7 重驗無法讀取 evidence/F2-ui/reply.txt：{exc}")
        return False

    try:
        b2_fcheck = load_b2_fcheck()
        charset, charset_sha256, q4_doc_sha256 = b2_fcheck.load_q4_charset(q4_doc_path)
        recheck = b2_fcheck.evaluate_reply(raw_reply_bytes, charset, charset_sha256, q4_doc_sha256)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"獨立重跑 b2_fcheck 發生例外：{exc}")
        return False

    _validate_c1_c7_payload(recheck, "獨立重驗 b2_fcheck(reply.txt)", problems)
    if fmt_obj is not None:
        saved_sha = fmt_obj.get("reply_sha256")
        if not isinstance(saved_sha, str) or recheck.get("reply_sha256") != saved_sha:
            problems.append(
                f"evidence/F2-format.json 的 reply_sha256={saved_sha!r} 與實際 reply.txt SHA-256 {recheck.get('reply_sha256')!r} 不符"
            )

    return len(problems) == before


def _check_nonempty_file(path: pathlib.Path, label: str, problems: list[str]) -> bool:
    """確認檔案存在且去掉空白後非空。"""
    if not path.is_file():
        problems.append(f"缺少檔案：{label}")
        return False
    try:
        data = path.read_bytes()
    except OSError as exc:
        problems.append(f"無法讀取 {label}：{exc}")
        return False
    if not data.strip():
        problems.append(f"{label} 為空白檔案")
        return False
    return True


def validate_evidence_and_reply(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 F2 任務／UI 結果、F3 必要證據與獨立重跑 check_gateway_reply。"""
    before = len(problems)
    ev_dir = run_dir / "evidence"

    reply_txt = ev_dir / "F2-ui" / "reply.txt"
    reply_ready = False
    if not reply_txt.is_file():
        problems.append("缺少檔案：evidence/F2-ui/reply.txt")
    else:
        try:
            content = reply_txt.read_text(encoding="utf-8")
            if not content.strip():
                problems.append("evidence/F2-ui/reply.txt 為空白檔案")
            else:
                reply_ready = True
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"無法讀取 evidence/F2-ui/reply.txt：{exc}")

    task_txt = ev_dir / "F2.task.txt"
    task_ready = False
    if not task_txt.is_file():
        problems.append("缺少檔案：evidence/F2.task.txt")
    else:
        try:
            raw_task = task_txt.read_text(encoding="utf-8")
            norm_task = raw_task.replace("\r\n", "\n").replace("\r", "\n").strip()
            task_sha = hashlib.sha256(norm_task.encode("utf-8")).hexdigest()
            if task_sha != Q4_TASK_SHA256:
                problems.append(
                    f"evidence/F2.task.txt UTF-8 SHA-256 應為 {Q4_TASK_SHA256}，實際為 {task_sha}"
                )
            else:
                task_ready = True
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"無法讀取 evidence/F2.task.txt：{exc}")

    ui_res_path = ev_dir / "F2-ui" / "result.json"
    ui_res = load_json_dict(ui_res_path, "evidence/F2-ui/result.json", problems)
    if ui_res is not None:
        exit_code = ui_res.get("exit_code")
        if not is_strict_int(exit_code) or exit_code != 0:
            problems.append(f"evidence/F2-ui/result.json 的 exit_code 必須為 0，實際為 {exit_code!r}")

        task_obj = ui_res.get("task")
        got_task_sha = task_obj.get("task_sha256") if isinstance(task_obj, dict) else None
        if got_task_sha != Q4_TASK_SHA256:
            problems.append(
                f"evidence/F2-ui/result.json task.task_sha256 必須為 {Q4_TASK_SHA256}，實際為 {got_task_sha!r}"
            )

        tc = ui_res.get("token_checks")
        if not isinstance(tc, dict):
            problems.append("evidence/F2-ui/result.json 缺少有效的 token_checks 物件")
        elif tc.get("leak_found") is not False:
            problems.append(
                f"evidence/F2-ui/result.json token_checks.leak_found 必須為 false，實際為 {tc.get('leak_found')!r}"
            )

        browser = ui_res.get("browser")
        if not isinstance(browser, dict):
            problems.append("evidence/F2-ui/result.json 缺少有效的 browser 物件")
        else:
            if browser.get("closed_confirmed") is not True:
                problems.append(
                    f"evidence/F2-ui/result.json browser.closed_confirmed 必須為 true，實際為 {browser.get('closed_confirmed')!r}"
                )
            leftover = browser.get("leftover_pids")
            if not isinstance(leftover, list) or leftover:
                problems.append(
                    f"evidence/F2-ui/result.json browser.leftover_pids 必須為空陣列，實際為 {leftover!r}"
                )

    f3_dir = ev_dir / "F3"
    m1_dir = f3_dir / "m1-trajectory"
    m1_ready = False
    if not m1_dir.is_dir():
        problems.append("缺少目錄：evidence/F3/m1-trajectory/")
    else:
        try:
            if not any(m1_dir.iterdir()):
                problems.append("目錄為空：evidence/F3/m1-trajectory/")
            else:
                m1_ready = True
        except OSError as exc:
            problems.append(f"無法讀取 evidence/F3/m1-trajectory/：{exc}")

    m3_dir = f3_dir / "m3-claude-jsonl"
    if not m3_dir.is_dir():
        problems.append("缺少目錄：evidence/F3/m3-claude-jsonl/")
    else:
        try:
            has_nonempty_jsonl = any(
                p.is_file() and p.read_bytes().strip() != b""
                for p in m3_dir.rglob("*.jsonl")
            )
            if not has_nonempty_jsonl:
                problems.append("evidence/F3/m3-claude-jsonl/ 缺少任何非空的 .jsonl 檔案")
        except OSError as exc:
            problems.append(f"無法讀取 evidence/F3/m3-claude-jsonl/：{exc}")

    for fn in ("process-tree.txt", "gateway.log", "ollama.log"):
        _check_nonempty_file(f3_dir / fn, f"evidence/F3/{fn}", problems)

    session_key_path = f3_dir / "session-key.txt"
    session_key = ""
    if not session_key_path.is_file():
        problems.append("缺少檔案：evidence/F3/session-key.txt")
    else:
        try:
            session_key = session_key_path.read_text(encoding="utf-8").strip()
            if not session_key:
                problems.append("evidence/F3/session-key.txt 為空白檔案")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"無法讀取 evidence/F3/session-key.txt：{exc}")

    reply_chk = load_json_dict(f3_dir / "reply-check.json", "evidence/F3/reply-check.json", problems)
    if reply_chk is not None:
        if reply_chk.get("ok") is not True:
            problems.append(f"evidence/F3/reply-check.json 的 ok 必須為 true，實際為 {reply_chk.get('ok')!r}")
        if reply_chk.get("normalized_equal") is not True:
            problems.append(
                f"evidence/F3/reply-check.json 的 normalized_equal 必須為 true，實際為 {reply_chk.get('normalized_equal')!r}"
            )
        if "problems" in reply_chk and reply_chk.get("problems") != []:
            problems.append(f"evidence/F3/reply-check.json 的 problems 非空：{reply_chk.get('problems')!r}")

    # 獨立重跑 b2_tools.check_gateway_reply，絕不單憑舊 reply-check.json 放行
    if m1_ready and reply_ready and task_ready and ui_res is not None and session_key:
        try:
            b2_tools = load_b2_tools()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                recheck_rc = b2_tools.check_gateway_reply(
                    str(m1_dir),
                    "-",
                    str(reply_txt),
                    session_key,
                    str(ui_res_path),
                    "--match-task-file",
                    str(task_txt),
                    "--task-sha256",
                    Q4_TASK_SHA256,
                )
            recheck_out = buf.getvalue().strip()
            try:
                recheck_obj = json.loads(recheck_out) if recheck_out else {}
            except ValueError:
                recheck_obj = {}
            if (
                recheck_rc != 0
                or not isinstance(recheck_obj, dict)
                or recheck_obj.get("ok") is not True
                or recheck_obj.get("normalized_equal") is not True
                or recheck_obj.get("problems") != []
            ):
                problems.append(
                    f"獨立重跑 check-gateway-reply 未通過（rc={recheck_rc}）：{recheck_obj.get('problems') or recheck_out[:240]}"
                )
        except Exception as exc:  # noqa: BLE001
            problems.append(f"獨立重跑 check-gateway-reply 發生例外：{exc}")

    return len(problems) == before


def validate_f4_close(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 F4-close-check.json、F4-acp-close.json（b2_f4_close.mjs 輸出）與 F4-scan-token.json，並獨立重跑 b2_tools.check_f_close。"""
    before = len(problems)
    ev_dir = run_dir / "evidence"
    close_chk = load_json_dict(ev_dir / "F4-close-check.json", "evidence/F4-close-check.json", problems)
    if close_chk is not None:
        for key in ("ok", "valid", "rpc_ok", "no_claude_procs", "no_acpx_procs", "no_zombie_procs"):
            if close_chk.get(key) is not True:
                problems.append(
                    f"evidence/F4-close-check.json 的 {key} 必須為 true，實際為 {close_chk.get(key)!r}"
                )

    rpc_json = ev_dir / "F4-acp-close.json"
    close_res = load_json_dict(rpc_json, "evidence/F4-acp-close.json", problems)
    if close_res is not None:
        if close_res.get("schema") != "b2f-close-v1":
            problems.append(
                f"evidence/F4-acp-close.json 的 schema 必須為 'b2f-close-v1'，實際為 {close_res.get('schema')!r}"
            )
        if close_res.get("ok") is not True:
            problems.append(
                f"evidence/F4-acp-close.json 的 ok 必須為 true，實際為 {close_res.get('ok')!r}"
            )
        ec = close_res.get("exit_code")
        if not is_strict_int(ec) or ec != 0:
            problems.append(
                f"evidence/F4-acp-close.json 的 exit_code 必須為 0，實際為 {ec!r}"
            )
        if close_res.get("closed_confirmed") is not True:
            problems.append(
                f"evidence/F4-acp-close.json 的 closed_confirmed 必須為 true，實際為 {close_res.get('closed_confirmed')!r}"
            )
        err = close_res.get("error")
        if err not in (None, False, "", {}, []):
            problems.append(f"evidence/F4-acp-close.json 含非空 error：{err!r}")
        reply_text = close_res.get("reply_text")
        if not isinstance(reply_text, str) or not F_CLOSE_REPLY_RE.search(reply_text):
            problems.append(
                f"evidence/F4-acp-close.json 的 reply_text 須為字串且含 'Closed ACP session'，實際為 {reply_text!r}"
            )
        tc = close_res.get("token_checks")
        if not isinstance(tc, dict) or tc.get("leak_found") is not False:
            problems.append(
                f"evidence/F4-acp-close.json 的 token_checks.leak_found 必須為 false，實際為 {tc!r}"
            )
        br = close_res.get("browser")
        if (
            not isinstance(br, dict)
            or br.get("closed_confirmed") is not True
            or not isinstance(br.get("leftover_pids"), list)
            or br.get("leftover_pids")
        ):
            problems.append(
                f"evidence/F4-acp-close.json 的 browser 必須為 closed_confirmed=true 且 leftover_pids=[]，實際為 {br!r}"
            )

    scan_tok = load_json_dict(ev_dir / "F4-scan-token.json", "evidence/F4-scan-token.json", problems)
    if scan_tok is not None:
        hits = scan_tok.get("hits")
        unreadable = scan_tok.get("unreadable")
        if not isinstance(hits, list) or hits:
            problems.append(f"evidence/F4-scan-token.json 的 hits 必須為空陣列，實際為 {hits!r}")
        if not isinstance(unreadable, list) or unreadable:
            problems.append(f"evidence/F4-scan-token.json 的 unreadable 必須為空陣列，實際為 {unreadable!r}")

    top_txt = ev_dir / "F4-process-tree.txt"
    proc_txt = ev_dir / "F4-proc-scan.txt"
    try:
        b2_tools = load_b2_tools()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            recheck_rc = b2_tools.check_f_close(str(rpc_json), str(top_txt), str(proc_txt))
        recheck_out = buf.getvalue().strip()
        try:
            recheck_obj = json.loads(recheck_out) if recheck_out else {}
        except ValueError:
            recheck_obj = {}
        if (
            recheck_rc != 0
            or not isinstance(recheck_obj, dict)
            or recheck_obj.get("ok") is not True
            or recheck_obj.get("valid") is not True
            or recheck_obj.get("rpc_ok") is not True
            or recheck_obj.get("problems") != []
        ):
            problems.append(
                f"獨立重跑 check-f-close 未通過（rc={recheck_rc}）：{recheck_obj.get('problems') or recheck_out[:240]}"
            )
    except Exception as exc:  # noqa: BLE001
        problems.append(f"獨立重跑 check-f-close 發生例外：{exc}")

    return len(problems) == before


def _resolve_batch_dir(
    run_dir: pathlib.Path,
    explicit_batch: pathlib.Path | None,
    summary: dict | None,
    problems: list[str],
) -> pathlib.Path | None:
    """解析並驗證 F 批次目錄（若省略 --batch 則自 summary.json['授權']['batch_id'] 推導）。"""
    summary_batch_id = None
    if isinstance(summary, dict) and isinstance(summary.get("授權"), dict):
        raw_bid = summary["授權"].get("batch_id")
        if isinstance(raw_bid, str) and raw_bid.strip() and raw_bid != "無":
            summary_batch_id = raw_bid.strip()

    if explicit_batch is not None:
        if summary_batch_id is not None and explicit_batch.name != summary_batch_id:
            problems.append(
                f"--batch 目錄名稱 {explicit_batch.name!r} 與 summary.json 授權.batch_id {summary_batch_id!r} 不符"
            )
        return explicit_batch

    if summary_batch_id is None:
        problems.append("未提供 --batch 且無法從 summary.json['授權']['batch_id'] 推導批次目錄")
        return None
    if not BATCH_ID_RE.fullmatch(summary_batch_id) or set(summary_batch_id) == {"."}:
        problems.append(f"summary.json 授權.batch_id 格式不合法：{summary_batch_id!r}")
        return None
    return (run_dir.parent.parent / "batches" / summary_batch_id).resolve()


def validate_cleanup_and_ledger(
    run_dir: pathlib.Path,
    explicit_batch: pathlib.Path | None,
    summary: dict | None,
    problems: list[str],
) -> tuple[bool, pathlib.Path | None]:
    """核對 cleanup-report.jsonl、無殘留敏感目錄／token 與 F 批次帳冊。"""
    before = len(problems)
    rows = load_jsonl_dicts(run_dir / "cleanup-report.jsonl", "cleanup-report.jsonl", problems)
    if rows is not None:
        required_steps = {
            "browser",
            "f4-browser",
            "mask",
            "token",
            "procs",
            "port 11439",
            "port 18960",
            "container-final",
            "exit",
            "auth-close",
        }
        seen_steps: set[str] = set()
        exit_rows: list[tuple[int, dict]] = []
        auth_close_rows: list[tuple[int, dict]] = []
        for idx, row in enumerate(rows, start=1):
            step = row.get("step")
            ok = row.get("ok")
            detail = row.get("detail")
            if not isinstance(step, str) or not step:
                problems.append(f"cleanup-report.jsonl 第 {idx} 行缺少有效的 step")
            else:
                seen_steps.add(step)
                if step == "exit":
                    exit_rows.append((idx, row))
                elif step == "auth-close":
                    auth_close_rows.append((idx, row))
            if ok is not True:
                problems.append(f"cleanup-report.jsonl 第 {idx} 行（step={step!r}）ok={ok!r}（必須為 true）")
            if not isinstance(detail, str):
                problems.append(f"cleanup-report.jsonl 第 {idx} 行 detail 必須為字串：{detail!r}")

        missing_steps = sorted(required_steps - seen_steps)
        if missing_steps:
            problems.append(f"cleanup-report.jsonl 缺少必要清理步驟：{missing_steps}")

        if len(exit_rows) != 1:
            problems.append(f"cleanup-report.jsonl 必須剛好含 1 筆 step='exit'，實際為 {len(exit_rows)}")
        else:
            exit_idx, exit_row = exit_rows[0]
            exit_detail = exit_row.get("detail") if isinstance(exit_row.get("detail"), str) else ""
            if not EXIT_ORIG_0_RE.search(exit_detail):
                problems.append(f"cleanup-report.jsonl exit 行 detail 未含 orig=0：{exit_detail!r}")
            if not EXIT_FINAL_0_RE.search(exit_detail):
                problems.append(f"cleanup-report.jsonl exit 行 detail 未含 final=0：{exit_detail!r}")
            if not EXIT_CLEANUP_ZERO_RE.search(exit_detail):
                problems.append(f"cleanup-report.jsonl exit 行 detail 未含 cleanup_failed=0：{exit_detail!r}")
            if len(auth_close_rows) == 1:
                ac_idx, _ = auth_close_rows[0]
                if not (exit_idx == len(rows) - 1 and ac_idx == len(rows)):
                    problems.append(
                        f"cleanup-report.jsonl 尾兩行必須依序為 'exit' 與 'auth-close'，實際位置 exit={exit_idx} auth-close={ac_idx} total={len(rows)}"
                    )
        if len(auth_close_rows) != 1:
            problems.append(f"cleanup-report.jsonl 必須剛好含 1 筆 step='auth-close'，實際為 {len(auth_close_rows)}")

    for forbidden in ("browser-profile", "f4-browser-profile", "token"):
        target = run_dir / forbidden
        if target.exists() or target.is_symlink():
            problems.append(f"run_dir 仍有不應存在的殘留：{forbidden}")

    batch_dir = _resolve_batch_dir(run_dir, explicit_batch, summary, problems)
    if batch_dir is not None:
        if batch_dir.name.startswith("b2r-batch-") or batch_dir.name in PROTECTED_R_BATCH_IDS:
            problems.append(f"F 階段禁止使用 R 批次目錄：{batch_dir.name!r}")
        if not batch_dir.is_dir():
            problems.append(f"batch_dir 不存在或不是目錄：{batch_dir}")
        else:
            ledger_rows = load_jsonl_dicts(batch_dir / "ledger.jsonl", "ledger.jsonl", problems)
            if ledger_rows is not None:
                run_id = run_dir.name
                start_indices: list[int] = []
                end_indices: list[int] = []
                start_records: list[dict] = []
                end_records: list[dict] = []
                for idx, row in enumerate(ledger_rows):
                    if row.get("run_id") != run_id:
                        continue
                    event = row.get("event")
                    if event == "start":
                        start_indices.append(idx)
                        start_records.append(row)
                    elif event == "end":
                        end_indices.append(idx)
                        end_records.append(row)

                if len(start_indices) != 1:
                    problems.append(
                        f"ledger.jsonl 必須剛好有 1 筆 {run_id} 的 start 紀錄，實際為 {len(start_indices)} 筆"
                    )
                if len(end_indices) != 1:
                    problems.append(
                        f"ledger.jsonl 必須剛好有 1 筆 {run_id} 的 end 紀錄，實際為 {len(end_indices)} 筆"
                    )
                if len(start_indices) == 1 and len(end_indices) == 1 and end_indices[0] <= start_indices[0]:
                    problems.append(f"ledger.jsonl 中 {run_id} 的 end 紀錄必須在 start 之後")

                if len(start_records) == 1:
                    st_rec = start_records[0]
                    if "stage" in st_rec and st_rec.get("stage") != "F":
                        problems.append(
                            f"ledger.jsonl start 紀錄的 stage 必須為 'F'，實際為 {st_rec.get('stage')!r}"
                        )

                if len(end_records) == 1:
                    end_rec = end_records[0]
                    if "stage" in end_rec and end_rec.get("stage") != "F":
                        problems.append(
                            f"ledger.jsonl end 紀錄的 stage 必須為 'F'，實際為 {end_rec.get('stage')!r}"
                        )
                    for key, expected in (("orig", 0), ("final", 0), ("cleanup_failed", 0), ("ui_exit", 0)):
                        val = end_rec.get(key)
                        if not is_strict_int(val) or val != expected:
                            problems.append(f"ledger.jsonl end 紀錄的 {key} 必須為 {expected}，實際為 {val!r}")
                    if "stop_batch" not in end_rec or end_rec.get("stop_batch") is not None:
                        problems.append(
                            f"ledger.jsonl end 紀錄的 stop_batch 必須為 null，實際為 {end_rec.get('stop_batch')!r}"
                        )
                    if end_rec.get("verdict") != "通過":
                        problems.append(
                            f"ledger.jsonl end 紀錄的 verdict 必須為 '通過'，實際為 {end_rec.get('verdict')!r}"
                        )

    return len(problems) == before, batch_dir


def check_f_run(
    run_dir: pathlib.Path,
    batch_dir: pathlib.Path | None = None,
    q4_doc_path: pathlib.Path = DEFAULT_Q4_DOC,
) -> dict:
    """執行全部 F 階段驗收項目並回傳結構化結果字典。"""
    problems: list[str] = []
    run_ok, summary = validate_run_and_summary(run_dir, problems)
    steps_ok = validate_steps(run_dir, problems)
    format_ok = validate_format_c1_c7(run_dir, q4_doc_path, problems)
    evidence_ok = validate_evidence_and_reply(run_dir, problems)
    f4_ok = validate_f4_close(run_dir, problems)
    cleanup_ok, resolved_batch_dir = validate_cleanup_and_ledger(run_dir, batch_dir, summary, problems)

    checks = {
        "run_and_summary": run_ok,
        "steps": steps_ok,
        "format_c1_c7": format_ok,
        "evidence_and_reply": evidence_ok,
        "f4_close": f4_ok,
        "cleanup_and_ledger": cleanup_ok,
    }
    return {
        "ok": not problems,
        "run_id": run_dir.name,
        "batch_id": resolved_batch_dir.name if resolved_batch_dir is not None else None,
        "run_dir": str(run_dir),
        "batch_dir": str(resolved_batch_dir) if resolved_batch_dir is not None else None,
        "q4_doc": str(q4_doc_path),
        "checks": checks,
        "problems": problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_f_run.py",
        description="驗證真實 B2 F 階段執行目錄、C1–C7 格式與批次帳冊完整性",
    )
    parser.add_argument("--run", required=True, help="F 執行結果目錄路徑（F-YYYYMMDD-HHMMSS）")
    parser.add_argument("--batch", default=None, help="選填：批次帳冊目錄路徑（含 ledger.jsonl；省略時自 summary.json 推導）")
    parser.add_argument("--q4-doc", default=str(DEFAULT_Q4_DOC), help="選填：Q4_第一筆任務草稿.md 路徑")
    parser.add_argument("--out", default=None, help="選填：將結果 JSON 寫入指定路徑")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run.strip():
        parser.error("--run 不可為空白")
    if args.batch is not None and not args.batch.strip():
        parser.error("--batch 不可為空白")
    if not args.q4_doc.strip():
        parser.error("--q4-doc 不可為空白")
    if args.out is not None and not args.out.strip():
        parser.error("--out 不可為空白")

    run_dir = pathlib.Path(args.run).resolve()
    batch_dir = pathlib.Path(args.batch).resolve() if args.batch is not None else None
    q4_doc_path = pathlib.Path(args.q4_doc).resolve()
    payload = check_f_run(run_dir, batch_dir=batch_dir, q4_doc_path=q4_doc_path)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2)

    if args.out is not None:
        out_path = pathlib.Path(args.out)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            payload["problems"].append(f"無法寫入 --out {out_path}：{exc}")
            payload["ok"] = False
            rendered = json.dumps(payload, ensure_ascii=False, indent=2)

    print(rendered)
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
