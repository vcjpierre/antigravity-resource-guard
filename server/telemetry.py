"""Windows telemetry collector using Win32 APIs and PDH English counters."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import json
import os
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

# Win32 constants
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2

PROTECTED_PROCESS_NAMES = {
    "system idle process",
    "system",
    "registry",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "lsaiso.exe",
    "svchost.exe",
    "winlogon.exe",
    "fontdrvhost.exe",
    "dwm.exe",
    "sihost.exe",
    "explorer.exe",
    "taskmgr.exe",
    "conhost.exe",
    "openconsole.exe",
    "audiodg.exe",
    "antigravity.exe",
    "code.exe",
    "msedgewebview2.exe",
    "searchindexer.exe",
    "msmpeng.exe",
    "memory compression",
}


class MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", w.DWORD),
        ("dwMemoryLoad", w.DWORD),
        ("ullTotalPhys", ctypes.c_uint64),
        ("ullAvailPhys", ctypes.c_uint64),
        ("ullTotalPageFile", ctypes.c_uint64),
        ("ullAvailPageFile", ctypes.c_uint64),
        ("ullTotalVirtual", ctypes.c_uint64),
        ("ullAvailVirtual", ctypes.c_uint64),
        ("ullAvailExtendedVirtual", ctypes.c_uint64),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", w.DWORD), ("dwHighDateTime", w.DWORD)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", w.DWORD),
        ("cntUsage", w.DWORD),
        ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", w.DWORD),
        ("cntThreads", w.DWORD),
        ("th32ParentProcessID", w.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", w.DWORD),
        ("szExeFile", w.WCHAR * 260),
    ]


class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", w.DWORD),
        ("PageFaultCount", w.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class PDH_FMT_COUNTERVALUE_DOUBLE(ctypes.Structure):
    _fields_ = [("CStatus", w.DWORD), ("doubleValue", ctypes.c_double)]


class PDH_FMT_COUNTERVALUE_ITEM_DOUBLE(ctypes.Structure):
    _fields_ = [("szName", w.LPWSTR), ("FmtValue", PDH_FMT_COUNTERVALUE_DOUBLE)]


def _ft_to_int(ft: FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


def _get_ancestor_pids() -> set[int]:
    """Collect our own PID and parent chain so the monitor never pauses its host."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == w.HANDLE(-1).value:
        return {os.getpid()}
    parents: dict[int, int] = {}
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                parents[pe.th32ProcessID] = pe.th32ParentProcessID
                if not kernel32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    chain = set()
    cur = os.getpid()
    for _ in range(16):
        if not cur or cur in chain:
            break
        chain.add(cur)
        cur = parents.get(cur, 0)
    return chain


@dataclass
class TelemetryCollector:
    """Collects CPU, RAM, GPU, temperature, and heavy-process telemetry on Windows."""

    cpu_count: int = field(default_factory=lambda: os.cpu_count() or 1)
    ancestor_pids: set[int] = field(default_factory=_get_ancestor_pids)
    _nvidia_smi: str | None = field(default_factory=lambda: shutil.which("nvidia-smi"))
    _gpu_name: str = "GPU integrada / sistema"
    _prev_sys_times: tuple[int, int, int] | None = None
    _prev_proc_times: dict[int, tuple[int, int, float]] = field(default_factory=dict)
    _pdh_query: Any = None
    _pdh_counters: dict[str, Any] = field(default_factory=dict)
    _lhm_last_check: float = 0.0
    _lhm_available: bool | None = None
    _temp_probe_last: float = 0.0
    _cached_wmi_temp: tuple[float | None, str, str] = (None, "none", "")

    def __post_init__(self) -> None:
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._psapi = ctypes.WinDLL("psapi", use_last_error=True)
        self._pdh = ctypes.WinDLL("pdh", use_last_error=True)
        self._init_pdh()
        self._detect_gpu_name()
        self._read_sys_cpu_fallback()
        self._sample_pdh()

    def _init_pdh(self) -> None:
        q = w.HANDLE()
        if self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(q)) != 0:
            return
        self._pdh_query = q
        counter_paths = {
            "cpu": r"\Processor(_Total)\% Processor Time",
            "cpu_perf": r"\Processor Information(_Total)\% Processor Performance",
            "gpu_eng": r"\GPU Engine(*)\Utilization Percentage",
            "gpu_mem_ded": r"\GPU Adapter Memory(*)\Dedicated Usage",
            "gpu_mem_shr": r"\GPU Adapter Memory(*)\Shared Usage",
            "temp_hp": r"\Thermal Zone Information(*)\High Precision Temperature",
            "temp": r"\Thermal Zone Information(*)\Temperature",
        }
        for key, path in counter_paths.items():
            c = w.HANDLE()
            if self._pdh.PdhAddEnglishCounterW(q, path, 0, ctypes.byref(c)) == 0:
                self._pdh_counters[key] = c

    def _read_pdh_array(self, handle: Any) -> list[tuple[str, float]]:
        buf_sz = w.DWORD(0)
        cnt = w.DWORD(0)
        rc = self._pdh.PdhGetFormattedCounterArrayW(
            handle, PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(cnt), None
        )
        if (rc & 0xFFFFFFFF) != PDH_MORE_DATA or buf_sz.value == 0:
            return []
        buf = (ctypes.c_byte * buf_sz.value)()
        rc = self._pdh.PdhGetFormattedCounterArrayW(
            handle, PDH_FMT_DOUBLE, ctypes.byref(buf_sz), ctypes.byref(cnt), buf
        )
        if rc != 0:
            return []
        items = ctypes.cast(buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_DOUBLE))
        result: list[tuple[str, float]] = []
        for i in range(cnt.value):
            val = items[i].FmtValue
            if val.CStatus == 0:
                result.append((items[i].szName or "", float(val.doubleValue)))
        return result

    def _sample_pdh(self) -> dict[str, list[tuple[str, float]]]:
        if not self._pdh_query:
            return {}
        if self._pdh.PdhCollectQueryData(self._pdh_query) != 0:
            return {}
        out: dict[str, list[tuple[str, float]]] = {}
        for key, handle in self._pdh_counters.items():
            vals = self._read_pdh_array(handle)
            if vals:
                out[key] = vals
        return out

    def _detect_gpu_name(self) -> None:
        if self._nvidia_smi:
            try:
                res = subprocess.run(
                    [self._nvidia_smi, "--query-gpu=name", "--format=csv,noheader"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if res.returncode == 0 and res.stdout.strip():
                    self._gpu_name = res.stdout.strip().splitlines()[0].strip()
                    return
            except Exception:
                pass
        try:
            res = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "(Get-CimInstance Win32_VideoController | Select-Object -First 1 -ExpandProperty Name)",
                ],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode == 0 and res.stdout.strip():
                self._gpu_name = res.stdout.strip().splitlines()[-1].strip()
        except Exception:
            pass

    def _read_sys_cpu_fallback(self) -> float:
        idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
        if not self._kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            return 0.0
        i_val, k_val, u_val = _ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user)
        prev = self._prev_sys_times
        self._prev_sys_times = (i_val, k_val, u_val)
        if not prev:
            return 0.0
        di = i_val - prev[0]
        dk = k_val - prev[1]
        du = u_val - prev[2]
        total = dk + du
        if total <= 0:
            return 0.0
        busy = max(0, total - di)
        return min(100.0, max(0.0, (busy / total) * 100.0))

    def _read_memory(self) -> dict[str, Any]:
        ms = MEMORYSTATUSEX()
        ms.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        self._kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
        total_bytes = ms.ullTotalPhys
        avail_bytes = ms.ullAvailPhys
        used_bytes = max(0, total_bytes - avail_bytes)
        return {
            "percent": round(float(ms.dwMemoryLoad), 1),
            "total_gb": round(total_bytes / (1024**3), 2),
            "used_gb": round(used_bytes / (1024**3), 2),
            "avail_gb": round(avail_bytes / (1024**3), 2),
            "total_mb": round(total_bytes / (1024**2), 0),
        }

    def _read_nvidia(self) -> dict[str, Any] | None:
        if not self._nvidia_smi:
            return None
        try:
            res = subprocess.run(
                [
                    self._nvidia_smi,
                    "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=1.5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if res.returncode != 0 or not res.stdout.strip():
                return None
            parts = [p.strip() for p in res.stdout.strip().splitlines()[0].split(",")]
            if len(parts) < 5:
                return None
            return {
                "name": parts[0],
                "gpu_percent": float(parts[1]),
                "vram_used_mb": float(parts[2]),
                "vram_total_mb": float(parts[3]),
                "temp_c": float(parts[4]),
            }
        except Exception:
            return None

    def _read_lhm_http(self) -> float | None:
        now = time.monotonic()
        if self._lhm_available is False and (now - self._lhm_last_check) < 15.0:
            return None
        self._lhm_last_check = now
        try:
            with urllib.request.urlopen("http://127.0.0.1:8085/data.json", timeout=0.25) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            self._lhm_available = True
            temps: list[float] = []

            def walk(node: dict[str, Any]) -> None:
                text = str(node.get("Text", "")).lower()
                val_str = str(node.get("Value", ""))
                if ("°c" in val_str.lower() or " c" in val_str.lower()) and (
                    "package" in text or "core" in text or "cpu" in text or "gpu" in text
                ):
                    num = "".join(
                        ch for ch in val_str.split()[0].replace(",", ".") if ch.isdigit() or ch == "."
                    )
                    if num:
                        v = float(num)
                        if 10.0 <= v <= 120.0:
                            temps.append(v)
                for child in node.get("Children", []) or []:
                    if isinstance(child, dict):
                        walk(child)

            walk(data)
            return round(max(temps), 1) if temps else None
        except Exception:
            self._lhm_available = False
            return None

    def _read_temperature(
        self, pdh_data: dict[str, list[tuple[str, float]]], nvidia_data: dict[str, Any] | None
    ) -> dict[str, Any]:
        for key in ("temp_hp", "temp"):
            samples = pdh_data.get(key)
            if samples:
                temps_c: list[float] = []
                for _, raw in samples:
                    if raw > 2000:
                        c = (raw / 10.0) - 273.15
                    elif raw > 200:
                        c = raw - 273.15
                    else:
                        c = raw
                    if 5.0 <= c <= 125.0:
                        temps_c.append(c)
                if temps_c:
                    return {
                        "available": True,
                        "temp_c": round(max(temps_c), 1),
                        "source": "acpi_pdh",
                        "note": "Zona térmica ACPI de Windows",
                    }

        lhm_temp = self._read_lhm_http()
        if lhm_temp is not None:
            return {
                "available": True,
                "temp_c": lhm_temp,
                "source": "librehardwaremonitor",
                "note": "LibreHardwareMonitor",
            }

        if nvidia_data and nvidia_data.get("temp_c") is not None:
            return {
                "available": True,
                "temp_c": round(float(nvidia_data["temp_c"]), 1),
                "source": "nvidia_smi",
                "note": "Sensor térmico GPU NVIDIA",
            }

        now = time.monotonic()
        if (now - self._temp_probe_last) > 12.0:
            self._temp_probe_last = now
            self._cached_wmi_temp = self._probe_wmi_temperature()

        temp_c, source, note = self._cached_wmi_temp
        if temp_c is not None:
            return {
                "available": True,
                "temp_c": temp_c,
                "source": source,
                "note": note,
            }

        return {
            "available": False,
            "temp_c": None,
            "source": "none",
            "note": "Sensor térmico no expuesto en modo usuario; inicia LibreHardwareMonitor si deseas lectura exacta.",
        }

    def _probe_wmi_temperature(self) -> tuple[float | None, str, str]:
        script = (
            "$t=(Get-CimInstance -Namespace root/LibreHardwareMonitor -ClassName Sensor -EA SilentlyContinue | "
            "Where-Object {$_.SensorType -eq 'Temperature'} | Measure-Object Value -Maximum).Maximum; "
            "if($t){'lhm:'+$t; exit}; "
            "$t=(Get-CimInstance -Namespace root/OpenHardwareMonitor -ClassName Sensor -EA SilentlyContinue | "
            "Where-Object {$_.SensorType -eq 'Temperature'} | Measure-Object Value -Maximum).Maximum; "
            "if($t){'ohm:'+$t; exit}; "
            "$t=(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -EA SilentlyContinue | "
            "Measure-Object CurrentTemperature -Maximum).Maximum; "
            "if($t){'acpi:'+([math]::Round(($t/10.0)-273.15,1)); exit}"
        )
        try:
            res = subprocess.run(
                ["powershell", "-NoProfile", "-Command", script],
                capture_output=True,
                text=True,
                timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            line = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
            if ":" in line:
                src, val = line.split(":", 1)
                c = float(val.replace(",", "."))
                if 5.0 <= c <= 125.0:
                    return round(c, 1), src, f"Sensor WMI ({src.upper()})"
        except Exception:
            pass
        return None, "none", ""

    def _parse_gpu(
        self, pdh_data: dict[str, list[tuple[str, float]]], nvidia_data: dict[str, Any] | None
    ) -> tuple[dict[str, Any], dict[int, float]]:
        per_pid_gpu: dict[int, float] = {}
        engine_totals: dict[str, float] = {}

        for inst, val in pdh_data.get("gpu_eng", []):
            if val <= 0:
                continue
            parts = inst.split("_")
            pid = None
            engtype = "other"
            if len(parts) >= 2 and parts[0] == "pid":
                try:
                    pid = int(parts[1])
                except ValueError:
                    pid = None
            if "engtype" in parts:
                idx = parts.index("engtype")
                if idx + 1 < len(parts):
                    engtype = "_".join(parts[idx + 1 :])
            engine_totals[engtype] = engine_totals.get(engtype, 0.0) + val
            if pid is not None:
                per_pid_gpu[pid] = min(100.0, per_pid_gpu.get(pid, 0.0) + val)

        gpu_pct = min(100.0, max(engine_totals.values(), default=0.0))
        if nvidia_data and nvidia_data.get("gpu_percent") is not None:
            gpu_pct = max(gpu_pct, float(nvidia_data["gpu_percent"]))

        ded_mb = sum(v for _, v in pdh_data.get("gpu_mem_ded", [])) / (1024**2)
        shr_mb = sum(v for _, v in pdh_data.get("gpu_mem_shr", [])) / (1024**2)
        if nvidia_data:
            ded_mb = max(ded_mb, float(nvidia_data.get("vram_used_mb", 0.0)))

        return (
            {
                "name": self._gpu_name,
                "percent": round(gpu_pct, 1),
                "dedicated_mb": round(ded_mb, 1),
                "shared_mb": round(shr_mb, 1),
            },
            {k: round(v, 1) for k, v in per_pid_gpu.items()},
        )

    def _collect_processes(
        self, per_pid_gpu: dict[int, float], total_mem_mb: float, paused_pids: set[int]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        snap = self._kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == w.HANDLE(-1).value:
            return [], []

        now = time.monotonic()
        raw_procs: list[tuple[int, int, str, int]] = []
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if self._kernel32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    raw_procs.append(
                        (
                            int(pe.th32ProcessID),
                            int(pe.th32ParentProcessID),
                            str(pe.szExeFile),
                            int(pe.cntThreads),
                        )
                    )
                    if not self._kernel32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            self._kernel32.CloseHandle(snap)

        seen_pids: set[int] = set()
        entries: list[dict[str, Any]] = []
        for pid, ppid, name, threads in raw_procs:
            if pid in (0, 4):
                continue
            seen_pids.add(pid)
            cpu_pct = 0.0
            ram_mb = 0.0
            h_proc = self._kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, pid
            )
            if not h_proc:
                h_proc = self._kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if h_proc:
                try:
                    c_ft, e_ft, k_ft, u_ft = FILETIME(), FILETIME(), FILETIME(), FILETIME()
                    if self._kernel32.GetProcessTimes(
                        h_proc,
                        ctypes.byref(c_ft),
                        ctypes.byref(e_ft),
                        ctypes.byref(k_ft),
                        ctypes.byref(u_ft),
                    ):
                        proc_100ns = _ft_to_int(k_ft) + _ft_to_int(u_ft)
                        prev = self._prev_proc_times.get(pid)
                        self._prev_proc_times[pid] = (proc_100ns, _ft_to_int(c_ft), now)
                        if prev and prev[1] == _ft_to_int(c_ft):
                            dt = now - prev[2]
                            if dt > 0.05:
                                d_cpu_sec = (proc_100ns - prev[0]) / 1e7
                                cpu_pct = min(
                                    100.0, max(0.0, (d_cpu_sec / (dt * self.cpu_count)) * 100.0)
                                )
                    pmc = PROCESS_MEMORY_COUNTERS()
                    pmc.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
                    if self._psapi.GetProcessMemoryInfo(h_proc, ctypes.byref(pmc), pmc.cb):
                        ram_mb = pmc.WorkingSetSize / (1024**2)
                finally:
                    self._kernel32.CloseHandle(h_proc)

            gpu_pct = per_pid_gpu.get(pid, 0.0)
            mem_pct = (ram_mb / total_mem_mb * 100.0) if total_mem_mb > 0 else 0.0
            score = cpu_pct * 1.1 + gpu_pct * 0.9 + mem_pct * 0.8
            lname = name.lower()
            is_protected = (
                lname in PROTECTED_PROCESS_NAMES
                or pid in self.ancestor_pids
                or lname.startswith("language_server")
            )
            is_heavy = cpu_pct >= 12.0 or gpu_pct >= 15.0 or ram_mb >= 700.0
            entries.append(
                {
                    "pid": pid,
                    "ppid": ppid,
                    "name": name,
                    "threads": threads,
                    "cpu_percent": round(cpu_pct, 1),
                    "gpu_percent": round(gpu_pct, 1),
                    "ram_mb": round(ram_mb, 1),
                    "score": round(score, 1),
                    "is_heavy": is_heavy,
                    "protected": is_protected,
                    "paused": pid in paused_pids,
                }
            )

        for stale in list(self._prev_proc_times.keys()):
            if stale not in seen_pids:
                del self._prev_proc_times[stale]

        entries.sort(key=lambda x: x["score"], reverse=True)
        heavy_only = [p for p in entries if p["is_heavy"] or p["paused"]][:15]
        top_all = entries[:15]
        return heavy_only, top_all

    def sample(self, paused_pids: set[int] | None = None) -> dict[str, Any]:
        paused = paused_pids or set()
        pdh_data = self._sample_pdh()
        mem = self._read_memory()
        nvidia = self._read_nvidia()

        cpu_samples = pdh_data.get("cpu")
        if cpu_samples:
            cpu_pct = round(min(100.0, max(0.0, cpu_samples[0][1])), 1)
            self._read_sys_cpu_fallback()
        else:
            cpu_pct = round(self._read_sys_cpu_fallback(), 1)

        perf_samples = pdh_data.get("cpu_perf")
        cpu_perf_pct = round(perf_samples[0][1], 1) if perf_samples else None

        gpu, per_pid_gpu = self._parse_gpu(pdh_data, nvidia)
        temp = self._read_temperature(pdh_data, nvidia)
        heavy_procs, top_procs = self._collect_processes(per_pid_gpu, mem["total_mb"], paused)

        return {
            "timestamp": time.time(),
            "cpu": {
                "percent": cpu_pct,
                "cores": self.cpu_count,
                "perf_percent": cpu_perf_pct,
            },
            "memory": mem,
            "gpu": gpu,
            "temperature": temp,
            "heavy_processes": heavy_procs,
            "top_processes": top_procs,
        }
