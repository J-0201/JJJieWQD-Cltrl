# -*- coding: utf-8 -*-
"""Safe simulation run control for JJJieWQD-Cltrl.

The module starts *new* Abaqus jobs from a copied INP (the source job directory
is never modified), writes restart checkpoints into the copy, and implements
resumable pause:

1. ``start_run``  : copy INP, inject ``*RESTART, WRITE`` into the copy, launch
   Abaqus with the user's parallel / affinity options.
2. ``request_pause``: wait for the next checkpoint to be flushed, ask Abaqus to
   terminate the job cleanly, then keep the restart state on disk.
3. ``resume_run`` : ``abaqus job=<job> recover`` with new runtime options.

Every managed run gets a tiny JSON record under the app state directory; no
arrays, curves or solver data are cached in memory by this module.
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

JOB_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
RUN_SUBDIR = "console_runs"
RECORDS_FILE = "run_control.json"
MAX_RESTART_POINTS = 200

_RECORDS_LOCK = threading.RLock()
_PAUSE_THREADS = {}
_PAUSE_THREADS_LOCK = threading.RLock()
_TOPOLOGY_LOCK = threading.Lock()
_TOPOLOGY_CACHE = None

_PRIORITY_CLASSES = {
    "normal": 0x00000020,
    "below_normal": 0x00004000,
    "above_normal": 0x00008000,
    "high": 0x00000080,
}
_PRIORITY_LABELS = {
    "normal": "普通",
    "below_normal": "低于普通",
    "above_normal": "高于普通",
    "high": "高优先级",
}
_DOUBLE_VALUES = ("off", "explicit", "both", "constraint")
_PARALLEL_VALUES = ("domain", "loop")
_MP_MODES = ("threads", "mpi")
_AFFINITY_MODES = ("auto", "performance", "efficiency", "custom")
_SOLVERS = ("explicit", "standard")


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def state_root() -> Path:
    """Writable directory for tiny control records (never inside solver data)."""
    for key in ("FEA_CONSOLE_STATE_DIR", "FEA_CONSOLE_DATA_DIR"):
        value = os.environ.get(key)
        if value:
            return Path(value)
    return Path(os.environ.get("FEA_CONSOLE_HOME") or Path(__file__).resolve().parent) / "console_state"


def _records_path() -> Path:
    return state_root() / RECORDS_FILE


def _read_all_records() -> dict:
    path = _records_path()
    try:
        if path.is_file() and path.stat().st_size <= 8_000_000:
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                data.setdefault("projects", {})
                data.setdefault("prefs", {})
                return data
    except Exception:
        pass
    return {"projects": {}, "prefs": {}}


def _write_all_records(data: dict) -> None:
    path = _records_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def list_records(project_id: str) -> dict:
    pid = str(project_id or "")
    with _RECORDS_LOCK:
        data = _read_all_records()
        block = data.get("projects", {}).get(pid, {})
        return dict(block) if isinstance(block, dict) else {}


def get_record(project_id: str, job: str) -> dict | None:
    rec = list_records(project_id).get(str(job or ""))
    return dict(rec) if isinstance(rec, dict) else None


def save_record(project_id: str, rec: dict, prefs: dict | None = None) -> None:
    pid = str(project_id or "")
    job = str(rec.get("job") or "")
    if not pid or not job:
        raise ValueError("record missing project/job")
    with _RECORDS_LOCK:
        data = _read_all_records()
        projects = data.setdefault("projects", {})
        block = projects.setdefault(pid, {})
        block[job] = dict(rec)
        if prefs:
            data.setdefault("prefs", {})[pid] = dict(prefs)
        _write_all_records(data)


def load_prefs(project_id: str) -> dict:
    with _RECORDS_LOCK:
        data = _read_all_records()
        p = data.get("prefs", {}).get(str(project_id or ""))
        return dict(p) if isinstance(p, dict) else {}


def update_record(project_id: str, job: str, **changes) -> dict:
    with _RECORDS_LOCK:
        rec = get_record(project_id, job)
        if not rec:
            raise ValueError("未找到该作业的控制记录")
        rec.update(changes)
        rec["updated_at"] = now_iso()
        save_record(project_id, rec)
        return rec


def _append_history(rec: dict, action: str, message: str = "") -> None:
    history = list(rec.get("history") or [])
    history.append({"time": now_iso(), "action": action, "message": str(message or "")[:500]})
    rec["history"] = history[-40:]


# ---------------------------------------------------------------------------
# CPU topology (Windows 10+ GetSystemCpuSetInformation, with safe fallback)
# ---------------------------------------------------------------------------

def _windows_cpu_sets() -> list:
    if os.name != "nt":
        return []
    try:
        kernel32 = ctypes.windll.kernel32
        size = ctypes.c_uint32(0)
        kernel32.GetSystemCpuSetInformation(None, 0, ctypes.byref(size), None, 0)
        if not size.value or size.value > 1024 * 1024:
            return []
        buf = ctypes.create_string_buffer(size.value)
        ok = kernel32.GetSystemCpuSetInformation(buf, size.value, ctypes.byref(size), None, 0)
        if not ok:
            return []
        out = []
        off = 0
        while off + 16 <= size.value:
            entry_size, entry_type = struct.unpack_from("<II", buf, off)
            if entry_size <= 0 or off + entry_size > size.value:
                break
            if entry_type == 0 and entry_size >= 24:
                # SYSTEM_CPU_SET_INFORMATION.CpuSet (packed after the 8-byte header)
                cpu_id, group, lpi, core_idx, _llc, _numa, eff, _flags = struct.unpack_from(
                    "<IHBBBBBB", buf, off + 8
                )
                out.append({
                    "id": int(cpu_id), "group": int(group), "lpi": int(lpi),
                    "core_id": int(core_idx), "efficiency_class": int(eff),
                })
            off += entry_size
        return out
    except Exception:
        return []


def cpu_topology(refresh: bool = False) -> dict:
    """Return logical CPU sets, P/E-core masks and a hybrid detection flag."""
    global _TOPOLOGY_CACHE
    with _TOPOLOGY_LOCK:
        if _TOPOLOGY_CACHE is not None and not refresh:
            return json.loads(json.dumps(_TOPOLOGY_CACHE))

    logical = os.cpu_count() or 1
    native_cpus = _windows_cpu_sets()
    cpus = list(native_cpus)
    if not cpus:
        cpus = [{"id": i, "group": 0, "lpi": i, "core_id": i, "efficiency_class": 0} for i in range(logical)]
    cpus.sort(key=lambda c: (c["group"], c["lpi"]))
    eff_values = sorted({c["efficiency_class"] for c in cpus})
    hybrid = len(eff_values) > 1
    top_eff = max(eff_values) if eff_values else 0

    for c in cpus:
        c["smt_siblings"] = sum(1 for o in cpus if o["group"] == c["group"] and o["core_id"] == c["core_id"])
        if hybrid:
            c["kind"] = "performance" if c["efficiency_class"] == top_eff else "efficiency"
        else:
            c["kind"] = "standard"

    def group_info(kind: str) -> dict:
        items = [c for c in cpus if c["kind"] == kind]
        mask = 0
        for c in items:
            if c["group"] == 0 and 0 <= c["lpi"] < 64:
                mask |= (1 << c["lpi"])
        return {
            "logical": len(items),
            "physical": len({(c["group"], c["core_id"]) for c in items}),
            "mask": mask,
            "lpis": [c["lpi"] for c in items],
        }

    full_mask = 0
    for c in cpus:
        if c["group"] == 0 and 0 <= c["lpi"] < 64:
            full_mask |= (1 << c["lpi"])
    physical = len({(c["group"], c["core_id"]) for c in cpus})
    perf = group_info("performance")
    eff = group_info("efficiency")
    standard = group_info("standard")
    data = {
        "logical": len(cpus),
        "physical": physical,
        "hybrid": hybrid,
        "kinds": [
            {"kind": "performance", "label": "性能核 P-core", "logical": perf["logical"], "physical": perf["physical"], "mask": perf["mask"], "lpis": perf["lpis"]},
            {"kind": "efficiency", "label": "能效核 E-core", "logical": eff["logical"], "physical": eff["physical"], "mask": eff["mask"], "lpis": eff["lpis"]},
            {"kind": "standard", "label": "标准核心", "logical": standard["logical"], "physical": standard["physical"], "mask": standard["mask"], "lpis": standard["lpis"]},
        ] if hybrid else [
            {"kind": "standard", "label": "逻辑处理器", "logical": len(cpus), "physical": physical, "mask": full_mask, "lpis": [c["lpi"] for c in cpus]},
        ],
        "performance": perf,
        "efficiency": eff,
        "standard": standard,
        "full_mask": full_mask,
        "full_mask_hex": hex(full_mask),
        "cpus": [
            {
                "lpi": c["lpi"], "group": c["group"], "core_id": c["core_id"],
                "efficiency_class": c["efficiency_class"], "kind": c["kind"],
                "smt": c["smt_siblings"] > 1,
            }
            for c in cpus
        ],
        "recommended": {
            "cpus": min(8, int(perf["logical"] if hybrid and perf["logical"] else len(cpus))) or 1,
            "domains": min(8, int(perf["logical"] if hybrid and perf["logical"] else len(cpus))) or 1,
        },
        "source": "GetSystemCpuSetInformation" if native_cpus else "logical-fallback",
    }
    with _TOPOLOGY_LOCK:
        _TOPOLOGY_CACHE = data
    return json.loads(json.dumps(data))


def _popcount(x: int) -> int:
    try:
        return bin(int(x)).count("1")
    except Exception:
        return 0


def mask_to_lpis(mask: int, topology: dict) -> list:
    allowed = {c["lpi"] for c in topology.get("cpus", []) if c.get("group", 0) == 0}
    return [i for i in range(64) if (int(mask) >> i) & 1 and i in allowed]


def _affinity_label(mode: str, mask, topology: dict) -> str:
    if mode == "auto" or mask is None:
        return "自动（不绑定）"
    lpis = mask_to_lpis(int(mask), topology)
    if mode == "performance" and topology.get("hybrid"):
        return f"仅性能核 P-core（{len(lpis)} 逻辑线程）"
    if mode == "efficiency" and topology.get("hybrid"):
        return f"仅能效核 E-core（{len(lpis)} 逻辑线程）"
    if not topology.get("hybrid"):
        return f"全部逻辑处理器（{len(lpis)} 个）"
    return "自定义逻辑核心：" + ",".join(str(x) for x in lpis[:24]) + ("…" if len(lpis) > 24 else "")


# ---------------------------------------------------------------------------
# Option validation
# ---------------------------------------------------------------------------

def _to_int(value, name: str, default, lo: int, hi: int):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是整数")
    try:
        f = float(value)
    except Exception:
        raise ValueError(f"{name} 必须是整数")
    if not math.isfinite(f) or abs(f - round(f)) > 1e-9:
        raise ValueError(f"{name} 必须是整数")
    i = int(round(f))
    if i < lo or i > hi:
        raise ValueError(f"{name} 必须在 {lo}–{hi} 之间")
    return i


def _parse_extra_args(text: str) -> list:
    raw = str(text or "").strip()
    if not raw:
        return []
    if len(raw) > 600:
        raise ValueError("附加参数过长（最多 600 字符）")
    try:
        tokens = shlex.split(raw, posix=False)
    except Exception:
        tokens = raw.split()
    clean = []
    for tok in tokens:
        tok = str(tok).strip().strip('"').strip("'")
        if not tok:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_./\\:=+-]+", tok):
            raise ValueError(f"附加参数包含不支持的字符：{tok}")
        low = tok.lower()
        if low in {"interactive", "background", "recover", "terminate", "suspend", "resume", "oldjob", "input"}:
            raise ValueError(f"附加参数不能覆盖保留选项：{tok}")
        if re.match(r"^(job|input|oldjob|interactive|recover|terminate)=", low):
            raise ValueError(f"附加参数不能覆盖保留选项：{tok}")
        clean.append(tok)
    return clean


def normalize_options(raw: dict | None, topology: dict, solver: str = "explicit") -> dict:
    raw = raw if isinstance(raw, dict) else {}
    logical = max(1, int(topology.get("logical") or 1))
    cpus = _to_int(raw.get("cpus"), "使用核数 cpus", min(topology.get("recommended", {}).get("cpus", 1), logical), 1, logical)
    parallel = str(raw.get("parallel") or "domain").strip().lower()
    if parallel not in _PARALLEL_VALUES:
        raise ValueError("并行模式只能是 domain 或 loop")
    if parallel == "loop":
        domains = 1
    else:
        domains = _to_int(raw.get("domains"), "计算域数 domains", cpus, 1, cpus)
    mp_mode = str(raw.get("mp_mode") or "threads").strip().lower()
    if mp_mode not in _MP_MODES:
        raise ValueError("并行通信模式只能是 threads 或 mpi")
    if mp_mode == "mpi" and parallel != "domain":
        raise ValueError("mp_mode=mpi 仅支持 parallel=domain（区域分解并行）")
    tppm = None
    if mp_mode == "mpi":
        val = raw.get("threads_per_mpi_process")
        if val not in (None, ""):
            tppm = _to_int(val, "每 MPI 进程线程数", 1, 1, cpus)
    double = str(raw.get("double") or "off").strip().lower()
    if double not in _DOUBLE_VALUES:
        raise ValueError("双精度选项只能是 off / explicit / both / constraint")
    priority = str(raw.get("priority") or "normal").strip().lower()
    if priority not in _PRIORITY_CLASSES:
        raise ValueError("进程优先级选项无效")
    affinity_mode = str(raw.get("affinity_mode") or "auto").strip().lower()
    if affinity_mode not in _AFFINITY_MODES:
        raise ValueError("CPU 绑定选项无效")
    full_mask = int(topology.get("full_mask") or 0)
    mask = None
    if affinity_mode == "performance":
        mask = int(topology.get("performance", {}).get("mask") or 0)
        if not mask:
            if topology.get("hybrid"):
                raise ValueError("当前 CPU 未检测到性能核可绑定")
            mask = full_mask
    elif affinity_mode == "efficiency":
        mask = int(topology.get("efficiency", {}).get("mask") or 0)
        if not mask:
            raise ValueError("当前 CPU 未检测到能效核，无法选择仅能效核")
    elif affinity_mode == "custom":
        lpis_raw = raw.get("affinity_lpis")
        mask_raw = raw.get("affinity_mask")
        if lpis_raw not in (None, "", []):
            if isinstance(lpis_raw, str):
                lpis_raw = [x.strip() for x in re.split(r"[\s,;]+", lpis_raw) if x.strip() != ""]
            if not isinstance(lpis_raw, (list, tuple)):
                raise ValueError("自定义核心列表格式无效")
            allowed = {int(c["lpi"]) for c in topology.get("cpus", []) if int(c.get("group", 0)) == 0}
            mask = 0
            for item in lpis_raw:
                try:
                    lpi = int(item)
                except Exception:
                    raise ValueError(f"自定义核心编号无效：{item}")
                if lpi not in allowed or lpi < 0 or lpi >= 64:
                    raise ValueError(f"逻辑处理器 {lpi} 不存在或不可绑定")
                mask |= (1 << lpi)
        elif mask_raw not in (None, ""):
            try:
                mask = int(str(mask_raw), 0)
            except Exception:
                raise ValueError("CPU 亲和性掩码必须是整数或 0x 十六进制")
            if mask <= 0 or (mask & ~full_mask) != 0:
                raise ValueError("CPU 亲和性掩码超出本机可用的逻辑处理器范围")
        else:
            raise ValueError("自定义核心绑定至少需要选择一个逻辑处理器")
        if mask <= 0:
            raise ValueError("自定义核心绑定至少需要选择一个逻辑处理器")
    if mask is not None:
        selected = _popcount(mask & full_mask)
        if selected <= 0:
            raise ValueError("所选 CPU 绑定不包含可用的逻辑处理器")
        if cpus > selected:
            raise ValueError(f"所选绑定只包含 {selected} 个逻辑处理器，小于使用核数 {cpus}；请减少核数或扩大 CPU 绑定范围")
    extra_text = str(raw.get("extra_args") or "").strip()
    _parse_extra_args(extra_text)  # validate only; keep the exact text for display
    restart_intervals = _to_int(raw.get("restart_intervals"), "断点保存点数", 10, 1, 100)
    scratch = str(raw.get("scratch") or "").strip()
    if len(scratch) > 500 or any(ch in scratch for ch in '<>"|\r\n'):
        raise ValueError("临时目录路径无效")
    result = {
        "cpus": cpus,
        "parallel": parallel,
        "domains": domains,
        "mp_mode": mp_mode,
        "threads_per_mpi_process": tppm,
        "memory_mb": _to_int(raw.get("memory_mb"), "内存上限", None, 64, 1_000_000) if raw.get("memory_mb") not in (None, "") else None,
        "gpus": _to_int(raw.get("gpus"), "GPU 数", 0, 0, 16),
        "double": double,
        "priority": priority,
        "affinity_mode": affinity_mode,
        "affinity_lpis": mask_to_lpis(mask, topology) if mask is not None else [],
        "affinity_mask": int(mask) if mask is not None else None,
        "affinity_label": _affinity_label(affinity_mode, mask, topology),
        "restart_intervals": restart_intervals,
        "scratch": scratch,
        "extra_args": extra_text,
        "solver": solver if solver in _SOLVERS else "standard",
    }
    return result


# ---------------------------------------------------------------------------
# Command line / INP preparation
# ---------------------------------------------------------------------------

def _abaqus_env(scratch: str | Path | None = None) -> dict:
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    if scratch:
        sp = str(scratch)
        env["TEMP"] = sp
        env["TMP"] = sp
    return env


def _windows_cmd(abaqus_cmd: str | Path, *args) -> list:
    cmd = [str(abaqus_cmd), *[str(a) for a in args]]
    if os.name == "nt":
        return ["cmd.exe", "/d", "/c", *cmd]
    return cmd


def build_run_command(abaqus_cmd: str | Path, job: str, options: dict, mode: str = "start", input_name: str | None = None) -> list:
    args = [f"job={job}"]
    if mode == "recover":
        args.append("recover")
    else:
        args.append(f"input={input_name or (job + '.inp')}")
    args += [
        f"cpus={int(options.get('cpus') or 1)}",
        f"parallel={options.get('parallel') or 'domain'}",
        f"mp_mode={options.get('mp_mode') or 'threads'}",
    ]
    if (options.get("parallel") or "domain") == "domain":
        args.append(f"domains={int(options.get('domains') or 1)}")
    if (options.get("mp_mode") or "threads") == "mpi" and options.get("threads_per_mpi_process"):
        args.append(f"threads_per_mpi_process={int(options['threads_per_mpi_process'])}")
    if options.get("memory_mb"):
        args.append(f"memory={int(options['memory_mb'])}mb")
    if int(options.get("gpus") or 0) > 0:
        args.append(f"gpus={int(options['gpus'])}")
    if (options.get("double") or "off") != "off":
        args.append(f"double={options['double']}")
    scratch = options.get("scratch")
    if scratch:
        args.append(f"scratch={scratch}")
    args += _parse_extra_args(options.get("extra_args") or "")
    args.append("interactive")
    return _windows_cmd(abaqus_cmd, *args)


def build_terminate_command(abaqus_cmd: str | Path, job: str) -> list:
    return _windows_cmd(abaqus_cmd, "terminate", f"job={job}")


def detect_solver(inp_path: Path) -> str:
    pattern = re.compile(rb"(?im)^\s*\*DYNAMIC\s*,\s*EXPLICIT\b")
    tail = b""
    try:
        with Path(inp_path).open("rb") as f:
            while True:
                chunk = f.read(2 * 1024 * 1024)
                if not chunk:
                    break
                buf = tail + chunk
                if pattern.search(buf):
                    return "explicit"
                tail = buf[-256:]
    except Exception:
        pass
    return "standard"


def _rewrite_include_line(raw: bytes, source_dir: Path) -> bytes:
    m = re.search(rb"(?i)\bINPUT\s*=\s*", raw)
    if not m:
        return raw
    start = m.end()
    rest = raw[start:]
    quote = b""
    if rest[:1] in (b'"', b"'"):
        quote = rest[:1]
        end = rest.find(quote, 1)
        if end <= 1:
            return raw
        val = rest[1:end]
        after = rest[end + 1:]
    else:
        m2 = re.match(rb"([^,\s\r\n]+)", rest)
        if not m2:
            return raw
        val = m2.group(1)
        after = rest[len(val):]
    try:
        text = val.decode("utf-8", errors="replace")
    except Exception:
        return raw
    if not text or os.path.isabs(text):
        return raw
    candidate = (source_dir / text).resolve()
    if not candidate.exists():
        return raw
    new_val = str(candidate).encode("utf-8")
    return raw[:start] + quote + new_val + quote + after


def rewrite_input_for_restart(source_inp: Path, dest_inp: Path, solver: str, restart_intervals: int) -> dict:
    """Stream-copy an INP, injecting a restart-write card into every *STEP.

    The source file is opened read-only and never modified. Existing
    ``*RESTART, WRITE`` cards are replaced so the requested checkpoint count
    wins. Relative ``*INCLUDE, INPUT=`` paths are rewritten to absolute paths
    because the copy lives in a new run directory.
    """
    source_inp = Path(source_inp)
    dest_inp = Path(dest_inp)
    source_dir = source_inp.parent
    if solver == "explicit":
        card = f"*RESTART, WRITE, NUMBER INTERVAL={int(restart_intervals)}, TIME MARKS=NO"
    else:
        card = f"*RESTART, WRITE, FREQUENCY={int(restart_intervals)}"
    card_b = card.encode("ascii") + b"\r\n"
    steps = 0
    removed = 0
    rewritten_includes = 0
    # Abaqus requires the procedure card (*DYNAMIC / *STATIC ...) to be the
    # first option inside *STEP.  A *RESTART, WRITE card placed before it is
    # rejected with "A PROCEDURE OPTION IS MISSING FOR STEP".  Therefore the
    # card is inserted after the procedure card and its data line(s), right
    # before the next step-level keyword.
    state = "outside"  # outside -> await_proc -> after_proc -> in_step
    try:
        with source_inp.open("rb") as fin, dest_inp.open("wb") as fout:
            for raw in fin:
                stripped = raw.strip()
                upper = stripped.upper()
                if upper.startswith(b"*RESTART") and re.search(rb"(?i)\bWRITE\b", upper):
                    removed += 1
                    continue
                if upper.startswith(b"*INCLUDE"):
                    new_raw = _rewrite_include_line(raw, source_dir)
                    if new_raw != raw:
                        rewritten_includes += 1
                    raw = new_raw
                    upper = raw.strip().upper()
                is_comment = upper.startswith(b"**")
                is_keyword = (not is_comment) and upper.startswith(b"*")
                if is_keyword:
                    is_step = upper.startswith(b"*STEP") and (
                        len(upper) == 5 or upper[5:6] in (b",", b" ", b"\t")
                    )
                    is_end_step = upper.startswith(b"*END STEP") or upper.startswith(b"*ENDSTEP")
                    if is_step and state == "outside":
                        fout.write(raw)
                        if not raw.endswith(b"\n"):
                            fout.write(b"\r\n")
                        state = "await_proc"
                        continue
                    if state == "await_proc":
                        # First keyword after *STEP is the procedure card
                        # (*DYNAMIC, *STATIC, ...).  Keep it directly after *STEP.
                        fout.write(raw)
                        if not raw.endswith(b"\n"):
                            fout.write(b"\r\n")
                        state = "after_proc"
                        continue
                    if state == "after_proc":
                        # First keyword after the procedure data lines: put the
                        # restart request immediately before it.
                        fout.write(card_b)
                        steps += 1
                        state = "outside" if is_end_step else "in_step"
                        fout.write(raw)
                        if not raw.endswith(b"\n"):
                            fout.write(b"\r\n")
                        continue
                    if state == "in_step" and is_end_step:
                        state = "outside"
                    fout.write(raw)
                    if not raw.endswith(b"\n"):
                        fout.write(b"\r\n")
                    continue
                # Non-keyword line: procedure data, step data or comment.
                fout.write(raw)
                if not raw.endswith(b"\n"):
                    fout.write(b"\r\n")
            if state == "after_proc":
                fout.write(card_b)
                steps += 1
    except Exception:
        try:
            if dest_inp.exists():
                dest_inp.unlink()
        except Exception:
            pass
        raise
    if steps <= 0:
        try:
            dest_inp.unlink()
        except Exception:
            pass
        raise ValueError("源 INP 中没有找到 *STEP 分析步，无法注入断点保存卡片")
    return {
        "solver": solver, "steps": steps, "removed_restart_cards": removed,
        "rewritten_includes": rewritten_includes, "restart_card": card,
        "input_size": dest_inp.stat().st_size,
    }


# ---------------------------------------------------------------------------
# Windows process helpers: affinity / priority / process tree
# ---------------------------------------------------------------------------

if os.name == "nt":
    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_ulong),
            ("cntUsage", ctypes.c_ulong),
            ("th32ProcessID", ctypes.c_ulong),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_ulong),
            ("cntThreads", ctypes.c_ulong),
            ("th32ParentProcessID", ctypes.c_ulong),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_ulong),
            ("szExeFile", ctypes.c_wchar * 260),
        ]


def _pid_alive(pid) -> bool:
    if not pid:
        return False
    pid = int(pid)
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        k32.GetExitCodeProcess.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        h = k32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong(0)
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok and code.value == 259)  # STILL_ACTIVE
    except Exception:
        return False


def _process_table() -> list:
    if os.name != "nt":
        return []
    rows = []
    snap = None
    try:
        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.argtypes = [ctypes.c_ulong, ctypes.c_ulong]
        k32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
        k32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32FirstW.restype = ctypes.c_int
        k32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
        k32.Process32NextW.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        snap = k32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
        if not snap or snap == ctypes.c_void_p(-1).value:
            return []
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = k32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            rows.append({
                "pid": int(entry.th32ProcessID), "ppid": int(entry.th32ParentProcessID),
                "name": str(entry.szExeFile or ""),
            })
            ok = k32.Process32NextW(snap, ctypes.byref(entry))
    except Exception:
        rows = []
    finally:
        if snap and snap != ctypes.c_void_p(-1).value:
            try:
                ctypes.windll.kernel32.CloseHandle(snap)
            except Exception:
                pass
    return rows


def _descendant_pids(root_pid: int) -> list:
    rows = _process_table()
    children = {}
    for r in rows:
        children.setdefault(r["ppid"], []).append(r["pid"])
    seen = []
    stack = [int(root_pid)]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.append(cur)
        stack.extend(children.get(cur, []))
    return seen


def _set_process_prefs(pid: int, mask: int | None, priority: str | None) -> bool:
    if os.name != "nt":
        return False
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        k32.SetProcessAffinityMask.restype = ctypes.c_int
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        k32.SetPriorityClass.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        h = k32.OpenProcess(0x0200 | 0x0400, 0, int(pid))  # SET_INFORMATION | QUERY_INFORMATION
        if not h:
            return False
        ok = True
        if mask is not None:
            ok = bool(k32.SetProcessAffinityMask(h, ctypes.c_size_t(int(mask)))) and ok
        if priority in _PRIORITY_CLASSES:
            ok = bool(k32.SetPriorityClass(h, int(_PRIORITY_CLASSES[priority]))) and ok
        k32.CloseHandle(h)
        return ok
    except Exception:
        return False


def apply_process_tree(root_pid: int, mask: int | None = None, priority: str | None = None) -> int:
    if os.name != "nt":
        return 0
    applied = 0
    for pid in _descendant_pids(root_pid):
        if _set_process_prefs(pid, mask, priority):
            applied += 1
    return applied


def _watch_process_prefs(root_pid: int, mask: int | None, priority: str | None, stop_event: threading.Event, max_seconds: float = 90.0) -> None:
    """Apply affinity/priority to late-spawned solver children (cheap daemon)."""
    deadline = time.time() + max_seconds
    while not stop_event.is_set() and time.time() < deadline and _pid_alive(root_pid):
        try:
            apply_process_tree(root_pid, mask, priority)
        except Exception:
            pass
        stop_event.wait(0.6)


def _start_prefs_watcher(root_pid: int, mask: int | None, priority: str | None) -> None:
    apply_process_tree(root_pid, mask, priority)
    if mask is None and (not priority or priority == "normal"):
        return
    stop = threading.Event()
    threading.Thread(target=_watch_process_prefs, args=(root_pid, mask, priority, stop), daemon=True,
                     name="fea-prefs-watch-%s" % root_pid).start()


def _spawn_abaqus(abaqus_cmd, job: str, run_dir: Path, options: dict, mode: str, log_name: str, scratch: Path) -> subprocess.Popen:
    cmd = build_run_command(abaqus_cmd, job, options, mode=mode, input_name=f"{job}.inp" if mode == "start" else None)
    log_path = run_dir / log_name
    env = _abaqus_env(scratch)
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    log_f = None
    try:
        log_f = log_path.open("ab", buffering=0)
        try:
            log_f.write(("\r\n===== %s %s =====\r\n%s\r\n" % (mode, now_iso(), subprocess.list2cmdline(cmd))).encode("utf-8", errors="replace"))
        except Exception:
            pass
        proc = subprocess.Popen(
            cmd, cwd=str(run_dir), env=env, stdin=subprocess.DEVNULL,
            stdout=log_f, stderr=subprocess.STDOUT, creationflags=flags,
        )
    finally:
        if log_f is not None:
            try:
                log_f.close()
            except Exception:
                pass
    return proc


# ---------------------------------------------------------------------------
# Status parsing (small tail reads only)
# ---------------------------------------------------------------------------

def sta_info(job_dir: Path, job: str) -> dict:
    p = Path(job_dir) / f"{job}.sta"
    info = {"exists": False, "success": False, "failed": False, "restart_points": [], "latest_restart": None}
    if not p.is_file():
        return info
    info["exists"] = True
    try:
        size = p.stat().st_size
        with p.open("rb") as f:
            if size > 600_000:
                f.seek(size - 600_000)
            data = f.read()
        text = data.decode("utf-8", errors="replace")
        upper = text.upper()
        info["success"] = "THE ANALYSIS HAS COMPLETED SUCCESSFULLY" in upper
        info["failed"] = any(m in upper for m in (
            "EXITED WITH ERRORS", "ABORTED", "ABAQUS ERROR:", "ERROR RUNNING", "TOO MANY ATTEMPTS",
            "ANALYSIS EXITED WITH ERRORS",
        )) and not info["success"]
        points = []
        for m in re.finditer(r"(?mi)^\s*Restart Number\s+(\d+)\s+at\s+([0-9.Ee+-]+)", text):
            try:
                points.append({"number": int(m.group(1)), "time_s": float(m.group(2))})
            except Exception:
                continue
        info["restart_points"] = points[-MAX_RESTART_POINTS:]
        info["latest_restart"] = info["restart_points"][-1] if info["restart_points"] else None
    except Exception:
        pass
    return info


def _checkpoint_files(run_dir: Path, job: str) -> dict:
    need = [".abq", ".mdl", ".pac", ".prt", ".res", ".sel", ".stt"]
    found, missing = {}, []
    for sfx in need:
        p = run_dir / f"{job}{sfx}"
        try:
            if p.is_file() and p.stat().st_size > 0:
                found[sfx] = p.stat().st_size
            else:
                missing.append(sfx)
        except Exception:
            missing.append(sfx)
    return {"ok": not missing, "missing": missing, "files": found}


# ---------------------------------------------------------------------------
# Run records lifecycle
# ---------------------------------------------------------------------------

def pause_thread_active(project_id: str, job: str) -> bool:
    with _PAUSE_THREADS_LOCK:
        t = _PAUSE_THREADS.get((str(project_id or ""), str(job or "")))
        return bool(t and (t.is_alive() or t.ident is None))


def reconcile_record(project_root: str | Path, rec: dict, persist: bool = True) -> dict:
    """Bring one record in sync with process/filesystem state (cheap)."""
    project_root = Path(project_root)
    state = rec.get("state")
    job = rec.get("job")
    run_dir = project_root / rec.get("dir", "")
    alive = _pid_alive(rec.get("pid"))
    changed = False
    if state in ("running", "pausing"):
        if not alive:
            if state == "pausing" and pause_thread_active(rec.get("project_id"), job):
                return rec
            info = sta_info(run_dir, job)
            if info["success"]:
                rec["state"] = "completed"
                rec["completed_at"] = now_iso()
            elif state == "pausing":
                rec["state"] = "paused"
                rec["paused_at"] = now_iso()
            elif info["failed"]:
                rec["state"] = "failed"
            else:
                rec["state"] = "stopped"
            rec["pid"] = None
            rec["updated_at"] = now_iso()
            changed = True
        elif state == "pausing" and not pause_thread_active(rec.get("project_id"), job):
            # The app was restarted while a pause request was pending: the
            # worker thread is gone but Abaqus is still running.  Let the user
            # request pause again instead of leaving the UI stuck on pausing.
            rec["state"] = "running"
            rec["pause_error"] = "上次暂停请求未完成（应用可能已重启），作业仍在运行；请重新点击暂停"
            rec["updated_at"] = now_iso()
            changed = True
    elif state == "paused":
        # If a process for this job is still alive (e.g. manually resumed), do not
        # pretend it is paused; leave the state for the pause worker / user.
        if alive:
            rec["state"] = "running"
            rec["updated_at"] = now_iso()
            changed = True
    if changed and persist and rec.get("project_id") and job:
        try:
            save_record(rec["project_id"], rec)
        except Exception:
            pass
    return rec


def control_view(project_root: str | Path, rec: dict) -> dict:
    run_dir = Path(project_root) / rec.get("dir", "")
    job = rec.get("job", "")
    info = sta_info(run_dir, job)
    state = rec.get("state", "stopped")
    solver = rec.get("solver", "standard")
    pause_reason = ""
    if solver != "explicit":
        pause_reason = "断点暂停/恢复当前仅支持 Abaqus/Explicit 作业"
    can_pause = bool(state == "running" and solver == "explicit" and _pid_alive(rec.get("pid")))
    can_resume = bool(state == "paused" and solver == "explicit" and _checkpoint_files(run_dir, job)["ok"])
    if state == "paused" and solver == "explicit" and not can_resume:
        pause_reason = "断点文件不完整，无法恢复；请检查运行目录"
    return {
        "managed": True,
        "job": job,
        "state": state,
        "pid": rec.get("pid"),
        "solver": solver,
        "source_job": rec.get("source_job", ""),
        "source_dir": rec.get("source_dir", ""),
        "dir": rec.get("dir", ""),
        "input_file": rec.get("input_file", ""),
        "started_at": rec.get("started_at"),
        "updated_at": rec.get("updated_at"),
        "paused_at": rec.get("paused_at"),
        "resumed_at": rec.get("resumed_at"),
        "completed_at": rec.get("completed_at"),
        "resume_count": rec.get("resume_count", 0),
        "last_error": rec.get("last_error") or rec.get("pause_error") or "",
        "options": rec.get("options") or {},
        "affinity_label": (rec.get("options") or {}).get("affinity_label", ""),
        "can_pause": can_pause,
        "can_resume": can_resume,
        "can_start": False,
        "pause_reason": pause_reason,
        "restart_points": info["restart_points"][-5:],
        "restart_count": len(info["restart_points"]),
        "last_checkpoint": info["latest_restart"],
        "sta_success": info["success"],
        "history": (rec.get("history") or [])[-10:],
        "command": rec.get("command", ""),
        "log": rec.get("log", f"{job}.console.log"),
        "restart_card": rec.get("restart_card", ""),
        "steps": rec.get("steps"),
        "checkpoint_files": _checkpoint_files(run_dir, job) if state == "paused" else None,
    }


def _check_disk_space(path: Path, needed_bytes: int) -> None:
    try:
        free = shutil.disk_usage(path).free
    except Exception:
        return
    reserve = 300 * 1024 * 1024
    if free < needed_bytes + reserve:
        raise ValueError(
            "目标磁盘可用空间不足：需要至少 %.2f GB（含 0.3 GB 安全余量），当前仅 %.2f GB"
            % ((needed_bytes + reserve) / 1024**3, free / 1024**3)
        )


def _resolve_scratch(raw_scratch: str, run_dir: Path) -> Path:
    if raw_scratch:
        p = Path(os.path.expandvars(os.path.expanduser(raw_scratch)))
        if not p.is_absolute():
            p = run_dir / p
    else:
        p = run_dir / "scratch"
    try:
        p = p.resolve()
        p.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise ValueError(f"无法创建临时目录 {p}：{exc}")
    probe = p / ".write_probe"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except Exception as exc:
        raise ValueError(f"临时目录不可写 {p}：{exc}")
    return p


def start_run(project: dict, source_job: str, source_dir: str, job_name: str, raw_options: dict | None,
              abaqus_cmd: str | Path, existing_jobs: set | list | None = None) -> dict:
    """Create and launch a *new* controlled run from an existing INP."""
    project_id = str(project.get("id") or "")
    root = Path(project["path"]).resolve()
    if not project_id:
        raise ValueError("项目缺少 ID")
    if not root.is_dir():
        raise ValueError(f"项目目录不存在：{root}")
    source_job = str(source_job or "").strip()
    job_name = str(job_name or "").strip()
    if not JOB_RE.match(source_job):
        raise ValueError("源作业名无效")
    if not JOB_RE.match(job_name) or len(job_name) > 100:
        raise ValueError("新作业名只能包含字母、数字、下划线、点和短横线，且不超过 100 个字符")
    if not str(abaqus_cmd) or (os.path.sep in str(abaqus_cmd) and not Path(abaqus_cmd).exists()):
        raise ValueError(f"未找到 Abaqus 命令：{abaqus_cmd}（可通过环境变量 ABAQUS_CMD 指定）")
    if existing_jobs is None:
        try:
            import server as _server  # local import to avoid a module cycle at import time
            existing_jobs = set(_server.scan_project_files(root).get("jobs", {}).keys())
        except Exception:
            existing_jobs = set()
    existing = set(str(x) for x in existing_jobs)
    if job_name in existing or job_name == source_job:
        raise ValueError(f"作业名 {job_name} 已存在，请换一个唯一的新作业名")
    if get_record(project_id, job_name):
        raise ValueError(f"作业名 {job_name} 已有控制记录，请换一个唯一的新作业名")

    src_dir = (root / str(source_dir or "")).resolve() if source_dir else root
    try:
        src_dir.relative_to(root)
    except ValueError:
        raise ValueError("源作业目录不在项目内")
    source_inp = (src_dir / f"{source_job}.inp").resolve()
    try:
        source_inp.relative_to(root)
    except ValueError:
        raise ValueError("源 INP 不在项目内")
    if not source_inp.is_file():
        raise FileNotFoundError(f"源 INP 不存在：{source_inp.name}")

    runs_root = root / RUN_SUBDIR
    run_dir = (runs_root / job_name).resolve()
    try:
        run_dir.relative_to(root)
    except ValueError:
        raise ValueError("运行目录不在项目内")
    if run_dir.exists():
        raise ValueError(f"运行目录已存在：{run_dir.relative_to(root).as_posix()}")
    src_size = source_inp.stat().st_size
    _check_disk_space(root, src_size)

    solver = detect_solver(source_inp)
    topology = cpu_topology()
    options = normalize_options(raw_options, topology, solver=solver)

    created = False
    spawned = False
    try:
        runs_root.mkdir(parents=True, exist_ok=True)
        run_dir.mkdir(parents=False, exist_ok=False)
        created = True
        scratch = _resolve_scratch(options.get("scratch") or "", run_dir)
        options["scratch"] = str(scratch)
        input_path = run_dir / f"{job_name}.inp"
        prep = rewrite_input_for_restart(source_inp, input_path, solver, options["restart_intervals"])
        source_cfg = src_dir / f"{source_job}.json"
        if source_cfg.is_file() and source_cfg.stat().st_size <= 2_000_000:
            try:
                shutil.copyfile(source_cfg, run_dir / f"{job_name}.json")
            except Exception:
                pass
        log_name = f"{job_name}.console.log"
        proc = _spawn_abaqus(abaqus_cmd, job_name, run_dir, options, "start", log_name, scratch)
        spawned = True
        _start_prefs_watcher(proc.pid, options.get("affinity_mask"), options.get("priority"))
        cmd = build_run_command(abaqus_cmd, job_name, options, mode="start", input_name=f"{job_name}.inp")
        rec = {
            "job": job_name, "project_id": project_id,
            "dir": (run_dir.relative_to(root)).as_posix(),
            "source_job": source_job, "source_dir": str(source_dir or ""),
            "source_inp": source_inp.name, "input_file": f"{job_name}.inp",
            "solver": solver, "state": "running", "pid": proc.pid,
            "started_at": now_iso(), "updated_at": now_iso(),
            "paused_at": None, "resumed_at": None, "completed_at": None,
            "resume_count": 0, "last_action": "start",
            "options": options, "restart_card": prep["restart_card"],
            "steps": prep["steps"], "input_size": prep["input_size"],
            "rewritten_includes": prep["rewritten_includes"],
            "log": log_name, "command": subprocess.list2cmdline(cmd),
            "history": [],
        }
        _append_history(rec, "start", f"由 {source_job} 创建独立副本并启动；cpus={options['cpus']}，{options['affinity_label']}")
        save_record(project_id, rec, prefs=options)
        return rec
    except Exception:
        if created and not spawned and run_dir.exists():
            shutil.rmtree(run_dir, ignore_errors=True)
        raise


def _project_root_for_job(project: dict, rec: dict) -> Path:
    root = Path(project["path"]).resolve()
    run_dir = (root / rec.get("dir", "")).resolve()
    try:
        run_dir.relative_to(root)
    except ValueError:
        raise ValueError("运行目录不在项目内")
    return run_dir


def request_pause(project: dict, job: str, abaqus_cmd: str | Path) -> dict:
    """Ask a managed run to save a checkpoint and pause (non-blocking)."""
    project_id = str(project.get("id") or "")
    job = str(job or "")
    if not JOB_RE.match(job):
        raise ValueError("作业名无效")
    rec = get_record(project_id, job)
    if not rec:
        raise ValueError("该作业不是由工作台受控启动的任务，无法暂停并保存断点（不会干预未受控作业）")
    root = Path(project["path"]).resolve()
    rec = reconcile_record(root, rec)
    if rec.get("solver") != "explicit":
        raise ValueError("断点暂停/恢复当前仅支持 Abaqus/Explicit 作业")
    state = rec.get("state")
    if state == "paused":
        return rec
    if state == "pausing":
        return rec
    if state == "completed":
        raise ValueError("作业已完成，无需暂停")
    if state != "running" or not _pid_alive(rec.get("pid")):
        rec = reconcile_record(root, rec)
        if rec.get("state") == "completed":
            raise ValueError("作业已完成，无需暂停")
        raise ValueError("作业当前不在运行状态，无法暂停")
    run_dir = _project_root_for_job(project, rec)
    info = sta_info(run_dir, job)
    baseline = int(info["latest_restart"]["number"]) if info.get("latest_restart") else 0
    rec["state"] = "pausing"
    rec["pause_requested_at"] = now_iso()
    rec["pause_base_restart"] = baseline
    rec["pause_error"] = ""
    rec["updated_at"] = now_iso()
    _append_history(rec, "pausing", f"已请求暂停：等待下一个断点保存点（当前已完成断点 #{baseline}）")
    save_record(project_id, rec)
    key = (project_id, job)
    t = threading.Thread(
        target=_pause_worker,
        args=(project_id, str(root), job, str(abaqus_cmd), baseline),
        daemon=True, name=f"fea-pause-{job}",
    )
    with _PAUSE_THREADS_LOCK:
        _PAUSE_THREADS[key] = t
    t.start()
    return rec


def _pause_worker(project_id: str, root_text: str, job: str, abaqus_cmd: str, baseline: int) -> None:
    key = (project_id, job)
    root = Path(root_text)
    try:
        wait_seconds = float(os.environ.get("FEA_CONSOLE_PAUSE_WAIT", "1800"))
        rec = get_record(project_id, job)
        if not rec:
            return
        run_dir = _project_root_for_job({"path": root_text}, rec)
        pid = rec.get("pid")
        reached = False
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if not _pid_alive(pid):
                break
            info = sta_info(run_dir, job)
            latest = info.get("latest_restart")
            if latest and int(latest.get("number") or 0) > baseline:
                reached = True
                rec["pause_target_restart"] = latest
                break
            time.sleep(0.5)
        rec = get_record(project_id, job) or rec
        if not _pid_alive(pid):
            rec = reconcile_record(root, rec)
            if rec.get("state") == "pausing":
                # 进程在等待保存点期间退出，按最终 STA 结果收敛
                info = sta_info(run_dir, job)
                rec["state"] = "completed" if info["success"] else "paused"
                rec["paused_at"] = now_iso() if rec["state"] == "paused" else None
                rec["completed_at"] = now_iso() if rec["state"] == "completed" else None
                rec["pid"] = None
                _append_history(rec, rec["state"], "进程在暂停前自然结束")
                save_record(project_id, rec)
            return
        if not reached:
            rec["state"] = "running"
            rec["pause_error"] = f"等待下一个断点保存点超时（{int(wait_seconds)} 秒），作业仍在运行"
            _append_history(rec, "pause_timeout", rec["pause_error"])
            rec["updated_at"] = now_iso()
            save_record(project_id, rec)
            return
        # Ask Abaqus to stop gracefully; the checkpoint we just observed is already on disk.
        scratch = Path((rec.get("options") or {}).get("scratch") or (run_dir / "scratch"))
        cmd = build_terminate_command(abaqus_cmd, job)
        try:
            proc = subprocess.run(
                cmd, cwd=str(run_dir), env=_abaqus_env(scratch), capture_output=True,
                timeout=90, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out = (proc.stdout or b"").decode("utf-8", errors="replace") + (proc.stderr or b"").decode("utf-8", errors="replace")
            rec["pause_message"] = out.strip()[-400:]
        except Exception as exc:
            rec["pause_message"] = f"terminate 调用异常：{exc}"
        # Wait for Abaqus to exit and release its lock.
        lck = run_dir / f"{job}.lck"
        stop_deadline = time.time() + 180
        while time.time() < stop_deadline:
            if not _pid_alive(pid) and not lck.exists():
                break
            time.sleep(0.5)
        if _pid_alive(pid):
            rec["state"] = "running"
            rec["pause_error"] = "Abaqus 未在 180 秒内退出，暂停失败；作业仍在运行"
            _append_history(rec, "pause_failed", rec["pause_error"])
            rec["updated_at"] = now_iso()
            save_record(project_id, rec)
            return
        info = sta_info(run_dir, job)
        if info["success"]:
            rec["state"] = "completed"
            rec["completed_at"] = now_iso()
        else:
            rec["state"] = "paused"
            rec["paused_at"] = now_iso()
            rec["pid"] = None
            rec["pause_error"] = ""
        rec["updated_at"] = now_iso()
        ck = _checkpoint_files(run_dir, job)
        rec["checkpoint_files_at_pause"] = ck
        cp = info.get("latest_restart")
        msg = "已保存断点并暂停" + (f"（断点 #{cp['number']} @ t={cp['time_s']:.6g} s）" if cp else "")
        if not ck.get("ok"):
            msg += "；警告：重启动文件缺少 " + ",".join(ck.get("missing") or [])
        _append_history(rec, rec["state"], msg)
        save_record(project_id, rec)
    except Exception as exc:
        try:
            rec = get_record(project_id, job) or {}
            if rec and rec.get("state") == "pausing":
                rec["state"] = "running"
                rec["pause_error"] = f"暂停过程异常：{exc}"
                rec["updated_at"] = now_iso()
                save_record(project_id, rec)
        except Exception:
            pass
    finally:
        with _PAUSE_THREADS_LOCK:
            cur = _PAUSE_THREADS.get(key)
            if cur is threading.current_thread():
                _PAUSE_THREADS.pop(key, None)


def resume_run(project: dict, job: str, raw_options: dict | None, abaqus_cmd: str | Path) -> dict:
    """Resume a paused Explicit job from its latest on-disk checkpoint."""
    project_id = str(project.get("id") or "")
    job = str(job or "")
    if not JOB_RE.match(job):
        raise ValueError("作业名无效")
    rec = get_record(project_id, job)
    if not rec:
        raise ValueError("该作业不是由工作台受控启动的任务")
    root = Path(project["path"]).resolve()
    rec = reconcile_record(root, rec)
    if rec.get("solver") != "explicit":
        raise ValueError("断点暂停/恢复当前仅支持 Abaqus/Explicit 作业")
    if rec.get("state") != "paused":
        if rec.get("state") == "completed":
            raise ValueError("作业已完成，无需继续")
        raise ValueError("只有已暂停的作业才能继续")
    if _pid_alive(rec.get("pid")):
        raise ValueError("作业进程仍在运行")
    if not str(abaqus_cmd) or (os.path.sep in str(abaqus_cmd) and not Path(abaqus_cmd).exists()):
        raise ValueError(f"未找到 Abaqus 命令：{abaqus_cmd}")
    run_dir = _project_root_for_job(project, rec)
    info = sta_info(run_dir, job)
    if not info.get("restart_points"):
        raise ValueError("未找到可用的重启动保存点，无法继续（该作业暂停前未写出断点）")
    ck = _checkpoint_files(run_dir, job)
    if not ck["ok"]:
        raise ValueError("重启动文件不完整，缺少：" + "".join(ck["missing"]))
    solver = rec.get("solver") or "explicit"
    topology = cpu_topology()
    if isinstance(raw_options, dict) and raw_options:
        merged = dict(rec.get("options") or {})
        merged.update(raw_options)
        options = normalize_options(merged, topology, solver=solver)
    else:
        options = normalize_options(rec.get("options") or {}, topology, solver=solver)
    scratch = _resolve_scratch(options.get("scratch") or "", run_dir)
    options["scratch"] = str(scratch)
    log_name = rec.get("log") or f"{job}.console.log"
    try:
        proc = _spawn_abaqus(abaqus_cmd, job, run_dir, options, "recover", log_name, scratch)
    except Exception as exc:
        rec["last_error"] = f"启动恢复命令失败：{exc}"
        rec["updated_at"] = now_iso()
        save_record(project_id, rec)
        raise
    _start_prefs_watcher(proc.pid, options.get("affinity_mask"), options.get("priority"))
    rec.update({
        "state": "running", "pid": proc.pid, "options": options,
        "resumed_at": now_iso(), "updated_at": now_iso(), "paused_at": rec.get("paused_at"),
        "resume_count": int(rec.get("resume_count") or 0) + 1,
        "last_action": "resume", "pause_error": "", "last_error": "",
        "last_checkpoint_before_resume": info.get("latest_restart"),
        "command": subprocess.list2cmdline(build_run_command(abaqus_cmd, job, options, mode="recover")),
    })
    _append_history(rec, "resume", f"从断点 #{info['latest_restart']['number']} @ t={info['latest_restart']['time_s']:.6g} s 恢复；cpus={options['cpus']}，{options['affinity_label']}")
    save_record(project_id, rec, prefs=options)
    return rec


def summary_for_job(rec: dict | None) -> dict | None:
    if not rec:
        return None
    opts = rec.get("options") or {}
    return {
        "managed": True, "state": rec.get("state"), "solver": rec.get("solver"),
        "source_job": rec.get("source_job"), "resume_count": rec.get("resume_count", 0),
        "cpus": opts.get("cpus"), "domains": opts.get("domains"),
        "affinity_label": opts.get("affinity_label", ""),
    }
