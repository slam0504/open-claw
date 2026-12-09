# OpenClaw B2 自動化串接與驗收流程 (open-claw)

提供開發者自動化驗證 OpenClaw Gateway、Control UI 與本機 Ollama 模型串接的測試與驗收流程。

狀態：已完成

## 功能

- [x] 自動預檢本機環境、隔離啟動 Docker 容器與本機 Ollama 服務，並以官方 `sessions.create` 初始化主工作階段
- [x] 透過 Playwright 驅動無視窗 Google Chrome 在 Control UI 完成 ACP spawn、任務送件與回覆讀回
- [x] 執行 R 階段失敗路徑演練與 F 階段正式任務（Q4 v3），以雙階段雜湊鎖定與獨立帳冊控管執行額度
- [x] 驗證回覆格式 C1–C7 與動態 440 字表檢查，並匯出 Gateway trajectory、SQLite、Claude 對話紀錄與程序樹
- [x] 透過 Control UI `webchat` 執行 `/acp close` 回收容器內程序，並以 7 步清理保護確保零殘留與零 token 外洩
- [x] 提供一鍵 14 套離線全回歸、端到端替身串接測試與 AC-1–AC-6 自動化驗收工具

已知限制：真實執行 `b2.sh R` 與 `b2.sh F` 僅針對 macOS 本機環境（需安裝 Docker、Google Chrome 與 Ollama `qwen3.6:35b-mlx`），且執行前須備妥已核准之批次授權 JSON 檔。

## 使用技術

- Zsh（主流程 `b2.sh`、診斷腳本 `b2_diag.sh` 與清理保護函式庫 `b2_cleanup_lib.zsh`）
- Python 3（標準庫工具 `b2_tools.py`、格式檢核、離線／端到端測試與驗收腳本）
- Node.js 20 以上（ES Modules；Control UI 驅動、F4 關閉驅動、SQLite 查詢與離線假 Gateway）
- playwright-core 1（鎖定於 `2026-12-04_B2計畫/ui-driver/package.json`，操作本機無視窗 Google Chrome）
- Docker（隔離啟動 OpenClaw Gateway 容器）
- Ollama 0.40（提供本機 `qwen3.6:35b-mlx` 模型與 Anthropic Messages 相容層）

## 安裝與執行

### 環境需求

- macOS（含 `/bin/zsh`）
- Node.js 20 以上（實機驗證環境為 Node.js 26）與 npm 11
- Python 3.15（需標準庫 `compression.zstd`，建議將 `/opt/homebrew/bin` 置於 `PATH` 最前）
- Google Chrome（供 `playwright-core` 啟動無視窗瀏覽器）
- Docker（僅真實執行 R／F 或環境完整性檢核時需要）
- Ollama 0.40.18 以上與模型 `qwen3.6:35b-mlx`（僅真實執行 R／F 或診斷時需要）

### 安裝步驟

```bash
git clone https://github.com/slam0504/open-claw.git
cd open-claw
cd 2026-12-04_B2計畫/ui-driver
npm ci
```

執行完成且沒有錯誤訊息、產生 `2026-12-04_B2計畫/ui-driver/node_modules/` 即表示依賴安裝完成。

### 執行測試

1. 執行全部 14 套離線語法、單元、驅動、離線情境與端到端測試：

```bash
zsh 2026-12-04_B2計畫/驗收/run_all_offline.sh
```

終端機最後印出 `總計：14 項，通過：14，失敗：0，all_ok=True` 即表示全部離線套件通過。

2. 執行驗收腳本單元測試：

```bash
python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/驗收/tests -p 'test_*.py' -v
```

3. 執行真實 R 演練或 F 正式任務（須先透過 `b2_tools.py auth-draft` 產出授權草稿並完成人工核准）：

```bash
B2_EXECUTOR=agent B2_R_AUTH=path/to/r-auth.json zsh 2026-12-04_B2計畫/b2.sh R
```

```bash
B2_EXECUTOR=agent B2_F_AUTH=path/to/f-auth.json zsh 2026-12-04_B2計畫/b2.sh F
```

## 環境變數

| 名稱 | 必填 | 用途 | 去哪裡拿 |
| ---- | ---- | ---- | ---- |
| `B2_R_AUTH` | 執行 `b2.sh R` 時必填 | 指定 R 階段批次授權 JSON 檔路徑（5 檔雜湊鎖定） | 以 `2026-12-04_B2計畫/b2_tools.py auth-draft` 產生草稿並由核准人填寫核准欄位 |
| `B2_F_AUTH` | 執行 `b2.sh F` 時必填 | 指定 F 階段批次授權 JSON 檔路徑（8 檔雜湊鎖定，`stage` 為 `F`） | 以 `2026-12-04_B2計畫/b2_tools.py auth-draft` 產生 F 階段草稿並完成核准 |
| `B2_EXECUTOR` | 執行 `b2.sh R`／`F` 時必填 | 宣告執行者身分（`agent` 或 `user`），須與授權檔一致 | 對應授權檔中的 `executor` 欄位設定 |
| `B2_OFFLINE_OUT_JSON` | 否 | 覆寫 `run_all_offline.sh` 離線全回歸摘要 JSON 輸出路徑 | 自行指定輸出檔案路徑，預設寫入 `.scratch/b2-final/offline-all-summary.json` |
| `B2_F4_TEST_CHROME` | 否 | 設為 `1` 時於 `F階段/tests/test_f4_close.py` 啟用實機無視窗 Chrome 測試 | 執行測試時於命令列環境變數指定（`run_all_offline.sh` 預設啟用） |

## 資料夾結構

```text
open-claw/
├── README.md                     專案說明與驗證入口
├── LICENSE                       MIT 授權條款
└── 2026-12-04_B2計畫/            B2 串接、測試、診斷與驗收主目錄
    ├── b2.sh                     R／F 階段主執行腳本與 7 步清理
    ├── b2_tools.py               授權檢核、帳冊、回覆比對與 token 掃描工具
    ├── F階段/                    C1–C7 格式檢核（b2_fcheck.py）、F4 /acp close 驅動與測試
    ├── ui-driver/                Playwright Control UI 驅動、假 Gateway 與 64 項測試
    ├── 清理保護最小測試/          共用清理保護函式庫（b2_cleanup_lib.zsh）與測試
    ├── b2離線測試/               b2.sh 與 b2_tools.py 127 項離線情境與變異測試
    ├── 端到端離線測試/            R→F 端到端離線串接測試（6 情境／85 檢查）
    ├── 診斷/                     首則使用者訊息保存診斷 v3 工具、判讀器與測試
    └── 驗收/                     一鍵 14 套全回歸與 AC-1–AC-6 自動化驗收工具
```

主要規格與驗收報告：

- [B2 計畫草案](2026-12-04_B2計畫/B2_計畫草案.md)
- [B2 階段二修訂設計](2026-12-04_B2計畫/B2_階段二修訂設計.md)
- [R3 自動化設計草案](2026-12-04_B2計畫/R3自動化_設計草案.md)
- [診斷計畫 v3](2026-12-04_B2計畫/診斷計畫_首則使用者訊息保存_v3.md)
- [Q4 第一筆任務草稿（v3）](2026-12-04_B2計畫/Q4_第一筆任務草稿.md)
- [B2 F 正式任務驗收報告](2026-12-04_B2計畫/B2_F驗收報告.md)

## 作者與聯絡

slam0504｜[GitHub Issues](https://github.com/slam0504/open-claw/issues)

## 授權

本專案採用 [MIT 授權條款](LICENSE)。
