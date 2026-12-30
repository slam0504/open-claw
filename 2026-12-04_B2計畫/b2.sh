#!/bin/zsh
# b2.sh — B2「一筆經 Gateway 到本機 Qwen 的真實任務」執行腳本（支援 R 與 F 兩階段）
#
# 狀態：已實作 R（失敗路徑演練）與 F（Q4 正式任務），兩階段各自獨立執行；R 結束後不會自動進入 F，
# 腳本也不會自己接著跑下一次。離線測試見 b2離線測試/。
#
# 用法：
#   R 階段：B2_R_AUTH=<批次授權檔路徑> B2_EXECUTOR=<agent｜user> zsh b2.sh R
#   F 階段：B2_F_AUTH=<批次授權檔路徑> B2_EXECUTOR=<agent｜user> zsh b2.sh F
#   B2_R_AUTH / B2_F_AUTH  各自對應 R／F 階段的批次授權檔（JSON，嚴禁混用階段），必須可讀；
#   B2_EXECUTOR            執行者宣告，須與授權檔的 executor 相同。
#   缺任何一個、授權 stage 不符、或參數不是 R／F，皆以 64 結束且不建立結果目錄。
#
# 分工：人只在執行前授權；啟動、送件、判定、保存證據與清理全部由腳本完成，執行中沒有人工操作。
#   R：R-auth → R0 → R1（Ollama）→ R2（容器）→ R3（UI 送合成短任務）→ R4（匯出與 R4-reply）→ R5（刻意以 99 結束觸發 EXIT 清理）。
#   F：F-auth → F0 → F1（Ollama + 容器）→ F2（Q4 送件＋C1–C7 格式檢核）→ F3（/acp close 前保存證據與 F3-reply）→
#      F4（Gateway RPC /acp close 與程序回收驗證）→ F5（依各閘門狀態以 0 或 1 結束，交由 EXIT 7 步清理）。
# 每次執行的結果放在 .scratch/b2/runs/<RUN_ID>/，不覆蓋前一次；批次帳冊在 .scratch/b2/batches/<batch_id>/ledger.jsonl。
#
# 寫法限制（計畫草案第 5 節，清理保護最小測試的結論）：
#   - 不用 set -e；指令失敗由 ZERR trap 結束腳本，EXIT 是唯一的清理入口。
#   - 清理步驟不依賴 $(...)、( ... )、管線的退出狀態：一律直接執行指令，輸出先寫檔再讀回。
#   - 會長時間執行的指令用 b2_run（放背景再 wait），訊號才能立即處理。
#   - 預期可能失敗的指令一律放在 if 或 || 裡；步驟函式一律直接呼叫（放進 if 會讓函式內的失敗不觸發 ZERR）。
#   - 不用裸的 (( ... )) 或 [[ ... ]] && ... 當敘述（結果為假時會觸發 ZERR）。

set -u; setopt pipefail          # 不用 set -e，原因見計畫草案第 5 節
umask 077

# ---------- 固定參數（沿用 ACPX 小實驗，來源：.scratch/acpx-lab/bin/lab.sh） ----------
typeset -g HERE=${0:A:h}
typeset -g ROOT=${HERE:h}
typeset -g LIB=$HERE/清理保護最小測試/b2_cleanup_lib.zsh
# 2026-12-05 第二次審查後的修正版（b2_report 改為輸出合法 JSON、補訊號退出碼說明），第三次審查已核定這個版本。
# 前一個核定版本是 c706e839…a7b；函式庫有任何改動都要更新這個值並重新送審。
typeset -g LIB_SHA256=593018115602ed7e4059cbd8969f89a4272f822ade2f22205a77c92082cc1342
typeset -g TOOLS=$HERE/b2_tools.py
typeset -g TEMPLATE=$ROOT/2026-11-19_G3官方doctor候選_程序識別/config-template.json
typeset -g DOCTOR_BASELINE=$ROOT/2026-12-04_ACPX小實驗/證據/官方doctor.json
typeset -g D=/Applications/OrbStack.app/Contents/MacOS/xbin/docker
typeset -g OLLAMA=/opt/homebrew/bin/ollama
typeset -g NODE=/opt/homebrew/bin/node
typeset -g CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
typeset -g UI_DIR=$HERE/ui-driver
typeset -g UI_DRIVER=$UI_DIR/b2_ui_driver.mjs
typeset -g F4_CLOSE_DRIVER=$HERE/F階段/b2_f4_close.mjs
typeset -g BATCHES=$ROOT/.scratch/b2/batches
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
typeset -g MAIN_KEY=agent:probe:main
typeset -gi T_SESSION_CREATE=60

# 逾時（秒）。計畫草案第 3 節：curl 300、Gateway 可用等待 120、整支腳本 45 分鐘。
typeset -gi CURL_MAX=300 GW_WAIT=120 WATCHDOG_SECS=2700 MEM_MIN_PCT=20
# R3 瀏覽器程式各步時限（秒），從該步開始時起算；外層上限包住整支瀏覽器程式（開啟 Chrome、各步、關閉），
# 外層逾時後再等 UI_KILL_GRACE 秒仍未結束就強制終止（/usr/bin/timeout -k）。
typeset -gi T_UI_CONNECT=60 T_UI_SPAWN=120 T_UI_TURN=600 T_UI_SAVE=30 UI_OUTER=900 UI_KILL_GRACE=15
# R3 讀容器內工作階段紀錄的重試：頁面顯示完成時紀錄可能還沒寫完。共 R3_TRIES 次、每次間隔 R3_RETRY_GAP 秒（約 10 秒）
typeset -gi R3_TRIES=6
typeset -g R3_RETRY_GAP=2
# 清理瀏覽器程序：TERM 後最多等 BROWSER_TERM_WAIT 秒、KILL 後最多等 BROWSER_KILL_WAIT 秒（期間每 0.2 秒重新查詢）
typeset -gi BROWSER_TERM_WAIT=5 BROWSER_KILL_WAIT=3
typeset -gi R5_EXIT=99
typeset -gi F_CLOSE_RPC_TIMEOUT=60 F_CLOSE_OUTER=180 F_CLOSE_POLL_SECS=30
# docker create 沒有回傳容器 ID 時，清理最後要多觀察這麼多秒：建立可能在 Docker 端稍後才完成。
# 觀察完仍沒看到容器，建立結果就是不明，清理回報「無法確認清理完成」並記為清理失敗（第三次審查裁定：保留有限等待，不拉長）
typeset -gi CREATE_SETTLE=10

# ---------- 執行期狀態（先全部宣告，避免 set -u 在清理途中遇到未設定的變數） ----------
typeset -g STAGE=R AUTH_FILE="" TASK_SHA256=""
typeset -g Q4_VERSION=${B2_Q4_VERSION:-v3}
typeset -g Q4_DOC_REL=Q4_第一筆任務草稿.md
if [[ $Q4_VERSION == v4 ]]; then Q4_DOC_REL=Q4_第一筆任務草稿_v4.md; fi
typeset -g RUN_ID="" WORK="" EV="" DIAG="" CHK="" STEPS="" T_OUT="" T_ERR=""
typeset -g NAME="" CID="" NONCE="" OLLAMA_PID=""
typeset -g BATCH_ID="" UI_EXIT=-           # 批次代號；瀏覽器程式的退出碼（沒有跑到就是 -），結束時寫進帳冊
typeset -gi AUTH_STARTED=0                 # 授權檢查通過，批次帳冊的開始紀錄已寫入
typeset -gi OLLAMA_STARTED=0 CONTAINER_PLANNED=0 REACHED_R5=0 B2SH_CLEANUP_DONE=0 B2SH_CLEANUP_FAILED=0 F_HAD_GATE_FAIL=0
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

# Ollama serve 的輸出存成 model-server.log：檔名刻意不含 ollama，免得有人開著這個檔時被程序檢查誤判
b2sh_count_messages() {  # 把 Ollama log 中成功的 /v1/messages 請求數寫進 $T_OUT
  grep -c -E '\| 200 \|.*POST +"/v1/messages' $WORK/model-server.log > $T_OUT 2> /dev/null || true
}

# ---------- R-auth / F-auth：批次授權檢查（第一步；不通過就不啟動 Ollama、容器或瀏覽器） ----------
b2sh_auth() {
  local stg=${1:-$STAGE}
  local step_name="R-auth" auth_path=${AUTH_FILE:-${B2_R_AUTH:-}}
  if [[ $stg == F ]]; then
    step_name="F-auth"
    auth_path=${AUTH_FILE:-${B2_F_AUTH:-}}
  fi
  b2_log "$step_name: 批次授權檢查（授權檔 $auth_path，執行者 $B2_EXECUTOR）"
  local rc=0
  local -a fp_args=() ck_args=()
  if [[ $stg == F ]]; then
    fp_args=(--stage F --q4-version $Q4_VERSION)
    ck_args=(--expected-stage F --q4-version $Q4_VERSION)
  fi
  if ! $PY $TOOLS env-fingerprint $HERE $NODE $CHROME $MODEL_MANIFEST $IMAGE $MODEL $OLLAMA_VERSION $fp_args > $WORK/env.json 2> $T_ERR; then
    if [[ $stg == F ]]; then b2_step 前置 $step_name false "env-fingerprint 失敗：$(<$T_ERR)"; exit 64; fi
    b2_fail 前置 $step_name "env-fingerprint 失敗：$(<$T_ERR)"
  fi
  if ! cp $auth_path $WORK/auth.json 2> $T_ERR; then
    if [[ $stg == F ]]; then b2_step 前置 $step_name false "無法複製授權檔：$(<$T_ERR)"; exit 64; fi
    b2_fail 前置 $step_name "無法複製授權檔：$(<$T_ERR)"
  fi
  $PY $TOOLS auth-check $auth_path $WORK/env.json $BATCHES $RUN_ID $B2_EXECUTOR $ck_args > $WORK/auth-result.json 2> $T_ERR || rc=$?
  if (( rc != 0 )); then
    if [[ $stg == F ]]; then b2_step 前置 $step_name false "授權檢查不通過（rc=$rc，見 auth-result.json）：$(<$WORK/auth-result.json) $(<$T_ERR)"; exit 64; fi
    b2_fail 前置 $step_name "授權檢查不通過（rc=$rc，見 auth-result.json）：$(<$WORK/auth-result.json) $(<$T_ERR)"
  fi
  # 通過時開始紀錄已寫入帳冊；取不到批次代號就無法寫結束紀錄，下一次的授權檢查會因此拒絕
  if ! $PY $TOOLS json-get $WORK/auth-result.json batch_id > $T_OUT 2> $T_ERR; then
    if [[ $stg == F ]]; then b2_step 前置 $step_name false "授權通過（開始紀錄已寫入），但讀不到 batch_id，結束紀錄無法寫入：$(<$WORK/auth-result.json)"; exit 64; fi
    b2_fail 前置 $step_name "授權通過（開始紀錄已寫入），但讀不到 batch_id，結束紀錄無法寫入：$(<$WORK/auth-result.json)"
  fi
  BATCH_ID=$(<$T_OUT)
  AUTH_STARTED=1
  b2_step 前置 $step_name true "批次 $BATCH_ID 授權檢查通過；開始紀錄已寫入帳冊（$(<$WORK/auth-result.json)）"
}

# ---------- R0：前置檢查 ----------
# 查本次以外殘留的瀏覽器程序：指令列含 --user-data-dir=<專案>/.scratch/b2/runs/ 的任何程序。0＝沒有、1＝有（清單在 $T_OUT）、2＝查詢失敗
b2sh_stale_browser() {
  local rc=0 line
  $PS_BIN -axww -o pid=,command= > $T_OUT 2> $T_ERR || rc=$?
  if (( rc != 0 )) || [[ -z "$(<$T_OUT)" ]]; then return 2; fi
  local -a hits=()
  for line in ${(f)"$(<$T_OUT)"}; do
    if [[ $line == *"--user-data-dir=$ROOT/.scratch/b2/runs/"* ]]; then hits+=($line); fi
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
  local step_name=${1:-R0}
  b2_log "$step_name: 前置檢查"
  local f st ollama_cli
  for f in /usr/bin/timeout /usr/bin/memory_pressure /usr/sbin/lsof /usr/bin/curl $D $OLLAMA $TOOLS $TEMPLATE $DOCTOR_BASELINE $MODEL_MANIFEST \
           $NODE $CHROME $UI_DRIVER $UI_DIR/node_modules/playwright-core; do
    if [[ ! -e $f ]]; then b2_fail 前置 $step_name "找不到 $f"; fi
  done
  if [[ $STAGE == F ]]; then
    for f in $HERE/F階段/b2_fcheck.py $F4_CLOSE_DRIVER $HERE/$Q4_DOC_REL; do
      if [[ ! -r $f ]]; then b2_fail 前置 $step_name "找不到或無法讀取 $f"; fi
    done
  fi
  # 前一次執行不能留下瀏覽器程序（查詢失敗也拒絕）
  st=0; b2sh_stale_browser || st=$?
  if (( st == 1 )); then b2_fail 前置 $step_name "有前一次執行留下的瀏覽器程序，請先結束：$(<$T_OUT)"; fi
  if (( st == 2 )); then b2_fail 前置 $step_name "瀏覽器程序查詢失敗：$(<$T_ERR)"; fi
  # 清理函式庫必須是複審核定的版本
  if ! /usr/bin/shasum -a 256 $LIB > $T_OUT 2> $T_ERR; then b2_fail 前置 $step_name "無法計算清理函式庫的雜湊"; fi
  if [[ "$(<$T_OUT)" != $LIB_SHA256\ * ]]; then b2_fail 前置 $step_name "清理函式庫與核定版本的雜湊不同：$(<$T_OUT)"; fi

  # Ollama：版本不低於最低版本、目前沒有任何 Ollama／runner 程序、連接埠沒有被占用
  if ! /usr/bin/timeout 20 $OLLAMA --version > $T_OUT 2>&1; then b2_fail 前置 $step_name "ollama --version 失敗"; fi
  st=0; b2sh_version_at_least $OLLAMA_VERSION $T_OUT || st=$?
  if (( st == 1 )); then b2_fail 前置 $step_name "Ollama 版本 $REPLY 低於最低版本 $OLLAMA_VERSION：$(<$T_OUT)"; fi
  if (( st != 0 )); then b2_fail 前置 $step_name "無法從 ollama --version 的輸出判定版本（最低版本 $OLLAMA_VERSION）：$(<$T_OUT)"; fi
  ollama_cli=$REPLY
  st=0; b2sh_procs || st=$?
  if (( st == 1 )); then b2_fail 前置 $step_name "已有 Ollama／runner 程序，請先結束：$(<$T_OUT)"; fi
  if (( st == 2 )); then b2_fail 前置 $step_name "程序查詢失敗：$(<$T_ERR)"; fi
  local port
  for port in $OLLAMA_PORT $GW_PORT; do
    st=0; b2sh_port_listening $port || st=$?
    if (( st != 0 )); then b2_fail 前置 $step_name "連接埠 $port 已被占用或查詢失敗（狀態 $st）"; fi
  done

  # Docker：映像雜湊符合；除 ALLOWED_OTHER_CONTAINER 外沒有其他容器（腳本不會自行啟動 OrbStack）
  if ! /usr/bin/timeout 30 $D image inspect -f '{{.Id}}' $IMAGE > $T_OUT 2> $T_ERR; then
    b2_fail 前置 $step_name "讀不到映像（OrbStack 沒有執行，或映像不存在）：$(<$T_ERR)"
  fi
  if [[ "$(<$T_OUT)" != $IMAGE ]]; then b2_fail 前置 $step_name "映像雜湊不符：$(<$T_OUT)"; fi
  if ! /usr/bin/timeout 30 $D ps -a --format '{{.Names}}' > $T_OUT 2> $T_ERR; then b2_fail 前置 $step_name "docker ps 失敗：$(<$T_ERR)"; fi
  local others=(${${(f)"$(<$T_OUT)"}:#$ALLOWED_OTHER_CONTAINER})
  if (( ${#others} > 0 )); then b2_fail 前置 $step_name "有其他容器存在：${(j:, :)others}"; fi

  b2sh_check_memory $step_name
  b2_step 前置 $step_name true "Node／Chrome／瀏覽器程式、沒有殘留的瀏覽器程序、映像、Ollama $ollama_cli（最低版本 $OLLAMA_VERSION）、模型標籤、連接埠、容器、記憶體都符合"
}

# ---------- R1 / F1-ollama：啟動 Ollama、打一次 Messages 請求 ----------
b2sh_r1() {
  local step_name=${1:-R1} pfx=${2:-R1}
  b2_log "$step_name: 啟動 Ollama（127.0.0.1:$OLLAMA_PORT）"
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
  if [[ $cmdline != *ollama*serve* ]]; then b2_fail 串接 $step_name "Ollama 程序沒有出現預期的指令列：[$cmdline]"; fi
  b2_register pid $OLLAMA_PID "$cmdline"
  B2_CHILD_PID=""

  local deadline=$(( SECONDS + 60 )) up=0
  while (( SECONDS < deadline )); do
    if /usr/bin/curl -s --max-time 5 -o $EV/${pfx}-version.json http://127.0.0.1:$OLLAMA_PORT/api/version 2> /dev/null; then up=1; break; fi
    sleep 1
  done
  if (( ! up )); then b2_fail 串接 $step_name "Ollama 60 秒內沒有回應 /api/version"; fi
  local st=0; b2sh_version_at_least $OLLAMA_VERSION $EV/${pfx}-version.json || st=$?
  if (( st == 1 )); then b2_fail 串接 $step_name "服務版本 $REPLY 低於最低版本 $OLLAMA_VERSION：$(<$EV/${pfx}-version.json)"; fi
  if (( st != 0 )); then b2_fail 串接 $step_name "無法從 /api/version 的回應判定版本（最低版本 $OLLAMA_VERSION）：$(<$EV/${pfx}-version.json)"; fi
  local ollama_served=$REPLY
  if ! /usr/bin/curl -s --max-time 20 -o $EV/${pfx}-tags.json http://127.0.0.1:$OLLAMA_PORT/api/tags 2> $T_ERR; then b2_fail 串接 $step_name "/api/tags 失敗"; fi
  if ! grep -qF "\"$MODEL\"" $EV/${pfx}-tags.json; then b2_fail 串接 $step_name "/api/tags 沒有 $MODEL"; fi

  # Messages 請求。max_tokens 用 4096：ACPX 實驗中 256 會被 thinking 用完而沒有文字
  printf '{"model":"%s","max_tokens":4096,"messages":[{"role":"user","content":"一年有幾個月？請用一句話回答。"}]}\n' $MODEL > $EV/${pfx}-request.json
  if b2_run /usr/bin/curl -s --max-time $CURL_MAX -o $EV/${pfx}-messages.json -w '%{http_code}' \
       -H 'content-type: application/json' -H 'x-api-key: ollama' -H 'anthropic-version: 2023-06-01' \
       -d @$EV/${pfx}-request.json http://127.0.0.1:$OLLAMA_PORT/v1/messages > $EV/${pfx}-http-code.txt 2> $EV/${pfx}-curl.err; then
    :
  else
    b2_fail 串接 $step_name "Messages 請求失敗或逾時 rc=$?"
  fi
  if [[ "$(<$EV/${pfx}-http-code.txt)" != 200 ]]; then b2_fail 串接 $step_name "Messages 回應 HTTP $(<$EV/${pfx}-http-code.txt)"; fi
  if ! $PY $TOOLS check-messages $EV/${pfx}-messages.json $MODEL > $EV/${pfx}-check.json 2> $T_ERR; then
    b2_fail 串接 $step_name "Messages 回應不符通過條件：$(<$EV/${pfx}-check.json) $(<$T_ERR)"
  fi
  b2sh_check_memory $step_name
  b2_step 串接 $step_name true "Ollama pid=$OLLAMA_PID、服務版本 $ollama_served；HTTP 200、type=message、role=assistant、非空文字、model=$MODEL"
}

# ---------- R2 / F1-container：建立並啟動容器 ----------
b2sh_r2() {
  local step_name=${1:-R2} pfx=${2:-R2}
  b2_log "$step_name: 產生一次性 token 與設定，建立容器 $NAME"
  if ! openssl rand -hex 24 > $WORK/token 2> $T_ERR; then b2_fail 串接 $step_name "產生 token 失敗"; fi
  if ! $PY $TOOLS make-config $TEMPLATE $WORK $MODEL > $T_OUT 2> $T_ERR; then b2_fail 串接 $step_name "產生設定失敗：$(<$T_ERR)"; fi

  # 先記下名稱再建立：就算建立後來不及記下容器 ID，清理仍能用名稱與標籤找到它
  CONTAINER_PLANNED=1
  print -r -- $NAME > $WORK/container.name
  local -a create_args=(
    create --name $NAME --label dot.b2=$RUN_ID --platform linux/arm64 --pull never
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
  if ! b2_run /usr/bin/timeout 60 $D $create_args > $WORK/cid 2> $WORK/create.err; then b2_fail 串接 $step_name "docker create 失敗：$(<$WORK/create.err)"; fi
  CID=$(<$WORK/cid)
  if (( ${#CID} != 64 )) || [[ $CID == *[^0-9a-f]* ]]; then b2_fail 串接 $step_name "docker create 沒有回傳容器 ID：[$CID]"; fi
  if ! b2_run /usr/bin/timeout 60 $D start $CID > $T_OUT 2> $T_ERR; then b2_fail 串接 $step_name "docker start 失敗：$(<$T_ERR)"; fi

  b2_log "$step_name: 等 Control UI 可連線（上限 ${GW_WAIT} 秒）"
  local deadline=$(( SECONDS + GW_WAIT )) up=0
  while (( SECONDS < deadline )); do
    if /usr/bin/curl -s --max-time 5 -o /dev/null -w '%{http_code}' http://127.0.0.1:$GW_PORT/ > $T_OUT 2> /dev/null; then
      if [[ "$(<$T_OUT)" == 200 ]]; then up=1; break; fi
    fi
    sleep 1
  done
  if (( ! up )); then b2_fail 串接 $step_name "Control UI ${GW_WAIT} 秒內沒有回 200"; fi

  # 精簡 Claude Code 工具定義（ACPX 以 --setting-sources=project,local 啟動，須寫入 /tmp/lab/work/.claude/settings.json，
  # 且透過 docker exec 寫入以避免 PID 1 指令列含 claude 字串干擾 F4 殘留程序檢查）
  if ! b2_run /usr/bin/timeout 30 $D exec $CID /bin/sh -c \
       'mkdir -p /tmp/lab/work/.claude && printf %s "{\"permissions\":{\"deny\":[\"*\"]}}" > /tmp/lab/work/.claude/settings.json' \
       > $T_OUT 2> $T_ERR; then
    b2_fail 串接 $step_name "寫入容器內 project settings.json 失敗：$(<$T_ERR)"
  fi

  # 容器要能連到 Mac 上的 Ollama。失敗時不把 Ollama 改綁 0.0.0.0（ACPX 實驗計畫的限制）
  if ! b2_run /usr/bin/timeout 30 $D exec $CID node -e \
       "fetch('http://host.docker.internal:$OLLAMA_PORT/api/version').then(r=>r.text()).then(t=>console.log(t)).catch(e=>{console.error(String(e));process.exit(1)})" \
       > $EV/${pfx}-container-to-ollama.txt 2> $T_ERR; then
    b2_fail 串接 $step_name "容器連不到 host.docker.internal:$OLLAMA_PORT：$(<$T_ERR)"
  fi

  # 官方 doctor：--lint 模式有 findings 時回 1，所以 0 與 1 都要看內容；其他結束碼算失敗
  local rc=0
  b2_run /usr/bin/timeout 180 $D exec $CID node /app/dist/index.js doctor --lint --json > $EV/${pfx}-doctor.json 2> $EV/${pfx}-doctor.err || rc=$?
  if (( rc > 1 )); then b2_fail 串接 $step_name "官方 doctor 執行失敗 rc=$rc"; fi
  if ! $PY $TOOLS check-doctor $EV/${pfx}-doctor.json $DOCTOR_BASELINE > $EV/${pfx}-doctor-check.json 2> $T_ERR; then
    b2_fail 串接 $step_name "官方 doctor 有基準以外的 finding 或錯誤：$(<$EV/${pfx}-doctor-check.json) $(<$T_ERR)"
  fi
  # --- M3:MAIN_SESSION_INIT_START ---
  rc=0
  b2_run /usr/bin/timeout $T_SESSION_CREATE $D exec $CID node /app/dist/index.js gateway call sessions.create --params '{"key":"'"$MAIN_KEY"'"}' --json > $EV/${pfx}-session-create.json 2> $EV/${pfx}-session-create.err || rc=$?
  if (( rc != 0 )); then
    b2_fail 串接 $step_name "主工作階段 sessions.create 失敗 rc=$rc：$(<$EV/${pfx}-session-create.err) $(<$EV/${pfx}-session-create.json)"
  fi
  if ! $PY $TOOLS check-session-create $EV/${pfx}-session-create.json $MAIN_KEY > $EV/${pfx}-session-create-check.json 2> $T_ERR; then
    b2_fail 串接 $step_name "主工作階段 sessions.create 驗證不通過：$(<$EV/${pfx}-session-create-check.json) $(<$T_ERR)"
  fi
  # --- M3:MAIN_SESSION_INIT_END ---
  b2sh_check_memory $step_name
  b2_step 串接 $step_name true "容器 ${CID[1,12]} 已啟動；UI 回 200、容器能連 Ollama、doctor 沒有基準以外的 finding、已初始化主工作階段 $MAIN_KEY"
}

# ---------- R3：由瀏覽器程式在 Control UI 送合成短任務，核對送件端回覆與同一工作階段的 Claude 紀錄 ----------
b2sh_r3() {
  b2sh_check_memory R3
  b2sh_count_messages
  local -i before=$(<$T_OUT) after=0
  print -r -- "請把下面三句話整理成三點條列，並在最後一行原樣寫出代碼 $NONCE：
今天下午三點開會。
會議地點在二樓會議室。
請每個人帶筆電。" > $EV/R3.task.txt
  mkdir -p $EV/R3-ui

  # 先登記瀏覽器資料目錄，再啟動瀏覽器程式：之後不論程式怎麼結束，清理都找得到本次的瀏覽器程序與資料目錄。
  # token 只放在 $WORK/token，由瀏覽器程式讀檔，不放在指令列。
  print -r -- $WORK/browser-profile > $WORK/browser.planned
  b2_log "R3: 啟動瀏覽器程式（外層上限 ${UI_OUTER} 秒，逾時後 ${UI_KILL_GRACE} 秒強制終止）；輸出在 $EV/R3-ui/"
  local -i rc=0
  b2_run /usr/bin/timeout -k $UI_KILL_GRACE $UI_OUTER $NODE $UI_DRIVER \
      --base-url http://127.0.0.1:$GW_PORT --token-file $WORK/token --task-file $EV/R3.task.txt --nonce $NONCE \
      --out-dir $EV/R3-ui --profile-dir $WORK/browser-profile --chrome $CHROME \
      --t-connect $T_UI_CONNECT --t-spawn $T_UI_SPAWN --t-turn $T_UI_TURN --t-save $T_UI_SAVE \
      > $EV/R3-ui.stdout.txt 2> $EV/R3-ui.stderr.txt || rc=$?
  UI_EXIT=$rc
  if (( rc != 0 )); then b2_fail 串接 R3 "瀏覽器程式以退出碼 $rc 結束（0 才是成功；124／137＝外層逾時，見 $EV/R3-ui/result.json 與 R3-ui.stderr.txt）"; fi

  # token 外洩檢查：瀏覽器程式的所有輸出（輸出目錄、標準輸出、錯誤輸出）都不得含 token。回 3＝有命中、2＝掃描本身出錯
  rc=0
  $PY $TOOLS scan-token $WORK/token $EV/R3-ui $EV/R3-ui.stdout.txt $EV/R3-ui.stderr.txt > $EV/R3-scan-token.json 2> $T_ERR || rc=$?
  if (( rc == 3 )); then b2_fail 串接 R3 "瀏覽器程式的輸出含 token：$(<$EV/R3-scan-token.json)"; fi
  if (( rc != 0 )); then b2_fail 串接 R3 "token 掃描失敗 rc=$rc：$(<$EV/R3-scan-token.json) $(<$T_ERR)"; fi

  # 頁面取得的 acpx session id：用在容器內路徑之前先驗證格式（UUID）
  if ! $PY $TOOLS json-get $EV/R3-ui/result.json task.acpx_session_id > $T_OUT 2> $T_ERR; then
    b2_fail 串接 R3 "result.json 沒有 task.acpx_session_id：$(<$T_ERR)"
  fi
  local sid=$(<$T_OUT)
  if [[ ! $sid =~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' ]]; then
    b2_fail 串接 R3 "acpx session id 不是 UUID 格式，不用來組路徑：[${sid[1,80]}]"
  fi

  # 只讀這一個工作階段的紀錄。頁面顯示完成時容器內的紀錄可能還沒寫完，所以讀檔加判定做有上限的重試；
  # 每次嘗試讀到的檔案與判定輸出都保留在 $EV/R3-session/attempt-N/（check-turn 要求檔名是 <id>.jsonl，所以每次一個目錄）
  local -i n ok=0 tried=0
  local ad
  for (( n = 1; n <= R3_TRIES; n++ )); do
    tried=$n
    ad=$EV/R3-session/attempt-$n
    mkdir -p $ad
    b2_run /usr/bin/timeout 15 $D exec $CID cat /tmp/lab/home/.claude/projects/-tmp-lab-work/$sid.jsonl > $ad/$sid.jsonl 2> $ad/read.err || print -r -- "docker exec cat 失敗" >> $ad/read.err
    rc=0
    $PY $TOOLS check-turn $ad/$sid.jsonl $sid $NONCE $EV/R3.task.txt $EV/R3-ui/reply.txt --expected-model $MODEL > $ad/check.json 2> $ad/check.err || rc=$?
    if (( rc == 0 )); then ok=1; break; fi
    if (( n < R3_TRIES )); then sleep $R3_RETRY_GAP; fi
  done
  if (( ! ok )); then
    b2_fail 串接 R3 "工作階段紀錄與送件端回覆核對不通過（共 $tried 次嘗試，每次的檔案在 $EV/R3-session/）：$(<$ad/check.json) $(<$ad/check.err)"
  fi

  b2sh_count_messages
  after=$(<$T_OUT)
  if (( after <= before )); then b2_fail 串接 R3 "Ollama log 沒有新的 /v1/messages 請求（送件前 $before、送件後 $after）"; fi
  b2sh_check_memory R3
  b2_step 串接 R3 true "瀏覽器程式已送件並取得回覆；第 $tried 次讀到的工作階段紀錄（$sid）與送件端回覆核對相符；Ollama log 的 /v1/messages 成功請求由 $before 增為 $after"
}

# ---------- R4：實測證據匯出，從 Mac 端讀回核對 ----------
# 匯出容器內一個目錄：容器端先算 SHA-256 → tar 輸出到 Mac → 解開 → 逐檔比對雜湊 → 內容驗證。
# 內容驗證由 b2_tools.py check-evidence 依種類判定（trajectory｜sqlite｜claude-jsonl）：讀回的必須是預期格式的紀錄，
# 而且裡面有本次任務的代碼。只在任意檔案裡找到代碼不算（純文字檔、打不開的資料庫都不通過）。
# sqlite 這一種只到「候選證據」：代碼出現在資料庫的某個資料列，還不能證明那是本次工作階段的紀錄（見 b2sh_r4 方法 2）。
# 回傳 0＝讀回、核對相符且內容驗證通過；1＝任何一步失敗（原因寫進 $EV/R4/<label>.result.txt）。只能放在 if 或 || 裡呼叫。
b2sh_export_tree() {  # label 容器內基底目錄 子路徑 種類 [ev_dir] [match_task_file] [task_sha256]
  local label=$1 base=$2 sub=$3 kind=$4 ev_dir=${5:-$EV/R4} match_file=${6:-} task_sha=${7:-}
  local out=$ev_dir/$label
  local passed="內容驗證通過"
  local -a extra=() match_args=()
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
    trajectory) extra=($ev_dir/m1-export.json) ;;
    sqlite) extra=($out.opened)         # 完整性檢查在副本上做，不動已核對過雜湊的讀回檔
            passed="候選條件成立，尚未核定為工作階段紀錄驗證" ;;
  esac
  if [[ -n $match_file ]]; then
    match_args=(--match-task-file $match_file)
    if [[ $kind != sqlite && -n $task_sha ]]; then
      match_args+=(--task-sha256 $task_sha)
    fi
    if ! $PY $TOOLS check-evidence $kind $out - $extra $match_args > $out.content.json 2> $out.err; then
      print -r -- "雜湊相符，但內容驗證不通過：$(<$out.content.json) $(<$out.err)" > $out.result.txt; return 1
    fi
    print -r -- "讀回相符：$(<$out.verify.json)；$passed（全文比對）：$(<$out.content.json)" > $out.result.txt
    return 0
  fi
  if ! $PY $TOOLS check-evidence $kind $out $NONCE $extra > $out.content.json 2> $out.err; then
    print -r -- "雜湊相符，但內容驗證不通過：$(<$out.content.json) $(<$out.err)" > $out.result.txt; return 1
  fi
  print -r -- "讀回相符：$(<$out.verify.json)；$passed（代碼 $NONCE）：$(<$out.content.json)" > $out.result.txt
  return 0
}

b2sh_r4() {
  b2_log "R4: 實測證據匯出"
  mkdir -p $EV/R4
  local -i m1=0 m2=0 m3=0
  local key=""

  # 方法 1：官方 sessions export-trajectory（cli/sessions.md「Export a trajectory bundle」）
  if b2_run /usr/bin/timeout 60 $D exec $CID node /app/dist/index.js sessions --all-agents --json > $EV/R4/sessions.json 2> $EV/R4/sessions.err \
     && $PY $TOOLS find-acp-session $EV/R4/sessions.json > $EV/R4/session-key.txt 2> $EV/R4/session-key.err; then
    key=$(<$EV/R4/session-key.txt)
    if b2_run /usr/bin/timeout 180 $D exec $CID node /app/dist/index.js sessions export-trajectory \
         --session-key $key --workspace /tmp/lab/work --json > $EV/R4/m1-export.json 2> $EV/R4/m1-export.err \
       && b2sh_export_tree m1-trajectory /tmp/lab/work/.openclaw trajectory-exports trajectory; then
      m1=1
    fi
  fi
  if (( m1 )); then b2_step 證據保存 R4-M1 true "export-trajectory：$(<$EV/R4/m1-trajectory.result.txt)" info
  else b2_step 證據保存 R4-M1 false "export-trajectory 失敗，細節見 evidence/R4/（sessions.err、session-key.err、m1-export.err、m1-trajectory.result.txt）" info; fi

  # 方法 2：直接讀出 Gateway 的 per-agent SQLite（含 -wal）。Gateway 還在寫入時雜湊可能對不上，所以失敗後重試一次。
  # m2 只在「找到 openclaw-agent.sqlite、integrity_check 回 ok、資料列內有本次任務的代碼」都成立時才是 1。
  # 第三次審查裁定：m2=1 只是候選證據，不計入 R4 判定。檢查會掃過所有資料表，任何一個表（例如設定表）含有代碼都會成立，
  # 不能證明讀回的是本次工作階段的紀錄。要等取得真實的資料表結構與工作階段對應證據、經審查核定後才能計入；
  # 檢查結果裡的 tables（各表的 CREATE 敘述與列數）與 nonce_columns（代碼所在欄位）就是為此保存的。
  b2_run /usr/bin/timeout 60 $D exec $CID find /tmp/lab -name '*.sqlite*' > $EV/R4/sqlite-files.txt 2> $EV/R4/sqlite-files.err || true
  if b2sh_export_tree m2-sqlite /tmp/lab/state agents sqlite; then m2=1
  else
    cp $EV/R4/m2-sqlite.result.txt $EV/R4/m2-sqlite.first-attempt.txt
    sleep 5
    if b2sh_export_tree m2-sqlite /tmp/lab/state agents sqlite; then m2=1; fi
  fi
  if (( m2 )); then b2_step 證據保存 R4-M2 true "SQLite（候選證據，不計入 R4 判定）：$(<$EV/R4/m2-sqlite.result.txt)" info
  else b2_step 證據保存 R4-M2 false "SQLite：$(<$EV/R4/m2-sqlite.result.txt)" info; fi

  # 方法 3：Claude Code 對話紀錄（jsonl）
  if b2sh_export_tree m3-claude-jsonl /tmp/lab/home/.claude projects claude-jsonl; then m3=1; fi
  if (( m3 )); then b2_step 證據保存 R4-M3 true "Claude jsonl：$(<$EV/R4/m3-claude-jsonl.result.txt)" info
  else b2_step 證據保存 R4-M3 false "Claude jsonl：$(<$EV/R4/m3-claude-jsonl.result.txt)" info; fi

  # 其他證據：程序樹、Gateway log（log 可能含 token，清理時會遮蔽）
  if b2_run /usr/bin/timeout 30 $D top $CID -eo pid,ppid,user,args > $EV/R4/process-tree.txt 2> $EV/R4/process-tree.err; then
    b2_step 證據保存 R4-process-tree true "docker top 已保存" info
  else b2_step 證據保存 R4-process-tree false "docker top 失敗：$(<$EV/R4/process-tree.err)" info; fi
  if b2_run /usr/bin/timeout 60 $D logs $CID > $EV/R4/gateway.log 2>&1; then
    b2_step 證據保存 R4-gateway-log true "docker logs 已保存" info
  else b2_step 證據保存 R4-gateway-log false "docker logs 失敗" info; fi
  # 只記錄：Gateway 紀錄裡有沒有同一行含 reply hot path timings、channel=webchat、outcome=completed 的紀錄（樣本只有第一次 R 的一筆）
  local turn_line=0 gwline
  if [[ -s $EV/R4/gateway.log ]]; then
    for gwline in ${(f)"$(<$EV/R4/gateway.log)"}; do
      if [[ $gwline == *'reply hot path timings'* && $gwline == *channel=webchat* && $gwline == *outcome=completed* ]]; then turn_line=1; break; fi
    done
  fi
  if (( turn_line )); then b2_step 證據保存 R4-gateway-turn true "Gateway 紀錄有 webchat 回合完成的 reply hot path timings 一行" info
  else b2_step 證據保存 R4-gateway-turn false "Gateway 紀錄沒有同時含 reply hot path timings、channel=webchat、outcome=completed 的一行（只記錄）" info; fi

  # 判定（計畫草案第 3 節 R4）：至少要有一個方法能讀回 Gateway 工作階段紀錄。目前只有方法 1 算數；
  # 方法 2 是候選證據，核定之前不能單獨讓 R4 通過
  if (( ! m1 )); then
    b2_fail 證據保存 R4 "方法 1 沒有讀回 Gateway 工作階段紀錄，不能進入正式任務（方法 2 候選證據=$m2：尚未核定為工作階段紀錄驗證，不能單獨讓 R4 通過）"
  fi
  b2_step 證據保存 R4 true "讀回 Gateway 工作階段紀錄的方法：export-trajectory=$m1（1＝讀回、雜湊相符且內容驗證通過）；另有 SQLite 候選證據=$m2（不計入判定）、Claude jsonl=$m3"

  # R4-reply（串接組、計入判定）：方法 1 的 ACP 工作階段 key 要等於頁面上的 record id 與 spawn 的 key，
  # 也要等於匯出 manifest 與逐字紀錄事件的 sessionKey；送件端回覆（正規化後）要與同一份匯出內本次回合的 assistant 回覆全文相等（不是「包含」）
  if ! $PY $TOOLS check-gateway-reply $EV/R4/m1-trajectory $NONCE $EV/R3-ui/reply.txt $key $EV/R3-ui/result.json > $EV/R4/reply-check.json 2> $EV/R4/reply-check.err; then
    b2_fail 串接 R4-reply "送件端回覆與 Gateway 匯出核對不通過：$(<$EV/R4/reply-check.json) $(<$EV/R4/reply-check.err)"
  fi
  b2_step 串接 R4-reply true "工作階段 key $key 與頁面及匯出的 manifest 相同，送件端回覆與同一份 Gateway 匯出內本次回合的 assistant 回覆全文相同（正規化後）"
}

# ---------- R5：在 Ollama 與容器都運作中刻意失敗 ----------
b2sh_r5() {
  b2_log "R5: 保存清理前的狀態，然後刻意以 $R5_EXIT 結束"
  pgrep -fl $PROC_PATTERN > $EV/R5-before-procs.txt 2> /dev/null || true
  /usr/sbin/lsof -nP -iTCP:$OLLAMA_PORT -iTCP:$GW_PORT -sTCP:LISTEN > $EV/R5-before-ports.txt 2> /dev/null || true
  /usr/bin/timeout 30 $D ps -a --format '{{.ID}} {{.Names}} {{.Status}}' > $EV/R5-before-containers.txt 2> /dev/null || true
  local running=""
  /usr/bin/timeout 30 $D inspect -f '{{.State.Running}}' $CID > $T_OUT 2> $T_ERR || true
  running=$(<$T_OUT)
  local st=0
  b2_proc_gone $OLLAMA_PID || st=$?
  if [[ $running != true ]] || (( st != 1 )); then
    b2_fail 清理 R5 "演練前提不成立：容器 Running=[$running]、Ollama 程序狀態=$st（1 才是執行中）"
  fi
  REACHED_R5=1
  b2_step 清理 R5 true "Ollama 與容器都在運作中，刻意以 $R5_EXIT 結束；清理結果見 cleanup-report.jsonl"
  exit $R5_EXIT
}

# ---------- F2：正式 Q4 任務送件、Claude 紀錄核對與 C1-C7 格式檢核 ----------
b2sh_f2() {
  b2sh_check_memory F2
  b2sh_count_messages
  local -i before=$(<$T_OUT) after=0
  if ! $PY $TOOLS extract-q4-task $HERE/$Q4_DOC_REL $EV/F2.task.txt --q4-version $Q4_VERSION > $EV/F2-task-meta.json 2> $T_ERR; then
    b2_fail 串接 F2 "extract-q4-task 失敗：$(<$EV/F2-task-meta.json) $(<$T_ERR)"
  fi
  if ! $PY $TOOLS json-get $EV/F2-task-meta.json sha256 > $T_OUT 2> $T_ERR; then
    b2_fail 串接 F2 "讀取 Q4 任務 SHA-256 失敗：$(<$T_ERR)"
  fi
  TASK_SHA256=$(<$T_OUT)
  mkdir -p $EV/F2-ui

  print -r -- $WORK/browser-profile > $WORK/browser.planned
  b2_log "F2: 啟動瀏覽器程式（外層上限 ${UI_OUTER} 秒，逾時後 ${UI_KILL_GRACE} 秒強制終止）；輸出在 $EV/F2-ui/"
  local -i rc=0
  b2_run /usr/bin/timeout -k $UI_KILL_GRACE $UI_OUTER $NODE $UI_DRIVER \
      --base-url http://127.0.0.1:$GW_PORT --token-file $WORK/token --task-file $EV/F2.task.txt --task-sha256 $TASK_SHA256 \
      --out-dir $EV/F2-ui --profile-dir $WORK/browser-profile --chrome $CHROME \
      --t-connect $T_UI_CONNECT --t-spawn $T_UI_SPAWN --t-turn $T_UI_TURN --t-save $T_UI_SAVE \
      > $EV/F2-ui.stdout.txt 2> $EV/F2-ui.stderr.txt || rc=$?
  UI_EXIT=$rc
  if (( rc != 0 )); then b2_fail 串接 F2 "瀏覽器程式以退出碼 $rc 結束（0 才是成功；124／137＝外層逾時，見 $EV/F2-ui/result.json 與 F2-ui.stderr.txt）"; fi

  rc=0
  $PY $TOOLS scan-token $WORK/token $EV/F2-ui $EV/F2-ui.stdout.txt $EV/F2-ui.stderr.txt > $EV/F2-scan-token.json 2> $T_ERR || rc=$?
  if (( rc == 3 )); then b2_fail 串接 F2 "瀏覽器程式的輸出含 token：$(<$EV/F2-scan-token.json)"; fi
  if (( rc != 0 )); then b2_fail 串接 F2 "token 掃描失敗 rc=$rc：$(<$EV/F2-scan-token.json) $(<$T_ERR)"; fi

  if ! $PY $TOOLS json-get $EV/F2-ui/result.json task.acpx_session_id > $T_OUT 2> $T_ERR; then
    b2_fail 串接 F2 "result.json 沒有 task.acpx_session_id：$(<$T_ERR)"
  fi
  local sid=$(<$T_OUT)
  if [[ ! $sid =~ '^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$' ]]; then
    b2_fail 串接 F2 "acpx session id 不是 UUID 格式，不用來組路徑：[${sid[1,80]}]"
  fi

  local -i n ok=0 tried=0
  local ad
  for (( n = 1; n <= R3_TRIES; n++ )); do
    tried=$n
    ad=$EV/F2-session/attempt-$n
    mkdir -p $ad
    b2_run /usr/bin/timeout 15 $D exec $CID cat /tmp/lab/home/.claude/projects/-tmp-lab-work/$sid.jsonl > $ad/$sid.jsonl 2> $ad/read.err || print -r -- "docker exec cat 失敗" >> $ad/read.err
    rc=0
    $PY $TOOLS check-turn $ad/$sid.jsonl $sid - $EV/F2.task.txt $EV/F2-ui/reply.txt --match-task-file $EV/F2.task.txt --task-sha256 $TASK_SHA256 --expected-model $MODEL > $ad/check.json 2> $ad/check.err || rc=$?
    if (( rc == 0 )); then ok=1; break; fi
    if (( n < R3_TRIES )); then sleep $R3_RETRY_GAP; fi
  done
  if (( ! ok )); then
    b2_fail 串接 F2 "工作階段紀錄與送件端回覆核對不通過（共 $tried 次嘗試，每次的檔案在 $EV/F2-session/）：$(<$ad/check.json) $(<$ad/check.err)"
  fi

  b2sh_count_messages
  after=$(<$T_OUT)
  if (( after <= before )); then b2_fail 串接 F2 "Ollama log 沒有新的 /v1/messages 請求（送件前 $before、送件後 $after）"; fi
  b2sh_check_memory F2
  b2_step 串接 F2 true "瀏覽器程式已送出 Q4 任務並取得回覆；第 $tried 次讀到的工作階段紀錄（$sid）與送件端回覆核對相符；Ollama log 的 /v1/messages 成功請求由 $before 增為 $after"

  local -i fchk_rc=0
  $PY $HERE/F階段/b2_fcheck.py check $EV/F2-ui/reply.txt $EV/F2-format.json --q4-doc $HERE/$Q4_DOC_REL > $EV/F2-format.stdout.txt 2> $EV/F2-format.stderr.txt || fchk_rc=$?
  if (( fchk_rc == 0 )); then
    b2_step 格式 F2-format true "Q4 回覆通過 C1–C7 全部格式檢查（見 evidence/F2-format.json）"
  elif (( fchk_rc == 1 )); then
    # --- M5:F2_FORMAT_GATE_START ---
    F_HAD_GATE_FAIL=1
    # --- M5:F2_FORMAT_GATE_END ---
    b2_step 格式 F2-format false "Q4 回覆未通過 C1–C7 格式檢查（繼續執行 F3 證據保存與 F4 關閉，見 evidence/F2-format.json）"
  else
    b2_fail 格式 F2-format "b2_fcheck.py 執行異常 rc=$fchk_rc：$(<$EV/F2-format.stderr.txt)"
  fi
}

# ---------- F3：於 /acp close 之前保存完整證據並核對 Gateway 回覆 ----------
b2sh_f3() {
  b2_log "F3: 實測證據匯出（於 /acp close 之前執行）"
  mkdir -p $EV/F3
  local -i m1=0 m2=0 m3=0 ptree_ok=0 gwlog_ok=0 olog_ok=0
  local key=""

  if b2_run /usr/bin/timeout 60 $D exec $CID node /app/dist/index.js sessions --all-agents --json > $EV/F3/sessions.json 2> $EV/F3/sessions.err \
     && $PY $TOOLS find-acp-session $EV/F3/sessions.json > $EV/F3/session-key.txt 2> $EV/F3/session-key.err; then
    key=$(<$EV/F3/session-key.txt)
    if b2_run /usr/bin/timeout 180 $D exec $CID node /app/dist/index.js sessions export-trajectory \
         --session-key $key --workspace /tmp/lab/work --json > $EV/F3/m1-export.json 2> $EV/F3/m1-export.err \
       && b2sh_export_tree m1-trajectory /tmp/lab/work/.openclaw trajectory-exports trajectory $EV/F3 $EV/F2.task.txt $TASK_SHA256; then
      m1=1
    fi
  fi
  if (( m1 )); then b2_step 證據保存 F3-M1 true "export-trajectory：$(<$EV/F3/m1-trajectory.result.txt)" info
  else b2_step 證據保存 F3-M1 false "export-trajectory 失敗，細節見 evidence/F3/（sessions.err、session-key.err、m1-export.err、m1-trajectory.result.txt）" info; fi

  b2_run /usr/bin/timeout 60 $D exec $CID find /tmp/lab -name '*.sqlite*' > $EV/F3/sqlite-files.txt 2> $EV/F3/sqlite-files.err || true
  if b2sh_export_tree m2-sqlite /tmp/lab/state agents sqlite $EV/F3 $EV/F2.task.txt $TASK_SHA256; then m2=1
  else
    cp $EV/F3/m2-sqlite.result.txt $EV/F3/m2-sqlite.first-attempt.txt 2> /dev/null || true
    sleep 5
    if b2sh_export_tree m2-sqlite /tmp/lab/state agents sqlite $EV/F3 $EV/F2.task.txt $TASK_SHA256; then m2=1; fi
  fi
  if (( m2 )); then b2_step 證據保存 F3-M2 true "SQLite（候選證據，不計入 F3 判定）：$(<$EV/F3/m2-sqlite.result.txt)" info
  else b2_step 證據保存 F3-M2 false "SQLite：$(<$EV/F3/m2-sqlite.result.txt)" info; fi

  if b2sh_export_tree m3-claude-jsonl /tmp/lab/home/.claude projects claude-jsonl $EV/F3 $EV/F2.task.txt $TASK_SHA256; then m3=1; fi
  if (( m3 )); then b2_step 證據保存 F3-M3 true "Claude jsonl：$(<$EV/F3/m3-claude-jsonl.result.txt)" info
  else b2_step 證據保存 F3-M3 false "Claude jsonl：$(<$EV/F3/m3-claude-jsonl.result.txt)" info; fi

  if b2_run /usr/bin/timeout 30 $D top $CID -eo pid,ppid,stat,user,args > $EV/F3/process-tree.txt 2> $EV/F3/process-tree.err && [[ -s $EV/F3/process-tree.txt ]]; then
    ptree_ok=1
    b2_step 證據保存 F3-process-tree true "docker top 已保存" info
  else
    b2_step 證據保存 F3-process-tree false "docker top 失敗或為空：$(<$EV/F3/process-tree.err)" info
  fi
  if b2_run /usr/bin/timeout 60 $D logs $CID > $EV/F3/gateway.log 2>&1 && [[ -s $EV/F3/gateway.log ]]; then
    gwlog_ok=1
    b2_step 證據保存 F3-gateway-log true "docker logs 已保存" info
  else
    b2_step 證據保存 F3-gateway-log false "docker logs 失敗或為空" info
  fi
  local turn_line=0 gwline
  if [[ -s $EV/F3/gateway.log ]]; then
    for gwline in ${(f)"$(<$EV/F3/gateway.log)"}; do
      if [[ $gwline == *'reply hot path timings'* && $gwline == *channel=webchat* && $gwline == *outcome=completed* ]]; then turn_line=1; break; fi
    done
  fi
  if (( turn_line )); then b2_step 證據保存 F3-gateway-turn true "Gateway 紀錄有 webchat 回合完成的 reply hot path timings 一行" info
  else b2_step 證據保存 F3-gateway-turn false "Gateway 紀錄沒有同時含 reply hot path timings、channel=webchat、outcome=completed 的一行（只記錄）" info; fi

  if [[ -s $WORK/model-server.log ]] && cp $WORK/model-server.log $EV/F3/ollama.log 2> $T_ERR; then
    olog_ok=1
    b2_step 證據保存 F3-ollama-log true "Ollama model-server.log 已保存至 evidence/F3/ollama.log" info
  else
    b2_step 證據保存 F3-ollama-log false "Ollama model-server.log 不存在、為空或複製失敗" info
  fi

  if (( m1 && m3 && ptree_ok && gwlog_ok && olog_ok )); then
    b2_step 證據保存 F3 true "F3 必要證據保存完成：export-trajectory=$m1、claude-jsonl=$m3、process-tree=$ptree_ok、gateway-log=$gwlog_ok、ollama-log=$olog_ok（SQLite 候選證據=$m2）"
  else
    F_HAD_GATE_FAIL=1
    b2_step 證據保存 F3 false "F3 必要證據保存不完整：export-trajectory=$m1、claude-jsonl=$m3、process-tree=$ptree_ok、gateway-log=$gwlog_ok、ollama-log=$olog_ok"
  fi

  if (( m1 )); then
    local -i rchk_rc=0
    $PY $TOOLS check-gateway-reply $EV/F3/m1-trajectory - $EV/F2-ui/reply.txt $key $EV/F2-ui/result.json --match-task-file $EV/F2.task.txt --task-sha256 $TASK_SHA256 > $EV/F3/reply-check.json 2> $EV/F3/reply-check.err || rchk_rc=$?
    if (( rchk_rc == 0 )); then
      b2_step 串接 F3-reply true "工作階段 key $key 與頁面及匯出的 manifest 相同，送件端回覆與同一份 Gateway 匯出內本次回合的 assistant 回覆全文相同（正規化後）"
    else
      # --- M5:F3_REPLY_GATE_START ---
      F_HAD_GATE_FAIL=1
      # --- M5:F3_REPLY_GATE_END ---
      b2_step 串接 F3-reply false "送件端回覆與 Gateway 匯出核對不通過：$(<$EV/F3/reply-check.json) $(<$EV/F3/reply-check.err)"
    fi
  else
    F_HAD_GATE_FAIL=1
    b2_step 串接 F3-reply false "方法 1 未成功匯出 trajectory，無法核對 Gateway 回覆"
  fi
}

# ---------- F4：於 F3 之後透過 Control UI（webchat）送 /acp close 並驗證容器內無 claude／acpx／Z 殭屍程序 ----------
b2sh_f4() {
  b2_log "F4: 透過 Control UI（webchat）送出 /acp close 並驗證容器內程序回收"
  local -i close_rc=0 scan_rc=0 top_rc=0 proc_rc=0 chk_rc=0 poll_end=0
  local proc_cmd='for p in /proc/[0-9]*; do [ -r "$p/status" ] || continue; pid=${p#/proc/}; st=$(awk "/^State:/{print \$2}" "$p/status" 2>/dev/null); ppid=$(awk "/^PPid:/{print \$2}" "$p/status" 2>/dev/null); if [ -z "$st" ] || [ -z "$ppid" ]; then [ -e "$p/status" ] || continue; fi; cmd=$(tr "\0" " " < "$p/cmdline" 2>/dev/null); [ -n "$cmd" ] || cmd=$(cat "$p/comm" 2>/dev/null); printf "%s %s %s %s\n" "$pid" "${ppid:-?}" "${st:-?}" "$cmd"; done'
  mkdir -p $EV/F4-ui
  print -r -- $WORK/f4-browser-profile > $WORK/f4-browser.planned
  : > $EV/F4-acp-close.json; : > $EV/F4-acp-close.stdout.txt; : > $EV/F4-acp-close.err
  b2_run /usr/bin/timeout -k $UI_KILL_GRACE $F_CLOSE_OUTER $NODE $F4_CLOSE_DRIVER \
    --base-url http://127.0.0.1:$GW_PORT --token-file $WORK/token \
    --out-dir $EV/F4-ui --profile-dir $WORK/f4-browser-profile --chrome $CHROME \
    --t-connect $T_UI_CONNECT --t-close $F_CLOSE_RPC_TIMEOUT --t-save $T_UI_SAVE \
    > $EV/F4-acp-close.stdout.txt 2> $EV/F4-acp-close.err || close_rc=$?

  if [[ -s $EV/F4-ui/result.json ]] && cp $EV/F4-ui/result.json $EV/F4-acp-close.json; then
    :
  else
    printf '{"schema":"b2f-close-v1","ok":false,"exit_code":%d,"closed_confirmed":false,"error":"F4 關閉驅動未產出 result.json"}\n' $close_rc > $EV/F4-acp-close.json
  fi

  scan_rc=0
  $PY $TOOLS scan-token $WORK/token $EV/F4-ui $EV/F4-acp-close.stdout.txt $EV/F4-acp-close.err > $EV/F4-scan-token.json 2> $T_ERR || scan_rc=$?
  if (( scan_rc == 3 )); then
    b2_log "[F4] F4 關閉驅動的輸出含 token：$(<$EV/F4-scan-token.json)"
    close_rc=47
  elif (( scan_rc != 0 )); then
    b2_log "[F4] F4 token 掃描失敗 rc=$scan_rc：$(<$EV/F4-scan-token.json) $(<$T_ERR)"
    close_rc=47
  fi

  poll_end=$(( SECONDS + F_CLOSE_POLL_SECS ))
  while :; do
    : > $EV/F4-process-tree.txt; : > $EV/F4-process-tree.err
    : > $EV/F4-proc-scan.txt; : > $EV/F4-proc-scan.err
    top_rc=0; proc_rc=0; chk_rc=0
    b2_run /usr/bin/timeout 15 $D top $CID -eo pid,ppid,stat,user,args > $EV/F4-process-tree.txt 2> $EV/F4-process-tree.err || top_rc=$?
    b2_run /usr/bin/timeout 15 $D exec $CID sh -c "$proc_cmd" > $EV/F4-proc-scan.txt 2> $EV/F4-proc-scan.err || proc_rc=$?
    $PY $TOOLS check-f-close $EV/F4-acp-close.json $EV/F4-process-tree.txt $EV/F4-proc-scan.txt --top-rc $top_rc --proc-rc $proc_rc > $EV/F4-close-check.json 2> $EV/F4-close-check.err || chk_rc=$?
    if (( close_rc != 0 || (top_rc == 0 && proc_rc == 0 && chk_rc == 0) || SECONDS >= poll_end )); then break; fi
    sleep 2
  done

  if (( close_rc == 0 && top_rc == 0 && proc_rc == 0 && chk_rc == 0 )); then
    b2_step 清理 F4 true "F4 /acp close（Control UI webchat）成功且容器內無 claude／acpx／Z 殭屍程序（見 evidence/F4-close-check.json）"
  else
    # --- M5:F4_CLOSE_GATE_START ---
    F_HAD_GATE_FAIL=1
    # --- M5:F4_CLOSE_GATE_END ---
    b2_step 清理 F4 false "F4 /acp close 回收不通過（close_rc=$close_rc scan_rc=$scan_rc top_rc=$top_rc proc_rc=$proc_rc chk_rc=$chk_rc）：$(<$EV/F4-close-check.json) $(<$EV/F4-acp-close.err) $(<$EV/F4-process-tree.err) $(<$EV/F4-proc-scan.err)"
  fi
}

# ---------- F5：依前置 gate 決定最終退出碼，交由 EXIT 執行 7 步資源清理 ----------
b2sh_f5() {
  b2_log "F5: 彙總 F 階段所有閘門狀態（F_HAD_GATE_FAIL=$F_HAD_GATE_FAIL）"
  if (( F_HAD_GATE_FAIL == 0 )); then
    b2_step 清理 F5 true "F 階段完成所有步驟與 /acp close 回收，正常結束並交由 EXIT 執行 7 步資源清理"
    exit 0
  else
    b2_step 清理 F5 false "前置階段（格式、證據保存、回覆核對或 F4 回收）存在未通過項，交由 EXIT 清理並以 1 結束"
    exit 1
  fi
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
  /usr/bin/timeout 30 $D ps -a --no-trunc --filter label=dot.b2=$RUN_ID --format '{{.ID}}' > $T_OUT 2> $T_ERR || rc=$?
  out=$(<$T_OUT); err=$(<$T_ERR)
  if (( rc != 0 )); then REPLY="ps by label rc=$rc: $err"; return 2; fi
  ids+=(${(f)out})
  REPLY="${ids[*]}"
  if (( ${#ids} == 0 )); then return 0; fi
  B2SH_CONTAINER_SEEN=1
  return 1
}

# 順序 1.5：瀏覽器程序與資料目錄。在容器之前、終止背景指令之後。
# 查詢本次的瀏覽器程序（字面比對，不是正規表示式；每次 ps 快照排除腳本自己）。登記資料是 $EV/R3-ui/browser.json 的 pid、pgid。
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
typeset -gA B2SH_BROWSER_TRACK=()      # pid -> "pgid 指令列"：每次呼叫 b2sh_cleanup_browser 時重設
b2sh_browser_query() {  # [prof] [bjson] [pfx]
  local prof=${1:-$WORK/browser-profile} rc=0 line out
  local default_bjson=$EV/R3-ui/browser.json
  if [[ $STAGE == F ]]; then default_bjson=$EV/F2-ui/browser.json; fi
  local bjson=${2:-$default_bjson}
  local pfx=${3:-browser}
  B2SH_BROWSER_PIDS=""; B2SH_BROWSER_UNCONFIRMED=""; B2SH_BROWSER_REG_PGID=""
  $PS_BIN -axww -o pid=,pgid=,command= > $T_OUT 2> $T_ERR || rc=$?
  out=$(<$T_OUT)
  if (( rc != 0 )) || [[ -z $out ]]; then
    print -r -- "ps rc=$rc（指令失敗或沒有輸出，都當成查詢失敗）" >> $T_ERR
    return 2
  fi
  # 登記資料
  local reg_pid="" reg_pgid="" registered=0 r1=0 r2=0
  if [[ -e $bjson ]]; then
    $PY $TOOLS json-get $bjson pid > $CHK/${pfx}-reg-pid.txt 2> /dev/null || r1=$?
    $PY $TOOLS json-get $bjson pgid > $CHK/${pfx}-reg-pgid.txt 2> /dev/null || r2=$?
    if (( r1 == 0 )); then reg_pid=$(<$CHK/${pfx}-reg-pid.txt); fi
    if (( r2 == 0 )); then reg_pgid=$(<$CHK/${pfx}-reg-pgid.txt); fi
    if (( r1 != 0 && r2 != 0 )) && $PY -c 'import json,sys;d=json.load(open(sys.argv[1]));sys.exit(0 if isinstance(d,dict) and "pid" in d and "pgid" in d and d["pid"] is None and d["pgid"] is None else 1)' $bjson 2> /dev/null; then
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
  print -rl -- $lines > $CHK/${pfx}-procs.txt
  print -rl -- $track_lines > $CHK/${pfx}-tracked.txt
  print -rl -- $unconf_lines > $CHK/${pfx}-unconfirmed.txt
  print -rl -- $foreign_lines > $CHK/${pfx}-foreign.txt
  if (( ${#conf} == 0 && ${#unconf} == 0 )); then return 0; fi
  B2SH_BROWSER_PIDS="${conf[*]}"
  B2SH_BROWSER_UNCONFIRMED="${unconf[*]}"
  if (( ${#unconf} > 0 )); then B2SH_BROWSER_REG_PGID=$reg_pgid; fi
  return 1
}

b2sh_cleanup_browser() {  # [prof] [bjson] [step_name] [planned_file]
  local prof=${1:-$WORK/browser-profile}
  local default_bjson=$EV/R3-ui/browser.json
  if [[ $STAGE == F ]]; then default_bjson=$EV/F2-ui/browser.json; fi
  local bjson=${2:-$default_bjson}
  local step_name=${3:-browser}
  local planned=${4:-$WORK/browser.planned}
  local pid st=0 i
  B2SH_BROWSER_TRACK=()
  if [[ $step_name == browser ]]; then
    if [[ ! -e $planned ]]; then b2_report browser true "瀏覽器沒有啟動（沒有登記資料目錄）"; return 0; fi
  else
    if [[ ! -e $planned && ! -e $prof ]]; then return 0; fi
  fi
  b2sh_browser_query "$prof" "$bjson" "$step_name" || st=$?
  if (( st == 2 )); then b2sh_cleanup_fail "$step_name" "程序查詢失敗，無法確認瀏覽器已退出；資料目錄保留：$(<$T_ERR)"; return 1; fi
  if (( st == 1 )); then
    if [[ -n $B2SH_BROWSER_PIDS ]]; then
      b2_report "$step_name" true "查到本次的瀏覽器程序（pid $B2SH_BROWSER_PIDS），先送 TERM"
      for pid in ${=B2SH_BROWSER_PIDS}; do kill -TERM $pid 2> /dev/null || true; done   # 只對查到的 pid；不用程式名稱終止
    else
      b2_report "$step_name" true "登記的程序群組 $B2SH_BROWSER_REG_PGID 仍有成員（pid $B2SH_BROWSER_UNCONFIRMED），但主程序已不在、無法確認身分，不送訊號"
    fi
    for (( i = 0; i < BROWSER_TERM_WAIT * 5; i++ )); do
      sleep 0.2
      st=0; b2sh_browser_query "$prof" "$bjson" "$step_name" || st=$?
      if (( st != 1 )); then break; fi
    done
    if (( st == 1 )) && [[ -n $B2SH_BROWSER_PIDS ]]; then
      b2_report "$step_name" true "TERM 後仍有程序（pid $B2SH_BROWSER_PIDS），改送 KILL"
      for pid in ${=B2SH_BROWSER_PIDS}; do kill -KILL $pid 2> /dev/null || true; done   # 當下查到的已確認 pid（含主程序消失後仍被追蹤的成員）
      for (( i = 0; i < BROWSER_KILL_WAIT * 5; i++ )); do
        sleep 0.2
        st=0; b2sh_browser_query "$prof" "$bjson" "$step_name" || st=$?
        if (( st != 1 )); then break; fi
      done
    fi
  fi
  # 最後一次查詢的結果才算數
  if (( st == 2 )); then b2sh_cleanup_fail "$step_name" "終止後的程序查詢失敗，無法確認瀏覽器已退出；資料目錄保留：$(<$T_ERR)"; return 1; fi
  if (( st == 1 )); then
    if [[ -n $B2SH_BROWSER_PIDS ]]; then b2sh_cleanup_fail "$step_name" "仍有瀏覽器程序無法確認退出（pid $B2SH_BROWSER_PIDS）；資料目錄保留"; fi
    if [[ -n $B2SH_BROWSER_UNCONFIRMED ]]; then b2sh_cleanup_fail "$step_name" "登記的程序群組 $B2SH_BROWSER_REG_PGID 仍有成員（pid $B2SH_BROWSER_UNCONFIRMED），但主程序已不在、無法確認身分，沒有送訊號；資料目錄保留"; fi
    return 1
  fi
  b2_report "$step_name" true "已確認本次的瀏覽器程序都已退出"
  rm -rf $prof 2> $T_ERR || true
  if [[ -e $prof ]]; then b2sh_cleanup_fail "$step_name" "資料目錄刪除失敗，仍存在：$(<$T_ERR)"; return 1; fi
  b2_report "$step_name" true "資料目錄已刪除"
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
  /usr/bin/timeout 30 $D inspect -f '{{.Id}} {{.Name}} {{index .Config.Labels "dot.b2"}} {{.State.Status}}' $id > $T_OUT 2> $T_ERR || rc=$?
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

# 順序 5：遮蔽 log、刪除 token（遮蔽範圍 $EV 涵蓋 R3-ui/、瀏覽器程式的標準輸出與錯誤輸出、R3-session/）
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
    b2sh_cleanup_fail container-final "cannot confirm cleanup complete: docker create outcome unknown (no container ID recorded, container not seen within ${settle}s); absent at last check only, it may still appear as name=$NAME label=dot.b2=$RUN_ID"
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
    if [[ $STAGE == F ]] && [[ -e $WORK/f4-browser.planned || -e $WORK/f4-browser-profile ]]; then
      b2sh_cleanup_browser $WORK/f4-browser-profile $EV/F4-ui/browser.json f4-browser $WORK/f4-browser.planned
    fi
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
  local -a sum_args=() close_args=()
  if [[ $STAGE == F ]]; then
    sum_args=(--stage F --format-json $EV/F2-format.json --close-json $EV/F4-close-check.json)
    close_args=(--stage F)
  fi
  if $PY $TOOLS summary $WORK $orig $final $failed $REACHED_R5 $sum_args > $WORK/summary.txt 2> $T_ERR; then
    print -r -- "$(<$WORK/summary.txt)"
  else
    print -u2 "summary 產生失敗：$(<$T_ERR)；請直接看 $WORK/steps.jsonl 與 cleanup-report.jsonl"
  fi
  # 批次帳冊的結束紀錄（清理與 summary 之後）：開始紀錄已寫入才寫；退出碼規則不受影響
  if (( AUTH_STARTED )); then
    local arc=0
    $PY $TOOLS auth-close $BATCHES $BATCH_ID $RUN_ID $orig $final $failed $UI_EXIT $WORK/summary.json $close_args > $WORK/auth-close.json 2> $T_ERR || arc=$?
    if (( arc == 0 )); then b2_report auth-close true "批次帳冊的結束紀錄已寫入：$(<$WORK/auth-close.json)"
    else
      b2_report auth-close false "non-blocking: auth-close rc=$arc"
      print -u2 "批次帳冊的結束紀錄沒有寫入（$RUN_ID，auth-close rc=$arc）：$(<$T_ERR)；下一次的授權檢查會因此拒絕"
    fi
  fi
  print -r -- "本次結果目錄：$WORK"
  exit $final
}

# ================= 主流程 =================
if [[ ( ${1:-} != R && ${1:-} != F ) || $# -ne 1 ]]; then
  print -u2 "用法：B2_R_AUTH=<批次授權檔路徑> B2_EXECUTOR=<agent｜user> zsh b2.sh R
  或：B2_F_AUTH=<批次授權檔路徑> B2_EXECUTOR=<agent｜user> zsh b2.sh F"
  exit 64
fi
STAGE=$1
if [[ $Q4_VERSION != v3 && $Q4_VERSION != v4 ]]; then
  print -u2 "B2_Q4_VERSION 必須是 v3 或 v4，實際為：$Q4_VERSION"
  exit 64
fi
if [[ $Q4_VERSION == v4 ]]; then Q4_DOC_REL=Q4_第一筆任務草稿_v4.md; else Q4_DOC_REL=Q4_第一筆任務草稿.md; fi
if [[ $STAGE == R ]]; then
  if [[ -z ${B2_R_AUTH:-} || -z ${B2_EXECUTOR:-} ]]; then
    print -u2 "R 階段需要批次授權才能啟動：請設定 B2_R_AUTH（批次授權檔路徑）與 B2_EXECUTOR（執行者宣告）。"
    exit 64
  fi
  AUTH_FILE=$B2_R_AUTH
else
  if [[ -z ${B2_F_AUTH:-} || -z ${B2_EXECUTOR:-} ]]; then
    print -u2 "F 階段需要批次授權才能啟動：請設定 B2_F_AUTH（批次授權檔路徑）與 B2_EXECUTOR（執行者宣告）。"
    exit 64
  fi
  AUTH_FILE=$B2_F_AUTH
fi
if [[ ! -r $AUTH_FILE ]]; then print -u2 "授權檔不存在或無法讀取：$AUTH_FILE"; exit 64; fi
typeset -g AUTH_STAGE_GOT=""
if ! AUTH_STAGE_GOT=$($PY $TOOLS auth-stage $AUTH_FILE 2>/dev/null); then
  print -u2 "授權檔 stage 解析失敗（不建立結果目錄）：$AUTH_FILE"
  exit 64
fi
if [[ $AUTH_STAGE_GOT != $STAGE ]]; then
  print -u2 "授權檔 stage ($AUTH_STAGE_GOT) 與執行階段 ($STAGE) 不符，禁止混用（不建立結果目錄）：$AUTH_FILE"
  exit 64
fi
if [[ ! -r $LIB ]]; then print -u2 "找不到清理函式庫：$LIB"; exit 66; fi
if [[ $STAGE == R ]]; then
  # R3 的上限（外層上限＋強制終止寬限＋讀紀錄的重試）要遠小於看門狗的 45 分鐘
  if (( UI_OUTER + UI_KILL_GRACE + R3_TRIES * 20 >= WATCHDOG_SECS )); then print -u2 "R3 的時限設定超過看門狗上限"; exit 64; fi
  RUN_ID=R-$(print -rnP -- '%D{%Y%m%d-%H%M%S}')
else
  # F2＋F4 的上限要遠小於看門狗的 45 分鐘
  if (( UI_OUTER + UI_KILL_GRACE + R3_TRIES * 20 + F_CLOSE_OUTER + UI_KILL_GRACE + F_CLOSE_POLL_SECS >= WATCHDOG_SECS )); then print -u2 "F 階段時限設定超過看門狗上限"; exit 64; fi
  RUN_ID=F-$(print -rnP -- '%D{%Y%m%d-%H%M%S}')
fi
WORK=$ROOT/.scratch/b2/runs/$RUN_ID
if [[ -e $WORK ]]; then print -u2 "結果目錄已存在，不覆蓋：$WORK"; exit 73; fi
EV=$WORK/evidence; DIAG=$WORK/diag; CHK=$WORK/cleanup-check
STEPS=$WORK/steps.jsonl; T_OUT=$WORK/.b2sh-out; T_ERR=$WORK/.b2sh-err
NAME=dot-b2-$RUN_ID
if [[ $STAGE == R ]]; then NONCE=B2R-${RUN_ID#R-}; else NONCE=""; fi
mkdir -p $EV $DIAG $CHK
: > $STEPS; : > $T_OUT; : > $T_ERR

source $LIB
b2_init_state $WORK

# 清理保護：寫在最外層（zsh 在函式內設定的 EXIT trap 會在函式返回時就觸發），先於任何資源
# 與計畫草案第四版第 5 節的四行相比，多了 B2_SIG_EXIT（函式庫宣告）：實測 zsh 5.9 在「函式內的前景外部指令」執行中收到
# TERM／INT 時，訊號 trap 的 exit 會在函式返回途中再觸發 ZERR，使退出碼變成 254（$? 為 -2）。清理仍會執行，
# 但退出碼不對。b2.sh 的步驟都在函式內，所以讓 ZERR 沿用訊號 trap 記下的退出碼。
# 正式測試集的重現與修正案例：清理保護最小測試的 oldtrap_term_fg_in_func（254）與 term_fg_in_func（143）等四筆
trap 'B2_SIG_EXIT=130; exit 130' INT       # INT／TERM 只負責結束腳本，不在這裡清理
trap 'B2_SIG_EXIT=143; exit 143' TERM
trap 'exit ${B2_SIG_EXIT:-$?}' ZERR        # 取代 set -e：指令失敗時以原失敗碼結束
trap 'b2sh_on_exit' EXIT                   # 唯一的清理入口

b2_start_watchdog $WATCHDOG_SECS
b2_log "B2 $STAGE 開始：$RUN_ID；授權檔：$AUTH_FILE；執行者：$B2_EXECUTOR"

if [[ $STAGE == R ]]; then
  b2sh_auth R    # 第一步：授權檢查不通過就在這裡結束，不啟動 Ollama、容器或瀏覽器
  b2sh_r0 R0
  b2sh_r1 R1 R1
  b2sh_r2 R2 R2
  b2sh_r3
  b2sh_r4
  b2sh_r5
else
  b2sh_auth F
  b2sh_r0 F0
  b2sh_r1 F1-ollama F1
  b2sh_r2 F1-container F1
  b2sh_f2
  b2sh_f3
  b2sh_f4
  b2sh_f5
fi
