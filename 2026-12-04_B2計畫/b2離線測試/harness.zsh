#!/bin/zsh
# R3 自動化後：瀏覽器程式換成假程式（NODE=/bin/zsh、UI_DRIVER=fake_ui_driver.zsh，行為由 FAKE_UI_* 環境變數決定），
# 程序查詢指令 PS_BIN 可用 FAKE_PS_BIN 換成假的；各步時限可用 H_UI_OUTER／H_UI_GRACE 縮短。
# 用法：harness.zsh <情境> <工作目錄>（由 run_offline_tests.py 呼叫）
# 當場從 b2.sh 切出「主流程」以前的函式定義，trap 也直接取自 b2.sh，用假資源（sleep 1234）與假的 docker
# 跑清理、等待與 R4 判定。不執行 b2.sh 的主流程；D 一律指向 fake_docker.zsh、OLLAMA 指向 /usr/bin/false，
# 所以不會呼叫真正的 Docker／Ollama，也不啟動任何服務。
SCEN=$1; W=$2
H_DIR=${0:A:h}; REAL=${H_DIR:h}
sed '/^# ================= 主流程/,$d' $REAL/b2.sh > $W/b2.defs.zsh
source $W/b2.defs.zsh
# b2.sh 用 $0 推算路徑，被 source 時會指到工作目錄，這裡改回實際位置
HERE=$REAL; ROOT=${REAL:h}
LIB=$REAL/清理保護最小測試/b2_cleanup_lib.zsh; TOOLS=$REAL/b2_tools.py
TEMPLATE=$ROOT/2026-11-19_G3官方doctor候選_程序識別/config-template.json
DOCTOR_BASELINE=$ROOT/2026-12-04_ACPX小實驗/證據/官方doctor.json
D=$H_DIR/fake_docker.zsh; OLLAMA=/usr/bin/false
NODE=/bin/zsh; UI_DRIVER=$H_DIR/fake_ui_driver.zsh; CHROME=/usr/bin/true; UI_DIR=$REAL/ui-driver
PS_BIN=${FAKE_PS_BIN:-/bin/ps}
if [[ -n ${H_UI_OUTER:-} ]]; then UI_OUTER=$H_UI_OUTER; fi
if [[ -n ${H_UI_GRACE:-} ]]; then UI_KILL_GRACE=$H_UI_GRACE; fi
if [[ -n ${H_FREE_PORTS:-} ]]; then OLLAMA_PORT=${H_FREE_PORTS%,*}; GW_PORT=${H_FREE_PORTS#*,}; PROC_PATTERN='no-such-process-zzz'; MODEL_MANIFEST=$W/model.manifest; print '{}' > $MODEL_MANIFEST; fi
if [[ -n ${H_NODE:-} ]]; then NODE=$H_NODE; fi
if [[ -n ${H_CHROME:-} ]]; then CHROME=$H_CHROME; fi
if [[ -n ${H_DRIVER:-} ]]; then UI_DRIVER=$H_DRIVER; fi
if [[ -n ${H_UI_DIR:-} ]]; then UI_DIR=$H_UI_DIR; fi
if [[ -n ${H_MEM_MIN:-} ]]; then MEM_MIN_PCT=$H_MEM_MIN; fi
if [[ -n ${H_RETRY_GAP:-} ]]; then R3_RETRY_GAP=$H_RETRY_GAP; fi
export FAKE_UI_MODEL_LOG=$W/model-server.log
export FAKE_DOCKER_DIR=$W/fake-docker
mkdir -p $FAKE_DOCKER_DIR/containers
RUN_ID=H-$SCEN; WORK=$W
EV=$WORK/evidence; DIAG=$WORK/diag; CHK=$WORK/cleanup-check
STEPS=$WORK/steps.jsonl; T_OUT=$WORK/.b2sh-out; T_ERR=$WORK/.b2sh-err
NAME=dot-b2-$RUN_ID; NONCE=B2R-harness
GW_WAIT=2
mkdir -p $EV $DIAG $CHK
: > $STEPS; : > $T_OUT; : > $T_ERR
source $LIB
b2_init_state $WORK
eval "$(grep -E "^trap '" $REAL/b2.sh)"
b2_start_watchdog 120
sleep 1234 & b2_register pid $! "sleep 1234"
print ready > $WORK/marker

fake_r3_inputs() {
  print -r -- 0123456789abcdef0123456789abcdef0123456789abcdef > $WORK/token
  print -r -- '[GIN] 2026/12/05 - 01:00:00 | 200 |   1.0s |       127.0.0.1 | POST     "/v1/messages"' > $WORK/model-server.log
}
fake_container() {  # 狀態 [標籤]：直接在假 docker 放一個本次的容器，並照 R2 的方式記下名稱與容器 ID
  local id=$(openssl rand -hex 32)
  print -l -- $NAME ${2:-$RUN_ID} $1 > $FAKE_DOCKER_DIR/containers/$id
  print -r -- $NAME > $WORK/container.name
  print -r -- $id > $WORK/cid
  CID=$id; CONTAINER_PLANNED=1
}

case $SCEN in
  # ---- 第一輪的 15 個情境（清理、遮蔽、R3 等待、訊號、set -u） ----
  normal) ;;
  fail_quotes) b2_step 前置 R0 true "ok"; b2_fail 串接 R1 'detail with "quotes", back\slash and
newline' ;;
  unset_in_step) step() { b2_log "before"; print $NOT_SET_ANYWHERE; b2_log "NOT REACHED" }; step ;;
  r5_exit) b2_step 前置 R0 true x; b2_step 串接 R1 true x; b2_step 串接 R2 true x; b2_step 串接 R3 true x
           b2_step 證據保存 R4-M1 false "info only" info; b2_step 證據保存 R4 true x
           REACHED_R5=1; b2_step 清理 R5 true x; exit $R5_EXIT ;;
  mask) fake_r3_inputs; print -r -- "log line with token $(<$WORK/token) here" > $EV/gw.log
        print -r -- "clean" > $DIAG/other.log ;;
  mask_binary) fake_r3_inputs; printf '\xff\xfe%s\xff' "$(<$WORK/token)" > $EV/blob.bin ;;
  # R3 自動化：假瀏覽器程式與假 docker（cat 讀 fake-docker/root 下事先放好的工作階段紀錄）
  h_r3*) fake_r3_inputs; fake_container running; b2sh_r3 ;;
  h_r0*) b2sh_r0 ;;
  fg_in_func_term) f() { sleep 5; print notreached >> $WORK/marker }; f ;;
  run_in_func_term) f() { if b2_run sleep 30; then :; fi; print notreached >> $WORK/marker }; f ;;
  helpers)
    st=0; b2sh_port_listening 11439 || st=$?; print "port11439=$st" >> $WORK/marker
    st=0; b2sh_procs || st=$?; print "procs_default=$st" >> $WORK/marker
    PROC_PATTERN='sleep 1234$'; st=0; b2sh_procs || st=$?; print "procs_fake=$st" >> $WORK/marker
    PROC_PATTERN='no-such-process-zzz'; st=0; b2sh_procs || st=$?; print "procs_none=$st" >> $WORK/marker
    b2sh_check_memory H; b2sh_count_messages; print "count=$(<$T_OUT)" >> $WORK/marker ;;
  mem_low) MEM_MIN_PCT=101; b2sh_check_memory H ;;
  # ---- 第十版新增：Ollama 版本改為最低版本檢查（b2sh_version_at_least；最低版本固定用 0.40.18） ----
  version_cmp)
    vcase() { print -r -- "$2" > $W/ver.txt; REPLY=unset; st=0; b2sh_version_at_least 0.40.18 $W/ver.txt || st=$?; print -r -- "ver[$1]=$st:$REPLY" >> $WORK/marker }
    vcase equal 'ollama version is 0.40.18'
    vcase patch_newer 'ollama version is 0.40.21'
    vcase real_no_server $'Warning: could not connect to a running Ollama instance\nWarning: client version is 0.40.21'
    vcase json '{"version":"0.40.21"}'
    vcase patch_older 'ollama version is 0.40.17'
    vcase patch_three_digits 'ollama version is 0.40.100'
    vcase minor_one_digit 'ollama version is 0.9.10'
    vcase minor_newer 'ollama version is 0.41.0'
    vcase major_newer 'ollama version is 1.0.0'
    vcase minor_older 'ollama version is 0.39.99'
    vcase same_twice $'ollama version is 0.40.21\nWarning: client version is 0.40.21'
    vcase two_versions $'ollama version is 0.40.16\nWarning: client version is 0.40.21'
    vcase no_version 'hello'
    vcase empty ''
    vcase prerelease 'ollama version is 0.40.18-rc1'
    vcase two_parts 'ollama version is 0.40'
    vcase four_parts 'ollama version is 0.40.18.1' ;;

  # ---- 第二次審查後新增：報告入口 ----
  # 函式庫內部的報告（程序查詢失敗）帶雙引號與反斜線；取自審查方的 report-probe
  lib_report_quotes) b2_proc_gone() { B2_QUERY_ERR='ps: "synthetic error" back\slash'; return 2 } ;;

  # ---- 第二次審查後新增：容器清理（假 docker） ----
  c_running) fake_container running ;;
  c_rm_noop|c_stop_fail|c_query_fail) fake_container running ;;      # 異常由 FAKE_DOCKER_MODE 決定
  c_wrong_label) fake_container running someone-else ;;
  c_create_term_late|c_create_term_early|c_start_fail) b2sh_r2 ;;   # 真的走 R2：產生 token 與設定後呼叫（假的）docker create
  c_create_beyond_window|c_create_never|c_create_error) CREATE_SETTLE=2; b2sh_r2 ;;   # 建立結果不明的三種情形

  # ---- 第二次審查後新增：R4 判定（假 docker 從 fake-docker/root 讀出事先放好的檔案） ----
  r4_*|h_r4*) fake_container running; b2sh_r4 ;;
esac
print after >> $WORK/marker
