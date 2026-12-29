#!/usr/bin/env python3
"""瀏覽器程式（b2_ui_driver.mjs）的離線測試：真實的無視窗 Chrome 操作假的 Control UI。

規格：R3自動化_設計草案.md 4.5 (a)。只用 Python 3 標準函式庫。
用法：python3 run_driver_tests.py [--only id1,id2] [--results 路徑] [--driver 受測程式路徑]
結果寫到 ui-driver/results.json，標準輸出印總表；任一情境不通過就以 1 結束。

測試的暫存資料一律放在專案的 .scratch/b2-auto/driver-tests/<執行代號>/<情境代號>/ 底下（不用 /tmp）。
不呼叫 Docker／Ollama；網路只連 127.0.0.1；只終止「指令列含本次情境資料目錄」的 Chrome 程序，絕不以程式名稱終止 Chrome。
"""
import argparse
import datetime
import hashlib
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
REPO_ROOT = HERE.parents[1]
NODE = '/opt/homebrew/bin/node'
CHROME = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'
DRIVER = HERE / 'b2_ui_driver.mjs'
FAKE = HERE / 'fake-ui' / 'fake_gateway.mjs'
SCRATCH = REPO_ROOT / '.scratch' / 'b2-auto' / 'driver-tests'
FIXTURE_SNAP_DIR = HERE / 'fixtures'
FIXTURE_SNAPS = {
    'idle': FIXTURE_SNAP_DIR / 'snap_idle.yml',
    'busy': FIXTURE_SNAP_DIR / 'snap_busy.yml',
    'done': FIXTURE_SNAP_DIR / 'snap_done.yml',
}
REAL_SNAP_DIR = REPO_ROOT / '.scratch' / 'acpx-lab' / 'playwright-mcp'
REAL_SNAPS = {
    'idle': REAL_SNAP_DIR / 'page-2026-12-04T09-22-31-067Z.yml',
    'busy': REAL_SNAP_DIR / 'page-2026-12-04T09-24-13-312Z.yml',
    'done': REAL_SNAP_DIR / 'page-2026-12-04T09-24-45-823Z.yml',
}
SPAWN_TEXT = '/acp spawn claude --bind here'
SIGNAL_SETTLE = 2.0  # 被擋住情境：條件成立後到送訊號之間固定等待的秒數
SLACK = 3.5  # 時限量測的上緣容許（輪詢間隔與頁面操作的開銷）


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


def parse_ts(s):
    return datetime.datetime.fromisoformat(s.replace('Z', '+00:00')).timestamp()


# ---------------------------------------------------------------- 頁面結構快照的解析與斷言
class Node:
    def __init__(self, role, name=None, attrs='', text=None, parent=None):
        self.role, self.name, self.attrs, self.text, self.parent, self.children = role, name, attrs, text, parent, []

    def walk(self):
        yield self
        for c in self.children:
            yield from c.walk()

    def contains(self, other):
        n = other
        while n is not None:
            if n is self:
                return True
            n = n.parent
        return False

    def all_text(self):
        return ' '.join(x.text for x in self.walk() if x.text)


LINE_RE = re.compile(r'^([\w-]+)(?: "((?:[^"\\]|\\.)*)")?((?: \[[^\]]*\])*)(?::(?: (.*))?)?$')


def parse_snapshot(txt):
    root = Node('root')
    stack = [(-1, root)]
    for line in txt.splitlines():
        m = re.match(r'^(\s*)- (.*)$', line)
        if not m:
            continue
        indent, body = len(m[1]), m[2]
        if body.startswith("'"):
            body = re.sub(r"^'(.*)'(:?)$", r'\1\2', body)
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if body.startswith('/url:'):
            node = Node('/url', text=body[5:].strip().strip('"'), parent=parent)
        elif body.startswith('text:'):
            node = Node('text', text=body[5:].strip().strip('"'), parent=parent)
        else:
            mm = LINE_RE.match(body)
            if not mm:
                node = Node('?', text=body, parent=parent)
            else:
                inline = mm[4]
                if inline is not None and len(inline) >= 2 and inline[0] == '"' and inline[-1] == '"':
                    inline = inline[1:-1]
                node = Node(mm[1], name=mm[2].replace('\\"', '"') if mm[2] is not None else None, attrs=mm[3] or '', text=inline, parent=parent)
        parent.children.append(node)
        stack.append((indent, node))
    return root


def find_all(root, role, name=None, name_prefix=None, text_prefix=None):
    out = []
    for n in root.walk():
        if n.role != role:
            continue
        if name is not None and n.name != name:
            continue
        if name_prefix is not None and not (n.name or '').startswith(name_prefix):
            continue
        if text_prefix is not None and not (n.all_text() or '').strip().startswith(text_prefix):
            continue
        out.append(n)
    return out


def assistant_scope(root, marker):
    """與瀏覽器程式相同的規則：往上、仍只包含這一個 Assistant 記號、而且不含使用者訊息記號的最高祖先。"""
    markers = find_all(root, 'img', name='Assistant')
    owners = find_all(root, 'img', name='gateway-owner')
    el = marker
    while el.parent is not None and el.parent.role != 'root' and el.parent.role != 'log':
        p = el.parent
        if sum(1 for m in markers if p.contains(m)) != 1 or any(p.contains(o) for o in owners):
            break
        el = p
    return el


def check_snapshot(root, state):
    """回傳 [(檢查名稱, 是否通過, 說明)]。同一組斷言同時套用在真實快照與假頁面快照。"""
    res = []

    def add(name, ok, detail=''):
        res.append((name, bool(ok), detail))

    logs = find_all(root, 'log', name='聊天')
    add('log「聊天」剛好一個', len(logs) == 1, f'數量={len(logs)}')
    log = logs[0] if logs else None
    tbs = find_all(root, 'textbox', name='對話輸入框')
    add('textbox「對話輸入框」剛好一個', len(tbs) == 1, f'數量={len(tbs)}')
    if tbs:
        comp = tbs[0].parent
        while comp is not None and not any(n.role == 'button' for n in comp.walk()):
            comp = comp.parent
        buttons = [n for n in comp.walk() if n.role == 'button'] if comp is not None else []
        add('輸入區內有「新增附件」「開始語音輸入」按鈕且都在最後一個按鈕之前',
            {'新增附件', '開始語音輸入'} <= {b.name for b in buttons[:-1]}, f'按鈕={[b.name for b in buttons]}')
        send = buttons[-1] if buttons else None
        want = {'idle': '請輸入要傳送的訊息。', 'busy': '停止產生', 'done': '請輸入要傳送的訊息。'}[state]
        add(f'輸入區最後一個 button 是送出位置（{state}：「{want}」）', send is not None and send.name == want, f'實際={send.name if send else None}')
        if state != 'busy':
            add('沒有輸入時送出按鈕停用', send is not None and 'disabled' in send.attrs, f'attrs={send.attrs if send else None}')
        else:
            add('回合進行中送出位置不是停用', send is not None and 'disabled' not in send.attrs)
        statuses_in_comp = [n for n in comp.walk() if n.role == 'status'] if comp is not None else []
        if state == 'busy':
            add('輸入區有 status「Assistant 正在處理...」', any('正在處理' in (n.text or '') for n in statuses_in_comp))
    last = list(root.walk())[-1]
    add('文件順序最後一個節點是 status「已連線」', last.role == 'status' and (last.text or '').strip() == '已連線', f'實際={last.role}:{last.text}')
    if log is not None:
        if state in ('busy', 'done'):
            owners = [n for n in log.walk() if n.role == 'img' and n.name == 'gateway-owner']
            add('log 內有使用者訊息記號 img「gateway-owner」', len(owners) >= 1)
            marks = [n for n in log.walk() if n.role == 'img' and n.name == 'Assistant']
            add('log 內有 img「Assistant」', len(marks) >= 1)
            sp = [n for n in log.walk() if n.role == 'paragraph' and '✅ Spawned ACP session' in n.all_text() and 'Bound this conversation to' in n.all_text()]
            add('spawn 回覆段落存在', len(sp) == 1)
            if sp:
                links = [n for n in sp[0].walk() if n.role == 'link' and (n.name or '').startswith('agent:probe:acp:')]
                urls = [c.text for k in links for c in k.children if c.role == '/url']
                add('spawn 回覆內 key 是連結（兩個，連結網址指向 /chat/probe/acp/）', len(links) == 2 and all((u or '').startswith('/chat/probe/acp/') for u in urls), f'連結={len(links)} 網址={urls}')
                scope = assistant_scope(root, [m for m in marks if sp[0] and assistant_scope(root, m).contains(sp[0])][0]) if any(assistant_scope(root, m).contains(sp[0]) for m in marks) else None
                add('spawn 回覆在某個 Assistant 訊息範圍內', scope is not None)
        if state == 'busy':
            add('log 內有 status「處理中…」', any(n.role == 'status' and '處理中' in n.all_text() for n in log.walk()))
        if state == 'done':
            first = log.children[0] if log.children else None
            add('log 的第一個子節點是 status（live region）且含 Session ids', first is not None and first.role == 'status' and 'Session ids resolved' in (first.text or ''))
            done = [n for n in log.walk() if n.role == 'status' and re.match(r'^已完成，耗時 \d+ 秒$', n.all_text().strip())]
            add('log 內有 status「已完成，耗時 N 秒」剛好一個', len(done) == 1, f'數量={len(done)}')
            if len(done) == 1:
                st = done[0]
                marks = [n for n in log.walk() if n.role == 'img' and n.name == 'Assistant']
                scopes = [assistant_scope(root, m) for m in marks]
                mine = [s for s in scopes if s.contains(st)]
                add('已完成 status 位於某則 Assistant 訊息範圍內（且只有一則）', len(mine) == 1, f'符合={len(mine)}')
                if mine:
                    sc = mine[0]
                    lists = [n for n in sc.walk() if n.role == 'list']
                    ids_p = [n for n in sc.walk() if n.role == 'paragraph' and 'Session ids resolved. acpx session id:' in n.all_text() and 'acpx record id:' in n.all_text()]
                    add('該訊息內有 list／listitem 與 Session ids 段落', len(lists) == 1 and len(lists[0].children) >= 1
                        and all(c.role == 'listitem' for c in lists[0].children) and len(ids_p) == 1)
                    if lists and ids_p:
                        par = st.parent
                        add('已完成 status 的父層同時包含 list 與 Session ids 段落，且 status 不在 list 的父層內',
                            par is not None and par.contains(lists[0]) and par.contains(ids_p[0]) and not lists[0].parent.contains(st))
                        add('Session ids 段落的 record id 是連結', any(n.role == 'link' and (n.name or '').startswith('agent:probe:acp:') for n in ids_p[0].walk()))
    return res


KEY_NODES = [
    ('log', dict(name='聊天')), ('img', dict(name='Assistant')), ('img', dict(name='gateway-owner')),
    ('textbox', dict(name='對話輸入框')), ('button', dict(name='新增附件')), ('button', dict(name='開始語音輸入')),
    ('button', dict(name='請輸入要傳送的訊息。')), ('button', dict(name='停止產生')), ('link', dict(name_prefix='agent:probe:acp:')),
    ('status', dict(text_prefix='已連線')), ('status', dict(text_prefix='已完成，耗時')), ('list', {}), ('listitem', {}),
    ('paragraph', dict(text_prefix='⚙️ Session ids resolved.')),
]


# ---------------------------------------------------------------- 情境定義
Q4_DOC = HERE.parent / 'Q4_第一筆任務草稿.md'
Q4_SHA256 = 'f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5'


def load_q4_task():
    doc = Q4_DOC.read_text(encoding='utf8')
    secs = {}
    cur = None
    in_fence = False
    lang = None
    buf = []
    for line in doc.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        if not in_fence:
            m = re.match(r'^## (\d+)\.', line)
            if m:
                cur = int(m[1])
                secs.setdefault(cur, [])
                continue
            m2 = re.match(r'^```([A-Za-z0-9_-]*)[ \t]*$', line)
            if m2:
                in_fence = True
                lang = m2[1]
                buf = []
                continue
        else:
            if re.match(r'^```[ \t]*$', line):
                if cur is not None and lang == 'text':
                    secs[cur].append('\n'.join(buf))
                in_fence = False
                lang = None
                buf = []
            else:
                buf.append(line)
    task = secs[1][0] + '\n' + secs[2][0]
    assert len(task) == 611 and hashlib.sha256(task.encode('utf8')).hexdigest() == Q4_SHA256
    return task


class Scenario:
    def __init__(self, sid, name, category, expect_exit, expect_step=None, flags='', t=None, kind='normal', extra=None,
                 chrome=None, no_server=False, allow_leftover=False, no_result=False, no_browser_json=False, sig=None, prehook=None, posthook=None, stage=None, sha256_mode=None):
        self.id, self.name, self.category, self.expect_exit, self.expect_step = sid, name, category, expect_exit, expect_step
        self.flags, self.t, self.kind, self.extra = flags, t or {}, kind, extra
        self.chrome, self.no_server, self.allow_leftover, self.no_result, self.no_browser_json = chrome, no_server, allow_leftover, no_result, no_browser_json
        self.sig, self.prehook, self.posthook = sig, prehook, posthook
        self.stage = stage  # 只用在 kind='signal'：None＝任務送出、回合進行中才送訊號（既有行為）；'spawn'／'task'＝在該階段被擋住時送訊號
        self.sha256_mode = sha256_mode


def task_text(nonce):
    return f'請把下列句子整理成條列，並在回覆最後單獨一行寫出代碼 {nonce}。\n今天天氣晴朗。\n會議改到下午三點。\n記得帶筆電。'


def expected_reply(nonce):
    return f'今天天氣晴朗。\n會議改到下午三點。\n記得帶筆電。\n\n{nonce}'


class Ctx:
    pass


def chk(ctx, name, ok, detail=''):
    ctx.checks.append({'name': name, 'ok': bool(ok), 'detail': str(detail)})


def read_text(p):
    try:
        return Path(p).read_text(encoding='utf8')
    except OSError:
        return None


def step_dur(ctx, step):
    s = (ctx.result or {}).get('steps', {}).get(step)
    return None if not s or s.get('duration_ms') is None else s['duration_ms'] / 1000


def chk_dur(ctx, step, limit):
    d = step_dur(ctx, step)
    chk(ctx, f'步驟 {step} 的耗時從該步開始起算：{limit} 秒 ≤ 耗時 ≤ {limit}+{SLACK} 秒', d is not None and limit - 0.05 <= d <= limit + SLACK, f'實際={d}')


def chk_order(ctx, a, b):
    s = (ctx.result or {}).get('steps', {})
    ok = a in s and b in s and s[a].get('ended_at') and s[b].get('started_at') and parse_ts(s[a]['ended_at']) <= parse_ts(s[b]['started_at']) + 0.001
    chk(ctx, f'步驟 {b} 在 {a} 結束之後才開始', ok)


# ---------------------------------------------------------------- 各情境的專屬檢查
def x_success(ctx):
    r, out, fk = ctx.result or {}, ctx.out, ctx.fake_state or {}
    rep = read_text(out / 'reply.txt')
    chk(ctx, 'reply.txt 與預期回覆完全相同（清單符號已被頁面轉成 li）', rep == expected_reply(ctx.nonce), repr(rep))
    chk(ctx, 'reply.txt 沒有行首清單符號', rep is not None and not re.search(r'(?m)^\s*[-*+•]\s', rep))
    steps = r.get('steps', {})
    chk(ctx, 'launch/connect/spawn/task/save 皆 ok', all(steps.get(k, {}).get('ok') is True for k in ('launch', 'connect', 'spawn', 'task', 'save')), {k: v.get('ok') for k, v in steps.items()})
    chk(ctx, 'browser.closed_confirmed 為 true 且 leftover_pids 為空', r.get('browser', {}).get('closed_confirmed') is True and r.get('browser', {}).get('leftover_pids') == [])
    key = (fk.get('sessions') or [{}])[0].get('key')
    sid = (fk.get('sessions') or [{}])[0].get('acpx_session_id')
    chk(ctx, 'result.spawn.session_key 等於假伺服器建立的 key', key and r.get('spawn', {}).get('session_key') == key, f'{r.get("spawn", {}).get("session_key")} vs {key}')
    chk(ctx, 'result.task.acpx_session_id／acpx_record_id 正確', r.get('task', {}).get('acpx_session_id') == sid and r.get('task', {}).get('acpx_record_id') == key)
    chk(ctx, 'result.task.user_message_seen 為 true、nonce 正確、reply_chars 正確',
        r.get('task', {}).get('user_message_seen') is True and r['task'].get('nonce') == ctx.nonce and r['task'].get('reply_chars') == len(expected_reply(ctx.nonce)))
    chk(ctx, 'completed_status_text 形如「已完成，耗時 N 秒」', re.match(r'^已完成，耗時 \d+ 秒$', r.get('task', {}).get('completed_status_text') or '') is not None, r.get('task', {}).get('completed_status_text'))
    chk(ctx, '送出按鈕兩個名稱：停用時「請輸入要傳送的訊息。」、按下當時「傳送訊息」',
        r.get('spawn', {}).get('send_button_disabled_name') == '請輸入要傳送的訊息。' and r['spawn'].get('send_button_pressed_name') == '傳送訊息'
        and r['task'].get('send_button_disabled_name') == '請輸入要傳送的訊息。' and r['task'].get('send_button_pressed_name') == '傳送訊息',
        f'{r.get("spawn")} {r.get("task")}')
    v = r.get('versions', {})
    chk(ctx, 'versions 含 Node、playwright-core、Chrome', v.get('node', '').startswith('v') and v.get('playwright_core') == '1.65.2' and re.match(r'^\d+\.', v.get('chrome') or ''), v)
    chk(ctx, 'token_checks 沒有任何一項含 token', r.get('token_checks', {}).get('leak_found') is False, r.get('token_checks'))
    chk(ctx, '兩次按下送出都確認已按下：spawn.send_dispatch、task.send_dispatch 都是 pressed，possibly_sent 是空陣列',
        r.get('spawn', {}).get('send_dispatch') == 'pressed' and r.get('task', {}).get('send_dispatch') == 'pressed' and r.get('possibly_sent') == [],
        f'{r.get("spawn", {}).get("send_dispatch")} {r.get("task", {}).get("send_dispatch")} {r.get("possibly_sent")}')
    chk(ctx, '聊天區一開始就剛好一個：chat_wait.waited 為假，沒有 spawn-wait-* 檔案也沒有列在 artifacts',
        (r.get('spawn', {}).get('chat_wait') or {}).get('waited') is False and not list(out.glob('spawn-wait-*'))
        and not [a for a in r.get('artifacts', []) if a.startswith('spawn-wait-')], r.get('spawn', {}).get('chat_wait'))
    html0 = read_text(out / 'chat-log.html') or ''
    chk(ctx, '保存的 chat-log.html 聊天區根元素帶 aria-live="off"（測試跑在與真實 Control UI 一致的標記上）',
        re.search(r'<div[^>]*role="log"[^>]*aria-live="off"', html0) is not None or re.search(r'<div[^>]*aria-live="off"[^>]*role="log"', html0) is not None, html0[:300])
    for n in ('reply.txt', 'page.aria.yml', 'chat-log.html', 'browser.json', 'driver.log', 'chrome.stderr.log', 'result.json'):
        chk(ctx, f'輸出檔 {n} 存在且非空', (out / n).exists() and (out / n).stat().st_size > 0 or n == 'chrome.stderr.log' and (out / n).exists())
    png = (out / 'page.png').read_bytes()[:8] if (out / 'page.png').exists() else b''
    chk(ctx, 'page.png 是 PNG', png == b'\x89PNG\r\n\x1a\n')
    bj = json.loads(read_text(out / 'browser.json') or '{}')
    chk(ctx, 'browser.json 登記 pid／pgid／profile_dir／chrome_path／argv／started_at，且 argv 含 --user-data-dir',
        all(k in bj for k in ('pid', 'pgid', 'profile_dir', 'chrome_path', 'argv', 'started_at')) and f'--user-data-dir={ctx.profile}' in bj.get('argv', []) and bj.get('pgid') == bj.get('pid'), bj.get('argv'))
    chk(ctx, 'Chrome 資料目錄權限為 700', ctx.profile_mode == 0o700, oct(ctx.profile_mode or 0))
    # jsonl 與假伺服器寫出的紀錄
    jf = ctx.state / 'home' / '.claude' / 'projects' / '-tmp-lab-work' / f'{sid}.jsonl'
    rows = [json.loads(x) for x in (read_text(jf) or '').splitlines() if x.strip()]
    types = [x.get('type') for x in rows]
    chk(ctx, 'jsonl 依序含 queue-operation、user、attachment、api-request-blob、assistant×2、last-prompt，且每行有 sessionId',
        [t for i, t in enumerate(types) if i == 0 or t != types[i - 1]] == ['queue-operation', 'user', 'attachment', 'api-request-blob', 'assistant', 'last-prompt'] and all(x.get('sessionId') == sid for x in rows), types)
    users = [x for x in rows if x.get('type') == 'user' and x.get('isSidechain') is False and ''.join(c.get('text', '') for c in x['message']['content']) == task_text(ctx.nonce)]
    blobs = [x for x in rows if x.get('type') == 'api-request-blob' and ctx.nonce in json.dumps(x, ensure_ascii=False)]
    ass = [x for x in rows if x.get('type') == 'assistant']
    chk(ctx, 'jsonl：user 剛好一行等於任務文字；api-request-blob 也含任務文字（干擾）；assistant 兩行同 message.id、最後 end_turn',
        len(users) == 1 and len(blobs) == 1 and len(ass) == 2 and ass[0]['message']['id'] == ass[1]['message']['id'] and ass[0]['message']['stop_reason'] is None and ass[1]['message']['stop_reason'] == 'end_turn', f'{len(users)} {len(blobs)} {len(ass)}')
    gs = json.loads(read_text(ctx.state / 'gateway-state.json') or '{}')
    t0 = (gs.get('sessions') or [{}])[0]
    chk(ctx, 'gateway-state.json 含工作階段與已完成回合', t0.get('key') == key and t0.get('acpx_session_id') == sid and t0.get('turns') and t0['turns'][0].get('completed') is True and t0['turns'][0].get('user_text') == task_text(ctx.nonce))
    glog = read_text(ctx.state / 'gateway.log') or ''
    chk(ctx, 'gateway.log 含配對通過與 reply-timing 兩行', re.search(r'\[gateway\] device pairing auto-approved device=[0-9a-f]+ role=operator', glog) and re.search(
        r'\[auto-reply/reply-timing\] reply hot path timings channel=webchat messageId=[0-9a-f-]+ sessionKey=agent:probe:main outcome=completed reason=acp_dispatch', glog))
    chk(ctx, '假頁面收到的訊息依序是 spawn 指令與任務文字', [m['text'] for m in fk.get('received', [])] == [SPAWN_TEXT, task_text(ctx.nonce)])
    names = [b['name'] for b in fk.get('button_renders', [])]

    def subseq(seq, sub):
        it = iter(seq)
        return all(any(x == y for y in it) for x in sub)
    chk(ctx, '送出位置的按鈕依序重新渲染成：停用「請輸入要傳送的訊息。」→「傳送訊息」→「停止產生」，且渲染次數 ≥ 6',
        subseq(names, ['請輸入要傳送的訊息。', '傳送訊息', '停止產生']) and fk.get('button_render_count', 0) >= 6, f'{names} 次數={fk.get("button_render_count")}')


def x_markdown(ctx):
    html = read_text(ctx.out / 'chat-log.html') or ''
    rep = read_text(ctx.out / 'reply.txt') or ''
    chk(ctx, '聊天區 HTML 內回覆被渲染成 ul／li', '<ul>' in html and html.count('<li>') == 3)
    chk(ctx, '回覆氣泡內沒有原始的清單符號（<li>- 或 <p>- ；live region 不在此限）', '<li>-' not in html and '<p>- ' not in html)
    chk(ctx, 'reply.txt 是三行清單項目＋空行＋代碼', rep == expected_reply(ctx.nonce), repr(rep))


def x_segments(ctx):
    rep = read_text(ctx.out / 'reply.txt')
    chk(ctx, '完成狀態先出現、文字後來才補齊，reply.txt 仍是完整全文（連續兩次相同才擷取）', rep == expected_reply(ctx.nonce), repr(rep))


def x_churn(ctx):
    r = ctx.result or {}
    chk(ctx, '按鈕每 20 毫秒整個重新渲染，仍正確送出且回覆完整', read_text(ctx.out / 'reply.txt') == expected_reply(ctx.nonce) and r.get('task', {}).get('send_button_pressed_name') == '傳送訊息')


def x_never_connect(ctx):
    chk_dur(ctx, 'connect', ctx.sc.t['connect'])
    chk_order(ctx, 'launch', 'connect')
    chk(ctx, '沒有送出任何訊息', (ctx.fake_state or {}).get('received') == [])


def x_pairing(ctx):
    chk_dur(ctx, 'connect', ctx.sc.t['connect'])
    chk(ctx, 'gateway.log 沒有配對通過紀錄', 'auto-approved' not in (read_text(ctx.state / 'gateway.log') or ''))
    chk(ctx, '失敗時存下的頁面結構快照顯示「等待裝置配對」', '等待裝置配對' in (read_text(ctx.out / 'page.aria.yml') or ''))
    chk(ctx, '失敗時也存下截圖與聊天區 HTML', (ctx.out / 'page.png').exists() and (ctx.out / 'chat-log.html').exists())


def x_wrong_token(ctx):
    chk(ctx, '假伺服器記錄到驗證失敗', (ctx.fake_state or {}).get('auth_failures', 0) >= 1)
    chk(ctx, '頁面快照顯示「驗證失敗」', '驗證失敗' in (read_text(ctx.out / 'page.aria.yml') or ''))


def x_server_down(ctx):
    err = (ctx.result or {}).get('error') or ''
    chk(ctx, '錯誤訊息有帶出網址但不含 token', f'127.0.0.1:{ctx.port}' in err and ctx.token not in err, err)
    chk(ctx, '標準錯誤輸出不含 token', ctx.token not in (read_text(ctx.base / 'stderr.txt') or ''))
    chk(ctx, '（紀錄）Playwright 錯誤訊息原本是否帶出 #token=：遮蔽字樣是否出現', True, f'含「#token=[TOKEN]」={"#token=[TOKEN]" in err}')


def x_spawn_fail(ctx):
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk_order(ctx, 'connect', 'spawn')
    r = ctx.result or {}
    chk(ctx, '沒有記下工作階段 key', r.get('spawn', {}).get('session_key') is None)
    chk(ctx, 'spawn 時限從 spawn 步驟開始起算（總耗時 ≥ 連線耗時＋時限）' if 'slow-connect' in ctx.sc.flags else 'spawn 步驟有實際等滿時限',
        (step_dur(ctx, 'connect') or 0) >= (2.9 if 'slow-connect' in ctx.sc.flags else 0) and (step_dur(ctx, 'spawn') or 0) >= ctx.sc.t['spawn'] - 0.05, f'connect={step_dur(ctx, "connect")} spawn={step_dur(ctx, "spawn")}')


def x_first_user_dropped(ctx):
    r = ctx.result or {}
    sp = r.get('spawn') or {}
    err = r.get('error') or ''
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk(ctx, '沒有記下工作階段 key', sp.get('session_key') is None, sp)
    chk(ctx, '假頁面確實建立了工作階段（回覆有出現，但因為與本次使用者訊息無關聯而不採用）', len((ctx.fake_state or {}).get('sessions') or []) == 1)
    chk(ctx, '任務文字一次都沒有送出（假頁面只收到 1 次 spawn 指令）', sent_count(ctx, SPAWN_TEXT) == 1 and [m['text'] for m in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT] and 'task' not in r.get('steps', {}), (ctx.fake_state or {}).get('received'))
    chk(ctx, '錯誤訊息明確寫出「本次使用者訊息在接收後從聊天區消失」', '本次使用者訊息在接收後從聊天區消失' in err, err)
    chk(ctx, 'result.spawn.user_message_lost 為 true、unassociated_spawn_reply_seen 為 true', sp.get('user_message_lost') is True and sp.get('unassociated_spawn_reply_seen') is True, sp)


def x_live_echo_user(ctx):
    r = ctx.result or {}
    err = r.get('error') or ''
    chk(ctx, '錯誤訊息含「使用者訊息=false」（通報區內的文字不算使用者訊息）', '使用者訊息=false' in err, err)
    chk(ctx, '沒有記下工作階段 key', (r.get('spawn') or {}).get('session_key') is None)
    chk(ctx, '假頁面只收到 1 次 spawn 指令', [m['text'] for m in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT])
    chk(ctx, '保存的聊天區 HTML 內，spawn 指令文字確實出現在通報區（role=status）',
        re.search(r'role="status"[^>]*>[^<]*/acp spawn', read_text(ctx.out / 'chat-log.html') or '') is not None)


def x_stale(ctx):
    r = ctx.result or {}
    chk_dur(ctx, 'task_turn', ctx.sc.t['turn'])
    chk(ctx, '使用者訊息已被接收、但舊的完成狀態不算（completed_status_text 為空）', r.get('task', {}).get('user_message_seen') is True and r['task'].get('completed_status_text') is None)
    chk(ctx, 'spawn 步驟成功（spawn 回覆帶完成狀態不影響 spawn）', r.get('steps', {}).get('spawn', {}).get('ok') is True)
    chk(ctx, 'spawn 回覆在存下的快照中確實帶有「已完成」status', re.search(r'status.*已完成|已完成，耗時 3 秒', read_text(ctx.out / 'page.aria.yml') or '') is not None)


def x_turn_fail(ctx):
    r = ctx.result or {}
    chk_dur(ctx, 'task_turn', ctx.sc.t['turn'])
    chk_order(ctx, 'task_accept', 'task_turn')
    chk(ctx, '使用者訊息已被接收、沒有擷取到完成狀態', r.get('task', {}).get('user_message_seen') is True and r['task'].get('completed_status_text') is None and r['task'].get('reply_chars') is None)
    chk(ctx, '沒有輸出 reply.txt', not (ctx.out / 'reply.txt').exists())


def x_ui_miss(ctx):
    x_turn_fail(ctx)
    sid = ((ctx.fake_state or {}).get('sessions') or [{}])[0].get('acpx_session_id')
    jf = ctx.state / 'home' / '.claude' / 'projects' / '-tmp-lab-work' / f'{sid}.jsonl'
    chk(ctx, '模型已完成：jsonl 照常寫出且含 end_turn 與本次代碼', jf.exists() and 'end_turn' in jf.read_text(encoding='utf8') and ctx.nonce in jf.read_text(encoding='utf8'))
    gs = json.loads(read_text(ctx.state / 'gateway-state.json') or '{}')
    chk(ctx, 'gateway-state 記錄回合已完成', gs['sessions'][0]['turns'][0]['completed'] is True)
    chk(ctx, '頁面快照沒有任何「已完成」status', '已完成' not in (read_text(ctx.out / 'page.aria.yml') or ''))


def x_complete_before_user(ctx):
    x_turn_fail(ctx)
    chk(ctx, '完成狀態確實掛在本次使用者訊息之前的 Assistant 訊息上（快照有「已完成，耗時 2 秒」）', '已完成，耗時 2 秒' in (read_text(ctx.out / 'page.aria.yml') or ''))


def x_nonce_present(ctx):
    chk(ctx, '本次任務沒有被送出（假頁面只收到 spawn 指令）', [m['text'] for m in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT])
    chk(ctx, '送任務前就失敗：沒有 task_accept 步驟', 'task_accept' not in (ctx.result or {}).get('steps', {}))


def x_no_accept(ctx):
    chk_dur(ctx, 'task_accept', ctx.sc.t['accept'])
    chk(ctx, '假頁面有收到這次按下（任務文字出現在收到的訊息）', task_text(ctx.nonce) in [m['text'] for m in (ctx.fake_state or {}).get('received', [])])
    chk(ctx, '沒有重按：只收到一次任務文字', [m['text'] for m in (ctx.fake_state or {}).get('received', [])].count(task_text(ctx.nonce)) == 1)
    chk(ctx, 'spawn 比 3 秒慢（slow-spawn）仍在自己的時限內成功', (step_dur(ctx, 'spawn') or 0) >= 2.9)


# ---- 聊天區晚出現（spawn 步驟等待唯一聊天區）
WAIT_FILES = ('spawn-wait-first.aria.yml', 'spawn-wait-first.png', 'spawn-wait-end.aria.yml', 'spawn-wait-end.png')


def chat_wait(ctx):
    return ((ctx.result or {}).get('spawn') or {}).get('chat_wait') or {}


def sent_count(ctx, text):
    return [m['text'] for m in (ctx.fake_state or {}).get('received', [])].count(text)


def snap_has_log(ctx, name, log_name):
    txt = read_text(ctx.out / name)
    return None if txt is None else bool(find_all(parse_snapshot(txt), 'log', name=log_name))


def chk_wait_snaps(ctx, pngs=True):
    cw = chat_wait(ctx)
    arts = (ctx.result or {}).get('artifacts', [])
    names = WAIT_FILES if pngs else tuple(n for n in WAIT_FILES if n.endswith('.yml'))
    chk(ctx, '等待快照的檔案都存在、非空、而且列在 result.artifacts', all((ctx.out / n).exists() and (ctx.out / n).stat().st_size > 0 and n in arts for n in names), arts)
    chk(ctx, 'chat_wait.first／end 記錄的檔案清單與實際存下的一致',
        sorted((cw.get('first') or {}).get('files', []) + (cw.get('end') or {}).get('files', [])) == sorted(names), cw)


def x_chat_late(ctx):
    cw = chat_wait(ctx)
    chk(ctx, '假頁面收到的 spawn 指令剛好 1 次、任務剛好 1 次', sent_count(ctx, SPAWN_TEXT) == 1 and sent_count(ctx, task_text(ctx.nonce)) == 1, (ctx.fake_state or {}).get('received'))
    chk(ctx, 'chat_wait.waited 為真', cw.get('waited') is True, cw)
    chk(ctx, 'first.log_count 是 0、end.log_count 是 1', (cw.get('first') or {}).get('log_count') == 0 and (cw.get('end') or {}).get('log_count') == 1, cw)
    chk(ctx, 'first.pathname／end.pathname 是字串且不含 token', all(isinstance(cw.get(k, {}).get('pathname'), str) and ctx.token not in cw[k]['pathname'] for k in ('first', 'end')), cw)
    chk_wait_snaps(ctx)
    chk(ctx, '首次快照沒有 log「聊天」，結束快照有', snap_has_log(ctx, 'spawn-wait-first.aria.yml', '聊天') is False and snap_has_log(ctx, 'spawn-wait-end.aria.yml', '聊天') is True)
    chk(ctx, '真的等了：waited_ms ≥ 2.5 秒，spawn 步驟歷時 ≥ 2.5 秒（假頁面在顯示「已連線」後 3 秒才補上聊天區；程式偵測到連線有至多 0.2 秒落差，故下限取 2.5）',
        (cw.get('waited_ms') or 0) >= 2500 and (step_dur(ctx, 'spawn') or 0) >= 2.5, f'waited_ms={cw.get("waited_ms")} spawn={step_dur(ctx, "spawn")}')


def x_chat_late_locale(ctx):
    cw = chat_wait(ctx)
    chk(ctx, '假頁面收到的 spawn 指令剛好 1 次', sent_count(ctx, SPAWN_TEXT) == 1, (ctx.fake_state or {}).get('received'))
    chk(ctx, 'chat_wait.waited 為真', cw.get('waited') is True, cw)
    chk(ctx, 'first.log_count 是 0（英文名稱不算）、end.log_count 是 1', (cw.get('first') or {}).get('log_count') == 0 and (cw.get('end') or {}).get('log_count') == 1, cw)
    chk(ctx, '首次快照裡聊天區確實存在但名稱是英文 log「Chat」（假頁面行為）', snap_has_log(ctx, 'spawn-wait-first.aria.yml', 'Chat') is True and snap_has_log(ctx, 'spawn-wait-first.aria.yml', '聊天') is False)
    chk(ctx, '結束快照的 log 名稱是「聊天」', snap_has_log(ctx, 'spawn-wait-end.aria.yml', '聊天') is True)


def x_chat_never(ctx):
    cw = chat_wait(ctx)
    err = (ctx.result or {}).get('error') or ''
    chk(ctx, '假頁面收到 0 則訊息', (ctx.fake_state or {}).get('received') == [], (ctx.fake_state or {}).get('received'))
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk_wait_snaps(ctx)
    chk(ctx, '錯誤訊息含時限秒數與「0 個」', f'{ctx.sc.t["spawn"]} 秒' in err and '0 個' in err, err)
    chk(ctx, 'chat_wait.waited 為真、end.log_count 是 0', cw.get('waited') is True and (cw.get('end') or {}).get('log_count') == 0, cw)


def x_chat_multi(ctx):
    cw = chat_wait(ctx)
    err = (ctx.result or {}).get('error') or ''
    chk(ctx, '假頁面收到 0 則訊息', (ctx.fake_state or {}).get('received') == [], (ctx.fake_state or {}).get('received'))
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk(ctx, 'first.log_count 與 end.log_count 都是 2', (cw.get('first') or {}).get('log_count') == 2 and (cw.get('end') or {}).get('log_count') == 2, cw)
    chk(ctx, '錯誤訊息含時限秒數與「2 個」', f'{ctx.sc.t["spawn"]} 秒' in err and '2 個' in err, err)
    chk_wait_snaps(ctx)


def x_chat_late_spawn_silent(ctx):
    cw = chat_wait(ctx)
    chk(ctx, 'spawn 指令剛好送出 1 次（等待後不重送）、沒有送任務', [m['text'] for m in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT], (ctx.fake_state or {}).get('received'))
    chk(ctx, 'chat_wait.waited 為真', cw.get('waited') is True, cw)
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk(ctx, '等待與送件共用同一個期限：spawn 步驟歷時明顯少於 3＋時限（< 時限＋2 秒；若各算各的會 ≥ 時限＋2.8 秒）',
        (step_dur(ctx, 'spawn') or 99) < ctx.sc.t['spawn'] + 2, f'spawn={step_dur(ctx, "spawn")}')


def x_chat_late_leak(ctx):
    cw = chat_wait(ctx)
    texts = [p for p in ctx.out.rglob('*') if p.is_file() and p.suffix != '.png']
    chk(ctx, '輸出目錄內所有文字檔都不含 token', texts and all(ctx.token not in (read_text(p) or '') for p in texts), [p.name for p in texts if ctx.token in (read_text(p) or '')])
    chk(ctx, '等待期間頁面已顯示 token：first／end 的 token_found 都為真', (cw.get('first') or {}).get('token_found') is True and (cw.get('end') or {}).get('token_found') is True, cw)
    chk(ctx, '沒有任何截圖（含等待截圖）', not list(ctx.out.glob('*.png')), [p.name for p in ctx.out.glob('*.png')])
    chk(ctx, 'chat_wait 記錄的檔案只有結構快照，沒有截圖', all(f.endswith('.yml') for k in ('first', 'end') for f in (cw.get(k) or {}).get('files', [])) and (cw.get('first') or {}).get('files'), cw)
    chk(ctx, '兩張等待結構快照內是 [TOKEN]', all('debug token=[TOKEN]' in (read_text(ctx.out / n) or '') for n in ('spawn-wait-first.aria.yml', 'spawn-wait-end.aria.yml')))
    chk(ctx, '退出碼 47 由既有的存檔檢查產生（failed_step 是 save）', (ctx.result or {}).get('failed_step') == 'save')


# ---- 共用期限（spawn 步驟的填入、等按鈕、按下都受同一個期限限制）與等待快照寫檔失敗
def chk_spawn_not_sent(ctx):
    chk(ctx, '假頁面收到 0 則訊息', (ctx.fake_state or {}).get('received') == [], (ctx.fake_state or {}).get('received'))
    chk(ctx, 'result.spawn.send_button_pressed_name 是 null（沒有按下）', ((ctx.result or {}).get('spawn') or {}).get('send_button_pressed_name') is None, (ctx.result or {}).get('spawn'))


def x_send_late_past_deadline(ctx):
    err = (ctx.result or {}).get('error') or ''
    chk_spawn_not_sent(ctx)
    chk(ctx, '錯誤訊息含「期限已到」', '期限已到' in err, err)
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk(ctx, 'steps 內沒有 spawn_accept（沒有按下就沒有等接收）', 'spawn_accept' not in (ctx.result or {}).get('steps', {}), list((ctx.result or {}).get('steps', {})))


def x_input_late_past_deadline(ctx):
    err = (ctx.result or {}).get('error') or ''
    chk_spawn_not_sent(ctx)
    chk(ctx, '錯誤訊息含「期限已到」與「填入文字」', '期限已到' in err and '填入文字' in err, err)
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])


def x_late_within_deadline(ctx):
    chk(ctx, '假頁面收到的 spawn 指令剛好 1 次、任務剛好 1 次', sent_count(ctx, SPAWN_TEXT) == 1 and sent_count(ctx, task_text(ctx.nonce)) == 1, (ctx.fake_state or {}).get('received'))
    chk(ctx, '兩段 3 秒延遲都真的發生：spawn 步驟歷時 ≥ 5 秒（輸入框 3 秒＋送出按鈕 3 秒；程式偵測到連線有至多 0.2 秒落差，只影響第一段，理論下限 5.8，故下限取 5）',
        (step_dur(ctx, 'spawn') or 0) >= 5, f'spawn={step_dur(ctx, "spawn")}')


def chk_snap_write_fail(ctx):
    cw = chat_wait(ctx)
    first, end = cw.get('first') or {}, cw.get('end') or {}
    arts = (ctx.result or {}).get('artifacts', [])
    blocked = ('spawn-wait-first.aria.yml', 'spawn-wait-end.png')
    chk(ctx, "chat_wait.first.files 剛好是 ['spawn-wait-first.png']、end.files 剛好是 ['spawn-wait-end.aria.yml']",
        first.get('files') == ['spawn-wait-first.png'] and end.get('files') == ['spawn-wait-end.aria.yml'], cw)
    chk(ctx, 'result.artifacts 含 spawn-wait-first.png 與 spawn-wait-end.aria.yml、不含被擋住的兩個',
        'spawn-wait-first.png' in arts and 'spawn-wait-end.aria.yml' in arts and not any(b in arts for b in blocked), arts)
    lines = (read_text(ctx.out / 'driver.log') or '').splitlines()
    for b in blocked:
        chk(ctx, f'driver.log 有一行含「寫入 {b} 失敗」', any(f'寫入 {b} 失敗' in ln for ln in lines), [ln for ln in lines if '等待快照' in ln])
    chk(ctx, '被擋住的兩個路徑結束時仍是目錄', all((ctx.out / b).is_dir() for b in blocked), [(b, (ctx.out / b).is_dir()) for b in blocked])
    t_first = parse_ts(first['at']) if first.get('at') else None
    chk(ctx, '建立目錄的時間早於 chat_wait.first.at（注入發生在首次快照之前）',
        ctx.block_created_at is not None and t_first is not None and ctx.block_created_at < t_first, f'建立={ctx.block_created_at} first.at={t_first}')


def x_chat_late_snap_write_fail(ctx):
    chk(ctx, '流程照原條件繼續：假頁面收到的 spawn 指令剛好 1 次、任務剛好 1 次', sent_count(ctx, SPAWN_TEXT) == 1 and sent_count(ctx, task_text(ctx.nonce)) == 1, (ctx.fake_state or {}).get('received'))
    chk_snap_write_fail(ctx)


def x_chat_never_snap_write_fail(ctx):
    cw = chat_wait(ctx)
    err = (ctx.result or {}).get('error') or ''
    chk(ctx, '假頁面收到 0 則訊息', (ctx.fake_state or {}).get('received') == [], (ctx.fake_state or {}).get('received'))
    chk(ctx, '失敗原因照原條件判定：錯誤訊息含時限秒數與「0 個」，不是寫檔錯誤', f'{ctx.sc.t["spawn"]} 秒' in err and '0 個' in err, err)
    chk_dur(ctx, 'spawn', ctx.sc.t['spawn'])
    chk(ctx, 'chat_wait.waited 為真、end.log_count 是 0', cw.get('waited') is True and (cw.get('end') or {}).get('log_count') == 0, cw)
    chk_snap_write_fail(ctx)


def x_stop_visible(ctx):
    chk(ctx, '假頁面記錄的停止次數是 0', (ctx.fake_state or {}).get('stop_clicks') == 0, (ctx.fake_state or {}).get('stop_clicks'))
    chk(ctx, '沒有送出任何訊息', (ctx.fake_state or {}).get('received') == [])
    chk(ctx, '快照顯示送出位置是「停止產生」', '停止產生' in (read_text(ctx.out / 'page.aria.yml') or ''))


def x_stop_after_spawn(ctx):
    chk(ctx, '假頁面記錄的停止次數是 0', (ctx.fake_state or {}).get('stop_clicks') == 0, (ctx.fake_state or {}).get('stop_clicks'))
    chk(ctx, '只送出 spawn 指令，沒有送任務', [m['text'] for m in (ctx.fake_state or {}).get('received', [])] == [SPAWN_TEXT])
    chk(ctx, 'spawn 步驟成功', (ctx.result or {}).get('steps', {}).get('spawn', {}).get('ok') is True)


def x_extract_fail(ctx):
    r = ctx.result or {}
    chk(ctx, '沒有輸出 reply.txt、沒有 acpx_session_id', not (ctx.out / 'reply.txt').exists() and r.get('task', {}).get('acpx_session_id') is None)


def x_mismatch(ctx):
    chk(ctx, '錯誤訊息指出 record id 與 spawn 的 key 不同', '不同' in ((ctx.result or {}).get('error') or ''))


def x_leak(ctx):
    r = ctx.result or {}
    tc = r.get('token_checks', {})
    chk(ctx, 'token_checks 標示頁面文字含 token', tc.get('leak_found') is True and tc.get('page_text') is True, tc)
    chk(ctx, '不存截圖', not (ctx.out / 'page.png').exists())
    snap = read_text(ctx.out / 'page.aria.yml') or ''
    chk(ctx, '文字檔以遮蔽後的內容存檔（快照有 debug token=[TOKEN]）', 'debug token=[TOKEN]' in snap)
    chk(ctx, '聊天區 HTML 與 reply.txt 仍有存下', (ctx.out / 'chat-log.html').exists() and (ctx.out / 'reply.txt').exists())


def x_chrome_fail(ctx):
    r = ctx.result or {}
    bj = json.loads(read_text(ctx.out / 'browser.json') or '{}')
    chk(ctx, 'browser.json 已登記（含 profile_dir）', bj.get('profile_dir') == str(ctx.profile))
    chk(ctx, '失敗後仍確認瀏覽器程序已退出', r.get('browser', {}).get('closed_confirmed') is True)


def x_chrome_enoent(ctx):
    bj = json.loads(read_text(ctx.out / 'browser.json') or '{}')
    chk(ctx, 'browser.json 已登記且 pid 為 null（Chrome 執行檔不存在）', bj.get('pid') is None and bj.get('chrome_path', '').endswith('no-such-chrome'), bj)
    chk(ctx, '錯誤訊息提到 ENOENT', 'ENOENT' in ((ctx.result or {}).get('error') or ''), (ctx.result or {}).get('error'))


def x_launch_hang(ctx):
    chk_dur(ctx, 'launch', ctx.sc.t['launch'])
    chk(ctx, '假 Chrome（sh 與其 sleep 子程序）已被程序群組 TERM 收掉並確認', (ctx.result or {}).get('browser', {}).get('closed_confirmed') is True)


def x_args(ctx):
    chk(ctx, '沒有啟動瀏覽器（沒有 browser.json、沒有含該資料目錄的程序）', not (ctx.out / 'browser.json').exists() and not ctx.had_procs)
    if ctx.sc.id == 'args_profile_exists':
        chk(ctx, '既有的資料目錄原封不動（只有測試放的標記檔）', sorted(p.name for p in ctx.profile.iterdir()) == ['marker.txt'])
    if ctx.sc.id == 'args_out_not_empty':
        chk(ctx, '非空的輸出目錄沒有被寫入任何東西', sorted(p.name for p in ctx.out.iterdir()) == ['existing.txt'])
        chk(ctx, '資料目錄沒有被建立', not ctx.profile.exists())
    if ctx.sc.id in ('args_profile_nonascii', 'args_profile_space'):
        chk(ctx, '資料目錄沒有被建立', not ctx.profile.exists())
    if ctx.sc.id != 'args_out_not_empty':
        r = ctx.result or {}
        chk(ctx, 'result.json 記錄 exit_code=64、failed_step=args', r.get('exit_code') == 64 and r.get('failed_step') == 'args', r)


def x_signal(ctx):
    r = ctx.result or {}
    chk(ctx, '訊號送出後 25 秒內結束', ctx.signal_elapsed is not None and ctx.signal_elapsed < 25, f'{ctx.signal_elapsed}')
    chk(ctx, '送出訊號時任務已送出、回合進行中', len((ctx.fake_state or {}).get('received', [])) == 2)
    chk(ctx, 'result.json 的 failed_step 是 task，且 browser.closed_confirmed 為 true', r.get('failed_step') == 'task' and r.get('browser', {}).get('closed_confirmed') is True, r.get('failed_step'))
    chk(ctx, '訊號當下 Chrome 確實存在（結束後已被關閉）', ctx.chrome_before_signal)
    chk(ctx, 'browser.json 登記的程序群組已不存在', not ctx.pgid_alive)
    chk(ctx, '任務已按下送出：task.send_dispatch 是 pressed，possibly_sent 是空陣列', r.get('task', {}).get('send_dispatch') == 'pressed' and r.get('possibly_sent') == [],
        f'{r.get("task", {}).get("send_dispatch")} {r.get("possibly_sent")}')


# 收到訊號時，spawn／task 的送出操作被擋住（填入或等按鈕）：訊號之後不得再開始任何操作。
# 注意：被擋住的操作本來就不會返回，所以這四個情境在第十二版也可能通過；它們的用途是確認真實訊號下的收尾行為
# （退出碼、result.json、殘留程序、Gateway 沒收到該步驟的訊息），不是用來區分修正前後（區分修正前後由 signal_probe 負責）。
def x_signal_early(ctx):
    r, fk = ctx.result or {}, ctx.fake_state or {}
    step = ctx.sc.stage
    texts = [m['text'] for m in fk.get('received', [])]
    chk(ctx, '訊號送出後 20 秒內結束', ctx.signal_elapsed is not None and ctx.signal_elapsed < 20, f'{ctx.signal_elapsed}')
    chk(ctx, '訊號當下 Chrome 確實存在（結束後已被關閉）', ctx.chrome_before_signal)
    chk(ctx, 'browser.json 登記的程序群組已不存在', not ctx.pgid_alive)
    chk(ctx, 'browser.closed_confirmed 為 true', r.get('browser', {}).get('closed_confirmed') is True, r.get('browser'))
    if step == 'spawn':
        chk(ctx, '假 Gateway 收到 0 則訊息（spawn 的訊息沒有送出）', texts == [], texts)
        chk(ctx, '假頁面回報的送出按鈕 click 是 0 次', fk.get('send_clicks') == 0, fk.get('send_clicks'))
    else:
        chk(ctx, '假 Gateway 只收到 spawn 那 1 則（任務沒有送出）', texts == [SPAWN_TEXT], texts)
        chk(ctx, '假頁面回報的送出按鈕 click 是 1 次（只有 spawn 那次）', fk.get('send_clicks') == 1, fk.get('send_clicks'))
        chk(ctx, 'spawn.send_dispatch 是 pressed', r.get('spawn', {}).get('send_dispatch') == 'pressed', r.get('spawn', {}).get('send_dispatch'))
    chk(ctx, f'{step}.send_dispatch 是 not_dispatched', r.get(step, {}).get('send_dispatch') == 'not_dispatched', r.get(step, {}).get('send_dispatch'))
    chk(ctx, 'possibly_sent 是空陣列', r.get('possibly_sent') == [], r.get('possibly_sent'))
    chk(ctx, f'{step}.send_button_pressed_name 是 null（沒有按下）' if step == 'spawn' else 'task.send_button_pressed_name 是 null（沒有按下）',
        r.get(step, {}).get('send_button_pressed_name') is None, r.get(step, {}).get('send_button_pressed_name'))


def x_sha256_success(ctx):
    r, out, fk = ctx.result or {}, ctx.out, ctx.fake_state or {}
    rep = read_text(out / 'reply.txt') or ''
    chk(ctx, 'reply.txt 存在且非空且含「需求摘要」', bool(rep.strip()) and '需求摘要' in rep, repr(rep[:120]))
    fchk_res = subprocess.run(
        [sys.executable, str(HERE.parent / 'F階段' / 'b2_fcheck.py'), 'check', str(out / 'reply.txt'), str(ctx.base / 'fcheck.json'), '--q4-doc', str(Q4_DOC)],
        capture_output=True, text=True, timeout=30,
    )
    chk(ctx, 'reply.txt 保留原始 Markdown 並通過 F階段/b2_fcheck.py C1–C7 檢核', fchk_res.returncode == 0, f'rc={fchk_res.returncode} {fchk_res.stdout[:200]} {fchk_res.stderr[:200]}')
    steps = r.get('steps', {})
    chk(ctx, 'launch/connect/spawn/task/save 皆 ok', all(steps.get(k, {}).get('ok') is True for k in ('launch', 'connect', 'spawn', 'task', 'save')), {k: v.get('ok') for k, v in steps.items()})
    chk(ctx, 'browser.closed_confirmed 為 true 且 leftover_pids 為空', r.get('browser', {}).get('closed_confirmed') is True and r.get('browser', {}).get('leftover_pids') == [])
    key = (fk.get('sessions') or [{}])[0].get('key')
    sid = (fk.get('sessions') or [{}])[0].get('acpx_session_id')
    chk(ctx, 'result.task.nonce 為 null 且 task_sha256 正確',
        r.get('task', {}).get('nonce') is None and r.get('task', {}).get('task_sha256') == Q4_SHA256 and r.get('task', {}).get('user_message_seen') is True, r.get('task'))
    chk(ctx, 'result.task.acpx_session_id／acpx_record_id 與 spawn key 相符',
        r.get('task', {}).get('acpx_session_id') == sid and r.get('task', {}).get('acpx_record_id') == key)
    chk(ctx, '假頁面收到的訊息依序是 spawn 與完整 Q4 任務原文', [m['text'] for m in fk.get('received', [])] == [SPAWN_TEXT, ctx.q4_task])
    if 'markdown-user' in ctx.sc.flags:
        html = read_text(out / 'chat-log.html') or ''
        chk(ctx, '聊天區 HTML 確實以 Markdown 渲染使用者訊息（含 <h2> 與 <ol><li>）', '<h2>需求摘要</h2>' in html and '<ol>' in html)


def x_sha256_dup_task(ctx):
    err = (ctx.result or {}).get('error') or ''
    chk(ctx, '錯誤訊息指出重複送件或多個相同任務訊息', '重複' in err or '多個' in err, err)
    chk(ctx, '沒有輸出 reply.txt', not (ctx.out / 'reply.txt').exists())


def x_sha256_old_reply(ctx):
    x_turn_fail(ctx)
    chk(ctx, '沒有誤採舊回覆（reply_chars 為 null）', (ctx.result or {}).get('task', {}).get('reply_chars') is None)


def x_kill9(ctx):
    chk(ctx, '程式被強制終止後 Chrome 仍留下（指令列含本次資料目錄）', len(ctx.leftover_after_kill) > 0, f'{[p["pid"] for p in ctx.leftover_after_kill]}')
    chk(ctx, '留下的 Chrome 全部在同一個程序群組（browser.json 的 pgid）', len(ctx.leftover_after_kill) > 0 and all(p['pgid'] == ctx.browser_pgid for p in ctx.leftover_after_kill), f'pgid={ctx.browser_pgid}')
    chk(ctx, '由測試終止後確認已無殘留', ctx.leftover_after_cleanup == [], f'{ctx.leftover_after_cleanup}')


# ---------------------------------------------------------------- 情境清單
def build_scenarios():
    S = Scenario
    sc = [
        S('success', '成功', '正常', 0, extra=x_success),
        S('send_churn', '送出按鈕每 20 毫秒整個重新渲染（壓力）', '正常', 0, flags='churn', extra=x_churn),
        S('segments', '回覆分段出現', '正常', 0, flags='segments', extra=x_segments),
        S('markdown', '回覆以 Markdown 清單呈現', '正常', 0, extra=x_markdown),
        S('never_connect', '始終未連線', '連線', 41, 'connect', flags='never-connect', t={'connect': 4}, extra=x_never_connect),
        S('pairing', '要求配對', '連線', 41, 'connect', flags='pairing', t={'connect': 3}, extra=x_pairing),
        S('server_down', '伺服器沒有啟動（錯誤輸出不得含 token）', '連線', 41, 'connect', no_server=True, t={'connect': 5}, extra=x_server_down),
        S('wrong_token', 'token 不被接受', '連線', 41, 'connect', flags='reject-token', t={'connect': 3}, extra=x_wrong_token),
        S('spawn_silent', 'spawn 沒有回覆（連線慢 3 秒，量測 spawn 時限自該步起算）', 'spawn', 43, 'spawn', flags='slow-connect,spawn-silent', t={'connect': 10, 'spawn': 4}, extra=x_spawn_fail),
        S('spawn_error', 'spawn 回覆是錯誤訊息', 'spawn', 43, 'spawn', flags='spawn-error', t={'spawn': 4}, extra=x_spawn_fail),
        S('first_user_dropped', '第一則使用者訊息在回覆完成後從聊天區消失（保留使用者訊息關聯，必須失敗且原因清楚）', 'spawn', 43, 'spawn', flags='drop-first-user', t={'spawn': 6}, extra=x_first_user_dropped),
        S('live_echo_user', '指令文字只出現在通報區（role=status），不是使用者訊息', 'spawn', 43, 'spawn', flags='live-echo-user', t={'spawn': 8, 'accept': 4}, extra=x_live_echo_user),
        S('stale_complete', '舊的完成狀態（spawn 回覆帶完成狀態，本次回合不完成）', '完成條件', 45, 'task', flags='stale-complete', t={'turn': 4}, extra=x_stale),
        S('nonce_present', '聊天區已有本次代碼', '完成條件', 48, 'task', prehook='preload', extra=x_nonce_present),
        S('user_only', '只有 user 訊息含代碼', '完成條件', 45, 'task', flags='user-only', t={'turn': 4}, extra=x_turn_fail),
        S('ui_miss_reply', '模型完成（紀錄已寫出）但 UI 沒有收到回覆', '完成條件', 45, 'task', flags='ui-miss-reply', t={'turn': 4}, extra=x_ui_miss),
        S('complete_before_user', '完成狀態出現在本次 user 訊息之前的訊息上', '完成條件', 45, 'task', flags='complete-before-user', t={'turn': 4}, extra=x_complete_before_user),
        S('turn_timeout', '回合逾時（有 Assistant 訊息但永遠沒有完成狀態）', '完成條件', 45, 'task', flags='turn-timeout', t={'turn': 4}, extra=x_turn_fail),
        S('no_accept', '按下後沒有被接收（spawn 慢 3 秒）', '送出', 44, 'task', flags='slow-spawn,no-accept', t={'accept': 3}, extra=x_no_accept),
        S('stop_visible', '送出位置顯示「停止產生」（一開始就是）', '送出', 49, 'spawn', flags='stop-visible', extra=x_stop_visible),
        S('stop_after_spawn', '送出位置顯示「停止產生」（spawn 之後）', '送出', 49, 'task', flags='stop-after-spawn', extra=x_stop_after_spawn),
        S('no_session_ids', '沒有 Session ids 段落', '擷取', 46, 'task', flags='no-session-ids', extra=x_extract_fail),
        S('record_mismatch', 'record id 與 spawn 的 key 不同', '擷取', 46, 'task', flags='record-mismatch', extra=x_mismatch),
        S('leak_token', '頁面顯示 token', 'token', 47, 'save', flags='leak-token', extra=x_leak),
        S('chat_late', '聊天區晚 3 秒才出現（spawn 步驟等待）', '聊天區等待', 0, flags='chat-late', extra=x_chat_late),
        S('chat_late_locale', '聊天區名稱晚 3 秒才從英文變成「聊天」', '聊天區等待', 0, flags='chat-late-locale', extra=x_chat_late_locale),
        S('chat_never', '聊天區永遠不出現', '聊天區等待', 43, 'spawn', flags='chat-never', t={'spawn': 4}, extra=x_chat_never),
        S('chat_multi', '頁面上有兩個聊天區', '聊天區等待', 43, 'spawn', flags='chat-multi', t={'spawn': 4}, extra=x_chat_multi),
        S('chat_late_spawn_silent', '聊天區晚出現且 spawn 沒有回覆（等待與送件共用期限）', '聊天區等待', 43, 'spawn', flags='chat-late,spawn-silent', t={'spawn': 6}, extra=x_chat_late_spawn_silent),
        S('send_late_past_deadline', '送出按鈕 3 秒後才可按，但 spawn 期限只有 2 秒', '共用期限', 43, 'spawn', flags='send-late', t={'spawn': 2}, extra=x_send_late_past_deadline),
        S('input_late_past_deadline', '輸入框 3 秒後才可輸入，但 spawn 期限只有 2 秒', '共用期限', 43, 'spawn', flags='input-late', t={'spawn': 2}, extra=x_input_late_past_deadline),
        S('late_within_deadline', '輸入框與送出按鈕各晚 3 秒，期限內完成（對照）', '共用期限', 0, flags='send-late,input-late', extra=x_late_within_deadline),
        S('chat_late_snap_write_fail', '聊天區晚出現，兩個等待快照檔案寫入失敗（同名目錄擋住）：仍然成功', '等待快照寫檔失敗', 0, flags='chat-late', posthook='block_snaps', extra=x_chat_late_snap_write_fail),
        S('chat_never_snap_write_fail', '聊天區永遠不出現，兩個等待快照檔案寫入失敗：仍以 43 結束', '等待快照寫檔失敗', 43, 'spawn', flags='chat-never', t={'spawn': 4}, posthook='block_snaps', extra=x_chat_never_snap_write_fail),
        S('chat_late_leak', '聊天區晚出現期間頁面顯示 token', '聊天區等待', 47, 'save', flags='chat-late,leak-token', extra=x_chat_late_leak),
        S('sig_term', '收到 TERM', '程序', 143, 'task', flags='slow', kind='signal', sig='TERM', extra=x_signal),
        S('sig_int', '收到 INT', '程序', 130, 'task', flags='slow', kind='signal', sig='INT', extra=x_signal),
        S('sig_int_fill_spawn', '收到 INT：spawn 的填入被擋住（輸入框一直不可填；第十二版也會通過，用途是真實訊號下的收尾）', '程序', 130, 'spawn', flags='input-stuck', kind='signal', sig='INT', stage='spawn', extra=x_signal_early),
        S('sig_term_fill_task', '收到 TERM：task 的填入被擋住（spawn 之後輸入框一直不可填；第十二版也會通過）', '程序', 143, 'task', flags='input-stuck-task', kind='signal', sig='TERM', stage='task', extra=x_signal_early),
        S('sig_term_read_spawn', '收到 TERM：spawn 填入後送出按鈕一直不可按，在等按鈕的迴圈中（第十二版也會通過）', '程序', 143, 'spawn', flags='send-stuck', kind='signal', sig='TERM', stage='spawn', extra=x_signal_early),
        S('sig_int_read_task', '收到 INT：task 填入後送出按鈕一直不可按，在等按鈕的迴圈中（第十二版也會通過）', '程序', 130, 'task', flags='send-stuck-task', kind='signal', sig='INT', stage='task', extra=x_signal_early),
        S('kill9', '程式被強制終止（Chrome 會留下，確認後由測試終止）', '程序', -9, flags='slow', kind='kill9', allow_leftover=True, no_result=True, extra=x_kill9),
        S('chrome_false', 'Chrome 無法啟動（執行檔立刻結束）', '程序', 40, 'launch', chrome='/usr/bin/false', no_server=True, t={'launch': 5}, extra=x_chrome_fail),
        S('chrome_enoent', 'Chrome 無法啟動（執行檔不存在）', '程序', 40, 'launch', chrome='NOSUCH', no_server=True, t={'launch': 5}, extra=x_chrome_enoent),
        S('chrome_hang', 'Chrome 啟動逾時（假 Chrome 一直不就緒）', '程序', 40, 'launch', chrome='HANG', no_server=True, t={'launch': 3}, extra=x_launch_hang),
        S('args_profile_exists', '參數不符：資料目錄已存在', '程序', 64, 'args', kind='args', no_server=True, no_browser_json=True, extra=x_args),
        S('args_out_not_empty', '參數不符：輸出目錄不是空的', '程序', 64, 'args', kind='args', no_server=True, no_browser_json=True, no_result=True, extra=x_args),
        S('args_profile_nonascii', '參數不符：路徑含非 ASCII 字元', '程序', 64, 'args', kind='args', no_server=True, no_browser_json=True, extra=x_args),
        S('args_profile_space', '參數不符：路徑含空白（補充）', '程序', 64, 'args', kind='args', no_server=True, no_browser_json=True, extra=x_args),
        S('args_no_nonce', '參數不符：任務文字不含代碼（補充）', '程序', 64, 'args', kind='args', no_server=True, no_browser_json=True, extra=x_args),
        S('sha256_q4_plain_success', 'Q4 --task-sha256 成功（純文字渲染）', 'sha256模式', 0, flags='q4-reply', sha256_mode='valid', extra=x_sha256_success),
        S('sha256_q4_markdown_success', 'Q4 --task-sha256 成功（Markdown 渲染移除 #/1.）', 'sha256模式', 0, flags='markdown-user,q4-reply', sha256_mode='valid', extra=x_sha256_success),
        S('sha256_args_both', '參數不符：同時給 --nonce 與 --task-sha256', 'sha256模式', 64, 'args', kind='args', no_server=True, no_browser_json=True, sha256_mode='both', extra=x_args),
        S('sha256_args_neither', '參數不符：同時缺 --nonce 與 --task-sha256', 'sha256模式', 64, 'args', kind='args', no_server=True, no_browser_json=True, sha256_mode='neither', extra=x_args),
        S('sha256_args_bad_format', '參數不符：--task-sha256 格式不符', 'sha256模式', 64, 'args', kind='args', no_server=True, no_browser_json=True, sha256_mode='bad_format', extra=x_args),
        S('sha256_args_mismatch', '參數不符：--task-sha256 與任務檔雜湊不符', 'sha256模式', 64, 'args', kind='args', no_server=True, no_browser_json=True, sha256_mode='mismatch', extra=x_args),
        S('sha256_pre_present', '重複防護：送件前聊天區已存在 Q4 任務使用者訊息', 'sha256模式', 48, 'task', flags='q4-reply', prehook='preload_q4_user', sha256_mode='valid', extra=x_nonce_present),
        S('sha256_dup_user', '重複防護：送出後 DOM 出現 2 筆相同 Q4 任務', 'sha256模式', 48, 'task', flags='dup-task-user,q4-reply', sha256_mode='valid', extra=x_sha256_dup_task),
        S('sha256_old_reply_before_user', '關聯防護：非關聯舊回覆排在 user 之前（不採用）', 'sha256模式', 45, 'task', flags='complete-before-user', t={'turn': 4}, sha256_mode='valid', extra=x_sha256_old_reply),
        S('sha256_user_dropped', '關聯防護：user 訊息消失僅留回覆（不採用）', 'sha256模式', 45, 'task', flags='drop-task-user,q4-reply', t={'turn': 4}, sha256_mode='valid', extra=x_turn_fail),
    ]
    return sc


# ---------------------------------------------------------------- 執行一個情境
def run_scenario(sc, run_dir):
    ctx = Ctx()
    ctx.sc, ctx.checks, ctx.result, ctx.fake_state = sc, [], None, None
    ctx.base = run_dir / sc.id
    ctx.out, ctx.state, tmp = ctx.base / 'out', ctx.base / 'state', ctx.base / 'tmp'
    for d in (ctx.out, ctx.state, tmp):
        d.mkdir(parents=True)
    ctx.profile = ctx.base / 'profile'
    if sc.id == 'args_profile_nonascii':
        ctx.profile = ctx.base / '瀏覽器資料'
    if sc.id == 'args_profile_space':
        ctx.profile = ctx.base / 'profile dir'
    ctx.token = subprocess.run(['openssl', 'rand', '-hex', '24'], capture_output=True, text=True, check=True).stdout.strip()
    ctx.nonce = 'B2R-' + subprocess.run(['openssl', 'rand', '-hex', '6'], capture_output=True, text=True, check=True).stdout.strip()
    (ctx.base / 'token').write_text(ctx.token + '\n')
    os.chmod(ctx.base / 'token', 0o600)
    task = task_text(ctx.nonce) if sc.id != 'args_no_nonce' else '這個任務文字沒有代碼\n第二行'
    ctx.q4_task = load_q4_task() if sc.sha256_mode else None
    if sc.sha256_mode:
        task = ctx.q4_task
    (ctx.base / 'task.txt').write_text(task + '\n', encoding='utf8')
    ctx.port = free_port()
    env = dict(os.environ, TMPDIR=str(tmp))
    fake = None
    ctx.profile_mode = None
    ctx.signal_elapsed = None
    ctx.had_procs = False
    ctx.chrome_before_signal = None
    ctx.pgid_alive = None
    ctx.block_created_at = None

    # 假伺服器
    if not sc.no_server:
        cmd = [NODE, str(FAKE), '--port', str(ctx.port), '--token-file', str(ctx.base / 'token'), '--state-dir', str(ctx.state)]
        if sc.flags:
            cmd += ['--mode', sc.flags]
        fake = subprocess.Popen(cmd, stdout=open(ctx.base / 'fake.stdout.txt', 'w'), stderr=open(ctx.base / 'fake.stderr.txt', 'w'), start_new_session=True, env=env)
        ok = wait_for(lambda: port_open(ctx.port), 10)
        chk(ctx, '假伺服器啟動並只在 127.0.0.1 監聽', ok)
        if not ok:
            return finish(ctx, sc, fake, None)
        if sc.prehook == 'preload':
            http_json(f'http://127.0.0.1:{ctx.port}/__test/preload', {'text': f'先前的訊息，含代碼 {ctx.nonce}'})
        elif sc.prehook == 'preload_q4_user':
            http_json(f'http://127.0.0.1:{ctx.port}/__test/preload', {'role': 'user', 'text': ctx.q4_task})

    chrome = sc.chrome or CHROME
    if chrome == 'NOSUCH':
        chrome = str(ctx.base / 'no-such-chrome')
    if chrome == 'HANG':
        chrome = str(ctx.base / 'hang-chrome.sh')
        Path(chrome).write_text('#!/bin/sh\nsleep 300\n')
        os.chmod(chrome, 0o755)

    args = [NODE, str(DRIVER), '--base-url', f'http://127.0.0.1:{ctx.port}/', '--token-file', str(ctx.base / 'token'), '--task-file', str(ctx.base / 'task.txt')]
    if sc.sha256_mode == 'valid':
        args += ['--task-sha256', Q4_SHA256]
    elif sc.sha256_mode == 'both':
        args += ['--nonce', ctx.nonce, '--task-sha256', Q4_SHA256]
    elif sc.sha256_mode == 'neither':
        pass
    elif sc.sha256_mode == 'bad_format':
        args += ['--task-sha256', 'NOT_A_VALID_SHA256']
    elif sc.sha256_mode == 'mismatch':
        args += ['--task-sha256', '0' * 64]
    else:
        args += ['--nonce', ctx.nonce]
    args += ['--out-dir', str(ctx.out), '--profile-dir', str(ctx.profile), '--chrome', chrome]
    for k, v in sc.t.items():
        args += [f'--t-{k}', str(v)]
    if sc.kind == 'args':
        if sc.id == 'args_profile_exists':
            ctx.profile.mkdir()
            (ctx.profile / 'marker.txt').write_text('x')
        if sc.id == 'args_out_not_empty':
            (ctx.out / 'existing.txt').write_text('x')

    so, se = open(ctx.base / 'stdout.txt', 'w'), open(ctx.base / 'stderr.txt', 'w')
    t_start = time.time()
    proc = subprocess.Popen(args, stdout=so, stderr=se, start_new_session=True, env=env, cwd=str(HERE))
    ctx.rc = None
    if sc.posthook == 'block_snaps':
        # 輸出目錄啟動時必須是空的，所以 browser.json 一出現（程式已啟動）就建立同名目錄，讓之後的等待快照寫檔失敗
        wait_for(lambda: (ctx.out / 'browser.json').exists() or proc.poll() is not None, 60, step=0.01)
        if (ctx.out / 'browser.json').exists():
            for n in ('spawn-wait-first.aria.yml', 'spawn-wait-end.png'):
                (ctx.out / n).mkdir()
            ctx.block_created_at = time.time()
    try:
        if sc.kind in ('signal', 'kill9'):
            def sent():
                try:
                    st = http_json(f'http://127.0.0.1:{ctx.port}/__test/state')
                    if sc.stage == 'spawn':
                        return len(st['connects']) >= 1  # 頁面已連線
                    if sc.stage == 'task':
                        return len(st['received']) >= 1 and len(st['sessions']) >= 1  # spawn 已送出且假 Gateway 已回覆
                    return len(st['received']) >= (2 if sc.kind == 'signal' else 1)
                except Exception:
                    return False
            got = wait_for(sent, 120)
            chk(ctx, '時機條件成立（頁面已連線／spawn 已回覆）' if sc.stage else '時機條件成立（訊息已送出、回合進行中）', got)
            if sc.stage:
                time.sleep(SIGNAL_SETTLE)  # 讓受測程式走到被擋住的操作（明顯短於填入上限 10 秒與等按鈕的 5 秒）
            ctx.fake_state = safe_state(ctx)
            if sc.kind == 'signal':
                bj = json.loads(read_text(ctx.out / 'browser.json') or '{}')
                ctx.chrome_before_signal = len(procs_with_profile(ctx.profile)) > 0
                ctx.browser_pgid = bj.get('pgid')
                t_sig = time.time()
                proc.send_signal(getattr(signal, 'SIG' + sc.sig))
                try:
                    ctx.rc = proc.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    ctx.rc = proc.wait()
                ctx.signal_elapsed = time.time() - t_sig
                try:
                    os.killpg(ctx.browser_pgid, 0)
                    ctx.pgid_alive = True
                except (ProcessLookupError, TypeError):
                    ctx.pgid_alive = False
            else:
                bj = json.loads(read_text(ctx.out / 'browser.json') or '{}')
                ctx.browser_pgid = bj.get('pgid')
                proc.kill()
                ctx.rc = proc.wait()
                time.sleep(1.5)
                ctx.leftover_after_kill = procs_with_profile(ctx.profile)
                kill_profile_procs(ctx.profile)  # 只終止指令列含本次資料目錄的程序
                ctx.leftover_after_cleanup = procs_with_profile(ctx.profile)
        else:
            try:
                ctx.rc = proc.wait(timeout=300)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                ctx.rc = proc.wait()
                chk(ctx, '程式在 300 秒內自行結束', False)
    finally:
        so.close(); se.close()
    ctx.elapsed = time.time() - t_start
    if ctx.fake_state is None or sc.kind == 'signal':
        st = safe_state(ctx)
        if st is not None:
            ctx.fake_state = st
    rj = ctx.out / 'result.json'
    if rj.exists():
        try:
            ctx.result = json.loads(rj.read_text(encoding='utf8'))
        except ValueError:
            ctx.result = None
    try:
        ctx.profile_mode = (ctx.profile.stat().st_mode & 0o777) if ctx.profile.exists() else None
    except OSError:
        pass
    return finish(ctx, sc, fake, proc)


def safe_state(ctx):
    try:
        return http_json(f'http://127.0.0.1:{ctx.port}/__test/state')
    except Exception:
        return None


def finish(ctx, sc, fake, proc):
    # 通用檢查
    chk(ctx, f'退出碼 = {sc.expect_exit}', ctx.rc == sc.expect_exit, f'實際={ctx.rc}')
    r = ctx.result
    if sc.no_result:
        chk(ctx, '（預期）沒有 result.json', r is None)
    else:
        chk(ctx, 'result.json 存在且可解析', r is not None)
        if r is not None:
            chk(ctx, f'result.exit_code = {sc.expect_exit}', r.get('exit_code') == sc.expect_exit, r.get('exit_code'))
            if sc.expect_exit == 0:
                chk(ctx, 'failed_step 為空、error 為空', r.get('failed_step') is None and r.get('error') is None)
            else:
                chk(ctx, f'failed_step = {sc.expect_step}', r.get('failed_step') == sc.expect_step, r.get('failed_step'))
                chk(ctx, 'error 有文字', bool(r.get('error')))
    bj_exists = (ctx.out / 'browser.json').exists()
    if not sc.no_browser_json and ctx.rc is not None:
        chk(ctx, 'browser.json 已登記', bj_exists)
    # 殘留程序
    try:
        left = procs_with_profile(ctx.profile)
    except Exception as e:  # noqa: BLE001
        left = [{'pid': -1, 'command': f'ps 失敗 {e}'}]
    ctx.had_procs = bool(left)
    if not sc.allow_leftover:
        chk(ctx, '沒有殘留的瀏覽器程序（指令列含本次資料目錄）', not left, [p['pid'] for p in left])
    if left and not sc.allow_leftover:
        kill_profile_procs(ctx.profile)
    # 假伺服器：取狀態後停止並確認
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
    chk(ctx, '所有輸出檔與標準輸出／錯誤輸出都不含本次 token（位元組比對，含截圖）', not leaks, leaks)
    # 情境專屬
    if sc.extra:
        try:
            sc.extra(ctx)
        except Exception as e:  # noqa: BLE001
            chk(ctx, '情境專屬檢查執行時沒有例外', False, f'{type(e).__name__}: {e}')
    # 清掉 Chrome 資料目錄（本測試自己建立、程序已確認退出）
    if ctx.profile.exists() and sc.kind != 'args' and not procs_with_profile(ctx.profile):
        shutil.rmtree(ctx.profile, ignore_errors=True)
    passed = all(c['ok'] for c in ctx.checks)
    actual_step = r.get('failed_step') if r else None
    return {
        'id': sc.id, 'name': sc.name, 'category': sc.category,
        'expected': {'exit_code': sc.expect_exit, 'failed_step': sc.expect_step},
        'actual': {'exit_code': ctx.rc, 'failed_step': actual_step, 'elapsed_s': round(getattr(ctx, 'elapsed', 0), 1)},
        'checks': ctx.checks, 'passed': passed, 'dir': str(ctx.base),
    }, ctx


# ---------------------------------------------------------------- 結構一致性測試
# @bdd-scenario: UC-6
def run_conformance(run_dir, ctxs):
    checks = []

    def add(name, ok, detail=''):
        checks.append({'name': name, 'ok': bool(ok), 'detail': str(detail)})

    fixture = {}
    for st, p in FIXTURE_SNAPS.items():
        txt = read_text(p)
        add(f'公開合成快照夾具存在（{st}）：{p.name}', txt is not None)
        if txt is None:
            continue
        fixture[st] = parse_snapshot(txt)
        for n, ok, d in check_snapshot(fixture[st], st):
            add(f'[合成快照夾具 {st}] {n}', ok, d)

    src = {'idle': 'spawn_silent', 'busy': 'user_only', 'done': 'success'}
    fake = {}
    for st, sid in src.items():
        c = ctxs.get(sid)
        txt = read_text(c.out / 'page.aria.yml') if c else None
        add(f'假頁面快照取得（{st}，來自情境 {sid} 的 ariaSnapshot）', txt is not None)
        if txt is None:
            continue
        fake[st] = parse_snapshot(txt)
        for n, ok, d in check_snapshot(fake[st], st):
            add(f'[假頁面 {st}] {n}', ok, d)

    for role, kw in KEY_NODES:
        label = f'{role} {kw or ""}'
        in_fix = any(find_all(r, role, **kw) for r in fixture.values())
        in_fake = any(find_all(r, role, **kw) for r in fake.values())
        add(f'關鍵節點 {label.strip()} 同時存在於合成夾具與假頁面快照', in_fix and in_fake, f'夾具={in_fix} 假={in_fake}')

    real_all_present = all(p.is_file() for p in REAL_SNAPS.values())
    if real_all_present:
        real = {}
        for st, p in REAL_SNAPS.items():
            txt = read_text(p)
            add(f'真實快照檔存在（{st}）：{p.name}', txt is not None)
            if txt is None:
                continue
            real[st] = parse_snapshot(txt)
            for n, ok, d in check_snapshot(real[st], st):
                add(f'[真實快照 {st}] {n}', ok, d)
        for role, kw in KEY_NODES:
            label = f'{role} {kw or ""}'
            in_real = any(find_all(r, role, **kw) for r in real.values())
            in_fake = any(find_all(r, role, **kw) for r in fake.values())
            add(f'關鍵節點 {label.strip()} 同時存在於真實快照與假頁面快照', in_real and in_fake, f'真實={in_real} 假={in_fake}')
    else:
        missing_names = [p.name for p in REAL_SNAPS.values() if not p.is_file()]
        print(f'    [跳過/未驗證] 本機缺真實快照原件（{", ".join(missing_names)}）；已改以 fixtures/ 合成快照執行結構一致性檢查', flush=True)
        checks.append({
            'name': '真實快照原件一致性（.scratch/acpx-lab/playwright-mcp）',
            'ok': True,
            'skipped': True,
            'detail': f'未驗證：本機缺 .scratch 歷史快照原件（{", ".join(missing_names)}）',
        })

    passed = all(c['ok'] for c in checks)
    return {'id': 'conformance', 'name': '假頁面與快照關鍵結構一致', 'category': '結構', 'expected': {'exit_code': None, 'failed_step': None},
            'actual': {'exit_code': None, 'failed_step': None, 'elapsed_s': 0}, 'checks': checks, 'passed': passed, 'dir': str(run_dir)}


# ---------------------------------------------------------------- 模擬時鐘測試（deadline_probe.mjs）
def run_deadline_probe(run_dir):
    checks = []
    t0 = time.time()
    try:
        p = subprocess.run([NODE, str(HERE / 'deadline_probe.mjs'), '--driver', str(DRIVER)], capture_output=True, text=True, timeout=120, cwd=str(HERE))
        lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
        data = json.loads(lines[-1]) if lines else None
        if not isinstance(data, dict) or 'cases' not in data:
            raise ValueError('最後一行不是含 cases 的 JSON')
        for c in data['cases']:
            for k in c['checks']:
                checks.append({'name': f'{c["id"]}：{k["name"]}', 'ok': bool(k['ok']), 'detail': str(k.get('detail', ''))})
    except Exception as e:  # noqa: BLE001
        detail = f'{type(e).__name__}: {e}'
        try:
            detail += f' | 退出碼={p.returncode} stderr={p.stderr[:300]!r}'
        except NameError:
            pass
        checks.append({'name': 'deadline_probe 輸出可解析（找不到切片標記或沒有印出 JSON 都算不通過）', 'ok': False, 'detail': detail})
    passed = bool(checks) and all(c['ok'] for c in checks)
    return {'id': 'deadline_probe', 'name': '共用期限與等待快照寫檔失敗（模擬時鐘）', 'category': '共用期限', 'expected': {'exit_code': None, 'failed_step': None},
            'actual': {'exit_code': None, 'failed_step': None, 'elapsed_s': round(time.time() - t0, 1)}, 'checks': checks, 'passed': passed, 'dir': str(run_dir)}


# ---------------------------------------------------------------- 收到訊號後不得再開始送出操作（signal_probe.mjs）
def run_signal_probe(run_dir, chrome):
    """模式一（假 DOM）：signal_probe；模式二（真的 Chrome＋假 Gateway）：signal_probe_chrome。"""
    pid = 'signal_probe_chrome' if chrome else 'signal_probe'
    checks = []
    t0 = time.time()
    cmd = [NODE, str(HERE / 'signal_probe.mjs'), '--driver', str(DRIVER)]
    if chrome:
        work = run_dir / 'signal_probe_chrome'
        work.mkdir(parents=True, exist_ok=True)
        cmd += ['--chrome', CHROME, '--work', str(work)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600 if chrome else 180, cwd=str(HERE))
        lines = [ln for ln in p.stdout.splitlines() if ln.strip()]
        data = json.loads(lines[-1]) if lines else None
        if not isinstance(data, dict) or 'cases' not in data:
            raise ValueError('最後一行不是含 cases 的 JSON')
        for c in data['cases']:
            for k in c['checks']:
                checks.append({'name': f'{c["id"]}：{k["name"]}', 'ok': bool(k['ok']), 'detail': str(k.get('detail', ''))})
        if chrome:
            res = data.get('residual_processes')
            checks.append({'name': '結束時工作目錄底下沒有殘留的 Chrome 程序', 'ok': res == [], 'detail': str(res)})
    except Exception as e:  # noqa: BLE001
        detail = f'{type(e).__name__}: {e}'
        try:
            detail += f' | 退出碼={p.returncode} stderr={p.stderr[:300]!r}'
        except NameError:
            pass
        checks.append({'name': f'{pid} 輸出可解析（找不到切片標記或沒有印出 JSON 都算不通過）', 'ok': False, 'detail': detail})
    passed = bool(checks) and all(c['ok'] for c in checks)
    name = '收到 INT／TERM 後不得再開始送出操作（真的 Chrome＋假 Gateway）' if chrome else '收到 INT／TERM 後不得再開始送出操作（假 DOM）'
    return {'id': pid, 'name': name, 'category': '訊號', 'expected': {'exit_code': None, 'failed_step': None},
            'actual': {'exit_code': None, 'failed_step': None, 'elapsed_s': round(time.time() - t0, 1)}, 'checks': checks, 'passed': passed, 'dir': str(run_dir)}


# ---------------------------------------------------------------- 主程式
def main():
    global DRIVER
    ap = argparse.ArgumentParser()
    ap.add_argument('--only', default='')
    ap.add_argument('--results', default=str(HERE / 'results.json'))
    ap.add_argument('--driver', default=str(DRIVER), help='受測程式路徑（紅燈對照用；要能解析 playwright-core，所以請放在 ui-driver/ 底下）')
    a = ap.parse_args()
    DRIVER = Path(a.driver).resolve()
    if not DRIVER.exists():
        print(f'找不到受測程式 {DRIVER}', file=sys.stderr)
        return 2
    for p in (NODE, CHROME):
        if not os.path.exists(p):
            print(f'找不到 {p}', file=sys.stderr)
            return 2
    run_id = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    run_dir = SCRATCH / run_id
    run_dir.mkdir(parents=True)
    only = {x for x in a.only.split(',') if x}
    scenarios = [s for s in build_scenarios() if not only or s.id in only]
    started = now_iso()
    results, ctxs = [], {}
    for sc in scenarios:
        print(f'... {sc.id}: {sc.name}', flush=True)
        res, ctx = run_scenario(sc, run_dir)
        results.append(res)
        ctxs[sc.id] = ctx
        bad = [c for c in res['checks'] if not c['ok']]
        print(f'    -> {"通過" if res["passed"] else "不通過"}（退出碼 {res["actual"]["exit_code"]}，{res["actual"]["elapsed_s"]} 秒）', flush=True)
        for c in bad:
            print(f'       失敗：{c["name"]} | {c["detail"][:300]}', flush=True)
    if not only or {'spawn_silent', 'user_only', 'success'} <= only:
        results.append(run_conformance(run_dir, ctxs))
    if not only or 'deadline_probe' in only:
        results.append(run_deadline_probe(run_dir))
    if not only or 'signal_probe' in only:
        results.append(run_signal_probe(run_dir, False))
    if not only or 'signal_probe_chrome' in only:
        results.append(run_signal_probe(run_dir, True))
    # 最後再確認整體沒有殘留程序（指令列含本次執行目錄）
    stray = [r for r in ps_rows() if str(run_dir) in r['command'] and not r['stat'].startswith('Z')]
    final_ok = not stray
    out = {
        'run_id': run_id, 'run_dir': str(run_dir), 'started_at': started, 'finished_at': now_iso(),
        'command': ' '.join([sys.executable] + sys.argv), 'python': sys.version.split()[0],
        'no_stray_processes_at_end': final_ok, 'stray': [{'pid': r['pid'], 'command': r['command'][:200]} for r in stray],
        'passed': all(r['passed'] for r in results) and final_ok, 'scenarios': results,
    }
    Path(a.results).write_text(json.dumps(out, ensure_ascii=False, indent=2) + '\n', encoding='utf8')
    print()
    print(f'{"情境":<44}{"預期退出碼":<10}{"實際退出碼":<10}{"通過":<6}')
    for r in results:
        e = '-' if r['expected']['exit_code'] is None else r['expected']['exit_code']
        x = '-' if r['actual']['exit_code'] is None else r['actual']['exit_code']
        nm = f'{r["id"]}'
        print(f'{nm:<44}{str(e):<12}{str(x):<12}{"是" if r["passed"] else "否":<6}')
    print(f'\n共 {len(results)} 項，不通過 {sum(1 for r in results if not r["passed"])} 項；結束時殘留程序：{len(stray)}；結果檔 {a.results}')
    return 0 if out['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
