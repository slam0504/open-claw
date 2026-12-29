#!/usr/bin/env python3
"""summarize_offline.py — 離線回歸精簡摘要工具。

純 Python 標準庫實作，採 Clean Architecture 分層：
- 純函式層（獨立於 CLI）：載入並驗證 `offline-all-summary.json` 與
  `run-meta/step-results.jsonl` 的結構、套件集合、順序與退出碼一致性，
  產出單行緊密 JSON 與來源檔案 SHA-256。
- CLI 層（`build_parser` / `main`）：處理命令列參數、寫出 `--out` 與退出碼。
"""
import argparse
import hashlib
import json
import pathlib
import sys


def is_strict_int(value: object) -> bool:
    """回傳 value 是否為整數（排除布林值）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def sha256_bytes(data: bytes) -> str:
    """計算位元組內容的 SHA-256 十六進位摘要。"""
    return hashlib.sha256(data).hexdigest()


def _read_bytes(path: pathlib.Path, label: str) -> bytes:
    """讀取檔案原始位元組，失敗時拋出可區分原因的 ValueError。"""
    try:
        return path.read_bytes()
    except FileNotFoundError as exc:
        raise ValueError(f"缺少檔案：{label}（{path}）") from exc
    except OSError as exc:
        raise ValueError(f"無法讀取 {label}（{path}）：{exc}") from exc


def _decode_utf8(raw: bytes, path: pathlib.Path, label: str) -> str:
    """以 UTF-8 解碼位元組內容，失敗時拋出 ValueError。"""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} 不是合法 UTF-8 編碼（{path}）：{exc}") from exc


def load_summary(summary_path: pathlib.Path) -> tuple[dict, str]:
    """載入並初步檢查 offline-all-summary.json，回傳 (JSON 物件, SHA-256)。"""
    raw = _read_bytes(summary_path, "offline-all-summary.json")
    digest = sha256_bytes(raw)
    text = _decode_utf8(raw, summary_path, "offline-all-summary.json")
    try:
        obj = json.loads(text)
    except ValueError as exc:
        raise ValueError(f"offline-all-summary.json 不是合法 JSON：{exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("offline-all-summary.json 最外層必須是 JSON 物件")
    return obj, digest


def _validate_step_record(item: object, source_label: str, index: int) -> dict:
    """驗證單筆步驟物件的 name、rc、ok 欄位並回傳正規化後的字典。"""
    if not isinstance(item, dict):
        raise ValueError(f"{source_label} 第 {index} 筆必須為 JSON 物件")
    name = item.get("name")
    rc = item.get("rc")
    ok = item.get("ok")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{source_label} 第 {index} 筆缺少有效字串欄位 name")
    if not is_strict_int(rc):
        raise ValueError(f"{source_label} 步驟 {name!r} 缺少有效整數欄位 rc（實際為 {rc!r}）")
    if not isinstance(ok, bool):
        raise ValueError(f"{source_label} 步驟 {name!r} 缺少有效布林欄位 ok（實際為 {ok!r}）")
    expected_ok = rc == 0
    if ok != expected_ok:
        raise ValueError(
            f"{source_label} 步驟 {name!r} 內部矛盾：rc={rc} 但 ok={ok!r}（應為 {expected_ok!r}）"
        )
    return {"name": name, "rc": rc, "ok": ok}


def load_step_results(steps_path: pathlib.Path) -> tuple[list[dict], str]:
    """載入並驗證 run-meta/step-results.jsonl，回傳 (正規化步驟清單, SHA-256)。"""
    raw = _read_bytes(steps_path, "step-results.jsonl")
    digest = sha256_bytes(raw)
    text = _decode_utf8(raw, steps_path, "step-results.jsonl")

    lines = text.splitlines()
    if not lines:
        raise ValueError(f"step-results.jsonl 為空檔案（{steps_path}）")

    rows: list[dict] = []
    seen_names: set[str] = set()
    for idx, line in enumerate(lines, start=1):
        if not line.strip():
            raise ValueError(f"step-results.jsonl 第 {idx} 行為空白行")
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ValueError(f"step-results.jsonl 第 {idx} 行不是合法 JSON：{exc}") from exc
        rec = _validate_step_record(obj, "step-results.jsonl", idx)
        if rec["name"] in seen_names:
            raise ValueError(f"step-results.jsonl 重複出現步驟：{rec['name']!r}")
        seen_names.add(rec["name"])
        rows.append(rec)

    return rows, digest


def validate_summary_structure(summary: dict) -> list[dict]:
    """驗證 offline-all-summary.json 的欄位結構與內部一致性，回傳正規化 steps。"""
    for count_key in ("total", "passed", "failed"):
        if count_key not in summary or not is_strict_int(summary[count_key]):
            raise ValueError(
                f"offline-all-summary.json 缺少有效整數欄位 {count_key}（實際為 {summary.get(count_key)!r}）"
            )

    raw_steps = summary.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("offline-all-summary.json steps 必須為非空陣列")

    raw_suite_results = summary.get("suite_results")
    if not isinstance(raw_suite_results, dict) or not raw_suite_results:
        raise ValueError("offline-all-summary.json suite_results 必須為非空 JSON 物件")

    steps: list[dict] = []
    seen_steps: set[str] = set()
    for idx, item in enumerate(raw_steps, start=1):
        rec = _validate_step_record(item, "offline-all-summary.json steps", idx)
        if rec["name"] in seen_steps:
            raise ValueError(f"offline-all-summary.json steps 重複出現步驟：{rec['name']!r}")
        seen_steps.add(rec["name"])
        steps.append(rec)

    sr_normalized: dict[str, dict] = {}
    for key, val in raw_suite_results.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("offline-all-summary.json suite_results 含無效鍵名")
        if not isinstance(val, dict):
            raise ValueError(f"offline-all-summary.json suite_results[{key!r}] 必須為 JSON 物件")
        rc = val.get("rc")
        ok = val.get("ok")
        if not is_strict_int(rc) or not isinstance(ok, bool):
            raise ValueError(
                f"offline-all-summary.json suite_results[{key!r}] 缺少有效 rc/ok（rc={rc!r}, ok={ok!r}）"
            )
        if ok != (rc == 0):
            raise ValueError(
                f"offline-all-summary.json suite_results[{key!r}] 內部矛盾：rc={rc} 但 ok={ok!r}"
            )
        sr_normalized[key] = {"rc": rc, "ok": ok}

    step_name_set = {s["name"] for s in steps}
    sr_name_set = set(sr_normalized.keys())
    missing_in_sr = sorted(step_name_set - sr_name_set)
    extra_in_sr = sorted(sr_name_set - step_name_set)
    if missing_in_sr:
        raise ValueError(f"offline-all-summary.json suite_results 缺少套件：{missing_in_sr}")
    if extra_in_sr:
        raise ValueError(f"offline-all-summary.json suite_results 含多餘套件：{extra_in_sr}")

    for s in steps:
        sr = sr_normalized[s["name"]]
        if s["rc"] != sr["rc"] or s["ok"] != sr["ok"]:
            raise ValueError(
                f"offline-all-summary.json 步驟 {s['name']!r} 在 steps (rc={s['rc']}, ok={s['ok']}) "
                f"與 suite_results (rc={sr['rc']}, ok={sr['ok']}) 不一致"
            )

    actual_failed = [s["name"] for s in steps if not s["ok"]]
    expected_total = len(steps)
    expected_failed = len(actual_failed)
    expected_passed = expected_total - expected_failed

    if summary["total"] != expected_total:
        raise ValueError(
            f"offline-all-summary.json total={summary['total']} 與 steps 筆數 {expected_total} 不一致"
        )
    if summary["failed"] != expected_failed:
        raise ValueError(
            f"offline-all-summary.json failed={summary['failed']} 與實際失敗數 {expected_failed} 不一致"
        )
    if summary["passed"] != expected_passed:
        raise ValueError(
            f"offline-all-summary.json passed={summary['passed']} 與實際通過數 {expected_passed} 不一致"
        )

    if "failed_steps" in summary:
        failed_steps = summary["failed_steps"]
        if not isinstance(failed_steps, list) or not all(isinstance(x, str) for x in failed_steps):
            raise ValueError("offline-all-summary.json failed_steps 必須為字串陣列")
        if failed_steps != actual_failed:
            raise ValueError(
                f"offline-all-summary.json failed_steps={failed_steps} 與實際失敗步驟 {actual_failed} 不一致"
            )

    if "all_ok" in summary:
        all_ok = summary["all_ok"]
        if not isinstance(all_ok, bool):
            raise ValueError("offline-all-summary.json all_ok 必須為布林值")
        expected_all_ok = expected_total > 0 and expected_failed == 0
        if all_ok != expected_all_ok:
            raise ValueError(
                f"offline-all-summary.json all_ok={all_ok!r} 與實際結果 {expected_all_ok!r} 不一致"
            )

    return steps


def cross_check_steps(summary_steps: list[dict], step_rows: list[dict]) -> None:
    """交叉檢查 summary steps 與 step-results.jsonl 的套件集合、順序與退出碼。"""
    summary_names = [s["name"] for s in summary_steps]
    row_names = [r["name"] for r in step_rows]

    summary_set = set(summary_names)
    row_set = set(row_names)

    missing = sorted(summary_set - row_set)
    extra = sorted(row_set - summary_set)
    if missing:
        raise ValueError(f"step-results.jsonl 缺少步驟：{missing}")
    if extra:
        raise ValueError(f"step-results.jsonl 含多餘步驟：{extra}")

    if summary_names != row_names:
        raise ValueError(
            f"步驟順序不一致：summary={summary_names}，step-results.jsonl={row_names}"
        )

    for s_rec, r_rec in zip(summary_steps, step_rows):
        if s_rec["rc"] != r_rec["rc"] or s_rec["ok"] != r_rec["ok"]:
            raise ValueError(
                f"步驟 {s_rec['name']!r} 退出碼或狀態不一致："
                f"summary=(rc={s_rec['rc']}, ok={s_rec['ok']})，"
                f"step-results.jsonl=(rc={r_rec['rc']}, ok={r_rec['ok']})"
            )


def build_compact_summary(summary_path: pathlib.Path, steps_path: pathlib.Path) -> dict:
    """驗證來源一致性並組裝精簡摘要字典。"""
    summary, summary_sha256 = load_summary(summary_path)
    summary_steps = validate_summary_structure(summary)
    step_rows, steps_sha256 = load_step_results(steps_path)
    cross_check_steps(summary_steps, step_rows)

    return {
        "suites": [{"name": row["name"], "exit_code": row["rc"]} for row in step_rows],
        "failed": [row["name"] for row in step_rows if row["rc"] != 0],
        "total": len(step_rows),
        "steps_verified": True,
        "sources": [
            {"path": str(summary_path), "sha256": summary_sha256},
            {"path": str(steps_path), "sha256": steps_sha256},
        ],
    }


def format_compact_json(payload: dict) -> str:
    """將摘要字典序列化為單行緊密 JSON 字串。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def build_parser() -> argparse.ArgumentParser:
    """建立命令列參數解析器。"""
    parser = argparse.ArgumentParser(
        description="驗證離線回歸摘要 offline-all-summary.json 與 step-results.jsonl 一致性並輸出單行緊密 JSON"
    )
    parser.add_argument(
        "--summary",
        required=True,
        help="offline-all-summary.json 路徑（必填）",
    )
    parser.add_argument(
        "--steps",
        default=None,
        help="step-results.jsonl 路徑（選填，預設為 <summary_dir>/run-meta/step-results.jsonl）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="將單行緊密 JSON 額外寫入指定檔案路徑（選填）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 進入點：回傳 0（成功）、1（驗證或 I/O 失敗）、2（參數錯誤）。"""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not isinstance(args.summary, str) or not args.summary.strip():
        parser.error("--summary 不可為空白")
    if args.steps is not None and not args.steps.strip():
        parser.error("--steps 不可為空白")
    if args.out is not None and not args.out.strip():
        parser.error("--out 不可為空白")

    summary_path = pathlib.Path(args.summary)
    steps_path = (
        pathlib.Path(args.steps)
        if args.steps is not None
        else summary_path.parent / "run-meta" / "step-results.jsonl"
    )

    try:
        payload = build_compact_summary(summary_path, steps_path)
    except ValueError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return 1

    rendered = format_compact_json(payload)
    if args.out is not None:
        out_path = pathlib.Path(args.out)
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(rendered + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"錯誤：無法寫入 --out {out_path}：{exc}", file=sys.stderr)
            return 1

    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
