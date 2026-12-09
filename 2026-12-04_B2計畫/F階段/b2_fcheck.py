#!/usr/bin/env python3
"""F-stage format checker (b2f-format-v1) for Q4 v3 replies.

Checks C1-C7 strictly against section 3 of Q4_第一筆任務草稿.md, parsing the
440-character C7 table directly from the Q4 document at runtime.

CLI:
  b2_fcheck.py check <reply.txt> <out.json> [--q4-doc <path>]

Exit codes:
  0: All C1-C7 checks passed.
  1: One or more C1-C7 checks failed (valid JSON is still written to <out.json>).
  2: Invalid CLI arguments, file I/O / UTF-8 error, or Q4 charset parse/validation failure.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
from typing import Any

SCHEMA_VERSION = "b2f-format-v1"
EXPECTED_CHARSET_LEN = 440
EXPECTED_CHARSET_SHA256 = (
    "4f45712360bade79cd35bd32e3660b7577e3e18e20429a450e012cbfb9bb6180"
)
EXPECTED_HEADINGS = [
    "## 需求摘要",
    "## 功能需求",
    "## 限制與條件",
    "## 待釐清問題",
]
DEFAULT_Q4_DOC = pathlib.Path(__file__).resolve().parent.parent / "Q4_第一筆任務草稿.md"


class Q4ParseError(ValueError):
    """Raised when Q4 section 3 charset cannot be parsed or fails invariants."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def count_non_whitespace(text: str) -> int:
    return sum(1 for ch in text if not ch.isspace())


def load_q4_charset(q4_path: pathlib.Path) -> tuple[str, str, str]:
    """Parse and validate the 440-char C7 table from Q4 section 3.

    Returns:
      (charset, charset_sha256, q4_doc_sha256)
    """
    try:
        raw_bytes = q4_path.read_bytes()
    except OSError as exc:
        raise Q4ParseError(f"無法讀取 Q4 文件 {q4_path}：{exc}") from exc

    q4_doc_sha256 = sha256_bytes(raw_bytes)
    try:
        doc_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Q4ParseError(f"Q4 文件 {q4_path} 非合法 UTF-8：{exc}") from exc

    sec3_match = re.search(r"^## 3\..*?(?=^## |\Z)", doc_text, re.M | re.S)
    if sec3_match is None:
        raise Q4ParseError(f"Q4 文件 {q4_path} 找不到「## 3.」段落")

    blocks = re.findall(
        r"^```text[ \t]*\r?\n(.*?)\r?\n```[ \t]*$",
        sec3_match.group(0),
        re.M | re.S,
    )
    if len(blocks) != 1:
        raise Q4ParseError(
            f"Q4 文件第 3 節應恰好包含 1 個 text 程式碼區塊，實際找到 {len(blocks)} 個"
        )

    charset = blocks[0]
    if any(ch.isspace() for ch in charset):
        raise Q4ParseError("Q4 第 3 節字表不可包含空白或換行字元")

    if len(charset) != EXPECTED_CHARSET_LEN:
        raise Q4ParseError(
            f"Q4 第 3 節字表長度必須為 {EXPECTED_CHARSET_LEN}，實際為 {len(charset)}"
        )

    if len(set(charset)) != EXPECTED_CHARSET_LEN:
        seen: set[str] = set()
        dups: list[str] = []
        for ch in charset:
            if ch in seen and ch not in dups:
                dups.append(ch)
            seen.add(ch)
        raise Q4ParseError(
            f"Q4 第 3 節字表含重複字元（不重複數 {len(set(charset))}）：{''.join(dups[:10])}"
        )

    for idx in range(len(charset) - 1):
        if ord(charset[idx]) >= ord(charset[idx + 1]):
            raise Q4ParseError(
                f"Q4 第 3 節字表未依 Unicode 碼位遞增排序（位置 {idx}：{charset[idx]!r} >= {charset[idx + 1]!r}）"
            )

    big5_chars: list[str] = []
    for ch in charset:
        try:
            ch.encode("big5")
            big5_chars.append(ch)
        except UnicodeEncodeError:
            pass
    if big5_chars:
        raise Q4ParseError(
            f"Q4 第 3 節字表含 Big5 可編碼字元：{''.join(big5_chars[:10])}"
        )

    charset_sha256 = sha256_bytes(charset.encode("utf-8"))
    if charset_sha256 != EXPECTED_CHARSET_SHA256:
        raise Q4ParseError(
            "Q4 第 3 節字表 SHA-256 不符核定值："
            f"預期 {EXPECTED_CHARSET_SHA256}，實際 {charset_sha256}"
        )
    return charset, charset_sha256, q4_doc_sha256


def _extract_section(
    lines: list[str],
    h2_positions: list[tuple[int, str]],
    heading: str,
) -> tuple[list[str] | None, str | None]:
    matches = [pos for pos, (_, ln) in enumerate(h2_positions) if ln == heading]
    if len(matches) == 0:
        return None, f"找不到標題「{heading}」"
    if len(matches) > 1:
        return None, f"標題「{heading}」重複出現 {len(matches)} 次"

    pos = matches[0]
    start = h2_positions[pos][0] + 1
    end = h2_positions[pos + 1][0] if pos + 1 < len(h2_positions) else len(lines)
    non_empty = [ln for ln in lines[start:end] if ln.strip() != ""]
    return non_empty, None


def _check_bullet_section(
    section_name: str,
    non_empty: list[str] | None,
    err: str | None,
    min_items: int,
    max_items: int,
    require_fullwidth_qmark: bool = False,
) -> dict[str, Any]:
    if err is not None or non_empty is None:
        return {"pass": False, "detail": err or "段落遺失", "item_count": 0}

    count = len(non_empty)
    reasons: list[str] = []
    if not (min_items <= count <= max_items):
        reasons.append(f"項目數應為 {min_items} 到 {max_items} 行，實際為 {count} 行")

    bad_prefix = [i + 1 for i, ln in enumerate(non_empty) if not ln.startswith("- ")]
    if bad_prefix:
        reasons.append(f"第 {bad_prefix} 行未以「- 」開頭")

    if require_fullwidth_qmark:
        bad_suffix = [i + 1 for i, ln in enumerate(non_empty) if not ln.endswith("？")]
        if bad_suffix:
            reasons.append(f"第 {bad_suffix} 行未以全形「？」結尾")

    if reasons:
        return {
            "pass": False,
            "detail": f"「{section_name}」不符：{'；'.join(reasons)}",
            "item_count": count,
        }

    suffix_note = "且皆以「？」結尾" if require_fullwidth_qmark else ""
    return {
        "pass": True,
        "detail": f"「{section_name}」共 {count} 行，皆以「- 」開頭{suffix_note}",
        "item_count": count,
    }


def evaluate_reply(
    raw_bytes: bytes,
    charset: str,
    charset_sha256: str,
    q4_doc_sha256: str,
) -> dict[str, Any]:
    reply_sha256 = sha256_bytes(raw_bytes)
    raw_text = raw_bytes.decode("utf-8")
    normalized = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    text = normalized.strip()

    if text == "":
        checks: dict[str, Any] = {
            "C1": {"pass": False, "detail": "回覆為空"},
            "C2": {"pass": False, "detail": "回覆為空"},
            "C3": {"pass": False, "detail": "回覆為空", "char_count": 0},
            "C4": {"pass": False, "detail": "回覆為空", "item_count": 0},
            "C5": {"pass": False, "detail": "回覆為空", "item_count": 0},
            "C6": {"pass": False, "detail": "回覆為空", "item_count": 0},
            "C7": {
                "pass": False,
                "detail": "回覆為空，無法通過格式檢查",
                "hits": [],
                "charset_len": len(charset),
                "charset_sha256": charset_sha256,
                "charset": charset,
            },
        }
        return {
            "schema": SCHEMA_VERSION,
            "pass": False,
            "reply_sha256": reply_sha256,
            "q4_doc_sha256": q4_doc_sha256,
            "checks": checks,
        }

    lines = text.split("\n")

    # C1
    first_line = lines[0]
    c1_pass = first_line == EXPECTED_HEADINGS[0]
    c1 = {
        "pass": c1_pass,
        "detail": (
            "第一行為「## 需求摘要」"
            if c1_pass
            else f"第一行應為「{EXPECTED_HEADINGS[0]}」，實際為「{first_line}」"
        ),
    }

    # C2
    h2_positions = [(idx, ln) for idx, ln in enumerate(lines) if ln.startswith("## ")]
    h2_lines = [ln for _, ln in h2_positions]
    c2_pass = h2_lines == EXPECTED_HEADINGS
    c2 = {
        "pass": c2_pass,
        "detail": (
            "四個二級標題文字與順序皆正確"
            if c2_pass
            else f"二級標題不符：預期 {EXPECTED_HEADINGS}，實際 {h2_lines}"
        ),
    }

    # C3
    sec_summary, err_summary = _extract_section(lines, h2_positions, EXPECTED_HEADINGS[0])
    if err_summary is not None or sec_summary is None:
        c3: dict[str, Any] = {
            "pass": False,
            "detail": err_summary or "段落遺失",
            "char_count": 0,
        }
    elif len(sec_summary) == 0:
        c3 = {
            "pass": False,
            "detail": "「需求摘要」底下無內容",
            "char_count": 0,
        }
    elif len(sec_summary) > 1:
        total_chars = sum(count_non_whitespace(ln) for ln in sec_summary)
        c3 = {
            "pass": False,
            "detail": f"「需求摘要」底下去掉空行後應只有 1 行，實際為 {len(sec_summary)} 行",
            "char_count": total_chars,
        }
    else:
        summary_line = sec_summary[0]
        char_count = count_non_whitespace(summary_line)
        c3_reasons: list[str] = []
        if summary_line.startswith("- ") or summary_line.lstrip().startswith("- "):
            c3_reasons.append("不可用「- 」開頭")
        if char_count > 120:
            c3_reasons.append(f"字元數（不含空白）為 {char_count}，超過 120 上限")
        if c3_reasons:
            c3 = {
                "pass": False,
                "detail": f"「需求摘要」不符：{'；'.join(c3_reasons)}",
                "char_count": char_count,
            }
        else:
            c3 = {
                "pass": True,
                "detail": f"「需求摘要」為單行非條列文字，共 {char_count} 字元（上限 120）",
                "char_count": char_count,
            }

    # C4, C5, C6
    sec_func, err_func = _extract_section(lines, h2_positions, EXPECTED_HEADINGS[1])
    c4 = _check_bullet_section("功能需求", sec_func, err_func, 3, 6)

    sec_cons, err_cons = _extract_section(lines, h2_positions, EXPECTED_HEADINGS[2])
    c5 = _check_bullet_section("限制與條件", sec_cons, err_cons, 1, 4)

    sec_q, err_q = _extract_section(lines, h2_positions, EXPECTED_HEADINGS[3])
    c6 = _check_bullet_section(
        "待釐清問題", sec_q, err_q, 2, 4, require_fullwidth_qmark=True
    )

    # C7
    charset_set = set(charset)
    hits: list[dict[str, Any]] = []
    for line_no, ln in enumerate(lines, start=1):
        for col_no, ch in enumerate(ln, start=1):
            if ch in charset_set:
                hits.append(
                    {
                        "char": ch,
                        "codepoint": f"U+{ord(ch):04X}",
                        "line": line_no,
                        "col": col_no,
                    }
                )

    c7_pass = len(hits) == 0
    if c7_pass:
        c7_detail = f"未命中 {len(charset)} 字表內任何字元"
    else:
        preview = "、".join(
            f"{h['char']}({h['line']}:{h['col']})" for h in hits[:10]
        )
        suffix = "…" if len(hits) > 10 else ""
        c7_detail = f"命中 {len(hits)} 處字表字元：{preview}{suffix}"

    c7 = {
        "pass": c7_pass,
        "detail": c7_detail,
        "hits": hits,
        "charset_len": len(charset),
        "charset_sha256": charset_sha256,
        "charset": charset,
    }

    checks = {
        "C1": c1,
        "C2": c2,
        "C3": c3,
        "C4": c4,
        "C5": c5,
        "C6": c6,
        "C7": c7,
    }
    overall_pass = all(checks[k]["pass"] for k in ("C1", "C2", "C3", "C4", "C5", "C6", "C7"))

    return {
        "schema": SCHEMA_VERSION,
        "pass": overall_pass,
        "reply_sha256": reply_sha256,
        "q4_doc_sha256": q4_doc_sha256,
        "checks": checks,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="b2_fcheck.py",
        description="F-stage Q4 v3 reply format checker (C1-C7, b2f-format-v1).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p_check = sub.add_parser("check", help="Check a reply file against C1-C7.")
    p_check.add_argument("reply", type=pathlib.Path, help="Path to reply text file.")
    p_check.add_argument("out", type=pathlib.Path, help="Path to output JSON file.")
    p_check.add_argument(
        "--q4-doc",
        type=pathlib.Path,
        default=DEFAULT_Q4_DOC,
        help="Path to Q4_第一筆任務草稿.md (default: auto-located relative to script).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command != "check":
        print(f"error: unknown command: {args.command}", file=sys.stderr)
        return 2

    try:
        charset, charset_sha256, q4_doc_sha256 = load_q4_charset(args.q4_doc)
    except Q4ParseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        raw_reply_bytes = args.reply.read_bytes()
    except OSError as exc:
        print(f"error: 無法讀取回覆檔案 {args.reply}：{exc}", file=sys.stderr)
        return 2

    try:
        result = evaluate_reply(raw_reply_bytes, charset, charset_sha256, q4_doc_sha256)
    except UnicodeDecodeError as exc:
        print(f"error: 回覆檔案 {args.reply} 非合法 UTF-8：{exc}", file=sys.stderr)
        return 2

    payload = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(payload, encoding="utf-8")
    except OSError as exc:
        print(f"error: 無法寫入輸出檔案 {args.out}：{exc}", file=sys.stderr)
        return 2

    sys.stdout.write(payload)
    return 0 if result["pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
