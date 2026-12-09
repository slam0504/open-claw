#!/usr/bin/env node
// 瀏覽器程式（b2_ui_driver.mjs）的「共用期限」與「等待快照寫檔失敗」模擬時鐘測試。不啟動瀏覽器。
//
// 用法：node deadline_probe.mjs [--driver <瀏覽器程式路徑>]（預設是同目錄的 b2_ui_driver.mjs）
// 做法：讀瀏覽器程式的原始碼，用字串標記切出函式，放進 vm 的新環境，以模擬的 Date.now() 執行。
// 標準輸出最後一行是 JSON：{"driver","driver_sha256","cases":[{"id","name","checks":[{"name","ok","detail"}]}]}
// 全部檢查通過退出碼 0，否則 1；任何切片標記找不到退出碼 2。
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import crypto from 'node:crypto'; // 只用來算驅動程式檔的 SHA-256
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
let driverPath = path.join(HERE, 'b2_ui_driver.mjs');
const argv = process.argv.slice(2);
for (let i = 0; i < argv.length; i++) {
  if (argv[i] === '--driver' && argv[i + 1] !== undefined) driverPath = path.resolve(argv[++i]);
  else { process.stderr.write(`deadline_probe: 未知或缺值的參數 ${argv[i]}\n`); process.exit(64); }
}
const src = fs.readFileSync(driverPath, 'utf8');
const sha = crypto.createHash('sha256').update(src).digest('hex');

// ---------- 切片（起點含、終點不含；標記找不到就以 2 結束）
const missing = [];
function part(a, b) {
  const i = src.indexOf(a);
  if (i < 0) { missing.push(a); return ''; }
  const j = src.indexOf(b, i + a.length);
  if (j < 0) { missing.push(b); return ''; }
  return src.slice(i, j);
}
const INSPECT = part('function inspectSend(', 'async function sendMessage(');
const SEND = part('async function sendMessage(', '// ---------- 存檔');
const SNAP = part('async function saveWaitSnap(', '// ---------- 主流程');
const WAIT = part('async function waitUntil(', 'async function runMain(');
const PREFIX = part('    const deadline = Date.now() + t.spawn * 1000;', '    const found = await waitUntil(deadline,');
if (missing.length) {
  for (const m of missing) process.stderr.write(`deadline_probe: 找不到切片標記：${JSON.stringify(m)}\n`);
  process.exit(2);
}

// ---------- 共用工具
class DriverError extends Error {
  constructor(code, step, message) { super(message); this.code = code; this.step = step; }
}
const SPAWN_TEXT = '/acp spawn claude --bind here';
const DEADLINE = 120000;
const run = (code, env) => vm.runInNewContext(code, env);

function newState(now = 0) {
  return { now, sleeps: 0, reads: 0, pressed: [], clicks: [], fills: [], begins: [], logs: [], filled: null };
}
function baseEnv(S) {
  return {
    Date: { now: () => S.now },
    t: { spawn: 120, accept: 15 },
    result: { spawn: {}, artifacts: [] },
    B: { page: {} },
    SPAWN_TEXT,
    DriverError,
    log: (m) => { S.logs.push(String(m)); },
    beginStep: (name, limit) => { S.begins.push({ name, limit }); return {}; },
    endStep: () => {},
    sleep: async (ms) => { if (++S.sleeps > 5000) throw new Error('模擬：sleep 次數過多（疑似無窮迴圈）'); S.now += ms; },
    abortError: null, // 第十三版的 sendMessage 在每個操作前會讀這個模組變數；本測試不模擬訊號
  };
}

// 執行 spawn 前半（從算出期限，到 sendMessage 結束）。
// 一律用切出來的真 inspectSend（含頁面函式）與假 DOM：「有沒有按下」看的是假按鈕的 click() 有沒有被呼叫，不是看退出碼。
// opts: chat(S, n) 讀聊天區；snap(S, tag)；buttonDisabled(S)；fill(S, text, o)；pressEval(S)（按下那次呼叫在頁面函式執行前先做的事）
async function runSpawnPrefix(opts) {
  const S = newState(0);
  const env = baseEnv(S);
  env.safeReadChat = async () => {
    S.reads++;
    const c = opts.chat ? opts.chat(S, S.reads) : null;
    return c || { logCount: 1, matchCount: 0, userSeen: S.clicks.length > 0 };
  };
  env.saveWaitSnap = async (tag) => { if (opts.snap) opts.snap(S, tag); return {}; };
  const input = { value: '', get innerText() { return this.value; } };
  const btn = {
    getAttribute: () => null, innerText: '傳送訊息', textContent: '傳送訊息', value: undefined,
    get disabled() { return opts.buttonDisabled ? !!opts.buttonDisabled(S) : false; },
    getBoundingClientRect: () => ({ width: 10, height: 10 }),
    click() { S.clicks.push(S.now); input.value = ''; },
  };
  input.parentElement = { querySelector: () => btn, querySelectorAll: () => [btn], parentElement: null };
  env.getComputedStyle = () => ({ visibility: 'visible', display: 'block' });
  const tb = {
    fill: async (text, o) => { S.fills.push({ text, o }); if (opts.fill) await opts.fill(S, text, o); input.value = text; },
    // 相容兩個版本：第十一版 evaluate(fn, press)；第十二版 evaluate(fn, { doPress, deadline }, options)
    evaluate: async (fn, arg) => {
      if (arg === true || (arg && arg.doPress === true)) { if (opts.pressEval) opts.pressEval(S); }
      return fn(input, arg);
    },
  };
  env.locateTextbox = async () => tb;
  let err = null;
  let ret = null;
  try {
    ret = await run(`${INSPECT}\n${SEND}\n${WAIT}\n;(async()=>{\n${PREFIX}\n})()`, env);
  } catch (e) { err = e; }
  return { S, env, err, ret, tb };
}
const noClick = (ck, r) => ck('假按鈕的 click 次數是 0（沒有實際按下送出）', r.S.clicks.length === 0, `click 時間=${JSON.stringify(r.S.clicks)}`);

const isDeadlineErr = (e) => e instanceof DriverError && e.code === 43 && e.step === 'spawn';
const descErr = (e) => (e ? `${e.constructor && e.constructor.name} code=${e.code} step=${e.step} name=${e.name} msg=${String(e.message).slice(0, 160)}` : '沒有丟錯');

// ---------- 案例
const cases = [];
async function def(id, name, fn) {
  const checks = [];
  const ck = (n, ok, detail = '') => checks.push({ name: n, ok: !!ok, detail: String(detail) });
  try { await fn(ck); } catch (e) { ck('案例本身沒有未預期的例外', false, `${e && e.stack ? e.stack.split('\n').slice(0, 3).join(' | ') : e}`); }
  cases.push({ id, name, checks });
}

// P1–P3：審查方的三個情境
await def('P1', 'end_snapshot_crosses_deadline：結束快照跨過期限', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? { logCount: 0 } : n === 2 ? (S.now = 119900, null) : null),
    snap: (S, tag) => { if (tag === 'end') S.now += 200; },
  });
  noClick(ck, r);
  ck('丟出 DriverError，code=43、step=spawn', isDeadlineErr(r.err), descErr(r.err));
});
await def('P2', 'first_snapshot_crosses_deadline：首次快照跨過期限', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? { logCount: 0 } : null),
    snap: (S, tag) => { if (tag === 'first') S.now = 120100; },
  });
  noClick(ck, r);
  ck('丟出 DriverError，code=43', r.err instanceof DriverError && r.err.code === 43, descErr(r.err));
});
await def('P3', 'button_settles_after_deadline：按鈕在期限後才可按', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? { logCount: 0 } : n === 2 ? (S.now = 119900, null) : null),
    buttonDisabled: (S) => S.now < 120100,
  });
  noClick(ck, r);
  ck('code=43（不是 49）', r.err instanceof DriverError && r.err.code === 43, descErr(r.err));
});

// P4–P5：填入文字
await def('P4', 'fill_crosses_deadline：填入文字跨過期限', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? (S.now = 119000, null) : null),
    fill: (S) => { S.now += 2000; },
  });
  noClick(ck, r);
  ck('丟出 DriverError，code=43', r.err instanceof DriverError && r.err.code === 43, descErr(r.err));
  const o = r.S.fills[0] && r.S.fills[0].o;
  ck('tb.fill 收到的 timeout 是數字且 ≤ 1000', !!o && typeof o.timeout === 'number' && o.timeout <= 1000, `fill 選項=${JSON.stringify(o)}`);
});
await def('P5', 'fill_timeout_capped：填入文字被縮短的 timeout 停止', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? (S.now = 119000, null) : null),
    fill: (S, text, o) => {
      S.now += (o && o.timeout) || 0;
      const e = new Error('Timeout exceeded.');
      e.name = 'TimeoutError';
      throw e;
    },
  });
  noClick(ck, r);
  ck('丟出的是 DriverError、code=43（不是原本的 TimeoutError）', r.err instanceof DriverError && r.err.code === 43, descErr(r.err));
});

// P6–P7：按下那次呼叫本身
await def('P6', 'press_delayed_in_page：按下那次呼叫被延後到期限之後才執行', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? (S.now = 119900, null) : null),
    pressEval: (S) => { S.now = 120100; },
  });
  noClick(ck, r);
  ck('丟出 DriverError，code=43', r.err instanceof DriverError && r.err.code === 43, descErr(r.err));
});
await def('P7', 'press_before_deadline_control：期限內正常按下（對照）', async (ck) => {
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? (S.now = 1000, null) : null),
  });
  ck('click 剛好 1 次', r.S.clicks.length === 1, `click 時間=${JSON.stringify(r.S.clicks)}`);
  ck('click 發生在期限之前', r.S.clicks.length === 1 && r.S.clicks[0] < DEADLINE, `click 時間=${JSON.stringify(r.S.clicks)}`);
  ck('spawn 前半正常結束、沒有丟錯', r.err === null, descErr(r.err));
});

// P8：按下後等待接收的時間受期限限制
await def('P8', 'accept_wait_capped_by_deadline：等待接收的時間不超過期限', async (ck) => {
  let nowAtThrow = null;
  const r = await runSpawnPrefix({
    chat: (S, n) => (n === 1 ? (S.now = 119500, null) : { logCount: 1, matchCount: 0, userSeen: false }),
  });
  nowAtThrow = r.S.now;
  ck('click 剛好 1 次且在期限前', r.S.clicks.length === 1 && r.S.clicks[0] < DEADLINE, `click 時間=${JSON.stringify(r.S.clicks)}`);
  ck('丟出 DriverError，code=43', r.err instanceof DriverError && r.err.code === 43, descErr(r.err));
  ck('丟出時 now ≤ 120000 + 200（第十一版最少給 1 秒）', nowAtThrow <= DEADLINE + 200, `now=${nowAtThrow}`);
  const b = r.S.begins.find((x) => x.name === 'spawn_accept');
  ck('beginStep 名稱是 spawn_accept、時限 ≤ 0.5', !!b && b.limit <= 0.5, `beginStep=${JSON.stringify(r.S.begins)}`);
});

// P9–P11：waitUntil
async function runWait(startNow, deadline, fn) {
  const S = newState(startNow);
  const env = { Date: { now: () => S.now }, sleep: async (ms) => { if (++S.sleeps > 5000) throw new Error('模擬：sleep 次數過多'); S.now += ms; } };
  const v = await run(`${WAIT}\n;(async()=>waitUntil(${deadline}, fn))()`, Object.assign(env, { fn: () => fn(S) }));
  return { v, S };
}
await def('P9', 'waituntil_read_crosses_deadline：讀取途中期限到了', async (ck) => {
  const { v } = await runWait(900, 1000, (S) => { S.now = 1100; return 'ok'; });
  ck('回傳 null', v === null, `回傳=${JSON.stringify(v)}`);
});
await def('P10', 'waituntil_deadline_already_passed：期限已過', async (ck) => {
  let calls = 0;
  const { v } = await runWait(2000, 1000, () => { calls++; return 'ok'; });
  ck('回傳 null', v === null, `回傳=${JSON.stringify(v)}`);
  ck('fn 被呼叫 0 次', calls === 0, `次數=${calls}`);
});
await def('P11', 'waituntil_within_deadline_control：期限內成立（對照）', async (ck) => {
  let calls = 0;
  const { v } = await runWait(0, 10000, () => { calls++; return calls >= 3 ? 'ok' : null; });
  ck('回傳成立的值', v === 'ok', `回傳=${JSON.stringify(v)}`);
  ck('fn 剛好被呼叫 3 次', calls === 3, `次數=${calls}`);
});

// P12–P14：saveWaitSnap
async function runSnap(kind) {
  const S = newState(0);
  const writes = [];
  const result = { artifacts: [] };
  const env = {
    B: { page: {
      getByRole: () => ({ count: async () => 0 }), evaluate: async () => '',
      locator: () => ({ ariaSnapshot: async () => 'aria' }), screenshot: async () => Buffer.from('png'),
    } },
    iso: () => '', withTimeout: async (p) => p, log: (m) => { S.logs.push(String(m)); }, TOKEN: 'nonempty-token',
    writeOut: (name) => {
      if (kind === 'aria_fail') throw new Error('EACCES aria');
      writes.push(name);
      if (!result.artifacts.includes(name)) result.artifacts.push(name);
    },
    fs: { writeFileSync: (p) => { if (kind === 'png_fail') throw new Error('EACCES png'); writes.push(path.basename(String(p))); } },
    path, outDir: '/out', result,
  };
  let err = null;
  let rec = null;
  try { rec = await run(`${SNAP}\n;saveWaitSnap('first')`, env); } catch (e) { err = e; }
  return { err, rec, result, S, writes };
}
await def('P12', 'snap_aria_write_failure：結構快照寫入失敗', async (ck) => {
  const r = await runSnap('aria_fail');
  ck('呼叫正常結束（不丟錯）', r.err === null, descErr(r.err));
  const files = r.rec ? Array.from(r.rec.files) : null;
  ck('files 不含 spawn-wait-first.aria.yml、含 spawn-wait-first.png', !!files && !files.includes('spawn-wait-first.aria.yml') && files.includes('spawn-wait-first.png'), `files=${JSON.stringify(files)}`);
  ck('result.artifacts 不含結構快照檔名', !r.result.artifacts.includes('spawn-wait-first.aria.yml'), `artifacts=${JSON.stringify(r.result.artifacts)}`);
  ck('log 收到一行同時含 spawn-wait-first.aria.yml 與「失敗」', r.S.logs.some((l) => l.includes('spawn-wait-first.aria.yml') && l.includes('失敗')), `logs=${JSON.stringify(r.S.logs)}`);
});
await def('P13', 'snap_png_write_failure：截圖寫入失敗', async (ck) => {
  const r = await runSnap('png_fail');
  ck('呼叫正常結束（不丟錯）', r.err === null, descErr(r.err));
  const files = r.rec ? Array.from(r.rec.files) : null;
  ck("files 剛好是 ['spawn-wait-first.aria.yml']", !!files && JSON.stringify(files) === JSON.stringify(['spawn-wait-first.aria.yml']), `files=${JSON.stringify(files)}`);
  ck('result.artifacts 不含 spawn-wait-first.png', !r.result.artifacts.includes('spawn-wait-first.png'), `artifacts=${JSON.stringify(r.result.artifacts)}`);
  ck('log 收到一行同時含 spawn-wait-first.png 與「失敗」', r.S.logs.some((l) => l.includes('spawn-wait-first.png') && l.includes('失敗')), `logs=${JSON.stringify(r.S.logs)}`);
});
await def('P14', 'snap_write_ok_control：兩種寫入都正常（對照）', async (ck) => {
  const r = await runSnap('ok');
  const files = r.rec ? Array.from(r.rec.files) : null;
  ck('呼叫正常結束', r.err === null, descErr(r.err));
  ck('files 是結構快照與截圖兩個', !!files && files.length === 2 && files.includes('spawn-wait-first.aria.yml') && files.includes('spawn-wait-first.png'), `files=${JSON.stringify(files)}`);
  ck('兩個都在 result.artifacts', r.result.artifacts.includes('spawn-wait-first.aria.yml') && r.result.artifacts.includes('spawn-wait-first.png'), `artifacts=${JSON.stringify(r.result.artifacts)}`);
});

// P15：沒有期限的 sendMessage（task 步驟）
await def('P15', 'no_deadline_send_unchanged：沒有共用期限時行為不變（對照）', async (ck) => {
  const S = newState(5000);
  const env = baseEnv(S);
  env.safeReadChat = async () => ({ logCount: 1, matchCount: 0, userSeen: S.pressed.length > 0 });
  const tb = {
    fill: async (text, o) => { S.fills.push({ text, o }); S.filled = text; },
    evaluate: async () => (S.pressed.length ? '' : S.filled),
  };
  env.locateTextbox = async () => tb;
  env.readSendButton = async () => ({ name: '送出', visible: true, disabled: false });
  env.pressSendButton = async () => { S.pressed.push(S.now); return { pressed: true, name: '送出' }; };
  const text = '請整理這段文字';
  let err = null;
  try {
    await run(`${SEND}\n;sendMessage({ page: {}, text: ${JSON.stringify(text)}, step: 'task', failCode: 44, acceptS: 15, rec: {}, knownCount: 0 })`, env);
  } catch (e) { err = e; }
  ck('按下剛好 1 次', S.pressed.length === 1, `次數=${S.pressed.length}`);
  ck('tb.fill 收到的選項是 { timeout: 10000 }', S.fills.length === 1 && JSON.stringify(S.fills[0].o) === '{"timeout":10000}', `fill 選項=${JSON.stringify(S.fills[0] && S.fills[0].o)}`);
  ck('正常結束', err === null, descErr(err));
});

// ---------- 輸出
let allOk = true;
for (const c of cases) {
  const bad = c.checks.filter((k) => !k.ok);
  if (bad.length) allOk = false;
  process.stdout.write(`${c.id} ${c.name}：${bad.length ? '不符' : '通過'}（${c.checks.length - bad.length}/${c.checks.length}）\n`);
  for (const k of bad) process.stdout.write(`    失敗：${k.name} | ${k.detail}\n`);
}
process.stdout.write(`${JSON.stringify({ driver: driverPath, driver_sha256: sha, cases })}\n`);
process.exit(allOk ? 0 : 1);
