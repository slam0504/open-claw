# OpenClaw B2 自動化串接與驗收流程

本倉庫收錄已定案並通過全套自動化驗收的 OpenClaw B2 實作流程、診斷工具、離線／端到端測試套件與驗收規格（核心目錄位於 [`2026-12-04_B2計畫/`](2026-12-04_B2計畫/)）。

## 驗證架構摘要

- **執行鏈路**：OpenClaw Gateway（Docker 隔離容器）→ Control UI（`webchat`）→ 官方 `/acp spawn claude --bind here` → Claude Code harness → 本機 Ollama（`qwen3.6:35b-mlx`）。
- **主工作階段初始化（S2 方案）**：容器啟動並確認 Gateway 就緒後，以官方 `openclaw gateway call sessions.create --params '{"key":"agent:probe:main"}' --json` 初始化主工作階段，同時維持 UI 驅動嚴格的 `afterUser` 關聯防護。
- **雙階段授權與資源隔離**：
  - **R 階段（失敗路徑演練）**：`B2_R_AUTH`（5 檔雜湊鎖定），涵蓋 R0–R5、Gateway trajectory 匯出與全文核對（`R4-reply`）、刻意失敗與 7 步資源清理。
  - **F 階段（Q4 v3 正式任務）**：獨立 `B2_F_AUTH`（`"stage": "F"`，8 檔雜湊鎖定），涵蓋 Q4 任務自動送件、C1–C7 格式與動態 440 字表檢查（`F階段/b2_fcheck.py`）、F3 證據匯出（Gateway trajectory、SQLite、Claude jsonl、程序樹、Gateway/Ollama log）、F4 Control UI `webchat` `/acp close` 程序回收（`F階段/b2_f4_close.mjs`）與 7 步零殘留清理。

## 目錄結構

```text
2026-12-04_B2計畫/
├── b2.sh                         # B2 R / F 主執行腳本（含 R0–R5、F0–F5 與 7 步清理）
├── b2_tools.py                   # 授權檢核、帳冊管理、正規化比對、遮蔽與 token 掃描工具
├── 清理保護最小測試/
│   └── b2_cleanup_lib.zsh        # 共用 trap／程序群組／埠／容器清理保護函式庫與測試
├── ui-driver/
│   ├── b2_ui_driver.mjs          # Playwright Control UI 驅動程式（spawn、送件、讀回、token 檢查）
│   ├── fake-ui/fake_gateway.mjs  # 離線假 Gateway（供 driver／probe／b2／e2e 測試共用）
│   └── run_driver_tests.py       # UI 驅動自動化測試套件（64 項）
├── F階段/
│   ├── b2_fcheck.py              # C1–C7 格式與 Q4 動態 440 字表檢查器
│   ├── b2_f4_close.mjs           # F4 Control UI webchat `/acp close` 驅動
│   └── tests/                    # `test_fcheck.py`（33 項）與 `test_f4_close.py`（8 項）
├── b2離線測試/                   # `b2.sh` 與 `b2_tools.py` 離線情境測試（127 項 + 變異驗證）
├── 端到端離線測試/               # R→F 全串接與失敗路徑離線 E2E 測試（6 情境 / 85 檢查）
├── 診斷/                         # 首則使用者訊息保存診斷 v3 工具、判讀器與離線測試
├── 驗收/
│   ├── run_all_offline.sh        # 一鍵 14 套離線全回歸腳本（支援 `--compare` 一致性比對）
│   ├── check_clean_env.py        # 殘留程序／連接埠／容器與受保護資源比對工具
│   ├── check_diag_runs.py        # 診斷 v3 批次驗收器
│   ├── check_r_run.py            # 真實 R 演練獨立重驗腳本
│   ├── check_f_run.py            # 真實 F 任務獨立重驗腳本
│   ├── check_all_ac.py           # AC-1–AC-6 全案驗收矩陣檢查腳本
│   └── tests/                    # 各驗收工具單元測試
├── B2_計畫草案.md                # B2 整體計畫規格
├── B2_階段二修訂設計.md          # S2 主工作階段初始化與 F 獨立授權修訂設計
├── R3自動化_設計草案.md          # Control UI 自動化設計規格
├── 診斷計畫_首則使用者訊息保存_v3.md
├── Q4_第一筆任務草稿.md          # F 階段正式任務規格（v3，含固定 440 字表）
└── B2_F驗收報告.md               # 真實 F 正式任務驗收報告（自動化全項通過＋人工驗收通過）
```

## 快速執行離線全回歸

前置需求：macOS、Python 3.15（含 `compression.zstd`，建議將 `/opt/homebrew/bin` 置於 `PATH` 最前）、Node.js 24+、Google Chrome，並於 `2026-12-04_B2計畫/ui-driver/` 安裝依賴（`npm ci`）。

```zsh
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONDONTWRITEBYTECODE=1

# 一鍵執行全部 14 套語法、單元、驅動、離線與端到端測試
zsh 2026-12-04_B2計畫/驗收/run_all_offline.sh

# 執行驗收工具單元測試
python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/驗收/tests -p 'test_*.py' -v
```
