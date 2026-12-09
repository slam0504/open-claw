#!/usr/bin/env node
// 假的 OpenClaw Gateway + Control UI，只供離線測試使用（只用 Node 內建模組）。
//
// 用法：
//   node fake_gateway.mjs --port <埠> --token-file <檔> --state-dir <目錄>
//        [--mode <情境[,情境...]>] [--model-url <http://127.0.0.1:埠>] [--model <名稱>]
//
// 只綁 127.0.0.1。頁面的角色、名稱與巢狀結構依 ACPX 實驗的頁面結構快照製作。
// 每次狀態改變，送出位置的按鈕都會整個換成新的 DOM 節點（模擬重新渲染）。
//
// --mode 可用逗號串接多個旗標；未指定時為正常情境。旗標如下：
//   slow-connect        連線驗證後 3 秒才顯示「已連線」
//   never-connect       永遠不顯示「已連線」（顯示「連線中…」）
//   pairing             要求裝置配對：顯示「等待裝置配對」，不顯示「已連線」，也不寫配對通過的紀錄
//   spawn-silent        收到 spawn 指令後不回覆
//   spawn-error         spawn 回覆是錯誤訊息
//   slow-spawn          spawn 回覆延遲 3 秒
//   stale-complete      spawn 的回覆帶有「已完成」status；本次任務回合永遠不完成
//   user-only           任務只有 user 訊息出現，之後沒有任何 Assistant 訊息，回合不完成
//   turn-timeout        任務出現 Assistant 訊息（處理中），但永遠沒有完成狀態
//   ui-miss-reply       模型完成並照常寫出 jsonl、狀態與紀錄，但頁面不顯示 Assistant 回覆
//   complete-before-user  任務送出後，把完成狀態掛在本次 user 訊息「之前」的 Assistant 訊息（spawn 回覆）上；
//                       本次回合本身不完成
//   no-accept           spawn 正常；任務送出按下後被忽略（輸入框不清空、也沒有新訊息）
//   stop-visible        一開始送出位置就是「停止產生」（有回合在進行的樣子）
//   stop-after-spawn    spawn 完成後，送出位置變成「停止產生」
//   no-session-ids      回覆沒有 Session ids 段落
//   record-mismatch     Session ids 段落的 record id 與 spawn 的 key 不同
//   segments            回覆分段出現：完成狀態先出現，之後每 300 毫秒再補一段文字，共 3 次
//   leak-token          頁面把 token 顯示出來
//   slow                回合需 60 秒（供 TERM／INT／強制終止測試）
//   reject-token        一律拒絕 token（頁面顯示驗證失敗）
//   churn               送出位置的按鈕每 20 毫秒就整個重新渲染一次（壓力情境）
//   chat-late           顯示「已連線」時聊天區與輸入框都不存在（<main> 內該區塊整個隱藏）；3 秒後才出現
//   chat-late-locale    顯示「已連線」時聊天區已存在，但名稱是英文（log「Chat」、輸入框「Chat composer」）；3 秒後才變成「聊天」「對話輸入框」
//   chat-never          顯示「已連線」，但聊天區與輸入框永遠不出現
//   chat-multi          顯示「已連線」，頁面上永遠有兩個 role=log、名稱「聊天」的元素
//   send-late           輸入框從空變成有文字後，送出按鈕維持 disabled（名稱同沒有輸入時）3 秒才變成可按；每次從空變成有文字都重新計 3 秒
//   input-late          聊天區出現（顯示「已連線」）後，輸入框先是 disabled，3 秒後才可輸入
//   input-stuck         spawn 階段（聊天區還沒有 spawn 回覆）輸入框一直是 disabled，永遠不可填
//   input-stuck-task    task 階段（聊天區已出現 spawn 回覆之後）輸入框一直是 disabled，永遠不可填
//   send-stuck          spawn 階段，送出按鈕一直是 disabled（有沒有文字都一樣），永遠不可按
//   send-stuck-task     task 階段（spawn 回覆出現之後），送出按鈕一直是 disabled，永遠不可按
//   drop-first-user     第一則使用者訊息送出後，先維持「使用者訊息可見＋處理中」約 1.5 秒，然後在同一次版本更新中
//                       加入該訊息的回覆、並把這則使用者訊息從訊息清單移除（模擬回覆後重新載入歷史）；第二則之後不受影響
//   （以下為診斷程式 b2_diag_probe.mjs 的測試新增；只在指定時生效，不改變上面各旗標的行為）
//   diag-replies        一般文字（尚未建立工作階段時）與 /acp doctor 會有回覆：回合進行 1.2 秒（送出位置顯示「停止產生」），之後加入一則 Assistant 回覆（「收到。」／doctor 結果）
//   log-flicker         每則 Assistant 訊息加入後 1 秒，把聊天區（role=log）整個從頁面移除，1.5 秒後放回（模擬讀取失敗：這段時間 getByRole('log') 數量是 0）
//   rerender-after-reply  每則 Assistant 訊息加入後 1 秒，把聊天區整個換成新的 DOM 節點並重新渲染一次（模擬重新載入歷史）
//   draft-while-busy    回合進行中，輸入框出現殘留文字，所以送出位置顯示「傳送訊息」而不是「停止產生」（模擬 canAbort && !hasSendableContent() 的情況）；
//                       回合結束後殘留文字不會消失
//   stop-flicker        每則 Assistant 訊息加入後 2 秒，送出位置顯示「停止產生」1.5 秒，再恢復
//   spawn-double        spawn 指令會連續出現 2 則「Spawned ACP session」回覆（不同 key）
//   live-echo-user      spawn 指令被接受（輸入框清空），但使用者訊息不加入聊天區訊息，只把該文字放進聊天區內的通報區
//                       （role=status、aria-live=polite），而且不回覆
//   drop-first-user-unless-init  若未先呼叫 POST /api/sessions.create 初始化 agent:probe:main，行為等同 drop-first-user；
//                                初始化後則正常保留第一則使用者訊息
//   session-create-fail POST /api/sessions.create 回傳失敗 error
//   close-deny          收到 /acp close 時回傳 "This /acp action requires operator.admin on the internal channel."，不寫 acp_closed
//   close-silent        收到 /acp close 時不回覆，也不寫 acp_closed
//
// 頁面的聊天區根元素與真實 Control UI 一致：role=log、aria-live=off、aria-relevant=additions；
// 內部第一個子元素是通報區（role=status、aria-atomic=true、aria-live=polite）。
//
// 供測試用的額外介面：
//   GET  /__test/state     回 JSON：收到的訊息、停止按鈕次數、送出按鈕 click 次數（send_clicks）、按鈕重新渲染紀錄等
//   POST /__test/preload   {text}：在聊天區預先放一則 Assistant 訊息（供「聊天區已有本次代碼」情境，因為代碼只有測試端知道）
//   POST /api/sessions.create  模擬官方 gateway call sessions.create 初始化主工作階段（須帶 x-token 或 Bearer token）

import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) throw new Error(`未知參數 ${a}`);
    const k = a.slice(2);
    const v = argv[++i];
    if (v === undefined) throw new Error(`參數 ${a} 缺少值`);
    out[k] = v;
  }
  return out;
}

let args;
try {
  args = parseArgs(process.argv.slice(2));
  for (const k of ['port', 'token-file', 'state-dir']) if (!args[k]) throw new Error(`缺少 --${k}`);
} catch (e) {
  process.stderr.write(`fake_gateway: ${e.message}\n`);
  process.exit(64);
}

const KNOWN_FLAGS = new Set(['slow-connect', 'never-connect', 'pairing', 'spawn-silent', 'spawn-error', 'slow-spawn',
  'stale-complete', 'user-only', 'turn-timeout', 'ui-miss-reply', 'complete-before-user', 'no-accept', 'stop-visible',
  'stop-after-spawn', 'no-session-ids', 'record-mismatch', 'segments', 'leak-token', 'slow', 'reject-token', 'churn',
  'chat-late', 'chat-late-locale', 'chat-never', 'chat-multi', 'send-late', 'input-late',
  'input-stuck', 'input-stuck-task', 'send-stuck', 'send-stuck-task', 'drop-first-user', 'drop-first-user-unless-init',
  'session-create-fail', 'live-echo-user', 'diag-replies', 'log-flicker', 'rerender-after-reply', 'draft-while-busy',
  'stop-flicker', 'spawn-double', 'markdown-user', 'dup-task-user', 'drop-task-user', 'q4-reply', 'close-deny', 'close-silent']);
const flags = new Set((args.mode || '').split(',').map((s) => s.trim()).filter(Boolean));
for (const f of flags) {
  if (!KNOWN_FLAGS.has(f)) {
    process.stderr.write(`fake_gateway: 未知情境 ${f}\n`);
    process.exit(64);
  }
}

// 輸入框／送出按鈕一直不可用（依階段）：傳給頁面的字串，例如 input:spawn,send:task
const STUCK = [['input-stuck', 'input:spawn'], ['input-stuck-task', 'input:task'], ['send-stuck', 'send:spawn'], ['send-stuck-task', 'send:task']]
  .filter(([f]) => flags.has(f)).map(([, v]) => v).join(',');

// 聊天區載入行為（最多一個；與其他旗標可併用）
const CHAT_MODE = ['chat-late-locale', 'chat-late', 'chat-never', 'chat-multi'].map((f) => (flags.has(f) ? f.slice(5) : '')).find(Boolean) || '';

const TOKEN = fs.readFileSync(args['token-file'], 'utf8').trim();
const STATE_DIR = path.resolve(args['state-dir']);
const MODEL_URL = args['model-url'] || '';
const MODEL = args.model || 'fake-model';
const PROJECT_DIR = path.join(STATE_DIR, 'home', '.claude', 'projects', '-tmp-lab-work');
fs.mkdirSync(PROJECT_DIR, { recursive: true });
const LOG_FILE = path.join(STATE_DIR, 'gateway.log');
const STATE_FILE = path.join(STATE_DIR, 'gateway-state.json');

// ---------- 狀態 ----------
const uuid = () => crypto.randomUUID();
const now = () => new Date().toISOString();
const chat = { version: 1, messages: [], busy: flags.has('stop-visible'), turnStartedAt: null, liveEcho: '', flickerSeq: 0, rerenderSeq: 0 };
let firstUserHandled = false;
let mainSessionInitialized = false;
const initializedKeys = new Set();
const gw = { sessions: [] };
const testState = {
  mode: [...flags],
  received: [],
  sessions_created: [],
  stop_clicks: 0,
  send_clicks: 0, // 頁面回報的送出按鈕 click 次數（不含停止按鈕；disabled 的按鈕不會產生 click）
  connects: [],
  auth_failures: 0,
  button_render_count: 0,
  button_renders: [],
  model_requests: 0,
  model_errors: [],
  turns_completed: 0,
};
let msgSeq = 0;
const timers = new Set();
const later = (ms, fn) => { const t = setTimeout(() => { timers.delete(t); fn(); }, ms); timers.add(t); };

function bump() { chat.version++; }
function addMessage(m) {
  m.id = ++msgSeq; chat.messages.push(m);
  if (m.role === 'assistant') onAssistantAdded();
  bump(); return m;
}
// 診斷旗標：每則 Assistant 訊息加入後觸發（旗標沒開時什麼都不做）
function onAssistantAdded() {
  if (flags.has('log-flicker')) chat.flickerSeq++;
  if (flags.has('rerender-after-reply')) chat.rerenderSeq++;
  if (flags.has('stop-flicker')) later(2000, () => { chat.busy = true; bump(); later(1500, () => { chat.busy = false; bump(); }); });
}
function writeGwState() {
  fs.writeFileSync(STATE_FILE, JSON.stringify(gw));
}
function gwLog(line) { fs.appendFileSync(LOG_FILE, `${now()} ${line}\n`); }
writeGwState();

// ---------- 業務邏輯 ----------
function currentSession() { return gw.sessions[gw.sessions.length - 1]; }

function handleSend(text) {
  testState.received.push({ text, at: now() });
  if (flags.has('no-accept') && gw.sessions.length > 0) return; // 完全忽略
  if (flags.has('live-echo-user')) { chat.liveEcho = text; bump(); return; } // 只進通報區，不進訊息清單，也不回覆
  const shouldDropFirstUser = flags.has('drop-first-user')
    || (flags.has('drop-first-user-unless-init') && !(mainSessionInitialized && initializedKeys.has('agent:probe:main')));
  if (shouldDropFirstUser && !firstUserHandled) {
    firstUserHandled = true;
    const um = addMessage({ role: 'user', text });
    chat.busy = true; bump();
    later(1500, () => {
      if (text.trim() === '/acp spawn claude --bind here') doSpawn(); else doTask(text);
      chat.messages = chat.messages.filter((m) => m !== um);
      chat.busy = false;
      bump();
    });
    return;
  }
  const trimmed = text.trim();
  if (flags.has('drop-task-user') && currentSession() && trimmed !== '/acp spawn claude --bind here' && trimmed !== '/acp close') {
    const um = addMessage({ role: 'user', text });
    chat.busy = true; bump();
    later(1500, () => {
      doTask(text);
      chat.messages = chat.messages.filter((m) => m !== um);
      chat.busy = false;
      bump();
    });
    return;
  }
  addMessage({ role: 'user', text });
  if (flags.has('dup-task-user') && currentSession() && trimmed !== '/acp spawn claude --bind here' && trimmed !== '/acp close') {
    addMessage({ role: 'user', text });
  }
  if (trimmed === '/acp spawn claude --bind here') return doSpawn();
  if (trimmed === '/acp close') return doClose();
  if (flags.has('diag-replies') && (trimmed === '/acp doctor' || !currentSession())) return doDiagReply(text);
  if (!currentSession()) {
    addMessage({ role: 'assistant', kind: 'plain', text: '尚未建立工作階段。' });
    return;
  }
  doTask(text);
}

function doSpawn() {
  if (flags.has('spawn-silent')) return;
  const emit = () => {
    if (flags.has('spawn-error')) {
      addMessage({ role: 'assistant', kind: 'plain', text: '❌ ACP spawn failed: backend unavailable.' });
      return;
    }
    for (let i = 0; i < (flags.has('spawn-double') ? 2 : 1); i++) {
      const key = `agent:probe:acp:${uuid()}`;
      const acpxId = uuid();
      gw.sessions.push({ key, acpx_session_id: acpxId, turns: [] });
      writeGwState();
      addMessage({ role: 'assistant', kind: 'spawn', key, completed: flags.has('stale-complete') ? '已完成，耗時 3 秒' : null });
    }
    if (flags.has('stop-after-spawn')) { chat.busy = true; bump(); }
  };
  if (flags.has('slow-spawn')) later(3000, emit); else emit();
}

function doClose() {
  if (flags.has('close-silent')) return;
  if (flags.has('close-deny')) {
    gwLog('[gateway] /acp close denied mode=close-deny');
    addMessage({ role: 'assistant', kind: 'plain', text: 'This /acp action requires operator.admin on the internal channel.' });
    return;
  }
  const sess = currentSession();
  const key = sess ? sess.key : `agent:probe:acp:${uuid()}`;
  fs.writeFileSync(path.join(STATE_DIR, 'acp_closed'), `${key}\n`);
  gwLog(`[gateway] /acp close ok key=${key}`);
  addMessage({ role: 'assistant', kind: 'plain', text: `✅ Closed ACP session ${key}. Removed 1 binding.` });
}

// diag-replies：一般文字與 /acp doctor 的回覆（回合進行 1.2 秒）
function doDiagReply(text) {
  chat.busy = true;
  bump();
  later(1200, () => {
    chat.busy = false;
    addMessage({ role: 'assistant', kind: 'plain', text: text.trim() === '/acp doctor' ? 'ACP doctor：backend acpx 正常。' : '收到。' });
  });
}

function builtinReply(task) {
  if (flags.has('q4-reply')) {
    return [
      '## 需求摘要',
      '青禾設計行政組目前以紙本登記三間會議室，希望建立一套簡單的電腦會議室預約工具並查看每月使用率。',
      '',
      '## 功能需求',
      '- 同仁可在電腦查看三間會議室當週可用時段並點選預約，填寫會議主題與人數。',
      '- 希望能於開會前十五分鐘自動提醒預約人。',
      '- 開會後十分鐘無人報到即釋出該時段給其他人。',
      '- 行政組可查看每月各間會議室使用率，最好能匯出成試算表。',
      '',
      '## 限制與條件',
      '- 預算有限，希望不要另外購買軟體授權。',
      '- 下個月底前要能先讓行政組試用。',
      '- 主管會議每週一早上固定使用大會議室，該時段不能被別人訂走。',
      '',
      '## 待釐清問題',
      '- 會議報到方式應如何設計與執行？',
      '- 本系統是否需要支援手機端操作與使用？',
    ].join('\n');
  }
  const lines = task.split('\n').slice(1).map((s) => s.trim()).filter(Boolean);
  const code = (task.match(/B2R-[0-9A-Za-z-]+/) || [''])[0];
  const list = lines.map((l) => `- ${l}`).join('\n');
  return (list ? `${list}\n\n` : '') + code;
}

async function modelReply(task) {
  if (!MODEL_URL) return builtinReply(task);
  testState.model_requests++;
  try {
    const r = await fetch(`${MODEL_URL}/v1/messages`, {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-api-key': 'ollama', 'anthropic-version': '2023-06-01' },
      body: JSON.stringify({ model: MODEL, max_tokens: 4096, messages: [{ role: 'user', content: task }] }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const j = await r.json();
    return (j.content || []).map((c) => c.text || '').join('');
  } catch (e) {
    testState.model_errors.push(String(e.message || e));
    return null;
  }
}

function writeTranscript(sess, task, reply) {
  const sid = sess.acpx_session_id;
  const ts = () => now();
  const base = { isSidechain: false, userType: 'external', entrypoint: 'sdk-cli', cwd: '/tmp/lab/work', sessionId: sid, version: '2.1.0', gitBranch: 'HEAD' };
  const userUuid = uuid();
  const msgId = `msg_${crypto.randomBytes(12).toString('hex')}`;
  const aUuid1 = uuid();
  const aUuid2 = uuid();
  const rows = [
    { type: 'queue-operation', operation: 'enqueue', timestamp: ts(), sessionId: sid },
    { type: 'queue-operation', operation: 'dequeue', timestamp: ts(), sessionId: sid },
    { parentUuid: null, ...base, promptId: uuid(), type: 'user', message: { role: 'user', content: [{ type: 'text', text: task }] }, uuid: userUuid, timestamp: ts() },
    { parentUuid: userUuid, ...base, attachment: { type: 'env_snapshot', snapshot: { workingDirectory: '/tmp/lab/work', platform: 'linux' } }, type: 'attachment', uuid: uuid(), timestamp: ts() },
    // 刻意的干擾：type 不是 user，但內容含任務文字
    { type: 'api-request-blob', sessionId: sid, hash: crypto.randomBytes(32).toString('hex'), message: { role: 'user', content: [{ type: 'text', text: 'system reminder' }, { type: 'text', text: task }] } },
    { parentUuid: userUuid, ...base, message: { id: msgId, type: 'message', role: 'assistant', model: MODEL, content: [{ type: 'thinking', thinking: '(fake)', signature: 'fake' }], stop_reason: null }, type: 'assistant', uuid: aUuid1, timestamp: ts() },
    { parentUuid: aUuid1, ...base, message: { id: msgId, type: 'message', role: 'assistant', model: MODEL, content: [{ type: 'text', text: reply }], stop_reason: 'end_turn' }, type: 'assistant', uuid: aUuid2, timestamp: ts() },
    { type: 'last-prompt', lastPrompt: task.slice(0, 80), leafUuid: aUuid2, sessionId: sid },
  ];
  fs.writeFileSync(path.join(PROJECT_DIR, `${sid}.jsonl`), rows.map((r) => JSON.stringify(r)).join('\n') + '\n');
}

async function doTask(task) {
  const sess = currentSession();
  chat.busy = true;
  chat.turnStartedAt = Date.now();
  bump();

  if (flags.has('user-only') || flags.has('stale-complete')) return;
  if (flags.has('complete-before-user')) {
    later(500, () => {
      const spawnMsg = chat.messages.find((m) => m.kind === 'spawn');
      if (spawnMsg) { spawnMsg.completed = '已完成，耗時 2 秒'; bump(); }
    });
    return;
  }
  if (flags.has('turn-timeout')) {
    addMessage({ role: 'assistant', kind: 'partial', text: '正在處理…' });
    return;
  }
  const wait = flags.has('slow') ? 60000 : 1200;
  later(wait, async () => {
    const reply = await modelReply(task);
    if (reply === null) {
      chat.busy = false;
      addMessage({ role: 'assistant', kind: 'plain', text: '❌ 模型請求失敗。' });
      return;
    }
    writeTranscript(sess, task, reply);
    sess.turns.push({ user_text: task, reply_text: reply, completed: true });
    writeGwState();
    gwLog(`[auto-reply/reply-timing] reply hot path timings channel=webchat messageId=${uuid()} sessionKey=agent:probe:main outcome=completed reason=acp_dispatch`);
    testState.turns_completed++;
    const secs = Math.max(1, Math.round((Date.now() - chat.turnStartedAt) / 1000));
    chat.busy = false;
    if (flags.has('ui-miss-reply')) { bump(); return; }
    const recordId = flags.has('record-mismatch') ? `agent:probe:acp:${uuid()}` : sess.key;
    const ids = flags.has('no-session-ids') ? null : { acpx: sess.acpx_session_id, record: recordId };
    if (flags.has('segments')) {
      const parts = [reply.slice(0, Math.ceil(reply.length / 2)), '', '', ''];
      const rest = reply.slice(parts[0].length);
      const n = 3; const size = Math.ceil(rest.length / n);
      for (let i = 0; i < n; i++) parts[i + 1] = rest.slice(i * size, (i + 1) * size);
      const m = addMessage({ role: 'assistant', kind: 'reply', text: parts[0], ids: null, completed: `已完成，耗時 ${secs} 秒` });
      let acc = parts[0];
      for (let i = 1; i <= n; i++) {
        later(300 * i, () => {
          acc += parts[i];
          m.text = acc;
          if (i === n) m.ids = ids;
          bump();
        });
      }
      return;
    }
    addMessage({ role: 'assistant', kind: 'reply', text: reply, ids, completed: `已完成，耗時 ${secs} 秒` });
  });
}

// ---------- 頁面 ----------
const PAGE = `<!doctype html>
<html lang="zh-TW"><head><meta charset="utf-8"><title>OpenClaw Control (fake)</title></head>
<body>
<a href="#control-ui-main">跳至主要內容</a>
<aside>
  <nav aria-label="頁面">
    <button type="button">Assistant · 代理程式選單</button>
    <a href="/new?agent=probe">新增對話</a>
    <div><button type="button">頁面</button><button type="button" aria-pressed="true">工作階段</button><button type="button">使用者</button></div>
    <button type="button">命令選擇區</button>
  </nav>
</aside>
<p><strong>Gateway 設定為唯讀。</strong> 若要進行變更，請更新此 Gateway 的設定檔或部署設定。</p>
<main id="control-ui-main">
  <div>
    <div role="group" aria-label="Main Session"><div><div aria-label="Main Session"></div><button type="button">Main Session 的操作</button></div><button type="button">詳細資訊</button></div>
    <button type="button">面板</button>
    <section aria-label="聊天" id="chat-region"__CHAT_HIDDEN__>
      <div>
        <a href="#cl-1">跳至訊息輸入區</a>
        <div role="log" aria-live="off" aria-relevant="additions" aria-label="聊天" id="log"><div role="status" aria-atomic="true" aria-live="polite" id="live"></div><div id="msgs"></div></div>
        <div id="composer-wrap">
          <div role="status"></div>
          <div>
            <textarea id="input" aria-label="對話輸入框" placeholder="傳送訊息給 Assistant" rows="3"></textarea>
            <div aria-hidden="true">傳送訊息給 Assistant</div>
            <div role="status"></div><div role="status"></div><div role="status" id="busy-status"></div>
          </div>
          <div>
            <div><button type="button">新增附件</button><button type="button">執行權限: 預設</button></div>
            <div>
              <div title="聊天模型: fake · 僅限聊天. 選取模型只會變更此工作階段的設定.">fake</div>
              <div>
                <div><button type="button">開始語音輸入</button><div style="display:none"><button type="button">麥克風輸入</button></div></div>
                <span id="send-slot"></span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>
  </div>
</main>
<div role="status" id="conn">連線中…</div>
<div id="leak"></div>
<script>
(function () {
  var token = new URLSearchParams(location.hash.slice(1)).get('token') || '';
  try { history.replaceState(null, '', location.pathname + location.search); } catch (e) {}
  var HELD = {}; // log-flicker：聊天區暫時移出頁面時，仍要能取得它內部的元素
  var $ = function (id) { return document.getElementById(id) || HELD[id] || null; };
  var input = $('input');
  var CHAT_MODE = '__CHAT_MODE__';
  if (CHAT_MODE === 'late-locale') { $('log').setAttribute('aria-label', 'Chat'); input.setAttribute('aria-label', 'Chat composer'); }
  if (CHAT_MODE === 'multi') { var log2 = document.createElement('div'); log2.setAttribute('role', 'log'); log2.setAttribute('aria-label', '聊天'); $('log').parentNode.appendChild(log2); }
  var version = 0, busy = false, connected = false, churn = false;
  var DRAFT = '__DRAFT__' === '1';
  var MD_USER = '__MD_USER__' === '1';
  var flickerSeen = 0, rerenderSeen = 0, lastState = null;
  var SEND_LATE = '__SEND_LATE__' === '1', INPUT_LATE = '__INPUT_LATE__' === '1';
  // STUCK：逗號分隔的「種類:階段」，例如 input:spawn,send:task；階段 spawn＝聊天區還沒有 spawn 回覆、task＝已經有
  var STUCK = '__STUCK__', phase = 'spawn';
  function stuck(kind) { return STUCK.split(',').indexOf(kind + ':' + phase) >= 0; }
  var hadText = false, readyAt = 0, lateTimer = null;
  function esc(s) { return String(s).replace(/[&<>"]/g, function (c) { return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]; }); }
  function api(path, opts) {
    opts = opts || {};
    opts.headers = Object.assign({ 'content-type': 'application/json', 'x-token': token }, opts.headers || {});
    return fetch(path, opts).then(function (r) { return r.json().then(function (j) { j._status = r.status; return j; }); });
  }
  // 送出位置：每次都建立全新的按鈕節點並取代舊的
  function renderSend() {
    var has = input.value.trim().length > 0;
    if (SEND_LATE) {
      if (has && !hadText) readyAt = Date.now() + 3000;
      hadText = has;
    }
    var waiting = SEND_LATE && has && Date.now() < readyAt;
    if (stuck('input')) input.disabled = true;
    if (waiting && !lateTimer) lateTimer = setTimeout(function () { lateTimer = null; renderSend(); }, readyAt - Date.now() + 20);
    var b = document.createElement('button');
    b.type = 'button';
    if (busy && !(DRAFT && has)) { b.textContent = '停止產生'; b.setAttribute('data-kind', 'stop'); b.onclick = function () { api('/api/stop', { method: 'POST', body: '{}' }); }; }
    else if (!has || waiting || stuck('send')) { b.textContent = '請輸入要傳送的訊息。'; b.disabled = true; }
    else { b.textContent = '傳送訊息'; b.onclick = send; }
    var slot = $('send-slot');
    slot.replaceChildren(b);
    if (!churn) fetch('/__test/render', { method: 'POST', body: JSON.stringify({ name: b.textContent, disabled: !!b.disabled }), keepalive: true }).catch(function () {});
  }
  function send() {
    var text = input.value;
    if (!text.trim()) return;
    api('/api/send', { method: 'POST', body: JSON.stringify({ text: text }) }).then(function (j) {
      if (j.accepted) { input.value = ''; renderSend(); }
    });
  }
  input.addEventListener('input', renderSend);
  // 回報送出按鈕的每次 click 給假 Gateway（捕獲階段，不改變頁面行為）
  document.addEventListener('click', function (e) {
    var b = e.target && e.target.closest ? e.target.closest('#send-slot button') : null;
    if (b && b.getAttribute('data-kind') !== 'stop') fetch('/__test/click', { method: 'POST', body: '{}', keepalive: true }).catch(function () {});
  }, true);
  function mdToHtml(text) {
    var out = [], list = null;
    text.split('\\n').forEach(function (line) {
      if (/^- /.test(line)) { if (!list) { list = []; out.push(list); } list.push(line.slice(2)); }
      else { list = null; if (line.trim()) out.push(line); }
    });
    return out.map(function (x) {
      return Array.isArray(x) ? '<ul>' + x.map(function (i) { return '<li>' + esc(i) + '</li>'; }).join('') + '</ul>' : '<p>' + esc(x) + '</p>';
    }).join('');
  }
  function userMdToHtml(text) {
    var out = [], ul = null, ol = null;
    text.split('\\n').forEach(function (line) {
      if (/^#{1,6} /.test(line)) { ul = null; ol = null; var m = line.match(/^(#{1,6}) (.*)$/); out.push('<h' + m[1].length + '>' + esc(m[2]) + '</h' + m[1].length + '>'); }
      else if (/^\\d+[.)] /.test(line)) { ul = null; if (!ol) { ol = []; out.push({ t: 'ol', items: ol }); } ol.push(line.replace(/^\\d+[.)] /, '')); }
      else if (/^- /.test(line)) { ol = null; if (!ul) { ul = []; out.push({ t: 'ul', items: ul }); } ul.push(line.slice(2)); }
      else { ul = null; ol = null; if (line.trim()) out.push('<p>' + esc(line) + '</p>'); }
    });
    return '<div class="chat-text" dir="ltr">' + out.map(function (x) {
      if (typeof x === 'string') return x;
      return '<' + x.t + '>' + x.items.map(function (i) { return '<li>' + esc(i) + '</li>'; }).join('') + '</' + x.t + '>';
    }).join('') + '</div>';
  }
  var META = '<div><div><div>Assistant</div><div><time>剛剛</time></div></div><div><button type="button">回覆訊息</button><button type="button">複製為 markdown</button><button type="button">新增表情反應</button></div></div>';
  function link(key) { return '<a href="/chat/probe/acp/' + esc(key.split(':').pop()) + '">' + esc(key) + '</a>'; }
  function renderMsg(m) {
    var A = '<div role="img" aria-label="Assistant">A</div>';
    if (m.role === 'user') return '<div><div>' + (MD_USER ? userMdToHtml(m.text) : '<p>' + esc(m.text) + '</p>') + '<div role="img" aria-label="gateway-owner">G</div></div></div>';
    if (m.kind === 'spawn') {
      var st = m.completed ? '<div role="status"><span>' + esc(m.completed) + '</span></div>' : '';
      return '<div>' + A + '<div><p>✅ Spawned ACP session ' + link(m.key) + ' (persistent, backend acpx). Bound this conversation to ' + link(m.key) + '.</p>' + st + '</div>' + META + '</div>';
    }
    if (m.kind === 'reply') {
      var ids = m.ids ? '<p>⚙️ Session ids resolved. acpx session id: ' + esc(m.ids.acpx) + ' acpx record id: ' + link(m.ids.record) + '</p>' : '';
      var idsRaw = m.ids ? '\\n\\n⚙️ Session ids resolved. acpx session id: ' + m.ids.acpx + ' acpx record id: ' + m.ids.record : '';
      var st2 = m.completed ? '<div role="status"><div>' + esc(m.completed) + '</div></div>' : '';
      return '<div>' + A + '<div><div><div data-message-text="' + esc(m.text + idsRaw) + '">' + mdToHtml(m.text) + ids + '</div>' + st2 + '</div></div>' + META + '</div>';
    }
    return '<div>' + A + '<div><p>' + esc(m.text) + '</p></div>' + META + '</div>';
  }
  function renderChat(s) {
    busy = s.busy;
    phase = s.messages.some(function (m) { return m.kind === 'spawn'; }) ? 'task' : 'spawn';
    var proc = busy ? '<div role="status"><div>處理中…</div> 3 秒</div>' : '';
    $('msgs').innerHTML = '<div><div>' + s.messages.map(renderMsg).join('') + proc + '</div></div>';
    var last = s.messages[s.messages.length - 1];
    $('live').textContent = s.live_echo ? s.live_echo : last && last.kind === 'reply' && last.completed ? (last.text + (last.ids ? ' ⚙️ Session ids resolved. acpx session id: ' + last.ids.acpx + ' acpx record id: ' + last.ids.record : '')) : '';
    $('busy-status').textContent = busy ? 'Assistant 正在處理...' : '';
    if (DRAFT && busy && !input.value) input.value = '（殘留草稿）';
    renderSend();
    if (s.flicker_seq > flickerSeen) { flickerSeen = s.flicker_seq; flickerLog(); }
    if (s.rerender_seq > rerenderSeen) { rerenderSeen = s.rerender_seq; setTimeout(rerenderAll, 1000); }
    lastState = s;
  }
  // log-flicker：1 秒後把聊天區整個移出頁面，1.5 秒後放回
  function flickerLog() {
    setTimeout(function () {
      var l = $('log'); if (!l || !l.parentNode) return;
      HELD = { log: l, msgs: $('msgs'), live: $('live') };
      var parent = l.parentNode, next = l.nextSibling;
      l.remove();
      setTimeout(function () { parent.insertBefore(l, next); HELD = {}; }, 1500);
    }, 1000);
  }
  // rerender-after-reply：聊天區換成新的 DOM 節點（複製後取代），再以最新狀態重新渲染
  function rerenderAll() {
    var old = $('log'); if (!old || !old.parentNode || !lastState) return;
    var neu = old.cloneNode(true);
    old.replaceWith(neu);
    renderChat(lastState);
  }
  function poll() {
    api('/api/chat?since=' + version).then(function (s) {
      if (s._status === 200 && s.version !== version) { version = s.version; renderChat(s); }
    }).catch(function () {}).then(function () { setTimeout(poll, 100); });
  }
  function setConn(t) { $('conn').textContent = t; }
  function start() {
    renderSend();
    api('/api/connect', { method: 'POST', body: '{}' }).then(function (j) {
      if (j._status === 401) return setConn('驗證失敗');
      if (j.pairing) return setConn('等待裝置配對');
      if (j.never) return setConn('連線中…');
      var ok = function () {
        connected = true; setConn('已連線');
        if (INPUT_LATE) { input.disabled = true; setTimeout(function () { input.disabled = false; }, 3000); }
        if (j.churn) { churn = true; setInterval(renderSend, 20); }
        if (j.leak) $('leak').textContent = 'debug token=' + token;
        if (CHAT_MODE === 'late') setTimeout(function () { $('chat-region').hidden = false; }, 3000);
        if (CHAT_MODE === 'late-locale') setTimeout(function () { $('log').setAttribute('aria-label', '聊天'); input.setAttribute('aria-label', '對話輸入框'); }, 3000);
        poll();
      };
      if (j.delay_ms) setTimeout(ok, j.delay_ms); else ok();
    }).catch(function () { setConn('連線失敗'); });
  }
  start();
})();
</script>
</body></html>`;

// ---------- HTTP ----------
function readBody(req) {
  return new Promise((resolve) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => { try { resolve(JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}')); } catch { resolve({}); } });
  });
}
function sendJson(res, code, obj) {
  res.writeHead(code, { 'content-type': 'application/json; charset=utf-8', 'cache-control': 'no-store' });
  res.end(JSON.stringify(obj));
}
function tokenOk(req) {
  if (flags.has('reject-token')) return false;
  let t = req.headers['x-token'] || '';
  if (!t && typeof req.headers.authorization === 'string' && /^Bearer\s+/i.test(req.headers.authorization)) {
    t = req.headers.authorization.replace(/^Bearer\s+/i, '').trim();
  }
  const a = Buffer.from(String(t)); const b = Buffer.from(TOKEN);
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  try {
    if (req.method === 'GET' && url.pathname === '/') {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store' });
      return res.end(PAGE.replace('__CHAT_MODE__', () => CHAT_MODE).replace('__SEND_LATE__', () => (flags.has('send-late') ? '1' : '0')).replace('__INPUT_LATE__', () => (flags.has('input-late') ? '1' : '0')).replace('__STUCK__', () => STUCK).replace('__DRAFT__', () => (flags.has('draft-while-busy') ? '1' : '0')).replace('__MD_USER__', () => (flags.has('markdown-user') ? '1' : '0')).replace('__CHAT_HIDDEN__', () => (CHAT_MODE === 'late' || CHAT_MODE === 'never' ? ' hidden' : '')));
    }
    if (url.pathname === '/__test/state') return sendJson(res, 200, { ...testState, busy: chat.busy, messages: chat.messages.length, mainSessionInitialized, initialized_keys: [...initializedKeys], sessions: gw.sessions.map((s) => ({ key: s.key, acpx_session_id: s.acpx_session_id })) });
    if (url.pathname === '/__test/click' && req.method === 'POST') {
      testState.send_clicks++;
      return sendJson(res, 200, {});
    }
    if (url.pathname === '/__test/render' && req.method === 'POST') {
      const b = await readBody(req);
      testState.button_render_count++;
      const last = testState.button_renders[testState.button_renders.length - 1];
      if (!last || last.name !== b.name || last.disabled !== b.disabled) testState.button_renders.push({ name: b.name, disabled: b.disabled });
      return sendJson(res, 200, {});
    }
    if (url.pathname === '/__test/preload' && req.method === 'POST') {
      const b = await readBody(req);
      const role = b && b.role === 'user' ? 'user' : 'assistant';
      addMessage(role === 'user' ? { role: 'user', text: String(b.text || '') } : { role: 'assistant', kind: 'plain', text: String(b.text || '') });
      return sendJson(res, 200, { ok: true });
    }
    if (url.pathname.startsWith('/api/')) {
      if (!tokenOk(req)) { testState.auth_failures++; return sendJson(res, 401, { error: 'unauthorized' }); }
      if (url.pathname === '/api/connect' && req.method === 'POST') {
        if (flags.has('pairing')) return sendJson(res, 200, { pairing: true });
        if (flags.has('never-connect')) return sendJson(res, 200, { never: true });
        const device = crypto.randomBytes(8).toString('hex');
        testState.connects.push({ device, at: now() });
        gwLog(`[gateway] device pairing auto-approved device=${device} role=operator`);
        return sendJson(res, 200, { ok: true, delay_ms: flags.has('slow-connect') ? 3000 : 0, leak: flags.has('leak-token'), churn: flags.has('churn') });
      }
      if (url.pathname === '/api/chat') return sendJson(res, 200, { version: chat.version, busy: chat.busy, messages: chat.messages, live_echo: chat.liveEcho, flicker_seq: chat.flickerSeq, rerender_seq: chat.rerenderSeq });
      if (url.pathname === '/api/send' && req.method === 'POST') {
        const b = await readBody(req);
        if (chat.busy) return sendJson(res, 200, { accepted: false, reason: 'busy' });
        const before = chat.messages.length;
        const echoBefore = chat.liveEcho;
        handleSend(String(b.text || ''));
        return sendJson(res, 200, { accepted: chat.messages.length > before || chat.liveEcho !== echoBefore });
      }
      if (url.pathname === '/api/stop' && req.method === 'POST') {
        testState.stop_clicks++;
        return sendJson(res, 200, { ok: true });
      }
      if (url.pathname === '/api/sessions.create' && req.method === 'POST') {
        const b = await readBody(req);
        const rawKey = (b && b.params && typeof b.params.key === 'string' && b.params.key)
          || (b && typeof b.key === 'string' && b.key)
          || 'agent:probe:main';
        if (flags.has('session-create-fail')) {
          gwLog(`[gateway] sessions.create rejected key=${rawKey} mode=session-create-fail`);
          return sendJson(res, 500, { ok: false, key: rawKey, error: 'simulated session-create-fail' });
        }
        const sid = uuid();
        const ts = Date.now();
        initializedKeys.add(rawKey);
        if (rawKey === 'agent:probe:main') mainSessionInitialized = true;
        testState.sessions_created.push({ key: rawKey, sessionId: sid, at: now() });
        gw.initialized_keys = [...initializedKeys];
        writeGwState();
        gwLog(`[gateway] sessions.create ok key=${rawKey} sessionId=${sid}`);
        return sendJson(res, 200, {
          ok: true,
          key: rawKey,
          sessionId: sid,
          entry: {
            sessionId: sid,
            lifecycleRevision: uuid(),
            updatedAt: ts,
            sessionRoot: '/tmp/lab/work',
            delivery: { kind: 'none' },
            createdVia: 'operator',
            createdActor: { type: 'human', source: 'profile', id: 'gateway-owner' },
            createdAt: ts,
            skillLibrarySelections: [],
            spawnDepth: 0,
          },
          runStarted: false,
          publicRead: false,
          resolved: { modelProvider: 'labollama', model: MODEL },
        });
      }
    }
    res.writeHead(404); res.end('not found');
  } catch (e) {
    res.writeHead(500); res.end(String(e && e.message));
  }
});

function shutdown() { for (const t of timers) clearTimeout(t); process.exit(0); }
process.on('SIGTERM', shutdown);
process.on('SIGINT', shutdown);

server.listen(Number(args.port), '127.0.0.1', () => {
  process.stdout.write(`fake_gateway listening 127.0.0.1:${args.port}\n`);
});
