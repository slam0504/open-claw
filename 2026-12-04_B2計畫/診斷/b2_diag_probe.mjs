#!/usr/bin/env node
// B2 診斷：首則使用者訊息保存 —— 瀏覽器端觀察程式（規格：診斷計畫_首則使用者訊息保存_v3.md 第 4、7.1、8.3 節；介面規格.md 第 2、3 節）
//
// 只負責：依訊息清單逐則送出、每秒取樣、判斷何時可以送下一則（C1–C3）、在指定時機呼叫快照掛勾、保存證據。
// 不判讀 sqlite 與 Gateway 紀錄；不做 B2 成功與否的判定（`b2_after_user_would_pass` 只是同一份 DOM 上的觀察值）。
//
// 用法：
//   node b2_diag_probe.mjs --base-url <url> --token-file <f> --messages-file <json> --out-dir <dir>
//        --profile-dir <dir> --chrome <path> --snapshot-cmd <path> [--t-connect 60] [--t-hook 40] [--t-post 15]
//   --t-hook：每次快照掛勾的上限秒數（預設 40，規格值）；--t-post：完成後繼續觀察的秒數（預設 15，規格值）。
//   後兩個只是讓離線測試縮短時間用，正式流程（b2_diag.sh）不傳，使用規格預設值。
//
// 退出碼：0 所有訊息都完成；60 某則未按下或未完成而停止；61 頁面未顯示「已連線」；62 Chrome 啟動或連線失敗；
//        63 輸出含 token；64 參數錯誤；70 瀏覽器程序沒有確認退出（只在其他步驟都成功時）；130／143 INT／TERM；1 未預期的錯誤。
//
// 從 ../ui-driver/b2_ui_driver.mjs（SHA-256 20973a8f…3398）複製的函式：
//   逐字複製：readChat（用 diff 比對）
//   內容不變：redact、writeAtomic、guard、sleep、withTimeout、psList、hasProfileArg、leftoverPids、launchChrome、closeBrowser、inspectSend（只刪註解）
//   只改名稱或退出碼：log／writeOut（記錄檔 driver.log → probe.log）、connectChrome（40→62）、locateTextbox（49→60）、
//     saveArtifacts（47→63；參數改名 replyTextArg，因為這支程式有模組層的 replyText）、waitUntil（刪註解）
//   改寫：sendMessage → fillAndPress（只留第 1–3 步與按下；拿掉第 4 步「接收判定」與期限參數；退出碼 49／failCode → 60）

import { spawn, execFileSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';

// playwright-core 放在 ../ui-driver/node_modules；不安裝新套件，用該目錄的解析規則載入
const require = createRequire(new URL('../ui-driver/package.json', import.meta.url));
const { chromium } = require('playwright-core');

const SESSION_IDS_RE = /⚙️?\s*Session ids resolved\./;
const IDS_PARSE_RE = /acpx session id:\s*([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\s+acpx record id:\s*(\S+)/;
const SPAWNED_RE = /Spawned ACP session\s+(agent:[^\s()]+)/;

const C2_HOLD_MS = 5000; // 計畫 4.3：第一次符合到最近一次符合，實際經過至少 5000 毫秒
const SAMPLE_INTERVAL_MS = 1000;
const READ_TIMEOUT_MS = 3000; // 每項讀取的逾時；逾時視為「無法判定」
const PRE_READ_WAIT_MS = 30000; // 按下前等聊天區唯一出現的上限（規格沒有定；取保守值）
const ID_RE = /^[A-Za-z0-9_-]{1,40}$/;
const KINDS = new Set(['text', 'doctor', 'spawn', 'task']);

class DriverError extends Error {
  constructor(code, step, message) { super(message); this.code = code; this.step = step; }
}

// ---------- 全域狀態 ----------
const T0 = Date.now();
let TOKEN = '';
let outDir = null;
const result = {
  exit_code: null, stopped_at: null, reason: null, failed_step: null, error: null,
  diagnostic_only: true, // 診斷程式的結果：不是 B2 成功與否的判定
  browser: { closed_confirmed: null, leftover_pids: [] },
  versions: { node: process.version, playwright_core: null, chrome: null },
  spawn: { session_key: null, b2_after_user_would_pass: null },
  task: { nonce: null, acpx_session_id: null, acpx_record_id: null, reply_chars: null },
  possibly_sent: [],
  token_checks: {}, artifacts: [],
};
const timeline = { messages: [], snapshots: [] };
let replyText = null;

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
  if (outDir) { try { fs.appendFileSync(path.join(outDir, 'probe.log'), line); } catch { /* 記錄失敗不影響流程 */ } }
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
const firstLine = (s) => String(s).split('\n')[0].slice(0, 200);

// ---------- 參數 ----------
const DEFAULT_T = { connect: 60, hook: 40, post: 15 };
function parseArgs(argv) {
  const known = new Set(['base-url', 'token-file', 'messages-file', 'out-dir', 'profile-dir', 'chrome', 'snapshot-cmd',
    ...Object.keys(DEFAULT_T).map((k) => `t-${k}`)]);
  const a = {};
  for (let i = 0; i < argv.length; i++) {
    const x = argv[i];
    if (!x.startsWith('--') || !known.has(x.slice(2))) throw new DriverError(64, 'args', `未知參數 ${x.slice(0, 40)}`);
    const v = argv[++i];
    if (v === undefined) throw new DriverError(64, 'args', `參數 ${x} 缺少值`);
    a[x.slice(2)] = v;
  }
  for (const k of ['base-url', 'token-file', 'messages-file', 'out-dir', 'profile-dir', 'chrome', 'snapshot-cmd']) {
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

  let messages;
  try { messages = JSON.parse(fs.readFileSync(a['messages-file'], 'utf8')); } catch { throw new DriverError(64, 'args', '無法讀取或解析 --messages-file（需要 JSON）'); }
  if (!Array.isArray(messages) || messages.length === 0) throw new DriverError(64, 'args', '--messages-file 必須是非空陣列');
  const seen = new Set();
  for (const [i, m] of messages.entries()) {
    const where = `--messages-file 第 ${i + 1} 則`;
    if (!m || typeof m !== 'object') throw new DriverError(64, 'args', `${where}不是物件`);
    if (typeof m.id !== 'string' || !ID_RE.test(m.id)) throw new DriverError(64, 'args', `${where}的 id 只能是英數、底線、連字號（1–40 字）`);
    if (seen.has(m.id)) throw new DriverError(64, 'args', `${where}的 id 重複`);
    seen.add(m.id);
    if (!KINDS.has(m.kind)) throw new DriverError(64, 'args', `${where}的 kind 必須是 text／doctor／spawn／task`);
    if (typeof m.text !== 'string' || !m.text.trim()) throw new DriverError(64, 'args', `${where}的 text 是空的`);
    if (!(typeof m.timeout_s === 'number' && Number.isFinite(m.timeout_s) && m.timeout_s > 0)) throw new DriverError(64, 'args', `${where}的 timeout_s 必須是正數`);
    if (m.kind === 'task') {
      if (typeof m.nonce !== 'string' || !m.nonce) throw new DriverError(64, 'args', `${where}是 task，需要 nonce`);
      if (!m.text.includes(m.nonce)) throw new DriverError(64, 'args', `${where}的 text 不含 nonce`);
    }
  }

  let base;
  try { base = new URL(a['base-url']); } catch { throw new DriverError(64, 'args', '--base-url 不是有效網址'); }
  if (!/^https?:$/.test(base.protocol) || base.hash || base.username || base.password) throw new DriverError(64, 'args', '--base-url 必須是 http(s) 網址，且不含 # 與帳密');
  if (a['base-url'].includes(TOKEN)) throw new DriverError(64, 'args', '--base-url 不得含 token');

  const profile = path.resolve(a['profile-dir']);
  if (!/^[\x21-\x7e]+$/.test(profile)) throw new DriverError(64, 'args', '--profile-dir 只能有 ASCII 可見字元且不含空白');
  if (fs.existsSync(profile)) throw new DriverError(64, 'args', '--profile-dir 已存在');
  if (!fs.existsSync(path.dirname(profile))) throw new DriverError(64, 'args', '--profile-dir 的上層目錄不存在');

  const hook = path.resolve(a['snapshot-cmd']);
  try { if (!fs.statSync(hook).isFile()) throw new Error('not file'); fs.accessSync(hook, fs.constants.X_OK); } catch { throw new DriverError(64, 'args', '--snapshot-cmd 必須是存在且可執行的檔案'); }

  return { base, messages, profile, chrome: a.chrome, hook, t: a.t };
}

// ---------- 中止（INT／TERM） ----------
let abortReject;
const abortP = new Promise((_, rej) => { abortReject = rej; });
abortP.catch(() => {});
// abortError：收到訊號後不是 null。guard 只讓等待的一方提早離開，不會取消已經在執行的流程；
// 所以會對頁面做事的流程在開始每個操作之前自己檢查 abortError（checkAbort），而且「讀不到→記為 null」的 catch 一律先放行訊號。
let abortError = null;
function installSignalHandlers() {
  for (const [sig, code] of [['SIGINT', 130], ['SIGTERM', 143]]) {
    process.on(sig, () => {
      if (abortError) return;
      abortError = new DriverError(code, 'signal', `收到 ${sig}`);
      abortReject(abortError);
    });
  }
}
function checkAbort(doing) {
  if (abortError) {
    log(`已收到中止訊號（${abortError.message}）：停在「${doing}」之前，沒有開始這個操作`);
    throw abortError;
  }
}
const guard = (p) => Promise.race([p, abortP]);
const sleep = (ms) => guard(new Promise((r) => setTimeout(r, ms)));
function withTimeout(p, ms, label) {
  let t;
  const timeout = new Promise((_, rej) => { t = setTimeout(() => rej(new Error(`${label} 逾時`)), ms); });
  return guard(Promise.race([p, timeout])).finally(() => clearTimeout(t));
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
    if (B.spawnError) throw new DriverError(62, 'launch', `無法啟動 Chrome：${B.spawnError.code || B.spawnError.message}`);
    if (B.exited) throw new DriverError(62, 'launch', `Chrome 提早結束 code=${B.exited.code} signal=${B.exited.sig}`);
    try {
      const first = fs.readFileSync(portFile, 'utf8').split('\n')[0].trim();
      if (/^\d+$/.test(first)) { port = first; break; }
    } catch { /* 尚未產生 */ }
    await sleep(100);
  }
  if (!port) throw new DriverError(62, 'launch', 'Chrome 在時限內沒有就緒（沒有 DevToolsActivePort）');
  const left = Math.max(1000, deadline - Date.now());
  try {
    B.browser = await withTimeout(chromium.connectOverCDP(`http://127.0.0.1:${port}`, { timeout: left }), left + 500, 'connectOverCDP');
    B.context = await withTimeout(B.browser.newContext({ locale: 'zh-TW' }), 10000, 'newContext');
    B.page = await withTimeout(B.context.newPage(), 10000, 'newPage');
  } catch (e) {
    if (e instanceof DriverError) throw e;
    throw new DriverError(62, 'launch', `CDP 連線失敗：${e.message}`);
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
      const strip = (s) => s.replace(/\s+/g, '');
      const want = strip(userText);
      // 只看「元素本身到聊天區根元素之間（不含根元素）」有沒有通報區；聊天區根元素自己的 aria-live（真實頁面是 off）不算
      const inLive = (el) => {
        for (let n = el; n && n !== logEl; n = n.parentElement) {
          if (n.matches('[role="status"],output')) return true;
          if (n.hasAttribute('aria-live') && n.getAttribute('aria-live') !== 'off') return true;
        }
        return false;
      };
      const matches = [...logEl.querySelectorAll('*')].filter((e) =>
        !inLive(e) && strip(e.textContent || '').includes(want) && ![...e.children].some((c) => strip(c.textContent || '').includes(want)));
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
            const full = content.innerText || '';
            const st = (done.innerText || '').trim();
            const idx = st ? full.lastIndexOf(st) : -1;
            reply = idx >= 0 ? full.slice(0, idx) + full.slice(idx + st.length) : full;
          } else reply = '';
        }
        return { afterUser, text: scope.innerText || '', completedText: done ? (done.textContent || '').trim() : null, reply };
      });
      return { matchCount: matches.length, userSeen: !!U, assistants, logText: logEl.textContent || '' };
    }, { logEl, markers, statuses, userText, knownCount });
    return { logCount, ...r };
  } finally {
    await Promise.all(handles.map((h) => h.dispose().catch(() => {})));
  }
}

// ---------- 輸入區（與 driver 相同的辨識規則） ----------
async function locateTextbox(page, step) {
  const tb = page.getByRole('textbox', { name: '對話輸入框', exact: true });
  const n = await tb.count();
  if (n !== 1) throw new DriverError(60, step, `輸入框數量不是 1（${n}）`);
  return tb;
}
// 在頁面內解析：輸入框往上第一個含 button 的祖先＝輸入區；輸入區內文件順序最後一個 button＝送出按鈕。
// press=true 時，在同一次頁面執行內重新解析、檢查、按下，避免檢查與按下之間按鈕被重新渲染。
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

// 送出訊息的第 1–3 步（來自 driver 的 sendMessage），以及按下；不做第 4 步（接收判定）。
// 第 1 步：看到「停止」就不按。第 2 步：填入並核對輸入框的值。第 3 步：等送出按鈕可按（最多 5 秒），在頁面內重新檢查後才按下。
// 收到 INT／TERM 之後不再開始任何頁面操作：每個操作之前先檢查 abortError（檢查與呼叫在同一段同步程式內）；
// 「按下送出」在呼叫前把 rec.send_dispatch 記為 dispatched_unconfirmed，收到頁面的結果後才改成 pressed／not_pressed。
async function fillAndPress({ page, text, step, rec }) {
  const run = async (doing, ms, fn) => {
    checkAbort(doing);
    return fn(ms === undefined ? undefined : { timeout: ms });
  };
  checkAbort('找輸入框');
  const tb = await locateTextbox(page, step);
  // 1. 目前沒有回合在進行
  const before = await run('讀取送出按鈕', undefined, (o) => readSendButton(tb, o));
  if (!before) throw new DriverError(60, step, '輸入區內找不到按鈕');
  if (before.name.includes('停止')) throw new DriverError(60, step, `送出位置顯示「${before.name}」，不按`);
  rec.send_button_disabled_name = before.name;
  // 2. 填入並確認輸入框的值
  await run('填入文字', 10000, (o) => tb.fill(text, o));
  const val = await run('確認輸入框的值', undefined, (o) => tb.evaluate((e) => (e.value !== undefined ? e.value : e.innerText), undefined, o));
  if (val.replace(/\r\n/g, '\n') !== text) throw new DriverError(60, step, '輸入框的值與要送的文字不同');
  // 3. 等送出按鈕變成可按（重新渲染後），最多 5 秒；仍不符就不按
  const settleEnd = Date.now() + 5000;
  let st;
  for (;;) {
    st = await run('等送出按鈕可按', undefined, (o) => readSendButton(tb, o));
    if (st && st.visible && !st.disabled && !st.name.includes('停止')) break;
    if (Date.now() >= settleEnd) throw new DriverError(60, step, `送出按鈕不可按（${st ? `名稱「${st.name}」 visible=${st.visible} disabled=${st.disabled}` : '找不到'}）`);
    await sleep(100);
  }
  const press = await run('按下送出', undefined, (o) => {
    rec.send_dispatch = 'dispatched_unconfirmed';
    return pressSendButton(tb, null, o);
  });
  rec.send_dispatch = press && press.pressed ? 'pressed' : 'not_pressed';
  if (!press || !press.pressed) throw new DriverError(60, step, `按下前重新檢查不符${press ? `（名稱「${press.name}」 visible=${press.visible} disabled=${press.disabled}）` : ''}`);
  rec.send_button_pressed_name = press.name;
  log(`已按下送出按鈕（${step}）`);
}

// ---------- 存檔與 token 檢查 ----------
let saveDone = false;
async function saveArtifacts(replyTextArg) {
  if (saveDone) return;
  saveDone = true;
  const page = B.page;
  const tc = result.token_checks;
  const texts = {};
  if (replyTextArg !== null && replyTextArg !== undefined) texts.reply = replyTextArg;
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
  if (replyTextArg !== null && replyTextArg !== undefined) writeOut('reply.txt', replyTextArg);
  if (texts.aria_snapshot != null) writeOut('page.aria.yml', texts.aria_snapshot);
  if (texts.chat_html != null) writeOut('chat-log.html', texts.chat_html);
  if (page && !leak) {
    const png = await page.screenshot({ timeout: 10000 });
    fs.writeFileSync(path.join(outDir, 'page.png'), png);
    result.artifacts.push('page.png');
  } else if (leak) {
    log('頁面內容含 token：不存截圖，文字檔以遮蔽後的內容存檔');
  }
  if (leak) throw new DriverError(63, 'save', '頁面內容含 token');
}

async function waitUntil(deadline, fn, intervalMs = 250) {
  while (Date.now() < deadline) {
    const v = await fn();
    if (Date.now() >= deadline) break;
    if (v) return v;
    await sleep(intervalMs);
  }
  return null;
}

// ---------- 快照掛勾（介面規格第 2 節）：<可執行檔> <label>，上限 t.hook 秒；只記錄，不解讀內容 ----------
function runHook(ctx, label) {
  const rec = { label, started_at: iso(), ended_at: null, started_at_ms: Date.now(), ended_at_ms: null, exit_code: null, signal: null, timed_out: false, error: null };
  timeline.snapshots.push(rec);
  log(`掛勾開始 ${label}`);
  const p = new Promise((resolve) => {
    let child;
    let settled = false;
    let killTimer = null;
    let limitTimer = null;
    const finish = () => {
      if (settled) return;
      settled = true;
      clearTimeout(limitTimer); clearTimeout(killTimer);
      rec.ended_at = iso(); rec.ended_at_ms = Date.now();
      log(`掛勾結束 ${label} exit=${rec.exit_code} timed_out=${rec.timed_out}`);
      resolve(rec);
    };
    try { child = spawn(ctx.hook, [label], { stdio: 'ignore' }); } catch (e) { rec.error = redact(firstLine(e.message)); finish(); return; }
    child.on('error', (e) => { rec.error = redact(firstLine(e.message)); finish(); });
    child.on('exit', (code, sig) => { rec.exit_code = code; rec.signal = sig; finish(); });
    limitTimer = setTimeout(() => {
      rec.timed_out = true;
      try { child.kill('SIGTERM'); } catch { /* 已結束 */ }
      killTimer = setTimeout(() => { try { child.kill('SIGKILL'); } catch { /* 已結束 */ } }, 2000);
    }, ctx.t.hook * 1000);
    // 收到 INT／TERM：不等掛勾，直接終止它
    abortP.catch(() => { try { child.kill('SIGKILL'); } catch { /* 已結束 */ } rec.error = rec.error || '收到中止訊號，掛勾被終止'; finish(); });
  });
  return p;
}

// ---------- C2：純函式（可單獨測試） ----------
// st: { first_match_ms, last_match_ms, established, at_ms }
export function newC2State() { return { first_match_ms: null, last_match_ms: null, established: false, at_ms: null }; }
// 一次取樣的四項都符合才算「符合」：已連線、輸入框已清空、正常輸入區可辨識、送出位置不是停止。
// null（讀取失敗）與 false 一樣不符合；不符合就重新起算。C1 成立之前的取樣不算。
// 「實際經過」用取樣當下的 Date.now()（sample.t_ms，絕對 epoch 毫秒）相減，不用取樣次數。
export function c2Update(st, sample, c1Established) {
  if (st.established || !c1Established) return st;
  const match = sample.connected === true && sample.emptied === true && sample.input_ok === true && sample.stop === false;
  if (!match) { st.first_match_ms = null; st.last_match_ms = null; return st; }
  if (st.first_match_ms === null) st.first_match_ms = sample.t_ms;
  st.last_match_ms = sample.t_ms;
  if (st.last_match_ms - st.first_match_ms >= C2_HOLD_MS) { st.established = true; st.at_ms = sample.t_ms; }
  return st;
}

// ---------- 每秒取樣 ----------
// 每項 true／false／null（null＝讀取例外、逾時或無法判定）。例外不記成 false。
async function takeSample(page, msg, knownCount) {
  const errors = [];
  const rd = async (label, fn) => {
    checkAbort(label);
    try { return { ok: true, v: await withTimeout(fn(), READ_TIMEOUT_MS, label) }; } catch (e) {
      if (abortError) throw abortError; // 訊號不能被當成「這次讀不到」吞掉
      errors.push(`${label}：${firstLine(e.message)}`);
      return { ok: false, v: null };
    }
  };
  // 先讀聊天區（C1／C3 與使用者訊息），再讀 C2 的四項：這樣 C1 成立的那次取樣，C2 的四項是在 C1 之後才讀的
  let chat = null;
  const c = await rd('讀聊天區', () => readChat(page, msg.text, knownCount));
  if (c.ok) {
    if (c.v && c.v.logCount === 1) chat = c.v;
    else errors.push(`讀聊天區：聊天區數量=${c.v ? c.v.logCount : '無'}`);
  }
  const t = {};
  const conn = await rd('已連線', async () => (await page.getByRole('status').filter({ hasText: /^\s*已連線\s*$/ }).count()) >= 1);
  t.connected = conn.ok ? conn.v : null;
  t.emptied = null; t.input_ok = null; t.stop = null;
  const tbc = await rd('輸入框數量', () => page.getByRole('textbox', { name: '對話輸入框', exact: true }).count());
  if (tbc.ok) {
    if (tbc.v !== 1) { t.input_ok = false; } // 剛好 1 個才算可辨識；不是 1 個時輸入框的值與按鈕都無從判定（emptied、stop 維持 null）
    else {
      const tb = page.getByRole('textbox', { name: '對話輸入框', exact: true });
      const val = await rd('輸入框的值', () => tb.evaluate((e) => (e.value !== undefined ? e.value : e.innerText)));
      t.emptied = val.ok ? val.v === '' : null;
      const btn = await rd('送出位置', () => readSendButton(tb));
      if (btn.ok) {
        if (btn.v === null) t.input_ok = false;
        else { t.input_ok = true; t.stop = btn.v.name.includes('停止'); }
      }
    }
  }
  return {
    chat,
    sample: {
      connected: t.connected, emptied: t.emptied, input_ok: t.input_ok, stop: t.stop,
      user_seen: chat ? !!chat.userSeen : null, match_count: chat ? chat.matchCount : null,
      read_error: errors.length ? redact(errors.join('；')) : null,
    },
  };
}

// ---------- 單則訊息 ----------
function stopMessage(rec, reason, detail) {
  rec.stop_reason = reason;
  rec.stop_detail = redact(detail);
  throw new DriverError(60, rec.id, `${rec.id}：${reason}${detail ? `（${detail}）` : ''}`);
}

async function waitForUniqueChat(page, msg) {
  let lastCount = null;
  const r = await waitUntil(Date.now() + PRE_READ_WAIT_MS, async () => {
    try { const c = await readChat(page, msg.text, null); lastCount = c.logCount; return c.logCount === 1 ? c : null; } catch (e) {
      if (abortError) throw abortError;
      return null;
    }
  });
  return { r, lastCount };
}

async function runMessage(ctx, msg) {
  const rec = {
    id: msg.id, kind: msg.kind, text: msg.text, pressed: false, send_dispatch: 'not_dispatched', press_at_ms: null,
    before_assistant_count: null, before_spawned_count: null, samples: [],
    c1_at_ms: null, c2_at_ms: null, c3_at_ms: null, c2_first_match_ms: null, c3_condition: msg.kind === 'spawn' || msg.kind === 'task' ? msg.kind : 'none',
    completed: false, done_at_ms: null, stop_reason: null, spawn_key: null, b2_after_user_would_pass: null,
    user_first_seen_ms: null, user_last_seen_ms: null,
    post_done_samples: { ok: 0, failed: 0, last_ok_user_seen: null }, reply_extract: null,
  };
  timeline.messages.push(rec);
  const page = B.page;
  if (msg.kind === 'task') result.task.nonce = msg.nonce;

  // 1. 掛勾 before-<id>
  await runHook(ctx, `before-${msg.id}`);

  // 2. 按下前的狀態
  checkAbort('讀取按下前的聊天區');
  const { r: pre, lastCount } = await waitForUniqueChat(page, msg);
  if (!pre) stopMessage(rec, 'pre_read_failed', `${PRE_READ_WAIT_MS / 1000} 秒內沒有出現唯一的聊天區（最後讀到 ${lastCount === null ? '無法讀取' : `${lastCount} 個`}）`);
  const knownCount = pre.matchCount;
  rec.before_assistant_count = pre.assistants.length;
  rec.before_spawned_count = pre.assistants.filter((a) => a.text.includes('Spawned ACP session')).length;
  if (msg.kind === 'spawn' && rec.before_spawned_count !== 0) {
    stopMessage(rec, 'spawn_before_count_nonzero', `按下前已有 ${rec.before_spawned_count} 則含 Spawned ACP session 的 Assistant 訊息，無法判定；不送出`);
  }

  // 3. 填入並按下（pressed 不是 true → 停止當次）
  try { await fillAndPress({ page, text: msg.text, step: msg.id, rec }); } catch (e) {
    if (e instanceof DriverError && e.code === 60) stopMessage(rec, 'press_failed', e.message);
    throw e;
  }
  rec.pressed = true;
  const pressAt = Date.now();
  rec.press_at_ms = pressAt;

  // 4. 每秒取樣，直到 C1–C3 成立後再 post 秒，或該則逾時
  const c2 = newC2State();
  let c1 = false; let c3 = msg.kind === 'text' || msg.kind === 'doctor';
  let doneHook = null;
  let prevSig = null; let extracted = false;
  const postMs = ctx.t.post * 1000;
  let nextAt = pressAt;
  for (;;) {
    const wait = nextAt - Date.now();
    if (wait > 0) await sleep(wait);
    checkAbort('取樣');
    const tStart = Date.now();
    const t_ms = tStart; // 絕對 epoch 毫秒（介面規格第 6 節）；所有 *_ms 欄位都是絕對值
    const rel = tStart - pressAt; // 只用在 dom 檔名
    const { chat, sample: s } = await takeSample(page, msg, knownCount);
    nextAt = tStart + SAMPLE_INTERVAL_MS;
    const sample = { t_ms, ...s };
    rec.samples.push(sample);
    // 每次成功取樣的聊天區 outerHTML（含 token 就不存，記錄）
    if (chat) {
      try {
        const html = await withTimeout(page.getByRole('log', { name: '聊天', exact: true }).evaluate((e) => e.outerHTML), READ_TIMEOUT_MS, '聊天區 HTML');
        if (html.includes(TOKEN) || html.includes(encodeURIComponent(TOKEN))) {
          result.token_checks.dom_files_skipped_token = (result.token_checks.dom_files_skipped_token || 0) + 1;
        } else fs.writeFileSync(path.join(outDir, 'dom', `${msg.id}-${rel}.html`), redact(html));
      } catch (e) { if (abortError) throw abortError; log(`聊天區 HTML 沒有保存 ${msg.id}-${rel}：${firstLine(e.message)}`); }
    }
    if (sample.user_seen === true) {
      if (rec.user_first_seen_ms === null) rec.user_first_seen_ms = t_ms;
      rec.user_last_seen_ms = t_ms;
    }

    // C1：整個聊天區的 Assistant 標記數比按下前多（成立後不撤回）
    if (!c1 && chat && chat.assistants.length > rec.before_assistant_count) { c1 = true; rec.c1_at_ms = t_ms; }
    // C3
    if (chat && rec.completed === false) {
      if (msg.kind === 'spawn') {
        const spawned = chat.assistants.filter((a) => a.text.includes('Spawned ACP session'));
        if (spawned.length > 1) stopMessage(rec, 'spawn_replies_gt1', `按下後出現 ${spawned.length} 則含 Spawned ACP session 的 Assistant 訊息，無法判定`);
        if (!c3 && spawned.length === 1) {
          const m = spawned[0].text.match(SPAWNED_RE);
          if (m) { c3 = true; rec.c3_at_ms = t_ms; rec.spawn_key = m[1]; result.spawn.session_key = m[1]; }
        }
      } else if (msg.kind === 'task') {
        const a = chat.assistants.find((x) => x.text.includes(msg.nonce) && x.completedText && x.completedText.startsWith('已完成'));
        if (a && !c3) { c3 = true; rec.c3_at_ms = t_ms; }
      }
    }
    // C2（C1 成立之前的取樣不算）
    c2Update(c2, sample, c1);
    rec.c2_first_match_ms = c2.first_match_ms;
    if (c2.established && rec.c2_at_ms === null) rec.c2_at_ms = c2.at_ms;
    // 全部成立
    if (!rec.completed && c1 && c2.established && c3) {
      rec.completed = true;
      rec.done_at_ms = t_ms;
      if (msg.kind !== 'spawn' && msg.kind !== 'task') rec.c3_at_ms = rec.c1_at_ms; // 沒有額外條件：視為與 C1 同時成立
      if (msg.kind === 'spawn') {
        // 同一份 DOM 上的觀察值：用 afterUser 的規則，這則 spawn 回覆是否排在本次使用者訊息之後。只記錄，不是成功條件
        rec.b2_after_user_would_pass = chat ? !!chat.assistants.find((a) => a.afterUser && a.text.includes('Spawned ACP session')) : null;
        result.spawn.b2_after_user_would_pass = rec.b2_after_user_would_pass;
      }
      doneHook = runHook(ctx, `done-${msg.id}`); // 與取樣同時進行
    } else if (rec.completed && t_ms > rec.done_at_ms) {
      if (sample.user_seen === null) rec.post_done_samples.failed++;
      else { rec.post_done_samples.ok++; rec.post_done_samples.last_ok_user_seen = sample.user_seen; }
    }
    // task：連續兩次讀到相同內容才擷取回覆與 ids；取不到只記錄，不停止（回覆已完成）
    if (msg.kind === 'task' && c3 && !extracted && chat) {
      const a = chat.assistants.find((x) => x.text.includes(msg.nonce) && x.completedText && x.completedText.startsWith('已完成'));
      if (a) {
        const sig = JSON.stringify([a.reply, a.completedText]);
        if (prevSig === sig) {
          const full = a.reply || '';
          const mark = full.match(SESSION_IDS_RE);
          const body = mark ? full.slice(0, mark.index).trim() : '';
          const ids = mark ? full.slice(mark.index).match(IDS_PARSE_RE) : null;
          if (!mark) rec.reply_extract = { ok: false, error: '回覆中找不到 Session ids resolved 段落' };
          else if (!body) rec.reply_extract = { ok: false, error: '回覆全文是空的' };
          else if (!ids) rec.reply_extract = { ok: false, error: 'Session ids 段落無法解析' };
          else {
            extracted = true;
            replyText = body;
            result.task.acpx_session_id = ids[1];
            result.task.acpx_record_id = ids[2];
            result.task.reply_chars = body.length;
            rec.reply_extract = { ok: true, error: null, record_id_matches_spawn_key: ids[2] === result.spawn.session_key, reply_chars: body.length };
          }
        }
        prevSig = sig;
      } else prevSig = null;
    }

    const elapsed = Date.now() - pressAt;
    if (rec.completed) {
      if (Date.now() - rec.done_at_ms >= postMs) break;
    } else if (elapsed >= msg.timeout_s * 1000) {
      const missing = [!c1 && 'C1（Assistant 訊息數沒有增加）', !c2.established && 'C2（頁面一直有回合進行的跡象或讀取失敗）', !c3 && 'C3（內容條件）'].filter(Boolean).join('、');
      stopMessage(rec, !c1 ? 'timeout_c1' : !c2.established ? 'timeout_c2' : 'timeout_c3', `${msg.timeout_s} 秒內未成立：${missing}`);
    }
  }
  if (doneHook) await doneHook;
  if (msg.kind === 'task' && !extracted && !rec.reply_extract) rec.reply_extract = { ok: false, error: '回覆內容沒有出現連續兩次相同的讀取' };
  log(`${msg.id} 完成 c1=${rec.c1_at_ms} c2=${rec.c2_at_ms} c3=${rec.c3_at_ms}`);
}

// ---------- 主流程 ----------
function writeTimeline() {
  try { writeAtomic(path.join(outDir, 'timeline.json'), redact(JSON.stringify(timeline, null, 2))); } catch (e) { process.stderr.write(`無法寫入 timeline.json：${redact(e.message)}\n`); }
}

const S = { connected: false };
async function runMain(ctx) {
  const { t } = ctx;
  result.failed_step = 'launch';
  launchChrome(ctx);
  await connectChrome(ctx, Date.now() + t.connect * 1000);

  result.failed_step = 'connect';
  const deadline = Date.now() + t.connect * 1000;
  const url = new URL(ctx.base.href);
  url.hash = `token=${TOKEN}`;
  try {
    await withTimeout(B.page.goto(url.href, { waitUntil: 'domcontentloaded', timeout: Math.max(1000, deadline - Date.now()) }), t.connect * 1000 + 1000, 'goto');
  } catch (e) {
    if (abortError) throw abortError;
    throw new DriverError(61, 'connect', `開啟頁面失敗：${firstLine(e.message)}`);
  }
  const connected = B.page.getByRole('status').filter({ hasText: /^\s*已連線\s*$/ });
  const ok = await waitUntil(deadline, async () => { try { return (await connected.count()) >= 1; } catch { return false; } }, 200);
  if (!ok) throw new DriverError(61, 'connect', `${t.connect} 秒內頁尾沒有顯示「已連線」`);
  S.connected = true;

  fs.mkdirSync(path.join(outDir, 'dom'));
  for (const msg of ctx.messages) {
    result.failed_step = msg.id;
    try { await runMessage(ctx, msg); } finally { writeTimeline(); }
  }
  result.failed_step = null;
}

async function main() {
  installSignalHandlers();
  let ctx = null;
  let err = null;
  try {
    ctx = validateArgs(parseArgs(process.argv.slice(2)));
    try { result.versions.playwright_core = JSON.parse(fs.readFileSync(new URL('../ui-driver/node_modules/playwright-core/package.json', import.meta.url), 'utf8')).version; } catch { /* 只記錄 */ }
    await guard(runMain(ctx));
  } catch (e) {
    err = e;
  }

  let code = 0;
  if (err) {
    if (err instanceof DriverError) {
      code = err.code;
      // 60：err.step 是停止的那則訊息 id；訊號：沿用當時進行到的步驟
      result.stopped_at = err.step === 'signal' ? (result.failed_step || 'signal') : err.step;
      result.failed_step = result.stopped_at;
    } else { code = 1; result.stopped_at = result.failed_step; }
    result.error = redact(err instanceof Error ? err.message : String(err));
    result.reason = result.error;
    log(`失敗 exit=${code} step=${result.failed_step} ${result.error}`);
    if (!(err instanceof DriverError) && err && err.stack) log(err.stack);
  }

  if (outDir) {
    const aborted = !!abortError;
    // 結束掛勾與保存證據（連線後才有意義；收到訊號就不再做任何事，趕快收尾）
    if (ctx && S.connected && !aborted) {
      try { await runHook(ctx, 'end'); } catch (e) { log(`end 掛勾被中斷：${firstLine(e.message)}`); }
    }
    if (B.page && !saveDone && !aborted) {
      try { await withTimeout(saveArtifacts(replyText), 30000, 'save'); } catch (e) {
        if (e instanceof DriverError && e.code === 63) {
          if (code !== 63) result.error = `${result.error ? `${result.error}（另外：頁面內容含 token，原退出碼 ${code}）` : '頁面內容含 token'}`;
          code = 63;
          result.reason = result.error;
          if (result.stopped_at === null) result.stopped_at = 'save';
        } else if (!abortError) { result.save_error = redact(firstLine(e.message)); log(`存檔不完整：${result.save_error}`); }
      }
    }
    if (abortError) { code = abortError.code; if (!result.stopped_at) result.stopped_at = result.failed_step || 'signal'; if (!result.reason) result.reason = abortError.message; }
    const info = await closeBrowser();
    result.browser = { ...result.browser, ...info };
    result.possibly_sent = timeline.messages.filter((m) => m.send_dispatch === 'dispatched_unconfirmed').map((m) => m.id);
    if (result.possibly_sent.length > 0) {
      const note = `${result.possibly_sent.join('、')} 的按下送出已交給瀏覽器、沒有收到結果：可能已送出，不得重送`;
      result.error = result.error ? `${result.error}（另外：${note}）` : note;
      log(note);
    }
    if (!info.closed_confirmed) log(`瀏覽器沒有確認退出 leftover=${info.leftover_pids.join(',')}`);
    if (code === 0 && !info.closed_confirmed) { code = 70; result.failed_step = 'close'; result.stopped_at = 'close'; result.error = '瀏覽器程序沒有確認全部退出'; result.reason = result.error; }
    // Chrome 自己寫的 stderr 檔也要遮蔽
    try {
      const f = path.join(outDir, 'chrome.stderr.log');
      if (fs.existsSync(f)) fs.writeFileSync(f, redact(fs.readFileSync(f, 'utf8')));
    } catch { /* 只是遮蔽 */ }
    for (const n of ['chrome.stderr.log', 'probe.log']) if (fs.existsSync(path.join(outDir, n)) && !result.artifacts.includes(n)) result.artifacts.push(n);
    result.exit_code = code;
    result.total_ms = Date.now() - T0;
    if (ctx) writeTimeline();
    try { result.artifacts.push('timeline.json'); writeAtomic(path.join(outDir, 'result.json'), redact(JSON.stringify(result, null, 2))); } catch (e) { process.stderr.write(`無法寫入 result.json：${redact(e.message)}\n`); }
  } else {
    result.exit_code = code;
  }
  if (code !== 0) process.stderr.write(redact(`b2_diag_probe: exit=${code} stopped_at=${result.stopped_at} ${result.error || ''}\n`));
  process.stdout.write(redact(`b2_diag_probe: exit_code=${code} stopped_at=${result.stopped_at}\n`));
  process.exit(code);
}

// 被 import（單元測試）時不執行主流程
if (process.argv[1] && fileURLToPath(import.meta.url) === path.resolve(process.argv[1])) main();
