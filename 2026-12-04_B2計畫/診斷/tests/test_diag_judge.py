"""diag_judge.py 的離線測試：計畫 v3 第 8 節每張表的每一種組合各一個案例。

執行方式：python3 -I 2026-12-04_B2計畫/診斷/tests/test_diag_judge.py
（或 python3 -I -m unittest discover -s 2026-12-04_B2計畫/診斷/tests -p 'test_diag_judge.py'）
暫存放在 <repo>/.scratch/b2-diag-dev/sqlite-judge/judge-*/，不使用 /tmp。
"""
import base64
import importlib.util
import itertools
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
JUDGE_PATH = HERE.parent / "diag_judge.py"
REPO = HERE.parents[2]
SCRATCH_ROOT = REPO / ".scratch" / "b2-diag-dev" / "sqlite-judge"

spec = importlib.util.spec_from_file_location("diag_judge", JUDGE_PATH)
dj = importlib.util.module_from_spec(spec)
sys.modules["diag_judge"] = dj
spec.loader.exec_module(dj)

YES, NO, UNK, CHANGED = dj.YES, dj.NO, dj.UNK, dj.CHANGED
PRESS = 1_800_000_000_000          # 絕對 epoch 毫秒
SPAWN_TEXT = "/acp spawn claude --bind here"
TASK_TEXT = "請整理三點條列，並寫出代碼 B2D-1"
NAV = json.dumps({"version": 1})


# ---------------------------------------------------------------- 測試資料建構

def user_event(text, as_list=True):
    content = [{"type": "text", "text": text}] if as_list else text
    return {"type": "message", "id": "e", "parentId": None, "timestamp": "t",
            "message": {"role": "user", "content": content}}


def assistant_event(text):
    return {"type": "message", "id": "a", "parentId": None, "timestamp": "t",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}


def row(seq, obj, role, session_key=dj.MAIN_KEY, zstd=False, raw_json=None):
    r = {"session_key": session_key, "session_id": "sid", "seq": seq, "message_role": role, "event_json": None, "event_zstd_b64": None}
    payload = raw_json if raw_json is not None else json.dumps(obj, ensure_ascii=False)
    if zstd:
        from compression import zstd as z
        r["event_zstd_b64"] = base64.b64encode(z.compress(payload.encode())).decode()
    else:
        r["event_json"] = payload
    return r


def query(rows=(), nodes=(dj.MAIN_KEY,)):
    return {"status": "ok", "mode": "query", "session_nodes": [{"session_key": k} for k in nodes],
            "transcript_events": list(rows), "pending_inputs": {"count": 0, "rows": []}}


def q_yes(text=SPAWN_TEXT):
    return query([row(1, user_event(text), "user")])


def q_no(text=SPAWN_TEXT):
    return query([row(1, assistant_event("別的內容"), "assistant")])


Q_ERR = {"status": "error", "mode": "query", "error": "database is locked"}


def point_query(kind, text=SPAWN_TEXT):
    return {YES: q_yes(text), NO: q_no(text), UNK: Q_ERR}[kind]


def samples(done_rel, seen_flags, start_offset=0, step=1000):
    """完成後的取樣；seen_flags 元素為 True／False／None（None＝讀取失敗）。"""
    out = []
    for i, f in enumerate(seen_flags):
        s = {"t_ms": done_rel + start_offset + i * step, "connected": True, "emptied": True, "input_ok": True, "stop": False,
             "user_seen": f, "match_count": 1 if f else 0, "read_error": None if f is not None else "boom"}
        out.append(s)
    return out


def tl_msg(mid, kind, text, post_seen=(True,) * 16, press=PRESS, pressed=True, completed=True, c=(1000, 6000, 2000),
           after_user=True):
    done = max(c) if completed else None
    return {"id": mid, "kind": kind, "text": text, "pressed": pressed, "press_at_ms": press,
            "samples": samples(done if done is not None else 0, post_seen) if completed else [],
            "c1_at_ms": c[0] if completed else None, "c2_at_ms": c[1] if completed else None,
            "c3_at_ms": c[2] if completed else None, "completed": completed,
            "b2_after_user_would_pass": after_user, "user_first_seen_ms": 100, "user_last_seen_ms": 20000,
            "post_done_samples": {"ok": len(post_seen), "failed": 0, "last_ok_user_seen": True}}


def iso(ms):
    import datetime
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).isoformat(timespec="milliseconds")


class EvBuilder:
    def __init__(self, root, name):
        self.ev = Path(root) / name
        (self.ev / "probe").mkdir(parents=True)
        (self.ev / "sqlite").mkdir()

    def timeline(self, msgs):
        (self.ev / "probe" / "timeline.json").write_text(json.dumps({"messages": msgs, "snapshots": []}, ensure_ascii=False))
        return self

    def sqlite(self, label, obj):
        (self.ev / "sqlite" / f"{label}.json").write_text(json.dumps(obj, ensure_ascii=False))
        return self

    def log(self, text):
        (self.ev / "gateway.log").write_text(text)
        return self

    def s2_create(self, cls):
        (self.ev / "s2-create.json").write_text(json.dumps({"classification": cls}))
        return self

    def r4(self, export_ok=True, reply_ok=True, reply_check=True):
        d = self.ev / "R4"
        d.mkdir(exist_ok=True)
        if export_ok:
            (d / "m1-export.ok").write_text("")
        if reply_check:
            (d / "reply-check.json").write_text(json.dumps({"kind": "gateway-reply", "ok": reply_ok, "problems": []}))
        return self


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
        cls.root = tempfile.mkdtemp(prefix="judge-", dir=SCRATCH_ROOT)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def builder(self, name):
        return EvBuilder(self.root, name)


# ---------------------------------------------------------------- 事件文字抽取

class TestExtract(unittest.TestCase):
    def test_list_content(self):
        self.assertEqual(dj.extract_message_texts(user_event("你好")), ["你好"])

    def test_string_content(self):
        self.assertEqual(dj.extract_message_texts(user_event("你好", as_list=False)), ["你好"])

    def test_非文字片段略過(self):
        ev = user_event("x")
        ev["message"]["content"].append({"type": "image", "data": "..."})
        self.assertEqual(dj.extract_message_texts(ev), ["x"])

    def test_不認得的格式回傳_None(self):
        self.assertIsNone(dj.extract_message_texts({"type": "message"}))
        self.assertIsNone(dj.extract_message_texts({"message": {"content": 5}}))
        self.assertIsNone(dj.extract_message_texts({"message": {"content": [{"text": "沒有 type"}]}}))
        self.assertIsNone(dj.extract_message_texts({"message": {"content": [{"type": "text", "text": 3}]}}))

    def test_真實_assistant_事件結構可抽取(self):
        ev = {"type": "message", "id": "i", "parentId": None, "timestamp": "t",
              "message": {"role": "assistant", "content": [{"type": "text", "text": "回覆"}],
                          "openclawDisplayContent": [{"type": "text", "text": "回覆"}], "stopReason": "stop"}}
        self.assertEqual(dj.extract_message_texts(ev), ["回覆"])
        self.assertEqual(dj.extract_message_role(ev), "assistant")


# ---------------------------------------------------------------- 8.1

class TestJudge81Point(unittest.TestCase):
    def test_有(self):
        self.assertEqual(dj.judge_8_1_point(q_yes(), SPAWN_TEXT)["result"], YES)

    def test_有_文字含於較長內容且去除前後空白(self):
        q = query([row(1, user_event("前綴 " + SPAWN_TEXT + " 後綴\n"), "user")])
        self.assertEqual(dj.judge_8_1_point(q, "  " + SPAWN_TEXT + "\n")["result"], YES)

    def test_有_壓縮事件(self):
        q = query([row(1, user_event(SPAWN_TEXT), "user", zstd=True)])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], YES)

    def test_無(self):
        self.assertEqual(dj.judge_8_1_point(q_no(), SPAWN_TEXT)["result"], NO)

    def test_無_其他使用者訊息不含該文字(self):
        q = query([row(1, user_event("別的訊息"), "user")])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], NO)

    def test_無_assistant_事件含該文字不算(self):
        q = query([row(1, assistant_event(SPAWN_TEXT), "assistant")])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], NO)

    def test_無_ACP_工作階段的事件不算(self):
        q = query([row(1, user_event(SPAWN_TEXT), "user", session_key="agent:probe:acp:x")])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], NO)

    def test_無法判定_查詢失敗(self):
        self.assertEqual(dj.judge_8_1_point(None, SPAWN_TEXT)["result"], UNK)

    def test_無法判定_壞掉的壓縮(self):
        r = row(1, user_event(SPAWN_TEXT), "user")
        r.update(event_json=None, event_zstd_b64=base64.b64encode(b"not zstd").decode())
        self.assertEqual(dj.judge_8_1_point(query([r]), SPAWN_TEXT)["result"], UNK)

    def test_無法判定_JSON_壞掉且沒有其他證據(self):
        q = query([row(1, None, "assistant", raw_json="{oops")])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], UNK)

    def test_無法判定_有符合但另有事件無法解析_取較保守者(self):
        q = query([row(1, user_event(SPAWN_TEXT), "user"), row(2, None, "assistant", raw_json="{oops")])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], UNK)

    def test_無法判定_user_內容格式不認得(self):
        bad = {"type": "message", "message": {"role": "user", "content": {"weird": 1}}}
        self.assertEqual(dj.judge_8_1_point(query([row(1, bad, "user")]), SPAWN_TEXT)["result"], UNK)

    def test_無法判定_角色欄位與_JSON_不一致(self):
        q = query([row(1, user_event(SPAWN_TEXT), "assistant")])
        self.assertEqual(dj.judge_8_1_point(q, SPAWN_TEXT)["result"], UNK)

    def test_無法判定_沒有該則文字(self):
        self.assertEqual(dj.judge_8_1_point(q_yes(), None)["result"], UNK)


class TestJudge81Overall(Base):
    """各時點三種 × 兩時點 = 9 種組合，同時走單元函式與完整的 judge_run。"""
    EXPECTED = {
        (YES, YES): YES, (NO, NO): NO,
        (YES, NO): CHANGED, (NO, YES): CHANGED,
        (UNK, YES): UNK, (UNK, NO): UNK, (UNK, UNK): UNK, (YES, UNK): UNK, (NO, UNK): UNK,
    }

    def test_九種組合_單元(self):
        self.assertEqual(len(self.EXPECTED), 9)
        for (a, b), exp in self.EXPECTED.items():
            with self.subTest(done=a, end=b):
                self.assertEqual(dj.judge_8_1_overall({"result": a}, {"result": b}), exp)

    def test_九種組合_完整流程(self):
        for (a, b), exp in self.EXPECTED.items():
            with self.subTest(done=a, end=b):
                eb = self.builder(f"o81-{a}-{b}")
                eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT)])
                eb.sqlite("before-m1", q_no()).sqlite("done-m1", point_query(a)).sqlite("end", point_query(b))
                j = dj.judge_run(eb.ev, "S3")
                self.assertEqual(j["messages"][0]["8.1"]["result"], exp)
                self.assertEqual(j["messages"][0]["8.1"]["t_done"]["result"], a)
                self.assertEqual(j["messages"][0]["8.1"]["t_end"]["result"], b)

    def test_按下前的查詢不參與判讀(self):
        for before in (YES, NO, UNK):
            with self.subTest(before=before):
                eb = self.builder(f"before-{before}")
                eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT)])
                eb.sqlite("before-m1", point_query(before)).sqlite("done-m1", q_yes()).sqlite("end", q_yes())
                j = dj.judge_run(eb.ev, "S3")
                self.assertEqual(j["messages"][0]["8.1"]["result"], YES)
                self.assertEqual(j["messages"][0]["before"]["result"], before)

    def test_查詢檔案不存在_視為無法判定(self):
        eb = self.builder("missing-q")
        eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT)]).sqlite("end", q_yes())
        self.assertEqual(dj.judge_run(eb.ev, "S3")["messages"][0]["8.1"]["result"], UNK)

    def test_未按下的訊息一律無法判定(self):
        eb = self.builder("not-pressed")
        eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT, pressed=False)])
        m = dj.judge_run(eb.ev, "S3")["messages"][0]
        self.assertEqual((m["8.1"]["result"], m["8.2"]["consistency"], m["8.3"]["result"]), (UNK, UNK, UNK))


# ---------------------------------------------------------------- 8.2

class TestJudge82(Base):
    S, E = PRESS, PRESS + 10_000

    def line(self, ms, text="[gateway] user transcript persistence failed: ENOENT"):
        return f"{iso(ms)} {text}\n"

    def test_有_期間內有警告(self):
        r = dj.judge_8_2_warning(self.line(self.S + 5000), self.S, self.E)
        self.assertEqual(r["result"], YES)

    def test_有_邊界含端點(self):
        for t in (self.S, self.E):
            self.assertEqual(dj.judge_8_2_warning(self.line(t), self.S, self.E)["result"], YES)

    def test_無_期間外的警告不算(self):
        log = self.line(self.S - 1) + self.line(self.E + 1)
        self.assertEqual(dj.judge_8_2_warning(log, self.S, self.E)["result"], NO)

    def test_無_沒有該行(self):
        self.assertEqual(dj.judge_8_2_warning(self.line(self.S + 1, "[gateway] ready"), self.S, self.E)["result"], NO)

    def test_無法判定_docker_logs_失敗(self):
        self.assertEqual(dj.judge_8_2_warning(None, self.S, self.E)["result"], UNK)

    def test_無法判定_警告行沒有可解析的時間(self):
        self.assertEqual(dj.judge_8_2_warning("user transcript persistence failed: x\n", self.S, self.E)["result"], UNK)

    def test_無法判定_沒有時間範圍(self):
        self.assertEqual(dj.judge_8_2_warning("", None, self.E)["result"], UNK)

    def test_九位小數時間可解析(self):
        ms = self.S + 3000
        line = iso(ms).replace(".000+00:00", ".000123456Z").replace("+00:00", "Z") + " user transcript persistence failed\n"
        self.assertEqual(dj.judge_8_2_warning(line, self.S, self.E)["result"], YES)

    def test_一致性_全部組合(self):
        sq = [YES, NO, UNK, CHANGED]
        wr = [YES, NO, UNK]
        expected = {}
        for s, w in itertools.product(sq, wr):
            if s in (UNK, CHANGED) or w == UNK:
                expected[(s, w)] = UNK
            elif s != w:
                expected[(s, w)] = dj.CONSISTENT   # 有／警告無、無／警告有
            else:
                expected[(s, w)] = dj.INCONSISTENT  # 有／警告有、無／警告無
        self.assertEqual(len(expected), 12)
        # 計畫明文的四個關鍵組合
        self.assertEqual(expected[(YES, NO)], dj.CONSISTENT)
        self.assertEqual(expected[(NO, YES)], dj.CONSISTENT)
        self.assertEqual(expected[(YES, YES)], dj.INCONSISTENT)
        self.assertEqual(expected[(NO, NO)], dj.INCONSISTENT)
        for (s, w), exp in expected.items():
            with self.subTest(sqlite=s, warning=w):
                self.assertEqual(dj.judge_8_2_consistency(s, w), exp)

    def test_完整流程_時間範圍用完成時間(self):
        # 完成時間 = max(c1,c2,c3) = 6000；警告在 5500 內、在 7000 外
        eb = self.builder("w82")
        eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT)])
        eb.sqlite("done-m1", q_no()).sqlite("end", q_no())
        eb.log(self.line(PRESS + 5500))
        m = dj.judge_run(eb.ev, "S3")["messages"][0]
        self.assertEqual(m["8.2"]["warning"]["result"], YES)
        self.assertEqual(m["8.2"]["consistency"], dj.CONSISTENT)  # sqlite 無、警告有
        eb.log(self.line(PRESS + 7000))
        m = dj.judge_run(eb.ev, "S3")["messages"][0]
        self.assertEqual(m["8.2"]["warning"]["result"], NO)
        self.assertEqual(m["8.2"]["consistency"], dj.INCONSISTENT)  # sqlite 無、警告無


# ---------------------------------------------------------------- 8.3

class TestJudge83(unittest.TestCase):
    DONE = 6000

    def j(self, flags, **kw):
        return dj.judge_8_3(samples(self.DONE, flags, **kw), self.DONE)

    def test_規則1_成功取樣少於3次_無法判定(self):
        self.assertEqual(self.j([True, True])["result"], UNK)
        self.assertEqual(self.j([])["result"], UNK)

    def test_邊界_2次但最後一次讀得到仍是無法判定(self):
        self.assertEqual(self.j([False, True])["result"], UNK)

    def test_邊界_剛好3次最後讀得到_有(self):
        self.assertEqual(self.j([False, False, True])["result"], YES)

    def test_邊界_剛好3次最後讀不到_無(self):
        self.assertEqual(self.j([True, True, False])["result"], NO)

    def test_規則2_最後一次成功取樣讀得到_有(self):
        self.assertEqual(self.j([True] * 16)["result"], YES)

    def test_規則3_最後一次成功取樣讀不到_無(self):
        self.assertEqual(self.j([True, True, True, False])["result"], NO)

    def test_失敗的取樣不算成功也不當作最後一次(self):
        r = self.j([True, True, False, None, None])  # 最後兩次讀取失敗，最後一次「成功」取樣是 False
        self.assertEqual(r["result"], NO)
        self.assertEqual((r["ok_samples"], r["failed_samples"]), (3, 2))

    def test_失敗取樣使成功數不足(self):
        self.assertEqual(self.j([True, None, None, True])["result"], UNK)

    def test_只看完成後15秒內(self):
        inside = samples(self.DONE, [True, True, True], step=1000)
        outside = [{"t_ms": self.DONE + 15001, "user_seen": False, "read_error": None},
                   {"t_ms": self.DONE - 1, "user_seen": False, "read_error": None}]
        self.assertEqual(dj.judge_8_3(inside + outside, self.DONE)["result"], YES)
        edge = [{"t_ms": self.DONE + 15000, "user_seen": False, "read_error": None}]
        self.assertEqual(dj.judge_8_3(inside + edge, self.DONE)["result"], NO)

    def test_沒有完成時間_無法判定(self):
        self.assertEqual(dj.judge_8_3(samples(0, [True] * 5), None)["result"], UNK)


class TestAbsoluteTimestamps(Base):
    """真實 b2_diag_probe.mjs 輸出：press_at_ms、c1/c2/c3 與 samples[*].t_ms 皆為絕對 epoch 毫秒。"""
    ABS_PRESS = 1_796_751_400_000

    def abs_samples(self, done_rel, rel_offsets_and_flags):
        out = []
        for off, f in rel_offsets_and_flags:
            out.append({
                "t_ms": self.ABS_PRESS + done_rel + off,
                "connected": True,
                "emptied": True,
                "input_ok": True,
                "stop": False,
                "user_seen": f,
                "match_count": 1 if f else 0,
                "read_error": None if f is not None else "boom",
            })
        return out

    def abs_tl_msg(self, mid, kind, text, rel_offsets_and_flags, completed=True, c_rel=(1000, 6000, 2000),
                   after_user=True):
        done_rel = max(c_rel) if completed else 0
        return {
            "id": mid,
            "kind": kind,
            "text": text,
            "pressed": True,
            "press_at_ms": self.ABS_PRESS,
            "samples": self.abs_samples(done_rel, rel_offsets_and_flags),
            "c1_at_ms": self.ABS_PRESS + c_rel[0] if c_rel[0] is not None else None,
            "c2_at_ms": self.ABS_PRESS + c_rel[1] if c_rel[1] is not None else None,
            "c3_at_ms": self.ABS_PRESS + c_rel[2] if c_rel[2] is not None else None,
            "completed": completed,
            "b2_after_user_would_pass": after_user,
            "user_first_seen_ms": self.ABS_PRESS + 100,
            "user_last_seen_ms": self.ABS_PRESS + 20000,
            "post_done_samples": {"ok": 0, "failed": 0, "last_ok_user_seen": None},
        }

    def test_judge_8_3_絕對毫秒篩選15秒內並依rel_t取最後一次(self):
        done_rel = 6000
        # 含視窗外（-1, +15001）與亂序樣本，視窗內共 3 筆成功，最晚為 +10000 (True)
        s_yes = self.abs_samples(done_rel, [(-1, False), (2000, False), (10000, True), (5000, False), (15001, False)])
        r_yes = dj.judge_8_3(s_yes, done_rel, self.ABS_PRESS)
        self.assertEqual(r_yes["result"], YES)
        self.assertEqual(r_yes["ok_samples"], 3)

        # 視窗內最後一次成功取樣為 False（後續失敗取樣不計）→ 無
        s_no = self.abs_samples(done_rel, [(0, True), (1000, True), (15000, False), (15000, None)])
        r_no = dj.judge_8_3(s_no, done_rel, self.ABS_PRESS)
        self.assertEqual(r_no["result"], NO)
        self.assertEqual((r_no["ok_samples"], r_no["failed_samples"]), (3, 1))

        # 視窗內成功取樣少於 3 次（視窗外不計）→ 無法判定
        s_unk = self.abs_samples(done_rel, [(-500, True), (0, True), (1000, True), (15001, True)])
        r_unk = dj.judge_8_3(s_unk, done_rel, self.ABS_PRESS)
        self.assertEqual(r_unk["result"], UNK)
        self.assertEqual(r_unk["ok_samples"], 2)

    def test_judge_8_3_press_ms為None時忽略絕對毫秒樣本不誤比對(self):
        s_abs = self.abs_samples(6000, [(0, True), (1000, True), (2000, True)])
        r1 = dj.judge_8_3(s_abs, 6000, None)
        self.assertEqual(r1["result"], UNK)
        self.assertEqual(r1["ok_samples"], 0)
        # 即使 done_rel 誤給成絕對值，press_ms=None 仍不得將 >1e12 樣本納入比對
        r2 = dj.judge_8_3(s_abs, self.ABS_PRESS + 6000, None)
        self.assertEqual(r2["result"], UNK)
        self.assertEqual(r2["ok_samples"], 0)

    def test_judge_run_絕對毫秒完整S2流程_8_3與Q_AB(self):
        cases = [
            ([(0, True), (5000, True), (14000, True), (16000, False)], YES, dj.HOLDS),
            ([(0, True), (5000, True), (14000, False)], NO, dj.NOT_HOLDS),
            ([(0, True), (5000, True), (16000, True)], UNK, dj.INSUFFICIENT),
        ]
        for idx, (pts, exp_83, exp_qab) in enumerate(cases):
            with self.subTest(case=idx, exp_83=exp_83):
                eb = self.builder(f"abs-s2-{idx}")
                eb.timeline([
                    self.abs_tl_msg("m1", "spawn", SPAWN_TEXT, pts),
                    self.abs_tl_msg("m2", "task", TASK_TEXT, [(0, True), (1000, True), (2000, True)]),
                ])
                none_q, main_q = query(nodes=()), query(nodes=(dj.MAIN_KEY,))
                eb.sqlite("s2-q0", none_q).sqlite("s2-q1", main_q).sqlite("before-m1", main_q)
                eb.sqlite("done-m1", q_yes()).sqlite("end", query([row(1, user_event(SPAWN_TEXT), "user"),
                                                                  row(2, user_event(TASK_TEXT), "user")]))
                eb.sqlite("before-m2", q_yes()).sqlite("done-m2", q_yes(TASK_TEXT))
                eb.log("").s2_create("accepted").r4()
                j = dj.judge_run(eb.ev, "S2")
                self.assertEqual(j["messages"][0]["8.3"]["result"], exp_83)
                self.assertEqual(j["q_ab"]["status"], exp_qab)

    def test_未完成訊息_絕對毫秒取樣_message_end_rel_ms與8_2區間比對(self):
        msg = self.abs_tl_msg(
            "m1", "spawn", SPAWN_TEXT,
            [(2000, False), (8000, False)],
            completed=False,
            c_rel=(1000, None, None),
            after_user=False,
        )
        self.assertEqual(dj.message_end_rel_ms(msg), 8000)

        eb = self.builder("abs-incomplete-82")
        eb.timeline([msg])
        eb.sqlite("before-m1", q_no()).sqlite("done-m1", Q_ERR).sqlite("end", q_no())
        # 重新設 done-m1 與 end 為 q_no 讓 8.1 為 無
        eb.sqlite("done-m1", q_no())

        # 警告在 [press, press + 8000] 內 → 有警告、一致性=一致
        eb.log(f"{iso(self.ABS_PRESS + 5000)} [gateway] user transcript persistence failed: ENOENT\n")
        m_in = dj.judge_run(eb.ev, "S3")["messages"][0]
        self.assertEqual(m_in["8.2"]["warning"]["result"], YES)
        self.assertEqual(m_in["8.2"]["consistency"], dj.CONSISTENT)

        # 警告在 press + 12000（超過最後取樣 press + 8000）→ 無警告、一致性=不一致
        eb.log(f"{iso(self.ABS_PRESS + 12000)} [gateway] user transcript persistence failed: ENOENT\n")
        m_out = dj.judge_run(eb.ev, "S3")["messages"][0]
        self.assertEqual(m_out["8.2"]["warning"]["result"], NO)
        self.assertEqual(m_out["8.2"]["consistency"], dj.INCONSISTENT)


# ---------------------------------------------------------------- 8.4

class TestJudge84(unittest.TestCase):
    def test_六條規則與全部二十七種組合(self):
        vals = (YES, NO, UNK)
        exp = {}
        for q0, q1, q2 in itertools.product(vals, vals, vals):
            if UNK in (q0, q1, q2):
                exp[(q0, q1, q2)] = UNK
            elif q0 == YES:
                exp[(q0, q1, q2)] = "建立前已存在"
            elif (q1, q2) == (YES, YES):
                exp[(q0, q1, q2)] = "支持本次初始化"
            elif (q1, q2) == (YES, NO):
                exp[(q0, q1, q2)] = "建立後存在，第一則前不見"
            elif (q1, q2) == (NO, YES):
                exp[(q0, q1, q2)] = "建立後未見，第一則前才出現"
            else:
                exp[(q0, q1, q2)] = "未建立"
        self.assertEqual(len(exp), 27)
        for key, want in exp.items():
            with self.subTest(q=key):
                self.assertEqual(dj.judge_8_4("accepted", *key), want)

    def test_規則優先順序_無法判定高於建立前已存在(self):
        self.assertEqual(dj.judge_8_4("accepted", YES, UNK, YES), UNK)

    def test_明確被拒絕(self):
        self.assertEqual(dj.judge_8_4("rejected", NO, NO, NO), "明確被拒絕")

    def test_結果不明(self):
        self.assertEqual(dj.judge_8_4("unknown", YES, YES, YES), "結果不明")
        self.assertEqual(dj.judge_8_4("whatever", YES, YES, YES), "結果不明")

    def test_主列存在判斷(self):
        self.assertEqual(dj.main_row_presence(query(nodes=(dj.MAIN_KEY,))), YES)
        self.assertEqual(dj.main_row_presence(query(nodes=("agent:probe:acp:x",))), NO)
        self.assertEqual(dj.main_row_presence(None), UNK)


class TestS2EndToEnd(Base):
    def s2(self, name, cls, q0, q1, q2):
        eb = self.builder(name)
        eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT), tl_msg("m2", "task", TASK_TEXT)])
        none, main = query(nodes=()), query(nodes=(dj.MAIN_KEY,))
        pick = {YES: main, NO: none, UNK: Q_ERR}
        eb.sqlite("s2-q0", pick[q0]).sqlite("s2-q1", pick[q1]).sqlite("before-m1", pick[q2])
        eb.sqlite("done-m1", q_yes()).sqlite("end", query([row(1, user_event(SPAWN_TEXT), "user"), row(2, user_event(TASK_TEXT), "user")]))
        eb.sqlite("before-m2", q_yes()).sqlite("done-m2", query([row(2, user_event(TASK_TEXT), "user")]))
        eb.log("").s2_create(cls).r4()
        return eb

    def test_支持本次初始化且全部成立(self):
        j = dj.judge_run(self.s2("s2-ok", "accepted", NO, YES, YES).ev, "S2")
        self.assertEqual(j["s2_init"]["result"], "支持本次初始化")
        self.assertEqual(j["q_ab"]["question"], "Q-A")
        self.assertEqual(j["q_ab"]["status"], dj.HOLDS)

    def test_建立前已存在_不成立(self):
        j = dj.judge_run(self.s2("s2-pre", "accepted", YES, YES, YES).ev, "S2")
        self.assertEqual(j["s2_init"]["result"], "建立前已存在")
        self.assertEqual(j["q_ab"]["status"], dj.NOT_HOLDS)

    def test_s2_查詢失敗_證據不足(self):
        j = dj.judge_run(self.s2("s2-unk", "accepted", NO, UNK, YES).ev, "S2")
        self.assertEqual(j["q_ab"]["status"], dj.INSUFFICIENT)

    def test_被拒絕與結果不明(self):
        self.assertEqual(dj.judge_run(self.s2("s2-rej", "rejected", NO, NO, NO).ev, "S2")["s2_init"]["result"], "明確被拒絕")
        j = dj.judge_run(self.s2("s2-unkn", "unknown", NO, NO, NO).ev, "S2")
        self.assertEqual(j["s2_init"]["result"], "結果不明")
        self.assertEqual(j["q_ab"]["status"], dj.INSUFFICIENT)

    def test_沒有_s2_create_檔案視為結果不明(self):
        eb = self.s2("s2-nocreate", "accepted", NO, YES, YES)
        (eb.ev / "s2-create.json").unlink()
        self.assertEqual(dj.judge_run(eb.ev, "S2")["s2_init"]["result"], "結果不明")


# ---------------------------------------------------------------- Q-A／Q-B 單次、Q-D、summarize

class TestQAB(unittest.TestCase):
    def test_全部滿足_成立(self):
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, YES, True)[0], dj.HOLDS)

    def test_各項不滿足_不成立(self):
        self.assertEqual(dj.judge_q_ab_run(NO, dj.CONSISTENT, YES, True)[0], dj.NOT_HOLDS)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.INCONSISTENT, YES, True)[0], dj.NOT_HOLDS)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, NO, True)[0], dj.NOT_HOLDS)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, YES, False)[0], dj.NOT_HOLDS)

    def test_無法判定或前後變化_證據不足(self):
        self.assertEqual(dj.judge_q_ab_run(UNK, dj.CONSISTENT, YES, True)[0], dj.INSUFFICIENT)
        self.assertEqual(dj.judge_q_ab_run(CHANGED, UNK, YES, True)[0], dj.INSUFFICIENT)
        self.assertEqual(dj.judge_q_ab_run(YES, UNK, YES, True)[0], dj.INSUFFICIENT)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, UNK, True)[0], dj.INSUFFICIENT)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, YES, None)[0], dj.INSUFFICIENT)

    def test_證據不足優先於不成立(self):
        self.assertEqual(dj.judge_q_ab_run(NO, dj.CONSISTENT, UNK, True)[0], dj.INSUFFICIENT)

    def test_s2_需支持本次初始化(self):
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, YES, True, "支持本次初始化")[0], dj.HOLDS)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, YES, True, "建立前已存在")[0], dj.NOT_HOLDS)
        self.assertEqual(dj.judge_q_ab_run(YES, dj.CONSISTENT, YES, True, UNK)[0], dj.INSUFFICIENT)


class TestQD(Base):
    TASK_OK = {"pressed": True}

    def test_成立(self):
        self.assertEqual(dj.judge_q_d(self.TASK_OK, True, True, True, {"ok": True})["result"], dj.HOLDS)

    def test_短任務_C1至C3_未成立_不成立(self):
        self.assertEqual(dj.judge_q_d(self.TASK_OK, False, True, True, {"ok": True})["result"], dj.NOT_HOLDS)

    def test_ACP匯出失敗_不成立(self):
        self.assertEqual(dj.judge_q_d(self.TASK_OK, True, True, False, {"ok": True})["result"], dj.NOT_HOLDS)

    def test_比對不通過_不成立(self):
        self.assertEqual(dj.judge_q_d(self.TASK_OK, True, True, True, {"ok": False})["result"], dj.NOT_HOLDS)

    def test_短任務未送出_無法判定(self):
        self.assertEqual(dj.judge_q_d(None, False, True, True, {"ok": True})["result"], UNK)
        self.assertEqual(dj.judge_q_d({"pressed": False}, False, True, True, {"ok": True})["result"], UNK)

    def test_reply_check_缺少_無法判定(self):
        self.assertEqual(dj.judge_q_d(self.TASK_OK, True, True, True, None)["result"], UNK)

    def test_沒有R4目錄_無法判定(self):
        self.assertEqual(dj.judge_q_d(self.TASK_OK, True, False, False, None)["result"], UNK)

    def test_完整流程_主工作階段匯出不影響(self):
        for export_ok, reply_ok, exp in ((True, True, dj.HOLDS), (False, True, dj.NOT_HOLDS), (True, False, dj.NOT_HOLDS)):
            with self.subTest(export_ok=export_ok, reply_ok=reply_ok):
                eb = self.builder(f"qd-{export_ok}-{reply_ok}")
                eb.timeline([tl_msg("m1", "spawn", SPAWN_TEXT), tl_msg("m2", "task", TASK_TEXT)])
                eb.r4(export_ok=export_ok, reply_ok=reply_ok)
                (eb.ev / "R4" / "main-export.fail").write_text("")  # 主工作階段匯出的結果，與 Q-D 無關
                self.assertEqual(dj.judge_run(eb.ev, "S3")["q_d"]["result"], exp)


def run_summary(a, b):
    mk = lambda s: {"scenario": "S3", "q_ab": {"question": "Q-B", "status": s, "items": {}}, "q_c": None, "q_d": {"result": dj.HOLDS}}
    return dj.summarize(mk(a), mk(b))


class TestSummarize(Base):
    def test_成立_兩次都成立(self):
        self.assertEqual(run_summary(dj.HOLDS, dj.HOLDS)["q_ab"]["result"], dj.HOLDS)

    def test_不一致_只有一次成立(self):
        self.assertEqual(run_summary(dj.HOLDS, dj.NOT_HOLDS)["q_ab"]["result"], dj.MIXED)
        self.assertEqual(run_summary(dj.NOT_HOLDS, dj.HOLDS)["q_ab"]["result"], dj.MIXED)

    def test_證據不足_任何一次無法判定(self):
        for s in ((dj.INSUFFICIENT, dj.HOLDS), (dj.HOLDS, dj.INSUFFICIENT), (dj.INSUFFICIENT, dj.NOT_HOLDS),
                  (dj.INSUFFICIENT, dj.INSUFFICIENT)):
            with self.subTest(runs=s):
                r = run_summary(*s)["q_ab"]
                self.assertEqual(r["result"], dj.INSUFFICIENT)
                self.assertIsNotNone(r["note"])

    def test_不成立_兩次都不成立_計畫未列_照實標示(self):
        self.assertEqual(run_summary(dj.NOT_HOLDS, dj.NOT_HOLDS)["q_ab"]["result"], dj.NOT_HOLDS)

    def test_情境不同_丟例外(self):
        a = {"scenario": "S2", "q_ab": None}
        b = {"scenario": "S3", "q_ab": None}
        with self.assertRaises(ValueError):
            dj.summarize(a, b)

    def test_S1_沒有_QAB_但列出_QC(self):
        j = {"scenario": "S1", "q_ab": None, "q_c": {"id": "m1"}, "q_d": {"result": dj.HOLDS}}
        s = dj.summarize(j, j)
        self.assertIsNone(s["q_ab"])
        self.assertEqual(s["q_c"], [{"id": "m1"}, {"id": "m1"}])

    def test_命令列_summarize(self):
        a = Path(self.root) / "j1.json"
        b = Path(self.root) / "j2.json"
        for p in (a, b):
            p.write_text(json.dumps({"scenario": "S3", "q_ab": {"question": "Q-B", "status": dj.HOLDS}, "q_c": None, "q_d": {}}))
        p = subprocess.run([sys.executable, "-I", str(JUDGE_PATH), "summarize", str(a), str(b)], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["q_ab"]["result"], dj.HOLDS)


class TestCli(Base):
    def test_命令列_judge_輸出_JSON(self):
        eb = self.builder("cli")
        eb.timeline([tl_msg("m1", "doctor", "/acp doctor"), tl_msg("m2", "spawn", SPAWN_TEXT), tl_msg("m3", "task", TASK_TEXT)])
        for label in ("before-m1", "done-m1", "before-m2", "done-m2", "before-m3", "done-m3", "end"):
            eb.sqlite(label, q_yes())
        eb.log("").r4()
        p = subprocess.run([sys.executable, "-I", str(JUDGE_PATH), str(eb.ev), "S3"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = json.loads(p.stdout)
        self.assertEqual(out["scenario"], "S3")
        self.assertEqual(out["missing_kinds"], [])
        self.assertEqual(out["q_d"]["result"], dj.HOLDS)

    def test_參數錯誤_退出碼(self):
        p = subprocess.run([sys.executable, "-I", str(JUDGE_PATH), "x", "S9"], capture_output=True, text=True)
        self.assertEqual(p.returncode, 64)

    def test_timeline_缺少時不丟例外(self):
        eb = self.builder("cli-notl")
        j = dj.judge_run(eb.ev, "S3")
        self.assertIsNotNone(j["timeline_error"])
        self.assertEqual(j["q_ab"]["status"], dj.INSUFFICIENT)
        self.assertEqual(j["q_d"]["result"], UNK)


if __name__ == "__main__":
    unittest.main(verbosity=2)
