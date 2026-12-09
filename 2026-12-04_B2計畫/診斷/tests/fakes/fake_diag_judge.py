#!/usr/bin/env python3
"""假 diag_judge.py：印出 EV 目錄內的檔案清單；FAKE_JUDGE_FAIL=1 時以 3 結束（測試 judge 失敗只記錄）。"""
import json, os, pathlib, sys
if os.environ.get("FAKE_JUDGE_FAIL"):
    print("fake judge failure", file=sys.stderr); sys.exit(3)
ev = pathlib.Path(sys.argv[1])
print(json.dumps({"fake": True, "scenario": sys.argv[2], "files": sorted(str(p.relative_to(ev)) for p in ev.rglob("*") if p.is_file())}, ensure_ascii=False))
