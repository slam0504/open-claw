#!/usr/bin/env python3
"""診斷觀察程式（b2_diag_probe.mjs）的離線測試：真實的無視窗 Chrome 操作假的 Control UI（ui-driver/fake-ui/fake_gateway.mjs）。

規格：診斷計畫_首則使用者訊息保存_v3.md 第 4、7.1、8.3 節；診斷/介面規格.md 第 2、3 節。只用 Python 3 標準函式庫。
用法：python3 run_probe_tests.py [--only id1,id2] [--probe 受測程式路徑] [--results 路徑]
結果寫到 診斷/tests/probe_results.json，標準輸出印總表；任一情境不通過就以 1 結束。

測試的暫存資料一律放在專案的 .scratch/b2-diag-dev/probe/<執行代號>/<情境代號>/ 底下（不用 /tmp）。
不呼叫 Docker／Ollama／b2.sh；網路只連 127.0.0.1；只終止「指令列含本次情境資料目錄」的 Chrome 程序，絕不以程式名稱終止 Chrome。
快照掛勾用一個小的 sh 腳本：把「label 與當下毫秒時間」附加寫進檔案（可設定某個 label 睡很久或失敗）。
"""
import argparse
import datetime
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DIAG = HERE.parent
REPO_ROOT = DIAG.parents[1]
NODE = '/opt/homebrew/bin/node'
CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
PROBE = DIAG / 'b2_diag_probe.mjs'
FAKE = DIAG.parent / 'ui-driver' / 'fake-ui' / 'fake_gateway.mjs'
# @bdd-scenario: UC-6
SCRATCH = REPO_ROOT / '.scratch' / 'b2-diag-dev' / 'probe'
SPAWN_TEXT = '/acp spawn claude --bind here'

MSG_KEYS = ['id', 'kind', 'pressed', 'press_at_ms', 'before_assistant_count', 'before_spawned_count', 'text', 'samples', 'c1_at_ms', 'c2_at_ms',
            'c3_at_ms', 'completed', 'stop_reason', 'spawn_key', 'b2_after_user_would_pass', 'user_first_seen_ms', 'user_last_seen_ms',
            'post_done_samples']
SAMPLE_KEYS = {'t_ms', 'connected', 'emptied', 'input_ok', 'stop', 'user_seen', 'match_count', 'read_error'}


# ---------------------------------------------------------------- 基礎工具
def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec='seconds')


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def ps_rows():
    out = subprocess.run(['ps', '-axww', '-o', 'pid=,pgid=,stat=,command='], capture_output=True, text=True, check=True).stdout
    rows = []
    for line in out.splitlines():
        m = re.match(r'^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$', line)
        if m:
            rows.append({'pid': int(m[1]), 'pgid': int(m[2]), 'stat': m[3], 'command': m[4]})
    return rows


def has_arg(command, needle):
    i = command.find(needle)
    while i != -1:
        nxt = command[i + len(needle):i + len(needle) + 1]
        if nxt in ('', ' '):
            return True
        i = command.find(needle, i + 1)
    return False


def procs_with_profile(profile):
    needle = f'--user-data-dir={profile}'
    return [r for r in ps_rows() if not r['stat'].startswith('Z') and has_arg(r['command'], needle)]


def kill_profile_procs(profile):
    """只終止指令列含本次情境資料目錄的程序（先 TERM，再 KILL）。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        rows = procs_with_profile(profile)
        if not rows:
            return
        for r in rows:
            try:
                os.kill(r['pid'], sig)
            except ProcessLookupError:
                pass
        end = time.time() + 5
        while time.time() < end and procs_with_profile(profile):
            time.sleep(0.2)


def http_json(url, data=None, timeout=3):
    req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(), method='GET' if data is None else 'POST',
                                 headers={'content-type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode() or '{}')


def wait_for(cond, timeout, step=0.2):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(step)
    return None


def port_open(port):
    s = socket.socket()
    s.settimeout(0.5)
    try:
        s.connect(('127.0.0.1', port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_text(p):
    try:
        return Path(p).read_text(encoding='utf8')
    except OSError:
        return None


def read_json(p):
    t = read_text(p)
    if t is None:
        return None
    try:
        return json.loads(t)
    except ValueError:
        return None


# ---------------------------------------------------------------- 情境定義
class Case:
    def __init__(self, cid, name, flags='', seq='S2', exp=0, t_post=4, t_connect=None, hook_slow=None, hook_fail=None, extra=None, kind='normal',
                 timeouts=None, args_mode=None, chrome=None, prehook=None, sig=None, expect_hooks=None, msgs=None):
        self.id, self.name, self.flags, self.seq, self.exp = cid, name, flags, seq, exp
        self.t_post, self.t_connect, self.hook_slow, self.hook_fail = t_post, t_connect, hook_slow, hook_fail
        self.extra, self.kind, self.timeouts = extra, kind, timeouts or {}
        self.args_mode, self.chrome, self.prehook, self.sig, self.expect_hooks, self.msgs = args_mode, chrome, prehook, sig, expect_hooks, msgs


class Ctx:
    pass


def chk(ctx, name, ok, detail=''):
    ctx.checks.append({'name': name, 'ok': bool(ok), 'detail': str(detail)[:400]})


def task_text(nonce):
    return f'請把下列句子整理成條列，並在回覆最後單獨一行寫出代碼 {nonce}。\n今天天氣晴朗。\n會議改到下午三點。\n記得帶筆電。'


def build_messages(case, nonce):
    to = {'text': 40, 'doctor': 40, 'spawn': 40, 'task': 60}
    to.update(case.timeouts)
    text = {'id': 'm1', 'kind': 'text', 'text': f'診斷訊息：請只回覆「收到」。代碼 {nonce}-a', 'timeout_s': to['text']}
    doctor = {'id': 'm1', 'kind': 'doctor', 'text': '/acp doctor', 'timeout_s': to['doctor']}

    def spawn(i):
        return {'id': f'm{i}', 'kind': 'spawn', 'text': SPAWN_TEXT, 'timeout_s': to['spawn']}

    def task(i):
        return {'id': f'm{i}', 'kind': 'task', 'text': task_text(nonce), 'timeout_s': to['task'], 'nonce': nonce}
    if case.msgs:
        return case.msgs(nonce, to)
    return {'S1': [text, spawn(2), task(3)], 'S2': [spawn(1), task(2)], 'S3': [doctor, spawn(2), task(3)]}[case.seq]


def hook_script(case, log, pidfile):
    lines = ['#!/bin/sh', f'LOG={json.dumps(str(log))}',
             'TS=$(perl -MTime::HiRes=time -e \'printf "%d", time()*1000\')',
             'echo "$1 $TS" >> "$LOG"']
    if case.hook_slow:
        lbl, sec = case.hook_slow
        lines.append(f'if [ "$1" = "{lbl}" ]; then echo $$ > {json.dumps(str(pidfile))}; exec sleep {sec}; fi')
    if case.hook_fail:
        lbl, code = case.hook_fail
        lines.append(f'if [ "$1" = "{lbl}" ]; then exit {code}; fi')
    lines.append('exit 0')
    return '\n'.join(lines) + '\n'


def read_hooks(path):
    out = []
    for ln in (read_text(path) or '').splitlines():
        p = ln.split()
        if len(p) == 2:
            out.append((p[0], int(p[1])))
    return out


# ---------------------------------------------------------------- 檢查的共用函式
def tl_msg(ctx, mid):
    for m in (ctx.tl or {}).get('messages', []):
        if m.get('id') == mid:
            return m
    return None


def labels(ctx):
    return [h[0] for h in ctx.hooks]


def hook_ts(ctx, label):
    for h in ctx.hooks:
        if h[0] == label:
            return h[1]
    return None


def check_completed_message(ctx, mid, post, kind):
    """一則正常完成的訊息：欄位齊全、C1–C3 與 C2 的實際經過、取樣值、完成後觀察。"""
    m = tl_msg(ctx, mid)
    chk(ctx, f'{mid}：timeline 記錄存在', m is not None)
    if m is None:
        return None
    missing = [k for k in MSG_KEYS if k not in m]
    chk(ctx, f'{mid}：timeline 欄位齊全', not missing, missing)
    chk(ctx, f'{mid}：pressed=true、completed=true、stop_reason 空', m['pressed'] is True and m['completed'] is True and m['stop_reason'] is None, f'{m["pressed"]} {m["completed"]} {m["stop_reason"]}')
    samples = m['samples']
    chk(ctx, f'{mid}：每次取樣的欄位固定、取樣至少 {post + 6} 次', bool(samples) and all(set(s) == SAMPLE_KEYS for s in samples) and len(samples) >= post + 6, len(samples))
    vals_ok = all(s[k] in (True, False, None) for s in samples for k in ('connected', 'emptied', 'input_ok', 'stop', 'user_seen'))
    chk(ctx, f'{mid}：五項取樣值都是 true／false／null', vals_ok)
    ts = [s['t_ms'] for s in samples]
    chk(ctx, f'{mid}：取樣時間遞增，相鄰取樣約 1 秒（900–2500 毫秒）', all(900 <= b - a <= 2500 for a, b in zip(ts, ts[1:])), ts[:12])
    c1, c2, c3 = m['c1_at_ms'], m['c2_at_ms'], m['c3_at_ms']
    chk(ctx, f'{mid}：C1、C2、C3 都有成立時間，且 C2 不早於 C1', c1 is not None and c2 is not None and c3 is not None and c2 >= c1, f'{c1} {c2} {c3}')
    first = m.get('c2_first_match_ms')
    chk(ctx, f'{mid}：C2 成立時間 − 第一次符合時間 ≥ 5000 毫秒（實際經過）', first is not None and c2 is not None and c2 - first >= 5000, f'c2={c2} first={first}')
    run = [s for s in samples if first is not None and c2 is not None and first <= s['t_ms'] <= c2]
    chk(ctx, f'{mid}：從第一次符合到 C2 成立，期間每次取樣四項都符合',
        bool(run) and all(s['connected'] is True and s['emptied'] is True and s['input_ok'] is True and s['stop'] is False for s in run), len(run))
    chk(ctx, f'{mid}：text 是送出的原文', m.get('text') == next(x['text'] for x in ctx.msgs if x['id'] == mid))
    now_ms = int(time.time() * 1000)
    absv = [m['press_at_ms'], m['c1_at_ms'], m['c2_at_ms'], m['c3_at_ms'], m['user_first_seen_ms'], m['user_last_seen_ms']] + [s['t_ms'] for s in samples]
    chk(ctx, f'{mid}：press_at_ms、c1/c2/c3、user_first/last_seen、各取樣 t_ms 都是絕對 epoch 毫秒（在按下時間與現在之間）',
        all(v is not None and m['press_at_ms'] - 1 <= v <= now_ms for v in absv) and all(v > 1.7e12 for v in absv), absv[:4])
    chk(ctx, f'{mid}：dom 檔名的毫秒是距按下的相對值（< 10 分鐘）', all(int(f.stem.split('-')[-1]) < 600000 for f in (ctx.out / 'dom').glob(f'{mid}-*.html')))
    chk(ctx, f'{mid}：有看到使用者訊息（user_first_seen_ms 不為空）', m['user_first_seen_ms'] is not None)
    pd = m['post_done_samples']
    chk(ctx, f'{mid}：完成後取樣成功數 ≥ {post - 1}、失敗數 0、最後一次成功取樣讀得到使用者訊息', pd['ok'] >= post - 1 and pd['failed'] == 0 and pd['last_ok_user_seen'] is True, pd)
    chk(ctx, f'{mid}：最後一次取樣距完成至少 {post} 秒', ts[-1] - m['done_at_ms'] >= post * 1000 - 100, f'last={ts[-1]} done={m["done_at_ms"]}')
    doms = sorted((ctx.out / 'dom').glob(f'{mid}-*.html'))
    chk(ctx, f'{mid}：每次成功取樣都有一份 dom/{mid}-<毫秒>.html', len(doms) >= len(samples) - 1 and len(doms) > 0, f'{len(doms)}/{len(samples)}')
    if kind == 'spawn':
        chk(ctx, f'{mid}：spawn_key 取到，b2_after_user_would_pass=true', bool(m['spawn_key']) and m['b2_after_user_would_pass'] is True, f'{m["spawn_key"]} {m["b2_after_user_would_pass"]}')
        chk(ctx, f'{mid}：按下前含 Spawned ACP session 的 Assistant 訊息 0 則', m['before_spawned_count'] == 0, m['before_spawned_count'])
    return m


def check_hooks_ordering(ctx, msgs, post):
    """掛勾：次序正確，before 在按下前、done 在完成後、下一則的 before 在完成後觀察 post 秒之後、end 在最後。"""
    exp = []
    for m in msgs:
        exp += [f'before-{m["id"]}', f'done-{m["id"]}']
    exp.append('end')
    chk(ctx, '掛勾呼叫順序正確', labels(ctx) == exp, labels(ctx))
    tss = [h[1] for h in ctx.hooks]
    chk(ctx, '掛勾時間遞增', tss == sorted(tss), tss)
    for i, m in enumerate(msgs):
        rec = tl_msg(ctx, m['id'])
        if not rec or not rec.get('press_at_ms'):
            continue
        b, d = hook_ts(ctx, f'before-{m["id"]}'), hook_ts(ctx, f'done-{m["id"]}')
        chk(ctx, f'{m["id"]}：before 掛勾早於按下', b is not None and b <= rec['press_at_ms'], f'{b} {rec["press_at_ms"]}')
        chk(ctx, f'{m["id"]}：done 掛勾在 C1–C3 成立之後', d is not None and d >= (rec['done_at_ms'] or 0) - 50, f'{d} {rec["done_at_ms"]}')
        nxt = hook_ts(ctx, f'before-{msgs[i + 1]["id"]}') if i + 1 < len(msgs) else hook_ts(ctx, 'end')
        chk(ctx, f'{m["id"]}：完成後先觀察 {post} 秒才進行下一步', nxt is not None and d is not None and nxt >= (rec['done_at_ms'] or 0) + post * 1000 - 100, f'{nxt}')
    snaps = (ctx.tl or {}).get('snapshots', [])
    chk(ctx, 'timeline.snapshots 與掛勾呼叫相同順序，欄位齊全、退出碼 0、未逾時',
        [s.get('label') for s in snaps] == exp and all(all(k in s for k in ('label', 'started_at', 'ended_at', 'exit_code', 'timed_out')) and s['exit_code'] == 0 and s['timed_out'] is False for s in snaps),
        [(s.get('label'), s.get('exit_code'), s.get('timed_out')) for s in snaps])


def check_full_run(ctx, msgs, post):
    check_hooks_ordering(ctx, msgs, post)
    for m in msgs:
        check_completed_message(ctx, m['id'], post, m['kind'])
    r, fk = ctx.res or {}, ctx.fake_state or {}
    chk(ctx, 'result.json：exit_code=0、stopped_at 空', r.get('exit_code') == 0 and r.get('stopped_at') is None, (r.get('exit_code'), r.get('stopped_at')))
    texts = [x['text'] for x in fk.get('received', [])]
    chk(ctx, '假 Gateway 依序收到每則訊息各一次', texts == [m['text'] for m in msgs], texts)
    chk(ctx, '假頁面回報送出按鈕 click 次數等於訊息數', fk.get('send_clicks') == len(msgs), fk.get('send_clicks'))
    kinds = [m['kind'] for m in msgs]
    sess = fk.get('sessions', [])
    if 'spawn' in kinds:
        chk(ctx, 'result.json：spawn.session_key 等於假 Gateway 建立的 key', bool(sess) and r.get('spawn', {}).get('session_key') == sess[0]['key'], (r.get('spawn'), sess[:1]))
    if 'task' in kinds:
        chk(ctx, 'result.json：task.acpx_record_id 等於 spawn.session_key，acpx_session_id 等於假 Gateway 的值',
            bool(sess) and r.get('task', {}).get('acpx_record_id') == sess[0]['key'] and r.get('task', {}).get('acpx_session_id') == sess[0]['acpx_session_id'], r.get('task'))
        reply = read_text(ctx.out / 'reply.txt')
        chk(ctx, 'reply.txt 存在且含本次代碼', reply is not None and ctx.nonce in reply, (reply or '')[:80])
        tm = tl_msg(ctx, msgs[-1]['id'])
        chk(ctx, 'task 的回覆擷取記錄為成功', tm and tm.get('reply_extract', {}).get('ok') is True, tm and tm.get('reply_extract'))
    chk(ctx, 'result.json：browser.closed_confirmed=true', r.get('browser', {}).get('closed_confirmed') is True)
    chk(ctx, 'result.json：token_checks.leak_found=false', r.get('token_checks', {}).get('leak_found') is False, r.get('token_checks'))
    for n in ('chat-log.html', 'page.aria.yml', 'timeline.json', 'result.json'):
        chk(ctx, f'{n} 存在', (ctx.out / n).exists())


# ---------------------------------------------------------------- 各情境的專屬檢查
def x_full(ctx):
    check_full_run(ctx, ctx.msgs, ctx.case.t_post)


def x_full_default_post(ctx):
    check_full_run(ctx, ctx.msgs, 15)  # 未傳 --t-post：預設 15 秒


def x_drop_first_user(ctx):
    m = tl_msg(ctx, 'm1')
    chk(ctx, 'drop-first-user：m1 照常完成（沒有因為使用者訊息消失而停止）', m and m['completed'] is True and m['stop_reason'] is None)
    chk(ctx, 'result.json 退出碼 0，後面的 task 也送出並完成', (ctx.res or {}).get('exit_code') == 0 and tl_msg(ctx, 'm2') and tl_msg(ctx, 'm2')['completed'] is True)
    last_t = m['samples'][-1]['t_ms']
    chk(ctx, 'user_first_seen_ms 有值，user_last_seen_ms 早於最後一次取樣', m['user_first_seen_ms'] is not None and m['user_last_seen_ms'] is not None and m['user_last_seen_ms'] < last_t - 5000, f'first={m["user_first_seen_ms"]} last={m["user_last_seen_ms"]} end={last_t}')
    pd = m['post_done_samples']
    chk(ctx, 'post_done_samples.last_ok_user_seen=false（成功取樣讀不到，不是 null）', pd['last_ok_user_seen'] is False and pd['ok'] >= 3 and pd['failed'] == 0, pd)
    chk(ctx, 'b2_after_user_would_pass=false（照實計算：回覆與使用者訊息無關聯）', m['b2_after_user_would_pass'] is False, m['b2_after_user_would_pass'])
    chk(ctx, 'C3 仍取到 spawn_key（無關聯的回覆只記錄）', bool(m['spawn_key']))
    chk(ctx, 'result.json 的 spawn.b2_after_user_would_pass=false、diagnostic_only=true（沒有任何欄位看起來像 B2 成功）',
        (ctx.res or {}).get('spawn', {}).get('b2_after_user_would_pass') is False and (ctx.res or {}).get('diagnostic_only') is True)
    chk(ctx, '沒有任何取樣的 user_seen 是 null（讀取沒有失敗，只是讀不到）', all(s['user_seen'] is not None for s in m['samples']))
    texts = [x['text'] for x in (ctx.fake_state or {}).get('received', [])]
    chk(ctx, '假 Gateway 收到 spawn 與 task 各一次', texts == [x['text'] for x in ctx.msgs], texts)


def x_read_failure(ctx):
    m = tl_msg(ctx, 'm1')
    nulls = [s for s in m['samples'] if s['user_seen'] is None]
    falses = [s for s in m['samples'] if s['user_seen'] is False and m['user_first_seen_ms'] is not None and s['t_ms'] > m['user_first_seen_ms']]
    chk(ctx, '聊天區暫時不存在的取樣：user_seen 與 match_count 是 null（至少 1 次）', len(nulls) >= 1 and all(s['match_count'] is None for s in nulls), len(nulls))
    chk(ctx, '第一次看到使用者訊息之後，沒有任何取樣把讀取失敗記成 false（使用者訊息其實一直都在）', not falses, [s['t_ms'] for s in falses])
    chk(ctx, '讀取失敗的取樣有 read_error 說明，正常取樣沒有', all(s['read_error'] for s in nulls) and all(not s['read_error'] for s in m['samples'] if s['user_seen'] is not None),
        [s['read_error'] for s in nulls][:2])
    chk(ctx, '聊天區讀取失敗不影響 C2 的四項（那幾次取樣的 connected／emptied／input_ok／stop 仍有值）',
        all(s['connected'] is True and s['emptied'] is True and s['input_ok'] is True and s['stop'] is False for s in nulls), nulls[:1])
    chk(ctx, '完成後取樣的失敗數與讀不到的次數分開計算，退出碼 0', m['completed'] is True and (ctx.res or {}).get('exit_code') == 0)


def x_rerender(ctx):
    for m in ctx.msgs:
        rec = tl_msg(ctx, m['id'])
        falses = [s for s in rec['samples'] if s['user_seen'] is False and s['t_ms'] - rec['press_at_ms'] > 1500]
        chk(ctx, f'{m["id"]}：回覆後整個聊天區重新渲染，仍讀得到使用者訊息（沒有 false）', not falses, [s['t_ms'] for s in falses][:5])
    chk(ctx, 'spawn 的 b2_after_user_would_pass=true', tl_msg(ctx, 'm1')['b2_after_user_would_pass'] is True)


def x_draft(ctx):
    m = tl_msg(ctx, 'm1')
    chk(ctx, 'C1 成立、C2 沒成立、stop_reason=timeout_c2', m['c1_at_ms'] is not None and m['c2_at_ms'] is None and m['stop_reason'] == 'timeout_c2', (m['c1_at_ms'], m['c2_at_ms'], m['stop_reason']))
    after = [s for s in m['samples'] if m['c1_at_ms'] is not None and s['t_ms'] >= m['c1_at_ms']]
    chk(ctx, 'C1 之後所有取樣：輸入框未清空（emptied=false）', bool(after) and all(s['emptied'] is False for s in after), [s['emptied'] for s in after][:6])
    chk(ctx, '回合進行中送出位置是「送出」而不是「停止」（沒有任何取樣 stop=true）', all(s['stop'] is not True for s in m['samples']))
    chk(ctx, '沒有 done／下一則的 before 掛勾', labels(ctx) == ['before-m1', 'end'], labels(ctx))
    chk(ctx, '假 Gateway 只收到第 1 則（不送下一則）', len((ctx.fake_state or {}).get('received', [])) == 1)
    chk(ctx, 'result.json：stopped_at=m1', (ctx.res or {}).get('stopped_at') == 'm1', (ctx.res or {}).get('stopped_at'))


def x_stop_flicker(ctx):
    m = tl_msg(ctx, 'm1')
    stops = [s for s in m['samples'] if s['stop'] is True and m['c1_at_ms'] is not None and s['t_ms'] > m['c1_at_ms']]  # C1 之後的停止（回合進行中的停止不算）
    chk(ctx, '取樣有看到「停止」（短暫顯示）', len(stops) >= 1, len(stops))
    if not stops:
        return
    first_stop, last_stop = stops[0]['t_ms'], stops[-1]['t_ms']
    pre = [s for s in m['samples'] if m['c1_at_ms'] is not None and m['c1_at_ms'] <= s['t_ms'] < first_stop and s['stop'] is False and s['emptied'] is True]
    chk(ctx, '停止出現之前，C1 之後已經有符合的取樣（確實是從已經開始累計的狀態被打斷）', len(pre) >= 1, [s['t_ms'] for s in pre])
    first = m.get('c2_first_match_ms')
    chk(ctx, '重新起算：最終那一段的第一次符合在最後一次看到停止之後', first is not None and first > last_stop, f'first={first} last_stop={last_stop}')
    chk(ctx, 'C2 成立時間晚於「最後一次看到停止之後 5 秒」', m['c2_at_ms'] is not None and m['c2_at_ms'] >= last_stop + 5000, f'c2={m["c2_at_ms"]} last_stop={last_stop}')
    chk(ctx, 'c2_at_ms − 第一次符合時間 ≥ 5000', first is not None and m['c2_at_ms'] - first >= 5000)
    chk(ctx, '若 C2 從第一次符合起算（不重新起算）會更早成立：停止之前的符合取樣到停止之前不到 5 秒', pre and (first_stop - pre[0]['t_ms']) < 5000)
    chk(ctx, '退出碼 0、訊息完成', m['completed'] is True and (ctx.res or {}).get('exit_code') == 0)


def x_spawn_silent(ctx):
    m = tl_msg(ctx, 'm1')
    chk(ctx, 'spawn 沒有回覆：stop_reason=timeout_c1，C1 沒成立', m['stop_reason'] == 'timeout_c1' and m['c1_at_ms'] is None and m['pressed'] is True, (m['stop_reason'], m['c1_at_ms']))
    chk(ctx, '假 Gateway 只收到 spawn（不送下一則）', [x['text'] for x in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT])
    chk(ctx, '掛勾：before-m1、end（沒有 done）', labels(ctx) == ['before-m1', 'end'], labels(ctx))
    chk(ctx, 'result.json：stopped_at=m1，spawn.session_key 空', (ctx.res or {}).get('stopped_at') == 'm1' and (ctx.res or {}).get('spawn', {}).get('session_key') is None)


def x_spawn_double(ctx):
    m = tl_msg(ctx, 'm1')
    chk(ctx, '出現 2 則 Spawned：stop_reason=spawn_replies_gt1，completed=false', m['stop_reason'] == 'spawn_replies_gt1' and m['completed'] is False, (m['stop_reason'], m['completed']))
    chk(ctx, '假 Gateway 只收到 spawn（不送下一則）', [x['text'] for x in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT])
    chk(ctx, '沒有採用任何一個 key：spawn.session_key 空、spawn_key 空', (ctx.res or {}).get('spawn', {}).get('session_key') is None and m['spawn_key'] is None)
    chk(ctx, '掛勾：before-m1、end（沒有 done）', labels(ctx) == ['before-m1', 'end'], labels(ctx))


def x_not_pressed(ctx):
    m = tl_msg(ctx, 'm1')
    fk = ctx.fake_state or {}
    chk(ctx, '未按下：pressed=false、send_dispatch=not_pressed 或 not_dispatched、stop_reason=press_failed', m['pressed'] is False and m['stop_reason'] == 'press_failed' and m['send_dispatch'] in ('not_pressed', 'not_dispatched') and m['samples'] == [], (m['pressed'], m['stop_reason'], m['send_dispatch']))
    chk(ctx, '假 Gateway 沒有收到任何訊息、送出按鈕 click 0 次', fk.get('received') == [] and fk.get('send_clicks') == 0, (fk.get('received'), fk.get('send_clicks')))
    chk(ctx, '掛勾：before-m1、end', labels(ctx) == ['before-m1', 'end'], labels(ctx))
    chk(ctx, 'result.json：possibly_sent 空、stopped_at=m1', (ctx.res or {}).get('possibly_sent') == [] and (ctx.res or {}).get('stopped_at') == 'm1')


def x_stop_visible(ctx):
    x_not_pressed(ctx)
    chk(ctx, '送出位置顯示停止：stop_clicks=0（程式沒有按停止）', (ctx.fake_state or {}).get('stop_clicks') == 0)


def x_spawn_preexisting(ctx):
    m = tl_msg(ctx, 'm1')
    chk(ctx, '按下前已有 Spawned 訊息：stop_reason=spawn_before_count_nonzero、不送出', m['stop_reason'] == 'spawn_before_count_nonzero' and m['pressed'] is False and m['before_spawned_count'] == 1, (m['stop_reason'], m['before_spawned_count']))
    chk(ctx, '假 Gateway 沒有收到任何訊息', (ctx.fake_state or {}).get('received') == [])


def x_not_connected(ctx):
    r = ctx.res or {}
    chk(ctx, '未連線：result.json stopped_at=connect，沒有任何掛勾、沒有 timeline 訊息', r.get('stopped_at') == 'connect' and labels(ctx) == [] and (ctx.tl or {}).get('messages') == [], (r.get('stopped_at'), labels(ctx)))
    chk(ctx, '假 Gateway 沒有收到訊息', (ctx.fake_state or {}).get('received') == [])


def x_chrome_fail(ctx):
    r = ctx.res or {}
    chk(ctx, 'Chrome 啟動失敗：stopped_at=launch，沒有掛勾', r.get('stopped_at') == 'launch' and labels(ctx) == [], (r.get('stopped_at'), labels(ctx)))


def x_args(ctx):
    r = ctx.res or {}
    chk(ctx, '沒有啟動瀏覽器（沒有 browser.json、沒有掛勾）', not (ctx.out / 'browser.json').exists() and labels(ctx) == [])
    if ctx.case.args_mode in ('missing', 'unknown'):
        chk(ctx, '輸出目錄維持空的', not any(ctx.out.iterdir()))
    elif ctx.case.args_mode == 'out_not_empty':
        chk(ctx, '非空的輸出目錄沒有被寫入任何東西', sorted(p.name for p in ctx.out.iterdir()) == ['existing.txt'])
    else:
        chk(ctx, 'result.json 記錄 exit_code=64、stopped_at=args', r.get('exit_code') == 64 and r.get('stopped_at') == 'args', (r.get('exit_code'), r.get('stopped_at')))


def x_leak(ctx):
    r = ctx.res or {}
    chk(ctx, 'result.json：token_checks.leak_found=true，探針不存截圖', r.get('token_checks', {}).get('leak_found') is True and not (ctx.out / 'page.png').exists(), r.get('token_checks'))
    chk(ctx, '訊息本身照常完成（洩漏在最後存檔才被發現），exit 63', tl_msg(ctx, 'm1')['completed'] is True)


def x_hook_fail(ctx):
    snaps = {s['label']: s for s in (ctx.tl or {}).get('snapshots', [])}
    b = snaps.get('before-m1', {})
    chk(ctx, '掛勾逾時：timed_out=true、exit_code 不是 0，探針照常繼續', b.get('timed_out') is True and b.get('exit_code') != 0, b)
    chk(ctx, '逾時的掛勾被終止（約 2 秒，不是睡滿 30 秒）', b.get('ended_at_ms') is not None and b['ended_at_ms'] - b['started_at_ms'] < 8000, (b.get('started_at_ms'), b.get('ended_at_ms')))
    pidf = ctx.base / 'hook.pid'
    pid = int((read_text(pidf) or '0').strip() or 0)
    chk(ctx, '逾時的掛勾程序已不存在', pid > 0 and not pid_alive(pid), pid)
    d = snaps.get('done-m1', {})
    chk(ctx, '掛勾失敗（退出碼 3）照實記錄，不影響流程', d.get('exit_code') == 3 and d.get('timed_out') is False, d)
    chk(ctx, '三個掛勾仍依序呼叫，退出碼 0', labels(ctx) == ['before-m1', 'done-m1', 'end'] and (ctx.res or {}).get('exit_code') == 0, labels(ctx))
    m = tl_msg(ctx, 'm1')
    chk(ctx, '訊息照常完成', m['completed'] is True)


def x_signal_hook(ctx):
    r, fk = ctx.res or {}, ctx.fake_state or {}
    chk(ctx, f'收到訊號後 {ctx.sig_limit} 秒內結束', ctx.signal_elapsed is not None and ctx.signal_elapsed < ctx.sig_limit, ctx.signal_elapsed)
    chk(ctx, '訊號當下 Chrome 確實存在（結束後已被關閉）', ctx.chrome_before_signal is True)
    chk(ctx, 'result.json：browser.closed_confirmed=true、stopped_at=m2', r.get('browser', {}).get('closed_confirmed') is True and r.get('stopped_at') == 'm2', (r.get('browser'), r.get('stopped_at')))
    chk(ctx, '收到訊號時 m2 的 before 掛勾還在執行；之後沒有 done／end／任何新掛勾', labels(ctx) == ['before-m1', 'done-m1', 'before-m2'], labels(ctx))
    chk(ctx, '假 Gateway 只收到 m1（m2 沒有送出）、送出按鈕 click 只有 1 次', [x['text'] for x in fk.get('received', [])] == [ctx.msgs[0]['text']] and fk.get('send_clicks') == 1, (len(fk.get('received', [])), fk.get('send_clicks')))
    m2 = tl_msg(ctx, 'm2')
    chk(ctx, 'm2：沒有填入、沒有按下（send_dispatch=not_dispatched、pressed=false、沒有取樣）', m2 and m2['pressed'] is False and m2['send_dispatch'] == 'not_dispatched' and m2['samples'] == [], m2 and (m2['pressed'], m2['send_dispatch']))
    chk(ctx, 'possibly_sent 是空陣列', r.get('possibly_sent') == [])
    pid = int((read_text(ctx.base / 'hook.pid') or '0').strip() or 0)
    chk(ctx, '正在執行的掛勾程序已被終止', pid > 0 and not pid_alive(pid), pid)


def x_signal_sample(ctx):
    r, fk = ctx.res or {}, ctx.fake_state or {}
    chk(ctx, f'收到訊號後 {ctx.sig_limit} 秒內結束', ctx.signal_elapsed is not None and ctx.signal_elapsed < ctx.sig_limit, ctx.signal_elapsed)
    chk(ctx, '訊號當下 Chrome 確實存在（結束後已被關閉）', ctx.chrome_before_signal is True)
    chk(ctx, 'result.json：browser.closed_confirmed=true、stopped_at=m1', r.get('browser', {}).get('closed_confirmed') is True and r.get('stopped_at') == 'm1', (r.get('browser'), r.get('stopped_at')))
    chk(ctx, '假 Gateway 只收到第 1 則、送出按鈕 click 只有 1 次（沒有再送）', len(fk.get('received', [])) == 1 and fk.get('send_clicks') == 1, (len(fk.get('received', [])), fk.get('send_clicks')))
    chk(ctx, '訊號之後沒有新的 done／end／before 掛勾', labels(ctx) == ['before-m1'], labels(ctx))
    m = tl_msg(ctx, 'm1')
    last = m['samples'][-1]['t_ms'] if m and m['samples'] else None
    chk(ctx, '最後一次取樣開始於送訊號之前（訊號之後沒有開始新的頁面讀取）', last is not None and last <= ctx.signal_at_ms + 50, f'last={last} signal={ctx.signal_at_ms}')
    chk(ctx, '送訊號時已按下且已取樣、未完成', m and m['pressed'] is True and m['completed'] is False and len(m['samples']) >= 1)
    chk(ctx, 'possibly_sent 是空陣列（按下已有結果）', r.get('possibly_sent') == [])


# ---------------------------------------------------------------- 單元：C2 判定的純函式（不開瀏覽器）
UNIT_JS = r"""
import { newC2State, c2Update } from %PROBE%;
const S = (t, o = {}) => ({ t_ms: t, connected: true, emptied: true, input_ok: true, stop: false, ...o });
const run = (samples, c1 = () => true) => { const st = newC2State(); const log = []; for (const s of samples) { c2Update(st, s, c1(s)); log.push(st.established); } return { est: st.established, at: st.at_ms, first: st.first_match_ms, log }; };
const out = {};
out.basic = run([0, 1000, 2000, 3000, 4000, 5000, 6000].map((t) => S(t)));
out.not_yet = run([0, 1000, 2000, 3000, 4000].map((t) => S(t)));
out.by_time_not_count = run([S(0), S(2600), S(5100)]);
out.just_short = run([S(0), S(1000), S(4999)]);
out.null_resets = run([S(0), S(1000), S(2000), S(3000, { emptied: null }), S(4000), S(5000), S(6000), S(7000), S(8000), S(9000), S(10000)]);
out.false_resets = run([S(0), S(1000), S(2000), S(3000, { stop: true }), S(4000), S(5000), S(6000), S(7000), S(8000), S(9000)]);
out.null_connected = run([S(0), S(2000), S(4000, { connected: null }), S(6000), S(8000), S(10000), S(12000), S(14000)]);
out.null_stop = run([S(0), S(2000), S(4000, { stop: null }), S(6000), S(8000), S(10000)]);
out.input_false = run([S(0), S(2000), S(4000, { input_ok: false }), S(6000), S(8000), S(10000)]);
out.c1_late = run([0, 1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000].map((t) => S(t)), (s) => s.t_ms >= 3000);
out.latched = (() => { const st = newC2State(); for (const t of [0, 5000]) c2Update(st, S(t), true); c2Update(st, S(6000, { stop: true }), true); return { est: st.established, at: st.at_ms }; })();
console.log(JSON.stringify(out));
"""


def run_unit_c2(run_dir, probe):
    checks = []

    def add(name, ok, detail=''):
        checks.append({'name': name, 'ok': bool(ok), 'detail': str(detail)[:300]})
    t0 = time.time()
    try:
        code = UNIT_JS.replace('%PROBE%', json.dumps(probe.resolve().as_uri()))
        p = subprocess.run([NODE, '--input-type=module', '-e', code], capture_output=True, text=True, timeout=60, cwd=str(run_dir))
        o = json.loads(p.stdout.strip().splitlines()[-1])
    except Exception as e:  # noqa: BLE001
        add('c2Update 可以被 import 並執行（需匯出 newC2State、c2Update）', False, f'{type(e).__name__}: {e} {getattr(locals().get("p"), "stderr", "")[:200]}')
        o = None
    if o:
        add('六個連續符合、相隔 5000 毫秒 → 成立，成立時間 5000', o['basic']['est'] and o['basic']['at'] == 5000 and o['basic']['log'][:5] == [False] * 5, o['basic'])
        add('4000 毫秒時尚未成立', not o['not_yet']['est'])
        add('以實際經過計算：只有 3 次取樣（0、2600、5100 毫秒）也成立', o['by_time_not_count']['est'] and o['by_time_not_count']['at'] == 5100, o['by_time_not_count'])
        add('差 1 毫秒不成立（0 → 4999）', not o['just_short']['est'])
        add('讀取失敗（null）重新起算：3000 的 null 之後，從 4000 起算，9000 成立', o['null_resets']['est'] and o['null_resets']['at'] == 9000 and o['null_resets']['log'][5] is False, o['null_resets'])
        add('不符合（false）重新起算：從 4000 起算，9000 成立', o['false_resets']['est'] and o['false_resets']['at'] == 9000, o['false_resets'])
        add('connected 為 null 重新起算：6000 起算，11000 以後（12000）成立', o['null_connected']['est'] and o['null_connected']['at'] == 12000, o['null_connected'])
        add('stop 為 null 重新起算：6000 起算，成立在 11000 以後（只有到 10000，不成立）', not o['null_stop']['est'], o['null_stop'])
        add('input_ok 為 false 重新起算', not o['input_false']['est'], o['input_false'])
        add('C1 之前的取樣不算：C1 在 3000 才成立 → 從 3000 起算，8000 成立', o['c1_late']['est'] and o['c1_late']['at'] == 8000 and o['c1_late']['first'] == 3000, o['c1_late'])
        add('成立之後不撤回（之後出現停止也維持成立）', o['latched']['est'] and o['latched']['at'] == 5000, o['latched'])
    passed = bool(checks) and all(c['ok'] for c in checks)
    return {'id': 'unit_c2', 'name': 'C2 判定函式（純函式，不開瀏覽器）', 'expected': {'exit_code': None}, 'actual': {'exit_code': None, 'elapsed_s': round(time.time() - t0, 1)},
            'checks': checks, 'passed': passed, 'dir': str(run_dir)}


# ---------------------------------------------------------------- 情境表
def build_cases():
    C = Case
    return [
        C('s1', 'S1：一般文字 → spawn → 短任務，全部完成（--t-post 用預設 15 秒）', seq='S1', t_post=15, flags='diag-replies', extra=x_full_default_post),
        C('s2', 'S2：spawn → 短任務，全部完成', seq='S2', extra=x_full),
        C('s3', 'S3：/acp doctor → spawn → 短任務，全部完成', seq='S3', flags='diag-replies', extra=x_full),
        C('drop_first_user', 'drop-first-user：使用者訊息在回覆後消失，探針照常完成', flags='drop-first-user', seq='S2', t_post=6, extra=x_drop_first_user),
        C('read_failure', '讀取失敗：回覆後聊天區暫時不存在 → 對應取樣是 null 不是 false', flags='diag-replies,log-flicker', msgs=lambda n, to: [{'id': 'm1', 'kind': 'text', 'text': f'診斷訊息：請只回覆「收到」。代碼 {n}-a', 'timeout_s': 40}], t_post=6, extra=x_read_failure,
          expect_hooks=['before-m1', 'done-m1', 'end']),
        C('rerender_after_reply', '回覆後整個聊天區重新渲染一次：仍讀得到使用者訊息', flags='rerender-after-reply', seq='S2', t_post=6, extra=x_rerender),
        C('draft_while_busy', '回合進行中有草稿：C2 不成立 → 退出碼 60，不送下一則', exp=60, flags='diag-replies,draft-while-busy',
          msgs=lambda n, to: [{'id': 'm1', 'kind': 'text', 'text': f'診斷訊息：請只回覆「收到」。代碼 {n}-a', 'timeout_s': 14}, {'id': 'm2', 'kind': 'spawn', 'text': SPAWN_TEXT, 'timeout_s': 40}], extra=x_draft),
        C('stop_flicker', '短暫顯示停止：C2 重新起算', flags='diag-replies,stop-flicker', t_post=3,
          msgs=lambda n, to: [{'id': 'm1', 'kind': 'text', 'text': f'診斷訊息：請只回覆「收到」。代碼 {n}-a', 'timeout_s': 60}], extra=x_stop_flicker),
        C('spawn_silent', 'spawn 沒有回覆 → 退出碼 60，不送下一則', exp=60, flags='spawn-silent', seq='S2', timeouts={'spawn': 8}, extra=x_spawn_silent),
        C('spawn_double', 'spawn 出現 2 則 Spawned → 退出碼 60，不送下一則', exp=60, flags='spawn-double', seq='S2', timeouts={'spawn': 30}, extra=x_spawn_double),
        C('spawn_preexisting', '按下前已有 Spawned 訊息 → 退出碼 60，不送出', exp=60, seq='S2', prehook='preload_spawned', extra=x_spawn_preexisting),
        C('send_stuck', '未按下：送出按鈕一直 disabled → 退出碼 60', exp=60, flags='send-stuck', seq='S2', extra=x_not_pressed),
        C('stop_visible', '未按下：一開始送出位置就是「停止」→ 退出碼 60，且不按停止', exp=60, flags='stop-visible', seq='S2', extra=x_stop_visible),
        C('not_connected', '未連線 → 退出碼 61', exp=61, flags='never-connect', seq='S2', t_connect=4, extra=x_not_connected),
        C('chrome_fail', 'Chrome 啟動失敗 → 退出碼 62', exp=62, seq='S2', chrome='NOSUCH', extra=x_chrome_fail),
        C('args_missing', '參數錯誤：缺少 --messages-file → 64', exp=64, seq='S2', args_mode='missing', kind='args', extra=x_args),
        C('args_unknown', '參數錯誤：未知參數 → 64', exp=64, seq='S2', args_mode='unknown', kind='args', extra=x_args),
        C('args_bad_kind', '參數錯誤：kind 不合法 → 64', exp=64, seq='S2', args_mode='bad_kind', kind='args', extra=x_args),
        C('args_no_nonce', '參數錯誤：task 的文字不含 nonce → 64', exp=64, seq='S2', args_mode='no_nonce', kind='args', extra=x_args),
        C('args_out_not_empty', '參數錯誤：輸出目錄不是空的 → 64', exp=64, seq='S2', args_mode='out_not_empty', kind='args', extra=x_args),
        C('args_hook_missing', '參數錯誤：--snapshot-cmd 不存在 → 64', exp=64, seq='S2', args_mode='hook_missing', kind='args', extra=x_args),
        C('leak_token', 'token 出現在頁面 → 退出碼 63，輸出檔都不含 token', exp=63, flags='leak-token,diag-replies', t_post=3,
          msgs=lambda n, to: [{'id': 'm1', 'kind': 'text', 'text': f'診斷訊息：請只回覆「收到」。代碼 {n}-a', 'timeout_s': 40}], extra=x_leak),
        C('hook_failures', '掛勾逾時與失敗只記錄，不影響流程', flags='diag-replies', t_post=2, hook_slow=('before-m1', 30), hook_fail=('done-m1', 3), kind='hookfail',
          msgs=lambda n, to: [{'id': 'm1', 'kind': 'text', 'text': f'診斷訊息：請只回覆「收到」。代碼 {n}-a', 'timeout_s': 40}], extra=x_hook_fail),
        C('sig_hook_int', 'INT：在 before-m2 掛勾執行中收到 → 130，m2 沒有送出', exp=130, kind='signal_hook', sig='INT', seq='S2', t_post=2, hook_slow=('before-m2', 60), extra=x_signal_hook),
        C('sig_hook_term', 'TERM：在 before-m2 掛勾執行中收到 → 143，m2 沒有送出', exp=143, kind='signal_hook', sig='TERM', seq='S2', t_post=2, hook_slow=('before-m2', 60), extra=x_signal_hook),
        C('sig_sample_int', 'INT：取樣中收到 → 130，不再有頁面操作', exp=130, kind='signal_sample', sig='INT', seq='S2', t_post=2, extra=x_signal_sample),
        C('sig_sample_term', 'TERM：取樣中收到 → 143，不再有頁面操作', exp=143, kind='signal_sample', sig='TERM', seq='S2', t_post=2, extra=x_signal_sample),
    ]


# ---------------------------------------------------------------- 執行一個情境
def run_case(case, run_dir, probe):
    ctx = Ctx()
    ctx.case, ctx.checks, ctx.res, ctx.tl, ctx.fake_state, ctx.hooks = case, [], None, None, None, []
    ctx.base = run_dir / case.id
    ctx.out, ctx.state, tmp = ctx.base / 'out', ctx.base / 'state', ctx.base / 'tmp'
    for d in (ctx.out, ctx.state, tmp):
        d.mkdir(parents=True)
    ctx.profile = ctx.base / 'profile'
    ctx.token = subprocess.run(['openssl', 'rand', '-hex', '24'], capture_output=True, text=True, check=True).stdout.strip()
    ctx.nonce = 'B2R-' + subprocess.run(['openssl', 'rand', '-hex', '6'], capture_output=True, text=True, check=True).stdout.strip()
    (ctx.base / 'token').write_text(ctx.token + '\n')
    os.chmod(ctx.base / 'token', 0o600)
    ctx.msgs = build_messages(case, ctx.nonce)
    if case.args_mode == 'bad_kind':
        ctx.msgs[0]['kind'] = 'bogus'
    if case.args_mode == 'no_nonce':
        ctx.msgs[-1]['text'] = '這個任務文字沒有代碼'
    (ctx.base / 'messages.json').write_text(json.dumps(ctx.msgs, ensure_ascii=False), encoding='utf8')
    hook_log = ctx.base / 'hook.log'
    hook = ctx.base / 'hook.sh'
    hook.write_text(hook_script(case, hook_log, ctx.base / 'hook.pid'))
    os.chmod(hook, 0o755)
    ctx.port = free_port()
    env = dict(os.environ, TMPDIR=str(tmp))

    cmd = [NODE, str(DIAG / 'fake_gateway_placeholder')]
    cmd = [NODE, str(FAKE), '--port', str(ctx.port), '--token-file', str(ctx.base / 'token'), '--state-dir', str(ctx.state)]
    if case.flags:
        cmd += ['--mode', case.flags]
    fake = subprocess.Popen(cmd, stdout=open(ctx.base / 'fake.stdout.txt', 'w'), stderr=open(ctx.base / 'fake.stderr.txt', 'w'), start_new_session=True, env=env)
    ok = wait_for(lambda: port_open(ctx.port), 10)
    chk(ctx, '假伺服器啟動並只在 127.0.0.1 監聽', ok)
    if not ok:
        return finish(ctx, case, fake, None, probe)
    if case.prehook == 'preload_spawned':
        http_json(f'http://127.0.0.1:{ctx.port}/__test/preload', {'text': '✅ Spawned ACP session agent:probe:acp:old (persistent)'})

    chrome = CHROME if case.chrome is None else str(ctx.base / 'no-such-chrome')
    args = [NODE, str(probe), '--base-url', f'http://127.0.0.1:{ctx.port}/', '--token-file', str(ctx.base / 'token'), '--messages-file', str(ctx.base / 'messages.json'),
            '--out-dir', str(ctx.out), '--profile-dir', str(ctx.profile), '--chrome', chrome, '--snapshot-cmd', str(hook)]
    if case.t_post != 15:
        args += ['--t-post', str(case.t_post)]
    if case.t_connect:
        args += ['--t-connect', str(case.t_connect)]
    if case.kind == 'hookfail':
        args += ['--t-hook', '2']
    if case.args_mode == 'missing':
        i = args.index('--messages-file')
        del args[i:i + 2]
    if case.args_mode == 'unknown':
        args += ['--bogus', '1']
    if case.args_mode == 'out_not_empty':
        (ctx.out / 'existing.txt').write_text('x')
    if case.args_mode == 'hook_missing':
        args[args.index('--snapshot-cmd') + 1] = str(ctx.base / 'no-such-hook')

    so, se = open(ctx.base / 'stdout.txt', 'w'), open(ctx.base / 'stderr.txt', 'w')
    t_start = time.time()
    proc = subprocess.Popen(args, stdout=so, stderr=se, start_new_session=True, env=env, cwd=str(DIAG))
    ctx.rc = None
    ctx.signal_elapsed = None
    ctx.chrome_before_signal = None
    ctx.signal_at_ms = None
    ctx.sig_limit = 25
    try:
        if case.kind in ('signal_hook', 'signal_sample'):
            if case.kind == 'signal_hook':
                got = wait_for(lambda: 'before-m2' in labels_of(hook_log), 120)
                chk(ctx, '時機條件成立（m1 已完成，before-m2 掛勾正在執行）', got)
                time.sleep(1.0)
            else:
                def sent():
                    try:
                        return len(http_json(f'http://127.0.0.1:{ctx.port}/__test/state')['received']) >= 1
                    except Exception:
                        return False
                got = wait_for(sent, 120)
                chk(ctx, '時機條件成立（第 1 則已送出）', got)
                time.sleep(2.5)  # 讓取樣進行幾次，但尚未到 C2（約 6 秒）
            ctx.fake_state = safe_state(ctx)
            ctx.chrome_before_signal = len(procs_with_profile(ctx.profile)) > 0
            t_sig = time.time()
            ctx.signal_at_ms = int(t_sig * 1000)
            proc.send_signal(getattr(signal, 'SIG' + case.sig))
            try:
                ctx.rc = proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                ctx.rc = proc.wait()
            ctx.signal_elapsed = time.time() - t_sig
        else:
            try:
                ctx.rc = proc.wait(timeout=400)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                ctx.rc = proc.wait()
                chk(ctx, '程式在 400 秒內自行結束', False)
    finally:
        so.close(); se.close()
    ctx.elapsed = time.time() - t_start
    if ctx.fake_state is None or case.kind.startswith('signal'):
        st = safe_state(ctx)
        if st is not None:
            ctx.fake_state = st
    return finish(ctx, case, fake, proc, probe)


def labels_of(path):
    return [h[0] for h in read_hooks(path)]


def safe_state(ctx):
    try:
        return http_json(f'http://127.0.0.1:{ctx.port}/__test/state')
    except Exception:
        return None


def finish(ctx, case, fake, proc, probe):
    ctx.res = read_json(ctx.out / 'result.json')
    ctx.tl = read_json(ctx.out / 'timeline.json')
    ctx.hooks = read_hooks(ctx.base / 'hook.log')
    chk(ctx, f'退出碼 = {case.exp}', ctx.rc == case.exp, f'實際={ctx.rc}')
    r = ctx.res
    if case.args_mode in ('out_not_empty', 'missing', 'unknown'):
        # 參數解析在 --out-dir 驗證之前就失敗（與 driver 相同），或輸出目錄本身不合格：都不寫 result.json
        chk(ctx, '（預期）沒有 result.json', r is None)
    else:
        chk(ctx, 'result.json 存在且可解析', r is not None)
        if r is not None:
            chk(ctx, f'result.exit_code = {case.exp}', r.get('exit_code') == case.exp, r.get('exit_code'))
            if case.exp != 0:
                chk(ctx, 'error／reason 有文字', bool(r.get('error')) and bool(r.get('reason')))
    if ctx.rc is not None and case.kind != 'args' and case.exp != 62:
        chk(ctx, 'timeline.json 存在且可解析', ctx.tl is not None)
    if case.expect_hooks is not None:
        chk(ctx, '掛勾呼叫順序正確', labels(ctx) == case.expect_hooks, labels(ctx))
    # 殘留程序
    try:
        left = procs_with_profile(ctx.profile)
    except Exception as e:  # noqa: BLE001
        left = [{'pid': -1, 'command': f'ps 失敗 {e}'}]
    chk(ctx, '沒有殘留的瀏覽器程序（指令列含本次資料目錄）', not left, [p['pid'] for p in left])
    if left:
        kill_profile_procs(ctx.profile)
    if fake is not None:
        fake.send_signal(signal.SIGTERM)
        try:
            fake.wait(timeout=5)
            gone = True
        except subprocess.TimeoutExpired:
            fake.kill()
            fake.wait()
            gone = False
        chk(ctx, '假伺服器收到 TERM 立即結束且連接埠已關閉', gone and not port_open(ctx.port))
    if ctx.fake_state is not None:
        chk(ctx, '假頁面記錄的停止次數是 0（程式從未按過停止）', ctx.fake_state.get('stop_clicks') == 0, ctx.fake_state.get('stop_clicks'))
    # token 不得出現在任何輸出
    leaks = []
    for p in list(ctx.out.rglob('*')) + [ctx.base / 'stdout.txt', ctx.base / 'stderr.txt']:
        if p.is_file() and ctx.token.encode() in p.read_bytes():
            leaks.append(str(p.relative_to(ctx.base)))
    chk(ctx, '所有輸出檔與標準輸出／錯誤輸出都不含本次 token（位元組比對，含截圖與 dom/）', not leaks, leaks)
    if case.extra:
        try:
            case.extra(ctx)
        except Exception as e:  # noqa: BLE001
            chk(ctx, '情境專屬檢查執行時沒有例外', False, f'{type(e).__name__}: {e}')
    if ctx.profile.exists() and not procs_with_profile(ctx.profile):
        shutil.rmtree(ctx.profile, ignore_errors=True)
    passed = all(c['ok'] for c in ctx.checks)
    return {'id': case.id, 'name': case.name, 'expected': {'exit_code': case.exp}, 'actual': {'exit_code': ctx.rc, 'elapsed_s': round(getattr(ctx, 'elapsed', 0), 1)},
            'checks': ctx.checks, 'passed': passed, 'dir': str(ctx.base)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    ap.add_argument('--probe', default=str(PROBE), help='受測程式路徑（紅燈對照用）')
    ap.add_argument('--results', default=str(HERE / 'probe_results.json'))
    a = ap.parse_args()
    probe = Path(a.probe).resolve()
    for p in (NODE, CHROME):
        if not os.path.exists(p):
            print(f'找不到 {p}', file=sys.stderr)
            return 2
    run_id = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    run_dir = SCRATCH / run_id
    run_dir.mkdir(parents=True)
    only = {x for x in a.only.split(',') if x}
    results = []
    started = now_iso()
    if not only or 'unit_c2' in only:
        res = run_unit_c2(run_dir, probe)
        results.append(res)
        print(f'... unit_c2 -> {"通過" if res["passed"] else "不通過"}（{len(res["checks"])} 項檢查）', flush=True)
        for c in res['checks']:
            if not c['ok']:
                print(f'       失敗：{c["name"]} | {c["detail"][:300]}', flush=True)
    for case in build_cases():
        if only and case.id not in only:
            continue
        print(f'... {case.id}: {case.name}', flush=True)
        res = run_case(case, run_dir, probe)
        results.append(res)
        print(f'    -> {"通過" if res["passed"] else "不通過"}（退出碼 {res["actual"]["exit_code"]}，{res["actual"]["elapsed_s"]} 秒）', flush=True)
        for c in res['checks']:
            if not c['ok']:
                print(f'       失敗：{c["name"]} | {c["detail"][:300]}', flush=True)
    stray = [r for r in ps_rows() if str(run_dir) in r['command'] and not r['stat'].startswith('Z')]
    out = {'run_id': run_id, 'run_dir': str(run_dir), 'probe': str(probe), 'started_at': started, 'finished_at': now_iso(), 'command': ' '.join([sys.executable] + sys.argv),
           'no_stray_processes_at_end': not stray, 'stray': [{'pid': r['pid'], 'command': r['command'][:200]} for r in stray],
           'passed': all(r['passed'] for r in results) and not stray, 'scenarios': results}
    Path(a.results).write_text(json.dumps(out, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print()
    print(f'{"情境":<26}{"預期退出碼":<10}{"實際退出碼":<10}{"檢查數":<8}{"通過":<6}')
    for r in results:
        e = '-' if r['expected']['exit_code'] is None else r['expected']['exit_code']
        x = '-' if r['actual']['exit_code'] is None else r['actual']['exit_code']
        print(f'{r["id"]:<26}{str(e):<12}{str(x):<12}{len(r["checks"]):<8}{"是" if r["passed"] else "否":<6}')
    print(f'\n共 {len(results)} 項，不通過 {sum(1 for r in results if not r["passed"])} 項；結束時殘留程序：{len(stray)}；結果檔 {a.results}')
    return 0 if out['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
