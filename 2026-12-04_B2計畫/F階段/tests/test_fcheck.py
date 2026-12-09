#!/usr/bin/env python3
"""Unit tests for F階段/b2_fcheck.py (BDD -> TDD).

Runs b2_fcheck.py as a subprocess under Python -I with PYTHONDONTWRITEBYTECODE=1
and verifies all C1-C7 pass/fail boundaries, Q4 440-char table parsing, CLI exit
codes (0/1/2), and JSON schema b2f-format-v1.

Usage:
  PYTHONDONTWRITEBYTECODE=1 /opt/homebrew/bin/python3 -I 2026-12-04_B2計畫/F階段/tests/test_fcheck.py
"""
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
F_DIR = HERE.parent
PLAN_DIR = F_DIR.parent
SCRIPT_PATH = F_DIR / "b2_fcheck.py"
Q4_DOC_PATH = PLAN_DIR / "Q4_第一筆任務草稿.md"
VALID_FIXTURE = HERE / "fixtures" / "valid_reply.txt"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_real_q4_charset() -> str:
    text = Q4_DOC_PATH.read_text(encoding="utf-8")
    sec3 = re.search(r"^## 3\..*?(?=^## |\Z)", text, re.M | re.S)
    assert sec3 is not None, "Section 3 not found in Q4 doc"
    blocks = re.findall(r"^```text[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", sec3.group(0), re.M | re.S)
    assert len(blocks) == 1, f"Expected 1 text block in section 3, got {len(blocks)}"
    return blocks[0]


def build_reply(
    *,
    summary: str = "青禾設計行政組目前以紙本登記三間會議室，希望建立電腦預約工具。",
    func_items: list[str] | None = None,
    constraint_items: list[str] | None = None,
    question_items: list[str] | None = None,
) -> str:
    if func_items is None:
        func_items = [
            "- 同仁可在電腦查看三間會議室當週空檔並填寫主題與人數預約。",
            "- 希望能於開會前十五分鐘自動提醒預約人。",
            "- 開會後十分鐘無人報到即釋出時段。",
            "- 行政組可查看每月各間會議室使用率，最好能匯出試算表。",
        ]
    if constraint_items is None:
        constraint_items = [
            "- 預算不多，希望不要另外購買軟體授權。",
            "- 下個月底前須先提供行政組試用。",
            "- 每週一早上大會議室固定保留供主管會議使用。",
        ]
    if question_items is None:
        question_items = [
            "- 會議報到方式要如何進行？",
            "- 是否需要支援手機使用？",
        ]
    parts = [
        "## 需求摘要",
        summary,
        "",
        "## 功能需求",
        *func_items,
        "",
        "## 限制與條件",
        *constraint_items,
        "",
        "## 待釐清問題",
        *question_items,
    ]
    return "\n".join(parts) + "\n"


def run_fcheck(*args: str):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    stdout_json = None
    if proc.stdout.strip():
        stdout_json = json.loads(proc.stdout)
    return proc.returncode, stdout_json, proc.stderr


class TestFCheck(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run_text(self, text: str, q4_doc: pathlib.Path | None = None):
        reply_path = self.tmp_dir / "reply.txt"
        out_path = self.tmp_dir / "out.json"
        reply_path.write_bytes(text.encode("utf-8"))
        args = ["check", str(reply_path), str(out_path)]
        if q4_doc is not None:
            args.extend(["--q4-doc", str(q4_doc)])
        rc, stdout_data, stderr = run_fcheck(*args)
        file_data = None
        if out_path.exists():
            file_data = json.loads(out_path.read_text(encoding="utf-8"))
        return rc, stdout_data, file_data, stderr, reply_path, out_path

    # ---- Fixture & Schema ----

    def test_valid_reply_fixture_passes_all(self):
        self.assertTrue(VALID_FIXTURE.is_file(), "valid_reply.txt fixture must exist")
        fixture_text = VALID_FIXTURE.read_text(encoding="utf-8")
        self.assertIn("青禾設計", fixture_text)
        self.assertIn("三間會議室", fixture_text)

        out_path = self.tmp_dir / "nested" / "fcheck-valid.json"
        rc, stdout_data, stderr = run_fcheck("check", str(VALID_FIXTURE), str(out_path))
        self.assertEqual(rc, 0, f"Expected exit 0, stderr={stderr}")
        self.assertTrue(out_path.is_file())
        file_data = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(stdout_data, file_data)

        expected_charset = extract_real_q4_charset()
        self.assertEqual(len(expected_charset), 440)

        self.assertEqual(file_data["schema"], "b2f-format-v1")
        self.assertTrue(file_data["pass"])
        self.assertEqual(file_data["reply_sha256"], sha256_bytes(VALID_FIXTURE.read_bytes()))
        self.assertEqual(file_data["q4_doc_sha256"], sha256_bytes(Q4_DOC_PATH.read_bytes()))

        checks = file_data["checks"]
        for key in ("C1", "C2", "C3", "C4", "C5", "C6", "C7"):
            self.assertIn(key, checks)
            self.assertTrue(checks[key]["pass"], f"{key} should pass: {checks[key]}")
            self.assertIsInstance(checks[key]["detail"], str)
            self.assertTrue(checks[key]["detail"])

        self.assertLessEqual(checks["C3"]["char_count"], 120)
        self.assertGreater(checks["C3"]["char_count"], 0)
        self.assertEqual(checks["C4"]["item_count"], 4)
        self.assertEqual(checks["C5"]["item_count"], 3)
        self.assertEqual(checks["C6"]["item_count"], 2)

        c7 = checks["C7"]
        self.assertEqual(c7["hits"], [])
        self.assertEqual(c7["charset_len"], 440)
        self.assertEqual(c7["charset"], expected_charset)
        self.assertEqual(c7["charset_sha256"], sha256_bytes(expected_charset.encode("utf-8")))

        # Verify b2_fcheck.py does not hardcode the 440-char table
        script_src = SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertNotIn(expected_charset[:20], script_src)
        self.assertNotIn(expected_charset[-20:], script_src)

    def test_q4_missing_doc_exits_2(self):
        missing_q4 = self.tmp_dir / "nonexistent_q4.md"
        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=missing_q4)
        self.assertEqual(rc, 2)
        self.assertIsNone(file_data)
        self.assertIn("nonexistent_q4.md", stderr)

    # ---- Q4 Charset Parsing & Tamper Detection ----

    def test_q4_charset_missing_one_char_exits_2(self):
        real_doc = Q4_DOC_PATH.read_text(encoding="utf-8")
        real_cs = extract_real_q4_charset()
        tampered = real_doc.replace(real_cs, real_cs[:-1], 1)
        q4_copy = self.tmp_dir / "q4_short.md"
        q4_copy.write_text(tampered, encoding="utf-8")

        rc, stdout_data, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_copy)
        self.assertEqual(rc, 2, f"Expected exit 2 for 439-char table, got {rc}, stderr={stderr}")
        self.assertIsNone(file_data)
        self.assertIn("440", stderr)
        self.assertIn("439", stderr)

    def test_q4_charset_extra_one_char_exits_2(self):
        real_doc = Q4_DOC_PATH.read_text(encoding="utf-8")
        real_cs = extract_real_q4_charset()
        tampered = real_doc.replace(real_cs, real_cs + "\u9f9f", 1)
        q4_copy = self.tmp_dir / "q4_long.md"
        q4_copy.write_text(tampered, encoding="utf-8")

        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_copy)
        self.assertEqual(rc, 2, f"Expected exit 2 for 441-char table, got {rc}, stderr={stderr}")
        self.assertIsNone(file_data)
        self.assertIn("441", stderr)

    def test_q4_charset_duplicate_char_exits_2(self):
        real_doc = Q4_DOC_PATH.read_text(encoding="utf-8")
        real_cs = extract_real_q4_charset()
        # Replace first char with second char -> length still 440, duplicate introduced
        dup_cs = real_cs[1] + real_cs[1:]
        self.assertEqual(len(dup_cs), 440)
        q4_copy = self.tmp_dir / "q4_dup.md"
        q4_copy.write_text(real_doc.replace(real_cs, dup_cs, 1), encoding="utf-8")

        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_copy)
        self.assertEqual(rc, 2, f"Expected exit 2 for duplicate char, got {rc}, stderr={stderr}")
        self.assertIsNone(file_data)
        self.assertIn("重複", stderr)

    def test_q4_charset_modified_char_big5_or_unsorted_exits_2(self):
        real_doc = Q4_DOC_PATH.read_text(encoding="utf-8")
        real_cs = extract_real_q4_charset()

        # Case 1: replace first char with Big5/ASCII char 'A'
        mod_ascii = "A" + real_cs[1:]
        q4_ascii = self.tmp_dir / "q4_mod_ascii.md"
        q4_ascii.write_text(real_doc.replace(real_cs, mod_ascii, 1), encoding="utf-8")
        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_ascii)
        self.assertEqual(rc, 2)
        self.assertIsNone(file_data)
        self.assertIn("Big5", stderr)

        # Case 2: replace first char with Traditional Chinese char '中' (Big5 & out of order)
        mod_trad = "中" + real_cs[1:]
        q4_trad = self.tmp_dir / "q4_mod_trad.md"
        q4_trad.write_text(real_doc.replace(real_cs, mod_trad, 1), encoding="utf-8")
        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_trad)
        self.assertEqual(rc, 2)
        self.assertIsNone(file_data)
        self.assertTrue("排序" in stderr or "Big5" in stderr, f"Unexpected stderr: {stderr}")

        # Case 3: swap two chars (still 440 unique non-Big5 chars, but breaks Unicode order)
        swapped = real_cs[1] + real_cs[0] + real_cs[2:]
        q4_swap = self.tmp_dir / "q4_swap.md"
        q4_swap.write_text(real_doc.replace(real_cs, swapped, 1), encoding="utf-8")
        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_swap)
        self.assertEqual(rc, 2)
        self.assertIsNone(file_data)
        self.assertIn("排序", stderr)

    def test_q4_charset_missing_codeblock_exits_2(self):
        q4_bad = self.tmp_dir / "q4_noblock.md"
        q4_bad.write_text("# Q4\n\n## 3. 可由程式檢查的格式條件\n沒有程式碼區塊\n", encoding="utf-8")
        rc, _, file_data, stderr, _, _ = self._run_text(build_reply(), q4_doc=q4_bad)
        self.assertEqual(rc, 2)
        self.assertIsNone(file_data)
        self.assertIn("程式碼區塊", stderr)

    def test_q4_charset_single_char_replacement_exits_2(self):
        # Replace U+4E1A ('业') with U+4E1B ('丛'), which preserves 440 chars,
        # uniqueness, strict Unicode order (< U+4E1C '东'), and non-Big5 property;
        # must fail with exit 2 because charset SHA-256 does not match the approved table.
        real_doc = Q4_DOC_PATH.read_text(encoding="utf-8")
        real_cs = extract_real_q4_charset()
        self.assertEqual(real_cs[0], "\u4e1a")
        self.assertEqual(real_cs[1], "\u4e1c")
        alt_cs = "\u4e1b" + real_cs[1:]
        self.assertEqual(len(alt_cs), 440)
        q4_alt = self.tmp_dir / "q4_alt.md"
        q4_alt.write_text(real_doc.replace(real_cs, alt_cs, 1), encoding="utf-8")

        rc, stdout_data, file_data, stderr, _, out_path = self._run_text(
            build_reply(), q4_doc=q4_alt
        )
        self.assertEqual(
            rc, 2, f"Expected exit 2 for single-char replacement, got {rc}, stderr={stderr}"
        )
        self.assertIsNone(stdout_data)
        self.assertIsNone(file_data)
        self.assertFalse(out_path.exists())
        self.assertIn("SHA-256", stderr)
        self.assertIn("不符", stderr)
        self.assertIn(sha256_bytes(alt_cs.encode("utf-8")), stderr)

    def test_q4_charset_parsed_dynamically_not_hardcoded(self):
        expected_charset = extract_real_q4_charset()
        script_src = SCRIPT_PATH.read_text(encoding="utf-8")
        for idx in range(0, len(expected_charset) - 9, 10):
            chunk = expected_charset[idx : idx + 10]
            self.assertNotIn(chunk, script_src)

        q4_empty = self.tmp_dir / "q4_empty.md"
        q4_empty.write_text("", encoding="utf-8")
        rc, _, file_data, stderr, _, out_path = self._run_text(
            build_reply(), q4_doc=q4_empty
        )
        self.assertEqual(rc, 2)
        self.assertIsNone(file_data)
        self.assertFalse(out_path.exists())
        self.assertIn("## 3.", stderr)

    # ---- Strip, CRLF, and Empty Reply ----

    def test_leading_trailing_whitespace_and_crlf_pass(self):
        valid = build_reply().replace("\n", "\r\n")
        padded = "  \r\n\t\r\n" + valid + "\r\n  \t \r\n"
        rc, stdout_data, file_data, stderr, _, _ = self._run_text(padded)
        self.assertEqual(rc, 0, f"stderr={stderr}")
        self.assertEqual(stdout_data, file_data)
        self.assertTrue(file_data["pass"])
        for k in ("C1", "C2", "C3", "C4", "C5", "C6", "C7"):
            self.assertTrue(file_data["checks"][k]["pass"])

    def test_empty_and_whitespace_only_replies_fail_all(self):
        for payload in ("", "   \n\t\r\n\u3000  "):
            with self.subTest(payload=repr(payload)):
                rc, stdout_data, file_data, _, _, _ = self._run_text(payload)
                self.assertEqual(rc, 1)
                self.assertEqual(stdout_data, file_data)
                self.assertFalse(file_data["pass"])
                for k in ("C1", "C2", "C3", "C4", "C5", "C6", "C7"):
                    self.assertFalse(
                        file_data["checks"][k]["pass"],
                        f"{k} should be False for empty reply",
                    )
                self.assertEqual(file_data["checks"]["C7"]["charset_len"], 440)

    # ---- C1 ----

    def test_c1_preamble_fails(self):
        text = "以下是整理後的需求摘要：\n" + build_reply()
        rc, _, data, _, _, _ = self._run_text(text)
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        self.assertFalse(data["checks"]["C1"]["pass"])
        for k in ("C2", "C3", "C4", "C5", "C6", "C7"):
            self.assertTrue(data["checks"][k]["pass"], f"{k} should still pass")

    # ---- C2 ----

    def test_c2_missing_heading(self):
        text = "\n".join([
            "## 需求摘要",
            "青禾設計行政組需要三間會議室預約工具。",
            "",
            "## 功能需求",
            "- 項目一。",
            "- 項目二。",
            "- 項目三。",
            "",
            "## 待釐清問題",
            "- 問題一？",
            "- 問題二？",
        ])
        rc, _, data, _, _, _ = self._run_text(text)
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        self.assertFalse(data["checks"]["C2"]["pass"])
        self.assertFalse(data["checks"]["C5"]["pass"])

    def test_c2_swapped_order(self):
        text = "\n".join([
            "## 需求摘要",
            "青禾設計行政組需要三間會議室預約工具。",
            "",
            "## 限制與條件",
            "- 預算有限。",
            "",
            "## 功能需求",
            "- 項目一。",
            "- 項目二。",
            "- 項目三。",
            "",
            "## 待釐清問題",
            "- 問題一？",
            "- 問題二？",
        ])
        rc, _, data, _, _, _ = self._run_text(text)
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        self.assertTrue(data["checks"]["C1"]["pass"])
        self.assertFalse(data["checks"]["C2"]["pass"])
        for k in ("C3", "C4", "C5", "C6", "C7"):
            self.assertTrue(data["checks"][k]["pass"])

    def test_c2_extra_heading(self):
        text = build_reply() + "\n## 備註\n- 額外說明。\n"
        rc, _, data, _, _, _ = self._run_text(text)
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        self.assertFalse(data["checks"]["C2"]["pass"])

    def test_c2_duplicate_heading(self):
        text = build_reply() + "\n## 需求摘要\n重複摘要。\n"
        rc, _, data, _, _, _ = self._run_text(text)
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        self.assertFalse(data["checks"]["C2"]["pass"])
        self.assertFalse(data["checks"]["C3"]["pass"])

    def test_blank_lines_inside_sections_ignored(self):
        text = "\n".join([
            "## 需求摘要",
            "",
            "青禾設計行政組需要三間會議室預約工具。",
            "   ",
            "## 功能需求",
            "",
            "- 功能一。",
            "",
            "- 功能二。",
            "  ",
            "- 功能三。",
            "",
            "## 限制與條件",
            "",
            "- 限制一。",
            "",
            "## 待釐清問題",
            "",
            "- 問題一？",
            "",
            "- 問題二？",
        ])
        rc, _, data, stderr, _, _ = self._run_text(text)
        self.assertEqual(rc, 0, f"stderr={stderr}")
        self.assertTrue(data["pass"])
        self.assertEqual(data["checks"]["C4"]["item_count"], 3)
        self.assertEqual(data["checks"]["C5"]["item_count"], 1)
        self.assertEqual(data["checks"]["C6"]["item_count"], 2)

    # ---- C3 ----

    def test_c3_120_chars_with_punctuation_and_spaces_passes(self):
        # 115 Chinese chars + 5 punctuation = 120 non-whitespace chars, plus spaces/tabs/full-width spaces
        summary = "青" * 50 + "，" + " " + "禾" * 50 + "、" + "\t" + "設" * 15 + "\u3000" + "（。）"
        non_ws = "".join(c for c in summary if not c.isspace())
        self.assertEqual(len(non_ws), 120)
        self.assertGreater(len(summary), 120)

        rc, _, data, _, _, _ = self._run_text(build_reply(summary=summary))
        self.assertEqual(rc, 0)
        self.assertTrue(data["pass"])
        self.assertTrue(data["checks"]["C3"]["pass"])
        self.assertEqual(data["checks"]["C3"]["char_count"], 120)

    def test_c3_121_chars_fails(self):
        summary = "青" * 120 + "。"
        self.assertEqual(len(summary), 121)
        rc, _, data, _, _, _ = self._run_text(build_reply(summary=summary))
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        self.assertFalse(data["checks"]["C3"]["pass"])
        self.assertEqual(data["checks"]["C3"]["char_count"], 121)
        for k in ("C1", "C2", "C4", "C5", "C6", "C7"):
            self.assertTrue(data["checks"][k]["pass"])

    def test_c3_multiple_lines_fails(self):
        rc, _, data, _, _, _ = self._run_text(build_reply(summary="第一行摘要。\n第二行摘要。"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["C3"]["pass"])

    def test_c3_bullet_prefix_fails(self):
        rc, _, data, _, _, _ = self._run_text(build_reply(summary="- 以條列開頭的摘要。"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["C3"]["pass"])

    def test_c3_empty_section_fails(self):
        rc, _, data, _, _, _ = self._run_text(build_reply(summary=""))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["C3"]["pass"])
        self.assertEqual(data["checks"]["C3"]["char_count"], 0)

    # ---- C4 ----

    def test_c4_item_count_boundaries(self):
        for count, should_pass in ((2, False), (3, True), (6, True), (7, False)):
            with self.subTest(count=count):
                items = [f"- 功能項目 {i}。" for i in range(1, count + 1)]
                rc, _, data, _, _, _ = self._run_text(build_reply(func_items=items))
                self.assertEqual(rc, 0 if should_pass else 1)
                self.assertEqual(data["checks"]["C4"]["pass"], should_pass)
                self.assertEqual(data["checks"]["C4"]["item_count"], count)

    def test_c4_missing_dash_prefix_fails(self):
        items = ["- 功能一。", "功能二缺少前綴。", "- 功能三。"]
        rc, _, data, _, _, _ = self._run_text(build_reply(func_items=items))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["C4"]["pass"])
        self.assertEqual(data["checks"]["C4"]["item_count"], 3)

    # ---- C5 ----

    def test_c5_item_count_boundaries(self):
        for count, should_pass in ((0, False), (1, True), (4, True), (5, False)):
            with self.subTest(count=count):
                items = [f"- 限制項目 {i}。" for i in range(1, count + 1)]
                rc, _, data, _, _, _ = self._run_text(build_reply(constraint_items=items))
                self.assertEqual(rc, 0 if should_pass else 1)
                self.assertEqual(data["checks"]["C5"]["pass"], should_pass)
                self.assertEqual(data["checks"]["C5"]["item_count"], count)

    def test_c5_missing_dash_prefix_fails(self):
        items = ["- 限制一。", "-限制二無空白。"]
        rc, _, data, _, _, _ = self._run_text(build_reply(constraint_items=items))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["C5"]["pass"])

    # ---- C6 ----

    def test_c6_item_count_boundaries(self):
        for count, should_pass in ((1, False), (2, True), (4, True), (5, False)):
            with self.subTest(count=count):
                items = [f"- 待釐清問題 {i}？" for i in range(1, count + 1)]
                rc, _, data, _, _, _ = self._run_text(build_reply(question_items=items))
                self.assertEqual(rc, 0 if should_pass else 1)
                self.assertEqual(data["checks"]["C6"]["pass"], should_pass)
                self.assertEqual(data["checks"]["C6"]["item_count"], count)

    def test_c6_missing_or_halfwidth_question_mark_or_trailing_space_fails(self):
        bad_cases = [
            ["- 報到方式如何執行。", "- 是否支援手機？"],
            ["- 報到方式如何執行?", "- 是否支援手機？"],
            ["- 報到方式如何執行？ ", "- 是否支援手機？"],
            ["報到方式如何執行？", "- 是否支援手機？"],
        ]
        for items in bad_cases:
            with self.subTest(items=items):
                rc, _, data, _, _, _ = self._run_text(build_reply(question_items=items))
                self.assertEqual(rc, 1)
                self.assertFalse(data["checks"]["C6"]["pass"])

    # ---- C7 ----

    def test_c7_single_hit_fails_only_c7_and_overall(self):
        # '业' is the first char in the 440 charset; put it on line 2 at known col
        summary = "青禾設計业預約工具。"  # line 2, col 5 (1-based: 青1 禾2 設3 計4 业5)
        rc, stdout_data, file_data, _, _, _ = self._run_text(build_reply(summary=summary))
        self.assertEqual(rc, 1)
        self.assertEqual(stdout_data, file_data)
        self.assertFalse(file_data["pass"])
        for k in ("C1", "C2", "C3", "C4", "C5", "C6"):
            self.assertTrue(file_data["checks"][k]["pass"], f"{k} should pass")
        c7 = file_data["checks"]["C7"]
        self.assertFalse(c7["pass"])
        self.assertEqual(len(c7["hits"]), 1)
        hit = c7["hits"][0]
        self.assertEqual(hit["char"], "业")
        self.assertEqual(hit["line"], 2)
        self.assertEqual(hit["col"], 5)
        self.assertEqual(c7["charset_len"], 440)
        self.assertEqual(len(c7["charset"]), 440)

    def test_c7_multiple_hits_records_all_positions(self):
        text = build_reply(
            summary="青业东业工具。",  # line 2: 业@2, 东@3, 业@4
            question_items=[
                "- 報到方式如何處理？",
                "- 是否支援龙手機？",  # line 17: '-'1 ' '2 '是'3 '否'4 '支'5 '援'6 '龙'7
            ],
        )
        rc, _, data, _, _, _ = self._run_text(text)
        self.assertEqual(rc, 1)
        self.assertFalse(data["pass"])
        for k in ("C1", "C2", "C3", "C4", "C5", "C6"):
            self.assertTrue(data["checks"][k]["pass"])
        hits = data["checks"]["C7"]["hits"]
        self.assertEqual([(h["char"], h["line"], h["col"]) for h in hits], [
            ("业", 2, 2),
            ("东", 2, 3),
            ("业", 2, 4),
            ("龙", 17, 7),
        ])

    # ---- CLI Argument / IO Errors ----

    def test_cli_missing_reply_file_exits_2(self):
        out_path = self.tmp_dir / "out.json"
        rc, _, stderr = run_fcheck("check", str(self.tmp_dir / "missing.txt"), str(out_path))
        self.assertEqual(rc, 2)
        self.assertFalse(out_path.exists())
        self.assertIn("missing.txt", stderr)

    def test_cli_invalid_utf8_reply_exits_2(self):
        bad_reply = self.tmp_dir / "bad_utf8.txt"
        bad_reply.write_bytes(b"\xff\xfe\xfd")
        out_path = self.tmp_dir / "out.json"
        rc, _, stderr = run_fcheck("check", str(bad_reply), str(out_path))
        self.assertEqual(rc, 2)
        self.assertFalse(out_path.exists())
        self.assertIn("UTF-8", stderr)

    def test_cli_bad_args_exits_2(self):
        rc, _, stderr = run_fcheck()
        self.assertEqual(rc, 2)
        self.assertIn("usage:", stderr)
        rc2, _, stderr2 = run_fcheck("unknown-cmd")
        self.assertEqual(rc2, 2)
        self.assertIn("usage:", stderr2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
