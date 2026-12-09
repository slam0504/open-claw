#!/usr/bin/env python3
"""Unit and integration tests for F階段/b2_f4_close.mjs (Control UI webchat /acp close).

Sandbox-safe syntax and CLI argument validation tests always run (including under
`python3 -I -B -m unittest discover -s 2026-12-04_B2計畫/F階段/tests -v`).

Pass `--chrome` (or `--chrome <path>`, or set B2_F4_TEST_CHROME=1) outside the sandbox
to run full real headless Chrome + fake_gateway.mjs integration tests:
  - normal `/acp close` with preloaded history -> exit 0, Closed ACP session, acp_closed written
  - `--mode close-deny` -> fast-fail exit 43 (operator.admin), acp_closed not written
  - `--mode close-silent` -> timeout exit 43, acp_closed not written
  - `--mode leak-token` -> exit 47, token_checks.leak_found=true, no page.png, zero raw token
  - zero leftover Chrome processes after every case

Usage:
  python3 -I -B 2026-12-04_B2計畫/F階段/tests/test_f4_close.py -v
  python3 -I -B 2026-12-04_B2計畫/F階段/tests/test_f4_close.py --chrome -v
"""
import argparse
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
F_DIR = HERE.parent
PLAN_DIR = F_DIR.parent
ROOT_DIR = PLAN_DIR.parent
DRIVER_PATH = F_DIR / "b2_f4_close.mjs"
FAKE_GW_PATH = PLAN_DIR / "ui-driver" / "fake-ui" / "fake_gateway.mjs"
TOOLS_PATH = PLAN_DIR / "b2_tools.py"

NODE_BIN = "/opt/homebrew/bin/node"
DEFAULT_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

CHROME_ENABLED = bool(os.environ.get("B2_F4_TEST_CHROME")) or any(
    a == "--chrome" or a.startswith("--chrome=") for a in sys.argv[1:]
)
CHROME_PATH = os.environ.get("B2_F4_TEST_CHROME_PATH", DEFAULT_CHROME)


def _clean_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run_driver(*args: str, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(
        [NODE_BIN, str(DRIVER_PATH), *args],
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=timeout,
    )


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _ps_rows() -> list[tuple[int, int, str, str]]:
    out = subprocess.run(
        ["/bin/ps", "-axww", "-o", "pid=,pgid=,stat=,command="],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    rows = []
    for line in out.splitlines():
        m = re.match(r"^\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)$", line)
        if m:
            rows.append((int(m.group(1)), int(m.group(2)), m.group(3), m.group(4)))
    return rows


def _leftover_chrome_pids(profile_dir: pathlib.Path, browser_json: pathlib.Path | None = None) -> list[int]:
    needle = f"--user-data-dir={profile_dir.resolve()}"
    pgid = None
    if browser_json and browser_json.is_file():
        try:
            b = json.loads(browser_json.read_text(encoding="utf-8"))
            if isinstance(b.get("pgid"), int) and b["pgid"] > 1:
                pgid = b["pgid"]
        except (OSError, ValueError):
            pass
    hits = []
    for pid, pg, st, cmd in _ps_rows():
        if pid == os.getpid() or st.startswith("Z"):
            continue
        if needle in cmd or (pgid is not None and pg == pgid):
            hits.append(pid)
    return hits


def _http_post_json(url: str, payload: dict, timeout: float = 5.0) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"content-type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def _wait_gateway_ready(port: int, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.0) as resp:
                if resp.status == 200:
                    return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.1)
    raise RuntimeError(f"fake_gateway did not become ready on port {port}")


class TestF4CloseUnit(unittest.TestCase):
    """Sandbox-safe syntax and CLI argument validation tests."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="b2-f4-unit-"))
        self.token = "tok-f4-unit-0123456789abcdef0123456789abcdef"
        self.token_file = self.tmp / "token"
        self.token_file.write_text(self.token + "\n", encoding="utf-8")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _valid_base_args(self, tag: str) -> tuple[list[str], pathlib.Path, pathlib.Path]:
        out_dir = self.tmp / f"out-{tag}"
        out_dir.mkdir()
        prof_dir = self.tmp / f"prof-{tag}"
        args = [
            "--base-url", "http://127.0.0.1:18960",
            "--token-file", str(self.token_file),
            "--out-dir", str(out_dir),
            "--profile-dir", str(prof_dir),
            "--chrome", DEFAULT_CHROME,
        ]
        return args, out_dir, prof_dir

    def test_script_exists_executable_and_node_syntax_valid(self):
        self.assertTrue(DRIVER_PATH.is_file(), f"找不到 {DRIVER_PATH}")
        self.assertTrue(bool(DRIVER_PATH.stat().st_mode & stat.S_IXUSR), "b2_f4_close.mjs 必須具備可執行權限")
        proc = subprocess.run([NODE_BIN, "--check", str(DRIVER_PATH)], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, f"node --check 失敗：{proc.stderr}")

    def test_missing_or_unknown_flags_exit_64(self):
        for case_name, argv in (
            ("no_args", []),
            ("unknown_flag", ["--bogus", "1"]),
            ("missing_value", ["--base-url"]),
            ("missing_chrome", ["--base-url", "http://127.0.0.1:18960", "--token-file", str(self.token_file), "--out-dir", str(self.tmp), "--profile-dir", str(self.tmp / "p")]),
        ):
            with self.subTest(case=case_name):
                p = _run_driver(*argv)
                self.assertEqual(p.returncode, 64, p.stdout + p.stderr)

    def test_out_dir_must_exist_and_be_empty(self):
        with self.subTest(case="out_dir_nonexistent"):
            p = _run_driver(
                "--base-url", "http://127.0.0.1:18960",
                "--token-file", str(self.token_file),
                "--out-dir", str(self.tmp / "no-such-out"),
                "--profile-dir", str(self.tmp / "p1"),
                "--chrome", DEFAULT_CHROME,
            )
            self.assertEqual(p.returncode, 64)

        with self.subTest(case="out_dir_not_empty"):
            nonempty = self.tmp / "nonempty"
            nonempty.mkdir()
            (nonempty / "existing.txt").write_text("hi", encoding="utf-8")
            p = _run_driver(
                "--base-url", "http://127.0.0.1:18960",
                "--token-file", str(self.token_file),
                "--out-dir", str(nonempty),
                "--profile-dir", str(self.tmp / "p2"),
                "--chrome", DEFAULT_CHROME,
            )
            self.assertEqual(p.returncode, 64)
            self.assertFalse((nonempty / "result.json").exists())

    def test_invalid_token_url_profile_timeouts_exit_64_and_write_result(self):
        empty_tok = self.tmp / "empty.tok"
        empty_tok.write_text("  \n", encoding="utf-8")

        existing_prof = self.tmp / "existing-prof"
        existing_prof.mkdir()

        cases = [
            ("empty_token", "--token-file", str(empty_tok)),
            ("missing_token", "--token-file", str(self.tmp / "missing.tok")),
            ("bad_url", "--base-url", "not-a-url"),
            ("url_with_hash", "--base-url", "http://127.0.0.1:18960/#frag"),
            ("url_with_creds", "--base-url", "http://user:pass@127.0.0.1:18960"),
            ("url_with_token", "--base-url", f"http://127.0.0.1:18960/?t={self.token}"),
            ("profile_exists", "--profile-dir", str(existing_prof)),
            ("profile_missing_parent", "--profile-dir", str(self.tmp / "no-parent" / "prof")),
            ("profile_with_space", "--profile-dir", str(self.tmp / "bad prof")),
            ("profile_non_ascii", "--profile-dir", str(self.tmp / "中文資料夾")),
            ("bad_t_close_zero", "--t-close", "0"),
            ("bad_t_connect_neg", "--t-connect", "-5"),
            ("bad_t_save_nan", "--t-save", "abc"),
        ]
        for tag, flag, val in cases:
            with self.subTest(case=tag):
                args, out_dir, _ = self._valid_base_args(tag)
                if flag in args:
                    args[args.index(flag) + 1] = val
                else:
                    args.extend([flag, val])
                p = _run_driver(*args)
                self.assertEqual(p.returncode, 64, f"tag={tag} stdout={p.stdout} stderr={p.stderr}")
                self.assertNotIn(self.token, p.stdout + p.stderr)
                if not flag.startswith("--t-"):
                    rj = out_dir / "result.json"
                    self.assertTrue(rj.is_file(), f"tag={tag} should write result.json")
                    data = json.loads(rj.read_text(encoding="utf-8"))
                    self.assertEqual(data.get("schema"), "b2f-close-v1")
                    self.assertEqual(data.get("exit_code"), 64)
                    self.assertIs(data.get("ok"), False)
                    self.assertIs(data.get("closed_confirmed"), False)
                    self.assertNotIn(self.token, rj.read_text(encoding="utf-8"))


@unittest.skipUnless(CHROME_ENABLED, "傳入 --chrome 或設定 B2_F4_TEST_CHROME=1 以執行真實無頭 Chrome 整合測試")
class TestF4CloseChromeIntegration(unittest.TestCase):
    """Real headless Chrome + fake_gateway.mjs integration tests (run outside sandbox)."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="b2-f4-chrome-"))
        self.token = "tok-f4-chrome-0123456789abcdef0123456789abcdef"
        self.token_file = self.tmp / "token"
        self.token_file.write_text(self.token + "\n", encoding="utf-8")
        self._gw_procs: list[subprocess.Popen] = []

    def tearDown(self):
        for p in self._gw_procs:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    try:
                        p.kill()
                    except OSError:
                        pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start_gw(self, name: str, mode: str = "") -> tuple[int, pathlib.Path]:
        port = _free_port()
        state_dir = self.tmp / f"gw-state-{name}"
        state_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            NODE_BIN,
            str(FAKE_GW_PATH),
            "--port", str(port),
            "--token-file", str(self.token_file),
            "--state-dir", str(state_dir),
        ]
        if mode:
            cmd.extend(["--mode", mode])
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=_clean_env())
        self._gw_procs.append(proc)
        _wait_gateway_ready(port)
        return port, state_dir

    def _run_case(self, tag: str, port: int, *, t_close: int = 20) -> tuple[subprocess.CompletedProcess, pathlib.Path, pathlib.Path, list[int]]:
        out_dir = self.tmp / f"out-{tag}"
        out_dir.mkdir()
        prof_dir = self.tmp / f"prof-{tag}"
        pre_cleanup_leftovers: list[int] = []
        try:
            proc = _run_driver(
                "--base-url", f"http://127.0.0.1:{port}",
                "--token-file", str(self.token_file),
                "--out-dir", str(out_dir),
                "--profile-dir", str(prof_dir),
                "--chrome", CHROME_PATH,
                "--t-connect", "30",
                "--t-close", str(t_close),
                "--t-save", "20",
                timeout=90,
            )
            pre_cleanup_leftovers = _leftover_chrome_pids(prof_dir, out_dir / "browser.json")
            return proc, out_dir, prof_dir, pre_cleanup_leftovers
        finally:
            left = _leftover_chrome_pids(prof_dir, out_dir / "browser.json")
            for pid in left:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

    def test_normal_close_with_preloaded_history_succeeds(self):
        port, state_dir = self._start_gw("normal")
        # 預載歷史中已有一則舊的 /acp close 與舊回覆，驗證 knownCount + afterUser 關聯正確
        _http_post_json(f"http://127.0.0.1:{port}/__test/preload", {"role": "user", "text": "/acp close"})
        _http_post_json(
            f"http://127.0.0.1:{port}/__test/preload",
            {"role": "assistant", "text": "old error: No active ACP session"},
        )

        proc, out_dir, prof_dir, pre_leftovers = self._run_case("normal", port)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(pre_leftovers, [], f"安全網清理前仍有殘留 Chrome PID：{pre_leftovers}")
        self.assertEqual(_leftover_chrome_pids(prof_dir, out_dir / "browser.json"), [])

        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(res["schema"], "b2f-close-v1")
        self.assertIs(res["ok"], True)
        self.assertEqual(res["exit_code"], 0)
        self.assertIs(res["closed_confirmed"], True)
        self.assertIn("Closed ACP session", res["reply_text"])
        self.assertIsNotNone(res["session_key"])
        self.assertEqual(res["close"]["known_count"], 1)
        self.assertIs(res["token_checks"]["leak_found"], False)
        self.assertIs(res["browser"]["closed_confirmed"], True)
        self.assertEqual(res["browser"]["leftover_pids"], [])
        self.assertTrue((state_dir / "acp_closed").is_file())
        for fn in ("browser.json", "result.json", "reply.txt", "page.aria.yml", "chat-log.html", "page.png", "driver.log"):
            self.assertTrue((out_dir / fn).is_file(), f"缺少 {fn}")

        # scan-token 確認零外洩
        scan = subprocess.run(
            [sys.executable, "-I", "-B", str(TOOLS_PATH), "scan-token", str(self.token_file), str(out_dir)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(scan.returncode, 0, scan.stdout + scan.stderr)

    def test_close_deny_fast_fails_with_exit_43(self):
        port, state_dir = self._start_gw("deny", mode="close-deny")
        t0 = time.monotonic()
        proc, out_dir, prof_dir, pre_leftovers = self._run_case("deny", port, t_close=30)
        elapsed = time.monotonic() - t0

        self.assertEqual(proc.returncode, 43, proc.stdout + proc.stderr)
        self.assertLess(elapsed, 20.0, f"close-deny 應立刻失敗而不是乾等 30 秒逾時（耗時 {elapsed:.1f}s）")
        self.assertEqual(pre_leftovers, [], f"安全網清理前仍有殘留 Chrome PID：{pre_leftovers}")
        self.assertEqual(_leftover_chrome_pids(prof_dir, out_dir / "browser.json"), [])
        self.assertFalse((state_dir / "acp_closed").exists())

        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["exit_code"], 43)
        self.assertIs(res["closed_confirmed"], False)
        self.assertIn("operator.admin", str(res.get("reply_text") or ""))
        self.assertIs(res["browser"]["closed_confirmed"], True)
        self.assertEqual(res["browser"]["leftover_pids"], [])

    def test_close_silent_times_out_with_exit_43(self):
        port, state_dir = self._start_gw("silent", mode="close-silent")
        proc, out_dir, prof_dir, pre_leftovers = self._run_case("silent", port, t_close=5)

        self.assertEqual(proc.returncode, 43, proc.stdout + proc.stderr)
        self.assertEqual(pre_leftovers, [], f"安全網清理前仍有殘留 Chrome PID：{pre_leftovers}")
        self.assertEqual(_leftover_chrome_pids(prof_dir, out_dir / "browser.json"), [])
        self.assertFalse((state_dir / "acp_closed").exists())

        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["exit_code"], 43)
        self.assertIs(res["closed_confirmed"], False)
        self.assertIs(res["browser"]["closed_confirmed"], True)
        self.assertEqual(res["browser"]["leftover_pids"], [])

    def test_token_leak_returns_exit_47_and_blocks_screenshot(self):
        port, _state_dir = self._start_gw("leak", mode="leak-token")
        proc, out_dir, prof_dir, pre_leftovers = self._run_case("leak", port, t_close=20)

        self.assertEqual(proc.returncode, 47, proc.stdout + proc.stderr)
        self.assertEqual(pre_leftovers, [], f"安全網清理前仍有殘留 Chrome PID：{pre_leftovers}")
        self.assertEqual(_leftover_chrome_pids(prof_dir, out_dir / "browser.json"), [])
        self.assertFalse((out_dir / "page.png").exists(), "偵測到 token 外洩時不可保存 page.png")

        res = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        self.assertIs(res["ok"], False)
        self.assertEqual(res["exit_code"], 47)
        self.assertIs(res["token_checks"]["leak_found"], True)
        self.assertIs(res["browser"]["closed_confirmed"], True)
        self.assertEqual(res["browser"]["leftover_pids"], [])

        # 輸出目錄與 stdout/stderr 都不得含明文 token
        self.assertNotIn(self.token, proc.stdout + proc.stderr)
        scan = subprocess.run(
            [sys.executable, "-I", "-B", str(TOOLS_PATH), "scan-token", str(self.token_file), str(out_dir)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(scan.returncode, 0, scan.stdout + scan.stderr)


def _cli_main() -> None:
    global CHROME_ENABLED, CHROME_PATH
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--chrome", nargs="?", const=DEFAULT_CHROME, default=None)
    known, rest = parser.parse_known_args(sys.argv[1:])
    if known.chrome is not None:
        CHROME_ENABLED = True
        CHROME_PATH = known.chrome
    unittest.main(argv=[sys.argv[0], *rest])


if __name__ == "__main__":
    _cli_main()
