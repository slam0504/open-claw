#!/usr/bin/env python3
"""B2 端到端 R→F 離線串接測試套件（M6）。

以真實 b2.sh、真實 b2_tools.py、真實 ui-driver/b2_ui_driver.mjs、真實 F階段/b2_fcheck.py、
真實清理保護函式庫與真實無頭 Chrome，搭配唯讀重用的 b2離線測試/ 假 Docker／假 Ollama 與
ui-driver/fake-ui/fake_gateway.mjs，在隔離目錄 .scratch/b2-e2e/ 內執行完整 R→F 端到端離線串接。

絕不碰觸真實 .scratch/b2/runs/、.scratch/b2/batches/ 或系統真實 Docker／Ollama。
所有執行器皆於 p.wait() 之後、os.killpg() 之前先做唯讀殘留快照（pgid_pids、matching_pids、ports）
並斷言為空，再於 finally 執行安全網 killpg 並確認 post_cleanup 歸零。

用法：
  python3 2026-12-04_B2計畫/端到端離線測試/run_e2e_tests.py [--results <path>] [--only id1,id2]
結束碼：0＝全部情境通過；1＝有情境不通過；2＝參數錯誤。
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
PLAN = HERE.parent
ROOT = PLAN.parent
SCRATCH = ROOT / ".scratch" / "b2-e2e"
OFFLINE_DIR = PLAN / "b2離線測試"

B2_SH = PLAN / "b2.sh"
TOOLS = PLAN / "b2_tools.py"
LIB_ZSH = PLAN / "清理保護最小測試" / "b2_cleanup_lib.zsh"
BASELINE = ROOT / "2026-12-04_ACPX小實驗" / "證據" / "官方doctor.json"
FAKE_DOCKER = OFFLINE_DIR / "fake_docker.zsh"
FAKE_OLLAMA = OFFLINE_DIR / "fake_ollama.zsh"
FAKE_GATEWAY = PLAN / "ui-driver" / "fake-ui" / "fake_gateway.mjs"
DEFAULT_RESULTS = HERE / "results.json"

NODE_BIN = "/opt/homebrew/bin/node"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
MAIN_MARK = "# ================= 主流程 ================="
Q4_SHA256 = "f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5"
RESERVED_PORTS = {11439, 18960}

B2_SRC_TEXT = B2_SH.read_text(encoding="utf-8")

BASE_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
PY_BIN_DIR = str(pathlib.Path(sys.executable).resolve().parent)
EFFECTIVE_PATH = BASE_PATH if PY_BIN_DIR in BASE_PATH.split(":") else f"{PY_BIN_DIR}:{BASE_PATH}"
ENV = dict(os.environ, PATH=EFFECTIVE_PATH, PYTHONDONTWRITEBYTECODE="1")

DEL = object()


def now_iso(delta_minutes: int) -> str:
    dt = datetime.datetime.now(datetime.timezone.utc).astimezone() + datetime.timedelta(minutes=delta_minutes)
    return dt.isoformat(timespec="seconds")


def b2_const(name: str) -> str:
    m = re.search(rf"^typeset -g {name}=(\S+)\s*(#.*)?$", B2_SRC_TEXT, re.M)
    assert m, f"b2.sh 找不到常數 {name}"
    return m.group(1)


def read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


def put_text(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def read_jsonl(path: pathlib.Path):
    rows, bad = [], 0
    for line in read_text(path).splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            bad += 1
    return rows, bad


def read_json(path: pathlib.Path) -> dict:
    if not path or not path.exists():
        return {}
    try:
        obj = json.loads(read_text(path))
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def free_ports(count: int = 2) -> tuple[int, ...]:
    ports: list[int] = []
    socks: list[socket.socket] = []
    try:
        while len(ports) < count:
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
            if p in RESERVED_PORTS or p in ports:
                s.close()
                continue
            ports.append(p)
            socks.append(s)
    finally:
        for s in socks:
            s.close()
    return tuple(ports)


def port_listening(port: int) -> bool:
    s = socket.socket()
    s.settimeout(1)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def ps_rows() -> list[tuple[int, int, str, str]]:
    out = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,pgid=,stat=,command="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rows = []
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)(?:\s+(.*))?$", line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), m.group(3), m.group(4) or ""))
    return rows


def pid_alive(pid: int) -> bool:
    return any(p == pid for p, _pg, _st, _cmd in ps_rows())


def kill_matching(needle: str, own_pid: int | None = None) -> list[int]:
    hits = [
        pid
        for pid, _pg, _st, cmd in ps_rows()
        if needle in cmd and pid not in (os.getpid(), own_pid)
    ]
    for pid in hits:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return hits


def tree_has(root: pathlib.Path, needle: bytes) -> bool:
    for dp, _dirs, fns in os.walk(root):
        for fn in fns:
            try:
                if needle in (pathlib.Path(dp) / fn).read_bytes():
                    return True
            except OSError:
                pass
    return False


def tree_digest(root: pathlib.Path) -> dict[str, str]:
    h: dict[str, str] = {}
    for dp, _dirs, fns in os.walk(root):
        for fn in sorted(fns):
            p = pathlib.Path(dp) / fn
            rel = str(p.relative_to(root))
            if p.is_file() and not p.is_symlink():
                h[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
            else:
                h[rel] = "link"
    return h


def tool(*args) -> tuple[int, dict | None, str, str]:
    p = subprocess.run(
        [sys.executable, "-I", "-B", str(TOOLS), *map(str, args)],
        env=ENV,
        capture_output=True,
        text=True,
        timeout=90,
    )
    lines = p.stdout.strip().splitlines()
    try:
        j = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        j = None
    return p.returncode, j, p.stdout, p.stderr


def step_ok(steps: list[dict], name: str):
    hits = [s["ok"] for s in steps if s.get("step") == name]
    return hits[-1] if hits else None


def step_detail(steps: list[dict], name: str) -> str:
    hits = [s.get("detail", "") for s in steps if s.get("step") == name]
    return hits[-1] if hits else ""


def rep_ok(report: list[dict], step: str, contains: str = "") -> bool:
    return any(
        (x.get("step") == step or str(x.get("step", "")).startswith(step + " "))
        and x.get("ok") is True
        and contains in str(x.get("detail", ""))
        for x in report
    )


def ui_result_get(work: pathlib.Path | None, *keys, sub: str = "R3-ui"):
    if not work:
        return None
    d = read_json(work / "evidence" / sub / "result.json")
    cur = d
    for k in keys:
        if isinstance(cur, dict):
            cur = cur.get(k)
        else:
            return None
    return cur


def ledger_path(ctx: dict, batch_id: str) -> pathlib.Path:
    return ctx["root"] / ".scratch" / "b2" / "batches" / batch_id / "ledger.jsonl"


def ledger_events(ctx: dict, batch_id: str) -> list[dict]:
    return read_jsonl(ledger_path(ctx, batch_id))[0]


def e2e_ctx(name: str) -> dict:
    d = SCRATCH / name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    ports = free_ports(2)
    ctx = {
        "name": name,
        "dir": d,
        "root": d / "root",
        "ports": ports,
        "manifest": d / "model.manifest",
        "docker": d / "docker",
        "entry": d / "b2.entry.zsh",
        "tokens": {},
        "runs": [],
    }
    ctx["root"].mkdir(parents=True)
    put_text(ctx["manifest"], '{"layers":[]}')

    idx = B2_SRC_TEXT.index(MAIN_MARK)
    q = shlex.quote
    real_root = str(ROOT)
    override = f"""
# ===== E2E 離線測試覆寫（僅存在於隔離副本；真實 b2.sh 函式與主流程原樣保留） =====
ROOT={q(str(ctx['root']))}
HERE={q(str(PLAN))}; LIB=$HERE/清理保護最小測試/b2_cleanup_lib.zsh; TOOLS=$HERE/b2_tools.py
TEMPLATE={q(str(ROOT))}/2026-11-19_G3官方doctor候選_程序識別/config-template.json
DOCTOR_BASELINE={q(str(BASELINE))}
UI_DIR=$HERE/ui-driver; UI_DRIVER=$UI_DIR/b2_ui_driver.mjs
F4_CLOSE_DRIVER=$HERE/F階段/b2_f4_close.mjs
BATCHES=$ROOT/.scratch/b2/batches
D={q(str(FAKE_DOCKER))}
OLLAMA={q(str(FAKE_OLLAMA))}
PY={q(sys.executable)}
MODEL_MANIFEST={q(str(ctx['manifest']))}
OLLAMA_PORT={ports[0]}; GW_PORT={ports[1]}
PROC_PATTERN='fake_ollama'
MEM_MIN_PCT=0
T_UI_CONNECT=30; T_UI_SPAWN=30; T_UI_TURN=20; T_UI_SAVE=20; UI_OUTER=200; UI_KILL_GRACE=5; F_CLOSE_RPC_TIMEOUT=15; F_CLOSE_OUTER=60; F_CLOSE_POLL_SECS=2
if [[ $D != */b2離線測試/fake_docker.zsh || $OLLAMA != */b2離線測試/fake_ollama.zsh || $ROOT == {q(real_root)} || $BATCHES == {q(real_root)}/.scratch/b2/batches ]]; then
  print -u2 "E2E: 測試覆寫未完全生效（D=$D OLLAMA=$OLLAMA ROOT=$ROOT），中止執行"; exit 97
fi
"""
    ctx["entry"].write_text(B2_SRC_TEXT[:idx] + override + B2_SRC_TEXT[idx:], encoding="utf-8")
    return ctx


def e2e_auth(ctx: dict, stage: str = "R", batch_id: str | None = None, **over) -> tuple[pathlib.Path, pathlib.Path]:
    extra = ["--stage", "F"] if stage == "F" else []
    rc, env_j, out, err = tool(
        "env-fingerprint",
        PLAN,
        NODE_BIN,
        CHROME_BIN,
        ctx["manifest"],
        b2_const("IMAGE"),
        b2_const("MODEL"),
        b2_const("OLLAMA_VERSION"),
        *extra,
    )
    assert rc == 0 and env_j is not None, f"env-fingerprint({stage}) 失敗: {err}"
    env_file = put_text(ctx["dir"] / ("env_f.json" if stage == "F" else "env_r.json"), out)

    rc, draft, _, derr = tool("auth-draft", env_file, *extra)
    assert rc == 0 and draft is not None, f"auth-draft({stage}) 失敗: {derr}"
    default_bid = batch_id or ("e2e-f-batch" if stage == "F" else "e2e-r-batch")
    draft.update(
        batch_id=default_bid,
        approval_text=f"E2E {stage} 階段離線核准",
        approved_by="e2e-harness",
        approved_at=now_iso(-120),
        valid_from=now_iso(-60),
        valid_until=now_iso(60),
        max_runs=3,
        executor="agent",
        stop_conditions=["清理失敗"],
    )
    auth_name = over.pop("_name", f"auth_{stage.lower()}")
    for k, v in over.items():
        if v is DEL:
            draft.pop(k, None)
        else:
            draft[k] = v
    auth_file = put_text(ctx["dir"] / f"{auth_name}.json", json.dumps(draft, ensure_ascii=False))
    return auth_file, env_file


def e2e_snapshot_leftovers(ctx: dict, pgid: int | None) -> dict:
    """唯讀快照：透過 /bin/ps 查詢同 pgid 與本情境殘留程序及測試埠，絕不送訊號；查詢失敗直接 raise。"""
    own_pid = os.getpid()
    dir_needle = str(ctx["dir"])
    pgid_pids: list[int] = []
    matching_pids: list[int] = []
    pgid_details: list[tuple[int, str, str]] = []
    matching_details: list[tuple[int, str, str]] = []
    for pid, pg, stat, cmd in ps_rows():
        if pid == own_pid:
            continue
        if pgid is not None and pg == pgid:
            pgid_pids.append(pid)
            pgid_details.append((pid, stat, cmd))
        if dir_needle in cmd or "fake_ollama.py serve" in cmd or "fake_ollama.zsh serve" in cmd:
            matching_pids.append(pid)
            matching_details.append((pid, stat, cmd))
    ports = [port for port in ctx["ports"] if port_listening(port)]
    return {
        "pgid_pids": pgid_pids,
        "matching_pids": matching_pids,
        "ports": ports,
        "pgid_details": pgid_details,
        "matching_details": matching_details,
    }


def snap_clean(snap: dict | None) -> bool:
    return (
        isinstance(snap, dict)
        and snap.get("pgid_pids") == []
        and snap.get("matching_pids") == []
        and snap.get("ports") == []
    )


def e2e_hygiene(ctx: dict) -> tuple[list[int], list[int]]:
    left_after = (
        kill_matching(str(ctx["dir"]))
        + kill_matching("fake_ollama.py serve")
        + kill_matching("fake_ollama.zsh serve")
    )
    if left_after:
        time.sleep(0.3)
    ports_after = [p for p in ctx["ports"] if port_listening(p)]
    return left_after, ports_after


def e2e_run(
    ctx: dict,
    label: str,
    args: tuple[str, ...] = ("R",),
    auth: pathlib.Path | None = None,
    executor: str = "agent",
    gw_mode: str = "",
    drop: tuple[str, ...] = (),
    extra_env: dict[str, str] | None = None,
    auth_var: str | None = None,
) -> dict:
    time.sleep(1.1)  # RUN_ID 以秒為單位，確保同 ctx 連續執行不撞目錄名
    runs_dir = ctx["root"] / ".scratch" / "b2" / "runs"
    before = set(os.listdir(runs_dir)) if runs_dir.exists() else set()

    env = {k: v for k, v in ENV.items() if not k.startswith("FAKE_") and k not in ("B2_R_AUTH", "B2_F_AUTH")}
    env.update(
        B2_EXECUTOR=executor,
        FAKE_DOCKER_GW="1",
        FAKE_DOCKER_DIR=str(ctx["docker"]),
        FAKE_NODE=NODE_BIN,
        FAKE_GATEWAY_JS=str(FAKE_GATEWAY),
        FAKE_DOCTOR_JSON=str(BASELINE),
        FAKE_GW_MODE=gw_mode,
        FAKE_OLLAMA_VERSION=b2_const("OLLAMA_VERSION"),
        FAKE_OLLAMA_CLI_FORMAT="",
        FAKE_OLLAMA_MODEL=b2_const("MODEL"),
    )
    avar = auth_var or ("B2_F_AUTH" if args and args[0] == "F" else "B2_R_AUTH")
    if auth is not None:
        env[avar] = str(auth)
    if extra_env:
        env.update(extra_env)
    for k in drop:
        env.pop(k, None)

    pre_cleanup = None
    post_cleanup = None
    pgid = None
    with open(ctx["dir"] / f"{label}.stdout.txt", "w", encoding="utf-8") as fo, open(
        ctx["dir"] / f"{label}.stderr.txt", "w", encoding="utf-8"
    ) as fe:
        p = subprocess.Popen(
            ["/bin/zsh", str(ctx["entry"]), *args],
            env=env,
            cwd=ctx["dir"],
            start_new_session=True,
            stdout=fo,
            stderr=fe,
        )
        pgid = p.pid
        try:
            p.wait(timeout=600)
            # 先於 killpg 之前做唯讀殘留快照（反作弊：不可先殺光再檢查）
            pre_cleanup = e2e_snapshot_leftovers(ctx, pgid)
        finally:
            sent_sig = False
            try:
                os.killpg(pgid, signal.SIGKILL)
                sent_sig = True
            except ProcessLookupError:
                pass
            if p.poll() is None:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
            if pre_cleanup is None or pre_cleanup["pgid_pids"] or pre_cleanup["matching_pids"]:
                extra_pids = set()
                if pre_cleanup is not None:
                    extra_pids.update(pre_cleanup["pgid_pids"])
                    extra_pids.update(pre_cleanup["matching_pids"])
                for pid in extra_pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                        sent_sig = True
                    except ProcessLookupError:
                        pass
                for needle in (str(ctx["dir"]), "fake_ollama.py serve", "fake_ollama.zsh serve"):
                    if kill_matching(needle):
                        sent_sig = True
            if sent_sig:
                time.sleep(0.3)
            post_cleanup = e2e_snapshot_leftovers(ctx, pgid)
            if sent_sig and (post_cleanup["pgid_pids"] or post_cleanup["matching_pids"]):
                deadline = time.time() + 1.5
                while time.time() < deadline and (post_cleanup["pgid_pids"] or post_cleanup["matching_pids"]):
                    time.sleep(0.1)
                    post_cleanup = e2e_snapshot_leftovers(ctx, pgid)

    new = sorted(set(os.listdir(runs_dir)) - before) if runs_dir.exists() else []
    work = runs_dir / new[0] if new else None
    tok_path = ctx["docker"] / "gw" / "token"
    token = tok_path.read_text(encoding="utf-8").strip() if tok_path.exists() else None
    if token:
        ctx["tokens"][label] = token
    summary = read_json(work / "summary.json") if work else {}
    steps, bad_steps = read_jsonl(work / "steps.jsonl") if work else ([], 0)
    report, bad_report = read_jsonl(work / "cleanup-report.jsonl") if work else ([], 0)
    res = {
        "label": label,
        "rc": p.returncode,
        "pgid": pgid,
        "pre_cleanup": pre_cleanup,
        "post_cleanup": post_cleanup,
        "work": work,
        "new": new,
        "summary": summary,
        "steps": steps,
        "report": report,
        "bad_json_lines": bad_steps + bad_report,
        "token": token,
        "stdout": read_text(ctx["dir"] / f"{label}.stdout.txt"),
        "stderr": read_text(ctx["dir"] / f"{label}.stderr.txt"),
        "calls": read_text(ctx["docker"] / "calls.log").splitlines(),
    }
    ctx["runs"].append(res)
    return res


def chk(name: str, ok: bool, detail: str = "") -> dict:
    return {"name": name, "ok": bool(ok), "detail": detail if detail else ("ok" if ok else "failed")}


def e2e_run_checks(ctx: dict, res: dict) -> list[dict]:
    """每次完整執行（成功或失敗）後必須成立的清理與無外洩檢查。"""
    lbl = res["label"]
    work = res["work"]
    pre = res.get("pre_cleanup")
    post = res.get("post_cleanup")
    after_left, after_ports = e2e_hygiene(ctx)

    pre_procs_ok = isinstance(pre, dict) and pre.get("pgid_pids") == [] and pre.get("matching_pids") == []
    pre_ports_ok = isinstance(pre, dict) and pre.get("ports") == []
    post_ok = snap_clean(post) and not after_left and not after_ports
    cleanup_ok = bool(work) and rep_ok(res["report"], "exit", "cleanup_failed=0")
    json_ok = res.get("bad_json_lines", 0) == 0
    profile_gone = bool(work) and not (work / "browser-profile").exists() and not (work / "f4-browser-profile").exists()
    tok = res.get("token")
    token_clean = bool(tok) and bool(work) and not (work / "token").exists() and not tree_has(work, tok.encode())

    return [
        chk(f"[{lbl}] steps/cleanup-report 每行皆為合法 JSON", json_ok, f"bad_lines={res.get('bad_json_lines', 0)}"),
        chk(f"[{lbl}] 清理無失敗（cleanup_failed=0）", cleanup_ok),
        chk(
            f"[{lbl}] killpg 前無殘留程序（pgid_pids 與 matching_pids 皆空）",
            pre_procs_ok,
            "clean" if pre_procs_ok else f"pgid_pids={pre.get('pgid_pids') if pre else None}, matching_pids={pre.get('matching_pids') if pre else None}",
        ),
        chk(
            f"[{lbl}] killpg 前測試連接埠皆已釋放",
            pre_ports_ok,
            "clean" if pre_ports_ok else f"ports={pre.get('ports') if pre else None}",
        ),
        chk(
            f"[{lbl}] 收尾後無殘留程序與連接埠（post_cleanup 歸零）",
            post_ok,
            "clean" if post_ok else f"post={post}, after_left={after_left}, after_ports={after_ports}",
        ),
        chk(f"[{lbl}] 瀏覽器資料目錄已刪除", profile_gone),
        chk(f"[{lbl}] token 檔已刪除且結果目錄掃不到 token", token_clean),
    ]


# ==================== 六個必備端到端情境 ====================

def sc_e2e_r_then_f_chain() -> dict:
    """核心 R→F 完整端到端離線串接（同一隔離工作根目錄）。"""
    sid = "e2e_r_then_f_chain"
    ctx = e2e_ctx(sid)
    r_batch = "e2e-r-batch"
    f_batch = "e2e-f-batch"
    auth_r, env_r = e2e_auth(ctx, stage="R", batch_id=r_batch, max_runs=2)
    auth_f, env_f = e2e_auth(ctx, stage="F", batch_id=f_batch, max_runs=2)

    env_r_j = read_json(env_r)
    env_f_j = read_json(env_f)

    # 1) 執行 R（假 Gateway 開啟 drop-first-user-unless-init 驗證 M3 sessions.create 初始化）
    r_res = e2e_run(ctx, "stage_r", args=("R",), auth=auth_r, gw_mode="drop-first-user-unless-init")
    r_work = r_res["work"]
    r_token = r_res["token"]
    r_gw_state = read_json(ctx["docker"] / "gw" / "state" / "gateway-state.json")
    r_sc = read_json(r_work / "evidence" / "R2-session-create.json") if r_work else {}
    r_sc_chk = read_json(r_work / "evidence" / "R2-session-create-check.json") if r_work else {}
    r_ledger = ledger_path(ctx, r_batch)
    r_ev = ledger_events(ctx, r_batch)
    r_work_digest = tree_digest(r_work) if r_work else {}
    r_ledger_bytes = r_ledger.read_bytes() if r_ledger.exists() else b""

    checks: list[dict] = []
    checks.append(chk(
        "R 授權鎖定 5 檔、F 授權鎖定 8 檔（含 F階段/b2_f4_close.mjs）且 stage=F",
        len(env_r_j.get("files", {})) == 5
        and len(env_f_j.get("files", {})) == 8
        and "F階段/b2_f4_close.mjs" in env_f_j.get("files", {})
        and env_f_j.get("stage") == "F"
        and read_json(auth_f).get("stage") == "F",
    ))
    checks.extend(e2e_run_checks(ctx, r_res))
    checks.extend([
        chk("[R] 以 exit 99 結束且 summary['R 整體'] 通過", r_res["rc"] == 99 and str(r_res["summary"].get("R 整體", "")).startswith("通過"), f"rc={r_res['rc']}"),
        chk(
            "[R] R-auth、R0、R1、R2、R3、R4、R4-reply、R5 全部通過",
            all(step_ok(r_res["steps"], s) is True for s in ("R-auth", "R0", "R1", "R2", "R3", "R4", "R4-reply", "R5")),
        ),
        chk(
            "[R] M3 sessions.create 初始化通過（R2-session-create 與假 Gateway 紀錄 agent:probe:main）",
            r_sc.get("ok") is True
            and r_sc.get("key") == "agent:probe:main"
            and bool(r_sc.get("sessionId"))
            and r_sc_chk.get("ok") is True
            and r_sc_chk.get("valid") is True
            and "agent:probe:main" in r_gw_state.get("initialized_keys", []),
        ),
        chk(
            "[R] R 帳冊記錄 start/end、orig=99、final=99、cleanup_failed=0、stop_batch=null",
            [e.get("event") for e in r_ev] == ["start", "end"]
            and r_ev[1].get("orig") == 99
            and r_ev[1].get("final") == 99
            and r_ev[1].get("cleanup_failed") == 0
            and r_ev[1].get("stop_batch") is None,
        ),
    ])

    # 2) 不重開工作根目錄：驗證 R 授權不可拿來跑 F（必須 exit 64 且不建目錄、不動帳冊）
    calls_before_cross = len(r_res["calls"])
    cross_res = e2e_run(ctx, "cross_r_auth_for_f", args=("F",), auth=auth_r)
    cross_left, cross_ports = e2e_hygiene(ctx)
    f_ledger = ledger_path(ctx, f_batch)
    checks.extend([
        chk(
            "[跨階段防護] R 授權不可跑 F（exit 64、未建結果目錄、未呼叫 docker）",
            cross_res["rc"] == 64 and cross_res["new"] == [] and len(cross_res["calls"]) == calls_before_cross,
            f"rc={cross_res['rc']}",
        ),
        chk(
            "[跨階段防護] 拒絕後無殘留程序與連接埠、未建立 F 帳冊且 R 帳冊不變",
            snap_clean(cross_res["pre_cleanup"])
            and snap_clean(cross_res["post_cleanup"])
            and not cross_left
            and not cross_ports
            and not f_ledger.exists()
            and r_ledger.exists()
            and r_ledger.read_bytes() == r_ledger_bytes,
        ),
    ])

    # 3) 同一環境以獨立 F 授權（stage=F、8 檔）執行 b2.sh F
    f_res = e2e_run(
        ctx,
        "stage_f",
        args=("F",),
        auth=auth_f,
        gw_mode="markdown-user,drop-first-user-unless-init",
    )
    f_work = f_res["work"]
    f_token = f_res["token"]
    f_fmt = read_json(f_work / "evidence" / "F2-format.json") if f_work else {}
    f_rchk = read_json(f_work / "evidence" / "F3" / "reply-check.json") if f_work else {}
    f_close = read_json(f_work / "evidence" / "F4-close-check.json") if f_work else {}
    f_close_res = read_json(f_work / "evidence" / "F4-acp-close.json") if f_work else {}
    f_ev = ledger_events(ctx, f_batch)
    f3_files = (
        "m1-trajectory.result.txt",
        "m3-claude-jsonl.result.txt",
        "process-tree.txt",
        "gateway.log",
        "ollama.log",
    )
    f3_all_present = bool(f_work) and all(
        (f_work / "evidence" / "F3" / fn).is_file() and (f_work / "evidence" / "F3" / fn).stat().st_size > 0
        for fn in f3_files
    )

    checks.extend(e2e_run_checks(ctx, f_res))
    checks.extend([
        chk(
            "[F] 以 exit 0 結束且 summary['階段']=='F（正式任務）'、summary['F 整體']=='通過'",
            f_res["rc"] == 0
            and f_res["summary"].get("階段") == "F（正式任務）"
            and f_res["summary"].get("F 整體") == "通過",
            f"rc={f_res['rc']}",
        ),
        chk(
            "[F] F-auth、F0、F1-ollama、F1-container、F2、F2-format、F3、F3-reply、F4、F5 全部通過",
            all(
                step_ok(f_res["steps"], s) is True
                for s in ("F-auth", "F0", "F1-ollama", "F1-container", "F2", "F2-format", "F3", "F3-reply", "F4", "F5")
            ),
        ),
        chk(
            "[F] F2-format.json C1–C7 全部 pass",
            f_fmt.get("pass") is True
            and all(f_fmt.get("checks", {}).get(k, {}).get("pass") is True for k in ("C1", "C2", "C3", "C4", "C5", "C6", "C7")),
        ),
        chk(
            "[F] F2-ui result.json 記錄正確 Q4 task_sha256 且 nonce 為 null",
            ui_result_get(f_work, "task", "task_sha256", sub="F2-ui") == Q4_SHA256
            and ui_result_get(f_work, "task", "nonce", sub="F2-ui") is None,
        ),
        chk("[F] F3 五項必要證據齊全且非空", f3_all_present),
        chk(
            "[F] F3-reply 回覆一致性檢查通過且正規化相等",
            f_rchk.get("ok") is True and f_rchk.get("normalized_equal") is True,
        ),
        chk(
            "[F] F4 /acp close（Control UI）通過（rpc_ok、closed_confirmed、Closed ACP session、no_claude_procs、no_zombie_procs）",
            f_close.get("ok") is True
            and f_close.get("rpc_ok") is True
            and f_close.get("no_claude_procs") is True
            and f_close.get("no_zombie_procs") is True
            and f_close_res.get("schema") == "b2f-close-v1"
            and f_close_res.get("closed_confirmed") is True
            and "Closed ACP session" in str(f_close_res.get("reply_text") or ""),
        ),
        chk(
            "[F] F 帳冊獨立記錄 start/end（orig=0、final=0、cleanup_failed=0、verdict=通過、stop_batch=null）",
            [e.get("event") for e in f_ev] == ["start", "end"]
            and f_ev[1].get("orig") == 0
            and f_ev[1].get("final") == 0
            and f_ev[1].get("cleanup_failed") == 0
            and f_ev[1].get("verdict") == "通過"
            and f_ev[1].get("stop_batch") is None,
        ),
        chk(
            "[隔離] F 執行未污染 R 帳冊（逐位元組不變）且 R 執行目錄逐檔 SHA-256 完全未變動",
            bool(r_work)
            and bool(r_work_digest)
            and r_ledger.exists()
            and r_ledger.read_bytes() == r_ledger_bytes
            and tree_digest(r_work) == r_work_digest,
        ),
        chk(
            "[安全] R 與 F token 相異且全程在隔離工作根目錄下掃不到任何 token",
            bool(r_token)
            and bool(f_token)
            and r_token != f_token
            and not tree_has(ctx["root"], r_token.encode())
            and not tree_has(ctx["root"], f_token.encode()),
        ),
    ])

    ok = all(c["ok"] for c in checks)
    return {"id": sid, "ok": ok, "rc": f_res["rc"], "checks": checks}


def sc_e2e_f_c7_fail_then_cleanup() -> dict:
    """F 階段回覆含 440 字表簡體字：exit 1、僅 C7 失敗並記錄命中字與字表雜湊、仍跑 F3/F4/F5 完整清理。"""
    sid = "e2e_f_c7_fail_then_cleanup"
    ctx = e2e_ctx(sid)
    batch_id = "e2e-f-c7"
    auth_f, _ = e2e_auth(ctx, stage="F", batch_id=batch_id, max_runs=2)
    res = e2e_run(
        ctx,
        "f_c7_fail",
        args=("F",),
        auth=auth_f,
        gw_mode="markdown-user",
        extra_env={"FAKE_OLLAMA_Q4_MODE": "c7_fail"},
    )
    work = res["work"]
    fmt = read_json(work / "evidence" / "F2-format.json") if work else {}
    c7 = fmt.get("checks", {}).get("C7", {})
    ev = ledger_events(ctx, batch_id)

    checks = e2e_run_checks(ctx, res) + [
        chk("以 exit 1 結束", res["rc"] == 1, f"rc={res['rc']}"),
        chk(
            "F-auth、F0、F1-ollama、F1-container、F2 通過，F2-format 失敗",
            all(step_ok(res["steps"], s) is True for s in ("F-auth", "F0", "F1-ollama", "F1-container", "F2"))
            and step_ok(res["steps"], "F2-format") is False,
        ),
        chk(
            "F2-format 僅 C7 失敗（C1–C6 全 pass）且記錄命中字元與字表雜湊",
            fmt.get("pass") is False
            and all(fmt.get("checks", {}).get(k, {}).get("pass") is True for k in ("C1", "C2", "C3", "C4", "C5", "C6"))
            and c7.get("pass") is False
            and len(c7.get("hits", [])) >= 1
            and bool(c7.get("charset_sha256")),
        ),
        chk(
            "仍繼續完成 F3 證據保存、F3-reply 核對與 F4 /acp close，最後 F5 失敗",
            step_ok(res["steps"], "F3") is True
            and step_ok(res["steps"], "F3-reply") is True
            and step_ok(res["steps"], "F4") is True
            and step_ok(res["steps"], "F5") is False,
        ),
        chk(
            "summary['格式'] 不通過（僅 C7）、清理通過、F 整體不通過",
            res["summary"].get("格式", {}).get("結果") == "不通過"
            and res["summary"].get("格式", {}).get("失敗項目") == ["C7"]
            and res["summary"].get("清理", {}).get("結果") == "通過"
            and res["summary"].get("F 整體") == "不通過",
        ),
        chk(
            "F 帳冊記錄 orig=1、final=1、cleanup_failed=0、stop_batch=null",
            [e.get("event") for e in ev] == ["start", "end"]
            and ev[1].get("orig") == 1
            and ev[1].get("final") == 1
            and ev[1].get("cleanup_failed") == 0
            and ev[1].get("stop_batch") is None,
        ),
    ]
    return {"id": sid, "ok": all(c["ok"] for c in checks), "rc": res["rc"], "checks": checks}


def sc_e2e_f_close_rpc_fail_then_cleanup() -> dict:
    """F 階段 Control UI /acp close 被拒絕（gw_mode=close-deny）：exit 1、F2..F3-reply 全過、F4 失敗（close_rc=43）、F5 仍執行完整清理。"""
    sid = "e2e_f_close_rpc_fail_then_cleanup"
    ctx = e2e_ctx(sid)
    batch_id = "e2e-f-rpc-fail"
    auth_f, _ = e2e_auth(ctx, stage="F", batch_id=batch_id, max_runs=2)
    res = e2e_run(
        ctx,
        "f_close_rpc_fail",
        args=("F",),
        auth=auth_f,
        gw_mode="close-deny",
    )
    work = res["work"]
    fclose = read_json(work / "evidence" / "F4-close-check.json") if work else {}
    f4_res = read_json(work / "evidence" / "F4-acp-close.json") if work else {}
    f4_det = step_detail(res["steps"], "F4")
    ev = ledger_events(ctx, batch_id)

    checks = e2e_run_checks(ctx, res) + [
        chk("以 exit 1 結束", res["rc"] == 1, f"rc={res['rc']}"),
        chk(
            "F2、F2-format、F3、F3-reply 全過；F4 與 F5 失敗",
            all(step_ok(res["steps"], s) is True for s in ("F-auth", "F0", "F1-ollama", "F1-container", "F2", "F2-format", "F3", "F3-reply"))
            and step_ok(res["steps"], "F4") is False
            and step_ok(res["steps"], "F5") is False,
        ),
        chk(
            "F4 記錄 close_rc=43（operator.admin 拒絕）且 F4-close-check 判定 ok=false、rpc_ok=false",
            "close_rc=43" in f4_det
            and f4_res.get("exit_code") == 43
            and f4_res.get("closed_confirmed") is False
            and "operator.admin" in str(f4_res.get("reply_text") or "")
            and fclose.get("ok") is False
            and fclose.get("rpc_ok") is False,
        ),
        chk(
            "summary['清理']['結果']=='不通過' 且 F 整體=='不通過'",
            res["summary"].get("清理", {}).get("結果") == "不通過" and res["summary"].get("F 整體") == "不通過",
        ),
        chk(
            "F 帳冊記錄 orig=1、final=1、cleanup_failed=0、stop_batch=null",
            [e.get("event") for e in ev] == ["start", "end"]
            and ev[1].get("orig") == 1
            and ev[1].get("final") == 1
            and ev[1].get("cleanup_failed") == 0
            and ev[1].get("stop_batch") is None,
        ),
    ]
    return {"id": sid, "ok": all(c["ok"] for c in checks), "rc": res["rc"], "checks": checks}


def sc_e2e_f_close_leaked_claude_then_cleanup() -> dict:
    """F 階段 FAKE_F4_MODE=leaked_claude：exit 1、F4 檢出殘留 claude 失敗、F5 完整清理。"""
    sid = "e2e_f_close_leaked_claude_then_cleanup"
    ctx = e2e_ctx(sid)
    batch_id = "e2e-f-leaked-claude"
    auth_f, _ = e2e_auth(ctx, stage="F", batch_id=batch_id, max_runs=2)
    res = e2e_run(
        ctx,
        "f_close_leaked_claude",
        args=("F",),
        auth=auth_f,
        extra_env={"FAKE_F4_MODE": "leaked_claude"},
    )
    work = res["work"]
    fclose = read_json(work / "evidence" / "F4-close-check.json") if work else {}
    ev = ledger_events(ctx, batch_id)

    checks = e2e_run_checks(ctx, res) + [
        chk("以 exit 1 結束", res["rc"] == 1, f"rc={res['rc']}"),
        chk(
            "F2、F2-format、F3、F3-reply 全過；F4 與 F5 失敗",
            all(step_ok(res["steps"], s) is True for s in ("F-auth", "F0", "F1-ollama", "F1-container", "F2", "F2-format", "F3", "F3-reply"))
            and step_ok(res["steps"], "F4") is False
            and step_ok(res["steps"], "F5") is False,
        ),
        chk(
            "F4-close-check 檢出殘留 claude 程序（ok=false、no_claude_procs=false）",
            fclose.get("ok") is False and fclose.get("no_claude_procs") is False,
        ),
        chk(
            "summary['清理']['結果']=='不通過' 且 F 整體=='不通過'",
            res["summary"].get("清理", {}).get("結果") == "不通過" and res["summary"].get("F 整體") == "不通過",
        ),
        chk(
            "F 帳冊記錄 orig=1、final=1、cleanup_failed=0、stop_batch=null",
            [e.get("event") for e in ev] == ["start", "end"]
            and ev[1].get("orig") == 1
            and ev[1].get("final") == 1
            and ev[1].get("cleanup_failed") == 0
            and ev[1].get("stop_batch") is None,
        ),
    ]
    return {"id": sid, "ok": all(c["ok"] for c in checks), "rc": res["rc"], "checks": checks}


def sc_e2e_f_reply_mismatch_then_cleanup() -> dict:
    """F 階段 trajectory 回覆竄改（FAKE_F3_TAMPER_TRAJECTORY=1 + FAKE_F3_MODE=reply_mismatch）：exit 1、F3-reply 失敗、仍執行 F4 與 F5 清理。"""
    sid = "e2e_f_reply_mismatch_then_cleanup"
    ctx = e2e_ctx(sid)
    batch_id = "e2e-f-reply-mm"
    auth_f, _ = e2e_auth(ctx, stage="F", batch_id=batch_id, max_runs=2)
    res = e2e_run(
        ctx,
        "f_reply_mismatch",
        args=("F",),
        auth=auth_f,
        extra_env={"FAKE_F3_TAMPER_TRAJECTORY": "1", "FAKE_F3_MODE": "reply_mismatch"},
    )
    work = res["work"]
    rchk = read_json(work / "evidence" / "F3" / "reply-check.json") if work else {}
    ev = ledger_events(ctx, batch_id)

    checks = e2e_run_checks(ctx, res) + [
        chk("以 exit 1 結束", res["rc"] == 1, f"rc={res['rc']}"),
        chk(
            "F2、F2-format、F3、F4 全過；F3-reply 與 F5 失敗",
            all(step_ok(res["steps"], s) is True for s in ("F-auth", "F0", "F1-ollama", "F1-container", "F2", "F2-format", "F3", "F4"))
            and step_ok(res["steps"], "F3-reply") is False
            and step_ok(res["steps"], "F5") is False,
        ),
        chk(
            "F3/reply-check.json 判定回覆不一致（ok=false、normalized_equal=false）",
            rchk.get("ok") is False and rchk.get("normalized_equal") is False,
        ),
        chk(
            "summary['串接'] 不通過並列出 F3-reply，清理通過，F 整體不通過",
            res["summary"].get("串接", {}).get("結果") == "不通過"
            and "F3-reply" in res["summary"].get("串接", {}).get("失敗步驟", [])
            and res["summary"].get("清理", {}).get("結果") == "通過"
            and res["summary"].get("F 整體") == "不通過",
        ),
        chk(
            "F 帳冊記錄 orig=1、final=1、cleanup_failed=0、stop_batch=null",
            [e.get("event") for e in ev] == ["start", "end"]
            and ev[1].get("orig") == 1
            and ev[1].get("final") == 1
            and ev[1].get("cleanup_failed") == 0
            and ev[1].get("stop_batch") is None,
        ),
    ]
    return {"id": sid, "ok": all(c["ok"] for c in checks), "rc": res["rc"], "checks": checks}


def sc_e2e_leftover_detector_negative_control() -> dict:
    """反作弊反例：刻意遺留同群組 /bin/sleep 120 子程序，驗證 killpg 前快照抓到 PID、殘留斷言轉紅、finally 安全網清零。"""
    sid = "e2e_leftover_detector_negative_control"
    ctx = e2e_ctx(sid)
    leak_entry = ctx["dir"] / "leak_child.zsh"
    leak_entry.write_text(
        "#!/bin/zsh\n"
        "/bin/sleep 120 </dev/null >/dev/null 2>&1 &\n"
        "print -r -- $!\n"
        "exit 0\n",
        encoding="utf-8",
    )
    ctx["entry"] = leak_entry

    res = e2e_run(ctx, "leak_child", args=(), auth=None)
    m_pid = re.search(r"(\d+)", res["stdout"])
    leaked_pid = int(m_pid.group(1)) if m_pid else None
    try:
        run_checks = e2e_run_checks(ctx, res)
        leak_hits = [c["ok"] for c in run_checks if "killpg 前無殘留程序" in c["name"]]
        pre = res.get("pre_cleanup") or {}
        post = res.get("post_cleanup") or {}
        checks = [
            chk("反例腳本以 exit 0 結束並印出遺留子程序 PID", res["rc"] == 0 and isinstance(leaked_pid, int) and leaked_pid > 0),
            chk(
                "killpg 前唯讀快照 pre_cleanup['pgid_pids'] 抓到刻意遺留的 sleep PID",
                bool(pre.get("pgid_pids")) and leaked_pid in pre.get("pgid_pids", []),
            ),
            chk(
                "e2e_run_checks() 的 killpg 前殘留斷言確實轉紅（ok=false）",
                len(leak_hits) == 1 and leak_hits[0] is False,
            ),
            chk(
                "finally 安全網收尾後 post_cleanup 的 pgid_pids、matching_pids、ports 皆歸零",
                post.get("pgid_pids") == [] and post.get("matching_pids") == [] and post.get("ports") == [],
            ),
            chk(
                "刻意遺留的 sleep 子程序已不再存活（無宿主機污染）",
                leaked_pid is not None and not pid_alive(leaked_pid),
            ),
        ]
    finally:
        if leaked_pid is not None:
            try:
                os.kill(leaked_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    return {"id": sid, "ok": all(c["ok"] for c in checks), "rc": res["rc"], "checks": checks}


ALL_SCENARIOS = [
    ("e2e_r_then_f_chain", sc_e2e_r_then_f_chain),
    ("e2e_f_c7_fail_then_cleanup", sc_e2e_f_c7_fail_then_cleanup),
    ("e2e_f_close_rpc_fail_then_cleanup", sc_e2e_f_close_rpc_fail_then_cleanup),
    ("e2e_f_close_leaked_claude_then_cleanup", sc_e2e_f_close_leaked_claude_then_cleanup),
    ("e2e_f_reply_mismatch_then_cleanup", sc_e2e_f_reply_mismatch_then_cleanup),
    ("e2e_leftover_detector_negative_control", sc_e2e_leftover_detector_negative_control),
]


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="B2 端到端 R→F 離線串接測試")
    p.add_argument("--results", default=None, help=f"結果 JSON 輸出路徑（預設 {DEFAULT_RESULTS}）")
    p.add_argument("--only", action="append", default=[], help="只執行指定情境 ID（逗號分隔，可重複指定）")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    selected: list[str] = []
    for item in args.only:
        for tok in item.split(","):
            tok = tok.strip()
            if tok and tok not in selected:
                selected.append(tok)

    known_ids = {sid for sid, _ in ALL_SCENARIOS}
    unknown = [sid for sid in selected if sid not in known_ids]
    if unknown:
        print(f"參數錯誤：未知情境 ID：{', '.join(unknown)}（可用：{', '.join(sid for sid, _ in ALL_SCENARIOS)}）", file=sys.stderr)
        return 2

    to_run = [(sid, fn) for sid, fn in ALL_SCENARIOS if not selected or sid in selected]
    scenarios: list[dict] = []
    for sid, fn in to_run:
        result = fn()
        scenarios.append(result)
        status = "OK  " if result["ok"] else "FAIL"
        print(f"{status} {result['id']} rc={result['rc']} ({sum(1 for c in result['checks'] if c['ok'])}/{len(result['checks'])})", flush=True)
        for c in result["checks"]:
            if not c["ok"]:
                print(f"       不符：{c['name']} ({c['detail']})", flush=True)

    passed_cnt = sum(1 for s in scenarios if s["ok"])
    failed_cnt = len(scenarios) - passed_cnt
    payload = {
        "passed": failed_cnt == 0 and len(scenarios) > 0,
        "summary": {
            "total": len(scenarios),
            "passed": passed_cnt,
            "failed": failed_cnt,
        },
        "scenarios": scenarios,
    }

    out_path = pathlib.Path(args.results) if args.results else (DEFAULT_RESULTS if not selected else None)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"E2E 總計：{len(scenarios)} 個情境，通過 {passed_cnt}，失敗 {failed_cnt}", flush=True)
    return 0 if payload["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
