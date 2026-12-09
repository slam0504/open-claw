#!/usr/bin/env node
// B2 F4 自動化：透過 Control UI（webchat 通道）送出 /acp close 並驗證回覆。
// 只用 Node 內建模組與 ../ui-driver/node_modules/playwright-core。
//
// 用法：
//   node b2_f4_close.mjs --base-url <url> --token-file <path> --out-dir <empty_dir>
//        --profile-dir <nonexistent_dir> --chrome <path>
//        [--t-connect 60] [--t-close 60] [--t-save 20]
//
// 退出碼：0 成功；40 launch；41 connect；43 /acp close 送出、回覆拒絕或逾時；
//        47 頁面內容含 token；49 無法安全辨識送出按鈕；50 save；64 參數不符；
//        70 close（瀏覽器程序未確認退出，只在其他步驟都成功時）；130／143 INT／TERM；1 未預期錯誤。

import { spawn, execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';

const require = createRequire(new URL('../ui-driver/package.json', import.meta.url));
const { chromium } = require('playwright-core');

const CLOSE_TEXT = '/acp close';
const CLOSE_OK_RE = /Closed ACP session\b/;
const CLOSE_KEY_RE = /Closed ACP session\s+(agent:[^\s.,()]+|[^\s.,()]+)/;
const CLOSE_ERR_RE = /(?:requires\s+operator\.admin|not\s+bound|No\s+active\s+ACP|❌|\berror\b|failed|denied|unauthorized|forbidden|尚未建立工作階段)/i;

class DriverError extends Error {
  constructor(code, step, message) { super(message); this.code = code; this.step = step; }
}

// ---------- 全域狀態 ----------
const T0 = Date.now();
let TOKEN = '';
let outDir = null;
const result = {
  schema: 'b2f-close-v1',
  ok: false,
  exit_code: null,
  closed_confirmed: false,
  reply_text: null,
  session_key: null,
  failed_step: null,
  error: null,
  steps: {},
  versions: { node: process.version, playwright_core: null, chrome: null },
  close: {
    known_count: null,
    send_button_disabled_name: null,
    send_button_pressed_name: null,
    send_dispatch: 'not_dispatched',
  },
  possibly_sent: [],
  browser: { closed_confirmed: null, leftover_pids: [] },
  token_checks: {},
  artifacts: [],
};

// ---------- 遮蔽 token ----------
function redact(s) {
  if (typeof s !== 'string') s = String(s);
  if (!TOKEN) return s;
  let out = s.split(TOKEN).join('[TOKEN]');
  const enc = encodeURIComponent(TOKEN);
  if (enc !== TOKEN) out = out.split(enc).join('[TOKEN]');
  return out;
}
const iso = (ms = Date.now()) => new Date(ms).toISOString();
function log(msg) {
  const line = `${iso()} ${redact(msg)}\n`;
  if (outDir) { try { fs.appendFileSync(path.join(outDir, 'driver.log'), line); } catch { /* 記錄失敗不影響流程 */ } }
}
function writeOut(name, content) {
  fs.writeFileSync(path.join(outDir, name), redact(content));
  if (!result.artifacts.includes(name)) result.artifacts.push(name);
}
function writeAtomic(file, content) {
  const tmp = `${file}.tmp`;
  fs.writeFileSync(tmp, content);
  fs.renameSync(tmp, file);
}

// ---------- 參數 ----------
const DEFAULT_T = { launch: 30, connect: 60, close: 60, accept: 15, save: 20 };
function parseArgs(argv) {
  const known = new Set([
    'base-url', 'token-file', 'out-dir', 'profile-dir', 'chrome',
    ...Object.keys(DEFAULT_T).map((k) => `t-${k}`),
  ]);
  const a = {};
  for (let i = 0; i < argv.length; i++) {
    const x = argv[i];
    if (!x.startsWith('--') || !known.has(x.slice(2))) throw new DriverError(64, 'args', `未知參數 ${x.slice(0, 40)}`);
    const v = argv[++i];
    if (v === undefined) throw new DriverError(64, 'args', `參數 ${x} 缺少值`);
    a[x.slice(2)] = v;
  }
  for (const k of ['base-url', 'token-file', 'out-dir', 'profile-dir', 'chrome']) {
    if (!a[k]) throw new DriverError(64, 'args', `缺少 --${k}`);
  }
  a.t = {};
  for (const [k, d] of Object.entries(DEFAULT_T)) {
    const raw = a[`t-${k}`];
    const n = raw === undefined ? d : Number(raw);
    if (!Number.isFinite(n) || n <= 0) throw new DriverError(64, 'args', `--t-${k} 必須是正數`);
    a.t[k] = n;
  }
  return a;
}

function validateArgs(a) {
  const out = path.resolve(a['out-dir']);
  let outValid = false;
  try { outValid = fs.statSync(out).isDirectory() && fs.readdirSync(out).length === 0; } catch { outValid = false; }
  if (outValid) outDir = out;
  if (!outValid) throw new DriverError(64, 'args', '--out-dir 必須是已存在而且是空的目錄');

  try { TOKEN = fs.readFileSync(a['token-file'], 'utf8').trim(); } catch { throw new DriverError(64, 'args', '無法讀取 --token-file'); }
  if (!TOKEN) throw new DriverError(64, 'args', '--token-file 是空的');

  let base;
  try { base = new URL(a['base-url']); } catch { throw new DriverError(64, 'args', '--base-url 不是有效網址'); }
  if (!/^https?:$/.test(base.protocol) || base.hash || base.username || base.password) {
    throw new DriverError(64, 'args', '--base-url 必須是 http(s) 網址，且不含 # 與帳密');
  }
  if (a['base-url'].includes(TOKEN) || a['base-url'].includes(encodeURIComponent(TOKEN))) {
    throw new DriverError(64, 'args', '--base-url 不得含 token');
  }

  const profile = path.resolve(a['profile-dir']);
  if (!/^[\x21-\x7e]+$/.test(profile)) throw new DriverError(64, 'args', '--profile-dir 只能有 ASCII 可見字元且不含空白');
  if (fs.existsSync(profile)) throw new DriverError(64, 'args', '--profile-dir 已存在');
  if (!fs.existsSync(path.dirname(profile))) throw new DriverError(64, 'args', '--profile-dir 的上層目錄不存在');

  return {
    base,
    profile,
    chrome: a.chrome,
    t: a.t,
  };
}

// ---------- 中止（INT／TERM） ----------
let abortReject;
const abortP = new Promise((_, rej) => { abortReject = rej; });
abortP.catch(() => {});
let abortError = null;
for (const [sig, code] of [['SIGINT', 130], ['SIGTERM', 143]]) {
  process.on(sig, () => {
    if (abortError) return;
    abortError = new DriverError(code, 'signal', `收到 ${sig}`);
    abortReject(abortError);
  });
}
const guard = (p) => Promise.race([p, abortP]);
const sleep = (ms) => guard(new Promise((r) => setTimeout(r, ms)));
function withTimeout(p, ms, label) {
  let t;
  const timeout = new Promise((_, rej) => { t = setTimeout(() => rej(new Error(`${label} 逾時`)), ms); });
  return guard(Promise.race([p, timeout])).finally(() => clearTimeout(t));
}

// ---------- 步驟記錄 ----------
function beginStep(name, limitS) {
  const s = { started_at: iso(), ended_at: null, duration_ms: null, limit_s: limitS, ok: null };
  result.steps[name] = s;
  s._t = Date.now();
  return s;
}
function endStep(s, ok) {
  s.ended_at = iso();
  s.duration_ms = Date.now() - s._t;
  s.ok = ok;
  delete s._t;
}

// ---------- 程序清單 ----------
function psList() {
  const out = execFileSync('ps', ['-axww', '-o', 'pid=,pgid=,stat=,command='], { encoding: 'utf8', maxBuffer: 64 * 1024 * 1024 });
  const rows = [];
  for (const line of out.split('\n')) {
    const m = line.match(/^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$/);
    if (m) rows.push({ pid: Number(m[1]), pgid: Number(m[2]), stat: m[3], command: m[4] });
  }
  return rows;
}
function hasProfileArg(command, profile) {
  const needle = `--user-data-dir=${profile}`;
  let i = command.indexOf(needle);
  while (i !== -1) {
    const next = command[i + needle.length];
    if (next === undefined || next === ' ') return true;
    i = command.indexOf(needle, i + 1);
  }
  return false;
}
function leftoverPids(pgid, profile) {
  return psList()
    .filter((r) => r.pid !== process.pid && !r.stat.startsWith('Z') && ((pgid && r.pgid === pgid) || hasProfileArg(r.command, profile)))
    .map((r) => r.pid);
}

// ---------- 瀏覽器 ----------
const B = { child: null, pgid: null, browser: null, context: null, page: null, spawnError: null, exited: null, profile: null };

function launchChrome(ctx) {
  fs.mkdirSync(ctx.profile, { mode: 0o700 });
  fs.chmodSync(ctx.profile, 0o700);
  B.profile = ctx.profile;
  const argv = [
    '--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--disable-sync', '--disable-extensions', '--disable-default-apps',
    '--password-store=basic', '--use-mock-keychain', '--remote-debugging-port=0',
    `--user-data-dir=${ctx.profile}`, 'about:blank',
  ];
  const errFd = fs.openSync(path.join(outDir, 'chrome.stderr.log'), 'w');
  const child = spawn(ctx.chrome, argv, { detached: true, stdio: ['ignore', 'ignore', errFd] });
  fs.closeSync(errFd);
  B.child = child;
  child.on('error', (e) => { B.spawnError = e; });
  child.on('exit', (code, sig) => { B.exited = { code, sig }; });
  B.pgid = child.pid || null;
  writeAtomic(path.join(outDir, 'browser.json'), JSON.stringify({
    pid: child.pid ?? null,
    pgid: child.pid ?? null,
    profile_dir: ctx.profile,
    chrome_path: ctx.chrome,
    argv: [ctx.chrome, ...argv],
    started_at: iso(),
  }, null, 2));
  result.artifacts.push('browser.json');
  log(`已啟動 Chrome pid=${child.pid}`);
}

async function connectChrome(ctx, deadline) {
  const portFile = path.join(ctx.profile, 'DevToolsActivePort');
  let port = null;
  while (Date.now() < deadline) {
    if (B.spawnError) throw new DriverError(40, 'launch', `無法啟動 Chrome：${B.spawnError.code || B.spawnError.message}`);
    if (B.exited) throw new DriverError(40, 'launch', `Chrome 提早結束 code=${B.exited.code} signal=${B.exited.sig}`);
    try {
      const first = fs.readFileSync(portFile, 'utf8').split('\n')[0].trim();
      if (/^\d+$/.test(first)) { port = first; break; }
    } catch { /* 尚未產生 */ }
    await sleep(100);
  }
  if (!port) throw new DriverError(40, 'launch', 'Chrome 在時限內沒有就緒（沒有 DevToolsActivePort）');
  const left = Math.max(1000, deadline - Date.now());
  try {
    B.browser = await withTimeout(chromium.connectOverCDP(`http://127.0.0.1:${port}`, { timeout: left }), left + 500, 'connectOverCDP');
    B.context = await withTimeout(B.browser.newContext({ locale: 'zh-TW' }), 10000, 'newContext');
    B.page = await withTimeout(B.context.newPage(), 10000, 'newPage');
  } catch (e) {
    if (e instanceof DriverError) throw e;
    throw new DriverError(40, 'launch', `CDP 連線失敗：${e.message}`);
  }
  try { result.versions.chrome = B.browser.version(); } catch { /* 只記錄 */ }
}

async function closeBrowser() {
  const info = { closed_confirmed: false, leftover_pids: [] };
  if (!B.child) { info.closed_confirmed = true; return info; }
  try { if (B.browser) await Promise.race([B.browser.close(), new Promise((r) => setTimeout(r, 3000))]); } catch { /* 之後用程序群組收尾 */ }
  const pgid = B.pgid;
  const killGroup = (sig) => { if (pgid) { try { process.kill(-pgid, sig); } catch { /* 已不存在 */ } } };
  const waitGone = async (ms) => {
    const end = Date.now() + ms;
    for (;;) {
      let left;
      try { left = leftoverPids(pgid, B.profile); } catch (e) { info.query_error = e.message; return null; }
      if (left.length === 0) return [];
      if (Date.now() >= end) return left;
      await new Promise((r) => setTimeout(r, 200));
    }
  };
  let left = await waitGone(0);
  if (left === null || left.length > 0) {
    killGroup('SIGTERM');
    left = await waitGone(10000);
  }
  if (left === null || left.length > 0) {
    killGroup('SIGKILL');
    for (const pid of left || []) { try { process.kill(pid, 'SIGKILL'); } catch { /* 已不存在 */ } }
    left = await waitGone(5000);
  }
  if (left === null) { info.leftover_pids = []; info.closed_confirmed = false; }
  else { info.leftover_pids = left; info.closed_confirmed = left.length === 0; }
  return info;
}

// ---------- 聊天區讀取（只依賴角色與名稱，沿用 b2_ui_driver.mjs 關聯模型） ----------
async function readChat(page, userText, knownCount) {
  const logLoc = page.getByRole('log', { name: '聊天', exact: true });
  const logCount = await logLoc.count();
  if (logCount !== 1) return { logCount };
  const handles = [];
  try {
    const logEl = await logLoc.elementHandle({ timeout: 3000 });
    handles.push(logEl);
    const markers = await logLoc.getByRole('img', { name: 'Assistant', exact: true }).elementHandles();
    const statuses = await logLoc.getByRole('status').elementHandles();
    handles.push(...markers, ...statuses);
    const r = await page.evaluate(({ logEl, markers, statuses, userText, knownCount }) => {
      const strip = (s) => String(s || '').normalize('NFC').replace(/\s+/g, '');
      const want = strip(userText);
      const inLive = (el) => {
        for (let n = el; n && n !== logEl; n = n.parentElement) {
          if (n.matches('[role="status"],output')) return true;
          if (n.hasAttribute('aria-live') && n.getAttribute('aria-live') !== 'off') return true;
        }
        return false;
      };
      const matches = [...logEl.querySelectorAll('*')].filter((e) =>
        !inLive(e)
        && strip(e.textContent || '').includes(want)
        && ![...e.children].some((c) => strip(c.textContent || '').includes(want)));
      const U = knownCount === null ? null : (matches[knownCount] || null);
      const countMarkers = (el) => markers.filter((x) => el.contains(x)).length;
      const scopeOf = (m) => {
        let el = m;
        while (el.parentElement && el.parentElement !== logEl && logEl.contains(el.parentElement)) {
          const p = el.parentElement;
          if (countMarkers(p) !== 1 || (U && p.contains(U))) break;
          el = p;
        }
        return el;
      };
      const assistants = markers.map((m) => {
        const scope = scopeOf(m);
        const afterUser = !!U && !scope.contains(U) && !!(U.compareDocumentPosition(m) & Node.DOCUMENT_POSITION_FOLLOWING);
        const sts = statuses.filter((s) => scope.contains(s) && s !== m);
        const rawText = (scope.innerText || '').trim();
        let cleanText = '';
        const dmtAll = [scope, ...scope.querySelectorAll('[data-message-text]')].filter((el) =>
          el.hasAttribute('data-message-text') && !sts.some((s) => s.contains(el)));
        const dmt = dmtAll.filter((el) => !dmtAll.some((other) => other !== el && other.contains(el)));
        if (dmt.length > 0) {
          cleanText = dmt.map((el) => (el.getAttribute('data-message-text') || '').trim()).filter(Boolean).join('\n');
        } else {
          const ps = [...scope.querySelectorAll('p')].filter((p) => !p.closest('button') && !sts.some((s) => s.contains(p)));
          if (ps.length > 0) {
            cleanText = ps.map((p) => (p.innerText || '').trim()).filter(Boolean).join('\n');
          }
        }
        return { afterUser, text: rawText, cleanText: cleanText || rawText };
      });
      return { matchCount: matches.length, userSeen: !!U, assistants, logText: logEl.textContent || '' };
    }, { logEl, markers, statuses, userText, knownCount });
    return { logCount, ...r };
  } finally {
    await Promise.all(handles.map((h) => h.dispose().catch(() => {})));
  }
}

async function safeReadChat(page, userText, knownCount) {
  try { return await readChat(page, userText, knownCount); } catch { return null; }
}

// ---------- 送出訊息（沿用 b2_ui_driver.mjs） ----------
async function locateTextbox(page, step) {
  const tb = page.getByRole('textbox', { name: '對話輸入框', exact: true });
  const n = await tb.count();
  if (n !== 1) throw new DriverError(49, step, `輸入框數量不是 1（${n}）`);
  return tb;
}

function inspectSend(tb, press, deadline = null, options) {
  return tb.evaluate((textbox, { doPress, deadline }) => {
    const sel = 'button,[role="button"],input[type="button"],input[type="submit"]';
    let comp = textbox.parentElement;
    while (comp && !comp.querySelector(sel)) comp = comp.parentElement;
    if (!comp) return null;
    const btns = comp.querySelectorAll(sel);
    const el = btns[btns.length - 1];
    if (!el) return null;
    const name = (el.getAttribute('aria-label') || el.innerText || el.textContent || el.getAttribute('title') || el.value || '').trim();
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    const visible = cs.visibility !== 'hidden' && cs.display !== 'none' && r.width > 0 && r.height > 0;
    const disabled = !!el.disabled || el.getAttribute('aria-disabled') === 'true';
    const ok = visible && !disabled && !name.includes('停止');
    const late = !!doPress && deadline !== null && Date.now() >= deadline;
    if (doPress && ok && !late) el.click();
    return { name, visible, disabled, late, pressed: !!(doPress && ok && !late) };
  }, { doPress: press, deadline }, options);
}
const readSendButton = (tb, options) => inspectSend(tb, false, null, options);
const pressSendButton = (tb, deadline, options) => inspectSend(tb, true, deadline, options);

async function sendMessage({ page, text, step, failCode, acceptS, rec, knownCount, deadline = null }) {
  const leftMs = () => (deadline === null ? Infinity : deadline - Date.now());
  const checkDue = (doing) => {
    if (abortError) {
      log(`已收到中止訊號（${abortError.message}）：${step} 停在「${doing}」之前，沒有開始這個操作`);
      throw abortError;
    }
    if (leftMs() <= 0) throw new DriverError(failCode, step, `步驟期限已到（${doing}），不送出`);
  };
  const run = async (doing, ms, fn) => {
    checkDue(doing);
    const left = leftMs();
    const capped = !(ms <= left);
    const timeout = capped ? Math.max(1, Math.ceil(left)) : ms;
    try { return await fn(Number.isFinite(timeout) ? { timeout } : undefined); } catch (e) {
      if (capped && deadline !== null && e && e.name === 'TimeoutError') throw new DriverError(failCode, step, `步驟期限已到（${doing}），不送出`);
      throw e;
    }
  };
  checkDue('找輸入框');
  const tb = await locateTextbox(page, step);
  const before = await run('讀取送出按鈕', undefined, (o) => readSendButton(tb, o));
  if (!before) throw new DriverError(49, step, '輸入區內找不到按鈕');
  if (before.name.includes('停止')) throw new DriverError(49, step, `送出位置顯示「${before.name}」，不按`);
  rec.send_button_disabled_name = before.name;
  await run('填入文字', 10000, (o) => tb.fill(text, o));
  const val = await run('確認輸入框的值', undefined, (o) => tb.evaluate((e) => (e.value !== undefined ? e.value : e.innerText), undefined, o));
  if (val.replace(/\r\n/g, '\n') !== text) throw new DriverError(failCode, step, '輸入框的值與要送的文字不同');
  const settleEnd = Date.now() + 5000;
  let st;
  for (;;) {
    st = await run('等送出按鈕可按', undefined, (o) => readSendButton(tb, o));
    if (st && st.visible && !st.disabled && !st.name.includes('停止')) break;
    if (Date.now() >= settleEnd) throw new DriverError(49, step, `送出按鈕不可按（${st ? `名稱「${st.name}」 visible=${st.visible} disabled=${st.disabled}` : '找不到'}）`);
    await sleep(100);
  }
  const press = await run('按下送出', undefined, (o) => {
    rec.send_dispatch = 'dispatched_unconfirmed';
    return pressSendButton(tb, deadline, o);
  });
  rec.send_dispatch = press && press.pressed ? 'pressed' : 'not_pressed';
  if (press && press.late) throw new DriverError(failCode, step, '步驟期限已到（按下送出），沒有按下');
  if (!press || !press.pressed) throw new DriverError(49, step, `按下前重新檢查不符${press ? `（名稱「${press.name}」 visible=${press.visible} disabled=${press.disabled}）` : ''}`);
  rec.send_button_pressed_name = press.name;
  log(`已按下送出按鈕（${step}）`);
  const limitS = Math.max(0, Math.min(acceptS, leftMs() / 1000));
  const accStep = beginStep(`${step}_accept`, limitS);
  const end = Date.now() + limitS * 1000;
  for (;;) {
    let emptied = false;
    const o = deadline === null ? undefined : { timeout: Math.max(1, Math.ceil(end - Date.now())) };
    try { emptied = (await tb.evaluate((e) => (e.value !== undefined ? e.value : e.innerText), undefined, o)) === ''; } catch { /* 重新渲染 */ }
    const chatNow = await safeReadChat(page, text, knownCount);
    if (emptied && chatNow && chatNow.userSeen) { endStep(accStep, true); return chatNow; }
    if (Date.now() >= end) {
      endStep(accStep, false);
      throw new DriverError(failCode, step, `按下後 ${limitS} 秒內沒有被接收（輸入框清空=${emptied}，使用者訊息=${!!(chatNow && chatNow.userSeen)}）`);
    }
    await sleep(200);
  }
}

// ---------- 存檔與 token 檢查 ----------
let saveDone = false;
async function saveArtifacts(replyText) {
  if (saveDone) return;
  saveDone = true;
  const page = B.page;
  const tc = result.token_checks;
  const texts = {};
  if (replyText !== null && replyText !== undefined) texts.reply = replyText;
  if (page) {
    const grab = async (key, fn) => { try { texts[key] = await fn(); } catch (e) { texts[key] = null; tc[`${key}_error`] = redact(e.message); } };
    await grab('page_text', () => page.evaluate(() => document.body ? document.body.innerText : ''));
    await grab('input_values', () => page.evaluate(() => [...document.querySelectorAll('input,textarea,select,[contenteditable]')].map((e) => (e.value !== undefined ? e.value : e.innerText)).join('\n')));
    await grab('aria_snapshot', () => page.locator('body').ariaSnapshot({ mode: 'ai', timeout: 10000 }));
    await grab('chat_html', async () => {
      const l = page.getByRole('log', { name: '聊天', exact: true });
      return (await l.count()) === 1 ? await l.evaluate((e) => e.outerHTML) : '';
    });
    try { tc.url_hash_contains_token = page.url().includes(TOKEN) || decodeURIComponent(page.url()).includes(TOKEN); } catch { tc.url_hash_contains_token = null; }
  }
  let leak = false;
  for (const [k, v] of Object.entries(texts)) {
    const hit = typeof v === 'string' && (v.includes(TOKEN) || v.includes(encodeURIComponent(TOKEN)));
    tc[k] = hit;
    if (hit) leak = true;
  }
  tc.leak_found = leak;
  if (replyText !== null && replyText !== undefined) writeOut('reply.txt', replyText);
  if (texts.aria_snapshot != null) writeOut('page.aria.yml', texts.aria_snapshot);
  if (texts.chat_html != null) writeOut('chat-log.html', texts.chat_html);
  if (page && !leak) {
    const png = await page.screenshot({ timeout: 10000 });
    fs.writeFileSync(path.join(outDir, 'page.png'), png);
    result.artifacts.push('page.png');
  } else if (leak) {
    log('頁面內容含 token：不存截圖，文字檔以遮蔽後的內容存檔');
  }
  if (leak) throw new DriverError(47, 'save', '頁面內容含 token');
}

// ---------- 主流程 ----------
async function waitUntil(deadline, fn, intervalMs = 250) {
  while (Date.now() < deadline) {
    const v = await fn();
    if (Date.now() >= deadline) break;
    if (v) return v;
    await sleep(intervalMs);
  }
  return null;
}

function pickReplyText(item) {
  if (!item) return '';
  const clean = (item.cleanText || '').trim();
  const raw = (item.text || '').trim();
  if (clean && (CLOSE_OK_RE.test(clean) || CLOSE_ERR_RE.test(clean))) return clean;
  if (clean && !CLOSE_OK_RE.test(raw) && !CLOSE_ERR_RE.test(raw)) return clean;
  return raw;
}

let capturedReplyText = null;

async function runMain(ctx) {
  const { t } = ctx;

  // launch
  let s = beginStep('launch', t.launch);
  result.failed_step = 'launch';
  try {
    launchChrome(ctx);
    await connectChrome(ctx, Date.now() + t.launch * 1000);
    endStep(s, true);
  } catch (e) { endStep(s, false); throw e; }

  // connect
  s = beginStep('connect', t.connect);
  result.failed_step = 'connect';
  try {
    const deadline = Date.now() + t.connect * 1000;
    const url = new URL(ctx.base.href);
    url.hash = `token=${TOKEN}`;
    try {
      await withTimeout(B.page.goto(url.href, { waitUntil: 'domcontentloaded', timeout: Math.max(1000, deadline - Date.now()) }), t.connect * 1000 + 1000, 'goto');
    } catch (e) { throw new DriverError(41, 'connect', `開啟頁面失敗：${e.message.split('\n')[0]}`); }
    const connected = B.page.getByRole('status').filter({ hasText: /^\s*已連線\s*$/ });
    const ok = await waitUntil(deadline, async () => { try { return (await connected.count()) >= 1; } catch { return false; } }, 200);
    if (!ok) throw new DriverError(41, 'connect', `${t.connect} 秒內頁尾沒有顯示「已連線」`);
    endStep(s, true);
  } catch (e) { endStep(s, false); throw e; }

  // close
  s = beginStep('close', t.close);
  result.failed_step = 'close';
  try {
    const deadline = Date.now() + t.close * 1000;
    const ready = await waitUntil(deadline, async () => {
      const c = await safeReadChat(B.page, CLOSE_TEXT, null);
      if (!c || c.logCount !== 1) return null;
      let tbCount = 0;
      try { tbCount = await B.page.getByRole('textbox', { name: '對話輸入框', exact: true }).count(); } catch { return null; }
      return tbCount === 1 ? c : null;
    }, 200);
    if (!ready) throw new DriverError(43, 'close', `${t.close} 秒內沒有出現唯一的聊天區（log「聊天」）與對話輸入框`);

    // 稍候頁面初始歷史渲染穩定，避免歷史中已有的 /acp close 稍晚載入而被誤計
    await sleep(300);
    const pre = (await safeReadChat(B.page, CLOSE_TEXT, null)) || ready;
    const knownCount = pre.matchCount;
    result.close.known_count = knownCount;
    log(`準備送出 ${CLOSE_TEXT}（既有歷史相符數 knownCount=${knownCount}）`);

    await sendMessage({
      page: B.page,
      text: CLOSE_TEXT,
      step: 'close',
      failCode: 43,
      acceptS: t.accept,
      rec: result.close,
      knownCount,
      deadline,
    });

    let lastAfterReply = null;
    const outcome = await waitUntil(deadline, async () => {
      const c = await safeReadChat(B.page, CLOSE_TEXT, knownCount);
      if (!c || !c.assistants) return null;
      const afters = c.assistants.filter((a) => a.afterUser && (a.text || '').trim().length > 0);
      if (afters.length === 0) return null;
      for (const a of afters) {
        if (CLOSE_OK_RE.test(a.text)) return { kind: 'ok', item: a };
      }
      for (const a of afters) {
        if (CLOSE_ERR_RE.test(a.text)) return { kind: 'err', item: a };
      }
      lastAfterReply = pickReplyText(afters[afters.length - 1]);
      return null;
    }, 250);

    if (!outcome) {
      if (lastAfterReply) {
        capturedReplyText = lastAfterReply;
        result.reply_text = redact(lastAfterReply);
      }
      throw new DriverError(
        43,
        'close',
        `${t.close} 秒內沒有收到含 Closed ACP session 的 Assistant 回覆${lastAfterReply ? `（最後讀到：${lastAfterReply.slice(0, 120)}）` : ''}`,
      );
    }

    const rText = pickReplyText(outcome.item);
    capturedReplyText = rText;
    result.reply_text = redact(rText);
    if (outcome.kind === 'err') {
      throw new DriverError(43, 'close', `/acp close 被拒絕或回報錯誤：${rText.slice(0, 200)}`);
    }

    result.closed_confirmed = true;
    const km = rText.match(CLOSE_KEY_RE) || outcome.item.text.match(CLOSE_KEY_RE);
    if (km) result.session_key = km[1];
    log(`close 完成 closed_confirmed=true key=${result.session_key || '-'}`);
    endStep(s, true);
  } catch (e) { if (s.ok === null) endStep(s, false); throw e; }

  // save
  s = beginStep('save', t.save);
  result.failed_step = 'save';
  try {
    await withTimeout(saveArtifacts(capturedReplyText), t.save * 1000, 'save');
    endStep(s, true);
  } catch (e) {
    endStep(s, false);
    if (e instanceof DriverError) throw e;
    throw new DriverError(50, 'save', `存檔失敗：${e.message}`);
  }
  result.failed_step = null;
}

async function main() {
  let ctx = null;
  let err = null;
  try {
    ctx = validateArgs(parseArgs(process.argv.slice(2)));
    try {
      result.versions.playwright_core = JSON.parse(
        fs.readFileSync(new URL('../ui-driver/node_modules/playwright-core/package.json', import.meta.url), 'utf8'),
      ).version;
    } catch { /* 只記錄 */ }
    await guard(runMain(ctx));
  } catch (e) {
    err = e;
  }

  let code = 0;
  if (err) {
    if (err instanceof DriverError) {
      code = err.code;
      result.failed_step = err.step === 'signal' ? (result.failed_step || 'signal') : err.step;
    } else {
      code = 1;
    }
    result.error = redact(err instanceof Error ? err.message : String(err));
    log(`失敗 exit=${code} step=${result.failed_step} ${result.error}`);
    if (!(err instanceof DriverError) && err && err.stack) log(err.stack);
  }

  if (outDir) {
    if (err && B.page && !saveDone) {
      try { await withTimeout(saveArtifacts(capturedReplyText), 10000, 'save(失敗後)'); } catch (e) {
        if (e instanceof DriverError && e.code === 47) {
          result.error = `${result.error}（另外：頁面內容含 token，原失敗碼 ${code}）`;
          code = 47;
        } else {
          log(`失敗後存檔不完整：${redact(e.message)}`);
        }
      }
    }
    const info = await closeBrowser();
    result.browser = { ...result.browser, ...info };
    result.possibly_sent = result.close.send_dispatch === 'dispatched_unconfirmed' ? ['close'] : [];
    if (result.possibly_sent.length > 0) {
      const note = 'close 的按下送出已交給瀏覽器、沒有收到結果：可能已送出，不得重送';
      result.error = result.error ? `${result.error}（另外：${note}）` : note;
      log(note);
    }
    if (!info.closed_confirmed) log(`瀏覽器沒有確認退出 leftover=${info.leftover_pids.join(',')}`);
    if (code === 0 && !info.closed_confirmed) {
      code = 70;
      result.failed_step = 'close_browser';
      result.error = '瀏覽器程序沒有確認全部退出';
    }
    try {
      const f = path.join(outDir, 'chrome.stderr.log');
      if (fs.existsSync(f)) fs.writeFileSync(f, redact(fs.readFileSync(f, 'utf8')));
    } catch { /* 只是遮蔽 */ }
    for (const n of ['chrome.stderr.log', 'driver.log']) {
      if (fs.existsSync(path.join(outDir, n)) && !result.artifacts.includes(n)) result.artifacts.push(n);
    }
    result.exit_code = code;
    result.ok = (
      code === 0
      && result.closed_confirmed === true
      && result.token_checks.leak_found === false
      && result.browser.closed_confirmed === true
      && Array.isArray(result.browser.leftover_pids)
      && result.browser.leftover_pids.length === 0
    );
    result.total_ms = Date.now() - T0;
    try { writeAtomic(path.join(outDir, 'result.json'), redact(JSON.stringify(result, null, 2))); } catch (e) {
      process.stderr.write(`無法寫入 result.json：${redact(e.message)}\n`);
    }
  } else {
    result.exit_code = code;
  }
  if (code !== 0) process.stderr.write(redact(`b2_f4_close: exit=${code} step=${result.failed_step} ${result.error || ''}\n`));
  process.stdout.write(redact(`b2_f4_close: exit_code=${code} ok=${result.ok} closed_confirmed=${result.closed_confirmed} failed_step=${result.failed_step}\n`));
  process.exit(code);
}

main();
