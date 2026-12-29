# -*- coding: utf-8 -*-
"""In-memory data analysis and SVG chart generation for JJJieWQD-Cltrl.

Pure standard library. Reads read-only simulation outputs (legacy *_curve.csv,
new extracted *_history.csv / layers / lateral_frames / peeq / summary JSON and
Abaqus *.sta progress tables) and renders metamaterial-research charts as SVG
strings in memory. This module never writes files to a project directory.
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path

# Short-lived directory listing cache. A project often stores all jobs in one
# folder; without this, probing N jobs re-stats the same folder N times.
_DIR_CACHE = OrderedDict()
_DIR_CACHE_LOCK = threading.Lock()
_DIR_CACHE_TTL = 4.0
_DIR_CACHE_MAX = 24


def _scan_dir_cached(d: Path):
    """Return (files sorted by name, dirs dict name->Path) for a directory."""
    key = str(d)
    now = time.time()
    with _DIR_CACHE_LOCK:
        ent = _DIR_CACHE.get(key)
        if ent and now - ent[0] < _DIR_CACHE_TTL:
            _DIR_CACHE.move_to_end(key)
            return ent[1]
    files, dirs = [], {}
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    if e.is_dir():
                        dirs[e.name] = Path(e.path)
                    elif e.is_file():
                        files.append(Path(e.path))
                except Exception:
                    continue
    except Exception:
        pass
    files.sort(key=lambda p: p.name)
    val = (files, dirs)
    with _DIR_CACHE_LOCK:
        _DIR_CACHE[key] = (now, val)
        _DIR_CACHE.move_to_end(key)
        while len(_DIR_CACHE) > _DIR_CACHE_MAX:
            _DIR_CACHE.popitem(last=False)
    return val

CHART_COLORS = [
    "#4b8dff", "#ffb84d", "#36d399", "#b18cff", "#ff6b7a", "#39d0ff",
    "#f472b6", "#a3e635", "#fb923c", "#60a5fa", "#facc15", "#2dd4bf",
]

ENERGY_DEFS = {
    "ALLIE": ("内能 ALLIE", "#4b8dff", ""),
    "ALLPD": ("塑性耗散 ALLPD", "#ffb84d", ""),
    "ALLSE": ("可恢复应变能 ALLSE", "#36d399", ""),
    "ALLKE": ("动能 ALLKE", "#ff6b7a", "6 5"),
    "ALLAE": ("人工应变能 ALLAE", "#b18cff", "3 4"),
    "ALLWK": ("外力功 ALLWK", "#39d0ff", ""),
    "ALLFD": ("摩擦耗散 ALLFD", "#f472b6", "2 4"),
    "ALLVD": ("黏性耗散 ALLVD", "#a3e635", "7 4"),
    "ETOTAL": ("总能量 ETOTAL", "#facc15", "9 4"),
    "ALLMW": ("质量缩放功 ALLMW", "#fb923c", "4 4"),
}
ENERGY_ORDER = ["ALLIE", "ALLPD", "ALLSE", "ALLKE", "ALLAE", "ALLWK", "ALLFD", "ALLVD", "ETOTAL", "ALLMW"]

# Ordered per-job chart families. Keys are part of export archive paths.
JOB_CHART_DEFS = [
    ("stress_strain", "名义应力—名义应变", "由载荷除以初始截面积得到名义应力；用于峰值应力、平台区与吸能效率分析"),
    ("force_strain", "载荷—名义应变", "顶板 / 底板 / 平均压缩载荷随名义压缩应变变化"),
    ("energy_time", "能量分量时程", "内能、动能、人工应变能、塑性耗散、外力功等能量分量随分析时间变化"),
    ("energy_absorption", "累计吸能 EA—应变", "对载荷—位移曲线积分得到累计吸能 EA(ε)；有 ALLPD 时叠加塑性耗散"),
    ("sea_strain", "比吸能 SEA—应变", "累计吸能除以试件质量，得到 SEA(ε) 演进曲线"),
    ("energy_efficiency", "吸能效率 η—应变", "按能量吸收效率法 η(ε)=∫σdε/σ(ε) 计算，用于辅助判定致密化应变"),
    ("stability", "准静态稳定性 KE/IE", "动能/内能比值随应变变化，附 5% 参考线，用于检查显式准静态条件"),
    ("poisson_global", "动态泊松比—应变", "全局动态泊松比 ν_yx、ν_yz 随轴向应变变化"),
    ("poisson_layers_yx", "分层泊松比 ν_yx—应变", "按高度分层统计的增量泊松比 ν_yx（自动剔除初始段与极端增量噪声）"),
    ("poisson_layers_yz", "分层泊松比 ν_yz—应变", "按高度分层统计的增量泊松比 ν_yz（自动剔除初始段与极端增量噪声）"),
    ("lateral_expansion", "侧向宽度变化—应变", "X / Z 方向宽度变化随轴向应变变化，用于观察侧向膨胀/收缩"),
    ("layer_profile", "分层轴向应变分布", "若干典型全局应变水平下，各高度层的轴向应变分布"),
    ("layer_heatmap", "层应变演化热图", "层号 × 全局应变 的层轴向应变热图，用于观察变形局部化与层间演化"),
    ("peeq", "最大等效塑性应变 PEEQ—应变", "PEEQ 峰值随应变的发展，用于识别屈服/塑性发展"),
    ("load_balance", "顶底板载荷一致性", "比较顶板与底板载荷及其差异，用于检查加载与能量传递一致性"),
    ("force_displacement", "载荷—位移", "压缩载荷随压头位移变化，便于与试验机原始数据直接对照"),
    ("velocity", "压头速度—时间", "加载速度时程，检查平台段速度是否稳定"),
    ("sta_energy", "STA 动能/总能量—时间", "直接解析 Abaqus .sta 求解进度表；无提取曲线时也可预览求解稳定性"),
]
JOB_CHART_BY_KEY = {k: {"key": k, "title": t, "desc": d} for k, t, d in JOB_CHART_DEFS}

OVERVIEW_CHART_DEFS = [
    ("overview_stress_strain", "多作业应力—应变对比", "各作业名义应力—名义应变曲线叠加对比"),
    ("overview_force_strain", "多作业载荷—应变对比", "各作业压缩载荷—名义应变曲线叠加对比"),
    ("overview_energy_strain", "多作业吸能 EA—应变对比", "各作业累计吸能 EA(ε) 曲线对比"),
    ("overview_sea_strain", "多作业比吸能 SEA—应变对比", "各作业比吸能 SEA(ε) 曲线对比"),
    ("overview_poisson", "多作业动态泊松比对比", "各作业动态泊松比 ν_yx 随应变对比"),
    ("overview_peak_stress", "峰值应力对比", "各作业峰值名义应力柱状对比"),
    ("overview_peak_force", "峰值载荷对比", "各作业峰值压缩载荷柱状对比"),
    ("overview_sea_bar", "比吸能 SEA 对比", "各作业末态比吸能柱状对比"),
    ("overview_energy_bar", "总吸能 EA 对比", "各作业累计吸能柱状对比"),
    ("overview_cfe_bar", "压溃力效率 CFE 对比", "平台区平均应力 / 峰值应力，平台区取 20–40% 应变范围"),
    ("overview_stability_bar", "3% 应变后最大 KE/IE 对比", "3% 应变之后动能/内能最大比值，数值越低越接近准静态"),
    ("overview_poisson_bar", "末态动态泊松比 ν_yx 对比", "各作业末段动态泊松比 ν_yx 柱状对比"),
    ("overview_tradeoff", "SEA—峰值应力权衡图", "比吸能与峰值应力的权衡散点图，虚线为 Pareto 前沿"),
]
OVERVIEW_CHART_BY_KEY = {k: {"key": k, "title": t, "desc": d} for k, t, d in OVERVIEW_CHART_DEFS}


class ChartUnavailable(Exception):
    pass


def _f(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v if math.isfinite(v) else None
    s = str(value).strip()
    if not s:
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except Exception:
        return None


def _finite(v):
    return v is not None and isinstance(v, (int, float)) and math.isfinite(v)


def _esc(value) -> str:
    return (str("" if value is None else value).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;"))


def _pct_text(v, digits=2):
    return "—" if v is None else f"{v:.{digits}f}%"


def _short(text, limit=38):
    text = str(text)
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ---------------------------------------------------------------------------
# Source discovery
# ---------------------------------------------------------------------------

def _match_job_file(job_dir: Path, job: str, suffixes):
    """Find files directly in job_dir whose name belongs to this job."""
    out = []
    jl = job.lower()
    files, _ = _scan_dir_cached(job_dir)
    for p in files:
        low = p.name.lower()
        if not (low.startswith(jl + ".") or low.startswith(jl + "_")):
            continue
        if any(low.endswith(s) for s in suffixes):
            out.append(p)
    return out


def _pick_in_dir(d: Path, patterns):
    files, _ = _scan_dir_cached(d)
    picked = []
    for pat in patterns:
        rx = re.compile(pat, re.I)
        for p in files:
            if rx.search(p.name) and p not in picked:
                picked.append(p)
    return picked


def _extracted_dirs(job_dir: Path, job: str, project_root: Path | None):
    cands = []
    bases = [job_dir]
    if project_root is not None and project_root != job_dir:
        bases.append(project_root)
        bases.append(job_dir.parent / "extracted")
    for base in bases:
        for base2 in (base, base / "extracted", base / "results", base / "post"):
            _, dirs = _scan_dir_cached(base2)
            p = dirs.get(job)
            if p is not None and p not in cands:
                cands.append(p)
        # Some projects name the extraction folder with a job prefix/suffix.
        for parent in (base / "extracted", base):
            _, dirs = _scan_dir_cached(parent)
            for name, p in dirs.items():
                if name.lower().startswith(job.lower()) and p not in cands:
                    cands.append(p)
    return cands[:8]


def discover_job_sources(job_dir: Path, job: str, project_root: Path | None = None) -> dict:
    """Locate supported raw result files for a job (read-only, no parsing)."""
    job_dir = Path(job_dir)
    src = {
        "curve_csv": None, "history_csv": None, "layers_csv": None, "lateral_json": None,
        "peeq_csv": None, "summary_json": None, "extracted_dir": None, "sta_file": None,
    }
    if not job_dir.exists():
        return src
    sta = job_dir / f"{job}.sta"
    if sta.is_file():
        src["sta_file"] = sta

    curves = _match_job_file(job_dir, job, ("_curve.csv",))
    if curves:
        src["curve_csv"] = curves[0]

    # Root-level extraction style (for example <job>.history.csv)
    hist_direct = _match_job_file(job_dir, job, ("history.csv", ".history.csv"))
    if hist_direct and not src["history_csv"]:
        src["history_csv"] = hist_direct[0]

    for d in _extracted_dirs(job_dir, job, project_root):
        if src["extracted_dir"] is None:
            src["extracted_dir"] = d
        for p in _pick_in_dir(d, [r"_summary\.json$", r"^summary\.json$"]):
            if src["summary_json"] is None:
                src["summary_json"] = p
        for p in _pick_in_dir(d, [r"_history\.csv$", r"^history\.csv$"]):
            # Avoid choosing an auxiliary layers/peeq table named history-like.
            if src["history_csv"] is None and "layer" not in p.name.lower():
                src["history_csv"] = p
        for p in _pick_in_dir(d, [r"_layers\.csv$", r"^layers\.csv$"]):
            if src["layers_csv"] is None:
                src["layers_csv"] = p
        for p in _pick_in_dir(d, [r"_lateral_frames\.json$", r"^lateral_frames\.json$"]):
            if src["lateral_json"] is None:
                src["lateral_json"] = p
        for p in _pick_in_dir(d, [r"_peeq\.csv$", r"^peeq\.csv$"]):
            if src["peeq_csv"] is None:
                src["peeq_csv"] = p

    # A few projects keep <job>.history.csv directly beside the ODB file.
    if src["history_csv"] is None:
        for p in sorted(job_dir.glob(f"{job}*")):
            low = p.name.lower()
            if p.is_file() and low.endswith("history.csv") and "layer" not in low:
                src["history_csv"] = p
                break
    return src


# ---------------------------------------------------------------------------
# Column detection & raw series
# ---------------------------------------------------------------------------

def _layer_meta(path):
    """Scan a (small) layers.csv for useful capabilities before chart listing."""
    meta = {"layer_count": 0, "n_ey_rows": 0, "n_nu_yx": 0, "n_nu_yz": 0}
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            rd = csv.reader(f)
            header = next(rd, None)
            if not header:
                return meta
            cols = _norm_cols(header)
            if "global_strain_pct" not in cols or "layer_from_bottom" not in cols:
                return meta
            ig = header.index(cols["global_strain_pct"])
            il = header.index(cols["layer_from_bottom"])
            iey = header.index(cols["ey"]) if "ey" in cols else None
            iyx = header.index(cols["nu_yx_inc"]) if "nu_yx_inc" in cols else None
            iyz = header.index(cols["nu_yz_inc"]) if "nu_yz_inc" in cols else None
            layers = set()
            for idx, row in enumerate(rd):
                if idx > 20000:
                    break
                g = _f(row[ig]) if ig < len(row) else None
                lay = _f(row[il]) if il < len(row) else None
                if not (_finite(g) and _finite(lay)):
                    continue
                layers.add(round(lay, 4))
                if iey is not None and iey < len(row) and _finite(_f(row[iey])) and g >= 1.0:
                    meta["n_ey_rows"] += 1
                if iyx is not None and iyx < len(row) and g >= 1.0 and _finite(_f(row[iyx])):
                    meta["n_nu_yx"] += 1
                if iyz is not None and iyz < len(row) and g >= 1.0 and _finite(_f(row[iyz])):
                    meta["n_nu_yz"] += 1
            meta["layer_count"] = len(layers)
    except Exception:
        return meta
    return meta


def _read_header(path: Path):
    try:
        with Path(path).open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for row in csv.reader(fh):
                if row and any(str(c).strip() for c in row):
                    return [str(c).strip() for c in row]
    except Exception:
        pass
    return []


def _norm_cols(header):
    return {str(c).strip().lower(): str(c).strip() for c in header}


def _pick_col(norm, candidates):
    for c in candidates:
        if c in norm:
            return norm[c]
    return None


def _map_main_columns(header):
    norm = _norm_cols(header)
    energy = {}
    for low, orig in norm.items():
        m = re.match(r"^(ALL[A-Z]+|ETOTAL)(?:_(mj|j|kj))?$", low, re.I)
        if not m:
            continue
        key = m.group(1).upper()
        unit = (m.group(2) or "j").lower()
        factor = {"mj": 0.001, "j": 1.0, "kj": 1000.0}.get(unit, 1.0)
        if key not in energy:
            energy[key] = (orig, factor)
    return {
        "time": _pick_col(norm, ["time_s", "time", "time_sec"]),
        "disp": _pick_col(norm, ["shortening_mm", "u2_top_mm", "displacement_mm", "compression_mm", "u2_mm"]),
        "strain_pct": _pick_col(norm, ["nominal_strain_pct", "strain_pct", "global_strain_pct", "axial_strain_pct"]),
        "force_top": _pick_col(norm, ["load_top_n", "rf2_top_n", "top_rf2_n", "force_top_n", "top_force_n", "top_load_n"]),
        "force_bottom": _pick_col(norm, ["load_bot_n", "load_bottom_n", "bottom_rf2_n", "rf2_bot_n", "force_bottom_n", "bot_force_n", "bottom_force_n"]),
        "force_avg": _pick_col(norm, ["load_avg_n", "force_avg_n", "average_force_n", "avg_force_n"]),
        "velocity": _pick_col(norm, ["v2_top_mm_s", "velocity_mm_s", "v_top_mm_s", "v2_mm_s"]),
        "energy": energy,
    }


def _read_numeric_columns(path: Path, header=None, keep=None):
    """Read a numeric CSV into {column_name: [float|None, ...]}.

    keep: optional set of exact column names; unneeded columns are skipped to
    keep memory low on large history files (e.g. 30k-row 5x5x5 histories).
    """
    header = header or _read_header(path)
    mapping = {str(name).strip(): i for i, name in enumerate(header)
               if keep is None or str(name).strip() in keep}
    cols = {name: [] for name in mapping}
    try:
        with Path(path).open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            try:
                next(reader)
            except StopIteration:
                return cols
            for row in reader:
                if not row:
                    continue
                rl = len(row)
                for name, idx in mapping.items():
                    cols[name].append(_f(row[idx]) if idx < rl else None)
    except Exception:
        pass
    return cols


def cumulative_integral_j(force_n, disp_mm):
    """Integrate N over mm -> J (N·mm = mJ). None when unavailable."""
    out, acc, prev = [], 0.0, None
    n = max(len(force_n), len(disp_mm))
    for i in range(n):
        f = force_n[i] if i < len(force_n) else None
        d = disp_mm[i] if i < len(disp_mm) else None
        if _finite(f) and _finite(d):
            if prev is not None:
                acc += 0.5 * (f + prev[0]) * (d - prev[1]) * 0.001
            out.append(acc)
            prev = (f, d)
        else:
            out.append(out[-1] if out else None)
    return out


def _interp_at(xs, ys, target):
    pair = [(x, y) for x, y in zip(xs or [], ys or []) if _finite(x) and _finite(y)]
    if not pair:
        return None
    pair.sort(key=lambda t: t[0])
    if target < pair[0][0] or target > pair[-1][0]:
        return None
    for i in range(1, len(pair)):
        x0, y0 = pair[i - 1]
        x1, y1 = pair[i]
        if x0 <= target <= x1:
            if x1 == x0:
                return y1
            return y0 + (y1 - y0) * (target - x0) / (x1 - x0)
    return None


def _mean_between(xs, ys, lo, hi):
    vals = []
    pair = sorted((x, y) for x, y in zip(xs or [], ys or []) if _finite(x) and _finite(y))
    if not pair:
        return None
    for x, y in pair:
        if lo <= x <= hi:
            vals.append(y)
    ylo = _interp_at([p[0] for p in pair], [p[1] for p in pair], lo)
    yhi = _interp_at([p[0] for p in pair], [p[1] for p in pair], hi)
    if ylo is not None:
        vals.append(ylo)
    if yhi is not None:
        vals.append(yhi)
    return sum(vals) / len(vals) if vals else None


# ---------------------------------------------------------------------------
# INP nominal cross-section detection (only for reasonably sized files)
# ---------------------------------------------------------------------------

_INP_AREA_CACHE = {}


def infer_inp_area(inp_path: Path, axis_default: int = 1):
    """Infer specimen bounding cross-section area (mm²) from an INP file."""
    try:
        p = Path(inp_path).resolve()
        st = p.stat()
        if st.st_size > 30 * 1024 * 1024:
            return None
        key = (str(p), st.st_mtime_ns, st.st_size)
    except Exception:
        return None
    if key in _INP_AREA_CACHE:
        return _INP_AREA_CACHE[key]

    parts, global_nodes, current = [], None, None
    in_node, in_boundary, axis = False, False, None
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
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
                        val = _f(vals[3])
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
        _INP_AREA_CACHE[key] = None
        return None

    axis = axis_default if axis is None else axis
    trans = [i for i in range(3) if i != axis]

    def area_of(part):
        spans = [part["max"][i] - part["min"][i] for i in trans]
        if min(spans) <= 1e-9:
            return None
        return {"area_mm2": round(spans[0] * spans[1], 4),
                "span_mm": [round(spans[0], 4), round(spans[1], 4)],
                "axis": "XYZ"[axis], "name": part["name"]}

    pool = [p for p in parts if p["count"] >= 2] if parts else []
    if pool:
        filtered = [p for p in pool if not re.search(r"(plate|platen|rigid|punch|tool|die|anvil|support|压板|刚体)", p["name"], re.I)]
        use = filtered or pool
        use.sort(key=lambda p: -p["count"])
        res = area_of(use[0])
    elif global_nodes and global_nodes["count"] >= 2:
        res = area_of(global_nodes)
    else:
        res = None
    _INP_AREA_CACHE[key] = res
    return res


# ---------------------------------------------------------------------------
# Abaqus STA progress parser (works on direct solver output, no postprocess)
# ---------------------------------------------------------------------------

_STA_ROW = re.compile(
    r"^\s*(\d+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s+(\d+:\d+:\d+)\s+([-+0-9.eE]+)\s+(\d+)\s+([-+0-9.eE]+)\s+([-+0-9.eE]+)\s*$"
)


def _hms_seconds(text):
    try:
        h, m, s = [int(x) for x in str(text).split(":")]
        return h * 3600 + m * 60 + s
    except Exception:
        return None


def read_sta_energy(sta_path: Path):
    """Parse Abaqus .sta SOLUTION PROGRESS rows into time/energy arrays."""
    result = {"time_s": [], "kinetic": [], "total": [], "wall_s": [], "increment": []}
    try:
        p = Path(sta_path)
        if not p.is_file() or p.stat().st_size > 20 * 1024 * 1024:
            return result
        seen = set()
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = _STA_ROW.match(line)
                if not m:
                    continue
                inc = int(m.group(1))
                if inc in seen:
                    continue
                seen.add(inc)
                step_t = _f(m.group(2))
                total_t = _f(m.group(3))
                wall = _hms_seconds(m.group(4))
                kinetic = _f(m.group(7))
                total_e = _f(m.group(8))
                if total_t is None:
                    continue
                result["time_s"].append(total_t if total_t >= step_t else step_t)
                result["kinetic"].append(kinetic)
                result["total"].append(total_e)
                result["wall_s"].append(wall)
                result["increment"].append(inc)
    except Exception:
        return result
    return result


# ---------------------------------------------------------------------------
# Probe (cheap capability detection for the export catalog)
# ---------------------------------------------------------------------------

def _summary_number(summary, *keys):
    for k in keys:
        if isinstance(summary, dict) and k in summary:
            v = _f(summary.get(k))
            if v is not None:
                return v
    return None


def _read_json(path: Path):
    try:
        with Path(path).open("r", encoding="utf-8-sig", errors="replace") as fh:
            return json.load(fh)
    except Exception:
        return None


def probe_job(job_dir: Path, job: str, h0: float, metric: dict | None = None,
              project_root: Path | None = None) -> dict:
    """Cheaply inspect a job's result files and return data availability/capabilities."""
    job_dir = Path(job_dir)
    metric = metric or {}
    sources = discover_job_sources(job_dir, job, project_root)
    main_path = sources["curve_csv"] or sources["history_csv"]
    main_kind = "curve" if sources["curve_csv"] else ("history" if sources["history_csv"] else "")
    header = _read_header(main_path) if main_path else []
    cols = _map_main_columns(header)

    summary = _read_json(sources["summary_json"]) if sources["summary_json"] else None
    if not isinstance(summary, dict):
        summary = None

    height = None
    if summary:
        height = _summary_number(summary, "nominal_height_mm", "height_mm")
        params = summary.get("parameters") if isinstance(summary.get("parameters"), dict) else {}
        if height is None:
            height = _summary_number(params, "height_mm", "H0", "H0_mm")
    if height is None:
        height = _summary_number(metric, "nominal_height_mm", "height_mm")
    if height is None:
        height = _f(h0)

    area = None
    area_source = ""
    if summary:
        area = _summary_number(summary, "nominal_area_mm2", "area_mm2", "initial_area_mm2")
        if area is not None:
            area_source = "提取 summary.json"
    if area is None:
        area = _summary_number(metric, "nominal_area_mm2", "area_mm2", "initial_area_mm2")
        if area is not None:
            area_source = "指标明细 CSV"
    if area is None and main_path is not None:
        inp = job_dir / f"{job}.inp"
        if inp.is_file():
            found = infer_inp_area(inp)
            if found and found.get("area_mm2"):
                area = found["area_mm2"]
                area_source = f"INP 截面包围盒 · {found.get('name', 'specimen')}"
    if area is not None and area <= 0:
        area = None

    mass = None
    mass_source = ""
    if summary:
        mass = _summary_number(summary, "mass_g", "specimen_mass_g")
        if mass is not None:
            mass_source = "提取 summary.json"
    if mass is None:
        mass = _summary_number(metric, "mass_g")
        if mass is not None:
            mass_source = "指标明细 CSV"
    if mass is not None and mass <= 0:
        mass = None

    caps = set()
    has_force = bool(cols["force_top"] or cols["force_bottom"] or cols["force_avg"])
    has_disp = bool(cols["disp"])
    has_strain = bool(cols["strain_pct"] or (cols["disp"] and height))
    has_time = bool(cols["time"])
    has_energy = bool(cols["energy"])
    if main_path is not None:
        if has_force and has_strain:
            caps.add("force_strain")
            if has_disp:
                caps.add("force_displacement")
        if cols["force_top"] and cols["force_bottom"] and has_strain:
            caps.add("load_balance")
        if (cols["force_avg"] or cols["force_top"] or cols["force_bottom"]) and has_disp:
            caps.add("energy_absorption")
            if mass is not None and height:
                caps.add("sea_strain")
        elif "ALLIE" in cols["energy"]:
            caps.add("energy_absorption")
        if has_energy and has_time:
            caps.add("energy_time")
        if has_force and has_strain and area is not None:
            caps.add("stress_strain")
            caps.add("energy_efficiency")
        if "ALLKE" in cols["energy"] and "ALLIE" in cols["energy"] and has_strain:
            caps.add("stability")
        if cols["velocity"] and has_time:
            caps.add("velocity")

    if sources["lateral_json"]:
        # Check header of JSON without loading huge files.
        try:
            if sources["lateral_json"].stat().st_size <= 8 * 1024 * 1024:
                lat = _read_json(sources["lateral_json"])
                frames = lat.get("frames") if isinstance(lat, dict) else lat
                if isinstance(frames, list) and frames:
                    keys = set(frames[0]) if isinstance(frames[0], dict) else set()
                    if "nu_yx" in keys or "nu_yz" in keys:
                        caps.add("poisson_global")
                    if "width_x_change_mm" in keys or "eps_x" in keys:
                        caps.add("lateral_expansion")
        except Exception:
            pass

    if sources["layers_csv"]:
        lmeta = _layer_meta(sources["layers_csv"])
        if lmeta["n_ey_rows"] >= 2:
            caps.add("layer_heatmap")
            if lmeta["layer_count"] >= 2:
                caps.add("layer_profile")
        if lmeta["n_nu_yx"] >= 2:
            caps.add("poisson_layers_yx")
        if lmeta["n_nu_yz"] >= 2:
            caps.add("poisson_layers_yz")

    if sources["peeq_csv"]:
        ph = _norm_cols(_read_header(sources["peeq_csv"]))
        if "peeq_max" in ph and ("strain_pct" in ph or "time_s" in ph):
            caps.add("peeq")

    sta_series = None
    if sources["sta_file"]:
        sta_series = read_sta_energy(sources["sta_file"])
        if sum(1 for v in sta_series.get("kinetic", []) if _finite(v)) >= 2:
            caps.add("sta_energy")

    supports = {k: (k in caps) for k, _, _ in JOB_CHART_DEFS}
    return {
        "job": job, "dir": str(job_dir), "sources": sources, "summary": summary,
        "main_path": main_path, "main_kind": main_kind, "header": header, "cols": cols,
        "height_mm": height, "area_mm2": area, "area_source": area_source,
        "mass_g": mass, "mass_source": mass_source, "caps": caps, "supports": supports,
        "sta_series": sta_series,
    }


# ---------------------------------------------------------------------------
# Full job analysis loader
# ---------------------------------------------------------------------------

def _safe_stem_source(path: Path):
    return Path(path).name if path else ""


def load_lateral(path: Path):
    data = _read_json(path)
    frames = data.get("frames") if isinstance(data, dict) else data
    if not isinstance(frames, list):
        return None
    rows = []
    for fr in frames:
        if not isinstance(fr, dict):
            continue
        strain = _f(fr.get("axial_strain"))
        strain_pct = abs(strain) * 100.0 if strain is not None else None
        # Some exporters store axial_strain already in percent.
        if strain is not None and abs(strain) > 0.5:
            strain_pct = abs(strain)
        rows.append({
            "time_s": _f(fr.get("time_s")),
            "strain_pct": strain_pct,
            "nu_yx": _f(fr.get("nu_yx")), "nu_yz": _f(fr.get("nu_yz")),
            "eps_x": _f(fr.get("eps_x")), "eps_z": _f(fr.get("eps_z")),
            "width_x_change_mm": _f(fr.get("width_x_change_mm")),
            "width_z_change_mm": _f(fr.get("width_z_change_mm")),
        })
    rows = [r for r in rows if r["strain_pct"] is not None or r["time_s"] is not None]
    return rows or None


def load_layers(path: Path):
    header = _read_header(path)
    if not header:
        return None
    cols = _read_numeric_columns(path, header)
    norm = _norm_cols(header)
    def col(*names):
        for n in names:
            if n in norm:
                return cols.get(norm[n])
        return None
    strain = col("global_strain_pct", "strain_pct", "axial_strain_pct")
    layer = col("layer_from_bottom", "layer", "layer_id")
    if strain is None or layer is None:
        return None
    series = {"time_s": col("time_s", "time"), "ey": col("ey"), "ex": col("ex"), "ez": col("ez"),
              "nu_yx": col("nu_yx_inc"), "nu_yz": col("nu_yz_inc"), "layers": {}}
    n = len(strain)
    for i in range(n):
        L = layer[i] if i < len(layer) else None
        x = strain[i]
        if L is None or x is None:
            continue
        key = int(round(L)) if abs(L - round(L)) < 1e-6 else round(L, 2)
        entry = series["layers"].setdefault(key, {"strain_pct": [], "ey": [], "ex": [], "ez": [],
                                                   "nu_yx": [], "nu_yz": [], "time_s": []})
        entry["strain_pct"].append(abs(x))
        for k in ("ey", "ex", "ez", "nu_yx", "nu_yz", "time_s"):
            arr = series[k]
            entry[k].append(arr[i] if arr is not None and i < len(arr) else None)
    for key in list(series["layers"]):
        if len(series["layers"][key]["strain_pct"]) == 0:
            del series["layers"][key]
    return series if series["layers"] else None


def load_peeq(path: Path):
    header = _read_header(path)
    if not header:
        return None
    cols = _read_numeric_columns(path, header)
    norm = _norm_cols(header)
    def col(*names):
        for n in names:
            if n in norm:
                return cols.get(norm[n])
        return None
    strain = col("strain_pct", "global_strain_pct", "nominal_strain_pct")
    time_s = col("time_s", "time")
    if strain is not None:
        strain = [abs(v) if _finite(v) else None for v in strain]
    out = {"strain_pct": strain, "time_s": time_s, "peeq_max": col("peeq_max", "peeq"),
           "warn_peak": col("warn_peak"), "other_peak": col("other_peak")}
    if not any(_finite(v) for v in (out["peeq_max"] or [])):
        return None
    return out


def load_job_analysis(job_dir: Path, job: str, h0: float, metric: dict | None = None,
                      project_root: Path | None = None, probe: dict | None = None) -> dict:
    """Load and normalize all available curve/lateral/layer data for one job (read-only)."""
    job_dir = Path(job_dir)
    pr = probe or probe_job(job_dir, job, h0, metric, project_root)
    sources = pr["sources"]
    height = pr["height_mm"] or _f(h0)
    area = pr["area_mm2"]
    mass = pr["mass_g"]
    cols_map = pr["cols"]
    header = pr["header"]
    main_path = pr["main_path"]

    a = {
        "job": job, "dir": str(job_dir), "main_kind": pr["main_kind"], "metric": metric or {},
        "main_path": main_path, "sources": sources, "summary": pr["summary"],
        "height_mm": height, "area_mm2": area, "area_source": pr["area_source"],
        "mass_g": mass, "mass_source": pr["mass_source"],
        "time_s": [], "disp_mm": [], "strain_pct": [],
        "force_top_N": [], "force_bottom_N": [], "force_avg_N": [],
        "vel_mm_s": [], "energy_J": {}, "ke_ie_pct": [],
        "ea_J": [], "sea_J_g": [], "eta": [], "densification_strain_pct": None,
        "lateral": None, "layers": None, "peeq": None,
        "sta": pr.get("sta_series"), "row_count": 0, "notes": [],
    }
    if not main_path or not cols_map:
        # STA-only / no main series
        if sources["lateral_json"]:
            a["lateral"] = load_lateral(sources["lateral_json"])
        if sources["layers_csv"]:
            a["layers"] = load_layers(sources["layers_csv"])
        if sources["peeq_csv"]:
            a["peeq"] = load_peeq(sources["peeq_csv"])
        _derive_no_main(a)
        return a

    keep_cols = {cols_map[k] for k in ("time", "disp", "strain_pct", "force_top", "force_bottom", "force_avg", "velocity") if cols_map.get(k)}
    keep_cols.update(orig for orig, _ in cols_map.get("energy", {}).values())
    cols = _read_numeric_columns(main_path, header, keep=keep_cols)
    def colarr(name):
        return cols.get(name) if name and name in cols else None

    time_col = colarr(cols_map["time"])
    disp_col = colarr(cols_map["disp"])
    strain_col = colarr(cols_map["strain_pct"])
    top_col = colarr(cols_map["force_top"])
    bot_col = colarr(cols_map["force_bottom"])
    avg_col = colarr(cols_map["force_avg"])
    vel_col = colarr(cols_map["velocity"])
    n = 0
    for arr in (time_col, disp_col, strain_col, top_col, bot_col, avg_col, vel_col):
        if arr is not None:
            n = max(n, len(arr))
    if n == 0:
        _derive_no_main(a)
        return a
    a["row_count"] = n
    a["header"] = header

    a["time_s"] = [time_col[i] if time_col is not None and i < len(time_col) else None for i in range(n)]
    a["disp_mm"] = [abs(disp_col[i]) if disp_col is not None and i < len(disp_col) and _finite(disp_col[i]) else None for i in range(n)]
    strain = []
    for i in range(n):
        v = None
        if strain_col is not None and i < len(strain_col) and _finite(strain_col[i]):
            v = abs(strain_col[i])
        elif _finite(a["disp_mm"][i]) and height:
            v = a["disp_mm"][i] / height * 100.0
        strain.append(v)
    a["strain_pct"] = strain
    a["force_top_N"] = [abs(top_col[i]) if top_col is not None and i < len(top_col) and _finite(top_col[i]) else None for i in range(n)]
    a["force_bottom_N"] = [abs(bot_col[i]) if bot_col is not None and i < len(bot_col) and _finite(bot_col[i]) else None for i in range(n)]
    avg = []
    for i in range(n):
        v = avg_col[i] if avg_col is not None and i < len(avg_col) and _finite(avg_col[i]) else None
        if v is None:
            t, b = a["force_top_N"][i], a["force_bottom_N"][i]
            if _finite(t) and _finite(b):
                v = 0.5 * (abs(t) + abs(b))
            elif _finite(t):
                v = abs(t)
            elif _finite(b):
                v = abs(b)
        else:
            v = abs(v)
        avg.append(v)
    a["force_avg_N"] = avg
    a["vel_mm_s"] = [abs(vel_col[i]) if vel_col is not None and i < len(vel_col) and _finite(vel_col[i]) else None for i in range(n)]

    for key, (orig, factor) in cols_map["energy"].items():
        arr = cols.get(orig)
        if arr is None:
            continue
        a["energy_J"][key] = [v * factor if _finite(v) else None for v in arr]
    ke = a["energy_J"].get("ALLKE")
    ie = a["energy_J"].get("ALLIE")
    if ke and ie:
        a["ke_ie_pct"] = [(k / e * 100.0) if (_finite(k) and _finite(e) and e > 0) else None for k, e in zip(ke, ie)]

    # EA(ε) = ∫ F dδ; fall back to ALLIE when force/displacement are unavailable.
    if any(_finite(v) for v in a["force_avg_N"]) and any(_finite(v) for v in a["disp_mm"]):
        a["ea_J"] = cumulative_integral_j(a["force_avg_N"], a["disp_mm"])
        if a["ea_J"] and not any(_finite(v) for v in a["ea_J"]):
            a["ea_J"] = []
    elif ie:
        a["ea_J"] = list(ie)
    if a["ea_J"] and mass:
        a["sea_J_g"] = [v / mass if _finite(v) else None for v in a["ea_J"]]

    # Stress, peak metrics, efficiency.
    a["stress_top_MPa"] = [f / area if (_finite(f) and area) else None for f in a["force_top_N"]]
    a["stress_bottom_MPa"] = [f / area if (_finite(f) and area) else None for f in a["force_bottom_N"]]
    a["stress_avg_MPa"] = [f / area if (_finite(f) and area) else None for f in a["force_avg_N"]]
    if sources["lateral_json"]:
        a["lateral"] = load_lateral(sources["lateral_json"])
    if sources["layers_csv"]:
        a["layers"] = load_layers(sources["layers_csv"])
    if sources["peeq_csv"]:
        a["peeq"] = load_peeq(sources["peeq_csv"])
    _derive_metrics(a)
    return a


def _derive_no_main(a):
    a.setdefault("force_top_N", [])
    a.setdefault("force_bottom_N", [])
    a.setdefault("force_avg_N", [])
    a.setdefault("stress_avg_MPa", [])
    a.setdefault("time_s", [])
    a.setdefault("disp_mm", [])
    a.setdefault("strain_pct", [])
    if not a.get("ea_J"):
        a["ea_J"] = []
    if not a.get("sea_J_g"):
        a["sea_J_g"] = []
    if not a.get("eta"):
        a["eta"] = []
    _derive_metrics(a)


def _derive_metrics(a):
    strain = a.get("strain_pct") or []
    force = a.get("force_avg_N") or []
    stress = a.get("stress_avg_MPa") or []
    finite_strains = [x for x in strain if _finite(x)]
    a["max_strain_pct"] = max(finite_strains) if finite_strains else None
    a["final_strain_pct"] = next((x for x in reversed(strain) if _finite(x)), None)

    # Peak force
    peak_f, peak_fs = None, None
    for i, f in enumerate(force):
        if _finite(f):
            if peak_f is None or f > peak_f:
                peak_f = f
                peak_fs = strain[i] if i < len(strain) and _finite(strain[i]) else None
    a["peak_force_N"] = peak_f
    a["peak_force_strain_pct"] = peak_fs

    # Peak stress
    peak_s, peak_ss = None, None
    for i, s in enumerate(stress):
        if _finite(s):
            if peak_s is None or s > peak_s:
                peak_s = s
                peak_ss = strain[i] if i < len(strain) and _finite(strain[i]) else None
    a["peak_stress_MPa"] = peak_s
    a["peak_stress_strain_pct"] = peak_ss

    # Final EA / SEA
    a["final_ea_J"] = next((x for x in reversed(a.get("ea_J") or []) if _finite(x)), None)
    sea = a.get("sea_J_g") or []
    a["final_sea_J_g"] = next((x for x in reversed(sea) if _finite(x)), None)
    # If metrics file already stores SEA/mass while curve lacks it, keep metric fallback in catalog/report.

    # Energy absorption efficiency η(ε) = ∫σdε / σ(ε)
    eta = []
    if _finite(a.get("peak_stress_MPa")) and stress:
        acc, prev = 0.0, None
        for i in range(len(stress)):
            s = stress[i] if i < len(stress) else None
            e = strain[i] if i < len(strain) else None
            if _finite(s) and _finite(e):
                ef = e / 100.0
                if prev is not None and ef > prev[1]:
                    acc += 0.5 * (s + prev[0]) * (ef - prev[1])
                eta.append(acc / s if s > 1e-12 else None)
                prev = (s, ef) if prev is None or ef >= prev[1] else prev
            else:
                eta.append(None)
    else:
        eta = [None] * len(strain)
    a["eta"] = eta
    best_eta, best_x = None, None
    for x, v in zip(strain, eta):
        if _finite(x) and _finite(v):
            if best_eta is None or v > best_eta:
                best_eta, best_x = v, x
    a["eta_max"] = best_eta
    a["eta_max_strain_pct"] = best_x
    a["densification_strain_pct"] = best_x if (best_eta is not None and _finite(a.get("max_strain_pct")) and a["max_strain_pct"] >= 20.0) else None

    # Plateau window 20–40% (only when the curve actually reaches >=30%).
    a["plateau_window"] = None
    a["plateau_stress_MPa"] = None
    a["cfe"] = None
    if _finite(a.get("max_strain_pct")) and a["max_strain_pct"] >= 30.0 and stress:
        lo, hi = 20.0, min(40.0, a["max_strain_pct"])
        if hi - lo >= 5.0:
            val = _mean_between(strain, stress, lo, hi)
            if val is not None:
                a["plateau_window"] = (lo, hi)
                a["plateau_stress_MPa"] = val
                if peak_s and peak_s > 1e-12:
                    a["cfe"] = val / peak_s

    # Force/stress at common strain levels
    for tag in ("3pct", "5pct", "10pct"):
        target = float(tag[:-3])
        a[f"force_at_{tag}_N"] = _interp_at(strain, force, target) if force else None
        a[f"stress_at_{tag}_MPa"] = _interp_at(strain, stress, target) if stress else None

    # Stability after 3% / maximum all
    keie = a.get("ke_ie_pct") or []
    vals3 = [v for x, v in zip(strain, keie) if _finite(x) and _finite(v) and x >= 3.0]
    a["max_ke_ie_after_3pct"] = max(vals3) if vals3 else None
    vals_all = [v for v in keie if _finite(v)]
    a["max_ke_ie_all"] = max(vals_all) if vals_all else None

    # Final Poisson values from lateral frames
    lat = a.get("lateral") or []
    nuyx = [r["nu_yx"] for r in lat if _finite(r.get("nu_yx")) and _finite(r.get("strain_pct")) and r["strain_pct"] >= 0.5]
    nuyz = [r["nu_yz"] for r in lat if _finite(r.get("nu_yz")) and _finite(r.get("strain_pct")) and r["strain_pct"] >= 0.5]
    a["final_nu_yx"] = nuyx[-1] if nuyx else None
    a["final_nu_yz"] = nuyz[-1] if nuyz else None
    a["mean_nu_yx_tail"] = (sum(nuyx[-max(1, len(nuyx) // 5):]) / max(1, len(nuyx) // 5)) if nuyx else None

    # PEEQ final
    peeq = a.get("peeq") or {}
    pv = [v for v in (peeq.get("peeq_max") or []) if _finite(v)]
    a["final_peeq_max"] = pv[-1] if pv else None

    # Force balance max imbalance (%) after 0.5% strain
    ft, fb = a.get("force_top_N") or [], a.get("force_bottom_N") or []
    diffs = []
    for i in range(min(len(ft), len(fb))):
        t, b = ft[i], fb[i]
        if _finite(t) and _finite(b) and i < len(strain) and _finite(strain[i]) and strain[i] >= 0.5:
            denom = max(abs(t), abs(b), 1e-9)
            diffs.append(abs(t - b) / denom * 100.0)
    a["max_balance_diff_pct"] = max(diffs) if diffs else None


# ---------------------------------------------------------------------------
# SVG helpers (pure text, no files)
# ---------------------------------------------------------------------------

def _nice_axis(lo, hi, target=5, include_zero=False):
    vals = [v for v in (lo, hi) if _finite(v)]
    if not vals:
        return 0.0, 1.0, [0.0, 0.25, 0.5, 0.75, 1.0]
    lo, hi = min(vals), max(vals)
    if include_zero:
        lo = min(lo, 0.0)
        hi = max(hi, 0.0)
    if not math.isfinite(lo) or not math.isfinite(hi):
        return 0.0, 1.0, [0.0, 0.25, 0.5, 0.75, 1.0]
    if hi - lo < 1e-12:
        pad = max(abs(hi) * 0.1, 1e-6)
        lo, hi = lo - pad, hi + pad
    if include_zero and lo == hi:
        hi = lo + 1.0
    span = hi - lo
    raw_step = span / max(1, target)
    mag = 10.0 ** math.floor(math.log10(abs(raw_step))) if raw_step > 0 else 1.0
    norm = raw_step / mag if mag else 1.0
    for nice in (1.0, 2.0, 2.5, 5.0, 10.0):
        if norm <= nice + 1e-12:
            step = nice * mag
            break
    else:
        step = 10.0 * mag
    nlo = math.floor(lo / step + 1e-9) * step
    nhi = math.ceil(hi / step - 1e-9) * step
    if nhi <= nlo:
        nhi = nlo + step
    ticks = []
    k0 = int(round(nlo / step))
    k1 = int(round(nhi / step))
    if k1 - k0 > 14:
        # avoid dense tick labels on wildly expanded ranges
        k1 = k0 + 14
        nhi = k1 * step
    for k in range(k0, k1 + 1):
        ticks.append(round(k * step, 12))
    return round(nlo, 12), round(nhi, 12), ticks


def _smart_val(v):
    if v is None or not math.isfinite(v):
        return "—"
    av = abs(v)
    if av == 0:
        return "0"
    if av >= 1000:
        return f"{v:.1f}".rstrip("0").rstrip(".")
    if av >= 100:
        return f"{v:.2f}".rstrip("0").rstrip(".")
    if av >= 1:
        return f"{v:.3f}".rstrip("0").rstrip(".")
    if av >= 0.001:
        return f"{v:.4f}".rstrip("0").rstrip(".")
    return f"{v:.2e}"


def _clean_num(v, step=1.0, percent=False, decimals=None):
    if v is None or not math.isfinite(v):
        return ""
    if percent:
        if decimals is None:
            decimals = 2 if abs(step) < 1 else (1 if abs(step) < 10 else 0)
        return f"{v:.{decimals}f}%"
    if decimals is None:
        av = abs(v)
        if av >= 10000 or (0 < av < 0.001):
            return f"{v:.2e}"
        decimals = 0 if abs(step) >= 10 else (1 if abs(step) >= 0.5 else 2)
    return f"{v:.{decimals}f}".rstrip("0").rstrip(".") if "." in f"{v:.{decimals}f}" else f"{v:.{decimals}f}"


def _empty_svg(title, message="暂无可绘制数据", width=960, height=240):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" style="background:#071120;border-radius:12px">'
            f'<text x="24" y="30" fill="#edf5ff" font-size="16" font-weight="700">{_esc(title)}</text>'
            f'<text x="{width / 2:.0f}" y="{height / 2 + 10:.0f}" text-anchor="middle" fill="#8ea8ca" font-size="13">{_esc(message)}</text></svg>')


def _clean_series(series):
    out = []
    for idx, s in enumerate(series or []):
        pts = []
        for p in (s.get("points") or []):
            if p is None or len(p) < 2:
                continue
            x, y = _f(p[0]), _f(p[1])
            if x is not None and y is not None:
                pts.append((x, y))
        if pts:
            out.append({
                "name": str(s.get("name") or f"series {idx + 1}"),
                "color": s.get("color") or CHART_COLORS[idx % len(CHART_COLORS)],
                "dash": s.get("dash") or "", "points": pts, "width": s.get("width") or 2.4,
            })
    return out


def _downsample(points, limit=260):
    if len(points) <= limit:
        return points
    # Keep endpoints and local extrema in blocks for force/strain shapes.
    n = len(points)
    step = (n - 1) / float(limit - 1)
    out = [points[0]]
    for k in range(1, limit - 1):
        a = int(math.floor(k * step))
        b = max(a + 1, int(math.ceil((k + 1) * step)))
        block = points[a:min(b, n)]
        if not block:
            continue
        # alternate between max-y and min-y picks to keep peaks/dips visible
        pick = max(block, key=lambda p: p[1]) if k % 2 else min(block, key=lambda p: p[1])
        out.append(pick)
    out.append(points[-1])
    return out


def line_chart(title, x_label, y_label, series, *, x_percent=False, width=960, plot_h=330,
               x_min=None, x_max=None, y_min=None, y_max=None, include_zero=True,
               ref_lines=None, vref_lines=None, note=None, xticks=None, yticks=None,
               x_decimals=None, y_decimals=None):
    clean = _clean_series(series)
    if not clean:
        return _empty_svg(title)
    all_x = [x for s in clean for x, _ in s["points"]]
    all_y = [y for s in clean for _, y in s["points"]]

    # Wrap long legend names and lay out legend rows.
    cols = 1 if len(clean) == 1 else (2 if len(clean) <= 4 else 3)
    rows = (len(clean) + cols - 1) // cols
    title_y = 27
    note_y = 46
    legend_y = 65 if note else 50
    top = legend_y + rows * 20 + 6
    left, right, bottom = 78, 30, 58
    height = top + plot_h + bottom
    pw, ph = width - left - right, plot_h

    # Determine axes
    xlo = _f(x_min) if x_min is not None else (min(all_x) if x_min is None else None)
    xhi = _f(x_max) if x_max is not None else max(all_x)
    if xlo is None:
        xlo = min(all_x)
    if include_zero and x_min is None:
        xlo = min(xlo, 0.0)
    if xticks:
        xticks = [float(t) for t in xticks]
        xlo, xhi = min(xticks), max(xticks)
    else:
        xlo, xhi, xticks = _nice_axis(xlo, xhi, target=5, include_zero=include_zero if x_min is None else False)
    ylo = _f(y_min) if y_min is not None else min(all_y)
    yhi = _f(y_max) if y_max is not None else max(all_y)
    if ylo is None:
        ylo = min(all_y)
    if yhi is None:
        yhi = max(all_y)
    if yticks:
        yticks = [float(t) for t in yticks]
        ylo, yhi = min(yticks), max(yticks)
    else:
        ylo, yhi, yticks = _nice_axis(ylo, yhi, target=5, include_zero=include_zero if y_min is None else False)
    if xhi <= xlo:
        xhi = xlo + 1.0
    if yhi <= ylo:
        yhi = ylo + 1.0

    def X(v):
        return left + (v - xlo) / (xhi - xlo) * pw

    def Y(v):
        return top + ph - (v - ylo) / (yhi - ylo) * ph

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" style="background:#071120;border-radius:12px">',
        f'<text x="{left - 12}" y="{title_y}" fill="#edf5ff" font-size="16" font-weight="700">{_esc(title)}</text>',
    ]
    if note:
        parts.append(f'<text x="{left - 12}" y="{note_y}" fill="#829bbd" font-size="10.5">{_esc(_short(note, 128))}</text>')
    # Legend
    col_w = pw / cols
    for idx, s in enumerate(clean):
        col, row = idx % cols, idx // cols
        lx = left + col * col_w
        ly = legend_y + row * 20
        dash = f' stroke-dasharray="{s["dash"]}"' if s["dash"] else ""
        max_chars = 26 if cols == 3 else (38 if cols == 2 else 64)
        label = _short(s["name"], max_chars)
        parts.append(f'<line x1="{lx:.1f}" y1="{ly - 4}" x2="{lx + 19:.1f}" y2="{ly - 4}" stroke="{s["color"]}" stroke-width="2.6"{dash}/>')
        parts.append(f'<text x="{lx + 25:.1f}" y="{ly}" fill="#b4c9e6" font-size="10.5">{_esc(label)}</text>')

    # Horizontal grid & y ticks
    for i, val in enumerate(yticks):
        yy = Y(val)
        strong = abs(val) < 1e-12 and ylo < 0 < yhi
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" stroke="{"rgba(180,204,236,.28)" if strong else "rgba(139,173,216,.13)"}" stroke-dasharray="{ "0" if strong else "4 5"}"/>')
        lab = _clean_num(val, yticks[1] - yticks[0] if len(yticks) > 1 else 1, percent=False, decimals=y_decimals)
        parts.append(f'<text x="{left - 10}" y="{yy + 4:.1f}" text-anchor="end" fill="#7e98bc" font-size="10.5">{_esc(lab)}</text>')
    # Vertical grid & x ticks
    xstep = xticks[1] - xticks[0] if len(xticks) > 1 else 1.0
    for val in xticks:
        if val < xlo - 1e-9 or val > xhi + 1e-9:
            continue
        xx = X(val)
        parts.append(f'<line x1="{xx:.1f}" y1="{top}" x2="{xx:.1f}" y2="{top + ph}" stroke="rgba(139,173,216,.08)"/>')
        lab = _clean_num(val, xstep, percent=x_percent, decimals=x_decimals)
        parts.append(f'<text x="{xx:.1f}" y="{top + ph + 19}" text-anchor="middle" fill="#7e98bc" font-size="10.5">{_esc(lab)}</text>')

    # Reference lines
    for ref in (ref_lines or []):
        yv = _f(ref.get("y"))
        if yv is None or yv < ylo or yv > yhi:
            continue
        yy = Y(yv)
        color = ref.get("color") or "#ffb84d"
        dash = ref.get("dash") or "5 5"
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" stroke="{color}" stroke-width="1.2" stroke-dasharray="{dash}" opacity=".8"/>')
        label = ref.get("label") or ""
        if label:
            parts.append(f'<text x="{width - right - 4}" y="{yy - 5:.1f}" text-anchor="end" fill="{color}" font-size="10">{_esc(label)}</text>')
    for ref in (vref_lines or []):
        xv = _f(ref.get("x"))
        if xv is None or xv < xlo or xv > xhi:
            continue
        xx = X(xv)
        color = ref.get("color") or "#36d399"
        dash = ref.get("dash") or "4 4"
        parts.append(f'<line x1="{xx:.1f}" y1="{top}" x2="{xx:.1f}" y2="{top + ph}" stroke="{color}" stroke-width="1.2" stroke-dasharray="{dash}" opacity=".8"/>')
        label = ref.get("label") or ""
        if label:
            anchor = "end" if xx > left + pw * 0.65 else "start"
            dx = -6 if anchor == "end" else 6
            parts.append(f'<text x="{xx + dx:.1f}" y="{top + 14}" text-anchor="{anchor}" fill="{color}" font-size="10">{_esc(label)}</text>')

    # Data series
    for s in clean:
        pts = [(x, y) for x, y in s["points"] if xlo - 1e-9 <= x <= xhi + 1e-9 and ylo - 1e-9 <= y <= yhi + 1e-9]
        if not pts:
            pts = [(X(x), Y(y)) for x, y in _downsample(s["points"])]
            pts = [(xlo + (px - left) / pw * (xhi - xlo), ylo + (top + ph - py) / ph * (yhi - ylo)) for px, py in pts]
        draw_pts = _downsample(pts, 240)
        dash = f' stroke-dasharray="{s["dash"]}"' if s["dash"] else ""
        poly = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in draw_pts)
        if len(draw_pts) > 1:
            parts.append(f'<polyline points="{poly}" fill="none" stroke="{s["color"]}" stroke-width="{s["width"]}" stroke-linecap="round" stroke-linejoin="round"{dash}/>')
        mark_every = max(1, len(draw_pts) // 16) if len(draw_pts) <= 70 else 0
        if mark_every:
            for j, (x, y) in enumerate(draw_pts):
                if j % mark_every == 0 or j == len(draw_pts) - 1:
                    parts.append(f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="2.7" fill="#071120" stroke="{s["color"]}" stroke-width="1.5"><title>{_esc(s["name"])} · {_fmt_tip(x, x_percent)}, {_fmt_tip(y, False)}</title></circle>')
        elif len(draw_pts) == 1:
            x, y = draw_pts[0]
            parts.append(f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="3.4" fill="{s["color"]}"/>')
        else:
            # Endpoint marker for dense lines
            x, y = draw_pts[-1]
            parts.append(f'<circle cx="{X(x):.1f}" cy="{Y(y):.1f}" r="3.2" fill="{s["color"]}"/>')

    parts.append(f'<text x="{left + pw / 2:.1f}" y="{height - 12}" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(x_label)}</text>')
    parts.append(f'<text transform="translate(19 {top + ph / 2:.1f}) rotate(-90)" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(y_label)}</text>')
    parts.append('</svg>')
    return "".join(parts)


def _fmt_tip(v, percent=False):
    if v is None:
        return "—"
    if percent:
        return f"{v:.3f}%"
    return f"{v:.4g}"


def bar_chart(title, items, unit="", color="#4b8dff", note=None, width=960, max_items=24):
    clean = []
    for it in (items or []):
        if not it or len(it) < 2:
            continue
        label, val = str(it[0]), _f(it[1])
        if val is None:
            continue
        col = it[2] if len(it) > 2 and it[2] else color
        clean.append((label, val, col))
    if not clean:
        return _empty_svg(title, "当前作业缺少该项指标")
    if len(clean) > max_items:
        clean = sorted(clean, key=lambda t: abs(t[1]), reverse=True)[:max_items]
    rows = len(clean)
    title_y = 27
    note_y = 46
    top = 66 if note else 50
    bottom = 58
    row_h = 31
    height = top + rows * row_h + bottom
    left, right = 310, 86
    pw = width - left - right
    vals = [v for _, v, _ in clean]
    lo, hi, ticks = _nice_axis(min(vals), max(vals), target=5, include_zero=True)

    def X(v):
        return left + (v - lo) / (hi - lo) * pw

    zero = X(0.0)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" style="background:#071120;border-radius:12px">',
        f'<text x="22" y="{title_y}" fill="#edf5ff" font-size="16" font-weight="700">{_esc(title)}</text>',
    ]
    if note:
        parts.append(f'<text x="22" y="{note_y}" fill="#829bbd" font-size="10.5">{_esc(_short(note, 130))}</text>')
    # vertical grid & ticks
    for val in ticks:
        xx = X(val)
        parts.append(f'<line x1="{xx:.1f}" y1="{top - 4}" x2="{xx:.1f}" y2="{top + rows * row_h + 2}" stroke="rgba(139,173,216,.11)"/>')
        parts.append(f'<text x="{xx:.1f}" y="{top + rows * row_h + 20}" text-anchor="middle" fill="#7e98bc" font-size="10.5">{_esc(_clean_num(val, ticks[1] - ticks[0] if len(ticks) > 1 else 1))}</text>')
    parts.append(f'<line x1="{zero:.1f}" y1="{top - 4}" x2="{zero:.1f}" y2="{top + rows * row_h + 2}" stroke="rgba(180,204,236,.35)"/>')
    for idx, (label, val, col) in enumerate(clean):
        yy = top + idx * row_h
        parts.append(f'<text x="{left - 10}" y="{yy + 17}" text-anchor="end" fill="#c4d6ee" font-size="11"><title>{_esc(label)}</title>{_esc(_short(label, 40))}</text>')
        parts.append(f'<rect x="{X(lo):.1f}" y="{yy + 4}" width="{pw:.1f}" height="18" rx="5" fill="rgba(139,173,216,.06)"/>')
        x0, x1 = (zero, X(val)) if val >= 0 else (X(val), zero)
        bw = max(2.0, abs(x1 - x0))
        parts.append(f'<rect x="{min(x0, x1):.1f}" y="{yy + 4}" width="{bw:.1f}" height="18" rx="5" fill="{col}" opacity=".9"><title>{_esc(label)}: {val:.5g} {_esc(unit)}</title></rect>')
        val_label = f"{_smart_val(val)} {unit}".strip()
        if val >= 0:
            parts.append(f'<text x="{X(val) + 7:.1f}" y="{yy + 18}" fill="#dbe9fb" font-size="10.5">{_esc(val_label)}</text>')
        else:
            parts.append(f'<text x="{X(val) - 7:.1f}" y="{yy + 18}" text-anchor="end" fill="#dbe9fb" font-size="10.5">{_esc(val_label)}</text>')
    parts.append(f'<text x="{left + pw / 2:.1f}" y="{height - 12}" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(unit or "")}</text>')
    parts.append('</svg>')
    return "".join(parts)


def scatter_chart(title, points, x_label, y_label, *, note=None, x_unit="", y_unit="", width=960, plot_h=350):
    clean = []
    for i, p in enumerate(points or []):
        if not p or len(p) < 3:
            continue
        x, y, label = _f(p[0]), _f(p[1]), str(p[2])
        if x is None or y is None:
            continue
        clean.append((x, y, label, p[3] if len(p) > 3 and p[3] else CHART_COLORS[i % len(CHART_COLORS)]))
    if len(clean) < 2:
        return _empty_svg(title, "至少需要 2 个作业才能绘制权衡图")
    left, right, bottom = 80, 36, 60
    top = 74 if note else 56
    height = top + plot_h + bottom
    pw, ph = width - left - right, plot_h
    xs = [p[0] for p in clean]
    ys = [p[1] for p in clean]
    xlo, xhi, xticks = _nice_axis(min(xs), max(xs), target=5, include_zero=False)
    ylo, yhi, yticks = _nice_axis(min(ys), max(ys), target=5, include_zero=True)
    def X(v):
        return left + (v - xlo) / (xhi - xlo) * pw
    def Y(v):
        return top + ph - (v - ylo) / (yhi - ylo) * ph
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" style="background:#071120;border-radius:12px">',
             f'<text x="{left - 14}" y="27" fill="#edf5ff" font-size="16" font-weight="700">{_esc(title)}</text>']
    if note:
        parts.append(f'<text x="{left - 14}" y="46" fill="#829bbd" font-size="10.5">{_esc(_short(note, 130))}</text>')
    for val in yticks:
        yy = Y(val)
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{width - right}" y2="{yy:.1f}" stroke="rgba(139,173,216,.13)" stroke-dasharray="4 5"/>')
        parts.append(f'<text x="{left - 10}" y="{yy + 4:.1f}" text-anchor="end" fill="#7e98bc" font-size="10.5">{_esc(_clean_num(val, yticks[1] - yticks[0] if len(yticks) > 1 else 1))}</text>')
    for val in xticks:
        xx = X(val)
        parts.append(f'<line x1="{xx:.1f}" y1="{top}" x2="{xx:.1f}" y2="{top + ph}" stroke="rgba(139,173,216,.08)"/>')
        parts.append(f'<text x="{xx:.1f}" y="{top + ph + 19}" text-anchor="middle" fill="#7e98bc" font-size="10.5">{_esc(_clean_num(val, xticks[1] - xticks[0] if len(xticks) > 1 else 1))}</text>')
    # Pareto frontier (maximize x and y)
    front = []
    for x, y, label, _ in sorted(clean, key=lambda p: (-p[0], -p[1])):
        if not front or y > front[-1][1] + 1e-12:
            front.append((x, y))
    front.sort(key=lambda p: p[0])
    if len(front) >= 2:
        poly = " ".join(f"{X(x):.1f},{Y(y):.1f}" for x, y in front)
        parts.append(f'<polyline points="{poly}" fill="none" stroke="#36d399" stroke-width="1.5" stroke-dasharray="5 5" opacity=".8"/>')
        lx, ly = X(front[-1][0]), Y(front[-1][1])
        parts.append(f'<text x="{lx:.1f}" y="{ly - 12:.1f}" text-anchor="end" fill="#6fe0b6" font-size="10.5">Pareto 前沿</text>')
    for i, (x, y, label, col) in enumerate(clean):
        cx, cy = X(x), Y(y)
        parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="6" fill="{col}" stroke="#071120" stroke-width="2"><title>{_esc(label)} · {x:.4g} {_esc(x_unit)} / {y:.4g} {_esc(y_unit)}</title></circle>')
        short = _short(label, 22)
        if i % 2 == 0:
            parts.append(f'<text x="{cx + 9:.1f}" y="{cy - 6:.1f}" fill="#c9dcf5" font-size="10.5">{_esc(short)}</text>')
        else:
            parts.append(f'<text x="{cx + 9:.1f}" y="{cy + 15:.1f}" fill="#c9dcf5" font-size="10.5">{_esc(short)}</text>')
    parts.append(f'<text x="{left + pw / 2:.1f}" y="{height - 12}" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(x_label)}</text>')
    parts.append(f'<text transform="translate(20 {top + ph / 2:.1f}) rotate(-90)" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(y_label)}</text>')
    parts.append('</svg>')
    return "".join(parts)


def _heat_color(t):
    t = max(0.0, min(1.0, t))
    stops = [(0.0, (12, 30, 56)), (0.25, (24, 92, 164)), (0.5, (34, 174, 208)), (0.75, (247, 203, 80)), (1.0, (242, 85, 74))]
    for i in range(1, len(stops)):
        t0, c0 = stops[i - 1]
        t1, c1 = stops[i]
        if t <= t1:
            f = (t - t0) / (t1 - t0) if t1 > t0 else 0
            rgb = [round(c0[j] + (c1[j] - c0[j]) * f) for j in range(3)]
            return "#%02x%02x%02x" % tuple(rgb)
    return "#f2554a"


def heatmap_chart(title, x_label, y_label, z_label, layer_keys, x_values, matrix, *, note=None,
                  x_percent=True, width=960, cell_h=36):
    """matrix[row][col], rows ordered bottom→top (same as layer_keys)."""
    keys = list(layer_keys or [])
    if not keys or not matrix:
        return _empty_svg(title)
    nrows, ncols = len(keys), len(x_values)
    vals = [v for row in matrix for v in row if _finite(v)]
    if not vals:
        return _empty_svg(title, "分层数据为空")
    vmin, vmax = min(vals), max(vals)
    if vmax - vmin < 1e-12:
        vmax = vmin + 1e-12
    left, right, bottom = 72, 96, 62
    top = 76 if note else 58
    matrix_h = nrows * cell_h
    height = top + matrix_h + bottom
    plot_w = width - left - right
    cell_w = plot_w / max(1, ncols)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" role="img" aria-label="{_esc(title)}" style="background:#071120;border-radius:12px">',
        f'<text x="24" y="27" fill="#edf5ff" font-size="16" font-weight="700">{_esc(title)}</text>',
    ]
    if note:
        parts.append(f'<text x="24" y="46" fill="#829bbd" font-size="10.5">{_esc(_short(note, 128))}</text>')
    # Draw rows top=highest layer
    for r in range(nrows):
        layer_idx = nrows - 1 - r
        layer = keys[layer_idx]
        yy = top + r * cell_h
        parts.append(f'<text x="{left - 10}" y="{yy + cell_h / 2 + 4:.1f}" text-anchor="end" fill="#b8cee9" font-size="11">层 {_esc(layer)}</text>')
        for c in range(ncols):
            v = matrix[layer_idx][c] if c < len(matrix[layer_idx]) else None
            xx = left + c * cell_w
            if _finite(v):
                fill = _heat_color((v - vmin) / (vmax - vmin))
                tip = f"层 {layer} · 应变 {_fmt_tip(x_values[c], x_percent)} · {z_label}={v:.4g}"
                parts.append(f'<rect x="{xx + 0.6:.2f}" y="{yy + 0.8:.2f}" width="{max(0.8, cell_w - 1.2):.2f}" height="{cell_h - 1.6:.2f}" fill="{fill}"><title>{_esc(tip)}</title></rect>')
            else:
                parts.append(f'<rect x="{xx + 0.6:.2f}" y="{yy + 0.8:.2f}" width="{max(0.8, cell_w - 1.2):.2f}" height="{cell_h - 1.6:.2f}" fill="#0d1a2d"/>')
    # x ticks
    nmark = min(6, ncols)
    for i, ci in enumerate(sorted(set(round(k * (ncols - 1) / max(1, nmark - 1)) for k in range(nmark)))):
        xx = left + (ci + 0.5) * cell_w
        lab = _fmt_tip(x_values[ci], x_percent)
        parts.append(f'<text x="{xx:.1f}" y="{top + matrix_h + 19}" text-anchor="middle" fill="#7e98bc" font-size="10.5">{_esc(lab)}</text>')
    # color bar
    cb_x = left + plot_w + 24
    cb_h = matrix_h
    grad_id = "hm_grad"
    parts.append(f'<defs><linearGradient id="{grad_id}" x1="0" y1="1" x2="0" y2="0">'
                 f'<stop offset="0%" stop-color="{_heat_color(0)}"/><stop offset="25%" stop-color="{_heat_color(0.25)}"/>'
                 f'<stop offset="50%" stop-color="{_heat_color(0.5)}"/><stop offset="75%" stop-color="{_heat_color(0.75)}"/>'
                 f'<stop offset="100%" stop-color="{_heat_color(1)}"/></linearGradient></defs>')
    parts.append(f'<rect x="{cb_x}" y="{top}" width="16" height="{cb_h}" rx="4" fill="url(#{grad_id})"/>')
    for frac in (0.0, 0.5, 1.0):
        v = vmin + (vmax - vmin) * frac
        yy = top + cb_h * (1 - frac)
        parts.append(f'<text x="{cb_x + 22}" y="{yy + 4:.1f}" fill="#8ea8ca" font-size="10">{_esc(f"{v:.4g}")}</text>')
    parts.append(f'<text x="{cb_x + 8}" y="{top - 8}" text-anchor="middle" fill="#a9c2e2" font-size="10">{_esc(z_label)}</text>')
    parts.append(f'<text x="{left + plot_w / 2:.1f}" y="{height - 12}" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(x_label)}</text>')
    parts.append(f'<text transform="translate(20 {top + matrix_h / 2:.1f}) rotate(-90)" text-anchor="middle" fill="#9ab2d0" font-size="11.5">{_esc(y_label)}</text>')
    parts.append('</svg>')
    return "".join(parts)


# ---------------------------------------------------------------------------
# Per-job chart builders
# ---------------------------------------------------------------------------

def _strain_xy(a, ys, scale=1.0, x_is_strain=True):
    xs = a.get("strain_pct") if x_is_strain else a.get("time_s")
    out = []
    for x, y in zip(xs or [], ys or []):
        if _finite(x) and _finite(y):
            out.append((x, y * scale))
    return out


def _has_pts(points, min_n=2):
    return len(points) >= min_n


def _job_chart_result(svg, note="", source="", rows=0, points=0):
    return {"svg": svg, "note": note, "source": source, "rows": rows, "points": points}


def build_job_chart(a: dict, key: str) -> dict:
    if key not in JOB_CHART_BY_KEY:
        raise ChartUnavailable("未知图表类型")
    title = JOB_CHART_BY_KEY[key]["title"]
    job = a.get("job", "")
    strain = a.get("strain_pct") or []
    t = a.get("time_s") or []
    main_src = "提取历史 CSV" if a.get("main_kind") == "history" else ("*_curve.csv" if a.get("main_kind") == "curve" else "项目文件")
    src_note = f"数据源：{main_src}"

    if key == "force_strain":
        series = []
        if _has_pts(_strain_xy(a, a.get("force_avg_N") or [])):
            series.append({"name": "平均 / 等效载荷", "color": CHART_COLORS[0], "points": _strain_xy(a, a.get("force_avg_N") or [])})
        if _has_pts(_strain_xy(a, a.get("force_top_N") or [])):
            series.append({"name": "顶板载荷", "color": CHART_COLORS[1], "points": _strain_xy(a, a.get("force_top_N") or []), "dash": "5 4"})
        if _has_pts(_strain_xy(a, a.get("force_bottom_N") or [])):
            series.append({"name": "底板载荷", "color": CHART_COLORS[2], "points": _strain_xy(a, a.get("force_bottom_N") or []), "dash": "2 4"})
        # Drop duplicated average vs top when identical within tolerance (common in platen output? keep top/bot for inspection)
        if not any(_has_pts(s["points"]) for s in series):
            raise ChartUnavailable("当前作业没有可用的载荷—应变数据")
        note = ""
        if _finite(a.get("peak_force_N")):
            note = f"峰值载荷 {a['peak_force_N']:.2f} N"
            if _finite(a.get("peak_force_strain_pct")):
                note += f" @ {a['peak_force_strain_pct']:.2f}%"
        vrefs = [{"x": a["peak_force_strain_pct"], "label": "峰值", "color": "#36d399"}] if _finite(a.get("peak_force_strain_pct")) else None
        svg = line_chart(f"{job} · 压缩载荷—名义应变", "名义压缩应变 (%)", "压缩载荷 (N)", series, x_percent=True, note=note, vref_lines=vrefs)
        return _job_chart_result(svg, note, src_note, a.get("row_count") or len(strain), sum(len(s["points"]) for s in series))

    if key == "stress_strain":
        if not a.get("area_mm2"):
            raise ChartUnavailable("缺少初始截面积，无法换算名义应力（需 summary 面积或较小的 INP 几何）")
        series = []
        if _has_pts(_strain_xy(a, a.get("stress_avg_MPa") or [])):
            series.append({"name": "平均 / 等效名义应力", "color": CHART_COLORS[0], "points": _strain_xy(a, a.get("stress_avg_MPa") or [])})
        if _has_pts(_strain_xy(a, a.get("stress_top_MPa") or [])):
            series.append({"name": "顶板侧名义应力", "color": CHART_COLORS[1], "points": _strain_xy(a, a.get("stress_top_MPa") or []), "dash": "5 4"})
        if _has_pts(_strain_xy(a, a.get("stress_bottom_MPa") or [])):
            series.append({"name": "底板侧名义应力", "color": CHART_COLORS[2], "points": _strain_xy(a, a.get("stress_bottom_MPa") or []), "dash": "2 4"})
        if not series:
            raise ChartUnavailable("当前作业没有可用的应力—应变数据")
        peak_txt = ""
        if _finite(a.get("peak_stress_MPa")):
            peak_txt = f"峰值名义应力 {a['peak_stress_MPa']:.3f} MPa"
            if _finite(a.get("peak_stress_strain_pct")):
                peak_txt += f" @ {a['peak_stress_strain_pct']:.2f}%"
        note = f"初始截面积 A0={a['area_mm2']:.4g} mm² · {peak_txt}"
        vrefs = [{"x": a["peak_stress_strain_pct"], "label": "峰值", "color": "#36d399"}] if _finite(a.get("peak_stress_strain_pct")) else None
        svg = line_chart(f"{job} · 名义应力—名义应变", "名义压缩应变 (%)", "名义应力 (MPa)", series, x_percent=True, note=note, vref_lines=vrefs)
        return _job_chart_result(svg, note, f"{src_note} · 面积：{a.get('area_source') or 'summary'}", len(strain), sum(len(s["points"]) for s in series))

    if key == "force_displacement":
        disp = a.get("disp_mm") or []
        series = []
        def fdisp(vals, name, color, dash=""):
            pts = [(d, v) for d, v in zip(disp, vals or []) if _finite(d) and _finite(v)]
            return {"name": name, "color": color, "dash": dash, "points": pts} if len(pts) >= 2 else None
        for s in (fdisp(a.get("force_avg_N"), "平均 / 等效载荷", CHART_COLORS[0]),
                  fdisp(a.get("force_top_N"), "顶板载荷", CHART_COLORS[1], "5 4"),
                  fdisp(a.get("force_bottom_N"), "底板载荷", CHART_COLORS[2], "2 4")):
            if s:
                series.append(s)
        if not series:
            raise ChartUnavailable("当前作业没有可用的载荷—位移数据")
        note = f"最大位移 {max((d for d in disp if _finite(d)), default=0):.3f} mm" + (f" · H0={a.get('height_mm'):.3f} mm" if _finite(a.get("height_mm")) else "")
        svg = line_chart(f"{job} · 压缩载荷—位移", "压头位移 (mm)", "压缩载荷 (N)", series, x_percent=False, note=note)
        return _job_chart_result(svg, note, src_note, len(disp), sum(len(s["points"]) for s in series))

    if key == "load_balance":
        series = []
        for vals, name, color, dash in ((a.get("force_top_N"), "顶板载荷", CHART_COLORS[1], ""),
                                        (a.get("force_bottom_N"), "底板载荷", CHART_COLORS[2], "5 4"),
                                        (a.get("force_avg_N"), "平均载荷", CHART_COLORS[0], "2 4")):
            pts = _strain_xy(a, vals or [])
            if len(pts) >= 2:
                series.append({"name": name, "color": color, "dash": dash, "points": pts})
        if len(series) < 2:
            raise ChartUnavailable("当前作业缺少顶/底板双侧载荷数据")
        diff = a.get("max_balance_diff_pct")
        note = f"0.5% 应变后最大相对差 {diff:.3f}%" if _finite(diff) else "顶底板载荷一致性检查"
        svg = line_chart(f"{job} · 顶底板载荷一致性", "名义压缩应变 (%)", "压缩载荷 (N)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, src_note, len(strain), sum(len(s["points"]) for s in series))

    if key == "energy_time":
        if not any(_finite(v) for v in t):
            raise ChartUnavailable("当前作业缺少时间列，无法绘制能量时程")
        series = []
        for i, ekey in enumerate(ENERGY_ORDER):
            vals = (a.get("energy_J") or {}).get(ekey)
            pts = [(tt, v) for tt, v in zip(t, vals or []) if _finite(tt) and _finite(v)]
            if len(pts) >= 2:
                label, col, dash = ENERGY_DEFS[ekey]
                series.append({"name": label, "color": col or CHART_COLORS[i % len(CHART_COLORS)], "dash": dash, "points": pts})
        if not series:
            raise ChartUnavailable("当前作业没有能量分量列")
        note = "能量单位统一为 J（原始 mJ 列已换算）" if any(c.lower().endswith("_mj") for c in (a.get("header") or [])) else "能量单位：J"
        svg = line_chart(f"{job} · 能量分量时程", "分析时间 (s)", "能量 (J)", series, note=note)
        return _job_chart_result(svg, note, src_note, len(t), sum(len(s["points"]) for s in series))

    if key == "energy_absorption":
        ea_pts = _strain_xy(a, a.get("ea_J") or [])
        if len(ea_pts) < 2:
            raise ChartUnavailable("当前作业没有可用的吸能数据")
        series = [{"name": "累计吸能 EA=∫F·dδ" if a.get("force_avg_N") else "累计吸能 ALLIE", "color": CHART_COLORS[0], "points": ea_pts}]
        allpd = (a.get("energy_J") or {}).get("ALLPD")
        pd_pts = _strain_xy(a, allpd or [])
        if len(pd_pts) >= 2 and any(abs(v) > 1e-12 for _, v in pd_pts):
            series.append({"name": "塑性耗散 ALLPD", "color": CHART_COLORS[1], "points": pd_pts, "dash": "5 4"})
        final_ea = a.get("final_ea_J")
        note = f"末态 EA={final_ea:.4g} J" if _finite(final_ea) else ""
        svg = line_chart(f"{job} · 累计吸能 EA—应变", "名义压缩应变 (%)", "累计吸能 EA (J)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, src_note, len(strain), sum(len(s["points"]) for s in series))

    if key == "sea_strain":
        if not a.get("mass_g"):
            raise ChartUnavailable("缺少试件质量，无法计算 SEA（需提取 summary.json 或指标 CSV 中的 mass_g）")
        series = []
        pts = _strain_xy(a, a.get("sea_J_g") or [])
        if len(pts) >= 2:
            series.append({"name": "比吸能 SEA", "color": CHART_COLORS[2], "points": pts})
            # Optional SEA scaled? Only SEA vs strain, clean chart.
        if not series:
            raise ChartUnavailable("当前作业没有可用的 SEA 数据")
        final_sea = a.get("final_sea_J_g")
        note = f"试件质量 {a['mass_g']:.4g} g · 末态 SEA={final_sea:.4g} J/g" if _finite(final_sea) else f"试件质量 {a['mass_g']:.4g} g"
        svg = line_chart(f"{job} · 比吸能 SEA—应变", "名义压缩应变 (%)", "比吸能 SEA (J/g)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, f"{src_note} · 质量：{a.get('mass_source') or 'summary'}", len(strain), len(pts))

    if key == "energy_efficiency":
        eta_pts = _strain_xy(a, [v * 100.0 if _finite(v) else None for v in (a.get("eta") or [])])
        if len(eta_pts) < 2:
            raise ChartUnavailable("当前作业缺少可计算吸能效率的应力—应变数据")
        series = [{"name": "吸能效率 η", "color": CHART_COLORS[3], "points": eta_pts}]
        dens = a.get("densification_strain_pct")
        vrefs = [{"x": dens, "label": f"η_max @ {dens:.2f}%", "color": "#36d399"}] if _finite(dens) else None
        note = "η(ε)=∫σdε / σ(ε)，最大值对应致密化应变估计"
        if not _finite(dens):
            note += "；当前数据尚未达到 20% 应变，不判定致密化"
        svg = line_chart(f"{job} · 吸能效率 η—应变", "名义压缩应变 (%)", "吸能效率 η (%)", series, x_percent=True, note=note, vref_lines=vrefs)
        return _job_chart_result(svg, note, f"{src_note} · A0={a.get('area_mm2'):.4g} mm²", len(strain), len(eta_pts))

    if key == "stability":
        pts = _strain_xy(a, a.get("ke_ie_pct") or [])
        if len(pts) < 2:
            raise ChartUnavailable("当前作业缺少 ALLKE / ALLIE 能量列")
        series = [{"name": "动能 / 内能 KE/IE", "color": CHART_COLORS[4], "points": pts}]
        max3 = a.get("max_ke_ie_after_3pct")
        note = "5% 为常用准静态参考阈值" + (f"；3% 应变后最大 {max3:.3f}%" if _finite(max3) else "")
        svg = line_chart(f"{job} · 准静态稳定性 KE/IE—应变", "名义压缩应变 (%)", "KE / IE (%)", series,
                         x_percent=True, note=note, ref_lines=[{"y": 5.0, "label": "5% 参考线", "color": "#ffb84d", "dash": "5 5"}])
        return _job_chart_result(svg, note, src_note, len(strain), len(pts))

    if key == "poisson_global":
        lat = a.get("lateral") or []
        if not lat:
            raise ChartUnavailable("当前作业没有 lateral_frames.json")
        series = []
        for field, name, col, dash in (("nu_yx", "ν_yx", CHART_COLORS[0], ""), ("nu_yz", "ν_yz", CHART_COLORS[1], "5 4")):
            pts = [(r["strain_pct"], r[field]) for r in lat if _finite(r.get("strain_pct")) and _finite(r.get(field)) and r["strain_pct"] >= 0.05]
            if len(pts) >= 2:
                series.append({"name": name, "color": col, "dash": dash, "points": pts})
        if not series:
            raise ChartUnavailable("lateral_frames.json 中没有有效的泊松比数据")
        npts = len(series[0]["points"])
        note = "按提取帧统计；保留原始符号约定"
        svg = line_chart(f"{job} · 动态泊松比—轴向应变", "轴向压缩应变 (%)", "动态泊松比 ν", series,
                         x_percent=True, note=note, ref_lines=[{"y": 0.0, "label": "ν=0", "color": "#8ea8ca", "dash": "3 4"}])
        return _job_chart_result(svg, note, "数据源：lateral_frames.json", npts, sum(len(s["points"]) for s in series))

    if key in ("poisson_layers_yx", "poisson_layers_yz"):
        layers_all = a.get("layers") or {}
        layers = layers_all.get("layers", layers_all) if isinstance(layers_all, dict) else {}
        field = "nu_yx" if key.endswith("_yx") else "nu_yz"
        label = "ν_yx" if field == "nu_yx" else "ν_yz"
        series = []
        max_x = max((max((x for x in (v.get("strain_pct") or []) if _finite(x)), default=0) for v in layers.values()), default=0)
        xmin_cut = max(1.0, 0.05 * max_x)
        for idx, (L, data) in enumerate(sorted(layers.items())):
            raw = data.get(field) or []
            pts = [(x, y) for x, y in zip(data.get("strain_pct") or [], raw)
                   if _finite(x) and _finite(y) and x >= xmin_cut and abs(y) <= 5.0]
            if len(pts) >= 2:
                series.append({"name": f"层 {L}", "color": CHART_COLORS[idx % len(CHART_COLORS)], "points": pts})
        if not series:
            raise ChartUnavailable(f"分层数据中没有有效的 {label} 增量数据")
        note = f"增量泊松比 {label}；已剔除应变<{xmin_cut:.2f}% 初始段与 |ν|>5 的增量噪声"
        svg = line_chart(f"{job} · 分层动态泊松比 {label}—应变", "全局轴向应变 (%)", f"分层增量泊松比 {label}", series,
                         x_percent=True, note=note, ref_lines=[{"y": 0.0, "label": "ν=0", "color": "#8ea8ca", "dash": "3 4"}])
        return _job_chart_result(svg, note, "数据源：layers.csv", sum(len(v.get("strain_pct") or []) for v in layers.values()), sum(len(s["points"]) for s in series))

    if key == "lateral_expansion":
        lat = a.get("lateral") or []
        if not lat:
            raise ChartUnavailable("当前作业没有 lateral_frames.json")
        series = []
        for field, name, col, dash in (("width_x_change_mm", "X 向宽度变化 ΔWx", CHART_COLORS[0], ""),
                                       ("width_z_change_mm", "Z 向宽度变化 ΔWz", CHART_COLORS[2], "5 4")):
            pts = [(r["strain_pct"], r[field]) for r in lat if _finite(r.get("strain_pct")) and _finite(r.get(field))]
            if len(pts) >= 2:
                series.append({"name": name, "color": col, "dash": dash, "points": pts})
        if not series:
            raise ChartUnavailable("lateral_frames.json 中缺少宽度变化数据")
        note = "宽度变化来自 lateral_frames.json 的 X/Z 侧面测点"
        svg = line_chart(f"{job} · 侧向宽度变化—轴向应变", "轴向压缩应变 (%)", "宽度变化 (mm)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, "数据源：lateral_frames.json", len(lat), sum(len(s["points"]) for s in series))

    if key == "layer_profile":
        layers_all = a.get("layers") or {}
        layers = layers_all.get("layers", layers_all) if isinstance(layers_all, dict) else {}
        if not layers:
            raise ChartUnavailable("当前作业没有 layers.csv")
        keys = sorted(layers.keys())
        max_x = max((max((x for x in (layers[k].get("strain_pct") or []) if _finite(x)), default=0) for k in keys), default=0)
        if max_x <= 0:
            raise ChartUnavailable("分层数据没有有效应变")
        # Choose up to 5 strain levels across the loading range
        levels = [max_x * f for f in (0.2, 0.4, 0.6, 0.8, 0.98)]
        series = []
        for idx, lv in enumerate(levels):
            pts = []
            for L in keys:
                data = layers[L]
                ey = _interp_at(data.get("strain_pct") or [], data.get("ey") or [], lv)
                if ey is not None:
                    pts.append((float(L), ey * 100.0))  # show percent strain
            if len(pts) >= 2:
                series.append({"name": f"全局应变 {lv:.2f}%", "color": CHART_COLORS[idx % len(CHART_COLORS)], "points": pts})
        if not series:
            raise ChartUnavailable("分层数据不足以插值应变分布")
        xticks = [float(k) for k in keys]
        note = "层轴向应变 ε_y (%) 沿高度分布；每个系列对应一个全局应变水平"
        svg = line_chart(f"{job} · 分层轴向应变分布", "层号（自下而上）", "层轴向应变 ε_y (%)", series,
                         x_percent=False, note=note, xticks=xticks, x_min=min(xticks) - 0.3, x_max=max(xticks) + 0.3,
                         include_zero=False)
        return _job_chart_result(svg, note, "数据源：layers.csv", sum(len(v.get("ey") or []) for v in layers.values()), sum(len(s["points"]) for s in series))

    if key == "layer_heatmap":
        layers_all = a.get("layers") or {}
        layers = layers_all.get("layers", layers_all) if isinstance(layers_all, dict) else {}
        if not layers:
            raise ChartUnavailable("当前作业没有 layers.csv")
        keys = sorted(layers.keys())
        max_x = max((max((x for x in (layers[k].get("strain_pct") or []) if _finite(x)), default=0) for k in keys), default=0)
        if max_x <= 0:
            raise ChartUnavailable("分层数据没有有效应变")
        nbins = 36
        edges = [max_x * i / nbins for i in range(nbins + 1)]
        centers = [(edges[i] + edges[i + 1]) / 2 for i in range(nbins)]
        matrix = []
        for L in keys:
            data = layers[L]
            xs, ys = data.get("strain_pct") or [], data.get("ey") or []
            sums, cnts = [0.0] * nbins, [0] * nbins
            for x, y in zip(xs, ys):
                if not (_finite(x) and _finite(y)) or x < 0 or x > max_x + 1e-9:
                    continue
                bi = min(nbins - 1, max(0, int(x / max_x * nbins)))
                sums[bi] += y
                cnts[bi] += 1
            matrix.append([(sums[i] / cnts[i] * 100.0) if cnts[i] else None for i in range(nbins)])
        note = "颜色表示层轴向应变 ε_y (%) 的局部平均值；暖色相对更大"
        svg = heatmap_chart(f"{job} · 层轴向应变演化热图", "全局轴向应变 (%)", "层号（自下而上）", "ε_y (%)",
                            keys, centers, matrix, note=note, x_percent=True)
        return _job_chart_result(svg, note, "数据源：layers.csv", sum(len(v.get("ey") or []) for v in layers.values()), nbins * len(keys))

    if key == "peeq":
        peeq = a.get("peeq") or {}
        xs = peeq.get("strain_pct")
        if xs is None and _finite(a.get("height_mm")) and peeq.get("time_s"):
            # try to map time to strain via main history
            xs = a.get("strain_pct")
        if not xs:
            raise ChartUnavailable("PEEQ 文件缺少应变列")
        series = []
        for field, name, col, dash in (("peeq_max", "PEEQ 最大值", CHART_COLORS[4], ""),
                                       ("warn_peak", "告警区域 PEEQ", CHART_COLORS[1], "4 4"),
                                       ("other_peak", "其他区域 PEEQ", CHART_COLORS[2], "2 4")):
            vals = peeq.get(field) or []
            pts = [(x, y) for x, y in zip(xs, vals) if _finite(x) and _finite(y)]
            if len(pts) >= 2 and (field == "peeq_max" or any(abs(v) > 1e-12 for _, v in pts)):
                series.append({"name": name, "color": col, "dash": dash, "points": pts})
        if not series:
            raise ChartUnavailable("PEEQ 文件没有可绘制数据")
        note = "等效塑性应变 PEEQ 演进；用于识别屈服与局部化起始"
        svg = line_chart(f"{job} · 最大等效塑性应变 PEEQ—应变", "名义压缩应变 (%)", "PEEQ", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, "数据源：peeq.csv", len(xs), sum(len(s["points"]) for s in series))

    if key == "velocity":
        pts = [(tt, v) for tt, v in zip(t, a.get("vel_mm_s") or []) if _finite(tt) and _finite(v)]
        if len(pts) < 2:
            raise ChartUnavailable("当前作业没有速度列")
        series = [{"name": "压头速度 |v2|", "color": CHART_COLORS[5], "points": pts}]
        note = "速度已取绝对值，用于检查平台段加载稳定性"
        svg = line_chart(f"{job} · 压头速度—时间", "分析时间 (s)", "压头速度 (mm/s)", series, note=note)
        return _job_chart_result(svg, note, src_note, len(t), len(pts))

    if key == "sta_energy":
        sta = a.get("sta") or {}
        ts = sta.get("time_s") or []
        if not ts:
            raise ChartUnavailable("该作业没有可解析的 STA 进度能量数据")
        series = []
        for field, name, col, dash in (("kinetic", "动能（STA 原始列）", CHART_COLORS[4], ""),
                                       ("total", "总能量（STA 原始列）", CHART_COLORS[0], "5 4")):
            pts = [(tt, v) for tt, v in zip(ts, sta.get(field) or []) if _finite(tt) and _finite(v)]
            if len(pts) >= 2:
                series.append({"name": name, "color": col, "dash": dash, "points": pts})
        if not series:
            raise ChartUnavailable("STA 中没有能量数据行")
        note = "直接解析自 job.sta 求解进度表；单位沿用 Abaqus 模型单位"
        svg = line_chart(f"{job} · STA 动能 / 总能量—时间", "分析时间 (s)", "能量（STA 原始列）", series, note=note)
        return _job_chart_result(svg, note, "数据源：*.sta（应用内解析）", len(ts), sum(len(s["points"]) for s in series))

    raise ChartUnavailable("暂不支持该图表类型")


# ---------------------------------------------------------------------------
# Project-level overview charts
# ---------------------------------------------------------------------------

def _overview_line_series(analyses, getter, max_jobs=12):
    series, used = [], 0
    for a in analyses:
        pts = getter(a)
        if pts and len(pts) >= 2:
            series.append({"name": a["job"], "color": CHART_COLORS[len(series) % len(CHART_COLORS)], "points": pts})
            used += 1
            if used >= max_jobs:
                break
    return series


def supported_overview_charts(analyses):
    out = {}
    # Determine via lightweight data dicts. analyses can be full analysis objects.
    def count_attr(fn):
        n = 0
        for a in analyses:
            try:
                v = fn(a)
            except Exception:
                v = None
            if v is not None:
                n += 1
        return n
    def pts_stress(a):
        return [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("stress_avg_MPa") or []) if _finite(x) and _finite(y)]
    def pts_force(a):
        return [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("force_avg_N") or []) if _finite(x) and _finite(y)]
    def pts_ea(a):
        return [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("ea_J") or []) if _finite(x) and _finite(y)]
    def pts_sea(a):
        return [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("sea_J_g") or []) if _finite(x) and _finite(y)]
    def pts_poisson(a):
        return [(r["strain_pct"], r["nu_yx"]) for r in (a.get("lateral") or []) if _finite(r.get("strain_pct")) and _finite(r.get("nu_yx")) and r["strain_pct"] >= 0.05]
    if count_attr(lambda a: 1 if len(pts_stress(a)) >= 2 else None) >= 2:
        out["overview_stress_strain"] = True
    if count_attr(lambda a: 1 if len(pts_force(a)) >= 2 else None) >= 2:
        out["overview_force_strain"] = True
    if count_attr(lambda a: 1 if len(pts_ea(a)) >= 2 else None) >= 2:
        out["overview_energy_strain"] = True
    if count_attr(lambda a: 1 if len(pts_sea(a)) >= 2 else None) >= 2:
        out["overview_sea_strain"] = True
    if count_attr(lambda a: 1 if len(pts_poisson(a)) >= 2 else None) >= 2:
        out["overview_poisson"] = True
    if count_attr(lambda a: a.get("peak_stress_MPa")) >= 2:
        out["overview_peak_stress"] = True
    if count_attr(lambda a: a.get("peak_force_N")) >= 2:
        out["overview_peak_force"] = True
    if count_attr(lambda a: (a.get("final_sea_J_g") if _finite(a.get("final_sea_J_g")) else _metric_fallback(a, "SEA_J_per_g"))) >= 2:
        out["overview_sea_bar"] = True
    if count_attr(lambda a: a.get("final_ea_J")) >= 2:
        out["overview_energy_bar"] = True
    if count_attr(lambda a: a.get("cfe")) >= 2:
        out["overview_cfe_bar"] = True
    if count_attr(lambda a: a.get("max_ke_ie_after_3pct")) >= 2:
        out["overview_stability_bar"] = True
    if count_attr(lambda a: a.get("final_nu_yx")) >= 2:
        out["overview_poisson_bar"] = True
    if count_attr(lambda a: 1 if (a.get("peak_stress_MPa") and (a.get("final_sea_J_g") or _metric_fallback(a, "SEA_J_per_g"))) else None) >= 2:
        out["overview_tradeoff"] = True
    return out


def _metric_fallback(a, key):
    m = a.get("metric") or {}
    return _f(m.get(key))


def _sea_value(a):
    v = a.get("final_sea_J_g")
    if _finite(v):
        return v
    return _metric_fallback(a, "SEA_J_per_g")


def build_overview_chart(analyses, key: str, project_name="") -> dict:
    if key not in OVERVIEW_CHART_BY_KEY:
        raise ChartUnavailable("未知项目对比图表")
    title = OVERVIEW_CHART_BY_KEY[key]["title"]
    if key == "overview_stress_strain":
        series = _overview_line_series(analyses, lambda a: [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("stress_avg_MPa") or []) if _finite(x) and _finite(y)])
        if len(series) < 2:
            raise ChartUnavailable("至少需要 2 个有应力—应变数据的作业")
        note = f"显示 {len(series)} 个作业 · 名义应力按各自 A0 计算"
        svg = line_chart(f"{project_name or '项目'} · 多作业名义应力—应变对比", "名义压缩应变 (%)", "名义应力 (MPa)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, "应用内实时生成 · 数据来自各作业曲线/提取结果", sum(len(s["points"]) for s in series), sum(len(s["points"]) for s in series))
    if key == "overview_force_strain":
        series = _overview_line_series(analyses, lambda a: [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("force_avg_N") or []) if _finite(x) and _finite(y)])
        if len(series) < 2:
            raise ChartUnavailable("至少需要 2 个有载荷—应变数据的作业")
        note = f"显示 {len(series)} 个作业 · 平均/等效压缩载荷"
        svg = line_chart(f"{project_name or '项目'} · 多作业载荷—应变对比", "名义压缩应变 (%)", "压缩载荷 (N)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, "应用内实时生成 · 数据来自各作业曲线/提取结果", 0, sum(len(s["points"]) for s in series))
    if key == "overview_energy_strain":
        series = _overview_line_series(analyses, lambda a: [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("ea_J") or []) if _finite(x) and _finite(y)])
        if len(series) < 2:
            raise ChartUnavailable("至少需要 2 个有累计吸能数据的作业")
        note = f"显示 {len(series)} 个作业 · EA=∫F·dδ"
        svg = line_chart(f"{project_name or '项目'} · 多作业累计吸能 EA—应变对比", "名义压缩应变 (%)", "累计吸能 EA (J)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, "应用内实时生成 · 数据来自各作业曲线/提取结果", 0, sum(len(s["points"]) for s in series))
    if key == "overview_sea_strain":
        series = _overview_line_series(analyses, lambda a: [(x, y) for x, y in zip(a.get("strain_pct") or [], a.get("sea_J_g") or []) if _finite(x) and _finite(y)])
        if len(series) < 2:
            raise ChartUnavailable("至少需要 2 个有比吸能数据的作业（需质量参数）")
        note = f"显示 {len(series)} 个作业 · SEA=EA/mass"
        svg = line_chart(f"{project_name or '项目'} · 多作业比吸能 SEA—应变对比", "名义压缩应变 (%)", "比吸能 SEA (J/g)", series, x_percent=True, note=note)
        return _job_chart_result(svg, note, "应用内实时生成 · 数据来自各作业曲线/提取结果", 0, sum(len(s["points"]) for s in series))
    if key == "overview_poisson":
        series = _overview_line_series(analyses, lambda a: [(r["strain_pct"], r["nu_yx"]) for r in (a.get("lateral") or []) if _finite(r.get("strain_pct")) and _finite(r.get("nu_yx")) and r["strain_pct"] >= 0.05])
        if len(series) < 2:
            raise ChartUnavailable("至少需要 2 个有 lateral_frames.json 泊松比数据的作业")
        note = f"显示 {len(series)} 个作业 · ν_yx 保留原始符号"
        svg = line_chart(f"{project_name or '项目'} · 多作业动态泊松比 ν_yx 对比", "轴向压缩应变 (%)", "动态泊松比 ν_yx", series, x_percent=True, note=note,
                         ref_lines=[{"y": 0.0, "label": "ν=0", "color": "#8ea8ca", "dash": "3 4"}])
        return _job_chart_result(svg, note, "应用内实时生成 · lateral_frames.json", 0, sum(len(s["points"]) for s in series))

    if key == "overview_peak_stress":
        items = [(a["job"], a.get("peak_stress_MPa")) for a in analyses if _finite(a.get("peak_stress_MPa"))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个有峰值应力的作业")
        svg = bar_chart(f"{project_name or '项目'} · 峰值名义应力对比", items, "MPa", "#4b8dff", note=f"共 {len(items)} 个作业 · σ_peak=F_peak/A0")
        return _job_chart_result(svg, f"共 {len(items)} 个作业", "应用内实时生成", len(items), len(items))
    if key == "overview_peak_force":
        items = [(a["job"], a.get("peak_force_N")) for a in analyses if _finite(a.get("peak_force_N"))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个有峰值载荷的作业")
        svg = bar_chart(f"{project_name or '项目'} · 峰值压缩载荷对比", items, "N", "#4b8dff", note=f"共 {len(items)} 个作业 · 峰值载荷")
        return _job_chart_result(svg, f"共 {len(items)} 个作业", "应用内实时生成", len(items), len(items))
    if key == "overview_sea_bar":
        items = [(a["job"], _sea_value(a)) for a in analyses if _finite(_sea_value(a))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个有 SEA 指标的作业")
        svg = bar_chart(f"{project_name or '项目'} · 末态比吸能 SEA 对比", items, "J/g", "#36d399", note=f"共 {len(items)} 个作业 · SEA=EA/mass")
        return _job_chart_result(svg, f"共 {len(items)} 个作业", "应用内实时生成", len(items), len(items))
    if key == "overview_energy_bar":
        items = [(a["job"], a.get("final_ea_J")) for a in analyses if _finite(a.get("final_ea_J"))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个有累计吸能的作业")
        svg = bar_chart(f"{project_name or '项目'} · 末态累计吸能 EA 对比", items, "J", "#39d0ff", note=f"共 {len(items)} 个作业 · EA=∫F·dδ")
        return _job_chart_result(svg, f"共 {len(items)} 个作业", "应用内实时生成", len(items), len(items))
    if key == "overview_cfe_bar":
        items = [(a["job"], a["cfe"] * 100.0) for a in analyses if _finite(a.get("cfe"))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个达到平台区（≥30% 应变）的作业")
        svg = bar_chart(f"{project_name or '项目'} · 压溃力效率 CFE 对比", items, "%", "#b18cff", note="CFE=平台区(20–40%应变)平均应力/峰值应力 · 越高越平稳")
        return _job_chart_result(svg, "平台区 20–40% 应变", "应用内实时生成", len(items), len(items))
    if key == "overview_stability_bar":
        items = [(a["job"], a.get("max_ke_ie_after_3pct")) for a in analyses if _finite(a.get("max_ke_ie_after_3pct"))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个有 KE/IE 稳定性数据的作业")
        svg = bar_chart(f"{project_name or '项目'} · 3% 应变后最大 KE/IE 对比", items, "%", "#ff6b7a", note="数值越低越接近准静态；常用参考阈值 5%")
        return _job_chart_result(svg, "3% 应变后最大值", "应用内实时生成", len(items), len(items))
    if key == "overview_poisson_bar":
        items = [(a["job"], a.get("final_nu_yx")) for a in analyses if _finite(a.get("final_nu_yx"))]
        if len(items) < 2:
            raise ChartUnavailable("至少需要 2 个有动态泊松比数据的作业")
        svg = bar_chart(f"{project_name or '项目'} · 末态动态泊松比 ν_yx 对比", items, "", "#60a5fa", note="末帧动态泊松比 ν_yx（保留原始符号约定）")
        return _job_chart_result(svg, "末帧 ν_yx", "应用内实时生成", len(items), len(items))
    if key == "overview_tradeoff":
        pts = []
        for a in analyses:
            sea = _sea_value(a)
            if _finite(a.get("peak_stress_MPa")) and _finite(sea):
                pts.append((a["peak_stress_MPa"], sea, a["job"], CHART_COLORS[len(pts) % len(CHART_COLORS)]))
        if len(pts) < 2:
            raise ChartUnavailable("至少需要 2 个同时具备峰值应力与 SEA 的作业")
        note = f"{len(pts)} 个作业 · 右上角兼顾高比吸能与高承载，虚线为 Pareto 前沿"
        svg = scatter_chart(f"{project_name or '项目'} · SEA—峰值应力权衡图", pts, "峰值名义应力 (MPa)", "末态比吸能 SEA (J/g)", note=note, x_unit="MPa", y_unit="J/g")
        return _job_chart_result(svg, note, "应用内实时生成", len(pts), len(pts))
    raise ChartUnavailable("暂不支持该对比图表")


def summarize_comparison_table(analyses):
    """Compact metrics table for report/README (best-effort)."""
    rows = []
    for a in analyses:
        rows.append({
            "job": a.get("job"), "peak_force_N": a.get("peak_force_N"),
            "peak_stress_MPa": a.get("peak_stress_MPa"),
            "final_ea_J": a.get("final_ea_J"), "sea_J_g": _sea_value(a),
            "max_ke_ie_after_3pct": a.get("max_ke_ie_after_3pct"),
            "final_nu_yx": a.get("final_nu_yx"), "cfe": a.get("cfe"),
            "final_peeq_max": a.get("final_peeq_max"),
            "max_strain_pct": a.get("max_strain_pct"),
        })
    return rows