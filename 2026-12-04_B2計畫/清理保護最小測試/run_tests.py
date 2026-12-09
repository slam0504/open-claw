import json, os, signal, subprocess, sys, time, pathlib
HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "runs"
def alive(pid):
    try: os.kill(pid, 0); return True
    except ProcessLookupError: return False
def run(name, script_args, sig=None, sig_delay=0.5, second_sig_delay=None, env_extra=None, timeout=45):
    work = OUT / name; work.mkdir(parents=True, exist_ok=True)
    for f in work.iterdir(): f.unlink()
    env = dict(os.environ, **(env_extra or {}))
    t0 = time.time()
    # 輸出寫檔而不是管線：故意留下的殘留程序會繼承管線，讓 communicate 等不到結束
    fo, fe = open(work/"stdout.txt","w"), open(work/"stderr.txt","w")
    p = subprocess.Popen([*script_args(work)], env=env, start_new_session=True, stdout=fo, stderr=fe)
    while not ((work/"marker").exists() and "ready" in (work/"marker").read_text()):
        if time.time()-t0 > 5: break
        time.sleep(0.02)
    t_sig = None
    if sig:
        time.sleep(sig_delay); os.kill(p.pid, sig); t_sig = time.time()
        if second_sig_delay:
            time.sleep(second_sig_delay); os.kill(p.pid, sig)
    p.wait(timeout=timeout); fo.close(); fe.close()
    err = (work/"stderr.txt").read_text()
    t_end = time.time()
    rd = lambda f: (work/f).read_text() if (work/f).exists() else ""
    state_pids = [int(l.split()[1]) for l in rd("state").splitlines() if l.startswith("pid ")]
    effects = rd("effects.log").splitlines()
    killed = [int(l.split()[1]) for l in effects if l.startswith("killed ")]
    # 假資源 sleep 1000 的 PID 由 report 取得
    rep = [json.loads(l) for l in rd("cleanup-report.jsonl").splitlines()]
    # 只清除本筆測試自己的程序群組（start_new_session 讓群組 ID 等於 p.pid），不影響機器上其他同名程序
    candidates = subprocess.run(["pgrep","-f","sleep (1000|1001|30)$"],capture_output=True,text=True).stdout.split()
    leftover = []
    for candidate in candidates:
        try:
            if os.getpgid(int(candidate)) == p.pid: leftover.append(candidate)
        except ProcessLookupError: pass
    try: os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError: pass
    res = dict(name=name, rc=p.returncode, state_after=rd("state").splitlines(), marker=rd("marker").split(), effects=effects,
               report=rep, stderr=err.strip(), leftover_sleep_pids=leftover,
               signal_to_exit_s=round(t_end-t_sig,2) if t_sig else None)
    (work/"result.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
    return res
case = lambda scen: (lambda w: ["/bin/zsh", str(HERE/"case.zsh"), scen, str(w)])
T, I = signal.SIGTERM, signal.SIGINT
results = [
  run("old_pattern_term", lambda w: ["/bin/zsh", str(HERE/"old_pattern.zsh"), str(w)], sig=T, sig_delay=0.3),
  run("normal", case("normal")),
  run("fail_top", case("fail_top")),
  run("fail_in_func", case("fail_in_func")),
  run("timeout_in_func", case("timeout_in_func")),
  run("conditionals", case("conditionals")),
  run("exit3", case("exit3")),
  run("term_loop", case("term_loop"), sig=T),
  run("term_fg", case("term_fg"), sig=T),
  run("term_wait", case("term_wait"), sig=T),
  run("int_wait", case("int_wait"), sig=I),
  run("cleanup_fail", case("cleanup_fail")),
  run("cleanup_fail_exit3", case("cleanup_fail_exit3")),
  run("double", case("double")),
  run("term_during_cleanup", case("term_during_cleanup"), sig=T, second_sig_delay=0.7, env_extra={"SLOW_CLEANUP":"2"}),
  run("watchdog", case("watchdog")),
  run("watchdog_normal", case("watchdog_normal")),
  run("kill_fail", case("kill_fail"), env_extra={"B2_TERM_GRACE":"1"}),
  run("kill_noop", case("kill_noop"), env_extra={"B2_TERM_GRACE":"1"}),
  run("child_kill_fail", case("child_kill_fail"), sig=T, env_extra={"B2_TERM_GRACE":"1"}),
  run("watchdog_kill_fail", case("watchdog_kill_fail"), env_extra={"B2_TERM_GRACE":"1"}),
  run("term_ignored", case("term_ignored"), env_extra={"B2_TERM_GRACE":"1"}),
  run("ps_fail", case("ps_fail"), env_extra={"B2_TERM_GRACE":"1"}),
  run("ps_fail_after_term", case("ps_fail_after_term"), env_extra={"B2_TERM_GRACE":"1"}),
  run("ps_one_error", case("ps_one_error"), env_extra={"B2_TERM_GRACE":"1"}),
  run("ps_after_kill", case("ps_after_kill"), env_extra={"B2_TERM_GRACE":"1"}),
  run("oldtrap_term_fg_in_func", case("oldtrap_term_fg_in_func"), sig=T),
  run("oldtrap_int_fg_in_func", case("oldtrap_int_fg_in_func"), sig=I),
  run("term_fg_in_func", case("term_fg_in_func"), sig=T),
  run("int_fg_in_func", case("int_fg_in_func"), sig=I),
  run("report_quotes", case("report_quotes"), env_extra={"B2_TERM_GRACE":"1"}),
]
# 彙整成 results.json（依名稱排序），供計畫草案第 5 節引用
(HERE / "results.json").write_text(json.dumps(sorted(results, key=lambda r: r["name"]), ensure_ascii=False, indent=1) + "\n")
for r in results:
    print(json.dumps({k: r[k] for k in ("name","rc","state_after","effects","signal_to_exit_s","leftover_sleep_pids","stderr")}, ensure_ascii=False))
    for x in r["report"]: print("   ", x)
