"""End-to-end and security regression tests for Resource Guard."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = ROOT / "server"
SERVER_PY = SERVER_DIR / "mcp_server.py"
HOOK_PY = ROOT / "hooks" / "pre_tool_guard.py"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from update_checker import RELEASES_PAGE_URL, parse_semver, validate_release_url  # noqa: E402


class ResourceGuardTests(unittest.TestCase):
    def _rpc(
        self, proc: subprocess.Popen[str], method: str, params: dict | None = None, rid: int = 1
    ) -> dict:
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    def test_update_checker_helpers(self) -> None:
        self.assertEqual(parse_semver("v1.2.3"), (1, 2, 3))
        self.assertGreater(parse_semver("v1.10.0"), parse_semver("1.2.9"))
        self.assertEqual(parse_semver("invalid"), (0, 0, 0))

        valid_url = "https://github.com/vcjpierre/antigravity-resource-guard/releases/tag/v1.2.0"
        self.assertEqual(validate_release_url(valid_url), valid_url)
        self.assertEqual(
            validate_release_url("https://evil.example/vcjpierre/antigravity-resource-guard/"),
            RELEASES_PAGE_URL,
        )
        self.assertEqual(
            validate_release_url(
                "http://github.com/vcjpierre/antigravity-resource-guard/releases/tag/v1.2.0"
            ),
            RELEASES_PAGE_URL,
        )
        self.assertEqual(validate_release_url("javascript:alert(1)"), RELEASES_PAGE_URL)

    def test_hook_rejects_chained_bypass_and_allows_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "state.json").write_text(
                json.dumps(
                    {
                        "updated_at": time.time(),
                        "health_state": "throttled",
                        "guard_enabled": True,
                        "hook_gate_enabled": True,
                        "breach_reasons": ["Memoria 90% > 85%"],
                        "queued_count": 1,
                        "paused_count": 0,
                    }
                ),
                encoding="utf-8",
            )
            env = {**os.environ, "PLUGIN_ROOT": str(ROOT), "PLUGIN_DATA": str(data_dir)}

            for cmd in ("echo ok; npm run build", "npm run build # refreshmcpservers", "git status | Out-Null"):
                hook_in = json.dumps(
                    {"toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": cmd}}, "cwd": tmp}
                )
                res = subprocess.run(["python", str(HOOK_PY)], input=hook_in, capture_output=True, text=True, env=env)
                self.assertEqual(json.loads(res.stdout.strip())["decision"], "deny", msg=f"Should deny: {cmd}")

            ok_in = json.dumps(
                {"toolCall": {"id": "t2", "name": "run_command", "args": {"CommandLine": "git status"}}, "cwd": tmp}
            )
            ok_res = subprocess.run(["python", str(HOOK_PY)], input=ok_in, capture_output=True, text=True, env=env)
            self.assertEqual(json.loads(ok_res.stdout.strip())["decision"], "allow")

    def test_mcp_queue_validation_and_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            proc = subprocess.Popen(
                ["python", "-u", str(SERVER_PY), "--data-dir", str(data_dir)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            try:
                r_init = self._rpc(proc, "initialize", {"protocolVersion": "2025-03-26"}, 1)
                self.assertIn("resources", r_init["result"]["capabilities"])
                self.assertEqual(r_init["result"]["serverInfo"]["version"], "1.1.1")

                r_tools = self._rpc(proc, "tools/list", {}, 2)
                names = [t["name"] for t in r_tools["result"]["tools"]]
                self.assertIn("open_monitor", names)
                self.assertIn("enqueue_task", names)

                # Invalid config keys & out-of-range values are rejected/clamped safely
                r_cfg = self._rpc(
                    proc,
                    "tools/call",
                    {
                        "name": "configure_thresholds",
                        "arguments": {
                            "unexpected_key": "ignored",
                            "breach_hold_seconds": "bad",
                            "thresholds": {"cpu_max": 999, "cpu_healthy": -50},
                        },
                    },
                    3,
                )
                cfg = r_cfg["result"]["structuredContent"]["config"]
                self.assertNotIn("unexpected_key", cfg)
                self.assertEqual(cfg["thresholds"]["cpu_max"], 100.0)
                self.assertEqual(cfg["thresholds"]["cpu_healthy"], 0.5)

                # Protected system PID rejected by backend
                r_prot = self._rpc(
                    proc,
                    "tools/call",
                    {"name": "app_process_action", "arguments": {"pid": 4, "action": "pause"}},
                    4,
                )
                self.assertTrue(r_prot["result"]["isError"])

                time.sleep(1.3)
                # Force threshold breach using memory (always > 1%) -> task queues & hook denies
                self._rpc(
                    proc,
                    "tools/call",
                    {
                        "name": "configure_thresholds",
                        "arguments": {
                            "breach_hold_seconds": 0.5,
                            "healthy_hold_seconds": 0.8,
                            "thresholds": {"mem_max": 1.0, "mem_healthy": 0.5},
                        },
                    },
                    5,
                )
                time.sleep(2.2)

                r_q = self._rpc(
                    proc,
                    "tools/call",
                    {
                        "name": "enqueue_task",
                        "arguments": {"label": "Cola test", "command": "Write-Output OK_QUEUED"},
                    },
                    6,
                )
                task_id = r_q["result"]["structuredContent"]["result"]["task"]["id"]
                self.assertEqual(
                    r_q["result"]["structuredContent"]["result"]["task"]["status"], "queued"
                )

                hook_in = json.dumps(
                    {
                        "toolCall": {
                            "id": "t1",
                            "name": "run_command",
                            "args": {"CommandLine": "npm run build"},
                        },
                        "cwd": str(tmp),
                    }
                )
                h_res = subprocess.run(
                    ["python", str(HOOK_PY)],
                    input=hook_in,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "PLUGIN_ROOT": str(ROOT), "PLUGIN_DATA": str(data_dir)},
                )
                self.assertEqual(json.loads(h_res.stdout.strip())["decision"], "deny")

                # Recover healthy margin -> queued task completes and hook allows
                self._rpc(
                    proc,
                    "tools/call",
                    {
                        "name": "configure_thresholds",
                        "arguments": {
                            "thresholds": {
                                "cpu_max": 95,
                                "cpu_healthy": 90,
                                "mem_max": 95,
                                "mem_healthy": 90,
                                "gpu_max": 95,
                                "gpu_healthy": 90,
                            }
                        },
                    },
                    7,
                )
                time.sleep(2.5)
                r_stat = self._rpc(
                    proc, "tools/call", {"name": "get_resource_status", "arguments": {}}, 8
                )
                matched = [
                    t
                    for t in r_stat["result"]["structuredContent"]["tasks"]
                    if t["id"] == task_id
                ][0]
                self.assertEqual(matched["status"], "completed")
                self.assertIn("OK_QUEUED", matched["output_tail"])

                h_res2 = subprocess.run(
                    ["python", str(HOOK_PY)],
                    input=hook_in,
                    capture_output=True,
                    text=True,
                    env={**os.environ, "PLUGIN_ROOT": str(ROOT), "PLUGIN_DATA": str(data_dir)},
                )
                self.assertEqual(json.loads(h_res2.stdout.strip())["decision"], "allow")
            finally:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream:
                        stream.close()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
