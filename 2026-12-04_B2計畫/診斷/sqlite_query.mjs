// 診斷用 sqlite 查詢腳本（計畫 v3 第 7.2 節、介面規格第 1 節）。
// 在容器內以 `docker exec -i <CID> node --input-type=module - query <db> <main_key> <acp_prefix> < sqlite_query.mjs` 執行；
// 離線時也可直接 `node sqlite_query.mjs query ...`。
// 規則：唯讀連線、busy_timeout 5000 毫秒；交易內只做查詢；finally 內若交易仍開著就 ROLLBACK，再關閉連線；不寫任何檔案。
// 標準輸出只印一行 JSON；失敗時退出碼 1。
import { statSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';

// 測試用失敗注入點：只有環境變數 B2_SQLITE_QUERY_TEST_FAIL_AT 存在時才生效（正式流程不設定此變數）。
// 可用值：after-session-nodes（交易開著、第一個查詢之後）、after-events、before-commit。
const TEST_FAIL_AT = process.env.B2_SQLITE_QUERY_TEST_FAIL_AT || '';
function maybeInjectFailure(point) {
  if (TEST_FAIL_AT && TEST_FAIL_AT === point) throw new Error(`測試注入的失敗點：${point}`);
}

// BigInt 轉字串、Uint8Array 轉 base64；其餘原樣。
function normalize(value) {
  if (typeof value === 'bigint') return value.toString();
  if (value instanceof Uint8Array) return Buffer.from(value).toString('base64');
  if (Array.isArray(value)) return value.map(normalize);
  if (value && typeof value === 'object') {
    const out = {};
    for (const [k, v] of Object.entries(value)) out[k] = normalize(v);
    return out;
  }
  return value;
}

function escapeLike(s) {
  return s.replace(/[\\%_]/g, (c) => '\\' + c);
}

function openDb(dbPath) {
  const db = new DatabaseSync(dbPath, { readOnly: true });
  db.exec('PRAGMA busy_timeout = 5000');
  return db;
}

export function verifySqliteCapability() {
  let db = null;
  try {
    db = new DatabaseSync(':memory:');
    db.exec('BEGIN');
    const sqliteVersion = db.prepare('SELECT sqlite_version() AS v').get().v;
    db.exec('COMMIT');
    return sqliteVersion;
  } finally {
    if (db) {
      try {
        if (db.isOpen && db.isTransaction) db.exec('ROLLBACK');
      } finally {
        if (db.isOpen) db.close();
      }
    }
  }
}

function dbFileExists(dbPath) {
  let st;
  try {
    st = statSync(dbPath);
  } catch (err) {
    if (err && err.code === 'ENOENT') return false;
    throw err;
  }
  if (st.isDirectory()) {
    throw new Error(`資料庫路徑是目錄而非檔案：${dbPath}`);
  }
  if (!st.isFile()) {
    throw new Error(`資料庫路徑不是一般檔案：${dbPath}`);
  }
  return true;
}

export function runQuery(dbPath, mainKey, acpPrefix) {
  if (!dbFileExists(dbPath)) {
    const sqliteVersion = verifySqliteCapability();
    return {
      status: 'ok',
      mode: 'query',
      db_exists: false,
      queried_at_ms: Date.now(),
      node_version: process.version,
      sqlite_version: sqliteVersion,
      journal_mode: null,
      session_nodes: [],
      transcript_events: [],
      pending_inputs: { count: 0, rows: [] },
    };
  }
  let db = null;
  try {
    db = openDb(dbPath);
    const journalMode = db.prepare('PRAGMA journal_mode').get().journal_mode;
    const sqliteVersion = db.prepare('SELECT sqlite_version() AS v').get().v;
    db.exec('BEGIN');
    const likePattern = escapeLike(acpPrefix) + '%';
    const sessionNodes = db
      .prepare("SELECT * FROM session_nodes WHERE session_key = ? OR session_key LIKE ? ESCAPE '\\' ORDER BY session_key")
      .all(mainKey, likePattern);
    maybeInjectFailure('after-session-nodes');
    const events = db
      .prepare(
        `SELECT n.session_key AS session_key, e.session_id AS session_id, e.seq AS seq,
                e.created_at AS created_at, e.message_role AS message_role,
                e.event_json AS event_json, e.event_utf8_bytes AS event_utf8_bytes,
                e.event_zstd AS event_zstd
           FROM session_nodes n
           JOIN transcript_events e ON e.session_id = n.current_session_id
          WHERE n.session_key = ? OR n.session_key LIKE ? ESCAPE '\\'
          ORDER BY e.session_id, e.seq`
      )
      .all(mainKey, likePattern)
      .map((r) => {
        const { event_zstd, ...rest } = r;
        return { ...rest, event_zstd_b64: event_zstd == null ? null : Buffer.from(event_zstd).toString('base64') };
      });
    maybeInjectFailure('after-events');
    const pendingRows = db.prepare('SELECT * FROM session_pending_inputs ORDER BY seq').all();
    maybeInjectFailure('before-commit');
    db.exec('COMMIT');
    return {
      status: 'ok',
      mode: 'query',
      db_exists: true,
      queried_at_ms: Date.now(),
      node_version: process.version,
      sqlite_version: sqliteVersion,
      journal_mode: journalMode,
      session_nodes: normalize(sessionNodes),
      transcript_events: normalize(events),
      pending_inputs: { count: pendingRows.length, rows: normalize(pendingRows) },
    };
  } finally {
    if (db) {
      try {
        if (db.isOpen && db.isTransaction) db.exec('ROLLBACK');
      } finally {
        if (db.isOpen) db.close();
      }
    }
  }
}

export function runCheck(dbPath) {
  const capSqliteVersion = verifySqliteCapability();
  if (!dbFileExists(dbPath)) {
    return {
      status: 'ok',
      mode: 'check',
      db_exists: false,
      node_version: process.version,
      sqlite_version: capSqliteVersion,
      journal_mode: null,
      tables_present: {
        session_nodes: false,
        transcript_events: false,
        session_pending_inputs: false,
      },
    };
  }
  let db = null;
  try {
    db = openDb(dbPath);
    const journalMode = db.prepare('PRAGMA journal_mode').get().journal_mode;
    const sqliteVersion = db.prepare('SELECT sqlite_version() AS v').get().v;
    const present = {};
    const missing = [];
    for (const t of ['session_nodes', 'transcript_events', 'session_pending_inputs']) {
      const ok = db.prepare("SELECT count(*) AS c FROM sqlite_master WHERE type = 'table' AND name = ?").get(t).c > 0;
      present[t] = ok;
      if (!ok) missing.push(t);
    }
    if (missing.length > 0) {
      return {
        status: 'error',
        mode: 'check',
        db_exists: true,
        node_version: process.version,
        sqlite_version: sqliteVersion,
        journal_mode: journalMode,
        tables_present: present,
        error: `missing required tables: ${missing.join(', ')}`,
      };
    }
    return {
      status: 'ok',
      mode: 'check',
      db_exists: true,
      node_version: process.version,
      sqlite_version: sqliteVersion,
      journal_mode: journalMode,
      tables_present: present,
    };
  } finally {
    if (db) {
      try {
        if (db.isOpen && db.isTransaction) db.exec('ROLLBACK');
      } finally {
        if (db.isOpen) db.close();
      }
    }
  }
}

function main() {
  const [mode, dbPath, mainKey, acpPrefix] = process.argv.slice(2);
  try {
    if (mode === 'query') {
      if (!dbPath || !mainKey || !acpPrefix) throw new Error('參數錯誤：query <db_path> <main_key> <acp_prefix>');
      process.stdout.write(JSON.stringify(runQuery(dbPath, mainKey, acpPrefix)) + '\n');
    } else if (mode === 'check') {
      if (!dbPath) throw new Error('參數錯誤：check <db_path>');
      const res = runCheck(dbPath);
      process.stdout.write(JSON.stringify(res) + '\n');
      if (res.status !== 'ok') process.exitCode = 1;
    } else {
      throw new Error('參數錯誤：模式必須是 query 或 check');
    }
  } catch (err) {
    process.stdout.write(JSON.stringify({ status: 'error', mode: mode ?? null, error: String(err && err.message ? err.message : err) }) + '\n');
    process.exitCode = 1;
  }
}

main();
