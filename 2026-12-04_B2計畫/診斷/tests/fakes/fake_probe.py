#!/usr/bin/env python3
"""假 b2_diag_probe.mjs（只給 診斷/tests 用；測試把 NODE 指到 python、PROBE 指到這支）。
參數同介面規格第 3 節。依 messages.json 逐則呼叫快照掛勾 before-<id>／done-<id>／end，寫 timeline.json、result.json、reply.txt，
並啟動一個假瀏覽器程序（fake_browser.py，登記 browser.json）。短任務完成時把假的 Gateway 狀態寫到 $FAKE_DOCKER_DIR/state.json（供假 docker 匯出）。
環境變數：
  FAKE_PROBE_EXIT       結束碼（預設 0）；60＝在 FAKE_PROBE_STOP_AT 那則停止；61／62／63／64 直接以該碼結束（62 不啟動瀏覽器）
  FAKE_PROBE_STOP_AT    停在這個訊息 id（呼叫 before-<id> 後不呼叫 done，結束碼 60）
  FAKE_PROBE_HANG       1＝啟動瀏覽器、記錄登記後長時間睡眠（供外層逾時、INT、TERM 情境）
  FAKE_PROBE_LEAK       1＝把 token 寫進輸出目錄（模擬輸出含 token）
  FAKE_PROBE_BAD_HOOK   記錄掛勾失敗但不停止（預設本來就不停止，只記錄）
"""
import json, os, pathlib, re, subprocess, sys, time, uuid

a = {}
args = sys.argv[1:]
while args:
    a[args[0].lstrip("-")] = args[1]
    args = args[2:]
out = pathlib.Path(a["out-dir"]); out.mkdir(parents=True, exist_ok=True)
prof = a["profile-dir"]
msgs = json.loads(pathlib.Path(a["messages-file"]).read_text(encoding="utf-8"))
(out / "args.txt").write_text(" ".join(sys.argv[1:]) + "\n")
exit_code = int(os.environ.get("FAKE_PROBE_EXIT", "0"))
stop_at = os.environ.get("FAKE_PROBE_STOP_AT")
here = pathlib.Path(__file__).resolve().parent
orig = here.parent.parent.parent / "b2離線測試"
fdir = os.environ.get("FAKE_DOCKER_DIR", "")

if exit_code == 62:
    sys.exit(62)
os.makedirs(prof, mode=0o700, exist_ok=True)
info = subprocess.run([sys.executable, str(orig / "fake_browser.py"), prof, "0"], capture_output=True, text=True).stdout.split()
bpid, bpgid = int(info[0]), int(info[1])
(out / "browser.json").write_text(json.dumps({"pid": bpid, "pgid": bpgid, "profile_dir": prof, "chrome_path": a["chrome"], "argv": []}))
if os.environ.get("FAKE_PROBE_LEAK"):
    (out / "leak.txt").write_text("token=" + pathlib.Path(a["token-file"]).read_text().strip() + "\n")
if os.environ.get("FAKE_PROBE_HANG"):
    time.sleep(600)
if exit_code == 61:
    os.kill(bpid, 15); sys.exit(61)

snaps = []
def hook(label):
    t0 = time.time()
    try:
        r = subprocess.run([a["snapshot-cmd"], label], timeout=40, capture_output=True)
        snaps.append({"label": label, "started_at": t0, "ended_at": time.time(), "exit_code": r.returncode, "timed_out": False})
    except subprocess.TimeoutExpired:
        snaps.append({"label": label, "started_at": t0, "ended_at": time.time(), "exit_code": None, "timed_out": True})

tl, spawn_key, sid, reply, task_text = [], None, None, None, None
stopped = None
for m in msgs:
    hook("before-" + m["id"])
    if stop_at == m["id"]:
        stopped = m["id"]; tl.append({"id": m["id"], "kind": m["kind"], "pressed": True, "completed": False, "stop_reason": "fake stop"}); break
    if m["kind"] == "spawn":
        sid = str(uuid.uuid4()); spawn_key = "agent:probe:acp:" + sid
    if m["kind"] == "task":
        task_text = m["text"]
        lines = [s.strip() for s in m["text"].split("\n")[1:] if s.strip()]
        reply = "\n".join("- " + s for s in lines) + "\n\n" + m["nonce"]
    tl.append({"id": m["id"], "kind": m["kind"], "text": m["text"], "pressed": True, "completed": True})
    hook("done-" + m["id"])
if not stopped:
    hook("end")
    if reply:
        (out / "reply.txt").write_text(reply, encoding="utf-8")
        if fdir:
            pathlib.Path(fdir, "state.json").write_text(json.dumps({"sessions": [{"key": spawn_key, "acpx_session_id": sid, "turns": [{"user_text": task_text, "reply_text": reply}]}]}))
(out / "timeline.json").write_text(json.dumps({"messages": tl, "snapshots": snaps}, ensure_ascii=False))
res = {"spawn": {"session_key": spawn_key}, "task": {"acpx_record_id": spawn_key, "acpx_session_id": sid}, "exit_code": 60 if stopped else exit_code}
(out / "result.json").write_text(json.dumps(res))
os.kill(bpid, 15)
sys.exit(60 if stopped else exit_code)
