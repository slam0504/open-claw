#!/usr/bin/env python3
"""check_f_run.py — B2 真實 F 階段執行結果自動化驗收腳本。

純 Python 標準庫實作，不修改受檢目錄、不觸碰網路連接埠或 Docker。
獨立重跑 b2_fcheck（C1–C7）、b2_tools.verify_tree、b2_tools.check_claude_jsonl、
b2_tools.check_turn（--expected-model）、b2_tools.check_gateway_reply 與
b2_tools.check_f_close，絕不單憑舊結果 JSON 放行。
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
Q4_V3_TASK_LEN = 611
Q4_V4_DOC = PLAN_DIR / "Q4_第一筆任務草稿_v4.md"
Q4_V4_TASK_LEN = 718
Q4_V4_TASK_SHA256 = "c09bb2cd8f555dd8bf3d6579d1dd785f5c8211badc6f2b45329a9cb7aa0e0aac"
Q4_VERSION_SPECS = {
    "v3": {
        "doc": DEFAULT_Q4_DOC,
        "doc_rel": "Q4_第一筆任務草稿.md",
        "task_len": Q4_V3_TASK_LEN,
        "task_sha256": Q4_TASK_SHA256,
    },
    "v4": {
        "doc": Q4_V4_DOC,
        "doc_rel": "Q4_第一筆任務草稿_v4.md",
        "task_len": Q4_V4_TASK_LEN,
        "task_sha256": Q4_V4_TASK_SHA256,
    },
}
EXPECTED_MODEL = "qwen3.6:35b-mlx"
OLLAMA_MESSAGES_200_RE = re.compile(r"\|\s*200\s*\|.*POST\s+\"/v1/messages(?:\?[^\"]*)?\"")
ATTEMPT_DIR_RE = re.compile(r"^attempt-(\d+)$")
OLLAMA_UNCERTAINTY_NOTE = (
    "Ollama GIN 日誌不含 request ID，僅能確認健康檢查後存在成功的 HTTP 200 "
    "POST /v1/messages 請求，無法將單筆請求日誌行唯一歸因至正式回合。"
)
C1_C7_EXPECTED_FIELDS = {
    "C3": ("char_count",),
    "C4": ("item_count",),
    "C5": ("item_count",),
    "C6": ("item_count",),
    "C7": ("charset_len", "charset_sha256", "hits", "charset"),
}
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


def expected_auth_files_for(q4_version: str) -> tuple[str, ...]:
    """依 Q4 版本回傳 F 階段應鎖定的授權檔案清單。"""
    return EXPECTED_AUTH_FILES_F_V4 if q4_version == "v4" else EXPECTED_AUTH_FILES_F


def _try_load_json_dict(path: pathlib.Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None


def detect_q4_version(run_dir: pathlib.Path) -> str:
    """自動偵測受檢 F run 的 Q4 版本（v4 或 v3）。"""
    task_meta = _try_load_json_dict(run_dir / "evidence" / "F2-task-meta.json")
    if task_meta is not None and task_meta.get("q4_version") == "v4":
        return "v4"
    for p in (run_dir / "auth.json", run_dir / "env.json"):
        obj = _try_load_json_dict(p)
        if obj is None:
            continue
        if obj.get("q4_version") == "v4":
            return "v4"
        files_map = obj.get("files")
        if isinstance(files_map, dict) and "Q4_第一筆任務草稿_v4.md" in files_map:
            return "v4"
    return "v3"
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


def validate_run_and_summary(run_dir: pathlib.Path, problems: list[str], q4_version: str = "v3") -> tuple[bool, dict | None]:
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

    expected_files_f = expected_auth_files_for(q4_version)
    spec = Q4_VERSION_SPECS[q4_version]

    env_obj = load_json_dict(run_dir / "env.json", "env.json", problems)
    if env_obj is not None:
        if env_obj.get("stage") != "F":
            problems.append(f"env.json 的 stage 必須為 'F'，實際為 {env_obj.get('stage')!r}")
        if q4_version == "v4" and env_obj.get("q4_version") not in (None, "v4"):
            problems.append(f"env.json 的 q4_version 與 v4 不符：{env_obj.get('q4_version')!r}")
        elif q4_version == "v3" and env_obj.get("q4_version") not in (None, "v3"):
            problems.append(f"env.json 的 q4_version 與 v3 不符：{env_obj.get('q4_version')!r}")
        files_map = env_obj.get("files")
        if not isinstance(files_map, dict):
            problems.append("env.json 缺少有效的 files 物件")
        else:
            missing_f = sorted(set(expected_files_f) - set(files_map))
            extra_f = sorted(set(files_map) - set(expected_files_f))
            if missing_f or extra_f:
                problems.append(
                    f"env.json files 必須剛好鎖定 8 檔（{q4_version}；缺少={missing_f}、多出={extra_f}）"
                )
            for rel, digest in files_map.items():
                if not isinstance(digest, str) or not HEX64_LOWER_RE.fullmatch(digest):
                    problems.append(f"env.json files[{rel!r}] 雜湊格式不合法：{digest!r}")

    auth_path = run_dir / "auth.json"
    if auth_path.is_file():
        auth_obj = load_json_dict(auth_path, "auth.json", problems)
        if auth_obj is not None:
            if auth_obj.get("stage") != "F":
                problems.append(f"auth.json 的 stage 必須為 'F'，實際為 {auth_obj.get('stage')!r}")
            if q4_version == "v4" and auth_obj.get("q4_version") != "v4":
                problems.append(f"auth.json（v4）缺少或錯誤的 q4_version：{auth_obj.get('q4_version')!r}")
            elif q4_version == "v3" and auth_obj.get("q4_version") not in (None, "v3"):
                problems.append(f"auth.json（v3）不接受 q4_version={auth_obj.get('q4_version')!r}")
            auth_files = auth_obj.get("files")
            if not isinstance(auth_files, dict):
                problems.append("auth.json 缺少有效的 files 物件")
            else:
                missing_af = sorted(set(expected_files_f) - set(auth_files))
                extra_af = sorted(set(auth_files) - set(expected_files_f))
                if missing_af or extra_af:
                    problems.append(
                        f"auth.json files 必須符合 {q4_version} 8 檔清單（缺少={missing_af}、多出={extra_af}）"
                    )
    elif q4_version == "v4":
        problems.append("v4 執行缺少 auth.json，無法驗證 q4_version 與授權檔案清單")

    task_meta_path = run_dir / "evidence" / "F2-task-meta.json"
    if task_meta_path.is_file():
        meta_obj = load_json_dict(task_meta_path, "evidence/F2-task-meta.json", problems)
        if meta_obj is not None:
            if "q4_version" in meta_obj and meta_obj.get("q4_version") != q4_version:
                problems.append(
                    f"evidence/F2-task-meta.json 的 q4_version={meta_obj.get('q4_version')!r} 與偵測版本 {q4_version!r} 不符"
                )
            if "char_len" in meta_obj and meta_obj.get("char_len") != spec["task_len"]:
                problems.append(
                    f"evidence/F2-task-meta.json 的 char_len={meta_obj.get('char_len')!r} 應為 {spec['task_len']}"
                )
            if "sha256" in meta_obj and meta_obj.get("sha256") != spec["task_sha256"]:
                problems.append(
                    f"evidence/F2-task-meta.json 的 sha256={meta_obj.get('sha256')!r} 應為 {spec['task_sha256']}"
                )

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
        c7_charset = c7.get("charset")
        if not isinstance(c7_charset, str) or not c7_charset:
            problems.append(f"{label} checks.C7 缺少有效的 charset 字串")
        else:
            if len(c7_charset) != EXPECTED_CHARSET_LEN:
                problems.append(
                    f"{label} checks.C7.charset 長度必須為 {EXPECTED_CHARSET_LEN}，實際為 {len(c7_charset)}"
                )
            actual_c7_sha = hashlib.sha256(c7_charset.encode("utf-8")).hexdigest()
            if actual_c7_sha != EXPECTED_CHARSET_SHA256:
                problems.append(
                    f"{label} checks.C7.charset SHA-256 不符核定值：預期 {EXPECTED_CHARSET_SHA256}，實際 {actual_c7_sha}"
                )

    return len(problems) == before


def _compare_format_with_recheck(fmt_obj: dict, recheck: dict, problems: list[str]) -> None:
    """逐項比對保存的 F2-format.json 與獨立重算結果，攔截僅竄改指標卻保留 pass=true 的檔案。"""
    saved_sha = fmt_obj.get("reply_sha256")
    if not isinstance(saved_sha, str) or recheck.get("reply_sha256") != saved_sha:
        problems.append(
            f"evidence/F2-format.json 的 reply_sha256={saved_sha!r} 與實際 reply.txt SHA-256 {recheck.get('reply_sha256')!r} 不符"
        )
    saved_q4_sha = fmt_obj.get("q4_doc_sha256")
    if not isinstance(saved_q4_sha, str) or recheck.get("q4_doc_sha256") != saved_q4_sha:
        problems.append(
            f"evidence/F2-format.json 的 q4_doc_sha256={saved_q4_sha!r} 與 Q4 文件 SHA-256 {recheck.get('q4_doc_sha256')!r} 不符"
        )
    if fmt_obj.get("pass") != recheck.get("pass"):
        problems.append(
            f"evidence/F2-format.json 的 pass={fmt_obj.get('pass')!r} 與獨立重算結果 {recheck.get('pass')!r} 不符"
        )

    fmt_checks = fmt_obj.get("checks")
    re_checks = recheck.get("checks")
    if not isinstance(fmt_checks, dict) or not isinstance(re_checks, dict):
        return

    for key in C1_C7_KEYS:
        saved_item = fmt_checks.get(key)
        recomp_item = re_checks.get(key)
        if not isinstance(saved_item, dict) or not isinstance(recomp_item, dict):
            continue
        if saved_item.get("pass") != recomp_item.get("pass"):
            problems.append(
                f"evidence/F2-format.json checks.{key}.pass={saved_item.get('pass')!r} 與獨立重算值 {recomp_item.get('pass')!r} 不符"
            )
        for field in C1_C7_EXPECTED_FIELDS.get(key, ()):
            saved_val = saved_item.get(field)
            recomp_val = recomp_item.get(field)
            if saved_val == recomp_val:
                continue
            if key == "C7" and field == "charset":
                if isinstance(saved_val, str) and saved_val:
                    problems.append("evidence/F2-format.json checks.C7.charset 與 Q4 文件 440 字表內容不符")
                continue
            problems.append(
                f"evidence/F2-format.json checks.{key}.{field}={saved_val!r} 與獨立重算值 {recomp_val!r} 不符"
            )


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
        _compare_format_with_recheck(fmt_obj, recheck, problems)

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


def _verify_tree_sha(
    sha_path: pathlib.Path,
    root_dir: pathlib.Path,
    label: str,
    b2_tools,
    problems: list[str],
) -> bool:
    """使用 b2_tools.verify_tree 核對 .container.sha 與目錄檔案雜湊是否完全一致。"""
    if not sha_path.is_file():
        problems.append(f"缺少檔案：{label}")
        return False
    try:
        raw_sha = sha_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 {label}：{exc}")
        return False
    if not raw_sha.strip():
        problems.append(f"{label} 為空白檔案")
        return False

    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = b2_tools.verify_tree(str(sha_path), str(root_dir))
    except Exception as exc:  # noqa: BLE001
        problems.append(f"獨立重跑 verify_tree({label}) 發生例外：{exc}")
        return False

    out = buf.getvalue().strip()
    try:
        verify_obj = json.loads(out) if out else {}
    except ValueError:
        verify_obj = {}
    if rc != 0:
        problems.append(
            f"{label} 雜湊驗證未通過（rc={rc}）：{verify_obj or out[:240]}"
        )
        return False
    return True


def _validate_ollama_log(ollama_path: pathlib.Path, problems: list[str]) -> dict:
    """核對 evidence/F3/ollama.log 至少含健康檢查與正式回合各 1 筆 HTTP 200 POST /v1/messages，並保留歸因不確定性註記。"""
    detail = {
        "http_200_messages_count": 0,
        "uncertainty_note": OLLAMA_UNCERTAINTY_NOTE,
    }
    if not ollama_path.is_file():
        problems.append("缺少檔案：evidence/F3/ollama.log")
        return detail
    try:
        text = ollama_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 evidence/F3/ollama.log：{exc}")
        return detail
    if not text.strip():
        problems.append("evidence/F3/ollama.log 為空白檔案")
        return detail

    matches = [ln for ln in text.splitlines() if OLLAMA_MESSAGES_200_RE.search(ln)]
    count = len(matches)
    detail["http_200_messages_count"] = count
    if count == 0:
        note = "（僅含 'no events'）" if text.strip() == "no events" else ""
        problems.append(
            f"evidence/F3/ollama.log 未含任何成功的 HTTP 200 POST /v1/messages 請求{note}（實際 0 筆，健康檢查與正式回合至少需 2 筆）"
        )
    elif count < 2:
        problems.append(
            f"evidence/F3/ollama.log 在健康檢查後缺少成功的 HTTP 200 POST /v1/messages 請求（僅 {count} 筆，至少需 2 筆）"
        )
    return detail


def _run_check_turn(
    session_jsonl: pathlib.Path,
    session_id: str,
    task_txt: pathlib.Path,
    reply_txt: pathlib.Path,
    b2_tools,
    display_label: str,
    problems: list[str],
    task_sha256: str = Q4_TASK_SHA256,
) -> None:
    """呼叫 b2_tools.check_turn（含 --expected-model 與 --task-sha256）重驗單一 JSONL 工作階段紀錄。"""
    buf = io.StringIO()
    err_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err_buf):
            rc = b2_tools.check_turn(
                str(session_jsonl),
                session_id,
                "-",
                str(task_txt),
                str(reply_txt),
                "--match-task-file",
                str(task_txt),
                "--task-sha256",
                task_sha256,
                "--expected-model",
                EXPECTED_MODEL,
            )
    except Exception as exc:  # noqa: BLE001
        problems.append(f"獨立重跑 {display_label} check-turn 發生例外：{exc}")
        return

    out = buf.getvalue().strip()
    try:
        turn_obj = json.loads(out) if out else {}
    except ValueError:
        turn_obj = {}
    if (
        rc != 0
        or not isinstance(turn_obj, dict)
        or turn_obj.get("ok") is not True
        or turn_obj.get("model_check") != "ok"
        or turn_obj.get("problems") != []
    ):
        err_msg = err_buf.getvalue().strip()
        detail_msg = (
            turn_obj.get("problems")
            if isinstance(turn_obj, dict) and turn_obj.get("problems")
            else (out[:240] or err_msg[:240])
        )
        problems.append(
            f"獨立重驗 {display_label} check-turn 未通過"
            f"（rc={rc}, model_check={turn_obj.get('model_check') if isinstance(turn_obj, dict) else None!r}, "
            f"model={turn_obj.get('model') if isinstance(turn_obj, dict) else None!r}）：{detail_msg}"
        )


def _validate_f2_session(
    ev_dir: pathlib.Path,
    session_id: str,
    task_txt: pathlib.Path,
    reply_txt: pathlib.Path,
    b2_tools,
    problems: list[str],
    task_sha256: str = Q4_TASK_SHA256,
) -> None:
    """使用 b2_tools.check_turn（含 --expected-model）重驗 F2-session 有效 attempt JSONL。"""
    f2_sess_dir = ev_dir / "F2-session"
    if not f2_sess_dir.is_dir():
        problems.append("缺少目錄：evidence/F2-session/")
        return

    attempts: list[tuple[int, pathlib.Path]] = []
    try:
        for child in f2_sess_dir.iterdir():
            if not child.is_dir():
                continue
            m = ATTEMPT_DIR_RE.fullmatch(child.name)
            if m:
                attempts.append((int(m.group(1)), child))
    except OSError as exc:
        problems.append(f"無法讀取 evidence/F2-session/：{exc}")
        return

    if not attempts:
        problems.append("evidence/F2-session/ 缺少 attempt-* 子目錄")
        return
    attempts.sort(key=lambda item: item[0])

    if not session_id:
        return

    matched_attempts = [p for _, p in attempts if (p / f"{session_id}.jsonl").is_file()]
    active_attempt = matched_attempts[-1] if matched_attempts else attempts[-1][1]
    session_jsonl = active_attempt / f"{session_id}.jsonl"
    if not session_jsonl.is_file():
        other_jsonl = sorted(active_attempt.glob("*.jsonl"))
        if other_jsonl:
            session_jsonl = other_jsonl[0]
        else:
            problems.append(
                f"缺少工作階段紀錄：evidence/F2-session/{active_attempt.name}/{session_id}.jsonl"
            )
            return

    _run_check_turn(
        session_jsonl,
        session_id,
        task_txt,
        reply_txt,
        b2_tools,
        f"evidence/F2-session/{active_attempt.name}/{session_jsonl.name}",
        problems,
        task_sha256=task_sha256,
    )


def validate_evidence_and_reply(run_dir: pathlib.Path, problems: list[str], q4_version: str = "v3") -> tuple[bool, dict]:
    """核對 F2 任務／UI／session 結果、F3 必要證據與獨立重跑 check_gateway_reply。"""
    before = len(problems)
    spec = Q4_VERSION_SPECS[q4_version]
    expected_task_len = spec["task_len"]
    expected_task_sha = spec["task_sha256"]
    ev_dir = run_dir / "evidence"
    details: dict = {}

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
    raw_task = ""
    task_ready = False
    if not task_txt.is_file():
        problems.append("缺少檔案：evidence/F2.task.txt")
    else:
        try:
            raw_task = task_txt.read_text(encoding="utf-8")
            norm_task = raw_task.replace("\r\n", "\n").replace("\r", "\n").strip()
            task_sha = hashlib.sha256(norm_task.encode("utf-8")).hexdigest()
            if len(norm_task) != expected_task_len:
                problems.append(
                    f"evidence/F2.task.txt ({q4_version}) 長度應為 {expected_task_len}，實際為 {len(norm_task)}"
                )
            elif task_sha != expected_task_sha:
                problems.append(
                    f"evidence/F2.task.txt ({q4_version}) UTF-8 SHA-256 應為 {expected_task_sha}，實際為 {task_sha}"
                )
            else:
                task_ready = True
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"無法讀取 evidence/F2.task.txt：{exc}")

    ui_res_path = ev_dir / "F2-ui" / "result.json"
    ui_res = load_json_dict(ui_res_path, "evidence/F2-ui/result.json", problems)
    session_id = ""
    if ui_res is not None:
        exit_code = ui_res.get("exit_code")
        if not is_strict_int(exit_code) or exit_code != 0:
            problems.append(f"evidence/F2-ui/result.json 的 exit_code 必須為 0，實際為 {exit_code!r}")

        task_obj = ui_res.get("task")
        got_task_sha = task_obj.get("task_sha256") if isinstance(task_obj, dict) else None
        if got_task_sha != expected_task_sha:
            problems.append(
                f"evidence/F2-ui/result.json task.task_sha256 ({q4_version}) 必須為 {expected_task_sha}，實際為 {got_task_sha!r}"
            )
        raw_sid = task_obj.get("acpx_session_id") if isinstance(task_obj, dict) else None
        if isinstance(raw_sid, str) and raw_sid.strip():
            session_id = raw_sid.strip()
        else:
            problems.append(
                f"evidence/F2-ui/result.json 缺少有效的 task.acpx_session_id：{raw_sid!r}"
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

    b2_tools = None
    try:
        b2_tools = load_b2_tools()
    except Exception as exc:  # noqa: BLE001
        problems.append(f"無法載入 b2_tools：{exc}")

    if b2_tools is not None and task_ready and reply_ready:
        _validate_f2_session(ev_dir, session_id, task_txt, reply_txt, b2_tools, problems, task_sha256=expected_task_sha)
    elif not (ev_dir / "F2-session").is_dir():
        problems.append("缺少目錄：evidence/F2-session/")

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
    if m1_ready and b2_tools is not None:
        _verify_tree_sha(
            f3_dir / "m1-trajectory.container.sha",
            m1_dir,
            "evidence/F3/m1-trajectory.container.sha",
            b2_tools,
            problems,
        )

    m3_dir = f3_dir / "m3-claude-jsonl"
    m3_ready = False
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
            else:
                m3_ready = True
        except OSError as exc:
            problems.append(f"無法讀取 evidence/F3/m3-claude-jsonl/：{exc}")
    if m3_ready and b2_tools is not None:
        _verify_tree_sha(
            f3_dir / "m3-claude-jsonl.container.sha",
            m3_dir,
            "evidence/F3/m3-claude-jsonl.container.sha",
            b2_tools,
            problems,
        )
        if task_ready:
            try:
                m3_res = b2_tools.check_claude_jsonl(m3_dir, "-", match_task=raw_task)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"獨立重跑 check_claude_jsonl 發生例外：{exc}")
            else:
                if not isinstance(m3_res, dict) or m3_res.get("ok") is not True:
                    m3_probs = m3_res.get("problems") if isinstance(m3_res, dict) else m3_res
                    problems.append(f"evidence/F3/m3-claude-jsonl 任務與工作階段核對未通過：{m3_probs}")
                elif session_id:
                    hits = m3_res.get("hits") or []
                    matched_hits = [h for h in hits if pathlib.Path(h).name == f"{session_id}.jsonl"]
                    if not matched_hits:
                        problems.append(
                            f"evidence/F3/m3-claude-jsonl 命中的工作階段檔 {hits!r} 未對應 sessionId {session_id!r}"
                        )
                    elif len(matched_hits) > 1:
                        problems.append(
                            f"evidence/F3/m3-claude-jsonl 命中多份同名工作階段檔：{matched_hits!r}"
                        )
                    elif reply_ready:
                        rel_hit = matched_hits[0]
                        _run_check_turn(
                            m3_dir / rel_hit,
                            session_id,
                            task_txt,
                            reply_txt,
                            b2_tools,
                            f"evidence/F3/m3-claude-jsonl/{rel_hit}",
                            problems,
                            task_sha256=expected_task_sha,
                        )

    for fn in ("process-tree.txt", "gateway.log"):
        _check_nonempty_file(f3_dir / fn, f"evidence/F3/{fn}", problems)
    details["ollama_log"] = _validate_ollama_log(f3_dir / "ollama.log", problems)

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
    if b2_tools is not None and m1_ready and reply_ready and task_ready and ui_res is not None and session_key:
        try:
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
                    expected_task_sha,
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

    return len(problems) == before, details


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
    q4_doc_path: pathlib.Path | None = None,
) -> dict:
    """執行全部 F 階段驗收項目並回傳結構化結果字典。"""
    problems: list[str] = []
    q4_version = detect_q4_version(run_dir)
    resolved_q4_doc = q4_doc_path if q4_doc_path is not None else Q4_VERSION_SPECS[q4_version]["doc"]
    run_ok, summary = validate_run_and_summary(run_dir, problems, q4_version=q4_version)
    steps_ok = validate_steps(run_dir, problems)
    format_ok = validate_format_c1_c7(run_dir, resolved_q4_doc, problems)
    evidence_ok, details = validate_evidence_and_reply(run_dir, problems, q4_version=q4_version)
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
        "q4_version": q4_version,
        "q4_doc": str(resolved_q4_doc),
        "checks": checks,
        "details": details,
        "problems": problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_f_run.py",
        description="驗證真實 B2 F 階段執行目錄、C1–C7 格式與批次帳冊完整性",
    )
    parser.add_argument("--run", required=True, help="F 執行結果目錄路徑（F-YYYYMMDD-HHMMSS）")
    parser.add_argument("--batch", default=None, help="選填：批次帳冊目錄路徑（含 ledger.jsonl；省略時自 summary.json 推導）")
    parser.add_argument("--q4-doc", default=None, help="選填：Q4 任務草稿文件路徑（省略時依受檢執行結果自動判斷 v3/v4）")
    parser.add_argument("--out", default=None, help="選填：將結果 JSON 寫入指定路徑")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run.strip():
        parser.error("--run 不可為空白")
    if args.batch is not None and not args.batch.strip():
        parser.error("--batch 不可為空白")
    if args.q4_doc is not None and not args.q4_doc.strip():
        parser.error("--q4-doc 不可為空白")
    if args.out is not None and not args.out.strip():
        parser.error("--out 不可為空白")

    run_dir = pathlib.Path(args.run).resolve()
    batch_dir = pathlib.Path(args.batch).resolve() if args.batch is not None else None
    q4_doc_path = pathlib.Path(args.q4_doc).resolve() if args.q4_doc is not None else None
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
