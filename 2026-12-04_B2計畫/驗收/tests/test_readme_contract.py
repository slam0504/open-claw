#!/usr/bin/env python3
"""README.md 契約測試（BDD -> TDD）。

以檔案內容斷言檢查 README.md 的狀態聲明、安裝指令、測試路徑分流、
未追蹤設定材料清單、node:sqlite 檢查指令與 17 套離線回歸說明。

Usage:
  /opt/homebrew/bin/python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/驗收/tests -p 'test_readme_contract.py' -v
"""
# @bdd-scenario: UC-5
# @bdd-scenario: UC-6
import pathlib
import re
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ACCEPT_DIR = HERE.parent
PLAN_DIR = ACCEPT_DIR.parent
REPO_ROOT = PLAN_DIR.parent
README_PATH = REPO_ROOT / "README.md"


class TestReadmeContract(unittest.TestCase):
    """驗證 README.md 符合 M7 契約要求。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.content = README_PATH.read_text(encoding="utf-8")

    def test_status_declaration_without_user_signoff_claim(self) -> None:
        """首頁應明確聲明已完成指定 Mac 自動化驗收且內容另由使用者驗收。"""
        self.assertIn("已在指定 Mac 完成 B2 自動化驗收，內容另由使用者驗收", self.content)
        self.assertNotIn("已與使用者確認", self.content)

    def test_install_command_preserves_repo_root(self) -> None:
        """安裝步驟應使用子 shell，不可殘留斷開的兩行 cd + npm ci。"""
        self.assertIn("(cd 2026-12-04_B2計畫/ui-driver && npm ci)", self.content)
        broken_pattern = re.compile(
            r"^\s*cd\s+2026-12-04_B2計畫/ui-driver\s*\n\s*npm\s+ci\s*$",
            re.MULTILINE,
        )
        self.assertIsNone(
            broken_pattern.search(self.content),
            "README.md 仍包含會改變 shell 工作目錄的兩行式 cd + npm ci",
        )

    def test_clean_copy_and_historical_replay_paths_split(self) -> None:
        """測試說明應明確拆分為新環境乾淨副本與歷史重驗兩條路徑。"""
        self.assertRegex(self.content, r"新環境.*乾淨副本|乾淨副本驗證")
        self.assertIn("verify_clean_copy.sh", self.content)
        self.assertIn("--tracked-only", self.content)
        self.assertIn("run_all_offline.sh", self.content)

        self.assertIn("歷史重驗", self.content)
        self.assertIn("check_all_ac.py", self.content)
        self.assertIn("--strict-final", self.content)
        self.assertIn("summarize_offline.py", self.content)

    def test_offline_suite_count_updated_to_17(self) -> None:
        """現行 run_all_offline.sh 說明應更新為 17 套與總計 17 項。"""
        self.assertIn("17 套", self.content)
        self.assertIn("總計：17 項，通過：17，失敗：0，all_ok=True", self.content)
        self.assertNotRegex(self.content, r"全部\s*14\s*套|一鍵\s*14\s*套")

    def test_untracked_config_materials_and_node_sqlite_check(self) -> None:
        """應列出真實 R/F 所需未追蹤設定材料與 node:sqlite 可用性檢查指令。"""
        for needle in (
            "B2_R_AUTH",
            "B2_F_AUTH",
            "config-template.json",
            "官方doctor.json",
            "OrbStack",
            "qwen3.6:35b-mlx",
            "node:sqlite",
            "DatabaseSync",
            "{ ok: 1 }",
        ):
            self.assertIn(needle, self.content)


if __name__ == "__main__":
    unittest.main()
