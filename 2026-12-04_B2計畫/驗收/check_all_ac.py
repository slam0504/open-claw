#!/usr/bin/env python3
"""check_all_ac.py — B2 計畫 M9 全案驗收矩陣腳本（AC-1～AC-6）。

純 Python 標準庫實作（相容 Python 3.15），不修改任何受檢證據、程式或環境。
實際委派並獨立執行 check_diag_runs.py、check_r_run.py、check_f_run.py 與
check_clean_env.py（除非明確傳入 --skip-live-clean 供沙盒單元測試注入 JSON），
並逐項核對 AC-1～AC-6。

輸出結構化 JSON 至 stdout（並可透過 --out 寫檔）；
overall_ok 為真回傳 exit 0，任一必要驗收失敗回傳 exit 1，參數錯誤回傳 exit 2。
"""
import argparse
import json
import os
import pathlib
import re
import subprocess
import sys

ACCEPT_DIR = pathlib.Path(__file__).resolve().parent
PLAN_DIR = ACCEPT_DIR.parent
ROOT_DIR = PLAN_DIR.parent

DEFAULT_DIAG_GLOB = str(ROOT_DIR / ".scratch" / "b2-diag" / "runs" / "D-S*-20261209-0[89]*")
DEFAULT_DIAG_CONCLUSION = str(ROOT_DIR / ".scratch" / "b2-final" / "diag-conclusion.md")
DEFAULT_OFFLINE_SUMMARY = str(ROOT_DIR / ".scratch" / "b2-final" / "m9-runs" / "offline-all-summary.json")
DEFAULT_R_RUN = str(ROOT_DIR / ".scratch" / "b2" / "runs" / "R-20261209-152615")
DEFAULT_R_BATCH = str(ROOT_DIR / ".scratch" / "b2" / "batches" / "b2r-batch-20261209-04")
DEFAULT_F_RUN = str(ROOT_DIR / ".scratch" / "b2" / "runs" / "F-20261209-172844")
DEFAULT_F_BATCH = str(ROOT_DIR / ".scratch" / "b2" / "batches" / "b2f-batch-20261209-02")
DEFAULT_F_REPORT = str(PLAN_DIR / "B2_F驗收報告.md")
DEFAULT_BASELINE = str(ROOT_DIR / ".scratch" / "b2-final" / "protected-baseline.json")
DEFAULT_AUDIT_DIR = "/Users/eason/.gemini/antigravity-cli/brain/566047b4-b56a-4e63-9cfc-e00ba027b249/scratch/teamwork-b2"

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

FINAL_AUDIT_FILENAME = "audit-final.md"
REQUIRED_AUDIT_VERDICT = "審計結論：通過"
REQUIRED_F_REPORT_TOPICS = ("串接", "格式", "證據保存", "清理")
FENCED_BLOCK_RE = re.compile(r"^```[^\n]*\n(.*?)\n```[ \t]*$", re.MULTILINE | re.DOTALL)
HEADING_LINE_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*$")


def is_strict_int(value) -> bool:
    """回傳 value 是否為整數（排除布林值）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def load_json_dict(path: pathlib.Path, label: str, problems: list[str]) -> dict | None:
    """讀取 JSON 檔並驗證最外層為物件；失敗時將原因加入 problems。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"缺少檔案：{label}（{path}）")
        return None
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 {label}（{path}）：{exc}")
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


def run_json_script(
    script_path: pathlib.Path, args: list[str], label: str, problems: list[str], timeout: int = 120
) -> tuple[int | None, dict | None]:
    """以獨立子行程執行驗收 Python 腳本並解析 stdout JSON。"""
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    cmd = [sys.executable, "-I", "-B", str(script_path), *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        problems.append(f"執行 {label} 失敗：{exc}")
        return None, None

    out_text = proc.stdout.strip()
    if not out_text:
        err_hint = proc.stderr.strip()[:240]
        problems.append(f"{label} 未輸出 JSON（rc={proc.returncode}）：{err_hint}")
        return proc.returncode, None

    try:
        payload = json.loads(out_text)
    except ValueError as exc:
        problems.append(f"{label} 輸出不是合法 JSON（rc={proc.returncode}）：{exc}")
        return proc.returncode, None

    if not isinstance(payload, dict):
        problems.append(f"{label} 輸出最外層必須是 JSON 物件（rc={proc.returncode}）")
        return proc.returncode, None

    return proc.returncode, payload


def verify_ac1(diag_glob: str, diag_conclusion_path: pathlib.Path) -> dict:
    """AC-1：診斷計畫 v3（6 次正式執行、PROCEED 結論與 S2 彙總成立）。"""
    problems: list[str] = []
    details: dict = {
        "diag_glob": diag_glob,
        "diag_conclusion": str(diag_conclusion_path),
        "check_diag_runs_rc": None,
        "run_count": None,
        "scenario_counts": None,
        "verdict_proceed": False,
        "summarize_s2_path": None,
        "q_ab_result": None,
    }

    rc, diag_payload = run_json_script(
        ACCEPT_DIR / "check_diag_runs.py",
        ["--runs-glob", diag_glob, "--min-runs", "6", "--max-runs", "6", "--root", str(ROOT_DIR)],
        "check_diag_runs.py",
        problems,
    )
    details["check_diag_runs_rc"] = rc
    if diag_payload is not None:
        details["run_count"] = diag_payload.get("run_count")
        details["scenario_counts"] = diag_payload.get("scenario_counts")
        if rc != 0:
            problems.append(f"check_diag_runs.py 退出碼為 {rc}（預期 0）")
        if diag_payload.get("ok") is not True:
            diag_probs = diag_payload.get("problems")
            problems.append(f"check_diag_runs.py ok 非 true：{diag_probs}")
    elif rc is not None and rc != 0:
        problems.append(f"check_diag_runs.py 失敗（rc={rc}）")

    try:
        conc_text = diag_conclusion_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"缺少診斷結論檔：{diag_conclusion_path}")
        conc_text = None
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取診斷結論檔 {diag_conclusion_path}：{exc}")
        conc_text = None

    if conc_text is not None:
        has_proceed = bool(re.search(r"VERDICT:\s*PROCEED\b", conc_text))
        details["verdict_proceed"] = has_proceed
        if not has_proceed:
            problems.append(f"{diag_conclusion_path} 缺少 'VERDICT: PROCEED'")

    s2_path = diag_conclusion_path.parent / "m2-runs" / "summarize-S2.json"
    details["summarize_s2_path"] = str(s2_path)
    s2_obj = load_json_dict(s2_path, "summarize-S2.json", problems)
    if s2_obj is not None:
        if "scenario" in s2_obj and s2_obj.get("scenario") != "S2":
            problems.append(f"summarize-S2.json 的 scenario 應為 'S2'，實際為 {s2_obj.get('scenario')!r}")
        q_ab = s2_obj.get("q_ab")
        if not isinstance(q_ab, dict):
            problems.append("summarize-S2.json 缺少有效的 q_ab 物件")
        else:
            q_res = q_ab.get("result")
            details["q_ab_result"] = q_res
            if q_res != "成立":
                problems.append(f"summarize-S2.json q_ab.result 必須為 '成立'，實際為 {q_res!r}")

    return {"ok": not problems, "problems": problems, "details": details}


def _match_offline_suite_profile(actual_set: set[str]) -> tuple[str | None, tuple[str, ...]]:
    """依套件名集合比對 17-full 或 14-legacy 離線測試設定檔。"""
    if actual_set == set(REQUIRED_OFFLINE_SUITES_17):
        return "17-full", REQUIRED_OFFLINE_SUITES_17
    if actual_set == set(REQUIRED_OFFLINE_SUITES_14):
        return "14-legacy", REQUIRED_OFFLINE_SUITES_14
    new_only = set(REQUIRED_OFFLINE_SUITES_17) - set(REQUIRED_OFFLINE_SUITES_14)
    if (actual_set & new_only) or len(actual_set) > len(REQUIRED_OFFLINE_SUITES_14):
        return None, REQUIRED_OFFLINE_SUITES_17
    return None, REQUIRED_OFFLINE_SUITES_14


def _validate_summary_steps(
    steps_list,
    expected_suites: tuple[str, ...],
    suite_results: dict | None,
    problems: list[str],
) -> None:
    """驗證 offline-all-summary.json 的 steps 陣列與 suite_results 一致。"""
    if not isinstance(steps_list, list):
        problems.append("offline-all-summary.json steps 必須為陣列")
        return

    expected_count = len(expected_suites)
    seen_names: set[str] = set()
    for idx, item in enumerate(steps_list, start=1):
        if not isinstance(item, dict):
            problems.append(f"offline-all-summary.json steps[{idx}] 必須為 JSON 物件")
            continue
        sname = item.get("name")
        sok = item.get("ok")
        src = item.get("rc")
        if not isinstance(sname, str) or not sname:
            problems.append(f"offline-all-summary.json steps[{idx}] 缺少有效 name")
            continue
        if sname in seen_names:
            problems.append(f"offline-all-summary.json steps 重複出現：{sname!r}")
            continue
        seen_names.add(sname)
        if sok is not True:
            problems.append(f"offline-all-summary.json steps[{sname!r}].ok 必須為 true，實際為 {sok!r}")
        if not is_strict_int(src) or src != 0:
            problems.append(f"offline-all-summary.json steps[{sname!r}].rc 必須為 0，實際為 {src!r}")
        if suite_results is not None and sname in suite_results and isinstance(suite_results[sname], dict):
            sr = suite_results[sname]
            if sok != sr.get("ok") or src != sr.get("rc"):
                problems.append(
                    f"offline-all-summary.json steps[{sname!r}] (ok={sok!r}, rc={src!r}) "
                    f"與 suite_results (ok={sr.get('ok')!r}, rc={sr.get('rc')!r}) 不一致"
                )

    if len(steps_list) != expected_count:
        problems.append(
            f"offline-all-summary.json steps 必須為 {expected_count} 筆，實際為 {len(steps_list)} 筆"
        )
    missing = sorted(set(expected_suites) - seen_names)
    extra = sorted(seen_names - set(expected_suites))
    if missing:
        problems.append(f"offline-all-summary.json steps 缺少套件：{missing}")
    if extra:
        problems.append(f"offline-all-summary.json steps 含未定義套件：{extra}")


def _validate_step_results_jsonl(
    step_results_path: pathlib.Path,
    expected_suites: tuple[str, ...],
    suite_results: dict | None,
    problems: list[str],
) -> int | None:
    """讀取並驗證 run-meta/step-results.jsonl 與預期套件及 suite_results 一致。"""
    try:
        raw_text = step_results_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 run-meta/step-results.jsonl：{exc}")
        return None

    rows: list[dict] = []
    parse_ok = True
    for idx, line in enumerate(raw_text.splitlines(), start=1):
        if not line.strip():
            problems.append(f"step-results.jsonl 第 {idx} 行為空白行")
            parse_ok = False
            continue
        try:
            row = json.loads(line)
        except ValueError as exc:
            problems.append(f"step-results.jsonl 第 {idx} 行不是合法 JSON：{exc}")
            parse_ok = False
            continue
        if not isinstance(row, dict):
            problems.append(f"step-results.jsonl 第 {idx} 行不是 JSON 物件")
            parse_ok = False
            continue
        rows.append(row)

    if not parse_ok:
        return len(rows)

    expected_count = len(expected_suites)
    if len(rows) != expected_count:
        problems.append(f"step-results.jsonl 必須剛好為 {expected_count} 筆，實際為 {len(rows)} 筆")

    seen_names: set[str] = set()
    for idx, row in enumerate(rows, start=1):
        name = row.get("name")
        row_ok = row.get("ok")
        row_rc = row.get("rc")
        if not isinstance(name, str) or not name:
            problems.append(f"step-results.jsonl 第 {idx} 行缺少有效 name")
            continue
        if name in seen_names:
            problems.append(f"step-results.jsonl 重複出現步驟：{name!r}")
            continue
        seen_names.add(name)
        if row_ok is not True:
            problems.append(f"step-results.jsonl {name!r} ok 必須為 true，實際為 {row_ok!r}")
        if not is_strict_int(row_rc) or row_rc != 0:
            problems.append(f"step-results.jsonl {name!r} rc 必須為 0，實際為 {row_rc!r}")
        if suite_results is not None and name in suite_results and isinstance(suite_results[name], dict):
            sr = suite_results[name]
            if row_ok != sr.get("ok") or row_rc != sr.get("rc"):
                problems.append(
                    f"step-results.jsonl {name!r} (ok={row_ok!r}, rc={row_rc!r}) "
                    f"與 suite_results (ok={sr.get('ok')!r}, rc={sr.get('rc')!r}) 不一致"
                )

    missing_sr = sorted(set(expected_suites) - seen_names)
    extra_sr = sorted(seen_names - set(expected_suites))
    if missing_sr:
        problems.append(f"step-results.jsonl 缺少套件：{missing_sr}")
    if extra_sr:
        problems.append(f"step-results.jsonl 含未定義套件：{extra_sr}")
    return len(rows)


def verify_ac2(offline_summary_path: pathlib.Path, *, strict_final: bool = False) -> dict:
    """AC-2：離線自動化全回歸（相容 14 套歷史與 17 套新版，並核對 step-results.jsonl）。"""
    problems: list[str] = []
    details: dict = {
        "offline_summary": str(offline_summary_path),
        "strict_final": strict_final,
        "suite_profile": None,
        "all_ok": None,
        "total": None,
        "passed": None,
        "failed": None,
        "failed_steps": None,
        "missing_suites": [],
        "extra_suites": [],
        "steps_checked": False,
        "step_results_path": str(offline_summary_path.parent / "run-meta" / "step-results.jsonl"),
        "step_results_checked": False,
        "step_results_count": None,
    }

    summary = load_json_dict(offline_summary_path, "offline-all-summary.json", problems)
    if summary is None:
        return {"ok": False, "problems": problems, "details": details}

    all_ok = summary.get("all_ok")
    total = summary.get("total")
    passed = summary.get("passed")
    failed = summary.get("failed")
    failed_steps = summary.get("failed_steps")

    details["all_ok"] = all_ok
    details["total"] = total
    details["passed"] = passed
    details["failed"] = failed
    details["failed_steps"] = failed_steps

    suite_results = summary.get("suite_results")
    expected_suites: tuple[str, ...] = REQUIRED_OFFLINE_SUITES_14
    matched_profile: str | None = None
    if not isinstance(suite_results, dict):
        problems.append("offline-all-summary.json 缺少有效的 suite_results 物件")
        suite_results = None
    else:
        actual_set = set(suite_results.keys())
        matched_profile, expected_suites = _match_offline_suite_profile(actual_set)
        details["suite_profile"] = matched_profile
        missing = sorted(set(expected_suites) - actual_set)
        extra = sorted(actual_set - set(expected_suites))
        details["missing_suites"] = missing
        details["extra_suites"] = extra
        if matched_profile is None:
            problems.append(
                f"suite_results 套件集合（{len(actual_set)} 套）不符合 14-legacy 或 17-full 規範："
                f"missing={missing}、extra={extra}"
            )
        for name in expected_suites:
            if name not in suite_results:
                continue
            entry = suite_results[name]
            if not isinstance(entry, dict):
                problems.append(f"suite_results[{name!r}] 必須是 JSON 物件")
                continue
            if entry.get("ok") is not True:
                problems.append(f"suite_results[{name!r}].ok 必須為 true，實際為 {entry.get('ok')!r}")
            rc = entry.get("rc")
            if not is_strict_int(rc) or rc != 0:
                problems.append(f"suite_results[{name!r}].rc 必須為 0，實際為 {rc!r}")

    expected_count = len(expected_suites)
    if all_ok is not True:
        problems.append(f"offline-all-summary.json all_ok 必須為 true，實際為 {all_ok!r}")
    if not is_strict_int(total) or total != expected_count:
        problems.append(f"offline-all-summary.json total 必須為 {expected_count}，實際為 {total!r}")
    if not is_strict_int(passed) or passed != expected_count:
        problems.append(f"offline-all-summary.json passed 必須為 {expected_count}，實際為 {passed!r}")
    if not is_strict_int(failed) or failed != 0:
        problems.append(f"offline-all-summary.json failed 必須為 0，實際為 {failed!r}")
    if not isinstance(failed_steps, list) or failed_steps:
        problems.append(f"offline-all-summary.json failed_steps 必須為空陣列，實際為 {failed_steps!r}")

    if "steps" in summary:
        details["steps_checked"] = True
        _validate_summary_steps(summary.get("steps"), expected_suites, suite_results, problems)
    elif strict_final:
        problems.append("已啟用 --strict-final，offline-all-summary.json 缺少 steps 陣列")

    step_results_path = pathlib.Path(details["step_results_path"])
    if not step_results_path.exists():
        if strict_final:
            problems.append(f"已啟用 --strict-final，但缺少 run-meta/step-results.jsonl（{step_results_path}）")
    else:
        details["step_results_checked"] = True
        details["step_results_count"] = _validate_step_results_jsonl(
            step_results_path, expected_suites, suite_results, problems
        )

    return {"ok": not problems, "problems": problems, "details": details}


def verify_ac3(r_run_dir: pathlib.Path, r_batch_dir: pathlib.Path) -> dict:
    """AC-3：真實 B2 R 演練（閘門 G2），實際執行 check_r_run.py。"""
    problems: list[str] = []
    details: dict = {
        "r_run": str(r_run_dir),
        "r_batch": str(r_batch_dir),
        "rc": None,
        "checks": None,
    }

    rc, payload = run_json_script(
        ACCEPT_DIR / "check_r_run.py",
        ["--run", str(r_run_dir), "--batch", str(r_batch_dir)],
        "check_r_run.py",
        problems,
    )
    details["rc"] = rc
    if payload is not None:
        details["checks"] = payload.get("checks")
        if rc != 0:
            problems.append(f"check_r_run.py 退出碼為 {rc}（預期 0）")
        if payload.get("ok") is not True:
            problems.append(f"check_r_run.py ok 非 true：{payload.get('ok')!r}")
        sub_probs = payload.get("problems")
        if not isinstance(sub_probs, list) or sub_probs:
            problems.append(f"check_r_run.py problems 非空：{sub_probs!r}")
    elif rc is not None and rc != 0:
        problems.append(f"check_r_run.py 失敗（rc={rc}）")

    return {"ok": not problems, "problems": problems, "details": details}


def _match_reply_in_fenced_blocks(report_text: str, reply_text: str) -> bool:
    """檢查報告中程式碼區塊是否包含與 reply.txt 原文完全一致的內容。"""
    blocks = FENCED_BLOCK_RE.findall(report_text)
    for block in blocks:
        if block == reply_text:
            return True
        if reply_text.endswith("\n") and block == reply_text[:-1]:
            return True
    return False


def verify_ac4(f_run_dir: pathlib.Path, f_batch_dir: pathlib.Path, f_report_path: pathlib.Path) -> dict:
    """AC-4：B2 F 正式任務與驗收報告（check_f_run.py 實測 + 報告內容與回覆原文核對）。"""
    problems: list[str] = []
    details: dict = {
        "f_run": str(f_run_dir),
        "f_batch": str(f_batch_dir),
        "f_report": str(f_report_path),
        "rc": None,
        "checks": None,
        "automated_conclusions": {topic: False for topic in REQUIRED_F_REPORT_TOPICS},
        "human_acceptance_section": False,
        "reply_exact_match": False,
    }

    rc, payload = run_json_script(
        ACCEPT_DIR / "check_f_run.py",
        ["--run", str(f_run_dir), "--batch", str(f_batch_dir)],
        "check_f_run.py",
        problems,
    )
    details["rc"] = rc
    if payload is not None:
        details["checks"] = payload.get("checks")
        if rc != 0:
            problems.append(f"check_f_run.py 退出碼為 {rc}（預期 0）")
        if payload.get("ok") is not True:
            problems.append(f"check_f_run.py ok 非 true：{payload.get('ok')!r}")
        sub_probs = payload.get("problems")
        if not isinstance(sub_probs, list) or sub_probs:
            problems.append(f"check_f_run.py problems 非空：{sub_probs!r}")
    elif rc is not None and rc != 0:
        problems.append(f"check_f_run.py 失敗（rc={rc}）")

    report_text: str | None = None
    try:
        report_text = f_report_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"缺少 F 驗收報告：{f_report_path}")
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取 F 驗收報告 {f_report_path}：{exc}")

    if report_text is not None:
        if not report_text.strip():
            problems.append(f"F 驗收報告為空白檔案：{f_report_path}")
        else:
            headings: list[str] = []
            for line in report_text.splitlines():
                m = HEADING_LINE_RE.match(line)
                if m:
                    headings.append(m.group(1))

            for topic in REQUIRED_F_REPORT_TOPICS:
                matched = any(
                    topic in h and "通過" in h and "不通過" not in h
                    for h in headings
                )
                details["automated_conclusions"][topic] = matched
                if not matched:
                    problems.append(f"F 驗收報告缺少「{topic}：通過」自動化結論標題")

            has_human_sec = any("待使用者人工驗收" in h for h in headings)
            details["human_acceptance_section"] = has_human_sec
            if not has_human_sec:
                problems.append("F 驗收報告缺少「待使用者人工驗收」區段標題")

            reply_path = f_run_dir / "evidence" / "F2-ui" / "reply.txt"
            try:
                reply_text = reply_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                problems.append(f"缺少回覆原文檔案：{reply_path}")
                reply_text = None
            except (OSError, UnicodeDecodeError) as exc:
                problems.append(f"無法讀取回覆原文檔案 {reply_path}：{exc}")
                reply_text = None

            if reply_text is not None:
                if not reply_text.strip():
                    problems.append(f"回覆原文檔案為空白：{reply_path}")
                else:
                    matched_reply = _match_reply_in_fenced_blocks(report_text, reply_text)
                    details["reply_exact_match"] = matched_reply
                    if not matched_reply:
                        problems.append(
                            f"F 驗收報告中引用的回覆原文與 {reply_path} 原文不一致"
                        )

    return {"ok": not problems, "problems": problems, "details": details}


def _validate_clean_payload(obj: dict, label: str, problems: list[str]) -> None:
    if obj.get("command") not in (None, "clean"):
        problems.append(f"{label} command 應為 'clean'，實際為 {obj.get('command')!r}")
    if obj.get("ok") is not True:
        problems.append(f"{label} ok 必須為 true，實際為 {obj.get('ok')!r}")
    if "diffs" in obj and obj.get("diffs") != []:
        problems.append(f"{label} diffs 必須為空陣列，實際為 {obj.get('diffs')!r}")
    if "problems" in obj and obj.get("problems") != []:
        problems.append(f"{label} problems 非空：{obj.get('problems')!r}")
    checks = obj.get("checks")
    if isinstance(checks, dict):
        failed_checks = [k for k, v in checks.items() if v is not True]
        if failed_checks:
            problems.append(f"{label} checks 未全通過：{failed_checks}")


def _validate_protected_payload(obj: dict, label: str, problems: list[str]) -> None:
    if obj.get("command") not in (None, "protected"):
        problems.append(f"{label} command 應為 'protected'，實際為 {obj.get('command')!r}")
    if obj.get("ok") is not True:
        problems.append(f"{label} ok 必須為 true，實際為 {obj.get('ok')!r}")
    diffs = obj.get("diffs")
    if not isinstance(diffs, list) or diffs:
        problems.append(f"{label} diffs 必須為空陣列，實際為 {diffs!r}")
    if "problems" in obj and obj.get("problems") != []:
        problems.append(f"{label} problems 非空：{obj.get('problems')!r}")
    checks = obj.get("checks")
    if isinstance(checks, dict):
        failed_checks = [k for k, v in checks.items() if v is not True]
        if failed_checks:
            problems.append(f"{label} checks 未全通過：{failed_checks}")


def verify_ac5(
    baseline_path: pathlib.Path,
    skip_live_clean: bool,
    clean_json_path: pathlib.Path | None,
    protected_json_path: pathlib.Path | None,
) -> dict:
    """AC-5：受保護資源完整性與環境清潔（預設執行即時 check_clean_env.py clean & protected）。"""
    problems: list[str] = []
    details: dict = {
        "mode": "offline-replay" if skip_live_clean else "live",
        "baseline": str(baseline_path),
        "clean": {"rc": None, "ok": None, "checks": None},
        "protected": {"rc": None, "ok": None, "checks": None, "diffs": None},
    }

    if skip_live_clean:
        if clean_json_path is None or protected_json_path is None:
            problems.append("啟用 --skip-live-clean 時必須同時提供 --clean-json 與 --protected-json")
            return {"ok": False, "problems": problems, "details": details}
        clean_obj = load_json_dict(clean_json_path, "clean-json", problems)
        if clean_obj is not None:
            details["clean"]["ok"] = clean_obj.get("ok")
            details["clean"]["checks"] = clean_obj.get("checks")
            _validate_clean_payload(clean_obj, "clean-json", problems)

        prot_obj = load_json_dict(protected_json_path, "protected-json", problems)
        if prot_obj is not None:
            details["protected"]["ok"] = prot_obj.get("ok")
            details["protected"]["checks"] = prot_obj.get("checks")
            details["protected"]["diffs"] = prot_obj.get("diffs")
            _validate_protected_payload(prot_obj, "protected-json", problems)
        return {"ok": not problems, "problems": problems, "details": details}

    clean_rc, clean_obj = run_json_script(
        ACCEPT_DIR / "check_clean_env.py",
        ["clean", "--root", str(ROOT_DIR)],
        "check_clean_env.py clean",
        problems,
    )
    details["clean"]["rc"] = clean_rc
    if clean_obj is not None:
        details["clean"]["ok"] = clean_obj.get("ok")
        details["clean"]["checks"] = clean_obj.get("checks")
        if clean_rc != 0:
            problems.append(f"check_clean_env.py clean 退出碼為 {clean_rc}（預期 0）")
        _validate_clean_payload(clean_obj, "check_clean_env.py clean", problems)
    elif clean_rc is not None and clean_rc != 0:
        problems.append(f"check_clean_env.py clean 失敗（rc={clean_rc}）")

    prot_rc, prot_obj = run_json_script(
        ACCEPT_DIR / "check_clean_env.py",
        ["protected", "--baseline", str(baseline_path), "--root", str(ROOT_DIR)],
        "check_clean_env.py protected",
        problems,
    )
    details["protected"]["rc"] = prot_rc
    if prot_obj is not None:
        details["protected"]["ok"] = prot_obj.get("ok")
        details["protected"]["checks"] = prot_obj.get("checks")
        details["protected"]["diffs"] = prot_obj.get("diffs")
        if prot_rc != 0:
            problems.append(f"check_clean_env.py protected 退出碼為 {prot_rc}（預期 0）")
        _validate_protected_payload(prot_obj, "check_clean_env.py protected", problems)
    elif prot_rc is not None and prot_rc != 0:
        problems.append(f"check_clean_env.py protected 失敗（rc={prot_rc}）")

    return {"ok": not problems, "problems": problems, "details": details}


def _check_audit_file(path: pathlib.Path, label: str, problems: list[str]) -> tuple[bool, str | None]:
    """檢查審計報告存在且最後一行非空文字嚴格為「審計結論：通過」。"""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        problems.append(f"缺少審計報告：{label}（{path}）")
        return False, None
    except (OSError, UnicodeDecodeError) as exc:
        problems.append(f"無法讀取審計報告 {label}（{path}）：{exc}")
        return False, None

    non_empty = [line.rstrip("\r") for line in text.splitlines() if line.strip()]
    if not non_empty:
        problems.append(f"審計報告為空白檔案：{label}（{path}）")
        return False, ""

    last_line = non_empty[-1]
    if last_line != REQUIRED_AUDIT_VERDICT:
        problems.append(
            f"審計報告 {label} 最後一行非空文字必須嚴格為 {REQUIRED_AUDIT_VERDICT!r}，實際為 {last_line!r}"
        )
        return False, last_line
    return True, last_line


def verify_ac6(
    audit_dir: pathlib.Path,
    require_final_audit: bool,
    *,
    strict_final: bool = False,
    revision_audits: tuple[str, ...] = DEFAULT_REVISION_AUDITS,
) -> dict:
    """AC-6：獨立審計報告追蹤（M1–M8 必檢；--require-final-audit / --strict-final 強檢結案與修訂審計）。"""
    problems: list[str] = []
    milestones_info: dict[str, dict] = {}
    milestone_pass = True
    require_final = require_final_audit or strict_final
    dir_exists = audit_dir.is_dir()

    if not dir_exists:
        problems.append(f"審計目錄不存在或不是目錄：{audit_dir}")
        milestone_pass = False

    for milestone, filename in MILESTONE_AUDITS:
        path = audit_dir / filename
        if dir_exists:
            ok, last_line = _check_audit_file(path, f"{milestone} ({filename})", problems)
        else:
            ok, last_line = False, None
        milestones_info[milestone] = {
            "file": filename,
            "path": str(path),
            "ok": ok,
            "last_line": last_line,
        }
        if not ok:
            milestone_pass = False

    final_path = audit_dir / FINAL_AUDIT_FILENAME
    final_present = final_path.is_file()
    final_ok = False
    final_last_line: str | None = None

    if final_present:
        final_problems: list[str] = []
        final_ok, final_last_line = _check_audit_file(
            final_path, f"Final Audit ({FINAL_AUDIT_FILENAME})", final_problems
        )
        if require_final:
            problems.extend(final_problems)
    elif require_final:
        flag_hint = "--strict-final" if strict_final and not require_final_audit else "--require-final-audit"
        problems.append(f"已啟用 {flag_hint}，但缺少審計報告：Final Audit ({FINAL_AUDIT_FILENAME})（{final_path}）")

    revision_info: dict[str, dict] = {}
    revision_pass = True
    if strict_final:
        for filename in revision_audits:
            rev_path = audit_dir / filename
            if dir_exists:
                ok, last_line = _check_audit_file(rev_path, f"Revision Audit ({filename})", problems)
            else:
                ok, last_line = False, None
                problems.append(f"缺少審計報告：Revision Audit ({filename})（{rev_path}）")
            revision_info[filename] = {
                "file": filename,
                "path": str(rev_path),
                "ok": ok,
                "last_line": last_line,
            }
            if not ok:
                revision_pass = False

    ac6_ok = (
        milestone_pass
        and (final_ok if require_final else True)
        and (revision_pass if strict_final else True)
    )
    details = {
        "audit_dir": str(audit_dir),
        "require_final_audit": require_final_audit,
        "strict_final": strict_final,
        "milestone_pass": milestone_pass,
        "milestones": milestones_info,
        "final_audit_present": final_present,
        "final_audit_ok": final_ok,
        "final_audit_last_line": final_last_line,
        "revision_audits_required": list(revision_audits) if strict_final else [],
        "revision_audits_pass": revision_pass if strict_final else None,
        "revision_audits": revision_info,
    }
    return {
        "ok": ac6_ok and not problems,
        "milestone_pass": milestone_pass,
        "final_audit_present": final_present,
        "final_audit_ok": final_ok,
        "revision_audits_pass": revision_pass if strict_final else None,
        "problems": problems,
        "details": details,
    }


def check_all_ac(
    *,
    diag_glob: str,
    diag_conclusion: pathlib.Path,
    offline_summary: pathlib.Path,
    r_run: pathlib.Path,
    r_batch: pathlib.Path,
    f_run: pathlib.Path,
    f_batch: pathlib.Path,
    f_report: pathlib.Path,
    baseline: pathlib.Path,
    audit_dir: pathlib.Path,
    require_final_audit: bool,
    skip_live_clean: bool,
    clean_json: pathlib.Path | None,
    protected_json: pathlib.Path | None,
    strict_final: bool = False,
    revision_audits: tuple[str, ...] = DEFAULT_REVISION_AUDITS,
) -> dict:
    """執行 AC-1～AC-6 全案核對並回傳完整驗收矩陣字典。"""
    ac1 = verify_ac1(diag_glob, diag_conclusion)
    ac2 = verify_ac2(offline_summary, strict_final=strict_final)
    ac3 = verify_ac3(r_run, r_batch)
    ac4 = verify_ac4(f_run, f_batch, f_report)
    ac5 = verify_ac5(baseline, skip_live_clean, clean_json, protected_json)
    ac6 = verify_ac6(
        audit_dir,
        require_final_audit,
        strict_final=strict_final,
        revision_audits=revision_audits,
    )

    ac_map = {
        "AC-1": ac1,
        "AC-2": ac2,
        "AC-3": ac3,
        "AC-4": ac4,
        "AC-5": ac5,
        "AC-6": ac6,
    }

    overall_ok = (
        ac1["ok"]
        and ac2["ok"]
        and ac3["ok"]
        and ac4["ok"]
        and ac5["ok"]
        and ac6["ok"]
    )

    all_problems: list[str] = []
    for ac_id in ("AC-1", "AC-2", "AC-3", "AC-4", "AC-5", "AC-6"):
        for prob in ac_map[ac_id]["problems"]:
            all_problems.append(f"[{ac_id}] {prob}")

    return {
        "schema": "b2-ac-matrix-v1",
        "overall_ok": overall_ok,
        "ok": overall_ok,
        "mode": "offline-replay" if skip_live_clean else "live",
        "require_final_audit": require_final_audit,
        "strict_final": strict_final,
        "revision_audits": list(revision_audits) if strict_final else [],
        "skip_live_clean": skip_live_clean,
        "ac": ac_map,
        "problems": all_problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_all_ac.py",
        description="B2 計畫 M9 全案驗收矩陣檢查腳本（AC-1～AC-6）",
    )
    parser.add_argument("--out", default=None, help="選填：將結果 JSON 寫入指定路徑")
    parser.add_argument("--diag-glob", default=DEFAULT_DIAG_GLOB, help="診斷結果目錄 glob")
    parser.add_argument("--diag-conclusion", default=DEFAULT_DIAG_CONCLUSION, help="診斷結論報告路徑")
    parser.add_argument("--offline-summary", default=DEFAULT_OFFLINE_SUMMARY, help="離線全回歸摘要 JSON 路徑")
    parser.add_argument("--r-run", default=DEFAULT_R_RUN, help="R 階段執行目錄路徑")
    parser.add_argument("--r-batch", default=DEFAULT_R_BATCH, help="R 階段批次帳冊目錄路徑")
    parser.add_argument("--f-run", default=DEFAULT_F_RUN, help="F 階段執行目錄路徑")
    parser.add_argument("--f-batch", default=DEFAULT_F_BATCH, help="F 階段批次帳冊目錄路徑")
    parser.add_argument("--f-report", default=DEFAULT_F_REPORT, help="F 階段驗收報告路徑")
    parser.add_argument("--baseline", default=DEFAULT_BASELINE, help="受保護資源基準檔路徑")
    parser.add_argument("--audit-dir", default=DEFAULT_AUDIT_DIR, help="審計報告目錄路徑")
    parser.add_argument(
        "--require-final-audit",
        action="store_true",
        help="同時要求 audit-final.md 存在且最後一行為「審計結論：通過」",
    )
    parser.add_argument(
        "--strict-final",
        action="store_true",
        help="嚴格結案模式：強制核對 run-meta/step-results.jsonl、audit-final.md 與全部適用修訂審計報告",
    )
    parser.add_argument(
        "--revision-audits",
        action="append",
        default=None,
        help="選填：覆寫 --strict-final 模式下必檢之修訂審計報告檔名（支援逗號分隔或重複指定）",
    )
    parser.add_argument(
        "--skip-live-clean",
        action="store_true",
        help="跳過即時 check_clean_env.py clean/protected，改讀 --clean-json 與 --protected-json（僅供單元測試）",
    )
    parser.add_argument("--clean-json", default=None, help="搭配 --skip-live-clean 注入 clean 結果 JSON")
    parser.add_argument("--protected-json", default=None, help="搭配 --skip-live-clean 注入 protected 結果 JSON")
    return parser


def _parse_revision_audits(raw_values: list[str] | None, parser: argparse.ArgumentParser) -> tuple[str, ...]:
    """解析 --revision-audits 參數（支援逗號分隔或重複指定）。"""
    if raw_values is None:
        return DEFAULT_REVISION_AUDITS
    parsed: list[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        if not isinstance(raw, str) or not raw.strip():
            parser.error("--revision-audits 不可為空白")
        parts = [p.strip() for p in raw.split(",")]
        if any(not p for p in parts):
            parser.error("--revision-audits 不可含空白項目")
        for part in parts:
            if part not in seen:
                seen.add(part)
                parsed.append(part)
    if not parsed:
        parser.error("--revision-audits 不可為空清單")
    return tuple(parsed)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    str_flags = (
        ("--diag-glob", args.diag_glob),
        ("--diag-conclusion", args.diag_conclusion),
        ("--offline-summary", args.offline_summary),
        ("--r-run", args.r_run),
        ("--r-batch", args.r_batch),
        ("--f-run", args.f_run),
        ("--f-batch", args.f_batch),
        ("--f-report", args.f_report),
        ("--baseline", args.baseline),
        ("--audit-dir", args.audit_dir),
    )
    for flag_name, val in str_flags:
        if not isinstance(val, str) or not val.strip():
            parser.error(f"{flag_name} 不可為空白")

    for opt_name, val in (
        ("--out", args.out),
        ("--clean-json", args.clean_json),
        ("--protected-json", args.protected_json),
    ):
        if val is not None and not val.strip():
            parser.error(f"{opt_name} 不可為空白")

    revision_audits = _parse_revision_audits(args.revision_audits, parser)

    if args.skip_live_clean:
        if args.clean_json is None or args.protected_json is None:
            parser.error("使用 --skip-live-clean 時必須同時提供 --clean-json 與 --protected-json")
    elif args.clean_json is not None or args.protected_json is not None:
        parser.error("--clean-json 與 --protected-json 僅能搭配 --skip-live-clean 使用")

    payload = check_all_ac(
        diag_glob=args.diag_glob,
        diag_conclusion=pathlib.Path(args.diag_conclusion).resolve(),
        offline_summary=pathlib.Path(args.offline_summary).resolve(),
        r_run=pathlib.Path(args.r_run).resolve(),
        r_batch=pathlib.Path(args.r_batch).resolve(),
        f_run=pathlib.Path(args.f_run).resolve(),
        f_batch=pathlib.Path(args.f_batch).resolve(),
        f_report=pathlib.Path(args.f_report).resolve(),
        baseline=pathlib.Path(args.baseline).resolve(),
        audit_dir=pathlib.Path(args.audit_dir).resolve(),
        require_final_audit=bool(args.require_final_audit),
        skip_live_clean=bool(args.skip_live_clean),
        clean_json=pathlib.Path(args.clean_json).resolve() if args.clean_json is not None else None,
        protected_json=pathlib.Path(args.protected_json).resolve() if args.protected_json is not None else None,
        strict_final=bool(args.strict_final),
        revision_audits=revision_audits,
    )

    rendered = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out is not None:
        out_path = pathlib.Path(args.out)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            payload["problems"].append(f"[OUT] 無法寫入 --out {out_path}：{exc}")
            payload["overall_ok"] = False
            payload["ok"] = False
            rendered = json.dumps(payload, ensure_ascii=False, indent=2)

    print(rendered)
    return 0 if payload["overall_ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
