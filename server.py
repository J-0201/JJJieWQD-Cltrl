# -*- coding: utf-8 -*-
"""JJJieWQD-Cltrl — local Abaqus automation console.

Multi-project monitor with on-demand ODB snapshot viewing and a run-control
layer for *new* Abaqus jobs: existing jobs stay read-only, while jobs launched
by this app can be paused with on-disk restart checkpoints and resumed with
``abaqus recover``.  It never modifies or terminates uncontrolled solver jobs.
"""
from __future__ import annotations

import array as _array_mod
import csv
import ctypes
import hashlib
import html as html_lib
import io
import json
import math
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
import zipfile
from collections import OrderedDict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

try:
    import export_engine
    import analysis_charts as ac
    import run_control
    from analysis_charts import ChartUnavailable
except Exception as _export_engine_exc:  # pragma: no cover
    export_engine = None
    ac = None
    run_control = None
    _EXPORT_ENGINE_IMPORT_ERROR = repr(_export_engine_exc)
    class ChartUnavailable(Exception):
        pass
else:
    _EXPORT_ENGINE_IMPORT_ERROR = ""

APP_HOME = Path(os.environ.get("FEA_CONSOLE_HOME") or Path(__file__).resolve().parent)
ROOT = APP_HOME
INDEX_FILE = Path(os.environ.get("FEA_CONSOLE_INDEX") or (ROOT / "index.html"))
MOBILE_FILE = Path(os.environ.get("FEA_CONSOLE_MOBILE") or (ROOT / "mobile.html"))
CONFIG_FILE = Path(os.environ.get("FEA_CONSOLE_CONFIG") or (ROOT / "projects.json"))
DEFAULT_PROJECT_PATH = (
    os.environ.get("ABAQUS_PROJECT_DIR")
    or str(Path.home() / "AbaqusProjects")
)


def _detect_abaqus_cmd() -> Path:
    """Locate the Abaqus command launcher without hard-coding a user path."""
    env_cmd = os.environ.get("ABAQUS_CMD")
    if env_cmd:
        return Path(env_cmd)
    for name in ("abaqus", "abq2026", "abq2025", "abq2024", "abq2023"):
        found = shutil.which(name)
        if found:
            return Path(found)
    for drive in ("C:", "D:", "E:"):
        for version in ("abq2026", "abq2025", "abq2024", "abq2023"):
            candidate = Path(f"{drive}\\SIMULIA\\Commands\\{version}.bat")
            if candidate.exists():
                return candidate
    return Path("abaqus")


ABAQUS_CMD = _detect_abaqus_cmd()
HOST = os.environ.get("FEA_CONSOLE_HOST") or "127.0.0.1"
PORT = int(os.environ.get("RHFP_CONSOLE_PORT", "8765"))
_MOBILE_LOCK = threading.RLock()
_MOBILE_HTTPD = None
_MOBILE_THREAD = None
H0_DEFAULT = 6.1
TARGET_STRAIN_DEFAULT = 0.10

NUM = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[Ee][-+]?\d+)?"
JOB_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MAX_SCAN_DEPTH = 3
CONFIG_LOCK = threading.RLock()
_SIM_LOCK = threading.RLock()

# Small, bounded metadata caches.  They keep only parsed scalar dictionaries
# (a few KB per job), keyed by file mtime/size so changed solver files are
# re-read automatically.  No file contents or curves are retained in memory.
_STAT_CACHE_LOCK = threading.RLock()
_STA_PARSE_CACHE = OrderedDict()   # path -> ((mtime_ns, size), dict)
_INP_PARSE_CACHE = OrderedDict()   # (path, h0) -> ((mtime_ns, size), dict)
_HEIGHT_HINT_CACHE = OrderedDict() # (mesh path, mtime_ns, size) -> height_mm | None
_STA_PARSE_CACHE_MAX = 512
_INP_PARSE_CACHE_MAX = 256
_HEIGHT_HINT_CACHE_MAX = 128

# Sidebar project-summary cache (jobs/error/running counts).  Served stale
# while a single background refresh runs, so switching projects never waits
# for all five project directories to be rescanned.
_SUMMARY_LOCK = threading.RLock()
_SUMMARY_CACHE = OrderedDict()      # project id -> (ts, signature, summary dict)
_SUMMARY_BG = set()
_SUMMARY_TTL = 10.0

PS_PROCESS = r"""
$ErrorActionPreference='SilentlyContinue';
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;
Get-CimInstance Win32_Process |
  Where-Object { ($_.Name -match 'explicit|standard|ABQ|SMALauncher|SMAPython|abaqus') -or ($_.CommandLine -match 'RHFP|run_validation_mesh_speed') } |
  Select-Object ProcessId,ParentProcessId,Name,CommandLine,CreationDate |
  ConvertTo-Json -Depth 3 -Compress
"""

PS_FOLDER_DIALOG = r"""
$ErrorActionPreference='SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[Console]::OutputEncoding=[System.Text.Encoding]::UTF8
$owner = New-Object System.Windows.Forms.Form
$owner.Text = '选择项目目录'
$owner.TopMost = $true
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1,1)
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = 'None'
$owner.Opacity = 0
$owner.Show()
$owner.Activate()
$d = New-Object System.Windows.Forms.FolderBrowserDialog
$d.Description = '选择 Abaqus 仿真项目目录（包含 INP / STA / ODB 的目录）'
$d.ShowNewFolderButton = $false
$result = $d.ShowDialog($owner)
$owner.Close()
if ($result -eq [System.Windows.Forms.DialogResult]::OK) {
    Write-Output $d.SelectedPath
}
"""


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# Local host monitor (CPU / memory / GPU / disk) for the status bar
# ---------------------------------------------------------------------------

_SYS_LOCK = threading.RLock()
_CPU_PREV = None
_GPU_CACHE = {"ts": 0.0, "data": None}
_GPU_NAME_CACHE = None
_CPU_NAME_CACHE = None


def _cpu_read_times():
    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    idle, kernel, user = FILETIME(), FILETIME(), FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    ):
        raise OSError("GetSystemTimes failed")

    def q(ft):
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

    return q(idle), q(kernel), q(user)


def system_cpu_percent():
    global _CPU_PREV
    if os.name != "nt":
        try:
            load = os.getloadavg()[0] / max(os.cpu_count() or 1, 1) * 100.0
            return round(max(0.0, min(100.0, load)), 1)
        except Exception:
            return None
    with _SYS_LOCK:
        try:
            cur = _cpu_read_times()
            prev = _CPU_PREV
            if prev is None:
                _CPU_PREV = cur
                time.sleep(0.12)
                cur = _cpu_read_times()
                prev = _CPU_PREV
            idle_d = max(0, cur[0] - prev[0])
            total_d = max(0, (cur[1] - prev[1]) + (cur[2] - prev[2]))
            _CPU_PREV = cur
            if total_d <= 0:
                return 0.0
            pct = (1.0 - idle_d / total_d) * 100.0
            return round(max(0.0, min(100.0, pct)), 1)
        except Exception:
            return None


def system_cpu_name() -> str:
    global _CPU_NAME_CACHE
    if _CPU_NAME_CACHE is not None:
        return _CPU_NAME_CACHE
    name = ""
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                name = str(val).strip()
        except Exception:
            name = ""
    if not name:
        name = platform.processor() or "CPU"
    _CPU_NAME_CACHE = name
    return name


def system_memory() -> dict:
    if os.name != "nt":
        return {"total_gb": None, "used_gb": None, "available_gb": None, "percent": None}
    try:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            raise OSError("GlobalMemoryStatusEx failed")
        total = stat.ullTotalPhys / (1024.0 ** 3)
        available = stat.ullAvailPhys / (1024.0 ** 3)
        used = max(0.0, total - available)
        return {
            "total_gb": round(total, 2),
            "used_gb": round(used, 2),
            "available_gb": round(available, 2),
            "percent": round(used / total * 100.0, 1) if total else None,
        }
    except Exception:
        return {"total_gb": None, "used_gb": None, "available_gb": None, "percent": None}


def _fallback_gpu_name() -> str:
    global _GPU_NAME_CACHE
    if _GPU_NAME_CACHE is not None:
        return _GPU_NAME_CACHE
    if os.name != "nt":
        _GPU_NAME_CACHE = ""
        return ""
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        "Get-CimInstance Win32_VideoController | "
        "Where-Object { $_.Name -notmatch 'Virtual|Basic|Remote|Oray|MuMu|GameViewer|Parsec|Display' } | "
        "Select-Object -First 1 -ExpandProperty Name"
    )
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            capture_output=True, timeout=4.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        _GPU_NAME_CACHE = out.splitlines()[-1].strip() if out else ""
    except Exception:
        _GPU_NAME_CACHE = ""
    return _GPU_NAME_CACHE


def _nvidia_smi_status():
    exe = shutil.which("nvidia-smi")
    if not exe and Path(r"C:\Windows\System32\nvidia-smi.exe").exists():
        exe = r"C:\Windows\System32\nvidia-smi.exe"
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [
                exe,
                "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True, timeout=2.5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            text=True, encoding="utf-8", errors="replace",
        )
        if proc.returncode != 0:
            return None
        lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        if not lines:
            return None
        vals = [x.strip() for x in lines[0].split(",")]
        if len(vals) < 5:
            return None
        name = vals[0]
        util = to_float(vals[1])
        mem_used = to_float(vals[2])
        mem_total = to_float(vals[3])
        temp = to_float(vals[4])
        mem_percent = round(mem_used / mem_total * 100.0, 1) if (mem_used is not None and mem_total) else None
        return {
            "available": True,
            "name": name,
            "percent": round(util, 1) if util is not None else None,
            "mem_used_mb": round(mem_used, 0) if mem_used is not None else None,
            "mem_total_mb": round(mem_total, 0) if mem_total is not None else None,
            "mem_percent": mem_percent,
            "temp_c": round(temp, 0) if temp is not None else None,
            "source": "nvidia-smi",
        }
    except Exception:
        return None


def system_gpu() -> dict:
    global _GPU_CACHE
    now = time.time()
    with _SYS_LOCK:
        cached = _GPU_CACHE.get("data")
        if cached is not None and now - float(_GPU_CACHE.get("ts") or 0.0) < 3.0:
            return cached
    data = _nvidia_smi_status()
    if data is None:
        data = {
            "available": False,
            "name": _fallback_gpu_name() or "未检测到 GPU",
            "percent": None,
            "mem_used_mb": None,
            "mem_total_mb": None,
            "mem_percent": None,
            "temp_c": None,
            "source": "fallback",
        }
    with _SYS_LOCK:
        _GPU_CACHE = {"ts": time.time(), "data": data}
    return data


def system_disks() -> dict:
    disks = {}
    for drive in ("C:", "F:"):
        root = drive + "\\"
        try:
            if not os.path.exists(root):
                continue
            usage = shutil.disk_usage(root)
            total = usage.total / (1024.0 ** 3)
            free = usage.free / (1024.0 ** 3)
            disks[drive] = {
                "total_gb": round(total, 1),
                "free_gb": round(free, 1),
                "used_percent": round((total - free) / total * 100.0, 1) if total else None,
            }
        except Exception:
            continue
    return disks


def system_status() -> dict:
    return {
        "ok": True,
        "ts": now_iso(),
        "timestamp": time.time(),
        "host": platform.node(),
        "cpu": {
            "percent": system_cpu_percent(),
            "name": system_cpu_name(),
            "logical": os.cpu_count() or 0,
        },
        "memory": system_memory(),
        "gpu": system_gpu(),
        "disks": system_disks(),
    }


def read_tail(path: Path, max_bytes: int = 800_000) -> str:
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            data = f.read()
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def to_float(value, default=None):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except Exception:
        return default


def smooth_step(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * x * (10.0 - 15.0 * x + 6.0 * x * x)


def parse_wall_seconds(text: str):
    m = re.fullmatch(r"\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text or "")
    if not m:
        return None
    h, minute, sec = m.groups()
    return int(h) * 3600 + int(minute) * 60 + float(sec)


def stamp_mtime(path: Path):
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _file_stat_sig(path: Path):
    """Return a cheap change signature for a file, or None when missing."""
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except Exception:
        return None


def _parse_cache_lookup(cache, key, sig):
    with _STAT_CACHE_LOCK:
        entry = cache.get(key)
        if entry is not None and entry[0] == sig:
            cache.move_to_end(key)
            return dict(entry[1])
    return None


def _parse_cache_store(cache, key, sig, value, max_items):
    with _STAT_CACHE_LOCK:
        cache[key] = (sig, dict(value))
        cache.move_to_end(key)
        while len(cache) > max_items:
            cache.popitem(last=False)


# ---------------------------------------------------------------------------
# Project registry
# ---------------------------------------------------------------------------

def default_projects() -> list:
    return [{
        "id": "default_project",
        "name": "Abaqus 项目",
        "path": str(Path(DEFAULT_PROJECT_PATH)),
        "height_mm": H0_DEFAULT,
        "height_source": "默认值",
        "note": "请点击“添加本地项目”登记自己的 Abaqus 作业目录",
        "added_at": now_iso(),
    }]


def load_projects() -> list:
    with CONFIG_LOCK:
        if not CONFIG_FILE.exists():
            projects = default_projects()
            save_projects(projects)
            return projects
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                data = data.get("projects", [])
            if not isinstance(data, list) or not data:
                raise ValueError("empty")
            clean = []
            for p in data:
                if not isinstance(p, dict) or not p.get("path"):
                    continue
                raw_path = os.path.expandvars(os.path.expanduser(str(p["path"]).strip()))
                if raw_path and not os.path.isabs(raw_path):
                    # Relative paths in hand-written/demo configs resolve against
                    # the registry file's folder, not the shell working directory.
                    raw_path = str((CONFIG_FILE.parent / raw_path).resolve())
                if not raw_path:
                    continue
                clean.append({
                    "id": str(p.get("id") or make_project_id(raw_path, p.get("name", ""))),
                    "name": str(p.get("name") or Path(raw_path).name or raw_path),
                    "path": raw_path,
                    "height_mm": float(p.get("height_mm") or H0_DEFAULT),
                    "height_source": str(p.get("height_source") or ""),
                    "note": str(p.get("note") or ""),
                    "added_at": str(p.get("added_at") or now_iso()),
                })
            if clean:
                return clean
        except Exception:
            pass
        projects = default_projects()
        save_projects(projects)
        return projects


def save_projects(projects: list) -> None:
    with CONFIG_LOCK:
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"projects": projects}, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_FILE)


def make_project_id(path_text: str, name: str = "") -> str:
    base = re.sub(r"[^a-zA-Z0-9]+", "_", (name or Path(path_text).name or "project")).strip("_").lower() or "project"
    digest = hashlib.sha1(os.path.normcase(os.path.abspath(path_text)).encode("utf-8", errors="ignore")).hexdigest()[:6]
    return f"{base[:18]}_{digest}"


def get_project(project_id: str | None) -> dict | None:
    projects = load_projects()
    if project_id:
        for p in projects:
            if p["id"] == project_id:
                return p
    return projects[0] if projects else None


def add_project(payload: dict) -> dict:
    raw_path = str(payload.get("path") or "").strip().strip('"').strip("'")
    if not raw_path:
        raise ValueError("请填写本地项目目录")
    raw_path = os.path.expandvars(os.path.expanduser(raw_path))
    p = Path(raw_path)
    if not p.exists() or not p.is_dir():
        raise ValueError(f"目录不存在：{raw_path}")
    p = p.resolve()
    path_text = str(p)

    name = str(payload.get("name") or "").strip() or p.name or path_text
    raw_height = payload.get("height_mm")
    height_source = str(payload.get("height_source") or "").strip()
    if raw_height is None or str(raw_height).strip() == "":
        detected = detect_project_height(p)
        height = to_float(detected.get("height_mm"), None)
        if height is None or height <= 0:
            height = H0_DEFAULT
            height_source = height_source or "默认值（未识别到模型高度）"
        else:
            height_source = height_source or str(detected.get("source") or "自动识别")
    else:
        height = to_float(raw_height, H0_DEFAULT)
        height_source = height_source or "手动填写"
    if height is None or height <= 0:
        raise ValueError("初始高度 H0 必须为正数")
    note = str(payload.get("note") or "").strip()

    projects = load_projects()
    for existing in projects:
        try:
            if os.path.normcase(str(Path(existing["path"]).resolve())) == os.path.normcase(path_text):
                return existing
        except Exception:
            continue
    new_id = make_project_id(path_text, name)
    while any(x["id"] == new_id for x in projects):
        new_id += "_2"
    project = {
        "id": new_id,
        "name": name,
        "path": path_text,
        "height_mm": float(height),
        "height_source": height_source,
        "note": note,
        "added_at": now_iso(),
    }
    projects.append(project)
    save_projects(projects)
    return project


def remove_project(project_id: str) -> bool:
    projects = load_projects()
    kept = [p for p in projects if p["id"] != project_id]
    if len(kept) == len(projects):
        return False
    save_projects(kept)
    _invalidate_summary(project_id)
    return True


def update_project_height(project_id: str, height_mm) -> dict:
    """Persist a user-edited initial height H0 for one project."""
    project_id = str(project_id or "").strip()
    height = to_float(height_mm, None)
    if not project_id:
        raise ValueError("缺少项目 ID")
    if height is None or not math.isfinite(height) or height <= 0:
        raise ValueError("初始高度 H0 必须为正数")
    projects = load_projects()
    for p in projects:
        if p["id"] == project_id:
            old_h0 = float(p.get("height_mm") or H0_DEFAULT)
            if abs(old_h0 - float(height)) < 1e-12:
                return p
            p["height_mm"] = float(height)
            p["height_source"] = "手动修改"
            save_projects(projects)
            _invalidate_summary(project_id)
            try:
                if export_engine is not None:
                    export_engine.clear_context_cache()
            except Exception:
                pass
            return p
    raise ValueError("未找到项目")


def _invalidate_summary(project_id: str | None = None) -> None:
    with _SUMMARY_LOCK:
        if project_id is None:
            _SUMMARY_CACHE.clear()
        else:
            _SUMMARY_CACHE.pop(project_id, None)


def _summary_sig(p: dict) -> tuple:
    return (p.get("path"), p.get("name"), p.get("id"))


def _compute_project_summary(p: dict) -> dict:
    path = Path(p["path"])
    exists = path.exists() and path.is_dir()
    jobs_count = 0
    running = 0
    paused = 0
    errors = 0
    if exists:
        try:
            scan = scan_project_files(path)
            jobs_count = len(scan["jobs"])
            active = active_jobs(query_processes())
            records = run_control.list_records(p["id"]) if run_control is not None else {}
            for name, info in scan["jobs"].items():
                jb_dir = Path(info["dir"])
                rel = rel_dir_from_root(path, jb_dir)
                rec = records.get(name)
                if rec and rec.get("dir") != rel:
                    rec = None
                if rec is not None:
                    rec = run_control.reconcile_record(path, rec)
                sta = parse_sta(jb_dir, name)
                if rec is not None and rec.get("state") in ("paused", "pausing", "frozen") and not sta["success"]:
                    paused += 1
                elif name in active and not sta["success"]:
                    running += 1
                elif rec is not None and rec.get("state") == "completed" and sta["success"]:
                    pass
                elif sta["exists"] and (sta["failed_marker"] or not sta["success"]):
                    errors += 1
        except Exception:
            pass
    return {
        "id": p["id"], "name": p["name"], "path": p["path"], "height_mm": p["height_mm"],
        "height_source": p.get("height_source", ""),
        "note": p.get("note", ""), "path_exists": exists, "jobs_count": jobs_count,
        "running_count": running, "paused_count": paused, "error_count": errors,
    }


def _store_summary(p: dict, summary: dict) -> None:
    key = str(p.get("id") or p.get("path") or "")
    if not key:
        return
    with _SUMMARY_LOCK:
        if len(_SUMMARY_CACHE) > 64:
            _SUMMARY_CACHE.clear()
        _SUMMARY_CACHE[key] = (time.time(), _summary_sig(p), dict(summary))


def _refresh_summary_bg(p: dict, key: str, sig: tuple) -> None:
    try:
        data = _compute_project_summary(p)
        with _SUMMARY_LOCK:
            cur = _SUMMARY_CACHE.get(key)
            # If the project was removed/edited while refreshing, do not resurrect it.
            if cur is not None and cur[1] == sig:
                _SUMMARY_CACHE[key] = (time.time(), sig, dict(data))
    finally:
        with _SUMMARY_LOCK:
            _SUMMARY_BG.discard(key)


def project_summary(p: dict) -> dict:
    """Cached sidebar summary; stale entries are served while refreshed in background."""
    key = str(p.get("id") or p.get("path") or "")
    sig = _summary_sig(p)
    now = time.time()
    with _SUMMARY_LOCK:
        entry = _SUMMARY_CACHE.get(key)
    if entry is not None and entry[1] == sig:
        age = now - float(entry[0] or 0.0)
        if age < _SUMMARY_TTL:
            return dict(entry[2])
        with _SUMMARY_LOCK:
            start = key not in _SUMMARY_BG
            if start:
                _SUMMARY_BG.add(key)
        if start:
            threading.Thread(
                target=_refresh_summary_bg, args=(dict(p), key, sig),
                name="fea-summary-refresh", daemon=True,
            ).start()
        return dict(entry[2])
    data = _compute_project_summary(p)
    _store_summary(p, data)
    return dict(data)


def project_summaries(projects: list) -> list:
    return [project_summary(p) for p in projects]


def record_summary_from_overview(project: dict, overview: dict) -> None:
    """Refresh the selected project's badge counts from its just-computed overview."""
    counts = overview.get("counts") or {}
    jobs = overview.get("jobs") or []
    summary = {
        "id": project["id"], "name": project["name"], "path": project["path"],
        "height_mm": project["height_mm"], "height_source": project.get("height_source", ""),
        "note": project.get("note", ""),
        "path_exists": Path(project["path"]).is_dir(),
        "jobs_count": len(jobs),
        "running_count": int(counts.get("running") or 0),
        "error_count": int(counts.get("failed") or 0) + int(counts.get("stopped") or 0),
    }
    _store_summary(project, summary)


# ---------------------------------------------------------------------------
# Abaqus files
# ---------------------------------------------------------------------------

def parse_sta(job_dir: Path, job: str) -> dict:
    path = job_dir / f"{job}.sta"
    empty = {
        "exists": False, "last_write": None, "size": None,
        "increment": None, "step_time_s": None, "wall_time": None, "wall_seconds": None,
        "dt_s": None, "critical_element": None, "kinetic_energy": None,
        "total_energy": None, "mass_change": None, "frame_current": None,
        "frame_total": None, "success": False, "failed_marker": None,
    }
    sig = _file_stat_sig(path)
    if sig is None:
        return empty
    cache_key = str(path)
    cached = _parse_cache_lookup(_STA_PARSE_CACHE, cache_key, sig)
    if cached is not None:
        return cached
    result = dict(empty)
    result["exists"] = True
    st = path.stat()
    result["last_write"] = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    result["size"] = st.st_size
    text = read_tail(path, 1_200_000)
    upper = text.upper()
    result["success"] = "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in upper
    for marker in ("EXITED WITH ERRORS", "ABORTED", "ABAQUS ERROR:", "ERROR RUNNING", "TOO MANY ATTEMPTS"):
        if marker in upper:
            result["failed_marker"] = marker
            break
    frame_matches = re.findall(
        r"Output Field Frame Number\s+(\d+)\s*,\s*of\s+(\d+).*?at step time\s+(" + NUM + r")",
        text, flags=re.IGNORECASE | re.DOTALL,
    )
    if frame_matches:
        cur, total, _ = frame_matches[-1]
        result["frame_current"] = int(cur)
        result["frame_total"] = int(total)
    for line in reversed(text.splitlines()[-900:]):
        parts = line.split()
        if len(parts) < 8 or not re.fullmatch(r"\d+", parts[0]):
            continue
        step_time = to_float(parts[1])
        if step_time is None:
            continue
        wall_idx = None
        for idx, token in enumerate(parts[2:6], start=2):
            if parse_wall_seconds(token) is not None:
                wall_idx = idx
                break
        if wall_idx is None:
            continue
        result["increment"] = int(parts[0])
        result["step_time_s"] = step_time
        result["wall_time"] = parts[wall_idx]
        result["wall_seconds"] = parse_wall_seconds(parts[wall_idx])
        tail = parts[wall_idx + 1:]
        if len(tail) >= 1:
            result["dt_s"] = to_float(tail[0])
        if len(tail) >= 2:
            result["critical_element"] = tail[1]
        if len(tail) >= 3:
            result["kinetic_energy"] = to_float(tail[2])
        if len(tail) >= 4:
            result["total_energy"] = to_float(tail[3])
        if len(tail) >= 5:
            result["mass_change"] = to_float(tail[4])
        break
    _parse_cache_store(_STA_PARSE_CACHE, cache_key, sig, result, _STA_PARSE_CACHE_MAX)
    return result


def parse_h0(project_root: Path, project: dict) -> float:
    if project.get("height_mm"):
        return float(project["height_mm"])
    detected = detect_project_height(project_root)
    if detected.get("height_mm"):
        return float(detected["height_mm"])
    return H0_DEFAULT


# ---------------------------------------------------------------------------
# Initial height (H0) auto-detection for newly added projects
# ---------------------------------------------------------------------------

def _script_h0_candidates(project_root: Path):
    patterns = [
        ("RHFP_H0 参数", re.compile(r'RHFP_H0\s*=\s*["\']?(' + NUM + r')', re.I)),
        ("H0 参数", re.compile(r'(?im)^\s*H0\s*=\s*["\']?(' + NUM + r')\s*(?:#.*)?$')),
        ("H0 默认值", re.compile(r'(?im)^\s*H0\s*=\s*float\(\s*os\.environ\.get\([^)]*?["\'](' + NUM + r')["\']')),
        ("YTOT 参数", re.compile(r'(?im)^\s*YTOT\s*=\s*["\']?(' + NUM + r')')),
    ]
    try:
        files = [
            p for p in sorted(project_root.iterdir())
            if p.is_file() and p.suffix.lower() in {".py", ".ps1", ".sh"}
        ]
    except Exception:
        return None
    for label, pattern in patterns:
        for path in files:
            try:
                if path.stat().st_size > 2_000_000:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            m = pattern.search(text)
            if not m:
                continue
            value = to_float(m.group(1))
            if value is not None and 0 < value < 1_000_000:
                return {"height_mm": round(value, 6), "source": f"脚本参数 · {path.name}（{label}）", "source_type": "script"}
    return None


def _candidate_inp_files(project_root: Path, limit: int = 8):
    top = []
    nested = []
    try:
        for p in sorted(project_root.iterdir()):
            if p.is_file() and p.suffix.lower() == ".inp":
                top.append(p)
    except Exception:
        return []
    for p in top:
        yield p
    if top:
        return
    try:
        for dirpath, dirnames, filenames in os.walk(project_root):
            rel = Path(dirpath).relative_to(project_root)
            depth = len(rel.parts)
            if depth >= 2:
                dirnames[:] = []
            for fn in sorted(filenames):
                if fn.lower().endswith(".inp"):
                    nested.append(Path(dirpath) / fn)
                    if len(nested) >= limit:
                        break
            if len(nested) >= limit:
                break
    except Exception:
        pass
    for p in nested[:limit]:
        yield p


def _inp_geometry_height(inp_path: Path):
    """Estimate specimen height along the compression axis from an Abaqus INP."""
    parts = []
    global_nodes = None
    current = None
    in_node = False
    in_boundary = False
    axis = None
    try:
        with inp_path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("**"):
                    continue
                if line.startswith("*"):
                    low = line.lower()
                    in_node = False
                    in_boundary = low.startswith("*boundary")
                    if low.startswith("*part,") or low.startswith("*part ") or low == "*part":
                        name = "PART"
                        m = re.search(r"name\s*=\s*([^,]+)", line, re.I)
                        if m:
                            name = m.group(1).strip()
                        current = {"name": name, "count": 0, "min": [1e99] * 3, "max": [-1e99] * 3}
                        parts.append(current)
                    elif low.startswith("*end part"):
                        current = None
                    elif low.startswith("*node"):
                        in_node = True
                    continue
                if in_boundary:
                    vals = [x.strip() for x in line.split(",")]
                    if len(vals) >= 4 and vals[1] in {"1", "2", "3"} and vals[1] == vals[2]:
                        val = to_float(vals[3])
                        if val is not None and abs(val) > 1e-12:
                            axis = int(vals[1]) - 1
                    continue
                if not in_node:
                    continue
                vals = line.split(",")
                if len(vals) < 4:
                    continue
                try:
                    coords = [float(vals[1]), float(vals[2]), float(vals[3])]
                except Exception:
                    continue
                target = current
                if target is None:
                    if global_nodes is None:
                        global_nodes = {"name": "GLOBAL", "count": 0, "min": [1e99] * 3, "max": [-1e99] * 3}
                    target = global_nodes
                target["count"] += 1
                for i in range(3):
                    if coords[i] < target["min"][i]:
                        target["min"][i] = coords[i]
                    if coords[i] > target["max"][i]:
                        target["max"][i] = coords[i]
                if target["max"][0] - target["min"][0] > 1e7:
                    break
    except Exception:
        return None

    if axis is None:
        axis = 1  # Abaqus compression models default to the global Y axis.
    axis_label = "XYZ"[axis]

    def extent(part):
        return part["max"][axis] - part["min"][axis]

    if parts:
        pool = [p for p in parts if p["count"] >= 2 and extent(p) > 1e-6]
        if pool:
            filtered = [
                p for p in pool
                if not re.search(r"(plate|platen|rigid|punch|tool|die|anvil|support|压板|刚体)", p["name"], re.I)
            ]
            chosen_pool = filtered or pool
            chosen_pool.sort(key=lambda p: (-p["count"], extent(p)))
            part = chosen_pool[0]
            return {
                "height_mm": round(extent(part), 6),
                "source": f"INP 几何 · {inp_path.name} / {part['name']}（{axis_label} 向高度）",
                "source_type": "inp",
            }
    if global_nodes and global_nodes["count"] >= 2:
        h = extent(global_nodes)
        if h > 1e-6:
            return {
                "height_mm": round(h, 6),
                "source": f"INP 几何 · {inp_path.name}（全局 {axis_label} 向高度）",
                "source_type": "inp",
            }
    return None


def detect_project_height(project_root: Path) -> dict:
    root = Path(project_root)
    if not root.exists() or not root.is_dir():
        raise ValueError(f"目录不存在：{root}")
    script = _script_h0_candidates(root)
    if script:
        return {"found": True, **script}
    for inp in _candidate_inp_files(root):
        result = _inp_geometry_height(inp)
        if result:
            return {"found": True, **result}
    return {
        "found": False, "height_mm": None, "source": "", "source_type": "",
        "message": "未在项目脚本或 INP 中找到初始高度，请手动填写。",
    }


def detect_height_for_path(raw_path: str) -> dict:
    raw = str(raw_path or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("请填写本地项目目录")
    p = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not p.exists() or not p.is_dir():
        raise ValueError(f"目录不存在：{raw}")
    return detect_project_height(p.resolve())


_INP_FAST_TAIL_BYTES = 262_144
_INP_FULL_TAIL_BYTES = 1_800_000


def _amplitude_value(pairs, t: float) -> float:
    """Piecewise-linear amplitude lookup (also exact mean for SMOOTH STEP)."""
    if not pairs:
        return 1.0
    if t <= pairs[0][0]:
        return pairs[0][1]
    if t >= pairs[-1][0]:
        return pairs[-1][1]
    for (t0, a0), (t1, a1) in zip(pairs, pairs[1:]):
        if t0 <= t <= t1:
            if t1 <= t0:
                return a1
            f = (t - t0) / (t1 - t0)
            return a0 + (a1 - a0) * f
    return pairs[-1][1]


def _amplitude_area(pairs, step_time_s: float, smooth: bool = False) -> float:
    """Integral of an Abaqus amplitude curve over [0, step_time_s].

    TABULAR amplitudes interpolate linearly; DEFINITION=SMOOTH STEP uses the
    cubic Hermite (3x^2 - 2x^3) segment.  Its full-segment integral equals the
    trapezoid, but partial segments (for live strain inference) differ.  Beyond
    the last table point Abaqus holds the final amplitude value.
    """
    if step_time_s <= 0:
        return 0.0
    if not pairs:
        return step_time_s
    ordered = sorted((float(t), float(a)) for t, a in pairs)
    area = 0.0
    first_t, first_a = ordered[0]
    if first_t > 0:
        area += first_a * min(step_time_s, first_t)
    for (t0, a0), (t1, a1) in zip(ordered, ordered[1:]):
        if t1 <= t0 or t1 <= 0 or t0 >= step_time_s:
            continue
        s = max(0.0, t0)
        e = min(step_time_s, t1)
        if e <= s:
            continue
        dt = t1 - t0
        x1 = (s - t0) / dt
        x2 = (e - t0) / dt
        if smooth:
            # Antiderivative of a0 + (a1-a0)*(3x^2-2x^3) is
            # a0*x + (a1-a0)*(x^3 - 0.5*x^4), scaled by dt.
            f1 = a0 * x1 + (a1 - a0) * (x1 ** 3 - 0.5 * x1 ** 4)
            f2 = a0 * x2 + (a1 - a0) * (x2 ** 3 - 0.5 * x2 ** 4)
            area += (f2 - f1) * dt
        else:
            a_s = a0 + (a1 - a0) * x1
            a_e = a0 + (a1 - a0) * x2
            area += 0.5 * (a_s + a_e) * (e - s)
    last_t, last_a = ordered[-1]
    if step_time_s > max(0.0, last_t):
        area += last_a * (step_time_s - max(0.0, last_t))
    return area


def _scan_inp_tail(text: str):
    """Extract step time, smooth-step flag, and compression target from the INP.

    A ``*BOUNDARY, TYPE=VELOCITY`` card stores a velocity (mm/s), not a
    displacement.  Treating it as a displacement was the source of absurd
    targets such as 7500 % / 25000 %.  Here velocity boundaries are integrated
    over the dynamic step time with their amplitude curve; ordinary
    displacement boundaries keep working exactly as before.
    """
    upper = text.upper()
    smooth_step = "SMOOTH STEP" in upper or "SMOOTH_COMPRESSION" in upper
    total_time_s = None
    current_step_time = None
    displacements = []
    velocity_boundaries = []   # (velocity_mm_s, amplitude_name, step_time_s)
    amplitudes = {}            # NAME -> ([(time, amplitude), ...], smooth_bool)
    block = None               # "amplitude" | "boundary" | "dynamic" | None
    velocity_boundary = False
    boundary_amp_name = ""
    amp_name = ""
    amp_pairs = []
    amp_smooth = False

    def flush_amplitude():
        if amp_name:
            amplitudes[amp_name.upper()] = (sorted(amp_pairs), amp_smooth)

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("**"):
            continue
        if line.startswith("*"):
            if block == "amplitude":
                flush_amplitude()
            amp_pairs = []
            amp_name = ""
            amp_smooth = False
            header = line[1:].strip()
            kw = header.split(",", 1)[0].strip().upper()
            param_text = header[len(kw):]
            params = {}
            for bit in param_text.split(","):
                if "=" in bit:
                    k, v = bit.split("=", 1)
                    params[k.strip().upper()] = v.strip().strip('"').strip("'")
            if kw == "AMPLITUDE":
                block = "amplitude"
                amp_name = params.get("NAME", "")
                amp_smooth = params.get("DEFINITION", "").strip().upper() == "SMOOTH STEP"
            elif kw == "BOUNDARY":
                block = "boundary"
                velocity_boundary = params.get("TYPE", "").strip().upper() == "VELOCITY"
                boundary_amp_name = params.get("AMPLITUDE", "")
            elif kw == "DYNAMIC":
                block = "dynamic"
                current_step_time = None
            elif kw == "STEP":
                block = None
                current_step_time = None
            else:
                block = None
            continue
        if block == "amplitude":
            vals = [to_float(p) for p in line.split(",") if p.strip() != ""]
            if len(vals) >= 2:
                for i in range(0, len(vals) - 1, 2):
                    t, a = vals[i], vals[i + 1]
                    if t is not None and a is not None:
                        amp_pairs.append((t, a))
        elif block == "dynamic":
            nums = re.findall(NUM, line)
            if nums:
                current_step_time = float(nums[-1])
                total_time_s = current_step_time
        elif block == "boundary":
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4 and parts[1] == "2" and parts[2] == "2":
                val = to_float(parts[3])
                if val is not None:
                    if velocity_boundary:
                        used_amp = parts[4] if len(parts) >= 5 and parts[4] else boundary_amp_name
                        velocity_boundaries.append((abs(val), used_amp, current_step_time))
                    else:
                        displacements.append(abs(val))
    if block == "amplitude":
        flush_amplitude()

    targets = list(displacements)
    velocity_meta = {"velocity_mm_s": 0.0, "amplitude_pairs": [], "amplitude_smooth": False}
    best_target = -1.0
    for velocity, used_amp, step_t in velocity_boundaries:
        t_end = step_t if step_t is not None else total_time_s
        if t_end is None or t_end <= 0:
            continue
        amp_key = (used_amp or "").strip().strip('"').strip("'").upper()
        entry = amplitudes.get(amp_key)
        pairs, is_smooth = entry if entry else ([], False)
        if pairs:
            area = _amplitude_area(pairs, t_end, is_smooth)
        elif amp_key:
            # Named amplitude whose table lies outside the scanned tail:
            # assume a linear ramp rather than a jump.
            area = 0.5 * t_end
            pairs, is_smooth = [(0.0, 0.0), (t_end, 1.0)], False
        else:
            area = t_end
        target = velocity * area
        targets.append(target)
        if target > best_target:
            best_target = target
            velocity_meta = {
                "velocity_mm_s": velocity,
                "amplitude_pairs": [[float(t), float(a)] for t, a in pairs[:128]],
                "amplitude_smooth": bool(is_smooth),
            }
    return total_time_s, smooth_step, targets, velocity_meta


def parse_inp(job_dir: Path, job: str, h0: float) -> dict:
    info = {
        "exists": False, "total_time_s": None,
        "target_displacement_mm": TARGET_STRAIN_DEFAULT * h0,
        "smooth_step": False, "h0_mm": h0, "target_strain": TARGET_STRAIN_DEFAULT,
    }
    path = job_dir / f"{job}.inp"
    sig = _file_stat_sig(path)
    if sig is None:
        speed = job.lower()
        if "0p03" in speed or "slow" in speed:
            info["total_time_s"] = info["target_displacement_mm"] / 30.0
        elif "0p3" in speed or "mid" in speed:
            info["total_time_s"] = info["target_displacement_mm"] / 300.0
        elif "3mps" in speed or "fast" in speed:
            info["total_time_s"] = info["target_displacement_mm"] / 3000.0
        return info
    cache_key = (str(path), round(float(h0), 9))
    cached = _parse_cache_lookup(_INP_PARSE_CACHE, cache_key, sig)
    if cached is not None:
        return cached
    info["exists"] = True
    # Boundary / *Dynamic cards live near the end of Abaqus INP files.  Scan a
    # 256 KB tail first (typically <10 ms) and only fall back to the old 1.8 MB
    # tail when a keyword might be earlier in the file.
    text = read_tail(path, _INP_FAST_TAIL_BYTES)
    total_time_s, smooth_step, displacements, velocity_meta = _scan_inp_tail(text)
    if not smooth_step and sig[1] > _INP_FAST_TAIL_BYTES:
        feature_text = read_tail(path, _INP_FULL_TAIL_BYTES).upper()
        smooth_step = "SMOOTH STEP" in feature_text or "SMOOTH_COMPRESSION" in feature_text
    if (total_time_s is None or not displacements) and sig[1] > _INP_FAST_TAIL_BYTES:
        full_text = read_tail(path, _INP_FULL_TAIL_BYTES)
        if len(full_text) > len(text):
            total_time_s, smooth_full, displacements, velocity_meta = _scan_inp_tail(full_text)
            smooth_step = smooth_step or smooth_full
    info["smooth_step"] = smooth_step
    info["total_time_s"] = total_time_s
    if velocity_meta.get("velocity_mm_s"):
        info["velocity_mm_s"] = velocity_meta["velocity_mm_s"]
        info["amplitude_pairs"] = velocity_meta.get("amplitude_pairs") or []
        info["amplitude_smooth"] = bool(velocity_meta.get("amplitude_smooth"))
    if displacements:
        target_mm = max(displacements)
        if target_mm > 1e-12:
            info["target_displacement_mm"] = target_mm
            info["target_strain"] = target_mm / h0 if h0 else TARGET_STRAIN_DEFAULT
    if info["total_time_s"] is None:
        speed = job.lower()
        v_mm_s = 30.0
        if "3mps" in speed or "fast" in speed:
            v_mm_s = 3000.0
        elif "0p3" in speed or "mid" in speed:
            v_mm_s = 300.0
        info["total_time_s"] = info["target_displacement_mm"] / v_mm_s
    _parse_cache_store(_INP_PARSE_CACHE, cache_key, sig, info, _INP_PARSE_CACHE_MAX)
    return info


def scan_project_files(root: Path) -> dict:
    """Find job files. Direct children first; otherwise bounded recursive scan."""
    skip_names = {"temp", "tmp", "home", "tool_out", "cpu_bench", "__pycache__", ".git", ".agents", "node_modules"}

    def has_job_files(d: Path) -> bool:
        try:
            return any(p.is_file() and p.suffix.lower() in {".sta", ".odb", ".inp"} for p in d.iterdir())
        except Exception:
            return False

    def add_dir(d: Path, jobs: dict, metrics: list) -> None:
        try:
            files = list(d.iterdir())
        except Exception:
            return
        for p in files:
            if not p.is_file():
                continue
            sfx = p.suffix.lower()
            if sfx in {".sta", ".inp", ".odb"}:
                name = p.stem
                if JOB_RE.match(name):
                    entry = jobs.setdefault(name, {"name": name, "dir": str(d), "files": set()})
                    entry["files"].add(sfx)
                    # Prefer directory containing .sta + .odb when duplicate names exist.
                    if sfx == ".sta":
                        entry["dir"] = str(d)
            elif sfx == ".csv" and ("METRICS" in p.name.upper() or "指标" in p.name):
                metrics.append(p)

    jobs, metrics_files = {}, []
    add_dir(root, jobs, metrics_files)
    if not jobs:
        root_parts = len(root.parts)
        for current, dirs, _ in os.walk(root):
            cur = Path(current)
            depth = len(cur.parts) - root_parts
            dirs[:] = [
                d for d in dirs
                if d.lower() not in skip_names and "archive" not in d.lower() and "snapshot" not in d.lower()
            ]
            if depth > MAX_SCAN_DEPTH:
                dirs[:] = []
                continue
            if depth > 0:
                add_dir(cur, jobs, metrics_files)
    return {"jobs": jobs, "metrics_files": metrics_files}


def read_metrics(job_dir_or_root=None, metrics_files=None) -> dict:
    metrics = {}
    if metrics_files is None:
        metrics_files = []
        if isinstance(job_dir_or_root, Path) and job_dir_or_root.exists():
            metrics_files = [p for p in job_dir_or_root.glob("*.csv") if "METRICS" in p.name.upper() or "指标" in p.name]
    for csv_path in metrics_files:
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    job = (row.get("job") or "").strip()
                    if not job:
                        continue
                    clean = {}
                    for key, value in row.items():
                        num = to_float(value)
                        clean[key] = num if num is not None else value
                    clean["_source_csv"] = Path(csv_path).name
                    metrics[job] = clean
        except Exception:
            continue
    return metrics


def parse_chain_cases(root: Path) -> list:
    cases = []
    script = root / "run_validation_mesh_speed.ps1"
    if not script.exists():
        # First validation-like ps1 in root is enough for queue display.
        candidates = [p for p in root.glob("*.ps1") if "validation" in p.name.lower() or "mesh" in p.name.lower()]
        script = candidates[0] if candidates else script
    if not script.exists():
        return cases
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
        blocks = re.split(r"\[pscustomobject\]\s*@\{", text)
        for block in blocks[1:]:
            job = re.search(r'Job\s*=\s*"([^"]+)"', block)
            if not job:
                continue
            def grab(name):
                m = re.search(name + r'\s*=\s*"([^"]*)"', block)
                return m.group(1) if m else ""
            cases.append({"job": job.group(1), "speed": grab("Speed"), "seed": grab("Seed"), "dt_scale": grab("DtScale")})
    except Exception:
        pass
    return cases


def parse_chain_log(root: Path, limit: int = 80) -> list:
    log = root / "RHFP_VALIDATION_CHAIN.log"
    if not log.exists():
        logs = list(root.glob("*CHAIN*.log"))
        log = logs[0] if logs else log
    if not log.exists():
        return []
    events = []
    for line in read_tail(log, 300_000).splitlines()[-limit:]:
        m = re.match(r"\[([^\]]+)\]\s*(.*)", line.strip())
        if m:
            events.append({"time": m.group(1), "message": m.group(2)})
        elif line.strip():
            events.append({"time": "", "message": line.strip()})
    return events


def read_chain_status(root: Path) -> list:
    csv_path = root / "RHFP_VALIDATION_CHAIN_STATUS.csv"
    if not csv_path.exists():
        return []
    rows = []
    try:
        with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                rows.append(row)
    except Exception:
        pass
    return rows


_PROCESS_CACHE = {"ts": 0.0, "data": None, "refreshing": False}
_PROCESS_LOCK = threading.Lock()
_PROCESS_DONE = threading.Event()
_PROCESS_TTL = 8.0


def _run_process_query() -> list:
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", PS_PROCESS],
            capture_output=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = proc.stdout.decode("utf-8", errors="replace").strip()
        if not text:
            return []
        data = json.loads(text)
        if isinstance(data, dict):
            data = [data]
        out = []
        for p in data:
            cmd = p.get("CommandLine") or ""
            if "abaqus_console" in cmd and "server.py" in cmd:
                continue
            out.append({
                "pid": p.get("ProcessId"), "ppid": p.get("ParentProcessId"),
                "name": p.get("Name"), "command": cmd, "started": p.get("CreationDate"),
            })
        return out
    except Exception as exc:
        return [{"pid": None, "name": "process_query_error", "command": str(exc), "ppid": None, "started": None}]


def _finish_process_refresh(data: list) -> None:
    with _PROCESS_LOCK:
        _PROCESS_CACHE["ts"] = time.time()
        _PROCESS_CACHE["data"] = data
        _PROCESS_CACHE["refreshing"] = False
    _PROCESS_DONE.set()


def _refresh_processes_bg() -> None:
    _finish_process_refresh(_run_process_query())


def _start_process_refresh() -> bool:
    with _PROCESS_LOCK:
        if _PROCESS_CACHE.get("refreshing"):
            return False
        _PROCESS_CACHE["refreshing"] = True
        _PROCESS_DONE.clear()
    try:
        threading.Thread(target=_refresh_processes_bg, name="fea-process-refresh", daemon=True).start()
        return True
    except Exception:
        with _PROCESS_LOCK:
            _PROCESS_CACHE["refreshing"] = False
        return False


def warm_caches_async() -> None:
    """Warm the slow process query during desktop startup, off the request path."""
    try:
        _start_process_refresh()
    except Exception:
        pass


def query_processes() -> list:
    now = time.time()
    with _PROCESS_LOCK:
        cached = _PROCESS_CACHE.get("data")
        ts = float(_PROCESS_CACHE.get("ts") or 0.0)
        refreshing = bool(_PROCESS_CACHE.get("refreshing"))
    if cached is not None:
        # Stale-while-revalidate: never block a project switch on PowerShell.
        if now - ts >= _PROCESS_TTL and not refreshing:
            _start_process_refresh()
        return cached
    if refreshing:
        _PROCESS_DONE.wait(timeout=3.2)
        with _PROCESS_LOCK:
            if _PROCESS_CACHE.get("data") is not None:
                return _PROCESS_CACHE["data"]
    claimed = False
    with _PROCESS_LOCK:
        if _PROCESS_CACHE.get("data") is None and not _PROCESS_CACHE.get("refreshing"):
            _PROCESS_CACHE["refreshing"] = True
            _PROCESS_DONE.clear()
            claimed = True
    if claimed:
        data = _run_process_query()
        _finish_process_refresh(data)
        return data
    _PROCESS_DONE.wait(timeout=3.5)
    with _PROCESS_LOCK:
        if _PROCESS_CACHE.get("data") is not None:
            return _PROCESS_CACHE["data"]
    return [{"pid": None, "name": "process_query_busy", "command": "", "ppid": None, "started": None}]


def active_jobs(processes: list) -> dict:
    jobs = {}
    for p in processes:
        cmd = p.get("command") or ""
        name = p.get("name") or ""
        if not re.search(r"explicit|standard|SMALauncher|SMAPython|cmd\.exe", name + " " + cmd, re.I):
            continue
        m = re.search(r"(?:^|\s)job=([^\s\"']+)", cmd)
        if not m:
            m = re.search(r"-job\s+([^\s\"']+)", cmd)
        if m:
            jobs[m.group(1)] = {"pid": p.get("pid"), "name": p.get("name")}
    return jobs


def disk_info() -> list:
    disks = []
    for letter in "CDEFG":
        root = f"{letter}:\\"
        if Path(root).exists():
            try:
                u = shutil.disk_usage(root)
                disks.append({
                    "drive": f"{letter}:", "total_gb": round(u.total / 1024**3, 1),
                    "free_gb": round(u.free / 1024**3, 1), "used_percent": round(100 * (1 - u.free / u.total), 1),
                })
            except Exception:
                pass
    return disks


def rel_dir_from_root(project_root: Path, job_dir: Path) -> str:
    try:
        rel = job_dir.resolve().relative_to(project_root.resolve())
        return "" if str(rel) == "." else rel.as_posix()
    except Exception:
        return ""


def job_artifacts(job_dir: Path, job: str, limit: int = 160) -> list:
    items = []
    if not job_dir.exists():
        return items
    for p in job_dir.iterdir():
        if not p.is_file():
            continue
        if p.name == f"{job}{p.suffix}" or p.name.startswith(f"{job}_") or p.name.startswith(f"{job}."):
            try:
                st = p.stat()
            except Exception:
                continue
            items.append({
                "name": p.name, "size": st.st_size,
                "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%m-%d %H:%M:%S"),
                "mtime_ts": st.st_mtime,
                "image": p.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif"},
                "log_like": p.suffix.lower() in {".sta", ".log", ".msg", ".dat", ".txt", ".csv"},
            })
    items.sort(key=lambda x: x["mtime_ts"], reverse=True)
    for x in items:
        x.pop("mtime_ts", None)
    return items[:limit]


def read_curve(job_dir: Path, job: str) -> dict:
    path = job_dir / f"{job}_curve.csv"
    if not path.exists():
        return {"exists": False, "columns": [], "rows": []}
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            columns = reader.fieldnames or []
            rows = []
            for row in reader:
                clean = {}
                for k, v in row.items():
                    num = to_float(v)
                    clean[k] = num if num is not None else v
                rows.append(clean)
        return {"exists": True, "columns": columns, "rows": rows}
    except Exception as exc:
        return {"exists": False, "error": str(exc), "columns": [], "rows": []}


def _velocity_displacement_at(t_s: float, inp: dict):
    try:
        v = float(inp.get("velocity_mm_s") or 0.0)
        t = float(t_s)
    except (TypeError, ValueError):
        return None
    if v <= 0 or t < 0:
        return None
    pairs = inp.get("amplitude_pairs") or []
    norm = []
    for pair in pairs:
        if isinstance(pair, (list, tuple)) and len(pair) >= 2:
            pt, pa = to_float(pair[0]), to_float(pair[1])
            if pt is not None and pa is not None:
                norm.append((pt, pa))
    return v * _amplitude_area(norm, t, bool(inp.get("amplitude_smooth")))


def _npz_coord_y_span(npz_path: Path):
    """Streaming Y-extent of ``coords.npy`` inside a mesh NPZ (no NumPy, low RAM)."""
    try:
        st = npz_path.stat()
    except OSError:
        return None
    cache_key = (str(npz_path), st.st_mtime_ns, st.st_size)
    with _STAT_CACHE_LOCK:
        if cache_key in _HEIGHT_HINT_CACHE:
            _HEIGHT_HINT_CACHE.move_to_end(cache_key)
            return _HEIGHT_HINT_CACHE[cache_key]
    height = None
    try:
        with zipfile.ZipFile(npz_path) as zf:
            names = zf.namelist()
            target = "coords.npy" if "coords.npy" in names else next(
                (n for n in names if n.endswith("coords.npy")), None
            )
            if target:
                with zf.open(target) as fh:
                    magic = fh.read(6)
                    if magic == b"\x93NUMPY":
                        version = fh.read(2)
                        if version and version[0] == 1:
                            hlen = int.from_bytes(fh.read(2), "little")
                        else:
                            hlen = int.from_bytes(fh.read(4), "little")
                        header = fh.read(hlen).decode("latin1", errors="ignore")
                        dm = re.search(r"'descr'\s*:\s*'([^']+)'", header)
                        sm = re.search(r"'shape'\s*:\s*\(([^)]*)\)", header)
                        if dm and sm:
                            descr = dm.group(1)
                            itemsize = 8 if descr.endswith("8") else (4 if descr.endswith("4") else 0)
                            big_endian = descr.startswith(">")
                            shape = [int(x.strip()) for x in sm.group(1).split(",") if x.strip()]
                            if itemsize and len(shape) >= 2 and shape[0] > 0 and shape[1] >= 2:
                                nrows, ncols = shape[0], shape[1]
                                typecode = "d" if itemsize == 8 else "f"
                                swap = big_endian != (sys.byteorder == "big")
                                min_y, max_y = float("inf"), float("-inf")
                                remaining = nrows
                                while remaining > 0:
                                    rows = min(131072, remaining)
                                    raw = fh.read(rows * ncols * itemsize)
                                    if len(raw) < ncols * itemsize:
                                        break
                                    used = len(raw) // (ncols * itemsize)
                                    buf = _array_mod.array(typecode)
                                    buf.frombytes(raw[: used * ncols * itemsize])
                                    if swap:
                                        buf.byteswap()
                                    ys = buf[1::ncols]
                                    if ys:
                                        lo, hi = min(ys), max(ys)
                                        if lo < min_y:
                                            min_y = lo
                                        if hi > max_y:
                                            max_y = hi
                                    remaining -= used
                                    if used < rows:
                                        break
                                if math.isfinite(min_y) and math.isfinite(max_y) and max_y - min_y > 1e-6:
                                    height = round(max_y - min_y, 6)
    except Exception:
        height = None
    with _STAT_CACHE_LOCK:
        _HEIGHT_HINT_CACHE[cache_key] = height
        _HEIGHT_HINT_CACHE.move_to_end(cache_key)
        while len(_HEIGHT_HINT_CACHE) > _HEIGHT_HINT_CACHE_MAX:
            _HEIGHT_HINT_CACHE.popitem(last=False)
    return height


def _job_height_hint(job_dir: Path, job: str, inp: dict, fallback_h0: float):
    """Resolve the specimen nominal height for this job (mm), plus source label.

    Project-level H0 is often a single-cell height while nested array jobs are
    much taller.  Using the job's own mesh/summary keeps target strain honest
    (e.g. 5 mm stroke on a 100 mm array is 5 %, not 25 %).
    """
    summary = job_dir / "cell_summary.json"
    if summary.is_file():
        try:
            if summary.stat().st_size <= 2_000_000:
                d = json.loads(summary.read_text(encoding="utf-8", errors="replace"))
                h = to_float(d.get("nominal_height_mm") or d.get("height_mm"))
                if h and h > 1e-6:
                    return float(h), "cell_summary"
        except Exception:
            pass
    cfg = job_dir / f"{job}.json"
    if cfg.is_file():
        try:
            if cfg.stat().st_size <= 2_000_000:
                d = json.loads(cfg.read_text(encoding="utf-8", errors="replace"))
                if isinstance(d, dict):
                    h = to_float(d.get("height_mm") or d.get("nominal_height_mm") or d.get("model_height_mm"))
                    if h and h > 1e-6:
                        return float(h), "job_config"
                    mesh = d.get("mesh")
                    if isinstance(mesh, str) and mesh.strip().lower().endswith(".npz"):
                        mesh_path = Path(mesh)
                        if not mesh_path.is_absolute():
                            mesh_path = job_dir / mesh_path
                        if mesh_path.is_file():
                            mh = _npz_coord_y_span(mesh_path)
                            if mh and mh > 1e-6:
                                return float(mh), "mesh_config"
        except Exception:
            pass
    live = job_dir / f"{job}.live.json"
    if live.is_file() and inp.get("velocity_mm_s"):
        try:
            if live.stat().st_size <= 2_000_000:
                d = json.loads(live.read_text(encoding="utf-8", errors="replace"))
                t = to_float(d.get("time_s"))
                pct = to_float(d.get("compression_pct"))
                if t and pct and t > 0 and pct > 0:
                    u = _velocity_displacement_at(t, inp)
                    if u and u > 1e-9:
                        h = u / (pct / 100.0)
                        if 0.05 < h < 100_000:
                            return round(h, 3), "live_infer"
        except Exception:
            pass
    return float(fallback_h0 or 0.0), "project"


def build_job(job_dir: Path, job: str, active: dict, metrics: dict, h0: float, detail: bool = False,
              control: dict | None = None) -> dict:
    sta = parse_sta(job_dir, job)
    inp = dict(parse_inp(job_dir, job, h0))
    metric = metrics.get(job, {})
    is_active = job in active

    effective_h0, h0_source = _job_height_hint(job_dir, job, inp, h0)
    if effective_h0 and effective_h0 > 1e-6:
        inp["h0_mm"] = effective_h0
        inp["h0_source"] = h0_source
        if inp.get("target_displacement_mm"):
            inp["target_strain"] = inp["target_displacement_mm"] / effective_h0

    time_fraction = strain_now = eta_seconds = None
    if sta["step_time_s"] is not None and inp["total_time_s"]:
        time_fraction = max(0.0, min(1.0, sta["step_time_s"] / inp["total_time_s"]))
        live_disp = _velocity_displacement_at(sta["step_time_s"], inp)
        if live_disp is not None and effective_h0 and effective_h0 > 1e-6:
            strain_now = live_disp / effective_h0
        else:
            amp = smooth_step(time_fraction) if inp["smooth_step"] else time_fraction
            strain_now = inp["target_strain"] * amp
        if not sta["success"] and sta["wall_seconds"] and sta["step_time_s"] > 0:
            rate = sta["step_time_s"] / sta["wall_seconds"]
            if rate > 0:
                eta_seconds = max(0.0, inp["total_time_s"] - sta["step_time_s"]) / rate

    ctrl_state = str((control or {}).get("state") or "")
    if sta["success"]:
        status = "success"
    elif ctrl_state == "pausing":
        status = "pausing"
    elif ctrl_state == "paused":
        status = "paused"
    elif ctrl_state == "frozen":
        status = "frozen"
    elif ctrl_state == "running":
        status = "running"
    elif is_active:
        status = "running"
    elif sta["failed_marker"]:
        status = "failed"
    elif sta["exists"]:
        status = "stopped"
    else:
        status = "queued"

    result = {
        "job": job, "status": status, "dir": "", "active_pid": active.get(job, {}).get("pid"),
        "sta": sta, "inp": inp, "time_fraction": time_fraction, "strain_now": strain_now,
        "eta_seconds": eta_seconds, "metric": metric,
        "has_odb": (job_dir / f"{job}.odb").exists(),
        "has_curve": (job_dir / f"{job}_curve.csv").exists(),
        "has_gif": bool(list(job_dir.glob(f"{job}*.gif"))),
        "has_png": bool(list(job_dir.glob(f"{job}*.png"))),
    }
    if control is not None and run_control is not None:
        result["control"] = run_control.summary_for_job(control)
        if control.get("pid") and status in ("running", "pausing", "frozen"):
            result["active_pid"] = control.get("pid")
    if detail:
        result["artifacts"] = job_artifacts(job_dir, job)
        result["curve"] = read_curve(job_dir, job)
    return result


def _finite_preview_number(value, digits=6):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return round(f, digits)


def preview_force_rows(analysis: dict, max_points: int = 180) -> list:
    """Down-sample force/strain series for the compact detail-modal SVG."""
    strain = analysis.get("strain_pct") or []
    disp = analysis.get("disp_mm") or []
    top = analysis.get("force_top_N") or []
    bot = analysis.get("force_bottom_N") or []
    avg = analysis.get("force_avg_N") or []
    height = _finite_preview_number(analysis.get("height_mm"), 6)
    n = max(len(strain), len(disp), len(top), len(bot), len(avg))
    if n < 2:
        return []
    peak_i = None
    peak_v = None
    for i, v in enumerate(avg or top):
        f = _finite_preview_number(v)
        if f is not None and (peak_v is None or f > peak_v):
            peak_v, peak_i = f, i
    if n <= max_points:
        indices = list(range(n))
    else:
        step = max(1, math.ceil((n - 1) / (max_points - 1)))
        idx = set(range(0, n, step))
        idx.add(n - 1)
        if peak_i is not None:
            idx.add(max(0, min(n - 1, peak_i)))
        indices = sorted(idx)
    rows = []
    for i in indices:
        s = _finite_preview_number(strain[i]) if i < len(strain) else None
        d = _finite_preview_number(disp[i]) if i < len(disp) else None
        if s is None and d is not None and height:
            s = d / height * 100.0
        short = d if d is not None else ((s / 100.0 * height) if (s is not None and height) else None)
        if short is None:
            continue
        t = _finite_preview_number(top[i]) if i < len(top) else None
        b = _finite_preview_number(bot[i]) if i < len(bot) else None
        a = _finite_preview_number(avg[i]) if i < len(avg) else None
        if a is None:
            vals = [v for v in (t, b) if v is not None]
            a = sum(vals) / len(vals) if vals else None
        if t is None:
            t = a
        if b is None:
            b = t if t is not None else a
        if t is None or b is None:
            continue
        rows.append({
            "shortening_mm": round(short, 6),
            "top_RF2_N": round(t, 4),
            "bottom_RF2_N": round(b, 4),
            "force_avg_N": round(a, 4) if a is not None else None,
            "strain_pct": round(s, 5) if s is not None else None,
        })
    return rows


def detail_builtin_preview(project: dict, job_dir: Path, job: str, rel_dir: str,
                           legacy_curve_has_rows: bool, legacy_metric_has_data: bool,
                           h0: float) -> dict:
    """Build an in-memory preview for the job detail modal.

    Reuses the export-center analysis engine (history/curve CSV, summary JSON,
    layer/lateral/PEEQ files and STA) so the detail tabs show charts and scalar
    metrics even when the legacy ``<job>_curve.csv`` / global metrics CSV do not
    exist. Nothing is written to disk; only compact JSON (an SVG string plus
    scalar metrics) is returned for the selected job.
    """
    info = {
        "available": False, "has_curve": False, "chart": None, "metrics": {},
        "row_count": 0, "source_label": "", "source_files": [], "sources_note": "",
        "caps": [], "cap_labels": [], "cap_count": 0, "odb_exists": (job_dir / f"{job}.odb").is_file(),
    }
    if export_engine is None or ac is None:
        info["error"] = "导出分析模块未加载"
        return info
    try:
        ctx = export_engine.get_context(project, h0)
    except Exception as exc:
        info["error"] = str(exc)
        return info
    target_rel = str(rel_dir or "").replace("\\", "/").strip("/")
    target = None
    fallback = None
    for item in ctx.get("jobs", []):
        if item.get("job") != job:
            continue
        if fallback is None:
            fallback = item
        if str(item.get("rel") or "").strip("/") == target_rel:
            target = item
            break
    if target is None:
        target = fallback
    if target is None:
        try:
            root = Path(project["path"])
            probe = ac.probe_job(job_dir, job, h0, {}, root)
            target = {"job": job, "dir": job_dir, "rel": target_rel, "metric": {}, "probe": probe}
        except Exception as exc:
            info["error"] = str(exc)
            return info
    probe = target.get("probe") or {}
    sources = probe.get("sources") or {}
    caps = sorted(k for k in (probe.get("caps") or set()) if k in ac.JOB_CHART_BY_KEY)
    info["caps"] = caps
    info["cap_count"] = len(caps)
    info["cap_labels"] = [ac.JOB_CHART_BY_KEY[k]["title"] for k in caps]
    info["has_curve"] = bool(probe.get("main_path"))
    if info["has_curve"]:
        info["source_label"] = Path(probe["main_path"]).name
    src_names = []
    for key in ("history_csv", "curve_csv", "summary_json", "layers_csv", "lateral_json", "peeq_csv", "sta_file"):
        p = sources.get(key)
        if p:
            name = Path(p).name
            if name not in src_names:
                src_names.append(name)
    info["source_files"] = src_names[:12]
    if src_names:
        info["sources_note"] = "实时解析 " + "、".join(src_names[:5]) + (" 等" if len(src_names) > 5 else "") + "（内存生成，未落盘）"
    need_chart = not legacy_curve_has_rows
    need_metrics = not legacy_metric_has_data
    if not need_chart and not need_metrics:
        info["available"] = True
        return info
    if not caps and not probe.get("main_path"):
        # STA-only jobs carry caps=[sta_energy]; truly empty jobs return here.
        return info
    try:
        job_path = Path(target.get("dir") or job_dir)
        analysis = ac.load_job_analysis(job_path, job, h0, target.get("metric") or {}, ctx.get("root"), probe)
    except Exception as exc:
        info["error"] = str(exc)
        return info
    try:
        info["row_count"] = int(analysis.get("row_count") or 0)
        if need_chart:
            preferred = ("force_strain", "stress_strain", "force_displacement", "energy_time",
                         "energy_absorption", "sea_strain", "stability", "sta_energy")
            chart = None
            for key in preferred:
                if key not in caps:
                    continue
                try:
                    ch = ac.build_job_chart(analysis, key)
                except Exception:
                    continue
                chart = {
                    "key": key, "title": ac.JOB_CHART_BY_KEY[key]["title"],
                    "svg": ch.get("svg") or "", "note": ch.get("note") or "",
                    "source": ch.get("source") or "", "points": int(ch.get("points") or 0),
                }
                if key == "force_strain":
                    chart["rows"] = preview_force_rows(analysis)
                    chart["height_mm"] = _finite_preview_number(analysis.get("height_mm"), 6) or h0
                break
            info["chart"] = chart
        if need_metrics:
            raw = {
                "peak_force_N": analysis.get("peak_force_N"),
                "peak_force_strain_pct": analysis.get("peak_force_strain_pct"),
                "peak_stress_MPa": analysis.get("peak_stress_MPa"),
                "peak_stress_strain_pct": analysis.get("peak_stress_strain_pct"),
                "force_at_10pct_N": analysis.get("force_at_10pct_N"),
                "stress_at_10pct_MPa": analysis.get("stress_at_10pct_MPa"),
                "final_ea_J": analysis.get("final_ea_J"),
                "final_sea_J_g": analysis.get("final_sea_J_g"),
                "cfe": analysis.get("cfe"),
                "max_ke_ie_after_3pct_pct": analysis.get("max_ke_ie_after_3pct"),
                "final_nu_yx": analysis.get("final_nu_yx"),
                "final_nu_yz": analysis.get("final_nu_yz"),
                "mean_nu_yx_tail": analysis.get("mean_nu_yx_tail"),
                "final_peeq_max": analysis.get("final_peeq_max"),
                "densification_strain_pct": analysis.get("densification_strain_pct"),
                "max_strain_pct": analysis.get("max_strain_pct"),
                "final_strain_pct": analysis.get("final_strain_pct"),
                "max_balance_diff_pct": analysis.get("max_balance_diff_pct"),
                "mass_g": analysis.get("mass_g"),
                "area_mm2": analysis.get("area_mm2"),
                "height_mm": analysis.get("height_mm"),
            }
            metrics = {}
            for k, v in raw.items():
                num = _finite_preview_number(v)
                if num is not None:
                    metrics[k] = num
            if info["row_count"]:
                metrics["row_count"] = info["row_count"]
            info["metrics"] = metrics
        info["available"] = bool(info["chart"] or info["metrics"])
    finally:
        # Drop the large arrays promptly; only compact preview JSON is returned.
        analysis.clear()
    return info


def project_overview(project: dict) -> dict:
    root = Path(project["path"])
    h0 = parse_h0(root, project)
    metrics = {}
    scan = {"jobs": {}, "metrics_files": []}
    if root.exists() and root.is_dir():
        scan = scan_project_files(root)
        metrics = read_metrics(root, scan["metrics_files"])

    processes = query_processes()
    active = active_jobs(processes)
    cases = parse_chain_cases(root)
    chain_rows = read_chain_status(root)

    jobs = []
    by_name = {}
    controls = run_control.list_records(project["id"]) if run_control is not None else {}
    for name, info in scan["jobs"].items():
        jdir = Path(info["dir"])
        rel = rel_dir_from_root(root, jdir)
        rec = controls.get(name)
        if rec and rec.get("dir") != rel:
            rec = None
        if rec is not None:
            rec = run_control.reconcile_record(root, rec)
        jb = build_job(jdir, name, active, metrics, h0, control=rec)
        jb["dir"] = rel
        jobs.append(jb)
        by_name[name] = jb

    status_order = {"running": 0, "pausing": 1, "frozen": 2, "paused": 3, "failed": 4, "stopped": 5, "queued": 6, "success": 7}
    def sort_key(j):
        last = j["sta"].get("last_write")
        ts = datetime.strptime(last, "%Y-%m-%d %H:%M:%S").timestamp() if last else 0
        return (status_order.get(j["status"], 9), -ts)
    jobs.sort(key=sort_key)

    chain_log = None
    logs = list(root.glob("*CHAIN*.log")) if root.exists() else []
    if (root / "RHFP_VALIDATION_CHAIN.log").exists():
        chain_log = root / "RHFP_VALIDATION_CHAIN.log"
    elif logs:
        chain_log = logs[0]
    chain_pid = None
    chain_alive = False
    for pid_name in ("RHFP_VALIDATION_CHAIN.pid",):
        pid_file = root / pid_name
        if pid_file.exists():
            chain_pid = pid_file.read_text(encoding="utf-8", errors="replace").strip()
            chain_alive = any(str(p.get("pid")) == str(chain_pid) for p in processes)

    queue = []
    for c in cases:
        jb = by_name.get(c["job"])
        queue.append({**c, "status": jb["status"] if jb else "queued", "pid": jb.get("active_pid") if jb else None})

    counts = {"total": len(jobs), "running": 0, "success": 0, "failed": 0, "stopped": 0, "queued": 0,
              "paused": 0, "pausing": 0, "frozen": 0}
    for j in jobs:
        counts[j["status"]] = counts.get(j["status"], 0) + 1

    return {
        "now": now_iso(), "run_dir": str(root),
        "archive_root": os.environ.get("ABAQUS_ARCHIVE_DIR", ""),
        "abaqus_exists": ABAQUS_CMD.exists(), "h0_mm": h0, "disks": disk_info(),
        "counts": counts, "jobs": jobs, "queue": queue,
        "chain": {
            "pid": chain_pid, "alive": chain_alive, "log_exists": bool(chain_log),
            "last_write": stamp_mtime(chain_log) if chain_log else None,
            "events": parse_chain_log(root), "status_csv": chain_rows,
        },
        "processes": processes,
    }


# ---------------------------------------------------------------------------
# Safe path helpers
# ---------------------------------------------------------------------------

def resolve_job_dir(project: dict, rel_dir: str) -> Path:
    root = Path(project["path"]).resolve()
    job_dir = (root / rel_dir).resolve() if rel_dir else root
    try:
        job_dir.relative_to(root)
    except ValueError:
        raise ValueError("directory outside project")
    if not job_dir.is_dir():
        raise FileNotFoundError("job directory not found")
    return job_dir


def resolve_file(project: dict, rel_dir: str, name: str) -> Path:
    if not name or "/" in name or "\\" in name or ".." in name:
        raise ValueError("invalid file name")
    job_dir = resolve_job_dir(project, rel_dir)
    path = (job_dir / name).resolve()
    root = Path(project["path"]).resolve()
    try:
        path.relative_to(root)
        path.relative_to(job_dir)
    except ValueError:
        raise ValueError("file outside project")
    if not path.is_file():
        raise FileNotFoundError(name)
    return path


def tail_file(project: dict, rel_dir: str, name: str, lines: int) -> dict:
    path = resolve_file(project, rel_dir, name)
    text = read_tail(path, 900_000)
    all_lines = text.splitlines()
    selected = all_lines[-max(10, min(int(lines), 3000)):]
    return {"name": path.name, "lines": selected, "truncated": len(all_lines) > len(selected)}


def open_odb_snapshot(project: dict, job: str, rel_dir: str) -> dict:
    if not JOB_RE.match(job):
        raise ValueError("invalid job name")
    job_dir = resolve_job_dir(project, rel_dir)
    src = job_dir / f"{job}.odb"
    if not src.exists():
        raise FileNotFoundError(f"ODB not found: {src.name}")
    snap_dir = Path(project["path"]) / "tool_out" / "console_snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    snapshot = snap_dir / f"{job}_{stamp}.odb"
    shutil.copy2(src, snapshot)
    bat = snap_dir / f"open_{job}_{stamp}.bat"
    run_root = Path(project["path"])
    bat.write_text(
        "@echo off\r\n"
        f'set "TEMP={run_root / "temp"}"\r\n'
        f'set "TMP={run_root / "temp"}"\r\n'
        f'set "HOME={run_root / "home"}"\r\n'
        f'set "USERPROFILE={run_root / "home"}"\r\n'
        'set "PYTHONUTF8=1"\r\n'
        f'cd /d "{run_root}"\r\n'
        f'"{ABAQUS_CMD}" viewer database="{snapshot}"\r\n'
        "if errorlevel 1 pause\r\n",
        encoding="ascii", errors="replace",
    )
    os.startfile(str(bat))  # type: ignore[attr-defined]
    return {"snapshot": str(snapshot), "launcher": str(bat), "size_mb": round(snapshot.stat().st_size / 1024**2, 1)}


def pick_folder() -> str:
    proc = subprocess.run(
        ["powershell.exe", "-STA", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", PS_FOLDER_DIALOG],
        capture_output=True, timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc.stdout.decode("utf-8", errors="replace").strip().splitlines()[-1].strip() if proc.stdout.strip() else ""


# ---------------------------------------------------------------------------
# One-click export bundle (CSV + SVG charts + standalone HTML report)
# ---------------------------------------------------------------------------

STATUS_LABELS = {"running": "计算中", "pausing": "暂停中", "paused": "已暂停", "frozen": "已冻结", "success": "已完成", "failed": "失败", "stopped": "未完成", "queued": "排队中"}
CHART_COLORS = ["#2f78ff", "#ffb84d", "#36d399", "#ad8bff", "#ff6b7a", "#39d0ff", "#f472b6", "#a3e635", "#fb923c", "#60a5fa"]


def is_float(value) -> bool:
    return value is not None and value != "" and not isinstance(value, bool) and to_float(value) is not None


def _h(value) -> str:
    return html_lib.escape(str(value if value is not None else ""), quote=True)


def _svg_num(value: float) -> str:
    if value == 0:
        return "0"
    if abs(value) >= 10000 or abs(value) < 0.001:
        return f"{value:.2e}"
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _svg_line_chart(title: str, x_label: str, y_label: str, series: list, x_percent: bool = False,
                    width: int = 920, plot_h: int = 300) -> str:
    """Pure-stdlib SVG line chart. series = [{'name','color','points':[(x,y)],'dash'}...]."""
    clean_series = []
    for idx, s in enumerate(series or []):
        pts = [(float(x), float(y)) for x, y in (s.get("points") or [])
               if x is not None and y is not None and abs(float(x)) != float("inf") and abs(float(y)) != float("inf")]
        if pts:
            clean_series.append({
                "name": str(s.get("name") or f"series {idx + 1}"),
                "color": s.get("color") or CHART_COLORS[idx % len(CHART_COLORS)],
                "dash": s.get("dash") or "", "points": pts,
            })
    if not clean_series:
        return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 920 220"><rect width="920" height="220" rx="14" fill="#071120"/>'
                '<text x="460" y="112" text-anchor="middle" fill="#8ea8ca" font-size="14">暂无可绘制数据</text></svg>')
    left, right, bottom = 66, 26, 54
    cols = 1 if len(clean_series) <= 2 else (2 if len(clean_series) <= 10 else 3)
    rows = (len(clean_series) + cols - 1) // cols
    top = 54 + rows * 19 + 8
    height = top + plot_h + bottom
    all_x = [x for s in clean_series for x, _ in s["points"]]
    all_y = [y for s in clean_series for _, y in s["points"]]
    xmin, xmax = 0.0, max(all_x) if all_x else 1.0
    if xmax <= xmin:
        xmax = xmin + 1.0
    ymin = min(0.0, min(all_y)) if all_y else 0.0
    ymax = max(all_y) if all_y else 1.0
    if ymax <= ymin:
        ymax = ymin + 1.0
    ymax *= 1.10
    pw, ph = width - left - right, plot_h

    def X(v):
        return left + (v - xmin) / (xmax - xmin) * pw

    def Y(v):
        return top + ph - (v - ymin) / (ymax - ymin) * ph

    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_h(title)}" style="background:#071120;border-radius:12px">',
             f'<text x="{left}" y="24" fill="#edf5ff" font-size="15" font-weight="700">{_h(title)}</text>']
    for idx, s in enumerate(clean_series):
        col, row = idx % cols, idx // cols
        lx = left + col * (pw / cols)
        ly = 45 + row * 19
        dash = f' stroke-dasharray="{s["dash"]}"' if s["dash"] else ""
        label = s["name"] if len(s["name"]) <= 45 else s["name"][:42] + "…"
        parts.append(f'<line x1="{lx:.1f}" y1="{ly - 4}" x2="{lx + 19:.1f}" y2="{ly - 4}" stroke="{s["color"]}" stroke-width="2.6"{dash}/>')
        parts.append(f'<text x="{lx + 25:.1f}" y="{ly}" fill="#a9bfde" font-size="10.5">{_h(label)}</text>')
    # horizontal grid / y labels
    for i in range(5, -1, -1):
        val = ymin + (ymax - ymin) * i / 5
        yy = Y(val)
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" stroke="rgba(139,173,216,.13)" stroke-dasharray="{"0" if i == 0 else "4 5"}"/>')
        parts.append(f'<text x="{left - 10}" y="{yy + 4:.1f}" text-anchor="end" fill="#738eb2" font-size="10.5">{_svg_num(val)}</text>')
    # vertical grid / x labels
    for i in range(6):
        val = xmin + (xmax - xmin) * i / 5
        xx = X(val)
        parts.append(f'<line x1="{xx:.1f}" y1="{top}" x2="{xx:.1f}" y2="{top + ph}" stroke="rgba(139,173,216,.08)"/>')
        label = f"{val:.2f}%" if x_percent else _svg_num(val)
        parts.append(f'<text x="{xx:.1f}" y="{top + ph + 19}" text-anchor="middle" fill="#738eb2" font-size="10.5">{_h(label)}</text>')
    # lines
    for idx, s in enumerate(clean_series):
        dash = f' stroke-dasharray="{s["dash"]}"' if s["dash"] else ""
        pts = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in s["points"])
        parts.append(f'<polyline points="{pts}" fill="none" stroke="{s["color"]}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"{dash}/>')
        if len(s["points"]) <= 45:
            for x, y in s["points"]:
                parts.append(f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="2.7" fill="#071120" stroke="{s["color"]}" stroke-width="1.5"><title>{_h(s["name"])} · {x:.3f}, {y:.3f}</title></circle>')
        elif s["points"]:
            px, py = s["points"][-1]
            parts.append(f'<circle cx="{X(px):.1f}" cy="{Y(py):.1f}" r="3.4" fill="{s["color"]}"/>')
    parts.append(f'<text x="{left + pw / 2:.1f}" y="{height - 10}" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_h(x_label)}</text>')
    parts.append(f'<text transform="translate(17 {top + ph / 2:.1f}) rotate(-90)" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_h(y_label)}</text>')
    parts.append('</svg>')
    return "".join(parts)


def _svg_bar_chart(title: str, items: list, unit: str = "", color: str = "#2f78ff", width: int = 920) -> str:
    items = [(str(label), float(value)) for label, value in (items or []) if value is not None]
    if not items:
        return _svg_line_chart(title, "", "", [])
    items = items[:14]
    left, right, top, row_h = 330, 86, 58, 34
    height = top + len(items) * row_h + 22
    plot_w = width - left - right
    vmax = max((v for _, v in items), default=1.0)
    if vmax <= 0:
        vmax = 1.0
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_h(title)}" style="background:#071120;border-radius:12px">',
             f'<text x="20" y="25" fill="#edf5ff" font-size="15" font-weight="700">{_h(title)}</text>',
             f'<text x="20" y="43" fill="#738eb2" font-size="10.5">单位：{_h(unit or "—")} · 最多显示前 {len(items)} 项</text>']
    for i, (label, val) in enumerate(items):
        yy = top + i * row_h
        bw = max(2.0, (max(0.0, val) / vmax) * plot_w)
        short = label if len(label) <= 46 else label[:43] + "…"
        parts.append(f'<text x="{left - 12}" y="{yy + 17}" text-anchor="end" fill="#c4d6ee" font-size="11"><title>{_h(label)}</title>{_h(short)}</text>')
        parts.append(f'<rect x="{left}" y="{yy + 4}" width="{plot_w}" height="18" rx="5" fill="rgba(139,173,216,.08)"/>')
        parts.append(f'<rect x="{left}" y="{yy + 4}" width="{bw:.1f}" height="18" rx="5" fill="{color}" opacity=".88"><title>{_h(label)}: {val:.5g} {_h(unit)}</title></rect>')
        label_v = f"{val:.4g} {unit}".strip()
        parts.append(f'<text x="{left + bw + 8:.1f}" y="{yy + 18}" fill="#dbe9fb" font-size="10.5">{_h(label_v)}</text>')
    parts.append('</svg>')
    return "".join(parts)


def _csv_bytes(fieldnames: list, rows: list) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in fieldnames})
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def _metric_or_blank(metric: dict, key: str):
    if isinstance(metric, dict) and key in metric and metric[key] not in (None, ""):
        return metric[key]
    return ""


EXPORT_ITEM_KEYS = ("jobs_summary", "metrics_csv", "queue_csv", "job_curves", "curve_merged",
                    "charts_jobs", "charts_overview", "report", "json")


def export_bundle(project: dict, job_name: str = "", rel_dir: str = "", selected=None) -> tuple:
    """Create a direct file or ZIP for the selected export items.

    Returns (download_name, data_bytes, content_type).
    """
    if selected is None:
        selected_set = set(EXPORT_ITEM_KEYS)
    else:
        selected_set = {str(x).strip() for x in selected if str(x).strip()}
        invalid = sorted(selected_set - set(EXPORT_ITEM_KEYS))
        if invalid:
            raise ValueError("未知的导出项：" + ", ".join(invalid))
        if not selected_set:
            raise ValueError("请至少勾选一个导出项")
    root = Path(project["path"])
    h0 = parse_h0(root, project)
    active = active_jobs(query_processes())
    metrics = {}
    if root.exists() and root.is_dir():
        scan = scan_project_files(root)
        metrics = read_metrics(root, scan["metrics_files"])

    overview = None
    if job_name:
        if not JOB_RE.match(job_name):
            raise ValueError("invalid job name")
        job_dir = resolve_job_dir(project, rel_dir)
        job = build_job(job_dir, job_name, active, metrics, h0, detail=True)
        job["dir"] = rel_dir_from_root(root, job_dir)
        jobs = [job]
        queue = []
    else:
        overview = project_overview(project)
        jobs = overview["jobs"]
        queue = overview.get("queue", [])

    jobs_for_export = []
    curve_rows_combined = []
    curve_fields_seen = []
    curve_field_set = set()
    for job in jobs:
        job_dir = root / job.get("dir", "")
        curve = job.get("curve") or read_curve(job_dir, job["job"])
        jcopy = dict(job)
        jcopy["_curve_internal"] = curve
        jobs_for_export.append(jcopy)
        if curve.get("exists"):
            for row in curve.get("rows", []):
                for key in row:
                    if key not in curve_field_set:
                        curve_field_set.add(key)
                        curve_fields_seen.append(key)
                strain_pct = ""
                if is_float(row.get("shortening_mm")) and h0:
                    strain_pct = float(row["shortening_mm"]) / h0 * 100.0
                combined = {"job": job["job"], "dir": job.get("dir", ""), "strain_pct": strain_pct}
                combined.update(row)
                curve_rows_combined.append(combined)

    files: dict = {}
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    project_name = project.get("name") or Path(project["path"]).name
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", project_name).strip() or "project"

    # README
    readme = f"""JJJieWQD-Cltrl 数据导出包
===========================
项目：{project_name}
路径：{project.get("path")}
生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
范围：{"单个作业 " + job_name if job_name else "整个项目"}
导出项：{", ".join(sorted(selected_set))}

目录说明
- report.html              可直接用浏览器打开、打印的汇总报告（图表已内嵌，无外网依赖）
- summary/作业汇总.csv      关键状态与指标（UTF-8 BOM，可直接用 Excel 打开）
- summary/指标明细.csv      原始指标字段展开表
- summary/验证队列.csv      验证链队列（若存在）
- curves/                   原始 *_curve.csv 与全部作业曲线合并表
- charts/                   单作业反力/能量曲线与项目级对比图（SVG）
- data/overview.json        结构化扫描数据

说明：本压缩包只包含你在导出窗口中勾选的条目；所有数据均为只读快照，不会修改项目文件。
"""
    files["README.txt"] = readme.encode("utf-8")

    # Summary CSV
    summary_fields = [
        "project", "job", "status", "dir", "peak_force_N", "peak_strain", "force_at_10pct_N",
        "final_force_imbalance_N", "max_KE_IE_after_3pct", "EA_to_10pct_J", "SEA_J_per_g",
        "step_time_s", "strain_now", "time_fraction", "eta_seconds", "wall_seconds",
        "increment", "dt_s", "mass_change", "last_write",
    ]
    summary_rows = []
    for j in jobs_for_export:
        m = j.get("metric") or {}
        st = j.get("sta") or {}
        summary_rows.append({
            "project": project_name, "job": j["job"], "status": STATUS_LABELS.get(j.get("status"), j.get("status")),
            "dir": j.get("dir", ""), "peak_force_N": _metric_or_blank(m, "peak_force_N"),
            "peak_strain": _metric_or_blank(m, "peak_strain"), "force_at_10pct_N": _metric_or_blank(m, "force_at_10pct_N"),
            "final_force_imbalance_N": _metric_or_blank(m, "final_force_imbalance_N"),
            "max_KE_IE_after_3pct": _metric_or_blank(m, "max_KE_IE_after_3pct"),
            "EA_to_10pct_J": _metric_or_blank(m, "EA_to_10pct_J"), "SEA_J_per_g": _metric_or_blank(m, "SEA_J_per_g"),
            "step_time_s": st.get("step_time_s"), "strain_now": j.get("strain_now"),
            "time_fraction": j.get("time_fraction"), "eta_seconds": j.get("eta_seconds"),
            "wall_seconds": st.get("wall_seconds"), "increment": st.get("increment"),
            "dt_s": st.get("dt_s"), "mass_change": st.get("mass_change"), "last_write": st.get("last_write"),
        })
    files["summary/作业汇总.csv"] = _csv_bytes(summary_fields, summary_rows)

    # Metrics detail
    metric_keys = []
    for j in jobs_for_export:
        for key in (j.get("metric") or {}):
            if key not in metric_keys:
                metric_keys.append(key)
    metric_fields = ["job", "dir", "status"] + metric_keys
    metric_rows = []
    for j in jobs_for_export:
        m = j.get("metric") or {}
        if not m:
            continue
        row = {"job": j["job"], "dir": j.get("dir", ""), "status": STATUS_LABELS.get(j.get("status"), j.get("status"))}
        row.update(m)
        metric_rows.append(row)
    files["summary/指标明细.csv"] = _csv_bytes(metric_fields, metric_rows)

    if queue:
        q_fields = ["index", "job", "status", "speed", "seed", "dt_scale", "pid"]
        q_rows = []
        for idx, q in enumerate(queue, 1):
            q_rows.append({"index": idx, "job": q.get("job"), "status": STATUS_LABELS.get(q.get("status"), q.get("status")),
                           "speed": q.get("speed"), "seed": q.get("seed"), "dt_scale": q.get("dt_scale"), "pid": q.get("pid")})
        files["summary/验证队列.csv"] = _csv_bytes(q_fields, q_rows)

    # Curves: original + merged
    for j in jobs_for_export:
        src = (root / j.get("dir", "")) / f"{j['job']}_curve.csv"
        if src.exists() and src.is_file():
            files[f"curves/{j['job']}_curve.csv"] = src.read_bytes()
    if curve_rows_combined:
        combined_fields = ["job", "dir", "strain_pct"] + [k for k in curve_fields_seen if k not in ("job", "dir", "strain_pct")]
        files["curves/全部作业_曲线合并.csv"] = _csv_bytes(combined_fields, curve_rows_combined)

    # JSON
    clean_overview = overview or {
        "project": project, "counts": {"total": len(jobs)},
        "chain": {"events": [], "pid": None, "alive": False},
    }
    export_json = dict(clean_overview)
    export_json.pop("processes", None)
    export_json["project"] = {
        "id": project.get("id"), "name": project_name, "path": project.get("path"),
        "note": project.get("note", ""), "height_mm": project.get("height_mm"),
    }
    export_json["exported_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    export_json["jobs"] = [{k: v for k, v in j.items() if k != "_curve_internal"} for j in jobs_for_export]
    files["data/overview.json"] = json.dumps(export_json, ensure_ascii=False, indent=2, default=str).encode("utf-8")

    # Charts
    force_series_for_compare = []
    per_job_charts = []
    any_metrics = [j for j in jobs_for_export if j.get("metric")]
    for idx, j in enumerate(jobs_for_export):
        curve = j.get("_curve_internal") or {}
        rows = curve.get("rows") or []
        if not rows:
            continue
        force_pts, bottom_pts, energy_pts = [], [], []
        peak_force = peak_strain = None
        for row in rows:
            short = to_float(row.get("shortening_mm"))
            strain_pct = (short / h0 * 100.0) if (short is not None and h0) else None
            if strain_pct is None:
                continue
            top_rf = abs(float(row.get("top_RF2_N"))) if is_float(row.get("top_RF2_N")) else None
            bot_rf = abs(float(row.get("bottom_RF2_N"))) if is_float(row.get("bottom_RF2_N")) else None
            if top_rf is not None:
                force_pts.append((strain_pct, top_rf))
                if peak_force is None or top_rf > peak_force:
                    peak_force, peak_strain = top_rf, strain_pct
            if bot_rf is not None:
                bottom_pts.append((strain_pct, bot_rf))
            t = to_float(row.get("time_s"))
            if t is not None:
                for key, bucket in (("ALLIE", "allie"), ("ALLKE", "allke"), ("ALLAE", "allae"), ("ETOTAL", "etotal")):
                    val = to_float(row.get(key))
                    if val is not None:
                        energy_pts.append((key, t, val))
        force_series = []
        if force_pts:
            force_series.append({"name": "顶板 |RF2|", "color": CHART_COLORS[0], "points": force_pts})
        if bottom_pts:
            force_series.append({"name": "底板 |RF2|", "color": CHART_COLORS[1], "points": bottom_pts, "dash": "5 5"})
        svg_force = _svg_line_chart(f"{j['job']} · 反力 — 名义压缩应变", "名义压缩应变 (%)", "反力绝对值 (N)", force_series, x_percent=True)
        files[f"charts/jobs/{j['job']}_force_strain.svg"] = svg_force.encode("utf-8")
        energy_series = []
        for idx_e, (key, label) in enumerate((("ALLIE", "内能 ALLIE"), ("ALLKE", "动能 ALLKE"), ("ALLAE", "人工能 ALLAE"), ("ETOTAL", "总能量 ETOTAL"))):
            pts = sorted((t, v) for k, t, v in energy_pts if k == key)
            if pts:
                energy_series.append({"name": label, "color": CHART_COLORS[idx_e % len(CHART_COLORS)], "points": pts,
                                      "dash": "5 5" if key == "ALLKE" else ""})
        svg_energy = _svg_line_chart(f"{j['job']} · 能量时程", "分析时间 (s)", "能量", energy_series)
        if any(k != "etotal" for k, _, _ in energy_pts):
            files[f"charts/jobs/{j['job']}_energy.svg"] = svg_energy.encode("utf-8")
        else:
            svg_energy = ""
        per_job_charts.append({"job": j["job"], "force_svg": svg_force, "energy_svg": svg_energy})
        if force_pts and len(force_series_for_compare) < 8:
            force_series_for_compare.append({"name": j["job"], "color": CHART_COLORS[len(force_series_for_compare) % len(CHART_COLORS)], "points": force_pts})

    overview_force_svg = ""
    if force_series_for_compare:
        overview_force_svg = _svg_line_chart("项目反力—应变对比（最多 8 个有曲线作业）", "名义压缩应变 (%)", "顶板 |RF2| (N)", force_series_for_compare, x_percent=True, plot_h=340)
        files["charts/对比_反力-应变.svg"] = overview_force_svg.encode("utf-8")

    peak_items = [(j["job"], (j.get("metric") or {}).get("peak_force_N")) for j in any_metrics if is_float((j.get("metric") or {}).get("peak_force_N"))]
    sea_items = [(j["job"], (j.get("metric") or {}).get("SEA_J_per_g")) for j in any_metrics if is_float((j.get("metric") or {}).get("SEA_J_per_g"))]
    keie_items = [(j["job"], float((j.get("metric") or {}).get("max_KE_IE_after_3pct")) * 100.0) for j in any_metrics if is_float((j.get("metric") or {}).get("max_KE_IE_after_3pct"))]
    force_bar_svg = sea_bar_svg = keie_bar_svg = ""
    if peak_items:
        force_bar_svg = _svg_bar_chart("峰值反力对比", peak_items, "N", "#2f78ff")
        files["charts/对比_峰值反力.svg"] = force_bar_svg.encode("utf-8")
    if sea_items:
        sea_bar_svg = _svg_bar_chart("比吸能 SEA 对比", sea_items, "J/g", "#36d399")
        files["charts/对比_SEA.svg"] = sea_bar_svg.encode("utf-8")
    if keie_items:
        keie_bar_svg = _svg_bar_chart("3% 应变后最大 KE/IE 比值", keie_items, "%", "#ad8bff")
        files["charts/对比_稳定性KE-IE.svg"] = keie_bar_svg.encode("utf-8")

    # Standalone report
    report_css = """
*{box-sizing:border-box}body{margin:0;background:#07111f;color:#edf5ff;font:14px/1.6 "Microsoft YaHei UI","Segoe UI",sans-serif}
.wrap{max-width:1120px;margin:0 auto;padding:30px 24px 48px}h1{margin:0 0 6px;font-size:26px}
.meta{color:#8ea8ca;font-size:12px;word-break:break-all}.badges{display:flex;gap:8px;flex-wrap:wrap;margin:14px 0 20px}
.badge{padding:5px 10px;border-radius:99px;background:#122945;border:1px solid rgba(139,173,216,.2);font-size:11.5px}
.badge.run{background:rgba(75,141,255,.18);color:#b9ddff}.badge.ok{background:rgba(54,211,153,.12);color:#a9f0d2}
h2{margin:28px 0 12px;font-size:18px;border-left:3px solid #39d0ff;padding-left:10px}h3{margin:18px 0 8px;font-size:13.5px;color:#cfe4ff;word-break:break-all}
.card{background:#0e1c30;border:1px solid rgba(139,173,216,.18);border-radius:14px;padding:14px;margin:10px 0 16px}
.chart{background:#071120;border-radius:12px;padding:6px;margin:8px 0}.chart svg{width:100%;height:auto;display:block}
table{width:100%;border-collapse:collapse;font-size:11.5px}th,td{padding:8px 9px;border-bottom:1px solid rgba(139,173,216,.12);text-align:left;vertical-align:top;word-break:break-word}
th{color:#8ea8ca;background:#102139;font-weight:700;position:sticky;top:0}tr:hover td{background:rgba(75,141,255,.05)}
.table-wrap{overflow:auto;border:1px solid rgba(139,173,216,.16);border-radius:12px;background:#0b182a}
.note{padding:12px 14px;border:1px solid rgba(255,200,87,.22);border-radius:10px;background:rgba(255,200,87,.06);color:#d8c58f;font-size:12px}
ul{margin:8px 0;padding-left:20px;color:#b9cde7;font-size:12px}.footer{margin-top:30px;color:#6d86a8;font-size:11px}
@media print{body{background:#fff;color:#111}.wrap{max-width:none;padding:0}.card,.table-wrap{border-color:#ccc;background:#fff}.chart{background:#fff}.meta,.footer,.note,ul{color:#444}.badge{background:#eee;color:#111;border-color:#ccc}h2{border-color:#333}th{background:#eee;color:#111;position:static}td,th{border-color:#ccc}.chart svg{background:#fff!important}}
"""
    parts = [f"<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>{_h(project_name)} · 数据报告</title><style>{report_css}</style></head><body><div class=\"wrap\">"]
    counts = (overview or {}).get("counts") or {}
    parts.append(f"<h1>{_h(project_name)} · Abaqus 数据导出报告</h1>")
    parts.append(f"<div class=\"meta\">项目路径：{_h(project.get('path'))}　|　生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}　|　范围：{_h('单作业 ' + job_name if job_name else '整个项目')}</div>")
    parts.append("<div class=\"badges\">")
    parts.append(f"<span class=\"badge\">导出作业 {len(jobs_for_export)} 个</span>")
    for key in ("running", "success", "queued", "failed", "stopped"):
        if counts.get(key):
            cls = "run" if key == "running" else ("ok" if key == "success" else "")
            parts.append(f"<span class=\"badge {cls}\">{_h(STATUS_LABELS.get(key, key))} {counts[key]}</span>")
    if curve_rows_combined:
        parts.append(f"<span class=\"badge\">曲线数据点 {len(curve_rows_combined)}</span>")
    parts.append("</div>")
    if project.get("note"):
        parts.append(f"<div class=\"note\">备注：{_h(project.get('note'))}</div>")

    parts.append("<h2>1. 曲线与图表</h2>")
    if overview_force_svg:
        parts.append("<div class=\"card\"><h3>项目级反力—应变对比</h3><div class=\"chart\">" + overview_force_svg + "</div></div>")
    if force_bar_svg or sea_bar_svg or keie_bar_svg:
        parts.append("<div class=\"card\"><h3>关键指标横向对比</h3>")
        for svg in (force_bar_svg, sea_bar_svg, keie_bar_svg):
            if svg:
                parts.append("<div class=\"chart\">" + svg + "</div>")
        parts.append("</div>")
    if per_job_charts:
        for ch in per_job_charts:
            parts.append(f"<div class=\"card\"><h3>{_h(ch['job'])}</h3><div class=\"chart\">{ch['force_svg']}</div>")
            if ch["energy_svg"]:
                parts.append(f"<div class=\"chart\">{ch['energy_svg']}</div>")
            parts.append("</div>")
    else:
        parts.append("<div class=\"note\">当前范围内没有可读取的 *_curve.csv 曲线文件；作业完成后运行后处理即可自动生成。</div>")

    parts.append("<h2>2. 作业汇总</h2><div class=\"table-wrap\"><table><thead><tr>")
    for label in ("作业名", "状态", "目录", "峰值力 / N", "峰值应变", "10% 力 / N", "SEA / (J/g)", "3% 后 KE/IE", "当前应变", "最后更新"):
        parts.append(f"<th>{label}</th>")
    parts.append("</tr></thead><tbody>")
    for j in jobs_for_export:
        m = j.get("metric") or {}
        st = j.get("sta") or {}
        def fmt_metric(key, d=4):
            v = m.get(key)
            return f"{float(v):.{d}f}" if is_float(v) else "—"
        def pct_txt(v, d=2):
            return f"{float(v) * 100:.{d}f}%" if is_float(v) else "—"
        parts.append("<tr>" + "".join(f"<td>{_h(v)}</td>" for v in (
            j["job"], STATUS_LABELS.get(j.get("status"), j.get("status")), j.get("dir", "") or "(根目录)",
            fmt_metric("peak_force_N", 2), pct_txt(m.get("peak_strain")), fmt_metric("force_at_10pct_N", 2),
            fmt_metric("SEA_J_per_g", 3), pct_txt(m.get("max_KE_IE_after_3pct"), 3) if is_float(m.get("max_KE_IE_after_3pct")) else "—",
            pct_txt(j.get("strain_now")), st.get("last_write") or "—",
        )) + "</tr>")
    parts.append("</tbody></table></div>")

    if metric_rows:
        parts.append("<h2>3. 指标明细</h2><div class=\"table-wrap\"><table><thead><tr>")
        for key in metric_fields:
            parts.append(f"<th>{_h(key)}</th>")
        parts.append("</tr></thead><tbody>")
        for row in metric_rows:
            parts.append("<tr>" + "".join(f"<td>{_h(row.get(k, ''))}</td>" for k in metric_fields) + "</tr>")
        parts.append("</tbody></table></div>")

    parts.append("<h2>4. 导出文件</h2><div class=\"card\"><ul>")
    for name in sorted(files):
        parts.append(f"<li>{_h(name)}</li>")
    parts.append("</ul></div>")
    parts.append("<div class=\"footer\">由 Abaqus 本机自动化控制台导出 · 数据只读快照 · 图表为离线 SVG，可直接归档或插入报告。</div></div></body></html>")
    files["report.html"] = "".join(parts).encode("utf-8")

    chosen = {}
    for key in selected_set:
        if key == "jobs_summary" and "summary/作业汇总.csv" in files:
            chosen["summary/作业汇总.csv"] = files["summary/作业汇总.csv"]
        elif key == "metrics_csv" and "summary/指标明细.csv" in files:
            chosen["summary/指标明细.csv"] = files["summary/指标明细.csv"]
        elif key == "queue_csv" and "summary/验证队列.csv" in files:
            chosen["summary/验证队列.csv"] = files["summary/验证队列.csv"]
        elif key == "job_curves":
            for name, data in files.items():
                if name.startswith("curves/") and name.endswith("_curve.csv") and name != "curves/全部作业_曲线合并.csv":
                    chosen[name] = data
        elif key == "curve_merged" and "curves/全部作业_曲线合并.csv" in files:
            chosen["curves/全部作业_曲线合并.csv"] = files["curves/全部作业_曲线合并.csv"]
        elif key == "charts_jobs":
            for name, data in files.items():
                if name.startswith("charts/jobs/"):
                    chosen[name] = data
        elif key == "charts_overview":
            for name, data in files.items():
                if name.startswith("charts/") and not name.startswith("charts/jobs/"):
                    chosen[name] = data
        elif key == "report" and "report.html" in files:
            chosen["report.html"] = files["report.html"]
        elif key == "json" and "data/overview.json" in files:
            chosen["data/overview.json"] = files["data/overview.json"]
    if not chosen:
        raise ValueError("所选导出项当前没有可导出的数据（例如尚未生成曲线或指标）")

    mime_by_suffix = {
        ".csv": "text/csv; charset=utf-8", ".svg": "image/svg+xml; charset=utf-8",
        ".html": "text/html; charset=utf-8", ".json": "application/json; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
    }
    if len(chosen) == 1:
        only_name, only_data = next(iter(chosen.items()))
        suffix = Path(only_name).suffix.lower()
        return Path(only_name).name, only_data, mime_by_suffix.get(suffix, "application/octet-stream")

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=7) as zf:
        zf.writestr("README.txt", files["README.txt"])
        for name in sorted(chosen):
            zf.writestr(name, chosen[name])
    scope_label = job_name or "全部"
    sel_label = "单项" if len(selected_set) == 1 else f"{len(selected_set)}项"
    zip_name = f"Abaqus_{safe_name}_{scope_label}_{stamp}_{sel_label}.zip"
    return zip_name, zip_buf.getvalue(), "application/zip"


def export_preview(project: dict, job_name: str = "", rel_dir: str = "", item: str = "") -> dict:
    """Return a structured, browser-previewable snapshot of one export item.

    Content is produced by the same export_bundle() path used for downloads so
    that the preview always matches what the user will actually receive.
    """
    item = str(item or "").strip()
    if item not in EXPORT_ITEM_KEYS:
        raise ValueError("未知的导出项：" + (item or "(空)"))
    filename, data, content_type = export_bundle(project, job_name, rel_dir, [item])
    result = {
        "ok": True,
        "item": item,
        "filename": filename,
        "size": len(data),
        "content_type": content_type,
    }
    suffix = Path(filename).suffix.lower()
    if content_type.startswith("application/zip"):
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            names = [n for n in zf.namelist() if n != "README.txt" and not n.endswith("/")]
            result["files"] = [{"name": n, "size": zf.getinfo(n).file_size} for n in names]
            images, csvs = [], []
            for name in names:
                raw = zf.read(name)
                low = name.lower()
                if low.endswith(".svg"):
                    images.append({"name": name, "svg": raw.decode("utf-8", errors="replace")})
                elif low.endswith(".csv"):
                    csvs.append({"name": name, "text": raw.decode("utf-8-sig", errors="replace")})
            if images:
                result["preview"] = {"type": "gallery", "images": images, "csvs": csvs}
            elif csvs:
                result["preview"] = {"type": "csv_collection", "csvs": csvs}
            else:
                result["preview"] = {"type": "files", "files": result["files"]}
    elif content_type.startswith("text/csv"):
        result["preview"] = {"type": "csv", "text": data.decode("utf-8-sig", errors="replace")}
    elif "svg" in content_type:
        result["preview"] = {"type": "gallery", "images": [{"name": filename, "svg": data.decode("utf-8", errors="replace")}]}
    elif content_type.startswith("text/html"):
        result["preview"] = {"type": "html", "html": data.decode("utf-8", errors="replace")}
    elif content_type.startswith("application/json"):
        result["preview"] = {"type": "json", "text": data.decode("utf-8", errors="replace")}
    else:
        result["preview"] = {"type": "binary", "suffix": suffix}
    return result


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "JJJieWQD-Cltrl/0.7.0"

    def log_message(self, fmt, *args):
        stream = sys.stderr
        if stream is None:
            return
        try:
            stream.write("[%s] %s\n" % (now_iso(), fmt % args))
        except Exception:
            pass

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_bytes(self, body: bytes, content_type: str, status=200, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_file_stream(self, path: Path, content_type: str, download_name: str):
        """Stream a file from disk in 1 MB chunks (never loads large ODBs into RAM)."""
        path = Path(path)
        size = path.stat().st_size
        suffix = path.suffix or ".bin"
        fallback = "download" + suffix
        disposition = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(download_name, safe='')}"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Disposition", disposition)
        self.send_header("X-Export-Filename", quote(download_name, safe=""))
        self.end_headers()
        try:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # Browser cancelled download or closed connection: harmless.
            pass

    def _serve_catalog(self, qs):
        if export_engine is None:
            self.send_json({"ok": False, "error": "导出分析模块加载失败：" + _EXPORT_ENGINE_IMPORT_ERROR}, 500)
            return
        pid = (qs.get("project") or [None])[0]
        project = get_project(pid)
        if not project:
            self.send_json({"ok": False, "error": "未找到项目"}, 404)
            return
        refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
        h0 = parse_h0(Path(project["path"]), project)
        ctx = export_engine.get_context(project, h0, refresh=refresh)
        catalog = export_engine.build_catalog(ctx)
        catalog["h0_mm"] = h0
        self.send_json(catalog)

    def _serve_new_preview(self, qs, file_id: str):
        if export_engine is None:
            self.send_json({"ok": False, "error": "导出分析模块加载失败：" + _EXPORT_ENGINE_IMPORT_ERROR}, 500)
            return
        pid = (qs.get("project") or [None])[0]
        project = get_project(pid)
        if not project:
            self.send_json({"ok": False, "error": "未找到项目"}, 404)
            return
        h0 = parse_h0(Path(project["path"]), project)
        ctx = export_engine.get_context(project, h0)
        try:
            entries = export_engine.select_entries(ctx, [file_id])
            result = export_engine.preview_entry(ctx, entries[0])
            if result.get("type") == "media":
                result["asset_url"] = "/api/export/asset?" + urlencode({"project": pid or "", "file": file_id})
            self.send_json(result)
        except ChartUnavailable as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
        except (ValueError, FileNotFoundError) as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"ok": False, "error": "预览生成失败：" + str(exc)}, 500)

    def _serve_asset(self, qs, project: dict, file_id: str):
        """Stream an existing image / GIF artifact inline for the preview <img> (no RAM caching)."""
        if export_engine is None:
            self.send_json({"ok": False, "error": "导出分析模块加载失败：" + _EXPORT_ENGINE_IMPORT_ERROR}, 500)
            return
        h0 = parse_h0(Path(project["path"]), project)
        ctx = export_engine.get_context(project, h0)
        try:
            entries = export_engine.select_entries(ctx, [file_id])
        except (ValueError, FileNotFoundError) as exc:
            self.send_json({"ok": False, "error": str(exc)}, 404)
            return
        entry = entries[0]
        if entry.get("kind") != "raw" or entry.get("ext", "").lower() not in (
                "png", "jpg", "jpeg", "webp", "bmp", "gif"):
            self.send_json({"ok": False, "error": "该条目不是可预览的图片或动图"}, 400)
            return
        path = Path(entry["path"])
        if not path.is_file():
            self.send_json({"ok": False, "error": "原始图片/动图已不存在"}, 404)
            return
        ctype = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                 ".bmp": "image/bmp", ".gif": "image/gif"}.get(path.suffix.lower(), "application/octet-stream")
        try:
            size = path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "private, max-age=15")
            self.send_header("Content-Disposition", "inline")
            self.end_headers()
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _serve_new_download(self, qs, files_raw: str):
        if export_engine is None:
            self.send_json({"ok": False, "error": "导出分析模块加载失败：" + _EXPORT_ENGINE_IMPORT_ERROR}, 500)
            return
        pid = (qs.get("project") or [None])[0]
        project = get_project(pid)
        if not project:
            self.send_json({"ok": False, "error": "未找到项目"}, 404)
            return
        file_ids = [x.strip() for x in files_raw.split(",") if x.strip()]
        if not file_ids:
            self.send_json({"ok": False, "error": "请至少勾选一个文件"}, 400)
            return
        h0 = parse_h0(Path(project["path"]), project)
        ctx = export_engine.get_context(project, h0)
        try:
            entries = export_engine.select_entries(ctx, file_ids)
        except (ValueError, FileNotFoundError) as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
            return
        if len(entries) == 1:
            entry = entries[0]
            if entry["kind"] == "raw":
                path = Path(entry["path"])
                if not path.is_file():
                    self.send_json({"ok": False, "error": "原始文件已不存在"}, 404)
                    return
                ext = path.suffix.lower()
                ctype = {
                    ".csv": "text/csv; charset=utf-8", ".json": "application/json; charset=utf-8",
                    ".svg": "image/svg+xml; charset=utf-8", ".html": "text/html; charset=utf-8",
                    ".txt": "text/plain; charset=utf-8", ".sta": "text/plain; charset=utf-8",
                    ".log": "text/plain; charset=utf-8", ".msg": "text/plain; charset=utf-8",
                    ".dat": "text/plain; charset=utf-8", ".inp": "text/plain; charset=utf-8",
                    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
                }.get(ext, "application/octet-stream")
                self.send_file_stream(path, ctype, entry["filename"])
                return
            try:
                data, ctype, filename = export_engine.render_download(ctx, entry)
            except ChartUnavailable as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
                return
            except (ValueError, FileNotFoundError) as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
                return
            suffix = Path(filename).suffix or ".bin"
            fallback = "export" + suffix
            disposition = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"
            self.send_bytes(data, ctype, extra_headers={
                "Content-Disposition": disposition,
                "X-Export-Filename": quote(filename, safe=""),
            })
            return
        # multiple entries -> streaming ZIP with only selected files
        tmp_path = None
        try:
            try:
                tmp_path, zip_name = export_engine.build_zip(ctx, entries)
            except ChartUnavailable as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
                return
            except (ValueError, FileNotFoundError) as exc:
                self.send_json({"ok": False, "error": str(exc)}, 400)
                return
            self.send_file_stream(Path(tmp_path), "application/zip", zip_name)
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8") or "{}")

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)
        try:
            if path == "/api/health":
                self.send_json({"ok": True, "time": now_iso(), "version": "0.7.0"})
                return
            if path == "/api/network":
                addr = getattr(self.server, "server_address", (HOST, PORT))
                self.send_json(mobile_lan_status(str(addr[0]), int(addr[1])))
                return
            if path == "/api/system":
                self.send_json(system_status())
                return
            if path == "/api/sim/options":
                if run_control is None:
                    self.send_json({"ok": False, "error": "任务控制模块未加载"}, 500)
                    return
                pid = (qs.get("project") or [None])[0]
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                self.send_json({
                    "ok": True,
                    "topology": run_control.cpu_topology(),
                    "prefs": run_control.load_prefs(project["id"]),
                    "abaqus_exists": bool(ABAQUS_CMD.exists()),
                    "abaqus_cmd": str(ABAQUS_CMD),
                    "memory": system_memory(),
                })
                return
            if path == "/api/projects":
                projects = load_projects()
                self.send_json({"ok": True, "projects": project_summaries(projects)})
                return
            if path == "/api/overview":
                pid = (qs.get("project") or [None])[0]
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                data = project_overview(project)
                data["project"] = project
                record_summary_from_overview(project, data)
                data["projects"] = project_summaries(load_projects())
                self.send_json(data)
                return
            if path == "/api/export/catalog":
                self._serve_catalog(qs)
                return
            if path == "/api/export/preview":
                pid = (qs.get("project") or [None])[0]
                job = (qs.get("job") or [""])[0]
                rel_dir = (qs.get("dir") or [""])[0]
                item = (qs.get("item") or [""])[0]
                file_id = (qs.get("file") or qs.get("id") or [""])[0]
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                if file_id:
                    self._serve_new_preview(qs, file_id)
                    return
                try:
                    self.send_json(export_preview(project, job, rel_dir, item))
                except (ValueError, FileNotFoundError) as exc:
                    self.send_json({"ok": False, "error": str(exc)}, 400)
                return
            if path == "/api/export/asset":
                pid = (qs.get("project") or [None])[0]
                file_id = (qs.get("file") or qs.get("id") or [""])[0]
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                if not file_id:
                    self.send_json({"ok": False, "error": "缺少文件标识"}, 400)
                    return
                self._serve_asset(qs, project, file_id)
                return
            if path == "/api/export/download":
                files_raw = (qs.get("files") or [""])[0]
                self._serve_new_download(qs, files_raw)
                return
            if path == "/api/export":
                pid = (qs.get("project") or [None])[0]
                job = (qs.get("job") or [""])[0]
                rel_dir = (qs.get("dir") or [""])[0]
                if qs.get("files"):
                    self._serve_new_download(qs, (qs.get("files") or [""])[0])
                    return
                items_raw = (qs.get("items") or [""])[0]
                selected = [x.strip() for x in items_raw.split(",") if x.strip()] if items_raw else None
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                try:
                    filename, data, content_type = export_bundle(project, job, rel_dir, selected)
                except (ValueError, FileNotFoundError) as exc:
                    self.send_json({"ok": False, "error": str(exc)}, 400)
                    return
                suffix = Path(filename).suffix or ".bin"
                fallback = "abaqus_export" + suffix
                disposition = f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"
                self.send_bytes(data, content_type, extra_headers={
                    "Content-Disposition": disposition,
                    "X-Export-Filename": quote(filename, safe=""),
                })
                return
            if path == "/api/job":
                pid = (qs.get("project") or [None])[0]
                job = (qs.get("job") or [""])[0]
                rel_dir = (qs.get("dir") or [""])[0]
                project = get_project(pid)
                if not project or not JOB_RE.match(job):
                    self.send_json({"error": "项目或作业名无效"}, 400)
                    return
                job_dir = resolve_job_dir(project, rel_dir)
                h0 = parse_h0(Path(project["path"]), project)
                scan = scan_project_files(Path(project["path"]))
                metrics = read_metrics(Path(project["path"]), scan["metrics_files"])
                active = active_jobs(query_processes())
                rec = None
                if run_control is not None:
                    rec = run_control.list_records(project["id"]).get(job)
                    if rec and rec.get("dir") != str(rel_dir or "").strip("/"):
                        rec = None
                    if rec is not None:
                        rec = run_control.reconcile_record(Path(project["path"]), rec)
                data = build_job(job_dir, job, active, metrics, h0, detail=True, control=rec)
                data["dir"] = rel_dir
                if rec is not None and run_control is not None:
                    data["control"] = run_control.control_view(Path(project["path"]), rec)
                elif run_control is not None:
                    rel_norm = rel_dir_from_root(Path(project["path"]), job_dir)
                    data["control"] = run_control.external_job_view(
                        project, job, rel_norm, data.get("status", ""),
                        active.get(job, {}).get("pid"),
                    )
                else:
                    data["control"] = {"managed": False, "state": "external" if data.get("status") == "running" else "none"}
                try:
                    data["builtin"] = detail_builtin_preview(
                        project, job_dir, job, rel_dir,
                        bool((data.get("curve") or {}).get("rows")),
                        bool(data.get("metric")),
                        h0,
                    )
                except Exception as exc:
                    data["builtin"] = {"available": False, "chart": None, "metrics": {}, "error": str(exc)}
                self.send_json(data)
                return
            if path == "/api/tail":
                pid = (qs.get("project") or [None])[0]
                rel_dir = (qs.get("dir") or [""])[0]
                name = (qs.get("name") or [""])[0]
                lines = int((qs.get("lines") or ["220"])[0])
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                self.send_json(tail_file(project, rel_dir, name, lines))
                return
            if path == "/api/raw":
                pid = (qs.get("project") or [None])[0]
                rel_dir = (qs.get("dir") or [""])[0]
                name = (qs.get("name") or [""])[0]
                project = get_project(pid)
                if not project:
                    self.send_json({"error": "未找到项目"}, 404)
                    return
                p = resolve_file(project, rel_dir, name)
                ctype = "application/octet-stream"
                suffix = p.suffix.lower()
                if suffix == ".png":
                    ctype = "image/png"
                elif suffix in {".jpg", ".jpeg"}:
                    ctype = "image/jpeg"
                elif suffix == ".gif":
                    ctype = "image/gif"
                elif suffix in {".csv", ".txt", ".log", ".sta", ".dat", ".msg", ".json", ".py", ".ps1", ".inp", ".env"}:
                    ctype = "text/plain; charset=utf-8"
                self.send_bytes(p.read_bytes(), ctype)
                return
            if path == "/" or path == "/index.html":
                self.send_bytes(INDEX_FILE.read_bytes(), "text/html; charset=utf-8")
                return
            if path in ("/m", "/m/", "/mobile", "/mobile.html"):
                if not MOBILE_FILE.exists():
                    self.send_json({"error": "mobile.html missing"}, 404)
                    return
                self.send_bytes(MOBILE_FILE.read_bytes(), "text/html; charset=utf-8")
                return
            self.send_json({"error": "not found"}, 404)
        except FileNotFoundError as exc:
            self.send_json({"error": str(exc)}, 404)
        except Exception as exc:
            self.send_json({"error": repr(exc)}, 500)

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            payload = self.read_json() if int(self.headers.get("Content-Length") or 0) else {}
            if parsed.path == "/api/mobile/lan/start":
                addr = getattr(self.server, "server_address", (HOST, PORT))
                self.send_json(start_mobile_lan(str(addr[0]), int(addr[1])))
                return
            if parsed.path == "/api/mobile/lan/stop":
                addr = getattr(self.server, "server_address", (HOST, PORT))
                self.send_json(stop_mobile_lan(str(addr[0]), int(addr[1])))
                return
            if parsed.path == "/api/sim/external":
                if run_control is None:
                    raise ValueError("任务控制模块未加载")
                project = get_project(payload.get("project"))
                if not project:
                    raise ValueError("未找到项目")
                job = str(payload.get("job") or "")
                action = str(payload.get("action") or "").strip().lower()
                if not JOB_RE.match(job):
                    raise ValueError("作业名无效")
                job_dir = resolve_job_dir(project, str(payload.get("dir") or ""))
                rel_norm = rel_dir_from_root(Path(project["path"]), job_dir)
                fresh_active = {}
                if action in ("freeze", "adopt_pause", "adopt_paused"):
                    fresh_active = active_jobs(_run_process_query())
                with _SIM_LOCK:
                    if action == "freeze":
                        rec = run_control.freeze_external(
                            project, job, rel_norm, ABAQUS_CMD,
                            (fresh_active.get(job) or {}).get("pid"),
                        )
                    elif action == "unfreeze":
                        rec = run_control.unfreeze_external(project, job, ABAQUS_CMD)
                    elif action == "adopt_pause":
                        rec = run_control.adopt_external_pause(
                            project, job, rel_norm, ABAQUS_CMD,
                            (fresh_active.get(job) or {}).get("pid"),
                        )
                    elif action == "adopt_paused":
                        if fresh_active.get(job):
                            raise ValueError("该外部作业仍在运行，请先冻结或等待结束后再接管断点")
                        rec = run_control.adopt_external_paused(project, job, rel_norm)
                    else:
                        raise ValueError("未知的外部任务控制动作")
                _invalidate_summary(project["id"])
                self.send_json({
                    "ok": True, "job": rec.get("job"),
                    "control": run_control.control_view(Path(project["path"]), rec),
                })
                return
            if parsed.path == "/api/sim/start":
                if run_control is None:
                    raise ValueError("任务控制模块未加载")
                project = get_project(payload.get("project"))
                if not project:
                    raise ValueError("未找到项目")
                with _SIM_LOCK:
                    root = Path(project["path"])
                    if not root.is_dir():
                        raise ValueError("项目目录不存在")
                    existing_jobs = set(scan_project_files(root).get("jobs", {}).keys())
                    rec = run_control.start_run(
                        project, payload.get("source_job") or "", payload.get("source_dir") or "",
                        payload.get("job") or "", payload.get("options") or {}, ABAQUS_CMD,
                        existing_jobs=existing_jobs,
                    )
                _invalidate_summary(project["id"])
                try:
                    if export_engine is not None:
                        export_engine.clear_context_cache()
                except Exception:
                    pass
                view = run_control.control_view(Path(project["path"]), rec)
                self.send_json({"ok": True, "job": rec.get("job"), "control": view})
                return
            if parsed.path == "/api/sim/pause":
                if run_control is None:
                    raise ValueError("任务控制模块未加载")
                project = get_project(payload.get("project"))
                if not project:
                    raise ValueError("未找到项目")
                with _SIM_LOCK:
                    rec = run_control.request_pause(project, payload.get("job") or "", ABAQUS_CMD)
                self.send_json({"ok": True, "job": rec.get("job"),
                                "control": run_control.control_view(Path(project["path"]), rec)})
                return
            if parsed.path == "/api/sim/resume":
                if run_control is None:
                    raise ValueError("任务控制模块未加载")
                project = get_project(payload.get("project"))
                if not project:
                    raise ValueError("未找到项目")
                with _SIM_LOCK:
                    rec = run_control.resume_run(project, payload.get("job") or "", payload.get("options") or {}, ABAQUS_CMD)
                _invalidate_summary(project["id"])
                self.send_json({"ok": True, "job": rec.get("job"),
                                "control": run_control.control_view(Path(project["path"]), rec)})
                return
            if parsed.path == "/api/detect-project":
                self.send_json({"ok": True, **detect_height_for_path(payload.get("path"))})
                return
            if parsed.path == "/api/projects":
                try:
                    project = add_project(payload)
                except ValueError as exc:
                    self.send_json({"ok": False, "error": str(exc)}, 400)
                    return
                self.send_json({"ok": True, "project": project,
                                "projects": project_summaries(load_projects())})
                return
            if parsed.path == "/api/projects/h0":
                try:
                    project = update_project_height(payload.get("id"), payload.get("height_mm"))
                except ValueError as exc:
                    self.send_json({"ok": False, "error": str(exc)}, 400)
                    return
                self.send_json({"ok": True, "project": project})
                return
            if parsed.path == "/api/pick-folder":
                path = pick_folder()
                self.send_json({"ok": True, "path": path})
                return
            if parsed.path == "/api/open-snapshot":
                pid = payload.get("project")
                project = get_project(pid)
                if not project:
                    raise ValueError("未找到项目")
                job = payload.get("job", "")
                rel_dir = payload.get("dir", "")
                self.send_json({"ok": True, **open_odb_snapshot(project, job, rel_dir)})
                return
            if parsed.path == "/api/open-run-dir":
                pid = payload.get("project")
                project = get_project(pid)
                if not project:
                    raise ValueError("未找到项目")
                os.startfile(project["path"])  # type: ignore[attr-defined]
                self.send_json({"ok": True, "dir": project["path"]})
                return
            self.send_json({"error": "not found"}, 404)
        except FileNotFoundError as exc:
            self.send_json({"ok": False, "error": str(exc)}, 404)
        except ValueError as exc:
            self.send_json({"ok": False, "error": str(exc)}, 400)
        except Exception as exc:
            self.send_json({"ok": False, "error": repr(exc)}, 500)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        try:
            payload = self.read_json() if int(self.headers.get("Content-Length") or 0) else {}
            if parsed.path == "/api/projects":
                pid = payload.get("id")
                ok = remove_project(pid)
                self.send_json({"ok": ok, "projects": project_summaries(load_projects())})
                return
            self.send_json({"error": "not found"}, 404)
        except Exception as exc:
            self.send_json({"ok": False, "error": repr(exc)}, 500)


def _lan_ipv4_addresses() -> list[str]:
    """Best-effort list of non-loopback IPv4 addresses on this computer."""
    found: list[str] = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and not ip.startswith("169.254."):
                found.append(ip)
        finally:
            s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in found:
                found.append(ip)
    except Exception:
        pass
    def _rank(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ip.startswith("172."):
            return 2
        return 3
    found.sort(key=_rank)
    return found


def _is_lan_bind(host: str) -> bool:
    h = str(host or "").strip().lower()
    return h in ("0.0.0.0", "::", "") or h not in ("127.0.0.1", "localhost", "::1")


def mobile_lan_status(bound_host: str = "127.0.0.1", bound_port: int | None = None) -> dict:
    """Describe whether the phone web UI is reachable over the local network."""
    port = int(bound_port or PORT)
    primary_lan = _is_lan_bind(bound_host)
    with _MOBILE_LOCK:
        lan_port = None
        if primary_lan:
            lan_port = port
        elif _MOBILE_HTTPD is not None:
            try:
                lan_port = int(_MOBILE_HTTPD.server_address[1])
            except Exception:
                lan_port = None
    ips = _lan_ipv4_addresses()
    enabled = lan_port is not None
    urls = [f"http://{ip}:{lan_port}/m" for ip in ips] if enabled else []
    return {
        "ok": True,
        "lan_enabled": enabled,
        "bound_host": str(bound_host or ""),
        "bound_port": port,
        "lan_port": lan_port,
        "ips": ips,
        "mobile_urls": urls,
        "local_mobile_url": f"http://127.0.0.1:{lan_port}/m" if enabled else f"http://127.0.0.1:{port}/m",
        "note": (
            "手机与电脑连接同一 Wi-Fi/局域网后，用手机浏览器打开上方地址；Abaqus 仍在电脑上运行。"
            if enabled else
            "手机访问未开启：点击下方按钮开启后，手机与电脑连接同一 Wi-Fi/局域网即可访问；仅在可信网络使用。"
        ),
    }


def start_mobile_lan(bound_host: str = "127.0.0.1", bound_port: int | None = None) -> dict:
    """Start an explicit opt-in LAN listener for the mobile web companion."""
    global _MOBILE_HTTPD, _MOBILE_THREAD
    port = int(bound_port or PORT)
    if _is_lan_bind(bound_host):
        return mobile_lan_status(bound_host, port)
    with _MOBILE_LOCK:
        if _MOBILE_HTTPD is not None:
            return mobile_lan_status(bound_host, port)
        candidates = []
        base = int(os.environ.get("RHFP_MOBILE_PORT") or (port + 1))
        candidates.append(base)
        candidates.extend(p for p in range(base + 1, base + 12))
        candidates.append(0)  # let the OS pick a free port as last resort
        last_error = None
        for p in candidates:
            try:
                httpd = ThreadingHTTPServer(("0.0.0.0", p), Handler)
            except OSError as exc:
                last_error = exc
                continue
            httpd.daemon_threads = True
            thread = threading.Thread(target=httpd.serve_forever, name="fea-console-mobile", daemon=True)
            thread.start()
            _MOBILE_HTTPD = httpd
            _MOBILE_THREAD = thread
            return mobile_lan_status(bound_host, port)
        raise OSError(f"无法启动手机访问端口：{last_error}")


def stop_mobile_lan(bound_host: str = "127.0.0.1", bound_port: int | None = None) -> dict:
    global _MOBILE_HTTPD, _MOBILE_THREAD
    with _MOBILE_LOCK:
        httpd = _MOBILE_HTTPD
        _MOBILE_HTTPD = None
        _MOBILE_THREAD = None
    if httpd is not None:
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            httpd.server_close()
        except Exception:
            pass
    return mobile_lan_status(bound_host, bound_port)


def _cli_bind_host() -> str:
    host = HOST
    args = list(sys.argv[1:])
    if "--lan" in args:
        host = "0.0.0.0"
    if "--host" in args:
        try:
            host = str(args[args.index("--host") + 1])
        except Exception:
            pass
    return host


def main():
    if not INDEX_FILE.exists():
        print(f"index.html missing: {INDEX_FILE}", file=sys.stderr)
        return 2
    bind_host = _cli_bind_host()
    try:
        httpd = ThreadingHTTPServer((bind_host, PORT), Handler)
    except OSError:
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        print(f"Console already running at http://127.0.0.1:{PORT}/")
        return 0
    local_url = f"http://127.0.0.1:{PORT}/"
    warm_caches_async()
    print(f"JJJieWQD-Cltrl console v0.7.0: {local_url}")
    if _is_lan_bind(bind_host):
        for ip in _lan_ipv4_addresses():
            print(f"Mobile UI (LAN): http://{ip}:{PORT}/m")
    print(f"Project registry: {CONFIG_FILE}")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(local_url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_mobile_lan(bind_host, PORT)
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
