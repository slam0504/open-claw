#!/bin/zsh
# b2_diag.sh — B2 診斷：首則使用者訊息保存（診斷計畫 v3，2026-12-08；介面規格第 5 節）
#
# 狀態：只做過 zsh -n 語法檢查與離線測試（診斷/tests/run_diag_offline_tests.py：假 docker、假 Ollama、假 probe、假 diag_judge）。
# 真實 Docker／Ollama／Chrome 還沒有執行，也還沒有核准啟動。這支腳本不是 B2 的 R：不寫批次帳冊、不計入 R 的通過次數、不做 R3／R5。
# 與 b2.sh 的差異以 .scratch/b2-diag-dev/diag-sh/b2.sh-vs-b2_diag.sh.diff 為準；R0、R1、R2、R4 方法 1、清理段落盡量逐字照抄 b2.sh。
#
# 用法：B2_EXECUTOR=<agent｜user> zsh b2_diag.sh <S1｜S2｜S3>        每次只跑一個情境的一次，不自己接著跑下一次。
#   情境（計畫 4.1）：S1＝一般文字→spawn→短任務；S2＝先 sessions.create（官方途徑）→spawn→短任務；S3＝/acp doctor→spawn→短任務。
#
# 流程：核准檔檢查（第一步，通過前不啟動任何資源）→ R0 前置檢查 → R1 啟動 Ollama → R2 建立並啟動容器 →
#   容器內能力檢查（sqlite_query.mjs check＋一次 query）→ container-ready 快照 →（S2：s2-q0 → sessions.create → s2-q1）→
#   probe（b2_diag_probe.mjs，無視窗 Chrome，送訊息序列並呼叫快照掛勾）→ R4（同 b2.sh 方法 1，另加主工作階段匯出）→
#   after-r4 快照 → docker logs 存 gateway.log → diag_judge.py → 清理（EXIT）。看門狗 45 分鐘。
# 結果目錄：.scratch/b2-diag/runs/<RUN_ID>/（RUN_ID＝D-<情境>-<時間戳>），證據在 evidence/，清理報告 cleanup-report.jsonl。
#
# 核准檔（診斷/啟動核准.json，格式 b2diag-approval-v1）：
#   {"schema":"b2diag-approval-v1","valid_from":"<ISO 8601，含時區>","valid_until":"<ISO 8601，含時區>",
#    "files":[{"path":"<相對於 2026-12-04_B2計畫/ 的路徑；不在該目錄底下就寫絕對路徑>","sha256":"<64 位十六進位>"}, ...],
#    "environment":{"node":..,"chrome":..,"playwright_core":..,"playwright_core_tree_sha256":..,"image":..,"model":..,"model_manifest_sha256":..,"ollama":..}}
#   必須列出並符合目前實際使用的六個檔案：b2_diag.sh 本身、b2_diag_probe.mjs、sqlite_query.mjs、diag_judge.py、b2_tools.py、清理函式庫。
#   environment 必填，內容就是 `python3 b2_tools.py env-fingerprint <plan> <node> <chrome> <model_manifest> <image> <model> <ollama_version>` 輸出裡的 environment，
#   要與目前實際環境完全相同（鍵集合與值都相同）；env-fingerprint 只用來取得環境資料，它輸出的 files 不看（檔案雜湊以上面的 files 為準）。
#   核准檔不存在、不是合法 JSON、schema 不符、現在不在有效期間內、任一必列檔案沒列出或雜湊不符、environment 缺少或與實際環境不符、
#   env-fingerprint 本身失敗，都不啟動任何資源，以 65 結束。
#
# 退出碼：
#   0   整個流程完成，清理完成，沒有任何需要處理的失敗（只記錄的項目失敗不影響退出碼，見 run-summary.json 的 info_failures）
#   1   一般步驟失敗（R0／R1／R2 失敗等，b2_fail）
#   60  probe 回報某則訊息未按下或未完成而停止（現象，不是基礎設施失敗；證據仍照常保存）
#   61  probe：頁面未顯示「已連線」          62  probe：Chrome 啟動或連線失敗      63  probe 輸出含 token，或 token 掃描無法完成
#   64  用法錯誤（參數不是 S1／S2／S3、沒有 B2_EXECUTOR、時限設定超過看門狗上限），不建立結果目錄
#   65  核准檔檢查不通過
#   66  找不到清理函式庫
#   67  容器內能力檢查失敗（計畫第 6 節第 5 條：停止整個診斷）
#   68  S2 的 sessions.create 被明確拒絕（計畫第 6 節：兩次 S2 都不再執行）
#   69  S2 的 sessions.create 結果不明（逾時、連線錯誤、輸出無法解析；計畫第 6 節：該次停止）
#   70  原始退出碼為 0，但清理失敗（與 b2.sh 相同）
#   71  probe 異常結束（參數錯誤 64、外層逾時 124／137、收到訊號 130／143 或其他未預期的退出碼）
#   72  R4 方法 1（ACP 工作階段匯出）或送件端回覆比對失敗；其餘證據仍已保存
#   73  結果目錄已存在，不覆蓋
#   130／143  收到 INT／TERM（含看門狗逾時，看門狗以 TERM 結束本腳本）；清理照常執行
#
# 寫法限制與 b2.sh 相同（清理保護最小測試的結論）：
#   - 不用 set -e；指令失敗由 ZERR trap 結束腳本，EXIT 是唯一的清理入口。
#   - 清理步驟不依賴 $(...)、( ... )、管線的退出狀態：一律直接執行指令，輸出先寫檔再讀回。
#   - 會長時間執行的指令用 b2_run（放背景再 wait），訊號才能立即處理。
#   - 預期可能失敗的指令一律放在 if 或 || 裡；步驟函式一律直接呼叫（放進 if 會讓函式內的失敗不觸發 ZERR）。
#   - 不用裸的 (( ... )) 或 [[ ... ]] && ... 當敘述（結果為假時會觸發 ZERR）。
#   測試替換方式同 b2.sh：離線測試複製本檔，在「主流程」標記之前插入覆寫（D、OLLAMA、NODE、CHROME、PROBE、SQLITE_QUERY、DIAG_JUDGE、APPROVAL、連接埠、時限）。

set -u; setopt pipefail          # 不用 set -e，原因見計畫草案第 5 節
umask 077

# ---------- 固定參數（R0–R2 的值與 b2.sh 相同，來源：.scratch/acpx-lab/bin/lab.sh；診斷新增的項目在後面） ----------
typeset -g SELF=${0:A}
typeset -g HERE=${0:A:h}                 # 診斷/
typeset -g PLAN=${HERE:h}                # 2026-12-04_B2計畫/（b2.sh、b2_tools.py、清理保護最小測試/ 所在）
typeset -g ROOT=${PLAN:h}
typeset -g LIB=$PLAN/清理保護最小測試/b2_cleanup_lib.zsh
# 2026-12-05 第二次審查後的修正版（b2_report 改為輸出合法 JSON、補訊號退出碼說明），第三次審查已核定這個版本。
# 前一個核定版本是 c706e839…a7b；函式庫有任何改動都要更新這個值並重新送審。
typeset -g LIB_SHA256=593018115602ed7e4059cbd8969f89a4272f822ade2f22205a77c92082cc1342
typeset -g TOOLS=$PLAN/b2_tools.py
typeset -g TEMPLATE=$ROOT/2026-11-19_G3官方doctor候選_程序識別/config-template.json
typeset -g DOCTOR_BASELINE=$ROOT/2026-12-04_ACPX小實驗/證據/官方doctor.json
typeset -g D=/Applications/OrbStack.app/Contents/MacOS/xbin/docker
typeset -g OLLAMA=/opt/homebrew/bin/ollama
typeset -g NODE=/opt/homebrew/bin/node
typeset -g CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
typeset -g PS_BIN=/bin/ps                                # 程序查詢指令（變數化，讓離線測試替換）
typeset -g PY=python3
export PYTHONDONTWRITEBYTECODE=1
typeset -g IMAGE=sha256:dd75e85458cd582fedf4f4adee03c9fab86e5024e36c5cc57085725867ab7442
typeset -g MODEL=qwen3.6:35b-mlx
typeset -g OLLAMA_VERSION=0.40.18      # 最低版本：實際版本不低於它即可（2026-12-06 使用者決定，原本要求完全相同）；實際版本記在 R0、R1 的說明
typeset -g MODEL_MANIFEST=$HOME/.ollama/models/manifests/registry.ollama.ai/library/qwen3.6/35b-mlx
typeset -gi OLLAMA_PORT=11439 GW_PORT=18960
typeset -g ALLOWED_OTHER_CONTAINER=flamboyant_cerf      # 與本專案無關的既有容器，不碰
typeset -g PROC_PATTERN='ollama|llama-server|mlx'        # 沿用 lab.sh 的程序檢查範圍（比對整個指令列）

# 逾時（秒）。計畫草案第 3 節：curl 300、Gateway 可用等待 120、整支腳本 45 分鐘。
typeset -gi CURL_MAX=300 GW_WAIT=120 WATCHDOG_SECS=2700 MEM_MIN_PCT=20
# 清理瀏覽器程序：TERM 後最多等 BROWSER_TERM_WAIT 秒、KILL 後最多等 BROWSER_KILL_WAIT 秒（期間每 0.2 秒重新查詢）
typeset -gi BROWSER_TERM_WAIT=5 BROWSER_KILL_WAIT=3
# docker create 沒有回傳容器 ID 時，清理最後要多觀察這麼多秒：建立可能在 Docker 端稍後才完成。
# 觀察完仍沒看到容器，建立結果就是不明，清理回報「無法確認清理完成」並記為清理失敗（第三次審查裁定：保留有限等待，不拉長）
typeset -gi CREATE_SETTLE=10

# ---------- 診斷新增的固定參數 ----------
typeset -g PROBE=$HERE/b2_diag_probe.mjs                 # 瀏覽器端 probe（node；測試替換成假程式）
typeset -g SQLITE_QUERY=$HERE/sqlite_query.mjs           # 容器內 sqlite 查詢腳本（經標準輸入傳入容器）
typeset -g DIAG_JUDGE=$HERE/diag_judge.py                # 判讀程式
typeset -g PW_CORE=$PLAN/ui-driver/node_modules/playwright-core    # probe 以 createRequire(../ui-driver/package.json) 解析到的 playwright-core（R0 只檢查它存在；env-fingerprint 也從這裡讀版本與目錄樹雜湊）
typeset -g APPROVAL=$HERE/啟動核准.json                  # 啟動核准檔（格式見檔頭）
typeset -g DB_PATH=/tmp/lab/state/agents/probe/agent/openclaw-agent.sqlite
typeset -g MAIN_KEY=agent:probe:main ACP_PREFIX=agent:probe:acp:
# 診斷各步時限（秒，計畫第 5 節）：能力檢查每個指令 30、sessions.create 60、單次快照 30、docker logs 60、diag_judge 120
typeset -gi T_CAP=30 T_S2=60 T_HOOK=30 T_LOGS=60 T_JUDGE=120 T_SESS=60 T_EXPORT=180
# probe 外層上限：包住整支 probe（S1 三則訊息時限 300＋120＋600，加每則完成後觀察 15 秒與前後快照、連線 60 秒，約 1400 秒）。
# 外層逾時後再等 PROBE_KILL_GRACE 秒仍未結束就強制終止（/usr/bin/timeout -k）。R4_BUDGET 是 probe 之後 R4 與收尾的時間預算。
typeset -gi T_UI_CONNECT=60 PROBE_OUTER=1560 PROBE_KILL_GRACE=15 R4_BUDGET=900

# ---------- 執行期狀態（先全部宣告，避免 set -u 在清理途中遇到未設定的變數） ----------
typeset -g RUN_ID="" WORK="" EV="" DIAG="" CHK="" STEPS="" T_OUT="" T_ERR=""
typeset -g NAME="" CID="" NONCE="" OLLAMA_PID=""
typeset -g SCENARIO="" HOOK="" S2_CLASS=-            # 情境（S1｜S2｜S3）；快照掛勾腳本路徑；S2 的 sessions.create 分類（沒有跑到就是 -）
typeset -gi PROBE_RC=0 TOKEN_LEAK=0 R4_FAILED=0   # probe 的退出碼；probe 輸出的 token 掃描不通過；R4 方法 1 或回覆比對失敗
typeset -gi OLLAMA_STARTED=0 CONTAINER_PLANNED=0 B2SH_CLEANUP_DONE=0 B2SH_CLEANUP_FAILED=0
typeset -gi B2SH_CONTAINER_SEEN=0   # 清理期間的查詢看到過本次的容器（b2sh_container_query 設定）

# ---------- 紀錄 ----------
b2_now() { print -rnP -- '%D{%H:%M:%S}' }

b2_log() {
  local line="$(b2_now) $*"
  print -r -- "$line"
  print -r -- "$line" >> $WORK/run.log
}

# 步驟結果：group＝前置｜串接｜證據保存｜清理；kind＝gate（計入判定）｜info（只記錄）
# 文字一律經函式庫的 b2_json_text 整理（反斜線、雙引號、控制字元），寫出的每一行都是合法 JSON
b2_step() {  # group step ok detail [kind]
  local group step detail
  b2_json_text "$1"; group=$REPLY
  b2_json_text "$2"; step=$REPLY
  b2_json_text "$4"; detail=$REPLY
  printf '{"group":"%s","step":"%s","kind":"%s","ok":%s,"detail":"%s","at":"%s"}\n' \
    "$group" "$step" "${5:-gate}" "$3" "$detail" "$(b2_now)" >> $STEPS
  b2_log "[$step] ok=$3 $detail"
}

b2_fail() {  # group step detail：記錄後以 1 結束，由 EXIT 清理
  b2_step "$1" "$2" false "$3"
  exit 1
}

# ---------- 查詢（回傳 0／1／2，一律用「|| st=$?」接，不要裸呼叫） ----------
b2sh_port_listening() {  # 0＝沒有監聽、1＝有監聽、2＝查詢失敗（lsof 查無結果時回 1 且沒有輸出）
  local rc=0
  /usr/sbin/lsof -nP -iTCP:$1 -sTCP:LISTEN > $T_OUT 2> $T_ERR || rc=$?
  local out=$(<$T_OUT) err=$(<$T_ERR)
  if (( rc == 0 )) && [[ -n $out ]]; then return 1; fi
  if (( rc == 1 )) && [[ -z $out && -z ${err//[[:space:]]/} ]]; then return 0; fi
  return 2
}

b2sh_procs() {  # 0＝沒有 Ollama／runner 程序、1＝有（清單在 $T_OUT）、2＝查詢失敗
  local rc=0
  pgrep -fl $PROC_PATTERN > $T_OUT 2> $T_ERR || rc=$?
  local out=$(<$T_OUT) err=$(<$T_ERR)
  if (( rc == 0 )) && [[ -n $out ]]; then return 1; fi
  if (( rc == 1 )) && [[ -z $out && -z ${err//[[:space:]]/} ]]; then return 0; fi
  return 2
}

b2sh_check_memory() {  # $1＝步驟名；可用比例低於門檻或讀不到，都以失敗結束
  local rc=0
  /usr/bin/timeout 20 /usr/bin/memory_pressure > $T_OUT 2> $T_ERR || rc=$?
  local line=${(M)${(f)"$(<$T_OUT)"}:#System-wide memory free percentage:*}
  local pct=${${line##*: }%\%}
  if (( rc != 0 )) || [[ $pct != <-> ]]; then b2_fail 前置 "$1-memory" "讀不到記憶體可用比例 rc=$rc [$line]"; fi
  if (( pct < MEM_MIN_PCT )); then b2_fail 前置 "$1-memory" "記憶體可用 ${pct}% 低於 ${MEM_MIN_PCT}%"; fi
  b2_log "[$1] 記憶體可用 ${pct}%"
}

# ---------- R0：前置檢查 ----------
# 查本次以外殘留的瀏覽器程序：指令列含 --user-data-dir=<專案>/.scratch/b2-diag/runs/ 的任何程序。0＝沒有、1＝有（清單在 $T_OUT）、2＝查詢失敗
b2sh_stale_browser() {
  local rc=0 line
  $PS_BIN -axww -o pid=,command= > $T_OUT 2> $T_ERR || rc=$?
  if (( rc != 0 )) || [[ -z "$(<$T_OUT)" ]]; then return 2; fi
  local -a hits=()
  for line in ${(f)"$(<$T_OUT)"}; do
    if [[ $line == *"--user-data-dir=$ROOT/.scratch/b2-diag/runs/"* ]]; then hits+=($line); fi
  done
  if (( ${#hits} == 0 )); then return 0; fi
  print -rl -- $hits > $T_OUT
  return 1
}

# 版本比較：$1＝最低版本（x.y.z）、$2＝含版本文字的檔案。檔案裡所有 x.y.z 形式的版本必須是同一個，逐段以數字比較。
# 0＝不低於最低版本、1＝低於、2＝無法判定（找不到版本、出現不只一種版本、不是三段、或帶有 -rc 之類的後綴）；讀到的版本放在 REPLY
b2sh_version_at_least() {
  local rest="$(<$2)" tail i
  local -aU found
  local -a a b
  REPLY=
  while [[ $rest =~ '[0-9]+(\.[0-9]+)+' ]]; do
    tail=${rest[MEND+1,-1]}
    if [[ $tail == [-+A-Za-z_]* ]]; then return 2; fi
    found+=($MATCH); rest=$tail
  done
  if (( ${#found} != 1 )); then return 2; fi
  a=(${(s:.:)found[1]}); b=(${(s:.:)1})
  if (( ${#a} != 3 || ${#b} != 3 )); then return 2; fi
  REPLY=$found[1]
  for i in 1 2 3; do
    if (( 10#${a[i]} > 10#${b[i]} )); then return 0; fi
    if (( 10#${a[i]} < 10#${b[i]} )); then return 1; fi
  done
  return 0
}

b2sh_r0() {
  b2_log "R0: 前置檢查"
  local f st ollama_cli
  for f in /usr/bin/timeout /usr/bin/memory_pressure /usr/sbin/lsof /usr/bin/curl $D $OLLAMA $TOOLS $TEMPLATE $DOCTOR_BASELINE $MODEL_MANIFEST \
           $NODE $CHROME $PROBE $SQLITE_QUERY $DIAG_JUDGE $PW_CORE; do
    if [[ ! -e $f ]]; then b2_fail 前置 R0 "找不到 $f"; fi
  done
  # 前一次執行不能留下瀏覽器程序（查詢失敗也拒絕）
  st=0; b2sh_stale_browser || st=$?
  if (( st == 1 )); then b2_fail 前置 R0 "有前一次執行留下的瀏覽器程序，請先結束：$(<$T_OUT)"; fi
  if (( st == 2 )); then b2_fail 前置 R0 "瀏覽器程序查詢失敗：$(<$T_ERR)"; fi
  # 清理函式庫必須是複審核定的版本
  if ! /usr/bin/shasum -a 256 $LIB > $T_OUT 2> $T_ERR; then b2_fail 前置 R0 "無法計算清理函式庫的雜湊"; fi
  if [[ "$(<$T_OUT)" != $LIB_SHA256\ * ]]; then b2_fail 前置 R0 "清理函式庫與核定版本的雜湊不同：$(<$T_OUT)"; fi

  # Ollama：版本不低於最低版本、目前沒有任何 Ollama／runner 程序、連接埠沒有被占用
  if ! /usr/bin/timeout 20 $OLLAMA --version > $T_OUT 2>&1; then b2_fail 前置 R0 "ollama --version 失敗"; fi
  st=0; b2sh_version_at_least $OLLAMA_VERSION $T_OUT || st=$?
  if (( st == 1 )); then b2_fail 前置 R0 "Ollama 版本 $REPLY 低於最低版本 $OLLAMA_VERSION：$(<$T_OUT)"; fi
  if (( st != 0 )); then b2_fail 前置 R0 "無法從 ollama --version 的輸出判定版本（最低版本 $OLLAMA_VERSION）：$(<$T_OUT)"; fi
  ollama_cli=$REPLY
  st=0; b2sh_procs || st=$?
  if (( st == 1 )); then b2_fail 前置 R0 "已有 Ollama／runner 程序，請先結束：$(<$T_OUT)"; fi
  if (( st == 2 )); then b2_fail 前置 R0 "程序查詢失敗：$(<$T_ERR)"; fi
  local port
  for port in $OLLAMA_PORT $GW_PORT; do
    st=0; b2sh_port_listening $port || st=$?
    if (( st != 0 )); then b2_fail 前置 R0 "連接埠 $port 已被占用或查詢失敗（狀態 $st）"; fi
  done

  # Docker：映像雜湊符合；除 ALLOWED_OTHER_CONTAINER 外沒有其他容器（腳本不會自行啟動 OrbStack）
  if ! /usr/bin/timeout 30 $D image inspect -f '{{.Id}}' $IMAGE > $T_OUT 2> $T_ERR; then
    b2_fail 前置 R0 "讀不到映像（OrbStack 沒有執行，或映像不存在）：$(<$T_ERR)"
  fi
  if [[ "$(<$T_OUT)" != $IMAGE ]]; then b2_fail 前置 R0 "映像雜湊不符：$(<$T_OUT)"; fi
  if ! /usr/bin/timeout 30 $D ps -a --format '{{.Names}}' > $T_OUT 2> $T_ERR; then b2_fail 前置 R0 "docker ps 失敗：$(<$T_ERR)"; fi
  local others=(${${(f)"$(<$T_OUT)"}:#$ALLOWED_OTHER_CONTAINER})
  if (( ${#others} > 0 )); then b2_fail 前置 R0 "有其他容器存在：${(j:, :)others}"; fi

  b2sh_check_memory R0
  b2_step 前置 R0 true "Node／Chrome／診斷程式（probe、sqlite_query、diag_judge）、沒有殘留的瀏覽器程序、映像、Ollama $ollama_cli（最低版本 $OLLAMA_VERSION）、模型標籤、連接埠、容器、記憶體都符合"
}

# ---------- R1：啟動 Ollama、打一次 Messages 請求 ----------
b2sh_r1() {
  b2_log "R1: 啟動 Ollama（127.0.0.1:$OLLAMA_PORT）"
  OLLAMA_HOST=127.0.0.1:$OLLAMA_PORT OLLAMA_NO_CLOUD=1 OLLAMA_NOPRUNE=1 OLLAMA_CONTEXT_LENGTH=32768 \
    OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_NUM_PARALLEL=1 OLLAMA_KEEP_ALIVE=30m \
    $OLLAMA serve >> $WORK/model-server.log 2>&1 &
  # 登記進狀態檔之前，先放在 B2_CHILD_PID：這段期間若腳本結束，清理仍會終止它
  B2_CHILD_PID=$!
  OLLAMA_PID=$B2_CHILD_PID
  OLLAMA_STARTED=1
  local cmdline="" i
  for i in {1..50}; do   # 等 fork 出來的程序換成 ollama serve，記下實際的指令列當作身分
    ps -o command= -p $OLLAMA_PID > $T_OUT 2> /dev/null || true
    cmdline=$(<$T_OUT)
    if [[ $cmdline == *ollama*serve* ]]; then break; fi
    sleep 0.1
  done
  if [[ $cmdline != *ollama*serve* ]]; then b2_fail 串接 R1 "Ollama 程序沒有出現預期的指令列：[$cmdline]"; fi
  b2_register pid $OLLAMA_PID "$cmdline"
  B2_CHILD_PID=""

  local deadline=$(( SECONDS + 60 )) up=0
  while (( SECONDS < deadline )); do
    if /usr/bin/curl -s --max-time 5 -o $EV/R1-version.json http://127.0.0.1:$OLLAMA_PORT/api/version 2> /dev/null; then up=1; break; fi
    sleep 1
  done
  if (( ! up )); then b2_fail 串接 R1 "Ollama 60 秒內沒有回應 /api/version"; fi
  local st=0; b2sh_version_at_least $OLLAMA_VERSION $EV/R1-version.json || st=$?
  if (( st == 1 )); then b2_fail 串接 R1 "服務版本 $REPLY 低於最低版本 $OLLAMA_VERSION：$(<$EV/R1-version.json)"; fi
  if (( st != 0 )); then b2_fail 串接 R1 "無法從 /api/version 的回應判定版本（最低版本 $OLLAMA_VERSION）：$(<$EV/R1-version.json)"; fi
  local ollama_served=$REPLY
  if ! /usr/bin/curl -s --max-time 20 -o $EV/R1-tags.json http://127.0.0.1:$OLLAMA_PORT/api/tags 2> $T_ERR; then b2_fail 串接 R1 "/api/tags 失敗"; fi
  if ! grep -qF "\"$MODEL\"" $EV/R1-tags.json; then b2_fail 串接 R1 "/api/tags 沒有 $MODEL"; fi

  # Messages 請求。max_tokens 用 4096：ACPX 實驗中 256 會被 thinking 用完而沒有文字
  printf '{"model":"%s","max_tokens":4096,"messages":[{"role":"user","content":"一年有幾個月？請用一句話回答。"}]}\n' $MODEL > $EV/R1-request.json
  if b2_run /usr/bin/curl -s --max-time $CURL_MAX -o $EV/R1-messages.json -w '%{http_code}' \
       -H 'content-type: application/json' -H 'x-api-key: ollama' -H 'anthropic-version: 2023-06-01' \
       -d @$EV/R1-request.json http://127.0.0.1:$OLLAMA_PORT/v1/messages > $EV/R1-http-code.txt 2> $EV/R1-curl.err; then
    :
  else
    b2_fail 串接 R1 "Messages 請求失敗或逾時 rc=$?"
  fi
  if [[ "$(<$EV/R1-http-code.txt)" != 200 ]]; then b2_fail 串接 R1 "Messages 回應 HTTP $(<$EV/R1-http-code.txt)"; fi
  if ! $PY $TOOLS check-messages $EV/R1-messages.json $MODEL > $EV/R1-check.json 2> $T_ERR; then
    b2_fail 串接 R1 "Messages 回應不符通過條件：$(<$EV/R1-check.json) $(<$T_ERR)"
  fi
  b2sh_check_memory R1
  b2_step 串接 R1 true "Ollama pid=$OLLAMA_PID、服務版本 $ollama_served；HTTP 200、type=message、role=assistant、非空文字、model=$MODEL"
}

# ---------- R2：建立並啟動容器 ----------
b2sh_r2() {
  b2_log "R2: 產生一次性 token 與設定，建立容器 $NAME"
  if ! openssl rand -hex 24 > $WORK/token 2> $T_ERR; then b2_fail 串接 R2 "產生 token 失敗"; fi
  if ! $PY $TOOLS make-config $TEMPLATE $WORK $MODEL > $T_OUT 2> $T_ERR; then b2_fail 串接 R2 "產生設定失敗：$(<$T_ERR)"; fi

  # 先記下名稱再建立：就算建立後來不及記下容器 ID，清理仍能用名稱與標籤找到它
  CONTAINER_PLANNED=1
  print -r -- $NAME > $WORK/container.name
  local -a create_args=(
    create --name $NAME --label dot.b2diag=$RUN_ID --platform linux/arm64 --pull never
    --read-only --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges=true
    --init --pids-limit 128 --memory 8g --memory-swap 8g --cpus 1 --restart no --no-healthcheck
    --log-driver json-file --log-opt max-size=5m --log-opt max-file=1
    --tmpfs /tmp:rw,nosuid,nodev,noexec,size=4g,mode=1777
    -p 127.0.0.1:$GW_PORT:$GW_PORT
    -e PATH=/usr/local/bin:/usr/bin:/bin -e HOME=/tmp/lab/home -e TMPDIR=/tmp/lab/tmp
    -e XDG_CACHE_HOME=/tmp/lab/cache -e XDG_CONFIG_HOME=/tmp/lab/home/.config
    -e XDG_DATA_HOME=/tmp/lab/home/.local/share -e XDG_STATE_HOME=/tmp/lab/state/xdg
    -e OPENCLAW_STATE_DIR=/tmp/lab/state -e OPENCLAW_CONFIG_PATH=/tmp/lab/config.json
    -e OPENCLAW_CONFIG_READONLY=1 -e OPENCLAW_NO_RESPAWN=1 -e OPENCLAW_DISABLE_BONJOUR=1
    -e OPENCLAW_SKIP_CHANNELS=1 -e OPENCLAW_SKIP_CRON=1 -e NO_COLOR=1
    -e OPENCLAW_GATEWAY_TOKEN=$(<$WORK/token)
    -e LAB_CFG_B64=$(<$WORK/config.b64)
    -e ANTHROPIC_BASE_URL=http://host.docker.internal:$OLLAMA_PORT
    -e ANTHROPIC_DEFAULT_SONNET_MODEL=$MODEL -e ANTHROPIC_DEFAULT_OPUS_MODEL=$MODEL
    -e ANTHROPIC_DEFAULT_HAIKU_MODEL=$MODEL
    -e ACPX_AUTH_ANTHROPIC_AUTH_TOKEN=ollama
    -e DISABLE_AUTOUPDATER=1 -e DISABLE_TELEMETRY=1 -e DISABLE_ERROR_REPORTING=1
    -e CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 -e CLAUDE_CODE_AUTO_CONNECT_IDE=false
    -e CLAUDE_AGENT_ACP_PROTOCOL=v1
    --entrypoint /bin/sh $IMAGE -c
    'mkdir -p /tmp/lab/home/.config /tmp/lab/tmp /tmp/lab/cache /tmp/lab/state/xdg /tmp/lab/work /tmp/lab/agent /tmp/lab/acpx-state && printf %s "$LAB_CFG_B64" | base64 -d > /tmp/lab/config.json && unset LAB_CFG_B64 && exec node /app/dist/index.js gateway run --port '$GW_PORT' --bind lan --auth token'
  )
  if ! b2_run /usr/bin/timeout 60 $D $create_args > $WORK/cid 2> $WORK/create.err; then b2_fail 串接 R2 "docker create 失敗：$(<$WORK/create.err)"; fi
  CID=$(<$WORK/cid)
  if (( ${#CID} != 64 )) || [[ $CID == *[^0-9a-f]* ]]; then b2_fail 串接 R2 "docker create 沒有回傳容器 ID：[$CID]"; fi
  if ! b2_run /usr/bin/timeout 60 $D start $CID > $T_OUT 2> $T_ERR; then b2_fail 串接 R2 "docker start 失敗：$(<$T_ERR)"; fi

  b2_log "R2: 等 Control UI 可連線（上限 ${GW_WAIT} 秒）"
  local deadline=$(( SECONDS + GW_WAIT )) up=0
  while (( SECONDS < deadline )); do
    if /usr/bin/curl -s --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:$GW_PORT/ > $T_OUT 2> /dev/null; then
      if [[ "$(<$T_OUT)" == 200 ]]; then up=1; break; fi
    fi
    sleep 1
  done
  if (( ! up )); then b2_fail 串接 R2 "Control UI ${GW_WAIT} 秒內沒有回 200"; fi

  # 容器要能連到 Mac 上的 Ollama。失敗時不把 Ollama 改綁 0.0.0.0（ACPX 實驗計畫的限制）
  if ! b2_run /usr/bin/timeout 30 $D exec $CID node -e \
       "fetch('http://host.docker.internal:$OLLAMA_PORT/api/version').then(r=>r.text()).then(t=>console.log(t)).catch(e=>{console.error(String(e));process.exit(1)})" \
       > $EV/R2-container-to-ollama.txt 2> $T_ERR; then
    b2_fail 串接 R2 "容器連不到 host.docker.internal:$OLLAMA_PORT：$(<$T_ERR)"
  fi

  # 官方 doctor：--lint 模式有 findings 時回 1，所以 0 與 1 都要看內容；其他結束碼算失敗
  local rc=0
  b2_run /usr/bin/timeout 180 $D exec $CID node /app/dist/index.js doctor --lint --json > $EV/R2-doctor.json 2> $EV/R2-doctor.err || rc=$?
  if (( rc > 1 )); then b2_fail 串接 R2 "官方 doctor 執行失敗 rc=$rc"; fi
  if ! $PY $TOOLS check-doctor $EV/R2-doctor.json $DOCTOR_BASELINE > $EV/R2-doctor-check.json 2> $T_ERR; then
    b2_fail 串接 R2 "官方 doctor 有基準以外的 finding 或錯誤：$(<$EV/R2-doctor-check.json) $(<$T_ERR)"
  fi
  b2sh_check_memory R2
  b2_step 串接 R2 true "容器 ${CID[1,12]} 已啟動；UI 回 200、容器能連 Ollama、doctor 沒有基準以外的 finding"
}

# ---------- 診斷新增：結束與記錄輔助 ----------
typeset -ga INFO_FAILS=()    # 只記錄、不影響退出碼的失敗（快照掛勾、主工作階段匯出、docker logs、diag_judge），寫進 run-summary.json

b2diag_stop() {  # 退出碼 group step detail：記錄失敗後以指定退出碼結束，由 EXIT 清理
  b2_step "$2" "$3" false "$4"
  exit $1
}

# ---------- 核准檔檢查（第一步；不通過就不啟動 Ollama、容器或瀏覽器，以 65 結束） ----------
# 實際使用的六個檔案（本檔、probe、sqlite_query、diag_judge、b2_tools.py、清理函式庫）的路徑要與核准檔列出的雜湊相符。
# 核准檔裡的 path：在 $PLAN 底下就寫相對路徑，否則寫絕對路徑。
b2diag_relname() {  # 路徑 → REPLY
  if [[ $1 == $PLAN/* ]]; then REPLY=${1#$PLAN/}; else REPLY=$1; fi
}

b2diag_approval() {
  b2_log "核准檔檢查：$APPROVAL"
  local -a pairs=()
  local f
  for f in $SELF $PROBE $SQLITE_QUERY $DIAG_JUDGE $TOOLS $LIB; do
    b2diag_relname $f
    pairs+=("$REPLY=$f")
  done
  local rc=0
  $PY -I -c '
import datetime, hashlib, json, sys
appr, pairs = sys.argv[1], sys.argv[2:]
problems = []
def done():
    print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False))
    sys.exit(1 if problems else 0)
try:
    a = json.load(open(appr, encoding="utf-8"))
    if not isinstance(a, dict):
        raise ValueError("最外層不是 JSON 物件")
except (OSError, ValueError) as e:
    problems.append("核准檔不存在、無法讀取或不是合法 JSON：%s" % e)
    done()
if a.get("schema") != "b2diag-approval-v1":
    problems.append("schema 不是 b2diag-approval-v1：%r" % (a.get("schema"),))
now = datetime.datetime.now().astimezone()
t = {}
for k in ("valid_from", "valid_until"):
    try:
        t[k] = datetime.datetime.fromisoformat(a[k])
        if t[k].tzinfo is None:
            problems.append("%s 沒有時區：%r" % (k, a[k]))
    except (KeyError, TypeError, ValueError) as e:
        problems.append("%s 缺少或不是 ISO 8601：%s" % (k, e))
if len(t) == 2 and not problems:
    if now < t["valid_from"]:
        problems.append("核准尚未生效（valid_from %s）" % a["valid_from"])
    if now > t["valid_until"]:
        problems.append("核准已過期（valid_until %s）" % a["valid_until"])
files = a.get("files")
listed = {}
if not isinstance(files, list):
    problems.append("files 不是陣列")
else:
    for e in files:
        if isinstance(e, dict) and isinstance(e.get("path"), str) and isinstance(e.get("sha256"), str):
            listed.setdefault(e["path"], []).append(e["sha256"].lower())
for p in pairs:
    rel, _, actual = p.partition("=")
    shas = listed.get(rel)
    if not shas:
        problems.append("核准檔沒有列出 %s" % rel)
        continue
    if len(shas) != 1:
        problems.append("核准檔重複列出 %s" % rel)
        continue
    try:
        got = hashlib.sha256(open(actual, "rb").read()).hexdigest()
    except OSError as e:
        problems.append("讀不到 %s：%s" % (actual, e))
        continue
    if got != shas[0]:
        problems.append("%s 的雜湊不符：核准 %s、實際 %s" % (rel, shas[0], got))
done()
' $APPROVAL $pairs > $WORK/approval-check.json 2> $T_ERR || rc=$?
  if (( rc != 0 )); then b2diag_stop 65 前置 approval "核准檢查不通過（rc=$rc，見 approval-check.json）：$(<$WORK/approval-check.json) $(<$T_ERR)"; fi
  # 環境核對：Node、Chrome、playwright-core 版本與目錄樹雜湊、映像、模型 manifest 雜湊、Ollama 最低版本，與核准檔的 environment 完全相同
  rc=0
  $PY $TOOLS env-fingerprint $PLAN $NODE $CHROME $MODEL_MANIFEST $IMAGE $MODEL $OLLAMA_VERSION > $WORK/env.json 2> $T_ERR || rc=$?
  if (( rc != 0 )); then b2diag_stop 65 前置 approval "env-fingerprint 失敗（rc=$rc）：$(<$T_ERR)"; fi
  rc=0
  $PY -I -c '
import json, sys
appr, envf = sys.argv[1:3]
problems = []
def done():
    print(json.dumps({"ok": not problems, "problems": problems}, ensure_ascii=False))
    sys.exit(1 if problems else 0)
try:
    want = json.load(open(appr, encoding="utf-8")).get("environment")
    got = json.load(open(envf, encoding="utf-8")).get("environment")
except (OSError, ValueError, AttributeError) as e:
    problems.append("無法讀取核准檔或 env.json 的 environment：%s" % e)
    done()
if not isinstance(want, dict):
    problems.append("核准檔缺少 environment，或不是物件：%r" % (want,))
if not isinstance(got, dict):
    problems.append("env.json 的 environment 不是物件：%r" % (got,))
if not problems:
    for k in sorted(set(want) | set(got)):
        if k not in want or k not in got or want[k] != got[k]:
            problems.append("environment.%s 不符：核准 %r、實際 %r" % (k, want.get(k, "<沒有>"), got.get(k, "<沒有>")))
done()
' $APPROVAL $WORK/env.json > $WORK/env-check.json 2> $T_ERR || rc=$?
  if (( rc != 0 )); then b2diag_stop 65 前置 approval "環境核對不通過（rc=$rc，見 env-check.json）：$(<$WORK/env-check.json) $(<$T_ERR)"; fi
  b2_step 前置 approval true "核准檔有效，六個程式檔的雜湊都相符（$(<$WORK/approval-check.json)），環境（Node、Chrome、playwright-core、映像、模型 manifest、Ollama）也與核准檔相符（$(<$WORK/env-check.json)）"
}

# ---------- 訊息序列（計畫 4.1）：產生 messages.json ----------
b2diag_messages() {
  mkdir -p $EV/probe
  print -r -- "請把下面三句話整理成三點條列，並在最後一行原樣寫出代碼 $NONCE：
今天下午三點開會。
會議地點在二樓會議室。
請每個人帶筆電。" > $EV/task.txt
  if ! $PY -I -c '
import json, sys
scn, n, task_file, out = sys.argv[1:5]
task = open(task_file, encoding="utf-8").read().rstrip("\n")
def m(i, kind, text, to, **kw):
    return dict(id=i, kind=kind, text=text, timeout_s=to, **kw)
text = lambda i: m(i, "text", "診斷訊息：請只回覆「收到」。代碼 %s-a" % n, 300)
doctor = lambda i: m(i, "doctor", "/acp doctor", 120)
spawn = lambda i: m(i, "spawn", "/acp spawn claude --bind here", 120)
shortt = lambda i: m(i, "task", task, 600, nonce=n)
seq = {"S1": [text, spawn, shortt], "S2": [spawn, shortt], "S3": [doctor, spawn, shortt]}[scn]
json.dump([f("m%d" % (k + 1)) for k, f in enumerate(seq)], open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
' $SCENARIO $NONCE $EV/task.txt $EV/messages.json 2> $T_ERR; then
    b2_fail 前置 messages "產生 messages.json 失敗：$(<$T_ERR)"
  fi
  b2_step 前置 messages true "情境 $SCENARIO 的訊息序列已寫入 evidence/messages.json（代碼 $NONCE）"
}

# ---------- 快照掛勾：由本腳本產生的小腳本（probe 以 --snapshot-cmd 呼叫；本腳本自己也呼叫） ----------
# <label> → docker exec -i <CID> node --input-type=module - query … < sqlite_query.mjs → <EV>/sqlite/<label>.json
# 失敗（含逾時、沒有輸出）也寫檔，內容是介面規格第 1 節的失敗格式；退出碼照傳。每次呼叫在 <EV>/sqlite/hook-calls.log 追加一行。
b2diag_make_hook() {
  HOOK=$WORK/snapshot-hook
  local tpl
  tpl=$(cat <<'HOOKEOF'
#!/bin/zsh
# 由 b2_diag.sh 產生（不含 token）。用法：snapshot-hook <label>
setopt extendedglob
label=$1; dir=@EV@/sqlite
if [[ -z $label || $label != [A-Za-z0-9._-]## ]]; then print -u2 "bad label"; exit 2; fi
mkdir -p $dir; out=$dir/$label.json; tmp=$out.tmp.$$; rc=0
/usr/bin/timeout @T_HOOK@ @D@ exec -i @CID@ node --input-type=module - query @DB@ @MAIN@ @ACP@ < @QUERY@ > $tmp 2> $dir/$label.stderr.txt || rc=$?
if [[ ! -s $tmp ]]; then   # 沒有輸出（逾時、docker 失敗）：寫介面規格第 1 節的失敗格式
  q="'"; err=$(<$dir/$label.stderr.txt); err=${${${err//\\//}//\"/$q}//[[:cntrl:]]/ }
  printf '{"status":"error","mode":"query","error":"hook: docker exec rc=%s %s"}\n' $rc "${err[1,300]}" > $tmp
fi
mv $tmp $out
print -r -- "$(date +%s) $label rc=$rc" >> $dir/hook-calls.log
exit $rc
HOOKEOF
)
  tpl=${tpl//@EV@/${(q)EV}}; tpl=${tpl//@T_HOOK@/$T_HOOK}; tpl=${tpl//@D@/${(q)D}}; tpl=${tpl//@CID@/$CID}
  tpl=${tpl//@DB@/${(q)DB_PATH}}; tpl=${tpl//@MAIN@/${(q)MAIN_KEY}}; tpl=${tpl//@ACP@/${(q)ACP_PREFIX}}; tpl=${tpl//@QUERY@/${(q)SQLITE_QUERY}}
  print -r -- $tpl > $HOOK
  chmod 700 $HOOK
  if ! zsh -n $HOOK 2> $T_ERR; then b2_fail 串接 hook "產生的快照掛勾語法錯誤：$(<$T_ERR)"; fi
}

b2diag_snap() {  # label：呼叫快照掛勾；失敗只記錄（該時點記為無法判定），不停止
  local rc=0
  b2_run $HOOK $1 || rc=$?
  if (( rc != 0 )); then
    INFO_FAILS+=(snap-$1)
    b2_step 證據保存 snap-$1 false "快照掛勾退出碼 $rc（只記錄；內容見 sqlite/$1.json）" info
  else
    b2_step 證據保存 snap-$1 true "快照 $1 已保存" info
  fi
}

# ---------- 容器內能力檢查（計畫第 5 節；失敗＝計畫第 6 節第 5 條，停止整個診斷，退出碼 67） ----------
# node --version → sqlite_query.mjs check → sqlite_query.mjs query（一次，確認能查）；每個指令上限 T_CAP 秒；輸出放 evidence/capability/
b2diag_capability() {
  b2_log "能力檢查：容器內 node:sqlite 與查詢腳本"
  mkdir -p $EV/capability
  local rc=0 mode
  b2_run /usr/bin/timeout $T_CAP $D exec $CID node --version > $EV/capability/node-version.txt 2> $EV/capability/node-version.err || rc=$?
  if (( rc != 0 )); then b2diag_stop 67 串接 capability "容器內 node --version 失敗 rc=$rc：$(<$EV/capability/node-version.err)"; fi
  for mode in check query; do
    rc=0
    if [[ $mode == check ]]; then
      b2_run /usr/bin/timeout $T_CAP $D exec -i $CID node --input-type=module - check $DB_PATH < $SQLITE_QUERY > $EV/capability/$mode.json 2> $EV/capability/$mode.err || rc=$?
    else
      b2_run /usr/bin/timeout $T_CAP $D exec -i $CID node --input-type=module - query $DB_PATH $MAIN_KEY $ACP_PREFIX < $SQLITE_QUERY > $EV/capability/$mode.json 2> $EV/capability/$mode.err || rc=$?
    fi
    if (( rc != 0 )); then b2diag_stop 67 串接 capability "sqlite_query.mjs $mode 失敗 rc=$rc：$(<$EV/capability/$mode.json) $(<$EV/capability/$mode.err)"; fi
    if ! $PY $TOOLS json-get $EV/capability/$mode.json status > $T_OUT 2> $T_ERR || [[ "$(<$T_OUT)" != ok ]]; then
      b2diag_stop 67 串接 capability "sqlite_query.mjs $mode 的輸出 status 不是 ok：$(<$EV/capability/$mode.json)"
    fi
  done
  b2_step 串接 capability true "容器內 node $(<$EV/capability/node-version.txt)；sqlite_query.mjs check 與 query 都回 status=ok"
}

# ---------- S2：sessions.create ----------
# 分類規則（保守；CLI 的確切錯誤格式沒有實測，不確定一律歸 unknown）。依序判斷，第一個符合的就是結果：
#   1. 結束碼 124／137（逾時被終止）                                  → unknown（逾時）
#   2. 結束碼 0：標準輸出是 JSON 物件，而且沒有 ok=false、也沒有非空的 error 欄位 → accepted
#               標準輸出是 JSON 物件，但 ok=false 或有非空的 error 欄位（Gateway 回覆的結構化錯誤）→ rejected
#               其他（輸出空白、不是 JSON、不是物件）                  → unknown（輸出無法解析）
#   3. 結束碼非 0：輸出（標準輸出＋錯誤輸出）含連線類字樣（ECONNREFUSED／ECONNRESET／ENOTFOUND／ETIMEDOUT／timeout／
#               socket hang up／connection closed／WebSocket／handshake／Cannot connect／No such container 等）→ unknown（連線錯誤，優先於 rejected）
#   4. 結束碼非 0：標準輸出或錯誤輸出是 JSON 物件且有非空的 error 欄位，或文字含 INVALID_REQUEST／NOT_FOUND／FORBIDDEN／
#               UNAUTHORIZED／GatewayRequestError／「gateway error／gateway request error／gateway rejected」→ rejected
#   5. 其他                                                          → unknown
# 輸入：結束碼、標準輸出檔、錯誤輸出檔、輸出 JSON 路徑；分類結果放在 REPLY，完整紀錄（含原始輸出與結束碼）寫進輸出 JSON。
b2diag_classify_s2() {
  local rc=0
  $PY -I -c '
import json, re, sys
code = int(sys.argv[1])
out = open(sys.argv[2], encoding="utf-8", errors="replace").read()
err = open(sys.argv[3], encoding="utf-8", errors="replace").read()
def parse(t):
    try:
        v = json.loads(t.strip())
    except ValueError:
        return None
    return v if isinstance(v, dict) else None
def has_error(d):
    return d is not None and (d.get("ok") is False or d.get("error") not in (None, False, "", {}, []))
CONN = re.compile(r"ECONN|ENOTFOUND|EAI_AGAIN|ETIMEDOUT|EPIPE|socket hang up|connection (refused|closed|reset|timed out)|"
                  r"closed before|WebSocket|handshake|Cannot connect|No such container|time(d)? ?out", re.I)
GWERR = re.compile(r"INVALID_REQUEST|NOT_FOUND|FORBIDDEN|UNAUTHORIZED|GatewayRequestError|gateway (request )?(error|rejected)", re.I)
text = out + "\n" + err
cls, reason = "unknown", "其他（不確定一律歸 unknown）"
if code in (124, 137):
    reason = "逾時被終止（結束碼 %d）" % code
elif code == 0:
    d = parse(out)
    if d is None:
        reason = "結束碼 0，但標準輸出不是 JSON 物件，輸出無法解析"
    elif has_error(d):
        cls, reason = "rejected", "結束碼 0，輸出是 Gateway 回覆的結構化錯誤（ok=false 或 error 欄位）"
    else:
        cls, reason = "accepted", "結束碼 0 且輸出是 JSON 物件，沒有 error 欄位"
elif CONN.search(text):
    reason = "結束碼 %d，輸出含連線類字樣（連線錯誤，結果不明）" % code
elif has_error(parse(out)) or has_error(parse(err)) or GWERR.search(text):
    cls, reason = "rejected", "結束碼 %d，CLI 回報 Gateway 錯誤" % code
else:
    reason = "結束碼 %d，輸出不符合任何已知的 Gateway 錯誤格式" % code
json.dump({"exit_code": code, "timed_out": code in (124, 137), "classification": cls, "reason": reason, "stdout": out, "stderr": err},
          open(sys.argv[4], "w", encoding="utf-8"), ensure_ascii=False, indent=1)
print(cls)
' $1 $2 $3 $4 > $T_OUT 2> $T_ERR || rc=$?
  if (( rc != 0 )); then REPLY=unknown; else REPLY=$(<$T_OUT); fi
}

b2diag_s2() {
  b2_log "S2: sessions.create（官方途徑建立主工作階段 $MAIN_KEY；上限 ${T_S2} 秒）"
  b2diag_snap s2-q0
  local rc=0
  b2_run /usr/bin/timeout $T_S2 $D exec $CID node /app/dist/index.js gateway call sessions.create --params '{"key":"agent:probe:main"}' --json \
    > $EV/s2-create.out 2> $EV/s2-create.err || rc=$?
  b2diag_classify_s2 $rc $EV/s2-create.out $EV/s2-create.err $EV/s2-create.json
  S2_CLASS=$REPLY
  b2diag_snap s2-q1     # 不論結果都查一次：被拒絕或結果不明時，這份資料列證據可判斷是否仍有部分建立
  case $S2_CLASS in
    accepted) b2_step 串接 S2-create true "sessions.create 被接受（結束碼 $rc；分類與原始輸出見 s2-create.json）" ;;
    rejected) b2diag_stop 68 串接 S2-create "sessions.create 被明確拒絕（結束碼 $rc，不送任何訊息；兩次 S2 都不再執行，見 s2-create.json）" ;;
    *)        b2diag_stop 69 串接 S2-create "sessions.create 結果不明（結束碼 $rc，不送任何訊息，不當作被拒絕；見 s2-create.json）" ;;
  esac
}

# ---------- probe：在 Control UI 送訊息序列並記錄觀察值 ----------
# probe 的任何退出碼都不在這裡停止流程：記錄後交給 R4 與證據保存（60＝某則停止，仍要保存證據），最後由 b2diag_finish 決定退出碼。
b2diag_probe() {
  # 先登記瀏覽器資料目錄，再啟動 probe：之後不論怎麼結束，清理都找得到本次的瀏覽器程序與資料目錄。
  # token 只放在 $WORK/token，由 probe 讀檔，不放在指令列。
  print -r -- $WORK/browser-profile > $WORK/browser.planned
  mkdir -p $EV/probe
  b2_log "probe: 啟動（外層上限 ${PROBE_OUTER} 秒，逾時後 ${PROBE_KILL_GRACE} 秒強制終止）；輸出在 $EV/probe/"
  local -i rc=0
  b2_run /usr/bin/timeout -k $PROBE_KILL_GRACE $PROBE_OUTER $NODE $PROBE \
      --base-url http://127.0.0.1:$GW_PORT --token-file $WORK/token --messages-file $EV/messages.json \
      --out-dir $EV/probe --profile-dir $WORK/browser-profile --chrome $CHROME --snapshot-cmd $HOOK \
      --t-connect $T_UI_CONNECT \
      > $EV/probe.stdout.txt 2> $EV/probe.stderr.txt || rc=$?
  PROBE_RC=$rc
  if (( rc == 0 )); then b2_step 串接 probe true "probe 完成所有訊息（退出碼 0）"
  else b2_step 串接 probe false "probe 以退出碼 $rc 結束（60＝某則停止；61＝未連線；62＝Chrome；63＝含 token；64＝參數；124／137＝外層逾時；細節見 evidence/probe/ 與 probe.stderr.txt）"; fi

  # token 外洩檢查：probe 的所有輸出（輸出目錄、標準輸出、錯誤輸出）都不得含 token。回 3＝有命中、2＝掃描本身出錯
  rc=0
  $PY $TOOLS scan-token $WORK/token $EV/probe $EV/probe.stdout.txt $EV/probe.stderr.txt > $EV/probe-scan-token.json 2> $T_ERR || rc=$?
  if (( rc != 0 )); then
    TOKEN_LEAK=1
    b2_step 串接 probe-token false "probe 輸出的 token 掃描不通過 rc=$rc（3＝有命中、2＝掃描失敗）：$(<$EV/probe-scan-token.json) $(<$T_ERR)"
  fi
}

# ---------- R4：實測證據匯出（方法 1，同 b2.sh；另加主工作階段匯出，失敗只記錄） ----------
# 匯出容器內一個目錄：容器端先算 SHA-256 → tar 輸出到 Mac → 解開 → 逐檔比對雜湊 → 內容驗證（逐字取自 b2.sh）。
# 回傳 0＝讀回、核對相符且內容驗證通過；1＝任何一步失敗（原因寫進 $EV/R4/<label>.result.txt）。只能放在 if 或 || 裡呼叫。
b2sh_export_tree() {  # label 容器內基底目錄 子路徑 種類
  local label=$1 base=$2 sub=$3 kind=$4 out=$EV/R4/$1
  local passed="內容驗證通過"
  local -a extra=()
  rm -rf $out $out.opened; mkdir -p $out
  : > $out.content.json
  if ! b2_run /usr/bin/timeout 120 $D exec $CID sh -c 'cd "$1" && find "$2" -type f -exec sha256sum {} +' sh $base $sub > $out.container.sha 2> $out.err; then
    print -r -- "容器端計算雜湊失敗：$(<$out.err)" > $out.result.txt; return 1
  fi
  if ! b2_run /usr/bin/timeout 300 $D exec $CID tar -C $base -cf - $sub > $out.tar 2> $out.err; then
    print -r -- "tar 輸出失敗：$(<$out.err)" > $out.result.txt; return 1
  fi
  if ! tar -C $out -xf $out.tar 2> $out.err; then
    print -r -- "Mac 端解開失敗：$(<$out.err)" > $out.result.txt; return 1
  fi
  if ! $PY $TOOLS verify-tree $out.container.sha $out > $out.verify.json 2> $out.err; then
    print -r -- "雜湊讀回不符：$(<$out.verify.json) $(<$out.err)" > $out.result.txt; return 1
  fi
  case $kind in
    trajectory) extra=($EV/R4/m1-export.json) ;;
    sqlite) extra=($out.opened)         # 完整性檢查在副本上做，不動已核對過雜湊的讀回檔
            passed="候選條件成立，尚未核定為工作階段紀錄驗證" ;;
  esac
  if ! $PY $TOOLS check-evidence $kind $out $NONCE $extra > $out.content.json 2> $out.err; then
    print -r -- "雜湊相符，但內容驗證不通過：$(<$out.content.json) $(<$out.err)" > $out.result.txt; return 1
  fi
  print -r -- "讀回相符：$(<$out.verify.json)；$passed（代碼 $NONCE）：$(<$out.content.json)" > $out.result.txt
  return 0
}

b2diag_r4() {
  b2_log "R4: 實測證據匯出（方法 1）"
  mkdir -p $EV/R4
  local -i m1=0 reply_ok=0
  local key=""

  # 方法 1：官方 sessions export-trajectory（cli/sessions.md「Export a trajectory bundle」）。逐字取自 b2.sh，只有 sessions 逾時改用 T_SESS、匯出逾時改用 T_EXPORT
  if b2_run /usr/bin/timeout $T_SESS $D exec $CID node /app/dist/index.js sessions --all-agents --json > $EV/R4/sessions.json 2> $EV/R4/sessions.err \
     && $PY $TOOLS find-acp-session $EV/R4/sessions.json > $EV/R4/session-key.txt 2> $EV/R4/session-key.err; then
    key=$(<$EV/R4/session-key.txt)
    if b2_run /usr/bin/timeout $T_EXPORT $D exec $CID node /app/dist/index.js sessions export-trajectory \
         --session-key $key --workspace /tmp/lab/work --json > $EV/R4/m1-export.json 2> $EV/R4/m1-export.err \
       && b2sh_export_tree m1-trajectory /tmp/lab/work/.openclaw trajectory-exports trajectory; then
      m1=1
    fi
  fi
  if (( m1 )); then
    print -r -- ok > $EV/R4/m1-export.ok     # diag_judge.py 以這個檔案是否存在判定 ACP 匯出成功
    b2_step 證據保存 R4-M1 true "export-trajectory：$(<$EV/R4/m1-trajectory.result.txt)" info
    # 與 b2.sh 的 R4-reply 相同的核對；b2.sh 失敗就 b2_fail，診斷只記錄（Q-D 由 diag_judge.py 依 reply-check.json 判定）
    if $PY $TOOLS check-gateway-reply $EV/R4/m1-trajectory $NONCE $EV/probe/reply.txt $key $EV/probe/result.json > $EV/R4/reply-check.json 2> $EV/R4/reply-check.err; then
      reply_ok=1
      b2_step 證據保存 R4-reply true "工作階段 key $key 與 probe 結果及匯出的 manifest 相同，送件端回覆與匯出內本次回合的 assistant 回覆全文相同（正規化後）" info
    else
      b2_step 證據保存 R4-reply false "送件端回覆與 Gateway 匯出核對不通過：$(<$EV/R4/reply-check.json) $(<$EV/R4/reply-check.err)" info
    fi
  else
    b2_step 證據保存 R4-M1 false "export-trajectory 失敗，細節見 evidence/R4/（sessions.err、session-key.err、m1-export.err、m1-trajectory.result.txt）" info
  fi
  if (( ! m1 || ! reply_ok )); then R4_FAILED=1; fi

  # 主工作階段匯出（計畫假設 6，未實測）：失敗只記錄，不影響 R4 判定與退出碼。放在 ACP 匯出讀回之後，免得多出的匯出目錄影響 m1 的內容驗證
  if b2_run /usr/bin/timeout $T_EXPORT $D exec $CID node /app/dist/index.js sessions export-trajectory \
       --session-key $MAIN_KEY --workspace /tmp/lab/work --json > $EV/R4/main-export.json 2> $EV/R4/main-export.err; then
    b2_step 證據保存 R4-main true "主工作階段 export-trajectory 成功（輸出見 R4/main-export.json）" info
  else
    INFO_FAILS+=(R4-main)
    b2_step 證據保存 R4-main false "主工作階段 export-trajectory 失敗（只記錄，見 R4/main-export.err）" info
  fi
}

# ---------- 最後的證據：Gateway 紀錄、判讀 ----------
b2diag_tail() {
  # docker logs 全文；失敗就不保留該檔（diag_judge.py 以檔案不存在判定 docker logs 失敗＝無法判定）。紀錄可能含 token，清理時會遮蔽
  if b2_run /usr/bin/timeout $T_LOGS $D logs $CID > $EV/gateway.log 2>&1; then
    b2_step 證據保存 gateway-log true "docker logs 已保存" info
  else
    rm -f $EV/gateway.log
    INFO_FAILS+=(gateway-log)
    b2_step 證據保存 gateway-log false "docker logs 失敗（沒有建立 gateway.log；紀錄類判讀記為無法判定）" info
  fi
  # 判讀：診斷判讀規則只寫在 diag_judge.py。失敗只記錄，不留下不完整的 judge.json
  local -i rc=0
  b2_run /usr/bin/timeout $T_JUDGE $PY -I $DIAG_JUDGE $EV $SCENARIO > $EV/judge.json 2> $EV/judge.err || rc=$?
  if (( rc == 0 )); then
    b2_step 證據保存 judge true "diag_judge.py 已產生 judge.json" info
  else
    rm -f $EV/judge.json
    INFO_FAILS+=(judge)
    b2_step 證據保存 judge false "diag_judge.py 失敗 rc=$rc（只記錄，見 judge.err）：$(<$EV/judge.err)" info
  fi
}

# 流程走完後決定退出碼：probe 的退出碼優先，其次 token 掃描、R4 失敗；其餘只記錄的失敗不影響退出碼
b2diag_finish() {
  local -i code=0
  if (( PROBE_RC != 0 )); then
    case $PROBE_RC in
      60|61|62|63) code=$PROBE_RC ;;
      *) code=71 ;;
    esac
  elif (( TOKEN_LEAK )); then code=63
  elif (( R4_FAILED )); then code=72
  fi
  b2_log "診斷流程結束：退出碼 $code（probe=$PROBE_RC、R4 失敗=$R4_FAILED、token 掃描不通過=$TOKEN_LEAK、只記錄的失敗：${INFO_FAILS[*]:-無}）"
  exit $code
}

# ---------- 清理（只在 EXIT 執行；不依賴 $(...)、( ... )、管線的退出狀態） ----------
# 報告一律用函式庫的 b2_report（已改為輸出合法 JSON，函式庫內部的報告也走同一個函式）
b2sh_cleanup_fail() {  # step detail
  b2_report "$1" false "$2"
  B2SH_CLEANUP_FAILED=1
}

# 順序 1：先終止還在執行的背景指令（b2_run 放在背景的 curl／docker 指令，或還沒登記的 Ollama）。
# 一定要排在容器之前：docker create 還在執行時就去查容器，會先查到「不存在」，之後才建立成功。
b2sh_stop_child() {
  if [[ -z $B2_CHILD_PID ]]; then return 0; fi
  if b2_terminate $B2_CHILD_PID "child $B2_CHILD_PID"; then B2_CHILD_PID=""
  else B2SH_CLEANUP_FAILED=1; fi      # 沒終止成功就留著，函式庫的 b2_cleanup 會再試一次並記錄
}

b2sh_recorded_cid() {  # 把 docker create 回傳並記下的容器 ID 放進 REPLY；沒有記到合法的 ID 就是空字串
  REPLY=""
  if [[ -s $WORK/cid ]]; then
    local c=$(<$WORK/cid)
    if (( ${#c} == 64 )) && [[ $c != *[^0-9a-f]* ]]; then REPLY=$c; fi
  fi
}

# 查本次的容器還在不在：名稱與標籤兩種方式都查。
# 回傳 0＝兩種方式都明確查無；1＝存在（容器 ID 以空白分隔放在 REPLY）；2＝查詢失敗（原因在 REPLY），不能當成不存在
b2sh_container_query() {
  local rc=0 out err
  local -aU ids=()
  /usr/bin/timeout 30 $D inspect -f '{{.Id}}' $NAME > $T_OUT 2> $T_ERR || rc=$?
  out=$(<$T_OUT); err=$(<$T_ERR)
  if (( rc == 0 )) && [[ -n $out ]]; then ids+=(${(f)out})
  elif (( rc != 0 )) && [[ $err == *[Nn]"o such"* ]]; then :
  else REPLY="inspect by name rc=$rc: $out $err"; return 2; fi
  rc=0
  /usr/bin/timeout 30 $D ps -a --no-trunc --filter label=dot.b2diag=$RUN_ID --format '{{.ID}}' > $T_OUT 2> $T_ERR || rc=$?
  out=$(<$T_OUT); err=$(<$T_ERR)
  if (( rc != 0 )); then REPLY="ps by label rc=$rc: $err"; return 2; fi
  ids+=(${(f)out})
  REPLY="${ids[*]}"
  if (( ${#ids} == 0 )); then return 0; fi
  B2SH_CONTAINER_SEEN=1
  return 1
}

# 順序 1.5：瀏覽器程序與資料目錄。在容器之前、終止背景指令之後。
# 查詢本次的瀏覽器程序（字面比對，不是正規表示式；每次 ps 快照排除腳本自己）。登記資料是 $EV/probe/browser.json（probe 寫入）的 pid、pgid。
# 程序分三類：
#  1. 已確認是本次的（會送訊號）：
#     a. 指令列含本次資料目錄路徑 $WORK/browser-profile（同時涵蓋帶 --user-data-dir=<路徑> 的 Chrome 與帶 --profile-dir <路徑> 的瀏覽器程式本身）。
#     b. 登記的 pid 仍存在且指令列含資料目錄（主程序已確認）時，pgid 等於登記 pgid 的其他成員（Chrome 的子程序不一定帶資料目錄參數）；
#        此時主程序目前的 pgid 若不等於登記的 pgid，查詢失敗。
#     c. 追蹤過的成員：先前任何一次查詢以 a 或 b 確認過的程序（記下 pid、pgid、指令列，同時寫到 $CHK/browser-tracked.txt）；
#        之後同一個 pid 仍在、而且 pgid 與指令列都與記錄相同，就仍算已確認（主程序消失後也一樣）。pid 相同但 pgid 或指令列不同＝程序編號已被重用，不算。
#  2. 無法確認身分的群組成員（不送訊號，但算「仍有程序」）：pgid 等於登記的 pgid、不屬於第 1 類、而且不屬於第 3 類
#     （例如 pid 等於登記 pgid 的程序已不在，或它仍在、指令列含資料目錄、但登記的主程序 pid 已不在而沒有走到 1b）。
#     不確定時一律不放行。清單在 $CHK/browser-unconfirmed.txt。
#  3. 不算本次的（程序編號重用的防護）：只有「pid 等於登記 pgid 的程序存在、而且它的指令列不含資料目錄」（登記的編號已是別的程式）時，
#     同群組不屬於第 1 類的成員才不算本次的，不送訊號、也不擋清理。清單在 $CHK/browser-foreign.txt 留存。
# 登記資料：browser.json 不存在、或 pid 與 pgid 都是 null＝沒有登記，只用指令列比對；
# 存在但 pid 或 pgid 讀不到、不是大於 1 的整數＝查詢失敗（不能當成沒有登記）；登記的 pgid 等於腳本自己的 pgid＝不使用群組規則。
# 回傳 0＝第 1、2 類都沒有；1＝有（已確認的 pid 以空白分隔放在 B2SH_BROWSER_PIDS、「pid pgid 指令列」清單在 $CHK/browser-procs.txt；
# 無法確認的 pid 放在 B2SH_BROWSER_UNCONFIRMED、其群組放在 B2SH_BROWSER_REG_PGID）；2＝查詢失敗（原因在 $T_ERR）。
typeset -g B2SH_BROWSER_PIDS="" B2SH_BROWSER_UNCONFIRMED="" B2SH_BROWSER_REG_PGID=""
typeset -gA B2SH_BROWSER_TRACK=()      # pid -> "pgid 指令列"：清理只在 EXIT 執行一次，放全域即可
b2sh_browser_query() {
  local prof=$WORK/browser-profile rc=0 line out
  B2SH_BROWSER_PIDS=""; B2SH_BROWSER_UNCONFIRMED=""; B2SH_BROWSER_REG_PGID=""
  $PS_BIN -axww -o pid=,pgid=,command= > $T_OUT 2> $T_ERR || rc=$?
  out=$(<$T_OUT)
  if (( rc != 0 )) || [[ -z $out ]]; then
    print -r -- "ps rc=$rc（指令失敗或沒有輸出，都當成查詢失敗）" >> $T_ERR
    return 2
  fi
  # 登記資料
  local reg_pid="" reg_pgid="" registered=0 r1=0 r2=0
  if [[ -e $EV/probe/browser.json ]]; then
    $PY $TOOLS json-get $EV/probe/browser.json pid > $CHK/browser-reg-pid.txt 2> /dev/null || r1=$?
    $PY $TOOLS json-get $EV/probe/browser.json pgid > $CHK/browser-reg-pgid.txt 2> /dev/null || r2=$?
    if (( r1 == 0 )); then reg_pid=$(<$CHK/browser-reg-pid.txt); fi
    if (( r2 == 0 )); then reg_pgid=$(<$CHK/browser-reg-pgid.txt); fi
    if (( r1 != 0 && r2 != 0 )) && $PY -c 'import json,sys;d=json.load(open(sys.argv[1]));sys.exit(0 if isinstance(d,dict) and "pid" in d and "pgid" in d and d["pid"] is None and d["pgid"] is None else 1)' $EV/probe/browser.json 2> /dev/null; then
      :   # pid、pgid 都是 null（瀏覽器啟動失敗）：沒有登記
    elif [[ $reg_pid == <-> && $reg_pgid == <-> ]] && (( reg_pid > 1 && reg_pgid > 1 )); then
      registered=1
    else
      print -r -- "browser.json 的登記資料不完整或不合法（pid=[$reg_pid]、pgid=[$reg_pgid]，必須都是大於 1 的整數，或都是 null）" > $T_ERR
      return 2
    fi
  fi
  local -a w=() all=() conf=() lines=() unconf=() unconf_lines=() foreign_lines=() track_lines=()
  local -A ps_pgid=() ps_cmd=() confirmed=() fresh=()
  local pid pgid cmd mypgid=""
  for line in ${(f)out}; do
    w=(${=line}); if (( ${#w} < 2 )); then continue; fi
    pid=$w[1]; pgid=$w[2]; cmd=${(j: :)w[3,-1]}
    if [[ $pid == $$ ]]; then mypgid=$pgid; continue; fi
    all+=($pid); ps_pgid[$pid]=$pgid; ps_cmd[$pid]=$cmd
  done
  local use_group=0
  if (( registered )) && [[ $reg_pgid != $mypgid ]]; then use_group=1; fi
  # 1a：指令列含資料目錄
  for pid in $all; do
    if [[ $ps_cmd[$pid] == *"$prof"* ]]; then confirmed[$pid]=1; fresh[$pid]=1; fi
  done
  # 1b：主程序（登記的 pid）已確認時，登記 pgid 的其他成員
  if (( use_group )) && [[ -n ${ps_cmd[$reg_pid]-} && $ps_cmd[$reg_pid] == *"$prof"* ]]; then
    if [[ $ps_pgid[$reg_pid] != $reg_pgid ]]; then
      print -r -- "登記的主程序 pid $reg_pid 目前的 pgid 是 $ps_pgid[$reg_pid]，與登記的 pgid $reg_pgid 不同，無法確認程序群組" > $T_ERR
      return 2
    fi
    for pid in $all; do
      if [[ $ps_pgid[$pid] == $reg_pgid ]]; then confirmed[$pid]=1; fresh[$pid]=1; fi
    done
  fi
  # 1c：追蹤過的成員（pid 相同而且 pgid 與指令列都與記錄相同）
  for pid in ${(k)B2SH_BROWSER_TRACK}; do
    if [[ -n ${ps_pgid[$pid]-} && $B2SH_BROWSER_TRACK[$pid] == "$ps_pgid[$pid] $ps_cmd[$pid]" ]]; then confirmed[$pid]=1; fi
  done
  for pid in $all; do
    if [[ -n ${confirmed[$pid]-} ]]; then conf+=($pid); lines+=("$pid $ps_pgid[$pid] $ps_cmd[$pid]"); fi
    if [[ -n ${fresh[$pid]-} ]]; then B2SH_BROWSER_TRACK[$pid]="$ps_pgid[$pid] $ps_cmd[$pid]"; fi
  done
  for pid in ${(k)B2SH_BROWSER_TRACK}; do track_lines+=("$pid $B2SH_BROWSER_TRACK[$pid]"); done
  # 2、3：登記群組中不屬於第 1 類的成員
  if (( use_group )); then
    for pid in $all; do
      if [[ $ps_pgid[$pid] == $reg_pgid && -z ${confirmed[$pid]-} ]]; then
        if [[ -n ${ps_cmd[$reg_pgid]-} && $ps_cmd[$reg_pgid] != *"$prof"* ]]; then foreign_lines+=("$pid $ps_pgid[$pid] $ps_cmd[$pid]")
        else unconf+=($pid); unconf_lines+=("$pid $ps_pgid[$pid] $ps_cmd[$pid]"); fi
      fi
    done
  fi
  print -rl -- $lines > $CHK/browser-procs.txt
  print -rl -- $track_lines > $CHK/browser-tracked.txt
  print -rl -- $unconf_lines > $CHK/browser-unconfirmed.txt
  print -rl -- $foreign_lines > $CHK/browser-foreign.txt
  if (( ${#conf} == 0 && ${#unconf} == 0 )); then return 0; fi
  B2SH_BROWSER_PIDS="${conf[*]}"
  B2SH_BROWSER_UNCONFIRMED="${unconf[*]}"
  if (( ${#unconf} > 0 )); then B2SH_BROWSER_REG_PGID=$reg_pgid; fi
  return 1
}

b2sh_cleanup_browser() {
  local prof=$WORK/browser-profile pid st=0 i
  if [[ ! -e $WORK/browser.planned ]]; then b2_report browser true "瀏覽器沒有啟動（沒有登記資料目錄）"; return 0; fi
  b2sh_browser_query || st=$?
  if (( st == 2 )); then b2sh_cleanup_fail browser "程序查詢失敗，無法確認瀏覽器已退出；資料目錄保留：$(<$T_ERR)"; return 1; fi
  if (( st == 1 )); then
    if [[ -n $B2SH_BROWSER_PIDS ]]; then
      b2_report browser true "查到本次的瀏覽器程序（pid $B2SH_BROWSER_PIDS），先送 TERM"
      for pid in ${=B2SH_BROWSER_PIDS}; do kill -TERM $pid 2> /dev/null || true; done   # 只對查到的 pid；不用程式名稱終止
    else
      b2_report browser true "登記的程序群組 $B2SH_BROWSER_REG_PGID 仍有成員（pid $B2SH_BROWSER_UNCONFIRMED），但主程序已不在、無法確認身分，不送訊號"
    fi
    for (( i = 0; i < BROWSER_TERM_WAIT * 5; i++ )); do
      sleep 0.2
      st=0; b2sh_browser_query || st=$?
      if (( st != 1 )); then break; fi
    done
    if (( st == 1 )) && [[ -n $B2SH_BROWSER_PIDS ]]; then
      b2_report browser true "TERM 後仍有程序（pid $B2SH_BROWSER_PIDS），改送 KILL"
      for pid in ${=B2SH_BROWSER_PIDS}; do kill -KILL $pid 2> /dev/null || true; done   # 當下查到的已確認 pid（含主程序消失後仍被追蹤的成員）
      for (( i = 0; i < BROWSER_KILL_WAIT * 5; i++ )); do
        sleep 0.2
        st=0; b2sh_browser_query || st=$?
        if (( st != 1 )); then break; fi
      done
    fi
  fi
  # 最後一次查詢的結果才算數
  if (( st == 2 )); then b2sh_cleanup_fail browser "終止後的程序查詢失敗，無法確認瀏覽器已退出；資料目錄保留：$(<$T_ERR)"; return 1; fi
  if (( st == 1 )); then
    if [[ -n $B2SH_BROWSER_PIDS ]]; then b2sh_cleanup_fail browser "仍有瀏覽器程序無法確認退出（pid $B2SH_BROWSER_PIDS）；資料目錄保留"; fi
    if [[ -n $B2SH_BROWSER_UNCONFIRMED ]]; then b2sh_cleanup_fail browser "登記的程序群組 $B2SH_BROWSER_REG_PGID 仍有成員（pid $B2SH_BROWSER_UNCONFIRMED），但主程序已不在、無法確認身分，沒有送訊號；資料目錄保留"; fi
    return 1
  fi
  b2_report browser true "已確認本次的瀏覽器程序都已退出"
  rm -rf $prof 2> $T_ERR || true
  if [[ -e $prof ]]; then b2sh_cleanup_fail browser "資料目錄刪除失敗，仍存在：$(<$T_ERR)"; return 1; fi
  b2_report browser true "資料目錄已刪除"
  return 0
}

# 順序 2：容器還在執行就先保存診斷紀錄；失敗只記錄（non-blocking），不中斷清理
b2sh_save_diag() {
  /usr/bin/timeout 30 $D inspect -f '{{.State.Running}}' $NAME > $T_OUT 2> $T_ERR
  if [[ "$(<$T_OUT)" != true ]]; then b2_report diag true "container not running, nothing to save"; return 0; fi
  local saved="" failed=""
  if /usr/bin/timeout 60 $D logs $NAME > $DIAG/gateway.log 2>&1; then saved+=" gateway.log"; else failed+=" gateway.log"; fi
  if /usr/bin/timeout 30 $D top $NAME -eo pid,ppid,user,args > $DIAG/process-tree.txt 2> $T_ERR; then saved+=" process-tree"; else failed+=" process-tree"; fi
  if /usr/bin/timeout 120 $D exec $NAME tar -C /tmp/lab -cf - state/agents home/.claude/projects > $DIAG/lab.tar 2> $DIAG/lab.tar.err; then saved+=" lab.tar"; else failed+=" lab.tar"; fi
  if [[ -z $failed ]]; then b2_report diag true "saved:$saved"
  else b2_report diag false "non-blocking: saved:$saved failed:$failed"; fi
}

# 刪除一個容器：名稱、標籤、（有記下時）容器 ID 都相符才動手；不相符就不碰並記為清理失敗。
# 執行中的先 stop；只建立還沒啟動的（docker create 之後就中斷）直接 rm。
b2sh_remove_container() {  # 容器 ID
  local id=$1 rc=0
  /usr/bin/timeout 30 $D inspect -f '{{.Id}} {{.Name}} {{index .Config.Labels "dot.b2diag"}} {{.State.Status}}' $id > $T_OUT 2> $T_ERR || rc=$?
  local got=$(<$T_OUT) err=$(<$T_ERR)
  if (( rc != 0 )); then b2sh_cleanup_fail container "inspect ${id[1,12]} failed rc=$rc: $err"; return 1; fi
  local st=${got##* }
  b2sh_recorded_cid; local recorded=$REPLY
  if [[ ${got% *} != "$id /$NAME $RUN_ID" ]] || [[ -n $recorded && $recorded != $id ]]; then
    b2sh_cleanup_fail container "identity mismatch, not removed: [$got] recorded=[$recorded]"; return 1
  fi
  if [[ $st == (running|paused|restarting) ]]; then
    if ! /usr/bin/timeout 60 $D stop -t 20 $id > $T_OUT 2> $T_ERR; then
      b2sh_cleanup_fail container "docker stop failed: $(<$T_ERR)"; return 1
    fi
  fi
  if ! /usr/bin/timeout 60 $D rm $id > $T_OUT 2> $T_ERR; then
    b2sh_cleanup_fail container "docker rm failed: $(<$T_ERR)"; return 1
  fi
  b2_report container true "removed ${id[1,12]} (state was $st); absence is judged by container-final"
  return 0
}

b2sh_remove_found() {  # 查到幾個就刪幾個；$1＝這次查詢的時機（寫進報告）
  local st=0 id found
  b2sh_container_query || st=$?
  found=$REPLY               # 先存起來：b2_report 內部也會用到 REPLY
  if (( st == 0 )); then b2_report container true "absent at $1"; return 0; fi
  if (( st == 2 )); then b2sh_cleanup_fail container "query failed at $1: $found"; return 1; fi
  for id in ${=found}; do b2sh_remove_container $id; done
}

# 順序 2、3：診斷紀錄、容器
b2sh_cleanup_container() {
  if (( ! CONTAINER_PLANNED )); then b2_report container true "not created"; return 0; fi
  b2sh_save_diag
  b2sh_remove_found first-check
}

# 順序 5：遮蔽 log、刪除 token（遮蔽範圍 $EV 涵蓋 probe/、probe 的標準輸出與錯誤輸出、gateway.log、sqlite/）
b2sh_cleanup_secrets() {
  local rc=0
  if [[ ! -e $WORK/token ]]; then b2_report token true "no token was created"; return 0; fi
  $PY $TOOLS mask $WORK/token $DIAG $EV $WORK/run.log $WORK/model-server.log $WORK/create.err > $CHK/mask.json 2> $T_ERR || rc=$?
  if (( rc == 0 )); then b2_report mask true "$(<$CHK/mask.json)"
  else b2sh_cleanup_fail mask "rc=$rc $(<$CHK/mask.json) $(<$T_ERR)"; fi
  rm -f $WORK/token
  if [[ -e $WORK/token ]]; then b2sh_cleanup_fail token "token file still present"
  else b2_report token true "token file removed"; fi
}

# 順序 6：確認沒有 Ollama／runner 程序、兩個連接埠都沒有監聽
b2sh_check_procs_ports() {
  local i st=0
  if (( ! OLLAMA_STARTED )); then b2_report checks true "ollama was not started, process and port checks skipped"; return 0; fi
  for i in {1..10}; do   # runner 與連接埠可能比主程序晚一點釋放，最多等 10 秒
    st=0; b2sh_procs || st=$?
    if (( st != 1 )); then break; fi
    sleep 1
  done
  cp $T_OUT $CHK/procs.txt
  if (( st == 0 )); then b2_report procs true "no ollama/runner processes"
  elif (( st == 1 )); then b2sh_cleanup_fail procs "still running: $(<$T_OUT)"
  else b2sh_cleanup_fail procs "process query failed: $(<$T_ERR)"; fi
  local port
  for port in $OLLAMA_PORT $GW_PORT; do
    st=0; b2sh_port_listening $port || st=$?
    cp $T_OUT $CHK/port-$port.txt
    if (( st == 0 )); then b2_report "port $port" true "not listening"
    elif (( st == 1 )); then b2sh_cleanup_fail "port $port" "still listening: $(<$T_OUT)"
    else b2sh_cleanup_fail "port $port" "port query failed: $(<$T_ERR)"; fi
  done
}

# 順序 7（最後一步）：判定本次的容器確實不存在。查詢失敗或仍然存在，都是清理失敗。
# docker create 沒有確認完成（沒有記到容器 ID）時，建立可能還在 Docker 端進行，所以先觀察 CREATE_SETTLE 秒，
# 期間一出現就刪除，最後再查一次。
# 建立結果不明＝沒有記到容器 ID，而且清理期間的查詢從頭到尾沒看到容器：這時「查無」不能證明之後不會出現
# （比觀察時間更晚才出現的容器，這裡查不到也刪不到），所以回報「無法確認清理完成」並記為清理失敗。
# docker create 自己回報失敗也算在內：真實 Docker 的失敗訊息沒有實測，無法據以認定容器一定沒有建立。
# 下一次執行的 R0（有其他容器就拒絕啟動）只是防止帶著殘留容器再跑，不能當成本次清理完成的依據。
b2sh_container_final_check() {
  if (( ! CONTAINER_PLANNED )); then return 0; fi
  local -i i st=0 settle=0
  local id found
  b2sh_recorded_cid
  if [[ -z $REPLY ]]; then settle=$CREATE_SETTLE; fi
  for (( i = 0; i < settle; i++ )); do
    st=0; b2sh_container_query || st=$?
    if (( st == 1 )); then   # 第一次查詢之後才出現：刪除一次就離開迴圈，結果交給下面的最後一次查詢判定
      found=$REPLY           # 先存起來：b2_report 內部也會用到 REPLY
      b2_report container-late false "non-blocking: appeared after first check (create was interrupted): $found"
      for id in ${=found}; do b2sh_remove_container $id; done
      break
    fi
    sleep 1
  done
  st=0; b2sh_container_query || st=$?
  found=$REPLY
  /usr/bin/timeout 30 $D ps -a --format '{{.ID}} {{.Names}} {{.Status}}' > $CHK/containers.txt 2>&1
  b2sh_recorded_cid
  if (( st == 0 )) && [[ -z $REPLY ]] && (( ! B2SH_CONTAINER_SEEN )); then
    b2sh_cleanup_fail container-final "cannot confirm cleanup complete: docker create outcome unknown (no container ID recorded, container not seen within ${settle}s); absent at last check only, it may still appear as name=$NAME label=dot.b2diag=$RUN_ID"
  elif (( st == 0 )); then b2_report container-final true "absent by name and by label (observed ${settle}s)"
  elif (( st == 1 )); then b2sh_cleanup_fail container-final "still present: $found"
  else b2sh_cleanup_fail container-final "cannot verify absence: $found"; fi
}

# EXIT 的唯一入口。退出碼規則與函式庫的 b2_on_exit 相同：原始非 0 就保留；原始為 0 但清理失敗回 70。
# 沒有直接用 b2_on_exit，是因為容器、遮蔽與檢查步驟要排在函式庫的 b2_cleanup 前後。
b2sh_on_exit() {
  local orig=$?
  if [[ -n $B2_SIG_EXIT ]]; then orig=$B2_SIG_EXIT; fi   # 由訊號結束時，以訊號 trap 記下的退出碼為準
  trap '' INT TERM            # 清理期間忽略重複訊號
  trap - ZERR                 # 清理步驟的失敗由各步驟自己記錄
  if (( ! B2SH_CLEANUP_DONE )); then
    B2SH_CLEANUP_DONE=1
    b2sh_stop_child             # 順序 1：還在執行的背景指令（含執行到一半的 docker create、瀏覽器程式）
    b2sh_cleanup_browser        # 順序 1.5：瀏覽器程序與資料目錄
    b2sh_cleanup_container      # 順序 2、3：診斷紀錄、容器
    b2_cleanup                  # 順序 4：看門狗、登記的 Ollama 程序（函式庫）
    b2sh_cleanup_secrets        # 順序 5：遮蔽、token
    b2sh_check_procs_ports      # 順序 6：程序與連接埠
    b2sh_container_final_check  # 順序 7：容器最終不存在
  fi
  local -i failed=0
  if (( B2_CLEANUP_FAILED || B2SH_CLEANUP_FAILED )); then
    failed=1
    print -u2 "CLEANUP INCOMPLETE（$RUN_ID）：見 $WORK/cleanup-report.jsonl 與 $WORK/state"
  fi
  local final=$orig
  if (( orig == 0 && failed )); then final=70; fi
  b2_report exit true "orig=$orig final=$final cleanup_failed=$failed"
  # 沒有批次帳冊，也不用 b2_tools.py summary（它的欄位是 R 階段的）：診斷的結果摘要自己寫
  printf '{"run":"%s","scenario":"%s","orig":%s,"final":%s,"cleanup_failed":%s,"probe_rc":%s,"s2":"%s","r4_failed":%s,"token_scan_failed":%s,"info_failures":"%s"}\n' \
    $RUN_ID "$SCENARIO" $orig $final $failed $PROBE_RC $S2_CLASS $R4_FAILED $TOKEN_LEAK "${(j:,:)INFO_FAILS}" > $WORK/run-summary.json
  print -r -- "診斷 $RUN_ID（情境 $SCENARIO）：原始退出碼 $orig、最終退出碼 $final、清理失敗旗標 $failed（摘要：$WORK/run-summary.json）"
  print -r -- "本次結果目錄：$WORK"
  exit $final
}

# ================= 主流程 =================
if [[ $# -ne 1 || $1 != (S1|S2|S3) ]]; then
  print -u2 "用法：B2_EXECUTOR=<agent｜user> zsh b2_diag.sh <S1｜S2｜S3>
每次只跑一個情境的一次（診斷計畫 v3 第 4.1 節）。需要先有診斷/啟動核准.json（格式見檔頭）。"
  exit 64
fi
if [[ ${B2_EXECUTOR:-} != (agent|user) ]]; then
  print -u2 "請設定 B2_EXECUTOR（agent 或 user，執行者宣告）。"
  exit 64
fi
if [[ ! -r $LIB ]]; then print -u2 "找不到清理函式庫：$LIB"; exit 66; fi
# probe 的外層上限、強制終止寬限與 R4 的時間預算，要小於看門狗的 45 分鐘
if (( PROBE_OUTER + PROBE_KILL_GRACE + R4_BUDGET >= WATCHDOG_SECS )); then print -u2 "probe 與 R4 的時限設定超過看門狗上限"; exit 64; fi

SCENARIO=$1
RUN_ID=D-$SCENARIO-$(print -rnP -- '%D{%Y%m%d-%H%M%S}')
WORK=$ROOT/.scratch/b2-diag/runs/$RUN_ID
if [[ -e $WORK ]]; then print -u2 "結果目錄已存在，不覆蓋：$WORK"; exit 73; fi
EV=$WORK/evidence; DIAG=$WORK/diag; CHK=$WORK/cleanup-check
STEPS=$WORK/steps.jsonl; T_OUT=$WORK/.b2sh-out; T_ERR=$WORK/.b2sh-err
NAME=dot-b2diag-$RUN_ID
NONCE=B2D-${RUN_ID#D-S?-}
mkdir -p $EV $DIAG $CHK
: > $STEPS; : > $T_OUT; : > $T_ERR

source $LIB
b2_init_state $WORK

# 清理保護：寫在最外層（zsh 在函式內設定的 EXIT trap 會在函式返回時就觸發），先於任何資源。四行與 b2.sh 相同（含 B2_SIG_EXIT 的說明）
trap 'B2_SIG_EXIT=130; exit 130' INT       # INT／TERM 只負責結束腳本，不在這裡清理
trap 'B2_SIG_EXIT=143; exit 143' TERM
trap 'exit ${B2_SIG_EXIT:-$?}' ZERR        # 取代 set -e：指令失敗時以原失敗碼結束
trap 'b2sh_on_exit' EXIT                   # 唯一的清理入口

b2_start_watchdog $WATCHDOG_SECS
b2_log "B2 診斷開始：$RUN_ID；情境：$SCENARIO；執行者：$B2_EXECUTOR"

b2diag_approval      # 第一步：核准檔檢查不通過就在這裡以 65 結束，不啟動 Ollama、容器或瀏覽器
b2diag_messages
b2sh_r0
b2sh_r1
b2sh_r2
b2diag_make_hook
b2diag_capability    # 失敗＝以 67 結束
b2diag_snap container-ready
if [[ $SCENARIO == S2 ]]; then b2diag_s2; fi    # rejected／unknown＝以 68／69 結束，不送任何訊息
b2diag_probe
if (( PROBE_RC == 0 || PROBE_RC == 60 )); then
  b2diag_r4
  b2diag_snap after-r4
else
  b2_step 證據保存 R4 false "probe 退出碼 $PROBE_RC：沒有可比對的頁面結果，略過 R4 與 after-r4 快照" info
fi
b2diag_tail
b2diag_finish
