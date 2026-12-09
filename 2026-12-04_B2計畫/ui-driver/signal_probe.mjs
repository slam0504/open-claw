#!/usr/bin/env node
// 瀏覽器程式（b2_ui_driver.mjs）的「收到 INT／TERM 後不得再開始送出操作」測試。
//
// 用法：
//   node signal_probe.mjs [--driver <瀏覽器程式路徑>]                                模式一：假 DOM，不啟動瀏覽器（預設）
//   node signal_probe.mjs [--driver <路徑>] --chrome <Chrome 路徑> --work <工作目錄>   模式二：真的無視窗 Chrome＋假 Gateway
// 做法：讀瀏覽器程式的原始碼，用字串標記切出訊號處理、inspectSend、sendMessage（以及 main 的「可能已送出」記錄），
//   放進 vm 的新環境執行；vm 內的 process 是 EventEmitter，用 emit('SIGINT')／emit('SIGTERM') 送訊號。每個案例都用新的 vm 環境。
// 「有沒有按下」一律看按鈕的 click 有沒有真的發生（模式一是假按鈕的計數、模式二是頁面捕獲階段的監聽器與假 Gateway 的紀錄），不看退出碼。
// 標準輸出最後一行是 JSON：{"driver","driver_sha256","mode","cases":[{"id","name","checks":[{"name","ok","detail"}]}]}
// 全部檢查通過退出碼 0，否則 1；切片標記找不到退出碼 2（例外：main 的「可能已送出」那一段找不到時，只讓 S9 不通過，
//   讓第十二版也能跑完其他案例做紅燈對照）。
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import net from 'node:net';
import crypto from 'node:crypto';
import { EventEmitter } from 'node:events';
import { spawn, execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
let driverPath = path.join(HERE, 'b2_ui_driver.mjs');
let chromePath = null;
let workDir = null;
const argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) {
  if (argv[i] === '--driver' && argv[i + 1] !== undefined) driverPath = path.resolve(argv[++i]);
  else if (argv[i] === '--chrome' && argv[i + 1] !== undefined) chromePath = argv[++i];
  else if (argv[i] === '--work' && argv[i + 1] !== undefined) workDir = path.resolve(argv[++i]);
  else { process.stderr.write(`signal_probe: 未知或缺值的參數 ${argv[i]}\n`); process.exit(64); }
}
if (!!chromePath !== !!workDir) { process.stderr.write('signal_probe: --chrome 與 --work 必須一起給\n'); process.exit(64); }
const CHROME_MODE = !!chromePath;
const src = fs.readFileSync(driverPath, 'utf8');
const sha = crypto.createHash('sha256').update(src).digest('hex');

// ---------- 切片（起點含、終點不含；標記找不到就以 2 結束）
const missing = [];
let softMissing = [];
function part(a, b, soft = false) {
  const i = src.indexOf(a);
  if (i < 0) { (soft ? softMissing : missing).push(a); return ''; }
  const j = src.indexOf(b, i + a.length);
  if (j < 0) { (soft ? softMissing : missing).push(b); return ''; }
  return src.slice(i, j);
}
const SIGNAL = part('let abortReject;', '// ---------- 步驟記錄');
const INSPECT = part('function inspectSend(', 'async function sendMessage(');
const SEND = part('async function sendMessage(', '// ---------- 存檔');
const READ = CHROME_MODE ? part('async function readChat(', '// ---------- 送出訊息') : '';
const MAINREC = CHROME_MODE ? '' : part('    // 按下送出的操作已交給瀏覽器、到這裡還沒有收到結果', '    // Chrome 自己寫的 stderr 檔也要遮蔽', true);
if (missing.length) {
  for (const m of missing) process.stderr.write(`signal_probe: 找不到切片標記：${JSON.stringify(m)}\n`);
  process.exit(2);
}

// ---------- 共用工具
class DriverError extends Error {
  constructor(code, step, message) { super(message); this.code = code; this.step = step; }
}
const SPAWN_TEXT = '/acp spawn claude --bind here';
const TASK_TEXT = '請整理這段文字';
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
function deferred() {
  const d = {};
  d.promise = new Promise((res, rej) => { d.resolve = res; d.reject = rej; });
  d.promise.catch(() => {}); // 沒有人等的閘門被拒絕時不要變成未處理的拒絕
  return d;
}
const SIGS = { INT: { name: 'SIGINT', code: 130 }, TERM: { name: 'SIGTERM', code: 143 } };
const descErr = (e) => (e ? `${e.constructor && e.constructor.name} code=${e.code} step=${e.step} msg=${String(e.message).slice(0, 160)}` : '沒有丟錯');
const isAbort = (e, code) => e instanceof DriverError && e.code === code && e.step === 'signal';

// 建立新的 vm 環境，載入切片；回傳 { env, events, logs, get }
function makeSandbox(extra, extraCode = '') {
  const events = new EventEmitter();
  const logs = [];
  const env = {
    process: events, setTimeout, clearTimeout, Date, DriverError, SPAWN_TEXT,
    getComputedStyle: () => ({ visibility: 'visible', display: 'block' }),
    beginStep: () => ({}), endStep: () => {}, log: (m) => { logs.push(String(m)); },
    ...extra,
  };
  vm.createContext(env);
  vm.runInContext(`${SIGNAL}\n${INSPECT}\n${SEND}\n${extraCode}`, env);
  return { env, events, logs, get: (name) => vm.runInContext(name, env) };
}
function sendArgs(usage, page, rec, extra = {}) {
  return usage === 'spawn'
    ? { page, text: SPAWN_TEXT, step: 'spawn', failCode: 43, acceptS: 15, rec, knownCount: 0, deadline: Date.now() + 120000, ...extra }
    : { page, text: TASK_TEXT, step: 'task', failCode: 44, acceptS: 15, rec, knownCount: 0, deadline: null, ...extra };
}

// ---------- 案例登記
const cases = [];
async function def(id, name, fn) {
  const checks = [];
  const notes = [];
  const ck = (n, ok, detail = '') => checks.push({ name: n, ok: !!ok, detail: String(detail) });
  ck.note = (k, v) => notes.push({ [k]: v });
  try { await fn(ck); } catch (e) { ck('案例本身沒有未預期的例外', false, `${e && e.stack ? e.stack.split('\n').slice(0, 3).join(' | ') : e}`); }
  cases.push({ id, name, checks, notes });
}

// =====================================================================================
// 模式一：假 DOM
// =====================================================================================
// o: { sig: 'INT'|'TERM'|null, usage: 'spawn'|'task', gateAt: null|'fill'|'read1'|'read2'|'value'|'press', preSignal, throwOnRelease }
//   gateAt 的意思：該頁面操作到了這個位置就停住，等測試端放行。
//     fill＝fill 已被呼叫、尚未返回；read1／read2＝第 1／2 次讀送出按鈕（結果已算出、尚未交回）；value＝確認輸入框的值（同上）；
//     press＝按下送出那次 evaluate 已被呼叫、頁面函式尚未執行。
async function runFake(o) {
  const S = { fills: 0, clicks: 0, pressCalls: 0, reads: 0, valueReads: 0, locates: 0 };
  const gate = deferred();
  const reached = deferred();
  const hit = async (name) => { if (o.gateAt === name) { reached.resolve(); await gate.promise; } };
  const input = { value: '', parentElement: null };
  const button = {
    innerText: '傳送訊息', getAttribute: () => null, disabled: false, getBoundingClientRect: () => ({ width: 10, height: 10 }),
    click() { S.clicks++; input.value = ''; },
  };
  input.parentElement = { querySelector: () => button, querySelectorAll: () => [button], parentElement: null };
  const tb = {
    fill: async (text) => { S.fills++; await hit('fill'); input.value = text; },
    evaluate: async (fn, arg) => {
      if (arg && typeof arg === 'object' && 'doPress' in arg) {
        if (arg.doPress) { S.pressCalls++; await hit('press'); return fn(input, arg); }
        S.reads++;
        const r = fn(input, arg);
        await hit(`read${S.reads}`);
        return r;
      }
      S.valueReads++;
      const r = fn(input, arg);
      await hit('value');
      return r;
    },
  };
  const sb = makeSandbox({
    locateTextbox: async () => { S.locates++; return tb; },
    safeReadChat: async () => ({ logCount: 1, matchCount: 0, userSeen: S.clicks > 0 }),
  });
  const rec = { send_dispatch: 'not_dispatched' };
  const sigName = o.sig ? SIGS[o.sig].name : null;
  if (o.preSignal) sb.events.emit(sigName);
  const guard = sb.get('guard');
  const op = sb.env.sendMessage(sendArgs(o.usage, {}, rec));
  const opP = op.then((v) => ({ ok: true, v }), (e) => ({ ok: false, e }));
  const stopP = guard(op).then(() => ({ ok: true }), (e) => ({ ok: false, e }));
  let gateReached = null;
  let atSignal = null;
  let stop = null;
  if (o.gateAt) {
    gateReached = await Promise.race([reached.promise.then(() => true), wait(3000).then(() => false)]);
    if (sigName) { sb.events.emit(sigName); stop = await stopP; atSignal = rec.send_dispatch; }
    if (o.throwOnRelease) gate.reject(new Error('模擬：瀏覽器已關閉（Target closed）')); else gate.resolve();
  }
  const flow = await Promise.race([opP, wait(5000).then(() => ({ timeout: true }))]);
  if (stop === null) stop = await Promise.race([stopP, wait(2000).then(() => ({ timeout: true }))]);
  await wait(100); // 讓放行後可能發生的 click 有機會發生
  return { S, rec, flow, stop, atSignal, gateReached, logs: sb.logs };
}

const noClick = (ck, r) => ck('假按鈕的 click 次數是 0（沒有實際按下送出）', r.S.clicks === 0, `click 次數=${r.S.clicks}`);
const noPress = (ck, r) => ck('按下送出的呼叫（evaluate doPress）是 0 次', r.S.pressCalls === 0, `次數=${r.S.pressCalls}`);
function abortChecks(ck, r, code) {
  ck('閘門有走到（測試設定正確）', r.gateReached !== false, `gateReached=${r.gateReached}`);
  ck(`原流程以 ${code} 的 DriverError 結束（step=signal）`, r.flow && r.flow.ok === false && isAbort(r.flow.e, code), r.flow && r.flow.timeout ? '逾時沒有結束' : descErr(r.flow && r.flow.e));
  ck(`guard 包住的等待以 ${code} 結束`, r.stop && r.stop.ok === false && isAbort(r.stop.e, code), r.stop && r.stop.timeout ? '逾時沒有結束' : descErr(r.stop && r.stop.e));
  ck('send_dispatch 是 not_dispatched', r.rec.send_dispatch === 'not_dispatched', `send_dispatch=${r.rec.send_dispatch}`);
  const n = r.logs.filter((l) => l.includes('沒有開始這個操作')).length;
  ck('log 有一行含「沒有開始這個操作」', n === 1, `行數=${n} logs=${JSON.stringify(r.logs)}`);
}

const COMBOS = [];
for (const sig of ['INT', 'TERM']) for (const usage of ['spawn', 'task']) COMBOS.push({ sig, usage, tag: `${sig}-${usage}`, label: `${sig}／${usage === 'spawn' ? 'spawn 用法（有期限）' : 'task 用法（不給期限）'}` });

if (!CHROME_MODE) {
  for (const c of COMBOS) {
    const code = SIGS[c.sig].code;
    await def(`S1-${c.tag}`, `fill_in_flight：填入途中收到訊號（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, gateAt: 'fill' });
      ck('fill 已被呼叫 1 次', r.S.fills === 1, `次數=${r.S.fills}`);
      noClick(ck, r); noPress(ck, r); abortChecks(ck, r, code);
    });
    await def(`S2-${c.tag}`, `first_read_in_flight：填入前第一次讀按鈕途中收到訊號（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, gateAt: 'read1' });
      ck('fill 0 次', r.S.fills === 0, `次數=${r.S.fills}`);
      noClick(ck, r); noPress(ck, r); abortChecks(ck, r, code);
    });
    await def(`S3-${c.tag}`, `settle_read_in_flight：等按鈕可按的讀取途中收到訊號（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, gateAt: 'read2' });
      ck('fill 剛好 1 次（已填入）', r.S.fills === 1, `次數=${r.S.fills}`);
      noClick(ck, r); noPress(ck, r); abortChecks(ck, r, code);
    });
    await def(`S4-${c.tag}`, `value_check_in_flight：確認輸入框的值途中收到訊號（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, gateAt: 'value' });
      noClick(ck, r); noPress(ck, r); abortChecks(ck, r, code);
    });
    await def(`S5-${c.tag}`, `signal_before_send：進入 sendMessage 之前已收到訊號（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, preSignal: true });
      ck('讀按鈕 0 次、輸入框數值讀取 0 次', r.S.reads === 0 && r.S.valueReads === 0, `讀按鈕=${r.S.reads} 讀值=${r.S.valueReads}`);
      ck('fill 0 次', r.S.fills === 0, `次數=${r.S.fills}`);
      ck('找輸入框 0 次', r.S.locates === 0, `次數=${r.S.locates}`);
      noClick(ck, r); noPress(ck, r); abortChecks(ck, r, code);
    });
    await def(`S6-${c.tag}`, `press_dispatched_then_released：按下已交付、頁面函式尚未執行時收到訊號，之後放行（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, gateAt: 'press' });
      ck('閘門有走到（測試設定正確）', r.gateReached !== false, `gateReached=${r.gateReached}`);
      ck('訊號當下 send_dispatch 是 dispatched_unconfirmed', r.atSignal === 'dispatched_unconfirmed', `當下=${r.atSignal}`);
      ck('放行後 click 剛好 1 次', r.S.clicks === 1, `次數=${r.S.clicks}`);
      ck('按下的呼叫剛好 1 次（沒有第二次）', r.S.pressCalls === 1, `次數=${r.S.pressCalls}`);
      ck('send_dispatch 變成 pressed', r.rec.send_dispatch === 'pressed', `send_dispatch=${r.rec.send_dispatch}`);
    });
    await def(`S7-${c.tag}`, `press_dispatched_then_error：按下已交付後收到訊號，放行時那次呼叫丟錯（${c.label}）`, async (ck) => {
      const r = await runFake({ sig: c.sig, usage: c.usage, gateAt: 'press', throwOnRelease: true });
      ck('閘門有走到（測試設定正確）', r.gateReached !== false, `gateReached=${r.gateReached}`);
      ck('訊號當下 send_dispatch 是 dispatched_unconfirmed', r.atSignal === 'dispatched_unconfirmed', `當下=${r.atSignal}`);
      noClick(ck, r);
      ck('按下的呼叫剛好 1 次', r.S.pressCalls === 1, `次數=${r.S.pressCalls}`);
      ck('send_dispatch 維持 dispatched_unconfirmed', r.rec.send_dispatch === 'dispatched_unconfirmed', `send_dispatch=${r.rec.send_dispatch}`);
      ck('原流程因那次呼叫丟錯而結束（不是正常結束）', r.flow && r.flow.ok === false, descErr(r.flow && r.flow.e));
    });
  }
  for (const usage of ['spawn', 'task']) {
    await def(`S8-${usage}`, `no_signal_control：不送訊號的對照（${usage} 用法）`, async (ck) => {
      const r = await runFake({ sig: null, usage });
      ck('click 剛好 1 次', r.S.clicks === 1, `次數=${r.S.clicks}`);
      ck('按下的呼叫剛好 1 次', r.S.pressCalls === 1, `次數=${r.S.pressCalls}`);
      ck('send_dispatch 是 pressed', r.rec.send_dispatch === 'pressed', `send_dispatch=${r.rec.send_dispatch}`);
      ck('流程正常結束', r.flow && r.flow.ok === true, descErr(r.flow && r.flow.e));
    });
  }

  // S9：main 的「可能已送出」記錄
  function runMainRec(spawnD, taskD, error) {
    const logs = [];
    const result = { spawn: { send_dispatch: spawnD }, task: { send_dispatch: taskD }, error, possibly_sent: [] };
    const env = { result, log: (m) => { logs.push(String(m)); }, info: { closed_confirmed: true, leftover_pids: [] }, code: 1 };
    vm.createContext(env);
    vm.runInContext(MAINREC, env);
    return { result, logs };
  }
  await def('S9', 'possibly_sent_record：main 的「可能已送出」記錄', async (ck) => {
    if (softMissing.length) { ck('找得到 main 的「可能已送出」切片標記', false, `找不到：${JSON.stringify(softMissing)}`); return; }
    const arr = (v) => JSON.stringify(v);
    let r = runMainRec('pressed', 'not_dispatched', '原本的錯誤');
    ck('兩個步驟都不是未確認：possibly_sent 是空陣列', arr(r.result.possibly_sent) === '[]', arr(r.result.possibly_sent));
    ck('兩個步驟都不是未確認：error 不變', r.result.error === '原本的錯誤', r.result.error);
    r = runMainRec('not_pressed', 'pressed', null);
    ck('沒有原錯誤、也都不是未確認：error 仍是 null', r.result.error === null && arr(r.result.possibly_sent) === '[]', `${r.result.error} ${arr(r.result.possibly_sent)}`);
    for (const [name, a, b] of [['spawn', 'dispatched_unconfirmed', 'not_dispatched'], ['task', 'pressed', 'dispatched_unconfirmed']]) {
      r = runMainRec(a, b, '收到 SIGTERM');
      ck(`${name} 未確認：possibly_sent 是 ['${name}']`, arr(r.result.possibly_sent) === arr([name]), arr(r.result.possibly_sent));
      ck(`${name} 未確認：error 含「可能已送出」與「不得重送」`, String(r.result.error).includes('可能已送出') && String(r.result.error).includes('不得重送'), r.result.error);
      ck(`${name} 未確認：原本的錯誤文字仍在`, String(r.result.error).includes('收到 SIGTERM'), r.result.error);
      ck(`${name} 未確認：寫了 driver.log`, r.logs.some((l) => l.includes('可能已送出')), arr(r.logs));
    }
    r = runMainRec('dispatched_unconfirmed', 'dispatched_unconfirmed', null);
    ck("兩個都未確認：possibly_sent 是 ['spawn','task']", arr(r.result.possibly_sent) === arr(['spawn', 'task']), arr(r.result.possibly_sent));
  });
}

// =====================================================================================
// 模式二：真的無視窗 Chrome＋假 Gateway
// =====================================================================================
function psRows() {
  const out = execFileSync('ps', ['-axww', '-o', 'pid=,stat=,command='], { encoding: 'utf8' });
  const rows = [];
  for (const line of out.split('\n')) {
    const m = line.match(/^\s*(\d+)\s+(\S+)\s+(.*)$/);
    if (m && !m[2].startsWith('Z')) rows.push({ pid: Number(m[1]), command: m[3] });
  }
  return rows;
}
function hasArg(command, needle) {
  let i = command.indexOf(needle);
  while (i !== -1) {
    const nxt = command.slice(i + needle.length, i + needle.length + 1);
    if (nxt === '' || nxt === ' ') return true;
    i = command.indexOf(needle, i + 1);
  }
  return false;
}
const profileProcs = (profile) => psRows().filter((r) => hasArg(r.command, `--user-data-dir=${profile}`));
async function killProfileProcs(profile) {
  // 只依資料目錄路徑終止（先 TERM、再 KILL）
  for (const sig of ['SIGTERM', 'SIGKILL']) {
    const rows = profileProcs(profile);
    if (!rows.length) return;
    for (const r of rows) { try { process.kill(r.pid, sig); } catch { /* 已結束 */ } }
    const end = Date.now() + 5000;
    while (Date.now() < end && profileProcs(profile).length) await wait(200);
  }
}
function freePort() {
  return new Promise((res, rej) => {
    const s = net.createServer();
    s.listen(0, '127.0.0.1', () => { const p = s.address().port; s.close(() => res(p)); });
    s.on('error', rej);
  });
}
async function fetchState(port) {
  const r = await fetch(`http://127.0.0.1:${port}/__test/state`);
  return r.json();
}
const countText = (st, text) => (st.received || []).filter((m) => m.text === text).length;

// c: { id, name, usage, sig, gateAt, closeBeforeRelease }
async function chromeCase(ck, c) {
  const dir = path.join(workDir, c.id);
  fs.mkdirSync(dir, { recursive: true });
  const profile = path.join(dir, 'profile');
  const stateDir = path.join(dir, 'state');
  fs.mkdirSync(stateDir, { recursive: true });
  const token = crypto.randomBytes(24).toString('hex');
  fs.writeFileSync(path.join(dir, 'token'), `${token}\n`, { mode: 0o600 });
  const port = await freePort();
  const fakeOut = fs.openSync(path.join(dir, 'fake.log'), 'w');
  const gw = spawn(process.execPath, [path.join(HERE, 'fake-ui', 'fake_gateway.mjs'), '--port', String(port), '--token-file', path.join(dir, 'token'), '--state-dir', stateDir],
    { stdio: ['ignore', fakeOut, fakeOut] });
  let context = null;
  let contextClosed = false;
  const closeContext = async () => { if (context && !contextClosed) { contextClosed = true; try { await context.close(); } catch { /* 已關閉 */ } } };
  const result = {};
  try {
    for (let i = 0; i < 50; i++) { try { await fetchState(port); break; } catch { await wait(200); } }
    const { chromium } = await import('playwright-core');
    context = await chromium.launchPersistentContext(profile, { executablePath: chromePath, headless: true, args: ['--no-first-run', '--no-default-browser-check'] });
    const page = context.pages()[0] || await context.newPage();
    await page.goto(`http://127.0.0.1:${port}/#token=${token}`, { waitUntil: 'domcontentloaded' });
    const ready = async () => {
      try {
        return (await page.getByRole('status').filter({ hasText: /^\s*已連線\s*$/ }).count()) >= 1
          && (await page.getByRole('log', { name: '聊天', exact: true }).count()) === 1
          && (await page.getByRole('textbox', { name: '對話輸入框', exact: true }).count()) === 1;
      } catch { return false; }
    };
    let ok = false;
    for (let i = 0; i < 100 && !ok; i++) { ok = await ready(); if (!ok) await wait(200); }
    ck('頁面已連線且只有唯一的聊天區與輸入框', ok);
    if (!ok) return;
    // 頁面注入：捕獲階段計數送出按鈕的 click（不含停止按鈕；不改變頁面行為）
    await page.evaluate(() => {
      window.__sendClicks = 0;
      document.addEventListener('click', (e) => {
        const b = e.target && e.target.closest ? e.target.closest('#send-slot button') : null;
        if (b && b.getAttribute('data-kind') !== 'stop') window.__sendClicks++;
      }, true);
    });
    const pageClicks = async () => { try { return await page.evaluate(() => window.__sendClicks); } catch { return null; } };

    // 閘門與包裝：只用來設閘門，頁面操作一律轉給真的 locator
    let G = { reads: 0, pressCalls: 0, fills: 0, gateAt: null, reached: deferred(), gate: deferred() };
    const hit = async (name) => { if (G.gateAt === name) { G.reached.resolve(); await G.gate.promise; } };
    const wrap = (real) => ({
      fill: async (text, o) => { G.fills++; await real.fill(text, o ? { ...o } : undefined); await hit('fill'); },
      evaluate: async (fn, arg, o) => {
        const a = arg === undefined ? undefined : JSON.parse(JSON.stringify(arg));
        const oo = o ? { ...o } : undefined;
        if (a && typeof a === 'object' && 'doPress' in a) {
          if (a.doPress) { G.pressCalls++; await hit('press'); return real.evaluate(fn, a, oo); }
          G.reads++;
          const r = await real.evaluate(fn, a, oo);
          await hit(`read${G.reads}`);
          return r;
        }
        return real.evaluate(fn, a, oo);
      },
    });
    const locateTextbox = async () => wrap(page.getByRole('textbox', { name: '對話輸入框', exact: true }));
    const sb = makeSandbox({ locateTextbox }, READ);
    const guard = sb.get('guard');

    // task 用法：先不設閘門地正常送出 spawn 並等到回覆
    let text = SPAWN_TEXT;
    let before = { clicks: 0, gwClicks: 0 };
    if (c.usage === 'task') {
      const pre = await sb.env.safeReadChat(page, SPAWN_TEXT, null);
      const recSpawn = { send_dispatch: 'not_dispatched' };
      await sb.env.sendMessage({ page, text: SPAWN_TEXT, step: 'spawn', failCode: 43, acceptS: 15, rec: recSpawn, knownCount: pre.matchCount, deadline: Date.now() + 120000 });
      let st = null;
      for (let i = 0; i < 50; i++) { st = await fetchState(port); if (st.sessions.length >= 1 && !st.busy) break; await wait(200); }
      ck('前置：spawn 已正常送出並收到回覆', recSpawn.send_dispatch === 'pressed' && st.sessions.length >= 1, `send_dispatch=${recSpawn.send_dispatch} sessions=${st.sessions.length}`);
      await wait(600); // 讓頁面輪詢到回覆
      text = TASK_TEXT;
      G = { reads: 0, pressCalls: 0, fills: 0, gateAt: null, reached: deferred(), gate: deferred() };
      st = await fetchState(port);
      before = { clicks: await pageClicks(), gwClicks: st.send_clicks };
    }
    G.gateAt = c.gateAt;
    const rec = { send_dispatch: 'not_dispatched' };
    const pre2 = await sb.env.safeReadChat(page, text, c.usage === 'task' ? 0 : null);
    const sigName = c.sig ? SIGS[c.sig].name : null;
    const op = sb.env.sendMessage({ page, text, step: c.usage, failCode: c.usage === 'spawn' ? 43 : 44, acceptS: 15, rec, knownCount: pre2.matchCount, deadline: c.usage === 'spawn' ? Date.now() + 120000 : null });
    const opP = op.then((v) => ({ ok: true, v }), (e) => ({ ok: false, e }));
    const stopP = guard(op).then(() => ({ ok: true }), (e) => ({ ok: false, e }));
    let atSignal = null;
    let stop = null;
    let gateReached = null;
    if (c.gateAt) {
      gateReached = await Promise.race([G.reached.promise.then(() => true), wait(15000).then(() => false)]);
      if (sigName) { sb.events.emit(sigName); stop = await stopP; atSignal = rec.send_dispatch; }
      if (c.closeBeforeRelease) await closeContext();
      G.gate.resolve();
    }
    const flow = await Promise.race([opP, wait(20000).then(() => ({ timeout: true }))]);
    if (stop === null) stop = await Promise.race([stopP, wait(2000).then(() => ({ timeout: true }))]);
    // 等已交給 Chrome 的 click 與 Gateway 的處理有時間完成
    if (c.expectSent) { for (let i = 0; i < 25; i++) { if (countText(await fetchState(port), text) >= 1) break; await wait(200); } }
    await wait(1500);
    const st = await fetchState(port);
    const clicksNow = await pageClicks();
    Object.assign(result, { rec, flow, stop, atSignal, gateReached, G, st, clicksNow, before, text, logs: sb.logs });
    const sentCount = countText(st, text);
    const dClicks = clicksNow === null ? null : clicksNow - (before.clicks || 0);
    const dGw = st.send_clicks - before.gwClicks;
    ck.note('page_clicks', dClicks);
    ck.note('gateway_send_clicks', dGw);
    ck.note('gateway_received_count', sentCount);
    ck.note('press_calls', G.pressCalls);
    ck.note('send_dispatch', rec.send_dispatch);
    try { ck.note('input_value', (await page.getByRole('textbox', { name: '對話輸入框', exact: true }).inputValue({ timeout: 1000 })).slice(0, 40)); } catch { ck.note('input_value', '（瀏覽器已關閉）'); }

    ck('閘門有走到（測試設定正確）', gateReached !== false, `gateReached=${gateReached}`);
    if (c.kind === 'abort') {
      const code = SIGS[c.sig].code;
      ck(`頁面送出按鈕 click 0 次`, dClicks === 0, `頁面 click=${dClicks}`);
      ck('Gateway 回報的送出按鈕 click 0 次', dGw === 0, `Gateway click=${dGw}`);
      ck('Gateway 沒有收到該則訊息', sentCount === 0, `收到次數=${sentCount}`);
      ck('按下送出的呼叫 0 次', G.pressCalls === 0, `次數=${G.pressCalls}`);
      ck('send_dispatch 是 not_dispatched', rec.send_dispatch === 'not_dispatched', `send_dispatch=${rec.send_dispatch}`);
      ck(`原流程以 ${code} 的 DriverError 結束（step=signal）`, flow.ok === false && isAbort(flow.e, code), flow.timeout ? '逾時沒有結束' : descErr(flow.e));
      ck(`guard 包住的等待以 ${code} 結束`, stop.ok === false && isAbort(stop.e, code), stop.timeout ? '逾時沒有結束' : descErr(stop.e));
      const n = sb.logs.filter((l) => l.includes('沒有開始這個操作')).length;
      ck('log 有一行含「沒有開始這個操作」', n === 1, `行數=${n}`);
    } else if (c.kind === 'delivered') {
      ck('訊號當下 send_dispatch 是 dispatched_unconfirmed', atSignal === 'dispatched_unconfirmed', `當下=${atSignal}`);
      ck('放行後頁面送出按鈕 click 剛好 1 次', dClicks === 1, `頁面 click=${dClicks}`);
      ck('Gateway 回報的送出按鈕 click 剛好 1 次', dGw === 1, `Gateway click=${dGw}`);
      ck('Gateway 剛好收到 1 則該訊息', sentCount === 1, `收到次數=${sentCount}`);
      ck('按下的呼叫剛好 1 次', G.pressCalls === 1, `次數=${G.pressCalls}`);
      ck('send_dispatch 最後是 pressed', rec.send_dispatch === 'pressed', `send_dispatch=${rec.send_dispatch}`);
    } else if (c.kind === 'delivered_closed') {
      ck('訊號當下 send_dispatch 是 dispatched_unconfirmed', atSignal === 'dispatched_unconfirmed', `當下=${atSignal}`);
      ck('按下的呼叫剛好 1 次', G.pressCalls === 1, `次數=${G.pressCalls}`);
      ck('Gateway 沒有收到該則訊息', sentCount === 0, `收到次數=${sentCount}`);
      ck('Gateway 回報的送出按鈕 click 0 次', dGw === 0, `Gateway click=${dGw}`);
      ck('send_dispatch 維持 dispatched_unconfirmed', rec.send_dispatch === 'dispatched_unconfirmed', `send_dispatch=${rec.send_dispatch}`);
      ck('原流程因那次呼叫丟錯而結束', flow.ok === false, flow.timeout ? '逾時沒有結束' : descErr(flow.e));
    } else {
      ck('頁面送出按鈕 click 剛好 1 次', dClicks === 1, `頁面 click=${dClicks}`);
      ck('Gateway 剛好收到 1 則該訊息', sentCount === 1, `收到次數=${sentCount}`);
      ck('send_dispatch 是 pressed', rec.send_dispatch === 'pressed', `send_dispatch=${rec.send_dispatch}`);
      ck('流程正常結束', flow.ok === true, flow.timeout ? '逾時沒有結束' : descErr(flow.e));
    }
  } finally {
    await closeContext();
    gw.kill('SIGTERM');
    await new Promise((r) => { if (gw.exitCode !== null) r(); else { gw.once('exit', r); setTimeout(r, 3000); } });
    fs.closeSync(fakeOut);
    // 殘留程序：只依資料目錄路徑確認與終止
    let left = profileProcs(profile);
    for (let i = 0; i < 25 && left.length; i++) { await wait(200); left = profileProcs(profile); }
    ck('案例結束後沒有殘留的 Chrome 程序（指令列含本案例資料目錄）', left.length === 0, `殘留 pid=${JSON.stringify(left.map((r) => r.pid))}`);
    if (left.length) await killProfileProcs(profile);
    ck('假 Gateway 已結束', gw.exitCode !== null || gw.signalCode !== null, `exitCode=${gw.exitCode}`);
  }
}

if (CHROME_MODE) {
  fs.mkdirSync(workDir, { recursive: true });
  process.env.TMPDIR = workDir; // 工具預設寫到系統暫存位置時，改放工作目錄
  const defs = [
    { id: 'C1-spawn-INT', name: 'fill_in_flight：填入途中收到 INT（spawn 用法）', usage: 'spawn', sig: 'INT', gateAt: 'fill', kind: 'abort' },
    { id: 'C1-task-TERM', name: 'fill_in_flight：填入途中收到 TERM（task 用法）', usage: 'task', sig: 'TERM', gateAt: 'fill', kind: 'abort' },
    { id: 'C2-spawn-TERM', name: 'settle_read_in_flight：填入後讀按鈕途中收到 TERM（spawn 用法）', usage: 'spawn', sig: 'TERM', gateAt: 'read2', kind: 'abort' },
    { id: 'C2-task-INT', name: 'settle_read_in_flight：填入後讀按鈕途中收到 INT（task 用法）', usage: 'task', sig: 'INT', gateAt: 'read2', kind: 'abort' },
    { id: 'C3-spawn-INT', name: 'press_dispatched_then_released：按下已交付、尚未轉給 Chrome 時收到 INT，之後放行（spawn 用法）', usage: 'spawn', sig: 'INT', gateAt: 'press', kind: 'delivered', expectSent: true },
    { id: 'C3-task-TERM', name: 'press_dispatched_then_released：按下已交付、尚未轉給 Chrome 時收到 TERM，之後放行（task 用法）', usage: 'task', sig: 'TERM', gateAt: 'press', kind: 'delivered', expectSent: true },
    { id: 'C4-spawn-INT', name: 'press_dispatched_browser_closed：同 C3，但放行前先關閉瀏覽器（spawn 用法、INT）', usage: 'spawn', sig: 'INT', gateAt: 'press', kind: 'delivered_closed', closeBeforeRelease: true },
    { id: 'C4-task-TERM', name: 'press_dispatched_browser_closed：同 C3，但放行前先關閉瀏覽器（task 用法、TERM）', usage: 'task', sig: 'TERM', gateAt: 'press', kind: 'delivered_closed', closeBeforeRelease: true },
    { id: 'C5-spawn', name: 'no_signal_control：不送訊號的對照（spawn 用法）', usage: 'spawn', sig: null, gateAt: null, kind: 'control', expectSent: true },
    { id: 'C5-task', name: 'no_signal_control：不送訊號的對照（task 用法）', usage: 'task', sig: null, gateAt: null, kind: 'control', expectSent: true },
  ];
  for (const d of defs) await def(d.id, d.name, (ck) => chromeCase(ck, d));
}

// ---------- 輸出
let allOk = true;
for (const c of cases) {
  const bad = c.checks.filter((k) => !k.ok);
  if (bad.length) allOk = false;
  process.stdout.write(`${c.id} ${c.name}：${bad.length ? '不符' : '通過'}（${c.checks.length - bad.length}/${c.checks.length}）\n`);
  for (const k of bad) process.stdout.write(`    失敗：${k.name} | ${k.detail}\n`);
}
let residual = null;
if (CHROME_MODE) {
  residual = psRows().filter((r) => r.command.includes(`--user-data-dir=${workDir}`)).map((r) => r.pid);
  if (residual.length) allOk = false;
  process.stdout.write(`結束時資料目錄在 ${workDir} 底下的殘留程序：${residual.length}\n`);
}
process.stdout.write(`${JSON.stringify({ driver: driverPath, driver_sha256: sha, mode: CHROME_MODE ? 'chrome' : 'fake_dom', residual_processes: residual, cases })}\n`);
process.exit(allOk ? 0 : 1);
