#!/bin/zsh
# run_all_offline.sh — B2 一鍵離線全回歸腳本（M6）
#
# 依序執行全部 17 項離線語法／單元／整合／端到端測試，記錄每項名稱、指令、退出碼與耗時，
# 輸出結構化摘要 JSON（含 suite_results 供連續兩次執行比對）。
# 任一步驟非 0 時仍完成彙總並於最後以非 0（exit 1）結束；絕不被 tee 或管線吞掉退出碼。
#
# 用法：
#   2026-12-04_B2計畫/驗收/run_all_offline.sh [--out <summary.json>] [--steps-json <steps.json>] [--dry-manifest <manifest.json>]
#   2026-12-04_B2計畫/驗收/run_all_offline.sh --compare <summary1.json> <summary2.json>
#
# 環境變數覆寫：
#   B2_OFFLINE_OUT_JSON       摘要 JSON 路徑（預設 .scratch/b2-final/offline-all-summary.json）
#   B2_OFFLINE_STEPS_FILE     自訂步驟清單 JSON（供單元測試驗證失敗／管線傳播）
#   B2_OFFLINE_DRY_MANIFEST   寫出解析後的步驟清單 JSON 後即以 0 結束（不執行步驟）

set -u
setopt pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PYTHONDONTWRITEBYTECODE=1

typeset -g PY="/opt/homebrew/bin/python3"
typeset -g NODE="/opt/homebrew/bin/node"
typeset -g ACCEPT_DIR="${0:A:h}"
typeset -g PLAN_DIR="${ACCEPT_DIR:h}"
typeset -g ROOT_DIR="${PLAN_DIR:h}"

typeset -g OUT_JSON="${B2_OFFLINE_OUT_JSON:-$ROOT_DIR/.scratch/b2-final/offline-all-summary.json}"
typeset -g STEPS_FILE="${B2_OFFLINE_STEPS_FILE:-}"
typeset -g DRY_MANIFEST="${B2_OFFLINE_DRY_MANIFEST:-}"
typeset -g COMPARE_A=""
typeset -g COMPARE_B=""

while (( $# > 0 )); do
  case "$1" in
    --out)
      if (( $# < 2 )); then print -u2 "參數錯誤：--out 缺少路徑"; exit 2; fi
      OUT_JSON="$2"; shift 2 ;;
    --steps-json)
      if (( $# < 2 )); then print -u2 "參數錯誤：--steps-json 缺少路徑"; exit 2; fi
      STEPS_FILE="$2"; shift 2 ;;
    --dry-manifest)
      if (( $# < 2 )); then print -u2 "參數錯誤：--dry-manifest 缺少路徑"; exit 2; fi
      DRY_MANIFEST="$2"; shift 2 ;;
    --compare)
      if (( $# < 3 )); then print -u2 "參數錯誤：--compare 需要兩個 JSON 路徑"; exit 2; fi
      COMPARE_A="$2"; COMPARE_B="$3"; shift 3 ;;
    -h|--help)
      print -r -- "用法：$0 [--out <summary.json>] [--steps-json <steps.json>] [--dry-manifest <manifest.json>] | --compare <json1> <json2>"
      exit 0 ;;
    *)
      print -u2 "參數錯誤：未知選項 $1"
      exit 2 ;;
  esac
done

# ---------- 模式一：兩次執行結果集合一致性比對 ----------
if [[ -n "$COMPARE_A" || -n "$COMPARE_B" ]]; then
  "$PY" -I -B - "$COMPARE_A" "$COMPARE_B" <<'PYCODE'
import json
import pathlib
import sys

p1, p2 = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
reasons = []

def load_summary(path, label):
    if not path.is_file():
        reasons.append(f"{label} 不存在：{path}")
        return None
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        reasons.append(f"{label} 非合法 JSON：{exc}")
        return None
    if not isinstance(obj, dict):
        reasons.append(f"{label} 最外層非 JSON 物件")
        return None
    sr = obj.get("suite_results")
    if not isinstance(sr, dict) or not sr:
        reasons.append(f"{label} 缺少非空 suite_results")
        return None
    return obj

s1 = load_summary(p1, "json1")
s2 = load_summary(p2, "json2")
total_steps = 0

if s1 is not None and s2 is not None:
    sr1 = s1["suite_results"]
    sr2 = s2["suite_results"]
    total_steps = len(sr1)
    if s1.get("all_ok") is not True:
        reasons.append(f"json1 all_ok 非 true（failed_steps={s1.get('failed_steps')}）")
    if s2.get("all_ok") is not True:
        reasons.append(f"json2 all_ok 非 true（failed_steps={s2.get('failed_steps')}）")
    if list(sr1.keys()) != list(sr2.keys()):
        reasons.append(f"步驟集合或順序不一致：json1={list(sr1.keys())} json2={list(sr2.keys())}")
    for name in sorted(set(sr1.keys()) | set(sr2.keys())):
        v1 = sr1.get(name)
        v2 = sr2.get(name)
        if v1 != v2:
            reasons.append(f"步驟 {name} 結果不一致：json1={v1} json2={v2}")
        elif not isinstance(v1, dict) or v1.get("ok") is not True or v1.get("rc") != 0:
            reasons.append(f"步驟 {name} 未通過：{v1}")

consistent = len(reasons) == 0
print(json.dumps({
    "consistent": consistent,
    "total_steps": total_steps,
    "json1": str(p1),
    "json2": str(p2),
    "reasons": reasons,
}, ensure_ascii=False, indent=2))
sys.exit(0 if consistent else 1)
PYCODE
  exit $?
fi

# ---------- 建置或載入步驟清單（17 項內建步驟或自訂 JSON） ----------
typeset -g OUT_DIR="${OUT_JSON:A:h}"
typeset -g RUN_TMP_DIR="$OUT_DIR/run-meta"
typeset -g LOG_DIR="$OUT_DIR/logs"
typeset -g PYCACHE_DIR="$OUT_DIR/pycache"
typeset -g RESOLVED_STEPS=""
if [[ -n "$DRY_MANIFEST" ]]; then
  mkdir -p "${DRY_MANIFEST:A:h}"
  RESOLVED_STEPS="$DRY_MANIFEST"
else
  mkdir -p "$RUN_TMP_DIR" "$LOG_DIR" "$PYCACHE_DIR"
  RESOLVED_STEPS="$RUN_TMP_DIR/resolved-steps.json"
fi

"$PY" -I -B - "$PLAN_DIR" "$PY" "$NODE" "$PYCACHE_DIR" "$STEPS_FILE" "$RESOLVED_STEPS" <<'PYCODE'
import json
import pathlib
import shlex
import sys

plan_dir = pathlib.Path(sys.argv[1])
py_bin = sys.argv[2]
node_bin = sys.argv[3]
pycache_dir = sys.argv[4]
steps_file = sys.argv[5]
out_path = pathlib.Path(sys.argv[6])

q = shlex.quote

def p(rel: str) -> str:
    return q(str(plan_dir / rel))

if steps_file:
    src = pathlib.Path(steps_file)
    if not src.is_file():
        print(f"參數錯誤：找不到步驟檔 {src}", file=sys.stderr)
        sys.exit(2)
    raw = json.loads(src.read_text(encoding="utf-8"))
    items = raw["steps"] if isinstance(raw, dict) and isinstance(raw.get("steps"), list) else raw
    if not isinstance(items, list) or len(items) == 0:
        print("參數錯誤：步驟清單必須為非空陣列", file=sys.stderr)
        sys.exit(2)
    steps = []
    seen = set()
    for idx, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not item["name"].strip() or not isinstance(item.get("cmd"), str) or not item["cmd"].strip():
            print(f"參數錯誤：第 {idx} 項步驟格式不合法：{item!r}", file=sys.stderr)
            sys.exit(2)
        nm = item["name"].strip()
        if nm in seen:
            print(f"參數錯誤：重複的步驟名稱 {nm}", file=sys.stderr)
            sys.exit(2)
        seen.add(nm)
        steps.append({"name": nm, "cmd": item["cmd"]})
else:
    zsh_files = [
        "b2.sh",
        "診斷/b2_diag.sh",
        "清理保護最小測試/b2_cleanup_lib.zsh",
        "b2離線測試/fake_docker.zsh",
        "驗收/run_all_offline.sh",
    ]
    mjs_files = [
        "ui-driver/b2_ui_driver.mjs",
        "ui-driver/fake-ui/fake_gateway.mjs",
        "F階段/b2_f4_close.mjs",
        "診斷/b2_diag_probe.mjs",
        "診斷/sqlite_query.mjs",
    ]
    py_files = [
        "b2_tools.py",
        "F階段/b2_fcheck.py",
        "端到端離線測試/run_e2e_tests.py",
        "驗收/check_clean_env.py",
        "驗收/check_diag_runs.py",
    ]
    syntax_parts = [f"/bin/zsh -n {p(f)}" for f in zsh_files]
    syntax_parts += [f"{q(node_bin)} --check {p(f)}" for f in mjs_files]
    syntax_parts.append(
        f"{q(py_bin)} -I -B -X {q('pycache_prefix=' + pycache_dir)} -m py_compile "
        + " ".join(p(f) for f in py_files)
    )
    syntax_cmd = " && ".join(syntax_parts)

    steps = [
        {"name": "syntax_check", "cmd": syntax_cmd},
        {"name": "cleanup_tests", "cmd": f"{q(py_bin)} -I -B {p('清理保護最小測試/run_tests.py')}"},
        {"name": "fcheck_tests", "cmd": f"B2_F4_TEST_CHROME=1 {q(py_bin)} -I -B -m unittest discover -s {p('F階段/tests')} -v"},
        {"name": "check_clean_env_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('驗收/tests')} -p 'test_check_clean_env.py' -v"},
        {"name": "check_diag_runs_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('驗收/tests')} -p 'test_check_diag_runs.py' -v"},
        {"name": "run_all_offline_unit_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('驗收/tests')} -p 'test_run_all_offline.py' -v"},
        {"name": "diag_judge_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('診斷/tests')} -p 'test_diag_judge.py' -v"},
        {"name": "sqlite_query_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('診斷/tests')} -p 'test_sqlite_query.py' -v"},
        {"name": "diag_offline_tests", "cmd": f"{q(py_bin)} -I -B {p('診斷/tests/run_diag_offline_tests.py')}"},
        {"name": "diag_probe_tests", "cmd": f"{q(py_bin)} -I -B {p('診斷/tests/run_probe_tests.py')}"},
        {"name": "diag_e2e_offline_tests", "cmd": f"{q(py_bin)} -I -B {p('診斷/tests/run_diag_e2e_offline_test.py')}"},
        {"name": "ui_driver_tests", "cmd": f"{q(py_bin)} -I -B {p('ui-driver/run_driver_tests.py')}"},
        {"name": "b2_offline_tests", "cmd": f"{q(py_bin)} -I -B {p('b2離線測試/run_offline_tests.py')}"},
        {"name": "e2e_offline_tests", "cmd": f"{q(py_bin)} -I -B {p('端到端離線測試/run_e2e_tests.py')}"},
        {"name": "check_r_run_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('驗收/tests')} -p 'test_check_r_run.py' -v"},
        {"name": "check_f_run_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('驗收/tests')} -p 'test_check_f_run.py' -v"},
        {"name": "check_all_ac_tests", "cmd": f"{q(py_bin)} -I -B -m unittest discover -s {p('驗收/tests')} -p 'test_check_all_ac.py' -v"},
    ]

out_path.write_text(json.dumps({"steps": steps}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PYCODE
rc_gen=$?
if (( rc_gen != 0 )); then
  exit $rc_gen
fi

# Dry manifest 模式：輸出步驟清單後直接結束
if [[ -n "$DRY_MANIFEST" ]]; then
  print -r -- "已輸出步驟清單至：$DRY_MANIFEST"
  exit 0
fi

# ---------- 依序執行全部步驟 ----------
typeset -g RESULTS_JSONL="$RUN_TMP_DIR/step-results.jsonl"
: > "$RESULTS_JSONL"

typeset -i TOTAL_STEPS=0
TOTAL_STEPS=$("$PY" -I -B -c 'import json,sys; print(len(json.load(open(sys.argv[1]))["steps"]))' "$RESOLVED_STEPS")

typeset -i idx=0 any_fail=0
for (( idx = 0; idx < TOTAL_STEPS; idx++ )); do
  step_name=$("$PY" -I -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["steps"][int(sys.argv[2])]["name"])' "$RESOLVED_STEPS" "$idx")
  step_cmd=$("$PY" -I -B -c 'import json,sys; print(json.load(open(sys.argv[1]))["steps"][int(sys.argv[2])]["cmd"])' "$RESOLVED_STEPS" "$idx")
  step_log="$LOG_DIR/${step_name}.log"
  : > "$step_log"

  print -r -- "=== [$((idx + 1))/$TOTAL_STEPS] $step_name ==="
  t_start=$("$PY" -I -B -c 'import time; print(f"{time.monotonic():.6f}")')

  # 於子 shell 清除 B2_OFFLINE_* 避免防遞迴污染，並強制開啟 pipefail；同時透過 pipestatus 確保 tee 不吞退出碼
  typeset -i rc_cmd=0 rc_tee=0 step_rc=0
  (
    unset B2_OFFLINE_OUT_JSON B2_OFFLINE_STEPS_FILE B2_OFFLINE_DRY_MANIFEST
    cd "$ROOT_DIR"
    /bin/zsh -o pipefail -c "$step_cmd"
  ) 2>&1 | /usr/bin/tee "$step_log"
  rc_cmd=${pipestatus[1]:-1}
  rc_tee=${pipestatus[2]:-0}
  if (( rc_cmd != 0 )); then
    step_rc=$rc_cmd
  else
    step_rc=$rc_tee
  fi

  t_end=$("$PY" -I -B -c 'import time; print(f"{time.monotonic():.6f}")')
  if (( step_rc != 0 )); then
    any_fail=1
    print -r -- "--- FAIL [$step_name] rc=$step_rc (log: $step_log) ---"
  else
    print -r -- "--- OK   [$step_name] rc=0 ---"
  fi

  "$PY" -I -B - "$RESULTS_JSONL" "$step_name" "$step_cmd" "$step_rc" "$t_start" "$t_end" "$step_log" <<'PYCODE'
import json
import pathlib
import sys

out_jsonl = pathlib.Path(sys.argv[1])
name = sys.argv[2]
cmd = sys.argv[3]
rc = int(sys.argv[4])
elapsed = round(max(0.0, float(sys.argv[6]) - float(sys.argv[5])), 3)
log_path = sys.argv[7]
rec = {
    "name": name,
    "cmd": cmd,
    "rc": rc,
    "ok": rc == 0,
    "elapsed_s": elapsed,
    "log": log_path,
}
with out_jsonl.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
PYCODE
done

# ---------- 彙總摘要 JSON ----------
"$PY" -I -B - "$RESULTS_JSONL" "$OUT_JSON" <<'PYCODE'
import json
import pathlib
import sys

jsonl_path = pathlib.Path(sys.argv[1])
out_json = pathlib.Path(sys.argv[2])

steps = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
failed_steps = [s["name"] for s in steps if not s["ok"]]
suite_results = {s["name"]: {"ok": bool(s["ok"]), "rc": int(s["rc"])} for s in steps}
summary = {
    "all_ok": len(steps) > 0 and len(failed_steps) == 0,
    "total": len(steps),
    "passed": len(steps) - len(failed_steps),
    "failed": len(failed_steps),
    "failed_steps": failed_steps,
    "suite_results": suite_results,
    "steps": steps,
}
out_json.parent.mkdir(parents=True, exist_ok=True)
out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
PYCODE
rc_sum=$?
if (( rc_sum != 0 )); then
  print -u2 "摘要 JSON 寫入失敗（rc=$rc_sum）"
  exit 1
fi

print -r -- ""
print -r -- "================ 離線全回歸摘要 ================"
print -r -- "摘要 JSON：$OUT_JSON"
"$PY" -I -B - "$OUT_JSON" <<'PYCODE'
import json
import pathlib
import sys

s = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
print(f"總計：{s['total']} 項，通過：{s['passed']}，失敗：{s['failed']}，all_ok={s['all_ok']}")
if s["failed_steps"]:
    print("失敗步驟：")
    for st in s["steps"]:
        if not st["ok"]:
            print(f"  - {st['name']} (rc={st['rc']}, elapsed={st['elapsed_s']}s, log={st['log']})")
PYCODE

if (( any_fail != 0 )); then
  exit 1
fi
exit 0
