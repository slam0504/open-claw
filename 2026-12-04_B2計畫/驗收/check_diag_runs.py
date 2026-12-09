#!/usr/bin/env python3
"""check_diag_runs.py — B2 診斷執行結果與清理／外洩驗證腳本。

純 Python 標準庫實作（相容 Python 3.15），不修改診斷目錄、不觸碰網路連接埠。
輸出結構化 JSON 至 stdout；全部通過回傳 exit 0，任一違反回傳 exit 1。

用法：
  check_diag_runs.py --runs-glob <glob> [--max-runs 6] [--min-runs 1] [--root <dir>]
"""
import argparse
import glob
import json
import os
import pathlib
import re
import sys

DEFAULT_PLAN_DIR = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_ROOT = DEFAULT_PLAN_DIR.parent

VALID_SCENARIOS = ("S1", "S2", "S3")
MAX_RUNS_PER_SCENARIO = 2
FORBIDDEN_EXIT_CODES = {
    63: "token 外洩",
    65: "核准不符",
    67: "能力檢查失敗",
    70: "清理失敗",
}
CLEANUP_FAILED_ZERO_RE = re.compile(r"(?:^|\s)cleanup_failed=0(?:\s|$)")


def is_strict_int(value) -> bool:
    """回傳 value 是否為整數（排除布林值）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def emit(payload: dict) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("ok") else 1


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


def resolve_run_paths(runs_glob: str, root: pathlib.Path) -> list[pathlib.Path]:
    """依 --runs-glob 與 --root 解析並排序所有符合的診斷路徑。"""
    expanded = os.path.expanduser(runs_glob)
    pattern = expanded if os.path.isabs(expanded) else os.path.join(str(root), expanded)
    matched = glob.glob(pattern, recursive=True)
    return sorted({pathlib.Path(p) for p in matched}, key=lambda p: str(p))


def validate_run_summary(run_dir: pathlib.Path, problems: list[str]) -> dict | None:
    """檢查 run-summary.json 的存在性、格式、情境與必要旗標／退出碼。"""
    summary = load_json_dict(run_dir / "run-summary.json", "run-summary.json", problems)
    if summary is None:
        return None

    run_id = summary.get("run")
    if not isinstance(run_id, str) or not run_id.strip():
        problems.append("run-summary.json 缺少有效的 run 字串")

    scenario = summary.get("scenario")
    if scenario not in VALID_SCENARIOS:
        problems.append(f"run-summary.json 的 scenario 不合法：{scenario!r}（必須為 {VALID_SCENARIOS}）")

    for flag in ("cleanup_failed", "token_scan_failed"):
        val = summary.get(flag)
        if not is_strict_int(val):
            problems.append(f"run-summary.json 的 {flag} 必須為整數：{val!r}")
        elif val != 0:
            problems.append(f"run-summary.json 的 {flag}={val}（必須為 0）")

    for code_key in ("orig", "final"):
        code = summary.get(code_key)
        if not is_strict_int(code):
            problems.append(f"run-summary.json 的 {code_key} 必須為整數：{code!r}")
        elif code in FORBIDDEN_EXIT_CODES:
            problems.append(f"run-summary.json 的 {code_key}={code}（{FORBIDDEN_EXIT_CODES[code]}）")

    probe_rc = summary.get("probe_rc")
    if probe_rc is not None:
        if not is_strict_int(probe_rc):
            problems.append(f"run-summary.json 的 probe_rc 必須為整數：{probe_rc!r}")
        elif probe_rc == 63:
            problems.append("run-summary.json 的 probe_rc=63（token 外洩）")

    return summary


def validate_cleanup_report(run_dir: pathlib.Path, problems: list[str]) -> None:
    """檢查 cleanup-report.jsonl 每行 JSON 合法性、non-blocking 規則與 exit 結尾。"""
    report_path = run_dir / "cleanup-report.jsonl"
    try:
        text = report_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append("缺少檔案：cleanup-report.jsonl")
        return
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 cleanup-report.jsonl：{exc}")
        return

    lines = text.splitlines()
    if not lines:
        problems.append("cleanup-report.jsonl 為空")
        return

    rows: list[dict] = []
    for idx, line in enumerate(lines, start=1):
        if not line.strip():
            problems.append(f"cleanup-report.jsonl 第 {idx} 行為空白行")
            return
        try:
            row = json.loads(line)
        except ValueError as exc:
            problems.append(f"cleanup-report.jsonl 第 {idx} 行不是合法 JSON：{exc}")
            return
        if not isinstance(row, dict):
            problems.append(f"cleanup-report.jsonl 第 {idx} 行不是 JSON 物件")
            return
        step = row.get("step")
        ok = row.get("ok")
        detail = row.get("detail")
        if not isinstance(step, str) or not step:
            problems.append(f"cleanup-report.jsonl 第 {idx} 行缺少有效的 step")
        if not isinstance(ok, bool):
            problems.append(f"cleanup-report.jsonl 第 {idx} 行 ok 必須為布林值：{ok!r}")
        if not isinstance(detail, str):
            problems.append(f"cleanup-report.jsonl 第 {idx} 行 detail 必須為字串：{detail!r}")
        if ok is False and not (isinstance(detail, str) and detail.startswith("non-blocking:")):
            problems.append(
                f"cleanup-report.jsonl 第 {idx} 行（step={step!r}）清理失敗且無 non-blocking: 註記：{detail!r}"
            )
        rows.append(row)

    last = rows[-1]
    if last.get("step") != "exit":
        problems.append(f"cleanup-report.jsonl 最後一行 step 必須為 'exit'，實際為 {last.get('step')!r}")
    if last.get("ok") is not True:
        problems.append(f"cleanup-report.jsonl 最後一行 ok 必須為 true，實際為 {last.get('ok')!r}")
    last_detail = last.get("detail") if isinstance(last.get("detail"), str) else ""
    if not CLEANUP_FAILED_ZERO_RE.search(last_detail):
        problems.append(f"cleanup-report.jsonl 最後一行 detail 未含 cleanup_failed=0：{last_detail!r}")


def validate_judge_json(
    run_dir: pathlib.Path, expected_scenario: str | None, problems: list[str]
) -> str | None:
    """檢查 evidence/judge.json 存在且為合法 JSON 物件。"""
    judge_path = run_dir / "evidence" / "judge.json"
    judge_obj = load_json_dict(judge_path, "evidence/judge.json", problems)
    if judge_obj is None:
        return None
    if expected_scenario in VALID_SCENARIOS and "scenario" in judge_obj:
        if judge_obj.get("scenario") != expected_scenario:
            problems.append(
                f"evidence/judge.json 的 scenario={judge_obj.get('scenario')!r} 與 run-summary.json ({expected_scenario!r}) 不符"
            )
    return str(judge_path)


def validate_mask_json(run_dir: pathlib.Path, problems: list[str]) -> None:
    """若 cleanup-check/mask.json 存在，檢查其為合法 JSON 且無未清除的 token 殘留。"""
    mask_path = run_dir / "cleanup-check" / "mask.json"
    if not mask_path.exists():
        return
    mask_obj = load_json_dict(mask_path, "cleanup-check/mask.json", problems)
    if mask_obj is None:
        return

    unmaskable = mask_obj.get("unmaskable")
    if not isinstance(unmaskable, list):
        problems.append(f"cleanup-check/mask.json 的 unmaskable 必須為陣列：{unmaskable!r}")
    elif unmaskable:
        problems.append(f"cleanup-check/mask.json 仍有無法清除的 token 檔案：{unmaskable}")

    if "masked" in mask_obj and not isinstance(mask_obj["masked"], list):
        problems.append(f"cleanup-check/mask.json 的 masked 必須為陣列：{mask_obj['masked']!r}")

    if mask_obj.get("ok") is False:
        problems.append("cleanup-check/mask.json 的 ok=false")
    if mask_obj.get("leak_found") is True:
        problems.append("cleanup-check/mask.json 的 leak_found=true")
    for list_key in ("remaining", "hits"):
        val = mask_obj.get(list_key)
        if isinstance(val, list) and val:
            problems.append(f"cleanup-check/mask.json 的 {list_key} 非空：{val}")


def validate_probe_result(run_dir: pathlib.Path, problems: list[str]) -> None:
    """若 evidence/probe/result.json 存在，檢查其 token_checks 無失敗或外洩。"""
    result_path = run_dir / "evidence" / "probe" / "result.json"
    if not result_path.exists():
        return
    res_obj = load_json_dict(result_path, "evidence/probe/result.json", problems)
    if res_obj is None:
        return

    if res_obj.get("exit_code") == 63:
        problems.append("evidence/probe/result.json 的 exit_code=63（token 外洩）")

    if "token_checks" not in res_obj or res_obj["token_checks"] is None:
        return
    tc = res_obj["token_checks"]
    if not isinstance(tc, dict):
        problems.append("evidence/probe/result.json 的 token_checks 必須為 JSON 物件")
        return

    for key, val in tc.items():
        if key in ("ok", "passed", "clean"):
            if val is False:
                problems.append(f"evidence/probe/result.json token_checks.{key}=false")
        elif key == "status":
            if isinstance(val, str) and val.lower() in ("error", "fail", "failed", "leak"):
                problems.append(f"evidence/probe/result.json token_checks.status={val!r}")
        elif key == "dom_files_skipped_token":
            if is_strict_int(val) and val > 0:
                problems.append(f"evidence/probe/result.json token_checks.dom_files_skipped_token={val}（DOM 含 token）")
        elif key.endswith("_error"):
            if val:
                problems.append(f"evidence/probe/result.json token_checks.{key}={val!r}")
        elif isinstance(val, bool) and val is True:
            problems.append(f"evidence/probe/result.json token_checks.{key}=true（token 檢查外洩或失敗）")


def inspect_single_run(run_dir: pathlib.Path) -> dict:
    """檢查單一診斷目錄並回傳彙整欄位與問題清單。"""
    run_problems: list[str] = []
    if not run_dir.is_dir():
        run_problems.append(f"{run_dir} 不是目錄")
        return {
            "run": run_dir.name,
            "dir": str(run_dir),
            "scenario": None,
            "orig": None,
            "final": None,
            "cleanup_failed": None,
            "probe_rc": None,
            "s2": None,
            "r4_failed": None,
            "token_scan_failed": None,
            "judge_path": None,
            "ok": False,
            "problems": run_problems,
        }

    summary = validate_run_summary(run_dir, run_problems)
    scenario = summary.get("scenario") if summary else None
    validate_cleanup_report(run_dir, run_problems)
    judge_path = validate_judge_json(run_dir, scenario if scenario in VALID_SCENARIOS else None, run_problems)
    validate_mask_json(run_dir, run_problems)
    validate_probe_result(run_dir, run_problems)

    run_id = summary.get("run") if summary and isinstance(summary.get("run"), str) else run_dir.name
    return {
        "run": run_id,
        "dir": str(run_dir),
        "scenario": scenario,
        "orig": summary.get("orig") if summary else None,
        "final": summary.get("final") if summary else None,
        "cleanup_failed": summary.get("cleanup_failed") if summary else None,
        "probe_rc": summary.get("probe_rc") if summary else None,
        "s2": summary.get("s2") if summary else None,
        "r4_failed": summary.get("r4_failed") if summary else None,
        "token_scan_failed": summary.get("token_scan_failed") if summary else None,
        "judge_path": judge_path,
        "ok": not run_problems,
        "problems": run_problems,
    }


def check_diag_runs(
    runs_glob: str, min_runs: int, max_runs: int, root: pathlib.Path
) -> dict:
    """執行全部診斷目錄驗證並回傳完整結果字典。"""
    global_problems: list[str] = []
    if min_runs < 0 or max_runs < 0 or min_runs > max_runs:
        global_problems.append(f"不合法的次數範圍：min_runs={min_runs}, max_runs={max_runs}")

    run_paths = resolve_run_paths(runs_glob, root)
    run_count = len(run_paths)
    if run_count < min_runs:
        global_problems.append(f"符合的診斷目錄數量不足：{run_count} < min_runs ({min_runs})")
    if run_count > max_runs:
        global_problems.append(f"符合的診斷目錄數量超過上限：{run_count} > max_runs ({max_runs})")

    seen_dir_names: dict[str, str] = {}
    seen_run_ids: dict[str, str] = {}
    scenario_counts: dict[str, int] = {s: 0 for s in VALID_SCENARIOS}
    runs_out: list[dict] = []

    for run_dir in run_paths:
        if run_dir.name in seen_dir_names:
            global_problems.append(
                f"目錄名稱重複（可能互相覆蓋）：{run_dir.name}（{seen_dir_names[run_dir.name]} 與 {run_dir}）"
            )
        else:
            seen_dir_names[run_dir.name] = str(run_dir)

        entry = inspect_single_run(run_dir)
        runs_out.append(entry)

        if entry["scenario"] in scenario_counts:
            scenario_counts[entry["scenario"]] += 1

        if entry["run"]:
            if entry["run"] in seen_run_ids and seen_run_ids[entry["run"]] != str(run_dir):
                global_problems.append(
                    f"run 名稱重複：{entry['run']}（{seen_run_ids[entry['run']]} 與 {run_dir}）"
                )
            else:
                seen_run_ids[entry["run"]] = str(run_dir)

    for scen, cnt in scenario_counts.items():
        if cnt > MAX_RUNS_PER_SCENARIO:
            global_problems.append(f"情境 {scen} 執行次數超過上限：{cnt} > {MAX_RUNS_PER_SCENARIO}")

    all_problems = list(global_problems)
    for entry in runs_out:
        for p in entry["problems"]:
            all_problems.append(f"[{entry['run']}] {p}")

    return {
        "ok": not all_problems,
        "runs_glob": runs_glob,
        "root": str(root),
        "min_runs": min_runs,
        "max_runs": max_runs,
        "run_count": run_count,
        "scenario_counts": scenario_counts,
        "runs": runs_out,
        "problems": all_problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_diag_runs.py",
        description="檢查 B2 診斷執行結果目錄、清理報告與 token 外洩狀態",
    )
    parser.add_argument("--runs-glob", required=True, help="診斷結果目錄 glob（相對於 --root 或絕對路徑）")
    parser.add_argument("--max-runs", type=int, default=6, help="允許最大執行總次數（預設 6）")
    parser.add_argument("--min-runs", type=int, default=1, help="要求最小執行總次數（預設 1）")
    parser.add_argument("--root", default=None, help="專案根目錄（預設為 repo 根目錄）")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = pathlib.Path(args.root).resolve() if args.root else DEFAULT_ROOT
    payload = check_diag_runs(args.runs_glob, args.min_runs, args.max_runs, root)
    return emit(payload)


if __name__ == "__main__":
    sys.exit(main())
