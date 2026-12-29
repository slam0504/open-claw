"""sqlite_query.mjs 的離線測試（計畫 v3 第 3 節「sqlite 查詢」）。

執行方式（一個指令）：
    python3 -I 2026-12-04_B2計畫/診斷/tests/test_sqlite_query.py
暫存一律放在 <repo>/.scratch/b2-diag-dev/sqlite-judge/run-*/，不使用 /tmp。
資料表結構取自 .scratch/b2-diag-dev/schema-copy/（真實資料庫的副本）。
"""
import base64
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
# B2_TEST_QUERY_JS 只供「變異測試」（驗證測試能抓到壞掉的實作）使用，預設為正式腳本
QUERY_JS = Path(os.environ.get("B2_TEST_QUERY_JS") or HERE.parent / "sqlite_query.mjs")
REPO = HERE.parents[2]
SCHEMA_DB = REPO / ".scratch" / "b2-diag-dev" / "schema-copy" / "openclaw-agent.sqlite"
FIXTURE_SCHEMA_SQL = HERE / "fixtures" / "sqlite_schema.sql"
SCRATCH_ROOT = REPO / ".scratch" / "b2-diag-dev" / "sqlite-judge"
NODE = "/opt/homebrew/bin/node" if os.path.exists("/opt/homebrew/bin/node") else shutil.which("node")

MAIN_KEY = "agent:probe:main"
ACP_PREFIX = "agent:probe:acp:"
MAIN_SID = "sid-main"
ACP_KEY = ACP_PREFIX + "k1"
ACP_SID = "sid-acp"
TABLES = ("session_nodes", "transcript_events", "session_pending_inputs")

NAV_JSON = json.dumps({
    "version": 1, "report": {"kind": "canonical"}, "navigation": {}, "reset": {}, "model": {},
    "modelBytes": 0, "modelWithoutCheckpointBytes": 0, "withoutCustomDataBytes": 0,
})

# 一致性測試共用的結果（類別層級），讓量測值能在回報中印出
MEASURED = {}


def _extract_schema_sql_from_con(con, tables=TABLES):
    out = []
    for t in tables:
        row = con.execute("select sql from sqlite_master where type='table' and name=?", (t,)).fetchone()
        if not row:
            raise RuntimeError(f"資料表不存在：{t}")
        out.append(row[0])
        for (s,) in con.execute(
            "select sql from sqlite_master where type='index' and tbl_name=? and sql is not null order by name", (t,)
        ):
            out.append(s)
    return out


# @bdd-scenario: UC-6
def schema_sql(tables=TABLES):
    """從專案內公開 DDL 夾具讀出建表與索引敘述（不依賴 .scratch/）。"""
    if not FIXTURE_SCHEMA_SQL.exists():
        raise RuntimeError(f"找不到公開 DDL 夾具：{FIXTURE_SCHEMA_SQL}")
    con = sqlite3.connect(":memory:")
    try:
        con.executescript(FIXTURE_SCHEMA_SQL.read_text(encoding="utf-8"))
        return _extract_schema_sql_from_con(con, tables)
    finally:
        con.close()


def make_db(path, tables=TABLES):
    con = sqlite3.connect(path, isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL")
    for s in schema_sql(tables):
        con.execute(s)
    now = int(time.time() * 1000)
    if "session_nodes" in tables:
        for key, sid in ((MAIN_KEY, MAIN_SID), (ACP_KEY, ACP_SID), ("agent:other:main", "sid-other")):
            con.execute(
                "insert into session_nodes(session_key,current_session_id,entry_json,updated_at,snapshot_revision) "
                "values(?,?,?,?,0)", (key, sid, "{}", now))
    if "transcript_events" in tables:
        for sid in (MAIN_SID, ACP_SID, "sid-other"):
            con.execute(
                "insert into transcript_events(session_id,seq,event_json,created_at,message_role) values(?,0,?,?,NULL)",
                (sid, '{"type":"session"}', now))
    con.close()


def run_js(*args, env_extra=None, timeout=60):
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    p = subprocess.run([NODE, str(QUERY_JS), *args], capture_output=True, text=True, env=env, timeout=timeout)
    return p


def run_js_stdin(*args, timeout=60):
    """與容器內相同的呼叫方式：腳本內容經標準輸入傳入。"""
    with open(QUERY_JS, "rb") as f:
        return subprocess.run([NODE, "--input-type=module", "-", *args], stdin=f, capture_output=True, timeout=timeout, text=False)


WRITER_CODE = r'''
import sqlite3, sys, time, json, os
db, stopfile, outfile = sys.argv[1:4]
con = sqlite3.connect(db, isolation_level=None, timeout=30)
con.execute("PRAGMA busy_timeout=30000")
lat = []   # (開始時間 ms, 延遲 ms)，延遲＝BEGIN IMMEDIATE 到 COMMIT 完成
n = 0
while not os.path.exists(stopfile):
    n += 1
    t0 = time.perf_counter()
    con.execute("BEGIN IMMEDIATE")
    # 同一個寫入交易內寫入關聯的三筆資料：節點的 snapshot_revision、事件 seq、待處理輸入 seq 都是 n
    con.execute("update session_nodes set snapshot_revision=?, updated_at=? where session_key='agent:probe:main'", (n, n))
    con.execute("insert into transcript_events(session_id,seq,event_json,created_at,message_role) values('sid-main',?,?,?,?)",
                (n, json.dumps({"n": n}), n, "user"))
    con.execute("insert into session_pending_inputs(input_id,session_key,session_id,idempotency_key,run_id,request_hash,message_json,lifecycle_generation,state,accepted_at) "
                "values(?,?,?,?,?,?,?,?,?,?)", ("in%d" % n, "agent:probe:main", "sid-main", "idem%d" % n, "run", "h", "{}", "g", "queued", n))
    con.execute("COMMIT")
    t1 = time.perf_counter()
    lat.append((time.time() * 1000, (t1 - t0) * 1000))
    time.sleep(0.002)
con.close()
with open(outfile, "w") as f:
    json.dump({"count": n, "lat": lat}, f)
'''


def start_writer(db, stopfile, outfile):
    return subprocess.Popen([sys.executable, "-I", "-c", WRITER_CODE, str(db), str(stopfile), str(outfile)])


def checkpoint_truncate(db):
    con = sqlite3.connect(db, isolation_level=None, timeout=10)
    try:
        return con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()  # (busy, log, checkpointed)
    finally:
        con.close()


class SqliteQueryTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        cls.tmp = Path(tempfile.mkdtemp(prefix="run-", dir=SCRATCH_ROOT))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def new_db(self, name, tables=TABLES):
        path = self.tmp / name
        make_db(str(path), tables)
        return path


class TestBasics(SqliteQueryTestBase):
    def test_環境前提(self):
        self.assertTrue(NODE and os.path.exists(NODE))
        v = subprocess.run([NODE, "--version"], capture_output=True, text=True).stdout.strip()
        print(f"\n[環境] node={v} python={sys.version.split()[0]}")

    # @bdd-scenario: UC-6
    def test_公開schema夾具與真實schema副本一致(self):
        if not SCHEMA_DB.exists():
            self.skipTest("未驗證：本機缺 .scratch 歷史資料庫結構原件")
        src = sqlite3.connect(f"file:{SCHEMA_DB}?mode=ro", uri=True)
        try:
            real_ddl = _extract_schema_sql_from_con(src, TABLES)
        finally:
            src.close()
        fixture_ddl = schema_sql(TABLES)
        self.assertEqual(fixture_ddl, real_ddl)

    def test_query_正常輸出格式與篩選(self):
        db = self.new_db("basic.sqlite")
        p = run_js("query", str(db), MAIN_KEY, ACP_PREFIX)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(p.stdout.strip().splitlines()), 1, "標準輸出必須只有一行")
        o = json.loads(p.stdout)
        self.assertEqual(o["status"], "ok")
        self.assertEqual(o["mode"], "query")
        self.assertIs(o["db_exists"], True)
        self.assertEqual(o["journal_mode"], "wal")
        self.assertIsInstance(o["queried_at_ms"], int)
        for k in ("node_version", "sqlite_version"):
            self.assertTrue(o[k])
        keys = sorted(r["session_key"] for r in o["session_nodes"])
        self.assertEqual(keys, sorted([MAIN_KEY, ACP_KEY]), "不得包含 agent:other:main")
        sids = {e["session_id"] for e in o["transcript_events"]}
        self.assertEqual(sids, {MAIN_SID, ACP_SID})
        for e in o["transcript_events"]:
            self.assertIn(e["session_key"], (MAIN_KEY, ACP_KEY))
            self.assertIn("event_zstd_b64", e)
        self.assertEqual(o["pending_inputs"], {"count": 0, "rows": []})

    def test_query_透過標準輸入呼叫(self):
        db = self.new_db("stdin.sqlite")
        p = run_js_stdin("query", str(db), MAIN_KEY, ACP_PREFIX)
        self.assertEqual(p.returncode, 0, p.stderr)
        o = json.loads(p.stdout)
        self.assertEqual(o["status"], "ok")
        self.assertIs(o["db_exists"], True)

    def test_check_正常(self):
        db = self.new_db("check.sqlite")
        p = run_js("check", str(db))
        self.assertEqual(p.returncode, 0, p.stderr)
        o = json.loads(p.stdout)
        self.assertEqual(o["status"], "ok")
        self.assertEqual(o["mode"], "check")
        self.assertIs(o["db_exists"], True)
        self.assertEqual(o["journal_mode"], "wal")
        self.assertEqual(o["tables_present"], {t: True for t in TABLES})

    def test_check_缺資料表時回報錯誤(self):
        cases = [
            ("check-missing-one.sqlite", ("session_nodes", "transcript_events")),
            ("check-missing-two.sqlite", ("session_nodes",)),
            ("check-missing-all.sqlite", ()),
        ]
        for fname, present_tables in cases:
            missing_tables = [t for t in TABLES if t not in present_tables]
            db = self.new_db(fname, tables=present_tables)
            p = run_js("check", str(db))
            self.assertEqual(p.returncode, 1, f"{fname}: check 缺表必須回 exit 1，實際：{p.stdout} {p.stderr}")
            self.assertEqual(len(p.stdout.strip().splitlines()), 1, "標準輸出必須只有一行")
            o = json.loads(p.stdout)
            self.assertEqual(o["status"], "error")
            self.assertEqual(o["mode"], "check")
            self.assertIs(o["db_exists"], True)
            self.assertEqual(o["journal_mode"], "wal")
            self.assertIsInstance(o["node_version"], str)
            self.assertTrue(o["node_version"].startswith("v"))
            self.assertIsInstance(o["sqlite_version"], str)
            self.assertRegex(o["sqlite_version"], r"^\d+\.\d+\.\d+")
            self.assertEqual(o["tables_present"], {t: (t in present_tables) for t in TABLES})
            for mt in missing_tables:
                self.assertIn(mt, o["error"])
            for pt in present_tables:
                self.assertNotIn(pt, o["error"])
            pq = run_js("query", str(db), MAIN_KEY, ACP_PREFIX)
            self.assertEqual(pq.returncode, 1, f"{fname}: query 缺表必須回 exit 1")
            oq = json.loads(pq.stdout)
            self.assertEqual(oq["status"], "error")
            self.assertEqual(oq["mode"], "query")
            self.assertTrue(oq["error"])

    def test_check_檔案不存在(self):
        cases = [
            (self.tmp / "nope.sqlite", self.tmp / "nope.sqlite"),
            (self.tmp / "no-parent-check" / "nested" / "nope.sqlite", self.tmp / "no-parent-check"),
        ]
        for db_path, check_not_created in cases:
            p = run_js("check", str(db_path))
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(len(p.stdout.strip().splitlines()), 1, "標準輸出必須只有一行")
            o = json.loads(p.stdout)
            self.assertEqual(o["status"], "ok")
            self.assertEqual(o["mode"], "check")
            self.assertIs(o["db_exists"], False)
            self.assertIsNone(o["journal_mode"])
            self.assertEqual(o["tables_present"], {t: False for t in TABLES})
            self.assertIsInstance(o["node_version"], str)
            self.assertTrue(o["node_version"].startswith("v"))
            self.assertIsInstance(o["sqlite_version"], str)
            self.assertRegex(o["sqlite_version"], r"^\d+\.\d+\.\d+")
            self.assertFalse(db_path.exists())
            self.assertFalse(check_not_created.exists())

    def test_query_檔案不存在(self):
        cases = [
            (self.tmp / "nope-query.sqlite", self.tmp / "nope-query.sqlite"),
            (self.tmp / "no-parent-query" / "nested" / "nope.sqlite", self.tmp / "no-parent-query"),
        ]
        for db_path, check_not_created in cases:
            p = run_js("query", str(db_path), MAIN_KEY, ACP_PREFIX)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(len(p.stdout.strip().splitlines()), 1, "標準輸出必須只有一行")
            o = json.loads(p.stdout)
            self.assertEqual(o["status"], "ok")
            self.assertEqual(o["mode"], "query")
            self.assertIs(o["db_exists"], False)
            self.assertIsInstance(o["queried_at_ms"], int)
            self.assertIsNone(o["journal_mode"])
            self.assertEqual(o["session_nodes"], [])
            self.assertEqual(o["transcript_events"], [])
            self.assertEqual(o["pending_inputs"], {"count": 0, "rows": []})
            self.assertIsInstance(o["node_version"], str)
            self.assertTrue(o["node_version"].startswith("v"))
            self.assertIsInstance(o["sqlite_version"], str)
            self.assertRegex(o["sqlite_version"], r"^\d+\.\d+\.\d+")
            self.assertFalse(db_path.exists())
            self.assertFalse(check_not_created.exists())

    def test_不寫檔案且不建立資料庫(self):
        parent = self.tmp / "must-not-create-parent"
        missing = parent / "sub" / "must-not-create.sqlite"
        self.assertEqual(run_js("check", str(missing)).returncode, 0)
        self.assertFalse(missing.exists())
        self.assertFalse(parent.exists())
        self.assertEqual(run_js("query", str(missing), MAIN_KEY, ACP_PREFIX).returncode, 0)
        self.assertFalse(missing.exists())
        self.assertFalse(parent.exists())

    def test_損毀檔案_check與query皆失敗(self):
        corrupt = self.tmp / "corrupt.sqlite"
        corrupt.write_bytes(b"not a valid sqlite database content\n" * 16)
        for mode, args in (("check", ("check", str(corrupt))),
                           ("query", ("query", str(corrupt), MAIN_KEY, ACP_PREFIX))):
            p = run_js(*args)
            self.assertEqual(p.returncode, 1, f"{mode} 遇到損毀檔案必須回傳 exit 1")
            self.assertEqual(len(p.stdout.strip().splitlines()), 1)
            o = json.loads(p.stdout)
            self.assertEqual(o["status"], "error")
            self.assertEqual(o["mode"], mode)
            self.assertTrue(o["error"])

    def test_路徑為目錄_check與query皆失敗(self):
        dir_path = self.tmp / "dir-not-db.sqlite"
        dir_path.mkdir()
        for mode, args in (("check", ("check", str(dir_path))),
                           ("query", ("query", str(dir_path), MAIN_KEY, ACP_PREFIX))):
            p = run_js(*args)
            self.assertEqual(p.returncode, 1, f"{mode} 遇到目錄必須回傳 exit 1")
            self.assertEqual(len(p.stdout.strip().splitlines()), 1)
            o = json.loads(p.stdout)
            self.assertEqual(o["status"], "error")
            self.assertEqual(o["mode"], mode)
            self.assertTrue(o["error"])

    def test_父路徑非目錄_ENOTDIR_check與query皆失敗(self):
        regular_file = self.tmp / "regular-file"
        regular_file.write_text("x", encoding="utf-8")
        bad_path = regular_file / "child.sqlite"
        for mode, args in (("check", ("check", str(bad_path))),
                           ("query", ("query", str(bad_path), MAIN_KEY, ACP_PREFIX))):
            p = run_js(*args)
            self.assertEqual(p.returncode, 1, f"{mode} 遇到 ENOTDIR 必須回傳 exit 1")
            self.assertEqual(len(p.stdout.strip().splitlines()), 1)
            o = json.loads(p.stdout)
            self.assertEqual(o["status"], "error")
            self.assertEqual(o["mode"], mode)
            self.assertTrue(o["error"])

    def test_參數錯誤(self):
        p = run_js("query", "only-one-arg")
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(p.stdout)["status"], "error")
        p = run_js("bogus")
        self.assertEqual(p.returncode, 1)

    def test_唯讀連線無法寫入(self):
        # 以 node 直接用同樣的開啟方式嘗試寫入，確認 readOnly 確實生效
        db = self.new_db("ro.sqlite")
        code = (
            "import {DatabaseSync} from 'node:sqlite';"
            f"const d=new DatabaseSync({json.dumps(str(db))},{{readOnly:true}});"
            "try{d.exec(\"update session_nodes set updated_at=1\");console.log('WROTE')}catch(e){console.log('REFUSED')}"
            "d.close();"
        )
        p = subprocess.run([NODE, "--input-type=module", "-e", code], capture_output=True, text=True)
        self.assertEqual(p.stdout.strip(), "REFUSED")

    def test_event_zstd_輸出為_base64(self):
        from compression import zstd
        db = self.new_db("zstd.sqlite")
        plain = json.dumps({"type": "message", "message": {"role": "user", "content": [{"type": "text", "text": "壓縮內容"}]}},
                           ensure_ascii=False).encode()
        comp = zstd.compress(plain)
        con = sqlite3.connect(db, isolation_level=None)
        con.execute(
            "insert into transcript_events(session_id,seq,event_json,created_at,event_zstd,event_utf8_bytes,navigation_json,message_role) "
            "values(?,?,NULL,?,?,?,?,?)", (MAIN_SID, 1, 1, comp, len(plain), NAV_JSON, "user"))
        con.close()
        o = json.loads(run_js("query", str(db), MAIN_KEY, ACP_PREFIX).stdout)
        rows = [e for e in o["transcript_events"] if e["seq"] == 1 and e["session_id"] == MAIN_SID]
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertIsNone(r["event_json"])
        self.assertIsInstance(r["event_zstd_b64"], str)
        self.assertEqual(base64.b64decode(r["event_zstd_b64"]), comp)
        self.assertEqual(zstd.decompress(base64.b64decode(r["event_zstd_b64"])), plain)
        self.assertEqual(r["event_utf8_bytes"], len(plain))
        # 沒有壓縮欄位的列必須是 null
        r0 = [e for e in o["transcript_events"] if e["seq"] == 0 and e["session_id"] == MAIN_SID][0]
        self.assertIsNone(r0["event_zstd_b64"])


class TestExceptionRelease(SqliteQueryTestBase):
    def _assert_released(self, db):
        res = checkpoint_truncate(db)
        self.assertEqual(res[0], 0, f"checkpoint 回報 busy={res[0]}，表示仍有讀取交易卡住")

    def _write_some(self, db):
        con = sqlite3.connect(db, isolation_level=None)
        for i in range(1, 6):
            con.execute("insert into transcript_events(session_id,seq,event_json,created_at) values(?,?,?,?)",
                        (MAIN_SID, i, "{}", i))
        con.close()

    def test_對照組_讀取交易開著時_checkpoint_會_busy(self):
        """確認檢查方法本身有鑑別力：讀取交易開著時 busy 必為 1。"""
        db = self.new_db("control.sqlite")
        reader = sqlite3.connect(db, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("select count(*) from session_nodes").fetchone()
        self._write_some(db)
        res = checkpoint_truncate(db)
        self.assertEqual(res[0], 1, "對照組應為 busy=1，否則 checkpoint 檢查無鑑別力")
        reader.close()
        self.assertEqual(checkpoint_truncate(db)[0], 0)

    def test_正常查詢後交易已關閉(self):
        db = self.new_db("normal-release.sqlite")
        self._write_some(db)
        p = run_js("query", str(db), MAIN_KEY, ACP_PREFIX)
        self.assertEqual(json.loads(p.stdout)["status"], "ok")
        self._write_some_after(db)
        self._assert_released(db)

    def _write_some_after(self, db):
        con = sqlite3.connect(db, isolation_level=None)
        con.execute("insert into transcript_events(session_id,seq,event_json,created_at) values(?,?,?,?)",
                    (MAIN_SID, 100, "{}", 1))
        con.close()

    def _failure_case(self, point):
        db = self.new_db(f"inject-{point}.sqlite")
        self._write_some(db)
        t0 = time.time()
        p = run_js("query", str(db), MAIN_KEY, ACP_PREFIX, env_extra={"B2_SQLITE_QUERY_TEST_FAIL_AT": point})
        self.assertLess(time.time() - t0, 30, "程序必須結束")
        self.assertEqual(p.returncode, 1)
        lines = p.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1)
        o = json.loads(lines[0])
        self.assertEqual(o["status"], "error")
        self.assertEqual(o["mode"], "query")
        self.assertIn(point, o["error"])
        self._write_some_after(db)
        self._assert_released(db)

    def test_例外_交易開著且第一個查詢之後(self):
        self._failure_case("after-session-nodes")

    def test_例外_事件查詢之後(self):
        self._failure_case("after-events")

    def test_例外_COMMIT_之前(self):
        self._failure_case("before-commit")

    def test_注入點只在環境變數存在時生效(self):
        db = self.new_db("no-inject.sqlite")
        p = run_js("query", str(db), MAIN_KEY, ACP_PREFIX, env_extra={"B2_SQLITE_QUERY_TEST_FAIL_AT": ""})
        self.assertEqual(p.returncode, 0)
        env = {k: v for k, v in os.environ.items() if k != "B2_SQLITE_QUERY_TEST_FAIL_AT"}
        p = subprocess.run([NODE, str(QUERY_JS), "query", str(db), MAIN_KEY, ACP_PREFIX], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0)

    def test_例外_資料表不存在(self):
        db = self.new_db("missing-table.sqlite", tables=("session_nodes", "transcript_events"))
        self._write_some(db)
        p = run_js("query", str(db), MAIN_KEY, ACP_PREFIX)
        self.assertEqual(p.returncode, 1)
        o = json.loads(p.stdout)
        self.assertEqual(o["status"], "error")
        self.assertIn("session_pending_inputs", o["error"])
        self._write_some_after(db)
        self._assert_released(db)


class TestConsistency(SqliteQueryTestBase):
    N_QUERIES = 200

    def test_一致性_成對寫入的列要嘛都看到要嘛都沒看到(self):
        db = self.new_db("consistency.sqlite")
        stop = self.tmp / "stop"
        out = self.tmp / "writer.json"
        w = start_writer(db, stop, out)
        torn = []
        results = []
        try:
            time.sleep(0.3)  # 讓寫入程序先跑起來
            q_lat = []
            for i in range(self.N_QUERIES):
                t0 = time.time()
                p = run_js("query", str(db), MAIN_KEY, ACP_PREFIX)
                q_lat.append((t0 * 1000, time.time() * 1000))
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                o = json.loads(p.stdout)
                self.assertEqual(o["status"], "ok")
                node = [r for r in o["session_nodes"] if r["session_key"] == MAIN_KEY][0]
                rev = node["snapshot_revision"]
                ev = [e for e in o["transcript_events"] if e["session_id"] == MAIN_SID]
                seqs = sorted(e["seq"] for e in ev)
                pend = o["pending_inputs"]
                # 同一個寫入交易的三筆資料：snapshot_revision=n、transcript_events 有 seq 0..n、待處理輸入共 n 筆
                if seqs != list(range(rev + 1)) or pend["count"] != rev or len(pend["rows"]) != rev:
                    torn.append((i, rev, seqs[-3:], pend["count"]))
                results.append(rev)
        finally:
            stop.write_text("x")
            w.wait(timeout=60)
        self.assertEqual(torn, [], f"出現不完整的成對資料：{torn[:5]}")
        # 確認測試確實在寫入進行中查詢（若數值從未變動，測試沒有鑑別力）
        self.assertGreater(len(set(results)), 20, f"查詢期間寫入進度變動太少：{len(set(results))}")
        wd = json.loads(out.read_text())
        self.assertGreater(wd["count"], 50)
        lat = wd["lat"]
        q_start, q_end = q_lat[0][0], q_lat[-1][1]
        during = sorted(l for (t, l) in lat if q_start <= t <= q_end)
        before = sorted(l for (t, l) in lat if t < q_start)

        def pct(a, p):
            return a[min(len(a) - 1, int(len(a) * p))] if a else float("nan")

        MEASURED.update(queries=len(results), distinct_revisions=len(set(results)), writer_total=wd["count"],
                        during_n=len(during), during_p50=pct(during, .5), during_p95=pct(during, .95), during_max=during[-1],
                        before_n=len(before), before_p50=pct(before, .5), before_max=before[-1] if before else float("nan"))
        print("\n[量測] 一致性查詢次數=%(queries)d，查詢看到的不同寫入進度數=%(distinct_revisions)d，寫入程序交易總數=%(writer_total)d\n"
              "[量測] 查詢期間寫入延遲(毫秒) n=%(during_n)d p50=%(during_p50).2f p95=%(during_p95).2f max=%(during_max).2f\n"
              "[量測] 查詢前基準寫入延遲(毫秒) n=%(before_n)d p50=%(before_p50).2f max=%(before_max).2f（僅記錄，不作為通過條件）" % MEASURED)

    def test_交易關閉_查詢結束後_checkpoint_busy_為_0(self):
        db = self.new_db("close.sqlite")
        stop = self.tmp / "stop-close"
        out = self.tmp / "writer-close.json"
        w = start_writer(db, stop, out)
        try:
            time.sleep(0.3)
            for _ in range(10):
                self.assertEqual(run_js("query", str(db), MAIN_KEY, ACP_PREFIX).returncode, 0)
        finally:
            stop.write_text("x")
            w.wait(timeout=60)
        res = checkpoint_truncate(db)
        self.assertEqual(res[0], 0, f"busy={res[0]}")
        print(f"\n[交易關閉] wal_checkpoint(TRUNCATE) 結果 busy={res[0]} log={res[1]} checkpointed={res[2]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
