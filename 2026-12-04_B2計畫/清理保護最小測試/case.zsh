#!/bin/zsh
# 用法：case.zsh <情境> <工作目錄>；只建立假資源（sleep 程序），不啟動任何服務
set -u
setopt pipefail
SCEN=$1 WORK=$2
source ${0:A:h}/b2_cleanup_lib.zsh
b2_init_state $WORK
if [[ $SCEN == oldtrap_* ]]; then
  # 第四版以前的寫法，只保留給重現案例：函式內的前景指令收到訊號時會以 254 結束
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit $?' ZERR
else
  trap 'B2_SIG_EXIT=130; exit 130' INT
  trap 'B2_SIG_EXIT=143; exit 143' TERM
  trap 'exit ${B2_SIG_EXIT:-$?}' ZERR
fi
trap 'b2_on_exit' EXIT
print started > $WORK/marker
sleep 1000 & b2_register pid $! "sleep 1000"; RES_PID=$!
print ready >> $WORK/marker
case $SCEN in
  normal) ;;
  fail_top) false ;;
  exit3) exit 3 ;;
  term_loop) for i in {1..100}; do sleep 0.1; done ;;
  term_fg) sleep 3 ;;
  fail_in_func) f() { false; print notreached >> $WORK/marker }; f ;;
  timeout_in_func) f() { /usr/bin/timeout 1 sleep 5 }; f ;;
  conditionals) if false; then :; fi; false || true; [[ -n "" ]] && print x ;;
  term_wait|int_wait) b2_run sleep 30 ;;
  cleanup_fail) b2_register bogus x ;;
  cleanup_fail_exit3) b2_register bogus x; exit 3 ;;
  double) b2_cleanup; print between >> $WORK/marker ;;
  term_during_cleanup) b2_run sleep 30 ;;
  watchdog) b2_start_watchdog 2; b2_run sleep 30 ;;
  watchdog_normal) b2_start_watchdog 30 ;;
  # 以下用同名函式取代 kill 內建指令，模擬終止失敗（函式只在本測試腳本內生效）
  kill_fail) kill() { if [[ $1 == -TERM && $2 == $RES_PID ]]; then print -u2 "kill: simulated EPERM"; return 1; fi; builtin kill "$@"; } ;;
  kill_noop) kill() { if [[ $2 == $RES_PID && $1 != -0 ]]; then return 0; fi; builtin kill "$@"; } ;;
  child_kill_fail) kill() { if [[ $1 == -TERM && $2 == $B2_CHILD_PID ]]; then return 1; fi; builtin kill "$@"; }; b2_run sleep 30 ;;
  watchdog_kill_fail) b2_start_watchdog 30; kill() { if [[ $1 == -TERM && $2 == $B2_WATCHDOG_PID ]]; then return 1; fi; builtin kill "$@"; } ;;
  # 以同名函式取代 ps，模擬程序狀態查詢失敗（回 2）：前者一開始就失敗，後者送出 TERM 後才失敗
  ps_fail) ps() { if [[ "$*" == *"-p $RES_PID"* ]]; then print -u2 "ps: simulated failure"; return 2; fi; command ps "$@"; } ;;
  ps_fail_after_term) kill() { builtin kill "$@"; local r=$?; [[ $1 == -TERM && $2 == $RES_PID ]] && PS_BROKEN=1; return $r; }
    ps() { if (( ${PS_BROKEN:-0} )) && [[ "$*" == *"-p $RES_PID"* ]]; then print -u2 "ps: simulated failure"; return 2; fi; command ps "$@"; } ;;
  # 複審補測後納入：ps 回 1 但帶錯誤訊息（不能當成程序不存在）；TERM 沒有作用、送出 KILL 後查詢才失敗
  ps_one_error) ps() { if [[ "$*" == *"-p $RES_PID"* ]]; then print -u2 "ps: simulated failure"; return 1; fi; command ps "$@"; } ;;
  ps_after_kill)
    kill() {
      if [[ $2 == $RES_PID && $1 == -TERM ]]; then return 0; fi
      builtin kill "$@"; local r=$?
      [[ $1 == -KILL && $2 == $RES_PID ]] && PS_BROKEN=1
      return $r
    }
    ps() { if (( ${PS_BROKEN:-0} )) && [[ "$*" == *"-p $RES_PID"* ]]; then print -u2 "ps: simulated failure"; return 2; fi; command ps "$@"; } ;;
  # 函式內的前景外部指令執行中收到訊號：原寫法（oldtrap_）以 254 結束，修正後是 143／130
  oldtrap_term_fg_in_func|oldtrap_int_fg_in_func|term_fg_in_func|int_fg_in_func)
    f() { sleep 3; print notreached >> $WORK/marker }; f ;;
  # 報告文字含雙引號、反斜線、換行、定位字元時，清理報告仍須是合法的 JSON
  report_quotes) ps() { if [[ "$*" == *"-p $RES_PID"* ]]; then print -ru2 -- 'ps: "simulated" fail\ure'; print -ru2 -- $'second\tline'; return 2; fi; command ps "$@"; }
    b2_report 'direct "step"' true $'detail with "quotes", back\\slash,\ttab and\nnewline' ;;
  term_ignored) zsh -c 'trap "" TERM; exec sleep 1001' & b2_register pid $! "sleep 1001" ;;
esac
print after >> $WORK/marker
