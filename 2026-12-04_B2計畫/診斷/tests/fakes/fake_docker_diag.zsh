#!/bin/zsh
# 診斷用假 docker（只給 診斷/tests 用）：改自 b2離線測試/fake_docker.zsh，標籤換成 dot.b2diag，exec 支援
#   node --version、node --input-type=module - check|query（標準輸入是 sqlite_query.mjs，只讀掉不執行）、gateway call sessions.create、
#   sessions --all-agents（依 $S/state.json）、export-trajectory、container→Ollama 檢查、doctor、sh／tar／find／cat。
# 狀態在 $FAKE_DOCKER_DIR：containers/<ID>（名稱、標籤、狀態三行）、root/、state.json（假 probe 寫入）、calls.log、token（create 的 token）、sqlite-n（query 次序）
# FAKE_DOCKER_MODE：create_fail｜start_fail｜stop_fail｜rm_noop｜daemon_down｜no_ui（不啟動假 UI）｜ollama_unreachable｜doctor_fail（結束碼 5）｜
#   doctor_garbage（輸出不是基準）｜doctor_hang｜check_fail｜node_fail｜acp_export_fail｜main_export_fail｜logs_fail｜logs_leak_token｜image_wrong｜extra_container
# FAKE_S2：accepted（預設）｜rejected｜rejected_exit0｜unknown_timeout｜unknown_conn｜unknown_garbage
# FAKE_SQLITE_FAIL_AT=<n[,n]>：第 n 次 query 失敗；FAKE_SQLITE_FAIL_FROM=<n>：第 n 次起全部失敗
set -u; setopt extendedglob
S=$FAKE_DOCKER_DIR; C=$S/containers; R=$S/root; MODE=${FAKE_DOCKER_MODE:-}
mkdir -p $C
H_DIR=${0:A:h}; ORIG=${H_DIR:h:h:h}/b2離線測試
logline="$*"; logline=${logline//OPENCLAW_GATEWAY_TOKEN=[^ ]#/OPENCLAW_GATEWAY_TOKEN=<redacted>}; logline=${logline//LAB_CFG_B64=[^ ]#/LAB_CFG_B64=<redacted>}
print -r -- "$logline" >> $S/calls.log

find_c() { local f; REPLY=""; for f in $C/*(N); do if [[ ${f:t} == $1 || "$(sed -n 1p $f)" == $1 ]]; then REPLY=$f; return 0; fi; done; return 1; }
render() {
  local out=$1 id=${2:t} name label st running=false
  { read -r name; read -r label; read -r st } < $2
  if [[ $st == running ]]; then running=true; fi
  local slash_name=/$name
  out=${out//'{{.Id}}'/$id}; out=${out//'{{.ID}}'/$id}; out=${out//'{{.Name}}'/$slash_name}; out=${out//'{{.Names}}'/$name}
  out=${out//'{{index .Config.Labels "dot.b2diag"}}'/$label}; out=${out//'{{.State.Status}}'/$st}; out=${out//'{{.Status}}'/$st}
  out=${out//'{{.State.Running}}'/$running}
  print -r -- $out
}
set_status() { local name label st; { read -r name; read -r label; read -r st } < $1; print -l -- $name $label $2 > $1; }
need_c() { if ! find_c $1; then print -u2 "Error response from daemon: No such container: $1"; exit 1; fi }
if [[ $MODE == daemon_down ]]; then print -u2 "Cannot connect to the Docker daemon at unix:///fake/docker.sock. Is the docker daemon running?"; exit 1; fi

ui_stop() { if [[ -s $S/ui.pid ]]; then kill -TERM $(<$S/ui.pid) 2> /dev/null || true; rm -f $S/ui.pid; fi }

cmd=$1; shift
case $cmd in
  create)
    name="" label=""
    while (( $# )); do
      case $1 in
        --name) name=$2; shift 2 ;;
        --label) label=${2#dot.b2diag=}; shift 2 ;;
        -e) case $2 in OPENCLAW_GATEWAY_TOKEN=*) umask 077; print -rn -- ${2#*=} > $S/token ;; esac; shift 2 ;;
        -p) pp=${2#127.0.0.1:}; print -r -- ${pp%%:*} > $S/port; shift 2 ;;
        *) shift ;;
      esac
    done
    if [[ $MODE == create_fail ]]; then print -u2 "Error response from daemon: simulated create failure"; exit 1; fi
    id=$(openssl rand -hex 32)
    print -l -- $name $label created > $C/$id
    print -r -- $id ;;
  start)
    need_c $1
    if [[ $MODE == start_fail ]]; then print -u2 "Error response from daemon: simulated start failure"; exit 1; fi
    set_status $REPLY running
    if [[ $MODE != no_ui ]]; then /usr/bin/env python3 $H_DIR/fake_gw_http.py $(<$S/port) < /dev/null > /dev/null 2>&1 &! ; print -r -- $! > $S/ui.pid; fi
    print -r -- $1 ;;
  stop)
    need_c ${@[-1]}
    if [[ $MODE == stop_fail ]]; then print -u2 "Error response from daemon: simulated stop failure"; exit 1; fi
    set_status $REPLY exited; ui_stop; print -r -- ${@[-1]} ;;
  rm)
    need_c $1
    if [[ $MODE == rm_noop ]]; then print -r -- $1; exit 0; fi
    if [[ "$(sed -n 3p $REPLY)" == running ]]; then print -u2 "Error response from daemon: cannot remove a running container"; exit 1; fi
    rm -f $REPLY; ui_stop; print -r -- $1 ;;
  inspect)
    if ! find_c $3; then print -u2 "Error: No such object: $3"; exit 1; fi
    render $2 $REPLY ;;
  ps)
    filter="" format='{{.ID}} {{.Names}} {{.Status}}'
    while (( $# )); do
      case $1 in
        --filter) filter=${2#label=dot.b2diag=}; shift 2 ;;
        --format) format=$2; shift 2 ;;
        *) shift ;;
      esac
    done
    for f in $C/*(N); do if [[ -z $filter || "$(sed -n 2p $f)" == $filter ]]; then render $format $f; fi; done
    if [[ $MODE == extra_container && -z $filter ]]; then print -r -- "abc other-container Up"; fi ;;
  image) if [[ $MODE == image_wrong ]]; then print -r -- sha256:0000; else print -r -- ${@[-1]}; fi ;;
  logs) need_c $1
        if [[ $MODE == logs_fail ]]; then print -u2 "simulated logs failure"; exit 1; fi
        if [[ $MODE == logs_leak_token ]]; then print -r -- "gateway started with token $(<$S/token)"; fi
        print -r -- "fake gateway log line" ;;
  top) need_c $1; print -r -- "PID PPID USER ARGS"; print -r -- "1 0 node fake" ;;
  exec)
    flag_i=""; if [[ $1 == -i ]]; then flag_i=1; shift; fi
    need_c $1; shift
    if [[ "$(sed -n 3p $REPLY)" != running ]]; then print -u2 "Error response from daemon: container is not running"; exit 1; fi
    if [[ $1 == node && $2 == --version ]]; then
      if [[ $MODE == node_fail ]]; then print -u2 "node: not found"; exit 127; fi
      print -r -- v26.14.0
    elif [[ $1 == node && $2 == --input-type=module ]]; then   # node --input-type=module - <mode> ...
      cat > /dev/null
      m=$4
      if [[ $m == check ]]; then
        if [[ $MODE == check_fail ]]; then print -r -- '{"status":"error","mode":"check","error":"simulated: no node:sqlite"}'; exit 1; fi
        print -r -- '{"status":"ok","mode":"check","node_version":"v26.14.0","sqlite_version":"3.50","journal_mode":"wal","tables_present":[true,true,true]}'
      else
        n=0; [[ -f $S/sqlite-n ]] && n=$(<$S/sqlite-n); n=$(( n + 1 )); print -r -- $n > $S/sqlite-n
        fail=0
        if [[ -n ${FAKE_SQLITE_FAIL_AT:-} && ",$FAKE_SQLITE_FAIL_AT," == *",$n,"* ]]; then fail=1; fi
        if [[ -n ${FAKE_SQLITE_FAIL_FROM:-} ]] && (( n >= FAKE_SQLITE_FAIL_FROM )); then fail=1; fi
        if (( fail )); then print -r -- '{"status":"error","mode":"query","error":"simulated sqlite failure"}'; exit 1; fi
        print -r -- '{"status":"ok","mode":"query","queried_at_ms":1,"node_version":"v26.14.0","sqlite_version":"3.50","journal_mode":"wal","session_nodes":[],"transcript_events":[],"pending_inputs":{"count":0,"rows":[]}}'
      fi
    elif [[ $1 == node && $2 == -e ]]; then
      if [[ $MODE == ollama_unreachable ]]; then print -u2 "fetch failed"; exit 1; fi
      [[ $3 =~ 'host.docker.internal:([0-9]+)' ]] || { print -u2 "fake docker: no port"; exit 1; }
      /usr/bin/curl -s --max-time 5 http://127.0.0.1:$match[1]/api/version || exit 1
    elif [[ "$*" == *"doctor --lint"* ]]; then
      case $MODE in
        doctor_fail) print -u2 "doctor crashed"; exit 5 ;;
        doctor_garbage) print -r -- "not json"; exit 0 ;;
        doctor_hang) exec sleep 600 ;;
      esac
      cat $FAKE_DOCTOR_JSON
    elif [[ "$*" == *"gateway call sessions.create"* ]]; then
      case ${FAKE_S2:-accepted} in
        accepted) print -r -- '{"ok":true,"key":"agent:probe:main"}' ;;
        rejected) print -u2 "Gateway call failed: GatewayRequestError: INVALID_REQUEST: key not allowed"; exit 1 ;;
        rejected_exit0) print -r -- '{"ok":false,"error":{"code":"INVALID_REQUEST","message":"key not allowed"}}' ;;
        unknown_timeout) exec sleep 600 ;;
        unknown_conn) print -u2 "Error: connect ECONNREFUSED 127.0.0.1:18960"; exit 1 ;;
        unknown_garbage) print -r -- "this is not json" ;;
      esac
    elif [[ "$*" == *"sessions --all-agents"* ]]; then
      if [[ ! -e $S/state.json ]]; then print -u2 "simulated sessions failure"; exit 1; fi
      python3 $ORIG/fake_docker_gw.py sessions $S/state.json
    elif [[ "$*" == *"sessions export-trajectory"* ]]; then
      ki=${@[(i)--session-key]}; key=${@[ki+1]}
      if [[ $key == agent:probe:main ]]; then
        if [[ $MODE == main_export_fail ]]; then print -u2 "simulated main export failure"; exit 1; fi
        print -r -- '{"outputDir":"/tmp/lab/work/.openclaw/trajectory-exports/main-fake","files":[]}'
      else
        if [[ $MODE == acp_export_fail || ! -e $S/state.json ]]; then print -u2 "simulated export failure"; exit 1; fi
        mkdir -p $R/tmp/lab/work/.openclaw/trajectory-exports
        python3 $ORIG/fake_docker_gw.py export $S/state.json $R/tmp/lab/work/.openclaw/trajectory-exports $key
      fi
    elif [[ $1 == cat ]]; then cat $R$2
    elif [[ $1 == sh ]]; then sh -c "$3" sh $R$5 $6
    elif [[ $1 == tar ]]; then COPYFILE_DISABLE=1 tar -C $R$3 -cf - ${@[6,-1]}
    elif [[ $1 == find ]]; then find $R$2 ${@[3,-1]}
    else print -u2 "fake docker: unsupported exec: $*"; exit 1; fi ;;
  *) print -u2 "fake docker: unsupported command: $cmd $*"; exit 1 ;;
esac
