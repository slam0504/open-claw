#!/bin/zsh
# 假的瀏覽器程式（只給 b2離線測試 用）：b2離線測試的 harness 把 NODE 指到 /bin/zsh、UI_DRIVER 指到這支，行為由環境變數決定。
# 參數與真的 b2_ui_driver.mjs 相同（--out-dir、--profile-dir、--token-file、--task-file、--nonce、…）。
#   FAKE_UI_EXIT      結束碼（預設 0）
#   FAKE_UI_BROWSER   none｜single｜helper（預設 single）：建立資料目錄並啟動假瀏覽器程序；helper 另有一個不帶資料目錄參數的同群組成員
#   FAKE_UI_HELPER_IGNORETERM  1＝helper 模式的同群組成員忽略 TERM（要靠 KILL）
#   FAKE_UI_REG       原樣寫成 browser.json（不啟動假瀏覽器，只建立資料目錄），供登記資料的情境（缺欄位、null、指向別的程序）
#   FAKE_UI_ORPHAN    1＝不關閉假瀏覽器，自己以 KILL 結束（模擬程式被強制終止）
#   FAKE_UI_SLEEP     1＝寫完登記後 exec 成長時間睡眠（指令列保留原參數），供逾時／訊號情境；ignoreterm＝睡眠程序忽略 TERM（要靠 KILL）
#   FAKE_UI_PLANNED   b2.sh 的 browser.planned 路徑：啟動當下已存在就複製成 <路徑>.seen
#   FAKE_UI_LEAK      stdout｜file：把 token 印到標準輸出／寫進輸出目錄的檔案
#   FAKE_UI_SID、FAKE_UI_KEY、FAKE_UI_RECORD  工作階段 id、key、頁面上的 record id（預設與 key 相同）
#   FAKE_UI_REPLY     送件端回覆的來源檔（複製成 reply.txt）；沒有就不寫
#   FAKE_UI_NO_RESULT 1＝不寫 result.json
#   FAKE_UI_GIN       1＝在 FAKE_UI_MODEL_LOG 追加一行成功的 /v1/messages 紀錄（模擬 Ollama 收到請求）
#   FAKE_UI_LOCK      1＝在資料目錄裡放一個無法刪除的子目錄（模擬資料目錄刪除失敗；測試結束前要改回權限）
#   FAKE_UI_ARGS_LOG  把收到的參數寫進這個檔案（供檢查：token 不在參數裡）
set -u
H_DIR=${0:A:h}
typeset -A A
if [[ -n ${FAKE_UI_ARGS_LOG:-} ]]; then print -r -- "$*" > $FAKE_UI_ARGS_LOG; fi
# 啟動當下 b2.sh 是否已登記資料目錄（B1「啟動前已登記」）
if [[ -n ${FAKE_UI_PLANNED:-} && -s $FAKE_UI_PLANNED ]]; then cp $FAKE_UI_PLANNED ${FAKE_UI_PLANNED}.seen; fi
orig=("$@")
while (( $# )); do A[${1#--}]=${2:-}; shift 2; done
OUT=$A[out-dir]; PROF=$A[profile-dir]
mode=${FAKE_UI_BROWSER:-single}
bpid=""
if [[ $mode != none ]]; then
  mkdir -p -m 700 $PROF
  if [[ -n ${FAKE_UI_LOCK:-} ]]; then mkdir -p $PROF/locked; print x > $PROF/locked/f; chmod 500 $PROF/locked; fi
  helpers=0; if [[ $mode == helper ]]; then helpers=1; fi
  info=($(python3 $H_DIR/fake_browser.py $PROF $helpers ${FAKE_UI_HELPER_IGNORETERM:+ignoreterm}))
  bpid=$info[1]
  printf '{"pid":%s,"pgid":%s,"profile_dir":"%s","chrome_path":"fake","argv":[],"started_at":"x"}\n' $info[1] $info[2] $PROF > $OUT/browser.json.tmp
  mv $OUT/browser.json.tmp $OUT/browser.json
fi
if [[ -n ${FAKE_UI_REG:-} ]]; then
  mkdir -p -m 700 $PROF
  print -r -- "$FAKE_UI_REG" > $OUT/browser.json
fi
if [[ -n ${FAKE_UI_LEAK:-} ]]; then
  tok=$(<$A[token-file])
  if [[ $FAKE_UI_LEAK == stdout ]]; then print -r -- "leaked: $tok"; else print -r -- "leaked: $tok" > $OUT/driver.log; fi
fi
if [[ ${FAKE_UI_SLEEP:-} == ignoreterm ]]; then
  exec python3 -c 'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(600)' "${orig[@]}"
fi
if [[ -n ${FAKE_UI_SLEEP:-} ]]; then exec python3 -c 'import time;time.sleep(600)' "${orig[@]}"; fi
if [[ -n ${FAKE_UI_GIN:-} ]]; then
  print -r -- '[GIN] 2026/12/05 - 01:00:05 | 200 |   2.0s |       127.0.0.1 | POST     "/v1/messages?beta=true"' >> $FAKE_UI_MODEL_LOG
fi
key=${FAKE_UI_KEY:-agent:probe:acp:11111111-aaaa-bbbb-cccc-000000000001}
if [[ -z ${FAKE_UI_NO_RESULT:-} ]]; then
  printf '{"exit_code":0,"spawn":{"session_key":"%s"},"task":{"nonce":"%s","acpx_session_id":"%s","acpx_record_id":"%s"}}\n' \
    $key $A[nonce] ${FAKE_UI_SID:-} ${FAKE_UI_RECORD:-$key} > $OUT/result.json
fi
if [[ -n ${FAKE_UI_REPLY:-} ]]; then cp $FAKE_UI_REPLY $OUT/reply.txt; fi
if [[ -n ${FAKE_UI_ORPHAN:-} ]]; then kill -KILL $$; fi
if [[ -n $bpid ]]; then kill -TERM $bpid 2> /dev/null; sleep 0.3; fi   # 真的程式會關閉瀏覽器；假的只關主程序（helper 成員留給清理）
exit ${FAKE_UI_EXIT:-0}
