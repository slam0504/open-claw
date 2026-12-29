#!/bin/zsh
# verify_clean_copy.sh — 在無 .scratch/ 的乾淨 Git 副本中重現執行四支通用離線測試（UC-6）
#
# 用法：
#   /bin/zsh 2026-12-04_B2計畫/驗收/verify_clean_copy.sh [--tracked-only] [--keep]
#
# 選項：
#   --tracked-only  僅複製 `git ls-files`（已追蹤檔案），供最終交付驗證
#   --keep          測試完成後保留 ./.scratch/b2-quality-clean-<ts>/ 供檢視（預設清理）

set -u
setopt pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONDONTWRITEBYTECODE=1

typeset -g PY="/opt/homebrew/bin/python3"
typeset -g ACCEPT_DIR="${0:A:h}"
typeset -g PLAN_DIR="${ACCEPT_DIR:h}"
typeset -g REPO_ROOT="${PLAN_DIR:h}"

typeset -i TRACKED_ONLY=0
typeset -i KEEP_COPY=0

while (( $# > 0 )); do
  case "$1" in
    --tracked-only)
      TRACKED_ONLY=1
      shift
      ;;
    --keep)
      KEEP_COPY=1
      shift
      ;;
    -h|--help)
      print -r -- "用法：$0 [--tracked-only] [--keep]"
      exit 0
      ;;
    *)
      print -u2 "參數錯誤：未知選項 $1"
      exit 2
      ;;
  esac
done

typeset -g TS
TS=$(date "+%Y%m%d-%H%M%S")
typeset -g CLEAN_DIR="$REPO_ROOT/.scratch/b2-quality-clean-$TS"

cleanup() {
  if (( ! KEEP_COPY )) && [[ -d "$CLEAN_DIR" ]]; then
    rm -rf "$CLEAN_DIR"
  fi
}
trap cleanup EXIT INT TERM

mkdir -p "$CLEAN_DIR" || exit 1

print -r -- "[clean-copy] 來源=$REPO_ROOT 目標=$CLEAN_DIR tracked_only=$TRACKED_ONLY"

# 使用 python + `git ls-files -z` 複製，安全處理中文檔名並保留權限，絕不複製 .scratch/
"$PY" -I -B - "$REPO_ROOT" "$CLEAN_DIR" "$TRACKED_ONLY" <<'PYCODE'
import os
import pathlib
import shutil
import subprocess
import sys

repo = pathlib.Path(sys.argv[1])
dest = pathlib.Path(sys.argv[2])
tracked_only = sys.argv[3] == "1"

cmd = ["git", "-C", str(repo), "ls-files", "-z"]
if not tracked_only:
    cmd += ["--cached", "--others", "--exclude-standard"]

raw = subprocess.check_output(cmd)
rel_paths = [p.decode("utf-8") for p in raw.split(b"\0") if p]

copied = 0
for rel in rel_paths:
    if rel == ".scratch" or rel.startswith(".scratch/"):
        raise RuntimeError(f"意外包含 .scratch 路徑：{rel}")
    src = repo / rel
    if not src.exists() and not src.is_symlink():
        continue
    dst = dest / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        os.symlink(os.readlink(src), dst)
    elif src.is_file():
        shutil.copy2(src, dst)
    copied += 1

print(f"[clean-copy] 已複製 {copied} 個檔案")
PYCODE
typeset -i copy_rc=$?
if (( copy_rc != 0 )); then
  print -u2 "[clean-copy] 複製失敗（rc=$copy_rc）"
  exit 1
fi

if [[ -e "$CLEAN_DIR/.scratch" ]]; then
  print -u2 "[clean-copy] 錯誤：乾淨副本中仍存在 .scratch/"
  exit 1
fi
print -r -- "[clean-copy] 確認副本內無 .scratch/ 目錄"

# ui-driver 與 probe 依賴本機 ui-driver/node_modules 中的 playwright-core（ESM import 無法用 NODE_PATH 取代）
typeset -g ORIG_NODE_MODULES="$REPO_ROOT/2026-12-04_B2計畫/ui-driver/node_modules"
typeset -g CLEAN_NODE_MODULES="$CLEAN_DIR/2026-12-04_B2計畫/ui-driver/node_modules"
if [[ -d "$ORIG_NODE_MODULES" && ! -e "$CLEAN_NODE_MODULES" ]]; then
  ln -s "$ORIG_NODE_MODULES" "$CLEAN_NODE_MODULES" || exit 1
  print -r -- "[clean-copy] 已連結 ui-driver/node_modules（供 playwright-core ESM 解析）"
fi

cd "$CLEAN_DIR" || exit 1

typeset -a NAMES
typeset -a RCS
typeset -i ALL_OK=1

run_suite() {
  local name="$1"
  shift
  print -r -- "\n=== [$name] ==="
  "$@"
  local rc=$?
  NAMES+=("$name")
  RCS+=("$rc")
  if (( rc != 0 )); then
    ALL_OK=0
  fi
  print -r -- "=== [$name] exit=$rc ==="
}

run_suite "test_check_clean_env" "$PY" -I -B -m unittest discover -s "2026-12-04_B2計畫/驗收/tests" -p "test_check_clean_env.py" -v
run_suite "test_sqlite_query" "$PY" -I -B -m unittest discover -s "2026-12-04_B2計畫/診斷/tests" -p "test_sqlite_query.py" -v
run_suite "run_driver_tests" "$PY" -I -B "2026-12-04_B2計畫/ui-driver/run_driver_tests.py"
run_suite "run_probe_tests" "$PY" -I -B "2026-12-04_B2計畫/診斷/tests/run_probe_tests.py"

print -r -- "\n=== 乾淨副本測試總結 ==="
typeset -i i=1
while (( i <= ${#NAMES} )); do
  print -r -- "  ${NAMES[$i]}: exit=${RCS[$i]}"
  (( i++ ))
done

if (( ALL_OK )); then
  print -r -- "[clean-copy] 全部 4 項測試通過"
  exit 0
else
  print -u2 "[clean-copy] 有測試失敗"
  exit 1
fi
