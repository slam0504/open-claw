#!/usr/bin/env python3
"""假的 Ollama（只給 b2離線測試 的完整入口情境用）。
serve：依 OLLAMA_HOST 監聽，提供 GET /api/version、GET /api/tags、POST /v1/messages，並在標準輸出印出與真實 Ollama 相同格式的 GIN 紀錄行。
--version：印出含版本的文字（版本取自 FAKE_OLLAMA_VERSION）。FAKE_OLLAMA_CLI_FORMAT=no-server 時改印真實 Ollama 在沒有服務執行時的兩行警告。指令列要含 ollama 與 serve（b2.sh 用它確認程序身分）。
"""
import datetime
import http.server
import json
import os
import re
import sys

VERSION = os.environ.get("FAKE_OLLAMA_VERSION", "0.40.18")
MODEL = os.environ.get("FAKE_OLLAMA_MODEL", "qwen3.6:35b-mlx")
Q4_MODE = os.environ.get("FAKE_OLLAMA_Q4_MODE", "")

Q4_VALID_REPLY = "\n".join([
    "## 需求摘要",
    "青禾設計行政組目前以紙本登記三間會議室，希望建立一套簡單的電腦會議室預約工具並查看每月使用率。",
    "",
    "## 功能需求",
    "- 同仁可在電腦查看三間會議室當週可用時段並直接點選預約，預約時須填寫會議主題與人數。",
    "- 希望能於開會前十五分鐘自動提醒預約人（偏好）。",
    "- 開會後十分鐘無人報到即自動釋出該時段給其他人。",
    "- 行政組可查看每月各間會議室的使用率，最好能匯出成試算表（偏好）。",
    "",
    "## 限制與條件",
    "- 預算不多，希望不要另外購買軟體授權（偏好）。",
    "- 下個月底前必須先提供行政組試用。",
    "- 每週一早上大會議室固定保留給主管會議使用，不得被其他人訂走。",
    "",
    "## 待釐清問題",
    "- 會議開始後的報到方式要如何設計與執行？",
    "- 這套預約工具是否需要支援手機使用？",
])


def reply_for(text):
    if "你是需求整理助理" in text and "青禾設計" in text:
        if Q4_MODE == "c7_fail":
            return Q4_VALID_REPLY.replace("會議室", "会议室", 1)
        return Q4_VALID_REPLY
    lines = [s.strip() for s in text.split("\n")[1:] if s.strip()]
    m = re.search(r"B2R-[0-9A-Za-z-]+", text)
    if not lines:
        return "收到：" + text.strip()[:30]
    return "\n".join(f"- {s}" for s in lines) + "\n\n" + (m.group(0) if m else "")


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def gin(self, code, dur=0.5):
        now = datetime.datetime.now().strftime("%Y/%m/%d - %H:%M:%S")
        print(f'[GIN] {now} | {code} | {dur:6.1f}s | {"127.0.0.1":>15} | {self.command:<8} "{self.path}"', flush=True)

    def send(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path == "/api/version":
            self.send({"version": VERSION})
        elif self.path == "/api/tags":
            self.send({"models": [{"name": MODEL, "model": MODEL}]})
        else:
            self.send_response(404)
            self.end_headers()
        self.gin(200)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        if not self.path.startswith("/v1/messages"):
            self.send_response(404)
            self.end_headers()
            return self.gin(404)
        c = body["messages"][-1]["content"]
        text = c if isinstance(c, str) else "".join(b.get("text", "") for b in c)
        self.send({"id": "msg_fake", "type": "message", "role": "assistant", "model": body.get("model", MODEL),
                   "content": [{"type": "text", "text": reply_for(text)}], "stop_reason": "end_turn",
                   "usage": {"input_tokens": 1, "output_tokens": 1}})
        self.gin(200, 2.0)


if __name__ == "__main__":
    if "--version" in sys.argv:
        if os.environ.get("FAKE_OLLAMA_CLI_FORMAT") == "no-server":   # 真實 Ollama 在沒有服務執行時印的兩行（2026-12-06 實機觀察）
            print(f"Warning: could not connect to a running Ollama instance\nWarning: client version is {VERSION}")
        else:
            print(f"ollama version is {VERSION}")
    elif "serve" in sys.argv:
        host, _, port = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434").partition(":")
        http.server.ThreadingHTTPServer((host, int(port)), H).serve_forever()
    else:
        sys.exit(2)
