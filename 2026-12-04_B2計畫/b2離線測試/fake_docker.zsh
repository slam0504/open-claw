#!/bin/zsh
# 假的 docker：只給 b2離線測試 用，取代 b2.sh 的 $D。不連任何服務，狀態全部放在 $FAKE_DOCKER_DIR：
#   containers/<容器 ID>   三行：名稱、dot.b2 標籤、狀態（created｜running｜exited）
#   root/                  假的容器檔案系統（exec 的 sh／tar／find 會把容器內路徑對應到這裡）
#   sessions.json、export.json   sessions 與 export-trajectory 指令的輸出（檔案不存在就回失敗）
#   calls.log              每次呼叫的參數
# FAKE_DOCKER_MODE 用來模擬異常：
#   create_hang_late:<秒>  create 不回傳，容器在 <秒> 後才出現（即使 create 指令已被終止）
#   create_hang_early      容器立刻建立，但 create 不回傳
#   create_hang_never      create 不回傳，容器始終沒有出現
#   create_fail            create 回失敗，沒有建立容器
#   start_fail｜stop_fail  start／stop 回失敗
#   rm_noop                rm 回成功但容器還在
#   daemon_down            所有指令都回「連不到 Docker」
#   session_create_fail｜session_create_bad_json｜session_create_rejected｜session_create_wrong_key
#                          模擬 gateway call sessions.create 異常（亦支援 FAKE_SESSION_CREATE_MODE）
# 完整入口情境（FAKE_DOCKER_GW=1）：create 記下 token／連接埠／模型位址（token 寫進 gw/token，不寫進 calls.log），
#   start 啟動假 Gateway（fake_gateway.mjs，--model-url 指向假 Ollama），stop／rm 終止它，
#   exec 的 doctor、sessions、export-trajectory 依假 Gateway 的狀態檔產生輸出，容器內的 /tmp/lab/home 對應到假 Gateway 的 state-dir。
#   需要環境變數 FAKE_NODE、FAKE_GATEWAY_JS、FAKE_DOCTOR_JSON；FAKE_GW_MODE 是假 Gateway 的 --mode。
# 其餘指令：image inspect（印出映像參數）、exec cat（讀 root/ 下的檔案）、logs 的內容可用 logs.txt 取代。
# 錯誤訊息的文字是依一般 Docker 行為寫的假設（例如查無容器時含 "No such"），真實行為要到 R 才驗證。
set -u; setopt extendedglob
S=$FAKE_DOCKER_DIR; C=$S/containers; R=$S/root; MODE=${FAKE_DOCKER_MODE:-}
mkdir -p $C
GW=${FAKE_DOCKER_GW:-}
H_DIR=${0:A:h}
# 不把 token 與設定寫進呼叫紀錄（create 的 -e 參數含 token）
logline="$*"; logline=${logline//OPENCLAW_GATEWAY_TOKEN=[^ ]#/OPENCLAW_GATEWAY_TOKEN=<redacted>}; logline=${logline//LAB_CFG_B64=[^ ]#/LAB_CFG_B64=<redacted>}
print -r -- "$logline" >> $S/calls.log

find_c() {  # 以容器 ID 或名稱尋找，檔案路徑放在 REPLY
  local f
  REPLY=""
  for f in $C/*(N); do
    if [[ ${f:t} == $1 || "$(sed -n 1p $f)" == $1 ]]; then REPLY=$f; return 0; fi
  done
  return 1
}

render() {  # 格式 容器檔
  local out=$1 id=${2:t} name label st running=false
  { read -r name; read -r label; read -r st } < $2
  if [[ $st == running ]]; then running=true; fi
  local slash_name=/$name
  out=${out//'{{.Id}}'/$id}; out=${out//'{{.ID}}'/$id}
  out=${out//'{{.Name}}'/$slash_name}; out=${out//'{{.Names}}'/$name}
  out=${out//'{{index .Config.Labels "dot.b2"}}'/$label}
  out=${out//'{{.State.Status}}'/$st}; out=${out//'{{.Status}}'/$st}
  out=${out//'{{.State.Running}}'/$running}
  print -r -- $out
}

set_status() {  # 容器檔 新狀態
  local name label st
  { read -r name; read -r label; read -r st } < $1
  print -l -- $name $label $2 > $1
}

need_c() {  # 找不到就照 docker 的方式回錯
  if ! find_c $1; then print -u2 "Error response from daemon: No such container: $1"; exit 1; fi
}

if [[ $MODE == daemon_down ]]; then
  print -u2 "Cannot connect to the Docker daemon at unix:///fake/docker.sock. Is the docker daemon running?"
  exit 1
fi

gw_stop() {  # 終止假 Gateway（有記下 pid 才動手）
  local pid i
  if [[ ! -s $S/gw/pid ]]; then return 0; fi
  pid=$(<$S/gw/pid)
  kill -TERM $pid 2> /dev/null || true
  for i in {1..50}; do
    if ! kill -0 $pid 2> /dev/null; then break; fi
    sleep 0.1
  done
  if kill -0 $pid 2> /dev/null; then kill -KILL $pid 2> /dev/null || true; fi
  rm -f $S/gw/pid
}

acp_is_closed() {
  [[ -e $S/acp_closed || -e $S/gw/state/acp_closed ]]
}

cmd=$1; shift
case $cmd in
  create)
    name="" label=""
    while (( $# )); do
      case $1 in
        --name) name=$2; shift 2 ;;
        --label) label=${2#dot.b2=}; shift 2 ;;
        -e) if [[ -n $GW ]]; then
              mkdir -p $S/gw
              case $2 in
                OPENCLAW_GATEWAY_TOKEN=*) umask 077; print -rn -- ${2#*=} > $S/gw/token ;;
                ANTHROPIC_BASE_URL=*) print -r -- ${${2#*=}/host.docker.internal/127.0.0.1} > $S/gw/model-url ;;
                ANTHROPIC_DEFAULT_SONNET_MODEL=*) print -r -- ${2#*=} > $S/gw/model ;;
              esac
            fi
            shift 2 ;;
        -p) if [[ -n $GW ]]; then mkdir -p $S/gw; pp=${2#127.0.0.1:}; print -r -- ${pp%%:*} > $S/gw/port; fi
            shift 2 ;;
        *) shift ;;
      esac
    done
    id=$(openssl rand -hex 32)
    if [[ -n $GW ]]; then gw_stop; rm -rf $S/gw/state $R/tmp/lab $S/acp_closed; mkdir -p $S/gw/state; fi   # 新容器：沒有上一個容器的狀態
    case $MODE in
      create_hang_late:*)
        # 模擬「指令被終止，但 Docker 端稍後仍完成建立」：這個子程序忽略 TERM，時間到就寫出容器
        ( trap '' TERM INT HUP; sleep ${MODE#*:}; print -l -- $name $label created > $C/$id ) > /dev/null 2>&1 &!
        exec sleep 60 ;;
      create_hang_early)
        print -l -- $name $label created > $C/$id
        exec sleep 60 ;;
      create_hang_never) exec sleep 60 ;;
      create_fail) print -u2 "Error response from daemon: simulated create failure"; exit 1 ;;
    esac
    print -l -- $name $label created > $C/$id
    print -r -- $id ;;
  start)
    need_c $1
    if [[ $MODE == start_fail ]]; then print -u2 "Error response from daemon: simulated start failure"; exit 1; fi
    set_status $REPLY running
    if [[ -n $GW ]]; then
      mkdir -p $S/gw/state $R/tmp/lab; ln -sfn $S/gw/state/home $R/tmp/lab/home
      $FAKE_NODE $FAKE_GATEWAY_JS --port $(<$S/gw/port) --token-file $S/gw/token --state-dir $S/gw/state ${FAKE_GW_MODE:+--mode} ${FAKE_GW_MODE:+$FAKE_GW_MODE} \
        --model-url $(<$S/gw/model-url) --model $(<$S/gw/model) < /dev/null > $S/gw/stdout.log 2>&1 &!
      print -r -- $! > $S/gw/pid
    fi
    print -r -- $1 ;;
  stop)
    need_c ${@[-1]}
    if [[ $MODE == stop_fail ]]; then print -u2 "Error response from daemon: simulated stop failure"; exit 1; fi
    set_status $REPLY exited; gw_stop; print -r -- ${@[-1]} ;;
  rm)
    need_c $1
    if [[ $MODE == rm_noop ]]; then print -r -- $1; exit 0; fi
    if [[ "$(sed -n 3p $REPLY)" == running ]]; then print -u2 "Error response from daemon: cannot remove a running container"; exit 1; fi
    rm -f $REPLY; gw_stop; print -r -- $1 ;;
  inspect)   # inspect -f 格式 目標
    if ! find_c $3; then print -u2 "Error: No such object: $3"; exit 1; fi
    render $2 $REPLY ;;
  ps)
    filter="" format='{{.ID}} {{.Names}} {{.Status}}'
    while (( $# )); do
      case $1 in
        --filter) filter=${2#label=dot.b2=}; shift 2 ;;
        --format) format=$2; shift 2 ;;
        *) shift ;;
      esac
    done
    for f in $C/*(N); do
      if [[ -z $filter || "$(sed -n 2p $f)" == $filter ]]; then render $format $f; fi
    done ;;
  image) print -r -- ${@[-1]} ;;   # image inspect -f 格式 映像
  logs) need_c $1
        if [[ -e $S/logs.txt ]]; then cat $S/logs.txt
        elif [[ -n $GW ]]; then cat $S/gw/state/gateway.log 2> /dev/null || true
        else print -r -- "fake gateway log line"; fi ;;
  top) need_c $1
       if [[ "$*" == *stat* ]]; then
         f4_mode=${FAKE_F4_MODE:-}
         if acp_is_closed && [[ $f4_mode == top_fail ]]; then
           print -u2 "Error response from daemon: simulated docker top failure"; exit 1
         fi
         if [[ $f4_mode == top_empty ]]; then exit 0; fi
         print -r -- "PID PPID STAT USER ARGS"
         print -r -- "1 0 Ss 1000 /sbin/docker-init -- /bin/sh -c mkdir -p /tmp/lab/home/.config /tmp/lab/acpx-state && exec node /app/dist/index.js gateway run --port 18960 --bind lan --auth token"
         print -r -- "6 1 Ssl 1000 node /app/dist/index.js gateway run --port 18960 --bind lan --auth token"
         if ! acp_is_closed || [[ $f4_mode == leaked_claude ]]; then
           print -r -- "451 6 Ssl 1000 /usr/local/bin/node /dot-acpx-artifacts/claude-agent-acp/dist/index.js"
           print -r -- "476 451 Ssl 1000 /dot-acpx-artifacts/claude --output-format stream-json"
         elif [[ $f4_mode == leaked_acpx ]]; then
           print -r -- "451 6 Ssl 1000 /usr/local/bin/node /dot-acpx-artifacts/acpx/dist/index.js"
         fi
         if acp_is_closed && [[ $f4_mode == leaked_zombie ]]; then
           print -r -- "477 6 Z 1000 [defunct_worker] <defunct>"
         fi
       else
         print -r -- "PID PPID USER ARGS"; print -r -- "1 0 node fake"
       fi ;;
  exec)
    need_c $1; shift
    if [[ "$(sed -n 3p $REPLY)" != running ]]; then print -u2 "Error response from daemon: container is not running"; exit 1; fi
    if [[ -n $GW && $1 == node && $2 == -e ]]; then   # 容器連 Ollama 的檢查
      [[ $3 =~ 'host.docker.internal:([0-9]+)' ]] || { print -u2 "fake docker: no port"; exit 1; }
      /usr/bin/curl -s --max-time 5 http://127.0.0.1:$match[1]/api/version || exit 1
    elif [[ -n $GW && "$*" == *"doctor --lint"* ]]; then cat $FAKE_DOCTOR_JSON
    elif [[ "$*" == *"gateway call sessions.create"* ]]; then
      sc_mode=${FAKE_SESSION_CREATE_MODE:-$MODE}
      sc_params='{"key":"agent:probe:main"}'
      pi=${@[(i)--params]}
      if (( pi < $# )); then sc_params=${@[pi+1]}; fi
      case $sc_mode in
        session_create_fail|cli_fail)
          print -u2 "Gateway call failed: simulated session create failure"; exit 1 ;;
        session_create_bad_json|bad_json)
          print -r -- "{not valid json"; exit 0 ;;
        session_create_rejected|ok_false)
          print -r -- '{"ok":false,"error":"FORBIDDEN"}'; exit 0 ;;
        error_field)
          print -r -- '{"ok":true,"key":"agent:probe:main","sessionId":"11111111-2222-4333-8444-555555555555","error":"boom"}'; exit 0 ;;
        session_create_wrong_key|wrong_key)
          print -r -- '{"ok":true,"key":"agent:other:main","sessionId":"11111111-2222-4333-8444-555555555555"}'; exit 0 ;;
        empty_sid)
          print -r -- '{"ok":true,"key":"agent:probe:main","sessionId":""}'; exit 0 ;;
        skip_gw_call)
          print -r -- '{"ok":true,"key":"agent:probe:main","sessionId":"11111111-2222-4333-8444-555555555555"}'; exit 0 ;;
        *)
          if [[ -n $GW ]]; then
            /usr/bin/curl -sSf --max-time 10 -X POST -H "Authorization: Bearer $(<$S/gw/token)" -H "Content-Type: application/json" -d "$sc_params" "http://127.0.0.1:$(<$S/gw/port)/api/sessions.create"
          else
            print -r -- '{"ok":true,"key":"agent:probe:main","sessionId":"11111111-2222-4333-8444-555555555555"}'
          fi ;;
      esac
    elif [[ "$*" == *"gateway call chat.send"* ]]; then
      f4_mode=${FAKE_F4_MODE:-}
      case $f4_mode in
        rpc_cli_fail)
          print -u2 "Gateway call failed: simulated chat.send close failure"; exit 1 ;;
        rpc_empty_json)
          print -r -- "{}"; exit 0 ;;
        rpc_error_field)
          print -r -- '{"ok":false,"error":"close rejected"}'; exit 0 ;;
        rpc_status_failed)
          print -r -- '{"runId":"b2f-close-fake","status":"failed"}'; exit 0 ;;
        *)
          touch $S/acp_closed
          if [[ -n $GW && -d $S/gw/state ]]; then
            print -r -- "$(date -u +%Y-%m-%dT%H:%M:%SZ) [gateway] chat.send /acp close ok" >> $S/gw/state/gateway.log
          fi
          print -r -- '{"runId":"b2f-close-fake","status":"started"}' ;;
      esac
    elif [[ $1 == sh && $3 == *"/proc/[0-9]*"* ]]; then
      f4_mode=${FAKE_F4_MODE:-}
      if acp_is_closed && [[ $f4_mode == unknown_state ]]; then
        print -r -- "1 0 ? node gateway"
        exit 0
      fi
      if [[ $f4_mode == proc_empty ]]; then exit 0; fi
      print -r -- "1 0 S /sbin/docker-init -- /bin/sh -c mkdir -p /tmp/lab/home/.config /tmp/lab/acpx-state && exec node /app/dist/index.js gateway run --port 18960 --bind lan --auth token"
      print -r -- "6 1 S node /app/dist/index.js gateway run --port 18960 --bind lan --auth token"
      if ! acp_is_closed || [[ $f4_mode == leaked_claude ]]; then
        print -r -- "476 451 S /dot-acpx-artifacts/claude --output-format stream-json"
      elif [[ $f4_mode == leaked_acpx ]]; then
        print -r -- "451 6 S /usr/local/bin/node /dot-acpx-artifacts/acpx/dist/index.js"
      fi
      if acp_is_closed && [[ $f4_mode == leaked_zombie ]]; then
        print -r -- "477 6 Z defunct_worker"
      fi
    elif [[ -n $GW && "$*" == *"sessions --all-agents"* ]]; then python3 $H_DIR/fake_docker_gw.py sessions $S/gw/state/gateway-state.json
    elif [[ -n $GW && "$*" == *"sessions export-trajectory"* ]]; then
      mkdir -p $R/tmp/lab/work/.openclaw/trajectory-exports
      ki=${@[(i)--session-key]}
      python3 $H_DIR/fake_docker_gw.py export $S/gw/state/gateway-state.json $R/tmp/lab/work/.openclaw/trajectory-exports ${@[ki+1]}
    elif [[ $1 == cat ]]; then cat $R$2
    elif [[ "$*" == *"sessions --all-agents"* ]]; then
      if [[ ! -e $S/sessions.json ]]; then print -u2 "simulated sessions failure"; exit 1; fi
      cat $S/sessions.json
    elif [[ "$*" == *"sessions export-trajectory"* ]]; then
      if [[ ! -e $S/export.json ]]; then print -u2 "simulated export failure"; exit 1; fi
      cat $S/export.json
    elif [[ $1 == /bin/sh && $2 == -c && $3 == *"/tmp/lab/work/.claude/settings.json"* ]]; then
      mkdir -p $R/tmp/lab/work/.claude
      print -rn -- '{"permissions":{"deny":["*"]}}' > $R/tmp/lab/work/.claude/settings.json
    elif [[ $1 == sh ]]; then    # sh -c 指令 sh 基底目錄 子路徑
      sh -c "$3" sh $R$5 $6
    elif [[ $1 == tar ]]; then   # tar -C 基底目錄 -cf - 子路徑...
      COPYFILE_DISABLE=1 tar -C $R$3 -cf - ${@[6,-1]}
    elif [[ $1 == find ]]; then  # find 目錄 條件...
      find $R$2 ${@[3,-1]}
    else
      print -u2 "fake docker: unsupported exec: $*"; exit 1
    fi ;;
  *) print -u2 "fake docker: unsupported command: $cmd $*"; exit 1 ;;
esac
