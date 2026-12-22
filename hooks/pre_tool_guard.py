"""PreToolUse hook that gates heavy agent tool calls when resources exceed safe thresholds."""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

SAFE_READONLY_PREFIXES = (
    "get-date",
    "pwd",
    "get-location",
    "git status",
    "git branch",
    "git log",
    "echo ",
)


def _allow() -> None:
    sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")


def _deny(reason: str) -> None:
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}, ensure_ascii=False) + "\n")


def main() -> None:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except Exception:
        _allow()
        return

    plugin_root = Path(os.environ.get("PLUGIN_ROOT") or Path(__file__).resolve().parent.parent)
    data_dir = Path(os.environ.get("PLUGIN_DATA") or (plugin_root / "data"))
    state_path = data_dir / "state.json"

    if not state_path.exists():
        _allow()
        return

    try:
        state: dict[str, Any] = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        _allow()
        return

    if (time.time() - float(state.get("updated_at", 0))) > 15.0:
        _allow()
        return
    if not state.get("guard_enabled", True) or not state.get("hook_gate_enabled", True):
        _allow()
        return

    health_state = state.get("health_state", "healthy")
    queued_or_paused = int(state.get("queued_count", 0)) + int(state.get("paused_count", 0))

    if health_state == "healthy":
        _allow()
        return
    if health_state == "elevated" and queued_or_paused == 0:
        _allow()
        return

    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name", ""))
    args = tool_call.get("args") or {}
    cmd = str(args.get("CommandLine") or "").strip()

    cmd_lower = cmd.lower()
    has_chaining = any(tok in cmd for tok in (";", "|", "&", "$(", "`", "\n", "\r", "#"))
    if tool_name == "run_command" and not has_chaining and any(
        cmd_lower.startswith(p) for p in SAFE_READONLY_PREFIXES
    ):
        _allow()
        return

    reasons = state.get("breach_reasons") or state.get("margin_reasons") or ["recursos en espera"]
    summary = "; ".join(str(r) for r in reasons)

    if cmd:
        blocked_path = data_dir / "blocked_attempts.json"
        try:
            existing = (
                json.loads(blocked_path.read_text(encoding="utf-8"))
                if blocked_path.exists()
                else []
            )
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
        existing.append(
            {
                "id": uuid.uuid4().hex[:8],
                "command": cmd,
                "cwd": str(payload.get("cwd") or ""),
                "label": f"Bloqueado ({tool_name})",
                "reason": summary,
                "ts": time.time(),
            }
        )
        tmp = blocked_path.with_name(f".{blocked_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(existing[-20:], ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, blocked_path)
        except Exception:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    _deny(
        f"Resource Guard detuvo '{tool_name}' porque el sistema no está en margen saludable ({summary}). "
        "Encola el comando con enqueue_task del servidor MCP monitor (plugin resource-guard) para que se "
        "ejecute automáticamente cuando CPU, RAM, GPU y temperatura vuelvan al margen seguro."
    )


if __name__ == "__main__":
    main()
