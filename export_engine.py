# -*- coding: utf-8 -*-
"""Export catalog, per-file preview and selective ZIP builder for JJJieWQD-Cltrl.

Design goals
------------
* Every exportable file is an individually selectable entry (raw project files,
  generated summary tables, generated CSV data, live analysis charts, report).
* Nothing is written to disk for charts: previews and downloads are rendered
  on demand from Abaqus CSV/JSON/STA data inside the app.
* Memory-friendly: no persistent caches of large series; only a tiny context
  cache (max 2 projects, 8 s TTL); preview reads only the head of files; ZIP
  creation streams raw files straight from disk into a temporary archive.
"""
from __future__ import annotations

import base64
import csv
import gc
import html as html_lib
import io
import json
import math
import os
import re
import tempfile
import threading
import time
import zipfile
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

import analysis_charts as ac
import animation_engine as an
try:
    import odb_cloud_engine as odb_cloud
except Exception:  # pragma: no cover - optional real-ODB contour engine
    odb_cloud = None
from analysis_charts import (
    ChartUnavailable, JOB_CHART_DEFS, JOB_CHART_BY_KEY, OVERVIEW_CHART_DEFS,
    OVERVIEW_CHART_BY_KEY, _finite, _f,
)

MAX_SCAN_DEPTH = 3
SKIP_DIRS = {"temp", "tmp", "home", "tool_out", "cpu_bench", "__pycache__", ".git",
             ".agents", "node_modules", "extracted"}  # extracted handled explicitly
JOB_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
TEXT_EXTS = {".sta", ".msg", ".dat", ".log", ".inp", ".json", ".txt", ".py", ".ps1", ".md", ".env"}
JOB_RAW_EXTS = (".sta", ".msg", ".dat", ".log", ".json", ".inp", ".odb")
MEDIA_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
MEDIA_GIF_EXTS = (".gif",)
EXTRACTED_EXTS = (".csv", ".json", ".txt", ".svg", ".png", ".gif", ".jpg", ".jpeg", ".webp")
MEDIA_TOKENS = ("keyframes", "deformation", "contour", "mises", "anim", "field", "ux", "u1", "u2", "u3", "s11", "peeq")
PREVIEW_CODE_BYTES = 48 * 1024
PREVIEW_JSON_BYTES = 512 * 1024
PREVIEW_CSV_ROWS = 80
MAX_RAW_FILES_PER_JOB = 48
MAX_EXTRACTED_FILES_PER_JOB = 30
MAX_MEDIA_FILES_PER_JOB = 16
MAX_RETURNED_TEXT = 24000
SIZE_WARN_BYTES = 128 * 1024 * 1024

_CACHE_LOCK = threading.RLock()
_CTX_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CTX_TTL = 45.0
_CTX_MAX = 2


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def now_text():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def safe_name(name: str) -> str:
    s = re.sub(r'[\\/:*?"<>|]+', "_", str(name or "")).strip(" .")
    return s or "project"


def fmt_size(n):
    if n is None:
        return "—"
    try:
        v = float(n)
    except Exception:
        return "—"
    if v < 0:
        return "—"
    if v < 1024:
        return f"{int(v)} B"
    for unit in ("KB", "MB", "GB", "TB"):
        v /= 1024.0
        if v < 1024 or unit == "TB":
            if v >= 100:
                return f"{v:.0f} {unit}"
            if v >= 10:
                return f"{v:.1f} {unit}"
            return f"{v:.2f} {unit}"
    return "—"


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return Path(path).resolve().relative_to(root.resolve()).as_posix()
    except Exception:
        return ""


def _read_json_small(path: Path, limit=1024 * 1024):
    try:
        if path.stat().st_size > limit:
            return None
        with path.open("r", encoding="utf-8-sig", errors="replace") as fh:
            return json.load(fh)
    except Exception:
        return None


def _csv_bytes(fields, rows):
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    for row in rows:
        w.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in fields})
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def _bool_int(v):
    return 1 if v else 0


# ---------------------------------------------------------------------------
# Project scanning (lightweight, mirrors the monitor's job discovery)
# ---------------------------------------------------------------------------

def _metric_like(name: str) -> bool:
    up = name.upper()
    return "METRICS" in up or "指标" in name


def discover_jobs(root: Path):
    """Find Abaqus jobs (dirs with *.sta/*.inp/*.odb) plus extracted-only jobs."""
    root = Path(root)
    jobs = {}
    metrics_files = []

    def add_dir(d: Path):
        try:
            entries = list(d.iterdir())
        except Exception:
            return
        saw_job_file = False
        for p in entries:
            if not p.is_file():
                continue
            sfx = p.suffix.lower()
            if sfx in {".sta", ".inp", ".odb"}:
                name = p.stem
                if not name or not JOB_NAME_RE.match(name):
                    continue
                saw_job_file = True
                ent = jobs.setdefault(name, {"job": name, "dir": str(d), "files": set()})
                ent["files"].add(sfx)
                if sfx == ".sta":
                    ent["dir"] = str(d)
                elif sfx == ".odb":
                    try:
                        st = p.stat()
                        ent.setdefault("odb_candidates", []).append(
                            (str(p), p.stem == name, int(st.st_size), int(st.st_mtime_ns)))
                    except Exception:
                        pass
            elif sfx == ".csv" and _metric_like(p.name):
                metrics_files.append(p)
        # Extracted-only results directly under <dir>/extracted/<job>/
        ext_root = d / "extracted"
        try:
            if ext_root.is_dir():
                for sub in ext_root.iterdir():
                    if not sub.is_dir():
                        continue
                    name = sub.name
                    if not JOB_NAME_RE.match(name):
                        continue
                    try:
                        has_data = any(c.is_file() and c.suffix.lower() in {".csv", ".json"} for c in sub.iterdir())
                    except Exception:
                        has_data = False
                    if not has_data:
                        continue
                    ent = jobs.setdefault(name, {"job": name, "dir": str(d), "files": set()})
                    ent.setdefault("extracted_only", True)
                    if not ent["files"]:
                        ent["dir"] = str(d)
        except Exception:
            pass
        return saw_job_file

    add_dir(root)
    if not jobs:
        root_parts = len(root.parts)
        for current, dirs, _ in os.walk(root):
            cur = Path(current)
            depth = len(cur.parts) - root_parts
            dirs[:] = [d for d in dirs if d.lower() not in {x.lower() for x in SKIP_DIRS}
                       and "archive" not in d.lower() and "snapshot" not in d.lower()]
            if depth > MAX_SCAN_DEPTH:
                dirs[:] = []
                continue
            if depth > 0:
                add_dir(cur)
    # Pick one real ODB per job: prefer a non-empty exact <job>.odb, then the
    # largest / newest non-empty ODB found for that job.
    for ent in jobs.values():
        cands = ent.pop("odb_candidates", []) or []
        nonempty = [c for c in cands if c[2] > 0]
        pool = nonempty or cands
        if pool:
            exact = [c for c in pool if c[1]]
            best = max(exact or pool, key=lambda c: (c[2], c[3]))
            if best[2] > 0:
                ent["odb"] = best[0]
    out = sorted(jobs.values(), key=lambda j: j["job"].lower())
    # de-dup metrics files
    seen = set()
    mfiles = []
    for p in metrics_files:
        rp = str(p.resolve())
        if rp not in seen:
            seen.add(rp)
            mfiles.append(p)
    return out, mfiles


def read_metrics(metrics_files):
    metrics = {}
    for csv_path in metrics_files:
        try:
            with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    job = (row.get("job") or "").strip()
                    if not job:
                        continue
                    clean = {}
                    for key, value in row.items():
                        num = _f(value)
                        clean[key] = num if num is not None else value
                    clean["_source_csv"] = Path(csv_path).name
                    metrics[job] = clean
        except Exception:
            continue
    return metrics


def discover_queue(root: Path):
    """Best-effort validation queue parser (same script convention as monitor)."""
    script = root / "run_validation_mesh_speed.ps1"
    if not script.exists():
        try:
            cands = [p for p in root.glob("*.ps1") if "validation" in p.name.lower() or "mesh" in p.name.lower()]
            script = cands[0] if cands else script
        except Exception:
            pass
    if not script.exists():
        return []
    cases = []
    try:
        text = script.read_text(encoding="utf-8", errors="replace")
        blocks = re.split(r"\[pscustomobject\]\s*@\{", text)
        for block in blocks[1:]:
            mjob = re.search(r'Job\s*=\s*"([^"]+)"', block)
            if not mjob:
                continue
            def grab(name):
                m = re.search(name + r'\s*=\s*"([^"]*)"', block)
                return m.group(1) if m else ""
            cases.append({"job": mjob.group(1), "speed": grab("Speed"), "seed": grab("Seed"), "dt_scale": grab("DtScale")})
    except Exception:
        pass
    return cases


# ---------------------------------------------------------------------------
# Context (tiny cache) & catalog
# ---------------------------------------------------------------------------

def get_context(project: dict, h0: float | None = None, refresh: bool = False) -> dict:
    key = (str(project.get("id") or ""), str(project.get("path") or ""), str(h0))
    now = time.time()
    if not refresh:
        with _CACHE_LOCK:
            item = _CTX_CACHE.get(key)
            if item and now - item[0] < _CTX_TTL:
                return item[1]
    ctx = _build_context(project, h0)
    with _CACHE_LOCK:
        _CTX_CACHE[key] = (now, ctx)
        _CTX_CACHE.move_to_end(key)
        while len(_CTX_CACHE) > _CTX_MAX:
            _CTX_CACHE.popitem(last=False)
    return ctx


def clear_context_cache():
    with _CACHE_LOCK:
        _CTX_CACHE.clear()
    if odb_cloud is not None:
        try:
            odb_cloud.clear_cache()
        except Exception:
            pass


def _build_context(project: dict, h0=None) -> dict:
    root = Path(project["path"])
    if h0 is None:
        try:
            h0 = float(project.get("height_mm") or 6.1)
        except Exception:
            h0 = 6.1
    h0 = float(h0 or 6.1)
    jobs_info, metrics_files = discover_jobs(root) if root.is_dir() else ([], [])
    metrics = read_metrics(metrics_files)
    queue = discover_queue(root) if root.is_dir() else []
    jobs = []
    for info in jobs_info:
        job = info["job"]
        job_dir = Path(info["dir"])
        metric = metrics.get(job, {})
        try:
            probe = ac.probe_job(job_dir, job, h0, metric, root)
        except Exception as exc:
            probe = {"job": job, "dir": str(job_dir), "main_path": None, "main_kind": "",
                     "caps": set(), "height_mm": h0, "area_mm2": None, "mass_g": None,
                     "sources": {}, "summary": None, "error": repr(exc), "metric": metric}
        jobs.append({
            "job": job, "dir": job_dir, "rel": _rel_posix(job_dir, root), "metric": metric, "probe": probe,
            "odb_path": info.get("odb") or "",
        })
    ctx = {
        "project": project,
        "root": root,
        "h0": h0,
        "project_name": project.get("name") or root.name or "project",
        "jobs": jobs,
        "metrics": metrics,
        "metrics_files": metrics_files,
        "queue": queue,
        "built_at": now_text(),
    }
    return ctx


def _job_entry(ctx, job_name):
    for j in ctx["jobs"]:
        if j["job"] == job_name:
            return j
    return None


def _chart_items_for_job(j):
    p = j["probe"]
    caps = p.get("caps") or set()
    items = []
    for key, title, desc in JOB_CHART_DEFS:
        if key not in caps:
            continue
        items.append({
            "id": f"chart/job/{j['job']}/{key}",
            "group": "charts_job",
            "subgroup": j["job"],
            "kind": "chart_job",
            "label": title,
            "display": f"{j['job']} · {title}",
            "filename": f"{j['job']}_{key}.svg",
            "arcname": f"图表/单作业/{j['job']}/{title}.svg",
            "job": j["job"],
            "chart_key": key,
            "desc": desc,
            "ext": "svg",
            "size": None,
            "generated": True,
            "preview_kind": "svg",
            "badge": "应用实时生成",
        })
    return items


def _overview_candidates(ctx):
    jobs = ctx["jobs"]
    caps_list = [j["probe"].get("caps") or set() for j in jobs]

    def count(pred):
        return sum(1 for c in caps_list if pred(c))

    cand = []
    for key, title, desc in OVERVIEW_CHART_DEFS:
        ok = False
        if key == "overview_stress_strain" or key == "overview_peak_stress":
            ok = count(lambda c: "stress_strain" in c) >= 2
        elif key in ("overview_force_strain", "overview_peak_force"):
            ok = count(lambda c: "force_strain" in c) >= 2
        elif key in ("overview_energy_strain", "overview_energy_bar"):
            ok = count(lambda c: "energy_absorption" in c) >= 2
        elif key in ("overview_sea_strain", "overview_sea_bar"):
            ok = count(lambda c: "sea_strain" in c) >= 2
        elif key in ("overview_poisson", "overview_poisson_bar"):
            ok = count(lambda c: "poisson_global" in c) >= 2
        elif key == "overview_cfe_bar":
            ok = count(lambda c: "stress_strain" in c) >= 2
        elif key == "overview_stability_bar":
            ok = count(lambda c: "stability" in c) >= 2
        elif key == "overview_tradeoff":
            ok = count(lambda c: "stress_strain" in c) >= 2 and count(lambda c: "sea_strain" in c) >= 2
        if ok:
            cand.append((key, title, desc))
    return cand


def _animation_items(ctx):
    """Data-driven curve animations and keyframe sheets (never ODB contours)."""
    items = []
    for j in ctx["jobs"]:
        keys = an.job_anim_keys_for_caps(j["probe"].get("caps") or set())
        for key in keys:
            meta = an.ANIM_BY_KEY[key]
            ext = meta["ext"]
            items.append({
                "id": f"anim/job/{j['job']}/{key}",
                "group": "animations",
                "subgroup": j["job"],
                "kind": "anim_job",
                "anim_key": key,
                "label": meta["title"],
                "display": f"{j['job']} · {meta['title']}",
                "filename": f"{j['job']}_{key}.{ext}",
                "arcname": f"动图与关键帧/{j['job']}/{meta['title']}.{ext}",
                "job": j["job"],
                "desc": meta["desc"],
                "ext": ext,
                "size": None,
                "generated": True,
                "preview_kind": ext,
                "badge": "应用实时生成",
            })
    caps_list = [j["probe"].get("caps") or set() for j in ctx["jobs"]]
    for key in an.overview_anim_keys_for_caps(caps_list):
        meta = an.OVERVIEW_ANIM_BY_KEY[key]
        ext = meta["ext"]
        items.append({
            "id": f"anim/overview/{key}",
            "group": "animations",
            "subgroup": "项目对比",
            "kind": "anim_overview",
            "anim_key": key,
            "label": meta["title"],
            "display": f"项目对比 · {meta['title']}",
            "filename": f"项目对比_{key}.{ext}",
            "arcname": f"动图与关键帧/项目对比/{meta['title']}.{ext}",
            "job": "",
            "desc": meta["desc"],
            "ext": ext,
            "size": None,
            "generated": True,
            "preview_kind": ext,
            "badge": "应用实时生成",
        })
    return items


def _odb_cloud_items(ctx):
    """Real Abaqus/CAE ODB contour GIFs / keyframe sheets (exported on demand).

    Catalog building only checks that the job has a non-empty ODB; Abaqus is
    started exclusively when the user previews or downloads one of these items.
    """
    if odb_cloud is None:
        return []
    cap = odb_cloud.cloud_capability()
    items = []
    for j in ctx["jobs"]:
        odb = j.get("odb_path")
        if not odb:
            continue
        try:
            if not Path(odb).is_file() or Path(odb).stat().st_size <= 0:
                continue
        except Exception:
            continue
        for key, title, ext, desc, _var in odb_cloud.ODB_ANIM_DEFS:
            warning = ""
            if not cap.get("available"):
                warning = "需要本机安装 Abaqus/CAE（可设置环境变量 JJJ_ABAQUS_CMD 指向 abaqus.bat）"
            items.append({
                "id": f"anim/odb/{j['job']}/{key}",
                "group": "odb_cloud",
                "subgroup": j["job"],
                "kind": "anim_odb",
                "odb_key": key,
                "label": title,
                "display": f"{j['job']} · {title}",
                "filename": f"{j['job']}_odb_{key}.{ext}",
                "arcname": f"Abaqus真实云图/{j['job']}/{title}.{ext}",
                "job": j["job"],
                "desc": desc,
                "ext": ext,
                "size": None,
                "generated": True,
                "preview_kind": ext,
                "badge": "Abaqus 真实云图",
                "real_odb": True,
                "warning": warning,
            })
    return items


def _file_item(ctx, path: Path, job: str | None, source_label=""):
    root = ctx["root"]
    try:
        rp = path.resolve()
        rp.relative_to(root.resolve())
        if not rp.is_file():
            return None
    except Exception:
        return None
    rel = rp.relative_to(root.resolve()).as_posix()
    st = None
    try:
        st = rp.stat()
    except Exception:
        pass
    size = st.st_size if st else None
    ext = rp.suffix.lower()
    if ext == ".csv":
        pkind = "table"
    elif ext == ".json":
        pkind = "json"
    elif ext in TEXT_EXTS:
        pkind = "code"
    elif ext in MEDIA_IMAGE_EXTS:
        pkind = "image"
    elif ext in MEDIA_GIF_EXTS:
        pkind = "gif"
    else:
        pkind = "none"
    warn = ""
    if pkind in ("image", "gif") and size and size >= SIZE_WARN_BYTES:
        warn = f"大图/动图 {fmt_size(size)}：浏览器流式加载预览，不经过服务内存缓存；较大时请直接下载查看"
    elif pkind in ("image", "gif"):
        warn = ""
    elif size and size >= SIZE_WARN_BYTES:
        warn = f"大文件 {fmt_size(size)}：下载时从磁盘原样流式传输，不进入内存缓存；不提供网页预览"
    elif pkind == "none":
        warn = "二进制文件：不提供网页预览，可按原文件下载"
    return {
        "id": f"raw/{rel}",
        "group": f"raw:{job}" if job else "raw:project",
        "subgroup": job or "",
        "kind": "raw",
        "label": rp.name,
        "display": f"{job} · {rp.name}" if job else rp.name,
        "filename": rp.name,
        "arcname": f"原始文件/{rel}",
        "job": job or "",
        "relpath": rel,
        "path": str(rp),
        "desc": f"原始文件 · {source_label or _rel_posix(rp.parent, root) or '项目根目录'}",
        "ext": ext.lstrip("."),
        "size": size,
        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S") if st else None,
        "generated": False,
        "preview_kind": pkind,
        "badge": "原始文件",
        "warning": warn,
        "previewable": pkind != "none" and (ext != ".json" or size is None or size <= 4 * 1024 * 1024),
    }


def _collect_raw_items(ctx):
    root = ctx["root"]
    job_groups = []
    project_files = []
    seen_paths = set()
    seen_project = set()
    # Cache directory listings once: many jobs share one directory (e.g. a flat run dir),
    # so scanning it per job with repeated stat calls is needlessly slow.
    dir_cache = {}

    def list_dir(d: Path):
        key = str(d)
        if key in dir_cache:
            return dir_cache[key]
        out = []
        try:
            with os.scandir(d) as it:
                for ent in it:
                    try:
                        st = ent.stat()
                        if ent.is_file():
                            out.append((Path(ent.path), st))
                    except Exception:
                        continue
        except Exception:
            pass
        dir_cache[key] = out
        return out

    def add_raw(bucket, path, job, source_label):
        try:
            rp = path.resolve()
        except Exception:
            return
        if rp in seen_paths:
            return
        item = _file_item(ctx, rp, job, source_label)
        if not item:
            return
        seen_paths.add(rp)
        bucket.append(item)

    for j in ctx["jobs"]:
        job = j["job"]
        job_dir = j["dir"]
        p = j["probe"]
        items = []
        sources = p.get("sources") or {}
        # 1) extracted results first (CSV/JSON produced by post-processing)
        ext_dir = sources.get("extracted_dir")
        if ext_dir:
            try:
                ext_dir = Path(ext_dir)
                if ext_dir.is_dir() and _rel_posix(ext_dir, root):
                    files = sorted((c for c in ext_dir.iterdir() if c.is_file()
                                    and c.suffix.lower() in EXTRACTED_EXTS),
                                   key=lambda c: c.name.lower())
                    for c in files[:MAX_EXTRACTED_FILES_PER_JOB]:
                        add_raw(items, c, job, "提取结果")
            except Exception:
                pass
        # 2) standard Abaqus files beside the INP/ODB (individually selectable)
        core = []
        try:
            for c, _st in list_dir(job_dir):
                low = c.name.lower()
                sfx = c.suffix.lower()
                if not (low.startswith(job.lower() + ".") or low.startswith(job.lower() + "_")):
                    continue
                if sfx in JOB_RAW_EXTS:
                    core.append(c)
                elif sfx == ".csv" and (low.endswith("_curve.csv") or low == job.lower() + ".csv"):
                    core.append(c)
        except Exception:
            pass
        ext_rank = {".sta": 0, ".msg": 1, ".dat": 2, ".log": 3, ".json": 4, ".csv": 5, ".inp": 6, ".odb": 7}
        core.sort(key=lambda c: (ext_rank.get(c.suffix.lower(), 9), c.name.lower()))
        for c in core[:MAX_RAW_FILES_PER_JOB - len(items)]:
            add_raw(items, c, job, "作业文件")
        # 3) existing contour / keyframe / deformation artifacts (PNG / GIF / JPG...)
        media = []
        try:
            for c, _st in list_dir(job_dir):
                low = c.name.lower()
                sfx = c.suffix.lower()
                if sfx not in MEDIA_IMAGE_EXTS and sfx not in MEDIA_GIF_EXTS:
                    continue
                if (low.startswith(job.lower() + "_") or low.startswith(job.lower() + ".")
                        or any(tok in low for tok in MEDIA_TOKENS)):
                    media.append(c)
        except Exception:
            pass
        media.sort(key=lambda c: (0 if c.suffix.lower() in MEDIA_GIF_EXTS else 1, c.name.lower()))
        for c in media[:MAX_MEDIA_FILES_PER_JOB]:
            add_raw(items, c, job, "作业产物")
        if items:
            items.sort(key=lambda it: (it["label"].lower()))
            job_groups.append({
                "id": f"raw:{job}",
                "label": f"原始文件 · {job}",
                "desc": f"{len(items)} 个原始/提取文件，可单独勾选或预览",
                "collapsed_default": True,
                "items": items,
            })
    # project-level metrics / small root files
    for mf in ctx.get("metrics_files") or []:
        try:
            rp = mf.resolve()
            if rp in seen_project:
                continue
            seen_project.add(rp)
            item = _file_item(ctx, rp, None, "项目指标文件")
            if item:
                project_files.append(item)
        except Exception:
            pass
    if project_files:
        job_groups.append({
            "id": "raw:project",
            "label": "原始文件 · 项目级",
            "desc": "项目根目录下的指标表等文件",
            "collapsed_default": True,
            "items": project_files,
        })
    return job_groups


def build_catalog(ctx: dict) -> dict:
    project = ctx["project"]
    project_name = ctx["project_name"]
    root = ctx["root"]
    jobs = ctx["jobs"]
    groups = []
    notes = []

    # --- report & summaries ---
    summary_items = [
        {
            "id": "report/report.html", "group": "summary", "subgroup": "", "kind": "report",
            "label": "汇总报告.html", "display": "项目汇总报告（内嵌图表）",
            "filename": f"{safe_name(project_name)}_汇总报告.html",
            "arcname": "报告/项目汇总报告.html",
            "desc": "应用内实时生成的单文件 HTML 报告：作业指标表 + 项目对比图，可离线打开/打印",
            "ext": "html", "size": None, "generated": True, "preview_kind": "html", "badge": "应用实时生成",
        },
        {
            "id": "summary/jobs_summary.csv", "group": "summary", "subgroup": "", "kind": "generated_csv",
            "label": "作业汇总.csv", "display": "作业汇总表",
            "filename": "作业汇总.csv", "arcname": "汇总/作业汇总.csv",
            "desc": "每个作业的载荷、吸能、稳定性、泊松比等指标汇总（来自指标 CSV 与提取 summary，应用整理）",
            "ext": "csv", "size": None, "generated": True, "preview_kind": "table", "badge": "应用实时生成",
        },
    ]
    if any(j["metric"] for j in jobs):
        summary_items.append({
            "id": "summary/metrics_detail.csv", "group": "summary", "subgroup": "", "kind": "generated_csv",
            "label": "指标明细.csv", "display": "指标明细表",
            "filename": "指标明细.csv", "arcname": "汇总/指标明细.csv",
            "desc": "项目指标 CSV 的原始字段展开表",
            "ext": "csv", "size": None, "generated": True, "preview_kind": "table", "badge": "应用实时生成",
        })
    if ctx.get("queue"):
        summary_items.append({
            "id": "summary/validation_queue.csv", "group": "summary", "subgroup": "", "kind": "generated_csv",
            "label": "验证队列.csv", "display": "验证队列",
            "filename": "验证队列.csv", "arcname": "汇总/验证队列.csv",
            "desc": "验证链脚本中的工况队列",
            "ext": "csv", "size": None, "generated": True, "preview_kind": "table", "badge": "应用实时生成",
        })
    summary_items.append({
        "id": "data/overview.json", "group": "summary", "subgroup": "", "kind": "generated_json",
        "label": "项目数据总览.json", "display": "项目数据总览.json",
        "filename": f"{safe_name(project_name)}_数据总览.json", "arcname": "数据/项目数据总览.json",
        "desc": "结构化只读快照：作业清单、数据源、能力探测、汇总指标（不含大数组）",
        "ext": "json", "size": None, "generated": True, "preview_kind": "json", "badge": "应用实时生成",
    })
    summary_items.append({
        "id": "report/README.txt", "group": "summary", "subgroup": "", "kind": "readme",
        "label": "导出说明.txt", "display": "导出说明.txt",
        "filename": "导出说明.txt", "arcname": "导出说明.txt",
        "desc": "本次导出口径、单位与图表数据源说明",
        "ext": "txt", "size": None, "generated": True, "preview_kind": "text", "badge": "应用实时生成",
    })
    groups.append({
        "id": "summary",
        "label": "报告与汇总（应用实时生成）",
        "desc": "由应用整理/计算，不依赖 Abaqus 直接输出图表；逐项勾选",
        "items": summary_items,
    })

    # --- derived data tables ---
    analysis_items = []
    jobs_with_main = [j for j in jobs if j["probe"].get("main_path")]
    for j in jobs_with_main:
        analysis_items.append({
            "id": f"analysis/{j['job']}/table.csv", "group": "analysis", "subgroup": "",
            "kind": "generated_csv", "label": f"{j['job']}_分析数据.csv",
            "display": f"{j['job']} · 归一化曲线数据表",
            "filename": f"{j['job']}_分析数据.csv",
            "arcname": f"派生数据/{j['job']}_分析数据.csv",
            "job": j["job"],
            "desc": "应用归一化字段：时间、位移、名义应变、顶/底/平均载荷、名义应力、EA、SEA、KE/IE 与能量分量",
            "ext": "csv", "size": None, "generated": True, "preview_kind": "table", "badge": "应用实时计算",
        })
    if len(jobs_with_main) >= 1:
        analysis_items.append({
            "id": "analysis/all_jobs/merged.csv", "group": "analysis", "subgroup": "",
            "kind": "generated_csv", "label": "全部作业_曲线合并.csv",
            "display": "全部作业曲线合并表",
            "filename": "全部作业_曲线合并.csv", "arcname": "派生数据/全部作业_曲线合并.csv",
            "desc": "把所有可解析作业的关键曲线列合并为一个 CSV（带 job 列），便于 Excel/Origin 二次处理",
            "ext": "csv", "size": None, "generated": True, "preview_kind": "table", "badge": "应用实时计算",
        })
    if analysis_items:
        groups.append({
            "id": "analysis",
            "label": "派生数据表（应用实时计算）",
            "desc": "应用从原始 CSV/summary 归一化计算，逐文件可选",
            "items": analysis_items,
        })

    # --- per-job live charts ---
    chart_items = []
    for j in jobs:
        chart_items.extend(_chart_items_for_job(j))
    if chart_items:
        groups.append({
            "id": "charts_job",
            "label": f"单作业分析图表（应用实时生成 · {len(chart_items)} 项）",
            "desc": "应力—应变、载荷—应变、EA、SEA、吸能效率、KE/IE、动态/分层泊松比、PEEQ、层应变等；仅在预览/下载时于内存计算，不落盘",
            "items": chart_items,
        })
    else:
        notes.append("没有作业检测到可绘图的曲线或提取数据；图表目录为空（仍可导出原始文件、汇总表和 STA 求解数据）。")

    # --- overview charts ---
    overview_items = []
    for key, title, desc in _overview_candidates(ctx):
        overview_items.append({
            "id": f"chart/overview/{key}", "group": "charts_overview", "subgroup": "",
            "kind": "chart_overview", "label": title, "display": f"项目对比 · {title}",
            "filename": f"项目对比_{title}.svg", "arcname": f"图表/项目对比/{title}.svg",
            "chart_key": key, "desc": desc, "ext": "svg", "size": None,
            "generated": True, "preview_kind": "svg", "badge": "应用实时生成",
        })
    if overview_items:
        groups.append({
            "id": "charts_overview",
            "label": f"项目对比图表（应用实时生成 · {len(overview_items)} 项）",
            "desc": "多作业对比曲线、峰值应力/载荷、SEA/EA 柱状图、泊松比对比与 SEA—峰值应力权衡图",
            "items": overview_items,
        })

    # --- real Abaqus/CAE ODB contour GIFs / keyframes (temporary on-demand export) ---
    odb_items = _odb_cloud_items(ctx)
    if odb_items:
        groups.append({
            "id": "odb_cloud",
            "label": f"Abaqus 真实云图（ODB 逐帧导出 · {len(odb_items)} 项）",
            "desc": "调用本机 Abaqus/CAE 只读打开 ODB，逐帧导出 S, Mises / U1 / U2 / U 幅值 / PEEQ 真实云图，合成 GIF 与关键帧拼图；仅预览/下载时临时导出，帧文件用完即删，不占本地存储。",
            "items": odb_items,
        })
        if odb_cloud is not None:
            cap = odb_cloud.cloud_capability()
            if not cap.get("available"):
                notes.append(cap.get("message") or "未找到 Abaqus/CAE，Abaqus 真实云图暂不可用。")

    # --- data-curve GIFs / keyframe contact sheets (rendered in memory) ---
    anim_items = _animation_items(ctx)
    if anim_items:
        groups.append({
            "id": "animations",
            "label": f"曲线动图与关键帧（应用实时生成 · {len(anim_items)} 项）",
            "desc": "由已提取曲线数据逐帧生成的 GIF 动图与 PNG 关键帧拼图（动态泊松比、曲线生长、吸能演化、多作业竞速与对比拼图）；属于数据曲线动画，不是云图。真实 Abaqus 云图请到“Abaqus 真实云图”分类。",
            "items": anim_items,
        })

    # --- raw files ---
    raw_groups = _collect_raw_items(ctx)
    groups.extend(raw_groups)

    no_main_jobs = [j["job"] for j in jobs if not j["probe"].get("main_path")]
    if no_main_jobs:
        if len(no_main_jobs) <= 4:
            notes.append("未检测到曲线/提取历史的作业：" + "、".join(no_main_jobs) + "（仅提供原始文件及 STA 稳定性/汇总数据）")
        else:
            notes.append(f"{len(no_main_jobs)} 个作业未检测到曲线/提取历史（仅提供原始文件及 STA 数据），不影响其它作业的逐文件导出")
    if not jobs:
        notes.append("未在该目录发现 Abaqus 作业文件（*.sta / *.inp / *.odb）；可检查目录是否正确或包含子目录（最多扫描 3 层）。")

    total_items = sum(len(g["items"]) for g in groups)
    n_raw = sum(1 for g in groups for it in g["items"] if it["kind"] == "raw")
    n_chart = sum(1 for g in groups for it in g["items"] if it["kind"] in ("chart_job", "chart_overview"))
    n_anim = sum(1 for g in groups for it in g["items"] if it["kind"] in ("anim_job", "anim_overview"))
    n_odb = sum(1 for g in groups for it in g["items"] if it["kind"] == "anim_odb")
    n_generated = sum(1 for g in groups for it in g["items"] if it["generated"])
    return {
        "ok": True,
        "project": {
            "id": project.get("id"), "name": project_name, "path": str(root),
            "height_mm": ctx["h0"], "note": project.get("note", ""),
        },
        "generated_at": now_text(),
        "groups": groups,
        "counts": {
            "total": total_items, "generated": n_generated, "charts": n_chart, "raw": n_raw,
            "animations": n_anim, "real_odb": n_odb,
            "jobs": len(jobs), "jobs_with_curve": len(jobs_with_main),
        },
        "jobs": [
            {
                "job": j["job"], "dir": j["rel"], "main_kind": j["probe"].get("main_kind", ""),
                "main_file": Path(j["probe"]["main_path"]).name if j["probe"].get("main_path") else "",
                "caps": sorted(j["probe"].get("caps") or set()),
                "height_mm": j["probe"].get("height_mm"), "area_mm2": j["probe"].get("area_mm2"),
                "mass_g": j["probe"].get("mass_g"),
                "has_summary": bool(j["probe"].get("summary")),
                "has_odb": bool(j.get("odb_path")),
                "odb_file": Path(j["odb_path"]).name if j.get("odb_path") else "",
            }
            for j in jobs
        ],
        "notes": notes,
        "memory_note": "数据均为只读快照；大文件按需流式读取，图表仅在内存中即时生成。",
    }


def catalog_entry_map(catalog: dict):
    out = {}
    for g in catalog.get("groups") or []:
        for it in g.get("items") or []:
            out[it["id"]] = it
    return out


# ---------------------------------------------------------------------------
# Generated data builders
# ---------------------------------------------------------------------------

def _summary_rows(ctx):
    jobs_lookup = {j["job"]: j for j in ctx["jobs"]}
    rows = []
    q_jobs = {q.get("job") for q in ctx.get("queue") or []}
    for j in ctx["jobs"]:
        job = j["job"]
        p = j["probe"]
        sm = p.get("summary") if isinstance(p.get("summary"), dict) else {}
        m = j["metric"] or {}
        params = sm.get("parameters") if isinstance(sm.get("parameters"), dict) else {}

        def pick(*vals):
            for v in vals:
                if v not in (None, ""):
                    return v
            return ""

        row = {
            "project": ctx["project_name"],
            "job": job,
            "dir": j["rel"],
            "main_kind": p.get("main_kind", ""),
            "main_file": Path(p["main_path"]).name if p.get("main_path") else "",
            "height_mm": pick(p.get("height_mm"), sm.get("nominal_height_mm"), m.get("height_mm")),
            "area_mm2": pick(p.get("area_mm2"), sm.get("nominal_area_mm2"), m.get("nominal_area_mm2")),
            "mass_g": pick(p.get("mass_g"), sm.get("mass_g"), m.get("mass_g")),
            "final_time_s": pick(sm.get("final_time_s")),
            "final_strain_pct": pick(sm.get("final_nominal_strain_pct"), m.get("peak_strain")),
            "final_load_top_N": pick(sm.get("final_load_top_N")),
            "final_load_avg_N": pick(sm.get("final_load_avg_N")),
            "peak_force_N": pick(m.get("peak_force_N"), m.get("peak_force")),
            "force_at_10pct_N": pick(m.get("force_at_10pct_N")),
            "EA_J": pick(m.get("EA_to_10pct_J"), m.get("EA_J")),
            "SEA_J_per_g": pick(m.get("SEA_J_per_g"), sm.get("final_sea_J_per_g")),
            "max_KE_IE_after_3pct": pick(m.get("max_KE_IE_after_3pct"), sm.get("max_ke_ie_pct_after_3")),
            "final_nu_yx": pick(sm.get("final_nu_yx")),
            "final_nu_yz": pick(sm.get("final_nu_yz")),
            "material": pick(params.get("material"), m.get("material")),
            "rho_t_mm3": pick(params.get("rho_t_mm3"), m.get("rho_t_mm3")),
            "in_queue": "yes" if job in q_jobs else "",
            "charts_available": len([k for k, _, _ in JOB_CHART_DEFS if k in (p.get("caps") or set())]),
        }
        rows.append(row)
    return rows


SUMMARY_FIELDS = [
    "project", "job", "dir", "main_kind", "main_file", "height_mm", "area_mm2", "mass_g",
    "final_time_s", "final_strain_pct", "final_load_top_N", "final_load_avg_N",
    "peak_force_N", "force_at_10pct_N", "EA_J", "SEA_J_per_g", "max_KE_IE_after_3pct",
    "final_nu_yx", "final_nu_yz", "material", "rho_t_mm3", "in_queue", "charts_available",
]


def _metrics_rows(ctx):
    keys = []
    for j in ctx["jobs"]:
        for k in (j["metric"] or {}):
            if k not in keys:
                keys.append(k)
    fields = ["project", "job", "dir", "main_kind"] + keys
    rows = []
    for j in ctx["jobs"]:
        m = j["metric"] or {}
        if not m:
            continue
        row = {"project": ctx["project_name"], "job": j["job"], "dir": j["rel"],
               "main_kind": j["probe"].get("main_kind", "")}
        row.update(m)
        rows.append(row)
    return fields, rows


def _queue_rows(ctx):
    fields = ["index", "job", "speed", "seed", "dt_scale", "status", "has_curve", "main_kind", "charts"]
    rows = []
    by_name = {j["job"]: j for j in ctx["jobs"]}
    for idx, q in enumerate(ctx.get("queue") or [], 1):
        j = by_name.get(q.get("job"))
        p = j["probe"] if j else {}
        rows.append({
            "index": idx, "job": q.get("job"), "speed": q.get("speed"), "seed": q.get("seed"),
            "dt_scale": q.get("dt_scale"),
            "status": "curve" if p.get("main_path") else ("sta" if "sta_file" in (p.get("sources") or {}) else ""),
            "has_curve": "yes" if p.get("main_path") else "",
            "main_kind": p.get("main_kind", ""),
            "charts": len([k for k, _, _ in JOB_CHART_DEFS if k in (p.get("caps") or set())]),
        })
    return fields, rows


def _overview_json(ctx):
    root = ctx["root"]
    cat = build_catalog(ctx)
    jobs = []
    for j in ctx["jobs"]:
        p = j["probe"]
        src = p.get("sources") or {}
        jobs.append({
            "job": j["job"], "dir": j["rel"], "main_kind": p.get("main_kind", ""),
            "main_file": Path(p["main_path"]).name if p.get("main_path") else None,
            "height_mm": p.get("height_mm"), "area_mm2": p.get("area_mm2"),
            "area_source": p.get("area_source"), "mass_g": p.get("mass_g"),
            "mass_source": p.get("mass_source"), "caps": sorted(p.get("caps") or set()),
            "summary": p.get("summary"), "metric": j["metric"],
            "sources": {k: (_rel_posix(v, root) if isinstance(v, Path) else None)
                        for k, v in src.items() if k != "extracted_dir"},
            "extracted_dir": _rel_posix(src.get("extracted_dir"), root) if src.get("extracted_dir") else None,
        })
    data = {
        "schema": "fea-console-overview/1",
        "generated_at": now_text(),
        "project": {
            "id": ctx["project"].get("id"), "name": ctx["project_name"],
            "path": str(root), "height_mm": ctx["h0"], "note": ctx["project"].get("note", ""),
        },
        "counts": cat["counts"],
        "jobs": jobs,
        "queue": ctx.get("queue") or [],
        "notes": cat["notes"],
        "export_catalog": [
            {"group": g["label"], "items": [{"id": it["id"], "filename": it["filename"], "label": it["label"]}
                                            for it in g["items"][:400]]}
            for g in cat["groups"]
        ],
    }
    return data


ANALYSIS_FIELDS = [
    "job", "time_s", "disp_mm", "nominal_strain_pct", "force_avg_N", "force_top_N",
    "force_bottom_N", "stress_avg_MPa", "EA_J", "SEA_J_g", "KE_IE_pct",
    "ALLKE_J", "ALLIE_J", "ALLPD_J", "ALLAE_J", "ETOTAL_J", "velocity_mm_s",
]


def _analysis_dict(row):
    return {k: ("" if row.get(k) is None else row.get(k)) for k in ANALYSIS_FIELDS}


def _iter_analysis_rows(a, include_job=True):
    n = len(a.get("strain_pct") or [])
    energy = a.get("energy_J") or {}

    def at(arr, i):
        return arr[i] if arr and i < len(arr) else None

    for i in range(n):
        yield _analysis_dict({
            "job": a.get("job", "") if include_job else "",
            "time_s": at(a.get("time_s"), i),
            "disp_mm": at(a.get("disp_mm"), i),
            "nominal_strain_pct": at(a.get("strain_pct"), i),
            "force_avg_N": at(a.get("force_avg_N"), i),
            "force_top_N": at(a.get("force_top_N"), i),
            "force_bottom_N": at(a.get("force_bottom_N"), i),
            "stress_avg_MPa": at(a.get("stress_avg_MPa"), i),
            "EA_J": at(a.get("ea_J"), i),
            "SEA_J_g": at(a.get("sea_J_g"), i),
            "KE_IE_pct": at(a.get("ke_ie_pct"), i),
            "ALLKE_J": at(energy.get("ALLKE"), i),
            "ALLIE_J": at(energy.get("ALLIE"), i),
            "ALLPD_J": at(energy.get("ALLPD"), i),
            "ALLAE_J": at(energy.get("ALLAE"), i),
            "ETOTAL_J": at(energy.get("ETOTAL"), i),
            "velocity_mm_s": at(a.get("vel_mm_s"), i),
        })


def _analysis_header(include_job=True):
    return ANALYSIS_FIELDS if include_job else [k for k in ANALYSIS_FIELDS if k != "job"]


def _analysis_csv_bytes(ctx, job_name=None):
    fields = _analysis_header(True)
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    targets = [j for j in ctx["jobs"] if (job_name is None or j["job"] == job_name) and j["probe"].get("main_path")]
    for j in targets:
        p = j["probe"]
        try:
            a = ac.load_job_analysis(j["dir"], j["job"], ctx["h0"], j["metric"], ctx["root"], p)
        except Exception:
            continue
        for row in _iter_analysis_rows(a, include_job=True):
            w.writerow(row)
        del a
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def _load_slim(ctx, j):
    """Load one job, keep only compact arrays needed for comparison charts, free the rest."""
    p = j["probe"]
    a = ac.load_job_analysis(j["dir"], j["job"], ctx["h0"], j["metric"], ctx["root"], p)
    lat = a.get("lateral") or []
    lat_slim = []
    if isinstance(lat, list):
        for r in lat:
            if isinstance(r, dict):
                lat_slim.append({k: r.get(k) for k in (
                    "strain_pct", "nu_yx", "nu_yz", "width_x_change_mm", "width_z_change_mm", "eps_x", "eps_z",
                )})
    arrays = [a.get("strain_pct") or [], a.get("stress_avg_MPa") or [], a.get("force_avg_N") or [],
              a.get("ea_J") or [], a.get("sea_J_g") or []]
    n = max((len(x) for x in arrays), default=0)
    max_n = 2400
    if n > max_n:
        step = max(1, n // max_n)
        idx = list(range(0, n, step))
        if idx[-1] != n - 1:
            idx.append(n - 1)
        arrays = [[arr[i] if i < len(arr) else None for i in idx] for arr in arrays]
    out = {
        "job": a.get("job"), "metric": a.get("metric") or {}, "height_mm": a.get("height_mm"),
        "area_mm2": a.get("area_mm2"), "mass_g": a.get("mass_g"),
        "strain_pct": arrays[0], "stress_avg_MPa": arrays[1], "force_avg_N": arrays[2],
        "ea_J": arrays[3], "sea_J_g": arrays[4],
        "lateral": lat_slim, "row_count": a.get("row_count", 0),
    }
    for k in ("peak_force_N", "peak_force_strain_pct", "peak_stress_MPa", "peak_stress_strain_pct",
              "final_ea_J", "final_sea_J_g", "max_ke_ie_after_3pct", "final_nu_yx", "final_nu_yz",
              "cfe", "max_strain_pct", "final_peeq_max", "densification_strain_pct"):
        out[k] = a.get(k)
    return out


def _load_slim_analyses(ctx):
    slims = []
    for j in ctx["jobs"]:
        if not j["probe"].get("main_path"):
            continue
        try:
            slims.append(_load_slim(ctx, j))
        except Exception:
            continue
    gc.collect()
    return slims


def _preview_metrics_for_report(slims):
    rows = ac.summarize_comparison_table(slims)
    return rows


def _fmt_metric(v, digits=3):
    if v is None or v == "":
        return "—"
    if isinstance(v, (int, float)) and math.isfinite(v):
        av = abs(v)
        if av >= 1000:
            return f"{v:,.1f}"
        if av >= 1:
            return f"{v:.{digits}f}".rstrip("0").rstrip(".")
        return f"{v:.{max(digits, 4)}f}".rstrip("0").rstrip(".")
    return str(v)


def _build_report(ctx, slims=None):
    """Single-file HTML summary report: indicator table + all supported overview charts."""
    project_name = ctx["project_name"]
    esc = html_lib.escape
    if slims is None:
        slims = _load_slim_analyses(ctx)
    supported = ac.supported_overview_charts(slims)
    charts = []
    for key, title, desc in OVERVIEW_CHART_DEFS:
        if not supported.get(key):
            continue
        try:
            r = ac.build_overview_chart(slims, key, project_name)
            charts.append((title, r.get("note", ""), r["svg"]))
        except Exception:
            continue
    summary_rows = _summary_rows(ctx)
    h = []
    h.append("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>")
    h.append(f"<title>{esc(project_name)} · Abaqus 汇总报告</title>")
    h.append("""<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#071120;color:#e8f1ff;font-family:"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.5}
.wrap{max-width:1180px;margin:0 auto;padding:28px 26px 60px}
h1{margin:0 0 6px;font-size:24px}
.sub{color:#8ea8ca;font-size:13px;margin-bottom:22px}
h2{margin:28px 0 12px;font-size:17px;border-left:4px solid #3b8cff;padding-left:10px}
table{width:100%;border-collapse:collapse;font-size:12px;background:#0b1a2f;border-radius:10px;overflow:hidden}
th,td{padding:8px 9px;border-bottom:1px solid #162a46;text-align:left;vertical-align:top}
th{background:#0e2340;color:#9dc0ea;font-weight:600;white-space:nowrap}
tr:hover td{background:#0e213a}
.chart{background:#071120;border:1px solid #17304f;border-radius:12px;padding:10px;margin:14px 0}
.chart svg{width:100%;height:auto;display:block}
.note{color:#86a3c8;font-size:12px;margin:6px 2px}
.card{background:#0b1a2f;border:1px solid #17304f;border-radius:12px;padding:14px 16px;margin:12px 0}
code{color:#9fd0ff}
@media print{body{background:#fff;color:#111}.wrap{max-width:none;padding:0}table{background:#fff;font-size:10px}th{background:#eee;color:#111}td,th{border:1px solid #bbb}.chart{border:1px solid #ccc;page-break-inside:avoid}h2{color:#111}}
</style></head><body><div class='wrap'>""")
    h.append(f"<h1>{esc(project_name)} · Abaqus 仿真汇总报告</h1>")
    h.append(f"<div class='sub'>项目路径：{esc(str(ctx['root']))} · H0={_fmt_metric(ctx['h0'])} mm · 生成时间：{now_text()} · 数据为只读快照，图表由应用根据曲线/提取数据实时计算生成</div>")
    h.append("<div class='card'>本报告只汇总当前项目中可由应用直接解析的数据。未检测到曲线/提取历史的作业不会生成虚构曲线；"
             "逐文件图表与原始数据请在桌面端“一键导出”窗口中勾选预览后再下载。</div>")

    h.append("<h2>一、作业指标汇总</h2>")
    if summary_rows:
        cols = [
            ("job", "作业"), ("main_kind", "数据源"), ("height_mm", "H0/mm"), ("area_mm2", "A0/mm²"),
            ("mass_g", "质量/g"), ("final_strain_pct", "末态应变/%"), ("peak_force_N", "峰值载荷/N"),
            ("SEA_J_per_g", "SEA/(J/g)"), ("max_KE_IE_after_3pct", "3%后KE/IE/%"),
            ("final_nu_yx", "末态ν_yx"), ("final_nu_yz", "末态ν_yz"), ("charts_available", "可生成图表"),
        ]
        h.append("<table><thead><tr>" + "".join(f"<th>{esc(lbl)}</th>" for _, lbl in cols) + "</tr></thead><tbody>")
        for r in summary_rows:
            h.append("<tr>" + "".join(f"<td>{esc(_fmt_metric(r.get(k)))}</td>" for k, _ in cols) + "</tr>")
        h.append("</tbody></table>")
    else:
        h.append("<div class='note'>未发现作业。</div>")

    h.append("<h2>二、项目对比图表（由应用实时生成）</h2>")
    if charts:
        for title, note, svg in charts:
            h.append(f"<div class='chart'><div class='note'>{esc(title)}{(' · ' + esc(note)) if note else ''}</div>{svg}</div>")
    else:
        h.append("<div class='note'>当前项目尚不足两个作业提供同类对比数据（或缺少所需曲线/质量/面积），因此未生成项目对比图。</div>")

    h.append("<h2>三、逐作业派生指标（实时解析曲线/提取结果）</h2>")
    if slims:
        cols2 = [
            ("job", "作业"), ("peak_force_N", "峰值载荷/N"), ("peak_stress_MPa", "峰值名义应力/MPa"),
            ("final_ea_J", "累计吸能EA/J"), ("sea_J_g", "SEA/(J/g)"), ("max_ke_ie_after_3pct", "3%后最大KE/IE/%"),
            ("final_nu_yx", "末态ν_yx"), ("final_nu_yz", "末态ν_yz"), ("cfe", "CFE"),
        ]
        h.append("<table><thead><tr>" + "".join(f"<th>{esc(lbl)}</th>" for _, lbl in cols2) + "</tr></thead><tbody>")
        for r in _preview_metrics_for_report(slims):
            h.append("<tr>" + "".join(f"<td>{esc(_fmt_metric(r.get(k)))}</td>" for k, _ in cols2) + "</tr>")
        h.append("</tbody></table>")
    else:
        h.append("<div class='note'>没有作业具备可解析的力—位移/能量曲线数据；原始 STA 进度仍可在控制台查看。</div>")
    h.append("</div></body></html>")
    return "\n".join(str(x) for x in h)


def _build_readme(ctx):
    root = ctx["root"]
    lines = [
        "JJJieWQD-Cltrl 数据导出说明",
        "===========================",
        f"项目：{ctx['project_name']}",
        f"路径：{root}",
        f"生成时间：{now_text()}",
        f"默认 H0：{ctx['h0']} mm",
        "",
        "口径说明：",
        "1. 本应用只读扫描项目文件，不会修改、删除或提交 Abaqus 作业。",
        "2. 应力—应变、载荷—应变、EA、SEA、吸能效率、KE/IE、动态/分层泊松比、PEEQ 等图表，",
        "   均在本应用内由 CSV/JSON/STA 数据实时计算并在内存中生成 SVG，不依赖 Abaqus 直接输出图表文件。",
        "3. 未检测到曲线/提取历史的作业不会生成曲线；仅提供原始文件与 STA 求解数据。",
        "4. 名义应力 = 等效压缩载荷 / 初始截面积 A0；应变优先取提取 CSV 的名义应变，否则按位移/H0 计算。",
        "5. 累计吸能 EA = ∫F·dδ（N·mm→J）；SEA = EA / 试件质量（J/g，质量缺失时不生成 SEA）。",
        "6. 动态泊松比保留原始符号约定；分层泊松比已剔除 <1% 初始段和 |ν|>5 的增量噪声。",
        "7. 压缩载荷以压板/试件受载绝对值显示；顶底板一致性图用于核查两端反力差异。",
        "",
        "本次目录中的文件均为当前快照，可单独勾选、单独预览、单独下载，无需一次性打包全部内容。",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Chart building / preview / download
# ---------------------------------------------------------------------------

def _build_chart_svg(ctx, entry):
    kind = entry.get("kind")
    if kind == "chart_job":
        j = _job_entry(ctx, entry.get("job"))
        if not j:
            raise ChartUnavailable("已找不到该作业（项目文件可能已变更）")
        p = j["probe"]
        if entry["chart_key"] not in (p.get("caps") or set()):
            raise ChartUnavailable("当前作业不支持该图表或数据文件已不存在")
        a = ac.load_job_analysis(j["dir"], j["job"], ctx["h0"], j["metric"], ctx["root"], p)
        try:
            r = ac.build_job_chart(a, entry["chart_key"])
        finally:
            del a
        return r
    if kind == "chart_overview":
        slims = _load_slim_analyses(ctx)
        return ac.build_overview_chart(slims, entry["chart_key"], ctx["project_name"])
    raise ChartUnavailable("未知图表类型")


def _build_animation(ctx, entry):
    kind = entry.get("kind")
    if kind == "anim_odb":
        j = _job_entry(ctx, entry.get("job"))
        if not j:
            raise ChartUnavailable("已找不到该作业（项目文件可能已变更）")
        odb = j.get("odb_path")
        if not odb:
            raise ChartUnavailable("该作业没有可用的 ODB 文件，无法导出真实云图")
        if odb_cloud is None:
            raise ChartUnavailable("应用缺少 odb_cloud_engine 模块，无法导出 Abaqus 真实云图")
        try:
            return odb_cloud.build_odb_animation(odb, entry.get("odb_key"), j["job"])
        except odb_cloud.OdbCloudError as exc:
            raise ChartUnavailable(str(exc))
    if kind == "anim_job":
        j = _job_entry(ctx, entry.get("job"))
        if not j:
            raise ChartUnavailable("已找不到该作业（项目文件可能已变更）")
        a = ac.load_job_analysis(j["dir"], j["job"], ctx["h0"], j["metric"], ctx["root"], j["probe"])
        try:
            return an.build_job_animation(a, entry["anim_key"])
        finally:
            del a
    if kind == "anim_overview":
        slims = _load_slim_analyses(ctx)
        return an.build_overview_animation(slims, entry["anim_key"], ctx["project_name"])
    raise ChartUnavailable("未知动画类型")


def _generate_small_bytes(ctx, entry):
    eid = entry["id"]
    if eid == "report/report.html":
        return _build_report(ctx).encode("utf-8")
    if eid == "report/README.txt":
        return _build_readme(ctx).encode("utf-8")
    if eid == "summary/jobs_summary.csv":
        return _csv_bytes(SUMMARY_FIELDS, _summary_rows(ctx))
    if eid == "summary/metrics_detail.csv":
        fields, rows = _metrics_rows(ctx)
        return _csv_bytes(fields, rows)
    if eid == "summary/validation_queue.csv":
        fields, rows = _queue_rows(ctx)
        return _csv_bytes(fields, rows)
    if eid == "data/overview.json":
        return json.dumps(_overview_json(ctx), ensure_ascii=False, indent=2, default=str).encode("utf-8")
    raise KeyError(eid)


def render_download(ctx, entry):
    """Return (bytes, content_type, filename) for a generated entry."""
    kind = entry["kind"]
    if kind in ("chart_job", "chart_overview"):
        try:
            r = _build_chart_svg(ctx, entry)
        except ChartUnavailable as exc:
            raise ValueError(str(exc))
        svg = r["svg"]
        return svg.encode("utf-8"), "image/svg+xml; charset=utf-8", entry["filename"]
    if kind in ("anim_job", "anim_overview", "anim_odb"):
        try:
            r = _build_animation(ctx, entry)
        except ChartUnavailable as exc:
            raise ValueError(str(exc))
        return r["data"], r["mime"], entry["filename"]
    if kind == "generated_csv":
        eid = entry["id"]
        if eid.startswith("analysis/") and eid.endswith("/table.csv"):
            data = _analysis_csv_bytes(ctx, entry.get("job"))
        elif eid == "analysis/all_jobs/merged.csv":
            data = _analysis_csv_bytes(ctx, None)
        else:
            data = _generate_small_bytes(ctx, entry)
        return data, "text/csv; charset=utf-8", entry["filename"]
    if kind == "generated_json":
        data = _generate_small_bytes(ctx, entry)
        return data, "application/json; charset=utf-8", entry["filename"]
    if kind == "report":
        data = _generate_small_bytes(ctx, entry)
        return data, "text/html; charset=utf-8", entry["filename"]
    if kind == "readme":
        data = _generate_small_bytes(ctx, entry)
        return data, "text/plain; charset=utf-8", entry["filename"]
    raise ValueError("该条目不是应用生成文件")


def _preview_table_from_csv_bytes(data: bytes, max_rows=PREVIEW_CSV_ROWS):
    text = data.decode("utf-8-sig", errors="replace")
    rd = csv.reader(io.StringIO(text))
    rows = []
    header = None
    for i, row in enumerate(rd):
        if i == 0:
            header = row
            continue
        if len(rows) >= max_rows:
            return {"columns": header or [], "rows": rows, "truncated": True}
        rows.append(row)
    return {"columns": header or [], "rows": rows, "truncated": False}


def _preview_raw_csv(path: Path, max_rows=PREVIEW_CSV_ROWS):
    header = None
    rows = []
    truncated = False
    try:
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            rd = csv.reader(fh)
            for i, row in enumerate(rd):
                if i == 0:
                    header = row
                    continue
                if not row:
                    continue
                if len(rows) >= max_rows:
                    truncated = True
                    break
                rows.append(row)
    except Exception as exc:
        return {"type": "meta", "message": f"CSV 读取失败：{exc}"}
    return {"type": "table", "columns": header or [], "rows": rows, "truncated": truncated,
            "note": f"仅预览前 {len(rows)} 行，完整内容请下载文件" + ("（表格较长，已截断）" if truncated else "")}


def _read_head(path: Path, nbytes: int):
    try:
        with path.open("rb") as fh:
            data = fh.read(nbytes + 1)
        truncated = len(data) > nbytes
        text = data[:nbytes].decode("utf-8", errors="replace")
        return text, truncated
    except Exception as exc:
        return f"读取失败：{exc}", False


def _preview_raw(entry):
    path = Path(entry["path"])
    if not path.is_file():
        raise FileNotFoundError("原始文件已不存在：" + entry["label"])
    ext = path.suffix.lower()
    size = path.stat().st_size
    filename = path.name
    if ext == ".csv":
        r = _preview_raw_csv(path)
        r.update({"filename": filename, "size": size})
        return r
    if ext == ".json":
        if size <= PREVIEW_JSON_BYTES:
            data = _read_json_small(path, PREVIEW_JSON_BYTES)
            if data is not None:
                text = json.dumps(data, ensure_ascii=False, indent=2)
                truncated = len(text) > MAX_RETURNED_TEXT
                return {"type": "json", "text": text[:MAX_RETURNED_TEXT],
                        "truncated": truncated, "filename": filename, "size": size,
                        "note": "JSON 仅展示前部分内容" if truncated else ""}
        text, truncated = _read_head(path, PREVIEW_CODE_BYTES)
        return {"type": "code", "text": text[:MAX_RETURNED_TEXT], "truncated": True,
                "filename": filename, "size": size, "note": f"JSON 文件较大（{fmt_size(size)}），仅预览开头片段"}
    if ext in MEDIA_IMAGE_EXTS or ext in MEDIA_GIF_EXTS:
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".bmp": "image/bmp", ".gif": "image/gif"}.get(ext, "application/octet-stream")
        note = ("原始动图/GIF：浏览器直接循环播放，按原文件流式加载，不整体读入服务内存。" if ext == ".gif"
                else "原始图像产物：按原文件流式加载预览，不整体读入服务内存。")
        return {"type": "media", "mime": mime, "filename": filename, "size": size, "note": note}
    if ext in TEXT_EXTS:
        text, truncated = _read_head(path, PREVIEW_CODE_BYTES)
        return {"type": "code", "text": text[:MAX_RETURNED_TEXT], "truncated": truncated or len(text) > MAX_RETURNED_TEXT,
                "filename": filename, "size": size,
                "note": f"仅预览文件开头 {min(len(text), MAX_RETURNED_TEXT)} 字符；完整文件请下载"}
    return {"type": "meta", "filename": filename, "size": size,
            "message": "二进制或大文件不提供网页预览；可点击“仅下载此文件”按原文件保存到本机。"}


def _preview_generated_table(ctx, entry):
    eid = entry["id"]
    if eid == "summary/jobs_summary.csv":
        data = _csv_bytes(SUMMARY_FIELDS, _summary_rows(ctx))
        r = _preview_table_from_csv_bytes(data)
        r["note"] = f"共 {len(ctx['jobs'])} 个作业 · 仅预览前 {len(r['rows'])} 行"
        return r
    if eid == "summary/metrics_detail.csv":
        data = _generate_small_bytes(ctx, entry)
        return _preview_table_from_csv_bytes(data)
    if eid == "summary/validation_queue.csv":
        data = _generate_small_bytes(ctx, entry)
        return _preview_table_from_csv_bytes(data)
    if eid.startswith("analysis/") and eid.endswith("/table.csv"):
        j = _job_entry(ctx, entry.get("job"))
        if not j:
            raise FileNotFoundError("作业不存在")
        a = ac.load_job_analysis(j["dir"], j["job"], ctx["h0"], j["metric"], ctx["root"], j["probe"])
        rows = []
        for i, row in enumerate(_iter_analysis_rows(a, include_job=True)):
            if i >= PREVIEW_CSV_ROWS:
                break
            rows.append(row)
        total = len(a.get("strain_pct") or [])
        del a
        cols = _analysis_header(True)
        return {"columns": cols, "rows": [[row.get(c) for c in cols] for row in rows],
                "truncated": total > len(rows),
                "note": f"共 {total} 行 · 仅预览前 {len(rows)} 行；完整数据请下载 CSV"}
    if eid == "analysis/all_jobs/merged.csv":
        cols = _analysis_header(True)
        rows = []
        truncated = False
        for j in ctx["jobs"]:
            if not j["probe"].get("main_path"):
                continue
            if len(rows) >= PREVIEW_CSV_ROWS:
                truncated = True
                break
            a = ac.load_job_analysis(j["dir"], j["job"], ctx["h0"], j["metric"], ctx["root"], j["probe"])
            for row in _iter_analysis_rows(a, include_job=True):
                if len(rows) >= PREVIEW_CSV_ROWS:
                    truncated = True
                    break
                rows.append([row.get(c) for c in cols])
            del a
            if truncated:
                break
        return {"columns": cols, "rows": rows, "truncated": True,
                "note": f"仅预览前 {len(rows)} 行（所有有曲线作业合并）；完整内容请下载"}
    raise ValueError("未知表格条目")


def preview_entry(ctx: dict, entry: dict) -> dict:
    kind = entry["kind"]
    base = {"ok": True, "id": entry["id"], "filename": entry["filename"], "kind": kind,
            "generated": bool(entry.get("generated")), "label": entry.get("label", entry["filename"]),
            "display": entry.get("display", entry["filename"]), "desc": entry.get("desc", ""),
            "badge": entry.get("badge", ""), "size": entry.get("size")}

    if kind == "raw":
        r = _preview_raw(entry)
        base.update(r)
        base["type"] = r.pop("type", "meta")
        return base
    if kind in ("chart_job", "chart_overview"):
        try:
            r = _build_chart_svg(ctx, entry)
        except ChartUnavailable as exc:
            raise ValueError(str(exc))
        base.update({
            "type": "svg", "svg": r["svg"], "note": r.get("note", ""),
            "source": r.get("source", ""), "points": r.get("points"),
            "live_badge": "应用内实时生成 · 预览不落盘 · 点击下载才保存",
        })
        return base
    if kind in ("anim_job", "anim_overview", "anim_odb"):
        try:
            r = _build_animation(ctx, entry)
        except ChartUnavailable as exc:
            raise ValueError(str(exc))
        data = r["data"]
        mime = r["mime"]
        kind_txt = "动图" if mime == "image/gif" else "关键帧拼图"
        dur_txt = f"{r['frames']} 帧 · 约 {r.get('duration_ms', 0) / 1000.0:.1f} 秒循环" if mime == "image/gif" else "静态 PNG"
        is_real = kind == "anim_odb" or bool(r.get("real_odb"))
        live_badge = (
            f"Abaqus/CAE 真实云图（ODB 只读逐帧导出）· {kind_txt} · {dur_txt} · 临时帧已自动清理 · 预览不落盘 · 点击下载才保存 {entry['filename']}"
            if is_real else
            f"应用内实时生成{kind_txt} · {dur_txt} · 预览不落盘 · 点击下载才保存 {entry['filename']}"
        )
        base.update({
            "type": "image",
            "data_url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii"),
            "mime": mime, "width": r.get("width"), "height": r.get("height"),
            "frames": r.get("frames"), "duration_ms": r.get("duration_ms", 0),
            "generated_bytes": len(data), "note": r.get("note", ""), "source": r.get("source", ""),
            "real_odb": is_real,
            "live_badge": live_badge,
        })
        return base
    if kind == "generated_csv":
        r = _preview_generated_table(ctx, entry)
        base.update(r)
        base["type"] = "table"
        base.setdefault("note", f"仅预览前 {len(r.get('rows') or [])} 行；完整内容请下载 CSV")
        return base
    if kind == "generated_json":
        data = _generate_small_bytes(ctx, entry)
        text = data.decode("utf-8")
        truncated = len(text) > MAX_RETURNED_TEXT
        base.update({"type": "json", "text": text[:MAX_RETURNED_TEXT], "truncated": truncated})
        return base
    if kind == "report":
        html = _build_report(ctx)
        base.update({"type": "html", "html": html, "note": "应用内实时生成的离线汇总报告（同一份内容用于下载）"})
        return base
    if kind == "readme":
        text = _build_readme(ctx)
        base.update({"type": "text", "text": text})
        return base
    raise ValueError("不支持的预览类型")


def build_zip(ctx: dict, entries: list):
    """Create a temporary ZIP containing only the selected entries.

    Returns (zip_path, download_name). Raw files are streamed by zipfile.write
    (never loaded fully into RAM). Caller must delete zip_path after sending.
    """
    project_name = safe_name(ctx["project_name"])
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    zip_name = f"{project_name}_所选导出_{stamp}.zip"
    fd, tmp = tempfile.mkstemp(prefix="fea_export_", suffix=".zip")
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, allowZip64=True, compresslevel=6) as zf:
            used = set()
            for entry in entries:
                arc = entry.get("arcname") or entry.get("filename") or entry["id"]
                arc = arc.replace("\\", "/").lstrip("/")
                base_arc = arc
                n = 1
                while arc in used:
                    stem, dot, ext = base_arc.rpartition(".")
                    arc = f"{stem}_{n}.{ext}" if dot else f"{base_arc}_{n}"
                    n += 1
                used.add(arc)
                kind = entry["kind"]
                if kind == "raw":
                    p = Path(entry["path"])
                    if not p.is_file():
                        raise FileNotFoundError("原始文件已不存在：" + entry["filename"])
                    zf.write(p, arc)
                else:
                    data, _, _ = render_download(ctx, entry)
                    zf.writestr(arc, data)
        return tmp, zip_name
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise


def select_entries(ctx: dict, file_ids: list):
    """Resolve requested IDs against a freshly built catalog (prevents path injection)."""
    cat = build_catalog(ctx)
    by_id = catalog_entry_map(cat)
    ids = []
    seen = set()
    for raw_id in file_ids or []:
        s = str(raw_id).strip()
        if s and s not in seen:
            seen.add(s)
            ids.append(s)
    if not ids:
        raise ValueError("请至少勾选一个文件")
    missing = [x for x in ids if x not in by_id]
    if missing:
        raise ValueError("以下文件已不存在或未被识别：" + "、".join(missing[:5]))
    return [by_id[x] for x in ids]