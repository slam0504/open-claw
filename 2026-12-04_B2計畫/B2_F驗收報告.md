# B2 F 正式任務驗收報告（Q4 v3）

- **產出日期**：2026-12-09
- **通過之正式執行**：`F-20261209-172844`（批次 `b2f-batch-20261209-02`，序號 3/3）
- **授權檔**：`2026-12-04_B2計畫/批次授權_申請_b2f-batch-20261209-02.json`（SHA-256 `fd95ee6ed9eb07a08d783bba0f6f3cf86fd1642f5670e22611530fceb9a4b1a7`，8 檔鎖定）
- **任務規格**：`2026-12-04_B2計畫/Q4_第一筆任務草稿.md`（v3，SHA-256 `0a5b1d82832c1b0546b20ab606e44faaea143b62b828c086051e28605e1e0c4c`；送件任務文字 611 字元 SHA-256 `f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5`）
- **環境指紋**：`18a78ba3a8924da1`（Node `v26.14.0`、Chrome `158.0.8127.108`、`playwright-core` `1.65.2`、Ollama 實機 `0.40.21` ≥ 最低 `0.40.18`、模型 `qwen3.6:35b-mlx`、Docker 映像 `sha256:dd75e854...ab7442`）
- **自動化驗收工具**：`2026-12-04_B2計畫/驗收/check_f_run.py`（對 `F-20261209-172844` 獨立重驗 `b2_fcheck`、`check_gateway_reply`、`check_f_close` 全項通過，`ok=true, problems=[]`，結果見 `.scratch/b2-final/m8-runs-02/check_f_run.json`；`test_check_f_run.py` 10/10 通過）

---

## 一、總執行次數與歷次完整紀錄（全部保留，未刪改）

本次 M8 跨兩個獨立 F 批次共執行 **4 次**真實 `b2.sh F`，4 次皆完成 7 步資源清理（`cleanup_failed=0`、零 token 外洩、`clean`/`protected` 均通過），各次結果如下：

| 總序 | 批次 ID（序號） | Run ID | 原始／最終退出碼 | 串接 | 格式（C1–C7） | 證據保存 | 清理（含 F4 回收） | 整體判定與說明 |
|---:|---|---|---:|---|---|---|---|---|
| 1 | `b2f-batch-20261209-01`（1/3） | `F-20261209-154118` | `1 / 1` | 通過 | 不通過（C4=7 行，上限 6） | 通過 | 不通過（F4 CLI `chat.send` 遭拒；7 步清理 `cleanup_failed=0`） | 不通過。揭露 CLI `chat.send` 缺 `operator.admin` 權限；依使用者 15:48 核准方案 A 改由 `F階段/b2_f4_close.mjs`（Control UI `webchat`）並通過全回歸與 Codex 審計（`audit-m8-f4-rev-r2.md`）後另發 `-02` 批次。 |
| 2 | `b2f-batch-20261209-02`（1/3） | `F-20261209-170134` | `1 / 1` | 通過 | 不通過（C4=7 行，上限 6） | 通過 | **通過**（F4 3.2s 回收零殘留；`cleanup_failed=0`） | 不通過（僅模型隨機輸出 C4 超限 1 行）。使用者 17:24 核准動用同批次剩餘額度重跑。 |
| 3 | `b2f-batch-20261209-02`（2/3） | `F-20261209-172553` | `1 / 1` | 通過 | 不通過（C4=7 行，上限 6） | 通過 | **通過**（F4 回收零殘留；`cleanup_failed=0`） | 不通過（僅模型隨機輸出 C4 超限 1 行）。核對停止條件皆未觸發後執行第 3/3 次。 |
| 4 | `b2f-batch-20261209-02`（3/3） | **`F-20261209-172844`** | **`0 / 0`** | **通過** | **通過（C1–C7 全過）** | **通過** | **通過（F4 3.06s 回收零殘留；`cleanup_failed=0`）** | **通過（程式自動化驗收全項通過；內容 1–8 待使用者人工驗收）**。 |

---

## 二、正式任務 `F-20261209-172844` 四項自動化驗收結果

依據 `.scratch/b2/runs/F-20261209-172844/summary.json`、`steps.jsonl`、`cleanup-report.jsonl` 與 `.scratch/b2-final/m8-runs-02/check_f_run.json`（獨立重驗 `ok=true`）：

### 1. 串接：**通過**
- `F-auth`、`F0`、`F1-ollama`、`F1-container`、`F2`、`F3-reply` 全部 `ok=true`。
- 容器 `56b5616682d4` 啟動並通過 `doctor` 基準比對，透過 `sessions.create` 初始化主工作階段 `agent:probe:main`（見 `evidence/F1-session-create-check.json`）。
- 瀏覽器程式於 Control UI 完成 `/acp spawn claude --bind here`（ACP key `agent:probe:acp:ab112bc9-f04e-45a8-9dd0-47efb551819f`）並送出 Q4 v3 原文（`task_sha256` 吻合 `f70772c2...eb9b5`）。
- Ollama `/v1/messages` 成功請求計數由 1 增為 3；第 1 次讀回之 Claude Code 工作階段紀錄（`5b8208d5-f23b-4101-8fd4-fcafb4e09b07.jsonl`）與送件端 `reply.txt` 核對相符。
- `F3-reply`（並經 `check_f_run.py` 獨立重跑 `b2_tools.check_gateway_reply`）：工作階段 key 與頁面及匯出 manifest 一致，送件端回覆與 Gateway trajectory 匯出之 assistant 回覆**正規化後全文相同**（`normalized_equal=true, problems=[]`）。

### 2. 格式（C1–C7 自動檢查）：**通過**
- 證據檔：`.scratch/b2/runs/F-20261209-172844/evidence/F2-format.json`（並經 `check_f_run.py` 獨立重跑 `F階段/b2_fcheck.py` 驗證一致）：
  - **C1**：通過 — 第一行為 `## 需求摘要`。
  - **C2**：通過 — 四個二級標題文字與順序皆正確（`## 需求摘要`、`## 功能需求`、`## 限制與條件`、`## 待釐清問題`）。
  - **C3**：通過 — 「需求摘要」為單行非條列文字，共 **91 字元**（上限 120）。
  - **C4**：通過 — 「功能需求」共 **6 行**（規定 3–6 行），皆以 `- ` 開頭。
  - **C5**：通過 — 「限制與條件」共 **3 行**（規定 1–4 行），皆以 `- ` 開頭。
  - **C6**：通過 — 「待釐清問題」共 **3 行**（規定 2–4 行），皆以 `- ` 開頭且皆以全形 `？` 結尾。
  - **C7**：通過 — 動態解析 `Q4_第一筆任務草稿.md` 第 3 節固定 440 字表（`charset_len=440`，`charset_sha256=4f45712360bade79cd35bd32e3660b7577e3e18e20429a450e012cbfb9bb6180`），**命中 `hits=[]`（0 字元）**。
  - 回覆 SHA-256：`11f5588e9b2f26e7286acdb84cbe53851020181b7ac6475baa534ef65231cca9`。

### 3. 證據保存：**通過**
- 嚴格於 F4 `/acp close` 之前完成以下全部證據保存與內容驗證（位於 `.scratch/b2/runs/F-20261209-172844/evidence/F3/`）：
  - **Gateway 工作階段紀錄（方法 1 `export-trajectory`）**：`m1-trajectory/trajectory-exports/openclaw-trajectory-f11b408d-2026-12-09T09-30-51/`（3 檔讀回雜湊全符、全文比對通過）。
  - **SQLite（方法 2 候選證據，不計入判定）**：`m2-sqlite/`（3 檔讀回雜湊全符、`integrity=ok`）。
  - **Claude Code 對話紀錄（方法 3 `claude-jsonl`）**：`m3-claude-jsonl/projects/-tmp-lab-work/5b8208d5-f23b-4101-8fd4-fcafb4e09b07.jsonl`（讀回雜湊全符、全文比對通過）。
  - **容器活體程序樹**：`process-tree.txt`（非空）。
  - **Gateway 日誌**：`gateway.log`（非空，含 `reply hot path timings channel=webchat ... outcome=completed`）。
  - **Ollama 模型服務日誌**：`ollama.log`（非空）。
  - **Token 掃描與遮蔽**：F2、F4 `scan-token` 與清理階段 `mask`（共掃描 103 檔）皆為 0 命中、0 無法處理項目。

### 4. 清理（含 F4 `/acp close` 回收與 7 步資源清理）：**通過**
- **F4 `/acp close` 與容器內程序回收**：
  - 透過 `F階段/b2_f4_close.mjs` 於 Control UI（`webchat`）送出 `/acp close`，耗時 **3,060 ms**，Gateway 明確回覆：`✅ Closed ACP session agent:probe:acp:ab112bc9-f04e-45a8-9dd0-47efb551819f. Removed 1 binding.`（見 `evidence/F4-acp-close.json`）。
  - 關閉後立即執行 `docker top`（`top_rc=0`）與容器內 `/proc` 掃描（`proc_rc=0`），`evidence/F4-close-check.json`（並經 `check_f_run.py` 獨立重跑 `b2_tools.check_f_close`）確認：`no_claude_procs=true`、`no_acpx_procs=true`、`no_zombie_procs=true`、`problems=[]`。
- **F5 與 7 步 EXIT 資源清理**：
  - `cleanup-report.jsonl` 共 17 列全部 `ok=true`（涵蓋 `browser`、`f4-browser`、`diag`、`container`、`watchdog`、`pid`、`mask`、`token`、`procs`、`port 11439`、`port 18960`、`container-final`、`exit` `orig=0 final=0 cleanup_failed=0`、`auth-close` `verdict=通過, stop_batch=null`）。
  - 事後執行 `check_clean_env.py clean`（`.scratch/b2-final/m8-runs-02/clean.json`）與 `check_clean_env.py protected --baseline .scratch/b2-final/protected-baseline.json`（`.scratch/b2-final/m8-runs-02/protected.json`）皆回傳 **`ok: true, diffs: []`**（無殘留模型程序／Chrome／監聽埠，受保護容器 `flamboyant_cerf`、既有 4 個 R 歷史目錄與 `-02`/`-03` 帳冊零漂移）。

---

## 三、待使用者人工驗收之回覆原文

以下逐字轉錄自 `.scratch/b2/runs/F-20261209-172844/evidence/F2-ui/reply.txt`（未做任何編修）：

```markdown
## 需求摘要
青禾設計行政組欲開發會議室預約系統，提供三間會議室的線上時段查詢與預約功能，包含自動提醒、逾時釋放機制及月度使用率報表。預算有限且需下個月底前完成試用版，另設有主管會議固定時段保護。

## 功能需求
- 同仁可在電腦端查看三間會議室一週內的可用時段
- 同仁可直接點選時段進行預約，並填寫會議主題與人數
- 開會前十五分鐘自動發送提醒給預約者
- 會議開始後十分鐘無人報到則自動釋該時段
- 行政組可檢視每個月各間會議室的使用率
- 使用率資料需可匯出為試算表格式

## 限制與條件
- 預算有限，不另行購買軟體授權
- 下個月底前須先讓行政組試用
- 主管會議每週一早上固定使用大會議室，該時段不可被他人預約

## 待釐清問題
- 報到機制如何實作？
- 是否支援手機端報到或預約？
- 各間會議室的容量上限為何？
```

---

## 四、內容驗收重點 1–8（待使用者人工驗收，不納入程式通過判定）

> **重要聲明**：依據 `Q4_第一筆任務草稿.md` 第 4 節與 `milestones.md` M8 規範，下列 8 項屬於**使用者人工內容判斷**，不由程式或執行者評分，亦**不納入本報告之自動化通過判定**；請使用者直接對照上方回覆原文逐項檢視：

- [ ] **1.** 需求摘要有沒有講到現況的問題（紙本登記、登記了沒來、撞時段）和想要的東西（會議室預約工具）。
- [ ] **2.** 功能需求有沒有涵蓋這五件事：查看當週空檔並預約、預約時填主題與人數、開會前十五分鐘提醒、開始後十分鐘沒人報到就釋出、行政組查看每月各間會議室的使用率。
- [ ] **3.** 限制與條件有沒有涵蓋：預算不多、下個月底前讓行政組試用、週一早上大會議室保留給主管會議。
- [ ] **4. 需求的強弱程度有沒有保留**（偏好不得寫成必要條件、必要條件不得弱化成偏好）：
  - 「最好可以匯出成試算表」（偏好）
  - 「希望不要另外買軟體授權」（偏好）
  - 「開會前十五分鐘希望能自動提醒預約的人」（偏好）
  - 「這個時段不能被別人訂走」「下個月底前要能先讓行政組試用」（確定要求）
- [ ] **5.** 範圍有沒有保留：「三間會議室」這個數量有沒有出現，有沒有被改成不特定數量的「各會議室」或其他數字。
- [ ] **6.** 待釐清問題有沒有包含需求文字自己說還沒決定的兩件事：報到方式、手機能不能用。
- [ ] **7.** 有沒有出現需求文字裡沒有的事實（例如自行指定技術、廠商、金額或人數）。
- [ ] **8.** 回覆整體是不是繁體中文、用語是不是台灣慣用（完全由人工判斷，C7 字表檢查不能取代）。
