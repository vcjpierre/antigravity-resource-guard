"""MCP stdio server for Resource Guard (tools + UI resource for aux_pane)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path
from typing import Any

SERVER_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from governor import ResourceGovernor
from update_checker import UpdateChecker

APP_URI = "ui://resource-guard/panel.html"
MIME_MCP_APP = "text/html;profile=mcp-app"

PANE_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Monitor de recursos", "hideFloatingComposer": True},
            {"type": "global", "title": "Monitor de recursos"},
        ]
    },
}

APP_ONLY_META = {"ui": {"visibility": ["app"]}}


def _format_summary(snap: dict[str, Any]) -> str:
    temp = snap["temperature"]
    temp_str = f"{temp['temp_c']}°C ({temp['source']})" if temp.get("available") else "no disponible"
    q_count = sum(1 for t in snap["tasks"] if t["status"] == "queued")
    r_count = sum(1 for t in snap["tasks"] if t["status"] == "running")
    p_count = sum(1 for t in snap["tasks"] if t["status"] == "paused")
    lines = [
        f"Estado: {snap['health_state']}",
        f"CPU: {snap['cpu']['percent']}% | Memoria: {snap['memory']['percent']}% ({snap['memory']['used_gb']}/{snap['memory']['total_gb']} GB)",
        f"GPU: {snap['gpu']['percent']}% ({snap['gpu']['name']}) | Temperatura: {temp_str}",
        f"Cola de tareas: {r_count} ejecutándose, {p_count} pausadas, {q_count} en cola",
    ]
    if snap["breach_reasons"]:
        lines.append("Umbrales superados: " + "; ".join(snap["breach_reasons"]))
    elif snap["margin_reasons"]:
        lines.append("Esperando margen saludable: " + "; ".join(snap["margin_reasons"]))
    return "\n".join(lines)


class ResourceGuardServer:
    """Zero-dependency MCP stdio JSON-RPC 2.0 server."""

    def __init__(self, data_dir: Path) -> None:
        self.governor = ResourceGovernor(data_dir=data_dir)
        self.update_checker = UpdateChecker(PLUGIN_ROOT)
        self.html_path = Path(
            os.environ.get("RESOURCE_GUARD_HTML") or (PLUGIN_ROOT / "dist" / "panel.html")
        )

    def _snapshot(self) -> dict[str, Any]:
        snap = self.governor.get_snapshot()
        snap["update"] = self.update_checker.get_status()
        return snap

    def _tool_definitions(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "open_monitor",
                "title": "Monitor de recursos",
                "description": (
                    "Abre el panel lateral derecho de Resource Guard con supervisión en tiempo real "
                    "de temperatura, CPU, GPU, memoria, procesos pesados y cola de tareas."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                "_meta": PANE_META,
            },
            {
                "name": "get_resource_status",
                "title": "Consultar estado de recursos",
                "description": (
                    "Devuelve métricas actuales de CPU, memoria, GPU, temperatura, procesos pesados, "
                    "umbrales configurados y el estado de la cola de tareas."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
            {
                "name": "enqueue_task",
                "title": "Encolar tarea supervisada",
                "description": (
                    "Encola o ejecuta una tarea pesada bajo supervisión de Resource Guard. "
                    "Si se superan los umbrales seguros la tarea queda en cola y si ya estaba en marcha "
                    "se pausa automáticamente hasta recuperar un margen saludable."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string", "description": "Comando PowerShell a ejecutar."},
                        "label": {"type": "string", "description": "Etiqueta breve legible de la tarea."},
                        "cwd": {"type": "string", "description": "Directorio de trabajo opcional."},
                        "priority": {
                            "type": "string",
                            "enum": ["high", "normal", "low"],
                            "description": "Prioridad en la cola.",
                        },
                    },
                    "required": ["command"],
                },
            },
            {
                "name": "manage_task",
                "title": "Gestionar tarea en cola",
                "description": "Pausa, reanuda, prioriza, cancela o elimina una tarea gestionada.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "action": {
                            "type": "string",
                            "enum": ["pause", "resume", "promote", "cancel", "remove"],
                        },
                    },
                    "required": ["task_id", "action"],
                },
            },
            {
                "name": "configure_thresholds",
                "title": "Configurar umbrales seguros",
                "description": (
                    "Actualiza los umbrales máximos seguros, los márgenes saludables de reanudación "
                    "y las políticas de pausa automática."
                ),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "guard_enabled": {"type": "boolean"},
                        "auto_pause_managed": {"type": "boolean"},
                        "auto_pause_external": {"type": "boolean"},
                        "hook_gate_enabled": {"type": "boolean"},
                        "max_concurrent_tasks": {"type": "integer", "minimum": 1, "maximum": 8},
                        "thresholds": {
                            "type": "object",
                            "properties": {
                                "cpu_max": {"type": "number"},
                                "cpu_healthy": {"type": "number"},
                                "mem_max": {"type": "number"},
                                "mem_healthy": {"type": "number"},
                                "gpu_max": {"type": "number"},
                                "gpu_healthy": {"type": "number"},
                                "temp_max": {"type": "number"},
                                "temp_healthy": {"type": "number"},
                            },
                        },
                    },
                },
            },
            {
                "name": "app_get_snapshot",
                "title": "Snapshot UI",
                "description": "Obtiene telemetría y cola para la interfaz lateral.",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_enqueue_task",
                "title": "Encolar desde UI",
                "description": "Encola una nueva tarea desde el panel lateral.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "label": {"type": "string"},
                        "cwd": {"type": "string"},
                        "priority": {"type": "string"},
                    },
                    "required": ["command"],
                },
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_task_action",
                "title": "Acción sobre tarea",
                "description": "Ejecuta pause, resume, promote, cancel o remove sobre una tarea.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "task_id": {"type": "string"},
                        "action": {"type": "string"},
                    },
                    "required": ["task_id", "action"],
                },
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_process_action",
                "title": "Acción sobre proceso",
                "description": "Pausa o reanuda un proceso pesado del sistema.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "pid": {"type": "integer"},
                        "action": {"type": "string", "enum": ["pause", "resume"]},
                    },
                    "required": ["pid", "action"],
                },
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_configure",
                "title": "Guardar configuración",
                "description": "Actualiza umbrales y opciones desde el panel lateral.",
                "inputSchema": {"type": "object", "additionalProperties": True},
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_resume_all",
                "title": "Reanudar todo",
                "description": "Reanuda todos los procesos y tareas pausadas.",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_dismiss_blocked",
                "title": "Gestionar bloqueo de hook",
                "description": "Descarta o encola un comando detenido por el hook PreToolUse.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "attempt_id": {"type": "string"},
                        "enqueue": {"type": "boolean"},
                    },
                    "required": ["attempt_id"],
                },
                "_meta": APP_ONLY_META,
            },
            {
                "name": "app_check_update",
                "title": "Comprobar actualizaciones",
                "description": "Consulta si existe una nueva versión publicada en GitHub Releases.",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": APP_ONLY_META,
            },
        ]

    def _call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name in ("open_monitor", "get_resource_status", "app_get_snapshot"):
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": _format_summary(snap)}],
                "structuredContent": snap,
            }

        if name in ("enqueue_task", "app_enqueue_task"):
            res = self.governor.enqueue_task(
                command=str(args.get("command", "")),
                label=str(args.get("label", "")),
                cwd=str(args.get("cwd", "")),
                priority=str(args.get("priority", "normal")),
            )
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                "structuredContent": {"result": res, "snapshot": snap},
                "isError": not res.get("ok", False),
            }

        if name in ("manage_task", "app_task_action"):
            res = self.governor.task_action(
                task_id=str(args.get("task_id", "")),
                action=str(args.get("action", "")),
            )
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                "structuredContent": {"result": res, "snapshot": snap},
                "isError": not res.get("ok", False),
            }

        if name == "app_process_action":
            res = self.governor.process_action(
                pid=int(args.get("pid", 0)),
                action=str(args.get("action", "")),
            )
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                "structuredContent": {"result": res, "snapshot": snap},
                "isError": not res.get("ok", False),
            }

        if name in ("configure_thresholds", "app_configure"):
            cfg = self.governor.configure(args)
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(cfg, ensure_ascii=False)}],
                "structuredContent": {"config": cfg, "snapshot": snap},
            }

        if name == "app_resume_all":
            res = self.governor.resume_all()
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                "structuredContent": {"result": res, "snapshot": snap},
            }

        if name == "app_dismiss_blocked":
            res = self.governor.dismiss_blocked_attempt(
                attempt_id=str(args.get("attempt_id", "")),
                enqueue=bool(args.get("enqueue", False)),
            )
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}],
                "structuredContent": {"result": res, "snapshot": snap},
            }

        if name == "app_check_update":
            upd = self.update_checker.check_async(force=True)
            snap = self._snapshot()
            return {
                "content": [{"type": "text", "text": json.dumps(upd, ensure_ascii=False)}],
                "structuredContent": {"update": upd, "snapshot": snap},
            }

        raise ValueError(f"Herramienta desconocida: {name}")

    def _read_ui_html(self) -> str:
        if self.html_path.exists():
            return self.html_path.read_text(encoding="utf-8")
        return (
            "<!doctype html><html><body style='font-family:sans-serif;padding:16px'>"
            "<h3>Monitor de recursos</h3>"
            "<p>No se encontró dist/panel.html. Ejecuta <code>npm run build</code> en ui-src.</p>"
            "</body></html>"
        )

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}

        if req_id is None:
            return None

        try:
            if method == "initialize":
                proto = params.get("protocolVersion") or "2025-03-26"
                result = {
                    "protocolVersion": proto,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": "resource-guard-monitor",
                        "version": self.update_checker.current_version,
                    },
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self._tool_definitions()}
            elif method == "tools/call":
                tool_name = str(params.get("name", ""))
                tool_args = params.get("arguments") or {}
                result = self._call_tool(tool_name, tool_args)
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": APP_URI,
                            "name": "Monitor de recursos",
                            "description": "Panel lateral derecho de Resource Guard",
                            "mimeType": MIME_MCP_APP,
                        }
                    ]
                }
            elif method == "resources/read":
                uri = params.get("uri")
                if uri != APP_URI:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32002, "message": f"Recurso no encontrado: {uri}"},
                    }
                result = {
                    "contents": [
                        {
                            "uri": APP_URI,
                            "mimeType": MIME_MCP_APP,
                            "text": self._read_ui_html(),
                            "_meta": {"ui": {"prefersBorder": False}},
                        }
                    ]
                }
            elif method == "prompts/list":
                result = {"prompts": []}
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Método no soportado: {method}"},
                }

            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": str(exc)},
            }


def main() -> None:
    parser = argparse.ArgumentParser(description="Resource Guard MCP server")
    parser.add_argument(
        "--data-dir",
        default=str(PLUGIN_ROOT / "data"),
        help="Persistent directory for state, queue, and configuration",
    )
    args = parser.parse_args()

    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")

    server = ResourceGuardServer(data_dir=Path(args.data_dir))
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                err = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"JSON inválido: {exc}"},
                }
                sys.stdout.buffer.write((json.dumps(err) + "\n").encode("utf-8"))
                sys.stdout.buffer.flush()
                continue

            resp = server.handle_request(req)
            if resp is not None:
                sys.stdout.buffer.write(
                    (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
                )
                sys.stdout.buffer.flush()
    finally:
        server.governor.shutdown()


if __name__ == "__main__":
    main()
