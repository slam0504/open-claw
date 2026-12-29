#!/usr/bin/env python3
"""Unit tests for check_clean_env.py (BDD -> TDD).

Runs check_clean_env.py as a subprocess using Python -I with PYTHONDONTWRITEBYTECODE=1
and verifies both pass and fail paths across all five subcommands:
  approval, preflight, clean, snapshot-protected, protected.

Usage:
  PYTHONDONTWRITEBYTECODE=1 /opt/homebrew/bin/python3 -I 2026-12-04_B2計畫/驗收/tests/test_check_clean_env.py
"""
import datetime
import hashlib
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
ACCEPT_DIR = HERE.parent
PLAN_DIR = ACCEPT_DIR.parent
REPO_ROOT = PLAN_DIR.parent
SCRIPT_PATH = ACCEPT_DIR / "check_clean_env.py"

EXPECTED_IMAGE = "sha256:dd75e85458cd582fedf4f4adee03c9fab86e5024e36c5cc57085725867ab7442"
EXPECTED_BATCH03_SHA = "9186a358bded624374d9cee3ba16cb01c283df9c2646ac09d1c1c01acf8ec2a8"
REAL_BATCH03_LEDGER = REPO_ROOT / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-03" / "ledger.jsonl"
SYNTHETIC_LEDGER = HERE / "fixtures" / "synthetic_ledger.jsonl"

REQUIRED_APPROVAL_FILES = [
    "診斷/b2_diag.sh",
    "診斷/b2_diag_probe.mjs",
    "診斷/sqlite_query.mjs",
    "診斷/diag_judge.py",
    "b2_tools.py",
    "清理保護最小測試/b2_cleanup_lib.zsh",
]

PROTECTED_RUNS = [
    "R-20261205-030648",
    "R-20261206-215243",
    "R-20261207-091045",
    "R-20261207-091326",
]

SAMPLE_ENV = {
    "node": "v26.14.0",
    "chrome": "144.0.7559.133",
    "playwright_core": "1.52.0",
    "playwright_core_tree_sha256": "a" * 64,
    "image": EXPECTED_IMAGE,
    "model": "qwen3.6:35b-mlx",
    "model_manifest_sha256": "b" * 64,
    "ollama": "0.40.18",
}

SAMPLE_CONTAINER_ID = "1" * 64
ALT_CONTAINER_ID = "2" * 64


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_cli(*args: str):
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-I", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    data = None
    if proc.stdout.strip():
        data = json.loads(proc.stdout)
    return proc.returncode, data, proc.stderr


def make_clean_state(root="/fake/open-claw"):
    return {
        "root": root,
        "ollama_version_output": "Warning: could not connect to a running Ollama instance\nWarning: client version is 0.40.21\n",
        "ollama_version_rc": 0,
        "procs": [],
        "procs_error": None,
        "ps_lines": [
            "100 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/fake/home/Library/Application Support/Google/Chrome",
            "200 /usr/sbin/syslogd",
        ],
        "ps_error": None,
        "listening_ports": {"11439": [], "18960": []},
        "ports_error": {},
        "docker_image_id": EXPECTED_IMAGE,
        "docker_image_error": None,
        "docker_containers": ["flamboyant_cerf"],
        "docker_containers_error": None,
        "memory_pressure_output": "The system has 34359738368 (2097152 pages with a page size of 16384).\nSystem-wide memory free percentage: 48%\n",
        "memory_pressure_rc": 0,
    }


class TestApprovalSubcommand(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.plan_dir = self.tmp / "plan"
        self.plan_dir.mkdir()
        self.file_hashes = {}
        for idx, rel in enumerate(REQUIRED_APPROVAL_FILES):
            p = self.plan_dir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            content = f"content-{idx}-{rel}\n".encode("utf-8")
            p.write_bytes(content)
            self.file_hashes[rel] = sha256_bytes(content)

        self.env_json = self.tmp / "env.json"
        self.env_json.write_text(
            json.dumps({"files": {}, "environment": SAMPLE_ENV, "env_id": "0" * 16}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.t0 = datetime.datetime(2026, 12, 8, 12, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))

    def write_approval(self, obj, name="approval.json"):
        p = self.tmp / name
        if isinstance(obj, str):
            p.write_text(obj, encoding="utf-8")
        else:
            p.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def valid_approval_dict(self, hours=48):
        return {
            "schema": "b2diag-approval-v1",
            "valid_from": self.t0.isoformat(),
            "valid_until": (self.t0 + datetime.timedelta(hours=hours)).isoformat(),
            "files": [{"path": rel, "sha256": self.file_hashes[rel]} for rel in REQUIRED_APPROVAL_FILES],
            "environment": dict(SAMPLE_ENV),
        }

    def run_approval(self, appr_path, now_dt=None, env_json=None):
        now_str = (now_dt or (self.t0 + datetime.timedelta(hours=1))).isoformat()
        env_arg = str(env_json if env_json is not None else self.env_json)
        return run_cli(
            "approval",
            str(appr_path),
            "--plan-dir",
            str(self.plan_dir),
            "--env-json",
            env_arg,
            "--now",
            now_str,
        )

    def test_valid_approval_48h_passes(self):
        appr = self.write_approval(self.valid_approval_dict(48))
        rc, data, stderr = self.run_approval(appr)
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])
        self.assertTrue(all(data["checks"].values()))
        self.assertAlmostEqual(data["duration_hours"], 48.0, places=4)

    def test_valid_approval_exact_47h_and_boundary_times_pass(self):
        d = self.valid_approval_dict(47)
        d["valid_from"] = "2026-12-08T04:00:00Z"
        d["valid_until"] = "2026-12-10T03:00:00Z"
        appr = self.write_approval(d)
        for boundary in ("2026-12-08T04:00:00Z", "2026-12-10T03:00:00Z"):
            rc, data, _ = run_cli(
                "approval",
                str(appr),
                "--plan-dir",
                str(self.plan_dir),
                "--env-json",
                str(self.env_json),
                "--now",
                boundary,
            )
            self.assertEqual(rc, 0, f"boundary={boundary} data={data}")
            self.assertTrue(data["ok"])

    def test_missing_or_invalid_json_fails(self):
        rc, data, _ = self.run_approval(self.tmp / "nonexistent.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertTrue(data["problems"])

        bad = self.write_approval("{not json", "bad.json")
        rc, data, _ = self.run_approval(bad)
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        arr = self.write_approval("[]", "arr.json")
        rc, data, _ = self.run_approval(arr)
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

    def test_wrong_schema_fails(self):
        d = self.valid_approval_dict()
        d["schema"] = "b2diag-approval-v2"
        appr = self.write_approval(d)
        rc, data, _ = self.run_approval(appr)
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["schema"])

    def test_missing_timezone_fails(self):
        d = self.valid_approval_dict()
        d["valid_from"] = "2026-12-08T12:00:00"
        appr = self.write_approval(d)
        rc, data, _ = self.run_approval(appr)
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])

    def test_duration_under_47h_fails(self):
        d = self.valid_approval_dict()
        d["valid_until"] = (self.t0 + datetime.timedelta(hours=47) - datetime.timedelta(seconds=1)).isoformat()
        appr = self.write_approval(d)
        rc, data, _ = self.run_approval(appr)
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])

        # Reversed window
        d2 = self.valid_approval_dict()
        d2["valid_until"] = (self.t0 - datetime.timedelta(hours=1)).isoformat()
        appr2 = self.write_approval(d2, "rev.json")
        rc, data, _ = self.run_approval(appr2)
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])

    def test_valid_approval_exact_49h_passes(self):
        appr = self.write_approval(self.valid_approval_dict(49), "valid_49h.json")
        rc, data, stderr = self.run_approval(appr)
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])
        self.assertTrue(data["checks"]["validity_window"])
        self.assertAlmostEqual(data["duration_hours"], 49.0, places=4)

    def test_duration_over_49h_fails(self):
        # 49h + 1s exceeds upper bound
        d = self.valid_approval_dict()
        d["valid_until"] = (self.t0 + datetime.timedelta(hours=49, seconds=1)).isoformat()
        appr = self.write_approval(d, "over_49h_1s.json")
        rc, data, _ = self.run_approval(appr)
        self.assertEqual(rc, 1, f"data={data}")
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])
        self.assertTrue(any("49" in p for p in data["problems"]), f"problems={data['problems']}")

        # 720h (30 days) exceeds upper bound
        d2 = self.valid_approval_dict(720)
        appr2 = self.write_approval(d2, "over_720h.json")
        rc, data, _ = self.run_approval(appr2)
        self.assertEqual(rc, 1, f"data={data}")
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])
        self.assertTrue(any("49" in p for p in data["problems"]), f"problems={data['problems']}")

    def test_not_yet_effective_and_expired_fail(self):
        appr = self.write_approval(self.valid_approval_dict(48))
        rc, data, _ = self.run_approval(appr, now_dt=self.t0 - datetime.timedelta(seconds=1))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])

        rc, data, _ = self.run_approval(appr, now_dt=self.t0 + datetime.timedelta(hours=48, seconds=1))
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])

    def test_missing_extra_duplicate_file_entries_fail(self):
        # Missing one required file
        d = self.valid_approval_dict()
        d["files"] = d["files"][:-1]
        rc, data, _ = self.run_approval(self.write_approval(d, "miss.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["files"])

        # Extra file not in the 6
        d2 = self.valid_approval_dict()
        d2["files"].append({"path": "b2.sh", "sha256": "c" * 64})
        rc, data, _ = self.run_approval(self.write_approval(d2, "extra.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["files"])

        # Duplicate file entry
        d3 = self.valid_approval_dict()
        d3["files"].append(dict(d3["files"][0]))
        rc, data, _ = self.run_approval(self.write_approval(d3, "dup.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["files"])

    def test_missing_file_on_disk_and_sha_mismatch_fail(self):
        appr = self.write_approval(self.valid_approval_dict())
        # Modify one file -> SHA mismatch
        target = self.plan_dir / "診斷/diag_judge.py"
        orig = target.read_bytes()
        target.write_bytes(orig + b"# modified\n")
        rc, data, _ = self.run_approval(appr)
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["files"])

        # Delete file -> missing on disk
        target.unlink()
        rc, data, _ = self.run_approval(appr)
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["files"])

    def test_environment_mismatch_missing_key_extra_key_fail(self):
        # Value mismatch
        d = self.valid_approval_dict()
        d["environment"]["node"] = "v20.0.0"
        rc, data, _ = self.run_approval(self.write_approval(d, "env_val.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["environment"])

        # Missing key
        d2 = self.valid_approval_dict()
        del d2["environment"]["ollama"]
        rc, data, _ = self.run_approval(self.write_approval(d2, "env_miss.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["environment"])

        # Extra key
        d3 = self.valid_approval_dict()
        d3["environment"]["unexpected_key"] = "foo"
        rc, data, _ = self.run_approval(self.write_approval(d3, "env_extra.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["environment"])

        # Missing environment field
        d4 = self.valid_approval_dict()
        del d4["environment"]
        rc, data, _ = self.run_approval(self.write_approval(d4, "env_none.json"))
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["environment"])

        # Bad env-json
        bad_env = self.tmp / "bad_env.json"
        bad_env.write_text('{"files": {}}', encoding="utf-8")
        appr_ok = self.write_approval(self.valid_approval_dict(), "ok_env.json")
        rc, data, _ = self.run_approval(appr_ok, env_json=bad_env)
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["environment"])

        # Live env-fingerprint failure when --env-json omitted on fake plan_dir (no real b2_tools.py)
        rc, data, _ = run_cli(
            "approval",
            str(appr_ok),
            "--plan-dir",
            str(self.plan_dir),
            "--now",
            (self.t0 + datetime.timedelta(hours=1)).isoformat(),
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["environment"])

    def test_invalid_now_flag_fails(self):
        appr = self.write_approval(self.valid_approval_dict(48))
        rc, data, _ = run_cli(
            "approval",
            str(appr),
            "--plan-dir",
            str(self.plan_dir),
            "--env-json",
            str(self.env_json),
            "--now",
            "2026-12-08T13:00:00",
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["validity_window"])


class TestPreflightSubcommand(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)

    def run_preflight(self, state, name="state.json"):
        p = self.tmp / name
        p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return run_cli("preflight", "--state-json", str(p))

    def test_preflight_pass_nominal_and_exact_thresholds(self):
        rc, data, stderr = self.run_preflight(make_clean_state())
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])
        self.assertTrue(all(data["checks"].values()))

        # Exact thresholds: ollama 0.40.18, memory 20%, sole protected container flamboyant_cerf
        st = make_clean_state()
        st["ollama_version_output"] = "ollama version is 0.40.18\n"
        st["memory_pressure_output"] = "System-wide memory free percentage: 20%\n"
        st["docker_containers"] = ["flamboyant_cerf"]
        rc, data, _ = self.run_preflight(st, "exact.json")
        self.assertEqual(rc, 0, f"data={data}")
        self.assertTrue(data["ok"])

    def test_preflight_ollama_version_too_low_fails(self):
        for ver in ("0.40.17", "0.39.99"):
            st = make_clean_state()
            st["ollama_version_output"] = f"ollama version is {ver}\n"
            rc, data, _ = self.run_preflight(st, f"ver_{ver}.json")
            self.assertEqual(rc, 1)
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"]["ollama_version"])

    def test_preflight_ollama_version_bad_format_or_rc_fails(self):
        for label, out, vrc in [
            ("rc_suffix", "ollama version is 0.40.18-rc1\n", 0),
            ("two_versions", "client version is 0.40.18 server version is 0.40.21\n", 0),
            ("nonzero_rc", "ollama version is 0.40.21\n", 1),
            ("empty", "", 0),
        ]:
            st = make_clean_state()
            st["ollama_version_output"] = out
            st["ollama_version_rc"] = vrc
            rc, data, _ = self.run_preflight(st, f"ver_{label}.json")
            self.assertEqual(rc, 1, f"label={label} data={data}")
            self.assertFalse(data["checks"]["ollama_version"])

    def test_preflight_ollama_or_mlx_proc_present_fails(self):
        for proc in [
            "1311 /Applications/Ollama.app/Contents/Resources/ollama serve",
            "4444 /opt/homebrew/bin/llama-server --port 11439",
            "5555 python3 -m mlx_lm.server",
        ]:
            st = make_clean_state()
            st["procs"] = [proc]
            rc, data, _ = self.run_preflight(st)
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["no_model_procs"])

        st_err = make_clean_state()
        st_err["procs_error"] = "pgrep failed"
        rc, data, _ = self.run_preflight(st_err, "perr.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["no_model_procs"])

    def test_preflight_stale_chrome_b2_or_diag_fails(self):
        for flag in [
            "--user-data-dir=/fake/open-claw/.scratch/b2-diag/runs/D-S2-20261208/browser-profile",
            "--user-data-dir=/fake/open-claw/.scratch/b2/runs/R-20261208-000000/browser-profile",
        ]:
            st = make_clean_state("/fake/open-claw")
            st["ps_lines"].append(f"9001 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome {flag}")
            rc, data, _ = self.run_preflight(st)
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"]["no_stale_chrome"])

        st_err = make_clean_state()
        st_err["ps_error"] = "ps failed"
        rc, data, _ = self.run_preflight(st_err, "pserr.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["no_stale_chrome"])

    def test_preflight_ports_busy_or_error_fails(self):
        for port in ("11439", "18960"):
            st = make_clean_state()
            st["listening_ports"][port] = [f"ollama 1311 eason 3u IPv4 TCP 127.0.0.1:{port} (LISTEN)"]
            rc, data, _ = self.run_preflight(st, f"p_{port}.json")
            self.assertEqual(rc, 1)
            self.assertFalse(data["checks"][f"port_{port}_free"])

        st_err = make_clean_state()
        st_err["ports_error"] = {"11439": "lsof failed"}
        rc, data, _ = self.run_preflight(st_err, "port_err.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["port_11439_free"])

    def test_preflight_docker_image_and_containers_fail(self):
        st = make_clean_state()
        st["docker_image_id"] = "sha256:" + "0" * 64
        rc, data, _ = self.run_preflight(st, "img_wrong.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["docker_image"])

        st2 = make_clean_state()
        st2["docker_image_error"] = "No such image"
        rc, data, _ = self.run_preflight(st2, "img_err.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["docker_image"])

        st3 = make_clean_state()
        st3["docker_containers"] = ["flamboyant_cerf", "b2-diag-stray"]
        rc, data, _ = self.run_preflight(st3, "extra_ct.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["docker_containers"])

        st4 = make_clean_state()
        st4["docker_containers_error"] = "Cannot connect to Docker daemon"
        rc, data, _ = self.run_preflight(st4, "ct_err.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["docker_containers"])

    def test_preflight_missing_protected_container_fails(self):
        # Empty container list -> flamboyant_cerf missing -> must fail
        st_empty = make_clean_state()
        st_empty["docker_containers"] = []
        rc, data, _ = self.run_preflight(st_empty, "ct_empty.json")
        self.assertEqual(rc, 1, f"data={data}")
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["docker_containers"])
        self.assertTrue(any("flamboyant_cerf" in p for p in data["problems"]), f"problems={data['problems']}")

        # Only non-protected container -> missing flamboyant_cerf AND extra container -> must fail
        st_other = make_clean_state()
        st_other["docker_containers"] = ["b2-diag-stray"]
        rc, data, _ = self.run_preflight(st_other, "ct_other.json")
        self.assertEqual(rc, 1, f"data={data}")
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["docker_containers"])
        self.assertTrue(any("flamboyant_cerf" in p for p in data["problems"]), f"problems={data['problems']}")
        self.assertTrue(any("b2-diag-stray" in p for p in data["problems"]), f"problems={data['problems']}")

    def test_preflight_memory_low_or_unparseable_fails(self):
        st = make_clean_state()
        st["memory_pressure_output"] = "System-wide memory free percentage: 19%\n"
        rc, data, _ = self.run_preflight(st, "mem_low.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["memory_free"])

        st2 = make_clean_state()
        st2["memory_pressure_output"] = "garbled output\n"
        rc, data, _ = self.run_preflight(st2, "mem_bad.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["memory_free"])

        st3 = make_clean_state()
        st3["memory_pressure_rc"] = 1
        rc, data, _ = self.run_preflight(st3, "mem_rc.json")
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["memory_free"])


class TestCleanSubcommand(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)

    def run_clean(self, state, name="clean_state.json"):
        p = self.tmp / name
        p.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        return run_cli("clean", "--state-json", str(p))

    def test_clean_passes_even_without_preflight_only_fields(self):
        minimal = {
            "root": "/fake/open-claw",
            "procs": [],
            "ps_lines": ["123 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir=/fake/home/other"],
            "listening_ports": {"11439": [], "18960": []},
            "docker_containers": ["flamboyant_cerf"],
        }
        rc, data, stderr = self.run_clean(minimal)
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])
        self.assertEqual(data["problems"], [])

    def test_clean_fails_on_residual_proc_chrome_port_or_container(self):
        cases = [
            ("proc", {"procs": ["2222 ollama serve"]}, "no_model_procs"),
            ("chrome_diag", {"ps_lines": ["3333 chrome --user-data-dir=/fake/open-claw/.scratch/b2-diag/runs/D-1/p"]}, "no_stale_chrome"),
            ("chrome_b2", {"ps_lines": ["3334 chrome --user-data-dir=/fake/open-claw/.scratch/b2/runs/R-1/p"]}, "no_stale_chrome"),
            ("port_11439", {"listening_ports": {"11439": ["node 1 ..."], "18960": []}}, "port_11439_free"),
            ("port_18960", {"listening_ports": {"11439": [], "18960": ["node 2 ..."]}}, "port_18960_free"),
            ("container", {"docker_containers": ["flamboyant_cerf", "leftover_gw"]}, "docker_containers"),
        ]
        for label, patch, failed_key in cases:
            st = make_clean_state("/fake/open-claw")
            st.update(patch)
            rc, data, _ = self.run_clean(st, f"{label}.json")
            self.assertEqual(rc, 1, f"case={label} data={data}")
            self.assertFalse(data["ok"])
            self.assertFalse(data["checks"][failed_key], f"case={label} checks={data['checks']}")

    def test_clean_missing_protected_container_fails(self):
        # Empty container list -> flamboyant_cerf missing -> must fail
        st_empty = make_clean_state("/fake/open-claw")
        st_empty["docker_containers"] = []
        rc, data, _ = self.run_clean(st_empty, "clean_ct_empty.json")
        self.assertEqual(rc, 1, f"data={data}")
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["docker_containers"])
        self.assertTrue(any("flamboyant_cerf" in p for p in data["problems"]), f"problems={data['problems']}")

        # Only non-protected container -> missing flamboyant_cerf AND extra container -> must fail
        st_other = make_clean_state("/fake/open-claw")
        st_other["docker_containers"] = ["leftover_gw"]
        rc, data, _ = self.run_clean(st_other, "clean_ct_other.json")
        self.assertEqual(rc, 1, f"data={data}")
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["docker_containers"])
        self.assertTrue(any("flamboyant_cerf" in p for p in data["problems"]), f"problems={data['problems']}")
        self.assertTrue(any("leftover_gw" in p for p in data["problems"]), f"problems={data['problems']}")


def _tree_sha256(root: pathlib.Path) -> tuple[str, int]:
    entries = []
    file_count = 0
    for dp, dns, fns in os.walk(root):
        for name in dns + fns:
            full = pathlib.Path(dp) / name
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                entries.append((rel, "L", sha256_bytes(os.readlink(full).encode("utf-8"))))
            elif full.is_file():
                entries.append((rel, "F", sha256_bytes(full.read_bytes())))
                file_count += 1
            elif full.is_dir():
                entries.append((rel, "D", ""))
    h = hashlib.sha256()
    for rel, kind, digest in sorted(entries, key=lambda item: (item[0].encode("utf-8"), item[1])):
        h.update(kind.encode("ascii") + b"\0" + rel.encode("utf-8") + b"\0" + digest.encode("ascii") + b"\n")
    return h.hexdigest(), file_count


# @bdd-scenario: UC-6
class TestProtectedSubcommands(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.synthetic_ledger_bytes = SYNTHETIC_LEDGER.read_bytes()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.root = self.tmp / "fake_repo"
        self.root.mkdir()
        for idx, run_name in enumerate(PROTECTED_RUNS):
            rdir = self.root / ".scratch" / "b2" / "runs" / run_name
            (rdir / "evidence").mkdir(parents=True)
            (rdir / "summary.json").write_text(json.dumps({"run": run_name, "idx": idx}), encoding="utf-8")
            (rdir / "evidence" / "log.txt").write_text(f"log-{run_name}\n", encoding="utf-8")

        b02 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-02" / "ledger.jsonl"
        b02.parent.mkdir(parents=True)
        b02.write_text('{"event":"start","batch":"02"}\n', encoding="utf-8")

        b03 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-03" / "ledger.jsonl"
        b03.parent.mkdir(parents=True)
        b03.write_bytes(self.synthetic_ledger_bytes)

        self.baseline = self.tmp / "baseline.json"

    def _require_real_batch03_ledger(self) -> bytes:
        if not REAL_BATCH03_LEDGER.is_file():
            self.skipTest("未驗證：本機缺 .scratch 歷史帳冊原件")
        data = REAL_BATCH03_LEDGER.read_bytes()
        self.assertEqual(
            sha256_bytes(data),
            EXPECTED_BATCH03_SHA,
            f"Unexpected real -03 ledger hash: {sha256_bytes(data)}",
        )
        return data

    def _write_synthetic_baseline(self, path: pathlib.Path | None = None) -> pathlib.Path:
        out = path or self.baseline
        runs_data = {}
        for run_name in PROTECTED_RUNS:
            rel_path = f".scratch/b2/runs/{run_name}"
            digest, file_count = _tree_sha256(self.root / rel_path)
            runs_data[run_name] = {
                "rel_path": rel_path,
                "tree_sha256": digest,
                "file_count": file_count,
            }
        b02_path = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-02" / "ledger.jsonl"
        baseline = {
            "schema": "b2-protected-baseline-v1",
            "created_at": "2026-01-01T00:00:00+08:00",
            "root": str(self.root),
            "container": {"name": "flamboyant_cerf", "id": SAMPLE_CONTAINER_ID},
            "runs": runs_data,
            "ledgers": {
                "b2r-batch-20261206-02": {
                    "rel_path": ".scratch/b2/batches/b2r-batch-20261206-02/ledger.jsonl",
                    "sha256": sha256_bytes(b02_path.read_bytes()),
                },
                "b2r-batch-20261206-03": {
                    "rel_path": ".scratch/b2/batches/b2r-batch-20261206-03/ledger.jsonl",
                    "sha256": EXPECTED_BATCH03_SHA,
                },
            },
        }
        out.write_text(json.dumps(baseline, ensure_ascii=False, indent=2), encoding="utf-8")
        return out

    def make_fake_docker(self, container_id=SAMPLE_CONTAINER_ID, exit_code=0, name="fake_docker.sh"):
        p = self.tmp / name
        script = (
            "#!/bin/sh\n"
            f"if [ {exit_code} -ne 0 ]; then echo 'No such object: flamboyant_cerf' >&2; exit {exit_code}; fi\n"
            'if [ "$1" = "inspect" ] && [ "$2" = "-f" ] && [ "$3" = "{{.Id}}" ] && [ "$4" = "flamboyant_cerf" ]; then\n'
            f"  printf '%s\\n' '{container_id}'\n"
            "  exit 0\n"
            "fi\n"
            "echo \"unexpected args: $*\" >&2\n"
            "exit 2\n"
        )
        p.write_text(script, encoding="utf-8")
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        return p

    # @bdd-scenario: UC-6
    def test_snapshot_and_protected_pass_and_deterministic_with_skip_docker(self):
        real_bytes = self._require_real_batch03_ledger()
        b03 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-03" / "ledger.jsonl"
        b03.write_bytes(real_bytes)
        rc1, data1, stderr1 = run_cli(
            "snapshot-protected",
            "--out",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc1, 0, f"stderr={stderr1} data={data1}")
        self.assertTrue(data1["ok"])
        self.assertTrue(self.baseline.is_file())

        saved1 = json.loads(self.baseline.read_text(encoding="utf-8"))
        self.assertEqual(saved1["container"]["name"], "flamboyant_cerf")
        self.assertEqual(saved1["container"]["id"], SAMPLE_CONTAINER_ID)
        self.assertEqual(sorted(saved1["runs"].keys()), sorted(PROTECTED_RUNS))
        self.assertEqual(saved1["ledgers"]["b2r-batch-20261206-03"]["sha256"], EXPECTED_BATCH03_SHA)

        # Second snapshot must yield identical tree hashes (deterministic)
        baseline2 = self.tmp / "baseline2.json"
        rc2, _, _ = run_cli(
            "snapshot-protected",
            "--out",
            str(baseline2),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc2, 0)
        saved2 = json.loads(baseline2.read_text(encoding="utf-8"))
        self.assertEqual(saved1["runs"], saved2["runs"])
        self.assertEqual(saved1["ledgers"], saved2["ledgers"])

        # Protected check passes
        rc_p, data_p, stderr_p = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc_p, 0, f"stderr={stderr_p} data={data_p}")
        self.assertTrue(data_p["ok"])
        self.assertEqual(data_p["diffs"], [])

    # @bdd-scenario: UC-6
    def test_snapshot_and_protected_pass_with_fake_docker_bin(self):
        real_bytes = self._require_real_batch03_ledger()
        b03 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-03" / "ledger.jsonl"
        b03.write_bytes(real_bytes)
        docker_bin = self.make_fake_docker(SAMPLE_CONTAINER_ID, 0)
        rc, data, stderr = run_cli(
            "snapshot-protected",
            "--out",
            str(self.baseline),
            "--root",
            str(self.root),
            "--docker-bin",
            str(docker_bin),
        )
        self.assertEqual(rc, 0, f"stderr={stderr} data={data}")
        self.assertTrue(data["ok"])

        rc_p, data_p, stderr_p = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--docker-bin",
            str(docker_bin),
        )
        self.assertEqual(rc_p, 0, f"stderr={stderr_p} data={data_p}")
        self.assertTrue(data_p["ok"])

    # @bdd-scenario: UC-6
    def test_snapshot_fails_on_wrong_batch03_hash_or_missing_run_or_bad_docker(self):
        # Wrong -03 hash (synthetic ledger) -> must fail and NOT write baseline
        b03 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-03" / "ledger.jsonl"
        b03.write_text("tampered\n", encoding="utf-8")
        rc, data, _ = run_cli(
            "snapshot-protected",
            "--out",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(self.baseline.exists())
        self.assertTrue(any("SHA-256 不符硬性基準" in p for p in data["problems"]), data["problems"])

        # Restore synthetic ledger, test skip-docker without container-id
        b03.write_bytes(self.synthetic_ledger_bytes)
        rc, data, _ = run_cli(
            "snapshot-protected",
            "--out",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertTrue(any("--container-id" in p for p in data["problems"]), data["problems"])

        # Fake docker failing
        bad_docker = self.make_fake_docker(exit_code=1, name="bad_docker.sh")
        rc, data, _ = run_cli(
            "snapshot-protected",
            "--out",
            str(self.baseline),
            "--root",
            str(self.root),
            "--docker-bin",
            str(bad_docker),
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertTrue(any("docker inspect" in p for p in data["problems"]), data["problems"])

        # Missing one run dir
        missing_run = self.root / ".scratch" / "b2" / "runs" / PROTECTED_RUNS[0]
        for p in sorted(missing_run.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        missing_run.rmdir()
        rc, data, _ = run_cli(
            "snapshot-protected",
            "--out",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertTrue(any(PROTECTED_RUNS[0] in p for p in data["problems"]), data["problems"])

    def _create_baseline(self):
        self._write_synthetic_baseline()

    def test_protected_detects_run_file_modified_added_or_deleted(self):
        self._create_baseline()

        # Modify a file inside R-20261206-215243
        target = self.root / ".scratch" / "b2" / "runs" / "R-20261206-215243" / "evidence" / "log.txt"
        orig = target.read_text(encoding="utf-8")
        target.write_text(orig + "tampered\n", encoding="utf-8")
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])
        self.assertFalse(data["checks"]["runs"])
        self.assertTrue(any("R-20261206-215243" in d["target"] for d in data["diffs"]))
        target.write_text(orig, encoding="utf-8")

        # Add an extra file inside R-20261207-091045
        extra = self.root / ".scratch" / "b2" / "runs" / "R-20261207-091045" / "extra.txt"
        extra.write_text("intruder", encoding="utf-8")
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["runs"])
        self.assertTrue(any("R-20261207-091045" in d["target"] for d in data["diffs"]))
        extra.unlink()

        # Delete R-20261207-091326
        rdir = self.root / ".scratch" / "b2" / "runs" / "R-20261207-091326"
        for p in sorted(rdir.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        rdir.rmdir()
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["runs"])
        self.assertTrue(any("R-20261207-091326" in d["target"] for d in data["diffs"]))

    def test_protected_detects_ledger_tampering(self):
        self._create_baseline()

        # Tamper -02 ledger
        b02 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-02" / "ledger.jsonl"
        orig02 = b02.read_bytes()
        b02.write_bytes(orig02 + b'{"event":"forged"}\n')
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["ledgers"])
        self.assertTrue(any("b2r-batch-20261206-02" in d["target"] for d in data["diffs"]))
        b02.write_bytes(orig02)

        # Tamper -03 ledger AND even alter baseline to match -> still must fail due to hardcoded -03 SHA-256!
        b03 = self.root / ".scratch" / "b2" / "batches" / "b2r-batch-20261206-03" / "ledger.jsonl"
        forged_bytes = b'{"event":"forged03"}\n'
        b03.write_bytes(forged_bytes)
        bl = json.loads(self.baseline.read_text(encoding="utf-8"))
        bl["ledgers"]["b2r-batch-20261206-03"]["sha256"] = sha256_bytes(forged_bytes)
        tampered_bl = self.tmp / "tampered_baseline.json"
        tampered_bl.write_text(json.dumps(bl, ensure_ascii=False, indent=2), encoding="utf-8")

        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(tampered_bl),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["ledgers"])
        self.assertTrue(any("b2r-batch-20261206-03" in d["target"] for d in data["diffs"]))

    def test_protected_detects_container_id_change(self):
        self._create_baseline()

        # Via --skip-docker --container-id
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            ALT_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["container"])
        self.assertTrue(any("flamboyant_cerf" in d["target"] for d in data["diffs"]))

        # Via fake --docker-bin returning changed ID
        alt_docker = self.make_fake_docker(ALT_CONTAINER_ID, 0, "alt_docker.sh")
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.baseline),
            "--root",
            str(self.root),
            "--docker-bin",
            str(alt_docker),
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["checks"]["container"])

    def test_protected_rejects_missing_or_corrupt_baseline(self):
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(self.tmp / "no_such_baseline.json"),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])

        bad_bl = self.tmp / "bad_bl.json"
        bad_bl.write_text('{"schema":"wrong"}', encoding="utf-8")
        rc, data, _ = run_cli(
            "protected",
            "--baseline",
            str(bad_bl),
            "--root",
            str(self.root),
            "--skip-docker",
            "--container-id",
            SAMPLE_CONTAINER_ID,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(data["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
