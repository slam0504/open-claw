#!/usr/bin/env node
// B2 R3 送件自動化：瀏覽器程式（規格：R3自動化_設計草案.md 4.1、4.6）
// 只用 Node 內建模組與 playwright-core。不做 R3 通過與否的判定，只負責操作頁面、擷取回覆、記錄狀態、關閉自己啟動的 Chrome。
//
// 退出碼：0 成功；40 launch；41 connect；43 spawn；44 送出未被接收；45 回合逾時；46 回覆擷取／核對失敗；
//        47 頁面內容含 token；48 送任務前聊天區已有本次代碼；49 無法安全辨識送出按鈕；50 save；
//        64 參數不符；70 close（只在其他步驟都成功時）；130／143 INT／TERM；1 未預期的錯誤。

import { spawn, execFileSync } from 'node:child_process';
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { chromium } from 'playwright-core';

const SPAWN_TEXT = '/acp spawn claude --bind here';
const SESSION_IDS_RE = /⚙️?\s*Session ids resolved\./;
const IDS_PARSE_RE = /acpx session id:\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s+acpx record id:\s*(\S+)/;

class DriverError extends Error {
  constructor(code, step, message) { super(message); this.code = code; this.step = step; }
}

// ---------- 全域狀態 ----------
const T0 = Date.now();
let TOKEN = '';
let outDir = null;
const result = {
  exit_code: null, failed_step: null, error: null, steps: {}, browser: { closed_confirmed: null, leftover_pids: [] },
  versions: { node: process.version, playwright_core: null, chrome: null },
  spawn: { session_key: null, send_button_disabled_name: null, send_button_pressed_name: null, send_dispatch: 'not_dispatched' },
  task: { nonce: null, user_message_seen: false, completed_status_text: null, acpx_session_id: null, acpx_record_id: null, reply_chars: null,
    send_button_disabled_name: null, send_button_pressed_name: null, send_dispatch: 'not_dispatched' },
  // send_dispatch（「按下送出」這個操作的狀態）：not_dispatched＝沒有交給瀏覽器；dispatched_unconfirmed＝已交給瀏覽器、沒有收到結果（可能已送出）；
  //   pressed＝頁面回報已按下；not_pressed＝頁面回報沒有按下。possibly_sent：結束時仍是 dispatched_unconfirmed 的步驟。
  possibly_sent: [],
  token_checks: {}, artifacts: [],
};

// ---------- 遮蔽 token（4.6） ----------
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
const DEFAULT_T = { launch: 30, connect: 60, spawn: 120, accept: 15, turn: 600, save: 30 };
function parseArgs(argv) {
  const known = new Set(['base-url', 'token-file', 'task-file', 'nonce', 'task-sha256', 'out-dir', 'profile-dir', 'chrome',
    ...Object.keys(DEFAULT_T).map((k) => `t-${k}`)]);
  const a = {};
  for (let i = 0; i < argv.length; i++) {
    const x = argv[i];
    if (!x.startsWith('--') || !known.has(x.slice(2))) throw new DriverError(64, 'args', `未知參數 ${x.slice(0, 40)}`);
    const v = argv[++i];
    if (v === undefined) throw new DriverError(64, 'args', `參數 ${x} 缺少值`);
    a[x.slice(2)] = v;
  }
  for (const k of ['base-url', 'token-file', 'task-file', 'out-dir', 'profile-dir', 'chrome']) {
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
  // 先處理輸出目錄，這樣後面的 64 才能寫進 result.json（只在它合格時）
  const out = path.resolve(a['out-dir']);
  let outValid = false;
  try { outValid = fs.statSync(out).isDirectory() && fs.readdirSync(out).length === 0; } catch { outValid = false; }
  if (outValid) outDir = out;
  if (!outValid) throw new DriverError(64, 'args', '--out-dir 必須是已存在而且是空的目錄');

  const hasNonce = Object.hasOwn(a, 'nonce');
  const hasSha = Object.hasOwn(a, 'task-sha256');
  if (hasNonce && hasSha) throw new DriverError(64, 'args', '--nonce 與 --task-sha256 不可同時使用');
  if (!hasNonce && !hasSha) throw new DriverError(64, 'args', '必須提供 --nonce 或 --task-sha256');
  if (hasNonce && !a.nonce) throw new DriverError(64, 'args', '缺少 --nonce');
  if (hasSha && !/^[0-9a-f]{64}$/.test(a['task-sha256'])) throw new DriverError(64, 'args', '--task-sha256 必須是 64 位小寫十六進位字元');

  try { TOKEN = fs.readFileSync(a['token-file'], 'utf8').trim(); } catch { throw new DriverError(64, 'args', '無法讀取 --token-file'); }
  if (!TOKEN) throw new DriverError(64, 'args', '--token-file 是空的');

  let rawTaskBuf;
  try { rawTaskBuf = fs.readFileSync(a['task-file']); } catch { throw new DriverError(64, 'args', '無法讀取 --task-file'); }
  const taskRawSha256 = crypto.createHash('sha256').update(rawTaskBuf).digest('hex');
  let taskText = rawTaskBuf.toString('utf8');
  taskText = hasSha
    ? taskText.replace(/\r\n?/g, '\n').trim()
    : taskText.replace(/\r\n/g, '\n').replace(/\n+$/, '');
  if (!taskText.trim()) throw new DriverError(64, 'args', '--task-file 是空的');
  if (hasNonce && !taskText.includes(a.nonce)) throw new DriverError(64, 'args', '任務文字不含 --nonce');
  const taskSha256 = crypto.createHash('sha256').update(Buffer.from(taskText, 'utf8')).digest('hex');
  if (hasSha && taskSha256 !== a['task-sha256']) throw new DriverError(64, 'args', `任務文字 SHA-256 不符（預期 ${a['task-sha256']}，實際 ${taskSha256}）`);

  let base;
  try { base = new URL(a['base-url']); } catch { throw new DriverError(64, 'args', '--base-url 不是有效網址'); }
  if (!/^https?:$/.test(base.protocol) || base.hash || base.username || base.password) throw new DriverError(64, 'args', '--base-url 必須是 http(s) 網址，且不含 # 與帳密');
  if (a['base-url'].includes(TOKEN)) throw new DriverError(64, 'args', '--base-url 不得含 token');

  const profile = path.resolve(a['profile-dir']);
  if (!/^[\x21-\x7e]+$/.test(profile)) throw new DriverError(64, 'args', '--profile-dir 只能有 ASCII 可見字元且不含空白');
  if (fs.existsSync(profile)) throw new DriverError(64, 'args', '--profile-dir 已存在');
  if (!fs.existsSync(path.dirname(profile))) throw new DriverError(64, 'args', '--profile-dir 的上層目錄不存在');

  return {
    base,
    taskText,
    nonce: hasNonce ? a.nonce : null,
    taskSha256: hasSha ? taskSha256 : null,
    taskRawSha256: hasSha ? taskRawSha256 : null,
    profile,
    chrome: a.chrome,
    t: a.t,
  };
}

// ---------- 中止（INT／TERM） ----------
let abortReject;
const abortP = new Promise((_, rej) => { abortReject = rej; });
abortP.catch(() => {});
// abortError：收到訊號後不是 null。guard 只讓等待的一方提早離開，不會取消已經在執行的流程；
// 所以會對頁面做事的流程（sendMessage）在開始每個操作之前自己檢查 abortError。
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
  const argv = ['--headless', '--no-first-run', '--no-default-browser-check', '--disable-background-networking',
    '--disable-component-update', '--disable-sync', '--disable-extensions', '--disable-default-apps',
    '--password-store=basic', '--use-mock-keychain', '--remote-debugging-port=0', `--user-data-dir=${ctx.profile}`, 'about:blank'];
  // Chrome 的 stderr 直接寫檔：程式被強制終止時 Chrome 不會因為管道斷掉而一起結束
  const errFd = fs.openSync(path.join(outDir, 'chrome.stderr.log'), 'w');
  const child = spawn(ctx.chrome, argv, { detached: true, stdio: ['ignore', 'ignore', errFd] });
  fs.closeSync(errFd);
  B.child = child;
  child.on('error', (e) => { B.spawnError = e; });
  child.on('exit', (code, sig) => { B.exited = { code, sig }; });
  B.pgid = child.pid || null;
  // spawn 回傳後立刻登記身分，在等待 Chrome 就緒之前完成
  writeAtomic(path.join(outDir, 'browser.json'), JSON.stringify({
    pid: child.pid ?? null, pgid: child.pid ?? null, profile_dir: ctx.profile, chrome_path: ctx.chrome, argv: [ctx.chrome, ...argv], started_at: iso(),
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
  // 先查詢再送訊號：程序都已退出時不對程序群組送任何訊號（群組編號可能已被別的程序重新使用）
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

// ---------- 聊天區讀取（只依賴角色與名稱） ----------
async function readChat(page, userText, knownCount, matchOpts = null) {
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
    const r = await page.evaluate(({ logEl, markers, statuses, userText, knownCount, matchOpts }) => {
      const strip = (s) => String(s || '').normalize('NFC').replace(/\s+/g, '');
      const want = strip(userText);
      // 只看「元素本身到聊天區根元素之間（不含根元素）」有沒有通報區；聊天區根元素自己的 aria-live（真實頁面是 off）不算
      const inLive = (el) => {
        for (let n = el; n && n !== logEl; n = n.parentElement) {
          if (n.matches('[role="status"],output')) return true;
          if (n.hasAttribute('aria-live') && n.getAttribute('aria-live') !== 'off') return true;
        }
        return false;
      };
      let matches;
      let hasTaskAnchors = false;
      if (matchOpts && matchOpts.mode === 'sha256') {
        const lineMark = /^[ \t]*(?:(?:[-*+•]|\d+[.)])[ \t]+|#{1,6}[ \t]+|>[ \t]*)/;
        const stripMd = (raw) => String(raw || '').normalize('NFC').replace(/\r\n?/g, '\n').split('\n').map((line) => {
          let s = line;
          for (;;) {
            const m = s.match(lineMark);
            if (!m) break;
            s = s.slice(m[0].length);
          }
          return s;
        }).join('\n').replace(/\*\*|__|`/g, '');
        const wantPlain = want;
        const wantNoMd = strip(stripMd(userText));
        const nonEmptyLines = stripMd(userText).split('\n').map((l) => strip(l)).filter(Boolean);
        const firstLine = nonEmptyLines[0] || '';
        const lastLine = nonEmptyLines[nonEmptyLines.length - 1] || '';
        const head = firstLine.slice(0, 40);
        const tail = lastLine.slice(-30);
        const owners = [...logEl.querySelectorAll('[role="img"][aria-label="gateway-owner"]')];
        const countM = (el) => markers.filter((x) => el.contains(x)).length;
        const hasOwner = (el) => owners.some((o) => el.contains(o));
        const assistantRoots = markers.map((m) => {
          let el = m;
          while (el.parentElement && el.parentElement !== logEl && logEl.contains(el.parentElement)) {
            const p = el.parentElement;
            if (countM(p) !== 1 || hasOwner(p)) break;
            el = p;
          }
          return el;
        });
        const inAssistant = (el) => assistantRoots.some((ar) => ar.contains(el));
        const isCandidate = (e) => {
          if (inLive(e) || inAssistant(e) || e.querySelector('[role="img"][aria-label="Assistant"]')) return false;
          const s = strip(e.textContent || '');
          if (!s) return false;
          if (head && !s.includes(head)) return false;
          if (tail && !s.includes(tail)) return false;
          return s === wantPlain || s === wantNoMd;
        };
        matches = [...logEl.querySelectorAll('*')].filter((e) =>
          isCandidate(e) && ![...e.querySelectorAll('*')].some((c) => isCandidate(c)));
        const nonLiveText = [...logEl.childNodes]
          .filter((n) => n.nodeType !== 1 || !inLive(n))
          .map((n) => n.textContent || '')
          .join('');
        const fullStripped = strip(nonLiveText);
        hasTaskAnchors = !!(head && tail && fullStripped.includes(head) && fullStripped.includes(tail));
      } else {
        matches = [...logEl.querySelectorAll('*')].filter((e) =>
          !inLive(e) && strip(e.textContent || '').includes(want) && ![...e.children].some((c) => strip(c.textContent || '').includes(want)));
      }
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
        const done = sts.find((s) => (s.textContent || '').trim().startsWith('已完成')) || null;
        let reply = null;
        if (done) {
          let anc = done.parentElement;
          let content = null;
          while (anc && scope.contains(anc)) {
            if ((anc.textContent || '').replace(done.textContent || '', '').trim()) { content = anc; break; }
            anc = anc.parentElement;
          }
          if (content) {
            if (matchOpts && matchOpts.mode === 'sha256') {
              const dmtAll = [content, ...content.querySelectorAll('[data-message-text]')].filter((el) =>
                el.hasAttribute('data-message-text') && !done.contains(el)
                && !statuses.some((s) => s.contains(el)));
              const dmt = dmtAll.filter((el) => !dmtAll.some((other) => other !== el && other.contains(el)));
              if (dmt.length > 0) {
                reply = dmt.map((el) => el.getAttribute('data-message-text') || '').join('\n');
              }
            }
            if (reply === null) {
              const full = content.innerText || '';
              const st = (done.innerText || '').trim();
              const idx = st ? full.lastIndexOf(st) : -1;
              reply = idx >= 0 ? full.slice(0, idx) + full.slice(idx + st.length) : full;
            }
          } else reply = '';
        }
        return { afterUser, text: scope.innerText || '', completedText: done ? (done.textContent || '').trim() : null, reply };
      });
      return { matchCount: matches.length, hasTaskAnchors, userSeen: !!U, assistants, logText: logEl.textContent || '' };
    }, { logEl, markers, statuses, userText, knownCount, matchOpts });
    return { logCount, ...r };
  } finally {
    await Promise.all(handles.map((h) => h.dispose().catch(() => {})));
  }
}
// 輪詢用：Playwright 在頁面重新渲染時可能丟錯，視為「這次沒讀到」
async function safeReadChat(page, userText, knownCount, matchOpts = null) {
  try { return await readChat(page, userText, knownCount, matchOpts); } catch { return null; }
}

// ---------- 送出訊息（規格「送出訊息」） ----------
async function locateTextbox(page, step) {
  const tb = page.getByRole('textbox', { name: '對話輸入框', exact: true });
  const n = await tb.count();
  if (n !== 1) throw new DriverError(49, step, `輸入框數量不是 1（${n}）`);
  return tb;
}
// 在頁面內解析：輸入框往上第一個含 button 的祖先＝輸入區；輸入區內文件順序最後一個 button＝送出按鈕。
// press=true 時，在同一次頁面執行內重新解析、檢查、按下，避免檢查與按下之間按鈕被重新渲染。
// deadline（毫秒時間戳，null＝沒有期限）只在 press=true 時有作用：在頁面內、click 之前用頁面的 Date.now() 再比對一次
// （Chrome 與本程式在同一台機器、讀同一個系統時鐘）。這次呼叫即使被延後執行，期限到了以後也不會按下，回傳 late=true。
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

// deadline：所屬步驟的共用期限（毫秒時間戳）。null＝這次送出沒有共用期限（task 步驟，行為與先前相同）。
// 有期限時，期限到了以後不填入、不按下送出：
//   ・每個頁面操作之前先檢查期限，並把剩餘時間當成該操作的 timeout 交給 Playwright（由它自己停止等待，不是在外層包逾時）；
//   ・按下那一次，期限另外傳進頁面，在 click 之前再比對一次（見 inspectSend）；
//   ・按下後等待接收的時間不超過期限，不保留最少秒數。
// 收到 INT／TERM 之後（abortError 不是 null），不論有沒有期限，都不再開始任何頁面操作，包含填入與按下送出：
//   ・每個頁面操作之前先檢查 abortError；檢查與呼叫該操作在同一段同步程式內，訊號處理函式不會插在兩者之間；
//   ・「按下送出」在呼叫前把 rec.send_dispatch 記為 dispatched_unconfirmed，收到頁面的結果後才改成 pressed／not_pressed。
//     呼叫之後才收到訊號時，這個操作已經交給瀏覽器，本程式無法收回，也不會再呼叫第二次。
async function sendMessage({ page, text, step, failCode, acceptS, rec, knownCount, deadline = null, matchOpts = null }) {
  const leftMs = () => (deadline === null ? Infinity : deadline - Date.now());
  const checkDue = (doing) => {
    if (abortError) {
      log(`已收到中止訊號（${abortError.message}）：${step} 停在「${doing}」之前，沒有開始這個操作`);
      throw abortError;
    }
    if (leftMs() <= 0) throw new DriverError(failCode, step, `步驟期限已到（${doing}），不送出`);
  };
  // ms 是這個操作原本的上限（undefined＝原本不限）。剩餘時間比它短時改用剩餘時間；Playwright 的 0 代表不限，所以最少 1 毫秒。
  // 因為期限而縮短的 timeout 到了，就是期限到了（不看兩邊計時器差的那幾毫秒）。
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
  // 1. 目前沒有回合在進行
  const before = await run('讀取送出按鈕', undefined, (o) => readSendButton(tb, o));
  if (!before) throw new DriverError(49, step, '輸入區內找不到按鈕');
  if (before.name.includes('停止')) throw new DriverError(49, step, `送出位置顯示「${before.name}」，不按`);
  rec.send_button_disabled_name = before.name;
  // 2. 填入並確認輸入框的值
  await run('填入文字', 10000, (o) => tb.fill(text, o));
  const val = await run('確認輸入框的值', undefined, (o) => tb.evaluate((e) => (e.value !== undefined ? e.value : e.innerText), undefined, o));
  if (val.replace(/\r\n/g, '\n') !== text) throw new DriverError(failCode, step, '輸入框的值與要送的文字不同');
  // 3. 等送出按鈕變成可按（重新渲染後），最多 5 秒；仍不符就不按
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
  // 4. 15 秒內（有期限時不超過期限）：輸入框清空，而且聊天區出現新的含此文字的使用者訊息
  const limitS = Math.max(0, Math.min(acceptS, leftMs() / 1000));
  const accStep = beginStep(`${step}_accept`, limitS);
  const end = Date.now() + limitS * 1000;
  for (;;) {
    let emptied = false;
    const o = deadline === null ? undefined : { timeout: Math.max(1, Math.ceil(end - Date.now())) };
    try { emptied = (await tb.evaluate((e) => (e.value !== undefined ? e.value : e.innerText), undefined, o)) === ''; } catch { /* 重新渲染 */ }
    const chatNow = await safeReadChat(page, text, knownCount, matchOpts);
    if (matchOpts && matchOpts.mode === 'sha256' && chatNow && chatNow.matchCount > 1) {
      endStep(accStep, false);
      throw new DriverError(48, step, '偵測到重複送件：聊天區出現多個相同任務訊息');
    }
    if (emptied && chatNow && chatNow.userSeen) { endStep(accStep, true); return chatNow; }
    if (Date.now() >= end) {
      endStep(accStep, false);
      throw new DriverError(failCode, step, `按下後 ${limitS} 秒內沒有被接收（輸入框清空=${emptied}，使用者訊息=${!!(chatNow && chatNow.userSeen)}）`);
    }
    await sleep(200);
  }
}

// ---------- 存檔與 token 檢查（4.6） ----------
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
    tc[k] = hit; // true＝含 token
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

// ---------- spawn 前等待聊天區時的快照（token 規則同 saveArtifacts；失敗只記 driver.log，不讓流程失敗） ----------
async function saveWaitSnap(tag) {
  const page = B.page;
  const rec = { at: iso(), log_count: null, textbox_count: null, pathname: null, ready_attr: null, token_found: false, files: [] };
  const texts = {};
  const grab = async (label, fn) => {
    try { return await withTimeout(fn(), 5000, label); } catch (e) { log(`等待快照 ${tag}：${label} 失敗：${e.message.split('\n')[0]}`); return null; }
  };
  rec.log_count = await grab('log_count', () => page.getByRole('log', { name: '聊天', exact: true }).count());
  rec.textbox_count = await grab('textbox_count', () => page.getByRole('textbox', { name: '對話輸入框', exact: true }).count());
  rec.pathname = await grab('pathname', () => page.evaluate(() => location.pathname));
  rec.ready_attr = await grab('ready_attr', () => page.evaluate(() => { const e = document.querySelector('[data-openclaw-ready]'); return e ? e.getAttribute('data-openclaw-ready') : null; }));
  texts.page_text = await grab('page_text', () => page.evaluate(() => document.body ? document.body.innerText : ''));
  texts.input_values = await grab('input_values', () => page.evaluate(() => [...document.querySelectorAll('input,textarea,select,[contenteditable]')].map((e) => (e.value !== undefined ? e.value : e.innerText)).join('\n')));
  texts.aria_snapshot = await grab('aria_snapshot', () => page.locator('body').ariaSnapshot({ mode: 'ai', timeout: 5000 }));
  rec.token_found = Object.values(texts).some((v) => typeof v === 'string' && (v.includes(TOKEN) || v.includes(encodeURIComponent(TOKEN))));
  // 寫檔失敗（磁碟滿、權限等）也只記 driver.log：該檔不列入 files 與 result.artifacts，流程照常繼續
  const put = (name, write) => {
    try { write(); } catch (e) { log(`等待快照 ${tag}：寫入 ${name} 失敗：${String(e && e.message).split('\n')[0]}`); return; }
    if (!result.artifacts.includes(name)) result.artifacts.push(name);
    rec.files.push(name);
  };
  if (typeof texts.aria_snapshot === 'string') {
    put(`spawn-wait-${tag}.aria.yml`, () => writeOut(`spawn-wait-${tag}.aria.yml`, texts.aria_snapshot));
  }
  if (!rec.token_found && Object.values(texts).every((v) => typeof v === 'string')) {
    const png = await grab('screenshot', () => page.screenshot({ timeout: 5000 }));
    if (png) put(`spawn-wait-${tag}.png`, () => fs.writeFileSync(path.join(outDir, `spawn-wait-${tag}.png`), png));
  }
  return rec;
}

// ---------- 主流程 ----------
// 先檢查期限、再讀取；讀取途中期限到了，這次讀到的結果不算（期限到了以後不回傳成立）
async function waitUntil(deadline, fn, intervalMs = 250) {
  while (Date.now() < deadline) {
    const v = await fn();
    if (Date.now() >= deadline) break;
    if (v) return v;
    await sleep(intervalMs);
  }
  return null;
}

async function runMain(ctx) {
  const { t, taskText, nonce, taskSha256 } = ctx;
  const matchOpts = taskSha256 ? { mode: 'sha256', taskSha256 } : null;
  let replyText = null;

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

  // spawn
  s = beginStep('spawn', t.spawn);
  result.failed_step = 'spawn';
  try {
    const deadline = Date.now() + t.spawn * 1000;
    let pre = await safeReadChat(B.page, SPAWN_TEXT, null);
    result.spawn.chat_wait = { waited: false };
    if (!pre || pre.logCount !== 1) {
      // 頁面可能還在載入（例如根路徑換成 /chat/<agentId>、語系載入前名稱是英文）：與送件共用同一個期限等待唯一的聊天區
      const waitStart = Date.now();
      let lastCount = pre ? pre.logCount : null;
      const cw = result.spawn.chat_wait = { waited: true, waited_ms: null, first: null, end: null };
      cw.first = await saveWaitSnap('first');
      pre = await waitUntil(deadline, async () => {
        const c = await safeReadChat(B.page, SPAWN_TEXT, null);
        if (c) lastCount = c.logCount;
        return c && c.logCount === 1 ? c : null;
      });
      cw.waited_ms = Date.now() - waitStart;
      cw.end = await saveWaitSnap('end');
      if (!pre) throw new DriverError(43, 'spawn', `${t.spawn} 秒內沒有出現唯一的聊天區（log「聊天」；最後讀到 ${lastCount === null ? '無法讀取' : `${lastCount} 個`}）`);
    }
    const knownCount = pre.matchCount;
    // 期限交給 sendMessage：送出前（含等待結束快照之後）、填入、等按鈕、按下、等接收都受同一個期限限制
    await sendMessage({ page: B.page, text: SPAWN_TEXT, step: 'spawn', failCode: 43, acceptS: t.accept, rec: result.spawn, knownCount, deadline });
    // 關聯條件（afterUser）不變；下面兩個旗標只用來讓失敗原因清楚，絕不據此判定成功
    const found = await waitUntil(deadline, async () => {
      const c = await safeReadChat(B.page, SPAWN_TEXT, knownCount);
      if (!c || !c.assistants) return null;
      if (!c.userSeen) result.spawn.user_message_lost = true;
      if (c.assistants.some((a) => !a.afterUser && a.text.includes('Spawned ACP session'))) result.spawn.unassociated_spawn_reply_seen = true;
      return c.assistants.find((a) => a.afterUser && a.text.includes('Spawned ACP session')) || null;
    });
    if (!found) {
      const lost = result.spawn.user_message_lost ? '；本次使用者訊息在接收後從聊天區消失' + (result.spawn.unassociated_spawn_reply_seen ? '，且出現與本次使用者訊息無關聯的 Spawned ACP session 回覆（不採用）' : '') : '';
      throw new DriverError(43, 'spawn', `${t.spawn} 秒內沒有出現含 Spawned ACP session 的 Assistant 訊息${lost}`);
    }
    const m = found.text.match(/Spawned ACP session\s+(agent:[^\s()]+)/);
    if (!m) throw new DriverError(43, 'spawn', '找不到工作階段 key');
    result.spawn.session_key = m[1];
    log(`spawn 完成 key=${m[1]}`);
    endStep(s, true);
  } catch (e) { endStep(s, false); throw e; }

  // task
  s = beginStep('task', t.accept + t.turn);
  result.failed_step = 'task';
  result.task.nonce = nonce;
  if (taskSha256) {
    result.task.task_sha256 = taskSha256;
    result.task.task_raw_sha256 = ctx.taskRawSha256;
  }
  try {
    const pre = await safeReadChat(B.page, taskText, 0, matchOpts);
    if (!pre || pre.logCount !== 1) throw new DriverError(44, 'task', '找不到唯一的聊天區（log「聊天」）');
    if (matchOpts) {
      if (pre.matchCount > 0 || pre.hasTaskAnchors) throw new DriverError(48, 'task', '送任務前聊天區已有本次任務內容（疑似重複或殘留）');
    } else if (pre.logText.includes(nonce)) {
      throw new DriverError(48, 'task', '送任務前聊天區已有本次代碼');
    }
    const knownCount = pre.matchCount;
    const sent = await sendMessage({ page: B.page, text: taskText, step: 'task', failCode: 44, acceptS: t.accept, rec: result.task, knownCount, matchOpts });
    if (matchOpts && sent.matchCount !== 1) throw new DriverError(48, 'task', `偵測到重複送件：聊天區出現 ${sent.matchCount} 個相同任務訊息`);
    result.task.user_message_seen = !!sent.userSeen;

    const turn = beginStep('task_turn', t.turn);
    let done = null;
    try {
      done = await waitUntil(Date.now() + t.turn * 1000, async () => {
        const c = await safeReadChat(B.page, taskText, knownCount, matchOpts);
        if (!c) return null;
        if (matchOpts && c.matchCount > 1) throw new DriverError(48, 'task', '偵測到重複送件：聊天區出現多個相同任務訊息');
        if (!c.assistants) return null;
        if (matchOpts && (c.matchCount !== 1 || !c.userSeen)) return null;
        return c.assistants.find((a) => a.afterUser && a.completedText) || null;
      });
    } catch (e) { endStep(turn, false); throw e; }
    if (!done) { endStep(turn, false); throw new DriverError(45, 'task', `${t.turn} 秒內沒有出現排在本次使用者訊息之後、且訊息內帶「已完成」狀態的 Assistant 訊息`); }
    endStep(turn, true);
    result.task.completed_status_text = done.completedText;

    // 連續兩次讀到相同內容才擷取
    const stabEnd = Date.now() + Math.max(5, t.turn) * 1000;
    let prev = null;
    let cur = null;
    for (;;) {
      await sleep(500);
      const c = await safeReadChat(B.page, taskText, knownCount, matchOpts);
      if (matchOpts && c && c.matchCount > 1) throw new DriverError(48, 'task', '偵測到重複送件：聊天區出現多個相同任務訊息');
      const a = (c && c.assistants && (!matchOpts || (c.matchCount === 1 && c.userSeen)))
        ? c.assistants.find((x) => x.afterUser && x.completedText)
        : null;
      if (a) {
        const sig = JSON.stringify([a.reply, a.completedText]);
        if (prev === sig) { cur = a; break; }
        prev = sig;
      } else prev = null;
      if (Date.now() >= stabEnd) throw new DriverError(45, 'task', '完成狀態出現後回覆內容一直在變動，沒有穩定');
    }
    const full = cur.reply || '';
    const mark = full.match(SESSION_IDS_RE);
    if (!mark) throw new DriverError(46, 'task', '回覆中找不到 Session ids resolved 段落');
    const reply = full.slice(0, mark.index).trim();
    const ids = full.slice(mark.index).match(IDS_PARSE_RE);
    if (!reply) throw new DriverError(46, 'task', '回覆全文是空的');
    if (!ids) throw new DriverError(46, 'task', 'Session ids 段落無法解析');
    result.task.acpx_session_id = ids[1];
    result.task.acpx_record_id = ids[2];
    replyText = reply;
    result.task.reply_chars = reply.length;
    if (ids[2] !== result.spawn.session_key) throw new DriverError(46, 'task', `acpx record id 與 spawn 的 key 不同（${ids[2]} ≠ ${result.spawn.session_key}）`);
    endStep(s, true);
  } catch (e) { if (s.ok === null) endStep(s, false); throw e; }

  // save
  s = beginStep('save', t.save);
  result.failed_step = 'save';
  try {
    await withTimeout(saveArtifacts(replyText), t.save * 1000, 'save');
    endStep(s, true);
  } catch (e) {
    endStep(s, false);
    if (e instanceof DriverError) throw e;
    throw new DriverError(50, 'save', `存檔失敗：${e.message}`);
  }
  result.failed_step = null;
  return replyText;
}

async function main() {
  let ctx = null;
  let err = null;
  try {
    ctx = validateArgs(parseArgs(process.argv.slice(2)));
    result.task.nonce = ctx.nonce;
    if (ctx.taskSha256) {
      result.task.task_sha256 = ctx.taskSha256;
      result.task.task_raw_sha256 = ctx.taskRawSha256;
    }
    try { result.versions.playwright_core = JSON.parse(fs.readFileSync(new URL('./node_modules/playwright-core/package.json', import.meta.url), 'utf8')).version; } catch { /* 只記錄 */ }
    await guard(runMain(ctx));
  } catch (e) {
    err = e;
  }

  let code = 0;
  if (err) {
    if (err instanceof DriverError) { code = err.code; result.failed_step = err.step === 'signal' ? (result.failed_step || 'signal') : err.step; }
    else { code = 1; }
    result.error = redact(err instanceof Error ? err.message : String(err));
    log(`失敗 exit=${code} step=${result.failed_step} ${result.error}`);
    if (!(err instanceof DriverError) && err && err.stack) log(err.stack);
  }

  if (outDir) {
    // 失敗時也盡量存下截圖、快照與聊天區 HTML
    if (err && B.page && !saveDone) {
      try { await withTimeout(saveArtifacts(null), 10000, 'save(失敗後)'); }
      catch (e) {
        if (e instanceof DriverError && e.code === 47) { result.error = `${result.error}（另外：頁面內容含 token，原失敗碼 ${code}）`; code = 47; }
        else log(`失敗後存檔不完整：${redact(e.message)}`);
      }
    }
    const info = await closeBrowser();
    result.browser = { ...result.browser, ...info };
    // 按下送出的操作已交給瀏覽器、到這裡還沒有收到結果：無法確認有沒有按下，記為可能已送出（本程式不重送）
    result.possibly_sent = ['spawn', 'task'].filter((k) => result[k].send_dispatch === 'dispatched_unconfirmed');
    if (result.possibly_sent.length > 0) {
      const note = `${result.possibly_sent.join('、')} 的按下送出已交給瀏覽器、沒有收到結果：可能已送出，不得重送`;
      result.error = result.error ? `${result.error}（另外：${note}）` : note;
      log(note);
    }
    if (!info.closed_confirmed) log(`瀏覽器沒有確認退出 leftover=${info.leftover_pids.join(',')}`);
    if (code === 0 && !info.closed_confirmed) { code = 70; result.failed_step = 'close'; result.error = '瀏覽器程序沒有確認全部退出'; }
    // Chrome 自己寫的 stderr 檔也要遮蔽
    try {
      const f = path.join(outDir, 'chrome.stderr.log');
      if (fs.existsSync(f)) fs.writeFileSync(f, redact(fs.readFileSync(f, 'utf8')));
    } catch { /* 只是遮蔽 */ }
    for (const n of ['chrome.stderr.log', 'driver.log']) if (fs.existsSync(path.join(outDir, n)) && !result.artifacts.includes(n)) result.artifacts.push(n);
    result.exit_code = code;
    result.total_ms = Date.now() - T0;
    try { writeAtomic(path.join(outDir, 'result.json'), redact(JSON.stringify(result, null, 2))); } catch (e) { process.stderr.write(`無法寫入 result.json：${redact(e.message)}\n`); }
  } else {
    result.exit_code = code;
  }
  if (code !== 0) process.stderr.write(redact(`b2_ui_driver: exit=${code} step=${result.failed_step} ${result.error || ''}\n`));
  process.stdout.write(redact(`b2_ui_driver: exit_code=${code} failed_step=${result.failed_step}\n`));
  process.exit(code);
}

main();
