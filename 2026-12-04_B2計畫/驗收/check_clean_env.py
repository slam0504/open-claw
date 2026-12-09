#!/usr/bin/env python3
"""check_clean_env.py — B2 計畫環境檢查、診斷核准檔驗證與受保護資源基準檢核工具。

純 Python 標準庫實作（相容 Python 3.15），執行過程不產生暫存檔。
所有子指令皆輸出 JSON 至 stdout；全部通過回傳 exit 0，任一不符回傳 exit 1。

子指令：
  approval <approval.json> [--plan-dir <dir>] [--env-json <path>] [--now <ISO8601>]
  preflight [--state-json <path>] [--root <dir>] [--docker-bin <path>]
  clean [--state-json <path>] [--root <dir>] [--docker-bin <path>]
  snapshot-protected --out <baseline.json> [--root <dir>] [--docker-bin <path>] [--skip-docker] [--container-id <id>]
  protected --baseline <baseline.json> [--root <dir>] [--docker-bin <path>] [--skip-docker] [--container-id <id>]

--state-json 格式（供 preflight / clean 離線單元測試注入狀態）：
  {
    "root": "<repo_root>",
    "ollama_version_output": "...",
    "ollama_version_rc": 0,
    "procs": [...],
    "procs_error": null,
    "ps_lines": [...],
    "ps_error": null,
    "listening_ports": {"11439": [...], "18960": [...]},
    "ports_error": {},
    "docker_image_id": "sha256:...",
    "docker_image_error": null,
    "docker_containers": ["flamboyant_cerf"],
    "docker_containers_error": null,
    "memory_pressure_output": "System-wide memory free percentage: 45%",
    "memory_pressure_rc": 0
  }
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

DEFAULT_PLAN_DIR = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_ROOT = DEFAULT_PLAN_DIR.parent

DEFAULT_PYTHON = "/opt/homebrew/bin/python3"
DEFAULT_NODE = "/opt/homebrew/bin/node"
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
DEFAULT_OLLAMA = "/opt/homebrew/bin/ollama"
DEFAULT_DOCKER = "/Applications/OrbStack.app/Contents/MacOS/xbin/docker"
DEFAULT_PGREP = "/usr/bin/pgrep"
DEFAULT_PS = "/bin/ps"
DEFAULT_LSOF = "/usr/sbin/lsof"
DEFAULT_MEMORY_PRESSURE = "/usr/bin/memory_pressure"

DEFAULT_IMAGE = "sha256:dd75e85458cd582fedf4f4adee03c9fab86e5024e36c5cc57085725867ab7442"
DEFAULT_MODEL = "qwen3.6:35b-mlx"
DEFAULT_MIN_OLLAMA_VERSION = "0.40.18"
DEFAULT_MODEL_MANIFEST = os.path.join(
    os.path.expanduser("~"),
    ".ollama",
    "models",
    "manifests",
    "registry.ollama.ai",
    "library",
    "qwen3.6",
    "35b-mlx",
)

APPROVAL_SCHEMA = "b2diag-approval-v1"
BASELINE_SCHEMA = "b2-protected-baseline-v1"
MIN_APPROVAL_DURATION = datetime.timedelta(hours=47)
MAX_APPROVAL_DURATION = datetime.timedelta(hours=49)

REQUIRED_APPROVAL_FILES = (
    "診斷/b2_diag.sh",
    "診斷/b2_diag_probe.mjs",
    "診斷/sqlite_query.mjs",
    "診斷/diag_judge.py",
    "b2_tools.py",
    "清理保護最小測試/b2_cleanup_lib.zsh",
)

ENV_KEYS = (
    "node",
    "chrome",
    "playwright_core",
    "playwright_core_tree_sha256",
    "image",
    "model",
    "model_manifest_sha256",
    "ollama",
)

ALLOWED_CONTAINER = "flamboyant_cerf"
PROC_PATTERN = "ollama|llama-server|mlx"
WATCHED_PORTS = (11439, 18960)
MIN_MEMORY_FREE_PCT = 20

PROTECTED_RUNS = (
    "R-20261205-030648",
    "R-20261206-215243",
    "R-20261207-091045",
    "R-20261207-091326",
)

PROTECTED_LEDGERS = (
    "b2r-batch-20261206-02",
    "b2r-batch-20261206-03",
)

EXPECTED_BATCH03_LEDGER_SHA256 = "9186a358bded624374d9cee3ba16cb01c283df9c2646ac09d1c1c01acf8ec2a8"

HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
VERSION_RE = re.compile(r"\d+(?:\.\d+)+")
VERSION_BAD_TAIL_RE = re.compile(r"^[-+A-Za-z_]")


def emit(payload: dict) -> int:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("ok") else 1


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def is_hex64(value) -> bool:
    return isinstance(value, str) and bool(HEX64_RE.fullmatch(value))


def exact_equal(a, b) -> bool:
    return type(a) is type(b) and a == b


def tree_sha256(root: pathlib.Path) -> tuple[str, int]:
    """計算目錄樹的確定性 SHA-256（相對路徑排序後納入檔案內容、符號連結與子目錄）。"""
    if os.path.islink(root) or not os.path.isdir(root):
        raise RuntimeError(f"不是一般目錄：{root}")
    entries: list[tuple[str, str, str]] = []
    file_count = 0
    for dp, dns, fns in os.walk(root):
        for name in dns + fns:
            full = os.path.join(dp, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if os.path.islink(full):
                entries.append((rel, "L", sha256_text(os.readlink(full))))
            elif os.path.isfile(full):
                entries.append((rel, "F", sha256_file(pathlib.Path(full))))
                file_count += 1
            elif os.path.isdir(full):
                entries.append((rel, "D", ""))
            else:
                raise RuntimeError(f"不支援的檔案類型（非一般檔案、目錄或符號連結）：{full}")
    h = hashlib.sha256()
    for rel, kind, digest in sorted(entries, key=lambda item: (item[0].encode("utf-8"), item[1])):
        h.update(kind.encode("ascii") + b"\0" + rel.encode("utf-8") + b"\0" + digest.encode("ascii") + b"\n")
    return h.hexdigest(), file_count


def parse_iso_aware(value, field_name: str, problems: list[str]) -> datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{field_name} 缺少或不是非空字串")
        return None
    try:
        dt = datetime.datetime.fromisoformat(value)
    except ValueError as exc:
        problems.append(f"{field_name} 不是合法的 ISO 8601 時間：{value!r}（{exc}）")
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        problems.append(f"{field_name} 缺少時區資訊：{value!r}")
        return None
    return dt


def parse_version_at_least(text: str, min_version: str) -> tuple[bool, str | None, str]:
    """比對三段語意版本號（與 b2_diag.sh 的 b2sh_version_at_least 一致）。"""
    found_unique: list[str] = []
    for match in VERSION_RE.finditer(text or ""):
        tail = text[match.end():]
        if VERSION_BAD_TAIL_RE.match(tail):
            return False, None, f"偵測到帶後綴的版本號（無法判定）：{match.group(0)}{tail[:16]}"
        ver = match.group(0)
        if ver not in found_unique:
            found_unique.append(ver)
    if len(found_unique) != 1:
        return False, None, f"無法唯一判定版本號（找到 {len(found_unique)} 個：{found_unique}）"
    ver_str = found_unique[0]
    got_parts = ver_str.split(".")
    min_parts = min_version.split(".")
    if len(got_parts) != 3 or len(min_parts) != 3:
        return False, None, f"版本號不是三段格式：實際 {ver_str!r}、最低 {min_version!r}"
    got_tuple = tuple(int(p) for p in got_parts)
    min_tuple = tuple(int(p) for p in min_parts)
    if got_tuple < min_tuple:
        return False, ver_str, f"Ollama 版本 {ver_str} 低於最低需求 {min_version}"
    return True, ver_str, f"Ollama 版本 {ver_str} >= {min_version}"


def parse_memory_free_pct(text: str) -> int | None:
    prefix = "System-wide memory free percentage:"
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith(prefix):
            raw = stripped[len(prefix):].strip()
            if raw.endswith("%"):
                num = raw[:-1].strip()
                if num.isdigit():
                    return int(num)
    return None


def find_stale_chrome(ps_lines: list[str], root: pathlib.Path) -> list[str]:
    roots = {str(root)}
    try:
        roots.add(str(root.resolve()))
    except OSError:
        pass
    needles = []
    for r in roots:
        r_clean = r.rstrip("/")
        needles.append(f"--user-data-dir={r_clean}/.scratch/b2-diag/runs/")
        needles.append(f"--user-data-dir={r_clean}/.scratch/b2/runs/")
    hits = []
    for line in ps_lines:
        if any(needle in line for needle in needles):
            hits.append(line.strip())
    return hits


def run_cmd(argv: list[str], timeout: int = 20, extra_env: dict | None = None) -> tuple[int | None, str, str, str | None]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra_env:
        env.update(extra_env)
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)
        return proc.returncode, proc.stdout, proc.stderr, None
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "", "", f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------------------
# Subcommand 1: approval
# ------------------------------------------------------------------

def load_actual_environment(plan_dir: pathlib.Path, env_json_path: str | None, problems: list[str]) -> dict | None:
    if env_json_path is not None:
        try:
            raw = json.loads(pathlib.Path(env_json_path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"無法讀取或解析 --env-json ({env_json_path})：{exc}")
            return None
        if not isinstance(raw, dict) or not isinstance(raw.get("environment"), dict):
            problems.append("--env-json 必須為含 environment 物件的 JSON 物件")
            return None
        return raw["environment"]

    tools_path = plan_dir / "b2_tools.py"
    argv = [
        DEFAULT_PYTHON,
        "-I",
        str(tools_path),
        "env-fingerprint",
        str(plan_dir),
        DEFAULT_NODE,
        DEFAULT_CHROME,
        DEFAULT_MODEL_MANIFEST,
        DEFAULT_IMAGE,
        DEFAULT_MODEL,
        DEFAULT_MIN_OLLAMA_VERSION,
    ]
    rc, stdout, stderr, err = run_cmd(argv, timeout=60)
    if err is not None:
        problems.append(f"呼叫 b2_tools.py env-fingerprint 失敗：{err}")
        return None
    if rc != 0:
        problems.append(f"b2_tools.py env-fingerprint 回傳非 0（rc={rc}）：{stderr.strip()[:300]}")
        return None
    try:
        raw = json.loads(stdout)
    except ValueError as exc:
        problems.append(f"b2_tools.py env-fingerprint 輸出不是合法 JSON：{exc}")
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("environment"), dict):
        problems.append("b2_tools.py env-fingerprint 輸出缺少 environment 物件")
        return None
    return raw["environment"]


def cmd_approval(args: argparse.Namespace) -> int:
    approval_path = pathlib.Path(args.approval_json)
    plan_dir = pathlib.Path(args.plan_dir) if args.plan_dir else DEFAULT_PLAN_DIR
    problems: list[str] = []
    checks = {
        "schema": False,
        "validity_window": False,
        "files": False,
        "environment": False,
    }
    duration_hours: float | None = None

    try:
        approval = json.loads(approval_path.read_text(encoding="utf-8"))
        if not isinstance(approval, dict):
            raise ValueError("最外層不是 JSON 物件")
    except (OSError, ValueError) as exc:
        problems.append(f"核准檔不存在、無法讀取或不是合法 JSON：{exc}")
        return emit({
            "command": "approval",
            "ok": False,
            "approval_path": str(approval_path),
            "plan_dir": str(plan_dir),
            "checks": checks,
            "duration_hours": duration_hours,
            "problems": problems,
        })

    # 1. Schema
    if approval.get("schema") == APPROVAL_SCHEMA:
        checks["schema"] = True
    else:
        problems.append(f"schema 應為 {APPROVAL_SCHEMA!r}，實際為 {approval.get('schema')!r}")

    # 2. Validity window
    win_problems: list[str] = []
    vf = parse_iso_aware(approval.get("valid_from"), "valid_from", win_problems)
    vu = parse_iso_aware(approval.get("valid_until"), "valid_until", win_problems)
    if args.now is not None:
        now = parse_iso_aware(args.now, "--now", win_problems)
    else:
        now = datetime.datetime.now().astimezone()

    if vf is not None and vu is not None:
        delta = vu - vf
        duration_hours = round(delta.total_seconds() / 3600.0, 6)
        if delta < MIN_APPROVAL_DURATION:
            win_problems.append(
                f"有效期間不足 47 小時：實際 {duration_hours:.4f} 小時（valid_from={approval.get('valid_from')}, valid_until={approval.get('valid_until')}）"
            )
        elif delta > MAX_APPROVAL_DURATION:
            win_problems.append(
                f"有效期間超過 49 小時上限：實際 {duration_hours:.4f} 小時（valid_from={approval.get('valid_from')}, valid_until={approval.get('valid_until')}）"
            )
        if now is not None:
            if now < vf:
                win_problems.append(f"核准尚未生效（now={now.isoformat()} < valid_from={vf.isoformat()}）")
            elif now > vu:
                win_problems.append(f"核准已過期（now={now.isoformat()} > valid_until={vu.isoformat()}）")
    if not win_problems:
        checks["validity_window"] = True
    else:
        problems.extend(win_problems)

    # 3. Files (exact 6 files + SHA-256)
    file_problems: list[str] = []
    files_list = approval.get("files")
    if not isinstance(files_list, list):
        file_problems.append("files 缺少或不是陣列")
    else:
        listed: dict[str, list[str]] = {}
        for idx, entry in enumerate(files_list):
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str) or not isinstance(entry.get("sha256"), str):
                file_problems.append(f"files[{idx}] 格式錯誤，必須含字串 path 與 sha256")
                continue
            if not is_hex64(entry["sha256"]):
                file_problems.append(f"files[{idx}] ({entry['path']}) 的 sha256 不是 64 位十六進位字串")
            listed.setdefault(entry["path"], []).append(entry["sha256"].lower())

        for path_key, shas in sorted(listed.items()):
            if len(shas) > 1:
                file_problems.append(f"files 重複列出檔案：{path_key}")

        required_set = set(REQUIRED_APPROVAL_FILES)
        listed_set = set(listed.keys())
        missing_entries = sorted(required_set - listed_set)
        extra_entries = sorted(listed_set - required_set)
        if missing_entries:
            file_problems.append(f"files 缺少必要檔案：{missing_entries}")
        if extra_entries:
            file_problems.append(f"files 含多餘檔案（必須精確涵蓋 6 個檔案）：{extra_entries}")

        for rel in REQUIRED_APPROVAL_FILES:
            if rel not in listed or len(listed[rel]) != 1:
                continue
            full_path = plan_dir / rel
            if not full_path.is_file():
                file_problems.append(f"磁碟上找不到檔案：{rel}（{full_path}）")
                continue
            try:
                actual_sha = sha256_file(full_path)
            except OSError as exc:
                file_problems.append(f"無法讀取 {rel}：{exc}")
                continue
            expected_sha = listed[rel][0]
            if actual_sha != expected_sha:
                file_problems.append(f"{rel} SHA-256 不符：核准 {expected_sha}、實際 {actual_sha}")

    if not file_problems:
        checks["files"] = True
    else:
        problems.extend(file_problems)

    # 4. Environment
    env_problems: list[str] = []
    want_env = approval.get("environment")
    if not isinstance(want_env, dict):
        env_problems.append("核准檔缺少 environment 物件或型別錯誤")
    actual_env = load_actual_environment(plan_dir, args.env_json, env_problems)
    if isinstance(want_env, dict) and isinstance(actual_env, dict):
        missing_std_keys = sorted(set(ENV_KEYS) - set(actual_env.keys()))
        if missing_std_keys:
            env_problems.append(f"實際環境指紋缺少必要欄位：{missing_std_keys}")
        for key in sorted(set(want_env.keys()) | set(actual_env.keys())):
            if key not in want_env:
                env_problems.append(f"environment 缺少鍵：{key}")
            elif key not in actual_env:
                env_problems.append(f"environment 含多餘鍵：{key}")
            elif not exact_equal(want_env[key], actual_env[key]):
                env_problems.append(
                    f"environment.{key} 不符：核准 {want_env[key]!r}、實際 {actual_env[key]!r}"
                )

    if not env_problems:
        checks["environment"] = True
    else:
        problems.extend(env_problems)

    return emit({
        "command": "approval",
        "ok": not problems,
        "approval_path": str(approval_path),
        "plan_dir": str(plan_dir),
        "checks": checks,
        "duration_hours": duration_hours,
        "problems": problems,
    })


# ------------------------------------------------------------------
# Subcommands 2 & 3: preflight & clean
# ------------------------------------------------------------------

def load_state_json(path: str, problems: list[str]) -> dict | None:
    try:
        data = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("最外層不是 JSON 物件")
        return data
    except (OSError, ValueError) as exc:
        problems.append(f"無法讀取或解析 --state-json ({path})：{exc}")
        return None


def collect_live_procs() -> tuple[list[str] | None, str | None]:
    rc, stdout, stderr, err = run_cmd([DEFAULT_PGREP, "-fl", PROC_PATTERN], timeout=20)
    if err is not None:
        return None, f"pgrep 執行失敗：{err}"
    if rc == 0 and stdout.strip():
        return [line.strip() for line in stdout.splitlines() if line.strip()], None
    if rc == 1 and not stdout.strip() and not stderr.strip():
        return [], None
    return None, f"pgrep 查詢異常（rc={rc}）：stderr={stderr.strip()[:200]}"


def collect_live_ps() -> tuple[list[str] | None, str | None]:
    rc, stdout, stderr, err = run_cmd([DEFAULT_PS, "-axww", "-o", "pid=,command="], timeout=20)
    if err is not None:
        return None, f"ps 執行失敗：{err}"
    if rc != 0 or not stdout.strip():
        return None, f"ps 查詢異常（rc={rc}）：{stderr.strip()[:200]}"
    return [line for line in stdout.splitlines() if line.strip()], None


def collect_live_port(port: int) -> tuple[list[str] | None, str | None]:
    rc, stdout, stderr, err = run_cmd([DEFAULT_LSOF, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], timeout=20)
    if err is not None:
        return None, f"lsof 查詢連接埠 {port} 失敗：{err}"
    if rc == 0 and stdout.strip():
        return [line.strip() for line in stdout.splitlines() if line.strip()], None
    if rc == 1 and not stdout.strip() and not stderr.strip():
        return [], None
    return None, f"lsof 查詢連接埠 {port} 異常（rc={rc}）：{stderr.strip()[:200]}"


def collect_live_docker_containers(docker_bin: str) -> tuple[list[str] | None, str | None]:
    rc, stdout, stderr, err = run_cmd([docker_bin, "ps", "-a", "--format", "{{.Names}}"], timeout=30)
    if err is not None:
        return None, f"docker ps 執行失敗：{err}"
    if rc != 0:
        return None, f"docker ps 失敗（rc={rc}）：{stderr.strip()[:200]}"
    return [line.strip() for line in stdout.splitlines() if line.strip()], None


def collect_live_docker_image(docker_bin: str) -> tuple[str | None, str | None]:
    rc, stdout, stderr, err = run_cmd([docker_bin, "image", "inspect", "-f", "{{.Id}}", DEFAULT_IMAGE], timeout=30)
    if err is not None:
        return None, f"docker image inspect 執行失敗：{err}"
    if rc != 0:
        return None, f"docker image inspect 失敗（rc={rc}）：{stderr.strip()[:200]}"
    return stdout.strip(), None


def check_clean_subset(
    state: dict | None,
    root: pathlib.Path,
    docker_bin: str,
    checks: dict[str, bool],
    details: dict,
    problems: list[str],
) -> None:
    # 1. No ollama|llama-server|mlx processes
    if state is not None:
        procs_err = state.get("procs_error")
        procs = state.get("procs") if procs_err is None else None
        if procs_err is None and not isinstance(procs, list):
            procs_err = "state-json 的 procs 必須是陣列"
    else:
        procs, procs_err = collect_live_procs()

    if procs_err is not None:
        checks["no_model_procs"] = False
        problems.append(f"模型程序檢查失敗：{procs_err}")
    elif procs:
        checks["no_model_procs"] = False
        details["model_procs"] = procs
        problems.append(f"偵測到執行中的 ollama/llama-server/mlx 程序：{procs}")
    else:
        checks["no_model_procs"] = True
        details["model_procs"] = []

    # 2. No residual B2 / diag Chrome processes
    if state is not None:
        ps_err = state.get("ps_error")
        ps_lines = state.get("ps_lines") if ps_err is None else None
        if ps_err is None and not isinstance(ps_lines, list):
            ps_err = "state-json 的 ps_lines 必須是陣列"
    else:
        ps_lines, ps_err = collect_live_ps()

    if ps_err is not None:
        checks["no_stale_chrome"] = False
        problems.append(f"瀏覽器程序檢查失敗：{ps_err}")
    else:
        stale = find_stale_chrome([str(x) for x in ps_lines], root)
        details["stale_chrome"] = stale
        if stale:
            checks["no_stale_chrome"] = False
            problems.append(f"偵測到殘留的 B2/diag Chrome 程序：{stale}")
        else:
            checks["no_stale_chrome"] = True

    # 3. Ports 11439, 18960 free
    ports_detail = {}
    for port in WATCHED_PORTS:
        key = f"port_{port}_free"
        if state is not None:
            ports_error_map = state.get("ports_error") or {}
            perr = ports_error_map.get(str(port)) if isinstance(ports_error_map, dict) else "ports_error 型別錯誤"
            if perr is None:
                lmap = state.get("listening_ports")
                if not isinstance(lmap, dict) or str(port) not in lmap or not isinstance(lmap[str(port)], list):
                    perr = f"state-json 缺少 listening_ports['{port}'] 陣列"
                    listeners = None
                else:
                    listeners = lmap[str(port)]
            else:
                listeners = None
        else:
            listeners, perr = collect_live_port(port)

        if perr is not None:
            checks[key] = False
            problems.append(f"連接埠 {port} 檢查失敗：{perr}")
        elif listeners:
            checks[key] = False
            ports_detail[str(port)] = listeners
            problems.append(f"連接埠 {port} 已被監聽：{listeners}")
        else:
            checks[key] = True
            ports_detail[str(port)] = []
    details["listening_ports"] = ports_detail

    # 4. Docker containers must contain flamboyant_cerf as the sole container
    if state is not None:
        ct_err = state.get("docker_containers_error")
        containers = state.get("docker_containers") if ct_err is None else None
        if ct_err is None and not isinstance(containers, list):
            ct_err = "state-json 的 docker_containers 必須是陣列"
    else:
        containers, ct_err = collect_live_docker_containers(docker_bin)

    if ct_err is not None:
        checks["docker_containers"] = False
        problems.append(f"Docker 容器清單檢查失敗：{ct_err}")
    else:
        names = [str(c).strip() for c in containers if str(c).strip()]
        extras = [c for c in names if c != ALLOWED_CONTAINER]
        allowed_count = names.count(ALLOWED_CONTAINER)
        details["docker_containers"] = names
        ct_problems: list[str] = []
        if allowed_count == 0:
            ct_problems.append(f"缺少受保護 Docker 容器 {ALLOWED_CONTAINER}（目前容器：{names}）")
        elif allowed_count > 1:
            ct_problems.append(f"受保護 Docker 容器 {ALLOWED_CONTAINER} 重複出現（次數：{allowed_count}，目前容器：{names}）")
        if extras:
            ct_problems.append(f"存在 {ALLOWED_CONTAINER} 以外的 Docker 容器：{extras}")
        if ct_problems:
            checks["docker_containers"] = False
            problems.extend(ct_problems)
        else:
            checks["docker_containers"] = True


def resolve_root(args: argparse.Namespace, state: dict | None) -> pathlib.Path:
    if args.root:
        return pathlib.Path(args.root)
    if state is not None and isinstance(state.get("root"), str) and state["root"]:
        return pathlib.Path(state["root"])
    return DEFAULT_ROOT


def cmd_preflight(args: argparse.Namespace) -> int:
    problems: list[str] = []
    checks: dict[str, bool] = {}
    details: dict = {}
    docker_bin = args.docker_bin or DEFAULT_DOCKER

    state = None
    if args.state_json:
        state = load_state_json(args.state_json, problems)
        if state is None:
            return emit({"command": "preflight", "ok": False, "checks": checks, "details": details, "problems": problems})

    root = resolve_root(args, state)

    # 1. Ollama CLI version >= 0.40.18
    if state is not None:
        ov_rc = state.get("ollama_version_rc", 0)
        ov_out = state.get("ollama_version_output")
        if ov_rc != 0 or not isinstance(ov_out, str):
            checks["ollama_version"] = False
            problems.append(f"ollama --version 失敗（rc={ov_rc}）")
        else:
            ok_v, ver, msg = parse_version_at_least(ov_out, DEFAULT_MIN_OLLAMA_VERSION)
            checks["ollama_version"] = ok_v
            details["ollama_version"] = ver
            if not ok_v:
                problems.append(msg)
    else:
        rc, stdout, stderr, err = run_cmd([DEFAULT_OLLAMA, "--version"], timeout=20)
        if err is not None or rc != 0:
            checks["ollama_version"] = False
            problems.append(f"ollama --version 執行失敗（rc={rc}）：{err or stderr.strip()[:200]}")
        else:
            combined = f"{stdout}\n{stderr}"
            ok_v, ver, msg = parse_version_at_least(combined, DEFAULT_MIN_OLLAMA_VERSION)
            checks["ollama_version"] = ok_v
            details["ollama_version"] = ver
            if not ok_v:
                problems.append(msg)

    # 2, 3, 4, 6: shared clean checks (procs, chrome, ports, containers)
    check_clean_subset(state, root, docker_bin, checks, details, problems)

    # 5. Docker image exists with exact ID
    if state is not None:
        img_err = state.get("docker_image_error")
        img_id = state.get("docker_image_id") if img_err is None else None
    else:
        img_id, img_err = collect_live_docker_image(docker_bin)

    if img_err is not None:
        checks["docker_image"] = False
        problems.append(f"Docker 映像檢查失敗：{img_err}")
    elif img_id != DEFAULT_IMAGE:
        checks["docker_image"] = False
        details["docker_image_id"] = img_id
        problems.append(f"Docker 映像 ID 不符：預期 {DEFAULT_IMAGE}、實際 {img_id!r}")
    else:
        checks["docker_image"] = True
        details["docker_image_id"] = img_id

    # 7. Memory free percentage >= 20%
    if state is not None:
        mem_rc = state.get("memory_pressure_rc", 0)
        mem_out = state.get("memory_pressure_output")
        if mem_rc != 0 or not isinstance(mem_out, str):
            checks["memory_free"] = False
            problems.append(f"memory_pressure 失敗（rc={mem_rc}）")
        else:
            pct = parse_memory_free_pct(mem_out)
            details["memory_free_pct"] = pct
            if pct is None:
                checks["memory_free"] = False
                problems.append("無法從 memory_pressure 輸出解析記憶體可用比例")
            elif pct < MIN_MEMORY_FREE_PCT:
                checks["memory_free"] = False
                problems.append(f"記憶體可用比例 {pct}% 低於最低門檻 {MIN_MEMORY_FREE_PCT}%")
            else:
                checks["memory_free"] = True
    else:
        rc, stdout, stderr, err = run_cmd([DEFAULT_MEMORY_PRESSURE], timeout=20)
        if err is not None or rc != 0:
            checks["memory_free"] = False
            problems.append(f"memory_pressure 執行失敗（rc={rc}）：{err or stderr.strip()[:200]}")
        else:
            pct = parse_memory_free_pct(stdout)
            details["memory_free_pct"] = pct
            if pct is None:
                checks["memory_free"] = False
                problems.append("無法從 memory_pressure 輸出解析記憶體可用比例")
            elif pct < MIN_MEMORY_FREE_PCT:
                checks["memory_free"] = False
                problems.append(f"記憶體可用比例 {pct}% 低於最低門檻 {MIN_MEMORY_FREE_PCT}%")
            else:
                checks["memory_free"] = True

    return emit({
        "command": "preflight",
        "ok": not problems,
        "root": str(root),
        "checks": checks,
        "details": details,
        "problems": problems,
    })


def cmd_clean(args: argparse.Namespace) -> int:
    problems: list[str] = []
    checks: dict[str, bool] = {}
    details: dict = {}
    docker_bin = args.docker_bin or DEFAULT_DOCKER

    state = None
    if args.state_json:
        state = load_state_json(args.state_json, problems)
        if state is None:
            return emit({"command": "clean", "ok": False, "checks": checks, "details": details, "problems": problems})

    root = resolve_root(args, state)
    check_clean_subset(state, root, docker_bin, checks, details, problems)

    return emit({
        "command": "clean",
        "ok": not problems,
        "root": str(root),
        "checks": checks,
        "details": details,
        "problems": problems,
    })


# ------------------------------------------------------------------
# Subcommands 4 & 5: snapshot-protected & protected
# ------------------------------------------------------------------

def get_protected_container_id(args: argparse.Namespace, problems: list[str]) -> str | None:
    if args.skip_docker:
        cid = args.container_id
        if not isinstance(cid, str) or not cid.strip():
            problems.append("使用 --skip-docker 時必須透過 --container-id 提供非空容器 ID")
            return None
        return cid.strip()

    docker_bin = args.docker_bin or DEFAULT_DOCKER
    rc, stdout, stderr, err = run_cmd([docker_bin, "inspect", "-f", "{{.Id}}", ALLOWED_CONTAINER], timeout=30)
    if err is not None:
        problems.append(f"無法查詢受保護容器 {ALLOWED_CONTAINER}：{err}")
        return None
    if rc != 0:
        problems.append(f"docker inspect {ALLOWED_CONTAINER} 失敗（rc={rc}）：{stderr.strip()[:200]}")
        return None
    cid = stdout.strip()
    if not cid or "\n" in cid:
        problems.append(f"docker inspect {ALLOWED_CONTAINER} 回傳非預期的容器 ID：{cid!r}")
        return None
    return cid


def cmd_snapshot_protected(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root) if args.root else DEFAULT_ROOT
    out_path = pathlib.Path(args.out)
    problems: list[str] = []

    container_id = get_protected_container_id(args, problems)

    runs_data: dict[str, dict] = {}
    for run_name in PROTECTED_RUNS:
        rel_path = f".scratch/b2/runs/{run_name}"
        full_path = root / rel_path
        if not full_path.is_dir():
            problems.append(f"受保護歷史目錄不存在：{rel_path}（{full_path}）")
            continue
        try:
            digest, file_count = tree_sha256(full_path)
            runs_data[run_name] = {
                "rel_path": rel_path,
                "tree_sha256": digest,
                "file_count": file_count,
            }
        except (OSError, RuntimeError) as exc:
            problems.append(f"計算受保護目錄 {rel_path} 雜湊失敗：{exc}")

    ledgers_data: dict[str, dict] = {}
    for batch_id in PROTECTED_LEDGERS:
        rel_path = f".scratch/b2/batches/{batch_id}/ledger.jsonl"
        full_path = root / rel_path
        if not full_path.is_file():
            problems.append(f"受保護帳冊不存在：{rel_path}（{full_path}）")
            continue
        try:
            digest = sha256_file(full_path)
        except OSError as exc:
            problems.append(f"讀取受保護帳冊 {rel_path} 失敗：{exc}")
            continue
        if batch_id == "b2r-batch-20261206-03" and digest != EXPECTED_BATCH03_LEDGER_SHA256:
            problems.append(
                f"受保護帳冊 {batch_id}/ledger.jsonl 的 SHA-256 不符硬性基準："
                f"預期 {EXPECTED_BATCH03_LEDGER_SHA256}、實際 {digest}"
            )
            continue
        ledgers_data[batch_id] = {
            "rel_path": rel_path,
            "sha256": digest,
        }

    if problems:
        return emit({
            "command": "snapshot-protected",
            "ok": False,
            "out": str(out_path),
            "root": str(root),
            "problems": problems,
        })

    baseline = {
        "schema": BASELINE_SCHEMA,
        "created_at": datetime.datetime.now().astimezone().isoformat(),
        "root": str(root),
        "container": {
            "name": ALLOWED_CONTAINER,
            "id": container_id,
        },
        "runs": runs_data,
        "ledgers": ledgers_data,
    }

    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(baseline, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        problems.append(f"無法寫入基準檔 {out_path}：{exc}")
        return emit({
            "command": "snapshot-protected",
            "ok": False,
            "out": str(out_path),
            "root": str(root),
            "problems": problems,
        })

    return emit({
        "command": "snapshot-protected",
        "ok": True,
        "out": str(out_path),
        "root": str(root),
        "baseline": baseline,
        "problems": [],
    })


def cmd_protected(args: argparse.Namespace) -> int:
    root = pathlib.Path(args.root) if args.root else DEFAULT_ROOT
    baseline_path = pathlib.Path(args.baseline)
    problems: list[str] = []
    diffs: list[dict] = []
    checks = {
        "baseline_valid": False,
        "container": False,
        "runs": False,
        "ledgers": False,
    }

    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
        if not isinstance(baseline, dict):
            raise ValueError("最外層不是 JSON 物件")
    except (OSError, ValueError) as exc:
        problems.append(f"基準檔不存在、無法讀取或不是合法 JSON：{exc}")
        return emit({
            "command": "protected",
            "ok": False,
            "baseline_path": str(baseline_path),
            "root": str(root),
            "checks": checks,
            "diffs": diffs,
            "problems": problems,
        })

    # Validate baseline schema & required entries
    bl_problems: list[str] = []
    if baseline.get("schema") != BASELINE_SCHEMA:
        bl_problems.append(f"基準檔 schema 應為 {BASELINE_SCHEMA!r}，實際為 {baseline.get('schema')!r}")
    container_bl = baseline.get("container")
    if (
        not isinstance(container_bl, dict)
        or container_bl.get("name") != ALLOWED_CONTAINER
        or not isinstance(container_bl.get("id"), str)
        or not container_bl["id"].strip()
    ):
        bl_problems.append(f"基準檔缺少合法的 container ({ALLOWED_CONTAINER}) 紀錄")
    runs_bl = baseline.get("runs")
    if not isinstance(runs_bl, dict):
        bl_problems.append("基準檔缺少 runs 物件")
    else:
        for run_name in PROTECTED_RUNS:
            entry = runs_bl.get(run_name)
            if not isinstance(entry, dict) or not is_hex64(entry.get("tree_sha256")):
                bl_problems.append(f"基準檔缺少合法的 runs.{run_name}.tree_sha256")
    ledgers_bl = baseline.get("ledgers")
    if not isinstance(ledgers_bl, dict):
        bl_problems.append("基準檔缺少 ledgers 物件")
    else:
        for batch_id in PROTECTED_LEDGERS:
            entry = ledgers_bl.get(batch_id)
            if not isinstance(entry, dict) or not is_hex64(entry.get("sha256")):
                bl_problems.append(f"基準檔缺少合法的 ledgers.{batch_id}.sha256")
        b03_bl = ledgers_bl.get("b2r-batch-20261206-03")
        if isinstance(b03_bl, dict) and is_hex64(b03_bl.get("sha256")) and b03_bl["sha256"].lower() != EXPECTED_BATCH03_LEDGER_SHA256:
            bl_problems.append(
                f"基準檔中的 b2r-batch-20261206-03 雜湊不符硬性基準："
                f"預期 {EXPECTED_BATCH03_LEDGER_SHA256}、基準檔為 {b03_bl.get('sha256')!r}"
            )
            diffs.append({
                "target": "baseline:ledgers/b2r-batch-20261206-03",
                "expected": EXPECTED_BATCH03_LEDGER_SHA256,
                "actual": b03_bl.get("sha256"),
                "reason": "基準檔的 -03 帳冊雜湊與硬性基準不符",
            })

    if bl_problems:
        problems.extend(bl_problems)
        return emit({
            "command": "protected",
            "ok": False,
            "baseline_path": str(baseline_path),
            "root": str(root),
            "checks": checks,
            "diffs": diffs,
            "problems": problems,
        })
    checks["baseline_valid"] = True

    # 1. Container ID check
    ct_problems: list[str] = []
    actual_cid = get_protected_container_id(args, ct_problems)
    expected_cid = container_bl["id"].strip()
    if ct_problems:
        problems.extend(ct_problems)
        diffs.append({
            "target": f"container:{ALLOWED_CONTAINER}",
            "expected": expected_cid,
            "actual": None,
            "reason": "; ".join(ct_problems),
        })
    elif actual_cid != expected_cid:
        msg = f"受保護容器 {ALLOWED_CONTAINER} 的 ID 已改變：基準 {expected_cid}、實際 {actual_cid}"
        problems.append(msg)
        diffs.append({
            "target": f"container:{ALLOWED_CONTAINER}",
            "expected": expected_cid,
            "actual": actual_cid,
            "reason": "容器 ID 與基準不符",
        })
    else:
        checks["container"] = True

    # 2. Historical runs tree SHA-256 check
    runs_ok = True
    for run_name in PROTECTED_RUNS:
        rel_path = f".scratch/b2/runs/{run_name}"
        full_path = root / rel_path
        expected_sha = runs_bl[run_name]["tree_sha256"].lower()
        if not full_path.is_dir():
            runs_ok = False
            msg = f"受保護目錄遺失：{rel_path}"
            problems.append(msg)
            diffs.append({
                "target": f"run:{run_name}",
                "expected": expected_sha,
                "actual": None,
                "reason": "目錄不存在或已被刪除",
            })
            continue
        try:
            actual_sha, _ = tree_sha256(full_path)
        except (OSError, RuntimeError) as exc:
            runs_ok = False
            msg = f"無法計算受保護目錄 {rel_path} 雜湊：{exc}"
            problems.append(msg)
            diffs.append({
                "target": f"run:{run_name}",
                "expected": expected_sha,
                "actual": None,
                "reason": str(exc),
            })
            continue
        if actual_sha != expected_sha:
            runs_ok = False
            msg = f"受保護目錄 {rel_path} 內容已變動：基準 {expected_sha}、實際 {actual_sha}"
            problems.append(msg)
            diffs.append({
                "target": f"run:{run_name}",
                "expected": expected_sha,
                "actual": actual_sha,
                "reason": "目錄樹 SHA-256 與基準不符",
            })
    checks["runs"] = runs_ok

    # 3. Protected ledgers check
    ledgers_ok = True
    for batch_id in PROTECTED_LEDGERS:
        rel_path = f".scratch/b2/batches/{batch_id}/ledger.jsonl"
        full_path = root / rel_path
        expected_sha = ledgers_bl[batch_id]["sha256"].lower()
        if not full_path.is_file():
            ledgers_ok = False
            msg = f"受保護帳冊遺失：{rel_path}"
            problems.append(msg)
            diffs.append({
                "target": f"ledger:{batch_id}",
                "expected": expected_sha,
                "actual": None,
                "reason": "帳冊檔案不存在",
            })
            continue
        try:
            actual_sha = sha256_file(full_path)
        except OSError as exc:
            ledgers_ok = False
            msg = f"無法讀取受保護帳冊 {rel_path}：{exc}"
            problems.append(msg)
            diffs.append({
                "target": f"ledger:{batch_id}",
                "expected": expected_sha,
                "actual": None,
                "reason": str(exc),
            })
            continue
        if actual_sha != expected_sha:
            ledgers_ok = False
            msg = f"受保護帳冊 {rel_path} 雜湊不符：基準 {expected_sha}、實際 {actual_sha}"
            problems.append(msg)
            diffs.append({
                "target": f"ledger:{batch_id}",
                "expected": expected_sha,
                "actual": actual_sha,
                "reason": "帳冊 SHA-256 與基準不符",
            })
        if batch_id == "b2r-batch-20261206-03" and actual_sha != EXPECTED_BATCH03_LEDGER_SHA256:
            ledgers_ok = False
            msg = (
                f"受保護帳冊 {rel_path} 不符硬性雜湊："
                f"預期 {EXPECTED_BATCH03_LEDGER_SHA256}、實際 {actual_sha}"
            )
            problems.append(msg)
            diffs.append({
                "target": f"ledger:{batch_id}",
                "expected": EXPECTED_BATCH03_LEDGER_SHA256,
                "actual": actual_sha,
                "reason": "帳冊 SHA-256 與硬性基準不符",
            })
    checks["ledgers"] = ledgers_ok

    return emit({
        "command": "protected",
        "ok": not problems,
        "baseline_path": str(baseline_path),
        "root": str(root),
        "checks": checks,
        "diffs": diffs,
        "problems": problems,
    })


# ------------------------------------------------------------------
# CLI entry point
# ------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check_clean_env.py",
        description="B2 計畫環境檢查、診斷核准檔驗證與受保護資源基準檢核工具",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_appr = sub.add_parser("approval", help="驗證診斷啟動核准檔（b2diag-approval-v1）")
    p_appr.add_argument("approval_json", help="核准檔路徑")
    p_appr.add_argument("--plan-dir", default=None, help="B2 計畫目錄（預設為腳本上層目錄）")
    p_appr.add_argument("--env-json", default=None, help="預先產生的 env-fingerprint JSON（供離線測試）")
    p_appr.add_argument("--now", default=None, help="指定當前時間（ISO 8601 含時區，供測試）")
    p_appr.set_defaults(func=cmd_approval)

    p_pre = sub.add_parser("preflight", help="檢查本機 R0 前置條件")
    p_pre.add_argument("--state-json", default=None, help="注入假狀態 JSON（供離線測試）")
    p_pre.add_argument("--root", default=None, help="專案根目錄（預設為 repo 根目錄）")
    p_pre.add_argument("--docker-bin", default=None, help="Docker CLI 路徑")
    p_pre.set_defaults(func=cmd_preflight)

    p_clean = sub.add_parser("clean", help="檢查執行後環境完全乾淨")
    p_clean.add_argument("--state-json", default=None, help="注入假狀態 JSON（供離線測試）")
    p_clean.add_argument("--root", default=None, help="專案根目錄（預設為 repo 根目錄）")
    p_clean.add_argument("--docker-bin", default=None, help="Docker CLI 路徑")
    p_clean.set_defaults(func=cmd_clean)

    p_snap = sub.add_parser("snapshot-protected", help="建立受保護資源基準快照")
    p_snap.add_argument("--out", required=True, help="輸出的基準檔路徑")
    p_snap.add_argument("--root", default=None, help="專案根目錄（預設為 repo 根目錄）")
    p_snap.add_argument("--docker-bin", default=None, help="Docker CLI 路徑")
    p_snap.add_argument("--skip-docker", action="store_true", help="跳過 Docker 呼叫（供單元測試，須搭配 --container-id）")
    p_snap.add_argument("--container-id", default=None, help="搭配 --skip-docker 注入容器 ID")
    p_snap.set_defaults(func=cmd_snapshot_protected)

    p_prot = sub.add_parser("protected", help="比對受保護資源與基準檔")
    p_prot.add_argument("--baseline", required=True, help="基準檔路徑")
    p_prot.add_argument("--root", default=None, help="專案根目錄（預設為 repo 根目錄）")
    p_prot.add_argument("--docker-bin", default=None, help="Docker CLI 路徑")
    p_prot.add_argument("--skip-docker", action="store_true", help="跳過 Docker 呼叫（供單元測試，須搭配 --container-id）")
    p_prot.add_argument("--container-id", default=None, help="搭配 --skip-docker 注入容器 ID")
    p_prot.set_defaults(func=cmd_protected)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
