#!/bin/zsh
# fake_ollama.py 的外殼（只給完整入口情境用）：讓 b2.sh 登記的程序身分（zsh 加本檔與 serve）從啟動到結束都不變。
# 原因：python3 啟動時會自行換掉指令列，b2.sh 在換掉之前就登記身分，清理時會因身分不符而不終止。真實 Ollama 是原生程式，沒有這個現象。
HERE=${0:A:h}
if [[ ${1:-} != serve ]]; then exec /usr/bin/env python3 $HERE/fake_ollama.py "$@"; fi
/usr/bin/env python3 $HERE/fake_ollama.py "$@" &
pid=$!
trap 'kill $pid 2>/dev/null; wait $pid 2>/dev/null; exit 143' TERM INT
wait $pid
