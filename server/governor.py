"""Resource governor, task queue, and Windows process pause/resume controller."""

from __future__ import annotations

import atexit
import collections
import ctypes
import ctypes.wintypes as w
import json
import math
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from telemetry import (
    PROTECTED_PROCESS_NAMES,
    TH32CS_SNAPPROCESS,
    PROCESSENTRY32W,
    TelemetryCollector,
)

PROCESS_SUSPEND_RESUME = 0x0800
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PRIORITY_RANK = {"high": 0, "normal": 1, "low": 2}

DEFAULT_CONFIG: dict[str, Any] = {
    "guard_enabled": True,
    "auto_pause_managed": True,
    "auto_pause_external": False,
    "hook_gate_enabled": True,
    "max_concurrent_tasks": 1,
    "breach_hold_seconds": 2.0,
    "healthy_hold_seconds": 4.0,
    "thresholds": {
        "cpu_max": 80.0,
        "cpu_healthy": 62.0,
        "mem_max": 85.0,
        "mem_healthy": 72.0,
        "gpu_max": 85.0,
        "gpu_healthy": 68.0,
        "temp_max": 82.0,
        "temp_healthy": 72.0,
    },
}


class ProcessController:
    """Suspends and resumes Windows process trees via ntdll.dll."""

    def __init__(self) -> None:
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    def _get_tree_pids(self, root_pid: int) -> list[int]:
        snap = self._kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == w.HANDLE(-1).value:
            return [root_pid]
        children_map: dict[int, list[int]] = collections.defaultdict(list)
        all_pids: set[int] = set()
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if self._kernel32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    pid = int(pe.th32ProcessID)
                    ppid = int(pe.th32ParentProcessID)
                    all_pids.add(pid)
                    children_map[ppid].append(pid)
                    if not self._kernel32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            self._kernel32.CloseHandle(snap)

        if root_pid not in all_pids:
            return []
        ordered: list[int] = []
        queue = collections.deque([root_pid])
        seen: set[int] = set()
        while queue:
            cur = queue.popleft()
            if cur in seen:
                continue
            seen.add(cur)
            ordered.append(cur)
            for child in children_map.get(cur, []):
                queue.append(child)
        return ordered

    def suspend_tree(self, root_pid: int) -> tuple[bool, list[int], str]:
        pids = self._get_tree_pids(root_pid)
        if not pids:
            return False, [], "Proceso no encontrado"
        suspended: list[int] = []
        for pid in reversed(pids):
            h = self._kernel32.OpenProcess(
                PROCESS_SUSPEND_RESUME | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not h:
                continue
            try:
                status = self._ntdll.NtSuspendProcess(h)
                if status == 0:
                    suspended.append(pid)
            finally:
                self._kernel32.CloseHandle(h)
        if not suspended:
            return False, [], "Sin permiso o proceso ya finalizado"
        return True, suspended, ""

    def resume_tree(self, root_pid: int, known_pids: list[int] | None = None) -> tuple[bool, str]:
        pids = self._get_tree_pids(root_pid)
        if known_pids:
            for p in known_pids:
                if p not in pids:
                    pids.append(p)
        if not pids:
            return False, "Proceso no encontrado"
        resumed = 0
        for pid in pids:
            h = self._kernel32.OpenProcess(
                PROCESS_SUSPEND_RESUME | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not h:
                continue
            try:
                if self._ntdll.NtResumeProcess(h) == 0:
                    resumed += 1
            finally:
                self._kernel32.CloseHandle(h)
        return resumed > 0, "" if resumed > 0 else "No se pudo reanudar el proceso"

    def get_process_name(self, target_pid: int) -> str | None:
        snap = self._kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == w.HANDLE(-1).value:
            return None
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if self._kernel32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    if int(pe.th32ProcessID) == target_pid:
                        return str(pe.szExeFile)
                    if not self._kernel32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            self._kernel32.CloseHandle(snap)
        return None

    def terminate_tree(self, root_pid: int) -> bool:
        pids = self._get_tree_pids(root_pid)
        if not pids:
            return False
        killed = False
        for pid in reversed(pids):
            h = self._kernel32.OpenProcess(0x0001, False, pid)
            if not h:
                continue
            try:
                if self._kernel32.TerminateProcess(h, 1):
                    killed = True
            finally:
                self._kernel32.CloseHandle(h)
        return killed


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class ResourceGovernor:
    """Monitors telemetry, enforces thresholds with hysteresis, and manages task queue."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.data_dir / "config.json"
        self.state_path = self.data_dir / "state.json"
        self.queue_path = self.data_dir / "queue.json"
        self.blocked_path = self.data_dir / "blocked_attempts.json"

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self.collector = TelemetryCollector()
        self.proc_ctrl = ProcessController()

        self.config: dict[str, Any] = self._load_config()
        self.tasks: list[dict[str, Any]] = self._load_tasks()
        self._procs: dict[str, subprocess.Popen[str]] = {}
        self._paused_external: dict[int, dict[str, Any]] = {}
        self._history: collections.deque[dict[str, Any]] = collections.deque(maxlen=60)
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=40)

        self.health_state: str = "healthy"
        self.breach_reasons: list[str] = []
        self.margin_reasons: list[str] = []
        self._breach_since: float | None = None
        self._healthy_since: float | None = None
        self._last_external_pause_ts: float = 0.0
        self.latest_telemetry: dict[str, Any] = self.collector.sample(set())

        atexit.register(self.shutdown)
        self._thread = threading.Thread(target=self._loop, name="resource-governor", daemon=True)
        self._thread.start()

    def _atomic_write(self, path: Path, payload: Any) -> None:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _load_config(self) -> dict[str, Any]:
        if self.config_path.exists():
            try:
                loaded = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return _deep_merge(DEFAULT_CONFIG, loaded)
            except Exception:
                pass
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        self._atomic_write(self.config_path, cfg)
        return cfg

    def _load_tasks(self) -> list[dict[str, Any]]:
        if not self.queue_path.exists():
            return []
        try:
            items = json.loads(self.queue_path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return []
            cleaned: list[dict[str, Any]] = []
            for t in items[-30:]:
                if not isinstance(t, dict):
                    continue
                if t.get("status") in ("running", "paused"):
                    t["status"] = "interrupted"
                    t["finished_at"] = time.time()
                    t["pause_reason"] = "Sesión anterior cerrada"
                cleaned.append(t)
            return cleaned
        except Exception:
            return []

    def _save_tasks(self) -> None:
        trimmed = self.tasks[-30:]
        self.tasks = trimmed
        try:
            self._atomic_write(self.queue_path, trimmed)
        except Exception:
            pass

    def _record_event(self, kind: str, message: str) -> None:
        self._events.appendleft({"ts": time.time(), "kind": kind, "message": message})

    def _all_paused_pids(self) -> set[int]:
        pids = set(self._paused_external.keys())
        for t in self.tasks:
            if t.get("status") == "paused":
                for p in t.get("suspended_pids") or []:
                    pids.add(int(p))
                if t.get("pid"):
                    pids.add(int(t["pid"]))
        return pids

    def _evaluate_metrics(self, tel: dict[str, Any]) -> tuple[list[str], list[str], bool]:
        th = self.config["thresholds"]
        cpu = float(tel["cpu"]["percent"])
        mem = float(tel["memory"]["percent"])
        gpu = float(tel["gpu"]["percent"])
        temp_info = tel["temperature"]
        temp = (
            float(temp_info["temp_c"])
            if temp_info.get("available") and temp_info.get("temp_c") is not None
            else None
        )

        breaches: list[str] = []
        not_healthy: list[str] = []
        extreme = False

        if cpu > th["cpu_max"]:
            breaches.append(f"CPU {cpu:.0f}% > {th['cpu_max']:.0f}%")
            if cpu >= 95.0:
                extreme = True
        elif cpu > th["cpu_healthy"]:
            not_healthy.append(f"CPU {cpu:.0f}% > margen {th['cpu_healthy']:.0f}%")

        if mem > th["mem_max"]:
            breaches.append(f"Memoria {mem:.0f}% > {th['mem_max']:.0f}%")
            if mem >= 95.0:
                extreme = True
        elif mem > th["mem_healthy"]:
            not_healthy.append(f"Memoria {mem:.0f}% > margen {th['mem_healthy']:.0f}%")

        if gpu > th["gpu_max"]:
            breaches.append(f"GPU {gpu:.0f}% > {th['gpu_max']:.0f}%")
            if gpu >= 96.0:
                extreme = True
        elif gpu > th["gpu_healthy"]:
            not_healthy.append(f"GPU {gpu:.0f}% > margen {th['gpu_healthy']:.0f}%")

        if temp is not None:
            if temp > th["temp_max"]:
                breaches.append(f"Temperatura {temp:.0f}°C > {th['temp_max']:.0f}°C")
                if temp >= th["temp_max"] + 8.0:
                    extreme = True
            elif temp > th["temp_healthy"]:
                not_healthy.append(f"Temperatura {temp:.0f}°C > margen {th['temp_healthy']:.0f}°C")

        return breaches, not_healthy, extreme

    def _update_health_state(self, tel: dict[str, Any]) -> None:
        now = time.monotonic()
        breaches, not_healthy, extreme = self._evaluate_metrics(tel)
        self.breach_reasons = breaches
        self.margin_reasons = breaches + not_healthy

        if breaches:
            self._healthy_since = None
            if self._breach_since is None:
                self._breach_since = now
            held = now - self._breach_since
            if extreme or held >= float(self.config.get("breach_hold_seconds", 2.0)):
                if self.health_state != "throttled":
                    self.health_state = "throttled"
                    self._record_event("throttle", "Umbral superado: " + ", ".join(breaches))
        elif not_healthy:
            self._breach_since = None
            self._healthy_since = None
            if self.health_state != "throttled":
                self.health_state = "elevated"
        else:
            self._breach_since = None
            if self.health_state in ("throttled", "elevated"):
                if self._healthy_since is None:
                    self._healthy_since = now
                if (now - self._healthy_since) >= float(self.config.get("healthy_hold_seconds", 4.0)):
                    prev = self.health_state
                    self.health_state = "healthy"
                    if prev == "throttled":
                        self._record_event("recover", "Margen saludable recuperado; reanudando cola")
            else:
                self.health_state = "healthy"

    def _enforce_policies(self, tel: dict[str, Any]) -> None:
        if not self.config.get("guard_enabled", True):
            return

        if self.health_state == "throttled":
            if self.config.get("auto_pause_managed", True):
                for task in self.tasks:
                    if task["status"] == "running" and task.get("pid"):
                        ok, pids, _ = self.proc_ctrl.suspend_tree(int(task["pid"]))
                        if ok:
                            task["status"] = "paused"
                            task["suspended_pids"] = pids
                            task["pause_count"] = int(task.get("pause_count", 0)) + 1
                            task["pause_reason"] = "; ".join(self.breach_reasons)
                            self._save_tasks()
                            self._record_event("pause", f"Tarea '{task['label']}' pausada por umbral")

            now = time.monotonic()
            if (
                self.config.get("auto_pause_external", False)
                and (now - self._last_external_pause_ts) >= 3.0
            ):
                managed_pids = {int(t["pid"]) for t in self.tasks if t.get("pid")}
                for proc in tel.get("heavy_processes", []):
                    pid = int(proc["pid"])
                    if (
                        not proc.get("protected")
                        and not proc.get("paused")
                        and pid not in managed_pids
                        and pid not in self._paused_external
                    ):
                        ok, pids, _ = self.proc_ctrl.suspend_tree(pid)
                        if ok:
                            self._paused_external[pid] = {
                                "pid": pid,
                                "name": proc["name"],
                                "paused_at": time.time(),
                                "pids": pids,
                                "reason": "; ".join(self.breach_reasons),
                            }
                            self._last_external_pause_ts = now
                            self._record_event(
                                "pause_ext",
                                f"Proceso externo {proc['name']} (PID {pid}) pausado",
                            )
                            break

        elif self.health_state == "healthy":
            for pid in list(self._paused_external.keys()):
                info = self._paused_external[pid]
                ok, _ = self.proc_ctrl.resume_tree(pid, info.get("pids"))
                self._paused_external.pop(pid, None)
                if ok:
                    self._record_event(
                        "resume_ext",
                        f"Proceso {info['name']} (PID {pid}) reanudado",
                    )

            max_conc = max(1, int(self.config.get("max_concurrent_tasks", 1)))
            running_count = sum(1 for t in self.tasks if t["status"] == "running")
            for task in self.tasks:
                if running_count >= max_conc:
                    break
                if task["status"] == "paused" and not task.get("manual_pause") and task.get("pid"):
                    ok, _ = self.proc_ctrl.resume_tree(int(task["pid"]), task.get("suspended_pids"))
                    if ok:
                        task["status"] = "running"
                        task["pause_reason"] = ""
                        task["suspended_pids"] = []
                        running_count += 1
                        self._save_tasks()
                        self._record_event("resume", f"Tarea '{task['label']}' reanudada")

            self._dispatch_queued_tasks()

    def _dispatch_queued_tasks(self) -> None:
        if self.health_state != "healthy" and self.config.get("guard_enabled", True):
            return
        max_conc = max(1, int(self.config.get("max_concurrent_tasks", 1)))
        running_count = sum(1 for t in self.tasks if t["status"] == "running")
        if running_count >= max_conc:
            return
        queued = [t for t in self.tasks if t["status"] == "queued"]
        queued.sort(key=lambda t: (PRIORITY_RANK.get(t.get("priority", "normal"), 1), t["created_at"]))
        for task in queued:
            if running_count >= max_conc:
                break
            if self._start_task_process(task):
                running_count += 1

    def _start_task_process(self, task: dict[str, Any]) -> bool:
        cwd = task.get("cwd") or os.path.expanduser("~")
        if not os.path.isdir(cwd):
            cwd = os.path.expanduser("~")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        try:
            proc = subprocess.Popen(
                ["powershell", "-NoProfile", "-Command", task["command"]],
                cwd=cwd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except Exception as exc:
            task["status"] = "failed"
            task["finished_at"] = time.time()
            task["output_tail"] = [f"Error al iniciar: {exc}"]
            self._save_tasks()
            return False

        task["status"] = "running"
        task["started_at"] = time.time()
        task["pid"] = proc.pid
        task["pause_reason"] = ""
        self._procs[task["id"]] = proc
        self._save_tasks()
        self._record_event("start", f"Tarea '{task['label']}' iniciada (PID {proc.pid})")

        reader = threading.Thread(
            target=self._watch_process, args=(task["id"], proc), daemon=True
        )
        reader.start()
        return True

    def _watch_process(self, task_id: str, proc: subprocess.Popen[str]) -> None:
        tail: collections.deque[str] = collections.deque(maxlen=40)
        if proc.stdout is not None:
            for line in proc.stdout:
                tail.append(line.rstrip("\r\n"))
                with self._lock:
                    task = self._find_task(task_id)
                    if task is not None:
                        task["output_tail"] = list(tail)
        rc = proc.wait()
        with self._lock:
            self._procs.pop(task_id, None)
            task = self._find_task(task_id)
            if task is not None:
                task["output_tail"] = list(tail)
                task["finished_at"] = time.time()
                task["exit_code"] = rc
                if task["status"] != "canceled":
                    task["status"] = "completed" if rc == 0 else "failed"
                self._record_event(
                    "finish" if rc == 0 else "fail",
                    f"Tarea '{task['label']}' finalizada (código {rc})",
                )
                self._save_tasks()

    def _find_task(self, task_id: str) -> dict[str, Any] | None:
        for t in self.tasks:
            if t["id"] == task_id:
                return t
        return None

    def _write_live_state(self, tel: dict[str, Any]) -> None:
        payload = {
            "updated_at": time.time(),
            "health_state": self.health_state,
            "guard_enabled": bool(self.config.get("guard_enabled", True)),
            "hook_gate_enabled": bool(self.config.get("hook_gate_enabled", True)),
            "breach_reasons": self.breach_reasons,
            "margin_reasons": self.margin_reasons,
            "cpu_percent": tel["cpu"]["percent"],
            "memory_percent": tel["memory"]["percent"],
            "gpu_percent": tel["gpu"]["percent"],
            "temp_c": tel["temperature"].get("temp_c"),
            "temp_available": tel["temperature"].get("available", False),
            "queued_count": sum(1 for t in self.tasks if t["status"] == "queued"),
            "running_count": sum(1 for t in self.tasks if t["status"] == "running"),
            "paused_count": sum(1 for t in self.tasks if t["status"] == "paused"),
            "thresholds": self.config["thresholds"],
        }
        try:
            self._atomic_write(self.state_path, payload)
        except Exception:
            pass

    def _loop(self) -> None:
        while not self._stop_event.wait(1.0):
            try:
                with self._lock:
                    paused_pids = self._all_paused_pids()
                tel = self.collector.sample(paused_pids)
                with self._lock:
                    self.latest_telemetry = tel
                    self._history.append(
                        {
                            "ts": tel["timestamp"],
                            "cpu": tel["cpu"]["percent"],
                            "mem": tel["memory"]["percent"],
                            "gpu": tel["gpu"]["percent"],
                            "temp": tel["temperature"].get("temp_c"),
                        }
                    )
                    self._update_health_state(tel)
                    self._enforce_policies(tel)
                    self._write_live_state(tel)
            except Exception as exc:
                with self._lock:
                    self._record_event("error", f"Error en muestreo: {exc}")

    def _load_blocked_attempts(self) -> list[dict[str, Any]]:
        if not self.blocked_path.exists():
            return []
        try:
            data = json.loads(self.blocked_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def dismiss_blocked_attempt(self, attempt_id: str, enqueue: bool = False) -> dict[str, Any]:
        with self._lock:
            items = self._load_blocked_attempts()
            target = None
            remaining = []
            for item in items:
                if item.get("id") == attempt_id:
                    target = item
                else:
                    remaining.append(item)
            try:
                self._atomic_write(self.blocked_path, remaining[-20:])
            except Exception:
                pass
            if enqueue and target and target.get("command"):
                return self.enqueue_task(
                    command=target["command"],
                    label=target.get("label") or "Tarea bloqueada",
                    cwd=target.get("cwd") or "",
                    priority="normal",
                )
            return {"ok": True}

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            tel = self.latest_telemetry
            return {
                "timestamp": tel["timestamp"],
                "health_state": self.health_state,
                "breach_reasons": list(self.breach_reasons),
                "margin_reasons": list(self.margin_reasons),
                "cpu": tel["cpu"],
                "memory": tel["memory"],
                "gpu": tel["gpu"],
                "temperature": tel["temperature"],
                "heavy_processes": tel["heavy_processes"],
                "top_processes": tel["top_processes"],
                "history": list(self._history),
                "config": self.config,
                "tasks": list(reversed(self.tasks)),
                "paused_external": list(self._paused_external.values()),
                "blocked_attempts": list(reversed(self._load_blocked_attempts())),
                "events": list(self._events),
            }

    def configure(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            return self.config
        bool_keys = (
            "guard_enabled",
            "auto_pause_managed",
            "auto_pause_external",
            "hook_gate_enabled",
        )
        hold_keys = ("breach_hold_seconds", "healthy_hold_seconds")
        threshold_bounds = {
            "cpu_max": (1.0, 100.0),
            "cpu_healthy": (0.5, 99.0),
            "mem_max": (1.0, 100.0),
            "mem_healthy": (0.5, 99.0),
            "gpu_max": (1.0, 100.0),
            "gpu_healthy": (0.5, 99.0),
            "temp_max": (30.0, 120.0),
            "temp_healthy": (20.0, 115.0),
        }

        def _clamp_finite(val: Any, lo: float, hi: float, fallback: float) -> float:
            try:
                num = float(val)
            except (TypeError, ValueError):
                return fallback
            if not math.isfinite(num):
                return fallback
            return max(lo, min(hi, num))

        with self._lock:
            merged = json.loads(json.dumps(self.config))
            for key in bool_keys:
                if key in patch:
                    merged[key] = bool(patch[key])
            if "max_concurrent_tasks" in patch:
                try:
                    merged["max_concurrent_tasks"] = max(1, min(8, int(patch["max_concurrent_tasks"])))
                except (TypeError, ValueError):
                    pass
            for key in hold_keys:
                if key in patch:
                    merged[key] = _clamp_finite(patch[key], 0.0, 60.0, float(merged[key]))
            if isinstance(patch.get("thresholds"), dict):
                th = merged["thresholds"]
                for tk, (lo, hi) in threshold_bounds.items():
                    if tk in patch["thresholds"]:
                        th[tk] = _clamp_finite(patch["thresholds"][tk], lo, hi, float(th[tk]))
            th = merged["thresholds"]
            for metric in ("cpu", "mem", "gpu", "temp"):
                th[f"{metric}_max"] = float(th[f"{metric}_max"])
                th[f"{metric}_healthy"] = min(float(th[f"{metric}_healthy"]), th[f"{metric}_max"])
            self.config = merged
            self._atomic_write(self.config_path, self.config)
            self._record_event("config", "Umbrales y políticas actualizados")
            self._update_health_state(self.latest_telemetry)
            if self.health_state == "healthy":
                self._enforce_policies(self.latest_telemetry)
            self._write_live_state(self.latest_telemetry)
            return self.config

    def enqueue_task(
        self,
        command: str,
        label: str = "",
        cwd: str = "",
        priority: str = "normal",
    ) -> dict[str, Any]:
        cmd = command.strip()
        if not cmd:
            return {"ok": False, "error": "El comando no puede estar vacío"}
        prio = priority if priority in PRIORITY_RANK else "normal"
        task_label = label.strip() or (cmd[:48] + ("…" if len(cmd) > 48 else ""))
        task: dict[str, Any] = {
            "id": uuid.uuid4().hex[:8],
            "label": task_label,
            "command": cmd,
            "cwd": cwd.strip(),
            "priority": prio,
            "status": "queued",
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "pid": None,
            "exit_code": None,
            "pause_count": 0,
            "pause_reason": "",
            "manual_pause": False,
            "suspended_pids": [],
            "output_tail": [],
        }
        with self._lock:
            self.tasks.append(task)
            self._save_tasks()
            can_run_now = (
                not self.config.get("guard_enabled", True) or self.health_state == "healthy"
            )
            max_conc = max(1, int(self.config.get("max_concurrent_tasks", 1)))
            running_count = sum(1 for t in self.tasks if t["status"] == "running")
            if can_run_now and running_count < max_conc:
                self._start_task_process(task)
            else:
                reason = (
                    ", ".join(self.margin_reasons)
                    if self.margin_reasons
                    else f"límite de concurrencia ({running_count}/{max_conc})"
                )
                task["pause_reason"] = f"En cola: {reason}"
                self._record_event("queue", f"Tarea '{task_label}' encolada ({reason})")
                self._save_tasks()
            return {"ok": True, "task": task, "health_state": self.health_state}

    def task_action(self, task_id: str, action: str) -> dict[str, Any]:
        with self._lock:
            task = self._find_task(task_id)
            if not task:
                return {"ok": False, "error": "Tarea no encontrada"}
            if action == "pause" and task["status"] == "running" and task.get("pid"):
                ok, pids, err = self.proc_ctrl.suspend_tree(int(task["pid"]))
                if ok:
                    task["status"] = "paused"
                    task["manual_pause"] = True
                    task["suspended_pids"] = pids
                    task["pause_count"] = int(task.get("pause_count", 0)) + 1
                    task["pause_reason"] = "Pausa manual"
                    self._save_tasks()
                    self._record_event("pause", f"Tarea '{task['label']}' pausada manualmente")
                    return {"ok": True, "task": task}
                return {"ok": False, "error": err}
            if action == "resume" and task["status"] == "paused" and task.get("pid"):
                if self.config.get("guard_enabled", True) and self.health_state == "throttled":
                    return {
                        "ok": False,
                        "error": "No se puede reanudar mientras los recursos superen el umbral seguro",
                    }
                ok, err = self.proc_ctrl.resume_tree(int(task["pid"]), task.get("suspended_pids"))
                if ok:
                    task["status"] = "running"
                    task["manual_pause"] = False
                    task["pause_reason"] = ""
                    task["suspended_pids"] = []
                    self._save_tasks()
                    self._record_event("resume", f"Tarea '{task['label']}' reanudada manualmente")
                    return {"ok": True, "task": task}
                return {"ok": False, "error": err}
            if action == "cancel":
                if task["status"] in ("running", "paused") and task.get("pid"):
                    self.proc_ctrl.resume_tree(int(task["pid"]), task.get("suspended_pids"))
                    self.proc_ctrl.terminate_tree(int(task["pid"]))
                task["status"] = "canceled"
                task["finished_at"] = time.time()
                self._save_tasks()
                self._record_event("cancel", f"Tarea '{task['label']}' cancelada")
                return {"ok": True, "task": task}
            if action == "promote" and task["status"] == "queued":
                task["priority"] = "high"
                self._save_tasks()
                return {"ok": True, "task": task}
            if action == "remove" and task["status"] in ("completed", "failed", "canceled", "interrupted"):
                self.tasks = [t for t in self.tasks if t["id"] != task_id]
                self._save_tasks()
                return {"ok": True}
            return {"ok": False, "error": f"Acción '{action}' no válida para estado '{task['status']}'"}

    def process_action(self, pid: int, action: str) -> dict[str, Any]:
        with self._lock:
            if pid <= 4 or pid in self.collector.ancestor_pids:
                return {"ok": False, "error": "Proceso del sistema/IDE protegido"}
            live_name = self.proc_ctrl.get_process_name(pid)
            if live_name is not None:
                lname = live_name.lower()
                if lname in PROTECTED_PROCESS_NAMES or lname.startswith("language_server"):
                    return {"ok": False, "error": f"Proceso protegido: {live_name}"}
            if action == "pause":
                ok, pids, err = self.proc_ctrl.suspend_tree(pid)
                if ok:
                    name = live_name or next(
                        (
                            p["name"]
                            for p in self.latest_telemetry.get("top_processes", [])
                            if p["pid"] == pid
                        ),
                        f"PID {pid}",
                    )
                    self._paused_external[pid] = {
                        "pid": pid,
                        "name": name,
                        "paused_at": time.time(),
                        "pids": pids,
                        "reason": "Pausa manual desde panel",
                    }
                    self._record_event("pause_ext", f"Proceso {name} (PID {pid}) pausado manualmente")
                    return {"ok": True}
                return {"ok": False, "error": err}
            if action == "resume":
                info = self._paused_external.pop(pid, None)
                ok, err = self.proc_ctrl.resume_tree(pid, info.get("pids") if info else None)
                if ok:
                    self._record_event("resume_ext", f"Proceso PID {pid} reanudado manualmente")
                    return {"ok": True}
                return {"ok": False, "error": err}
            return {"ok": False, "error": f"Acción desconocida: {action}"}

    def resume_all(self) -> dict[str, Any]:
        with self._lock:
            resumed = 0
            for pid in list(self._paused_external.keys()):
                info = self._paused_external.pop(pid)
                ok, _ = self.proc_ctrl.resume_tree(pid, info.get("pids"))
                if ok:
                    resumed += 1
            for task in self.tasks:
                if task["status"] == "paused" and task.get("pid"):
                    ok, _ = self.proc_ctrl.resume_tree(int(task["pid"]), task.get("suspended_pids"))
                    if ok:
                        task["status"] = "running"
                        task["manual_pause"] = False
                        task["pause_reason"] = ""
                        task["suspended_pids"] = []
                        resumed += 1
            self._save_tasks()
            self._record_event("resume", f"Reanudación global ({resumed} elemento(s))")
            return {"ok": True, "resumed": resumed}

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            for pid, info in list(self._paused_external.items()):
                self.proc_ctrl.resume_tree(pid, info.get("pids"))
            self._paused_external.clear()
            for task in self.tasks:
                if task["status"] == "paused" and task.get("pid"):
                    self.proc_ctrl.resume_tree(int(task["pid"]), task.get("suspended_pids"))
