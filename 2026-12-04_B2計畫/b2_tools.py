"""b2_tools.py — b2.sh 的輔助工具。只做確定性的檢查與轉換，不啟動任何服務、不連網路。

用法：python3 b2_tools.py <子指令> <參數...>
  make-config <範本.json> <輸出目錄> <模型>      產生一次性設定（config.json、config.b64；不含 token）
  check-messages <回應.json> <模型>              檢查 /v1/messages 回應（沿用 ACPX 實驗第 1 步的通過條件）
  check-doctor <doctor.json> <基準.json>         先驗證 doctor 輸出的必要欄位與型別、確實執行過檢查，再比對 findings 有沒有超出基準
  check-session-create <json_path> <expected_key>
                                                 R2 判定：驗證 gateway call sessions.create 輸出為合法物件、ok=true、無 error、key 相符且 sessionId 非空
  check-evidence <種類> <讀回目錄> <任務代碼> [附加路徑] [--match-task-file <task.txt>] [--task-sha256 <hex>]
                                                 R4／F3 內容驗證：讀回的是預期格式的紀錄，而且裡面有本次任務的代碼或全文
      trajectory   附加路徑＝export-trajectory 的 --json 輸出；要有可解析的 manifest.json，代碼在同一份匯出的 JSON／JSONL 內
      sqlite       附加路徑＝檢查用的副本目錄（不可已存在）；要找到 openclaw-agent.sqlite、integrity_check 回 ok、代碼在資料列內。
                   只到候選證據（輸出 candidate_only）：任何資料表含有代碼都會成立，不能證明是本次工作階段的紀錄
      claude-jsonl 代碼在 .jsonl 的 JSON 物件行內
  extract-q4-task <q4_doc_path> <out_task_txt> [--q4-version v3|v4]
                                                 動態解析 Q4 第 1、2 節並驗證長度（v3=611／v4=718）與 SHA-256 後寫出任務全文
  check-f-close <close_out_json> <top_txt> <proc_txt> [--top-rc <int>] [--proc-rc <int>]
                                                 F4 回收檢查：驗證 Control UI（webchat）b2_f4_close.mjs 輸出成功且容器無 claude／acpx／Z 殭屍程序
  find-acp-session <sessions.json>               找出唯一的 ACP 工作階段 key
  verify-tree <容器端雜湊清單> <Mac 端解開的目錄>  讀回核對：逐檔比對 SHA-256
  mask <token 檔> <路徑...>                      把檔案中的 token 換成 <MASKED_TOKEN>
  summary <工作目錄> <原始退出碼> <最終退出碼> <清理失敗旗標> <是否到達 R5> [--stage R|F] [--format-json <path>] [--close-json <path>]
         必要步驟：前置 R-auth、R0；串接 R1、R2、R3、R4-reply；證據保存 R4（F 階段為 F-auth、F0–F5）。工作目錄有 auth-result.json 與 env.json 時，另輸出「授權」「環境」
  check-turn <session_jsonl> <session_id> <nonce> <task_file> <ui_reply_file> [--match-task-file <task.txt>] [--task-sha256 <hex>] [--expected-model <model>]
                                                 R3／F2 判定：同一工作階段紀錄的本次 user 訊息與回覆，並與送件端回覆核對（規格 4.2）
  check-gateway-reply <trajectory_root> <nonce> <ui_reply_file> <session_key> <ui_result_json> [--match-task-file <task.txt>] [--task-sha256 <hex>]
                                                 R4-reply／F3-reply：依匯出格式辨識本次工作階段、本次回合的 assistant 回覆全文，與送件端回覆（正規化後）相等
  scan-token <token_file> <路徑...>              唯讀，以位元組比對列出含 token 的檔案（目錄遞迴）；0 沒有、3 有、2 token 太短或路徑都不存在
  env-fingerprint <plan_dir> <node_bin> <chrome_bin> <model_manifest> <image> <model> <ollama_version> [--stage R|F] [--q4-version v3|v4]
                                                 印出五個（F 階段八個）檔案的雜湊、環境版本與 env_id
  auth-draft <env_json> [--stage R|F] [--q4-version v3|v4]
                                                 印出授權檔草稿（核准欄位留空）
  auth-stage <auth_file>                         印出授權檔的 stage（省略視為 R）
  auth-check <auth_file> <env_json> <batches_dir> <run_id> <executor> [--stage R|F] [--expected-stage R|F] [--q4-version v3|v4]
                                                 每次執行前的授權檢查；通過才在批次帳冊附加開始紀錄（檔案鎖內完成）
  auth-close <batches_dir> <batch_id> <run_id> <orig> <final> <cleanup_failed> <ui_exit> <summary_json> [--stage R|F]
                                                 在批次帳冊附加結束紀錄，並決定是否停止批次
  json-get <檔> <鍵>                             印出 JSON 物件的欄位值（字串或整數）；鍵可用 . 串接巢狀物件（例如 task.acpx_session_id）。
                                                 檔案無法解析、欄位不存在、型別不是字串或整數（含布林）時回 1
結束碼：0 通過；1 檢查不通過；2 用法或輸入錯誤；3 mask 遇到無法遮蔽的二進位檔、scan-token 有命中。
"""
import base64
import datetime
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import unicodedata

MASK = b"<MASKED_TOKEN>"
R5_EXIT = 99
Q4_EXPECTED_LEN = 611
Q4_EXPECTED_SHA256 = "f70772c2598851567b73251c92db56ad567870c76363bf5dee98e3c6741eb9b5"
Q4_V4_EXPECTED_LEN = 718
Q4_V4_EXPECTED_SHA256 = "c09bb2cd8f555dd8bf3d6579d1dd785f5c8211badc6f2b45329a9cb7aa0e0aac"
Q4_VERSIONS = {
    "v3": {"doc": "Q4_第一筆任務草稿.md", "len": Q4_EXPECTED_LEN, "sha256": Q4_EXPECTED_SHA256},
    "v4": {"doc": "Q4_第一筆任務草稿_v4.md", "len": Q4_V4_EXPECTED_LEN, "sha256": Q4_V4_EXPECTED_SHA256},
}
VALID_Q4_VERSIONS = tuple(Q4_VERSIONS.keys())
HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}$")
VALID_STAGES = ("R", "F")


def _parse_flags(args, value_flags):
    pos, opts = [], {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            if a not in value_flags:
                raise ValueError(f"未知參數：{a}")
            if i + 1 >= len(args):
                raise ValueError(f"參數 {a} 缺少值")
            if a in opts:
                raise ValueError(f"參數重複：{a}")
            opts[a] = args[i + 1]
            i += 2
        else:
            pos.append(a)
            i += 1
    return pos, opts


def _extract_numbered_section_text_blocks(doc_text):
    """Fence-aware parser returning {section_number: [text_blocks]} for '## N.' headings."""
    sections = {}
    cur_sec = None
    in_fence = False
    fence_lang = None
    buf = []
    for line in doc_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not in_fence:
            m_sec = re.match(r"^## (\d+)\.", line)
            if m_sec:
                cur_sec = int(m_sec.group(1))
                sections.setdefault(cur_sec, [])
                continue
            m_open = re.match(r"^```([A-Za-z0-9_-]*)[ \t]*$", line)
            if m_open:
                in_fence = True
                fence_lang = m_open.group(1)
                buf = []
                continue
        else:
            if re.match(r"^```[ \t]*$", line):
                if cur_sec is not None and fence_lang == "text":
                    sections[cur_sec].append("\n".join(buf))
                in_fence = False
                fence_lang = None
                buf = []
            else:
                buf.append(line)
    return sections


def extract_q4_task(*raw_args):
    """動態解析 Q4 第 1、2 節 text 區塊，依版本驗證長度與 UTF-8 SHA-256 後寫出。"""
    try:
        pos, opts = _parse_flags(list(raw_args), {"--q4-version"})
    except ValueError as e:
        print(f"extract-q4-task 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    q4_version = opts.get("--q4-version", "v3")
    if q4_version not in Q4_VERSIONS:
        print(f"extract-q4-task：--q4-version 必須是 {' 或 '.join(VALID_Q4_VERSIONS)}，實際 {q4_version!r}", file=sys.stderr)
        return 2
    q4_doc_path, out_task_txt = pos
    spec = Q4_VERSIONS[q4_version]
    problems = []
    try:
        doc_text = pathlib.Path(q4_doc_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        print(json.dumps({"ok": False, "q4_version": q4_version, "problems": [f"無法讀取 Q4 文件：{e}"]}, ensure_ascii=False))
        return 1
    sections = _extract_numbered_section_text_blocks(doc_text)
    b1 = sections.get(1, [])
    b2 = sections.get(2, [])
    if len(b1) != 1:
        problems.append(f"Q4 第 1 節應恰好包含 1 個 text 程式碼區塊，實際為 {len(b1)} 個")
    if len(b2) != 1:
        problems.append(f"Q4 第 2 節應恰好包含 1 個 text 程式碼區塊，實際為 {len(b2)} 個")
    if problems:
        print(json.dumps({"ok": False, "q4_version": q4_version, "problems": problems}, ensure_ascii=False))
        return 1
    task_text = b1[0] + "\n" + b2[0]
    char_len = len(task_text)
    got_sha = sha256_text(task_text)
    if char_len != spec["len"]:
        problems.append(f"Q4 ({q4_version}) 任務全文長度應為 {spec['len']} 字元，實際為 {char_len}")
    if got_sha != spec["sha256"]:
        problems.append(f"Q4 ({q4_version}) 任務全文 UTF-8 SHA-256 應為 {spec['sha256']}，實際為 {got_sha}")
    if problems:
        print(json.dumps({"ok": False, "q4_version": q4_version, "char_len": char_len, "sha256": got_sha, "problems": problems}, ensure_ascii=False))
        return 1
    out_p = pathlib.Path(out_task_txt)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_bytes(task_text.encode("utf-8"))
    print(json.dumps({"ok": True, "q4_version": q4_version, "char_len": char_len, "sha256": got_sha}, ensure_ascii=False))
    return 0


def _load_match_task(match_task_file, task_sha256, problems):
    raw = read_text_file(match_task_file, "任務比對檔", problems)
    if raw is None:
        return None
    norm_nl = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalize_reply(norm_nl):
        problems.append("任務比對檔是空的")
        return None
    if task_sha256 is not None:
        if not HEX64_LOWER_RE.fullmatch(task_sha256):
            problems.append(f"--task-sha256 格式不符（須為 64 位小寫十六進位）：{task_sha256!r}")
            return None
        got_sha = sha256_text(norm_nl)
        if got_sha != task_sha256:
            problems.append(f"任務比對檔 SHA-256 不符（預期 {task_sha256}，實際 {got_sha}）")
            return None
    return norm_nl


def make_config(template, outdir, model):
    # 內容沿用 ACPX 實驗的 make_config.py（.scratch/acpx-lab/bin/make_config.py），只把路徑改成參數
    cfg = json.loads(pathlib.Path(template).read_text())
    model_entry = {
        "reasoning": False, "input": ["text"],
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        "contextWindow": 32768, "maxTokens": 4096, "compat": {"supportsTools": False},
    }
    cfg["models"]["providers"] = {"labollama": {
        "baseUrl": "http://host.docker.internal:11439/v1",
        "apiKey": "SYNTHETIC_LOCAL_ONLY",
        "api": "openai-completions",
        "models": [dict(model_entry, id=model, name=model)],
    }}
    ref = f"labollama/{model}"
    probe = cfg["agents"]["entries"]["probe"]
    probe["workspace"] = "/tmp/lab/work"
    probe["agentDir"] = "/tmp/lab/agent"
    probe["model"] = {"primary": ref, "fallbacks": []}
    probe["utilityModel"] = {"primary": ref, "fallbacks": []}
    probe["models"] = {ref: {}}

    cfg["acp"]["dispatch"]["enabled"] = True
    cfg["acp"]["stream"] = {"deliveryMode": "live"}

    acpx = cfg["plugins"]["entries"]["acpx"]["config"]
    acpx["cwd"] = "/tmp/lab/work"
    acpx["stateDir"] = "/tmp/lab/acpx-state"
    for name in ["ANTHROPIC_BASE_URL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                 "ANTHROPIC_DEFAULT_HAIKU_MODEL", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING",
                 "CLAUDE_CODE_AUTO_CONNECT_IDE"]:
        if name not in acpx["agentProcessEnvAllow"]:
            acpx["agentProcessEnvAllow"].append(name)
    # 工具權限維持全部拒絕（計畫草案 Q5）；不符就不產生設定
    assert acpx["permissionMode"] == "deny-all" and acpx["nonInteractivePermissions"] == "fail"
    assert cfg["tools"]["deny"] == ["*"]

    gw = cfg["gateway"]
    gw["bind"] = "lan"
    gw["auth"]["token"] = "${OPENCLAW_GATEWAY_TOKEN}"   # 只放環境變數參照，實際 token 不寫進設定檔
    gw["controlUi"] = {"enabled": True, "allowedOrigins": ["http://127.0.0.1:18960"]}

    out = pathlib.Path(outdir)
    (out / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False))
    (out / "config.b64").write_text(base64.b64encode(json.dumps(cfg).encode()).decode())
    print("wrote", out / "config.json")
    return 0


def check_messages(path, model):
    d = json.loads(pathlib.Path(path).read_text())
    texts = [b.get("text", "") for b in d.get("content", []) if isinstance(b, dict) and b.get("type") == "text"]
    checks = {
        "type=message": d.get("type") == "message",
        "role=assistant": d.get("role") == "assistant",
        "non-empty text": any(t.strip() for t in texts),
        f"model={model}": d.get("model") == model,
    }
    print(json.dumps(checks, ensure_ascii=False))
    return 0 if all(checks.values()) else 1


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def check_doctor(path, baseline):
    key = lambda f: (f.get("checkId"), f.get("requirement"))
    b = json.loads(pathlib.Path(baseline).read_text())
    base = {key(f) for f in b["findings"]}
    # 先驗證輸出本身：缺欄位、型別不對、沒有實際執行檢查，都不能當成「沒有 finding」
    problems = []
    try:
        d = json.loads(pathlib.Path(path).read_text())
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        d, problems = None, [f"不是合法的 JSON：{e}"]
    if d is not None and not isinstance(d, dict):
        d, problems = None, ["最外層不是 JSON 物件"]
    if d is not None:
        if d.get("schemaVersion") != b["schemaVersion"]:
            problems.append(f"schemaVersion 應為 {b['schemaVersion']}，實際 {d.get('schemaVersion')!r}")
        if not isinstance(d.get("ok"), bool):
            problems.append("ok 欄位不存在或不是布林值")
        if not is_int(d.get("checksRun")) or d["checksRun"] < b["checksRun"]:
            problems.append(f"checksRun 應為整數且不少於基準的 {b['checksRun']}，實際 {d.get('checksRun')!r}")
        if not is_int(d.get("checksSkipped")) or d["checksSkipped"] < 0:
            problems.append(f"checksSkipped 應為不小於 0 的整數，實際 {d.get('checksSkipped')!r}")
        findings = d.get("findings")
        if not isinstance(findings, list):
            problems.append("findings 欄位不存在或不是陣列")
        else:
            for i, f in enumerate(findings):
                if not isinstance(f, dict) or not all(isinstance(f.get(k), str) and f.get(k) for k in ("checkId", "severity", "message")):
                    problems.append(f"findings[{i}] 缺少 checkId、severity 或 message")
    if problems:
        print(json.dumps({"valid": False, "problems": problems}, ensure_ascii=False))
        return 1
    new = [f for f in findings if key(f) not in base]
    errors = [f for f in findings if f["severity"] == "error"]
    print(json.dumps({"valid": True, "checksRun": d["checksRun"], "checksSkipped": d["checksSkipped"], "findings": len(findings),
                      "new": [list(key(f)) + [f["severity"]] for f in new],
                      "errors": [list(key(f)) for f in errors]}, ensure_ascii=False))
    return 0 if not new and not errors else 1


def check_session_create(json_path, expected_key):
    """驗證 gateway call sessions.create --json 的輸出結構與主工作階段鍵值。"""
    if not expected_key:
        print(__doc__, file=sys.stderr)
        return 2
    problems = []
    d = None
    try:
        raw = pathlib.Path(json_path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        problems.append(f"無法讀取檔案：{e}")
        raw = None
    if raw is not None:
        if not raw.strip():
            problems.append("檔案是空的")
        else:
            try:
                d = json.loads(raw)
            except ValueError as e:
                problems.append(f"不是合法的 JSON：{e}")
            else:
                if not isinstance(d, dict):
                    problems.append("最外層不是 JSON 物件")
                    d = None
    if d is not None:
        if d.get("ok") is not True:
            problems.append(f"ok 應為 true，實際 {d.get('ok')!r}")
        err = d.get("error")
        err_empty = (err is None) or (err is False) or (err == "") or (err == {}) or (err == [])
        if not err_empty:
            problems.append(f"error 欄位不為空：{err!r}")
        if d.get("key") != expected_key:
            problems.append(f"key 應為 {expected_key!r}，實際 {d.get('key')!r}")
        sid = d.get("sessionId")
        if not isinstance(sid, str) or not sid.strip():
            problems.append(f"sessionId 應為非空字串，實際 {sid!r}")
    if problems:
        out = {
            "valid": False,
            "ok": False,
            "key": d.get("key") if isinstance(d, dict) else None,
            "sessionId": d.get("sessionId") if isinstance(d, dict) else None,
            "problems": problems,
        }
        print(json.dumps(out, ensure_ascii=False))
        return 1
    out = {
        "valid": True,
        "ok": True,
        "key": d["key"],
        "sessionId": d["sessionId"],
        "problems": [],
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def find_acp_session(path):
    d = json.loads(pathlib.Path(path).read_text())
    keys = [s.get("key", "") for s in d.get("sessions", []) if ":acp:" in s.get("key", "")]
    if len(keys) != 1:
        print(f"expected exactly one ACP session, found {len(keys)}: {keys}", file=sys.stderr)
        return 1
    print(keys[0])
    return 0


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_tree(sha_file, root):
    root = pathlib.Path(root)
    expected = {}
    for line in pathlib.Path(sha_file).read_text().splitlines():
        if not line.strip():
            continue
        digest, name = line.split(None, 1)
        name = name.lstrip("*")
        expected[name[2:] if name.startswith("./") else name] = digest
    actual = {str(p.relative_to(root)): sha256(p) for p in root.rglob("*") if p.is_file()}
    result = {
        "files_expected": len(expected),
        "files_read_back": len(actual),
        "missing": sorted(set(expected) - set(actual)),
        "extra": sorted(set(actual) - set(expected)),
        "mismatch": sorted(n for n in expected if n in actual and expected[n] != actual[n]),
    }
    print(json.dumps(result, ensure_ascii=False))
    ok = expected and not (result["missing"] or result["extra"] or result["mismatch"])
    return 0 if ok else 1


EXPECTED_DB = "openclaw-agent.sqlite"   # 官方 doctor 的 databaseStores 中 family=agent 的檔名；trajectory.md：工作階段事件存在 per-agent SQLite


def structured_hits(root, nonce, suffixes):
    """任務代碼要出現在可解析的 JSON／JSONL 內容裡才算；純文字檔含有代碼不算。回傳（命中的檔案、含代碼但無法解析的檔案）。"""
    hits, bad = [], []
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix not in suffixes:
            continue
        rel = str(p.relative_to(root))
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if nonce not in text:
            continue
        try:
            if p.suffix == ".json":
                ok = isinstance(json.loads(text), (dict, list))
            else:   # .jsonl：含代碼的每一行都要是 JSON 物件（檔案可能還在寫入，其他行不要求）
                ok = all(isinstance(json.loads(line), dict) for line in text.splitlines() if nonce in line)
        except json.JSONDecodeError:
            ok = False
        (hits if ok else bad).append(rel)
    return hits, bad


def _trajectory_task_matches(bundle_dir, want_task):
    """在 trajectory bundle 內逐行解析 events.jsonl，找出內容正規化相等於 want_task 的 user.message。"""
    ev_path = bundle_dir / "events.jsonl"
    try:
        text = ev_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return [], ["events.jsonl"], False
    matched, bad = [], []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            bad.append(f"events.jsonl:{n}")
            continue
        if not isinstance(ev, dict):
            bad.append(f"events.jsonl:{n}")
            continue
        if ev.get("source") == "transcript" and ev.get("type") == "user.message":
            m = ev.get("data", {}).get("message") if isinstance(ev.get("data"), dict) else None
            if isinstance(m, dict) and m.get("role") == "user" and normalize_reply(_user_text(m)) == want_task:
                matched.append(n)
    return matched, bad, True


def check_trajectory(root, nonce, export_json, match_task=None):
    problems, bundles = [], []
    try:
        if not isinstance(json.loads(pathlib.Path(export_json).read_text()), dict):
            problems.append("export-trajectory 的輸出不是 JSON 物件")
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        problems.append(f"export-trajectory 的輸出無法解析：{e}")
    want_task = normalize_reply(match_task) if match_task is not None else None
    for m in sorted(root.rglob("manifest.json")):   # 官方文件 tools/trajectory.md：每份匯出都有 manifest.json
        entry = {"bundle": str(m.parent.relative_to(root)), "manifest_ok": False, "hits": [], "unparseable": []}
        try:
            entry["manifest_ok"] = isinstance(json.loads(m.read_text(encoding="utf-8")), dict)
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass
        if want_task is not None:
            matched, bad, ev_ok = _trajectory_task_matches(m.parent, want_task)
            entry["match_count"] = len(matched)
            entry["matched_lines"] = matched
            entry["events_ok"] = ev_ok
            entry["unparseable"] = bad
            if entry["manifest_ok"] and ev_ok and not bad and len(matched) == 1:
                entry["hits"] = ["events.jsonl"]
        else:
            entry["hits"], entry["unparseable"] = structured_hits(m.parent, nonce, {".json", ".jsonl"})
        bundles.append(entry)
    if not bundles:
        problems.append("讀回的目錄裡沒有 manifest.json")
    elif want_task is not None:
        if len(bundles) != 1:
            problems.append(f"讀回的目錄裡含 manifest.json 的匯出必須剛好 1 份，實際 {len(bundles)} 份")
        else:
            b = bundles[0]
            if not b["manifest_ok"]:
                problems.append("manifest.json 無法解析為 JSON 物件")
            if not b.get("events_ok") or b["unparseable"]:
                problems.append(f"events.jsonl 無法讀取或含無法解析的行：{b['unparseable'][:5]}")
            if b.get("match_count") != 1:
                problems.append(f"trajectory 內正規化等於任務原文的 user.message 應剛好 1 則，實際 {b.get('match_count')} 則")
    elif not any(b["manifest_ok"] and b["hits"] for b in bundles):
        problems.append("沒有任何一份匯出同時具備可解析的 manifest.json 與含任務代碼的 JSON／JSONL")
    return {"kind": "trajectory", "ok": not problems, "problems": problems, "bundles": bundles}


SQLITE_NOTE = ("候選證據：檢查掃過所有資料表，任何一個表含有任務代碼都會成立，不能證明讀回的是本次工作階段的紀錄。"
               "取得資料表結構與工作階段對應證據並經審查核定之前，不能單獨讓 R4 通過")


def check_sqlite(root, nonce, copy_dir, match_task=None):
    """ok 只表示候選條件成立（找到資料庫、完整性檢查通過、某個資料列含代碼）。
    tables 與 nonce_columns 是留給審查用的資料表結構：各表的 CREATE 敘述與列數、代碼出現在哪個表的哪些欄位。"""
    base = {"kind": "sqlite", "candidate_only": True, "note": SQLITE_NOTE}
    copy = pathlib.Path(copy_dir)
    if copy.exists():
        return dict(base, ok=False, problems=[f"副本目錄已存在，不覆蓋：{copy}"], databases=[])
    shutil.copytree(root, copy)   # 在副本上開啟：SQLite 重放 WAL 時會改動檔案，不能動已核對過雜湊的讀回檔
    if match_task is not None:
        first_line = next((ln.strip() for ln in match_task.splitlines() if ln.strip()), match_task)
        needle = first_line.encode("utf-8")
    else:
        needle = nonce.encode()
    problems, dbs = [], []
    for db in sorted(copy.rglob(EXPECTED_DB)):
        entry = {"db": str(db.relative_to(copy)), "integrity": None, "rows_with_nonce": {}, "nonce_columns": {},
                 "tables": {}, "unreadable_tables": []}
        try:
            con = sqlite3.connect(str(db))
            try:
                rows = con.execute("PRAGMA integrity_check").fetchall()
                entry["integrity"] = "ok" if rows == [("ok",)] else json.dumps(rows[:5], ensure_ascii=False)
                tables = dict(con.execute("SELECT name, sql FROM sqlite_master WHERE type='table'").fetchall())
                con.text_factory = bytes   # 資料列一律以位元組比對，避免非 UTF-8 內容讓查詢中斷
                for t, sql in tables.items():
                    n, total, cols = 0, 0, set()
                    try:
                        cur = con.execute('SELECT * FROM "%s"' % t.replace('"', '""'))
                        names = [d[0] for d in cur.description]
                        for row in cur:
                            total += 1
                            hit = [names[i] for i, c in enumerate(row) if isinstance(c, bytes) and needle in c]
                            n += bool(hit)
                            cols.update(hit)
                    except sqlite3.Error:
                        entry["unreadable_tables"].append(t)
                        continue
                    entry["tables"][t] = {"sql": sql, "rows": total}
                    if n:
                        entry["rows_with_nonce"][t] = n
                        entry["nonce_columns"][t] = sorted(cols)
            finally:
                con.close()
        except sqlite3.Error as e:
            entry["integrity"] = f"無法開啟或檢查：{e}"
        dbs.append(entry)
    if not dbs:
        problems.append(f"讀回的目錄裡沒有 {EXPECTED_DB}")
    else:
        bad = [d["db"] for d in dbs if d["integrity"] != "ok"]
        if bad:
            problems.append(f"integrity_check 沒有回 ok：{bad}")
        if not any(d["rows_with_nonce"] for d in dbs):
            problems.append("資料庫的資料列裡找不到本次任務內容" if match_task is not None else "資料庫的資料列裡找不到本次任務的代碼")
    return dict(base, ok=not problems, problems=problems, databases=dbs)


def check_claude_jsonl(root, nonce, match_task=None):
    if match_task is None:
        hits, bad = structured_hits(root, nonce, {".jsonl"})
        problems = [] if hits else ["沒有任何 .jsonl 的 JSON 物件行含有本次任務的代碼"]
        return {"kind": "claude-jsonl", "ok": not problems, "problems": problems, "hits": hits, "unparseable": bad}
    want_task = normalize_reply(match_task)
    hits, bad = [], []
    total_matches = 0
    for p in sorted(root.rglob("*.jsonl")):
        if not p.is_file():
            continue
        rel = str(p.relative_to(root))
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            bad.append(rel)
            continue
        file_matches = 0
        file_bad = False
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                file_bad = True
                continue
            if not isinstance(obj, dict):
                file_bad = True
                continue
            if (obj.get("type") == "user" and obj.get("isSidechain") is False
                    and isinstance(obj.get("message"), dict) and obj["message"].get("role") == "user"
                    and normalize_reply(message_text(obj["message"])) == want_task):
                file_matches += 1
        if file_bad:
            bad.append(rel)
        if file_matches:
            hits.append(rel)
            total_matches += file_matches
    problems = []
    if bad:
        problems.append(f"以下 .jsonl 檔含無法解析的行：{bad}")
    if total_matches != 1:
        problems.append(f"Claude .jsonl 內正規化等於任務原文的 user 訊息應剛好 1 則，實際 {total_matches} 則")
    return {"kind": "claude-jsonl", "ok": not problems, "problems": problems, "hits": hits, "match_count": total_matches, "unparseable": bad}


def check_evidence(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--match-task-file", "--task-sha256"})
    except ValueError as e:
        print(f"check-evidence 參數錯誤：{e}", file=sys.stderr)
        return 2
    match_file = opts.get("--match-task-file")
    task_sha256 = opts.get("--task-sha256")
    if task_sha256 is not None and match_file is None:
        print("check-evidence：--task-sha256 必須搭配 --match-task-file 使用", file=sys.stderr)
        return 2
    if len(pos) < 2:
        print(__doc__, file=sys.stderr)
        return 2
    kind = pos[0]
    root = pathlib.Path(pos[1])
    want_extra = {"trajectory": 1, "sqlite": 1, "claude-jsonl": 0}
    if kind not in want_extra:
        print(__doc__, file=sys.stderr)
        return 2
    n_extra = want_extra[kind]
    if match_file is None:
        if len(pos) != 3 + n_extra or not pos[2]:
            print(__doc__, file=sys.stderr)
            return 2
        nonce = pos[2]
        extra = tuple(pos[3:])
    else:
        if len(pos) == 3 + n_extra:
            nonce = pos[2]
            extra = tuple(pos[3:])
        elif len(pos) == 2 + n_extra:
            nonce = "-"
            extra = tuple(pos[2:])
        else:
            print(__doc__, file=sys.stderr)
            return 2
    match_task = None
    if match_file is not None:
        m_probs = []
        match_task = _load_match_task(match_file, task_sha256, m_probs)
        if m_probs:
            result = {"kind": kind, "ok": False, "problems": m_probs}
            print(json.dumps(result, ensure_ascii=False))
            return 1
    if not root.is_dir():
        result = {"kind": kind, "ok": False, "problems": [f"讀回目錄不存在：{root}"]}
    elif kind == "trajectory":
        result = check_trajectory(root, nonce, extra[0], match_task=match_task)
    elif kind == "sqlite":
        result = check_sqlite(root, nonce, extra[0], match_task=match_task)
    else:
        result = check_claude_jsonl(root, nonce, match_task=match_task)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def mask(token_file, *paths):
    token = pathlib.Path(token_file).read_text().strip().encode()
    if len(token) < 16:
        print("token file is empty or too short", file=sys.stderr)
        return 2
    files = []
    for p in map(pathlib.Path, paths):
        if p.is_dir():
            files += [f for f in p.rglob("*") if f.is_file()]
        elif p.is_file():
            files.append(p)
    masked, unmaskable = [], []
    for f in files:
        data = f.read_bytes()
        if token not in data:
            continue
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            unmaskable.append(str(f))   # 二進位檔（tar、sqlite）不就地改寫，交由清理報告列出
            continue
        f.write_bytes(data.replace(token, MASK))
        masked.append(str(f))
    print(json.dumps({"scanned": len(files), "masked": masked, "unmaskable": unmaskable}, ensure_ascii=False))
    return 3 if unmaskable else 0


# ---------- R3 自動化（設計草案 4.2、4.3、4.6） ----------
_LINE_MARK = re.compile(r"^[ \t]*(?:(?:[-*+•]|\d+[.)])[ \t]+|#{1,6}[ \t]+|>[ \t]*)")


def normalize_reply(text):
    """規格 4.2 的正規化：NFC；去掉行首的清單、標題、引言符號；去掉 **、__、反引號；最後去掉所有空白。"""
    lines = []
    for line in unicodedata.normalize("NFC", text).split("\n"):
        while True:
            m = _LINE_MARK.match(line)
            if not m:
                break
            line = line[m.end():]
        lines.append(line)
    text = "\n".join(lines)
    for mark in ("**", "__", "`"):
        text = text.replace(mark, "")
    return re.sub(r"\s+", "", text)


def message_text(msg):
    """content 可能是字串，也可能是區塊清單；只取 type 為 text 的區塊，直接相接。"""
    c = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(b["text"] for b in c if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def read_text_file(path, label, problems):
    try:
        return pathlib.Path(path).read_text(encoding="utf-8")
    except OSError as e:
        problems.append(f"{label}無法讀取：{e}")
    except UnicodeDecodeError:
        problems.append(f"{label}不是 UTF-8")
    return None


def check_turn(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--match-task-file", "--task-sha256", "--expected-model"})
    except ValueError as e:
        print(f"check-turn 參數錯誤：{e}", file=sys.stderr)
        return 2
    match_file = opts.get("--match-task-file")
    task_sha256 = opts.get("--task-sha256")
    expected_model = opts.get("--expected-model")
    if expected_model is not None and not expected_model.strip():
        print("check-turn：--expected-model 不可為空字串", file=sys.stderr)
        return 2
    if task_sha256 is not None and match_file is None:
        print("check-turn：--task-sha256 必須搭配 --match-task-file 使用", file=sys.stderr)
        return 2
    if match_file is None:
        if len(pos) != 5:
            print(__doc__, file=sys.stderr)
            return 2
        session_jsonl, session_id, nonce, task_file, ui_reply_file = pos
        if not session_id or not nonce:
            print(__doc__, file=sys.stderr)
            return 2
    else:
        if len(pos) == 5:
            session_jsonl, session_id, nonce, task_file, ui_reply_file = pos
        elif len(pos) == 4:
            session_jsonl, session_id, task_file, ui_reply_file = pos
            nonce = "-"
        else:
            print(__doc__, file=sys.stderr)
            return 2
        if not session_id:
            print(__doc__, file=sys.stderr)
            return 2
    problems = []
    res = {"ok": False, "problems": problems, "user_line": None, "assistant_line": None, "record_reply": None, "ui_reply": None,
           "normalized_equal": False, "exact_equal": False, "model": None, "stop_reason": None,
           "unparseable_before_user": 0, "unparseable_after_user": 0,
           "expected_model": expected_model, "model_check": "skipped" if expected_model is None else None}
    match_task = None
    if match_file is not None:
        match_task = _load_match_task(match_file, task_sha256, problems)
    task = read_text_file(task_file, "任務檔", problems)
    if task is not None and not normalize_reply(task):
        problems.append("任務檔是空的")
    if match_file is None:
        if task is not None and nonce not in task:
            problems.append("任務檔不含本次代碼")
    elif match_task is not None and task is not None and normalize_reply(task) != normalize_reply(match_task):
        problems.append("任務檔與 --match-task-file 內容不符")
    ui = read_text_file(ui_reply_file, "送件端回覆檔", problems)
    if ui is not None:
        res["ui_reply"] = ui
        if not normalize_reply(ui):
            problems.append("送件端回覆是空的（正規化後沒有內容）")
    path = pathlib.Path(session_jsonl)
    if path.name != session_id + ".jsonl":
        problems.append(f"檔名 {path.name} 不等於 {session_id}.jsonl")
    text = read_text_file(path, "工作階段紀錄", problems)
    if text is not None and not text.strip():
        problems.append("工作階段紀錄是空檔")
        text = None
    rows, bad = [], []   # rows：(行號, 物件)；bad：無法解析成 JSON 物件的行號
    for n, line in enumerate((text or "").split("\n"), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            rows.append((n, obj))
        else:
            bad.append(n)
    if text is not None and rows:
        foreign = [n for n, o in rows if "sessionId" in o and o["sessionId"] != session_id]
        if foreign:
            problems.append(f"第 {foreign[:5]} 行的 sessionId 不等於 {session_id}")
        target_task = match_task if match_file is not None else task
        want = None if target_task is None else normalize_reply(target_task)
        users = [n for n, o in rows if o.get("type") == "user" and o.get("isSidechain") is False
                 and isinstance(o.get("message"), dict) and o["message"].get("role") == "user"
                 and want and normalize_reply(message_text(o["message"])) == want]
        if len(users) != 1:
            problems.append(f"文字等於任務文字的 user 訊息（type 為 user、非 sidechain）應剛好一行，實際 {len(users)} 行")
        u = users[0] if users else None
        res["user_line"] = u
        res["unparseable_before_user"] = len([n for n in bad if u is None or n < u])
        res["unparseable_after_user"] = len([n for n in bad if u is not None and n > u])
        if res["unparseable_after_user"]:
            problems.append(f"本次 user 訊息之後有 {res['unparseable_after_user']} 行無法解析")
        if u is not None:
            next_users = [n for n, o in rows if n > u and o.get("type") == "user" and o.get("isSidechain") is False
                          and isinstance(o.get("message"), dict) and o["message"].get("role") == "user"]
            bound_end = min(next_users) if next_users else None
            after = [(n, o) for n, o in rows if n > u and (bound_end is None or n < bound_end)
                     and o.get("type") == "assistant" and o.get("isSidechain") is False
                     and isinstance(o.get("message"), dict)]
            end = next(((n, o) for n, o in after if o["message"].get("stop_reason") == "end_turn"), None)
            res["stop_reason"] = after[-1][1]["message"].get("stop_reason") if after else None
            if end is None:
                problems.append("本次 user 訊息之後沒有 stop_reason 為 end_turn 的 assistant 訊息")
            else:
                res["assistant_line"], msg = end[0], end[1]["message"]
                res["stop_reason"], res["model"] = "end_turn", msg.get("model")
                mid = msg.get("id")
                if not isinstance(mid, str) or not mid:
                    problems.append("end_turn 訊息沒有 message.id")
                    parts = [(end[0], end[1])]
                else:
                    parts = [(n, o) for n, o in after if o["message"].get("id") == mid]
                if any(o.get("sessionId") != session_id for _, o in parts) or rows[[n for n, _ in rows].index(u)][1].get("sessionId") != session_id:
                    problems.append("用到的行（user 訊息或回覆）缺少 sessionId，或不等於頁面取得的 acpx_session_id")
                if expected_model is not None:
                    end_model = msg.get("model")
                    end_missing = not isinstance(end_model, str) or not end_model.strip()
                    non_end_invalid = [
                        o_part["message"].get("model")
                        for n_part, o_part in parts
                        if n_part != end[0]
                        and "model" in o_part["message"]
                        and o_part["message"].get("model") is not None
                        and (not isinstance(o_part["message"].get("model"), str) or not o_part["message"].get("model").strip())
                    ]
                    part_models = [
                        o_part["message"].get("model")
                        for _, o_part in parts
                        if isinstance(o_part["message"].get("model"), str) and o_part["message"].get("model").strip()
                    ]
                    distinct_models = sorted(set(part_models))
                    if len(distinct_models) > 1 or non_end_invalid:
                        res["model_check"] = "conflict"
                        if len(distinct_models) > 1:
                            problems.append(f"同 message.id 片段的 model 彼此矛盾：{distinct_models}")
                        if non_end_invalid:
                            problems.append(f"同 message.id 片段宣告無效或空白 model：{non_end_invalid!r}")
                        if end_missing:
                            problems.append("end_turn 訊息缺少 model")
                    elif end_missing:
                        res["model_check"] = "missing"
                        problems.append("end_turn 訊息缺少 model")
                    elif end_model != expected_model or any(m != expected_model for m in part_models):
                        res["model_check"] = "mismatch"
                        problems.append(f"model 不符：預期 {expected_model}，實際 {end_model}")
                    else:
                        res["model_check"] = "ok"
                reply = "".join(message_text(o["message"]) for _, o in parts)
                res["record_reply"] = reply
                if not reply.strip():
                    problems.append("紀錄中的回覆文字是空的")
                if match_file is None and nonce not in reply:
                    problems.append("紀錄中的回覆不含本次代碼")
                if ui is not None and normalize_reply(ui):
                    res["exact_equal"] = reply == ui
                    res["normalized_equal"] = normalize_reply(reply) == normalize_reply(ui)
                    if not res["normalized_equal"]:
                        problems.append("送件端回覆與紀錄中的回覆不同（正規化後仍不相同）")
    elif text is not None:
        res["unparseable_before_user"] = len(bad)
        problems.append("工作階段紀錄沒有任何可解析的 JSON 物件行")
    res["ok"] = not problems
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


TRAJ_SOURCES = ("runtime", "transcript", "export")


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _strict_text(content, problems, label):
    """assistant 的 content 嚴格擷取全文。回傳（文字或 None, thinking 區塊數）；形狀不認得就記問題並回 None。"""
    if isinstance(content, str):
        return content, 0
    if not isinstance(content, list):
        problems.append(f"{label}的 content 不是字串或區塊清單（{type(content).__name__}）")
        return None, 0
    parts, thinking, others, ok = [], 0, [], True
    for i, b in enumerate(content):
        t = b.get("type") if isinstance(b, dict) else None
        if not isinstance(t, str):
            problems.append(f"{label}的 content[{i}] 不是含字串 type 的物件")
            ok = False
        elif t == "text":
            if isinstance(b.get("text"), str):
                parts.append(b["text"])
            else:
                problems.append(f"{label}的 content[{i}] 是 text 區塊但 text 不是字串")
                ok = False
        elif t == "thinking":
            thinking += 1
        else:
            others.append(t)
    if others:
        problems.append(f"{label}的 content 含無法視為回覆文字的區塊類型：{sorted(set(others))}")
        ok = False
    return ("".join(parts) if ok else None), thinking


def _user_text(msg):
    """user 訊息的文字擷取：字串取字串；清單把 text 區塊相接；其他形狀視為空字串。"""
    c = msg.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(b["text"] for b in c if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def _first_lines(items, n=5):
    return "、".join(str(x) for x in items[:n]) + ("…" if len(items) > n else "")


def gateway_turn_reply(b, session_key, nonce, problems, res, match_task=None):
    """依 openclaw trajectory 匯出格式，辨識本次工作階段、本次回合的 assistant 回覆全文。
    成功回傳全文，否則記問題並回傳 None；res 會補上能取得的欄位。"""
    try:
        manifest = json.loads((b / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        problems.append(f"manifest.json 無法讀取或解析：{e}")
        return None
    bad = []
    if not isinstance(manifest, dict):
        problems.append("manifest.json 不是 JSON 物件")
        return None
    if manifest.get("traceSchema") != "openclaw-trajectory":
        bad.append(f"traceSchema 是 {manifest.get('traceSchema')!r}，不是 'openclaw-trajectory'")
    if not _is_int(manifest.get("schemaVersion")) or manifest.get("schemaVersion") != 1:
        bad.append(f"schemaVersion 是 {manifest.get('schemaVersion')!r}，不是整數 1")
    sid = manifest.get("sessionId")
    if not isinstance(sid, str) or not sid:
        bad.append(f"sessionId 不是非空字串（{sid!r}）")
    if "sessionKey" not in manifest:
        bad.append("沒有 sessionKey（本流程以 --session-key 匯出，一定要有）")
    elif manifest["sessionKey"] != session_key:
        bad.append(f"sessionKey 是 {manifest['sessionKey']!r}，不等於 {session_key!r}")
    problems += [f"manifest.json：{x}" for x in bad]
    if bad:
        return None
    res["session_id"] = sid

    try:
        text = (b / "events.jsonl").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        problems.append(f"同一個匯出目錄內的 events.jsonl 無法讀取：{e}")
        return None
    events, badlines = [], []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            badlines.append(n)
            continue
        if (isinstance(ev, dict) and ev.get("traceSchema") == "openclaw-trajectory" and _is_int(ev.get("schemaVersion")) and ev["schemaVersion"] == 1
                and ev.get("source") in TRAJ_SOURCES and isinstance(ev.get("type"), str)):
            events.append((n, ev))
        else:
            badlines.append(n)
    if badlines:
        problems.append(f"events.jsonl 有 {len(badlines)} 行不是可辨識的事件物件（traceSchema／schemaVersion／source／type 不符或不是 JSON），行號：{_first_lines(badlines)}")
        return None

    tr = [(n, e) for n, e in events if e["source"] == "transcript"]
    res["runtime_foreign_session_events"] = sum(1 for _n, e in events if e["source"] != "transcript" and e.get("sessionId") != sid)
    wrong = [n for n, e in tr if e.get("sessionId") != sid or e.get("sessionKey") != session_key]
    seqs = [e.get("sourceSeq") for _n, e in tr]
    badseq = [n for n, e in tr if not _is_int(e.get("sourceSeq"))]
    dup = sorted({s for s in seqs if _is_int(s) and seqs.count(s) > 1})
    if wrong:
        problems.append(f"{len(wrong)} 個逐字紀錄事件的 sessionId 或 sessionKey 與 manifest／命令列不同，行號：{_first_lines(wrong)}")
    if badseq:
        problems.append(f"{len(badseq)} 個逐字紀錄事件的 sourceSeq 不是整數，行號：{_first_lines(badseq)}")
    if dup:
        problems.append(f"逐字紀錄事件的 sourceSeq 有重複：{_first_lines(dup)}")
    if wrong or badseq or dup:
        return None

    shape = []
    for n, e in tr:
        role = {"user.message": "user", "assistant.message": "assistant"}.get(e["type"])
        if role:
            m = e.get("data", {}).get("message") if isinstance(e.get("data"), dict) else None
            if not isinstance(m, dict) or m.get("role") != role:
                shape.append(n)
    if shape:
        problems.append(f"{len(shape)} 個 user.message／assistant.message 的 data.message 不是物件或 role 不符，行號：{_first_lines(shape)}")
        return None

    tr.sort(key=lambda x: x[1]["sourceSeq"])
    users = [(n, e) for n, e in tr if e["type"] == "user.message"]
    if match_task is not None:
        want_task = normalize_reply(match_task)
        mine = [(n, e) for n, e in users if want_task and normalize_reply(_user_text(e["data"]["message"])) == want_task]
        if len(mine) != 1:
            problems.append(f"文字正規化等於任務原文的 user.message 必須剛好一則，實際是 {len(mine)} 則")
            return None
    else:
        mine = [(n, e) for n, e in users if nonce in _user_text(e["data"]["message"])]
        if len(mine) != 1:
            problems.append(f"文字含任務代碼的 user.message 必須剛好一則，實際是 {len(mine)} 則")
            return None
    un, ue = mine[0]
    res["user_entry"] = {"entryId": ue.get("entryId"), "sourceSeq": ue["sourceSeq"], "line": un}
    nxt = [e["sourceSeq"] for _n, e in users if e["sourceSeq"] > ue["sourceSeq"]]
    end = min(nxt) if nxt else None
    turn = [(n, e) for n, e in tr if e["sourceSeq"] > ue["sourceSeq"] and (end is None or e["sourceSeq"] < end)]
    asst = [(n, e) for n, e in turn if e["type"] == "assistant.message"]
    if not asst:
        problems.append("本次回合（含代碼的 user.message 之後、下一則 user.message 之前）沒有 assistant.message")
        return None
    res["assistant_entries"] = [{"entryId": e.get("entryId"), "sourceSeq": e["sourceSeq"], "line": n} for n, e in asst]
    parts, thinking, ok = [], 0, True
    for n, e in asst:
        t, k = _strict_text(e["data"]["message"].get("content"), problems, f"events.jsonl 第 {n} 行 assistant.message")
        thinking += k
        if t is None:
            ok = False
        else:
            parts.append(t)
    res["thinking_blocks"] = thinking
    return "".join(parts) if ok else None


def check_gateway_reply(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--match-task-file", "--task-sha256"})
    except ValueError as e:
        print(f"check-gateway-reply 參數錯誤：{e}", file=sys.stderr)
        return 2
    match_file = opts.get("--match-task-file")
    task_sha256 = opts.get("--task-sha256")
    if task_sha256 is not None and match_file is None:
        print("check-gateway-reply：--task-sha256 必須搭配 --match-task-file 使用", file=sys.stderr)
        return 2
    if match_file is None:
        if len(pos) != 5:
            print(__doc__, file=sys.stderr)
            return 2
        root, nonce, ui_reply_file, session_key, ui_result_json = pos
        if not nonce or not session_key:
            print(__doc__, file=sys.stderr)
            return 2
    else:
        if len(pos) == 5:
            root, nonce, ui_reply_file, session_key, ui_result_json = pos
        elif len(pos) == 4:
            root, ui_reply_file, session_key, ui_result_json = pos
            nonce = "-"
        else:
            print(__doc__, file=sys.stderr)
            return 2
        if not session_key:
            print(__doc__, file=sys.stderr)
            return 2
    root = pathlib.Path(root)
    problems = []
    res = {"kind": "gateway-reply", "ok": False, "problems": problems}
    match_task = None
    if match_file is not None:
        match_task = _load_match_task(match_file, task_sha256, problems)
    ui = read_text_file(ui_reply_file, "送件端回覆檔", problems)
    want = normalize_reply(ui) if ui is not None else ""
    if ui is not None and not want:
        problems.append("送件端回覆是空的（正規化後沒有內容）")
    try:
        result = json.loads(pathlib.Path(ui_result_json).read_text(encoding="utf-8"))
        if not isinstance(result, dict):
            raise ValueError("最外層不是 JSON 物件")
    except (OSError, ValueError) as e:   # JSONDecodeError、UnicodeDecodeError 都是 ValueError
        result = {}
        problems.append(f"瀏覽器程式的 result.json 無法讀取：{e}")
    else:
        for label, sub, key in (("spawn.session_key", "spawn", "session_key"), ("task.acpx_record_id", "task", "acpx_record_id")):
            v = result.get(sub, {}).get(key) if isinstance(result.get(sub), dict) else None
            if v != session_key:
                problems.append(f"result.json 的 {label} 是 {v!r}，不等於 {session_key!r}")
    if not root.is_dir():
        problems.append(f"匯出根目錄不存在：{root}")
    elif match_file is not None and match_task is None:
        pass
    else:
        mdirs = sorted(m.parent for m in root.rglob("manifest.json"))
        if not mdirs:
            problems.append("匯出根目錄裡沒有 manifest.json")
        elif len(mdirs) != 1:
            problems.append(f"匯出根目錄底下含 manifest.json 的目錄必須剛好一個，實際是 {len(mdirs)} 個：{[str(m.relative_to(root)) for m in mdirs]}")
        else:
            b = mdirs[0]
            res["bundle"] = str(b.relative_to(root))
            gw = gateway_turn_reply(b, session_key, nonce, problems, res, match_task=match_task)
            if gw is not None:
                res["gateway_reply"] = gw
                if not normalize_reply(gw):
                    problems.append("Gateway 回覆全文正規化後是空的")
                elif ui is not None and want:
                    res["exact_equal"] = gw == ui
                    res["normalized_equal"] = normalize_reply(gw) == want
                    if not res["normalized_equal"]:
                        problems.append("送件端回覆與本次回合的 Gateway assistant 回覆全文不同（正規化後仍不相同）")
    res["ok"] = not problems
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


def scan_token(token_file, *paths):
    try:
        token = pathlib.Path(token_file).read_bytes().strip()
    except OSError as e:
        print(f"token 檔無法讀取：{e}", file=sys.stderr)
        return 2
    if len(token) < 16:
        print("token file is empty or too short", file=sys.stderr)
        return 2
    files, missing = [], []
    for p in paths:
        if os.path.isdir(p) and not os.path.islink(p):
            for dp, _dns, fns in os.walk(p):
                files += [os.path.join(dp, n) for n in fns]
        elif os.path.exists(p):
            files.append(p)
        else:
            missing.append(p)
    if len(missing) == len(paths):
        print("所有路徑都不存在", file=sys.stderr)
        return 2
    hits, unreadable = [], []
    for f in files:
        try:
            if token in pathlib.Path(f).read_bytes():
                hits.append(f)
        except OSError:
            unreadable.append(f)
    print(json.dumps({"scanned": len(files), "hits": hits, "missing": missing, "unreadable": unreadable}, ensure_ascii=False))
    if unreadable:   # 讀不到就無法證明沒有外洩，不能回 0
        return 2
    return 3 if hits else 0


AUTH_FILES = ["b2.sh", "b2_tools.py", "清理保護最小測試/b2_cleanup_lib.zsh", "ui-driver/b2_ui_driver.mjs", "ui-driver/package-lock.json"]
AUTH_FILES_F = AUTH_FILES + ["F階段/b2_fcheck.py", "F階段/b2_f4_close.mjs", "Q4_第一筆任務草稿.md"]


def auth_files_for(stage, q4_version="v3"):
    """依階段與 Q4 版本回傳應鎖定的授權檔案清單。"""
    if q4_version not in Q4_VERSIONS:
        raise ValueError(f"不支援的 q4_version：{q4_version!r}")
    if stage == "F":
        return AUTH_FILES + ["F階段/b2_fcheck.py", "F階段/b2_f4_close.mjs", Q4_VERSIONS[q4_version]["doc"]]
    return AUTH_FILES
ENV_KEYS = ["node", "chrome", "playwright_core", "playwright_core_tree_sha256", "image", "model", "model_manifest_sha256", "ollama"]
ID_RE = re.compile(r"[A-Za-z0-9._-]+")


def id_ok(v):
    return isinstance(v, str) and bool(ID_RE.fullmatch(v)) and not set(v) <= {"."}


def sha256_text(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def compute_env_id(files, environment):
    blob = json.dumps({"files": files, "environment": environment}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256_text(blob)[:16]


def tree_sha256(root):
    """相對路徑排序後，對每行 `路徑\\0檔案雜湊\\n` 累計；符號連結以連結目標字串計。"""
    if not os.path.isdir(root):
        raise RuntimeError(f"不是目錄：{root}")
    entries = []
    for dp, dns, fns in os.walk(root):
        for n in dns + fns:
            p = os.path.join(dp, n)
            rel = os.path.relpath(p, root).replace(os.sep, "/")
            if os.path.islink(p):
                entries.append((rel, sha256_text(os.readlink(p))))
            elif os.path.isfile(p):
                entries.append((rel, sha256(p)))
            elif not os.path.isdir(p):
                raise RuntimeError(f"不是一般檔案、目錄或符號連結：{p}")
    h = hashlib.sha256()
    for rel, digest in sorted(entries, key=lambda e: e[0].encode("utf-8")):
        h.update(rel.encode("utf-8") + b"\0" + digest.encode() + b"\n")
    return h.hexdigest()


def run_version(argv):
    r = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        raise RuntimeError(f"{argv[0]} --version 以 {r.returncode} 結束：{r.stderr.strip()[:200]}")
    return r.stdout.strip()


def env_fingerprint(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--stage", "--q4-version"})
    except ValueError as e:
        print(f"env-fingerprint 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 7:
        print(__doc__, file=sys.stderr)
        return 2
    stage = opts.get("--stage", "R")
    if stage not in VALID_STAGES:
        print(f"env-fingerprint：--stage 必須是 R 或 F，實際 {stage!r}", file=sys.stderr)
        return 2
    q4_version = opts.get("--q4-version", "v3")
    if q4_version not in Q4_VERSIONS:
        print(f"env-fingerprint：--q4-version 必須是 {' 或 '.join(VALID_Q4_VERSIONS)}，實際 {q4_version!r}", file=sys.stderr)
        return 2
    plan_dir, node_bin, chrome_bin, model_manifest, image, model, ollama = pos
    target_files = auth_files_for(stage, q4_version)
    try:
        plan = pathlib.Path(plan_dir)
        files = {rel: sha256(plan / rel) for rel in target_files}
        m = re.search(r"\d+(?:\.\d+)+", run_version([chrome_bin, "--version"]))
        if not m:
            raise RuntimeError("Chrome 的 --version 輸出裡找不到版本號")
        node_v = run_version([node_bin, "--version"])
        if not node_v:
            raise RuntimeError("node --version 沒有輸出")
        pw = plan / "ui-driver" / "node_modules" / "playwright-core"
        pw_version = json.loads((pw / "package.json").read_text(encoding="utf-8"))["version"]
        if not isinstance(pw_version, str) or not pw_version:
            raise RuntimeError("playwright-core 的 package.json 沒有 version")
        environment = {"node": node_v, "chrome": m.group(0), "playwright_core": pw_version,
                       "playwright_core_tree_sha256": tree_sha256(pw), "image": image, "model": model,
                       "model_manifest_sha256": sha256(model_manifest), "ollama": ollama}
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"env-fingerprint 失敗：{type(e).__name__}：{e}", file=sys.stderr)
        return 1
    out = {"files": files, "environment": environment, "env_id": compute_env_id(files, environment)}
    if stage == "F":
        if q4_version == "v4":
            out = {"stage": "F", "q4_version": "v4", **out}
        else:
            out = {"stage": "F", **out}
    print(json.dumps(out, ensure_ascii=False))
    return 0


def load_env(env_json, problems):
    try:
        env = json.loads(pathlib.Path(env_json).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        problems.append(f"env.json 無法讀取：{e}")
        return None
    if not isinstance(env, dict) or not isinstance(env.get("files"), dict) or not isinstance(env.get("environment"), dict) \
            or not isinstance(env.get("env_id"), str):
        problems.append("env.json 缺少 files、environment 或 env_id，或型別不對")
        return None
    if compute_env_id(env["files"], env["environment"]) != env["env_id"]:
        problems.append("env.json 的 env_id 與 files、environment 重新計算的結果不符")
    return env


def auth_draft(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--stage", "--q4-version"})
    except ValueError as e:
        print(f"auth-draft 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    stage = opts.get("--stage", "R")
    if stage not in VALID_STAGES:
        print(f"auth-draft：--stage 必須是 R 或 F，實際 {stage!r}", file=sys.stderr)
        return 2
    q4_version = opts.get("--q4-version", "v3")
    if q4_version not in Q4_VERSIONS:
        print(f"auth-draft：--q4-version 必須是 {' 或 '.join(VALID_Q4_VERSIONS)}，實際 {q4_version!r}", file=sys.stderr)
        return 2
    env_json = pos[0]
    problems = []
    env = load_env(env_json, problems)
    if env is None or problems:
        print("auth-draft 失敗：" + "；".join(problems), file=sys.stderr)
        return 1
    want_files = auth_files_for(stage, q4_version)
    if set(env["files"]) != set(want_files):
        print(f"auth-draft 失敗：env.json 的 files 與階段 {stage}（{q4_version}）所需清單不符", file=sys.stderr)
        return 1
    if stage == "F" and env.get("q4_version") not in (None, q4_version):
        print(f"auth-draft 失敗：env.json 的 q4_version ({env.get('q4_version')!r}) 與 --q4-version {q4_version!r} 不符", file=sys.stderr)
        return 1
    draft = {"batch_id": "", "approval_text": "", "approved_by": "", "approved_at": "", "valid_from": "", "valid_until": "",
             "max_runs": 0, "executor": "", "stop_conditions": [], "files": env["files"], "environment": env["environment"]}
    if stage == "F":
        if q4_version == "v4":
            draft = {"stage": "F", "q4_version": "v4", **draft}
        else:
            draft = {"stage": "F", **draft}
    print(json.dumps(draft, ensure_ascii=False))
    return 0


def auth_stage(auth_file):
    try:
        auth = json.loads(pathlib.Path(auth_file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"auth-stage 失敗：{e}", file=sys.stderr)
        return 1
    if not isinstance(auth, dict):
        print("auth-stage 失敗：授權檔最外層不是 JSON 物件", file=sys.stderr)
        return 1
    if "stage" not in auth:
        print("R")
        return 0
    if auth["stage"] in VALID_STAGES:
        print(auth["stage"])
        return 0
    print(f"auth-stage 失敗：stage 不合法 {auth['stage']!r}", file=sys.stderr)
    return 1


def parse_tz_time(v, name, problems):
    if not isinstance(v, str) or not v:
        problems.append(f"{name} 不是非空字串")
        return None
    try:
        d = datetime.datetime.fromisoformat(v)
    except ValueError:
        problems.append(f"{name} 不是 ISO 8601 時間：{v!r}")
        return None
    if d.tzinfo is None or d.utcoffset() is None:
        problems.append(f"{name} 沒有時區：{v!r}")
        return None
    return d


def check_auth_fields(auth, problems, expected_files=AUTH_FILES, expected_stage="R", q4_version="v3"):
    """欄位齊全與型別；回傳（valid_from, valid_until）。"""
    if expected_stage == "F":
        if q4_version == "v4":
            if auth.get("q4_version") != "v4":
                problems.append(f"F 階段 v4 授權檔必填 \"q4_version\": \"v4\"，實際 {auth.get('q4_version')!r}")
        elif q4_version == "v3":
            if auth.get("q4_version") not in (None, "v3"):
                problems.append(f"F 階段 v3 不接受授權檔 q4_version={auth.get('q4_version')!r}，禁止混用版本")
    for k in ("batch_id", "approval_text", "approved_by", "approved_at", "valid_from", "valid_until", "max_runs", "executor",
              "stop_conditions", "files", "environment"):
        if k not in auth:
            problems.append(f"授權檔缺少欄位 {k}")
    if "batch_id" in auth and not id_ok(auth["batch_id"]):
        problems.append(f"batch_id 只能是 [A-Za-z0-9._-]+ 且不可只有句點：{auth['batch_id']!r}")
    for k in ("approval_text", "approved_by", "executor"):
        if k in auth and (not isinstance(auth[k], str) or not auth[k].strip()):
            problems.append(f"{k} 不是非空字串")
    if "approved_at" in auth:
        parse_tz_time(auth["approved_at"], "approved_at", problems)
    vf = parse_tz_time(auth["valid_from"], "valid_from", problems) if "valid_from" in auth else None
    vu = parse_tz_time(auth["valid_until"], "valid_until", problems) if "valid_until" in auth else None
    if vf and vu and not vf < vu:
        problems.append("valid_from 不早於 valid_until")
    if "max_runs" in auth and (not is_int(auth["max_runs"]) or auth["max_runs"] < 1):
        problems.append(f"max_runs 不是正整數：{auth['max_runs']!r}")
    sc = auth.get("stop_conditions")
    if "stop_conditions" in auth and (not isinstance(sc, list) or not sc or not all(isinstance(x, str) and x.strip() for x in sc)):
        problems.append("stop_conditions 不是至少一條非空字串的清單")
    for k, keys in (("files", expected_files), ("environment", ENV_KEYS)):
        v = auth.get(k)
        if k in auth and (not isinstance(v, dict) or set(v) != set(keys) or not all(isinstance(x, str) and x for x in v.values())):
            problems.append(f"{k} 必須剛好含 {keys}，值為非空字串")
    return vf, vu


def check_time_window(vf, vu, now, problems):
    """加入尚未列出的期間問題（鎖外先查一次，鎖內以當下時間再查一次）。"""
    found = []
    if vf and now < vf:
        found.append(f"尚未到有效期間（valid_from {vf.isoformat()}）")
    if vu and now >= vu:
        found.append(f"已超過有效期間（valid_until {vu.isoformat()}）")
    problems += [x for x in found if x not in problems]


def check_ledger(text, auth_sha, max_runs, run_id, problems):
    """回傳已開始的次數；結果寫進 problems。"""
    starts, ends = [], {}
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"帳冊第 {n} 行無法解析")
            continue
        if not isinstance(e, dict) or e.get("event") not in ("start", "end") or not isinstance(e.get("run_id"), str):
            problems.append(f"帳冊第 {n} 行不是有效的紀錄")
            continue
        if e["event"] == "start":
            starts.append(e)
        else:
            ends.setdefault(e["run_id"], []).append(e)
    ids = [s["run_id"] for s in starts]
    if run_id in ids:
        problems.append(f"run_id {run_id} 已有開始紀錄")
    if is_int(max_runs) and len(starts) >= max_runs:
        problems.append(f"本批次已開始 {len(starts)} 次，已達 max_runs {max_runs}")
    for rid in ids:
        if rid not in ends:
            problems.append(f"前一次執行 {rid} 沒有結束紀錄")
    for rid, es in ends.items():
        if rid not in ids:
            problems.append(f"帳冊有沒有開始紀錄的結束紀錄：{rid}")
        if len(es) > 1:
            problems.append(f"執行 {rid} 有 {len(es)} 筆結束紀錄")
        for e in es:
            if e.get("stop_batch"):
                problems.append(f"執行 {rid} 已要求停止批次：{e['stop_batch']}")
    if starts and starts[0].get("auth_sha256") != auth_sha:
        problems.append("授權檔的雜湊與本批次第一次執行時記下的不同（授權檔事後被改動）")
    return len(starts)


def now_local():
    return datetime.datetime.now(datetime.timezone.utc).astimezone()


def auth_check(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--stage", "--expected-stage", "--q4-version"})
    except ValueError as e:
        print(f"auth-check 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    s1 = opts.get("--stage")
    s2 = opts.get("--expected-stage")
    if s1 is not None and s2 is not None and s1 != s2:
        print(f"auth-check：--stage ({s1}) 與 --expected-stage ({s2}) 衝突", file=sys.stderr)
        return 2
    expected_stage = s1 or s2 or "R"
    if expected_stage not in VALID_STAGES:
        print(f"auth-check：stage 必須是 R 或 F，實際 {expected_stage!r}", file=sys.stderr)
        return 2
    q4_version = opts.get("--q4-version", "v3")
    if q4_version not in Q4_VERSIONS:
        print(f"auth-check：--q4-version 必須是 {' 或 '.join(VALID_Q4_VERSIONS)}，實際 {q4_version!r}", file=sys.stderr)
        return 2
    auth_file, env_json, batches_dir, run_id, executor = pos
    expected_files = auth_files_for(expected_stage, q4_version)

    problems = []
    stage_mismatch = False
    if not id_ok(run_id):
        problems.append(f"run_id 只能是 [A-Za-z0-9._-]+ 且不可只有句點：{run_id!r}")
    auth, auth_sha = None, None
    try:
        raw = pathlib.Path(auth_file).read_bytes()
        auth_sha = hashlib.sha256(raw).hexdigest()
        auth = json.loads(raw.decode("utf-8"))
        if not isinstance(auth, dict):
            problems.append("授權檔最外層不是 JSON 物件")
            auth = None
    except (OSError, ValueError) as e:
        problems.append(f"授權檔無法讀取：{e}")
    env = load_env(env_json, problems)
    vf = vu = None
    if auth is not None:
        if "stage" in auth and auth["stage"] not in VALID_STAGES:
            stage_mismatch = True
            problems.append(f"授權檔 stage 欄位不合法：{auth['stage']!r}")
        elif expected_stage == "F" and "stage" not in auth:
            stage_mismatch = True
            problems.append("F 階段授權檔必填 \"stage\": \"F\"（不可省略或沿用 R 授權）")
        else:
            actual_stage = auth.get("stage", "R")
            if actual_stage != expected_stage:
                stage_mismatch = True
                problems.append(f"授權檔 stage ({actual_stage}) 與目標階段 ({expected_stage}) 不符，禁止混用")
        vf, vu = check_auth_fields(auth, problems, expected_files=expected_files, expected_stage=expected_stage, q4_version=q4_version)
        if isinstance(auth.get("executor"), str) and auth["executor"] != executor:
            problems.append(f"執行者 {executor!r} 與授權檔的 executor {auth['executor']!r} 不同")
        if env is not None:
            for k in ("files", "environment"):
                a, e = auth.get(k), env[k]
                if isinstance(a, dict):
                    for key in sorted(set(a) | set(e)):
                        if a.get(key) != e.get(key):
                            problems.append(f"{k}.{key} 與授權檔不符（授權 {a.get(key)!r}、目前 {e.get(key)!r}）")
    check_time_window(vf, vu, now_local(), problems)
    batch_id = auth.get("batch_id") if auth else None
    ledger = pathlib.Path(batches_dir) / batch_id / "ledger.jsonl" if id_ok(batch_id) else None
    max_runs = auth.get("max_runs") if auth else None
    out = {"ok": False, "problems": problems}
    if stage_mismatch:
        print(json.dumps(out, ensure_ascii=False))
        return 64
    if ledger is None or (problems and not ledger.exists()):
        # 沒有帳冊可查（或已有問題而帳冊還不存在）：不建立任何檔案
        print(json.dumps(out, ensure_ascii=False))
        return 1
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        now = now_local()
        check_time_window(vf, vu, now, problems)
        f.seek(0)
        seq = check_ledger(f.read(), auth_sha, max_runs, run_id, problems) + 1
        if problems:
            print(json.dumps(out, ensure_ascii=False))
            return 1
        f.write(json.dumps({"event": "start", "run_id": run_id, "at": now.isoformat(timespec="seconds"), "auth_sha256": auth_sha,
                            "env_id": env["env_id"], "executor": executor, "seq": seq}, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    print(json.dumps({"ok": True, "batch_id": batch_id, "seq": seq, "max_runs": max_runs, "auth_sha256": auth_sha, "env_id": env["env_id"],
                      "valid_until": auth["valid_until"], "ledger": str(ledger), "problems": []}, ensure_ascii=False))
    return 0


def stop_reasons(orig, cleanup_failed, ui_exit, verdict_ok):
    reasons = []
    if cleanup_failed:
        reasons.append("清理失敗或無法確認完成")
    if not verdict_ok:
        reasons.append("無法讀取 summary.json，無法確認清理完成")
    if orig in (130, 143):
        reasons.append(f"原始退出碼 {orig}：使用者中止或 45 分鐘看門狗逾時")
    if ui_exit == 41:
        reasons.append("瀏覽器程式以 41 結束：Control UI 未連線（原因未確認）")
    return "；".join(reasons) or None


def auth_close(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--stage"})
    except ValueError as e:
        print(f"auth-close 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 8:
        print(__doc__, file=sys.stderr)
        return 2
    stage = opts.get("--stage", "R")
    if stage not in VALID_STAGES:
        print(f"auth-close：--stage 必須是 R 或 F，實際 {stage!r}", file=sys.stderr)
        return 2
    batches_dir, batch_id, run_id, orig, final, cleanup_failed, ui_exit, summary_json = pos
    try:
        orig, final, cleanup_failed = int(orig), int(final), int(cleanup_failed)
        ui_exit = "-" if ui_exit == "-" else int(ui_exit)
    except ValueError:
        print("orig、final、cleanup_failed 必須是整數，ui_exit 必須是整數或 -", file=sys.stderr)
        return 2
    if not id_ok(batch_id) or not id_ok(run_id):
        print("batch_id 與 run_id 只能是 [A-Za-z0-9._-]+ 且不可只有句點", file=sys.stderr)
        return 1
    ledger = pathlib.Path(batches_dir) / batch_id / "ledger.jsonl"
    if not ledger.is_file():
        print(f"找不到帳冊：{ledger}", file=sys.stderr)
        return 1
    overall_key = "F 整體" if stage == "F" else "R 整體"
    verdict, verdict_ok = "無法讀取 summary.json", False
    try:
        d = json.loads(pathlib.Path(summary_json).read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get(overall_key), str):
            verdict, verdict_ok = d[overall_key], True
    except (OSError, ValueError):
        pass
    with open(ledger, "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        events = []
        for line in f.read().split("\n"):
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue   # 壞行不阻擋結束紀錄；下一次 auth-check 會因此拒絕
            if isinstance(e, dict) and e.get("run_id") == run_id:
                events.append(e.get("event"))
        if "start" not in events:
            print(f"帳冊裡找不到 {run_id} 的開始紀錄", file=sys.stderr)
            return 1
        if "end" in events:
            print(f"帳冊裡 {run_id} 已有結束紀錄", file=sys.stderr)
            return 1
        rec = {"event": "end", "run_id": run_id, "at": now_local().isoformat(timespec="seconds"), "orig": orig, "final": final,
               "cleanup_failed": cleanup_failed, "ui_exit": ui_exit, "verdict": verdict,
               "stop_batch": stop_reasons(orig, cleanup_failed, ui_exit, verdict_ok)}
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        f.flush()
        os.fsync(f.fileno())
    print(json.dumps(rec, ensure_ascii=False))
    return 0


def read_jsonl(p):
    p = pathlib.Path(p)
    if not p.exists():
        return []
    rows = []
    for line in p.read_text().splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:   # 壞掉的行不能讓整份摘要失敗，照原文列為失敗步驟
            rows.append({"group": "清理", "step": "unparsed-line", "kind": "gate", "ok": False, "detail": line})
    return rows


def pick_json(path, keys):
    """讀 auth-result.json／env.json 的指定欄位；檔案不存在、無法解析或缺欄位一律記為「無」。"""
    try:
        d = json.loads(pathlib.Path(path).read_text())
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return "無"
    if not isinstance(d, dict) or any(k not in d for k in keys):
        return "無"
    return {k: d[k] for k in keys}


F_CLOSE_REPLY_RE = re.compile(r"\bClosed ACP session\b")


def _clean_acpx_state_path(text):
    return re.sub(r"/tmp/lab/acpx-state(?![A-Za-z0-9_-])", "", text)


F_TOP_STAT_RE = re.compile(r"^[RSDTZXtWIKL][<NLs+l]*$")
F_PROC_STATE_RE = re.compile(r"^[RSDTZXtWIKP]$")


def check_f_close(*raw_args):
    """F4 回收檢查：驗證 b2_f4_close.mjs（Control UI webchat）/acp close 成功且容器內無 claude／acpx／Z 殭屍程序。"""
    try:
        pos, opts = _parse_flags(list(raw_args), {"--top-rc", "--proc-rc"})
    except ValueError as e:
        print(f"check-f-close 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    close_out_json, top_txt, proc_txt = pos

    def _parse_rc(flag):
        raw = opts.get(flag, "0")
        s = str(raw).strip()
        if not re.fullmatch(r"-?\d+", s):
            raise ValueError(f"{flag} 必須是整數，實際 {raw!r}")
        return int(s)

    try:
        top_rc = _parse_rc("--top-rc")
        proc_rc = _parse_rc("--proc-rc")
    except ValueError as e:
        msg = f"check-f-close 參數錯誤：{e}"
        print(msg, file=sys.stderr)
        print(json.dumps({"ok": False, "valid": False, "problems": [msg]}, ensure_ascii=False))
        return 1

    problems = []
    rpc_ok = False
    top_ok = False
    proc_ok = False
    claude_hits = []
    acpx_hits = []
    zombie_hits = []

    if top_rc != 0:
        problems.append(f"docker top 查詢非零退出（top_rc={top_rc}）")
    if proc_rc != 0:
        problems.append(f"/proc 掃描查詢非零退出（proc_rc={proc_rc}）")

    # 1. F4 關閉驅動輸出 JSON 檢核（b2_f4_close.mjs 結果契約）
    close_raw = read_text_file(close_out_json, "F4 關閉輸出檔", problems)
    if close_raw is not None:
        if not close_raw.strip():
            problems.append("F4 關閉輸出檔是空的")
        else:
            try:
                d = json.loads(close_raw)
            except ValueError as e:
                problems.append(f"F4 關閉輸出不是合法 JSON：{e}")
                d = None
            if d is not None:
                if not isinstance(d, dict):
                    problems.append("F4 關閉輸出最外層不是 JSON 物件")
                elif len(d) == 0:
                    problems.append("F4 關閉輸出不可為空物件 {}")
                else:
                    close_bad = False
                    if "schema" in d and d.get("schema") != "b2f-close-v1":
                        problems.append(f"F4 關閉輸出 schema 必須為 'b2f-close-v1'，實際為 {d.get('schema')!r}")
                        close_bad = True
                    exit_code = d.get("exit_code")
                    if not is_int(exit_code) or exit_code != 0:
                        problems.append(f"F4 關閉輸出 exit_code 必須為整數 0，實際為 {exit_code!r}")
                        close_bad = True
                    if d.get("ok") is not True:
                        problems.append(f"F4 關閉輸出 ok 必須為 true，實際為 {d.get('ok')!r}")
                        close_bad = True
                    if d.get("closed_confirmed") is not True:
                        problems.append(f"F4 關閉輸出 closed_confirmed 必須為 true，實際為 {d.get('closed_confirmed')!r}")
                        close_bad = True
                    err = d.get("error")
                    if err not in (None, False, "", {}, []):
                        problems.append(f"F4 關閉輸出含非空 error：{err!r}")
                        close_bad = True
                    reply_text = d.get("reply_text")
                    if not isinstance(reply_text, str) or not F_CLOSE_REPLY_RE.search(reply_text):
                        problems.append(f"F4 關閉輸出 reply_text 須為字串且含 'Closed ACP session'，實際為 {reply_text!r}")
                        close_bad = True
                    if "token_checks" in d:
                        tc = d.get("token_checks")
                        if not isinstance(tc, dict) or tc.get("leak_found") is not False:
                            problems.append(f"F4 關閉輸出 token_checks.leak_found 必須為 false，實際為 {tc!r}")
                            close_bad = True
                    if "browser" in d:
                        br = d.get("browser")
                        if (
                            not isinstance(br, dict)
                            or br.get("closed_confirmed") is not True
                            or not isinstance(br.get("leftover_pids"), list)
                            or len(br.get("leftover_pids")) != 0
                        ):
                            problems.append(f"F4 關閉輸出 browser 必須為 closed_confirmed=true 且 leftover_pids=[]，實際為 {br!r}")
                            close_bad = True
                    if not close_bad:
                        rpc_ok = True

    # 2. docker top 輸出檢核
    top_raw = read_text_file(top_txt, "docker top 輸出檔", problems)
    if top_raw is not None:
        top_lines = [ln for ln in top_raw.splitlines() if ln.strip()]
        if len(top_lines) < 2:
            problems.append(f"docker top 輸出不足（須含表頭與至少 1 行活體程序，實際 {len(top_lines)} 行）")
        else:
            hdr_cols = [c.upper() for c in top_lines[0].split()]
            stat_idx = hdr_cols.index("STAT") if "STAT" in hdr_cols else (hdr_cols.index("S") if "S" in hdr_cols else None)
            if "PID" not in hdr_cols or stat_idx is None or not any(k in hdr_cols for k in ("COMMAND", "CMD", "ARGS")):
                problems.append(f"docker top 第一行不是合法程序表頭：{top_lines[0]!r}")
            else:
                bad_rows = []
                live_rows = 0
                for row in top_lines[1:]:
                    cols = row.split()
                    if not cols or not re.fullmatch(r"\d+", cols[0]) or len(cols) <= stat_idx:
                        bad_rows.append(row)
                        continue
                    stat_val = cols[stat_idx]
                    if not F_TOP_STAT_RE.fullmatch(stat_val):
                        bad_rows.append(row)
                        continue
                    if stat_val.startswith("Z"):
                        zombie_hits.append(f"top:{row.strip()}")
                    else:
                        live_rows += 1
                    cleaned = _clean_acpx_state_path(row)
                    if re.search(r"claude", cleaned, re.I):
                        claude_hits.append(f"top:{row.strip()}")
                    if re.search(r"acpx", cleaned, re.I):
                        acpx_hits.append(f"top:{row.strip()}")
                if bad_rows:
                    problems.append(f"docker top 含非有效程序列：{bad_rows[:3]}")
                if live_rows < 1:
                    problems.append("docker top 沒有任何活體程序列")
                if top_rc == 0 and not bad_rows and live_rows >= 1:
                    top_ok = True

    # 3. /proc 掃描輸出檢核
    proc_raw = read_text_file(proc_txt, "/proc 掃描輸出檔", problems)
    if proc_raw is not None:
        proc_lines = [ln for ln in proc_raw.splitlines() if ln.strip()]
        if proc_lines and proc_lines[0].split()[0].upper() == "PID":
            proc_lines = proc_lines[1:]
        if not proc_lines:
            problems.append("/proc 掃描輸出為空（沒有任何有效程序列）")
        else:
            bad_proc_rows = []
            live_proc_rows = 0
            for row in proc_lines:
                m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)(?:\s+(.*))?$", row)
                if not m or not F_PROC_STATE_RE.fullmatch(m.group(3)):
                    bad_proc_rows.append(row)
                    continue
                st = m.group(3)
                cmd = m.group(4) or ""
                if st == "Z":
                    zombie_hits.append(f"proc:{row.strip()}")
                else:
                    live_proc_rows += 1
                cleaned = _clean_acpx_state_path(cmd)
                if re.search(r"claude", cleaned, re.I):
                    claude_hits.append(f"proc:{row.strip()}")
                if re.search(r"acpx", cleaned, re.I):
                    acpx_hits.append(f"proc:{row.strip()}")
            if bad_proc_rows:
                problems.append(f"/proc 掃描含無效程序列：{bad_proc_rows[:3]}")
            if live_proc_rows < 1:
                problems.append("/proc 掃描沒有任何活體程序列")
            if proc_rc == 0 and not bad_proc_rows and live_proc_rows >= 1:
                proc_ok = True

    if claude_hits:
        problems.append(f"容器內仍殘留 claude 程序：{claude_hits[:5]}")
    if acpx_hits:
        problems.append(f"容器內仍殘留 acpx 程序：{acpx_hits[:5]}")
    if zombie_hits:
        problems.append(f"容器內存在 Z（殭屍）程序：{zombie_hits[:5]}")

    ok = not problems
    out = {
        "ok": ok,
        "valid": ok,
        "rpc_ok": rpc_ok,
        "close_ok": rpc_ok,
        "top_ok": top_ok,
        "proc_ok": proc_ok,
        "top_rc": top_rc,
        "proc_rc": proc_rc,
        "no_claude_procs": not claude_hits,
        "no_acpx_procs": not acpx_hits,
        "no_zombie_procs": not zombie_hits,
        "claude_hits": claude_hits,
        "acpx_hits": acpx_hits,
        "zombie_hits": zombie_hits,
        "problems": problems,
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0 if ok else 1


def _load_f_format_section(format_path, steps):
    fmt_steps = [s for s in steps if s.get("group") == "格式"]
    if not format_path.exists():
        failed_fmt = any(s.get("kind") == "gate" and not s.get("ok") for s in fmt_steps)
        return {
            "結果": "不通過" if failed_fmt else "未完成",
            "checks": {},
            "charset_len": None,
            "charset_sha256": None,
            "c7_hits": [],
            "reply_sha256": None,
            "q4_doc_sha256": None,
            "失敗項目": ["F2-format"] if failed_fmt else [],
            "步驟": fmt_steps,
        }
    try:
        d = json.loads(format_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {
            "結果": "不通過",
            "checks": {},
            "charset_len": None,
            "charset_sha256": None,
            "c7_hits": [],
            "reply_sha256": None,
            "q4_doc_sha256": None,
            "失敗項目": ["invalid-format-json"],
            "步驟": fmt_steps,
        }
    if not isinstance(d, dict) or d.get("schema") != "b2f-format-v1" or not isinstance(d.get("checks"), dict):
        return {
            "結果": "不通過",
            "checks": {},
            "charset_len": None,
            "charset_sha256": None,
            "c7_hits": [],
            "reply_sha256": None,
            "q4_doc_sha256": None,
            "失敗項目": ["invalid-format-schema"],
            "步驟": fmt_steps,
        }
    checks = d["checks"]
    failed_items = [k for k in ("C1", "C2", "C3", "C4", "C5", "C6", "C7")
                    if not (isinstance(checks.get(k), dict) and checks[k].get("pass") is True)]
    fmt_ok = (d.get("pass") is True) and not failed_items
    c7 = checks.get("C7") if isinstance(checks.get("C7"), dict) else {}
    return {
        "結果": "通過" if fmt_ok else "不通過",
        "checks": checks,
        "charset_len": c7.get("charset_len"),
        "charset_sha256": c7.get("charset_sha256"),
        "c7_hits": c7.get("hits", []),
        "reply_sha256": d.get("reply_sha256"),
        "q4_doc_sha256": d.get("q4_doc_sha256"),
        "失敗項目": failed_items,
        "步驟": fmt_steps,
    }


def _summary_f(work, orig, final, cleanup_failed, format_json, close_json):
    steps = read_jsonl(work / "steps.jsonl")
    cleanup = read_jsonl(work / "cleanup-report.jsonl")

    def group(name, required):
        mine = [s for s in steps if s.get("group") == name]
        gates = [s for s in mine if s.get("kind") == "gate"]
        done = {s["step"] for s in gates if s.get("ok")}
        failed = [s["step"] for s in gates if not s.get("ok")]
        missing = [r for r in required if r not in done and r not in failed]
        verdict = "通過" if not failed and not missing else ("不通過" if failed else "未完成")
        return {"結果": verdict, "失敗步驟": failed, "未執行步驟": missing, "步驟": mine}

    format_path = pathlib.Path(format_json) if format_json else (work / "evidence" / "F2-format.json")
    close_path = pathlib.Path(close_json) if close_json else (work / "evidence" / "F4-close-check.json")
    close_data = None
    close_check_ok = False
    if close_path.exists():
        try:
            cd = json.loads(close_path.read_text(encoding="utf-8"))
            if isinstance(cd, dict):
                close_data = cd
                close_check_ok = (cd.get("ok") is True and cd.get("valid") is True)
        except (OSError, ValueError):
            close_data = None
    f4_ok = any(s.get("step") == "F4" and s.get("kind") == "gate" and s.get("ok") is True for s in steps)
    f4_combined_ok = f4_ok and close_check_ok

    cleanup_steps = [c for c in cleanup if c.get("step") != "exit"]
    cleanup_bad = [c for c in cleanup_steps if not c.get("ok") and not str(c.get("detail", "")).startswith("non-blocking")]
    cleanup_fail_steps = [c["step"] for c in cleanup_bad]
    if not f4_combined_ok and "F4" not in cleanup_fail_steps:
        cleanup_fail_steps.append("F4")

    ev_f3 = work / "evidence" / "F3"
    ev_sec = group("證據保存", ["F3"])
    ev_sec["項目"] = {
        "export_trajectory": (ev_f3 / "m1-trajectory.result.txt").exists(),
        "claude_jsonl": (ev_f3 / "m3-claude-jsonl.result.txt").exists(),
        "process_tree": (ev_f3 / "process-tree.txt").is_file() and (ev_f3 / "process-tree.txt").stat().st_size > 0,
        "gateway_log": (ev_f3 / "gateway.log").is_file() and (ev_f3 / "gateway.log").stat().st_size > 0,
        "ollama_log": ((ev_f3 / "ollama.log").is_file() and (ev_f3 / "ollama.log").stat().st_size > 0)
        or ((work / "model-server.log").is_file() and (work / "model-server.log").stat().st_size > 0),
    }

    reply_file = work / "evidence" / "F2-ui" / "reply.txt"
    out = {
        "run": work.name,
        "階段": "F（正式任務）",
        "退出碼": {"原始": orig, "最終": final, "說明": "F 全程完成且各檢核通過時原始與最終退出碼應為 0"},
        "前置": group("前置", ["F-auth", "F0"]),
        "串接": group("串接", ["F1-ollama", "F1-container", "F2", "F3-reply"]),
        "格式": _load_f_format_section(format_path, steps),
        "證據保存": ev_sec,
        "清理": {
            "結果": "通過" if not cleanup_failed and not cleanup_bad and f4_combined_ok else "不通過",
            "F4_acp_close_回收通過": f4_combined_ok,
            "F4_close_check": close_data,
            "清理失敗旗標": cleanup_failed,
            "失敗步驟": cleanup_fail_steps,
            "步驟": cleanup_steps + [s for s in steps if s.get("group") == "清理"],
        },
        "授權": pick_json(work / "auth-result.json", ("batch_id", "seq", "max_runs", "auth_sha256")),
        "環境": pick_json(work / "env.json", ("env_id", "environment")),
    }
    verdicts = [out[k]["結果"] for k in ("前置", "串接", "格式", "證據保存", "清理")]
    all_pass = all(v == "通過" for v in verdicts) and orig == 0 and final == 0 and cleanup_failed == 0
    out["F 整體"] = "通過" if all_pass else "不通過"
    out["待使用者人工驗收"] = {
        "reply_path": str(reply_file) if reply_file.exists() else None,
        "note": "內容驗收重點 1–8（Q4_第一筆任務草稿.md 第 4 節）屬使用者人工判斷，不納入程式通過判定",
    }
    (work / "summary.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    print(f"=== B2 {out['階段']} {out['run']} ===")
    for k in ("前置", "串接", "格式", "證據保存", "清理"):
        extra = ""
        if out[k].get("失敗步驟"):
            extra += f"；失敗：{', '.join(out[k]['失敗步驟'])}"
        if out[k].get("失敗項目"):
            extra += f"；失敗項目：{', '.join(out[k]['失敗項目'])}"
        if out[k].get("未執行步驟"):
            extra += f"；未執行：{', '.join(out[k]['未執行步驟'])}"
        print(f"{k}：{out[k]['結果']}{extra}")
    print(f"授權：{json.dumps(out['授權'], ensure_ascii=False)}")
    print(f"環境：{out['環境']['env_id'] if isinstance(out['環境'], dict) else out['環境']}")
    print(f"退出碼：原始 {orig}、最終 {final}")
    print(f"F 整體：{out['F 整體']}")
    return 0


def summary(*raw_args):
    try:
        pos, opts = _parse_flags(list(raw_args), {"--stage", "--format-json", "--close-json"})
    except ValueError as e:
        print(f"summary 參數錯誤：{e}", file=sys.stderr)
        return 2
    if len(pos) != 5:
        print(__doc__, file=sys.stderr)
        return 2
    stage = opts.get("--stage", "R")
    if stage not in VALID_STAGES:
        print(f"summary：--stage 必須是 R 或 F，實際 {stage!r}", file=sys.stderr)
        return 2
    work, orig, final, cleanup_failed, reached_r5 = pos
    work = pathlib.Path(work)
    orig, final, cleanup_failed, reached_r5 = int(orig), int(final), int(cleanup_failed), int(reached_r5)
    if stage == "F":
        return _summary_f(work, orig, final, cleanup_failed, opts.get("--format-json"), opts.get("--close-json"))
    steps = read_jsonl(work / "steps.jsonl")
    cleanup = read_jsonl(work / "cleanup-report.jsonl")

    def group(name, required):
        mine = [s for s in steps if s["group"] == name]
        gates = [s for s in mine if s["kind"] == "gate"]
        done = {s["step"] for s in gates if s["ok"]}
        failed = [s["step"] for s in gates if not s["ok"]]
        missing = [r for r in required if r not in done and r not in failed]
        verdict = "通過" if not failed and not missing else ("不通過" if failed else "未完成")
        return {"結果": verdict, "失敗步驟": failed, "未執行步驟": missing, "步驟": mine}

    cleanup_steps = [c for c in cleanup if c["step"] != "exit"]
    cleanup_bad = [c for c in cleanup_steps if not c["ok"] and not c["detail"].startswith("non-blocking")]
    r5_ok = bool(reached_r5) and orig == R5_EXIT
    out = {
        "run": work.name,
        "階段": "R（失敗路徑演練）",
        "退出碼": {"原始": orig, "最終": final, "說明": f"R 全程完成時原始退出碼應為 {R5_EXIT}（R5 刻意失敗）"},
        "前置": group("前置", ["R-auth", "R0"]),
        "串接": group("串接", ["R1", "R2", "R3", "R4-reply"]),
        "格式": {"結果": "不適用", "說明": "R 階段只送合成短任務，不送 Q4 任務，不做 C1–C7 檢查"},
        "證據保存": group("證據保存", ["R4"]),
        "清理": {
            "結果": "通過" if not cleanup_failed and not cleanup_bad and r5_ok else "不通過",
            "R5 刻意失敗是否在 Ollama 與容器都運作中觸發": r5_ok,
            "清理失敗旗標": cleanup_failed,
            "失敗步驟": [c["step"] for c in cleanup_bad],
            "步驟": cleanup_steps + [s for s in steps if s["group"] == "清理"],
        },
        "授權": pick_json(work / "auth-result.json", ("batch_id", "seq", "max_runs", "auth_sha256")),
        "環境": pick_json(work / "env.json", ("env_id", "environment")),
    }
    verdicts = [out[k]["結果"] for k in ("前置", "串接", "證據保存", "清理")]
    out["R 整體"] = "通過（仍須交使用者審查，不會自動進入 F）" if all(v == "通過" for v in verdicts) else "不通過"
    (work / "summary.json").write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n")
    print(f"=== B2 {out['階段']} {out['run']} ===")
    for k in ("前置", "串接", "格式", "證據保存", "清理"):
        extra = ""
        if out[k].get("失敗步驟"):
            extra += f"；失敗：{', '.join(out[k]['失敗步驟'])}"
        if out[k].get("未執行步驟"):
            extra += f"；未執行：{', '.join(out[k]['未執行步驟'])}"
        print(f"{k}：{out[k]['結果']}{extra}")
    print(f"授權：{json.dumps(out['授權'], ensure_ascii=False)}")
    print(f"環境：{out['環境']['env_id'] if isinstance(out['環境'], dict) else out['環境']}")
    print(f"退出碼：原始 {orig}、最終 {final}")
    print(f"R 整體：{out['R 整體']}")
    return 0


def json_get(path, key):
    try:
        node = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 1
    for part in key.split("."):
        if not isinstance(node, dict) or part not in node:
            return 1
        node = node[part]
    if not (isinstance(node, str) or is_int(node)):
        return 1
    print(node)
    return 0


COMMANDS = {
    "make-config": (make_config, 3), "check-messages": (check_messages, 2), "check-doctor": (check_doctor, 2),
    "check-session-create": (check_session_create, 2),
    "find-acp-session": (find_acp_session, 1), "verify-tree": (verify_tree, 2),
    "auth-stage": (auth_stage, 1), "json-get": (json_get, 2),
}

FLEX_COMMANDS = {
    "extract-q4-task": extract_q4_task,
    "summary": summary,
    "check-turn": check_turn,
    "check-gateway-reply": check_gateway_reply,
    "check-f-close": check_f_close,
    "env-fingerprint": env_fingerprint,
    "auth-draft": auth_draft,
    "auth-check": auth_check,
    "auth-close": auth_close,
}

if __name__ == "__main__":
    args = sys.argv[1:]
    if args and args[0] == "mask" and len(args) >= 3:
        sys.exit(mask(*args[1:]))
    if args and args[0] == "scan-token" and len(args) >= 3:
        sys.exit(scan_token(*args[1:]))
    if args and args[0] == "check-evidence" and len(args) >= 3:
        sys.exit(check_evidence(*args[1:]))
    if args and args[0] in FLEX_COMMANDS:
        sys.exit(FLEX_COMMANDS[args[0]](*args[1:]))
    if not args or args[0] not in COMMANDS or len(args) - 1 != COMMANDS[args[0]][1]:
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    sys.exit(COMMANDS[args[0]][0](*args[1:]))
