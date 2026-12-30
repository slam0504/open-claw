"""b2.sh 與 b2_tools.py 的離線測試。

不執行 b2.sh 的主流程，不呼叫真正的 Docker／Ollama，不啟動任何服務：
harness.zsh 載入 b2.sh 的函式定義，docker 由 fake_docker.zsh 代替，資源是 sleep 假程序。
每個情境的工作目錄在 <專案>/.scratch/b2-offline/runs/<情境>/（每次重跑會重建），彙整結果寫到本目錄的 results.json。

用法：python3 run_offline_tests.py [情境名稱...] [--only-prefix <前綴>] [--repeat <次數>] [--mutation-check] [--mutation-check-m5]   （不給名稱就全部執行）
結束碼：0＝全部符合預期；1＝有情境不符。
"""
import datetime
import hashlib
import http.server
import importlib.util
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
PLAN = HERE.parent
ROOT = PLAN.parent
RUNS = ROOT / ".scratch" / "b2-offline" / "runs"
TOOLS = PLAN / "b2_tools.py"
BASELINE = ROOT / "2026-12-04_ACPX小實驗" / "證據" / "官方doctor.json"
NONCE = "B2R-harness"
_PY_BIN_DIR = str(pathlib.Path(sys.executable).resolve().parent)
_CUR_PATH = os.environ.get("PATH", "")
_EFF_PATH = _CUR_PATH if _PY_BIN_DIR in _CUR_PATH.split(":") else (f"{_PY_BIN_DIR}:{_CUR_PATH}" if _CUR_PATH else _PY_BIN_DIR)
ENV = dict(os.environ, PATH=_EFF_PATH, PYTHONDONTWRITEBYTECODE="1")
T, I = signal.SIGTERM, signal.SIGINT


# ---------- 讀取結果 ----------
def read(p):
    return p.read_text() if p.exists() else ""


def jsonl(p):
    """回傳（可解析的列, 不是合法 JSON 的行數）。"""
    rows, bad = [], 0
    for line in read(p).splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            bad += 1
    return rows, bad


def fresh(name):
    work = RUNS / name
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    return work


def wait_until(cond, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def ps_rows():
    """目前所有程序（pid、pgid、指令列）。查詢失敗就讓測試直接失敗，不當成沒有程序。"""
    out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,pgid=,command="], capture_output=True, text=True, check=True).stdout
    rows = []
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(.*)$", line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), m.group(3)))
    return rows


def kill_matching(needle, own_pid=None):
    """終止指令列含 needle（本筆測試自己的資料目錄／結果目錄路徑）的程序，只用 pid；回傳終止前查到的 pid 清單。"""
    hits = [pid for pid, _pg, cmd in ps_rows() if needle in cmd and pid not in (os.getpid(), own_pid)]
    for pid in hits:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return hits


def start_fake_browser(profile, helpers=0):
    """啟動假瀏覽器程序（fake_browser.py），回傳 (主程序 pid, pgid, 其餘 pid 清單)。"""
    out = subprocess.run([sys.executable, str(HERE / "fake_browser.py"), str(profile), str(helpers)], capture_output=True, text=True, check=True).stdout.split()
    return int(out[0]), int(out[1]), [int(x) for x in out[2:]]


def pid_alive(pid):
    for p, _pg, cmd in ps_rows():
        if p == pid:
            return True
    return False


def run_harness(name, mode="", sig=None, sig_when=None, prepare=None, settle_after=0, env=None, timeout=120, during=None):
    """during：(秒數, 函式)，harness 就緒後等這麼久再呼叫函式（在另一個執行緒），供「紀錄晚幾秒才寫完」之類情境。"""
    work = fresh(name)
    started = {}
    if prepare:
        started = prepare(work) or {}
    e = dict(ENV, FAKE_DOCKER_MODE=mode, **(env or {}))
    t0 = time.time()
    with open(work / "stdout.txt", "w") as fo, open(work / "stderr.txt", "w") as fe:
        p = subprocess.Popen(["/bin/zsh", str(HERE / "harness.zsh"), name, str(work)], env=e,
                             start_new_session=True, stdout=fo, stderr=fe)
        wait_until(lambda: "ready" in read(work / "marker"), 10)
        if during:
            threading.Timer(during[0], during[1], [work]).start()
        if sig:
            if sig_when:
                wait_until(lambda: sig_when(work), 20)
            time.sleep(0.5)
            os.kill(p.pid, sig)
        p.wait(timeout=timeout)
    elapsed = time.time() - t0
    if settle_after:
        time.sleep(settle_after)
    steps, bad_steps = jsonl(work / "steps.jsonl")
    report, bad_report = jsonl(work / "cleanup-report.jsonl")
    summary = json.loads(read(work / "summary.json")) if (work / "summary.json").exists() else None
    cdir = work / "fake-docker" / "containers"
    # 只看本筆自己的程序群組，不影響機器上其他程序
    leftover = []
    for pid in subprocess.run(["pgrep", "-f", "sleep (1234|30|60)$"], capture_output=True, text=True).stdout.split():
        try:
            if os.getpgid(int(pid)) == p.pid:
                leftover.append(pid)
        except ProcessLookupError:
            pass
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # 本筆的瀏覽器相關程序：指令列含本筆結果目錄（資料目錄、假程式的參數都在裡面）的程序；b2.sh 的清理應該已經終止，這裡再確認一次並收尾
    ui_leftover = kill_matching(str(work))
    pgid_leftover = []
    try:
        pg = json.loads(read(work / "evidence" / "R3-ui" / "browser.json") or "{}").get("pgid")
    except json.JSONDecodeError:
        pg = None
    if isinstance(pg, int) and pg > 1 and pg not in (os.getpgrp(), p.pid):
        pgid_leftover = [pid for pid, g, _c in ps_rows() if g == pg and pid != os.getpid()]
        for pid in pgid_leftover:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    started_alive = [pid for pid in (started.get("pids") or []) if pid_alive(pid)]
    for pid in started_alive:
        os.kill(pid, signal.SIGKILL)
    profile_exists = (work / "browser-profile").exists()
    subprocess.run(["chmod", "-R", "u+rwx", str(work)], capture_output=True)   # 情境可能刻意把檔案權限改成無法刪除，這裡改回來
    return dict(name=name, work=work, rc=p.returncode, steps=steps, report=report, summary=summary,
                bad_json_lines=bad_steps + bad_report, marker=read(work / "marker").split(),
                containers=sorted(f.name[:12] for f in cdir.iterdir()) if cdir.exists() else [],
                calls=read(work / "fake-docker" / "calls.log").splitlines(), leftover=leftover,
                ui_leftover=ui_leftover, pgid_leftover=pgid_leftover, started_alive=started_alive, profile_exists=profile_exists, elapsed=elapsed,
                stderr=read(work / "stderr.txt").strip())


def rep(r, step):
    return [x for x in r["report"] if x["step"] == step or x["step"].startswith(step + " ")]


def rep_ok(r, step, contains=""):
    return any(x["ok"] and contains in x["detail"] for x in rep(r, step))


def rep_fail(r, step, contains=""):
    return any(not x["ok"] and contains in x["detail"] for x in rep(r, step))


def step_ok(r, step):
    hits = [s["ok"] for s in r["steps"] if s["step"] == step]
    return hits[-1] if hits else None


def called(r, word):
    return any(c.split()[0] == word for c in r["calls"] if c.strip())


def common(r, expect_leftover=False):
    """每個情境都要成立的條件。expect_leftover：情境刻意讓程序無法確認終止，預期會留下假程序（由本程式在該筆結束後終止）。"""
    return [("steps.jsonl 與 cleanup-report.jsonl 每一行都是合法 JSON", r["bad_json_lines"] == 0),
            ("假程序依預期留下" if expect_leftover else "沒有殘留的假程序", bool(r["leftover"]) == expect_leftover),
            ("沒有殘留的瀏覽器程序（指令列含本筆結果目錄的程序）", not r.get("ui_leftover")),
            ("沒有殘留的瀏覽器程序群組成員", not r.get("pgid_leftover")),
            ("有產生 summary.json", r["summary"] is not None),
            ("清理報告有 exit 紀錄", bool(rep(r, "exit")))]


# ---------- R4 的假資料 ----------
def lab(work):
    return work / "fake-docker" / "root" / "tmp" / "lab"


def fx_sessions(work):
    d = work / "fake-docker"
    d.mkdir(parents=True, exist_ok=True)
    (d / "sessions.json").write_text(json.dumps({"sessions": [{"key": "agent:main:main"}, {"key": "agent:claude:acp:1111-2222"}]}))
    (d / "export.json").write_text(json.dumps({"outputDir": "/tmp/lab/work/.openclaw/trajectory-exports/openclaw-trajectory-x", "files": ["manifest.json", "events.jsonl"]}))


# ---------- 真實格式的 trajectory 匯出（openclaw v2026.11.5：src/trajectory/export.ts、types.ts）----------
RX_SID = "cccccccc-dddd-4eee-8fff-000000000001"
RX_DEL = object()   # real_export 的 manifest 覆寫值：表示刪掉該欄位


def rx_row(typ, seq, key, sid, message=None, source="transcript", **kw):
    """一個事件列。逐字紀錄事件（source=transcript）的 sourceSeq 從 1 遞增；訊息放在 data.message。"""
    row = {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "source": source, "type": typ, "seq": seq, "sourceSeq": seq,
           "sessionId": sid, "sessionKey": key, "entryId": f"e{seq}", "parentEntryId": None if seq == 1 else f"e{seq - 1}"}
    if message is not None:
        row["data"] = {"message": message}
    row.update(kw)
    return row


def rx_turns(key, sid, turns, start=1):
    """turns 的每個元素是（user content, assistant content）；content 可以是字串或區塊清單。"""
    rows, seq = [], start
    for u, a in turns:
        rows.append(rx_row("user.message", seq, key, sid, {"role": "user", "content": u}))
        rows.append(rx_row("assistant.message", seq + 1, key, sid, {"role": "assistant", "content": a}))
        seq += 2
    return rows


def real_export(d, key, sid, rows, manifest=None, files=None):
    """在目錄 d 寫一份真實格式的匯出（manifest.json＋events.jsonl）。rows 是 None 就不寫 events.jsonl；
    manifest 是 dict 時覆寫（值為 RX_DEL 就刪欄位）、是字串時原樣寫入。"""
    mf = {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": sid, "sessionKey": key, "eventCount": len(rows or [])}
    if isinstance(manifest, str):
        put(d / "manifest.json", manifest)
    else:
        mf.update(manifest or {})
        put(d / "manifest.json", json.dumps({k: v for k, v in mf.items() if v is not RX_DEL}))
    if rows is not None:
        put(d / "events.jsonl", jl(rows))
    for rel, text in (files or {}).items():
        put(d / rel, text)
    return d


def fx_trajectory(work):
    b = lab(work) / "work" / ".openclaw" / "trajectory-exports" / "openclaw-trajectory-x"
    key, sid = "agent:claude:acp:1111-2222", RX_SID
    rows = [rx_row("session.started", 1, key, sid, source="runtime")] + rx_turns(key, sid, [(f"整理成三點，最後寫出代碼 {NONCE}", "好的")])
    real_export(b, key, sid, rows)


def fx_sqlite(work, with_nonce=True):
    """WAL 模式、尚未 checkpoint 的資料庫：資料只在 -wal 裡，模擬 Gateway 還在執行時讀出的狀態。"""
    d = lab(work) / "state" / "agents" / "claude" / "agent"
    d.mkdir(parents=True)
    build = work / "fixture-build"
    build.mkdir()
    src = build / "openclaw-agent.sqlite"
    con = sqlite3.connect(str(src))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE session_entries (id INTEGER PRIMARY KEY, session_key TEXT, payload TEXT)")
    text = f"最後寫出代碼 {NONCE}" if with_nonce else "沒有代碼的另一筆紀錄"
    con.execute("INSERT INTO session_entries (session_key, payload) VALUES (?, ?)", ("agent:claude:acp:1111-2222", json.dumps({"role": "user", "text": text}, ensure_ascii=False)))
    con.commit()
    for f in build.iterdir():       # 連線還開著時複製，-wal 才會留著
        shutil.copy(f, d / f.name)
    con.close()
    if with_nonce:   # 確認假資料符合設計：代碼只在 -wal，不在主檔
        assert NONCE.encode() not in (d / "openclaw-agent.sqlite").read_bytes()
        assert NONCE.encode() in (d / "openclaw-agent.sqlite-wal").read_bytes()


def fx_sqlite_settings(work):
    """第三次審查的重現案例（independent-probes/sqlite-settings）：有效的資料庫，只有 settings 表，其中一列含任務代碼。"""
    d = lab(work) / "state" / "agents" / "claude" / "agent"
    d.mkdir(parents=True)
    con = sqlite3.connect(str(d / "openclaw-agent.sqlite"))
    con.execute("CREATE TABLE settings(value text)")
    con.execute("INSERT INTO settings VALUES (?)", (NONCE,))
    con.commit()
    con.close()


def fx_bad_sqlite(work):
    d = lab(work) / "state" / "agents" / "claude" / "agent"
    d.mkdir(parents=True)
    (d / "openclaw-agent.sqlite").write_text(f"invalid sqlite {NONCE}\n")   # 取自審查方的 sqlite-probe


def fx_claude(work):
    d = lab(work) / "home" / ".claude" / "projects" / "-tmp-lab-work"
    d.mkdir(parents=True)
    (d / "session.jsonl").write_text(json.dumps({"type": "user", "message": {"content": f"代碼 {NONCE}"}}, ensure_ascii=False) + "\n")


def fx_text_only(work):   # 取自審查方的 export-probe：三個位置都只有含代碼的純文字檔
    for sub in ("state/agents", "work/.openclaw/trajectory-exports", "home/.claude/projects"):
        d = lab(work) / sub
        d.mkdir(parents=True)
        (d / "note.txt").write_text(f"plain text with {NONCE}\n")


def prep(*fixtures):
    def go(work):
        for f in fixtures:
            f(work)
    return go


# ---------- 情境 ----------
def sc_first_round():
    """第一輪的 15 個情境，這次補上明確的預期。"""
    out = []

    def add(name, checks, **kw):
        if not want(name):
            return
        r = run_harness(name, **kw)
        out.append((r, common(r) + checks(r)))

    killed = lambda r: ("假資源 sleep 1234 已終止", rep_ok(r, "pid", "terminated"))
    add("normal", lambda r: [("退出碼 0", r["rc"] == 0), killed(r), ("主流程走到最後", "after" in r["marker"])])
    add("fail_quotes", lambda r: [("退出碼 1", r["rc"] == 1), killed(r),
                                  ("R1 記為失敗", step_ok(r, "R1") is False)])
    add("unset_in_step", lambda r: [("退出碼 1", r["rc"] == 1), killed(r), ("未設定變數之後沒有繼續", "after" not in r["marker"])])
    # summary 的必要步驟已改為前置 R-auth、R0 與串接 R1–R3、R4-reply（R3 自動化規格）；這個假情境只放舊的步驟，所以 R 整體必然不通過，
    # 改為檢查清理一項仍通過、並且兩組缺的正是新增的必要步驟
    add("r5_exit", lambda r: [("退出碼 99", r["rc"] == 99), killed(r), ("清理一項通過", r["summary"]["清理"]["結果"] == "通過"),
                              ("前置未完成、缺 R-auth", r["summary"]["前置"]["未執行步驟"] == ["R-auth"]),
                              ("串接未完成、缺 R4-reply", r["summary"]["串接"]["未執行步驟"] == ["R4-reply"]),
                              ("R 整體不通過", r["summary"]["R 整體"] == "不通過")])
    add("mask", lambda r: [("退出碼 0", r["rc"] == 0), ("log 內的 token 已遮蔽", "<MASKED_TOKEN>" in read(r["work"] / "evidence" / "gw.log")),
                           ("token 檔已刪除", not (r["work"] / "token").exists())])
    add("mask_binary", lambda r: [("退出碼 70", r["rc"] == 70), ("遮蔽步驟記為失敗", rep_fail(r, "mask"))])
    add("fg_in_func_term", lambda r: [("退出碼 143", r["rc"] == 143), killed(r), ("函式沒有繼續執行", "notreached" not in r["marker"])], sig=T)
    add("run_in_func_term", lambda r: [("退出碼 143", r["rc"] == 143), killed(r), ("背景指令已終止", rep_ok(r, "child", "terminated"))], sig=T)
    add("helpers", lambda r: [("退出碼 0", r["rc"] == 0), ("連接埠 11439 沒有監聽", "port11439=0" in r["marker"]),
                              ("查得到假程序", "procs_fake=1" in r["marker"]), ("查無程序回 0", "procs_none=0" in r["marker"])])
    # 第十版：Ollama 版本改為最低版本檢查。回傳 0＝不低於最低版本、1＝低於、2＝無法判定；marker 記「狀態:讀到的版本」
    ver = lambda r, k, want: (f"版本比較 {k} 應為 {want}", f"ver[{k}]={want}" in r["marker"])
    add("version_cmp", lambda r: [("退出碼 0", r["rc"] == 0),
        ver(r, "equal", "0:0.40.18"), ver(r, "patch_newer", "0:0.40.21"), ver(r, "real_no_server", "0:0.40.21"), ver(r, "json", "0:0.40.21"),
        ver(r, "patch_older", "1:0.40.17"), ver(r, "patch_three_digits", "0:0.40.100"), ver(r, "minor_one_digit", "1:0.9.10"),
        ver(r, "minor_newer", "0:0.41.0"), ver(r, "major_newer", "0:1.0.0"), ver(r, "minor_older", "1:0.39.99"), ver(r, "same_twice", "0:0.40.21"),
        ver(r, "two_versions", "2:"), ver(r, "no_version", "2:"), ver(r, "empty", "2:"), ver(r, "prerelease", "2:"), ver(r, "two_parts", "2:"),
        ver(r, "four_parts", "2:")])
    add("mem_low", lambda r: [("退出碼 1", r["rc"] == 1), killed(r)])
    return out


def sc_second_review():
    out = []

    def add(name, checks, expect_leftover=False, **kw):
        if not want(name):
            return
        r = run_harness(name, **kw)
        out.append((r, common(r, expect_leftover) + checks(r)))

    creating = lambda work: any(c.startswith("create ") for c in read(work / "fake-docker" / "calls.log").splitlines())
    no_container = lambda r: ("假 docker 裡沒有留下容器", r["containers"] == [])
    final_ok = lambda r: ("最終不存在檢查通過", rep_ok(r, "container-final", "absent by name and by label"))

    # 報告入口
    add("lib_report_quotes", lambda r: [("退出碼 70", r["rc"] == 70), ("函式庫的失敗報告有寫入", rep_fail(r, "pid", "synthetic error"))],
        expect_leftover=True)

    # 容器清理
    add("c_running", lambda r: [("退出碼 0", r["rc"] == 0), ("診斷紀錄已保存", rep_ok(r, "diag", "saved:")),
                                ("先 stop 再 rm", called(r, "stop") and called(r, "rm")), no_container(r), final_ok(r)],
        prepare=prep(fx_sqlite, fx_claude))
    add("c_create_term_late", lambda r: [
        ("退出碼 143", r["rc"] == 143), ("先終止執行中的 docker create", rep_ok(r, "child", "terminated")),
        ("第一次查詢時還不存在", rep_ok(r, "container", "absent at first-check")),
        ("之後出現並被發現", bool(rep(r, "container-late"))), ("已刪除", rep_ok(r, "container", "removed")),
        ("沒有對未啟動的容器呼叫 stop", not called(r, "stop")), no_container(r), final_ok(r),
        ("沒有清理失敗", rep_ok(r, "exit", "cleanup_failed=0")), ("token 檔已刪除", not (r["work"] / "token").exists())],
        mode="create_hang_late:3", sig=T, sig_when=creating)
    add("c_create_term_early", lambda r: [
        ("退出碼 143", r["rc"] == 143), ("先終止執行中的 docker create", rep_ok(r, "child", "terminated")),
        ("第一次查詢就以名稱找到並刪除", rep_ok(r, "container", "removed") and not rep(r, "container-late")),
        no_container(r), final_ok(r), ("沒有清理失敗", rep_ok(r, "exit", "cleanup_failed=0"))],
        mode="create_hang_early", sig=T, sig_when=creating)
    add("c_start_fail", lambda r: [
        ("退出碼 1", r["rc"] == 1), ("R2 記為失敗", step_ok(r, "R2") is False),
        ("已建立未啟動的容器直接 rm", called(r, "rm") and not called(r, "stop")), no_container(r), final_ok(r)],
        mode="start_fail")
    add("c_rm_noop", lambda r: [("退出碼 70", r["rc"] == 70), ("最終檢查判定仍存在", rep_fail(r, "container-final", "still present")),
                                ("容器確實還在", len(r["containers"]) == 1)], mode="rm_noop")
    add("c_stop_fail", lambda r: [("退出碼 70", r["rc"] == 70), ("stop 失敗有記錄", rep_fail(r, "container", "docker stop failed")),
                                  ("沒有呼叫 rm", not called(r, "rm")), ("最終檢查判定仍存在", rep_fail(r, "container-final", "still present"))],
        mode="stop_fail")
    add("c_wrong_label", lambda r: [("退出碼 70", r["rc"] == 70), ("標籤不符有記錄", rep_fail(r, "container", "identity mismatch")),
                                    ("沒有呼叫 stop 或 rm", not called(r, "stop") and not called(r, "rm")),
                                    ("最終檢查判定仍存在", rep_fail(r, "container-final", "still present"))])
    add("c_query_fail", lambda r: [("退出碼 70", r["rc"] == 70), ("查詢失敗有記錄", rep_fail(r, "container", "query failed")),
                                   ("最終檢查判定無法確認", rep_fail(r, "container-final", "cannot verify absence"))], mode="daemon_down")
    # 建立結果不明（沒有記到容器 ID，觀察時間內也沒看到容器）：清理不能回報通過（第三次審查裁定）
    unknown = lambda r: [
        ("最終檢查回報無法確認清理完成", rep_fail(r, "container-final", "cannot confirm cleanup complete")),
        ("最終檢查沒有回報通過", not rep_ok(r, "container-final")),
        ("清理失敗旗標為 1", rep_ok(r, "exit", "cleanup_failed=1")),
        ("摘要的清理一項不通過", r["summary"]["清理"]["結果"] == "不通過" and "container-final" in r["summary"]["清理"]["失敗步驟"]),
        ("錯誤輸出有 CLEANUP INCOMPLETE", "CLEANUP INCOMPLETE" in r["stderr"])]
    # 原始缺陷案例（第二次審查後記為已知限制，當時報告是 cleanup_failed=0）：容器比觀察時間更晚才出現。
    # 清理仍然刪不到它，但報告不能再顯示通過
    add("c_create_beyond_window", lambda r: [("退出碼 143", r["rc"] == 143)] + unknown(r) + [
        ("結束後容器才出現並留下（清理刪不到，所以必須回報失敗）", len(r["containers"]) == 1)],
        mode="create_hang_late:8", sig=T, sig_when=creating, settle_after=9)
    add("c_create_never", lambda r: [("退出碼 143", r["rc"] == 143)] + unknown(r) + [no_container(r)],
        mode="create_hang_never", sig=T, sig_when=creating)
    add("c_create_error", lambda r: [("退出碼 1", r["rc"] == 1), ("R2 記為失敗", step_ok(r, "R2") is False)] + unknown(r) + [no_container(r)],
        mode="create_fail")

    # R4 判定
    # 第八版新增的 R4-reply 需要 R3 瀏覽器程式的輸出；這幾筆只測方法 1～3 的判定，所以補上與假資料一致的 R3-ui 檔案，並把匯出換成含送件端回覆的 h_trajectory（E3：原本對方法 1～3 的預期不變）
    def fx_r3_ui(work):
        ev = work / "evidence" / "R3-ui"
        put(ev / "reply.txt", HREPLY_UI)
        put(ev / "result.json", json.dumps({"spawn": {"session_key": HKEY}, "task": {"acpx_record_id": HKEY, "acpx_session_id": HSID}}))

    prep4 = lambda *f: prep(*f, fx_r3_ui)
    def r4(m1, m2, m3, gate):
        def checks(r):
            return [(f"R4-M1 {m1}", step_ok(r, "R4-M1") is m1), (f"R4-M2 {m2}", step_ok(r, "R4-M2") is m2),
                    (f"R4-M3 {m3}", step_ok(r, "R4-M3") is m3), (f"R4 判定 {gate}", step_ok(r, "R4") is gate),
                    ("退出碼 0" if gate else "退出碼 1", r["rc"] == (0 if gate else 1)), no_container(r)]
        return checks

    def r4_good_extra(r):
        ev = r["work"] / "evidence" / "R4"
        v = subprocess.run([sys.executable, str(TOOLS), "verify-tree", str(ev / "m2-sqlite.container.sha"), str(ev / "m2-sqlite")],
                           env=ENV, capture_output=True, text=True)
        content = json.loads(read(ev / "m2-sqlite.content.json"))
        return r4(True, True, True, True)(r) + [
            ("內容驗證之後，讀回的 SQLite 檔雜湊仍與容器端相同", v.returncode == 0),
            ("代碼是在資料列裡找到的", content["databases"][0]["rows_with_nonce"] == {"session_entries": 1}),
            ("integrity_check 回 ok", content["databases"][0]["integrity"] == "ok")]

    def m2_detail(r):
        return next((s["detail"] for s in r["steps"] if s["step"] == "R4-M2"), "")

    def r4_good_more(r):
        db = json.loads(read(r["work"] / "evidence" / "R4" / "m2-sqlite.content.json"))["databases"][0]
        return r4_good_extra(r) + [
            ("方法 2 的結果標為候選證據", "候選證據" in m2_detail(r)),
            ("方法 2 的輸出有資料表結構", "CREATE TABLE session_entries" in db.get("tables", {}).get("session_entries", {}).get("sql", "")),
            ("方法 2 的輸出有代碼所在欄位", db.get("nonce_columns") == {"session_entries": ["payload"]})]

    add("r4_good", r4_good_more, prepare=prep4(fx_sessions, h_trajectory, fx_sqlite, fx_claude))
    add("r4_text_only", r4(False, False, False, False), prepare=prep4(fx_sessions, fx_text_only))
    add("r4_bad_sqlite", r4(False, False, False, False), prepare=prep4(fx_bad_sqlite))
    add("r4_sqlite_no_nonce", r4(False, False, False, False), prepare=prep4(lambda w: fx_sqlite(w, with_nonce=False)))
    add("r4_m1_only", r4(True, False, False, True), prepare=prep4(fx_sessions, h_trajectory, fx_bad_sqlite))
    # 方法 2 只是候選證據（第三次審查裁定）：候選條件成立也不能單獨讓 R4 通過
    cand = lambda r: [("方法 2 的結果標為候選證據", "候選證據" in m2_detail(r))]
    add("r4_m2_only", lambda r: r4(False, True, False, False)(r) + cand(r), prepare=prep4(fx_sqlite))
    # 原始缺陷案例：只有 settings 表含代碼的有效資料庫。候選條件仍會成立，但 R4 不通過
    add("r4_sqlite_settings_only", lambda r: r4(False, True, False, False)(r) + cand(r), prepare=prep4(fx_sqlite_settings))
    return out


def sc_tools():
    """b2_tools.py check-doctor 的輸入驗證（直接呼叫工具）。"""
    if not want("tools_check_doctor"):
        return []
    work = fresh("tools_check_doctor")
    base = json.loads(BASELINE.read_text())
    slim = {k: base[k] for k in ("schemaVersion", "ok", "checksRun", "checksSkipped", "findings")}
    cases = {
        "基準檔本身": (base, 0),
        "空物件 {}（審查方的重現案例）": ({}, 1),
        "缺 findings": ({k: v for k, v in slim.items() if k != "findings"}, 1),
        "findings 不是陣列": (dict(slim, findings={}), 1),
        "checksRun 為 0": (dict(slim, checksRun=0), 1),
        "checksRun 少於基準": (dict(slim, checksRun=base["checksRun"] - 1), 1),
        "checksRun 是字串": (dict(slim, checksRun=str(base["checksRun"])), 1),
        "缺 ok": ({k: v for k, v in slim.items() if k != "ok"}, 1),
        "schemaVersion 不同": (dict(slim, schemaVersion=2), 1),
        "finding 缺 severity": (dict(slim, findings=[{"checkId": "x", "message": "m"}]), 1),
        "沒有 finding（比基準少）": (dict(slim, ok=True, findings=[]), 0),
        "多一個基準以外的 warning": (dict(slim, findings=base["findings"] + [{"checkId": "new.check", "severity": "warning", "message": "m"}]), 1),
        "最外層是陣列": ([], 1),
    }
    checks = []
    for i, (label, (doc, want_rc)) in enumerate(cases.items()):
        f = work / f"doctor-{i}.json"
        f.write_text(json.dumps(doc))
        got = subprocess.run([sys.executable, str(TOOLS), "check-doctor", str(f), str(BASELINE)], env=ENV, capture_output=True, text=True).returncode
        checks.append((f"{label} → 結束碼 {want_rc}", got == want_rc))
    f = work / "doctor-not-json.json"
    f.write_text("not json")
    got = subprocess.run([sys.executable, str(TOOLS), "check-doctor", str(f), str(BASELINE)], env=ENV, capture_output=True, text=True).returncode
    checks.append(("不是 JSON → 結束碼 1", got == 1))
    # @bdd-scenario: UC-42
    b2_text = (TOOLS.parent / "b2.sh").read_text(encoding="utf-8")
    m_entry = re.search(r"--entrypoint /bin/sh \$IMAGE -c\s*\n\s*'([^']+)'", b2_text)
    pid1_no_claude = bool(m_entry) and ("claude" not in m_entry.group(1).lower())
    m_exec = re.search(r"exec \$CID /bin/sh -c \\\s*\n\s*'([^']+)'", b2_text)
    uc42_root = work / "uc42_lab"
    parsed_settings = None
    exec_rc = None
    if m_exec:
        cmd_full = m_exec.group(1).replace("/tmp/lab", str(uc42_root))
        p_sh = subprocess.run(["/bin/sh", "-c", cmd_full], capture_output=True, text=True)
        exec_rc = p_sh.returncode
        sf = uc42_root / "work" / ".claude" / "settings.json"
        if exec_rc == 0 and sf.is_file():
            try:
                parsed_settings = json.loads(sf.read_text(encoding="utf-8"))
            except ValueError:
                parsed_settings = None
    checks.append(("b2.sh PID 1 指令不含 claude，且完整執行 docker exec 指令可在乾淨目錄建立 work/.claude/settings.json（deny=*）",
                   pid1_no_claude and exec_rc == 0 and parsed_settings == {"permissions": {"deny": ["*"]}}))
    return [(dict(name="tools_check_doctor", rc=None), checks)]


# ---------- R3 自動化的工具測試（設計草案 4.5 (b)） ----------
NONCE8 = "B2R-20261205-123456"
SID = "11111111-2222-3333-4444-555555555555"
MODEL8 = "qwen-test:1b"
TASK8 = f"請把下面三句話整理成三點條列，並在最後一行原樣寫出代碼 {NONCE8}：\n今天下午三點開會。\n會議地點在二樓會議室。\n請每個人帶筆電。"
REPLY_MD = f"**重點**\n- 今天下午三點開會。\n- 會議地點在二樓會議室。\n1. 請每個人帶筆電。\n代碼 {NONCE8}"
REPLY_UI = f"重點\n今天下午三點開會。\n會議地點在二樓會議室。\n請每個人帶筆電。\n代碼 {NONCE8}"


def tool(*args):
    """直接呼叫 b2_tools.py。回傳（結束碼, 最後一行解析成的 JSON 或 None, stdout, stderr）。"""
    p = subprocess.run([sys.executable, str(TOOLS), *map(str, args)], env=ENV, capture_output=True, text=True, timeout=90)
    lines = p.stdout.strip().splitlines()
    try:
        j = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        j = None
    return p.returncode, j, p.stdout, p.stderr


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def jl(rows):
    """rows 的元素是 dict（轉成一行 JSON）或 str（原樣當一行）。"""
    return "".join((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n" for r in rows)


def turn_rows(sid=SID, task=TASK8, reply=REPLY_MD, model=MODEL8):
    """依第一次真實 R 的紀錄結構產生樣本（內容為合成文字）：user、api-request-blob、thinking 一行、text 一行（同一個 message.id）。"""
    a = lambda content, stop: {"type": "assistant", "isSidechain": False, "sessionId": sid,
                               "message": {"id": "msg_synthetic1", "type": "message", "role": "assistant", "model": model, "content": content, "stop_reason": stop}}
    return [
        {"type": "queue-operation", "sessionId": sid},
        {"type": "user", "isSidechain": False, "sessionId": sid, "message": {"role": "user", "content": [{"type": "text", "text": task}]}},
        {"type": "attachment", "isSidechain": False, "sessionId": sid},
        {"type": "api-request-blob", "sessionId": sid, "message": {"role": "user", "content": [{"type": "text", "text": task}]}},
        a([{"type": "thinking", "thinking": "合成的思考內容"}], None),
        a([{"type": "text", "text": reply}], "end_turn"),
        {"type": "last-prompt", "sessionId": sid},
    ]   # 行號：user＝2、api-request-blob＝4、thinking＝5、text（end_turn）＝6


def run_turn(work, name, rows, ui=REPLY_UI, task=TASK8, sid=SID, fname=None, raw=None, ui_file=True, task_file=True, extra=()):
    d = work / name
    d.mkdir()
    sess = d / (fname or f"{sid}.jsonl")
    if raw is not None:
        sess.write_text(raw, encoding="utf-8")
    elif rows is not None:
        sess.write_text(jl(rows), encoding="utf-8")
    tf, uf = d / "task.txt", d / "ui_reply.txt"
    if task_file:
        tf.write_text(task, encoding="utf-8")
    if ui_file:
        uf.write_text(ui, encoding="utf-8")
    rc, j, _, _ = tool("check-turn", sess, sid, NONCE8, tf, uf, *extra)
    return rc, j


def mod_rows(fn, **kw):
    rows = turn_rows(**kw)
    fn(rows)
    return rows


def sc_v8_normalize():
    spec = importlib.util.spec_from_file_location("b2_tools_under_test", TOOLS)
    old, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
    finally:
        sys.dont_write_bytecode = old
    n = m.normalize_reply
    cases = [
        ("NFC：e＋組合重音 等於 é", n("é"), n("é")), ("NFC 後內容是 é", n("é"), "é"),
        ("去掉行首 -", n("- 甲\n- 乙"), "甲乙"), ("去掉行首 * 與 +", n("* 甲\n+ 乙"), "甲乙"), ("去掉行首 •", n("• 甲"), "甲"),
        ("去掉行首 1. 與 2)、10.", n("1. 甲\n2) 乙\n10. 丙"), "甲乙丙"), ("去掉標題符號", n("## 標題\n內文"), "標題內文"),
        ("去掉引言符號", n("> 引言\n>緊貼"), "引言緊貼"), ("巢狀符號", n("- 1. 甲"), "甲"),
        ("去掉 ** 與 __ 與反引號", n("**粗** __底__ `碼`"), "粗底碼"), ("行首 ** 不是清單符號但仍被去掉", n("**粗體**"), "粗體"),
        ("行中的連字號保留", n("a - b 2026-12-05"), "a-b2026-12-05"), ("數字加句點在行中保留", n("版本 1. 二"), "版本1.二"),
        ("去掉所有空白（含全形與換行）", n(" 甲　乙\n\t丙 "), "甲乙丙"), ("空字串", n(""), ""), ("只有空白與符號", n("-   \n\n"), ""),
    ]
    return [(dict(name="tools_v8_normalize", rc=None), [(f"正規化：{label}", got == want) for label, got, want in cases])]


def sc_v8_check_turn():
    work = fresh("tools_v8_check_turn")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    probs = lambda j: "；".join(j["problems"]) if j else ""

    rc, j = run_turn(work, "basic", turn_rows(reply=REPLY_UI), ui=REPLY_UI)
    c("基本案例通過：結束碼 0、ok", rc == 0 and j["ok"] and j["problems"] == [])
    c("基本案例：user_line＝2（不是 api-request-blob 的第 4 行）、assistant_line＝6", j["user_line"] == 2 and j["assistant_line"] == 6)
    c("基本案例：model、stop_reason、回覆全文、逐字相同", j["model"] == MODEL8 and j["stop_reason"] == "end_turn" and j["record_reply"] == REPLY_UI
      and j["ui_reply"] == REPLY_UI and j["normalized_equal"] and j["exact_equal"])
    # @bdd-scenario: UC-1
    c("未傳 --expected-model 維持既有行為：expected_model 為 None、model_check 為 skipped",
      j.get("expected_model") is None and j.get("model_check") == "skipped")

    # @bdd-scenario: UC-1
    rc, j = run_turn(work, "expected_model_ok", turn_rows(reply=REPLY_UI), ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 相符正例：結束碼 0、ok、model_check=ok",
      rc == 0 and j["ok"] and j["model"] == MODEL8 and j["expected_model"] == MODEL8 and j["model_check"] == "ok")

    rows = turn_rows(reply=REPLY_UI)
    del rows[5]["message"]["model"]
    rc, j = run_turn(work, "expected_model_missing_none", rows, ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 反例（end_turn 缺 model）：exit 1、model_check=missing 且 problems 明確指出缺少 model",
      rc == 1 and j["ok"] is False and j["model"] is None and j["model_check"] == "missing" and "缺少 model" in probs(j))

    rows = turn_rows(reply=REPLY_UI)
    rows[5]["message"]["model"] = ""
    rc, j = run_turn(work, "expected_model_missing_empty", rows, ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 反例（end_turn model 為空字串）：exit 1、model_check=missing 且 problems 明確指出缺少 model",
      rc == 1 and j["ok"] is False and j["model_check"] == "missing" and "缺少 model" in probs(j))

    rc, j = run_turn(work, "expected_model_wrong", turn_rows(reply=REPLY_UI, model="offline-other-model"), ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 反例（錯模型 offline-other-model）：exit 1、model_check=mismatch 且 problems 指出 model 不符",
      rc == 1 and j["ok"] is False and j["model"] == "offline-other-model" and j["expected_model"] == MODEL8
      and j["model_check"] == "mismatch" and "model 不符" in probs(j) and "offline-other-model" in probs(j))

    rows = turn_rows(reply=REPLY_UI)
    rows[4]["message"]["model"] = "offline-other-model"
    rc, j = run_turn(work, "expected_model_conflict", rows, ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 反例（同 message.id 片段模型矛盾）：exit 1、model_check=conflict 且 problems 指出彼此矛盾",
      rc == 1 and j["ok"] is False and j["model_check"] == "conflict" and "彼此矛盾" in probs(j))

    rows = turn_rows(reply=REPLY_UI)
    rows[4]["message"]["model"] = ""
    rc, j = run_turn(work, "expected_model_part_empty", rows, ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 反例（同 message.id 片段宣告空字串 model）：exit 1、model_check=conflict 且 problems 指出無效或空白 model",
      rc == 1 and j["ok"] is False and j["model_check"] == "conflict" and "無效或空白 model" in probs(j))

    rows = turn_rows(reply=REPLY_UI)
    rows[4]["message"]["model"] = "   "
    rc, j = run_turn(work, "expected_model_part_whitespace", rows, ui=REPLY_UI, extra=("--expected-model", MODEL8))
    c("--expected-model 反例（同 message.id 片段宣告純空白 model）：exit 1、model_check=conflict 且 problems 指出無效或空白 model",
      rc == 1 and j["ok"] is False and j["model_check"] == "conflict" and "無效或空白 model" in probs(j))

    rc, _, _, err = tool("check-turn", work / "basic" / f"{SID}.jsonl", SID, NONCE8, work / "basic" / "task.txt", work / "basic" / "ui_reply.txt", "--expected-model", "")
    c("--expected-model 空字串參數：結束碼 2", rc == 2 and "不可為空" in err)

    rc, j = run_turn(work, "md_list", turn_rows())
    c("清單符號差異：通過，normalized_equal 為真、exact_equal 為假", rc == 0 and j["normalized_equal"] and not j["exact_equal"])

    rows = turn_rows()
    rows[5]["message"]["content"][0]["text"] = REPLY_UI
    rc, j = run_turn(work, "split_blocks", turn_rows(), raw=jl([
        *turn_rows()[:5],
        {"type": "assistant", "isSidechain": False, "sessionId": SID, "message": {"id": "msg_synthetic1", "role": "assistant", "model": MODEL8,
                                                                                  "content": [{"type": "text", "text": "**重點**\n- 今天下午三點開會。\n"}], "stop_reason": None}},
        {"type": "assistant", "isSidechain": False, "sessionId": SID, "message": {"id": "msg_synthetic1", "role": "assistant", "model": MODEL8,
                                                                                  "content": [{"type": "text", "text": "- 會議地點在二樓會議室。\n1. 請每個人帶筆電。\n代碼 " + NONCE8}], "stop_reason": "end_turn"}},
        {"type": "assistant", "isSidechain": False, "sessionId": SID, "message": {"id": "msg_other", "role": "assistant", "model": MODEL8,
                                                                                  "content": [{"type": "text", "text": "另一則訊息不可相接"}], "stop_reason": "end_turn"}},
    ]))
    c("同一個 message.id 的多個文字區塊相接，thinking 與其他 id 不計入", rc == 0 and j["record_reply"] == REPLY_MD and "另一則" not in j["record_reply"] and "思考" not in j["record_reply"])

    # 把 api-request-blob 當成 user 訊息的實作會在這裡通過；正確的實作必須不通過
    rows = turn_rows()
    del rows[1]
    rc, j = run_turn(work, "only_blob", rows)
    c("只有 api-request-blob 含代碼（沒有真正的 user 訊息）：不通過", rc == 1 and j["user_line"] is None and "user 訊息" in probs(j))
    rows = turn_rows()
    rows[1]["type"] = "api-request-blob"
    rc, j = run_turn(work, "user_is_blob_type", rows)
    c("user 那一行的 type 是 api-request-blob：不通過", rc == 1 and j["user_line"] is None)

    rows = turn_rows()
    rows[1]["message"]["role"] = "assistant"
    rc, j = run_turn(work, "user_wrong_role", rows)
    c("type 是 user 但 message.role 不是 user：不通過", rc == 1)

    rc, j = run_turn(work, "only_user_has_nonce", turn_rows(reply="沒有代碼的回覆"), ui="沒有代碼的回覆")
    c("只有 user 含代碼、回覆不含代碼（兩邊回覆相同）：不通過", rc == 1 and "不含本次代碼" in probs(j) and j["normalized_equal"])

    rows = turn_rows()
    old_reply = rows[5]
    old_reply["message"]["id"] = "msg_old"
    old_only = [rows[0], old_reply, *rows[1:5], rows[6]]
    rc, j = run_turn(work, "old_reply_only", old_only)
    c("舊的 end_turn 回覆排在 user 訊息之前、之後沒有回覆：不通過（舊回覆含代碼且與送件端相同）", rc == 1 and j["assistant_line"] is None)
    rows = turn_rows()
    old = json.loads(json.dumps(rows[5]))
    old["message"]["id"] = "msg_old"
    old["message"]["content"] = [{"type": "text", "text": "舊的回覆，不是本次的"}]
    rc, j = run_turn(work, "old_reply_ignored", [rows[0], old, *rows[1:]])
    c("舊回覆在 user 之前、本次回覆在之後：通過，且 assistant_line 指向本次回覆（第 7 行）", rc == 0 and j["assistant_line"] == 7 and "舊的回覆" not in j["record_reply"])

    rows = turn_rows(sid="99999999-0000-0000-0000-000000000000")
    rc, j = run_turn(work, "other_session", rows)
    c("所有行的 sessionId 都是別的工作階段：不通過", rc == 1)
    rows = turn_rows()
    rows[5]["sessionId"] = "99999999-0000-0000-0000-000000000000"
    rc, j = run_turn(work, "reply_other_session", rows)
    c("只有回覆行的 sessionId 不同：不通過", rc == 1 and "sessionId" in probs(j))
    rows = turn_rows()
    del rows[5]["sessionId"]
    rc, j = run_turn(work, "reply_no_session", rows)
    c("回覆行沒有 sessionId：不通過", rc == 1)
    rows = turn_rows()
    rows[2]["sessionId"] = "99999999-0000-0000-0000-000000000000"
    rc, j = run_turn(work, "stray_session", rows)
    c("沒用到的行（attachment）帶別的 sessionId：仍不通過（最嚴格解讀）", rc == 1)
    rc, j = run_turn(work, "file_name_differs", turn_rows(), fname="aaaaaaaa-0000-0000-0000-000000000000.jsonl")
    c("檔名（去掉 .jsonl）不等於 session_id：不通過", rc == 1 and "檔名" in probs(j))

    rows = turn_rows()
    rc1, j1 = run_turn(work, "half_user", [r for i, r in enumerate(rows) if i in (0, 1, 2, 3)])
    rc2, j2 = run_turn(work, "half_assistant", [r for i, r in enumerate(rows) if i in (4, 5, 6)])
    c("兩個檔案各含一半：只有 user 的檔案不通過", rc1 == 1 and j1["user_line"] == 2 and j1["assistant_line"] is None)
    c("兩個檔案各含一半：只有 assistant 的檔案不通過", rc2 == 1 and j2["user_line"] is None)

    for stop in ("max_tokens", "tool_use", None):
        rows = turn_rows()
        rows[5]["message"]["stop_reason"] = stop
        rc, j = run_turn(work, f"stop_{stop}", rows)
        c(f"stop_reason 是 {stop!r}（不是 end_turn）：不通過", rc == 1 and j["assistant_line"] is None)

    rc, j = run_turn(work, "reply_differs", turn_rows(), ui=REPLY_UI.replace("三點", "四點"))
    c("回覆不同（一個字）：不通過，normalized_equal 為假", rc == 1 and not j["normalized_equal"] and "不同" in probs(j))
    rc, j = run_turn(work, "reply_half", turn_rows(), ui=REPLY_UI[:20] + f"代碼 {NONCE8}")
    c("送件端只有回覆的一部分：不通過（必須整段相同，不是包含）", rc == 1 and not j["normalized_equal"])
    rc, j = run_turn(work, "reply_extra", turn_rows(), ui=REPLY_UI + "\n多出來的一句")
    c("送件端多出一句：不通過", rc == 1 and not j["normalized_equal"])
    rc, j = run_turn(work, "ui_empty", turn_rows(), ui="  \n- \n")
    c("送件端回覆正規化後是空字串：不通過", rc == 1 and "空" in probs(j))

    rc, j = run_turn(work, "dup_user", mod_rows(lambda r: r.insert(3, json.loads(json.dumps(r[1])))))
    c("重複的 user 訊息（兩行）：不通過", rc == 1 and "剛好一行" in probs(j))
    rows = turn_rows()
    rows[1]["isSidechain"] = True
    rc, j = run_turn(work, "user_sidechain", rows)
    c("user 訊息是 sidechain：不算，不通過", rc == 1 and j["user_line"] is None)
    rows = turn_rows()
    rows[5]["isSidechain"] = True
    rc, j = run_turn(work, "assistant_sidechain", rows)
    c("assistant 回覆是 sidechain：不算，不通過", rc == 1 and j["assistant_line"] is None)
    rows = turn_rows()
    rows[1]["message"]["content"][0]["text"] = TASK8.replace("\n", " ").replace("，", "， ")
    rc, j = run_turn(work, "user_ws_diff", rows)
    c("user 文字只有空白差異：視為相同，通過", rc == 0)
    rows = turn_rows()
    rows[1]["message"]["content"][0]["text"] = TASK8 + "多一句"
    rc, j = run_turn(work, "user_text_differs", rows)
    c("user 文字與任務文字不同（多一句）：不通過", rc == 1 and j["user_line"] is None)
    rows = turn_rows()
    rows[1]["message"]["content"] = TASK8
    rc, j = run_turn(work, "user_str_content", rows)
    c("user 的 content 是純字串：通過", rc == 0 and j["user_line"] == 2)

    # 檔案狀態與無法解析的行
    rc, j = run_turn(work, "no_session_file", None)
    c("工作階段紀錄不存在：不通過", rc == 1 and "無法讀取" in probs(j))
    rc, j = run_turn(work, "empty_session_file", None, raw="")
    c("空檔：不通過", rc == 1 and "空檔" in probs(j))
    rc, j = run_turn(work, "no_task_file", turn_rows(), task_file=False)
    c("任務檔不存在：不通過", rc == 1)
    rc, j = run_turn(work, "no_ui_file", turn_rows(), ui_file=False)
    c("送件端回覆檔不存在：不通過", rc == 1)
    rc, j = run_turn(work, "empty_task", turn_rows(), task="")
    c("任務檔是空的：不通過", rc == 1)
    rows = turn_rows()
    bad_after = jl(rows[:5]) + "{this is not json\n" + jl(rows[5:])
    rc, j = run_turn(work, "bad_after", None, raw=bad_after)
    c("本次 user 訊息之後有無法解析的行：不通過，並記數量", rc == 1 and j["unparseable_after_user"] == 1 and "無法解析" in probs(j))
    bad_before = "{truncated\n" + jl(rows)
    rc, j = run_turn(work, "bad_before", None, raw=bad_before)
    c("本次 user 訊息之前的無法解析行：只記數量，仍通過，行號從 1 起算（user_line＝3）", rc == 0 and j["unparseable_before_user"] == 1 and j["user_line"] == 3)
    rc, j = run_turn(work, "non_object_line", None, raw=jl(rows[:5]) + "123\n" + jl(rows[5:]))
    c("本次 user 訊息之後有非物件的 JSON 行：視為無法解析，不通過", rc == 1 and j["unparseable_after_user"] == 1)
    rc, j = run_turn(work, "all_bad", None, raw="not json\nalso not\n")
    c("整份都無法解析：不通過", rc == 1)

    rc, _, _, _ = tool("check-turn", "a", "b", "c", "d")
    c("參數太少：結束碼 2", rc == 2)
    rc, _, _, _ = tool("check-turn", work / "x.jsonl", "", NONCE8, work / "t", work / "u")
    c("session_id 是空字串：結束碼 2", rc == 2)

    # 直接用第一次真實執行留下的檔案（不複製進測試資料：任務與回覆文字執行時才從該檔取出，放在暫存目錄）
    real = ROOT / ".scratch" / "b2-auto" / "lab" / "home" / ".claude" / "projects" / "-tmp-lab-work" / "4f15ed87-767b-443b-ba15-39b06c241bc6.jsonl"
    if not real.exists():
        checks.append((f"略過：真實工作階段紀錄不存在（{real.relative_to(ROOT)}），這兩筆沒有執行", True))
    else:
        rrows = [json.loads(x) for x in real.read_text(encoding="utf-8").splitlines() if x.strip()]
        user = next(r for r in rrows if r.get("type") == "user" and r.get("isSidechain") is False)
        task = "".join(b["text"] for b in user["message"]["content"] if b.get("type") == "text")
        mid = next(r["message"]["id"] for r in rrows if r.get("type") == "assistant" and r["message"].get("stop_reason") == "end_turn")
        reply = "".join(b["text"] for r in rrows if r.get("type") == "assistant" and r["message"].get("id") == mid
                        for b in r["message"]["content"] if b.get("type") == "text")
        nonce = re.search(r"B2R-\d{8}-\d{6}", task).group(0)
        d = work / "real"
        d.mkdir()
        put(d / "task.txt", task)
        put(d / "ui.txt", reply)
        rc, j, _, _ = tool("check-turn", real, real.stem, nonce, d / "task.txt", d / "ui.txt")
        c("真實檔案（第一次 R 的紀錄）：通過，user_line＝3、assistant_line＝23", rc == 0 and j["user_line"] == 3 and j["assistant_line"] == 23)
        put(d / "ui2.txt", reply + "多一句")
        rc, j, _, _ = tool("check-turn", real, real.stem, nonce, d / "task.txt", d / "ui2.txt")
        c("真實檔案：送件端回覆多一句則不通過", rc == 1)
        rc, j, _, _ = tool("check-turn", real, real.stem, nonce.replace("B2R", "B2X"), d / "task.txt", d / "ui.txt")
        c("真實檔案：代碼不在任務檔與回覆內則不通過", rc == 1)

    # @bdd-scenario: UC-1
    f_runs = sorted((ROOT / ".scratch" / "b2" / "runs").glob("F-20261209-*"))
    if not f_runs:
        checks.append(("略過（未驗證）：.scratch/b2/runs/F-20261209-* 不存在，無法重驗四筆歷史 F 回合", True))
    else:
        c("歷史 F 回合數應為 4 筆（F-20261209-*）", len(f_runs) == 4)
        for fr in f_runs:
            ev = fr / "evidence"
            res_json = json.loads((ev / "F2-ui" / "result.json").read_text(encoding="utf-8"))
            fsid = res_json["task"]["acpx_session_id"]
            fsha = res_json["task"]["task_sha256"]
            fsess = ev / "F2-session" / "attempt-1" / f"{fsid}.jsonl"
            ftask = ev / "F2.task.txt"
            freply = ev / "F2-ui" / "reply.txt"
            rc, j, _, _ = tool("check-turn", fsess, fsid, "-", ftask, freply,
                               "--match-task-file", ftask, "--task-sha256", fsha,
                               "--expected-model", "qwen3.6:35b-mlx")
            c(f"歷史 F 回合重驗（{fr.name}）：--expected-model qwen3.6:35b-mlx 通過",
              rc == 0 and j is not None and j.get("ok") is True
              and j.get("model") == "qwen3.6:35b-mlx"
              and j.get("expected_model") == "qwen3.6:35b-mlx"
              and j.get("model_check") == "ok")
    return [(dict(name="tools_v8_check_turn", rc=None), checks)]


def sc_v8_gateway():
    """R4-reply（check-gateway-reply）：依真實匯出格式辨識本次工作階段、本次回合的 assistant 回覆，全文（正規化後）相等才通過。"""
    work = fresh("tools_v8_gateway")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    KEY, OTHER = "agent:claude:acp:aaaa-bbbb", "agent:claude:acp:other"
    SID_ = RX_SID
    put(work / "ui_reply.txt", REPLY_UI)

    def ui_result(name, sk=KEY, rid=KEY):
        return put(work / f"{name}.result.json", json.dumps({"spawn": {"session_key": sk}, "task": {"acpx_record_id": rid}}))

    def cur(reply=REPLY_UI, user=TASK8, seq=1):
        return rx_turns(KEY, SID_, [(user, reply)], start=seq)

    def run(name, build, ui=work / "ui_reply.txt", result=None, key=KEY, code=NONCE8):
        root = work / name
        root.mkdir()
        build(root)
        return tool("check-gateway-reply", root, code, ui, key, result or ui_result(name + "-r"))

    def exp(rows, **kw):
        return lambda r: real_export(r / "exp", KEY, SID_, rows, **kw)

    probs = lambda j: "；".join(j["problems"]) if j else ""

    def bad(label, name, build, word, **kw):
        rc, j, _, _ = run(name, build, **kw)
        c(f"不通過：{label}（退出碼 1、problems 含「{word}」）", rc == 1 and j is not None and j["ok"] is False and word in probs(j))
        return j

    # ---- 通過 ----
    rc, j, _, _ = run("good_str", exp(cur()))
    c("通過：content 是字串，欄位完整（bundle、session_id、user_entry、assistant_entries、gateway_reply、exact_equal）",
      rc == 0 and j["ok"] and j["problems"] == [] and j["bundle"] == "exp" and j["session_id"] == SID_ and j["user_entry"] == {"entryId": "e1", "sourceSeq": 1, "line": 1}
      and j["assistant_entries"] == [{"entryId": "e2", "sourceSeq": 2, "line": 2}] and j["gateway_reply"] == REPLY_UI and j["exact_equal"] is True
      and j["normalized_equal"] is True and j["thinking_blocks"] == 0 and j["runtime_foreign_session_events"] == 0)
    rc, j, _, _ = run("good_blocks", exp(cur(reply=[{"type": "text", "text": REPLY_MD[:20]}, {"type": "text", "text": REPLY_MD[20:]}])))
    c("通過：content 是區塊清單（多個 text 區塊），gateway_reply 為相接後的原文", rc == 0 and j["gateway_reply"] == REPLY_MD and j["normalized_equal"] is True)
    rc, j, _, _ = run("good_thinking", exp(cur(reply=[{"type": "thinking", "thinking": "想一想"}, {"type": "text", "text": REPLY_MD}, {"type": "thinking", "thinking": "再想"}])))
    c("通過：含 thinking 區塊（略過、thinking_blocks＝2，回覆不含思考文字）", rc == 0 and j["thinking_blocks"] == 2 and "想一想" not in j["gateway_reply"])
    rc, j, _, _ = run("good_markdown", exp(cur(reply=REPLY_MD)))
    c("通過：Gateway 原文帶 Markdown 符號、送件端沒有（exact_equal＝false、normalized_equal＝true）", rc == 0 and j["exact_equal"] is False and j["normalized_equal"] is True and j["gateway_reply"] == REPLY_MD)
    prev = rx_turns(KEY, SID_, [("早安，今天幾點開會？", "上一回合的舊回覆。")])
    rows5 = [rx_row("session.started", 1, KEY, SID_, source="runtime"), rx_row("model.completed", 2, KEY, "other-sid", source="runtime", data={"assistantTexts": ["別人的回覆"]})] + \
        [dict(r, sourceSeq=r["sourceSeq"], seq=r["seq"] + 2) for r in prev] + cur(seq=3)
    rc, j, _, _ = run("good_prev_runtime", exp(rows5))
    c("通過：匯出內有前一回合與 runtime 事件（含別的 sessionId），仍辨識本次回合；runtime_foreign_session_events＝1",
      rc == 0 and j["user_entry"]["sourceSeq"] == 3 and j["assistant_entries"][0]["sourceSeq"] == 4 and j["runtime_foreign_session_events"] == 1 and "舊回覆" not in j["gateway_reply"])
    two = cur(reply=REPLY_UI[:15])
    two.append(rx_row("assistant.message", 3, KEY, SID_, {"role": "assistant", "content": REPLY_UI[15:]}))
    rc, j, _, _ = run("good_two_assistant", exp(two))
    c("通過：同一回合兩則 assistant 訊息依 sourceSeq 相接後與送件端相等", rc == 0 and len(j["assistant_entries"]) == 2 and j["gateway_reply"] == REPLY_UI)
    shuffled = cur()
    shuffled.reverse()
    rc, j, _, _ = run("good_unordered", exp(shuffled))
    c("通過：事件在檔案內的順序不影響（依 sourceSeq 排序）", rc == 0)

    # ---- 審查方反例原樣 ----
    rv = ROOT / ".scratch" / "b2-review-v8"
    for case in ("assistant_extra", "user_only"):
        rc, j, _, _ = tool("check-gateway-reply", rv / case, "B2R-review-v8", rv / "reply.txt", "agent:claude:acp:review", rv / "ui.json")
        c(f"審查方反例 {case} 原樣輸入：不通過（退出碼 1、有 problems）", rc == 1 and j is not None and j["ok"] is False and bool(j["problems"]))

    # ---- 同型反例（真實格式）----
    j = bad("assistant 回覆比送件端多一句", "extra_sentence", exp(cur(reply=REPLY_UI + "\n另外，會議已取消。")), "全文不同")
    c("  多一句：gateway_reply 含多出的那句、normalized_equal＝false", j["gateway_reply"].endswith("另外，會議已取消。") and j["normalized_equal"] is False)
    rows = cur(reply="完全不同的回覆", user=REPLY_UI)   # user 訊息的文字就是送件端回覆（含代碼），assistant 是別的文字
    j = bad("只有 user 訊息含送件端回覆文字（assistant 是別的文字）", "user_only_real", exp(rows), "全文不同")
    c("  只有 user 含回覆：gateway_reply 是 assistant 的文字", j["gateway_reply"] == "完全不同的回覆")
    bad("assistant 回覆比送件端少一段", "reply_shorter", exp(cur(reply=REPLY_UI.split("\n", 1)[1])), "全文不同")

    # ---- 工作階段不符 ----
    bad("manifest 的 sessionKey 不同", "mf_key", exp(cur(), manifest={"sessionKey": OTHER}), "manifest.json：sessionKey")
    bad("manifest 沒有 sessionKey", "mf_nokey", exp(cur(), manifest={"sessionKey": RX_DEL}), "沒有 sessionKey")
    r2 = cur()
    r2[1]["sessionKey"] = OTHER
    bad("逐字紀錄事件的 sessionKey 不同", "ev_key", exp(r2), "sessionId 或 sessionKey")
    r3 = cur()
    r3[0]["sessionId"] = "dddddddd-0000-4000-8000-000000000002"
    bad("逐字紀錄事件的 sessionId 與 manifest 不同", "ev_sid", exp(r3), "sessionId 或 sessionKey")
    bad("傳入的 session_key 與匯出不同（result.json 也跟著用該 key）", "arg_key", exp(cur()), "manifest.json：sessionKey", key=OTHER, result=ui_result("arg_key-r2", sk=OTHER, rid=OTHER))

    # ---- 回合辨識 ----
    old = rx_turns(KEY, SID_, [("早安，今天幾點開會？", "下午三點整開會。")])
    j = bad("送件端回覆等於另一個回合的 assistant 回覆", "other_turn", exp(old + cur(seq=3)), "全文不同", ui=put(work / "ui_old.txt", "下午三點整開會。"))
    c("  另一個回合：Gateway 回覆是本次回合的、不是舊回合的", j["gateway_reply"] == REPLY_UI)
    bad("含代碼的 user 訊息有兩則", "two_users", exp(cur() + cur(seq=3)), "剛好一則")
    rows = [rx_row("session.started", 1, KEY, SID_, source="runtime", data={"note": NONCE8}), rx_row("user.message", 2, KEY, SID_, {"role": "user", "content": "沒有代碼的問題"}),
            rx_row("assistant.message", 3, KEY, SID_, {"role": "assistant", "content": REPLY_UI})]
    bad("沒有含代碼的 user 訊息（代碼只在 assistant 與 runtime 事件）", "no_user_code", exp(rows), "剛好一則")
    rows = cur()[:1] + [rx_row("user.message", 2, KEY, SID_, {"role": "user", "content": "下一個問題"}), rx_row("assistant.message", 3, KEY, SID_, {"role": "assistant", "content": REPLY_UI})]
    bad("本次回合沒有 assistant 訊息（assistant 在下一則 user 之後）", "no_assistant", exp(rows), "沒有 assistant.message")
    rows = cur() + [rx_row("assistant.message", 3, KEY, SID_, {"role": "assistant", "content": "多出來的另一則回覆"})]
    bad("同一回合有第二則 assistant 訊息帶額外文字", "second_assistant", exp(rows), "全文不同")

    # ---- 無法辨識的格式 ----
    bad("manifest 是 {}", "mf_empty", exp(cur(), manifest="{}"), "traceSchema")
    bad("manifest 的 traceSchema 不對", "mf_schema", exp(cur(), manifest={"traceSchema": "other"}), "traceSchema")
    bad("manifest 的 schemaVersion 是 2", "mf_v2", exp(cur(), manifest={"schemaVersion": 2}), "schemaVersion")
    bad("manifest 的 schemaVersion 是 true", "mf_vtrue", exp(cur(), manifest={"schemaVersion": True}), "schemaVersion")
    bad("manifest 的 sessionId 是空字串", "mf_nosid", exp(cur(), manifest={"sessionId": ""}), "sessionId")
    bad("manifest 不是物件", "mf_list", exp(cur(), manifest="[1]"), "不是 JSON 物件")
    bad("manifest 無法解析", "mf_bad", exp(cur(), manifest="{not json"), "無法讀取或解析")
    bad("沒有 events.jsonl", "no_events", exp(None), "events.jsonl 無法讀取")
    rows = cur()
    rows.insert(1, "{broken ")
    j = bad("events.jsonl 有一行不是 JSON", "line_bad", exp(rows), "行號：2")
    r4 = cur()
    del r4[0]["traceSchema"]
    bad("事件缺 traceSchema", "ev_noschema", exp(r4), "行號：1")
    r4 = cur()
    r4[1]["schemaVersion"] = True
    bad("事件的 schemaVersion 是 true", "ev_vtrue", exp(r4), "行號：2")
    r4 = cur()
    r4[1]["source"] = "unknown"
    bad("事件的 source 不是已知值", "ev_source", exp(r4), "行號：2")
    r4 = cur()
    r4[1]["type"] = 5
    bad("事件的 type 不是字串", "ev_type", exp(r4), "行號：2")
    r4 = cur()
    r4[1]["sourceSeq"] = 1
    bad("sourceSeq 重複", "seq_dup", exp(r4), "有重複")
    r4 = cur()
    r4[1]["sourceSeq"] = "2"
    bad("sourceSeq 不是整數（字串）", "seq_str", exp(r4), "sourceSeq 不是整數")
    r4 = cur()
    r4[1]["sourceSeq"] = True
    bad("sourceSeq 是 true", "seq_true", exp(r4), "sourceSeq 不是整數")
    r4 = cur()
    r4[0]["data"]["message"]["role"] = "assistant"
    bad("user.message 的 role 不是 user", "role_user", exp(r4), "role 不符")
    r4 = cur()
    r4[1]["data"]["message"]["role"] = "user"
    bad("assistant.message 的 role 不是 assistant", "role_asst", exp(r4), "role 不符")
    bad("assistant 的 content 含 toolCall 區塊", "toolcall", exp(cur(reply=[{"type": "text", "text": REPLY_UI}, {"type": "toolCall", "id": "t1", "name": "x", "arguments": {}}])), "toolCall")
    bad("assistant 的 content 是數字", "content_num", exp(cur(reply=123)), "content 不是字串或區塊清單")
    bad("assistant 的 text 區塊 text 不是字串", "text_notstr", exp(cur(reply=[{"type": "text", "text": 5}])), "text 不是字串")
    bad("assistant 的區塊不是物件", "block_notobj", exp(cur(reply=["文字"])), "不是含字串 type 的物件")

    # ---- 匯出份數與檔案位置 ----
    def two_bundles(r):
        real_export(r / "expA", KEY, SID_, cur())
        real_export(r / "expB", KEY, SID_, cur())
    bad("兩份都是本次工作階段的匯出", "two_bundles", two_bundles, "剛好一個")
    def nested(r):
        real_export(r / "outer", KEY, SID_, cur())
        real_export(r / "outer" / "inner", KEY, SID_, cur())
    bad("巢狀匯出（外層與內層各一份）", "nested_bundles", nested, "剛好一個")
    rc, j, _, _ = run("nested_dir", lambda r: real_export(r / "outer" / "exp", KEY, SID_, cur()))
    c("單一份匯出放在較深的目錄：通過，bundle 是相對路徑", rc == 0 and j["bundle"] == "outer/exp")
    bad("回覆只在純文字檔（匯出內只有 user 訊息）", "reply_in_txt", exp(cur()[:1], files={"reply.txt": REPLY_UI}), "沒有 assistant.message")
    def events_elsewhere(r):
        real_export(r / "exp", KEY, SID_, None)
        put(r / "exp" / "sub" / "events.jsonl", jl(cur()))
    bad("events.jsonl 不在 manifest.json 同一層", "events_subdir", events_elsewhere, "events.jsonl 無法讀取")

    # ---- 既有檢查保留 ----
    rc, j, _, _ = run("manifest_missing", lambda r: put(r / "exp" / "events.jsonl", jl(cur())))
    c("沒有 manifest.json：不通過", rc == 1 and "沒有 manifest.json" in probs(j))
    rc, j, _, _ = run("root_missing", lambda r: shutil.rmtree(r))
    c("匯出根目錄不存在：不通過", rc == 1 and "匯出根目錄不存在" in probs(j))
    rc, j, _, _ = run("key_spawn", exp(cur()), result=ui_result("ks", sk=OTHER))
    c("result.json 的 spawn.session_key 不同：不通過", rc == 1 and "spawn.session_key" in probs(j))
    rc, j, _, _ = run("key_record", exp(cur()), result=ui_result("kr", rid=OTHER))
    c("result.json 的 task.acpx_record_id 不同：不通過", rc == 1 and "acpx_record_id" in probs(j) and "spawn.session_key" not in probs(j))
    rc, j, _, _ = run("result_missing", exp(cur()), result=work / "nope.json")
    c("result.json 不存在：不通過", rc == 1 and "result.json 無法讀取" in probs(j))
    rc, j, _, _ = run("result_bad", exp(cur()), result=put(work / "bad.json", "{x"))
    c("result.json 無法解析：不通過", rc == 1 and "result.json 無法讀取" in probs(j))
    rc, j, _, _ = run("result_noobj", exp(cur()), result=put(work / "arr.json", "[]"))
    c("result.json 不是物件：不通過", rc == 1 and "不是 JSON 物件" in probs(j))
    rc, j, _, _ = run("ui_empty", exp(cur()), ui=put(work / "empty_ui.txt", " \n- \n"))
    c("送件端回覆正規化後是空字串：不通過", rc == 1 and "送件端回覆是空的" in probs(j))
    rc, j, _, _ = run("ui_missing", exp(cur()), ui=work / "nope.txt")
    c("送件端回覆檔不存在：不通過", rc == 1 and "送件端回覆檔無法讀取" in probs(j))
    rc, _, _, _ = tool("check-gateway-reply", work, NONCE8, work / "ui_reply.txt", KEY)
    c("參數太少：結束碼 2", rc == 2)
    rc, _, _, _ = tool("check-gateway-reply", work, "", work / "ui_reply.txt", KEY, work / "x.json")
    c("代碼是空的：結束碼 2", rc == 2)
    return [(dict(name="tools_v8_gateway", rc=None), checks)]


def sc_v8_scan_token():
    work = fresh("tools_v8_scan_token")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    token = "tok-0123456789abcdef0123456789abcdef"
    tf = put(work / "token", token + "\n")
    tree = work / "tree"
    put(tree / "a.txt", f"前後文字 {token} 後面")
    (tree / "sub").mkdir()
    (tree / "sub" / "shot.png").write_bytes(b"\x89PNG\xff\xfe\x00" + token.encode() + b"\x00\xff")
    put(tree / "sub" / "clean.txt", "沒有 token")
    put(tree / "near.txt", token[:-1] + "X")
    rc, j, _, _ = tool("scan-token", tf, tree)
    got = sorted(pathlib.Path(h).name for h in (j or {}).get("hits", []))
    c("目錄遞迴：文字檔與二進位檔都命中，結束碼 3", rc == 3 and got == ["a.txt", "shot.png"])
    c("scanned 是檔案數（4）", j["scanned"] == 4)
    c("缺最後一個字元的近似字串不算命中", "near.txt" not in got)
    clean = work / "clean"
    put(clean / "x.txt", "乾淨")
    (clean / "d").mkdir()
    (clean / "d" / "y.bin").write_bytes(b"\xff\xfe")
    rc, j, _, _ = tool("scan-token", tf, clean)
    c("沒有命中：結束碼 0、hits 為空、scanned 為 2", rc == 0 and j["hits"] == [] and j["scanned"] == 2)
    rc, j, _, _ = tool("scan-token", tf, tree / "a.txt", clean)
    c("多個路徑（檔案與目錄）：只列出命中的那個檔案", rc == 3 and [pathlib.Path(h).name for h in j["hits"]] == ["a.txt"] and j["scanned"] == 3)
    rc, j, _, _ = tool("scan-token", tf, tree / "nope", clean)
    c("部分路徑不存在：仍掃描存在的並在 missing 列出", rc == 0 and len(j["missing"]) == 1 and j["scanned"] == 2)
    rc, _, _, _ = tool("scan-token", tf, work / "nope1", work / "nope2")
    c("路徑都不存在：結束碼 2", rc == 2)
    for label, body in (("空", ""), ("只有空白", "  \n"), ("15 位元組", "x" * 15)):
        rc, _, _, _ = tool("scan-token", put(work / "short", body), tree)
        c(f"token 檔{label}（少於 16 位元組）：結束碼 2", rc == 2)
    rc, _, _, _ = tool("scan-token", put(work / "ok16", "y" * 16), clean)
    c("token 剛好 16 位元組：可以掃描", rc == 0)
    rc, _, _, _ = tool("scan-token", work / "no-token-file", tree)
    c("token 檔不存在：結束碼 2", rc == 2)
    before = {str(p): p.read_bytes() for p in tree.rglob("*") if p.is_file()}
    tool("scan-token", tf, tree)
    c("唯讀：掃描後檔案內容完全不變", before == {str(p): p.read_bytes() for p in tree.rglob("*") if p.is_file()})
    rc, _, _, _ = tool("scan-token", tf)
    c("沒有路徑：結束碼 2", rc == 2)
    return [(dict(name="tools_v8_scan_token", rc=None), checks)]


FILES5 = ["b2.sh", "b2_tools.py", "清理保護最小測試/b2_cleanup_lib.zsh", "ui-driver/b2_ui_driver.mjs", "ui-driver/package-lock.json"]


def mk_plan(work):
    plan = work / "plan"
    for rel in FILES5:
        put(plan / rel, f"synthetic content of {rel}\n")
    pw = plan / "ui-driver" / "node_modules" / "playwright-core"
    put(pw / "package.json", json.dumps({"name": "playwright-core", "version": "1.65.2"}))
    put(pw / "lib" / "a.js", "a")
    put(pw / "lib" / "b.js", "b")
    os.symlink("a.js", pw / "lib" / "link.js")
    put(work / "model.manifest", '{"layers":[1]}')
    return plan


def mk_bin(path, body):
    put(path, "#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


def fp_args(work, plan, node=None, chrome=None, manifest=None, image="img:1", model="qwen:35b", ollama="0.9.9"):
    return [plan, node or work / "bin" / "node", chrome or work / "bin" / "chrome", manifest or work / "model.manifest", image, model, ollama]


def indep_tree_hash(root):
    ents = []
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, root)
            if os.path.islink(p):
                ents.append((rel, hashlib.sha256(os.readlink(p).encode()).hexdigest()))
            elif os.path.isfile(p):
                ents.append((rel, hashlib.sha256(open(p, "rb").read()).hexdigest()))
    h = hashlib.sha256()
    for rel, d in sorted(ents):
        h.update(f"{rel}\0{d}\n".encode())
    return h.hexdigest()


def sc_v8_env_fingerprint():
    work = fresh("tools_v8_env_fingerprint")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    plan = mk_plan(work)
    mk_bin(work / "bin" / "node", "echo v26.13.1")
    mk_bin(work / "bin" / "chrome", 'echo "Google Chrome 158.0.8127.108 "')
    rc, j, out, _ = tool("env-fingerprint", *fp_args(work, plan))
    c("成功：結束碼 0，標準輸出只有一行 JSON", rc == 0 and j is not None and len(out.strip().splitlines()) == 1)
    pw = plan / "ui-driver" / "node_modules" / "playwright-core"
    c("files 是五個檔案（相對路徑為鍵）的 SHA-256", j["files"] == {r: hashlib.sha256((plan / r).read_bytes()).hexdigest() for r in FILES5})
    e = j["environment"]
    c("environment：node、chrome 版本號、playwright_core、image、model、ollama", e["node"] == "v26.13.1" and e["chrome"] == "158.0.8127.108"
      and e["playwright_core"] == "1.65.2" and e["image"] == "img:1" and e["model"] == "qwen:35b" and e["ollama"] == "0.9.9")
    c("playwright_core_tree_sha256 等於獨立算出的目錄雜湊（含符號連結以目標字串計）", e["playwright_core_tree_sha256"] == indep_tree_hash(pw))
    c("model_manifest_sha256", e["model_manifest_sha256"] == hashlib.sha256((work / "model.manifest").read_bytes()).hexdigest())
    want = hashlib.sha256(json.dumps({"files": j["files"], "environment": e}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()[:16]
    c("env_id 是排序鍵、無多餘空白之 JSON 的 SHA-256 前 16 個十六進位字元", j["env_id"] == want and len(want) == 16)
    rc, j2, _, _ = tool("env-fingerprint", *fp_args(work, plan))
    c("同樣輸入再算一次：env_id 相同", j2["env_id"] == j["env_id"])

    def changed(label, mutate, restore, **kw):
        mutate()
        rc2, k, _, _ = tool("env-fingerprint", *fp_args(work, plan, **kw))
        restore()
        c(f"改動{label}後 env_id 改變", rc2 == 0 and k["env_id"] != j["env_id"])
    for rel in FILES5:
        orig = (plan / rel).read_bytes()
        changed(f" {rel}", lambda rel=rel: (plan / rel).write_bytes(b"changed"), lambda rel=rel, orig=orig: (plan / rel).write_bytes(orig))
    changed(" playwright-core 內一個檔案", lambda: (pw / "lib" / "b.js").write_text("B"), lambda: (pw / "lib" / "b.js").write_text("b"))
    changed(" playwright-core 內新增一個檔案", lambda: (pw / "lib" / "new.js").write_text("n"), lambda: (pw / "lib" / "new.js").unlink())
    def relink():
        (pw / "lib" / "link.js").unlink()
        os.symlink("b.js", pw / "lib" / "link.js")
    def unlink_back():
        (pw / "lib" / "link.js").unlink()
        os.symlink("a.js", pw / "lib" / "link.js")
    changed(" playwright-core 內符號連結的目標", relink, unlink_back)
    changed(" playwright-core 的 package.json 版本", lambda: (pw / "package.json").write_text(json.dumps({"version": "1.65.3"})),
            lambda: (pw / "package.json").write_text(json.dumps({"name": "playwright-core", "version": "1.65.2"})))
    changed(" model manifest", lambda: (work / "model.manifest").write_text("x"), lambda: (work / "model.manifest").write_text('{"layers":[1]}'))
    changed(" Chrome 版本", lambda: mk_bin(work / "bin" / "chrome", 'echo "Google Chrome 158.0.8127.109"'),
            lambda: mk_bin(work / "bin" / "chrome", 'echo "Google Chrome 158.0.8127.108 "'))
    changed(" Node 版本", lambda: mk_bin(work / "bin" / "node", "echo v26.13.2"), lambda: mk_bin(work / "bin" / "node", "echo v26.13.1"))
    for label, kw in (("image", {"image": "img:2"}), ("model", {"model": "qwen:36b"}), ("ollama 版本", {"ollama": "0.9.10"})):
        rc2, k, _, _ = tool("env-fingerprint", *fp_args(work, plan, **kw))
        c(f"改動{label}參數後 env_id 改變", rc2 == 0 and k["env_id"] != j["env_id"])

    def fails(label, mutate, restore=lambda: None, **kw):
        mutate()
        rc2, _, out2, err = tool("env-fingerprint", *fp_args(work, plan, **kw))
        restore()
        c(f"{label}：結束碼 1、標準錯誤有說明、標準輸出沒有 JSON", rc2 == 1 and err.strip() != "" and out2.strip() == "")
    fails("node 指令不存在", lambda: None, node=work / "bin" / "no-node")
    fails("node 指令以非 0 結束", lambda: mk_bin(work / "bin" / "bad-node", "exit 3"), node=work / "bin" / "bad-node")
    fails("Chrome 的輸出沒有版本號", lambda: mk_bin(work / "bin" / "chrome2", "echo hello"), chrome=work / "bin" / "chrome2")
    fails("Chrome 指令以非 0 結束", lambda: mk_bin(work / "bin" / "chrome3", "echo 'Chrome 1.2.3.4'; exit 1"), chrome=work / "bin" / "chrome3")
    fails("model manifest 不存在", lambda: None, manifest=work / "no.manifest")
    fails("plan_dir 內缺一個必要檔案", lambda: (plan / "b2.sh").rename(plan / "b2.sh.bak"), lambda: (plan / "b2.sh.bak").rename(plan / "b2.sh"))
    fails("playwright-core 的 package.json 不存在", lambda: (pw / "package.json").rename(pw / "p.bak"), lambda: (pw / "p.bak").rename(pw / "package.json"))
    fails("package.json 沒有 version", lambda: (pw / "package.json").write_text("{}"),
          lambda: (pw / "package.json").write_text(json.dumps({"name": "playwright-core", "version": "1.65.2"})))
    t0 = time.time()
    fails("外部指令逾時（20 秒）", lambda: mk_bin(work / "bin" / "slow-node", "exec sleep 40"), node=work / "bin" / "slow-node")
    dt = time.time() - t0
    c(f"逾時約在 20 秒（實測 {dt:.1f} 秒）", 18 <= dt <= 30)
    rc2, _, _, _ = tool("env-fingerprint", *fp_args(work, plan)[:-1])
    c("參數太少：結束碼 2", rc2 == 2)
    return [(dict(name="tools_v8_env_fingerprint", rc=None), checks)]


def mk_env(work, name="env", chrome_version="158.0.8127.108", tweak=None):
    """產生 env.json（用 env-fingerprint 的真實輸出）。回傳路徑。"""
    plan = work / "plan"
    if not plan.exists():
        mk_plan(work)
        mk_bin(work / "bin" / "node", "echo v26.13.1")
    mk_bin(work / "bin" / f"chrome-{chrome_version}", f'echo "Google Chrome {chrome_version}"')
    if tweak:
        tweak(plan)
    rc, _, out, err = tool("env-fingerprint", *fp_args(work, plan, chrome=work / "bin" / f"chrome-{chrome_version}"))
    assert rc == 0, err
    return put(work / f"{name}.json", out)


NOW_FN = lambda delta: (datetime.datetime.now(datetime.timezone.utc).astimezone() + datetime.timedelta(minutes=delta)).isoformat(timespec="seconds")
DEL = object()


def mk_auth(work, env_path, name="auth", **over):
    rc, draft, _, _ = tool("auth-draft", env_path)
    assert rc == 0
    draft.update(batch_id="batch-1", approval_text="核准原文（合成）", approved_by="tester", approved_at=NOW_FN(-120),
                 valid_from=NOW_FN(-60), valid_until=NOW_FN(60), max_runs=3, executor="agent", stop_conditions=["清理失敗"])
    for k, v in over.items():
        if v is DEL:
            draft.pop(k, None)
        else:
            draft[k] = v
    return put(work / f"{name}.json", json.dumps(draft, ensure_ascii=False))


def a_check(auth, env, batches, run_id="run-1", executor="agent"):
    rc, j, _, err = tool("auth-check", auth, env, batches, run_id, executor)
    return rc, j


def a_close(batches, batch, run, orig=0, final=0, cf=0, ui=0, summary=None):
    rc, j, _, err = tool("auth-close", batches, batch, run, orig, final, cf, ui, summary or "-no-summary-")
    return rc, j


def put_summary(work, verdict="通過（仍須交使用者審查，不會自動進入 F）"):
    return put(work / "summary.json", json.dumps({"R 整體": verdict}, ensure_ascii=False))


def sc_v8_auth():
    work = fresh("tools_v8_auth")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    env = mk_env(work)
    summ = put_summary(work)
    src = TOOLS.read_text(encoding="utf-8")
    c("b2_tools.py 沒有讀取環境變數（沒有可覆寫時間或跳過檢查的開關）", not re.search(r"os\.environ|getenv|environ\[", src))

    rc, d, out, _ = tool("auth-draft", env)
    envj = json.loads(env.read_text())
    c("auth-draft：欄位齊全、核准欄位留空、files 與 environment 取自 env.json", rc == 0 and len(out.strip().splitlines()) == 1 and d["files"] == envj["files"]
      and d["environment"] == envj["environment"] and d["batch_id"] == "" and d["approval_text"] == "" and d["max_runs"] == 0 and d["stop_conditions"] == []
      and set(d) == {"batch_id", "approval_text", "approved_by", "approved_at", "valid_from", "valid_until", "max_runs", "executor", "stop_conditions", "files", "environment"})
    rc, _, _, _ = tool("auth-draft", work / "nope.json")
    c("auth-draft：env.json 不存在則結束碼 1", rc == 1)
    tampered = put(work / "env-tampered.json", json.dumps(dict(envj, env_id="0" * 16)))
    rc, _, _, _ = tool("auth-draft", tampered)
    c("auth-draft：env_id 與內容不符則結束碼 1", rc == 1)

    # 通過並連續開始到次數用完
    batches = work / "ok-batches"
    auth = mk_auth(work, env)
    ledger = batches / "batch-1" / "ledger.jsonl"
    asha = hashlib.sha256(auth.read_bytes()).hexdigest()
    for i in (1, 2, 3):
        rc, j = a_check(auth, env, batches, f"run-{i}")
        c(f"第 {i} 次 auth-check 通過，seq＝{i}", rc == 0 and j["ok"] and j["seq"] == i and j["problems"] == [] and j["batch_id"] == "batch-1")
        if i == 1:
            c("通過的輸出欄位：max_runs、auth_sha256、env_id、valid_until、ledger", j["max_runs"] == 3 and j["auth_sha256"] == asha and j["env_id"] == envj["env_id"]
              and j["valid_until"] == json.loads(auth.read_text())["valid_until"] and j["ledger"] == str(ledger))
        rec = [json.loads(x) for x in ledger.read_text().splitlines()][-1]
        c(f"第 {i} 次的開始紀錄欄位", rec["event"] == "start" and rec["run_id"] == f"run-{i}" and rec["auth_sha256"] == asha and rec["env_id"] == envj["env_id"]
          and rec["executor"] == "agent" and rec["seq"] == i and datetime.datetime.fromisoformat(rec["at"]).tzinfo is not None
          and set(rec) == {"event", "run_id", "at", "auth_sha256", "env_id", "executor", "seq"})
        if i == 2:
            rc, j = a_check(auth, env, batches, "run-x")
            c("第 2 次開始、尚未結束時再開始：不通過（前一次沒有結束紀錄）", rc == 1 and any("沒有結束紀錄" in p for p in j["problems"]))
        rc, j = a_close(batches, "batch-1", f"run-{i}", summary=summ)
        c(f"第 {i} 次 auth-close 成功", rc == 0 and j["event"] == "end")
    before = ledger.read_bytes()
    rc, j = a_check(auth, env, batches, "run-4")
    c("次數用完後第 4 次：不通過，帳冊沒有變動", rc == 1 and any("max_runs" in p for p in j["problems"]) and ledger.read_bytes() == before)

    # 單一原因的拒絕：每筆用全新的批次目錄，拒絕後不得留下任何帳冊
    def reject(label, auth_over=None, env2=None, executor="agent", expect="", name=None):
        name = name or re.sub(r"\W+", "_", label)[:40]
        b = work / f"b-{name}"
        a = mk_auth(work, env, name=f"a-{name}", **(auth_over or {}))
        rc, j = a_check(a, env2 or env, b, "run-1", executor)
        text = "；".join((j or {}).get("problems", []))
        c(f"拒絕：{label}（結束碼 1、有說明「{expect}」、沒有建立帳冊）", rc == 1 and j["ok"] is False and expect in text and not b.exists())
        return j

    reject("有效期間已過（valid_until 在過去）", dict(valid_from=NOW_FN(-120), valid_until=NOW_FN(-1)), expect="已超過有效期間")
    reject("有效期間尚未開始", dict(valid_from=NOW_FN(60), valid_until=NOW_FN(120)), expect="尚未到有效期間")
    reject("valid_from 等於 valid_until", dict(valid_from=NOW_FN(-1), valid_until=NOW_FN(-1)), expect="不早於")
    reject("valid_from 晚於 valid_until", dict(valid_from=NOW_FN(10), valid_until=NOW_FN(-10)), expect="不早於")
    reject("valid_from 沒有時區", dict(valid_from="2020-01-01T00:00:00"), expect="沒有時區")
    reject("valid_until 沒有時區", dict(valid_until="2099-01-01T00:00:00"), expect="沒有時區")
    reject("valid_until 不是時間", dict(valid_until="明天"), expect="ISO 8601")
    reject("執行者不同（B2_EXECUTOR 宣告 user，授權檔是 agent）", executor="user", expect="執行者")
    wrong_file = json.loads(json.dumps(envj["files"]))
    wrong_file["b2.sh"] = "0" * 64
    reject("files 的 b2.sh 雜湊不符", dict(files=wrong_file), expect="files.b2.sh")
    env_edit = mk_env(work, name="env-edit", tweak=lambda p: (p / "ui-driver" / "b2_ui_driver.mjs").write_text("edited"))
    reject("實際檔案被改動（目前的 env.json 雜湊與授權不同）", env2=env_edit, expect="files.ui-driver/b2_ui_driver.mjs")
    (work / "plan" / "ui-driver" / "b2_ui_driver.mjs").write_text(f"synthetic content of ui-driver/b2_ui_driver.mjs\n")
    env_chrome = mk_env(work, name="env-chrome", chrome_version="158.0.8127.200")
    reject("Chrome 版本不同", env2=env_chrome, expect="environment.chrome")
    wrong_env = json.loads(json.dumps(envj["environment"]))
    wrong_env["model"] = "other-model"
    reject("environment 的 model 與目前不同", dict(environment=wrong_env), expect="environment.model")
    reject("授權檔的 files 少一個鍵", dict(files={k: v for k, v in envj["files"].items() if k != "b2_tools.py"}), expect="files 必須剛好含")
    reject("environment 多一個鍵", dict(environment=dict(envj["environment"], extra="x")), expect="environment 必須剛好含")
    for k in ("batch_id", "approval_text", "approved_by", "approved_at", "valid_from", "valid_until", "max_runs", "executor", "stop_conditions", "files", "environment"):
        reject(f"缺欄位 {k}", {k: DEL}, expect=f"缺少欄位 {k}", name=f"missing_{k}")
    for label, over, expect in (
            ("max_runs 是字串", dict(max_runs="3"), "max_runs"), ("max_runs 是 0", dict(max_runs=0), "max_runs"), ("max_runs 是負數", dict(max_runs=-1), "max_runs"),
            ("max_runs 是布林", dict(max_runs=True), "max_runs"), ("max_runs 是小數", dict(max_runs=1.5), "max_runs"),
            ("stop_conditions 是空清單", dict(stop_conditions=[]), "stop_conditions"), ("stop_conditions 是字串", dict(stop_conditions="停"), "stop_conditions"),
            ("stop_conditions 含空字串", dict(stop_conditions=[""]), "stop_conditions"),
            ("executor 是數字", dict(executor=5), "executor"), ("executor 是空字串", dict(executor=""), "executor"),
            ("approval_text 是空字串（草稿未填）", dict(approval_text=""), "approval_text"), ("approved_by 不是字串", dict(approved_by=["a"]), "approved_by"),
            ("approved_at 沒有時區", dict(approved_at="2026-12-05T08:55:00"), "approved_at"),
            ("files 不是物件", dict(files=[]), "files"), ("environment 不是物件", dict(environment="x"), "environment")):
        reject(label, over, expect=expect)
    for bid in ("../evil", "a b", "..", ".", "", 5, "a/b"):
        reject(f"batch_id 不合法：{bid!r}", dict(batch_id=bid), expect="batch_id", name=f"bid_{abs(hash(str(bid)))}")
    c("batch_id 含 .. 時沒有在批次目錄之外建立任何東西", not (work / "evil").exists())
    rc, j = a_check(work / "no-auth.json", env, work / "b-noauth")
    c("授權檔不存在：不通過", rc == 1 and any("授權檔" in p for p in j["problems"]))
    rc, j = a_check(put(work / "auth-bad.json", "{x"), env, work / "b-badauth")
    c("授權檔無法解析：不通過", rc == 1)
    rc, j = a_check(put(work / "auth-arr.json", "[]"), env, work / "b-arrauth")
    c("授權檔不是物件：不通過", rc == 1)
    rc, j = a_check(mk_auth(work, env, name="a-envmissing"), work / "no-env.json", work / "b-noenv")
    c("env.json 不存在：不通過", rc == 1 and any("env.json" in p for p in j["problems"]))
    rc, j = a_check(mk_auth(work, env, name="a-envtamper"), tampered, work / "b-envtamper")
    c("env.json 的 env_id 被改：不通過", rc == 1 and any("env_id" in p for p in j["problems"]))
    for rid in ("", "a b", "../x", ".."):
        rc, j = a_check(mk_auth(work, env, name="a-rid"), env, work / "b-rid", rid)
        c(f"run_id 不合法 {rid!r}：不通過", rc == 1 and not (work / "b-rid").exists())

    # 一次列出全部的問題，而不是只有第一個
    multi = mk_auth(work, env, name="a-multi", max_runs="3", executor="user", valid_until=NOW_FN(-5))
    rc, j = a_check(multi, env_chrome, work / "b-multi", "run-1", "agent")
    text = "；".join(j["problems"])
    c("多個問題同時存在：全部列出（max_runs、執行者、期間、Chrome 版本）", rc == 1 and len(j["problems"]) >= 4 and "max_runs" in text and "執行者" in text
      and "已超過有效期間" in text and "environment.chrome" in text)

    # 帳冊相關的拒絕
    def after(label, setup, expect, name, run2="run-2", **over):
        b = work / f"l-{name}"
        a = mk_auth(work, env, name=f"la-{name}", batch_id=f"batch-{name}", **over)
        rc, j = a_check(a, env, b, "run-1")
        assert rc == 0, j
        setup(b, a)
        led = b / f"batch-{name}" / "ledger.jsonl"
        before = led.read_bytes()
        rc, j = a_check(a, env, b, run2)
        c(f"拒絕：{label}（結束碼 1、說明含「{expect}」、帳冊沒變）", rc == 1 and expect in "；".join(j["problems"]) and led.read_bytes() == before)
    S = summ
    after("前一次沒有結束紀錄", lambda b, a: None, "沒有結束紀錄", "noend")
    after("前一次清理失敗", lambda b, a: a_close(b, "batch-cleanfail", "run-1", cf=1, summary=S), "清理失敗", "cleanfail")
    after("前一次被中止（130）", lambda b, a: a_close(b, "batch-int", "run-1", orig=130, final=130, summary=S), "130", "int")
    after("前一次看門狗逾時（143）", lambda b, a: a_close(b, "batch-term", "run-1", orig=143, final=143, summary=S), "143", "term")
    after("前一次瀏覽器程式以 41 結束", lambda b, a: a_close(b, "batch-ui41", "run-1", orig=1, final=1, ui=41, summary=S), "41", "ui41")
    after("前一次的 summary.json 無法讀取", lambda b, a: a_close(b, "batch-nosum", "run-1", summary=work / "nope.json"), "summary.json", "nosum")
    after("次數用完（max_runs 為 1）", lambda b, a: a_close(b, "batch-full", "run-1", summary=S), "max_runs", "full", max_runs=1)
    def one_run(b, a):
        a_close(b, "batch-once", "run-1", summary=S)
        a.write_text(a.read_text().replace("清理失敗", "清理失敗；另加一條"))
    after("授權檔事後被改動（雜湊與第一次不同）", one_run, "事後被改動", "tamper")
    after("同一個 run_id 已有開始紀錄", lambda b, a: a_close(b, "batch-dup", "run-1", summary=S), "已有開始紀錄", "dup", run2="run-1")
    def badline(b, a):
        a_close(b, "batch-bad", "run-1", summary=S)
        with open(b / "batch-bad" / "ledger.jsonl", "a") as f:
            f.write("garbage line\n")
    after("帳冊有無法解析的行", badline, "無法解析", "bad")
    def orphan(b, a):
        a_close(b, "batch-orph", "run-1", summary=S)
        with open(b / "batch-orph" / "ledger.jsonl", "a") as f:
            f.write(json.dumps({"event": "end", "run_id": "ghost"}) + "\n")
    after("帳冊有沒有開始紀錄的結束紀錄", orphan, "ghost", "orph")

    # 功能失敗不停止批次
    b = work / "l-func"
    a = mk_auth(work, env, name="la-func", batch_id="batch-func")
    assert a_check(a, env, b, "run-1")[0] == 0
    rc, rec = a_close(b, "batch-func", "run-1", orig=1, final=1, cf=0, ui=44, summary=put_summary(work, "不通過"))
    c("功能失敗（UI 退出碼 44、整體不通過、清理完成）：結束紀錄沒有停止原因", rc == 0 and rec["stop_batch"] is None and rec["verdict"] == "不通過")
    rc, j = a_check(a, env, b, "run-2")
    c("功能失敗後的下一次：可以開始，seq＝2", rc == 0 and j["seq"] == 2)

    # 檔案鎖：同時啟動 6 個，只有一個能通過（其餘因前一次沒有結束而被拒）
    bl = work / "lock-batches"
    al = mk_auth(work, env, name="a-lock", batch_id="batch-lock", max_runs=5)
    ps = [subprocess.Popen([sys.executable, str(TOOLS), "auth-check", str(al), str(env), str(bl), f"run-{i}", "agent"], env=ENV,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for i in range(6)]
    res = [(p.wait(), p.stdout.read()) for p in ps]
    starts = [json.loads(x) for x in (bl / "batch-lock" / "ledger.jsonl").read_text().splitlines()]
    c("同時 6 個 auth-check：剛好 1 個通過、帳冊只有 1 筆開始紀錄", sum(1 for r, _ in res if r == 0) == 1 and len(starts) == 1)
    return [(dict(name="tools_v8_auth_check", rc=None), checks)]


def sc_v8_auth_close():
    work = fresh("tools_v8_auth_close")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    env = mk_env(work)
    summ = put_summary(work)
    cases = [  # (標籤, orig, final, cleanup_failed, ui_exit, 預期停止原因的關鍵字清單；空清單＝None)
        ("全部正常", 0, 0, 0, 0, []), ("R5 正常的 99", 99, 99, 0, 0, []), ("沒有執行到瀏覽器（ui_exit 為 -）", 1, 1, 0, "-", []),
        ("UI 退出碼 44", 1, 1, 0, 44, []), ("UI 退出碼 45", 1, 1, 0, 45, []), ("UI 退出碼 40", 1, 1, 0, 40, []),
        ("清理失敗", 70, 70, 1, 0, ["清理失敗"]), ("INT（130）", 130, 130, 0, "-", ["130"]), ("看門狗（143）", 143, 143, 0, 0, ["143"]),
        ("UI 退出碼 41", 1, 1, 0, 41, ["41", "Control UI"]),
        ("三個原因同時", 143, 143, 1, 41, ["清理失敗", "143", "41"]),
    ]
    for i, (label, orig, final, cf, ui, words) in enumerate(cases):
        nreasons = 3 if label == "三個原因同時" else 1
        batches = work / f"b{i}"
        a = mk_auth(work, env, name=f"a{i}", batch_id="bt")
        assert a_check(a, env, batches, "run-1")[0] == 0
        rc, rec = a_close(batches, "bt", "run-1", orig, final, cf, ui, summ)
        led = [json.loads(x) for x in (batches / "bt" / "ledger.jsonl").read_text().splitlines()]
        ok = rc == 0 and rec == led[-1] and set(rec) == {"event", "run_id", "at", "orig", "final", "cleanup_failed", "ui_exit", "verdict", "stop_batch"}
        ok = ok and rec["event"] == "end" and rec["orig"] == orig and rec["final"] == final and rec["cleanup_failed"] == cf and rec["ui_exit"] == ui
        ok = ok and rec["verdict"].startswith("通過") and datetime.datetime.fromisoformat(rec["at"]).tzinfo is not None
        if words:
            ok = ok and all(w in rec["stop_batch"] for w in words) and rec["stop_batch"].count("；") == nreasons - 1
        else:
            ok = ok and rec["stop_batch"] is None
        c(f"auth-close：{label} → stop_batch {'含 ' + '、'.join(words) if words else '為 null'}", ok)
        rc2, j2 = a_check(a, env, batches, "run-2")
        c(f"auth-close 之後的下一次 auth-check：{label} → {'被拒絕' if words else '通過'}", (rc2 == 1) == bool(words))
    batches = work / "bm"
    a = mk_auth(work, env, name="am", batch_id="bt")
    a_check(a, env, batches, "run-1")
    rc, rec = a_close(batches, "bt", "run-1", 143, 143, 1, 41, summ)
    c("多個原因以「；」相接（3 個原因 → 2 個「；」）", rec["stop_batch"].count("；") == 2)
    c("41 的用語只稱「Control UI 未連線（原因未確認）」，不寫成權限異常或裝置配對問題",
      "Control UI 未連線（原因未確認）" in rec["stop_batch"] and "權限" not in rec["stop_batch"] and "配對" not in rec["stop_batch"])
    # summary.json 讀不到
    for label, body in (("不存在", None), ("無法解析", "{x"), ("沒有 R 整體", "{}"), ("R 整體不是字串", json.dumps({"R 整體": 1}))):
        batches = work / f"bs-{label}"
        a = mk_auth(work, env, name=f"as-{label}", batch_id="bt")
        a_check(a, env, batches, "run-1")
        sj = work / f"sum-{label}.json"
        if body is not None:
            put(sj, body)
        rc, rec = a_close(batches, "bt", "run-1", 0, 0, 0, 0, sj)
        c(f"summary.json {label}：verdict 記為「無法讀取 summary.json」", rc == 0 and rec["verdict"] == "無法讀取 summary.json")
    # 錯誤情形
    batches = work / "be"
    a = mk_auth(work, env, name="ae", batch_id="bt")
    a_check(a, env, batches, "run-1")
    led = batches / "bt" / "ledger.jsonl"
    before = led.read_bytes()
    rc, _ = a_close(batches, "bt", "run-zzz", summary=summ)
    c("找不到對應的開始紀錄：結束碼 1，帳冊沒變", rc == 1 and led.read_bytes() == before)
    rc, _ = a_close(batches, "no-such-batch", "run-1", summary=summ)
    c("批次不存在：結束碼 1", rc == 1)
    rc, _ = a_close(batches, "../bt", "run-1", summary=summ)
    c("batch_id 不合法：結束碼 1", rc == 1)
    rc, _, _, _ = tool("auth-close", batches, "bt", "run-1", "x", 0, 0, 0, summ)
    c("orig 不是整數：結束碼 2，帳冊沒變", rc == 2 and led.read_bytes() == before)
    rc, _, _, _ = tool("auth-close", batches, "bt", "run-1", 0, 0, 0, "abc", summ)
    c("ui_exit 不是整數或 -：結束碼 2", rc == 2)
    assert a_close(batches, "bt", "run-1", summary=summ)[0] == 0
    after_one = led.read_bytes()
    rc, _ = a_close(batches, "bt", "run-1", summary=summ)
    c("同一個 run_id 重複結束：結束碼 1，帳冊沒變", rc == 1 and led.read_bytes() == after_one)
    rc, _, _, _ = tool("auth-close", batches, "bt", "run-1")
    c("參數太少：結束碼 2", rc == 2)
    return [(dict(name="tools_v8_auth_close", rc=None), checks)]


def sc_v8_summary():
    work = fresh("tools_v8_summary")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    full = [("前置", "R-auth"), ("前置", "R0"), ("串接", "R1"), ("串接", "R2"), ("串接", "R3"), ("串接", "R4-reply"), ("證據保存", "R4")]

    def run(name, steps, orig=99, final=99, cf=0, r5=1, auth=None, env=None):
        d = work / name
        d.mkdir()
        put(d / "steps.jsonl", jl([{"group": g, "step": s, "kind": "gate", "ok": ok, "detail": ""} for g, s, ok in steps]))
        put(d / "cleanup-report.jsonl", "")
        if auth is not None:
            put(d / "auth-result.json", auth if isinstance(auth, str) else json.dumps(auth))
        if env is not None:
            put(d / "env.json", env if isinstance(env, str) else json.dumps(env))
        rc, _, out, _ = tool("summary", d, orig, final, cf, r5)
        return rc, json.loads((d / "summary.json").read_text()), out

    ok_steps = [(g, s, True) for g, s in full]
    rc, s, _ = run("all", ok_steps)
    c("R-auth、R0、R1、R2、R3、R4-reply、R4 都通過且 R5 到達：R 整體通過", rc == 0 and s["R 整體"].startswith("通過") and s["前置"]["結果"] == "通過" and s["串接"]["結果"] == "通過")
    rc, s, _ = run("no_reply", [x for x in ok_steps if x[1] != "R4-reply"])
    c("沒有 R4-reply：串接「未完成」、未執行列出 R4-reply、R 整體不通過", s["串接"]["結果"] == "未完成" and s["串接"]["未執行步驟"] == ["R4-reply"] and s["R 整體"] == "不通過")
    rc, s, _ = run("no_auth", [x for x in ok_steps if x[1] != "R-auth"])
    c("沒有 R-auth：前置「未完成」、未執行列出 R-auth、R 整體不通過", s["前置"]["結果"] == "未完成" and s["前置"]["未執行步驟"] == ["R-auth"] and s["R 整體"] == "不通過")
    rc, s, _ = run("reply_failed", [(g, st, st != "R4-reply") for g, st in full])
    c("R4-reply 失敗：串接「不通過」、失敗步驟列出 R4-reply、R 整體不通過", s["串接"]["結果"] == "不通過" and s["串接"]["失敗步驟"] == ["R4-reply"] and s["R 整體"] == "不通過")
    rc, s, _ = run("auth_failed", [(g, st, st != "R-auth") for g, st in full])
    c("R-auth 失敗：前置「不通過」、R 整體不通過", s["前置"]["結果"] == "不通過" and s["前置"]["失敗步驟"] == ["R-auth"] and s["R 整體"] == "不通過")
    rc, s, _ = run("old_required", [("前置", "R0", True), ("串接", "R1", True), ("串接", "R2", True), ("串接", "R3", True), ("證據保存", "R4", True)])
    c("只有舊的必要步驟（R0、R1–R3、R4）：R 整體不通過", s["R 整體"] == "不通過")
    rc, s, _ = run("r5_wrong", ok_steps, orig=1, final=1, r5=1)
    c("原始退出碼不是 99：清理不通過（既有行為不變）", s["清理"]["結果"] == "不通過" and s["R 整體"] == "不通過")
    rc, s, _ = run("r5_not_reached", ok_steps, r5=0)
    c("沒有到達 R5：清理不通過（既有行為不變）", s["清理"]["結果"] == "不通過")
    rc, s, _ = run("cleanup_flag", ok_steps, cf=1)
    c("清理失敗旗標為 1：清理不通過（既有行為不變）", s["清理"]["結果"] == "不通過")

    rc, s, out = run("none", ok_steps)
    c("沒有 auth-result.json 與 env.json：「授權」「環境」記為「無」", s["授權"] == "無" and s["環境"] == "無")
    auth = {"ok": True, "batch_id": "batch-1", "seq": 2, "max_runs": 3, "auth_sha256": "a" * 64, "env_id": "e" * 16, "valid_until": "x", "ledger": "/x", "problems": []}
    env = {"files": {"b2.sh": "1"}, "environment": {"node": "v1", "chrome": "2"}, "env_id": "e" * 16}
    rc, s, out = run("both", ok_steps, auth=auth, env=env)
    c("有兩個檔案：授權段含 batch_id、seq、max_runs、auth_sha256（只有這四項）", s["授權"] == {"batch_id": "batch-1", "seq": 2, "max_runs": 3, "auth_sha256": "a" * 64})
    c("環境段含 env_id 與 environment", s["環境"] == {"env_id": "e" * 16, "environment": {"node": "v1", "chrome": "2"}})
    c("標準輸出有授權與環境兩行", "授權：" in out and "環境：" in out)
    rc, s, _ = run("only_auth", ok_steps, auth=auth)
    c("只有 auth-result.json：授權有內容、環境為「無」", isinstance(s["授權"], dict) and s["環境"] == "無")
    rc, s, _ = run("bad_files", ok_steps, auth="{x", env="[]")
    c("兩個檔案無法解析或不是物件：記為「無」，不讓摘要失敗", rc == 0 and s["授權"] == "無" and s["環境"] == "無")
    rc, s, _ = run("partial", ok_steps, auth={"batch_id": "b"}, env=env)
    c("auth-result.json 缺欄位：授權記為「無」", s["授權"] == "無")
    return [(dict(name="tools_v8_summary", rc=None), checks)]


def sc_v8_json_get():
    """json-get（b2.sh 讀 batch_id 與 acpx_session_id 用）：頂層與巢狀的字串、整數；其他型別、缺欄位、壞檔都回 1。"""
    work = fresh("tools_v8_json_get")
    f = put(work / "a.json", json.dumps({"batch_id": "batch-1", "n": 3, "flag": True, "none": None, "lst": [1], "task": {"acpx_session_id": HSID, "n": 7}}))
    checks = []
    for key, want_rc, want_out in (("batch_id", 0, "batch-1"), ("n", 0, "3"), ("task.acpx_session_id", 0, HSID), ("task.n", 0, "7"),
                                   ("flag", 1, ""), ("none", 1, ""), ("lst", 1, ""), ("task", 1, ""), ("missing", 1, ""), ("task.missing", 1, ""), ("batch_id.x", 1, "")):
        rc, _, out, _ = tool("json-get", f, key)
        checks.append((f"json-get {key} → 結束碼 {want_rc}、輸出 {want_out!r}", rc == want_rc and out.strip() == want_out))
    for label, text in (("不是 JSON", "nope"), ("最外層是陣列", "[1]")):
        rc, _, out, _ = tool("json-get", put(work / "b.json", text), "x")
        checks.append((f"{label} → 結束碼 1", rc == 1 and not out.strip()))
    rc, _, _, _ = tool("json-get", work / "no-such.json", "x")
    checks.append(("檔案不存在 → 結束碼 1", rc == 1))
    rc, _, _, _ = tool("json-get", f)
    checks.append(("參數太少 → 結束碼 2", rc == 2))
    return [(dict(name="tools_v8_json_get", rc=None), checks)]


def sc_tools_v8():
    """R3 自動化新增的 b2_tools.py 子指令（直接呼叫工具，不用 Docker／Ollama）。"""
    out = []
    for nm, fn in (
        ("tools_v8_normalize", sc_v8_normalize),
        ("tools_v8_check_turn", sc_v8_check_turn),
        ("tools_v8_gateway", sc_v8_gateway),
        ("tools_v8_scan_token", sc_v8_scan_token),
        ("tools_v8_env_fingerprint", sc_v8_env_fingerprint),
        ("tools_v8_auth_check", sc_v8_auth),
        ("tools_v8_auth_close", sc_v8_auth_close),
        ("tools_v8_summary", sc_v8_summary),
        ("tools_v8_json_get", sc_v8_json_get),
    ):
        if want(nm):
            out.extend(fn())
    return out


# ---------- R3 自動化：測試殼情境（H:）與完整入口情境（E:） ----------
# 驗收點編號見 R3自動化_設計草案.md 第 5 節；每個情境上方註明它判定的編號。
SELECT = set()   # 命令列指定的情境名稱；空＝全部
SELECT_PREFIXES = []   # --only-prefix 指定的前綴


def is_selected(name):
    if not SELECT and not SELECT_PREFIXES:
        return True
    return name in SELECT or any(name.startswith(p) for p in SELECT_PREFIXES)


def want(*names):
    return any(is_selected(n) for n in names)


HNONCE = "B2R-harness"
HSID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
HSID2 = "bbbbbbbb-cccc-4ddd-8eee-ffffffffffff"
HKEY = "agent:claude:acp:1111-2222"   # 與 fx_sessions 的 ACP key 相同
# 與 b2.sh 的 b2sh_r3 產生的任務文字相同（內容不得改變）
HTASK = (f"請把下面三句話整理成三點條列，並在最後一行原樣寫出代碼 {HNONCE}：\n今天下午三點開會。\n會議地點在二樓會議室。\n請每個人帶筆電。")
HREPLY_MD = f"- 今天下午三點開會。\n- 會議地點在二樓會議室。\n- 請每個人帶筆電。\n\n{HNONCE}"
HREPLY_UI = f"今天下午三點開會。\n會議地點在二樓會議室。\n請每個人帶筆電。\n{HNONCE}"
GW_LINE = "2026-12-05T01:00:05Z [auto-reply/reply-timing] reply hot path timings channel=webchat messageId=m1 sessionKey=agent:probe:main outcome=completed reason=acp_dispatch"
TOKEN_H = "0123456789abcdef0123456789abcdef0123456789abcdef"   # harness.zsh 的 fake_r3_inputs 寫的 token


def h_session_file(work, sid=HSID, rows=None):
    d = lab(work) / "home" / ".claude" / "projects" / "-tmp-lab-work"
    put(d / f"{sid}.jsonl", jl(rows if rows is not None else turn_rows(sid=sid, task=HTASK, reply=HREPLY_MD, model=b2_const("MODEL"))))


def h_env(name, **over):
    w = RUNS / name
    e = dict(FAKE_UI_SID=HSID, FAKE_UI_REPLY=str(w / "ui_reply_src.txt"), FAKE_UI_GIN="1", FAKE_UI_KEY=HKEY,
             FAKE_UI_ARGS_LOG=str(w / "driver-args.txt"), FAKE_UI_PLANNED=str(w / "browser.planned"),
             H_RETRY_GAP="0.2", FAKE_PS_PROFILE=str(w / "browser-profile"))
    e.update(over)
    return e


def h_prep(ui=HREPLY_UI, session=True, rows=None, sid=HSID, extra=None):
    def go(work):
        put(work / "ui_reply_src.txt", ui)
        if session:
            h_session_file(work, sid, rows)
        if extra:
            return extra(work)
    return go


def attempts(r):
    d = r["work"] / "evidence" / "R3-session"
    return sorted(d.glob("attempt-*")) if d.exists() else []


def attempt_check(a):
    try:
        return json.loads(read(a / "check.json"))
    except json.JSONDecodeError:
        return {}


def tree_has(root, needle):
    for dp, _d, fns in os.walk(root):
        for n in fns:
            try:
                if needle in (pathlib.Path(dp) / n).read_bytes():
                    return True
            except OSError:
                pass
    return False



def sc_h_r3():
    """R3 判定與瀏覽器清理（假瀏覽器程式＋假 docker）。"""
    out = []

    def add(name, checks, env=None, mode="", **kw):
        if not want(name):
            return
        prep_kw = kw.pop("prep_kw", {})
        r = run_harness(name, mode=mode, prepare=h_prep(**prep_kw), env=h_env(name, **(env or {})), **kw)
        out.append((r, common(r) + checks(r)))

    gone = lambda r: ("清理確認瀏覽器程序已退出，並刪除資料目錄", rep_ok(r, "browser", "已確認") and not r["profile_exists"])
    r3 = lambda want_ok: (lambda r: (f"R3 記為{'通過' if want_ok else '失敗'}", step_ok(r, "R3") is want_ok))
    no_cat = lambda r: ("沒有讀取容器內的紀錄（沒有呼叫 docker exec … cat）", not any(" cat " in c for c in r["calls"]))
    detail = lambda r: next((s["detail"] for s in reversed(r["steps"]) if s["step"] == "R3"), "")

    # A1、B1（啟動前已登記）、B2（正常結束）、A5（各步時限傳給瀏覽器程式）、C4：R3 成功
    def ok_checks(r):
        w = r["work"]
        args = read(w / "driver-args.txt")
        run_log = read(w / "run.log")
        a = attempts(r)
        return [
            ("退出碼 0", r["rc"] == 0), r3(True)(r), ("只讀了一次就通過（attempt-1）", len(a) == 1 and attempt_check(a[0]).get("ok") is True),
            ("任務文字檔內容與原本的 R3 任務文字相同", read(w / "evidence" / "R3.task.txt").rstrip("\n") == HTASK),
            ("啟動瀏覽器程式時，資料目錄已登記在 browser.planned", read(w / "browser.planned.seen").strip() == str(w / "browser-profile")),
            ("瀏覽器程式的參數：token 檔、任務檔、代碼、輸出目錄、資料目錄與各步時限", all(x in args for x in (
                f"--token-file {w}/token", f"--task-file {w}/evidence/R3.task.txt", f"--nonce {HNONCE}", f"--out-dir {w}/evidence/R3-ui",
                f"--profile-dir {w}/browser-profile", "--t-connect 60", "--t-spawn 120", "--t-turn 600", "--t-save 30"))),
            ("token 不在瀏覽器程式的指令列", TOKEN_H not in args),
            ("瀏覽器程式的標準輸出與錯誤輸出都存成檔案", (w / "evidence" / "R3-ui.stdout.txt").exists() and (w / "evidence" / "R3-ui.stderr.txt").exists()),
            ("token 掃描通過", '"hits": []' in read(w / "evidence" / "R3-scan-token.json")),
            ("R3 前後各檢查一次記憶體", run_log.count("[R3] 記憶體可用") == 2),
            gone(r), ("清理沒有失敗", rep_ok(r, "exit", "cleanup_failed=0")),
            ("結果目錄裡沒有 token（C4）", not tree_has(w, TOKEN_H.encode()))]
    add("h_r3_ok", ok_checks)

    # A1、A5：瀏覽器程式各失敗碼都讓 R3 不通過，訊息含退出碼，而且不讀容器內的紀錄
    for code in (41, 44, 45, 47, 70):
        add(f"h_r3_driver_{code}", lambda r, code=code: [
            ("退出碼 1", r["rc"] == 1), r3(False)(r), (f"R3 的訊息含退出碼 {code}", f"退出碼 {code}" in detail(r)), no_cat(r), gone(r)],
            env=dict(FAKE_UI_EXIT=str(code)))

    # A3.1：送件端回覆與紀錄不同 → 不通過，兩段原文都保留（check.json 的 ui_reply、record_reply）
    def differs(r):
        a = attempts(r)
        last = attempt_check(a[-1]) if a else {}
        return [("退出碼 1", r["rc"] == 1), r3(False)(r), ("紀錄與送件端回覆都保留在判定輸出", bool(last.get("record_reply")) and bool(last.get("ui_reply"))
                and last["record_reply"] != last["ui_reply"]),
                ("判定輸出指出回覆不同", any("回覆不同" in p or "不同" in p for p in last.get("problems", []))), gone(r)]
    add("h_r3_reply_differs", differs, prep_kw=dict(ui=f"完全不同的回覆內容 {HNONCE}"))

    # A2.3 的 b2.sh 端：容器內沒有該工作階段的紀錄；重試的總預算約 10 秒、共 6 次，每次的檔案都保留
    def no_record(r):
        a = attempts(r)
        return [("退出碼 1", r["rc"] == 1), r3(False)(r), ("共 6 次嘗試", len(a) == 6), ("每次嘗試都留有讀檔錯誤與判定輸出", all((x / "read.err").exists() and (x / "check.json").exists() for x in a)),
                ("每次判定都不通過", all(attempt_check(x).get("ok") is False for x in a)), ("總時間約 10 秒（至少 10、不到 25）", 10 <= r["elapsed"] < 25), gone(r)]
    add("h_r3_no_record", no_record, env=dict(H_RETRY_GAP="2"), prep_kw=dict(session=False))

    # A2.6 的 b2.sh 端：紀錄屬於別的工作階段（檔名對、內容的 sessionId 不同）
    add("h_r3_other_session", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r),
                                         ("判定指出 sessionId 不符", any("sessionId" in p for x in attempts(r) for p in attempt_check(x).get("problems", []))), gone(r)],
        prep_kw=dict(rows=turn_rows(sid=HSID2, task=HTASK, reply=HREPLY_MD, model=b2_const("MODEL"))))

    # 紀錄晚幾秒才寫完：重試後通過，各次嘗試都保留
    def late(r):
        a = attempts(r)
        return [("退出碼 0", r["rc"] == 0), r3(True)(r), ("至少兩次嘗試", len(a) >= 2), ("最後一次通過、之前每次都不通過",
                attempt_check(a[-1]).get("ok") is True and all(attempt_check(x).get("ok") is False for x in a[:-1])),
                ("第一次嘗試讀到的（空）檔案也保留", (a[0] / f"{HSID}.jsonl").exists() and (a[0] / f"{HSID}.jsonl").stat().st_size == 0), gone(r)]
    add("h_r3_late_record", late, env=dict(H_RETRY_GAP="2"), prep_kw=dict(session=False),
        during=(3.5, lambda work: h_session_file(work)))

    # A1：Ollama 請求數沒有增加
    add("h_r3_no_ollama_request", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("訊息指出沒有新的請求", "沒有新的 /v1/messages 請求" in detail(r)), gone(r)],
        env=dict(FAKE_UI_GIN=""))

    # 工作階段 id 不是 UUID（例如路徑穿越）：不得拿去組路徑
    add("h_r3_bad_sid", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("訊息指出格式不符", "UUID" in detail(r)), no_cat(r), gone(r)],
        env=dict(FAKE_UI_SID="../../etc/passwd"))

    # C3：瀏覽器程式輸出含 token → R3 不通過（以 0 結束也不行）；之後清理遮蔽（C4）
    for kind in ("stdout", "file"):
        add(f"h_r3_token_{kind}", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("訊息指出 token 外洩", "token" in detail(r)),
                                              ("掃描結果列出命中檔案", '"hits": []' not in read(r["work"] / "evidence" / "R3-scan-token.json")),
                                              no_cat(r), gone(r), ("清理遮蔽之後結果目錄沒有 token", not tree_has(r["work"], TOKEN_H.encode()))],
            env=dict(FAKE_UI_LEAK=kind))

    # A5：外層上限（真的 /usr/bin/timeout）終止假 driver；以及忽略 TERM 時靠寬限後的強制終止
    add("h_r3_outer_timeout", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("退出碼是 timeout 的 124", "退出碼 124" in detail(r)),
                                         ("約 2 秒就終止（不到 12 秒）", r["elapsed"] < 12), no_cat(r), gone(r)],
        env=dict(FAKE_UI_SLEEP="1", H_UI_OUTER="2", H_UI_GRACE="2"))
    add("h_r3_outer_kill", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("忽略 TERM 的程式在寬限後被 KILL（137）", "退出碼 137" in detail(r)),
                                      ("總時間至少 outer＋grace（4 秒）", r["elapsed"] >= 4), gone(r)],
        env=dict(FAKE_UI_SLEEP="ignoreterm", H_UI_OUTER="2", H_UI_GRACE="2"))

    # B2：R3 進行中收到 INT／TERM
    ready = lambda work: (work / "evidence" / "R3-ui" / "browser.json").exists()
    add("h_r3_term", lambda r: [("退出碼 143", r["rc"] == 143), ("沒有 R3 步驟結果", step_ok(r, "R3") is None), ("終止了執行中的瀏覽器程式（child）", rep_ok(r, "child", "terminated")), gone(r)],
        env=dict(FAKE_UI_SLEEP="1"), sig=T, sig_when=ready)
    add("h_r3_int", lambda r: [("退出碼 130", r["rc"] == 130), ("沒有 R3 步驟結果", step_ok(r, "R3") is None), ("終止了執行中的瀏覽器程式（child）", rep_ok(r, "child", "terminated")), gone(r)],
        env=dict(FAKE_UI_SLEEP="1"), sig=I, sig_when=ready)

    # B2：瀏覽器程式被強制終止後留下程序 → 清理必須終止、確認、再刪除資料目錄
    add("h_r3_orphan", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("退出碼 137（被 KILL）", "退出碼 137" in detail(r)),
                                  ("清理查到殘留的瀏覽器程序並終止", rep_ok(r, "browser", "查到")), gone(r)],
        env=dict(FAKE_UI_ORPHAN="1"))
    # 殘留的成員不帶資料目錄參數，只靠 browser.json 登記的程序群組找到
    add("h_r3_orphan_pgid", lambda r: [("退出碼 1", r["rc"] == 1), r3(False)(r), ("清理查到殘留的瀏覽器程序並終止", rep_ok(r, "browser", "查到")), gone(r),
                                       ("同程序群組中不帶資料目錄參數的成員也已終止（common 會檢查 pgid 殘留）", not r["pgid_leftover"])],
        env=dict(FAKE_UI_ORPHAN="1", FAKE_UI_BROWSER="helper"))

    # B3：殘留程序無法確認退出 → 清理失敗，資料目錄保留
    add("h_r3_unconfirmed", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("清理報告：仍有程序、無法確認退出", rep_fail(r, "browser", "仍有")),
                                       ("資料目錄保留", r["profile_exists"]), ("錯誤輸出有 CLEANUP INCOMPLETE", "CLEANUP INCOMPLETE" in r["stderr"]),
                                       ("摘要的清理一項不通過", r["summary"]["清理"]["結果"] == "不通過")],
        env=dict(FAKE_PS_BIN=str(HERE / "fake_ps.zsh")))
    # B4：程序查詢失敗 → 清理失敗，資料目錄保留
    add("h_r3_ps_fail", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("清理報告：查詢失敗", rep_fail(r, "browser", "查詢失敗")),
                                   ("資料目錄保留", r["profile_exists"]), ("摘要的清理一項不通過", r["summary"]["清理"]["結果"] == "不通過")],
        env=dict(FAKE_PS_BIN="/usr/bin/false"))
    # B5：資料目錄刪除失敗 → 清理失敗（run_harness 結束前已把權限改回來）
    add("h_r3_rm_fail", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("先確認程序已退出", rep_ok(r, "browser", "已確認")),
                                   ("清理報告：資料目錄刪除失敗", rep_fail(r, "browser", "刪除")), ("資料目錄還在", r["profile_exists"])],
        env=dict(FAKE_UI_LOCK="1"))
    # 沒有登記過資料目錄（R3 開始前就失敗）→「瀏覽器沒有啟動」；同時證明 R3 開始前有檢查記憶體
    add("h_r3_no_browser", lambda r: [("退出碼 1", r["rc"] == 1), ("R3 的記憶體檢查失敗", step_ok(r, "R3-memory") is False),
                                      ("清理報告：瀏覽器沒有啟動", rep_ok(r, "browser", "瀏覽器沒有啟動")), ("沒有 browser.planned", not (r["work"] / "browser.planned").exists())],
        env=dict(H_MEM_MIN="101"))

    # ---- 第九版：主程序先退出時，仍要核對登記的程序群組與追蹤過的成員（規格 A） ----
    FPS = str(HERE / "fake_ps.zsh")
    keep = lambda r: [c for c in common(r) if "群組成員" not in c[0]]   # 這幾個情境刻意讓同群組成員存活（由 run_harness 事後以 pid 終止）
    no_signal = lambda r: ("沒有送任何訊號（報告沒有 TERM／KILL）", not any("先送 TERM" in x["detail"] or "改送 KILL" in x["detail"] for x in rep(r, "browser")))
    no_kill = lambda r: ("沒有送 KILL", not any("改送 KILL" in x["detail"] for x in rep(r, "browser")))
    reg = lambda pid, pgid: json.dumps({"pid": pid, "pgid": pgid, "profile_dir": "x"})

    def seq(*files):
        """假 ps 的次序檔：files 是 [(檔名, [行…])…]；每個檔都會加上 launchd 一行。{P} 代入本筆的資料目錄。"""
        def go(work):
            d = work / "ps-seq"
            d.mkdir()
            for name, lines in files:
                put(d / name, "\n".join(["    1     1 /sbin/launchd"] + [x.replace("{P}", str(work / "browser-profile")) for x in lines]) + "\n")
        return go
    seq_env = lambda name: dict(FAKE_PS_BIN=FPS, FAKE_PS_SEQ=str(RUNS / name / "ps-seq"), FAKE_UI_BROWSER="none")
    MAIN = "4000001 4000001 /usr/bin/python3 -c x --user-data-dir={P}"
    MEMBER = "4000002 4000001 /Applications/Chrome Helper --type=renderer"

    def unconfirmed_checks(r):
        d = r["work"] / "cleanup-check"
        return [("退出碼 70（清理失敗）", r["rc"] == 70), r3(True)(r), no_signal(r),
                ("清理報告：群組仍有成員、主程序已不在、無法確認身分、沒有送訊號", rep_fail(r, "browser", "無法確認身分") and rep_fail(r, "browser", "沒有送訊號")),
                ("報告列出群組與成員 pid", rep_fail(r, "browser", "4000001") and rep_fail(r, "browser", "4000002")),
                ("資料目錄保留", r["profile_exists"]), ("不算已確認退出", not rep_ok(r, "browser", "已確認")),
                ("摘要的清理一項不通過", r["summary"]["清理"]["結果"] == "不通過"),
                ("browser-unconfirmed.txt 列出成員", "4000002" in read(d / "browser-unconfirmed.txt")), ("已確認的清單是空的", read(d / "browser-procs.txt").strip() == "")]

    # 規格 A 情境 1（假 ps 版，重現審查方 fake-ps 的清單）：主程序不在、同群組只剩指令列不含資料目錄的成員
    add("h_r3_leader_gone_fakeps", unconfirmed_checks, env=seq_env("h_r3_leader_gone_fakeps") | dict(FAKE_UI_REG=reg(4000001, 4000001)),
        prep_kw=dict(extra=seq(("last", [MEMBER]))))

    # 規格 A 情境 1（真實程序版）：driver 結束時終止主程序、留下不帶資料目錄的 helper 成員；清理不得終止它，也不得刪資料目錄
    def leader_gone_real(r):
        pids = r["pgid_leftover"]
        d = r["work"] / "cleanup-check"
        return [("退出碼 70（清理失敗）", r["rc"] == 70), r3(True)(r), no_signal(r),
                ("清理報告：無法確認身分、沒有送訊號", rep_fail(r, "browser", "無法確認身分") and rep_fail(r, "browser", "沒有送訊號")),
                ("資料目錄保留", r["profile_exists"]), ("不算已確認退出", not rep_ok(r, "browser", "已確認")),
                ("同群組的成員仍存活（恰好一個、沒被終止）", len(pids) == 1 and not r["ui_leftover"]),
                ("browser-unconfirmed.txt 列出該成員", len(pids) == 1 and str(pids[0]) in read(d / "browser-unconfirmed.txt")),
                ("錯誤輸出有 CLEANUP INCOMPLETE", "CLEANUP INCOMPLETE" in r["stderr"])]
    if want("h_r3_leader_gone_real"):
        r = run_harness("h_r3_leader_gone_real", prepare=h_prep(), env=h_env("h_r3_leader_gone_real", FAKE_UI_BROWSER="helper"))
        out.append((r, keep(r) + leader_gone_real(r)))

    # 規格 A 情境 2（真實程序版）：第一次查詢主程序與成員都在；TERM 後主程序退出、成員（不帶資料目錄、忽略 TERM）仍在
    # → 成員因為被追蹤而仍算已確認，收到 KILL 後退出，清理成功並刪除資料目錄
    def track_kill(r):
        d = r["work"] / "cleanup-check"
        return [("退出碼 1（driver 被 KILL）", r["rc"] == 1), r3(False)(r), ("清理查到殘留的瀏覽器程序並先送 TERM", rep_ok(r, "browser", "先送 TERM")),
                ("TERM 後成員仍在，改送 KILL", rep_ok(r, "browser", "改送 KILL")), gone(r), ("沒有清理失敗", rep_ok(r, "exit", "cleanup_failed=0")),
                ("追蹤清單留有主程序與 helper 成員", len(read(d / "browser-tracked.txt").strip().split("\n")) >= 2 and "--type=renderer" in read(d / "browser-tracked.txt")),
                ("沒有留下無法確認的成員", read(d / "browser-unconfirmed.txt").strip() == "")]
    if want("h_r3_track_kill"):
        r = run_harness("h_r3_track_kill", prepare=h_prep(), env=h_env("h_r3_track_kill", FAKE_UI_ORPHAN="1", FAKE_UI_BROWSER="helper", FAKE_UI_HELPER_IGNORETERM="1"))
        out.append((r, common(r) + track_kill(r)))

    # 規格 A 情境 3（假 ps 版）：主程序在第一次查詢後消失，成員一直都在（TERM、KILL 都沒用）→ 成員因為被追蹤而算已確認，清理失敗並列出 pid
    add("h_r3_track_stuck", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("先送 TERM", rep_ok(r, "browser", "先送 TERM")),
                                       ("TERM 後仍在，改送 KILL（成員因追蹤而算已確認）", rep_ok(r, "browser", "改送 KILL") and rep_ok(r, "browser", "pid 4000002")),
                                       ("清理失敗：列出仍在的已確認 pid", rep_fail(r, "browser", "仍有瀏覽器程序無法確認退出（pid 4000002）")),
                                       ("不是「無法確認身分」那種訊息", not rep_fail(r, "browser", "沒有送訊號")),
                                       ("資料目錄保留", r["profile_exists"]), ("摘要的清理一項不通過", r["summary"]["清理"]["結果"] == "不通過")],
        env=seq_env("h_r3_track_stuck") | dict(FAKE_UI_REG=reg(4000001, 4000001)), prep_kw=dict(extra=seq(("1", [MAIN, MEMBER]), ("last", [MEMBER]))))

    # 規格 A 情境 4（真實程序版）：登記的 pid 現在是別的程式（指令列不含資料目錄），它的群組還有其他成員 → 都不送訊號、不擋清理
    if want("h_r3_pid_reuse"):
        other = RUNS.parent / "foreign-profile-h_r3_pid_reuse"
        mp, mg, hp = start_fake_browser(other, 1)
        try:
            r = run_harness("h_r3_pid_reuse", prepare=h_prep(), env=h_env("h_r3_pid_reuse", FAKE_UI_BROWSER="none", FAKE_UI_REG=reg(mp, mg)))
        finally:
            for pid in [mp, *hp]:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        d = r["work"] / "cleanup-check"
        out.append((r, keep(r) + [("退出碼 0", r["rc"] == 0), r3(True)(r), no_signal(r), gone(r), ("沒有清理失敗", rep_ok(r, "exit", "cleanup_failed=0")),
                                  ("別的程式的主程序與同群組成員都仍存活（沒有收到訊號）", sorted(r["pgid_leftover"]) == sorted([mp, *hp])),
                                  ("browser-foreign.txt 留存同群組成員", str(hp[0]) in read(d / "browser-foreign.txt")),
                                  ("沒有已確認或無法確認的程序", read(d / "browser-procs.txt").strip() == "" and read(d / "browser-unconfirmed.txt").strip() == "")]))

    # 規格 A 情境 4（假 ps 版，追蹤清單的防護）：被追蹤的 pid 之後以不同的 pgid 與指令列出現（程序編號被重用）→ 不算已確認，不送 KILL，清理成功
    add("h_r3_track_reuse_pid", lambda r: [("退出碼 0", r["rc"] == 0), r3(True)(r), ("先送 TERM（第一次查詢主程序在）", rep_ok(r, "browser", "先送 TERM")),
                                           no_kill(r), gone(r), ("沒有清理失敗", rep_ok(r, "exit", "cleanup_failed=0"))],
        env=seq_env("h_r3_track_reuse_pid") | dict(FAKE_UI_REG=reg(4000001, 4000001)),
        prep_kw=dict(extra=seq(("1", [MAIN, MEMBER]), ("last", ["4000002 4999999 /usr/bin/some-other-program"]))))
    # 同一個 pid 仍在同一個群組但指令列不同：也不算已確認（歸為無法確認身分，不送 KILL）
    add("h_r3_track_reuse_cmd", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("先送 TERM", rep_ok(r, "browser", "先送 TERM")), no_kill(r),
                                           ("清理失敗：無法確認身分、沒有送訊號", rep_fail(r, "browser", "無法確認身分") and rep_fail(r, "browser", "4000002")),
                                           ("資料目錄保留", r["profile_exists"])],
        env=seq_env("h_r3_track_reuse_cmd") | dict(FAKE_UI_REG=reg(4000001, 4000001)),
        prep_kw=dict(extra=seq(("1", [MAIN, MEMBER]), ("last", ["4000002 4000001 /usr/bin/some-other-program"]))))

    # 登記的 pid 與 pgid 不同（pid=4000003、pgid=4000001=G）：pid 4000003 不存在 → 沒有走到 1b。
    # 規格的順序（G 先在、之後消失，M 仍在）：最後是無法確認身分 → 清理失敗、保留資料目錄、列出 M
    add("h_r3_reg_pid_ne_pgid", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("先送 TERM（G 的指令列含資料目錄）", rep_ok(r, "browser", "先送 TERM")),
                                           ("清理失敗：無法確認身分、列出 M", rep_fail(r, "browser", "無法確認身分") and rep_fail(r, "browser", "4000002")),
                                           ("資料目錄保留", r["profile_exists"]), ("不算已確認退出", not rep_ok(r, "browser", "已確認"))],
        env=seq_env("h_r3_reg_pid_ne_pgid") | dict(FAKE_UI_REG=reg(4000003, 4000001)),
        prep_kw=dict(extra=seq(("1", [MAIN, MEMBER]), ("last", [MEMBER]))))
    # 同上，但 G 一直在（無法終止）：G 是已確認，M 同時必須列為無法確認身分（舊寫法會因為「G 存在」把 M 歸為不算本次的，最後的訊息不會提到 M）
    add("h_r3_reg_pid_ne_pgid_alive", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("TERM 後仍在，改送 KILL", rep_ok(r, "browser", "改送 KILL")),
                                                 ("清理失敗：已確認的 G 仍在", rep_fail(r, "browser", "仍有瀏覽器程序無法確認退出（pid 4000001）")),
                                                 ("清理失敗：M 列為無法確認身分", rep_fail(r, "browser", "無法確認身分") and rep_fail(r, "browser", "4000002")),
                                                 ("資料目錄保留", r["profile_exists"]),
                                                 ("browser-unconfirmed.txt 有 M、browser-foreign.txt 沒有", "4000002" in read(r["work"] / "cleanup-check" / "browser-unconfirmed.txt")
                                                  and read(r["work"] / "cleanup-check" / "browser-foreign.txt").strip() == "")],
        env=seq_env("h_r3_reg_pid_ne_pgid_alive") | dict(FAKE_UI_REG=reg(4000003, 4000001)),
        prep_kw=dict(extra=seq(("last", [MAIN, MEMBER]))))
    # 登記的主程序（pid 4000001）仍在、指令列含資料目錄，但目前的 pgid（4000005）與登記的 pgid（4000009）不同 → 查詢失敗，訊息指出 pgid 不同
    add("h_r3_reg_pgid_moved", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), no_signal(r),
                                          ("清理失敗：查詢失敗、訊息指出 pgid 不同", rep_fail(r, "browser", "查詢失敗") and rep_fail(r, "browser", "pgid 4000009") and rep_fail(r, "browser", "4000005")),
                                          ("資料目錄保留", r["profile_exists"]), ("不算已確認退出", not rep_ok(r, "browser", "已確認"))],
        env=seq_env("h_r3_reg_pgid_moved") | dict(FAKE_UI_REG=reg(4000001, 4000009)),
        prep_kw=dict(extra=seq(("last", ["4000001 4000005 /usr/bin/python3 -c x --user-data-dir={P}"]))))

    # 規格 A 情境 5：登記資料不完整 → 查詢失敗，清理失敗、資料目錄保留（真實的 ps，不會碰到任何程序）
    for tag, content in (("no_pgid", '{"pid":4000001}'), ("no_pid", '{"pgid":4000001}'), ("pgid_str", '{"pid":4000001,"pgid":"x"}'),
                         ("pgid_1", '{"pid":4000001,"pgid":1}'), ("pid_null", '{"pid":null,"pgid":4000001}'), ("pgid_float", '{"pid":4000001,"pgid":4000001.5}'),
                         ("bad_json", '{"pid":4000001,')):
        add(f"h_r3_reg_{tag}", lambda r: [("退出碼 70", r["rc"] == 70), r3(True)(r), ("清理報告：查詢失敗（登記資料不完整）", rep_fail(r, "browser", "查詢失敗") and rep_fail(r, "browser", "登記資料")),
                                          ("資料目錄保留", r["profile_exists"]), ("不算已確認退出", not rep_ok(r, "browser", "已確認"))],
            env=dict(FAKE_UI_BROWSER="none", FAKE_UI_REG=content))

    # pid、pgid 都是 null（瀏覽器啟動失敗）→ 視為沒有登記，沿用指令列比對：主程序（指令列含資料目錄）被終止，不帶資料目錄的成員不碰
    def reg_null_prep(holder):
        def go(work):
            mp, _mg, hp = start_fake_browser(work / "browser-profile", 1)
            holder.extend([mp, *hp])
            return dict(pids=[mp, *hp])
        return go
    if want("h_r3_reg_null"):
        started = []
        r = run_harness("h_r3_reg_null", prepare=lambda w: (h_prep()(w), reg_null_prep(started)(w))[1],
                        env=h_env("h_r3_reg_null", FAKE_UI_BROWSER="none", FAKE_UI_REG='{"pid":null,"pgid":null}'))
        out.append((r, keep(r) + [("退出碼 0", r["rc"] == 0), r3(True)(r), ("清理查到指令列含資料目錄的主程序並終止", rep_ok(r, "browser", "先送 TERM")),
                                  gone(r), ("沒有清理失敗", rep_ok(r, "exit", "cleanup_failed=0")),
                                  ("沒有登記就不使用群組規則：不帶資料目錄的成員仍存活、主程序已終止", r["started_alive"] == started[1:])]))
    return out


def sc_h_r0():
    """R0 的瀏覽器相關前置檢查（B8 等）。"""
    out = []

    def add(name, checks, env=None, **kw):
        if not want(name):
            return
        r = run_harness(name, env=h_env(name, H_FREE_PORTS=f"{free_port()},{free_port()}", **(env or {})), **kw)
        out.append((r, common(r) + checks(r)))

    r0 = lambda r: next((s["detail"] for s in r["steps"] if s["step"] == "R0"), "")
    for key, label, env in (("no_node", "NODE", dict(H_NODE="/nonexistent/node")), ("no_chrome", "CHROME", dict(H_CHROME="/nonexistent/chrome")),
                            ("no_driver", "UI_DRIVER", dict(H_DRIVER="/nonexistent/driver.mjs")),
                            ("no_playwright", "playwright-core", dict(H_UI_DIR="/nonexistent/ui-driver"))):
        add(f"h_r0_{key}", lambda r, env=env: [("退出碼 1", r["rc"] == 1), ("R0 失敗並指出找不到", step_ok(r, "R0") is False and "找不到" in r0(r))], env=env)

    # B8：前一次留下瀏覽器程序（指令列含 --user-data-dir=<專案>/.scratch/b2/runs/）→ 拒絕；R0 本身不終止它
    leftover_prof = ROOT / ".scratch" / "b2" / "runs" / "H-fake-leftover" / "browser-profile"

    def start_leftover(work):
        pid, _pg, helpers = start_fake_browser(leftover_prof)
        return dict(pids=[pid, *helpers])
    if want("h_r0_leftover_browser"):
        r = run_harness("h_r0_leftover_browser", env=h_env("h_r0_leftover_browser", H_FREE_PORTS=f"{free_port()},{free_port()}"), prepare=start_leftover)
        out.append((r, common(r) + [("退出碼 1", r["rc"] == 1), ("R0 失敗並指出殘留的瀏覽器程序", step_ok(r, "R0") is False and "瀏覽器程序" in r0(r)),
                                    ("R0 沒有終止它（測試結束時它還活著，由測試收尾）", bool(r["started_alive"]))]))
    # 程序查詢失敗也拒絕
    add("h_r0_ps_fail", lambda r: [("退出碼 1", r["rc"] == 1), ("R0 失敗並指出查詢失敗", step_ok(r, "R0") is False and "查詢失敗" in r0(r))], env=dict(FAKE_PS_BIN="/usr/bin/false"))
    # 沒有殘留、查詢正常：瀏覽器檢查通過，R0 繼續到下一項（假的 Ollama 是 /usr/bin/false，所以停在 ollama --version）
    add("h_r0_browser_clean", lambda r: [("退出碼 1", r["rc"] == 1), ("R0 停在 Ollama 版本檢查（瀏覽器檢查已通過）", step_ok(r, "R0") is False and "ollama --version" in r0(r))])
    return out


def h_trajectory(work, reply=HREPLY_MD, manifest=None, sid=HSID):
    """假的 export-trajectory 內容（真實格式）：runtime 事件、本次回合的 user 與 assistant 逐字紀錄事件，key 與 sessions 的 ACP key 相同。"""
    b = lab(work) / "work" / ".openclaw" / "trajectory-exports" / "openclaw-trajectory-x"
    rows = [rx_row("session.started", 1, HKEY, sid, source="runtime")] + rx_turns(HKEY, sid, [(HTASK, reply)])
    real_export(b, HKEY, sid, rows, manifest=manifest)


def sc_h_r4():
    """R4-reply 與 R4-gateway-turn（A3.2）。"""
    out = []

    def prep_r4(ui=HREPLY_UI, key=HKEY, logs=GW_LINE, sessions=True, gw_reply=HREPLY_MD, manifest=None):
        def go(work):
            if sessions:
                fx_sessions(work)
                h_trajectory(work, reply=gw_reply, manifest=manifest)
                fx_sqlite(work)
                fx_claude(work)
            ev = work / "evidence" / "R3-ui"
            put(ev / "reply.txt", ui)
            put(ev / "result.json", json.dumps({"spawn": {"session_key": key}, "task": {"acpx_record_id": key, "acpx_session_id": HSID}}))
            if logs is not None:
                put(work / "fake-docker" / "logs.txt", logs + "\n")
        return go

    def add(name, checks, **kw):
        if not want(name):
            return
        r = run_harness(name, prepare=prep_r4(**kw))
        out.append((r, common(r) + checks(r)))

    kind = lambda r, step: next((s["kind"] for s in r["steps"] if s["step"] == step), None)
    order = lambda r: [s["step"] for s in r["steps"]]
    add("h_r4reply_ok", lambda r: [("退出碼 0", r["rc"] == 0), ("R4 通過", step_ok(r, "R4") is True), ("R4-reply 通過", step_ok(r, "R4-reply") is True),
                                   ("R4-reply 計入判定（kind=gate）、群組是串接", kind(r, "R4-reply") == "gate" and any(s["step"] == "R4-reply" and s["group"] == "串接" for s in r["steps"])),
                                   ("R4-reply 排在 R4 之後", "R4-reply" in order(r) and "R4" in order(r) and order(r).index("R4") < order(r).index("R4-reply")),
                                   ("R4-gateway-turn 為 true、只記錄（kind=info）", step_ok(r, "R4-gateway-turn") is True and kind(r, "R4-gateway-turn") == "info")])
    # 舊版（字串搜尋）會誤判通過的情形：Gateway 的 assistant 回覆比送件端多一句
    add("h_r4reply_mismatch", lambda r: [("退出碼 1", r["rc"] == 1), ("R4 通過（方法 1 讀回了）", step_ok(r, "R4") is True), ("R4-reply 不通過", step_ok(r, "R4-reply") is False),
                                         ("R4-reply 的原因是回覆全文不同", "全文不同" in next((s["detail"] for s in r["steps"] if s["step"] == "R4-reply"), "")),
                                         ("摘要：串接不通過且列出 R4-reply", r["summary"]["串接"]["結果"] == "不通過" and "R4-reply" in r["summary"]["串接"]["失敗步驟"]),
                                         ("R 整體不通過", r["summary"]["R 整體"] == "不通過")], gw_reply=HREPLY_MD + "\n另外，會議已取消。")
    # 匯出 manifest 的 sessionKey 與頁面的工作階段 key 不同（回覆文字本身相同）
    add("h_r4reply_manifest_key_mismatch", lambda r: [("退出碼 1", r["rc"] == 1), ("R4 通過（方法 1 讀回了）", step_ok(r, "R4") is True), ("R4-reply 不通過", step_ok(r, "R4-reply") is False),
                                                      ("R4-reply 的原因指出 manifest 的 sessionKey", "manifest.json：sessionKey" in next((s["detail"] for s in r["steps"] if s["step"] == "R4-reply"), "")),
                                                      ("R 整體不通過", r["summary"]["R 整體"] == "不通過")], manifest={"sessionKey": "agent:claude:acp:9999-0000"})
    add("h_r4reply_key_mismatch", lambda r: [("退出碼 1", r["rc"] == 1), ("R4-reply 不通過", step_ok(r, "R4-reply") is False)], key="agent:claude:acp:9999-0000")
    add("h_r4reply_no_turn_line", lambda r: [("退出碼 0", r["rc"] == 0), ("R4-gateway-turn 為 false 且只記錄", step_ok(r, "R4-gateway-turn") is False and kind(r, "R4-gateway-turn") == "info"),
                                             ("R4-reply 仍通過", step_ok(r, "R4-reply") is True),
                                             ("R4-gateway-turn 沒有被列為失敗步驟（info 不計入判定）", "R4-gateway-turn" not in r["summary"]["串接"]["失敗步驟"])],
        logs="2026-12-05T01:00:05Z reply hot path timings channel=webchat outcome=failed")
    # 三個條件要在同一行：分散在不同行不算
    add("h_r4reply_turn_split_lines", lambda r: [("退出碼 0", r["rc"] == 0), ("三個條件分散在不同行時 R4-gateway-turn 為 false", step_ok(r, "R4-gateway-turn") is False)],
        logs="reply hot path timings\nchannel=webchat\noutcome=completed")
    # 方法 1 沒通過：維持原本的 b2_fail 證據保存 R4，不執行 R4-reply
    add("h_r4reply_m1_fail", lambda r: [("退出碼 1", r["rc"] == 1), ("R4 不通過", step_ok(r, "R4") is False), ("沒有 R4-reply 步驟", step_ok(r, "R4-reply") is None)], sessions=False)
    return out



# ---------- 完整入口情境（E:） ----------
RUNS_E = ROOT / ".scratch" / "b2-offline" / "entry"
NODE_BIN = "/opt/homebrew/bin/node"
CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
B2_SRC_TEXT = (PLAN / "b2.sh").read_text(encoding="utf-8")
MAIN_MARK = "# ================= 主流程 ================="


def b2_const(name):
    m = re.search(rf"^typeset -g {name}=(\S+)\s*(#.*)?$", B2_SRC_TEXT, re.M)
    assert m, name
    return m.group(1)


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def port_listening(port):
    s = socket.socket()
    s.settimeout(1)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def e_ctx(name, break_docker=False, src_path=None):
    d = RUNS_E / name
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    ctx = dict(name=name, dir=d, root=d / "root", ports=(free_port(), free_port()), manifest=d / "model.manifest", docker=d / "docker",
               entry=d / "b2.entry.zsh", tokens={}, runs=[])
    ctx["root"].mkdir()
    put(ctx["manifest"], '{"layers":[]}')
    src = (src_path or (PLAN / "b2.sh")).read_text(encoding="utf-8")
    i = src.index(MAIN_MARK)
    q = shlex.quote
    real_root = str(ROOT)
    override = f"""
# ===== 測試覆寫（只存在於這支暫時腳本；b2.sh 本身沒有任何測試用開關） =====
ROOT={q(str(ctx['root']))}
HERE={q(str(PLAN))}; LIB=$HERE/清理保護最小測試/b2_cleanup_lib.zsh; TOOLS=$HERE/b2_tools.py
TEMPLATE={q(str(ROOT))}/2026-11-19_G3官方doctor候選_程序識別/config-template.json
DOCTOR_BASELINE={q(str(BASELINE))}
UI_DIR=$HERE/ui-driver; UI_DRIVER=$UI_DIR/b2_ui_driver.mjs
F4_CLOSE_DRIVER=$HERE/F階段/b2_f4_close.mjs
BATCHES=$ROOT/.scratch/b2/batches
{'' if break_docker else 'D=' + q(str(HERE / 'fake_docker.zsh'))}
OLLAMA={q(str(HERE / "fake_ollama.zsh"))}
MODEL_MANIFEST={q(str(ctx['manifest']))}
OLLAMA_PORT={ctx['ports'][0]}; GW_PORT={ctx['ports'][1]}
PROC_PATTERN='fake_ollama'
MEM_MIN_PCT=0
T_UI_CONNECT=30; T_UI_SPAWN=30; T_UI_TURN=12; T_UI_SAVE=20; UI_OUTER=200; UI_KILL_GRACE=5; F_CLOSE_RPC_TIMEOUT=12; F_CLOSE_OUTER=60; F_CLOSE_POLL_SECS=2
# 保險：真實的 docker／Ollama／專案目錄／帳冊目錄就立刻結束，不進入主流程
if [[ $D != */b2離線測試/fake_docker.zsh || $OLLAMA != */b2離線測試/fake_ollama.zsh || $ROOT == {q(real_root)} || $BATCHES == {q(real_root)}/.scratch/b2/batches ]]; then
  print -u2 "E: 測試覆寫沒有完全生效（D=$D OLLAMA=$OLLAMA），不進入主流程"; exit 97
fi
"""
    ctx["entry"].write_text(src[:i] + override + src[i:], encoding="utf-8")
    return ctx


def e_auth(ctx, stage="R", **over):
    extra = ["--stage", stage] if stage == "F" else []
    rc, _, out, err = tool("env-fingerprint", PLAN, NODE_BIN, CHROME_BIN, ctx["manifest"], b2_const("IMAGE"), b2_const("MODEL"), b2_const("OLLAMA_VERSION"), *extra)
    assert rc == 0, err
    env_name = "env_f.json" if stage == "F" else "env.json"
    env = put(ctx["dir"] / env_name, out)
    if stage == "F":
        rc, draft, _, derr = tool("auth-draft", env, "--stage", "F")
        assert rc == 0, derr
        draft.update(batch_id="f-batch-1", approval_text="F 階段測試核准", approved_by="tester", approved_at=NOW_FN(-120),
                     valid_from=NOW_FN(-60), valid_until=NOW_FN(60), max_runs=3, executor="agent", stop_conditions=["清理失敗"])
        for k, v in over.items():
            if v is DEL:
                draft.pop(k, None)
            else:
                draft[k] = v
        auth_name = over.get("_name", "auth_f")
        draft.pop("_name", None)
        return put(ctx["dir"] / f"{auth_name}.json", json.dumps(draft, ensure_ascii=False))
    return mk_auth(ctx["dir"], env, **over)


def e_snapshot_leftovers(ctx, pgid):
    """唯讀快照：透過 /bin/ps 查詢同 pgid 與本情境殘留程序及測試連接埠，絕不送任何訊號；ps 查詢失敗直接 raise。"""
    out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,pgid=,stat=,command="], capture_output=True, text=True, check=True).stdout
    own_pid = os.getpid()
    dir_needle = str(ctx["dir"])
    pgid_pids, matching_pids = [], []
    pgid_details, matching_details = [], []
    for line in out.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)(?:\s+(.*))?$", line)
        if not m:
            continue
        pid, pg, stat, cmd = int(m.group(1)), int(m.group(2)), m.group(3), (m.group(4) or "")
        if pid == own_pid:
            continue
        if pgid is not None and pg == pgid:
            pgid_pids.append(pid)
            pgid_details.append((pid, stat, cmd))
        if dir_needle in cmd or "fake_ollama.py serve" in cmd or "fake_ollama.zsh serve" in cmd:
            matching_pids.append(pid)
            matching_details.append((pid, stat, cmd))
    ports = [port for port in ctx["ports"] if port_listening(port)]
    return dict(pgid_pids=pgid_pids, matching_pids=matching_pids, ports=ports,
                pgid_details=pgid_details, matching_details=matching_details)


def _snap_clean(snap):
    return isinstance(snap, dict) and snap["pgid_pids"] == [] and snap["matching_pids"] == [] and snap["ports"] == []


def e_run(ctx, label, args=("R",), auth=None, executor="agent", gw_mode="", sig=None, sig_when=None, drop=(), ollama_version=None, ollama_cli="", extra_env=None, auth_var=None):
    time.sleep(1.1)   # RUN_ID 以秒為單位；每次執行至少相隔一秒
    runs_dir = ctx["root"] / ".scratch" / "b2" / "runs"
    before = set(os.listdir(runs_dir)) if runs_dir.exists() else set()
    avar = auth_var or ("B2_F_AUTH" if args and args[0] == "F" else "B2_R_AUTH")
    env = dict(ENV, B2_EXECUTOR=executor, FAKE_DOCKER_GW="1", FAKE_DOCKER_DIR=str(ctx["docker"]), FAKE_NODE=NODE_BIN,
               FAKE_GATEWAY_JS=str(PLAN / "ui-driver" / "fake-ui" / "fake_gateway.mjs"), FAKE_DOCTOR_JSON=str(BASELINE), FAKE_GW_MODE=gw_mode,
               FAKE_OLLAMA_VERSION=ollama_version or b2_const("OLLAMA_VERSION"), FAKE_OLLAMA_CLI_FORMAT=ollama_cli, FAKE_OLLAMA_MODEL=b2_const("MODEL"))
    env.pop("B2_R_AUTH", None)
    env.pop("B2_F_AUTH", None)
    if auth is not None:
        env[avar] = str(auth)
    if extra_env:
        env.update(extra_env)
    for k in drop:
        env.pop(k, None)
    pre_cleanup = None
    post_cleanup = None
    pgid = None
    with open(ctx["dir"] / f"{label}.stdout.txt", "w") as fo, open(ctx["dir"] / f"{label}.stderr.txt", "w") as fe:
        p = subprocess.Popen(["/bin/zsh", str(ctx["entry"]), *args], env=env, cwd=ctx["dir"], start_new_session=True, stdout=fo, stderr=fe)
        pgid = p.pid
        try:
            if sig:
                wait_until(lambda: sig_when(runs_dir), 120)
                time.sleep(4)
                os.kill(p.pid, sig)
            p.wait(timeout=600)
            # 先唯讀快照受測腳本結束當下的真實殘留狀態（在執行 killpg 之前，絕不送任何訊號）
            pre_cleanup = e_snapshot_leftovers(ctx, pgid)
        finally:
            sent_sig = False
            try:
                os.killpg(pgid, signal.SIGKILL)   # 安全網：終止本筆程序群組（b2.sh 的子程序都在裡面）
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
            post_cleanup = e_snapshot_leftovers(ctx, pgid)
            if sent_sig and (post_cleanup["pgid_pids"] or post_cleanup["matching_pids"]):
                deadline = time.time() + 1.5
                while time.time() < deadline and (post_cleanup["pgid_pids"] or post_cleanup["matching_pids"]):
                    time.sleep(0.1)
                    post_cleanup = e_snapshot_leftovers(ctx, pgid)
    new = sorted(set(os.listdir(runs_dir)) - before) if runs_dir.exists() else []
    work = runs_dir / new[0] if new else None
    tok = ctx["docker"] / "gw" / "token"
    token = tok.read_text().strip() if tok.exists() else None
    if token:
        ctx["tokens"][label] = token
    summary = json.loads(read(work / "summary.json")) if work and (work / "summary.json").exists() else None
    steps, _ = jsonl(work / "steps.jsonl") if work else ([], 0)
    report, _ = jsonl(work / "cleanup-report.jsonl") if work else ([], 0)
    res = dict(label=label, rc=p.returncode, pgid=pgid, pre_cleanup=pre_cleanup, post_cleanup=post_cleanup,
               work=work, new=new, summary=summary, steps=steps, report=report, token=token,
               stdout=read(ctx["dir"] / f"{label}.stdout.txt"), stderr=read(ctx["dir"] / f"{label}.stderr.txt"),
               calls=read(ctx["docker"] / "calls.log").splitlines())
    ctx["runs"].append(res)
    return res


def e_hygiene(ctx, res=None):
    """安全網補清並回傳 (殘留程序 pid 清單, 仍在監聽的連接埠)；若傳入 res，同時併入 killpg 前後快照（pre_cleanup／post_cleanup）。"""
    left_after = kill_matching(str(ctx["dir"])) + kill_matching("fake_ollama.py serve") + kill_matching("fake_ollama.zsh serve")
    if left_after:
        time.sleep(0.3)
    ports_after = [p for p in ctx["ports"] if port_listening(p)]
    if res is None:
        return left_after, ports_after
    pre = res.get("pre_cleanup") or {}
    post = res.get("post_cleanup") or {}
    left = sorted(set(list(pre.get("pgid_pids", [])) + list(pre.get("matching_pids", []))
                      + list(post.get("pgid_pids", [])) + list(post.get("matching_pids", []))
                      + left_after))
    ports = sorted(set(list(pre.get("ports", [])) + list(post.get("ports", [])) + ports_after))
    return left, ports


def tree_digest(root):
    h = {}
    for dp, _d, fns in os.walk(root):
        for n in sorted(fns):
            f = pathlib.Path(dp) / n
            h[str(f.relative_to(root))] = hashlib.sha256(f.read_bytes()).hexdigest() if f.is_file() and not f.is_symlink() else "link"
    return h


def ledger_events(ctx, batch="batch-1"):
    return jsonl(ctx["root"] / ".scratch" / "b2" / "batches" / batch / "ledger.jsonl")[0]


def rj(work, *path, sub="R3-ui"):
    try:
        d = json.loads(read(work / "evidence" / sub / "result.json"))
    except json.JSONDecodeError:
        return None
    for k in path:
        d = d.get(k) if isinstance(d, dict) else None
    return d


def e_summary_ok(res):
    return bool(res["summary"]) and res["summary"]["R 整體"].startswith("通過")


def e_run_checks(ctx, res):
    """每次完整執行（成功或失敗）結束後都要成立的條件：清理完成、killpg 前即無殘留程序與連接埠，且收尾後亦零殘留。"""
    pre = res.get("pre_cleanup")
    post = res.get("post_cleanup")
    after_left, after_ports = e_hygiene(ctx)
    work = res["work"]
    pre_procs_ok = isinstance(pre, dict) and pre["pgid_pids"] == [] and pre["matching_pids"] == []
    pre_ports_ok = isinstance(pre, dict) and pre["ports"] == []
    post_ok = _snap_clean(post) and not after_left and not after_ports
    return [(f"[{res['label']}] 清理沒有失敗（exit 報告 cleanup_failed=0）", bool(work) and rep_ok(dict(report=res["report"]), "exit", "cleanup_failed=0")),
            (f"[{res['label']}] killpg 前沒有殘留程序（同群組 pgid_pids 與情境 matching_pids 皆空）", pre_procs_ok),
            (f"[{res['label']}] killpg 前兩個測試連接埠都沒有監聽", pre_ports_ok),
            (f"[{res['label']}] 收尾後沒有殘留程序與測試連接埠（post_cleanup 與 e_hygiene 皆空）", post_ok),
            (f"[{res['label']}] 資料目錄已刪除", bool(work) and not (work / "browser-profile").exists() and not (work / "f4-browser-profile").exists()),
            (f"[{res['label']}] 結果目錄裡搜不到本次的 token", bool(res["token"]) and bool(work) and not tree_has(work, res["token"].encode()))]


def sc_entry_runs():
    """E1（B6、C4、D3、E1）連續執行兩次都通過；max_runs 用完後第三次被拒絕（D1、D5）。"""
    names = ("e_two_runs", "e_max_runs_exhausted")
    if not want(*names):
        return []
    ctx = e_ctx("e_two_runs")
    auth = e_auth(ctx, max_runs=2)
    r1 = e_run(ctx, "run1", auth=auth)
    digest1 = tree_digest(r1["work"]) if r1["work"] else {}
    c1 = e_run_checks(ctx, r1)
    r2 = e_run(ctx, "run2", auth=auth)
    c2 = e_run_checks(ctx, r2)
    w1, w2 = r1["work"], r2["work"]
    ev = ledger_events(ctx)
    task = lambda w: read(w / "evidence" / "R3.task.txt")
    code = lambda w: (re.search(r"B2R-[0-9-]+", task(w)) or [None])[0]
    checks = c1 + c2 + [
        ("兩次都以 99 結束", r1["rc"] == 99 and r2["rc"] == 99),
        ("兩次 summary.json 的 R 整體都是通過", e_summary_ok(r1) and e_summary_ok(r2)),
        ("兩次的 R3、R4-reply 都通過", all(step_ok(dict(steps=r["steps"]), s) is True for r in (r1, r2) for s in ("R-auth", "R0", "R1", "R2", "R3", "R4", "R4-reply"))),
        ("兩次的結果目錄不同", bool(w1 and w2) and w1 != w2),
        ("兩次的 token 不同", bool(r1["token"] and r2["token"]) and r1["token"] != r2["token"]),
        ("兩次的瀏覽器資料目錄不同（登記的路徑）", read(w1 / "browser.planned").strip() != read(w2 / "browser.planned").strip() and read(w1 / "browser.planned").strip() == str(w1 / "browser-profile")),
        ("兩次的 acpx session id 不同", rj(w1, "task", "acpx_session_id") and rj(w1, "task", "acpx_session_id") != rj(w2, "task", "acpx_session_id")),
        ("兩次的工作階段 key 不同", rj(w1, "spawn", "session_key") and rj(w1, "spawn", "session_key") != rj(w2, "spawn", "session_key")),
        ("兩次的代碼不同", code(w1) and code(w1) != code(w2)),
        ("任務文字內容與原本的 R3 任務文字相同（代碼換成本次的）", task(w1).rstrip("\n") == HTASK.replace(HNONCE, code(w1) or "?")),
        ("第一次的結果目錄在第二次之後內容不變（逐檔雜湊）", bool(digest1) and tree_digest(w1) == digest1),
        ("瀏覽器程式確認 Chrome 已關閉", rj(w1, "browser", "closed_confirmed") is True and rj(w2, "browser", "closed_confirmed") is True),
        ("帳冊有兩筆開始、兩筆結束", [e["event"] for e in ev] == ["start", "end", "start", "end"]),
        ("帳冊的結束紀錄：原始與最終退出碼 99、清理沒有失敗、瀏覽器程式退出碼 0、沒有停止批次",
         all(e["orig"] == 99 and e["final"] == 99 and e["cleanup_failed"] == 0 and e["ui_exit"] == 0 and e["stop_batch"] is None for e in ev if e["event"] == "end")),
        ("摘要的授權段落：第 1、2 次", (r1["summary"]["授權"]["seq"], r2["summary"]["授權"]["seq"]) == (1, 2)),
        ("沒有任何一次呼叫真實路徑的 docker（呼叫紀錄不含 token）", not any(r["token"] in "\n".join(r["calls"]) for r in (r1, r2)))]
    out = [(dict(name="e_two_runs", rc=r2["rc"], steps=r2["steps"], report=r2["report"], calls=[], containers=[]), checks)]
    # 第三次：max_runs 用完
    r3 = e_run(ctx, "run3", auth=auth)
    left, ports = e_hygiene(ctx, r3)
    w3 = r3["work"]
    res3 = json.loads(read(w3 / "auth-result.json") or "{}") if w3 else {}
    ev3 = ledger_events(ctx)
    checks3 = [
        ("退出碼 1（R-auth 失敗）", r3["rc"] == 1), ("R-auth 記為失敗", step_ok(dict(steps=r3["steps"]), "R-auth") is False),
        ("結果目錄留下拒絕原因（auth-result.json 指出次數用完）", res3.get("ok") is False and any("max_runs" in p or "次數" in p or "已開始" in p for p in res3.get("problems", []))),
        ("沒有建立或啟動容器（新增的 docker 呼叫只有清理的唯讀查詢）", all(c.split()[0] in ("inspect", "ps") for c in r3["calls"][len(r2["calls"]):])),
        ("沒有啟動假 Ollama（沒有 model-server.log）", not (w3 / "model-server.log").exists()),
        ("沒有啟動瀏覽器（沒有 browser.planned 與 R3-ui 目錄）", not (w3 / "browser.planned").exists() and not (w3 / "evidence" / "R3-ui").exists()),
        ("killpg 前後都沒有殘留程序、連接埠沒有監聽", _snap_clean(r3["pre_cleanup"]) and _snap_clean(r3["post_cleanup"]) and not left and not ports),
        ("帳冊沒有新增紀錄", len(ev3) == 4)]
    out.append((dict(name="e_max_runs_exhausted", rc=r3["rc"], steps=r3["steps"], report=r3["report"], calls=[], containers=[]), checks3))
    return [x for x in out if want(x[0]["name"])] if SELECT else out


def sc_entry_fail_then_pass():
    """E3（B7、D3）第一次功能失敗（假 Gateway 的回合不完成 → 瀏覽器程式 45）且清理完成，第二次改回正常後通過。"""
    if not want("e_fail_then_pass"):
        return []
    ctx = e_ctx("e_fail_then_pass")
    auth = e_auth(ctx, max_runs=3)
    r1 = e_run(ctx, "run1", auth=auth, gw_mode="turn-timeout")
    c1 = e_run_checks(ctx, r1)
    digest1 = tree_digest(r1["work"])
    r2 = e_run(ctx, "run2", auth=auth)
    c2 = e_run_checks(ctx, r2)
    ev = ledger_events(ctx)
    ends = [e for e in ev if e["event"] == "end"]
    checks = c1 + c2 + [
        ("第一次退出碼 1、R3 不通過且訊息含 45", r1["rc"] == 1 and step_ok(dict(steps=r1["steps"]), "R3") is False
         and "45" in next(s["detail"] for s in r1["steps"] if s["step"] == "R3")),
        ("第一次沒有進入 R4（失敗在 R3）", step_ok(dict(steps=r1["steps"]), "R4") is None),
        ("第二次退出碼 99 且通過", r2["rc"] == 99 and e_summary_ok(r2)),
        ("第一次的失敗結果仍在、內容不變（逐檔雜湊）", tree_digest(r1["work"]) == digest1 and (r1["work"] / "summary.json").exists()),
        ("第一次的 summary 是不通過", r1["summary"]["R 整體"] == "不通過"),
        ("帳冊：第一次結束紀錄的瀏覽器程式退出碼是 45、沒有停止批次", ends[0]["ui_exit"] == 45 and ends[0]["stop_batch"] is None),
        ("帳冊：兩筆開始、兩筆結束", [e["event"] for e in ev] == ["start", "end", "start", "end"])]
    return [(dict(name="e_fail_then_pass", rc=r2["rc"], steps=r2["steps"], report=r2["report"], calls=[], containers=[]), checks)]


def sc_entry_ollama_version():
    """第十版：Ollama 版本是最低版本限制。較新的版本（真實 Ollama 在沒有服務時的 --version 格式）整個 R 通過；較舊的在 R0 拒絕，不啟動 Ollama。"""
    names = ("e_ollama_newer", "e_ollama_older")
    if not want(*names):
        return []
    ctx = e_ctx("e_ollama_version")
    auth = e_auth(ctx, max_runs=2)
    minimum = b2_const("OLLAMA_VERSION")
    detail = lambda r, step: next((s["detail"] for s in r["steps"] if s["step"] == step), "")
    r1 = e_run(ctx, "newer", auth=auth, ollama_version="0.40.21", ollama_cli="no-server")
    w1 = r1["work"]
    checks1 = e_run_checks(ctx, r1) + [
        ("退出碼 99 且 R 整體通過", r1["rc"] == 99 and e_summary_ok(r1)),
        ("R0 通過，說明記下實際版本 0.40.21 與最低版本", step_ok(dict(steps=r1["steps"]), "R0") is True and "0.40.21" in detail(r1, "R0") and minimum in detail(r1, "R0")),
        ("R1 通過，說明記下服務版本 0.40.21", step_ok(dict(steps=r1["steps"]), "R1") is True and "0.40.21" in detail(r1, "R1")),
        ("保存的 R1-version.json 是服務回報的 0.40.21", bool(w1) and json.loads(read(w1 / "evidence" / "R1-version.json") or "{}").get("version") == "0.40.21"),
        ("授權檔與 env.json 的 ollama 欄位仍是腳本寫定的最低版本", bool(w1) and json.loads(read(w1 / "env.json") or "{}").get("environment", {}).get("ollama") == minimum)]
    out = [(dict(name="e_ollama_newer", rc=r1["rc"], steps=r1["steps"], report=r1["report"], calls=[], containers=[]), checks1)]
    r2 = e_run(ctx, "older", auth=auth, ollama_version="0.40.17")
    left, ports = e_hygiene(ctx, r2)
    w2 = r2["work"]
    ends = [e for e in ledger_events(ctx) if e["event"] == "end"]
    checks2 = [
        ("退出碼 1", r2["rc"] == 1),
        ("R-auth 通過（授權檢查不核對實際版本）", step_ok(dict(steps=r2["steps"]), "R-auth") is True),
        ("R0 不通過，說明指出 0.40.17 低於最低版本", step_ok(dict(steps=r2["steps"]), "R0") is False and "0.40.17" in detail(r2, "R0") and "低於" in detail(r2, "R0") and minimum in detail(r2, "R0")),
        ("沒有進入 R1", step_ok(dict(steps=r2["steps"]), "R1") is None),
        ("沒有啟動假 Ollama（沒有 model-server.log）", bool(w2) and not (w2 / "model-server.log").exists()),
        ("沒有建立或啟動容器（新增的 docker 呼叫只有唯讀查詢）", all(c.split()[0] in ("inspect", "ps", "image") for c in r2["calls"][len(r1["calls"]):])),
        ("清理沒有失敗", bool(w2) and rep_ok(dict(report=r2["report"]), "exit", "cleanup_failed=0")),
        ("killpg 前後都沒有殘留程序、連接埠沒有監聽", _snap_clean(r2["pre_cleanup"]) and _snap_clean(r2["post_cleanup"]) and not left and not ports),
        ("帳冊：第二筆結束紀錄退出碼 1、沒有停止批次", len(ends) == 2 and ends[1]["orig"] == 1 and ends[1]["stop_batch"] is None)]
    out.append((dict(name="e_ollama_older", rc=r2["rc"], steps=r2["steps"], report=r2["report"], calls=[], containers=[]), checks2))
    return [x for x in out if want(x[0]["name"])] if SELECT else out


def sc_entry_int():
    """E4（D4、B2）第一次執行中途收到 INT：清理完成、退出 130；第二次被拒絕。"""
    if not want("e_int_then_rejected"):
        return []
    ctx = e_ctx("e_int_then_rejected")
    auth = e_auth(ctx, max_runs=3)
    ready = lambda runs_dir: any((d / "evidence" / "R3-ui" / "browser.json").exists() for d in runs_dir.glob("R-*"))
    r1 = e_run(ctx, "run1", auth=auth, gw_mode="slow", sig=I, sig_when=ready)
    c1 = e_run_checks(ctx, r1)
    r2 = e_run(ctx, "run2", auth=auth)
    left, ports = e_hygiene(ctx, r2)
    ev = ledger_events(ctx)
    res2 = json.loads(read(r2["work"] / "auth-result.json") or "{}") if r2["work"] else {}
    checks = c1 + [
        ("第一次退出碼 130", r1["rc"] == 130),
        ("第一次已啟動瀏覽器並登記", bool(r1["work"]) and (r1["work"] / "browser.planned").exists() and (r1["work"] / "evidence" / "R3-ui" / "browser.json").exists()),
        ("第一次沒有 R3 結果", step_ok(dict(steps=r1["steps"]), "R3") is None),
        ("帳冊：第一次的結束紀錄原始退出碼 130 並停止批次", ev[1]["event"] == "end" and ev[1]["orig"] == 130 and bool(ev[1]["stop_batch"])),
        ("第二次被拒絕（退出碼 1、R-auth 不通過）", r2["rc"] == 1 and step_ok(dict(steps=r2["steps"]), "R-auth") is False),
        ("拒絕原因指出前一次被中止／停止批次", res2.get("ok") is False and any("130" in p or "停止" in p or "中止" in p for p in res2.get("problems", []))),
        ("第二次沒有啟動任何資源", not (r2["work"] / "browser.planned").exists() and not any(c.startswith("create ") for c in r2["calls"][len(r1["calls"]):])),
        ("killpg 前後都沒有殘留程序、連接埠沒有監聽", _snap_clean(r2["pre_cleanup"]) and _snap_clean(r2["post_cleanup"]) and not left and not ports),
        ("帳冊沒有新增開始紀錄", [e["event"] for e in ev] == ["start", "end"])]
    return [(dict(name="e_int_then_rejected", rc=r1["rc"], steps=r1["steps"], report=r1["report"], calls=[], containers=[]), checks)]


def sc_entry_args():
    """E5（E2）：參數不是 R、缺授權檔路徑或執行者宣告：以 64 結束，沒有建立結果目錄；以及保險：真實 docker 路徑會讓暫時腳本以 97 結束。"""
    out = []
    if want("e_exit64"):
        ctx = e_ctx("e_exit64")
        auth = e_auth(ctx)
        cases = [("參數是 X", dict(args=("X",), auth=auth)), ("沒有參數", dict(args=(), auth=auth)), ("多一個參數", dict(args=("R", "x"), auth=auth)),
                 ("缺 B2_R_AUTH", dict(auth=None)), ("缺 B2_EXECUTOR", dict(auth=auth, drop=("B2_EXECUTOR",))),
                 ("B2_R_AUTH 指到不存在的檔案", dict(auth=ctx["dir"] / "no-such-auth.json"))]
        checks = []
        for i, (label, kw) in enumerate(cases):
            r = e_run(ctx, f"case{i}", **kw)
            left, ports = e_hygiene(ctx, r)
            checks.append((f"{label}：以 64 結束且沒有建立結果目錄", r["rc"] == 64 and not r["new"] and not (ctx["root"] / ".scratch" / "b2" / "runs").exists()))
            checks.append((f"{label}：沒有呼叫 docker，且 killpg 前後無殘留程序與連接埠",
                           not r["calls"] and _snap_clean(r["pre_cleanup"]) and _snap_clean(r["post_cleanup"]) and not left and not ports))
        out.append((dict(name="e_exit64", rc=64, steps=[], report=[], calls=[], containers=[]), checks))
    if want("e_guard"):
        ctx = e_ctx("e_guard", break_docker=True)
        auth = e_auth(ctx)
        r = e_run(ctx, "run1", auth=auth)
        left, ports = e_hygiene(ctx, r)
        out.append((dict(name="e_guard", rc=r["rc"], steps=[], report=[], calls=[], containers=[]), [
            ("D 沒有被覆寫時，暫時腳本以 97 結束", r["rc"] == 97),
            ("沒有進入主流程（沒有結果目錄、沒有 docker 呼叫、killpg 前後無殘留）",
             not r["new"] and not r["calls"] and _snap_clean(r["pre_cleanup"]) and _snap_clean(r["post_cleanup"]) and not left and not ports),
            ("b2.sh 本身沒有任何測試用開關（不含 FAKE_、H_、E_ 開頭的環境變數）", not re.search(r"FAKE_|\bH_[A-Z]|\bE_[A-Z]", B2_SRC_TEXT))]))
    return out


# ---------- M3：主工作階段 sessions.create 單元、R2 測試殼、入口對照與變異驗證 ----------
def sc_m3_session_create():
    """b2_tools.py check-session-create 單元測試。"""
    if not want("tools_m3_session_create"):
        return []
    work = fresh("tools_m3_session_create")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))
    key = "agent:probe:main"
    valid_m2 = {
        "ok": True,
        "key": key,
        "sessionId": "74f976c6-8edc-45bd-89bb-a8e21c4c362f",
        "entry": {"sessionId": "74f976c6-8edc-45bd-89bb-a8e21c4c362f", "spawnDepth": 0},
        "runStarted": False,
        "publicRead": False,
        "resolved": {"modelProvider": "labollama", "model": "qwen3.6:35b-mlx"},
    }
    rc, j, out, _ = tool("check-session-create", put(work / "valid_m2.json", json.dumps(valid_m2)), key)
    c("真實 M2 格式 JSON：結束碼 0、valid=true、ok=true、key 與 sessionId 相符",
      rc == 0 and j is not None and j.get("valid") is True and j.get("ok") is True
      and j.get("key") == key and j.get("sessionId") == valid_m2["sessionId"] and j.get("problems") == []
      and len(out.strip().splitlines()) == 1)

    for label, err_val in (("None", None), ("False", False), ("空字串", ""), ("空物件", {}), ("空陣列", [])):
        d = dict(valid_m2, error=err_val)
        rc, j, _, _ = tool("check-session-create", put(work / f"empty_err_{len(checks)}.json", json.dumps(d)), key)
        c(f"空 error ({label})：通過", rc == 0 and j is not None and j.get("ok") is True)

    bad_cases = [
        ("ok 為 false", dict(valid_m2, ok=False)),
        ("ok 為整數 1（非嚴格布林）", dict(valid_m2, ok=1)),
        ("缺 ok 欄位", {k: v for k, v in valid_m2.items() if k != "ok"}),
        ("error 為非空字串", dict(valid_m2, error="FORBIDDEN")),
        ("error 為物件", dict(valid_m2, error={"code": "INVALID_REQUEST"})),
        ("error 為非空陣列", dict(valid_m2, error=["boom"])),
        ("error 為 true", dict(valid_m2, error=True)),
        ("error 為數字 0（非允許空值）", dict(valid_m2, error=0)),
        ("key 不符預期", dict(valid_m2, key="agent:other:main")),
        ("缺 key 欄位", {k: v for k, v in valid_m2.items() if k != "key"}),
        ("缺 sessionId 欄位", {k: v for k, v in valid_m2.items() if k != "sessionId"}),
        ("sessionId 為空字串", dict(valid_m2, sessionId="")),
        ("sessionId 只有空白", dict(valid_m2, sessionId="   \t\n")),
        ("sessionId 為 null", dict(valid_m2, sessionId=None)),
        ("sessionId 為數字", dict(valid_m2, sessionId=12345)),
        ("最外層是陣列", [valid_m2]),
    ]
    for i, (label, doc) in enumerate(bad_cases):
        rc, j, _, _ = tool("check-session-create", put(work / f"bad_{i}.json", json.dumps(doc)), key)
        c(f"拒絕（{label}）：結束碼 1、ok=false、有 problems",
          rc == 1 and j is not None and j.get("ok") is False and j.get("valid") is False and bool(j.get("problems")))

    for label, text in (("不是 JSON", "{broken"), ("空檔", "  \n")):
        rc, j, _, _ = tool("check-session-create", put(work / f"raw_{len(checks)}.json", text), key)
        c(f"拒絕（{label}）：結束碼 1", rc == 1 and j is not None and j.get("ok") is False)

    rc, j, _, _ = tool("check-session-create", work / "missing.json", key)
    c("拒絕（檔案不存在）：結束碼 1", rc == 1 and j is not None and j.get("ok") is False)

    for label, argv in (("參數不足（0 個）", ()), ("參數不足（1 個）", (work / "valid_m2.json",)), ("expected_key 為空字串", (work / "valid_m2.json", ""))):
        rc, _, _, _ = tool("check-session-create", *argv)
        c(f"{label}：結束碼 2", rc == 2)

    return [(dict(name="tools_m3_session_create", rc=None), checks)]


def _start_tiny_ollama_http(port):
    """在指定埠啟動僅提供 /api/version 的輕量 HTTP 伺服器，供測試殼跑完整 b2sh_r2 用。"""
    class _H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path == "/api/version":
                body = b'{"version":"0.40.18"}'
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), _H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    return srv


def _run_r2_harness(name, mode="", extra_env=None):
    """以不改動 harness.zsh 的方式，沿用相同切割／載入 b2.sh 函式定義模式實跑 b2sh_r2()。"""
    work = fresh(name)
    ollama_port = free_port()
    gw_port = free_port()
    srv = _start_tiny_ollama_http(ollama_port)
    q = shlex.quote
    script = work / "harness_r2.zsh"
    script.write_text(f"""#!/bin/zsh
SCEN=$1; W=$2
H_DIR={q(str(HERE))}; REAL={q(str(PLAN))}
sed '/^# ================= 主流程/,$d' $REAL/b2.sh > $W/b2.defs.zsh
source $W/b2.defs.zsh
HERE=$REAL; ROOT={q(str(ROOT))}
LIB=$REAL/清理保護最小測試/b2_cleanup_lib.zsh; TOOLS=$REAL/b2_tools.py
TEMPLATE={q(str(ROOT))}/2026-11-19_G3官方doctor候選_程序識別/config-template.json
DOCTOR_BASELINE={q(str(BASELINE))}
D=$H_DIR/fake_docker.zsh; OLLAMA=/usr/bin/false
NODE={q(NODE_BIN)}; UI_DRIVER=$H_DIR/fake_ui_driver.zsh; CHROME={q(CHROME_BIN)}; UI_DIR=$REAL/ui-driver
PS_BIN=/bin/ps
OLLAMA_PORT={ollama_port}; GW_PORT={gw_port}; MEM_MIN_PCT=0; GW_WAIT=15
export FAKE_DOCKER_DIR=$W/fake-docker
mkdir -p $FAKE_DOCKER_DIR/containers
RUN_ID=H-$SCEN; WORK=$W
EV=$WORK/evidence; DIAG=$WORK/diag; CHK=$WORK/cleanup-check
STEPS=$WORK/steps.jsonl; T_OUT=$WORK/.b2sh-out; T_ERR=$WORK/.b2sh-err
NAME=dot-b2-$RUN_ID; NONCE=B2R-harness
mkdir -p $EV $DIAG $CHK
: > $STEPS; : > $T_OUT; : > $T_ERR
source $LIB
b2_init_state $WORK
eval "$(grep -E "^trap '" $REAL/b2.sh)"
b2_start_watchdog 120
sleep 1234 & b2_register pid $! "sleep 1234"
print ready > $WORK/marker
b2sh_r2
print after >> $WORK/marker
""", encoding="utf-8")
    script.chmod(0o755)
    env = dict(
        ENV,
        FAKE_DOCKER_MODE=mode,
        FAKE_DOCKER_GW="1",
        FAKE_NODE=NODE_BIN,
        FAKE_GATEWAY_JS=str(PLAN / "ui-driver" / "fake-ui" / "fake_gateway.mjs"),
        FAKE_DOCTOR_JSON=str(BASELINE),
        **(extra_env or {}),
    )
    t0 = time.time()
    try:
        with open(work / "stdout.txt", "w") as fo, open(work / "stderr.txt", "w") as fe:
            p = subprocess.Popen(["/bin/zsh", str(script), name, str(work)], env=env, start_new_session=True, stdout=fo, stderr=fe)
            p.wait(timeout=120)
        elapsed = time.time() - t0
    finally:
        srv.shutdown()
        srv.server_close()
    steps, bad_steps = jsonl(work / "steps.jsonl")
    report, bad_report = jsonl(work / "cleanup-report.jsonl")
    summary = json.loads(read(work / "summary.json")) if (work / "summary.json").exists() else None
    cdir = work / "fake-docker" / "containers"
    leftover = []
    for pid in subprocess.run(["pgrep", "-f", "sleep (1234|30|60)$"], capture_output=True, text=True).stdout.split():
        try:
            if os.getpgid(int(pid)) == p.pid:
                leftover.append(pid)
        except ProcessLookupError:
            pass
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    ui_leftover = kill_matching(str(work))
    time.sleep(0.2)
    ports_left = [pt for pt in (ollama_port, gw_port) if port_listening(pt)]
    return dict(
        name=name, work=work, rc=p.returncode, steps=steps, report=report, summary=summary,
        bad_json_lines=bad_steps + bad_report, marker=read(work / "marker").split(),
        containers=sorted(f.name[:12] for f in cdir.iterdir()) if cdir.exists() else [],
        calls=read(work / "fake-docker" / "calls.log").splitlines(), leftover=leftover,
        ui_leftover=ui_leftover, pgid_leftover=[], ports_left=ports_left,
        profile_exists=(work / "browser-profile").exists(), elapsed=elapsed,
        stderr=read(work / "stderr.txt").strip(),
    )


def sc_h_r2_session_create():
    """測試殼層：真實 b2sh_r2() 的 sessions.create 失敗路徑與正常路徑。"""
    out = []
    fail_cases = [
        ("h_r2_sc_cli_fail", dict(mode="session_create_fail"), "sessions.create 失敗"),
        ("h_r2_sc_bad_json", dict(mode="session_create_bad_json"), "驗證不通過"),
        ("h_r2_sc_rejected", dict(mode="session_create_rejected"), "驗證不通過"),
        ("h_r2_sc_wrong_key", dict(mode="session_create_wrong_key"), "驗證不通過"),
        ("h_r2_sc_error_field", dict(extra_env={"FAKE_SESSION_CREATE_MODE": "error_field"}), "驗證不通過"),
        ("h_r2_sc_empty_sid", dict(extra_env={"FAKE_SESSION_CREATE_MODE": "empty_sid"}), "驗證不通過"),
    ]
    for name, kw, expect_detail in fail_cases:
        if not want(name):
            continue
        r = _run_r2_harness(name, **kw)
        detail = next((s["detail"] for s in r["steps"] if s["step"] == "R2"), "")
        checks = common(r) + [
            ("退出碼 1", r["rc"] == 1),
            ("R2 記為失敗", step_ok(r, "R2") is False),
            (f"R2 失敗原因含「{expect_detail}」", expect_detail in detail),
            ("沒有進入 R3", step_ok(r, "R3") is None),
            ("沒有進入 marker after", "after" not in r["marker"]),
            ("假 docker 裡沒有留下容器", r["containers"] == []),
            ("最終不存在檢查通過", rep_ok(r, "container-final", "absent by name and by label")),
            ("清理沒有失敗（cleanup_failed=0）", rep_ok(r, "exit", "cleanup_failed=0")),
            ("token 檔已刪除", not (r["work"] / "token").exists()),
            ("連接埠都已關閉", not r["ports_left"]),
        ]
        out.append((r, checks))

    if want("h_r2_sc_ok"):
        r = _run_r2_harness("h_r2_sc_ok")
        w = r["work"]
        sc_raw = read(w / "evidence" / "R2-session-create.json")
        sc_chk = read(w / "evidence" / "R2-session-create-check.json")
        try:
            sc_j = json.loads(sc_raw)
        except json.JSONDecodeError:
            sc_j = {}
        try:
            chk_j = json.loads(sc_chk)
        except json.JSONDecodeError:
            chk_j = {}
        detail = next((s["detail"] for s in r["steps"] if s["step"] == "R2"), "")
        # 額外驗證純 harness 模式（不開 FAKE_DOCKER_GW）呼叫 fake_docker.zsh 也能回應標準 JSON
        pure_dir = w / "pure-fake-docker"
        (pure_dir / "containers").mkdir(parents=True)
        (pure_dir / "containers" / ("a" * 64)).write_text("c1\nh1\nrunning\n")
        pure = subprocess.run(
            ["/bin/zsh", str(HERE / "fake_docker.zsh"), "exec", "a" * 64, "node", "/app/dist/index.js",
             "gateway", "call", "sessions.create", "--params", '{"key":"agent:probe:main"}', "--json"],
            env=dict(ENV, FAKE_DOCKER_DIR=str(pure_dir)), capture_output=True, text=True,
        )
        try:
            pure_j = json.loads(pure.stdout)
        except json.JSONDecodeError:
            pure_j = {}
        checks = common(r) + [
            ("退出碼 0", r["rc"] == 0),
            ("R2 記為通過", step_ok(r, "R2") is True),
            ("R2 通過細節含「已初始化主工作階段 agent:probe:main」", "已初始化主工作階段 agent:probe:main" in detail),
            ("保存 R2-session-create.json 且 ok=true、key=agent:probe:main", sc_j.get("ok") is True and sc_j.get("key") == "agent:probe:main" and bool(sc_j.get("sessionId"))),
            ("保存 R2-session-create-check.json 且 ok=true、valid=true", chk_j.get("ok") is True and chk_j.get("valid") is True),
            ("走完 b2sh_r2（marker 含 after）", "after" in r["marker"]),
            ("假 docker 裡沒有留下容器", r["containers"] == []),
            ("清理沒有失敗（cleanup_failed=0）", rep_ok(r, "exit", "cleanup_failed=0")),
            ("token 檔已刪除", not (w / "token").exists()),
            ("連接埠都已關閉", not r["ports_left"]),
            ("純 harness 模式（無 FAKE_DOCKER_GW）亦正確回應 sessions.create JSON", pure.returncode == 0 and pure_j.get("ok") is True and pure_j.get("key") == "agent:probe:main" and bool(pure_j.get("sessionId"))),
        ]
        out.append((r, checks))
    return out


def sc_entry_s2_init():
    """完整入口防迴歸對照：drop-first-user-unless-init 下，正常初始化通過、跳過 Gateway 初始化重現 R3 exit 43。"""
    out = []
    if want("e_s2_init_prevents_drop_first_user"):
        ctx = e_ctx("e_s2_init_prevents_drop_first_user")
        auth = e_auth(ctx, max_runs=3)
        r1 = e_run(ctx, "pass_with_init", auth=auth, gw_mode="drop-first-user-unless-init")
        c1 = e_run_checks(ctx, r1)
        w1 = r1["work"]
        gw_state1 = json.loads(read(ctx["docker"] / "gw" / "state" / "gateway-state.json") or "{}")
        sc1 = json.loads(read(w1 / "evidence" / "R2-session-create.json") or "{}") if w1 else {}
        chk1 = json.loads(read(w1 / "evidence" / "R2-session-create-check.json") or "{}") if w1 else {}
        r2_detail1 = next((s["detail"] for s in r1["steps"] if s["step"] == "R2"), "")

        r2 = e_run(ctx, "fail_skip_gw_call", auth=auth, gw_mode="drop-first-user-unless-init",
                   extra_env={"FAKE_SESSION_CREATE_MODE": "skip_gw_call"})
        c2 = e_run_checks(ctx, r2)
        w2 = r2["work"]
        r3_detail2 = next((s["detail"] for s in r2["steps"] if s["step"] == "R3"), "")
        ev = ledger_events(ctx)
        ends = [e for e in ev if e["event"] == "end"]
        checks = c1 + c2 + [
            ("[正例] orig=99、final=99 且 R 整體通過", r1["rc"] == 99 and e_summary_ok(r1) and r1["summary"]["退出碼"]["原始"] == 99 and r1["summary"]["退出碼"]["最終"] == 99),
            ("[正例] R-auth、R0、R1、R2、R3、R4、R4-reply 全部通過", all(step_ok(dict(steps=r1["steps"]), s) is True for s in ("R-auth", "R0", "R1", "R2", "R3", "R4", "R4-reply"))),
            ("[正例] R2 說明含「已初始化主工作階段 agent:probe:main」", "已初始化主工作階段 agent:probe:main" in r2_detail1),
            ("[正例] R2-session-create.json 存在且 ok=true、key=agent:probe:main", sc1.get("ok") is True and sc1.get("key") == "agent:probe:main" and bool(sc1.get("sessionId"))),
            ("[正例] R2-session-create-check.json 存在且 ok=true", chk1.get("ok") is True and chk1.get("valid") is True),
            ("[正例] 假 Gateway 狀態確實紀錄 agent:probe:main 已初始化", "agent:probe:main" in gw_state1.get("initialized_keys", [])),
            ("[正例] docker 呼叫紀錄含 gateway call sessions.create", any("gateway call sessions.create" in c for c in r1["calls"])),
            ("[反例 skip_gw_call] 退出碼 1、R2 通過但 R3 失敗且含退出碼 43", r2["rc"] == 1 and step_ok(dict(steps=r2["steps"]), "R2") is True and step_ok(dict(steps=r2["steps"]), "R3") is False and "退出碼 43" in r3_detail2),
            ("[反例 skip_gw_call] result.json 顯示 exit_code=43 且 user_message_lost=true", rj(w2, "exit_code") == 43 and rj(w2, "spawn", "user_message_lost") is True),
            ("[反例 skip_gw_call] 沒有進入 R4、R 整體不通過", step_ok(dict(steps=r2["steps"]), "R4") is None and bool(r2["summary"]) and r2["summary"]["R 整體"] == "不通過"),
            ("帳冊：兩筆開始、兩筆結束；第二筆 ui_exit=43 且 cleanup_failed=0", len(ends) == 2 and ends[0]["orig"] == 99 and ends[1]["ui_exit"] == 43 and ends[1]["cleanup_failed"] == 0),
        ]
        out.append((dict(name="e_s2_init_prevents_drop_first_user", rc=r1["rc"], steps=r1["steps"], report=r1["report"], calls=[], containers=[]), checks))

    if want("e_s2_gateway_session_create_fail"):
        ctx = e_ctx("e_s2_gateway_session_create_fail")
        auth = e_auth(ctx, max_runs=2)
        r = e_run(ctx, "gw_fail", auth=auth, gw_mode="session-create-fail")
        c = e_run_checks(ctx, r)
        checks = c + [
            ("退出碼 1（卡在 R2）", r["rc"] == 1),
            ("R-auth、R0、R1 通過；R2 不通過；沒有進入 R3",
             step_ok(dict(steps=r["steps"]), "R-auth") is True and step_ok(dict(steps=r["steps"]), "R0") is True
             and step_ok(dict(steps=r["steps"]), "R1") is True and step_ok(dict(steps=r["steps"]), "R2") is False
             and step_ok(dict(steps=r["steps"]), "R3") is None),
            ("R 整體不通過", bool(r["summary"]) and r["summary"]["R 整體"] == "不通過"),
        ]
        out.append((dict(name="e_s2_gateway_session_create_fail", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))
    return out


def run_mutation_check():
    """--mutation-check：基準綠燈 → 移除 b2sh_r2() 主工作階段初始化區段 → 驗證變異版必須卡在 R3 exit 43。"""
    print("=== M3 --mutation-check 開始 ===", flush=True)
    # 1. 前置基準（原 b2.sh）
    SELECT.clear()
    for group in (sc_m3_session_create, sc_h_r2_session_create, sc_entry_s2_init):
        for r, checks in group():
            ok = all(c[1] for c in checks)
            print(f"{'OK  ' if ok else 'FAIL'} [基準] {r['name']} rc={r['rc']}", flush=True)
            for label, good in checks:
                if not good:
                    print(f"       不符：{label}", flush=True)
            if not ok:
                print("MUTATION CHECK FAILED: 基準測試未全數通過", flush=True)
                return 1

    # 2. 產生變異檔並驗證精準移除與語法
    orig_src = (PLAN / "b2.sh").read_text(encoding="utf-8")
    pattern = r"# --- M3:MAIN_SESSION_INIT_START ---\n.*?# --- M3:MAIN_SESSION_INIT_END ---\n"
    mutated_src, count = re.subn(pattern, "", orig_src, flags=re.DOTALL)
    if count != 1:
        print(f"MUTATION CHECK FAILED: 預期替換 1 處 M3:MAIN_SESSION_INIT 區段，實際 {count}", flush=True)
        return 1
    if "gateway call sessions.create" in mutated_src or "check-session-create" in mutated_src:
        print("MUTATION CHECK FAILED: 變異後仍殘留 sessions.create 或 check-session-create 呼叫", flush=True)
        return 1

    mdir = ROOT / ".scratch" / "b2-offline" / "mutation-check"
    if mdir.exists():
        shutil.rmtree(mdir)
    mdir.mkdir(parents=True)
    mutated_path = mdir / "b2.mutated.sh"
    mutated_path.write_text(mutated_src, encoding="utf-8")

    syn = subprocess.run(["/bin/zsh", "-n", str(mutated_path)], capture_output=True, text=True)
    if syn.returncode != 0:
        print(f"MUTATION CHECK FAILED: 變異版 zsh -n 語法檢查失敗：{syn.stderr}", flush=True)
        return 1

    # 3. 以變異版執行同一入口情境（drop-first-user-unless-init）
    ctx = e_ctx("mutation_check", src_path=mutated_path)
    auth = e_auth(ctx, max_runs=2)
    res = e_run(ctx, "mutated", auth=auth, gw_mode="drop-first-user-unless-init")
    hygiene = e_run_checks(ctx, res)
    w = res["work"]
    r3_detail = next((s["detail"] for s in res["steps"] if s["step"] == "R3"), "")
    ev = ledger_events(ctx)
    ends = [e for e in ev if e["event"] == "end"]

    kill_checks = hygiene + [
        ("變異版必須失敗且退出碼為 1（不可為 0 或 99）", res["rc"] == 1),
        ("有建立結果目錄", bool(w)),
        ("前置與容器階段 R-auth、R0、R1、R2 都通過（不是語法或準備錯誤）",
         all(step_ok(dict(steps=res["steps"]), s) is True for s in ("R-auth", "R0", "R1", "R2"))),
        ("確實未呼叫 sessions.create（無 R2-session-create.json 與 docker call）",
         bool(w) and not (w / "evidence" / "R2-session-create.json").exists()
         and not any("gateway call sessions.create" in c for c in res["calls"])),
        ("變異版必須卡在 R3（R3 記為失敗）", step_ok(dict(steps=res["steps"]), "R3") is False),
        ("R3 失敗訊息明確含瀏覽器退出碼 43", "退出碼 43" in r3_detail),
        ("result.json 確認 ui_exit == 43 且 user_message_lost == true",
         bool(w) and rj(w, "exit_code") == 43 and rj(w, "spawn", "user_message_lost") is True),
        ("沒有進入 R4", step_ok(dict(steps=res["steps"]), "R4") is None),
        ("summary['R 整體'] == '不通過'", bool(res["summary"]) and res["summary"]["R 整體"] == "不通過"),
        ("帳冊結束紀錄 ui_exit == 43 且 cleanup_failed == 0",
         len(ends) == 1 and ends[0]["ui_exit"] == 43 and ends[0]["cleanup_failed"] == 0),
    ]
    all_ok = all(c[1] for c in kill_checks)
    print(f"{'OK  ' if all_ok else 'FAIL'} [變異] mutation_check rc={res['rc']}", flush=True)
    for label, good in kill_checks:
        if not good:
            print(f"       不符：{label}", flush=True)
    if all_ok:
        print("=== MUTATION CHECK PASSED (mutation killed at R3 ui_exit=43, cleanup_failed=0) ===", flush=True)
        return 0
    print("=== MUTATION CHECK FAILED (mutation survived or wrong failure mode) ===", flush=True)
    return 1


def run_mutation_check_m5():
    """--mutation-check-m5：基準綠燈 → 依序拔除 F2-format / F3-reply / F4 的 F_HAD_GATE_FAIL 判定 → 驗證目標斷言精準殺死變異體。"""
    print("=== M5 --mutation-check-m5 開始 ===", flush=True)
    saved_select = set(SELECT)
    saved_prefixes = list(SELECT_PREFIXES)
    try:
        # 1. 前置基準（原 b2.sh）
        SELECT.clear()
        SELECT_PREFIXES[:] = []
        SELECT.update({"sc_f_c7_fail", "sc_f_reply_mismatch", "sc_f_close_leaked_claude"})
        for r, checks in sc_f_entry_suite():
            ok = all(c[1] for c in checks)
            print(f"{'OK  ' if ok else 'FAIL'} [M5 基準] {r['name']} rc={r['rc']}", flush=True)
            for label, good in checks:
                if not good:
                    print(f"       不符：{label}", flush=True)
            if not ok:
                print("M5 MUTATION CHECK FAILED: 基準測試未全數通過", flush=True)
                return 1
    finally:
        SELECT.clear()
        SELECT.update(saved_select)
        SELECT_PREFIXES[:] = saved_prefixes

    orig_src = (PLAN / "b2.sh").read_text(encoding="utf-8")
    mdir = ROOT / ".scratch" / "b2-offline" / "mutation-check-m5"
    if mdir.exists():
        shutil.rmtree(mdir)
    mdir.mkdir(parents=True)

    mutants = [
        (1, "F2-format gate 拔除", "M5:F2_FORMAT_GATE", "sc_f_c7_fail", "markdown-user",
         {"FAKE_OLLAMA_Q4_MODE": "c7_fail"}, "F2-format", ("F2", "F3", "F3-reply", "F4")),
        (2, "F3-reply gate 拔除", "M5:F3_REPLY_GATE", "sc_f_reply_mismatch", "",
         {"FAKE_F3_MODE": "reply_mismatch"}, "F3-reply", ("F2", "F2-format", "F3", "F4")),
        (3, "F4 gate 拔除", "M5:F4_CLOSE_GATE", "sc_f_close_leaked_claude", "",
         {"FAKE_F4_MODE": "leaked_claude"}, "F4", ("F2", "F2-format", "F3", "F3-reply")),
    ]

    for idx, desc, tag, scenario, gw_mode, extra_env, fail_step, pass_steps in mutants:
        pattern = rf"# --- {re.escape(tag)}_START ---\n.*?# --- {re.escape(tag)}_END ---\n"
        mutated_src, count = re.subn(pattern, "", orig_src, flags=re.DOTALL)
        if count != 1:
            print(f"M5 MUTATION CHECK FAILED: 預期替換 1 處 {tag} 區段，實際 {count}", flush=True)
            return 1
        mutated_path = mdir / f"b2.mutated.{idx}.sh"
        mutated_path.write_text(mutated_src, encoding="utf-8")
        syn = subprocess.run(["/bin/zsh", "-n", str(mutated_path)], capture_output=True, text=True)
        if syn.returncode != 0:
            print(f"M5 MUTATION CHECK FAILED: 變異版 {idx} zsh -n 語法檢查失敗：{syn.stderr}", flush=True)
            return 1

        batch_id = f"f-mut-{idx}"
        ctx = e_ctx(f"m5_mutation_{idx}", src_path=mutated_path)
        auth = e_auth(ctx, stage="F", batch_id=batch_id, max_runs=3)
        res = e_run(ctx, f"m5_mut_{idx}", args=("F",), auth=auth, gw_mode=gw_mode, extra_env=extra_env)
        hygiene = e_run_checks(ctx, res)
        w = res["work"]
        ev = ledger_events(ctx, batch=batch_id)
        ends = [e for e in ev if e["event"] == "end"]
        steps_d = dict(steps=res["steps"])

        target_assertions = [
            ("退出碼 1", res["rc"] == 1),
            ("F5 失敗", step_ok(steps_d, "F5") is False),
            ("帳冊 orig=1", len(ends) == 1 and ends[0]["orig"] == 1),
        ]
        killed_by = [lbl for lbl, passed in target_assertions if not passed]

        verify_checks = hygiene + [
            ("有建立結果目錄", bool(w)),
            ("前置與上游步驟通過（非語法或準備失敗）",
             all(step_ok(steps_d, s) is True for s in ("F-auth", "F0", "F1-ollama", "F1-container") + pass_steps)),
            (f"故障確實命中 {fail_step}（{fail_step}=False）", step_ok(steps_d, fail_step) is False),
            ("變異體繞過閘門回 rc=0 且 F5=True", res["rc"] == 0 and step_ok(steps_d, "F5") is True),
            ("變異體被目標斷言殺死（退出碼 1／F5 失敗／帳冊 orig=1）", len(killed_by) == len(target_assertions)),
        ]
        all_ok = all(c[1] for c in verify_checks)
        if all_ok:
            print(f"OK  [M5 變異 {idx}/3] {desc}（{scenario}）：mutant_rc={res['rc']} {fail_step}=False F5=True killed_by={killed_by}", flush=True)
        else:
            print(f"FAIL [M5 變異 {idx}/3] {desc}（{scenario}）rc={res['rc']}", flush=True)
            for label, good in verify_checks:
                if not good:
                    print(f"       不符：{label}", flush=True)
            print("=== M5 MUTATION CHECK FAILED ===", flush=True)
            return 1

    print("=== M5 MUTATION CHECK PASSED (3/3 mutants killed by target assertions) ===", flush=True)
    return 0


# ---------- M5：F 階段（Q4 正式任務）單元與完整入口離線測試 ----------
Q4_DOC_PATH = PLAN / "Q4_第一筆任務草稿.md"
Q4_SHA256 = "f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5"
Q4_V4_DOC_PATH = PLAN / "Q4_第一筆任務草稿_v4.md"
Q4_V4_SHA256 = "c09bb2cd8f555dd8bf3d6579d1dd785f5c8211badc6f2b45329a9cb7aa0e0aac"
FILES8 = FILES5 + ["F階段/b2_fcheck.py", "F階段/b2_f4_close.mjs", "Q4_第一筆任務草稿.md"]
FILES8_V4 = FILES5 + ["F階段/b2_fcheck.py", "F階段/b2_f4_close.mjs", "Q4_第一筆任務草稿_v4.md"]
FCHECK = PLAN / "F階段" / "b2_fcheck.py"
VALID_Q4_FIXTURE = PLAN / "F階段" / "tests" / "fixtures" / "valid_reply.txt"


def sc_f_tools():
    """F 階段 b2_tools.py 擴充純單元測試（extract-q4-task、--stage F、--match-task-file、check-f-close、summary --stage F）。"""
    if not want("sc_f_tools"):
        return []
    work = fresh("sc_f_tools")
    checks = []
    c = lambda label, cond: checks.append((label, bool(cond)))

    # 1. extract-q4-task
    q4_out = work / "F2.task.txt"
    rc, j, _, _ = tool("extract-q4-task", Q4_DOC_PATH, q4_out)
    q4_text = q4_out.read_text(encoding="utf-8") if q4_out.exists() else ""
    c("extract-q4-task：合法 Q4 文件回傳 0、char_len=611、sha256 正確且寫出 611 字元",
      rc == 0 and j is not None and j.get("ok") is True and j.get("char_len") == 611
      and j.get("sha256") == Q4_SHA256 and len(q4_text) == 611 and hashlib.sha256(q4_text.encode("utf-8")).hexdigest() == Q4_SHA256)

    tampered_doc = put(work / "bad_q4.md", Q4_DOC_PATH.read_text(encoding="utf-8").replace("我們是青禾設計的行政組", "我們是紅禾設計的行政組", 1))
    bad_out = work / "bad_task.txt"
    rc, j, _, _ = tool("extract-q4-task", tampered_doc, bad_out)
    c("extract-q4-task：內容竄改回傳 1 且不寫出檔案", rc == 1 and j is not None and j.get("ok") is False and not bad_out.exists())

    # @bdd-scenario: UC-41 (Q4 v4 extract-q4-task)
    q4_v4_out = work / "F2_v4.task.txt"
    rc, j, _, _ = tool("extract-q4-task", Q4_V4_DOC_PATH, q4_v4_out, "--q4-version", "v4")
    q4_v4_text = q4_v4_out.read_text(encoding="utf-8") if q4_v4_out.exists() else ""
    c("UC-41 extract-q4-task --q4-version v4：合法 v4 文件回傳 0、q4_version=v4、char_len=718、sha256 正確且寫出 718 字元",
      rc == 0 and j is not None and j.get("ok") is True and j.get("q4_version") == "v4"
      and j.get("char_len") == 718 and j.get("sha256") == Q4_V4_SHA256
      and len(q4_v4_text) == 718 and hashlib.sha256(q4_v4_text.encode("utf-8")).hexdigest() == Q4_V4_SHA256)

    tampered_v4 = put(work / "bad_q4_v4.md", Q4_V4_DOC_PATH.read_text(encoding="utf-8").replace("我們是青禾設計的行政組", "我們是紅禾設計的行政組", 1))
    bad_v4_out = work / "bad_v4_task.txt"
    rc, j, _, _ = tool("extract-q4-task", tampered_v4, bad_v4_out, "--q4-version", "v4")
    c("UC-41 extract-q4-task --q4-version v4：內容竄改回傳 1 且不寫出檔案",
      rc == 1 and j is not None and j.get("ok") is False and not bad_v4_out.exists())

    v3_as_v4_out = work / "v3_as_v4.txt"
    rc, j, _, _ = tool("extract-q4-task", Q4_DOC_PATH, v3_as_v4_out, "--q4-version", "v4")
    c("UC-41 extract-q4-task --q4-version v4：拒收 v3 文件（exit 1 且不寫出檔案）",
      rc == 1 and j is not None and j.get("ok") is False and not v3_as_v4_out.exists())

    v4_as_v3_out = work / "v4_as_v3.txt"
    rc, j, _, _ = tool("extract-q4-task", Q4_V4_DOC_PATH, v4_as_v3_out)
    c("UC-41 extract-q4-task（預設 v3）：拒收 v4 文件（exit 1 且不寫出檔案）",
      rc == 1 and j is not None and j.get("ok") is False and not v4_as_v3_out.exists())

    bad_ver_out = work / "bad_ver.txt"
    rc, _, _, _ = tool("extract-q4-task", Q4_V4_DOC_PATH, bad_ver_out, "--q4-version", "v9")
    c("UC-41 extract-q4-task --q4-version v9：無效版本回傳 exit 2 且不寫出檔案",
      rc == 2 and not bad_ver_out.exists())

    # 2. --stage F env-fingerprint / auth-draft / auth-stage / auth-check / auth-close
    plan_f = mk_plan(work)
    for rel in ("F階段/b2_fcheck.py", "F階段/b2_f4_close.mjs", "Q4_第一筆任務草稿.md"):
        put(plan_f / rel, f"synthetic content of {rel}\n")
    mk_bin(work / "bin" / "node", "echo v26.13.1")
    mk_bin(work / "bin" / "chrome", 'echo "Google Chrome 158.0.8127.108 "')
    rc, env_f_j, env_f_raw, _ = tool("env-fingerprint", *fp_args(work, plan_f), "--stage", "F")
    env_f_file = put(work / "env_f.json", env_f_raw)
    c("env-fingerprint --stage F：含 8 個鎖定檔案且 stage=F",
      rc == 0 and env_f_j is not None and env_f_j.get("stage") == "F" and set(env_f_j.get("files", {})) == set(FILES8))

    rc, draft_f, _, _ = tool("auth-draft", env_f_file, "--stage", "F")
    c("auth-draft --stage F：含 stage=F 與 8 個檔案",
      rc == 0 and draft_f is not None and draft_f.get("stage") == "F" and set(draft_f.get("files", {})) == set(FILES8))

    draft_f.update(batch_id="f-tools-batch", approval_text="核准測試", approved_by="tester", approved_at=NOW_FN(-120),
                   valid_from=NOW_FN(-60), valid_until=NOW_FN(60), max_runs=3, executor="agent", stop_conditions=["清理失敗"])
    auth_f = put(work / "auth_f.json", json.dumps(draft_f, ensure_ascii=False))

    env_r = mk_env(work, name="env_r")
    auth_r = mk_auth(work, env_r, name="auth_r", batch_id="r-tools-batch")
    rc_sr, _, out_sr, _ = tool("auth-stage", auth_r)
    rc_sf, _, out_sf, _ = tool("auth-stage", auth_f)
    c("auth-stage：省略 stage 視為 R、stage=F 回傳 F",
      rc_sr == 0 and out_sr.strip() == "R" and rc_sf == 0 and out_sf.strip() == "F")

    batches_f = work / "batches_f"
    rc, j, _, _ = tool("auth-check", auth_f, env_f_file, batches_f, "F-run-1", "agent", "--expected-stage", "F")
    c("auth-check --expected-stage F：合法 F 授權通過（seq=1）", rc == 0 and j is not None and j.get("ok") is True and j.get("seq") == 1)

    b_mix1 = work / "batches_mix_rf"
    rc, j, _, _ = tool("auth-check", auth_r, env_f_file, b_mix1, "F-run-mix", "agent", "--expected-stage", "F")
    c("auth-check --expected-stage F 混用 R 授權：回 exit 64 且不建立帳冊", rc == 64 and j is not None and j.get("ok") is False and not b_mix1.exists())

    b_mix2 = work / "batches_mix_fr"
    rc, j, _, _ = tool("auth-check", auth_f, env_r, b_mix2, "R-run-mix", "agent")
    c("auth-check（R 預設）混用 F 授權：回 exit 64 且不建立帳冊", rc == 64 and j is not None and j.get("ok") is False and not b_mix2.exists())

    f_sum_pass = put(work / "f_sum_pass.json", json.dumps({"F 整體": "通過"}, ensure_ascii=False))
    rc, rec, _, _ = tool("auth-close", batches_f, "f-tools-batch", "F-run-1", 0, 0, 0, 0, f_sum_pass, "--stage", "F")
    c("auth-close --stage F：讀取 F 整體為「通過」且 stop_batch=null", rc == 0 and rec is not None and rec.get("verdict") == "通過" and rec.get("stop_batch") is None)

    # @bdd-scenario: UC-41 (Q4 v4 env-fingerprint / auth-draft / auth-check 跨版本拒絕)
    plan_f_v4 = mk_plan(work / "v4_plan_root")
    for rel in ("F階段/b2_fcheck.py", "F階段/b2_f4_close.mjs", "Q4_第一筆任務草稿_v4.md"):
        put(plan_f_v4 / rel, f"synthetic v4 content of {rel}\n")
    rc, env_v4_j, env_v4_raw, _ = tool("env-fingerprint", *fp_args(work, plan_f_v4), "--stage", "F", "--q4-version", "v4")
    env_v4_file = put(work / "env_f_v4.json", env_v4_raw)
    c("UC-41 env-fingerprint --stage F --q4-version v4：含 8 檔且 stage=F、q4_version=v4",
      rc == 0 and env_v4_j is not None and env_v4_j.get("stage") == "F"
      and env_v4_j.get("q4_version") == "v4" and set(env_v4_j.get("files", {})) == set(FILES8_V4))

    rc, draft_v4, _, _ = tool("auth-draft", env_v4_file, "--stage", "F", "--q4-version", "v4")
    c("UC-41 auth-draft --stage F --q4-version v4：含 stage=F、q4_version=v4 與 8 檔",
      rc == 0 and draft_v4 is not None and draft_v4.get("stage") == "F"
      and draft_v4.get("q4_version") == "v4" and set(draft_v4.get("files", {})) == set(FILES8_V4))

    rc_d34, _, _, _ = tool("auth-draft", env_v4_file, "--stage", "F")
    rc_d43, _, _, _ = tool("auth-draft", env_f_file, "--stage", "F", "--q4-version", "v4")
    c("UC-41 auth-draft 跨版本 env.json（v4 配預設 v3 / v3 配 v4）：皆拒絕（exit 1）", rc_d34 == 1 and rc_d43 == 1)

    rc_bv1, _, _, _ = tool("env-fingerprint", *fp_args(work, plan_f_v4), "--stage", "F", "--q4-version", "v9")
    rc_bv2, _, _, _ = tool("auth-draft", env_v4_file, "--stage", "F", "--q4-version", "v9")
    c("UC-41 env-fingerprint / auth-draft 無效 --q4-version v9：皆 exit 2", rc_bv1 == 2 and rc_bv2 == 2)

    draft_v4.update(batch_id="f-v4-batch", approval_text="v4 核准測試", approved_by="tester", approved_at=NOW_FN(-120),
                    valid_from=NOW_FN(-60), valid_until=NOW_FN(60), max_runs=3, executor="agent", stop_conditions=["清理失敗"])
    auth_f_v4 = put(work / "auth_f_v4.json", json.dumps(draft_v4, ensure_ascii=False))

    batches_v4 = work / "batches_f_v4"
    rc, j, _, _ = tool("auth-check", auth_f_v4, env_v4_file, batches_v4, "F-v4-run-1", "agent", "--expected-stage", "F", "--q4-version", "v4")
    c("UC-41 auth-check --expected-stage F --q4-version v4：合法 v4 授權通過（seq=1）",
      rc == 0 and j is not None and j.get("ok") is True and j.get("seq") == 1)

    b_mix34 = work / "batches_mix_v3_as_v4"
    rc, j, _, _ = tool("auth-check", auth_f, env_v4_file, b_mix34, "F-mix-34", "agent", "--expected-stage", "F", "--q4-version", "v4")
    c("UC-41 auth-check --q4-version v4 混用 v3 授權：拒絕且不建立帳冊",
      rc != 0 and j is not None and j.get("ok") is False and not b_mix34.exists())

    b_mix43 = work / "batches_mix_v4_as_v3"
    rc1, j1, _, _ = tool("auth-check", auth_f_v4, env_f_file, b_mix43, "F-mix-43a", "agent", "--expected-stage", "F", "--q4-version", "v3")
    rc2, j2, _, _ = tool("auth-check", auth_f_v4, env_f_file, b_mix43, "F-mix-43b", "agent", "--expected-stage", "F")
    c("UC-41 auth-check --q4-version v3（含省略預設）混用 v4 授權：拒絕且不建立帳冊",
      rc1 != 0 and j1 is not None and j1.get("ok") is False
      and rc2 != 0 and j2 is not None and j2.get("ok") is False and not b_mix43.exists())

    draft_v4_no_ver = dict(draft_v4)
    draft_v4_no_ver.pop("q4_version", None)
    auth_v4_missing_ver = put(work / "auth_f_v4_no_ver.json", json.dumps(draft_v4_no_ver, ensure_ascii=False))
    b_mix_nv = work / "batches_mix_v4_nover"
    rc, j, _, _ = tool("auth-check", auth_v4_missing_ver, env_v4_file, b_mix_nv, "F-mix-nv", "agent", "--expected-stage", "F", "--q4-version", "v4")
    c("UC-41 auth-check --q4-version v4 缺 q4_version 欄位：拒絕且不建立帳冊",
      rc != 0 and j is not None and j.get("ok") is False and not b_mix_nv.exists())

    b_bv3 = work / "batches_bad_q4ver"
    rc, _, _, _ = tool("auth-check", auth_f_v4, env_v4_file, b_bv3, "F-bv", "agent", "--expected-stage", "F", "--q4-version", "v9")
    c("UC-41 auth-check --q4-version v9：回 exit 2 且不建立帳冊", rc == 2 and not b_bv3.exists())

    # 3. --match-task-file for check-turn / check-gateway-reply / check-evidence
    valid_reply = VALID_Q4_FIXTURE.read_text(encoding="utf-8")
    t_dir = work / "match_task"
    t_dir.mkdir()
    sess_ok = t_dir / f"{SID}.jsonl"
    sess_ok.write_text(jl(turn_rows(sid=SID, task=q4_text, reply=valid_reply)), encoding="utf-8")
    ui_rep = put(t_dir / "reply.txt", valid_reply)
    rc, j, _, _ = tool("check-turn", sess_ok, SID, "-", q4_out, ui_rep, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("check-turn --match-task-file：多行 Q4 任務與無代碼回覆通過", rc == 0 and j is not None and j.get("ok") is True)

    sess_0 = t_dir / "dup0" / f"{SID}.jsonl"
    put(sess_0, jl([r for r in turn_rows(sid=SID, task="另一個任務", reply=valid_reply)]))
    rc, j, _, _ = tool("check-turn", sess_0, SID, "-", q4_out, ui_rep, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("check-turn --match-task-file：0 筆相符 user 失敗（exit 1）", rc == 1 and j is not None and j.get("ok") is False)

    rows_dup = turn_rows(sid=SID, task=q4_text, reply=valid_reply)
    rows_dup.insert(2, json.loads(json.dumps(rows_dup[1])))
    sess_2 = t_dir / "dup2" / f"{SID}.jsonl"
    put(sess_2, jl(rows_dup))
    rc, j, _, _ = tool("check-turn", sess_2, SID, "-", q4_out, ui_rep, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("check-turn --match-task-file：2 筆重複 user 失敗（exit 1）", rc == 1 and j is not None and j.get("ok") is False)

    # check-gateway-reply & check-evidence trajectory / claude-jsonl
    key = "agent:probe:acp:1111-2222"
    ui_res = put(t_dir / "result.json", json.dumps({"spawn": {"session_key": key}, "task": {"acpx_record_id": key, "acpx_session_id": SID}}))
    traj_ok = t_dir / "traj_ok"
    real_export(traj_ok / "b", key, SID, [rx_row("session.started", 1, key, SID, source="runtime")] + rx_turns(key, SID, [(q4_text, valid_reply)]))
    exp_json = put(t_dir / "m1-export.json", json.dumps({"ok": True}))
    rc, j, _, _ = tool("check-gateway-reply", traj_ok, "-", ui_rep, key, ui_res, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("check-gateway-reply --match-task-file：1 筆相符且回覆一致通過", rc == 0 and j is not None and j.get("ok") is True)
    rc, j, _, _ = tool("check-evidence", "trajectory", traj_ok, "-", exp_json, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("check-evidence trajectory --match-task-file：1 筆相符通過", rc == 0 and j is not None and j.get("ok") is True)

    traj_0 = t_dir / "traj_0"
    real_export(traj_0 / "b", key, SID, [rx_row("session.started", 1, key, SID, source="runtime")] + rx_turns(key, SID, [("無關任務", valid_reply)]))
    rc1, _, _, _ = tool("check-gateway-reply", traj_0, "-", ui_rep, key, ui_res, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    rc2, _, _, _ = tool("check-evidence", "trajectory", traj_0, "-", exp_json, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("trajectory 0 筆相符：check-gateway-reply 與 check-evidence 皆 exit 1", rc1 == 1 and rc2 == 1)

    traj_2 = t_dir / "traj_2"
    real_export(traj_2 / "b", key, SID, [rx_row("session.started", 1, key, SID, source="runtime")] + rx_turns(key, SID, [(q4_text, valid_reply), (q4_text, valid_reply)]))
    rc1, _, _, _ = tool("check-gateway-reply", traj_2, "-", ui_rep, key, ui_res, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    rc2, _, _, _ = tool("check-evidence", "trajectory", traj_2, "-", exp_json, "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("trajectory 2 筆重複：check-gateway-reply 與 check-evidence 皆 exit 1", rc1 == 1 and rc2 == 1)

    cl_dir = t_dir / "claude_ev"
    put(cl_dir / "ok" / f"{SID}.jsonl", jl(turn_rows(sid=SID, task=q4_text, reply=valid_reply)))
    put(cl_dir / "blob_only" / f"{SID}.jsonl", jl([r for r in turn_rows(sid=SID, task=q4_text, reply=valid_reply) if r["type"] != "user"]))
    put(cl_dir / "dup2" / f"{SID}.jsonl", jl(rows_dup))
    rc_ok, _, _, _ = tool("check-evidence", "claude-jsonl", cl_dir / "ok", "-", "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    rc_blob, _, _, _ = tool("check-evidence", "claude-jsonl", cl_dir / "blob_only", "-", "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    rc_dup, _, _, _ = tool("check-evidence", "claude-jsonl", cl_dir / "dup2", "-", "--match-task-file", q4_out, "--task-sha256", Q4_SHA256)
    c("check-evidence claude-jsonl --match-task-file：1 筆通過、純 blob(0 筆)失敗、2 筆重複失敗",
      rc_ok == 0 and rc_blob == 1 and rc_dup == 1)

    # 4. check-f-close (b2_f4_close.mjs positive contract + failure rejections)
    fcd = work / "f_close"
    fcd.mkdir()
    valid_close_obj = {
        "schema": "b2f-close-v1",
        "ok": True,
        "exit_code": 0,
        "closed_confirmed": True,
        "reply_text": "✅ Closed ACP session agent:probe:acp:1111-2222. Removed 1 binding.",
        "session_key": "agent:probe:acp:1111-2222",
        "error": None,
        "token_checks": {"leak_found": False},
        "browser": {"closed_confirmed": True, "leftover_pids": []},
    }
    close_ok_full = put(fcd / "close_ok.json", json.dumps(valid_close_obj, ensure_ascii=False))
    close_ok_min = put(
        fcd / "close_ok_min.json",
        json.dumps(
            {
                "ok": True,
                "exit_code": 0,
                "closed_confirmed": True,
                "reply_text": "Closed ACP session agent:probe:acp:1111-2222",
            },
            ensure_ascii=False,
        ),
    )
    top_good = put(fcd / "top_good.txt", "PID PPID STAT USER ARGS\n1 0 Ss 1000 /sbin/docker-init -- /bin/sh -c mkdir -p /tmp/lab/acpx-state && exec node /app/dist/index.js gateway run\n6 1 Ssl 1000 node /app/dist/index.js gateway run --port 18960\n")
    proc_good = put(fcd / "proc_good.txt", "1 0 S /sbin/docker-init -- /bin/sh -c mkdir -p /tmp/lab/acpx-state && exec node /app/dist/index.js gateway run\n6 1 S node /app/dist/index.js gateway run --port 18960\n")

    rc1, j1, _, _ = tool("check-f-close", close_ok_full, top_good, proc_good)
    rc2, j2, _, _ = tool("check-f-close", close_ok_min, top_good, proc_good)
    c("check-f-close：合法 b2_f4_close.mjs 輸出與乾淨 top/proc（含 PID1 /tmp/lab/acpx-state）皆通過",
      rc1 == 0 and j1.get("ok") is True and j1.get("rpc_ok") is True and j1.get("top_rc") == 0 and j1.get("proc_rc") == 0
      and rc2 == 0 and j2.get("ok") is True and j2.get("rpc_ok") is True and j2.get("top_rc") == 0 and j2.get("proc_rc") == 0)

    bad_close_cases = [
        ("空物件 {}", put(fcd / "close_empty.json", "{}"), top_good, proc_good),
        ("舊版 CLI RPC 格式缺閉合確認欄位", put(fcd / "close_old_rpc.json", '{"runId":"b2f-close-1","status":"started"}'), top_good, proc_good),
        ("ok=false", put(fcd / "close_ok_false.json", json.dumps({**valid_close_obj, "ok": False})), top_good, proc_good),
        ("exit_code 非 0 (43)", put(fcd / "close_ec43.json", json.dumps({**valid_close_obj, "exit_code": 43})), top_good, proc_good),
        ("exit_code 為布林 false", put(fcd / "close_ec_bool.json", json.dumps({**valid_close_obj, "exit_code": False})), top_good, proc_good),
        ("closed_confirmed=false", put(fcd / "close_unconfirmed.json", json.dumps({**valid_close_obj, "closed_confirmed": False})), top_good, proc_good),
        ("非空 error", put(fcd / "close_err.json", json.dumps({**valid_close_obj, "error": "operator.admin required"})), top_good, proc_good),
        ("reply_text 缺 Closed ACP session（operator.admin 拒絕）", put(fcd / "close_deny_reply.json", json.dumps({**valid_close_obj, "reply_text": "This /acp action requires operator.admin on the internal channel."})), top_good, proc_good),
        ("token_checks.leak_found=true", put(fcd / "close_leak.json", json.dumps({**valid_close_obj, "token_checks": {"leak_found": True}})), top_good, proc_good),
        ("browser.closed_confirmed=false", put(fcd / "close_br_open.json", json.dumps({**valid_close_obj, "browser": {"closed_confirmed": False, "leftover_pids": []}})), top_good, proc_good),
        ("browser.leftover_pids 非空", put(fcd / "close_br_left.json", json.dumps({**valid_close_obj, "browser": {"closed_confirmed": True, "leftover_pids": [99999]}})), top_good, proc_good),
        ("top 空白", close_ok_full, put(fcd / "top_blank.txt", "  \n"), proc_good),
        ("top 僅表頭無活體程序", close_ok_full, put(fcd / "top_hdr.txt", "PID PPID STAT USER ARGS\n"), proc_good),
        ("top 殘留 Claude（大小寫不拘）", close_ok_full, put(fcd / "top_claude.txt", top_good.read_text() + "99 6 S 1000 /usr/bin/Claude --stdio\n"), proc_good),
        ("top 殘留 acpx", close_ok_full, put(fcd / "top_acpx.txt", top_good.read_text() + "99 6 S 1000 node /opt/acpx/index.js\n"), proc_good),
        ("proc 空白", close_ok_full, top_good, put(fcd / "proc_blank.txt", "")),
        ("proc 殘留 claude", close_ok_full, top_good, put(fcd / "proc_claude.txt", proc_good.read_text() + "99 6 S /dot-acpx/claude\n")),
        ("proc 殘留 Z 殭屍", close_ok_full, top_good, put(fcd / "proc_z.txt", proc_good.read_text() + "99 6 Z defunct_child\n")),
    ]
    for label, rp, tp, pp in bad_close_cases:
        rc, j, _, _ = tool("check-f-close", rp, tp, pp)
        c(f"check-f-close 拒絕（{label}）：exit 1、ok=false", rc == 1 and j is not None and j.get("ok") is False and bool(j.get("problems")))

    top_unk = put(fcd / "top_unk.txt", "PID PPID STAT USER ARGS\n1 0 ? root node gateway\n")
    rc, j, _, _ = tool("check-f-close", close_ok_full, top_unk, proc_good)
    c("check-f-close 拒絕（top 含 ? 未知狀態）：exit 1、ok=false、top_ok=false",
      rc == 1 and j is not None and j.get("ok") is False and j.get("top_ok") is False)

    top_dash = put(fcd / "top_dash.txt", "PID PPID STAT USER ARGS\n1 0 - root node gateway\n")
    rc, j, _, _ = tool("check-f-close", close_ok_full, top_dash, proc_good)
    c("check-f-close 拒絕（top 含 - 未知狀態）：exit 1、ok=false、top_ok=false",
      rc == 1 and j is not None and j.get("ok") is False and j.get("top_ok") is False)

    proc_unk = put(fcd / "proc_unk.txt", "1 0 ? node gateway\n")
    rc, j, _, _ = tool("check-f-close", close_ok_full, top_good, proc_unk)
    c("check-f-close 拒絕（proc 含 ? 未知狀態）：exit 1、ok=false、proc_ok=false",
      rc == 1 and j is not None and j.get("ok") is False and j.get("proc_ok") is False)

    proc_ppid_unk = put(fcd / "proc_ppid_unk.txt", "1 ? S node gateway\n")
    rc, j, _, _ = tool("check-f-close", close_ok_full, top_good, proc_ppid_unk)
    c("check-f-close 拒絕（proc ppid=?）：exit 1、ok=false、proc_ok=false",
      rc == 1 and j is not None and j.get("ok") is False and j.get("proc_ok") is False)

    rc, j, _, _ = tool("check-f-close", close_ok_full, top_good, proc_good, "--top-rc", "1")
    c("check-f-close 拒絕（--top-rc 1 即使輸出乾淨）：exit 1、ok=false、top_ok=false、top_rc=1",
      rc == 1 and j is not None and j.get("ok") is False and j.get("top_ok") is False and j.get("top_rc") == 1)

    rc, j, _, _ = tool("check-f-close", close_ok_full, top_good, proc_good, "--proc-rc", "1")
    c("check-f-close 拒絕（--proc-rc 1 即使輸出乾淨）：exit 1、ok=false、proc_ok=false、proc_rc=1",
      rc == 1 and j is not None and j.get("ok") is False and j.get("proc_ok") is False and j.get("proc_rc") == 1)

    rc, j, _, _ = tool("check-f-close", close_ok_full, top_good, proc_good, "--top-rc", "abc")
    c("check-f-close 拒絕（--top-rc 非整數）：exit 1、ok=false",
      rc == 1 and j is not None and j.get("ok") is False)

    # 5. summary --stage F (real b2_fcheck.py output)
    sw = work / "sum_f_pass"
    (sw / "evidence" / "F2-ui").mkdir(parents=True)
    (sw / "evidence" / "F3").mkdir(parents=True)
    put(sw / "evidence" / "F2-ui" / "reply.txt", valid_reply)
    subprocess.run([sys.executable, str(FCHECK), "check", str(VALID_Q4_FIXTURE), str(sw / "evidence" / "F2-format.json"), "--q4-doc", str(Q4_DOC_PATH)], check=True, capture_output=True)
    put(sw / "evidence" / "F3" / "m1-trajectory.result.txt", "ok")
    put(sw / "evidence" / "F3" / "m3-claude-jsonl.result.txt", "ok")
    put(sw / "evidence" / "F3" / "process-tree.txt", "PID\n1\n")
    put(sw / "evidence" / "F3" / "gateway.log", "gw\n")
    put(sw / "evidence" / "F3" / "ollama.log", "ol\n")
    put(sw / "evidence" / "F4-close-check.json", json.dumps({"ok": True, "valid": True, "rpc_ok": True, "no_claude_procs": True, "no_zombie_procs": True}))
    f_steps = [("前置", "F-auth"), ("前置", "F0"), ("串接", "F1-ollama"), ("串接", "F1-container"), ("串接", "F2"),
               ("格式", "F2-format"), ("證據保存", "F3"), ("串接", "F3-reply"), ("清理", "F4"), ("清理", "F5")]
    put(sw / "steps.jsonl", jl([{"group": g, "step": s, "kind": "gate", "ok": True, "detail": ""} for g, s in f_steps]))
    put(sw / "cleanup-report.jsonl", "")
    rc, _, out, _ = tool("summary", sw, 0, 0, 0, 0, "--stage", "F", "--format-json", sw / "evidence" / "F2-format.json", "--close-json", sw / "evidence" / "F4-close-check.json")
    sj = json.loads((sw / "summary.json").read_text(encoding="utf-8"))
    c("summary --stage F：通過時階段=F（正式任務）、F 整體=通過、含格式 checks 與待使用者人工驗收",
      rc == 0 and sj.get("階段") == "F（正式任務）" and sj.get("F 整體") == "通過"
      and sj.get("格式", {}).get("結果") == "通過" and len(sj.get("格式", {}).get("checks", {})) == 7
      and sj.get("清理", {}).get("F4_acp_close_回收通過") is True
      and sj.get("待使用者人工驗收", {}).get("reply_path") == str(sw / "evidence" / "F2-ui" / "reply.txt"))

    return [(dict(name="sc_f_tools", rc=None), checks)]


def sc_f_entry_suite():
    """F 階段完整入口離線測試（sc_f_success / c7_fail / close_leaked_* / reply_mismatch / int_term / auth_gates / close_* / hygiene_catches_leak）。"""
    out = []

    def f_summary_ok(res):
        return bool(res["summary"]) and res["summary"].get("F 整體") == "通過"

    # 1. sc_f_success
    if want("sc_f_success"):
        ctx = e_ctx("sc_f_success")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-ok", max_runs=3)
        r = e_run(ctx, "f_ok", args=("F",), auth=auth, gw_mode="markdown-user")
        hygiene = e_run_checks(ctx, r)
        w = r["work"]
        ev = ledger_events(ctx, batch="f-batch-ok")
        fmt = json.loads(read(w / "evidence" / "F2-format.json") or "{}") if w else {}
        fclose = json.loads(read(w / "evidence" / "F4-close-check.json") or "{}") if w else {}
        f4_res = json.loads(read(w / "evidence" / "F4-acp-close.json") or "{}") if w else {}
        f4_scan = json.loads(read(w / "evidence" / "F4-scan-token.json") or "{}") if w else {}
        rchk = json.loads(read(w / "evidence" / "F3" / "reply-check.json") or "{}") if w else {}
        checks = hygiene + [
            ("退出碼 0", r["rc"] == 0),
            ("summary['階段'] == 'F（正式任務）' 且 summary['F 整體'] == '通過'", bool(r["summary"]) and r["summary"].get("階段") == "F（正式任務）" and f_summary_ok(r)),
            ("F-auth、F0、F1-ollama、F1-container、F2、F2-format、F3、F3-reply、F4、F5 全部通過",
             all(step_ok(dict(steps=r["steps"]), s) is True for s in ("F-auth", "F0", "F1-ollama", "F1-container", "F2", "F2-format", "F3", "F3-reply", "F4", "F5"))),
            ("C1–C7 格式檢核全部 pass", fmt.get("pass") is True and all(fmt.get("checks", {}).get(k, {}).get("pass") is True for k in ("C1", "C2", "C3", "C4", "C5", "C6", "C7"))),
            ("F3 全部證據保存（trajectory、claude jsonl、process-tree、gateway.log、ollama.log）",
             bool(w) and all((w / "evidence" / "F3" / fn).exists() for fn in ("m1-trajectory.result.txt", "m3-claude-jsonl.result.txt", "process-tree.txt", "gateway.log", "ollama.log"))),
            ("F3 回覆一致性檢查通過且正規化相等", rchk.get("ok") is True and rchk.get("normalized_equal") is True),
            ("F4 /acp close（Control UI）回收檢查通過且無 token 外洩",
             fclose.get("ok") is True and fclose.get("rpc_ok") is True and fclose.get("no_claude_procs") is True and fclose.get("no_zombie_procs") is True
             and f4_res.get("schema") == "b2f-close-v1" and f4_res.get("ok") is True and f4_res.get("closed_confirmed") is True
             and "Closed ACP session" in str(f4_res.get("reply_text") or "")
             and f4_scan.get("hits") == []
             and rep_ok(dict(report=r["report"]), "f4-browser", "資料目錄已刪除")),
            ("F2-ui result.json 記錄 task_sha256 == Q4_SHA256 且 nonce 為 null",
             bool(w) and rj(w, "task", "task_sha256", sub="F2-ui") == Q4_SHA256 and rj(w, "task", "nonce", sub="F2-ui") is None),
            ("待使用者人工驗收含 reply.txt 路徑", bool(r["summary"]) and r["summary"].get("待使用者人工驗收", {}).get("reply_path") == str(w / "evidence" / "F2-ui" / "reply.txt")),
            ("F 帳冊記下 start 與 end（orig=0、final=0、cleanup_failed=0、verdict=通過、stop_batch=null）",
             [e["event"] for e in ev] == ["start", "end"] and ev[1]["orig"] == 0 and ev[1]["final"] == 0 and ev[1]["cleanup_failed"] == 0 and ev[1]["verdict"] == "通過" and ev[1]["stop_batch"] is None),
        ]
        out.append((dict(name="sc_f_success", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 2. sc_f_c7_fail
    if want("sc_f_c7_fail"):
        ctx = e_ctx("sc_f_c7_fail")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-c7", max_runs=3)
        r = e_run(ctx, "f_c7", args=("F",), auth=auth, gw_mode="markdown-user", extra_env={"FAKE_OLLAMA_Q4_MODE": "c7_fail"})
        hygiene = e_run_checks(ctx, r)
        w = r["work"]
        fmt = json.loads(read(w / "evidence" / "F2-format.json") or "{}") if w else {}
        c7 = fmt.get("checks", {}).get("C7", {})
        ev = ledger_events(ctx, batch="f-batch-c7")
        checks = hygiene + [
            ("退出碼 1", r["rc"] == 1),
            ("F2 串接通過但 F2-format 失敗", step_ok(dict(steps=r["steps"]), "F2") is True and step_ok(dict(steps=r["steps"]), "F2-format") is False),
            ("C1–C6 全過、只有 C7 失敗並保存命中字元與字表雜湊",
             fmt.get("pass") is False and all(fmt.get("checks", {}).get(k, {}).get("pass") is True for k in ("C1", "C2", "C3", "C4", "C5", "C6"))
             and c7.get("pass") is False and len(c7.get("hits", [])) >= 1 and bool(c7.get("charset_sha256"))),
            ("失敗後仍完成 F3 證據保存、F3-reply 核對與 F4 /acp close 回收",
             step_ok(dict(steps=r["steps"]), "F3") is True and step_ok(dict(steps=r["steps"]), "F3-reply") is True
             and step_ok(dict(steps=r["steps"]), "F4") is True and step_ok(dict(steps=r["steps"]), "F5") is False),
            ("summary['格式']['結果']=='不通過'、'清理'['結果']=='通過'、'F 整體'=='不通過'",
             bool(r["summary"]) and r["summary"]["格式"]["結果"] == "不通過" and r["summary"]["格式"]["失敗項目"] == ["C7"]
             and r["summary"]["清理"]["結果"] == "通過" and r["summary"]["F 整體"] == "不通過"),
            ("帳冊 end 紀錄 orig=1、final=1、stop_batch=null（格式失敗不凍結批次但整體不通過）",
             len(ev) == 2 and ev[1]["orig"] == 1 and ev[1]["final"] == 1 and ev[1]["stop_batch"] is None),
        ]
        out.append((dict(name="sc_f_c7_fail", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 3. sc_f_close_leaked_claude
    if want("sc_f_close_leaked_claude"):
        ctx = e_ctx("sc_f_close_leaked_claude")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-lc", max_runs=3)
        r = e_run(ctx, "f_lc", args=("F",), auth=auth, extra_env={"FAKE_F4_MODE": "leaked_claude"})
        hygiene = e_run_checks(ctx, r)
        w = r["work"]
        fclose = json.loads(read(w / "evidence" / "F4-close-check.json") or "{}") if w else {}
        checks = hygiene + [
            ("退出碼 1", r["rc"] == 1),
            ("F2、F2-format、F3、F3-reply 通過；F4 與 F5 失敗",
             all(step_ok(dict(steps=r["steps"]), s) is True for s in ("F2", "F2-format", "F3", "F3-reply"))
             and step_ok(dict(steps=r["steps"]), "F4") is False and step_ok(dict(steps=r["steps"]), "F5") is False),
            ("check-f-close 指出殘留 claude 程序", fclose.get("ok") is False and fclose.get("no_claude_procs") is False),
            ("summary['清理']['結果']=='不通過' 且 F 整體=='不通過'",
             bool(r["summary"]) and r["summary"]["清理"]["結果"] == "不通過" and r["summary"]["F 整體"] == "不通過"),
        ]
        out.append((dict(name="sc_f_close_leaked_claude", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 4. sc_f_close_leaked_zombie
    if want("sc_f_close_leaked_zombie"):
        ctx = e_ctx("sc_f_close_leaked_zombie")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-lz", max_runs=3)
        r = e_run(ctx, "f_lz", args=("F",), auth=auth, extra_env={"FAKE_F4_MODE": "leaked_zombie"})
        hygiene = e_run_checks(ctx, r)
        w = r["work"]
        fclose = json.loads(read(w / "evidence" / "F4-close-check.json") or "{}") if w else {}
        checks = hygiene + [
            ("退出碼 1", r["rc"] == 1),
            ("F4 失敗且 check-f-close 指出 Z 殭屍程序", step_ok(dict(steps=r["steps"]), "F4") is False and fclose.get("ok") is False and fclose.get("no_zombie_procs") is False),
            ("summary['清理']['結果']=='不通過' 且 F 整體=='不通過'",
             bool(r["summary"]) and r["summary"]["清理"]["結果"] == "不通過" and r["summary"]["F 整體"] == "不通過"),
        ]
        out.append((dict(name="sc_f_close_leaked_zombie", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 5. sc_f_reply_mismatch
    if want("sc_f_reply_mismatch"):
        ctx = e_ctx("sc_f_reply_mismatch")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-mm", max_runs=3)
        r = e_run(ctx, "f_mm", args=("F",), auth=auth, extra_env={"FAKE_F3_MODE": "reply_mismatch"})
        hygiene = e_run_checks(ctx, r)
        checks = hygiene + [
            ("退出碼 1", r["rc"] == 1),
            ("F2、F2-format、F3、F4 通過；F3-reply 與 F5 失敗",
             all(step_ok(dict(steps=r["steps"]), s) is True for s in ("F2", "F2-format", "F3", "F4"))
             and step_ok(dict(steps=r["steps"]), "F3-reply") is False and step_ok(dict(steps=r["steps"]), "F5") is False),
            ("summary['串接']['結果']=='不通過' 且 F 整體=='不通過'",
             bool(r["summary"]) and r["summary"]["串接"]["結果"] == "不通過" and "F3-reply" in r["summary"]["串接"]["失敗步驟"]
             and r["summary"]["F 整體"] == "不通過"),
        ]
        out.append((dict(name="sc_f_reply_mismatch", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 6. sc_f_int_term
    if want("sc_f_int_term"):
        ctx = e_ctx("sc_f_int_term")
        ready = lambda runs_dir: any((d / "evidence" / "F2-ui" / "browser.json").exists() for d in runs_dir.glob("F-*"))
        checks = []
        for idx, (sig_obj, want_rc, tag) in enumerate(((I, 130, "int"), (T, 143, "term")), 1):
            bid = f"f-batch-{tag}"
            auth = e_auth(ctx, stage="F", batch_id=bid, max_runs=3, _name=f"auth_{tag}")
            r = e_run(ctx, f"f_{tag}", args=("F",), auth=auth, gw_mode="slow", sig=sig_obj, sig_when=ready)
            checks += e_run_checks(ctx, r)
            ev = ledger_events(ctx, batch=bid)
            checks += [
                (f"[{tag}] 退出碼 {want_rc}", r["rc"] == want_rc),
                (f"[{tag}] 已啟動瀏覽器並登記", bool(r["work"]) and (r["work"] / "browser.planned").exists() and (r["work"] / "evidence" / "F2-ui" / "browser.json").exists()),
                (f"[{tag}] F 帳冊記錄 orig={want_rc} 並寫入 stop_batch",
                 len(ev) == 2 and ev[1]["orig"] == want_rc and bool(ev[1]["stop_batch"]) and str(want_rc) in ev[1]["stop_batch"]),
            ]
        out.append((dict(name="sc_f_int_term", rc=0, steps=[], report=[], calls=[], containers=[]), checks))

    # 7. sc_f_auth_gates
    if want("sc_f_auth_gates"):
        ctx = e_ctx("sc_f_auth_gates")
        auth_f = e_auth(ctx, stage="F", batch_id="f-gate-ok", max_runs=1, _name="auth_f_ok")
        auth_f_exp = e_auth(ctx, stage="F", batch_id="f-gate-exp", valid_from=NOW_FN(-120), valid_until=NOW_FN(-1), _name="auth_f_exp")
        auth_f_files = json.loads(auth_f.read_text())["files"]
        auth_f_badhash = e_auth(ctx, stage="F", batch_id="f-gate-hash", files={**auth_f_files, "F階段/b2_f4_close.mjs": "0" * 64}, _name="auth_f_hash")
        auth_r = e_auth(ctx, stage="R", batch_id="r-gate-mix")

        checks = [
            ("F 授權鎖定 8 檔且含 F階段/b2_f4_close.mjs", set(auth_f_files) == set(FILES8) and len(auth_f_files) == 8),
        ]
        no_res = lambda res: not (res["work"] and (res["work"] / "model-server.log").exists()) and not (res["work"] and (res["work"] / "browser.planned").exists())
        # Pre-WORK gates (exit 64, no $WORK, no docker calls)
        for label, kw in (
            ("缺 B2_F_AUTH", dict(args=("F",), auth=None)),
            ("缺 B2_EXECUTOR", dict(args=("F",), auth=auth_f, drop=("B2_EXECUTOR",))),
            ("B2_F_AUTH 不存在", dict(args=("F",), auth=ctx["dir"] / "missing-f-auth.json")),
            ("F 執行混用 R 授權", dict(args=("F",), auth=auth_r)),
            ("R 執行混用 F 授權", dict(args=("R",), auth=auth_f)),
            ("UC-41 無效 B2_Q4_VERSION=v9", dict(args=("F",), auth=auth_f, extra_env={"B2_Q4_VERSION": "v9"})),
        ):
            before_calls = len(read(ctx["docker"] / "calls.log").splitlines())
            r = e_run(ctx, f"gate_{len(checks)}", **kw)
            left, ports = e_hygiene(ctx, r)
            after_calls = len(read(ctx["docker"] / "calls.log").splitlines())
            checks.append((f"{label}：exit 64、未建結果目錄、未呼叫 docker、killpg 前後無殘留",
                           r["rc"] == 64 and not r["new"] and after_calls == before_calls
                           and _snap_clean(r["pre_cleanup"]) and _snap_clean(r["post_cleanup"]) and not left and not ports))

        # auth-check --expected-stage F gates (exit 64, F-auth false, no Ollama/Docker/Chrome)
        for label, a_path, ex_env in (
            ("F 授權過期", auth_f_exp, None),
            ("F 授權檔案雜湊不符", auth_f_badhash, None),
            ("UC-41 B2_Q4_VERSION=v4 混用 v3 F 授權", auth_f, {"B2_Q4_VERSION": "v4"}),
        ):
            before_calls = len(read(ctx["docker"] / "calls.log").splitlines())
            r = e_run(ctx, f"gate_{len(checks)}", args=("F",), auth=a_path, extra_env=ex_env)
            left, ports = e_hygiene(ctx, r)
            after_calls = len(read(ctx["docker"] / "calls.log").splitlines())
            checks.append((f"{label}：exit 64、F-auth=false、無任何 Ollama／Docker／Chrome 資源、killpg 前後無殘留",
                           r["rc"] == 64 and step_ok(dict(steps=r["steps"]), "F-auth") is False
                           and after_calls == before_calls and no_res(r)
                           and _snap_clean(r["pre_cleanup"]) and _snap_clean(r["post_cleanup"]) and not left and not ports))

        # Exhausted max_runs=1: run 1 passes (exit 0), run 2 rejected with exit 64 and no resources
        r1 = e_run(ctx, "gate_run1_ok", args=("F",), auth=auth_f)
        checks += e_run_checks(ctx, r1)
        checks.append(("max_runs=1 第一次 F 成功（exit 0）", r1["rc"] == 0))
        before_calls = len(read(ctx["docker"] / "calls.log").splitlines())
        r2 = e_run(ctx, "gate_run2_exhausted", args=("F",), auth=auth_f)
        left, ports = e_hygiene(ctx, r2)
        after_calls = len(read(ctx["docker"] / "calls.log").splitlines())
        checks.append(("max_runs=1 用盡後第二次 F：exit 64、F-auth=false、無任何 Ollama／Docker／Chrome 資源、killpg 前後無殘留",
                       r2["rc"] == 64 and step_ok(dict(steps=r2["steps"]), "F-auth") is False
                       and after_calls == before_calls and no_res(r2)
                       and _snap_clean(r2["pre_cleanup"]) and _snap_clean(r2["post_cleanup"]) and not left and not ports))

        out.append((dict(name="sc_f_auth_gates", rc=64, steps=[], report=[], calls=[], containers=[]), checks))

    def _f_close_fail_base_checks(ctx, r, batch_id):
        w = r["work"]
        fclose = json.loads(read(w / "evidence" / "F4-close-check.json") or "{}") if w else {}
        ev = ledger_events(ctx, batch=batch_id)
        steps_d = dict(steps=r["steps"])
        checks = e_run_checks(ctx, r) + [
            ("退出碼 1", r["rc"] == 1),
            ("F2、F2-format、F3、F3-reply 通過；F4 與 F5 失敗",
             all(step_ok(steps_d, s) is True for s in ("F2", "F2-format", "F3", "F3-reply"))
             and step_ok(steps_d, "F4") is False and step_ok(steps_d, "F5") is False),
            ("check-f-close 回報 ok=false", fclose.get("ok") is False),
            ("summary['清理']['結果']=='不通過' 且 F 整體=='不通過'",
             bool(r["summary"]) and r["summary"]["清理"]["結果"] == "不通過" and r["summary"]["F 整體"] == "不通過"),
            ("F 帳冊記下 start 與 end（orig=1、final=1、cleanup_failed=0、stop_batch=null）",
             [e["event"] for e in ev] == ["start", "end"] and ev[1]["orig"] == 1 and ev[1]["final"] == 1
             and ev[1]["cleanup_failed"] == 0 and ev[1]["stop_batch"] is None),
        ]
        return checks, fclose

    # 8. sc_f_close_rpc_cli_fail（改測 Control UI /acp close 被拒絕 close-deny → exit 43）
    if want("sc_f_close_rpc_cli_fail"):
        ctx = e_ctx("sc_f_close_rpc_cli_fail")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-rpc-fail", max_runs=3)
        r = e_run(ctx, "f_rpc_fail", args=("F",), auth=auth, gw_mode="close-deny")
        checks, fclose = _f_close_fail_base_checks(ctx, r, "f-batch-rpc-fail")
        w = r["work"]
        f4_res = json.loads(read(w / "evidence" / "F4-acp-close.json") or "{}") if w else {}
        f4_detail = next((s["detail"] for s in r["steps"] if s["step"] == "F4"), "")
        checks += [
            ("F4 保留 close_rc=43、F4-acp-close.json 記下 operator.admin 拒絕且 rpc_ok=false",
             "close_rc=43" in f4_detail
             and f4_res.get("exit_code") == 43
             and f4_res.get("closed_confirmed") is False
             and "operator.admin" in str(f4_res.get("reply_text") or "")
             and fclose.get("rpc_ok") is False),
        ]
        out.append((dict(name="sc_f_close_rpc_cli_fail", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 9. sc_f_close_rpc_error（改測 Control UI /acp close 無回覆逾時 close-silent → exit 43）
    if want("sc_f_close_rpc_error"):
        ctx = e_ctx("sc_f_close_rpc_error")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-rpc-err", max_runs=3)
        r = e_run(ctx, "f_rpc_err", args=("F",), auth=auth, gw_mode="close-silent")
        checks, fclose = _f_close_fail_base_checks(ctx, r, "f-batch-rpc-err")
        w = r["work"]
        f4_res = json.loads(read(w / "evidence" / "F4-acp-close.json") or "{}") if w else {}
        f4_detail = next((s["detail"] for s in r["steps"] if s["step"] == "F4"), "")
        checks += [
            ("F4 無回覆逾時回 close_rc=43、closed_confirmed=false 且 rpc_ok=false",
             "close_rc=43" in f4_detail
             and f4_res.get("exit_code") == 43
             and f4_res.get("closed_confirmed") is False
             and fclose.get("rpc_ok") is False),
        ]
        out.append((dict(name="sc_f_close_rpc_error", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 10. sc_f_close_top_fail
    if want("sc_f_close_top_fail"):
        ctx = e_ctx("sc_f_close_top_fail")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-top-fail", max_runs=3)
        r = e_run(ctx, "f_top_fail", args=("F",), auth=auth, extra_env={"FAKE_F4_MODE": "top_fail"})
        checks, fclose = _f_close_fail_base_checks(ctx, r, "f-batch-top-fail")
        f4_detail = next((s["detail"] for s in r["steps"] if s["step"] == "F4"), "")
        checks += [
            ("F4 保留 top_rc=1、rpc_ok=true、top_ok=false",
             "top_rc=1" in f4_detail and fclose.get("rpc_ok") is True
             and fclose.get("top_ok") is False and fclose.get("top_rc") == 1),
        ]
        out.append((dict(name="sc_f_close_top_fail", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 11. sc_f_close_unknown_state
    if want("sc_f_close_unknown_state"):
        ctx = e_ctx("sc_f_close_unknown_state")
        auth = e_auth(ctx, stage="F", batch_id="f-batch-unk-state", max_runs=3)
        r = e_run(ctx, "f_unk_state", args=("F",), auth=auth, extra_env={"FAKE_F4_MODE": "unknown_state"})
        checks, fclose = _f_close_fail_base_checks(ctx, r, "f-batch-unk-state")
        checks += [
            ("check-f-close 拒絕未知狀態 ?（rpc_ok=true、top_ok=true、proc_ok=false）",
             fclose.get("rpc_ok") is True and fclose.get("top_ok") is True and fclose.get("proc_ok") is False),
        ]
        out.append((dict(name="sc_f_close_unknown_state", rc=r["rc"], steps=r["steps"], report=r["report"], calls=[], containers=[]), checks))

    # 12. sc_f_hygiene_catches_leak（反例：刻意遺留同群組子程序，驗證 killpg 前抓到殘留、e_run_checks 轉紅、finally 安全網收尾零殘留）
    if want("sc_f_hygiene_catches_leak"):
        ctx = e_ctx("sc_f_hygiene_catches_leak")
        leak_entry = ctx["dir"] / "leak_child.zsh"
        leak_entry.write_text(
            "#!/bin/zsh\n"
            "/bin/sleep 120 </dev/null >/dev/null 2>&1 &\n"
            "print -r -- $!\n"
            "exit 0\n",
            encoding="utf-8",
        )
        ctx["entry"] = leak_entry
        res = e_run(ctx, "leak_child", auth=None)
        m_pid = re.search(r"(\d+)", res["stdout"])
        leaked_pid = int(m_pid.group(1)) if m_pid else None
        try:
            run_checks = e_run_checks(ctx, res)
            leak_check_hits = [good for lbl, good in run_checks if "killpg 前沒有殘留程序" in lbl]
            pre = res.get("pre_cleanup") or {}
            post = res.get("post_cleanup") or {}
            checks = [
                ("極簡反例腳本正常退出（rc=0）且印出刻意遺留的子程序 pid",
                 res["rc"] == 0 and isinstance(leaked_pid, int) and leaked_pid > 0),
                ("killpg 之前 pre_cleanup['pgid_pids'] 非空且包含刻意遺留的子程序 pid",
                 bool(pre.get("pgid_pids")) and leaked_pid in pre.get("pgid_pids", [])),
                ("e_run_checks() 的 killpg 前殘留程序檢查確實回傳 False（轉紅失敗）",
                 len(leak_check_hits) == 1 and leak_check_hits[0] is False),
                ("finally 安全網收尾後 post_cleanup 的 pgid_pids 與 matching_pids 皆空",
                 post.get("pgid_pids") == [] and post.get("matching_pids") == [] and post.get("ports") == []),
                ("刻意遺留的子程序 pid 已不再存活（無殘留 sleep 污染宿主機）",
                 leaked_pid is not None and not pid_alive(leaked_pid)),
            ]
        finally:
            if leaked_pid is not None:
                try:
                    os.kill(leaked_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        out.append((dict(name="sc_f_hygiene_catches_leak", rc=res["rc"], steps=[], report=[], calls=[], containers=[]), checks))

    return out


def all_groups():
    """每個群組是一個回傳 [(結果, 檢查清單)] 的函式；指定情境名稱時，H／E 群組內的 add() 只執行被選中的情境。"""
    return [sc_tools, sc_first_round, sc_second_review, sc_h_r3, sc_h_r0, sc_h_r4, sc_tools_v8,
            sc_m3_session_create, sc_h_r2_session_create,
            sc_entry_args, sc_entry_runs, sc_entry_fail_then_pass, sc_entry_ollama_version, sc_entry_int,
            sc_entry_s2_init, sc_f_tools, sc_f_entry_suite]


def _parse_cli_args(raw_args):
    do_mutation = False
    do_mutation_m5 = False
    only_prefixes = []
    repeat_n = 1
    sel_args = []
    i = 0
    while i < len(raw_args):
        a = raw_args[i]
        if a == "--mutation-check":
            do_mutation = True
            i += 1
        elif a == "--mutation-check-m5":
            do_mutation_m5 = True
            i += 1
        elif a == "--only-prefix":
            if i + 1 >= len(raw_args):
                raise ValueError("--only-prefix 缺少值")
            only_prefixes.extend(x for x in raw_args[i + 1].split(",") if x)
            i += 2
        elif a.startswith("--only-prefix="):
            only_prefixes.extend(x for x in a.split("=", 1)[1].split(",") if x)
            i += 1
        elif a == "--repeat":
            if i + 1 >= len(raw_args):
                raise ValueError("--repeat 缺少值")
            repeat_n = int(raw_args[i + 1])
            i += 2
        elif a.startswith("--repeat="):
            repeat_n = int(a.split("=", 1)[1])
            i += 1
        elif a.startswith("-"):
            raise ValueError(f"未知參數：{a}")
        else:
            sel_args.append(a)
            i += 1
    if repeat_n < 1:
        raise ValueError("--repeat 必須是正整數")
    return do_mutation, do_mutation_m5, only_prefixes, repeat_n, sel_args


def main():
    try:
        do_mutation, do_mutation_m5, only_prefixes, repeat_n, sel_args = _parse_cli_args(sys.argv[1:])
    except ValueError as e:
        print(f"參數錯誤：{e}", file=sys.stderr)
        return 2
    if (do_mutation or do_mutation_m5) and not sel_args and not only_prefixes:
        rc = 0
        if do_mutation:
            mrc = run_mutation_check()
            rc = rc or mrc
        if do_mutation or do_mutation_m5:
            mrc_m5 = run_mutation_check_m5()
            rc = rc or mrc_m5
        return rc
    SELECT.update(sel_args)
    SELECT_PREFIXES[:] = only_prefixes

    total_failed = 0
    seen_rcs = {}
    last_results = []
    for rep_idx in range(1, repeat_n + 1):
        if repeat_n > 1:
            print(f"=== Repeat {rep_idx}/{repeat_n} ===", flush=True)
        results, failed = [], 0
        for group in all_groups():
            for r, checks in group():
                if (SELECT or SELECT_PREFIXES) and not is_selected(r["name"]):
                    continue
                ok = all(c[1] for c in checks)
                failed += not ok
                print(f"{'OK  ' if ok else 'FAIL'} {r['name']} rc={r['rc']}", flush=True)
                for label, good in checks:
                    if not good:
                        print(f"       不符：{label}")
                seen_rcs.setdefault(r["name"], []).append((ok, r["rc"]))
                results.append({"name": r["name"], "rc": r["rc"], "ok": ok, "checks": [{"check": c[0], "ok": bool(c[1])} for c in checks],
                                "report": r.get("report", []), "steps": [{k: s[k] for k in ("group", "step", "kind", "ok", "detail")} for s in r.get("steps", [])],
                                "docker_calls": [c.split()[0] for c in r.get("calls", []) if c.strip()], "containers_left": r.get("containers", [])})
        if (SELECT or SELECT_PREFIXES) and not results:
            print(f"沒有符合名稱或前綴的情境：{sorted(SELECT)} prefixes={SELECT_PREFIXES}")
            return 1
        print(f"{len(results)} 個情境，{failed} 個不符", flush=True)
        total_failed += failed
        last_results = results

    if repeat_n > 1:
        for nm, hist in seen_rcs.items():
            if len({rc for _, rc in hist}) > 1 or not all(ok for ok, _ in hist):
                print(f"FAIL [repeat 一致性] {nm} history={hist}", flush=True)
                total_failed += 1

    if not SELECT and not SELECT_PREFIXES:
        (HERE / "results.json").write_text(json.dumps(last_results, ensure_ascii=False, indent=1) + "\n")
    rc = 1 if total_failed else 0
    if do_mutation:
        mrc = run_mutation_check()
        rc = rc or mrc
    if do_mutation or do_mutation_m5:
        mrc_m5 = run_mutation_check_m5()
        rc = rc or mrc_m5
    return rc


if __name__ == "__main__":
    sys.exit(main())
