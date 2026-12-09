#!/usr/bin/env python3
"""check_r_run.py — B2 真實 R 階段執行結果自動化驗收腳本。

純 Python 標準庫實作，不修改受檢目錄、不觸碰網路連接埠或 Docker。
輸出結構化 JSON 至 stdout（並可透過 --out 寫檔）；
全部通過回傳 exit 0，任一必要檢核不通過回傳 exit 1，參數錯誤回傳 exit 2。

用法：
  check_r_run.py --run <run_dir> --batch <batch_dir> [--out <json_path>]
"""
import argparse
import contextlib
import importlib.util
import io
import json
import pathlib
import re
import sys

TOOLS_PATH = pathlib.Path(__file__).resolve().parent.parent / "b2_tools.py"
_B2_TOOLS_MOD = None


def load_b2_tools():
    """以唯讀方式載入 b2_tools.py，供獨立重跑 check_gateway_reply。"""
    global _B2_TOOLS_MOD
    if _B2_TOOLS_MOD is None:
        spec = importlib.util.spec_from_file_location("_b2_tools_recheck", str(TOOLS_PATH))
        if spec is None or spec.loader is None:
            raise RuntimeError(f"無法載入 b2_tools.py：{TOOLS_PATH}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _B2_TOOLS_MOD = mod
    return _B2_TOOLS_MOD

RUN_DIR_RE = re.compile(r"^R-\d{8}-\d{6}$")
REQUIRED_GATE_STEPS = ("R-auth", "R0", "R1", "R2", "R3", "R4", "R4-reply", "R5")
SUMMARY_GROUPS = ("前置", "串接", "證據保存", "清理")
REQUIRED_MAIN_SESSION_TEXT = "已初始化主工作階段 agent:probe:main"
PROTECTED_BATCH_IDS = frozenset({
    "b2r-batch-20261206-01",
    "b2r-batch-20261206-02",
    "b2r-batch-20261206-03",
})

EXIT_ORIG_99_RE = re.compile(r"(?:^|\s)orig=99(?:\s|$)")
EXIT_FINAL_99_RE = re.compile(r"(?:^|\s)final=99(?:\s|$)")
EXIT_CLEANUP_ZERO_RE = re.compile(r"(?:^|\s)cleanup_failed=0(?:\s|$)")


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


def validate_run_and_summary(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 R run 目錄與 summary.json。"""
    before = len(problems)
    if not run_dir.is_dir():
        problems.append(f"run_dir 不存在或不是目錄：{run_dir}")
        return False
    if not RUN_DIR_RE.fullmatch(run_dir.name):
        problems.append(f"run_dir 名稱不符合 R-YYYYMMDD-HHMMSS：{run_dir.name!r}")

    summary = load_json_dict(run_dir / "summary.json", "summary.json", problems)
    if summary is None:
        return False

    if summary.get("run") != run_dir.name:
        problems.append(f"summary.json 的 run={summary.get('run')!r} 與目錄名稱 {run_dir.name!r} 不符")

    overall = summary.get("R 整體")
    if not isinstance(overall, str) or not overall.startswith("通過"):
        problems.append(f"summary.json 的「R 整體」未以「通過」開頭：{overall!r}")

    exit_codes = summary.get("退出碼")
    if not isinstance(exit_codes, dict):
        problems.append("summary.json 缺少有效的「退出碼」物件")
    else:
        for key in ("原始", "最終"):
            val = exit_codes.get(key)
            if not is_strict_int(val) or val != 99:
                problems.append(f"summary.json 退出碼.{key} 必須為 99，實際為 {val!r}")

    for group_name in SUMMARY_GROUPS:
        grp = summary.get(group_name)
        if not isinstance(grp, dict):
            problems.append(f"summary.json 缺少「{group_name}」組物件")
            continue
        if grp.get("結果") != "通過":
            problems.append(f"summary.json 的「{group_name}」結果必須為「通過」，實際為 {grp.get('結果')!r}")
        failed_steps = grp.get("失敗步驟")
        if not isinstance(failed_steps, list) or failed_steps:
            problems.append(f"summary.json 的「{group_name}」失敗步驟必須為空陣列，實際為 {failed_steps!r}")
        if group_name == "清理":
            if "未執行步驟" in grp:
                missing_steps = grp.get("未執行步驟")
                if not isinstance(missing_steps, list) or missing_steps:
                    problems.append(f"summary.json 的「清理」未執行步驟必須為空陣列，實際為 {missing_steps!r}")
            if "清理失敗旗標" in grp:
                cf = grp.get("清理失敗旗標")
                if not is_strict_int(cf) or cf != 0:
                    problems.append(f"summary.json 的「清理」清理失敗旗標必須為 0，實際為 {cf!r}")
        else:
            missing_steps = grp.get("未執行步驟")
            if not isinstance(missing_steps, list) or missing_steps:
                problems.append(f"summary.json 的「{group_name}」未執行步驟必須為空陣列，實際為 {missing_steps!r}")

    return len(problems) == before


def validate_steps(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 steps.jsonl 必要閘門與 R2 主工作階段初始化證據。"""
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

        r2_rows = gate_rows.get("R2", [])
        if r2_rows:
            if not any(
                isinstance(r.get("detail"), str) and REQUIRED_MAIN_SESSION_TEXT in r["detail"]
                for r in r2_rows
            ):
                problems.append(
                    f"steps.jsonl 的 R2 步驟細節未含「{REQUIRED_MAIN_SESSION_TEXT}」"
                )

    r2_sess = load_json_dict(
        run_dir / "evidence" / "R2-session-create-check.json",
        "evidence/R2-session-create-check.json",
        problems,
    )
    if r2_sess is not None:
        if r2_sess.get("ok") is not True:
            problems.append(f"evidence/R2-session-create-check.json 的 ok 必須為 true，實際為 {r2_sess.get('ok')!r}")
        if r2_sess.get("valid") is not True:
            problems.append(f"evidence/R2-session-create-check.json 的 valid 必須為 true，實際為 {r2_sess.get('valid')!r}")
        if "key" in r2_sess and r2_sess.get("key") != "agent:probe:main":
            problems.append(
                f"evidence/R2-session-create-check.json 的 key 必須為 'agent:probe:main'，實際為 {r2_sess.get('key')!r}"
            )

    return len(problems) == before


def validate_evidence_and_ui(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 R4/reply-check.json、R3-ui/result.json、reply.txt 與 m1-trajectory/。"""
    before = len(problems)
    ev_dir = run_dir / "evidence"

    reply_chk = load_json_dict(ev_dir / "R4" / "reply-check.json", "evidence/R4/reply-check.json", problems)
    if reply_chk is not None:
        if reply_chk.get("ok") is not True:
            problems.append(f"evidence/R4/reply-check.json 的 ok 必須為 true，實際為 {reply_chk.get('ok')!r}")
        if reply_chk.get("normalized_equal") is not True:
            problems.append(
                f"evidence/R4/reply-check.json 的 normalized_equal 必須為 true，實際為 {reply_chk.get('normalized_equal')!r}"
            )
        if "problems" in reply_chk and reply_chk.get("problems") != []:
            problems.append(f"evidence/R4/reply-check.json 的 problems 非空：{reply_chk.get('problems')!r}")

    ui_res = load_json_dict(ev_dir / "R3-ui" / "result.json", "evidence/R3-ui/result.json", problems)
    if ui_res is not None:
        exit_code = ui_res.get("exit_code")
        if not is_strict_int(exit_code) or exit_code != 0:
            problems.append(f"evidence/R3-ui/result.json 的 exit_code 必須為 0，實際為 {exit_code!r}")

        tc = ui_res.get("token_checks")
        if not isinstance(tc, dict):
            problems.append("evidence/R3-ui/result.json 缺少有效的 token_checks 物件")
        elif tc.get("leak_found") is not False:
            problems.append(f"evidence/R3-ui/result.json token_checks.leak_found 必須為 false，實際為 {tc.get('leak_found')!r}")

        browser = ui_res.get("browser")
        if not isinstance(browser, dict):
            problems.append("evidence/R3-ui/result.json 缺少有效的 browser 物件")
        else:
            if browser.get("closed_confirmed") is not True:
                problems.append(
                    f"evidence/R3-ui/result.json browser.closed_confirmed 必須為 true，實際為 {browser.get('closed_confirmed')!r}"
                )
            leftover = browser.get("leftover_pids")
            if not isinstance(leftover, list) or leftover:
                problems.append(
                    f"evidence/R3-ui/result.json browser.leftover_pids 必須為空陣列，實際為 {leftover!r}"
                )

    reply_txt = ev_dir / "R3-ui" / "reply.txt"
    if not reply_txt.is_file():
        problems.append("缺少檔案：evidence/R3-ui/reply.txt")
    else:
        try:
            content = reply_txt.read_text(encoding="utf-8")
            if not content.strip():
                problems.append("evidence/R3-ui/reply.txt 為空白檔案")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"無法讀取 evidence/R3-ui/reply.txt：{exc}")

    m1_dir = ev_dir / "R4" / "m1-trajectory"
    m1_ready = False
    if not m1_dir.is_dir():
        problems.append("缺少目錄：evidence/R4/m1-trajectory/")
    else:
        try:
            if not any(m1_dir.iterdir()):
                problems.append("目錄為空：evidence/R4/m1-trajectory/")
            else:
                m1_ready = True
        except OSError as exc:
            problems.append(f"無法讀取 evidence/R4/m1-trajectory/：{exc}")

    session_key_path = ev_dir / "R4" / "session-key.txt"
    session_key = ""
    if not session_key_path.is_file():
        problems.append("缺少檔案：evidence/R4/session-key.txt")
    else:
        try:
            session_key = session_key_path.read_text(encoding="utf-8").strip()
            if not session_key:
                problems.append("evidence/R4/session-key.txt 為空白檔案")
        except (OSError, UnicodeDecodeError) as exc:
            problems.append(f"無法讀取 evidence/R4/session-key.txt：{exc}")

    nonce = ""
    if ui_res is not None:
        task_obj = ui_res.get("task")
        raw_nonce = task_obj.get("nonce") if isinstance(task_obj, dict) else None
        if not isinstance(raw_nonce, str) or not raw_nonce.strip():
            problems.append("evidence/R3-ui/result.json 缺少有效的 task.nonce")
        else:
            nonce = raw_nonce.strip()
            expected_nonce = f"B2R-{run_dir.name[2:]}" if RUN_DIR_RE.match(run_dir.name) else ""
            if expected_nonce and nonce != expected_nonce:
                problems.append(
                    f"evidence/R3-ui/result.json task.nonce 必須為 {expected_nonce!r}，實際為 {nonce!r}"
                )

    # 獨立重跑 b2_tools.check_gateway_reply，絕不單憑舊 reply-check.json 放行
    if m1_ready and reply_txt.is_file() and ui_res is not None and session_key and nonce:
        try:
            b2_tools = load_b2_tools()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                recheck_rc = b2_tools.check_gateway_reply(
                    str(m1_dir),
                    nonce,
                    str(reply_txt),
                    session_key,
                    str(ev_dir / "R3-ui" / "result.json"),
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


def validate_cleanup(run_dir: pathlib.Path, problems: list[str]) -> bool:
    """核對 cleanup-report.jsonl 完整性、無失敗列與無殘留敏感檔案／目錄。"""
    before = len(problems)
    rows = load_jsonl_dicts(run_dir / "cleanup-report.jsonl", "cleanup-report.jsonl", problems)
    if rows is not None:
        required_steps = {"browser", "mask", "token", "procs", "port 11439", "port 18960", "container-final", "exit", "auth-close"}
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
            if not EXIT_ORIG_99_RE.search(exit_detail):
                problems.append(f"cleanup-report.jsonl exit 行 detail 未含 orig=99：{exit_detail!r}")
            if not EXIT_FINAL_99_RE.search(exit_detail):
                problems.append(f"cleanup-report.jsonl exit 行 detail 未含 final=99：{exit_detail!r}")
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

    for forbidden in ("browser-profile", "token"):
        target = run_dir / forbidden
        if target.exists() or target.is_symlink():
            problems.append(f"run_dir 仍有不應存在的殘留：{forbidden}")

    return len(problems) == before


def validate_ledger(batch_dir: pathlib.Path, run_id: str, problems: list[str]) -> bool:
    """核對批次目錄隔離與 batch_dir/ledger.jsonl 紀錄。"""
    before = len(problems)
    if not batch_dir.is_dir():
        problems.append(f"batch_dir 不存在或不是目錄：{batch_dir}")
        return False
    if batch_dir.name in PROTECTED_BATCH_IDS:
        problems.append(f"禁止使用受保護的舊批次目錄：{batch_dir.name!r}")

    rows = load_jsonl_dicts(batch_dir / "ledger.jsonl", "ledger.jsonl", problems)
    if rows is None:
        return False

    start_indices: list[int] = []
    end_indices: list[int] = []
    end_records: list[dict] = []
    for idx, row in enumerate(rows):
        if row.get("run_id") != run_id:
            continue
        event = row.get("event")
        if event == "start":
            start_indices.append(idx)
        elif event == "end":
            end_indices.append(idx)
            end_records.append(row)

    if len(start_indices) != 1:
        problems.append(f"ledger.jsonl 必須剛好有 1 筆 {run_id} 的 start 紀錄，實際為 {len(start_indices)} 筆")
    if len(end_indices) != 1:
        problems.append(f"ledger.jsonl 必須剛好有 1 筆 {run_id} 的 end 紀錄，實際為 {len(end_indices)} 筆")
    if len(start_indices) == 1 and len(end_indices) == 1 and end_indices[0] <= start_indices[0]:
        problems.append(f"ledger.jsonl 中 {run_id} 的 end 紀錄必須在 start 之後")

    if len(end_records) == 1:
        end_rec = end_records[0]
        for key, expected in (("orig", 99), ("final", 99), ("cleanup_failed", 0), ("ui_exit", 0)):
            val = end_rec.get(key)
            if not is_strict_int(val) or val != expected:
                problems.append(f"ledger.jsonl end 紀錄的 {key} 必須為 {expected}，實際為 {val!r}")
        if "stop_batch" not in end_rec or end_rec.get("stop_batch") is not None:
            problems.append(f"ledger.jsonl end 紀錄的 stop_batch 必須為 null，實際為 {end_rec.get('stop_batch')!r}")
        verdict = end_rec.get("verdict")
        if not isinstance(verdict, str) or not verdict.startswith("通過"):
            problems.append(f"ledger.jsonl end 紀錄的 verdict 未以「通過」開頭：{verdict!r}")

    return len(problems) == before


def check_r_run(run_dir: pathlib.Path, batch_dir: pathlib.Path) -> dict:
    """執行全部 R 階段驗收項目並回傳結構化結果字典。"""
    problems: list[str] = []
    checks = {
        "run_and_summary": validate_run_and_summary(run_dir, problems),
        "steps": validate_steps(run_dir, problems),
        "evidence_and_ui": validate_evidence_and_ui(run_dir, problems),
        "cleanup": validate_cleanup(run_dir, problems),
        "ledger": validate_ledger(batch_dir, run_dir.name, problems),
    }
    return {
        "ok": not problems,
        "run_id": run_dir.name,
        "batch_id": batch_dir.name,
        "run_dir": str(run_dir),
        "batch_dir": str(batch_dir),
        "checks": checks,
        "problems": problems,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_r_run.py",
        description="驗證真實 B2 R 階段執行目錄與批次帳冊完整性",
    )
    parser.add_argument("--run", required=True, help="R 執行結果目錄路徑（R-YYYYMMDD-HHMMSS）")
    parser.add_argument("--batch", required=True, help="批次帳冊目錄路徑（含 ledger.jsonl）")
    parser.add_argument("--out", default=None, help="選填：將結果 JSON 寫入指定路徑")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.run.strip() or not args.batch.strip():
        parser.error("--run 與 --batch 不可為空白")
    if args.out is not None and not args.out.strip():
        parser.error("--out 不可為空白")

    run_dir = pathlib.Path(args.run).resolve()
    batch_dir = pathlib.Path(args.batch).resolve()
    payload = check_r_run(run_dir, batch_dir)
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
