#!/bin/zsh
# 假的 ps（只給 b2離線測試 用）：永遠列出一筆指令列含本次資料目錄的程序（pid 4000000 不存在，kill 它一定失敗），
# 模擬「清理終止後仍查到殘留程序」。資料目錄由 FAKE_PS_PROFILE 指定。
# FAKE_PS_SEQ=<目錄>：依呼叫次序輸出目錄裡的 <次序> 檔（沒有該次序的檔就用 last）；只計帶 pgid= 的查詢（清理的瀏覽器查詢），
# 其他查詢只輸出 launchd 一行。檔案內容由測試寫，每行「pid pgid 指令列」。
if [[ -n ${FAKE_PS_SEQ:-} ]]; then
  if [[ "$*" != *pgid=* ]]; then print -r -- "    1     1 /sbin/launchd"; exit 0; fi
  n=0; if [[ -f $FAKE_PS_SEQ/n ]]; then n=$(<$FAKE_PS_SEQ/n); fi
  n=$(( n + 1 )); print -r -- $n > $FAKE_PS_SEQ/n
  f=$FAKE_PS_SEQ/$n; if [[ ! -f $f ]]; then f=$FAKE_PS_SEQ/last; fi
  cat $f; exit 0
fi
print -r -- "    1     1 /sbin/launchd"
print -r -- "4000000 4000000 /usr/bin/python3 -c x --user-data-dir=${FAKE_PS_PROFILE:?}"
