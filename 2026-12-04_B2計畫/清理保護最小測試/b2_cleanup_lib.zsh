# b2_cleanup_lib.zsh — B2 清理保護（供 b2.sh source）
# 設計：INT／TERM 只負責以 130／143 結束；ZERR 以原失敗碼結束；EXIT 是唯一的清理入口。
# 不使用 set -e：實測 zsh 5.9 在 errexit 下，函式內失敗或在函式內收到訊號時 exit，EXIT trap 不會執行。
# 清理程式不能依賴 $(...)、( ... )、管線的退出狀態：實測 zsh 5.9 在腳本結束時的 EXIT trap 內，
# $(...) 與 ( ... ) 的狀態一律是 0；管線開了 pipefail 也無法可靠反映前段失敗（false | true 回 0）。
# 清理步驟一律直接執行指令，輸出與錯誤先寫檔再讀回。
# 清理可重複呼叫（完成旗標＋狀態檔逐項移除）；最終退出碼：原始非 0 就保留，原始為 0 但清理失敗回 70。

typeset -g B2_STATE B2_REPORT B2_EFFECTS
typeset -gi B2_CLEANUP_DONE=0 B2_CLEANUP_FAILED=0
typeset -g B2_CHILD_PID="" B2_WATCHDOG_PID="" B2_QUERY_ERR="" B2_SIG_EXIT=""

b2_init_state() {   # $1 = 工作目錄
  B2_STATE=$1/state; B2_REPORT=$1/cleanup-report.jsonl; B2_EFFECTS=$1/effects.log
  B2_OUT=$1/.cleanup-out; B2_ERR=$1/.cleanup-err
  : > $B2_STATE; : > $B2_REPORT
}
# 注意：zsh 在函式內設定的 EXIT trap 會在函式返回時就觸發，
# 所以 trap 必須寫在 b2.sh 最外層（見 case.zsh），不能包進函式：
#   set -u; setopt pipefail
#   trap 'B2_SIG_EXIT=130; exit 130' INT; trap 'B2_SIG_EXIT=143; exit 143' TERM
#   trap 'exit ${B2_SIG_EXIT:-$?}' ZERR; trap 'b2_on_exit' EXIT
# 訊號 trap 要先記下 B2_SIG_EXIT、ZERR 要沿用它：實測 zsh 5.9 用 trap 'exit $?' ZERR 時，函式內的前景外部指令
# 執行中收到 TERM／INT，訊號 trap 的 exit 會在函式返回途中再觸發 ZERR，退出碼變成 254（清理仍會執行）。

# 把文字整理成可以放進 JSON 字串的一行，結果放在 REPLY（不用 $(...)，清理時也能用）：
# 反斜線換成斜線、雙引號換成單引號、控制字元（含換行）換成空白。
b2_json_text() {
  local q="'"
  REPLY=${${${1//\\//}//\"/$q}//[[:cntrl:]]/ }
}

b2_report() {  # step ok detail
  local step detail
  b2_json_text "$1"; step=$REPLY
  b2_json_text "$3"; detail=$REPLY
  printf '{"step":"%s","ok":%s,"detail":"%s"}\n' "$step" "$2" "$detail" >> $B2_REPORT
}

b2_register() {  # kind id match...
  print -r -- "$*" >> $B2_STATE
}

b2_run() {  # 長指令放背景再 wait，讓訊號不必等前景指令結束
  "$@" &
  B2_CHILD_PID=$!
  wait $B2_CHILD_PID
  local rc=$?
  B2_CHILD_PID=""
  return $rc
}

b2_start_watchdog() {  # $1 = 秒數
  local parent=$$
  ( sleep $1; kill -TERM $parent ) &
  B2_WATCHDOG_PID=$!
}

# 回傳 0＝已退出（不存在或已成殭屍）、1＝仍在執行、2＝查詢失敗（原因寫入 B2_QUERY_ERR）。
# 只有 ps 回 1 且沒有任何輸出與錯誤訊息，才判定程序不存在（macOS ps 查無程序時的行為）；
# 其他非 0 結果一律當查詢失敗，不能當成已退出。
b2_proc_gone() {
  ps -o stat= -p $1 > $B2_OUT 2> $B2_ERR
  local rc=$?
  local st=$(<$B2_OUT) err=$(<$B2_ERR)
  st=${st//[[:space:]]/}
  if (( rc == 0 )) && [[ -n $st ]]; then
    [[ $st == Z* ]] && return 0
    return 1
  fi
  (( rc == 1 )) && [[ -z $st && -z ${err//[[:space:]]/} ]] && return 0
  B2_QUERY_ERR="ps rc=$rc: ${err//$'\n'/ }"
  return 2
}

b2_wait_gone() {  # pid 秒數；回傳同 b2_proc_gone：0 已退出、1 時限內未退出、2 查詢失敗
  local i rc
  for (( i = 0; i < $2 * 10; i++ )); do
    b2_proc_gone $1; rc=$?
    (( rc != 1 )) && return $rc
    sleep 0.1
  done
  b2_proc_gone $1
}

# 終止單一程序並確認確實退出：TERM → 等待寬限 → KILL → 再確認。
# 只有確認退出才回 0；送訊號失敗、仍在執行、或查詢失敗而無法確認，都回 1 並寫入失敗報告。
b2_terminate() {  # pid 標籤
  local pid=$1 label=$2 err rc forced=false
  b2_proc_gone $pid; rc=$?
  if (( rc == 0 )); then b2_report "$label" true "already gone"; return 0; fi
  if (( rc == 2 )); then b2_report "$label" false "status query failed before TERM: $B2_QUERY_ERR"; return 1; fi
  if ! kill -TERM $pid 2>$B2_ERR; then
    err=$(<$B2_ERR); b2_report "$label" false "TERM failed: $err"; return 1
  fi
  b2_wait_gone $pid ${B2_TERM_GRACE:-30}; rc=$?
  if (( rc == 2 )); then b2_report "$label" false "status query failed after TERM: $B2_QUERY_ERR"; return 1; fi
  if (( rc == 1 )); then
    forced=true
    if ! kill -KILL $pid 2>$B2_ERR; then
      err=$(<$B2_ERR); b2_report "$label" false "KILL failed: $err"; return 1
    fi
    b2_wait_gone $pid 5; rc=$?
    if (( rc == 2 )); then b2_report "$label" false "status query failed after KILL: $B2_QUERY_ERR"; return 1; fi
    if (( rc == 1 )); then b2_report "$label" false "still running after KILL"; return 1; fi
  fi
  b2_report "$label" true "terminated forced=$forced"
  return 0
}

b2_cleanup() {
  setopt localoptions localtraps
  trap - ZERR                 # 清理中的失敗由清理自己記錄（直接呼叫時也適用）
  (( B2_CLEANUP_DONE )) && return 0
  B2_CLEANUP_DONE=1
  [[ -n ${SLOW_CLEANUP:-} ]] && sleep $SLOW_CLEANUP   # 測試用：製造清理期間收到訊號的時間窗
  local keep=() p

  if [[ -n $B2_WATCHDOG_PID ]]; then
    # 先記下子程序，再停看門狗本身（先停子程序的話，看門狗會接著執行 kill 並自行結束），最後停子程序
    pgrep -P $B2_WATCHDOG_PID > $B2_OUT 2>/dev/null
    local wd_children=(${(f)"$(<$B2_OUT)"})
    if b2_terminate $B2_WATCHDOG_PID "watchdog $B2_WATCHDOG_PID"; then B2_WATCHDOG_PID=""
    else keep+="watchdog $B2_WATCHDOG_PID"; B2_CLEANUP_FAILED=1; fi
    for p in $wd_children; do
      b2_terminate $p "watchdog-child $p" || { keep+="watchdog-child $p"; B2_CLEANUP_FAILED=1; }
    done
  fi
  if [[ -n $B2_CHILD_PID ]]; then
    if b2_terminate $B2_CHILD_PID "child $B2_CHILD_PID"; then
      print "child-killed $B2_CHILD_PID" >> $B2_EFFECTS; B2_CHILD_PID=""
    else keep+="child $B2_CHILD_PID"; B2_CLEANUP_FAILED=1; fi
  fi

  local line kind id rest prc state_keep=()
  while IFS= read -r line; do
    kind=${line%% *}; rest=${line#* }; id=${rest%% *}
    case $kind in
      pid)  # 只在 PID 仍是當初登記的指令時才終止
        b2_proc_gone $id; prc=$?
        if (( prc == 0 )); then b2_report "pid $id" true "already gone"
        elif (( prc == 2 )); then
          b2_report "pid $id" false "status query failed: $B2_QUERY_ERR"; state_keep+=$line; B2_CLEANUP_FAILED=1
        elif ps -o command= -p $id > $B2_OUT 2>/dev/null; [[ "$(<$B2_OUT)" != "${rest#* }" ]]; then
          b2_report "pid $id" false "identity mismatch, not killed"; state_keep+=$line; B2_CLEANUP_FAILED=1
        elif b2_terminate $id "pid $id"; then print "killed $id" >> $B2_EFFECTS
        else state_keep+=$line; B2_CLEANUP_FAILED=1
        fi ;;
      bogus) b2_report "bogus $id" false "simulated failure"; state_keep+=$line; B2_CLEANUP_FAILED=1 ;;
    esac
  done < $B2_STATE
  print -l -- $state_keep > $B2_STATE   # 失敗的資源留在狀態檔
  keep+=($state_keep)
  (( B2_CLEANUP_FAILED )) && print -u2 "CLEANUP INCOMPLETE: ${(j:; :)keep}"
  return $B2_CLEANUP_FAILED
}

b2_on_exit() {
  local orig=$?
  trap '' INT TERM            # 清理期間忽略重複訊號，避免清理被中斷
  trap - ZERR                 # 清理步驟的失敗由 cleanup 自行記錄，不能再觸發 exit
  b2_cleanup
  local final=$orig
  (( orig == 0 && B2_CLEANUP_FAILED )) && final=70
  b2_report exit true "orig=$orig final=$final cleanup_failed=$B2_CLEANUP_FAILED"
  exit $final
}
