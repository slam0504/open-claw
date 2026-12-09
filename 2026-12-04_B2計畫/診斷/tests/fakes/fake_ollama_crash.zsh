#!/bin/zsh
# 假 Ollama（R1 失敗用）：--version 與正常的假 Ollama 相同，serve 立刻結束（程序不存在，R1 等不到預期的指令列）
HERE=${0:A:h}
if [[ ${1:-} != serve ]]; then exec /usr/bin/env python3 ${HERE:h:h:h}/b2離線測試/fake_ollama.py "$@"; fi
exit 1
