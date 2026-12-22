"""End-to-end tests for Resource Guard MCP server, queue hysteresis, and PreToolUse hook."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVER_PY = ROOT / "server" / "mcp_server.py"
HOOK_PY = ROOT / "hooks" / "pre_tool_guard.py"


class ResourceGuardTests(unittest.TestCase):
    def _rpc(
        self, proc: subprocess.Popen[str], method: str, params: dict | None = None, rid: int = 1
    ) -> dict:
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        return json.loads(proc.stdout.readline())

    def test_mcp_queue_pause_resume_and_hook(self) -> None:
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

                r_tools = self._rpc(proc, "tools/list", {}, 2)
                names = [t["name"] for t in r_tools["result"]["tools"]]
                self.assertIn("open_monitor", names)
                self.assertIn("enqueue_task", names)

                time.sleep(1.3)
                self._rpc(
                    proc,
                    "tools/call",
                    {
                        "name": "configure_thresholds",
                        "arguments": {
                            "breach_hold_seconds": 0.5,
                            "healthy_hold_seconds": 0.8,
                            "thresholds": {"cpu_max": 0.1, "cpu_healthy": 0.05},
                        },
                    },
                    3,
                )
                time.sleep(2.2)

                r_q = self._rpc(
                    proc,
                    "tools/call",
                    {
                        "name": "enqueue_task",
                        "arguments": {"label": "Cola test", "command": "Write-Output OK_QUEUED"},
                    },
                    4,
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
                    5,
                )
                time.sleep(2.5)
                r_stat = self._rpc(
                    proc, "tools/call", {"name": "get_resource_status", "arguments": {}}, 6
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
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
