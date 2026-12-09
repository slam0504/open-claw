#!/usr/bin/env python3
"""b2_diag.sh 的離線測試（重點：清理路徑）。

不啟動真的 Docker、Ollama、Chrome，也不執行 b2.sh：每個案例把 b2_diag.sh 複製成暫時腳本，在「主流程」標記之前插入覆寫
（D＝fakes/fake_docker_diag.zsh、OLLAMA＝b2離線測試/fake_ollama.zsh、NODE＝本程式的 Python、PROBE＝fakes/fake_probe.py、DIAG_JUDGE＝fakes/fake_diag_judge.py、
專案根目錄與連接埠指到測試目錄），覆寫後若 D／OLLAMA／PROBE／DIAG_JUDGE 不是替身就以 97 結束。PATH 最前面放 fakes/shim-bin（docker、ollama 一律記錄並失敗）。
暫存與輸出都在 <專案>/.scratch/b2-diag-dev/diag-sh/tests/<案例>/。
用法：python3 run_diag_offline_tests.py [案例名稱...]    結束碼 0＝全部符合預期。
"""
import datetime, hashlib, json, os, pathlib, re, shlex, shutil, signal, socket, subprocess, sys, time

HERE = pathlib.Path(__file__).resolve().parent
DIAG = HERE.parent
PLAN = DIAG.parent
ROOT = PLAN.parent
FAKES = HERE / "fakes"
ORIG = PLAN / "b2離線測試"
RUNS = ROOT / ".scratch" / "b2-diag-dev" / "diag-sh" / "tests"
ENTRY_SRC = DIAG / "b2_diag.sh"
TOOLS = PLAN / "b2_tools.py"
LIBF = PLAN / "清理保護最小測試" / "b2_cleanup_lib.zsh"
BASELINE = ROOT / "2026-12-04_ACPX小實驗" / "證據" / "官方doctor.json"
MAIN_MARK = "# ================= 主流程 ================="
SELECT = set(sys.argv[1:])

HOOK_S1 = ["container-ready", "before-m1", "done-m1", "before-m2", "done-m2", "before-m3", "done-m3", "end", "after-r4"]
HOOK_S2 = ["container-ready", "s2-q0", "s2-q1", "before-m1", "done-m1", "before-m2", "done-m2", "end", "after-r4"]
HOOKS = {"S1": HOOK_S1, "S2": HOOK_S2, "S3": HOOK_S1}
TASK_TEXT = "請把下面三句話整理成三點條列，並在最後一行原樣寫出代碼 {n}：\n今天下午三點開會。\n會議地點在二樓會議室。\n請每個人帶筆電。"


def read(p):
    try:
        return pathlib.Path(p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def jsonl(p):
    rows = []
    for ln in read(p).splitlines():
        if ln.strip():
            try:
                rows.append(json.loads(ln))
            except ValueError:
                rows.append({"_bad": ln})
    return rows


def jload(p):
    try:
        return json.loads(read(p))
    except ValueError:
        return None


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def listening(port):
    s = socket.socket(); s.settimeout(1)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def ps_rows():
    out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,pgid=,command="], capture_output=True, text=True).stdout
    rows = []
    for ln in out.splitlines():
        w = ln.split(None, 2)
        if len(w) == 3 and w[0].isdigit():
            rows.append((int(w[0]), int(w[1]), w[2]))
    return rows


def kill_matching(needles):
    left = []
    for pid, _g, cmd in ps_rows():
        if pid != os.getpid() and any(n in cmd for n in needles):
            left.append(cmd)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    return left


def relname(p):
    p = str(p)
    return p[len(str(PLAN)) + 1:] if p.startswith(str(PLAN) + "/") else p


def sha(p):
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


class Ctx:
    def __init__(self, name):
        self.name = name
        self.dir = RUNS / name
        if self.dir.exists():
            subprocess.run(["chmod", "-R", "u+rwx", str(self.dir)], capture_output=True)
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True)
        self.root = self.dir / "root"; self.root.mkdir()
        self.ports = (free_port(), free_port())
        self.docker = self.dir / "docker"
        self.entry = self.dir / "b2_diag.entry.zsh"
        self.approval = self.dir / "approval.json"
        self.manifest = self.dir / "model.manifest"; self.manifest.write_text('{"layers":[]}')
        self.pw = self.dir / "pw-core"; self.pw.mkdir()
        self.chrome = FAKES / "fake_chrome.zsh"   # 只回答 --version（env-fingerprint 會呼叫）；probe 是替身，不會開瀏覽器
        self.probe = FAKES / "fake_probe.py"
        self.query = DIAG / "sqlite_query.mjs"
        self.judge = FAKES / "fake_diag_judge.py"
        self.ollama = ORIG / "fake_ollama.zsh"
        self.shim_log = self.dir / "shim.log"
        self.shim_log.write_text("")

    def build(self, extra=""):
        src = ENTRY_SRC.read_text(encoding="utf-8")
        i = src.index(MAIN_MARK)
        q = shlex.quote
        ov = f"""
# ===== 測試覆寫（只存在於這支暫時腳本；b2_diag.sh 本身沒有測試用開關） =====
HERE={q(str(DIAG))}; PLAN={q(str(PLAN))}
LIB=$PLAN/清理保護最小測試/b2_cleanup_lib.zsh; TOOLS=$PLAN/b2_tools.py
ROOT={q(str(self.root))}
D={q(str(FAKES / 'fake_docker_diag.zsh'))}
OLLAMA={q(str(self.ollama))}
NODE={q(sys.executable)}
CHROME={q(str(self.chrome))}
PROBE={q(str(self.probe))}
SQLITE_QUERY={q(str(self.query))}
DIAG_JUDGE={q(str(self.judge))}
PW_CORE={q(str(self.pw))}
APPROVAL={q(str(self.approval))}
TEMPLATE={q(str(ROOT))}/2026-11-19_G3官方doctor候選_程序識別/config-template.json
DOCTOR_BASELINE={q(str(BASELINE))}
MODEL_MANIFEST={q(str(self.manifest))}
OLLAMA_PORT={self.ports[0]}; GW_PORT={self.ports[1]}
PROC_PATTERN='fake_ollama'
MEM_MIN_PCT=0; GW_WAIT=20; CREATE_SETTLE=2; T_S2=3; BROWSER_TERM_WAIT=3
PROBE_OUTER=60; PROBE_KILL_GRACE=3; R4_BUDGET=60
{extra}
# 保險：不是替身就立刻結束，不進入主流程
if [[ $D != */tests/fakes/fake_docker_diag.zsh || $OLLAMA != (*/b2離線測試/fake_ollama.zsh|*/tests/fakes/fake_ollama_crash.zsh) || $PROBE != */tests/fakes/fake_probe.py || $DIAG_JUDGE != */tests/fakes/fake_diag_judge.py || $ROOT == {q(str(ROOT))} ]]; then
  print -u2 "E: 測試覆寫沒有完全生效（D=$D OLLAMA=$OLLAMA PROBE=$PROBE），不進入主流程"; exit 97
fi
"""
        self.entry.write_text(src[:i] + ov + src[i:], encoding="utf-8")

    def write_approval(self, mutate=None):
        files = [self.entry, self.probe, self.query, self.judge, TOOLS, LIBF]
        now = datetime.datetime.now().astimezone()
        a = {"schema": "b2diag-approval-v1", "valid_from": (now - datetime.timedelta(days=1)).isoformat(),
             "valid_until": (now + datetime.timedelta(days=1)).isoformat(),
             "files": [{"path": relname(f), "sha256": sha(f)} for f in files]}
        # environment：用真的 b2_tools.py env-fingerprint，參數與測試覆寫後的 NODE／CHROME／MODEL_MANIFEST 相同（IMAGE／MODEL／ollama 版本取自 b2_diag.sh）
        const = {k: re.search(rf"^typeset -g {k}=(\S+)", ENTRY_SRC.read_text(encoding="utf-8"), re.M).group(1) for k in ("IMAGE", "MODEL", "OLLAMA_VERSION")}
        fp = subprocess.run(["python3", "-I", str(TOOLS), "env-fingerprint", str(PLAN), sys.executable, str(self.chrome), str(self.manifest),
                             const["IMAGE"], const["MODEL"], const["OLLAMA_VERSION"]], capture_output=True, text=True)
        assert fp.returncode == 0, f"測試用 env-fingerprint 失敗：{fp.stderr}"
        a["environment"] = json.loads(fp.stdout)["environment"]
        if mutate:
            a = mutate(a) or a
        self.approval.write_text(a if isinstance(a, str) else json.dumps(a, ensure_ascii=False, indent=1), encoding="utf-8")


def run(ctx, scen="S1", post=None, env=None, extra="", approval="ok", sig=None, sig_after_browser=True, no_build=False, timeout=240, args=None):
    """執行一次；approval：'ok'（正確）｜'none'（不建立核准檔）｜函式（修改核准內容）｜字串（原樣寫入）"""
    if not no_build:
        ctx.build(extra)
    if approval == "ok":
        ctx.write_approval()
    elif callable(approval):
        ctx.write_approval(approval)
    elif isinstance(approval, str) and approval != "none":
        ctx.approval.write_text(approval)
    e = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", B2_EXECUTOR="agent", FAKE_DOCKER_DIR=str(ctx.docker), FAKE_DOCTOR_JSON=str(BASELINE),
             SHIM_LOG=str(ctx.shim_log), PATH=f"{FAKES / 'shim-bin'}:{os.environ['PATH']}")
    e.update(env or {})
    runs_dir = ctx.root / ".scratch" / "b2-diag" / "runs"
    with open(ctx.dir / "stdout.txt", "w") as fo, open(ctx.dir / "stderr.txt", "w") as fe:
        p = subprocess.Popen(["/bin/zsh", str(ctx.entry)] + (args if args is not None else [scen]), env=e, cwd=ctx.dir, start_new_session=True, stdout=fo, stderr=fe)
        if sig:
            def ready():
                return any((w / "evidence" / "probe" / "browser.json").exists() for w in runs_dir.glob("*")) if runs_dir.exists() else False
            t0 = time.time()
            while time.time() - t0 < 120 and not ready() and p.poll() is None:
                time.sleep(0.3)
            time.sleep(1.5)
            os.kill(p.pid, sig)
        try:
            p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL); p.wait()
            print(f"  [{ctx.name}] 逾時，已強制結束")
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    if post:
        post()   # 測試自己放的東西（占用連接埠的 socket、殘留的假瀏覽器）在殘留檢查之前先收掉
    works = sorted(runs_dir.glob("*")) if runs_dir.exists() else []
    work = works[0] if works else None
    ev = work / "evidence" if work else None
    tok = ctx.docker / "token"
    r = dict(ctx=ctx, rc=p.returncode, work=work, ev=ev, scen=scen,
             steps=jsonl(work / "steps.jsonl") if work else [], report=jsonl(work / "cleanup-report.jsonl") if work else [],
             summary=jload(work / "run-summary.json") if work else None, token=tok.read_text().strip() if tok.exists() else None,
             calls=read(ctx.docker / "calls.log").splitlines(), stdout=read(ctx.dir / "stdout.txt"), stderr=read(ctx.dir / "stderr.txt"),
             shim=read(ctx.shim_log).strip())
    r["hooks"] = [ln.split()[1] for ln in read(ev / "sqlite" / "hook-calls.log").splitlines()] if ev else []
    # 殘留檢查：先查再收尾
    r["left"] = kill_matching([str(ctx.dir), "fake_ollama", "fake_gw_http.py", "fake_browser"]) if True else []
    r["ports"] = [pt for pt in ctx.ports if listening(pt)]
    cdir = ctx.docker / "containers"
    r["containers"] = sorted(f.name[:12] for f in cdir.iterdir()) if cdir.exists() else []
    subprocess.run(["chmod", "-R", "u+rwx", str(ctx.dir)], capture_output=True)
    return r


def step(r, name):
    for s in r["steps"]:
        if s["step"] == name:
            return s
    return None


def step_ok(r, name):
    s = step(r, name)
    return None if s is None else s["ok"]


def rep(r, step_name, ok=None, contains=""):
    for x in r["report"]:
        if x["step"] == step_name and (ok is None or x["ok"] == ok) and contains in x["detail"]:
            return True
    return False


def exit_report(r):
    for x in r["report"]:
        if x["step"] == "exit":
            return x["detail"]
    return ""


def common(r, cleanup_fail=False, allow=()):
    """每次執行結束後都要成立：清理報告、殘留程序／連接埠／容器、替身防線、token、摘要"""
    name = r["ctx"].name
    c = [(f"[{name}] 有結果目錄與清理報告 exit 紀錄", bool(r["work"]) and bool(exit_report(r))),
         (f"[{name}] 沒有任何一行清理報告或步驟不是合法 JSON", not any("_bad" in x for x in r["report"] + r["steps"])),
         (f"[{name}] shim（裸名稱 docker／ollama）沒有被呼叫", r["shim"] == ""),
         (f"[{name}] 沒有殘留的假 Ollama、假 UI、瀏覽器程序{[c[:100] for c in r['left']] if r['left'] else ''}", not [c for c in r["left"] if not any(a in c for a in allow)]),
         (f"[{name}] 兩個測試連接埠都沒有監聽", not [pt for pt in r["ports"] if not (allow and pt == r["ctx"].ports[1])]),
         (f"[{name}] run-summary.json 的退出碼與實際相同", bool(r["summary"]) and r["summary"]["final"] == r["rc"])]
    if cleanup_fail:
        c.append((f"[{name}] 清理報告 cleanup_failed=1，退出碼表示失敗（非 0）", "cleanup_failed=1" in exit_report(r) and r["rc"] != 0))
    else:
        c += [(f"[{name}] 清理報告 cleanup_failed=0", "cleanup_failed=0" in exit_report(r)),
              (f"[{name}] 沒有殘留容器", not r["containers"]),
              (f"[{name}] 沒有任何一項清理報告失敗（non-blocking 的除外）", not [x for x in r["report"] if not x["ok"] and not x["detail"].startswith("non-blocking")])]
    if r["work"] and r["token"]:
        rc = subprocess.run([sys.executable, str(TOOLS), "scan-token", str(r["ctx"].dir / "token.txt")], capture_output=True)  # 先放 token 檔
    if r["work"] and r["token"]:
        tf = r["ctx"].dir / "token.txt"; tf.write_text(r["token"])
        sc = subprocess.run([sys.executable, str(TOOLS), "scan-token", str(tf), str(r["work"]), str(r["ctx"].dir / "stdout.txt"), str(r["ctx"].dir / "stderr.txt")], capture_output=True, text=True)
        c.append((f"[{name}] 結果目錄、標準輸出與錯誤輸出搜不到 token（b2_tools.py scan-token 退出碼 0：{sc.stdout.strip()[:120]}）", sc.returncode == 0))
    return c


def not_started(r):
    """R0 之前就結束：沒有啟動任何東西"""
    name = r["ctx"].name
    return [(f"[{name}] 沒有啟動 Ollama（沒有 model-server.log）", not (r["work"] / "model-server.log").exists()),
            (f"[{name}] 沒有 docker create／start／exec／run 呼叫", not any(c.split()[0] in ("create", "start", "exec", "run") for c in r["calls"])),
            (f"[{name}] 沒有 probe 輸出與瀏覽器登記", not (r["ev"] / "probe" / "browser.json").exists() and not (r["work"] / "browser.planned").exists()),
            (f"[{name}] 沒有 token 檔與容器名稱紀錄", not (r["work"] / "token").exists() and not (r["work"] / "container.name").exists())]


def no_probe(r):
    name = r["ctx"].name
    return [(f"[{name}] 沒有啟動 probe（沒有 browser.planned、沒有 probe/browser.json）", not (r["work"] / "browser.planned").exists() and not (r["ev"] / "probe" / "browser.json").exists())]


def run_names(r):
    return [s["step"] for s in r["steps"]]


CASES = []
def case(fn):
    CASES.append(fn); return fn


# ---------------------------------------------------------------- 正常完成
def normal_checks(r, scen):
    ev = r["ev"]; n = r["ctx"].name
    msgs = jload(ev / "messages.json") or []
    code = re.search(r"B2D-\d{8}-\d{6}", r["work"].name and read(ev / "task.txt"))
    nonce = code.group(0) if code else "?"
    want = {"S1": [("text", 300), ("spawn", 120), ("task", 600)], "S2": [("spawn", 120), ("task", 600)], "S3": [("doctor", 120), ("spawn", 120), ("task", 600)]}[scen]
    kinds = [(m["kind"], m["timeout_s"]) for m in msgs]
    qs = [i for i, c in enumerate(r["calls"]) if "node --input-type=module - query" in c]
    cr = [i for i, c in enumerate(r["calls"]) if "gateway call sessions.create" in c]
    s2 = jload(ev / "s2-create.json")
    c = common(r) + [
        (f"[{n}] 退出碼 0", r["rc"] == 0),
        (f"[{n}] 訊息序列依計畫 4.1（種類與逾時）{kinds}", kinds == want),
        (f"[{n}] 訊息 id 為 m1…，短任務帶本次代碼，任務文字與 b2.sh R3 相同（代碼換成本次）", [m["id"] for m in msgs] == [f"m{i + 1}" for i in range(len(msgs))]
         and msgs[-1].get("nonce") == nonce and msgs[-1]["text"] == TASK_TEXT.format(n=nonce) and all("nonce" not in m for m in msgs[:-1])),
        (f"[{n}] 代碼格式 B2D-<時間戳>，結果目錄名稱 D-{scen}-…", nonce.startswith("B2D-") and r["work"].name.startswith(f"D-{scen}-")),
        (f"[{n}] 一般文字訊息為「診斷訊息：請只回覆「收到」。代碼 <N>-a」", scen != "S1" or msgs[0]["text"] == f"診斷訊息：請只回覆「收到」。代碼 {nonce}-a"),
        (f"[{n}] 掛勾 label 順序 {HOOKS[scen]}", r["hooks"] == HOOKS[scen]),
        (f"[{n}] 每個 label 都有 sqlite/<label>.json，內容是成功格式", all((jload(ev / "sqlite" / f"{l}.json") or {}).get("status") == "ok" for l in HOOKS[scen])),
        (f"[{n}] 能力檢查在第一個 query 前：check、一次 query 成功，node 版本已記錄", read(ev / "capability" / "node-version.txt").startswith("v") and (jload(ev / "capability" / "check.json") or {}).get("status") == "ok"
         and (jload(ev / "capability" / "query.json") or {}).get("status") == "ok"),
        (f"[{n}] probe 輸出目錄 evidence/probe/ 有 timeline、result、reply、browser 且不含 messages.json；evidence/messages.json 存在", all((ev / "probe" / f).exists() for f in ("timeline.json", "result.json", "reply.txt", "browser.json")) and (ev / "messages.json").exists() and not (ev / "probe" / "messages.json").exists()),
        (f"[{n}] probe 參數含 --snapshot-cmd 與 token 檔路徑，不含 token 本身", "--snapshot-cmd" in read(ev / "probe" / "args.txt") and r["token"] not in read(ev / "probe" / "args.txt")),
        (f"[{n}] R4：m1-export.ok、reply-check.json（ok=true）、main-export.json 都有", (ev / "R4" / "m1-export.ok").exists() and (jload(ev / "R4" / "reply-check.json") or {}).get("ok") is True and (ev / "R4" / "main-export.json").exists()),
        (f"[{n}] gateway.log 與 judge.json 有產生，judge 以 EV 目錄呼叫", (ev / "gateway.log").exists() and (jload(ev / "judge.json") or {}).get("scenario") == scen),
        (f"[{n}] 沒有 R3／R5 之類 b2.sh 專有步驟，沒有帳冊目錄", not any(s in run_names(r) for s in ("R3", "R5", "R-auth")) and not (r["ctx"].root / ".scratch" / "b2").exists()),
        (f"[{n}] 容器名稱 dot-b2diag-<RUN>、標籤 dot.b2diag=<RUN>，create 呼叫不含 dot.b2=", any(f"--name dot-b2diag-{r['work'].name}" in x and f"--label dot.b2diag={r['work'].name}" in x for x in r["calls"]) and not any("dot.b2=" in x for x in r["calls"])),
        (f"[{n}] 結果目錄在 .scratch/b2-diag/runs/ 底下", r["work"].parent.name == "runs" and r["work"].parent.parent.name == "b2-diag"),
        (f"[{n}] 前置步驟 approval、messages、R0、R1、R2、capability、probe 都記錄為成功", all(step_ok(r, s) is True for s in ("approval", "messages", "R0", "R1", "R2", "capability", "probe"))),
        (f"[{n}] 容器內掛勾用 docker exec -i … node --input-type=module - query，標準輸入是 sqlite_query.mjs", all(r["calls"][i].startswith("exec -i ") and "agent:probe:main agent:probe:acp:" in r["calls"][i] for i in qs) and len(qs) == 1 + len(HOOKS[scen])),
    ]
    if scen == "S2":
        order = ["q" if "node --input-type=module - query" in x else "c" if "gateway call sessions.create" in x else "" for x in r["calls"]]
        order = "".join(o for o in order if o)
        c += [(f"[{n}] S2 呼叫次序：能力 query → container-ready → s2-q0 → create → s2-q1 → 後續 query（{order}）", order.startswith("qqqcq") and order.count("c") == 1),
              (f"[{n}] s2-create.json 格式：classification=accepted、exit_code=0、timed_out=false、stdout／stderr／reason 欄位", s2 and s2["classification"] == "accepted" and s2["exit_code"] == 0 and s2["timed_out"] is False and all(k in s2 for k in ("stdout", "stderr", "reason"))),
              (f"[{n}] create 呼叫帶 --params '{{\"key\":\"agent:probe:main\"}}' --json", any('sessions.create --params {"key":"agent:probe:main"} --json' in x for x in r["calls"]))]
    else:
        c.append((f"[{n}] 沒有呼叫 sessions.create，也沒有 s2-create.json", not cr and not (ev / "s2-create.json").exists()))
    return c


for _scen in ("S1", "S2", "S3"):
    def mk(scen):
        def f():
            r = run(Ctx(f"normal_{scen}"), scen)
            return r, normal_checks(r, scen)
        f.__name__ = f"normal_{scen}"
        return f
    case(mk(_scen))


# ---------------------------------------------------------------- 核准檔
def approval_case(name, approval, rc=65, contains="", env=None):
    def f():
        r = run(Ctx(name), "S1", approval=approval, env=env)
        det = (jload(r["work"] / "approval-check.json") or {}) if r["work"] else {}
        c = common(r) + not_started(r) + [(f"[{name}] 退出碼 {rc}", r["rc"] == rc), (f"[{name}] approval 步驟記錄為失敗", step_ok(r, "approval") is False),
             (f"[{name}] 失敗原因含「{contains}」", contains in json.dumps(det, ensure_ascii=False) + read(r["work"] / "steps.jsonl") if contains else True),
             (f"[{name}] 沒有 R0 以後的步驟", "R0" not in run_names(r))]
        return r, c
    f.__name__ = name
    case(f)

def mut_hash(a):
    a["files"][1]["sha256"] = "0" * 64
def mut_missing(a):
    a["files"] = [x for x in a["files"] if "sqlite_query" not in x["path"]]
def mut_expired(a):
    a["valid_until"] = (datetime.datetime.now().astimezone() - datetime.timedelta(hours=1)).isoformat()
def mut_future(a):
    a["valid_from"] = (datetime.datetime.now().astimezone() + datetime.timedelta(hours=1)).isoformat()
def mut_schema(a):
    a["schema"] = "x"
def mut_self(a):
    a["files"][0]["sha256"] = "f" * 64
def mut_env_missing(a):
    del a["environment"]
def mut_env(key):
    def f(a):
        a["environment"][key] = "x-" + str(a["environment"][key])
    return f
approval_case("approval_env_missing", mut_env_missing, contains="缺少 environment")
approval_case("approval_env_node_mismatch", mut_env("node"), contains="environment.node 不符")
approval_case("approval_env_chrome_mismatch", mut_env("chrome"), contains="environment.chrome 不符")
approval_case("approval_env_pwtree_mismatch", mut_env("playwright_core_tree_sha256"), contains="environment.playwright_core_tree_sha256 不符")
approval_case("approval_env_fingerprint_fails", "ok", contains="env-fingerprint 失敗", env={"FAKE_CHROME_FAIL": "1"})
approval_case("approval_missing", "none", contains="不存在")
approval_case("approval_not_json", "{not json", contains="合法 JSON")
approval_case("approval_hash_mismatch", mut_hash, contains="雜湊不符")
approval_case("approval_self_hash_mismatch", mut_self, contains="雜湊不符")
approval_case("approval_file_not_listed", mut_missing, contains="沒有列出")
approval_case("approval_expired", mut_expired, contains="過期")
approval_case("approval_not_yet_valid", mut_future, contains="尚未生效")
approval_case("approval_bad_schema", mut_schema, contains="schema")


# ---------------------------------------------------------------- 用法錯誤
@case
def usage_errors():
    out = []
    for nm, kw in (("usage_bad_scenario", dict(args=["S9"])), ("usage_no_args", dict(args=[])), ("usage_no_executor", dict(env={"B2_EXECUTOR": ""}))):
        ctx = Ctx(nm)
        r = run(ctx, "S1", **kw)
        out.append((nm, r["rc"] == 64 and not (ctx.root / ".scratch" / "b2-diag" / "runs").exists() and not r["calls"] and r["shim"] == ""))
    r = {"ctx": Ctx("usage_summary"), "rc": 64, "work": None, "report": [], "steps": [], "calls": []}
    return r, [(f"[usage] {nm}：退出碼 64、不建立結果目錄、沒有 docker 呼叫", ok) for nm, ok in out]


# ---------------------------------------------------------------- R0
def r0_case(name, env=None, extra="", pre=None, post=None, contains="", step_name="R0"):
    def f():
        ctx = Ctx(name)
        state = pre(ctx) if pre else None
        r = run(ctx, "S1", env=env, extra=extra, post=(lambda: post(state)) if post else None)
        c = common(r) + not_started(r) + [(f"[{name}] 退出碼 1", r["rc"] == 1), (f"[{name}] {step_name} 步驟失敗，原因含「{contains}」", step_ok(r, step_name) is False and contains in (step(r, step_name) or {}).get("detail", "")),
                                          (f"[{name}] 沒有 R1 步驟", "R1" not in run_names(r))]
        return r, c
    f.__name__ = name
    case(f)

def pre_port(ctx):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("127.0.0.1", ctx.ports[0])); s.listen(1); return s
def pre_stale(ctx):
    prof = ctx.root / ".scratch" / "b2-diag" / "runs" / "old" / "browser-profile"
    return subprocess.Popen([sys.executable, str(ORIG / "fake_browser.py"), str(prof)], stdout=subprocess.PIPE)
def post_close(s):
    if hasattr(s, "close"):
        s.close()
def pre_nopw(ctx):
    shutil.rmtree(ctx.pw)

r0_case("r0_port_busy", pre=pre_port, post=post_close, contains="連接埠")
r0_case("r0_ollama_too_old", env={"FAKE_OLLAMA_VERSION": "0.40.17"}, contains="低於最低版本")
r0_case("r0_extra_container", env={"FAKE_DOCKER_MODE": "extra_container"}, contains="其他容器")
r0_case("r0_image_mismatch", env={"FAKE_DOCKER_MODE": "image_wrong"}, contains="映像雜湊不符")
r0_case("r0_memory_low", extra="MEM_MIN_PCT=101", contains="記憶體", step_name="R0-memory")
r0_case("r0_pw_core_missing", pre=pre_nopw, contains="pw-core")
r0_case("r0_docker_down", env={"FAKE_DOCKER_MODE": "daemon_down"}, contains="映像")

@case
def r0_stale_browser():
    ctx = Ctx("r0_stale_browser")
    p = pre_stale(ctx)
    time.sleep(1)
    r = run(ctx, "S1", post=lambda: (p.kill(), p.wait(), kill_matching([str(ctx.dir)])))
    return r, common(r) + not_started(r) + [("[r0_stale_browser] 退出碼 1，R0 因前一次殘留的瀏覽器程序失敗", r["rc"] == 1 and "瀏覽器程序" in (step(r, "R0") or {}).get("detail", ""))]


# ---------------------------------------------------------------- R1 / R2
@case
def r1_ollama_crash():
    ctx = Ctx("r1_ollama_crash"); ctx.ollama = FAKES / "fake_ollama_crash.zsh"
    r = run(ctx, "S1")
    return r, common(r) + [("[r1_ollama_crash] 退出碼 1，R1 失敗", r["rc"] == 1 and step_ok(r, "R1") is False), ("[r1_ollama_crash] 沒有建立容器、沒有 probe", not any(c.startswith("create") for c in r["calls"]) and not (r["work"] / "browser.planned").exists())]

def r2_case(name, mode, contains="", cleanup_fail=False, extra="", env=None):
    def f():
        r = run(Ctx(name), "S1", env=dict({"FAKE_DOCKER_MODE": mode}, **(env or {})), extra=extra)
        c = common(r, cleanup_fail) + no_probe(r) + [(f"[{name}] 退出碼 1（R2 失敗）", r["rc"] == 1), (f"[{name}] R2 失敗，原因含「{contains}」", step_ok(r, "R2") is False and contains in (step(r, "R2") or {}).get("detail", "")),
             (f"[{name}] 沒有能力檢查與 probe 步驟", "capability" not in run_names(r) and "probe" not in run_names(r))]
        if not cleanup_fail:
            c.append((f"[{name}] Ollama 已由清理終止（報告有 pid 終止紀錄）", any(x["step"].startswith("pid ") and x["ok"] for x in r["report"])))
        return r, c
    f.__name__ = name
    case(f)

# docker create 回報失敗：b2.sh 的設計把「建立結果不明」記為清理失敗（逐字沿用），所以這裡預期 cleanup_failed=1
r2_case("r2_create_fail", "create_fail", "docker create 失敗", cleanup_fail=True)
r2_case("r2_start_fail", "start_fail", "docker start 失敗")
r2_case("r2_ui_never_200", "no_ui", "沒有回 200", extra="GW_WAIT=3")
r2_case("r2_ollama_unreachable", "ollama_unreachable", "容器連不到")
r2_case("r2_doctor_crash", "doctor_fail", "官方 doctor 執行失敗")
r2_case("r2_doctor_garbage", "doctor_garbage", "官方 doctor")


# ---------------------------------------------------------------- 能力檢查
def cap_case(name, env, contains):
    def f():
        r = run(Ctx(name), "S2", env=env)
        c = common(r) + no_probe(r) + [(f"[{name}] 退出碼 67", r["rc"] == 67), (f"[{name}] capability 失敗，原因含「{contains}」", step_ok(r, "capability") is False and contains in (step(r, "capability") or {}).get("detail", "")),
             (f"[{name}] 沒有 sessions.create、沒有 container-ready 快照", not any("sessions.create" in x for x in r["calls"]) and r["hooks"] == []),
             (f"[{name}] R2 已通過、清理已移除容器", step_ok(r, "R2") is True and not r["containers"])]
        return r, c
    f.__name__ = name
    case(f)
cap_case("cap_node_fail", {"FAKE_DOCKER_MODE": "node_fail"}, "node --version")
cap_case("cap_check_fail", {"FAKE_DOCKER_MODE": "check_fail"}, "check")
cap_case("cap_query_fail", {"FAKE_SQLITE_FAIL_AT": "1"}, "query")


# ---------------------------------------------------------------- S2 sessions.create
def s2_case(name, fake, rc, cls, timed_out=False):
    def f():
        r = run(Ctx(name), "S2", env={"FAKE_S2": fake})
        s2 = jload(r["ev"] / "s2-create.json") or {}
        c = common(r) + no_probe(r) + [(f"[{name}] 退出碼 {rc}", r["rc"] == rc), (f"[{name}] s2-create.json classification={cls}", s2.get("classification") == cls),
             (f"[{name}] s2-create.json 保存原始輸出、結束碼、timed_out={timed_out}、reason", all(k in s2 for k in ("stdout", "stderr", "exit_code", "reason")) and s2.get("timed_out") is timed_out),
             (f"[{name}] 掛勾順序只到 s2-q1（不送訊息、沒有 before-m1）", r["hooks"] == ["container-ready", "s2-q0", "s2-q1"]),
             (f"[{name}] 沒有 messages 被送出（沒有 probe 輸出）、S2-create 步驟失敗", step_ok(r, "S2-create") is False and not (r["ev"] / "probe" / "timeline.json").exists())]
        if timed_out:
            c.append((f"[{name}] 結束碼 124（逾時）", s2.get("exit_code") == 124))
        return r, c
    f.__name__ = name
    case(f)
s2_case("s2_rejected_cli_error", "rejected", 68, "rejected")
s2_case("s2_rejected_exit0_structured", "rejected_exit0", 68, "rejected")
s2_case("s2_unknown_timeout", "unknown_timeout", 69, "unknown", timed_out=True)
s2_case("s2_unknown_connection_error", "unknown_conn", 69, "unknown")
s2_case("s2_unknown_unparseable", "unknown_garbage", 69, "unknown")


# ---------------------------------------------------------------- 分類函式單元（直接呼叫 b2diag_classify_s2）
@case
def s2_classifier_table():
    ctx = Ctx("s2_classifier_table"); ctx.build()
    src = ENTRY_SRC.read_text(encoding="utf-8")
    fn = src[src.index("b2diag_classify_s2() {"):src.index("b2diag_s2() {")]
    rows = [(0, '{"ok":true}', "", "accepted"), (0, '{"key":"x"}', "", "accepted"), (0, "", "", "unknown"), (0, "[1]", "", "unknown"), (0, "log line\n{\"ok\":true}", "", "unknown"),
            (0, '{"ok":false,"error":{"code":"X"}}', "", "rejected"), (0, '{"error":"nope"}', "", "rejected"), (0, '{"error":null}', "", "accepted"),
            (1, "", "GatewayRequestError: INVALID_REQUEST", "rejected"), (1, '{"error":{"message":"bad"}}', "", "rejected"), (1, "", "connect ECONNREFUSED", "unknown"),
            (1, "", "Gateway error: connection closed before response", "unknown"), (1, "", "something odd", "unknown"), (1, "", "", "unknown"),
            (124, "", "", "unknown"), (137, '{"ok":true}', "", "unknown"), (2, "", "gateway request timed out", "unknown"), (1, "", "FORBIDDEN: not allowed", "rejected")]
    res = []
    for i, (code, out, err, want) in enumerate(rows):
        d = ctx.dir / f"c{i}"; d.mkdir()
        (d / "o").write_text(out); (d / "e").write_text(err)
        script = f"""PY=python3; T_OUT={shlex.quote(str(d / 't_out'))}; T_ERR={shlex.quote(str(d / 't_err'))}
{fn}
b2diag_classify_s2 {code} {d / 'o'} {d / 'e'} {d / 'j'}
print -r -- $REPLY"""
        p = subprocess.run(["/bin/zsh", "-c", script], capture_output=True, text=True)
        j = jload(d / "j") or {}
        res.append((f"分類表 #{i} rc={code} out={out!r} err={err!r} → {want}", p.stdout.strip() == want and j.get("classification") == want and j.get("exit_code") == code))
    return dict(ctx=ctx, rc=0), res


# ---------------------------------------------------------------- 快照掛勾
@case
def hook_failure_recorded_only():
    r = run(Ctx("hook_failure_only_recorded"), "S1", env={"FAKE_SQLITE_FAIL_FROM": "2"})
    ev = r["ev"]; n = "hook_failure_only_recorded"
    fails = [jload(ev / "sqlite" / f"{l}.json") for l in HOOK_S1]
    c = common(r) + [(f"[{n}] 退出碼 0（掛勾失敗只記錄、不停止）", r["rc"] == 0),
         (f"[{n}] 每個時點都寫了失敗格式的 sqlite/<label>.json（status=error、mode=query）", all(f and f.get("status") == "error" and f.get("mode") == "query" for f in fails)),
         (f"[{n}] 九次掛勾都有執行（順序完整），hook-calls.log 的退出碼照傳（rc=1）", r["hooks"] == HOOK_S1 and read(ev / "sqlite" / "hook-calls.log").count("rc=1") == len(HOOK_S1)),
         (f"[{n}] 自己呼叫的掛勾（container-ready、after-r4）記錄為失敗的 info 步驟", step_ok(r, "snap-container-ready") is False and step_ok(r, "snap-after-r4") is False),
         (f"[{n}] run-summary 的 info_failures 含 snap-container-ready", "snap-container-ready" in (r["summary"] or {}).get("info_failures", "")),
         (f"[{n}] probe 照常完成、R4 與 judge 照常產生", step_ok(r, "probe") is True and (ev / "judge.json").exists())]
    return r, c


@case
def hook_label_validation_and_timeout():
    ctx = Ctx("hook_label_validation")
    r = run(ctx, "S1")
    hook = r["work"] / "snapshot-hook"
    n = "hook_label_validation"
    bad = subprocess.run([str(hook), "../evil"], capture_output=True, text=True)
    env = dict(os.environ, FAKE_DOCKER_DIR=str(ctx.docker))
    c = common(r) + [(f"[{n}] 掛勾檔不含 token 與測試用環境變數", r["token"] not in read(hook) and "FAKE_" not in read(hook)),
         (f"[{n}] 不合法的 label（../evil）被拒絕，退出碼 2，沒有在 sqlite/ 外寫檔", bad.returncode == 2 and not (r["ev"] / "evil.json").exists())]
    return r, c


# ---------------------------------------------------------------- probe 退出碼
def probe_case(name, scen, env, rc, r4_runs, extra="", cleanup_fail=False, leak=False):
    def f():
        r = run(Ctx(name), scen, env=env, extra=extra)
        ev = r["ev"]
        c = common(r, cleanup_fail) + [(f"[{name}] 退出碼 {rc}", r["rc"] == rc), (f"[{name}] probe 步驟記錄為失敗", step_ok(r, "probe") is False or leak),
             (f"[{name}] R4 {'有' if r4_runs else '沒有'}執行（R4-M1 步驟{'存在' if r4_runs else '不存在'}）", (step(r, "R4-M1") is not None) == r4_runs),
             (f"[{name}] after-r4 快照{'有' if r4_runs else '沒有'}", ("after-r4" in r["hooks"]) == r4_runs),
             (f"[{name}] docker logs 與 judge 仍照常保存（已走到最後）", (ev / "gateway.log").exists() and (ev / "judge.json").exists()),
             (f"[{name}] 清理已移除容器、瀏覽器資料目錄已刪除", not r["containers"] and not (r["work"] / "browser-profile").exists())]
        return r, c
    f.__name__ = name
    case(f)
probe_case("probe_stop_60", "S1", {"FAKE_PROBE_STOP_AT": "m2"}, 60, True)
probe_case("probe_not_connected_61", "S1", {"FAKE_PROBE_EXIT": "61"}, 61, False)
probe_case("probe_chrome_62", "S1", {"FAKE_PROBE_EXIT": "62"}, 62, False)
probe_case("probe_token_63", "S1", {"FAKE_PROBE_EXIT": "63"}, 63, False)
probe_case("probe_bad_args_64", "S3", {"FAKE_PROBE_EXIT": "64"}, 71, False)
probe_case("probe_outer_timeout", "S1", {"FAKE_PROBE_HANG": "1"}, 71, False, extra="PROBE_OUTER=3; PROBE_KILL_GRACE=2; R4_BUDGET=10")


@case
def probe_outer_timeout_details():
    ctx = Ctx("probe_outer_timeout_details")
    r = run(ctx, "S1", env={"FAKE_PROBE_HANG": "1"}, extra="PROBE_OUTER=3; PROBE_KILL_GRACE=2; R4_BUDGET=10")
    n = "probe_outer_timeout_details"
    return r, common(r) + [(f"[{n}] probe 步驟的原因說明含 124／137 外層逾時", "124" in (step(r, "probe") or {}).get("detail", "")),
                           (f"[{n}] 清理報告顯示由清理終止了被留下的瀏覽器程序", rep(r, "browser", True, "查到本次的瀏覽器程序") and rep(r, "browser", True, "已確認本次的瀏覽器程序都已退出"))]


@case
def probe_leak_token():
    r = run(Ctx("probe_output_has_token"), "S1", env={"FAKE_PROBE_LEAK": "1"})
    n = "probe_output_has_token"
    scan = jload(r["ev"] / "probe-scan-token.json") or {}
    return r, common(r) + [(f"[{n}] 退出碼 63", r["rc"] == 63), (f"[{n}] probe-token 步驟失敗、掃描命中 leak.txt", step_ok(r, "probe-token") is False and any("leak.txt" in h for h in scan.get("hits", []))),
                           (f"[{n}] 清理後的 leak.txt 已被遮蔽（不含 token）", r["token"] not in read(r["ev"] / "probe" / "leak.txt"))]


# ---------------------------------------------------------------- R4 / logs / judge
@case
def r4_acp_export_fail():
    r = run(Ctx("r4_acp_export_fail"), "S1", env={"FAKE_DOCKER_MODE": "acp_export_fail"}); n = "r4_acp_export_fail"
    return r, common(r) + [(f"[{n}] 退出碼 72", r["rc"] == 72), (f"[{n}] 沒有 m1-export.ok，R4-M1 失敗", not (r["ev"] / "R4" / "m1-export.ok").exists() and step_ok(r, "R4-M1") is False),
                           (f"[{n}] after-r4、gateway.log、judge.json 仍保存", "after-r4" in r["hooks"] and (r["ev"] / "gateway.log").exists() and (r["ev"] / "judge.json").exists())]

@case
def r4_main_export_fail():
    r = run(Ctx("r4_main_export_fail"), "S1", env={"FAKE_DOCKER_MODE": "main_export_fail"}); n = "r4_main_export_fail"
    return r, common(r) + [(f"[{n}] 退出碼 0（主工作階段匯出失敗只記錄）", r["rc"] == 0), (f"[{n}] R4-main 失敗、ACP 匯出成功", step_ok(r, "R4-main") is False and (r["ev"] / "R4" / "m1-export.ok").exists()),
                           (f"[{n}] run-summary 的 info_failures 含 R4-main", "R4-main" in (r["summary"] or {}).get("info_failures", ""))]

@case
def logs_fail():
    r = run(Ctx("docker_logs_fail"), "S1", env={"FAKE_DOCKER_MODE": "logs_fail"}); n = "docker_logs_fail"
    return r, common(r) + [(f"[{n}] 退出碼 0（只記錄）", r["rc"] == 0), (f"[{n}] 沒有建立 gateway.log，步驟失敗，judge 仍照常呼叫", not (r["ev"] / "gateway.log").exists() and step_ok(r, "gateway-log") is False and (r["ev"] / "judge.json").exists()),
                           (f"[{n}] 清理期間的 diag 保存（non-blocking）不影響 cleanup_failed", "cleanup_failed=0" in exit_report(r))]

@case
def logs_leak():
    r = run(Ctx("docker_logs_contains_token"), "S1", env={"FAKE_DOCKER_MODE": "logs_leak_token"}); n = "docker_logs_contains_token"
    g = read(r["ev"] / "gateway.log")
    return r, common(r) + [(f"[{n}] 退出碼 0", r["rc"] == 0), (f"[{n}] gateway.log 存在且 token 已在清理時遮蔽", "gateway started with token" in g and r["token"] not in g)]

@case
def judge_fail():
    r = run(Ctx("diag_judge_fail"), "S1", env={"FAKE_JUDGE_FAIL": "1"}); n = "diag_judge_fail"
    return r, common(r) + [(f"[{n}] 退出碼 0（只記錄）", r["rc"] == 0), (f"[{n}] 沒有 judge.json、judge 步驟失敗、judge.err 保留、info_failures 含 judge", not (r["ev"] / "judge.json").exists() and step_ok(r, "judge") is False
                            and "fake judge failure" in read(r["ev"] / "judge.err") and "judge" in (r["summary"] or {}).get("info_failures", ""))]


# ---------------------------------------------------------------- 訊號與看門狗
def sig_case(name, sg, rc):
    def f():
        r = run(Ctx(name), "S1", env={"FAKE_PROBE_HANG": "1"}, sig=sg)
        n = name
        c = common(r) + [(f"[{n}] 退出碼 {rc}", r["rc"] == rc), (f"[{n}] 瀏覽器資料目錄已刪除、清理報告有瀏覽器與容器項目", not (r["work"] / "browser-profile").exists() and rep(r, "browser") and rep(r, "container-final", True)),
                         (f"[{n}] 收到訊號後不再做 R4／judge（沒有 R4-M1、judge 步驟）", step(r, "R4-M1") is None and step(r, "judge") is None),
                         (f"[{n}] 結果摘要記錄原始退出碼 {rc}", (r["summary"] or {}).get("orig") == rc)]
        return r, c
    f.__name__ = name
    case(f)
sig_case("signal_INT", signal.SIGINT, 130)
sig_case("signal_TERM", signal.SIGTERM, 143)

@case
def signal_during_r2():
    ctx = Ctx("signal_TERM_during_R2_doctor")
    ctx.build()
    # doctor 卡住（180 秒上限）時收到 TERM：在 R2 的前景指令中結束
    env = dict(os.environ, B2_EXECUTOR="agent", FAKE_DOCKER_DIR=str(ctx.docker), FAKE_DOCTOR_JSON=str(BASELINE), FAKE_DOCKER_MODE="doctor_hang", SHIM_LOG=str(ctx.shim_log), PATH=f"{FAKES / 'shim-bin'}:{os.environ['PATH']}")
    ctx.write_approval()
    with open(ctx.dir / "stdout.txt", "w") as fo, open(ctx.dir / "stderr.txt", "w") as fe:
        p = subprocess.Popen(["/bin/zsh", str(ctx.entry), "S1"], env=env, cwd=ctx.dir, start_new_session=True, stdout=fo, stderr=fe)
        t0 = time.time()
        while time.time() - t0 < 90 and not any("doctor --lint" in x for x in read(ctx.docker / "calls.log").splitlines()):
            time.sleep(0.3)
        time.sleep(1); os.kill(p.pid, signal.SIGTERM); p.wait(timeout=120)
    r = run(ctx, "S1", no_build=True, args=["--none"]) if False else None
    runs_dir = ctx.root / ".scratch" / "b2-diag" / "runs"
    work = sorted(runs_dir.glob("*"))[0]
    r = dict(ctx=ctx, rc=p.returncode, work=work, ev=work / "evidence", steps=jsonl(work / "steps.jsonl"), report=jsonl(work / "cleanup-report.jsonl"), summary=jload(work / "run-summary.json"),
             token=(ctx.docker / "token").read_text().strip() if (ctx.docker / "token").exists() else None, calls=read(ctx.docker / "calls.log").splitlines(), shim=read(ctx.shim_log).strip(), hooks=[])
    r["left"] = kill_matching([str(ctx.dir), "fake_ollama", "fake_gw_http.py", "fake_browser"]); r["ports"] = [pt for pt in ctx.ports if listening(pt)]
    r["containers"] = sorted(f.name[:12] for f in (ctx.docker / "containers").iterdir())
    r["stdout"] = ""
    return r, common(r) + [("[signal_TERM_during_R2_doctor] 退出碼 143", r["rc"] == 143), ("[signal_TERM_during_R2_doctor] 容器與 Ollama 都已清除", rep(r, "container-final", True) and any(x["step"].startswith("pid ") and x["ok"] for x in r["report"]))]

@case
def watchdog_timeout():
    r = run(Ctx("watchdog_timeout"), "S1", env={"FAKE_DOCKER_MODE": "doctor_hang"}, extra="WATCHDOG_SECS=25; PROBE_OUTER=3; PROBE_KILL_GRACE=1; R4_BUDGET=0"); n = "watchdog_timeout"
    return r, common(r) + [(f"[{n}] 退出碼 143（看門狗以 TERM 結束本腳本）", r["rc"] == 143), (f"[{n}] 卡住的 doctor 指令已被終止、容器已移除", rep(r, "container-final", True) and not r["containers"]),
                           (f"[{n}] 看門狗本身也已終止（清理報告有 watchdog 項目）", any(x["step"].startswith("watchdog") for x in r["report"]))]

@case
def limits_check():
    ctx = Ctx("limits_exceed_watchdog")
    r = run(ctx, "S1", extra="WATCHDOG_SECS=100; PROBE_OUTER=90; R4_BUDGET=20")
    return dict(ctx=ctx, rc=r["rc"]), [("[limits] probe＋R4 時限超過看門狗時以 64 結束，不建立結果目錄", r["rc"] == 64 and not (ctx.root / ".scratch" / "b2-diag" / "runs").exists())]


# ---------------------------------------------------------------- 清理本身失敗
def cleanup_fail_case(name, mode, contains):
    def f():
        r = run(Ctx(name), "S1", env={"FAKE_DOCKER_MODE": mode})
        c = common(r, cleanup_fail=True, allow=("fake_gw_http",) if mode == "stop_fail" else ()) + [(f"[{name}] 診斷流程本身成功但清理失敗：退出碼 70", r["rc"] == 70), (f"[{name}] 清理報告有失敗項目「{contains}」", any((not x["ok"]) and contains in x["detail"] for x in r["report"])),
             (f"[{name}] stderr 有 CLEANUP INCOMPLETE 提示", "CLEANUP INCOMPLETE" in r["stderr"]), (f"[{name}] 容器確實還在（未被假裝清掉）", len(r["containers"]) == 1)]
        # 假 docker 刻意不刪的容器，測試自己收尾
        for f_ in (r["ctx"].docker / "containers").glob("*"):
            f_.unlink()
        return r, c
    f.__name__ = name
    case(f)
cleanup_fail_case("cleanup_fail_rm_noop", "rm_noop", "still present")
cleanup_fail_case("cleanup_fail_stop_fail", "stop_fail", "docker stop failed")


# ---------------------------------------------------------------- 主程式
def main():
    results, failed = [], 0
    for fn in CASES:
        if SELECT and fn.__name__ not in SELECT:
            continue
        t0 = time.time()
        try:
            r, checks = fn()
        except Exception as e:   # 測試程式本身出錯也要算失敗
            import traceback; traceback.print_exc()
            r, checks = {"rc": None}, [(f"例外：{e}", False)]
        ok = all(c[1] for c in checks)
        failed += not ok
        print(f"{'OK  ' if ok else 'FAIL'} {fn.__name__} rc={r.get('rc')} ({time.time() - t0:.0f}s，{len(checks)} 項檢查)", flush=True)
        for label, good in checks:
            if not good:
                print(f"       不符：{label}")
        results.append({"name": fn.__name__, "ok": ok, "rc": r.get("rc"), "checks": [{"check": c[0], "ok": bool(c[1])} for c in checks]})
    out = ROOT / ".scratch" / "b2-diag-dev" / "diag-sh" / "tests-results.json"
    if not SELECT:
        out.write_text(json.dumps(results, ensure_ascii=False, indent=1) + "\n")
    print(f"{len(results)} 個案例，{failed} 個不符；檢查項目共 {sum(len(x['checks']) for x in results)} 項")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
