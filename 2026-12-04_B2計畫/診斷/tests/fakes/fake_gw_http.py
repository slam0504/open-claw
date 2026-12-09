#!/usr/bin/env python3
"""假 Control UI：在指定連接埠對任何 GET 回 200（fake_docker_diag.zsh 的 start 啟動）。"""
import http.server, sys
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200); self.send_header("content-length", "2"); self.end_headers(); self.wfile.write(b"ok")
http.server.ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
