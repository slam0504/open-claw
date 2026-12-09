#!/usr/bin/env python3
"""B2 診斷四元件離線端到端整合測試（真實 b2_diag.sh + 真實 b2_diag_probe.mjs + 真實 sqlite_query.mjs + 真實 diag_judge.py + 真實 headless Chrome + 真實 fake_gateway.mjs）。

不啟動真實 Docker、真實 Ollama 或修改受保護資源：
- 複製受測 `b2_diag.sh`（預設 `診斷/b2_diag.sh`，可用 `--entry` 指定舊版做 TDD 紅燈比對），
  只在 `# ================= 主流程 =================` 標記前覆寫臨時根目錄、動態空閒連接埠（絕不用 11439 / 18960）、
  臨時核准檔、臨時假 docker 與臨時假 ollama。
- `PROBE`（`b2_diag_probe.mjs`）、`SQLITE_QUERY`（`sqlite_query.mjs`）、`DIAG_JUDGE`（`diag_judge.py`）、
  `TOOLS`（`b2_tools.py`）、`LIB`（`b2_cleanup_lib.zsh`）、`NODE`（`/opt/homebrew/bin/node`）、
  `CHROME`（Google Chrome）全部使用真實檔案！
- 暫存與輸出全部放在 `<repo>/.scratch/b2-diag-dev/e2e-offline/`，絕不使用 `/tmp`。

用法：
  python3 2026-12-04_B2計畫/診斷/tests/run_diag_e2e_offline_test.py [--entry <path>] [--only case1,case2]
"""
import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).resolve().parent
DIAG = HERE.parent
PLAN = DIAG.parent
ROOT = PLAN.parent
FAKES = HERE / "fakes"
SCRATCH_ROOT = ROOT / ".scratch" / "b2-diag-dev" / "e2e-offline"

DEFAULT_ENTRY = DIAG / "b2_diag.sh"
REAL_PROBE = DIAG / "b2_diag_probe.mjs"
REAL_SQLITE_QUERY = DIAG / "sqlite_query.mjs"
REAL_DIAG_JUDGE = DIAG / "diag_judge.py"
REAL_TOOLS = PLAN / "b2_tools.py"
REAL_LIB = PLAN / "清理保護最小測試" / "b2_cleanup_lib.zsh"
REAL_PW_CORE = PLAN / "ui-driver" / "node_modules" / "playwright-core"
REAL_FAKE_GATEWAY = PLAN / "ui-driver" / "fake-ui" / "fake_gateway.mjs"
REAL_NODE = "/opt/homebrew/bin/node"
REAL_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
REAL_TEMPLATE = ROOT / "2026-11-19_G3官方doctor候選_程序識別" / "config-template.json"
REAL_BASELINE = ROOT / "2026-12-04_ACPX小實驗" / "證據" / "官方doctor.json"
SCHEMA_DB = ROOT / ".scratch" / "b2-diag-dev" / "schema-copy" / "openclaw-agent.sqlite"

MAIN_MARK = "# ================= 主流程 ================="
FORBIDDEN_PORTS = {11439, 18960}
EXPECTED_S2_HOOKS = [
    "container-ready",
    "s2-q0",
    "s2-q1",
    "before-m1",
    "done-m1",
    "before-m2",
    "done-m2",
    "end",
    "after-r4",
]

# 真實資料表結構後備 DDL（若 .scratch/b2-diag-dev/schema-copy/openclaw-agent.sqlite 不存在時使用）
FALLBACK_DDL = {
    "session_nodes": """CREATE TABLE session_nodes (
  session_key TEXT NOT NULL PRIMARY KEY,
  current_session_id TEXT NOT NULL,
  entry_json TEXT NOT NULL,
  session_started_at INTEGER,
  has_optional_references INTEGER NOT NULL DEFAULT 0,
  snapshot_revision INTEGER NOT NULL DEFAULT 0,
  legacy_acp_migration_json TEXT,
  entry_valid INTEGER NOT NULL DEFAULT 0 CHECK (entry_valid IN (-1, 0, 1)),
  updated_at INTEGER NOT NULL,
  status TEXT CHECK (status IS NULL OR status IN ('running', 'done', 'failed', 'killed', 'timeout')),
  created_at INTEGER,
  created_via TEXT CHECK (created_via IS NULL OR created_via IN ('operator', 'spawn', 'channel', 'cron', 'talk', 'run', 'plugin', 'internal')),
  created_actor_type TEXT CHECK (created_actor_type IS NULL OR created_actor_type IN ('human', 'agent', 'system')),
  created_actor_id TEXT,
  owner_actor_type TEXT,
  owner_actor_id TEXT,
  owner_assigned_by_type TEXT,
  owner_assigned_by_id TEXT,
  owner_assigned_at INTEGER,
  project_id TEXT,
  parent_session_key TEXT,
  spawned_by TEXT,
  fork_source_session_key TEXT,
  fork_source_session_id TEXT,
  fork_source_entry_id TEXT,
  label TEXT,
  display_name TEXT,
  category TEXT,
  icon TEXT,
  pinned_at INTEGER,
  archived_at INTEGER,
  last_read_at INTEGER,
  last_interaction_at INTEGER,
  last_activity_at INTEGER
) STRICT""",
    "transcript_events": """CREATE TABLE transcript_events (
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  event_json TEXT,
  created_at INTEGER NOT NULL,
  event_zstd BLOB,
  event_utf8_bytes INTEGER CHECK (event_utf8_bytes IS NULL OR event_utf8_bytes >= 0),
  navigation_json TEXT,
  navigation_type TEXT,
  navigation_custom_type TEXT,
  navigation_display INTEGER NOT NULL DEFAULT 0,
  message_role TEXT,
  navigation_last_type TEXT,
  navigation_last_custom_type TEXT,
  navigation_valid INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (session_id, seq)
) STRICT""",
    "session_pending_inputs": """CREATE TABLE session_pending_inputs (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  input_id TEXT NOT NULL UNIQUE,
  session_key TEXT NOT NULL,
  session_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  run_id TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  message_json TEXT NOT NULL,
  lifecycle_generation TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'interrupted', 'cancelled')),
  accepted_at INTEGER NOT NULL,
  consumed_event_id TEXT,
  UNIQUE (session_id, idempotency_key)
) STRICT""",
}


# ---------------------------------------------------------------- 輔助工具

def read_text(p):
    try:
        return pathlib.Path(p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def load_json(p):
    try:
        return json.loads(read_text(p))
    except ValueError:
        return None


def load_jsonl(p):
    rows = []
    for ln in read_text(p).splitlines():
        if ln.strip():
            try:
                rows.append(json.loads(ln))
            except ValueError:
                rows.append({"_bad": ln})
    return rows


def sha256_file(p):
    return hashlib.sha256(pathlib.Path(p).read_bytes()).hexdigest()


def relname(p):
    s = str(p)
    prefix = str(PLAN) + "/"
    return s[len(prefix):] if s.startswith(prefix) else s


def alloc_free_ports(count=2):
    ports = []
    socks = []
    try:
        while len(ports) < count:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            if port in FORBIDDEN_PORTS or port in ports:
                s.close()
                continue
            ports.append(port)
            socks.append(s)
    finally:
        for s in socks:
            s.close()
    return tuple(ports)


def port_listening(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.8)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def ps_rows():
    out = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,pgid=,stat=,command="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rows = []
    for ln in out.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$", ln)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)))
    return rows


def find_matching_procs(needles, pgid=None):
    hits = []
    me = os.getpid()
    for pid, proc_pgid, stat, cmd in ps_rows():
        if pid == me or stat.startswith("Z"):
            continue
        if (pgid is not None and proc_pgid == pgid) or any(n in cmd for n in needles):
            hits.append((pid, cmd))
    return hits


def kill_matching_procs(needles, pgid=None):
    hits = find_matching_procs(needles, pgid=pgid)
    if not hits:
        return []
    for sig in (signal.SIGTERM, signal.SIGKILL):
        cur = find_matching_procs(needles, pgid=pgid)
        if not cur:
            break
        for pid, _cmd in cur:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        deadline = time.time() + 3
        while time.time() < deadline and find_matching_procs(needles, pgid=pgid):
            time.sleep(0.2)
    return [cmd for _pid, cmd in hits]


def snapshot_leftovers(needles, pgid=None, ports=()):
    """先取得殘留程序與監聽埠原始快照，執行過程中不做任何終止操作。"""
    procs = [f"{pid}:{cmd}" for pid, cmd in find_matching_procs(needles, pgid=pgid)]
    listening = [p for p in ports if port_listening(p)]
    return procs, listening


def cleanup_leftovers(needles, proc=None, pgid=None):
    """補救清理：於取得快照與斷言依據之後，於 finally 終止程序群組與殘留程序。"""
    target_pgid = pgid if pgid is not None else (proc.pid if proc is not None else None)
    if target_pgid is not None:
        try:
            os.killpg(target_pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    killed = kill_matching_procs(needles, pgid=target_pgid)
    if proc is not None and proc.poll() is None:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    return killed


def schema_statements(tables):
    if SCHEMA_DB.exists():
        src = sqlite3.connect(f"file:{SCHEMA_DB}?mode=ro", uri=True)
        try:
            stmts = []
            for t in tables:
                row = src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)
                ).fetchone()
                if row and row[0]:
                    stmts.append(row[0])
                for (idx_sql,) in src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                    (t,),
                ):
                    stmts.append(idx_sql)
            return stmts
        finally:
            src.close()
    return [FALLBACK_DDL[t] for t in tables]


def init_sqlite_db(db_path, tables=("session_nodes", "transcript_events", "session_pending_inputs"), with_main=True):
    db_path = pathlib.Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), isolation_level=None, timeout=10)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
        for stmt in schema_statements(tables):
            con.execute(stmt)
        if with_main and "session_nodes" in tables:
            now_ms = int(time.time() * 1000)
            con.execute("BEGIN IMMEDIATE")
            con.execute(
                "INSERT OR IGNORE INTO session_nodes"
                "(session_key, current_session_id, entry_json, updated_at, snapshot_revision, created_at, created_via, created_actor_type) "
                "VALUES(?, ?, ?, ?, 0, ?, 'operator', 'human')",
                ("agent:probe:main", "sid-probe-main", "{}", now_ms, now_ms),
            )
            if "transcript_events" in tables:
                con.execute(
                    "INSERT OR IGNORE INTO transcript_events"
                    "(session_id, seq, event_json, created_at, message_role) "
                    "VALUES(?, 0, ?, ?, NULL)",
                    ("sid-probe-main", json.dumps({"type": "session", "id": "sid-probe-main"}), now_ms),
                )
            con.execute("COMMIT")
    finally:
        con.close()


# ---------------------------------------------------------------- 測試替身產生器（只寫在 .scratch/b2-diag-dev/e2e-offline/）

FAKE_OLLAMA_PY = r'''#!/usr/bin/env python3
"""E2E 離線測試用假 Ollama HTTP 服務：支援 B2D- 與 B2R- 代碼回覆。"""
import datetime
import http.server
import json
import os
import re
import sys

VERSION = os.environ.get("FAKE_OLLAMA_VERSION", "0.40.18")
MODEL = os.environ.get("FAKE_OLLAMA_MODEL", "qwen3.6:35b-mlx")


def reply_for(text):
    lines = [s.strip() for s in text.split("\n")[1:] if s.strip()]
    m = re.search(r"B2[DR]-[0-9A-Za-z-]+", text)
    if not lines:
        return "一年有十二個月。" if "一年有幾個月" in text else ("收到：" + text.strip()[:30])
    body = "\n".join(f"- {s}" for s in lines)
    return body + "\n\n" + (m.group(0) if m else "")


class ReusableHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def gin(self, code, dur=0.1):
        now = datetime.datetime.now().strftime("%Y/%m/%d - %H:%M:%S")
        print(f'[GIN] {now} | {code} | {dur:6.1f}s | {"127.0.0.1":>15} | {self.command:<8} "{self.path}"', flush=True)

    def send_obj(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/version":
            self.send_obj({"version": VERSION})
            self.gin(200)
        elif self.path == "/api/tags":
            self.send_obj({"models": [{"name": MODEL, "model": MODEL}]})
            self.gin(200)
        else:
            self.send_response(404)
            self.end_headers()
            self.gin(404)

    def do_POST(self):
        length = int(self.headers.get("content-length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        if not self.path.startswith("/v1/messages"):
            self.send_response(404)
            self.end_headers()
            self.gin(404)
            return
        content = body["messages"][-1]["content"]
        text = content if isinstance(content, str) else "".join(b.get("text", "") for b in content if isinstance(b, dict))
        self.send_obj({
            "id": "msg_e2e_fake",
            "type": "message",
            "role": "assistant",
            "model": body.get("model", MODEL),
            "content": [{"type": "text", "text": reply_for(text)}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 20},
        })
        self.gin(200, 0.2)


if __name__ == "__main__":
    if "--version" in sys.argv:
        print(f"ollama version is {VERSION}")
    elif "serve" in sys.argv:
        host, _, port = os.environ.get("OLLAMA_HOST", "127.0.0.1:29439").partition(":")
        ReusableHTTPServer((host, int(port)), Handler).serve_forever()
    else:
        sys.exit(2)
'''

E2E_HELPER_PY = r'''#!/usr/bin/env python3
"""E2E 假 docker 輔助：建立真實 WAL SQLite、將 fake_gateway 訊息同步入 SQLite、產出 sessions 與 trajectory 匯出。"""
import json
import pathlib
import sqlite3
import sys
import time
import urllib.request

SCHEMA_DB = pathlib.Path(sys.argv[1])
CMD = sys.argv[2]

FALLBACK_DDL = {
    "session_nodes": """CREATE TABLE session_nodes (
  session_key TEXT NOT NULL PRIMARY KEY,
  current_session_id TEXT NOT NULL,
  entry_json TEXT NOT NULL,
  session_started_at INTEGER,
  has_optional_references INTEGER NOT NULL DEFAULT 0,
  snapshot_revision INTEGER NOT NULL DEFAULT 0,
  legacy_acp_migration_json TEXT,
  entry_valid INTEGER NOT NULL DEFAULT 0 CHECK (entry_valid IN (-1, 0, 1)),
  updated_at INTEGER NOT NULL,
  status TEXT CHECK (status IS NULL OR status IN ('running', 'done', 'failed', 'killed', 'timeout')),
  created_at INTEGER,
  created_via TEXT CHECK (created_via IS NULL OR created_via IN ('operator', 'spawn', 'channel', 'cron', 'talk', 'run', 'plugin', 'internal')),
  created_actor_type TEXT CHECK (created_actor_type IS NULL OR created_actor_type IN ('human', 'agent', 'system')),
  created_actor_id TEXT,
  owner_actor_type TEXT,
  owner_actor_id TEXT,
  owner_assigned_by_type TEXT,
  owner_assigned_by_id TEXT,
  owner_assigned_at INTEGER,
  project_id TEXT,
  parent_session_key TEXT,
  spawned_by TEXT,
  fork_source_session_key TEXT,
  fork_source_session_id TEXT,
  fork_source_entry_id TEXT,
  label TEXT,
  display_name TEXT,
  category TEXT,
  icon TEXT,
  pinned_at INTEGER,
  archived_at INTEGER,
  last_read_at INTEGER,
  last_interaction_at INTEGER,
  last_activity_at INTEGER
) STRICT""",
    "transcript_events": """CREATE TABLE transcript_events (
  session_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  event_json TEXT,
  created_at INTEGER NOT NULL,
  event_zstd BLOB,
  event_utf8_bytes INTEGER CHECK (event_utf8_bytes IS NULL OR event_utf8_bytes >= 0),
  navigation_json TEXT,
  navigation_type TEXT,
  navigation_custom_type TEXT,
  navigation_display INTEGER NOT NULL DEFAULT 0,
  message_role TEXT,
  navigation_last_type TEXT,
  navigation_last_custom_type TEXT,
  navigation_valid INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (session_id, seq)
) STRICT""",
    "session_pending_inputs": """CREATE TABLE session_pending_inputs (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  input_id TEXT NOT NULL UNIQUE,
  session_key TEXT NOT NULL,
  session_id TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  run_id TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  message_json TEXT NOT NULL,
  lifecycle_generation TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('queued', 'interrupted', 'cancelled')),
  accepted_at INTEGER NOT NULL,
  consumed_event_id TEXT,
  UNIQUE (session_id, idempotency_key)
) STRICT""",
}


def schema_stmts(tables):
    if SCHEMA_DB.exists():
        src = sqlite3.connect(f"file:{SCHEMA_DB}?mode=ro", uri=True)
        try:
            out = []
            for t in tables:
                r = src.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (t,)).fetchone()
                if r and r[0]:
                    out.append(r[0])
                for (s,) in src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL", (t,)
                ):
                    out.append(s)
            return out
        finally:
            src.close()
    return [FALLBACK_DDL[t] for t in tables]


def cmd_s2_create(db_path):
    p = pathlib.Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), isolation_level=None, timeout=10)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA busy_timeout=5000")
        tables = ("session_nodes", "transcript_events", "session_pending_inputs")
        existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if not set(tables).issubset(existing):
            for stmt in schema_stmts(tables):
                try:
                    con.execute(stmt)
                except sqlite3.OperationalError:
                    pass
        now_ms = int(time.time() * 1000)
        con.execute("BEGIN IMMEDIATE")
        con.execute(
            "INSERT OR IGNORE INTO session_nodes"
            "(session_key, current_session_id, entry_json, updated_at, snapshot_revision, created_at, created_via, created_actor_type) "
            "VALUES(?, ?, ?, ?, 0, ?, 'operator', 'human')",
            ("agent:probe:main", "sid-probe-main", "{}", now_ms, now_ms),
        )
        con.execute(
            "INSERT OR IGNORE INTO transcript_events"
            "(session_id, seq, event_json, created_at, message_role) "
            "VALUES(?, 0, ?, ?, NULL)",
            ("sid-probe-main", json.dumps({"type": "session", "id": "sid-probe-main"}), now_ms),
        )
        con.execute("COMMIT")
    finally:
        con.close()
    print(json.dumps({"ok": True, "key": "agent:probe:main", "sessionId": "sid-probe-main"}))


def cmd_sync_sqlite(db_path, gw_port, gw_state_file):
    p = pathlib.Path(db_path)
    if not p.is_file():
        return
    received = []
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{gw_port}/__test/state", timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            received = data.get("received") or []
    except Exception:
        pass
    gw_sessions = []
    sf = pathlib.Path(gw_state_file)
    if sf.is_file():
        try:
            gw_sessions = json.loads(sf.read_text(encoding="utf-8")).get("sessions") or []
        except Exception:
            pass
    if not received and not gw_sessions:
        return
    con = sqlite3.connect(str(p), isolation_level=None, timeout=10)
    try:
        con.execute("PRAGMA busy_timeout=5000")
        now_ms = int(time.time() * 1000)
        con.execute("BEGIN IMMEDIATE")
        for idx, item in enumerate(received, start=1):
            text = item.get("text", "")
            at = item.get("at", "")
            ev_obj = {
                "type": "message",
                "id": f"e-user-{idx}",
                "parentId": None,
                "timestamp": at,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
            con.execute(
                "INSERT OR IGNORE INTO transcript_events"
                "(session_id, seq, event_json, created_at, message_role) "
                "VALUES(?, ?, ?, ?, 'user')",
                ("sid-probe-main", idx, json.dumps(ev_obj, ensure_ascii=False), now_ms),
            )
        for sess in gw_sessions:
            skey = sess.get("key")
            sid = sess.get("acpx_session_id")
            if skey and sid:
                con.execute(
                    "INSERT OR IGNORE INTO session_nodes"
                    "(session_key, current_session_id, entry_json, updated_at, snapshot_revision, created_at, created_via, created_actor_type) "
                    "VALUES(?, ?, ?, ?, 0, ?, 'spawn', 'agent')",
                    (skey, sid, "{}", now_ms, now_ms),
                )
                con.execute(
                    "INSERT OR IGNORE INTO transcript_events"
                    "(session_id, seq, event_json, created_at, message_role) "
                    "VALUES(?, 0, ?, ?, NULL)",
                    (sid, json.dumps({"type": "session", "id": sid}), now_ms),
                )
        con.execute("COMMIT")
    finally:
        con.close()


def cmd_sessions(gw_state_file):
    state = json.loads(pathlib.Path(gw_state_file).read_text(encoding="utf-8"))
    sessions = [{"key": "agent:probe:main"}] + [{"key": s["key"]} for s in state.get("sessions", [])]
    print(json.dumps({"sessions": sessions}, ensure_ascii=False))


def cmd_export(gw_state_file, export_root, key):
    state = json.loads(pathlib.Path(gw_state_file).read_text(encoding="utf-8"))
    sess = next(s for s in state.get("sessions", []) if s["key"] == key)
    out_dir = pathlib.Path(export_root) / "openclaw-trajectory-e2e"
    out_dir.mkdir(parents=True, exist_ok=True)
    sid = sess.get("acpx_session_id") or "00000000-0000-4000-8000-000000000000"
    base = {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": sid, "sessionKey": key}
    events = [dict(base, source="runtime", type="session.started", seq=1, sourceSeq=1)]
    seq = 0
    for turn in sess.get("turns", []):
        for typ, role, content in (
            ("user.message", "user", turn["user_text"]),
            ("assistant.message", "assistant", [{"type": "text", "text": turn["reply_text"]}]),
        ):
            seq += 1
            events.append(dict(
                base,
                source="transcript",
                type=typ,
                seq=seq + 1,
                sourceSeq=seq,
                entryId=f"e{seq}",
                data={"message": {"role": role, "content": content}},
            ))
    (out_dir / "events.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        encoding="utf-8",
    )
    (out_dir / "manifest.json").write_text(
        json.dumps(
            {
                "traceSchema": "openclaw-trajectory",
                "schemaVersion": 1,
                "sessionId": sid,
                "sessionKey": key,
                "eventCount": len(events),
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(
        json.dumps(
            {
                "outputDir": "/tmp/lab/work/.openclaw/trajectory-exports/" + out_dir.name,
                "files": ["manifest.json", "events.jsonl"],
            },
            ensure_ascii=False,
        )
    )


if CMD == "s2-create":
    cmd_s2_create(sys.argv[3])
elif CMD == "sync-sqlite":
    cmd_sync_sqlite(sys.argv[3], sys.argv[4], sys.argv[5])
elif CMD == "sessions":
    cmd_sessions(sys.argv[3])
elif CMD == "export":
    cmd_export(sys.argv[3], sys.argv[4], sys.argv[5])
else:
    sys.stderr.write(f"unknown helper cmd: {CMD}\n")
    sys.exit(2)
'''

FAKE_DOCKER_ZSH_TEMPLATE = r'''#!/bin/zsh
# E2E 離線整合測試用假 docker：
# - start：啟動真實 ui-driver/fake-ui/fake_gateway.mjs（綁動態空閒埠，--mode diag-replies，連向臨時假 Ollama）
# - exec -i ... node --input-type=module - (check|query)：把標準輸入交給本機真實 node 執行真實 sqlite_query.mjs
# - exec ... gateway call sessions.create：建立真實 WAL SQLite 資料庫與 agent:probe:main 主列
# - exec ... sessions / export-trajectory / sh / tar：供真實 b2_tools.py 完成 R4 全套驗證
set -u; setopt extendedglob
S=$FAKE_DOCKER_DIR; C=$S/containers; R=$S/root
REAL_NODE=@REAL_NODE@
FAKE_GATEWAY=@FAKE_GATEWAY@
E2E_HELPER=@E2E_HELPER@
SCHEMA_DB=@SCHEMA_DB@
mkdir -p "$C" "$R/tmp/lab"
logline="$*"
logline=${logline//OPENCLAW_GATEWAY_TOKEN=[^ ]#/OPENCLAW_GATEWAY_TOKEN=<redacted>}
logline=${logline//LAB_CFG_B64=[^ ]#/LAB_CFG_B64=<redacted>}
print -r -- "$logline" >> "$S/calls.log"

find_c() {
  local f
  REPLY=""
  for f in $C/*(N); do
    if [[ ${f:t} == $1 || "$(sed -n 1p $f)" == $1 ]]; then REPLY=$f; return 0; fi
  done
  return 1
}
render() {
  local out=$1 id=${2:t} name label st running=false
  { read -r name; read -r label; read -r st } < "$2"
  if [[ $st == running ]]; then running=true; fi
  local slash_name=/$name
  out=${out//'{{.Id}}'/$id}; out=${out//'{{.ID}}'/$id}
  out=${out//'{{.Name}}'/$slash_name}; out=${out//'{{.Names}}'/$name}
  out=${out//'{{index .Config.Labels "dot.b2diag"}}'/$label}
  out=${out//'{{.State.Status}}'/$st}; out=${out//'{{.Status}}'/$st}
  out=${out//'{{.State.Running}}'/$running}
  print -r -- "$out"
}
set_status() {
  local name label st
  { read -r name; read -r label; read -r st } < "$1"
  print -l -- "$name" "$label" "$2" > "$1"
}
need_c() {
  if ! find_c "$1"; then
    print -u2 "Error response from daemon: No such container: $1"
    exit 1
  fi
}
ui_stop() {
  if [[ -s $S/ui.pid ]]; then
    local upid=$(<$S/ui.pid) i
    kill -TERM "$upid" 2>/dev/null || true
    for i in {1..25}; do
      if ! kill -0 "$upid" 2>/dev/null; then break; fi
      sleep 0.2
    done
    if kill -0 "$upid" 2>/dev/null; then
      kill -KILL "$upid" 2>/dev/null || true
      for i in {1..10}; do
        if ! kill -0 "$upid" 2>/dev/null; then break; fi
        sleep 0.2
      done
    fi
    rm -f "$S/ui.pid"
  fi
}

cmd=$1; shift
case $cmd in
  create)
    name="" label="" model="qwen3.6:35b-mlx"
    while (( $# )); do
      case $1 in
        --name) name=$2; shift 2 ;;
        --label) label=${2#dot.b2diag=}; shift 2 ;;
        -e)
          case $2 in
            OPENCLAW_GATEWAY_TOKEN=*) umask 077; print -rn -- "${2#*=}" > "$S/token" ;;
            ANTHROPIC_BASE_URL=*)
              if [[ $2 =~ ':([0-9]+)$' ]]; then print -r -- "$match[1]" > "$S/ollama_port"; fi ;;
            ANTHROPIC_DEFAULT_SONNET_MODEL=*) model=${2#*=} ;;
          esac
          shift 2 ;;
        -p)
          pp=${2#127.0.0.1:}
          print -r -- "${pp%%:*}" > "$S/port"
          shift 2 ;;
        *) shift ;;
      esac
    done
    print -r -- "$model" > "$S/model"
    id=$(openssl rand -hex 32)
    print -l -- "$name" "$label" created > "$C/$id"
    print -r -- "$id" ;;
  start)
    need_c "$1"
    set_status "$REPLY" running
    mkdir -p "$R/tmp/lab/state/agents"
    local gw_port=$(<$S/port)
    local ollama_port=$(<$S/ollama_port)
    local model=$(<$S/model)
    "$REAL_NODE" "$FAKE_GATEWAY" \
      --port "$gw_port" \
      --token-file "$S/token" \
      --state-dir "$R/tmp/lab" \
      --mode diag-replies \
      --model-url "http://127.0.0.1:$ollama_port" \
      --model "$model" \
      < /dev/null > "$S/fake_gateway.stdout.log" 2> "$S/fake_gateway.stderr.log" &!
    print -r -- "$!" > "$S/ui.pid"
    print -r -- "$1" ;;
  stop)
    need_c "${@[-1]}"
    set_status "$REPLY" exited
    ui_stop
    print -r -- "${@[-1]}" ;;
  rm)
    need_c "$1"
    if [[ "$(sed -n 3p "$REPLY")" == running ]]; then
      print -u2 "Error response from daemon: cannot remove a running container"
      exit 1
    fi
    rm -f "$REPLY"
    ui_stop
    print -r -- "$1" ;;
  inspect)
    if ! find_c "$3"; then print -u2 "Error: No such object: $3"; exit 1; fi
    render "$2" "$REPLY" ;;
  ps)
    filter="" format='{{.ID}} {{.Names}} {{.Status}}'
    while (( $# )); do
      case $1 in
        --filter) filter=${2#label=dot.b2diag=}; shift 2 ;;
        --format) format=$2; shift 2 ;;
        *) shift ;;
      esac
    done
    for f in $C/*(N); do
      if [[ -z $filter || "$(sed -n 2p "$f")" == $filter ]]; then render "$format" "$f"; fi
    done ;;
  image)
    print -r -- "${@[-1]}" ;;
  logs)
    need_c "$1"
    if [[ -f $R/tmp/lab/gateway.log ]]; then
      cat "$R/tmp/lab/gateway.log"
    else
      print -r -- "$(date -u +%Y-%m-%dT%H:%M:%SZ) [gateway] fake_gateway ready"
    fi ;;
  top)
    need_c "$1"
    print -r -- "PID PPID USER ARGS"
    print -r -- "1 0 node fake_gateway" ;;
  exec)
    if [[ $1 == -i ]]; then shift; fi
    need_c "$1"; shift
    if [[ "$(sed -n 3p "$REPLY")" != running ]]; then
      print -u2 "Error response from daemon: container is not running"
      exit 1
    fi
    if [[ $1 == node && $2 == --version ]]; then
      exec "$REAL_NODE" --version
    elif [[ $1 == node && $2 == --input-type=module && $3 == - ]]; then
      mode=$4
      host_db="$R$5"
      if [[ $mode == check ]]; then
        exec "$REAL_NODE" --input-type=module - check "$host_db"
      elif [[ $mode == query ]]; then
        if [[ -f $host_db && -s $S/port ]]; then
          /usr/bin/env python3 "$E2E_HELPER" "$SCHEMA_DB" sync-sqlite "$host_db" "$(<$S/port)" "$R/tmp/lab/gateway-state.json" < /dev/null 2>> "$S/sync.err" || true
        fi
        exec "$REAL_NODE" --input-type=module - query "$host_db" "$6" "$7"
      else
        exec "$REAL_NODE" --input-type=module - "${@[4,-1]}"
      fi
    elif [[ $1 == node && $2 == -e ]]; then
      [[ $3 =~ 'host.docker.internal:([0-9]+)' ]] || { print -u2 "fake docker: no port"; exit 1; }
      /usr/bin/curl -s --max-time 5 "http://127.0.0.1:$match[1]/api/version" || exit 1
    elif [[ "$*" == *"doctor --lint"* ]]; then
      cat "$FAKE_DOCTOR_JSON"
    elif [[ "$*" == *"gateway call sessions.create"* ]]; then
      /usr/bin/env python3 "$E2E_HELPER" "$SCHEMA_DB" s2-create "$R/tmp/lab/state/agents/probe/agent/openclaw-agent.sqlite"
    elif [[ "$*" == *"sessions --all-agents"* ]]; then
      /usr/bin/env python3 "$E2E_HELPER" "$SCHEMA_DB" sessions "$R/tmp/lab/gateway-state.json"
    elif [[ "$*" == *"sessions export-trajectory"* ]]; then
      ki=${@[(i)--session-key]}; key=${@[ki+1]}
      if [[ $key == agent:probe:main ]]; then
        print -r -- '{"outputDir":"/tmp/lab/work/.openclaw/trajectory-exports/main-e2e","files":[]}'
      else
        mkdir -p "$R/tmp/lab/work/.openclaw/trajectory-exports"
        /usr/bin/env python3 "$E2E_HELPER" "$SCHEMA_DB" export "$R/tmp/lab/gateway-state.json" "$R/tmp/lab/work/.openclaw/trajectory-exports" "$key"
      fi
    elif [[ $1 == sh ]]; then
      sh -c "$3" sh "$R$5" "$6"
    elif [[ $1 == tar ]]; then
      COPYFILE_DISABLE=1 tar -C "$R$3" -cf - "${@[6,-1]}"
    elif [[ $1 == cat ]]; then
      cat "$R$2"
    elif [[ $1 == find ]]; then
      find "$R$2" "${@[3,-1]}"
    else
      print -u2 "fake docker e2e: unsupported exec: $*"
      exit 1
    fi ;;
  *)
    print -u2 "fake docker e2e: unsupported command: $cmd $*"
    exit 1 ;;
esac
'''


# ---------------------------------------------------------------- 測試上下文

class E2ECtx:
    def __init__(self, name, entry_src):
        self.name = name
        self.entry_src = pathlib.Path(entry_src).resolve()
        self.dir = SCRATCH_ROOT / name
        if self.dir.exists():
            subprocess.run(["chmod", "-R", "u+rwx", str(self.dir)], capture_output=True)
            shutil.rmtree(self.dir)
        self.dir.mkdir(parents=True)
        self.root = self.dir / "root"
        self.root.mkdir()
        self.docker = self.dir / "docker"
        self.docker.mkdir()
        self.ports = alloc_free_ports(2)  # (ollama_port, gw_port)
        self.proc_tag = f"fake_e2e_ollama_{name}"
        self.ollama_py = self.dir / f"{self.proc_tag}.py"
        self.ollama = self.dir / f"{self.proc_tag}.zsh"
        self.helper = self.dir / "e2e_docker_helper.py"
        self.fake_docker = self.dir / "fake_docker_e2e.zsh"
        self.entry = self.dir / "b2_diag.e2e.zsh"
        self.approval = self.dir / "approval.json"
        self.manifest = self.dir / "model.manifest"
        self.manifest.write_text('{"layers":[]}', encoding="utf-8")
        self.shim_log = self.dir / "shim.log"
        self.shim_log.write_text("", encoding="utf-8")
        self._write_fakes()

    def _write_fakes(self):
        self.ollama_py.write_text(FAKE_OLLAMA_PY, encoding="utf-8")
        self.ollama_py.chmod(0o755)
        self.ollama.write_text(
            "#!/bin/zsh\n"
            f"HERE=${{0:A:h}}\n"
            f'if [[ ${{1:-}} != serve ]]; then exec /usr/bin/env python3 "$HERE/{self.ollama_py.name}" "$@"; fi\n'
            f'/usr/bin/env python3 "$HERE/{self.ollama_py.name}" "$@" &\n'
            "pid=$!\n"
            "trap 'kill -TERM $pid 2>/dev/null; wait $pid 2>/dev/null; exit 143' TERM INT\n"
            "wait $pid\n",
            encoding="utf-8",
        )
        self.ollama.chmod(0o755)

        self.helper.write_text(E2E_HELPER_PY, encoding="utf-8")
        self.helper.chmod(0o755)

        q = shlex.quote
        docker_src = (
            FAKE_DOCKER_ZSH_TEMPLATE
            .replace("@REAL_NODE@", q(REAL_NODE))
            .replace("@FAKE_GATEWAY@", q(str(REAL_FAKE_GATEWAY)))
            .replace("@E2E_HELPER@", q(str(self.helper)))
            .replace("@SCHEMA_DB@", q(str(SCHEMA_DB)))
        )
        self.fake_docker.write_text(docker_src, encoding="utf-8")
        self.fake_docker.chmod(0o755)

    def build_entry(self):
        src = self.entry_src.read_text(encoding="utf-8")
        idx = src.index(MAIN_MARK)
        q = shlex.quote
        overrides = f"""
# ===== E2E 離線測試覆寫（只存在於暫時腳本；四元件與 Node／Chrome 全為真實檔案） =====
HERE={q(str(DIAG))}; PLAN={q(str(PLAN))}
LIB={q(str(REAL_LIB))}; TOOLS={q(str(REAL_TOOLS))}
ROOT={q(str(self.root))}
D={q(str(self.fake_docker))}
OLLAMA={q(str(self.ollama))}
NODE={q(REAL_NODE)}
CHROME={q(REAL_CHROME)}
PROBE={q(str(REAL_PROBE))}
SQLITE_QUERY={q(str(REAL_SQLITE_QUERY))}
DIAG_JUDGE={q(str(REAL_DIAG_JUDGE))}
PW_CORE={q(str(REAL_PW_CORE))}
APPROVAL={q(str(self.approval))}
TEMPLATE={q(str(REAL_TEMPLATE))}
DOCTOR_BASELINE={q(str(REAL_BASELINE))}
MODEL_MANIFEST={q(str(self.manifest))}
OLLAMA_PORT={self.ports[0]}; GW_PORT={self.ports[1]}
PROC_PATTERN={q(self.proc_tag)}
MEM_MIN_PCT=0; GW_WAIT=30; CREATE_SETTLE=2; BROWSER_TERM_WAIT=5
T_CAP=30; T_S2=30; T_HOOK=30; T_LOGS=30; T_JUDGE=30; T_SESS=30; T_EXPORT=30
T_UI_CONNECT=30; PROBE_OUTER=180; PROBE_KILL_GRACE=5; R4_BUDGET=60; WATCHDOG_SECS=300
# 防線：確認容器與 Ollama 為替身、四個核心元件與 Node／Chrome 全為真實檔案、ROOT 已隔離
if [[ $D != {q(str(self.fake_docker))} || $OLLAMA != {q(str(self.ollama))} || $ROOT == {q(str(ROOT))} \
   || $PROBE != {q(str(REAL_PROBE))} || $SQLITE_QUERY != {q(str(REAL_SQLITE_QUERY))} || $DIAG_JUDGE != {q(str(REAL_DIAG_JUDGE))} \
   || $NODE != {q(REAL_NODE)} || $CHROME != {q(REAL_CHROME)} ]]; then
  print -u2 "E: E2E 測試覆寫檢查失敗，不進入主流程"; exit 97
fi
"""
        self.entry.write_text(src[:idx] + overrides + src[idx:], encoding="utf-8")

    def write_approval(self):
        files = [self.entry, REAL_PROBE, REAL_SQLITE_QUERY, REAL_DIAG_JUDGE, REAL_TOOLS, REAL_LIB]
        now = datetime.datetime.now().astimezone()
        approval = {
            "schema": "b2diag-approval-v1",
            "valid_from": (now - datetime.timedelta(days=1)).isoformat(),
            "valid_until": (now + datetime.timedelta(days=1)).isoformat(),
            "files": [{"path": relname(f), "sha256": sha256_file(f)} for f in files],
        }
        src_text = self.entry_src.read_text(encoding="utf-8")
        const = {
            k: re.search(rf"^typeset -g {k}=(\S+)", src_text, re.M).group(1)
            for k in ("IMAGE", "MODEL", "OLLAMA_VERSION")
        }
        fp = subprocess.run(
            [
                sys.executable, "-I", str(REAL_TOOLS), "env-fingerprint",
                str(PLAN), REAL_NODE, REAL_CHROME, str(self.manifest),
                const["IMAGE"], const["MODEL"], const["OLLAMA_VERSION"],
            ],
            capture_output=True,
            text=True,
        )
        assert fp.returncode == 0, f"env-fingerprint 失敗：{fp.stderr}"
        approval["environment"] = json.loads(fp.stdout)["environment"]
        self.approval.write_text(json.dumps(approval, ensure_ascii=False, indent=1), encoding="utf-8")

    def run(self, scenario="S2", timeout=300):
        self.build_entry()
        self.write_approval()
        env = dict(
            os.environ,
            PYTHONDONTWRITEBYTECODE="1",
            B2_EXECUTOR="agent",
            FAKE_DOCKER_DIR=str(self.docker),
            FAKE_DOCTOR_JSON=str(REAL_BASELINE),
            SHIM_LOG=str(self.shim_log),
            PATH=f"{FAKES / 'shim-bin'}:{os.environ['PATH']}",
        )
        runs_dir = self.root / ".scratch" / "b2-diag" / "runs"
        stdout_path = self.dir / "stdout.txt"
        stderr_path = self.dir / "stderr.txt"
        proc = None
        timed_out = False
        leftover_procs = []
        leftover_ports = []
        leftover_containers = []
        try:
            with open(stdout_path, "w", encoding="utf-8") as fo, open(stderr_path, "w", encoding="utf-8") as fe:
                proc = subprocess.Popen(
                    ["/bin/zsh", str(self.entry), scenario],
                    env=env,
                    cwd=self.dir,
                    start_new_session=True,
                    stdout=fo,
                    stderr=fe,
                )
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    fe.write("\n[e2e test] timed out\n")
                    fe.flush()

            # 先取得原始殘留快照（絕不在此之前呼叫 os.killpg 或任何終止操作）
            leftover_procs, leftover_ports = snapshot_leftovers(
                [str(self.dir), self.proc_tag],
                pgid=proc.pid,
                ports=self.ports,
            )
            cdir = self.docker / "containers"
            leftover_containers = sorted(f.name[:12] for f in cdir.iterdir()) if cdir.exists() else []
        finally:
            cleanup_leftovers([str(self.dir), self.proc_tag], proc=proc)

        works = sorted(runs_dir.glob("*")) if runs_dir.exists() else []
        work = works[0] if works else None
        ev = work / "evidence" if work else None
        tok_path = self.docker / "token"
        token = tok_path.read_text(encoding="utf-8").strip() if tok_path.exists() else None
        subprocess.run(["chmod", "-R", "u+rwx", str(self.dir)], capture_output=True)

        return {
            "ctx": self,
            "rc": proc.returncode if proc is not None else None,
            "timed_out": timed_out,
            "work": work,
            "ev": ev,
            "steps": load_jsonl(work / "steps.jsonl") if work else [],
            "report": load_jsonl(work / "cleanup-report.jsonl") if work else [],
            "summary": load_json(work / "run-summary.json") if work else None,
            "hooks": [ln.split()[1] for ln in read_text(ev / "sqlite" / "hook-calls.log").splitlines() if len(ln.split()) >= 2] if ev else [],
            "calls": read_text(self.docker / "calls.log").splitlines(),
            "stdout": read_text(stdout_path),
            "stderr": read_text(stderr_path),
            "shim": read_text(self.shim_log).strip(),
            "token": token,
            "leftover_procs": leftover_procs,
            "leftover_ports": leftover_ports,
            "leftover_containers": leftover_containers,
        }


def step_of(r, name):
    for s in r["steps"]:
        if s.get("step") == name:
            return s
    return None


def exit_report_detail(r):
    for x in r["report"]:
        if x.get("step") == "exit":
            return x.get("detail", "")
    return ""


def leftover_proc_check(name, leftover_procs):
    return (
        f"[{name}] 結束後無殘留 Chrome / fake_gateway / ollama 或同群組子程序（殘留：{leftover_procs}）",
        len(leftover_procs) == 0,
    )


def common_checks(r):
    name = r["ctx"].name
    ports = r["ctx"].ports
    checks = [
        (f"[{name}] 未使用禁止埠 11439/18960（實際：{ports}）", not (set(ports) & FORBIDDEN_PORTS)),
        (f"[{name}] 受測程序未逾時", not r.get("timed_out", False)),
        (f"[{name}] 有結果目錄與清理報告 exit 紀錄", bool(r["work"]) and bool(exit_report_detail(r))),
        (f"[{name}] cleanup_failed == 0（{exit_report_detail(r)}）",
         "cleanup_failed=0" in exit_report_detail(r) and (r["summary"] or {}).get("cleanup_failed") == 0),
        (f"[{name}] steps.jsonl 與 cleanup-report.jsonl 每行都是合法 JSON",
         not any("_bad" in x for x in r["steps"] + r["report"])),
        (f"[{name}] shim（裸名稱 docker/ollama）未被呼叫", r["shim"] == ""),
        leftover_proc_check(name, r["leftover_procs"]),
        (f"[{name}] 結束後無測試埠佔用（殘留：{r['leftover_ports']}）", len(r["leftover_ports"]) == 0),
        (f"[{name}] 結束後無殘留假容器（殘留：{r['leftover_containers']}）", len(r["leftover_containers"]) == 0),
        (f"[{name}] 瀏覽器資料目錄已清除", not (r["work"] / "browser-profile").exists() if r["work"] else True),
        (f"[{name}] run-summary.json 的 final 與實際退出碼一致",
         bool(r["summary"]) and r["summary"].get("final") == r["rc"]),
    ]
    if r["work"] and r["token"]:
        tf = r["ctx"].dir / "scan-token.txt"
        tf.write_text(r["token"], encoding="utf-8")
        sc = subprocess.run(
            [sys.executable, "-I", str(REAL_TOOLS), "scan-token", str(tf),
             str(r["work"]), str(r["ctx"].dir / "stdout.txt"), str(r["ctx"].dir / "stderr.txt")],
            capture_output=True,
            text=True,
        )
        checks.append((f"[{name}] scan-token 驗證無 token 外洩（rc={sc.returncode}）", sc.returncode == 0))
    return checks


# ---------------------------------------------------------------- 案例 1：S2 真實四元件 E2E 通過路徑

def case1_s2_e2e_pass(entry_src):
    ctx = E2ECtx("case1_s2_e2e_pass", entry_src)
    r = ctx.run("S2", timeout=300)
    ev = r["ev"]
    n = ctx.name

    cap_check = load_json(ev / "capability" / "check.json") if ev else None
    cap_query = load_json(ev / "capability" / "query.json") if ev else None
    s2_q0 = load_json(ev / "sqlite" / "s2-q0.json") if ev else None
    s2_q1 = load_json(ev / "sqlite" / "s2-q1.json") if ev else None
    before_m1 = load_json(ev / "sqlite" / "before-m1.json") if ev else None
    done_m1 = load_json(ev / "sqlite" / "done-m1.json") if ev else None
    end_q = load_json(ev / "sqlite" / "end.json") if ev else None
    s2_create = load_json(ev / "s2-create.json") if ev else None
    probe_tl = load_json(ev / "probe" / "timeline.json") if ev else None
    probe_res = load_json(ev / "probe" / "result.json") if ev else None
    reply_chk = load_json(ev / "R4" / "reply-check.json") if ev else None
    judge = load_json(ev / "judge.json") if ev else None
    m1 = (judge.get("messages") or [{}])[0] if isinstance(judge, dict) else {}
    m1_81 = (m1.get("8.1") or {}).get("result") if isinstance(m1, dict) else None
    m1_82 = (m1.get("8.2") or {}).get("consistency") if isinstance(m1, dict) else None
    m1_83_obj = (m1.get("8.3") or {}) if isinstance(m1, dict) else {}
    m1_83 = m1_83_obj.get("result")
    m1_83_ok = m1_83_obj.get("ok_samples")
    q_ab_status = (judge.get("q_ab") or {}).get("status") if isinstance(judge, dict) else None

    checks = common_checks(r) + [
        (f"[{n}] b2_diag.sh 退出碼 0（實際：{r['rc']}，probe_rc={(r['summary'] or {}).get('probe_rc')}）",
         r["rc"] == 0),
        (f"[{n}] capability 階段真實 sqlite_query.mjs：db_exists=false 仍回 status=ok（check/query）",
         bool(cap_check) and cap_check.get("status") == "ok" and cap_check.get("db_exists") is False
         and bool(cap_query) and cap_query.get("status") == "ok" and cap_query.get("db_exists") is False),
        (f"[{n}] s2-q0 真實查詢 db_exists=false、s2-q1 與 before-m1 真實查詢 db_exists=true 且含 agent:probe:main（WAL）",
         bool(s2_q0) and s2_q0.get("db_exists") is False
         and bool(s2_q1) and s2_q1.get("db_exists") is True and s2_q1.get("journal_mode") == "wal"
         and any(row.get("session_key") == "agent:probe:main" for row in s2_q1.get("session_nodes", []))
         and bool(before_m1) and before_m1.get("db_exists") is True
         and any(row.get("session_key") == "agent:probe:main" for row in before_m1.get("session_nodes", []))),
        (f"[{n}] done-m1 與 end 真實 sqlite 查詢包含 spawn user 事件",
         bool(done_m1) and done_m1.get("status") == "ok"
         and any(e.get("message_role") == "user" and "/acp spawn" in (e.get("event_json") or "") for e in done_m1.get("transcript_events", []))
         and bool(end_q) and end_q.get("status") == "ok"
         and any(e.get("message_role") == "user" and "/acp spawn" in (e.get("event_json") or "") for e in end_q.get("transcript_events", []))),
        (f"[{n}] s2-create.json 分類為 accepted",
         bool(s2_create) and s2_create.get("classification") == "accepted"),
        (f"[{n}] 快照掛勾完整依序執行（{r['hooks']}）", r["hooks"] == EXPECTED_S2_HOOKS),
        (f"[{n}] evidence/messages.json 存在且 evidence/probe/ 不含 messages.json（不污染 --out-dir）",
         bool(ev) and (ev / "messages.json").is_file() and not (ev / "probe" / "messages.json").exists()),
        (f"[{n}] evidence/probe/timeline.json、result.json、reply.txt 皆存在且合法",
         bool(ev) and isinstance(probe_tl, dict) and len(probe_tl.get("messages", [])) == 2
         and isinstance(probe_res, dict) and probe_res.get("exit_code") == 0
         and (ev / "probe" / "reply.txt").is_file() and bool(read_text(ev / "probe" / "reply.txt").strip())),
        (f"[{n}] R4 全套真實驗證通過（m1-export.ok、verify-tree、check-evidence、reply-check ok=true）",
         bool(ev) and (ev / "R4" / "m1-export.ok").is_file()
         and bool(reply_chk) and reply_chk.get("ok") is True
         and (step_of(r, "R4-M1") or {}).get("ok") is True
         and (step_of(r, "R4-reply") or {}).get("ok") is True),
        (f"[{n}] evidence/judge.json 存在且合法（scenario=S2）",
         isinstance(judge, dict) and judge.get("scenario") == "S2" and judge.get("timeline_error") is None),
        (f"[{n}] judge.json s2_init.result == '支持本次初始化'（實際：{(judge or {}).get('s2_init', {}).get('result') if isinstance(judge, dict) else None}）",
         isinstance(judge, dict) and (judge.get("s2_init") or {}).get("result") == "支持本次初始化"),
        (f"[{n}] judge.json q_d.result == '成立'（實際：{(judge or {}).get('q_d', {}).get('result') if isinstance(judge, dict) else None}）",
         isinstance(judge, dict) and (judge.get("q_d") or {}).get("result") == "成立"),
        (f"[{n}] judge.json m1['8.1']['result'] == '有'（實際：{m1_81}）",
         m1_81 == "有"),
        (f"[{n}] judge.json m1['8.2']['consistency'] == '一致'（實際：{m1_82}）",
         m1_82 == "一致"),
        (f"[{n}] judge.json m1['8.3']['result'] == '有' 且 ok_samples >= 3（實際：{m1_83}，ok_samples={m1_83_ok}）",
         m1_83 == "有" and isinstance(m1_83_ok, int) and m1_83_ok >= 3),
        (f"[{n}] judge.json q_ab['status'] == '成立'（實際：{q_ab_status}）",
         q_ab_status == "成立"),
    ]

    # 額外印出診斷摘要（含 probe stderr 與 judge 細部結果，利於紅燈與跨元件觀察）
    if ev and (ev / "probe.stderr.txt").exists():
        perr = read_text(ev / "probe.stderr.txt").strip()
        if perr:
            print(f"  [{n}] probe.stderr.txt: {perr[:400]}", flush=True)
    if isinstance(judge, dict):
        m0 = (judge.get("messages") or [{}])[0]
        print(
            f"  [{n}] judge summary: s2_init={((judge.get('s2_init') or {}).get('result'))} "
            f"q_d={((judge.get('q_d') or {}).get('result'))} "
            f"q_ab={((judge.get('q_ab') or {}).get('status'))} "
            f"m1.8.1={((m0.get('8.1') or {}).get('result'))} "
            f"m1.8.2={((m0.get('8.2') or {}).get('consistency'))} "
            f"m1.8.3={((m0.get('8.3') or {}).get('result'))}",
            flush=True,
        )
    return r, checks


# ---------------------------------------------------------------- 案例 2：真實 sqlite_query.mjs 缺表觸發能力檢查 exit 67

def case2_capability_missing_table_67(entry_src):
    ctx = E2ECtx("case2_capability_missing_table_67", entry_src)
    # 啟動前在容器映射的暫存 DB 路徑放一個已存在但缺少 session_pending_inputs 表的真實 WAL SQLite 檔
    host_db = ctx.docker / "root" / "tmp" / "lab" / "state" / "agents" / "probe" / "agent" / "openclaw-agent.sqlite"
    init_sqlite_db(host_db, tables=("session_nodes", "transcript_events"), with_main=True)

    r = ctx.run("S2", timeout=180)
    ev = r["ev"]
    n = ctx.name
    cap_check = load_json(ev / "capability" / "check.json") if ev else None
    cap_step = step_of(r, "capability") or {}

    checks = common_checks(r) + [
        (f"[{n}] b2_diag.sh 在 capability 階段以 exit 67 結束（實際：{r['rc']}）", r["rc"] == 67),
        (f"[{n}] capability 步驟失敗且原因含 missing required tables: session_pending_inputs",
         cap_step.get("ok") is False
         and "session_pending_inputs" in (cap_step.get("detail") or "")),
        (f"[{n}] 真實 sqlite_query.mjs check 回傳 status=error、db_exists=true、session_pending_inputs=false",
         isinstance(cap_check, dict)
         and cap_check.get("status") == "error"
         and cap_check.get("db_exists") is True
         and (cap_check.get("tables_present") or {}).get("session_pending_inputs") is False),
        (f"[{n}] 未啟動 probe（無 browser.planned、無 probe 步驟、無 probe/browser.json）",
         bool(r["work"]) and not (r["work"] / "browser.planned").exists()
         and step_of(r, "probe") is None
         and not (ev / "probe" / "browser.json").exists()),
        (f"[{n}] 未執行 sessions.create 或任何快照掛勾",
         not any("sessions.create" in c for c in r["calls"]) and r["hooks"] == []),
    ]
    return r, checks


# ---------------------------------------------------------------- 案例 3：負面自我驗證——殘留偵測可抓到同群組子程序外洩

def case3_leftover_detector_catches_pgid_leak(entry_src):
    del entry_src
    name = "case3_leftover_detector_catches_pgid_leak"
    case_dir = SCRATCH_ROOT / name
    if case_dir.exists():
        subprocess.run(["chmod", "-R", "u+rwx", str(case_dir)], capture_output=True)
        shutil.rmtree(case_dir)
    case_dir.mkdir(parents=True)

    proc = None
    leftover_procs = []
    detected_check = (f"[{name}] 尚未執行殘留檢查", True)
    try:
        # 刻意以 start_new_session=True 啟動最小子 shell，在同群組背景留下 sleep 30 後立即退出
        proc = subprocess.Popen(
            ["/bin/zsh", "-c", "sleep 30 </dev/null >/dev/null 2>&1 & sleep 0.2"],
            cwd=case_dir,
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.wait(timeout=10)

        # 呼叫與 E2ECtx.run 同一套「先查後殺」快照與殘留檢查邏輯
        leftover_procs, _leftover_ports = snapshot_leftovers(
            [str(case_dir)],
            pgid=proc.pid,
            ports=(),
        )
        detected_check = leftover_proc_check(name, leftover_procs)
    finally:
        cleanup_leftovers([str(case_dir)], proc=proc)

    after_cleanup_procs, _ = snapshot_leftovers(
        [str(case_dir)],
        pgid=proc.pid,
        ports=(),
    )

    checks = [
        (f"[{name}] 最小子 shell 正常退出且未等待背景 sleep（rc={proc.returncode if proc else None}）",
         proc is not None and proc.returncode == 0),
        (f"[{name}] 殘留快照確實偵測到同群組 sleep 30（數量={len(leftover_procs)}，快照={leftover_procs}）",
         len(leftover_procs) >= 1 and any("sleep" in p and "30" in p for p in leftover_procs)),
        (f"[{name}] 對應的殘留檢查判定為失敗（check_ok={detected_check[1]}）",
         detected_check[1] is False),
        (f"[{name}] finally 補救清理後殘留歸零（清理後殘留={after_cleanup_procs}）",
         len(after_cleanup_procs) == 0),
    ]
    return {"rc": proc.returncode if proc else None}, checks


ALL_CASES = [
    ("case1_s2_e2e_pass", case1_s2_e2e_pass),
    ("case2_capability_missing_table_67", case2_capability_missing_table_67),
    ("case3_leftover_detector_catches_pgid_leak", case3_leftover_detector_catches_pgid_leak),
]


def main(argv=None):
    ap = argparse.ArgumentParser(description="B2 診斷四元件離線端到端整合測試")
    ap.add_argument("--entry", default=str(DEFAULT_ENTRY), help="受測 b2_diag.sh 路徑（預設為正式檔）")
    ap.add_argument("--only", default="", help="僅執行指定案例（逗號分隔）")
    args = ap.parse_args(argv)

    selected = {s.strip() for s in args.only.split(",") if s.strip()}
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    failed = 0
    results = []
    for name, fn in ALL_CASES:
        if selected and name not in selected:
            continue
        t0 = time.time()
        try:
            r, checks = fn(args.entry)
        except Exception as e:
            import traceback
            traceback.print_exc()
            r, checks = {"rc": None}, [(f"[{name}] 例外：{e}", False)]
        ok = all(c[1] for c in checks)
        failed += not ok
        print(f"{'OK  ' if ok else 'FAIL'} {name} rc={r.get('rc')} ({time.time() - t0:.1f}s，{len(checks)} 項檢查)", flush=True)
        for label, good in checks:
            if not good:
                print(f"       不符：{label}", flush=True)
        results.append({
            "name": name,
            "ok": ok,
            "rc": r.get("rc"),
            "checks": [{"check": c[0], "ok": bool(c[1])} for c in checks],
        })

    out = SCRATCH_ROOT / "e2e-results.json"
    out.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{len(results)} 個案例，{failed} 個不符；檢查項目共 {sum(len(x['checks']) for x in results)} 項", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
