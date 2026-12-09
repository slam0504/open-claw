#!/bin/zsh
# 假 Chrome（離線測試用）：只回答 --version；FAKE_CHROME_FAIL=1 時以 3 結束（測 env-fingerprint 失敗）。probe 是替身，不會真的開瀏覽器。
if [[ ${FAKE_CHROME_FAIL:-} == 1 ]]; then print -u2 "fake chrome: --version 失敗"; exit 3; fi
if [[ ${1:-} == --version ]]; then print -r -- "Google Chrome 123.4.5.6"; exit 0; fi
exit 1
