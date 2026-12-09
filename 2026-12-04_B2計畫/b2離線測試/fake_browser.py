#!/usr/bin/env python3
"""假瀏覽器程序（只給 b2離線測試 用）：指令列帶 --user-data-dir=<資料目錄> 的長時間睡眠程序，自成一個程序群組（用 process_group，不用 setsid：不同 session 的成員無法 setpgid 加入該群組）。
用法：fake_browser.py <資料目錄> [沒有資料目錄參數的同群組成員數] [ignoreterm]
   第三個參數 ignoreterm：同群組成員忽略 TERM（要靠 KILL 才會結束）；主程序不受影響。
印出一行：主程序 pid、pgid、其餘成員 pid。主程序與成員都在本程式結束後繼續存在（由呼叫端或清理終止）。
（zsh -c 'sleep N' 會直接 exec 成 sleep 而失去參數，所以用 python3 -c。）
"""
import os
import subprocess
import sys

prof, helpers = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 0
ignore_term = len(sys.argv) > 3 and sys.argv[3] == "ignoreterm"
code = "import time;time.sleep(600)"
helper_code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(600)" if ignore_term else code
kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
main = subprocess.Popen([sys.executable, "-c", code, "--user-data-dir=" + prof], process_group=0, **kw)
pids = []
for _ in range(helpers):
    h = subprocess.Popen([sys.executable, "-c", helper_code, "--type=renderer"], process_group=main.pid, **kw)
    pids.append(h.pid)
print(main.pid, os.getpgid(main.pid), *pids)
