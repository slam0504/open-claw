#!/usr/bin/env python3
"""診斷判讀程式（計畫 v3 第 8 節、介面規格第 4 節）。判讀規則只寫在這一個檔案。

用法：
    python3 -I diag_judge.py <EV 目錄> <S1|S2|S3>            > judge.json
    python3 -I diag_judge.py summarize <judge1.json> <judge2.json>

原則：證據不足一律「無法判定」，不推成「無」。各函式對應計畫的小節，優先順序嚴格照計畫的編號順序。
只用 Python 標準函式庫（解壓縮用 Python 3.15 的 compression.zstd）。
"""
import base64
import datetime
import json
import re
import sys
from pathlib import Path

MAIN_KEY = "agent:probe:main"
POST_DONE_WINDOW_MS = 15000
MIN_OK_SAMPLES = 3
WARNING_TEXT = "user transcript persistence failed"

# 結果字串（與計畫用語一致）
YES, NO, UNK, CHANGED = "有", "無", "無法判定", "前後變化"
CONSISTENT, INCONSISTENT = "一致", "不一致"
HOLDS, NOT_HOLDS, INSUFFICIENT, MIXED = "成立", "不成立", "證據不足", "不一致"

SCENARIO_KINDS = {
    "S1": ["text", "spawn", "task"],
    "S2": ["spawn", "task"],
    "S3": ["doctor", "spawn", "task"],
}


# ---------------------------------------------------------------- 讀檔小工具

def load_json(path):
    """回傳 (物件, None) 或 (None, 原因)。檔案不存在或無法解析都回原因，不丟例外。"""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8")), None
    except FileNotFoundError:
        return None, f"檔案不存在：{path}"
    except (OSError, ValueError) as e:
        return None, f"無法讀取或解析 {path}：{e}"


def load_query(ev, label):
    """讀 <EV>/sqlite/<label>.json。只有 status=="ok" 且帶有必要欄位才算查詢成功。"""
    obj, err = load_json(Path(ev) / "sqlite" / f"{label}.json")
    if err:
        return None, err
    if not isinstance(obj, dict) or obj.get("status") != "ok":
        detail = obj.get("error") if isinstance(obj, dict) else None
        return None, f"查詢失敗（{label}）：{detail or obj!r}"[:300]
    if not isinstance(obj.get("session_nodes"), list) or not isinstance(obj.get("transcript_events"), list):
        return None, f"查詢輸出缺少 session_nodes 或 transcript_events（{label}）"
    return obj, None


# ---------------------------------------------------------------- 事件文字抽取

def decode_event_json(row):
    """取出一列事件的 JSON 物件。回傳 (物件, None) 或 (None, 原因)；解壓或解析失敗＝無法讀出。"""
    raw = row.get("event_json")
    if raw is None:
        b64 = row.get("event_zstd_b64")
        if b64 is None:
            return None, "event_json 與 event_zstd_b64 都是空的"
        try:
            from compression import zstd  # Python 3.14 起的標準函式庫
            raw = zstd.decompress(base64.b64decode(b64, validate=True)).decode("utf-8")
        except Exception as e:  # 解壓、base64、編碼任一失敗都算無法讀出
            return None, f"event_zstd 無法解壓：{type(e).__name__}: {e}"
    try:
        return json.loads(raw), None
    except (TypeError, ValueError) as e:
        return None, f"事件 JSON 無法解析：{e}"


def extract_message_role(obj):
    """事件 JSON 內的角色；格式見檔尾說明。非 message 事件回傳 None。"""
    if isinstance(obj, dict) and obj.get("type") == "message" and isinstance(obj.get("message"), dict):
        role = obj["message"].get("role")
        return role if isinstance(role, str) else None
    return None


def extract_message_texts(obj):
    """從事件 JSON 抽出訊息文字，回傳字串清單；格式不認得就回傳 None（＝無法判定）。

    依據：副本資料庫中真實的 assistant 事件為
      {"type":"message","id":…,"parentId":…,"timestamp":…,
       "message":{"role":"assistant","content":[{"type":"text","text":"…"}],"openclawDisplayContent":[…],…}}
    user 事件的實際格式「未實測」（副本中沒有 user 事件），這裡只接受與 assistant 事件相同的結構：
    message.content 是字串，或是由 {"type":"text","text":…}（或純字串）組成的清單。其他型態（例如 image）略過，
    但 content 不是字串／清單、或清單中出現不認得的元素型態，一律回傳 None。
    """
    if not isinstance(obj, dict) or not isinstance(obj.get("message"), dict):
        return None
    content = obj["message"].get("content")
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return None
    texts = []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            if part.get("type") == "text":
                if not isinstance(part.get("text"), str):
                    return None
                texts.append(part["text"])
            elif isinstance(part.get("type"), str):
                continue  # image 等非文字內容，略過
            else:
                return None
        else:
            return None
    return texts


# ---------------------------------------------------------------- 8.1 使用者訊息已保存（sqlite）

def judge_8_1_point(query, message_text):
    """單一時點。query 是 load_query 的結果（None 代表查詢失敗）。回傳 {"result","reason"}。"""
    if query is None:
        return {"result": UNK, "reason": "查詢失敗或檔案不存在"}
    needle = (message_text or "").strip()
    if not needle:
        return {"result": UNK, "reason": "沒有可比對的該則訊息文字"}
    found = False
    problems = []
    for row in query["transcript_events"]:
        if row.get("session_key") != MAIN_KEY:
            continue
        label = f"{row.get('session_id')}#{row.get('seq')}"
        obj, err = decode_event_json(row)
        if err:
            problems.append(f"{label}：{err}")
            continue
        is_user_col = row.get("message_role") == "user"
        json_role = extract_message_role(obj)
        if is_user_col != (json_role == "user"):
            problems.append(f"{label}：message_role 欄位（{row.get('message_role')!r}）與事件 JSON 角色（{json_role!r}）不一致")
            continue
        if not is_user_col:
            continue
        texts = extract_message_texts(obj)
        if texts is None:
            problems.append(f"{label}：user 事件的內容格式無法解析")
            continue
        if any(needle in t.strip() for t in texts):
            found = True
    if problems:  # 計畫：有任何相關事件無法解壓或解析 → 無法判定（與「有」重疊時取較保守者）
        return {"result": UNK, "reason": "；".join(problems)[:500]}
    return {"result": YES if found else NO, "reason": None}


def judge_8_1_overall(t_done, t_end):
    """整體結果：依計畫順序 1→4，第一個符合的就是結果。"""
    a, b = t_done["result"], t_end["result"]
    if UNK in (a, b):
        return UNK
    if a != b:
        return CHANGED
    return YES if a == YES else NO


# ---------------------------------------------------------------- 8.2 Gateway 紀錄的保存失敗警告

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))")


def parse_log_ts_ms(line):
    """行首 ISO 時間 → epoch 毫秒；沒有時區或無法解析回傳 None。"""
    m = _TS_RE.match(line)
    if not m:
        return None
    s = m.group(1)
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)  # docker -t 可能是 9 位小數
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return int(round(dt.timestamp() * 1000))


def judge_8_2_warning(log_text, start_ms, end_ms):
    """log_text 為 None 代表 docker logs 失敗。start_ms／end_ms 為絕對 epoch 毫秒（含端點）。"""
    if log_text is None:
        return {"result": UNK, "reason": "gateway.log 不存在（docker logs 失敗）", "lines": []}
    if start_ms is None or end_ms is None:
        return {"result": UNK, "reason": "無法確定該則按下到完成的時間範圍", "lines": []}
    hits, unplaced = [], []
    for line in log_text.splitlines():
        if WARNING_TEXT not in line:
            continue
        ts = parse_log_ts_ms(line)
        if ts is None:
            unplaced.append(line[:200])
        elif start_ms <= ts <= end_ms:
            hits.append(line[:300])
    if hits:
        return {"result": YES, "reason": None, "lines": hits}
    if unplaced:
        return {"result": UNK, "reason": "有警告行但行首時間無法解析，無法歸入該則", "lines": unplaced}
    return {"result": NO, "reason": None, "lines": []}


def judge_8_2_consistency(sqlite_overall, warning):
    """sqlite 整體結果與警告的對照；一致＝兩者不同（有/無），不擇一採用。"""
    if sqlite_overall not in (YES, NO) or warning not in (YES, NO):
        return UNK
    return CONSISTENT if sqlite_overall != warning else INCONSISTENT


# ---------------------------------------------------------------- 8.3 回覆後仍可見（DOM）

def judge_8_3(samples, done_rel_ms, press_ms=None):
    """只看完成後 15 秒內的取樣（含端點）。samples 為 timeline 的取樣清單，t_ms 可為距按下的相對毫秒或絕對 epoch 毫秒（須提供 press_ms 換算）。"""
    if done_rel_ms is None:
        return {"result": UNK, "reason": "該則沒有完成時間", "ok_samples": 0, "failed_samples": 0}
    ok, failed = [], 0
    for s in samples or []:
        rel_t = to_rel(press_ms, s.get("t_ms"))
        if rel_t is None or not (done_rel_ms <= rel_t <= done_rel_ms + POST_DONE_WINDOW_MS):
            continue
        if s.get("read_error") or s.get("user_seen") not in (True, False):
            failed += 1
        else:
            ok.append((rel_t, s))
    info = {"ok_samples": len(ok), "failed_samples": failed}
    if len(ok) < MIN_OK_SAMPLES:  # 規則 1
        return {"result": UNK, "reason": f"成功取樣 {len(ok)} 次，少於 {MIN_OK_SAMPLES} 次", **info}
    _, last = max(ok, key=lambda item: item[0])
    if last["user_seen"] is True:  # 規則 2
        return {"result": YES, "reason": None, **info}
    return {"result": NO, "reason": None, **info}  # 規則 3


# ---------------------------------------------------------------- 8.4 S2 初始化

def main_row_presence(query):
    """某時點主工作階段 session_nodes 列是否存在：有／無／無法判定。"""
    if query is None:
        return UNK
    return YES if any(r.get("session_key") == MAIN_KEY for r in query["session_nodes"]) else NO


def judge_8_4(create_class, q0, q1, q2):
    """create_class：accepted／rejected／unknown；q0–q2：有／無／無法判定。"""
    if create_class == "rejected":
        return "明確被拒絕"
    if create_class != "accepted":
        return "結果不明"
    if UNK in (q0, q1, q2):  # 規則 1
        return UNK
    if q0 == YES:  # 規則 2
        return "建立前已存在"
    if q1 == YES and q2 == YES:  # 規則 3
        return "支持本次初始化"
    if q1 == YES and q2 == NO:  # 規則 4
        return "建立後存在，第一則前不見"
    if q1 == NO and q2 == YES:  # 規則 5
        return "建立後未見，第一則前才出現"
    return "未建立"  # 規則 6：Q0 無、Q1 無、Q2 無


# ---------------------------------------------------------------- Q-A／Q-B、Q-D

def judge_q_ab_run(c81, c82_consistency, c83, after_user, s2_init=None):
    """單次的 Q-A／Q-B 條件。回傳 (成立/不成立/證據不足, 逐項)。
    任何一項無法判定或前後變化 → 證據不足（優先於不成立）；全部滿足 → 成立；否則不成立。"""
    items = {"8.1": c81, "8.2一致性": c82_consistency, "8.3": c83, "afterUser判定": after_user}
    ok = [c81 == YES, c82_consistency == CONSISTENT, c83 == YES, after_user is True]
    undetermined = [c81 in (UNK, CHANGED), c82_consistency == UNK, c83 == UNK, after_user not in (True, False)]
    if s2_init is not None:
        items["8.4"] = s2_init
        ok.append(s2_init == "支持本次初始化")
        undetermined.append(s2_init in (UNK, "結果不明"))
    if any(undetermined):
        return INSUFFICIENT, items
    return (HOLDS if all(ok) else NOT_HOLDS), items


def judge_q_d(task_msg, task_complete, r4_present, export_ok, reply_check):
    """Q-D。task_msg 為 None 或未按下 → 無法判定；其餘依計畫兩點。
    成立／不成立／無法判定；主工作階段匯出不影響本題。"""
    if task_msg is None or task_msg.get("pressed") is not True:
        return {"result": UNK, "reason": "短任務未送出"}
    if not task_complete:
        return {"result": NOT_HOLDS, "reason": "短任務的 C1–C3 未全部成立"}
    if not r4_present:
        return {"result": UNK, "reason": "沒有 R4 證據目錄，無法判斷匯出與比對"}
    if not export_ok:
        return {"result": NOT_HOLDS, "reason": "ACP 工作階段 export-trajectory 失敗（沒有 m1-export.ok）"}
    if not isinstance(reply_check, dict):
        return {"result": UNK, "reason": "reply-check.json 不存在或無法解析"}
    if reply_check.get("ok") is True:
        return {"result": HOLDS, "reason": None}
    return {"result": NOT_HOLDS, "reason": "check-gateway-reply 未通過"}


# ---------------------------------------------------------------- 單次執行的整合

def to_abs(press_ms, v):
    """timeline 的時間可能是絕對 epoch 毫秒或距按下毫秒（介面規格未明說）；以量級區分（>1e12 視為絕對）。"""
    if v is None or not isinstance(v, (int, float)):
        return None
    if v > 1e12:
        return v
    return None if press_ms is None else press_ms + v


def to_rel(press_ms, v):
    if v is None or not isinstance(v, (int, float)):
        return None
    if v > 1e12:
        return None if press_ms is None else v - press_ms
    return v


def completion_rel_ms(msg):
    """完成時間（距按下毫秒）：C1、C2、C3 都成立後的最晚者；任一缺少回傳 None。"""
    press = msg.get("press_at_ms")
    vals = [to_rel(press, msg.get(k)) for k in ("c1_at_ms", "c2_at_ms", "c3_at_ms")]
    if msg.get("completed") is not True or any(v is None for v in vals):
        return None
    return max(vals)


def message_end_rel_ms(msg):
    """該則結束時間（距按下毫秒）：沒有完成時用最後一次取樣。"""
    done = completion_rel_ms(msg)
    if done is not None:
        return done
    press = msg.get("press_at_ms")
    ts = [t for t in (to_rel(press, s.get("t_ms")) for s in msg.get("samples") or []) if t is not None]
    return max(ts) if ts else None


def message_text(ev, msg, texts_by_id):
    t = msg.get("text")
    return t if isinstance(t, str) else texts_by_id.get(msg.get("id"))


def load_message_texts(ev):
    """訊息文字來源（介面規格未列）：timeline 訊息的 text 欄位，或 <EV>/probe/messages.json、<EV>/messages.json。"""
    for p in (Path(ev) / "probe" / "messages.json", Path(ev) / "messages.json"):
        obj, err = load_json(p)
        if not err and isinstance(obj, list):
            return {m.get("id"): m.get("text") for m in obj if isinstance(m, dict)}
    return {}


def judge_message(ev, msg, log_text, texts_by_id):
    mid = msg.get("id")
    out = {"id": mid, "kind": msg.get("kind"), "pressed": msg.get("pressed")}
    press = msg.get("press_at_ms")
    if msg.get("pressed") is not True:
        why = {"result": UNK, "reason": "該則未按下送出"}
        out.update({"before": None, "8.1": {"result": UNK, "t_done": why, "t_end": why}, "8.2": {"warning": why, "consistency": UNK},
                    "8.3": why, "completed": False})
        return out
    text = message_text(ev, msg, texts_by_id)
    q_before, _ = load_query(ev, f"before-{mid}")
    q_done, e_done = load_query(ev, f"done-{mid}")
    q_end, e_end = load_query(ev, "end")
    t_before = judge_8_1_point(q_before, text)  # 只列出，不參與判讀
    t_done, t_end = judge_8_1_point(q_done, text), judge_8_1_point(q_end, text)
    for pt, err in ((t_done, e_done), (t_end, e_end)):
        if pt["result"] == UNK and err:
            pt["reason"] = err
    overall = judge_8_1_overall(t_done, t_end)
    # press_at_ms 必須是絕對 epoch 毫秒才能對上 gateway.log 的 ISO 時間；量級不對就無法判定
    start_abs = press if isinstance(press, (int, float)) and press > 1e12 else None
    end_rel = message_end_rel_ms(msg)
    end_abs = (start_abs + end_rel) if (start_abs is not None and end_rel is not None) else None
    warning = judge_8_2_warning(log_text, start_abs, end_abs)
    done_rel = completion_rel_ms(msg)
    out.update({
        "completed": msg.get("completed") is True,
        "before": t_before,
        "8.1": {"result": overall, "t_done": t_done, "t_end": t_end},
        "8.2": {"warning": warning, "consistency": judge_8_2_consistency(overall, warning["result"])},
        "8.3": {**judge_8_3(msg.get("samples"), done_rel, press),
                "first_seen_ms": msg.get("user_first_seen_ms"), "last_seen_ms": msg.get("user_last_seen_ms"),
                "probe_reported_post_done": msg.get("post_done_samples")},
        "b2_after_user_would_pass": msg.get("b2_after_user_would_pass"),
        "c1_c2_c3": [msg.get("c1_at_ms"), msg.get("c2_at_ms"), msg.get("c3_at_ms")],
        "stop_reason": msg.get("stop_reason"),
    })
    return out


def judge_run(ev, scenario):
    ev = Path(ev)
    tl, tl_err = load_json(ev / "probe" / "timeline.json")
    msgs = tl.get("messages", []) if isinstance(tl, dict) else []
    log_path = ev / "gateway.log"
    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else None
    texts = load_message_texts(ev)
    judged = [judge_message(ev, m, log_text, texts) for m in msgs]
    by_kind = {}
    for m, j in zip(msgs, judged):
        by_kind.setdefault(m.get("kind"), (m, j))
    result = {"scenario": scenario, "timeline_error": tl_err, "messages": judged,
              "missing_kinds": [k for k in SCENARIO_KINDS[scenario] if k not in by_kind]}

    # 8.4（只有 S2）
    s2_init = None
    if scenario == "S2":
        create, cerr = load_json(ev / "s2-create.json")
        cls = None
        if isinstance(create, dict):
            cls = create.get("classification") or create.get("class")
        points = {}
        for name, label in (("Q0", "s2-q0"), ("Q1", "s2-q1"), ("Q2", "before-m1")):
            q, err = load_query(ev, label)
            points[name] = {"result": main_row_presence(q), "reason": err}
        s2_init = {"create_class": cls if cls in ("accepted", "rejected") else "unknown", "create_error": cerr,
                   "points": points,
                   "result": judge_8_4(cls if cls in ("accepted", "rejected") else "unknown",
                                       points["Q0"]["result"], points["Q1"]["result"], points["Q2"]["result"])}
    result["s2_init"] = s2_init

    # Q-A（S2）／Q-B（S3）：以 spawn 訊息判讀
    if scenario in ("S2", "S3"):
        question = "Q-A" if scenario == "S2" else "Q-B"
        if "spawn" in by_kind:
            j = by_kind["spawn"][1]
            status, items = judge_q_ab_run(j["8.1"]["result"], j["8.2"]["consistency"], j["8.3"]["result"],
                                           j.get("b2_after_user_would_pass"), s2_init["result"] if s2_init else None)
        else:
            status, items = INSUFFICIENT, {"原因": "沒有 spawn 訊息的紀錄"}
        result["q_ab"] = {"question": question, "status": status, "items": items}
    else:
        result["q_ab"] = None

    # Q-C（S1 訊息 1 的觀察值，不設成立條件）
    result["q_c"] = None
    if scenario == "S1" and msgs:
        j = judged[0]
        result["q_c"] = {k: j.get(k) for k in ("id", "kind", "pressed", "8.1", "8.2", "8.3", "b2_after_user_would_pass")}

    # Q-D
    task = by_kind.get("task")
    task_complete = bool(task) and all(task[0].get(k) is not None for k in ("c1_at_ms", "c2_at_ms", "c3_at_ms")) \
        and task[0].get("completed") is True
    r4 = ev / "R4"
    reply_check, _ = load_json(r4 / "reply-check.json")
    result["q_d"] = judge_q_d(task[0] if task else None, task_complete, r4.is_dir(),
                              (r4 / "m1-export.ok").exists(), reply_check)
    return result


# ---------------------------------------------------------------- summarize

def summarize(j1, j2):
    """彙總同一情境的兩次結果。Q-A／Q-B：兩次都成立→成立；任何一次證據不足→證據不足；
    否則只有 1 次成立→不一致；兩次都不成立→不成立（計畫未列此情形，照實標示）。"""
    if j1.get("scenario") != j2.get("scenario"):
        raise ValueError(f"兩份結果的情境不同：{j1.get('scenario')} / {j2.get('scenario')}")
    out = {"scenario": j1["scenario"], "q_ab": None, "q_c": [j1.get("q_c"), j2.get("q_c")],
           "q_d": [j1.get("q_d"), j2.get("q_d")]}
    if j1.get("q_ab"):
        s = [j1["q_ab"]["status"], j2["q_ab"]["status"]]
        if s == [HOLDS, HOLDS]:
            agg = HOLDS
        elif INSUFFICIENT in s:
            agg = INSUFFICIENT
        elif HOLDS in s:
            agg = MIXED
        else:
            agg = NOT_HOLDS
        out["q_ab"] = {"question": j1["q_ab"]["question"], "result": agg, "runs": s,
                       "note": "證據不足或不一致時，不能據以修改流程" if agg in (INSUFFICIENT, MIXED) else None}
    return out


def main(argv):
    if len(argv) == 4 and argv[1] == "summarize":
        objs = []
        for p in argv[2:4]:
            o, err = load_json(p)
            if err:
                print(err, file=sys.stderr)
                return 2
            objs.append(o)
        try:
            print(json.dumps(summarize(*objs), ensure_ascii=False, indent=2))
        except (ValueError, KeyError, TypeError) as e:
            print(f"彙總失敗：{e}", file=sys.stderr)
            return 2
        return 0
    if len(argv) == 3 and argv[2] in SCENARIO_KINDS:
        print(json.dumps(judge_run(argv[1], argv[2]), ensure_ascii=False, indent=2))
        return 0
    print(__doc__, file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main(sys.argv))
