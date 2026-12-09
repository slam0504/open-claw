#!/usr/bin/env python3
"""fake_docker.zsh 的完整入口輔助（只給 b2離線測試 用）：依假 Gateway 的狀態檔產生 docker exec 的輸出。
  sessions <gateway-state.json>                 印出 sessions --all-agents --json 的內容
  export <gateway-state.json> <匯出根目錄> <key> 在匯出根目錄下建立一份 trajectory 匯出，印出 export-trajectory --json 的輸出
"""
import json
import os
import pathlib
import sys

cmd, state = sys.argv[1], json.loads(pathlib.Path(sys.argv[2]).read_text())
f3_mode = os.environ.get("FAKE_F3_MODE", "")
if cmd == "sessions":
    print(json.dumps({"sessions": [{"key": "agent:main:main"}] + [{"key": s["key"]} for s in state["sessions"]]}))
elif cmd == "export":
    root, key = pathlib.Path(sys.argv[3]), sys.argv[4]
    sess = next(s for s in state["sessions"] if s["key"] == key)
    d = root / "openclaw-trajectory-fake"
    d.mkdir(parents=True, exist_ok=True)
    sid = sess.get("acpx_session_id") or "00000000-0000-4000-8000-000000000000"   # 真實格式：manifest 與事件都帶 sessionId、sessionKey
    base = {"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": sid, "sessionKey": key}
    events = [dict(base, source="runtime", type="session.started", seq=1, sourceSeq=1)]
    seq = 0
    for t in sess["turns"]:
        reply_text = t["reply_text"] + ("\n另外，這是一段不一致的文字。" if f3_mode == "reply_mismatch" else "")
        for typ, role, content in (("user.message", "user", t["user_text"]), ("assistant.message", "assistant", [{"type": "text", "text": reply_text}])):
            seq += 1
            events.append(dict(base, source="transcript", type=typ, seq=seq + 1, sourceSeq=seq, entryId=f"e{seq}", data={"message": {"role": role, "content": content}}))
    (d / "events.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    (d / "manifest.json").write_text(json.dumps({"traceSchema": "openclaw-trajectory", "schemaVersion": 1, "sessionId": sid, "sessionKey": key, "eventCount": len(events)}))
    print(json.dumps({"outputDir": "/tmp/lab/work/.openclaw/trajectory-exports/" + d.name, "files": ["manifest.json", "events.jsonl"]}))
