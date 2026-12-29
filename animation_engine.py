# -*- coding: utf-8 -*-
"""On-demand animated GIF / keyframe contact-sheet engine for JJJieWQD-Cltrl.

Everything is rendered frame by frame in memory with Pillow and compressed to
GIF/PNG bytes in a BytesIO stream.  Nothing is written to the project folder;
files are only saved when the user explicitly downloads an entry.

Data-driven curve animations (never fabricated FE contour plots):
  * growing stress-strain / EA curves with live read-out and peak marker;
  * dynamic Poisson's-ratio curve with synchronised read-out;
  * energy partition stacked bar;
  * keyframe contact sheets (curve snapshots);
  * project-level bar-chart races (stress / SEA) and multi-job curve sweep.

Real Abaqus ODB contour animations (S, Mises / U1 / U2 / U magnitude / PEEQ)
are exported by :mod:`odb_cloud_engine` through Abaqus/CAE, not here.
Pillow is imported lazily so the rest of the app works without it.
"""
from __future__ import annotations

import io
import math
from functools import lru_cache

JOB_ANIM_DEFS = [
    ("poisson_anim", "动态泊松比演化动图", "gif",
     "曲线生长与应变读数同步播放，实时读出 ν_yx、ν_yz 随名义应变的变化，适合检查负泊松比效应出现的位置。",
     ("poisson_global",)),
    ("curve_trace", "应力—应变生长动图", "gif",
     "名义应力—名义应变曲线随加载逐点生长，带当前点读数、峰值/平台标记，适合直接放进汇报或答辩动画。",
     ("stress_strain",)),
    ("energy_flow", "吸能累积与能量分配动图", "gif",
     "EA–应变累积曲线扫描，同时显示内能、动能、塑性耗散等能量分量的动态堆叠占比。",
     ("energy_absorption",)),
    ("keyframes_curve", "应力—应变曲线关键帧拼图", "png",
     "8 个加载阶段的曲线快照拼图（PNG），一眼看出峰值、软化与平台段的发展。",
     ("stress_strain",)),
]

OVERVIEW_ANIM_DEFS = [
    ("overview_stress_race", "峰值应力竞速动图", "gif",
     "在同一应变轴上让各作业的名义应力条形随时间增长并自动排序，快速比较刚度与峰值应力水平。",
     "stress_strain"),
    ("overview_sea_race", "SEA 吸能竞速动图", "gif",
     "各作业 SEA(ε) 条形随应变增长并实时换位，对比不同速度/构型的比吸能累积速度。",
     "sea_strain"),
    ("overview_trace", "多作业曲线同步扫描动图", "gif",
     "多作业名义应力—应变曲线同步生长扫描，头点实时标记当前应变位置与数值。",
     "stress_strain"),
    ("overview_keyframes", "多作业曲线关键帧拼图", "png",
     "4 个加载阶段的多作业对比曲线快照拼成 2×2 总览图（PNG），适合直接放进组会 PPT。",
     "stress_strain"),
]

ANIM_BY_KEY = {k: {"key": k, "title": t, "ext": e, "desc": d, "caps": c} for k, t, e, d, c in JOB_ANIM_DEFS}
OVERVIEW_ANIM_BY_KEY = {k: {"key": k, "title": t, "ext": e, "desc": d, "cap": c} for k, t, e, d, c in OVERVIEW_ANIM_DEFS}

# palette -------------------------------------------------------------------
BG = (10, 18, 31)
PANEL = (15, 27, 45)
PANEL2 = (20, 35, 57)
BORDER = (36, 56, 84)
GRID = (31, 48, 72)
TEXT = (231, 239, 250)
MUTED = (145, 166, 197)
BLUE = (75, 141, 255)
ORANGE = (255, 184, 77)
GREEN = (54, 211, 153)
PURPLE = (177, 140, 255)
RED = (255, 107, 122)
CYAN = (57, 208, 255)
PINK = (244, 114, 182)
YELLOW = (250, 204, 21)
TEAL = (45, 212, 191)
SERIES_COLORS = [
    (75, 141, 255), (255, 184, 77), (54, 211, 153), (177, 140, 255), (255, 107, 122),
    (57, 208, 255), (244, 114, 182), (163, 230, 53), (251, 146, 60), (96, 165, 250),
]
COLORMAP = [
    (36, 73, 160), (48, 121, 221), (47, 181, 231), (74, 222, 190),
    (126, 231, 122), (222, 233, 78), (255, 196, 61), (255, 137, 56), (235, 74, 69),
]


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _finite(v):
    try:
        return v is not None and isinstance(v, (int, float)) and math.isfinite(v)
    except Exception:
        return False


def _clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def _lerp(a, b, t):
    return a + (b - a) * t


def _mix(c1, c2, t):
    t = _clamp(t, 0.0, 1.0)
    return tuple(int(round(_lerp(c1[i], c2[i], t))) for i in range(3))


def _cmap(t):
    t = _clamp(t, 0.0, 1.0)
    x = t * (len(COLORMAP) - 1)
    i = min(int(x), len(COLORMAP) - 2)
    return _mix(COLORMAP[i], COLORMAP[i + 1], x - i)


def _diverging(t):
    """Map t in [-1, 1] to blue -> pale -> red."""
    t = _clamp(t, -1.0, 1.0)
    if t < 0:
        return _mix((207, 224, 245), (60, 104, 235), -t)
    return _mix((207, 224, 245), (239, 72, 84), t)


def _font(size, bold=False):
    return _load_font(int(size), bool(bold))


@lru_cache(maxsize=48)
def _load_font(size, bold):
    from PIL import ImageFont
    names = (
        ["C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/msyh.ttc"]
        if bold else
        ["C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/msyhbd.ttc"]
    )
    names += [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "DejaVuSans.ttf",
    ]
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def _text(d, xy, s, size=12, fill=TEXT, bold=False, anchor="la"):
    d.text(xy, str(s), font=_font(size, bold), fill=fill, anchor=anchor)


def _text_w(s, size=12, bold=False):
    try:
        return _font(size, bold).getlength(str(s))
    except Exception:
        return len(str(s)) * size * 0.6


def _fit_text(s, max_w, size=12, bold=False):
    s = str(s)
    if _text_w(s, size, bold) <= max_w:
        return s
    while len(s) > 1 and _text_w(s + "…", size, bold) > max_w:
        s = s[:-1]
    return s + "…"


def _clean_xy(xs, ys, limit=320):
    pts = []
    n = min(len(xs or []), len(ys or []))
    for i in range(n):
        x, y = xs[i], ys[i]
        if _finite(x) and _finite(y):
            pts.append((float(x), float(y)))
    pts.sort(key=lambda p: p[0])
    # merge duplicate x (keep last)
    dedup = []
    for p in pts:
        if dedup and abs(p[0] - dedup[-1][0]) < 1e-12:
            dedup[-1] = p
        else:
            dedup.append(p)
    if len(dedup) > limit:
        step = (len(dedup) - 1) / float(limit - 1)
        dedup = [dedup[int(round(i * step))] for i in range(limit)]
    return dedup


def _interp(points, x):
    if not points:
        return None
    if x <= points[0][0]:
        return points[0][1]
    if x >= points[-1][0]:
        return points[-1][1]
    lo, hi = 0, len(points) - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if points[mid][0] <= x:
            lo = mid
        else:
            hi = mid
    x0, y0 = points[lo]
    x1, y1 = points[hi]
    if x1 <= x0:
        return y1
    return y0 + (y1 - y0) * (x - x0) / (x1 - x0)


def _prefix_at(points, x):
    """Curve prefix up to x plus an interpolated head point (never beyond data)."""
    if not points:
        return []
    out = [p for p in points if p[0] <= x]
    if not out:
        out = [(x, _interp(points, x))]
    elif out[-1][0] < x and x <= points[-1][0]:
        y = _interp(points, x)
        if y is not None:
            out.append((x, y))
    return out


def _nice_lim(vmin, vmax, include_zero=True):
    if include_zero:
        vmin, vmax = min(0.0, vmin), max(0.0, vmax)
    if not math.isfinite(vmin) or not math.isfinite(vmax):
        return 0.0, 1.0
    if abs(vmax - vmin) < 1e-12:
        vmax = vmin + (1.0 if vmin == 0 else abs(vmin) * 0.2)
    pad = (vmax - vmin) * 0.06
    return vmin - pad, vmax + pad


def _fmt_tick(v):
    av = abs(v)
    if av >= 1000:
        return f"{v:,.0f}"
    if av >= 100:
        return f"{v:.0f}"
    if av >= 10:
        return f"{v:.1f}"
    if av >= 1:
        return f"{v:.2f}".rstrip("0").rstrip(".")
    if av == 0:
        return "0"
    if av >= 0.01:
        return f"{v:.3f}".rstrip("0").rstrip(".")
    return f"{v:.1e}"


def _fmt_val(v, digits=2):
    if not _finite(v):
        return "—"
    av = abs(v)
    if av >= 1000:
        return f"{v:,.0f}"
    if av >= 100:
        return f"{v:.1f}"
    if av >= 10:
        return f"{v:.{digits}f}"
    if av >= 0.01 or av == 0:
        return f"{v:.{max(digits, 3)}f}".rstrip("0").rstrip(".") or "0"
    return f"{v:.3e}"


def _plot_box(d, box, xlim, ylim, xticks=5, yticks=4, xlabel="", ylabel="", x_suffix="", y_suffix="",
              grid=True, tick_size=10):
    x0, y0, x1, y1 = box
    if grid:
        for i in range(xticks + 1):
            x = x0 + (x1 - x0) * i / xticks
            d.line([(x, y0), (x, y1)], fill=GRID, width=1)
            v = xlim[0] + (xlim[1] - xlim[0]) * i / xticks
            _text(d, (x, y1 + 5), _fmt_tick(v) + x_suffix, size=tick_size, fill=MUTED, anchor="ma")
        for j in range(yticks + 1):
            y = y1 - (y1 - y0) * j / yticks
            d.line([(x0, y), (x1, y)], fill=GRID, width=1)
            v = ylim[0] + (ylim[1] - ylim[0]) * j / yticks
            _text(d, (x0 - 6, y), _fmt_tick(v) + y_suffix, size=tick_size, fill=MUTED, anchor="rm")
    d.rectangle([x0, y0, x1, y1], outline=BORDER, width=1)
    if xlabel:
        _text(d, ((x0 + x1) / 2, y1 + 22), xlabel, size=tick_size + 1, fill=MUTED, anchor="ma")
    if ylabel:
        _text(d, (x0, y0 - 16), ylabel, size=tick_size + 1, fill=MUTED, anchor="la")


def _map_xy(box, xlim, ylim, x, y):
    x0, y0, x1, y1 = box
    px = x0 + (x1 - x0) * ((x - xlim[0]) / (xlim[1] - xlim[0]))
    py = y1 - (y1 - y0) * ((y - ylim[0]) / (ylim[1] - ylim[0]))
    return px, py


def _polyline(d, box, xlim, ylim, pts, color, width=2):
    if len(pts) < 1:
        return
    mapped = [_map_xy(box, xlim, ylim, x, y) for x, y in pts]
    if len(mapped) == 1:
        px, py = mapped[0]
        d.ellipse([px - 3, py - 3, px + 3, py + 3], fill=color)
        return
    d.line(mapped, fill=color, width=width, joint="curve")


def _fill_area(d, box, xlim, ylim, pts, color):
    if len(pts) < 2:
        return
    mapped = [_map_xy(box, xlim, ylim, x, y) for x, y in pts]
    base_y = _map_xy(box, xlim, ylim, xlim[0], 0)[1] if ylim[0] <= 0 <= ylim[1] else box[3]
    poly = mapped + [(mapped[-1][0], base_y), (mapped[0][0], base_y)]
    d.polygon(poly, fill=color)


def _head(d, box, xlim, ylim, x, y, color=ORANGE, r=5):
    px, py = _map_xy(box, xlim, ylim, x, y)
    d.ellipse([px - r - 2, py - r - 2, px + r + 2, py + r + 2], fill=(20, 34, 55))
    d.ellipse([px - r, py - r, px + r, py + r], fill=color)
    d.ellipse([px - 2, py - 2, px + 2, py + 2], fill=(255, 255, 255))


def _panel(d, x0, y0, x1, y1, fill=PANEL, outline=BORDER, radius=12):
    d.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=fill, outline=outline, width=1)


def _save_gif(frames, duration_ms, max_colors=96):
    from PIL import Image
    pal = frames[0].quantize(colors=max_colors, method=getattr(Image.Quantize, "MEDIANCUT", 0),
                             dither=getattr(Image.Dither, "NONE", 0))
    qframes = [pal]
    for f in frames[1:]:
        qframes.append(f.quantize(palette=pal, dither=getattr(Image.Dither, "NONE", 0)))
    buf = io.BytesIO()
    qframes[0].save(buf, format="GIF", save_all=True, append_images=qframes[1:],
                    duration=int(duration_ms), loop=0, optimize=True, disposal=2)
    return buf.getvalue()


def _save_png(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Lateral / curve data access
# ---------------------------------------------------------------------------

def _lat_rows(a):
    rows = []
    for r in (a.get("lateral") or []):
        if not isinstance(r, dict):
            continue
        x = r.get("strain_pct")
        if not _finite(x):
            continue
        rows.append({
            "strain_pct": float(x),
            "nu_yx": r.get("nu_yx") if _finite(r.get("nu_yx")) else None,
            "nu_yz": r.get("nu_yz") if _finite(r.get("nu_yz")) else None,
            "eps_x": r.get("eps_x") if _finite(r.get("eps_x")) else None,
            "eps_z": r.get("eps_z") if _finite(r.get("eps_z")) else None,
            "wx": r.get("width_x_change_mm") if _finite(r.get("width_x_change_mm")) else None,
            "wz": r.get("width_z_change_mm") if _finite(r.get("width_z_change_mm")) else None,
        })
    rows.sort(key=lambda r: r["strain_pct"])
    return rows


def _field_at(rows, strain_pct, key):
    pts = [(r["strain_pct"], r[key]) for r in rows if _finite(r.get(key))]
    return _interp(pts, strain_pct) if pts else None


def _lat_at(a, strain_pct):
    rows = _lat_rows(a)
    if not rows:
        return None
    out = {"strain_pct": strain_pct}
    for k in ("nu_yx", "nu_yz", "eps_x", "eps_z", "wx", "wz"):
        out[k] = _field_at(rows, strain_pct, k)
    # Derive lateral strains if exporter omitted them but provided Poisson ratios.
    if out["eps_x"] is None and out["nu_yx"] is not None:
        out["eps_x"] = -out["nu_yx"] * strain_pct / 100.0
    if out["eps_z"] is None and out["nu_yz"] is not None:
        out["eps_z"] = -out["nu_yz"] * strain_pct / 100.0
    return out


def _strain_max(a):
    xs = [x for x in (a.get("strain_pct") or []) if _finite(x)]
    if xs:
        return max(xs)
    rows = _lat_rows(a)
    if rows:
        return max(r["strain_pct"] for r in rows)
    return 0.0


def _stress_pts(a):
    return _clean_xy(a.get("strain_pct") or [], a.get("stress_avg_MPa") or [])


def _ea_pts(a):
    pts = _clean_xy(a.get("strain_pct") or [], a.get("ea_J") or [])
    if not pts:
        en = a.get("energy_J") or {}
        pts = _clean_xy(a.get("strain_pct") or [], en.get("ALLIE") or [])
    return pts


def _sea_pts(a):
    return _clean_xy(a.get("strain_pct") or [], a.get("sea_J_g") or [])


def _energy_components_at(a, idx, strain_pct):
    en = a.get("energy_J") or {}
    # ALLIE is the sum of its sub-components; show the partition (PD/SE/AE/VD) + KE
    # instead of stacking ALLIE on top of them (would double count).
    defs = [
        ("ALLPD", "塑性耗散", ORANGE), ("ALLSE", "应变能", GREEN),
        ("ALLKE", "动能", RED), ("ALLAE", "伪应变能", PURPLE), ("ALLVD", "黏性耗散", (163, 230, 53)),
    ]
    if not any((en.get(k) or []) for k, _l, _c in defs if k != "ALLKE") and en.get("ALLIE"):
        defs = [("ALLIE", "内能", BLUE), ("ALLKE", "动能", RED)]
    # Prefer the sample index matching the current strain; fall back to interpolation.
    xs = a.get("strain_pct") or []
    idx2 = idx
    if idx2 is None or idx2 < 0 or idx2 >= len(xs):
        idx2 = 0
        for i, x in enumerate(xs):
            if _finite(x) and x <= strain_pct:
                idx2 = i
    total = 0.0
    parts = []
    for key, label, color in defs:
        arr = en.get(key)
        v = None
        if arr and idx2 < len(arr) and _finite(arr[idx2]):
            v = max(0.0, float(arr[idx2]))
        if v is not None and v > 0:
            parts.append([key, label, color, v])
            total += v
    if total <= 0:
        return [], 0.0
    return parts, total


def _subtitle(a):
    return f"{a.get('job', '')} · 数据驱动几何示意（非 ODB 云图）"


# ---------------------------------------------------------------------------
# 3D wireframe specimen schematic
# ---------------------------------------------------------------------------

def _project(x, y, z, cx, cy, scale, yaw=0.62, pitch=0.32):
    cyaw, syaw = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)
    x1 = x * cyaw + z * syaw
    z1 = -x * syaw + z * cyaw
    y2 = y * cp - z1 * sp
    z2 = y * sp + z1 * cp
    return cx + x1 * scale, cy - y2 * scale, z2


def _block_edges(n=4, diag=True):
    """Return wireframe edges of an n x n x n grid in normalized [-1,1]^3."""
    vals = [-1.0 + 2.0 * i / (n - 1) for i in range(n)]
    edges = []
    for iy, y in enumerate(vals):
        for ix, x in enumerate(vals):
            for iz, z in enumerate(vals):
                if ix + 1 < n:
                    edges.append(((x, y, z), (vals[ix + 1], y, z), "x"))
                if iy + 1 < n:
                    edges.append(((x, y, z), (x, vals[iy + 1], z), "y"))
                if iz + 1 < n:
                    edges.append(((x, y, z), (x, y, vals[iz + 1]), "z"))
    if diag:
        # Diagonal braces on the front/back xz planes give a plate-lattice look.
        for iy in (0, n - 1):
            y = vals[iy]
            for ix in range(n - 1):
                for iz in range(n - 1):
                    if (ix + iz + iy) % 2 == 0:
                        edges.append(((vals[ix], y, vals[iz]), (vals[ix + 1], y, vals[iz + 1]), "d"))
                    else:
                        edges.append(((vals[ix + 1], y, vals[iz]), (vals[ix], y, vals[iz + 1]), "d"))
    return edges


_EDGES = _block_edges(4, diag=True)


def _edge_color(mode, p1, p2, strain_pct, lat, max_lateral, progress):
    xm = 0.5 * (p1[0] + p2[0])
    ym = 0.5 * (p1[1] + p2[1])
    zm = 0.5 * (p1[2] + p2[2])
    if mode == "ux":
        t = 0.0
        if lat and _finite(lat.get("eps_x")) and max_lateral > 1e-9:
            # right side (x>0) moves +Ux for auxetic expansion, left side -Ux
            t = (xm) * lat["eps_x"] / max_lateral
        return _diverging(t * (0.35 + 0.65 * progress))
    # "mises"-like scalar proxy: outer surfaces & top/bottom load platen zones hotter
    radial = 0.5 * (abs(xm) + abs(zm))
    t = 0.18 + 0.52 * radial + 0.30 * abs(ym) * (0.55 + 0.45 * progress)
    return _cmap(t)


def _draw_platens(d, cx, cy, scale, sy, sy_top, alpha_note=True):
    # bottom plate (fixed): a thin 3D slab at y = -1.08
    w = 1.22
    top_pts = []
    bot_pts = []
    for x, z in ((-w, -w), (w, -w), (w, w), (-w, w)):
        px, py, _ = _project(x, sy, z, cx, cy, scale)
        top_pts.append((px, py))
        bx, by, _ = _project(x, sy - 0.055, z, cx, cy, scale)
        bot_pts.append((bx, by))
    d.polygon(top_pts, fill=(58, 78, 108), outline=(140, 166, 202))
    # side thickness (front edge)
    for i in range(4):
        j = (i + 1) % 4
        d.polygon([top_pts[i], top_pts[j], bot_pts[j], bot_pts[i]], fill=(44, 61, 88))
    d.line(top_pts + [top_pts[0]], fill=(160, 184, 216), width=2)

    # bottom plate at y = -1.08
    yb = -1.08
    top_b = []
    bot_b = []
    for x, z in ((-w, -w), (w, -w), (w, w), (-w, w)):
        px, py, _ = _project(x, yb + 0.055, z, cx, cy, scale)
        top_b.append((px, py))
        bx, by, _ = _project(x, yb, z, cx, cy, scale)
        bot_b.append((bx, by))
    for i in range(4):
        j = (i + 1) % 4
        d.polygon([top_b[i], top_b[j], bot_b[j], bot_b[i]], fill=(38, 54, 80))
    d.polygon(top_b, fill=(52, 70, 98), outline=(120, 148, 186))
    return top_pts


def _draw_block(d, cx, cy, scale, strain_pct, lat, mode="deformation", max_lateral=0.08, progress=1.0,
                ghost=False):
    e = _clamp(strain_pct / 100.0, 0.0, 0.92)
    eps_x = lat.get("eps_x") if lat and _finite(lat.get("eps_x")) else 0.0
    eps_z = lat.get("eps_z") if lat and _finite(lat.get("eps_z")) else 0.0
    sx = 1.0 + eps_x
    sz = 1.0 + eps_z
    sy = 1.0 - e

    def deform(p):
        return (p[0] * sx, p[1] * sy, p[2] * sz)

    # top platen first (behind block if view is slightly from above it doesn't matter much)
    # draw the block edges sorted by depth so front edges sit on top
    segs = []
    for p1, p2, kind in _EDGES:
        q1, q2 = deform(p1), deform(p2)
        a = _project(*q1, cx, cy, scale)
        b = _project(*q2, cx, cy, scale)
        depth = 0.5 * (a[2] + b[2])
        col = _edge_color(mode, q1, q2, strain_pct, lat, max_lateral, progress)
        segs.append((depth, a, b, col, kind))
    segs.sort(key=lambda s: s[0])
    for depth, a, b, col, kind in segs:
        width = 1 if kind in ("x", "z") else (2 if kind in ("y", "d") else 1)
        # Darken far edges a little for depth cue
        shade = 0.72 + 0.28 * _clamp((depth + 1.8) / 3.4, 0, 1)
        cc = tuple(int(v * shade) for v in col)
        d.line([(a[0], a[1]), (b[0], b[1])], fill=cc, width=width)
    # top plate overlay (moving downward)
    _draw_platens(d, cx, cy, scale, sy, sy)
    # displacement arrow (top platen moving down)
    ax, ay, _ = _project(0, sy + 0.52, 0, cx, cy, scale)
    d.line([(ax, ay - 24), (ax, ay - 4)], fill=ORANGE, width=3)
    d.polygon([(ax - 7, ay - 8), (ax + 7, ay - 8), (ax, ay + 2)], fill=ORANGE)
    # lateral expansion indicators
    if lat and _finite(lat.get("nu_yx")):
        nu = lat["nu_yx"]
        left_arrow = nu < 0  # auxetic: width expands
        color_x = GREEN if left_arrow else RED
        px_r, py_r, _ = _project(sx + 0.05, 0.0, 0, cx, cy, scale)
        px_l, py_l, _ = _project(-sx - 0.05, 0.0, 0, cx, cy, scale)
        dir_r = 1 if left_arrow else -1
        d.line([(px_r, py_r), (px_r + 18 * dir_r, py_r)], fill=color_x, width=2)
        d.polygon([(px_r + 18 * dir_r, py_r), (px_r + 10 * dir_r, py_r - 5), (px_r + 10 * dir_r, py_r + 5)], fill=color_x)
        dir_l = -1 if left_arrow else 1
        d.line([(px_l, py_l), (px_l + 18 * dir_l, py_l)], fill=color_x, width=2)
        d.polygon([(px_l + 18 * dir_l, py_l), (px_l + 10 * dir_l, py_l - 5), (px_l + 10 * dir_l, py_l + 5)], fill=color_x)


def _colorbar(d, x, y, h, mode, width=12):
    steps = 28
    for i in range(steps):
        t = 1.0 - i / (steps - 1)
        col = _cmap(t) if mode != "ux" else _diverging(t * 2.0 - 1.0)
        d.rectangle([x, y + i * h / steps, x + width, y + (i + 1) * h / steps + 1], fill=col)
    d.rectangle([x, y, x + width, y + h], outline=BORDER)
    if mode == "ux":
        _text(d, (x - 6, y), "+Ux", size=9, fill=MUTED, anchor="ra")
        _text(d, (x - 6, y + h / 2), "0", size=9, fill=MUTED, anchor="rm")
        _text(d, (x - 6, y + h), "−Ux", size=9, fill=MUTED, anchor="rb")
    else:
        _text(d, (x - 6, y), "高", size=9, fill=MUTED, anchor="ra")
        _text(d, (x - 6, y + h), "低", size=9, fill=MUTED, anchor="rb")


def _draw_progress(d, x0, x1, y, frac, label, color=BLUE):
    d.rounded_rectangle([x0, y, x1, y + 6], radius=3, fill=(24, 40, 64))
    xe = x0 + max(6, (x1 - x0) * _clamp(frac, 0.0, 1.0))
    d.rounded_rectangle([x0, y, xe, y + 6], radius=3, fill=color)
    _text(d, (x0, y + 12), label, size=9, fill=MUTED, anchor="la")


def _value_card(d, x0, y0, x1, y1, label, value, unit="", color=TEXT, sub=""):
    _panel(d, x0, y0, x1, y1, fill=PANEL2, outline=BORDER, radius=9)
    _text(d, (x0 + 10, y0 + 7), label, size=10, fill=MUTED, anchor="la")
    _text(d, (x0 + 10, y0 + 23), value, size=19, fill=color, bold=True, anchor="la")
    if unit:
        _text(d, (x1 - 10, y0 + 29), unit, size=10, fill=MUTED, anchor="ra")
    if sub:
        _text(d, (x0 + 10, y1 - 15), _fit_text(sub, x1 - x0 - 18, 9), size=9, fill=MUTED, anchor="la")


# ---------------------------------------------------------------------------
# Job GIF renderers
# ---------------------------------------------------------------------------

GIF_DURATION = 110


def _render_deformation_gif(a, mode="deformation"):
    from PIL import Image, ImageDraw
    W, H = 640, 400
    job = a.get("job", "job")
    smax = _strain_max(a)
    if smax <= 0:
        raise ValueError("缺少轴向应变数据，无法生成变形动画")
    rows = _lat_rows(a)
    max_lat = 0.0
    for r in rows:
        if _finite(r.get("eps_x")):
            max_lat = max(max_lat, abs(r["eps_x"]))
    max_lat = max(max_lat, 1e-4)
    n_frames = 32
    frames = []
    for f in range(n_frames):
        frac = (f + 1) / n_frames
        # ease out slightly so the final state lingers a bit
        frac_s = frac ** 0.92
        e = smax * frac_s
        lat = _lat_at(a, e) or {"eps_x": 0.0, "eps_z": 0.0, "nu_yx": 0.0, "nu_yz": 0.0}
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        title = "压缩变形动态示意" if mode == "deformation" else "侧向位移 Ux 动态示意"
        _text(d, (24, 14), f"{_fit_text(job, 340)} · {title}", size=17, fill=TEXT, bold=True)
        _text(d, (24, 38), "数据驱动几何示意 · 非 ODB 云图 · 上下压板压缩（下固定 / 上向下压）", size=10, fill=MUTED)

        _panel(d, 24, 60, 412, 352, fill=PANEL)
        cx, cy, sc = 212, 222, 118
        _draw_block(d, cx, cy, sc, e, lat, mode=("ux" if mode == "ux" else "deformation"),
                    max_lateral=max_lat, progress=frac)
        _colorbar(d, 378, 78, 104, "ux" if mode == "ux" else "mises")

        # right value column
        x0, x1 = 426, 618
        _value_card(d, x0, 62, x1 - 86, 128, "当前名义应变 ε", f"{_fmt_val(e, 2)}", "%", ORANGE,
                    f"加载进度 {frac * 100:.0f}%")
        nu_yx = lat.get("nu_yx") if lat else None
        nu_yz = lat.get("nu_yz") if lat else None
        _value_card(d, x0, 136, x1, 202, "动态泊松比 ν_yx", _fmt_val(nu_yx, 3) if nu_yx is not None else "未提取",
                    "", GREEN if (nu_yx is not None and nu_yx < 0) else TEXT,
                    f"ν_yz = {_fmt_val(nu_yz, 3) if nu_yz is not None else '未提取'}")
        wx = lat.get("wx") if lat else None
        wz = lat.get("wz") if lat else None
        _value_card(d, x0, 210, x1, 276, "横向变化 ΔWx", _fmt_val(wx, 3) if wx is not None else "—", "mm",
                    CYAN if (wx is not None and wx > 0) else TEXT,
                    f"ΔWz = {_fmt_val(wz, 3) if wz is not None else '—'} mm")
        if mode == "ux":
            _value_card(d, x0, 284, x1, 350, "侧向应变 ε_x", _fmt_val(lat.get("eps_x") if lat else None, 4), "", BLUE,
                        "右侧 +Ux / 左侧 −Ux 着色")
        else:
            mode_txt = "蓝→红：相对变形强度示意"
            _value_card(d, x0, 284, x1, 350, "变形场色标", "低 → 高", "", TEXT, mode_txt)

        _draw_progress(d, 24, 616, 372, frac, f"实时逐帧渲染 · 第 {f + 1}/{n_frames} 帧 · 循环播放（示意动画，不代表 FEA 云图数值）")
        frames.append(img)
    data = _save_gif(frames, GIF_DURATION)
    return {
        "data": data, "mime": "image/gif", "width": W, "height": H, "frames": n_frames,
        "duration_ms": GIF_DURATION * n_frames,
        "note": ("由轴向应变与提取侧向帧驱动的三维线框示意图；Ux 按左右侧位移方向映射蓝—白—红；"
                 "不是 Abaqus ODB 云图，正式云图请使用 Abaqus/后处理导出。"),
        "source": "应用实时生成 · 数据驱动几何示意（非 ODB 云图）",
    }


def _render_poisson_gif(a):
    from PIL import Image, ImageDraw
    W, H = 720, 420
    rows = _lat_rows(a)
    if not rows:
        raise ValueError("未检测到侧向帧（lateral_frames.json），无法生成泊松比动画")
    smax = max(r["strain_pct"] for r in rows)
    xpts = [r["strain_pct"] for r in rows]
    nu1 = _clean_xy(xpts, [r["nu_yx"] for r in rows])
    nu2 = _clean_xy(xpts, [r["nu_yz"] for r in rows])
    vals = [v for _, v in nu1 + nu2]
    ylim = _nice_lim(min(vals), max(vals), include_zero=True)
    xlim = (0.0, max(smax, 1e-6))
    max_lat = max([abs(r.get("eps_x") or 0.0) for r in rows] + [1e-4])
    n_frames = 32
    frames = []
    for f in range(n_frames):
        frac = (f + 1) / n_frames
        e = smax * frac
        lat = _lat_at(a, e) or {}
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        _text(d, (24, 14), f"{_fit_text(a.get('job', ''), 360)} · 动态泊松比演化", size=17, fill=TEXT, bold=True)
        _text(d, (24, 38), "曲线生长 + 试件变形同步 · 数据驱动几何示意（非 ODB 云图）", size=10, fill=MUTED)

        # left: mini specimen
        _panel(d, 24, 60, 300, 356, fill=PANEL)
        _text(d, (38, 72), "试件变形示意", size=11, fill=MUTED)
        _draw_block(d, 150, 230, 74, e, lat, mode="deformation", max_lateral=max_lat, progress=frac)
        _draw_progress(d, 38, 286, 330, frac, f"第 {f + 1}/{n_frames} 帧")

        # right: curve
        bx0, by0, bx1, by1 = 366, 88, 692, 316
        box = (bx0, by0, bx1, by1)
        _plot_box(d, box, xlim, ylim, xticks=5, yticks=4, xlabel="名义应变 ε (%)", ylabel="动态泊松比 ν",
                  x_suffix="%")
        p1 = _prefix_at(nu1, e)
        p2 = _prefix_at(nu2, e)
        _polyline(d, box, xlim, ylim, p1, GREEN, width=3)
        _polyline(d, box, xlim, ylim, p2, CYAN, width=2)
        if p1:
            _head(d, box, xlim, ylim, p1[-1][0], p1[-1][1], GREEN)
        if p2:
            _head(d, box, xlim, ylim, p2[-1][0], p2[-1][1], CYAN, r=4)
        # legend
        d.rounded_rectangle([bx0 + 8, by0 + 8, bx0 + 196, by0 + 52], radius=7, fill=(13, 24, 40), outline=BORDER)
        d.line([(bx0 + 18, by0 + 22), (bx0 + 40, by0 + 22)], fill=GREEN, width=3)
        _text(d, (bx0 + 46, by0 + 15), f"ν_yx = {_fmt_val(_interp(nu1, e), 3)}", size=10, fill=TEXT)
        d.line([(bx0 + 18, by0 + 40), (bx0 + 40, by0 + 40)], fill=CYAN, width=2)
        _text(d, (bx0 + 46, by0 + 33), f"ν_yz = {_fmt_val(_interp(nu2, e), 3)}", size=10, fill=TEXT)
        _value_card(d, 366, 362, 480, 410, "当前应变 ε", f"{_fmt_val(e, 2)}%", "", ORANGE)
        _value_card(d, 492, 362, 606, 410, "ν_yx", _fmt_val(lat.get("nu_yx"), 3), "", GREEN)
        _value_card(d, 618, 362, 692, 410, "ν_yz", _fmt_val(lat.get("nu_yz"), 3), "", CYAN)
        frames.append(img)
    data = _save_gif(frames, 120)
    return {
        "data": data, "mime": "image/gif", "width": W, "height": H, "frames": n_frames,
        "duration_ms": 120 * n_frames,
        "note": "左侧试件为数据驱动几何示意（非 ODB 云图）；右侧两条曲线分别由侧向帧 ν_yx、ν_yz 实时插值。",
        "source": "应用实时生成 · 侧向帧 lateral_frames.json",
    }


def _render_curve_gif(a, key="stress_strain"):
    from PIL import Image, ImageDraw
    W, H = 720, 420
    if key == "energy":
        pts = _ea_pts(a)
        title = "吸能累积 EA–应变"
        ylabel = "累计吸能 EA (J)"
        yunit = "J"
        color = ORANGE
        sea = _sea_pts(a)
    else:
        pts = _stress_pts(a)
        title = "名义应力–名义应变"
        ylabel = "名义应力 σ (MPa)"
        yunit = "MPa"
        color = BLUE
        sea = []
    if len(pts) < 2:
        raise ValueError("缺少可绘制的曲线数据")
    xmax = pts[-1][0]
    ys = [p[1] for p in pts]
    xlim = (0.0, max(xmax, 1e-6))
    ylim = _nice_lim(min(ys), max(ys), include_zero=True)
    if min(ys) >= 0:
        ylim = (0.0, ylim[1])
    peak = max(pts, key=lambda p: p[1])
    xu = a.get("strain_pct") or []
    xu_clean = [x for x in xu if _finite(x)]
    n_frames = 34
    frames = []
    for f in range(n_frames):
        frac = (f + 1) / n_frames
        e = xmax * frac
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        _text(d, (24, 14), f"{_fit_text(a.get('job', ''), 360)} · {title} 生长动画", size=17, fill=TEXT, bold=True)
        _text(d, (24, 38), "应用内按需实时生成 · 曲线由 CSV/提取历史逐点插值 · 预览不落盘", size=10, fill=MUTED)
        _panel(d, 24, 60, 696, 358, fill=PANEL)
        box = (78, 100, 670, 314)
        _plot_box(d, box, xlim, ylim, xticks=5, yticks=4, xlabel="名义应变 ε (%)", ylabel=ylabel, x_suffix="%")
        pref = _prefix_at(pts, e)
        if len(pref) >= 2:
            _fill_area(d, box, xlim, ylim, pref, (26, 46, 78) if key == "energy" else (24, 42, 72))
        _polyline(d, box, xlim, ylim, pref, color, width=3)
        if pref:
            hx, hy = pref[-1]
            _head(d, box, xlim, ylim, hx, hy, ORANGE)
        # peak marker if reached (EA is cumulative, so only stress curves get a peak pin)
        if key != "energy" and e >= peak[0] - 1e-9:
            px, py = _map_xy(box, xlim, ylim, peak[0], peak[1])
            d.line([(px, py), (px, box[3])], fill=(120, 140, 170), width=1)
            d.ellipse([px - 5, py - 5, px + 5, py + 5], outline=ORANGE, width=2)
            if px > box[2] - 150:
                _text(d, (px - 8, max(py - 22, box[1] + 4)), f"峰值 {_fmt_val(peak[1], 2)} {yunit}",
                      size=10, fill=ORANGE, anchor="ra")
            else:
                _text(d, (px + 8, max(py - 22, box[1] + 4)), f"峰值 {_fmt_val(peak[1], 2)} {yunit}",
                      size=10, fill=ORANGE)
        # read-out card (two lines so long values never collide)
        val = _interp(pts, e)
        rx0, ry0, rx1 = 502, 70, 686
        d.rounded_rectangle([rx0, ry0, rx1, ry0 + 48], radius=7, fill=(12, 24, 41), outline=BORDER)
        _text(d, (rx0 + 9, ry0 + 7), f"ε {e:.1f}% · 当前 {_fmt_val(val, 2)} {yunit}", size=10, fill=TEXT, bold=True)
        if key == "energy":
            sval = _interp(sea, e) if sea else None
            _text(d, (rx0 + 9, ry0 + 25), f"SEA {_fmt_val(sval, 3)} J/g", size=11, fill=GREEN, bold=True)
        else:
            _text(d, (rx0 + 9, ry0 + 25), f"SEA {_fmt_val(_interp(sea, e), 3)} J/g" if sea else "逐点实时插值",
                  size=10, fill=MUTED)
        if key == "energy":
            parts, total = _energy_components_at(a, None, e)
            if total > 0:
                bx0, bx1, by = 520, 670, 344
                d.rounded_rectangle([bx0, by - 9, bx1, by], radius=3, fill=(24, 40, 64))
                cur = bx0
                for _k, _lbl, col, v in parts:
                    w = (bx1 - bx0) * (v / total)
                    if w > 0.5:
                        d.rectangle([cur, by - 9, cur + w, by], fill=col)
                    cur += w
                _text(d, (bx0, by - 22), "能量分配（内能/动能/耗散）", size=8, fill=MUTED)
        _draw_progress(d, 24, 696, 370, frac, f"第 {f + 1}/{n_frames} 帧 · 头点实时插值")
        frames.append(img)
    data = _save_gif(frames, 105)
    return {
        "data": data, "mime": "image/gif", "width": W, "height": H, "frames": n_frames,
        "duration_ms": 105 * n_frames,
        "note": ("EA–应变曲线扫描，叠加 SEA 读数与内能/动能/耗散能堆叠条（若存在能量列）。" if key == "energy"
                 else "名义应力—名义应变逐点生长动画，自动标出峰值点；数据来自应用解析的曲线/提取历史。"),
        "source": "应用实时生成 · 按需逐帧渲染 GIF",
    }


# ---------------------------------------------------------------------------
# Keyframe contact sheets
# ---------------------------------------------------------------------------

def _render_keyframes_deform(a, mode="deformation"):
    from PIL import Image, ImageDraw
    W, H = 1200, 760
    smax = _strain_max(a)
    if smax <= 0:
        raise ValueError("缺少轴向应变数据，无法生成关键帧拼图")
    rows = _lat_rows(a)
    max_lat = max([abs(r.get("eps_x") or 0.0) for r in rows] + [1e-4])
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    title = "变形关键帧拼图" if mode == "deformation" else "Ux 侧向位移关键帧拼图"
    _text(d, (30, 18), f"{_fit_text(a.get('job', ''), 560)} · {title}", size=24, fill=TEXT, bold=True)
    _text(d, (30, 52), "8 帧等间隔抽样 · 数据驱动三维线框示意（非 ODB 云图）· 上下压板压缩 / 下固定 / 上向下压",
          size=12, fill=MUTED)
    cols, n = 4, 8
    cw, ch = 278, 304
    x_start, y_start, gap_x, gap_y = 30, 86, 12, 12
    for i in range(n):
        frac = i / (n - 1)
        e = smax * frac
        lat = _lat_at(a, e) or {}
        cx0 = x_start + (i % cols) * (cw + gap_x)
        cy0 = y_start + (i // cols) * (ch + gap_y)
        _panel(d, cx0, cy0, cx0 + cw, cy0 + ch, fill=PANEL, outline=BORDER, radius=10)
        _text(d, (cx0 + 12, cy0 + 10), f"帧 {i + 1} · ε = {e:.2f}%", size=13, fill=ORANGE, bold=True)
        _draw_block(d, cx0 + cw / 2 - 12, cy0 + 162, 78, e, lat, mode=("ux" if mode == "ux" else "deformation"),
                    max_lateral=max_lat, progress=frac)
        nu = lat.get("nu_yx") if lat else None
        wx = lat.get("wx") if lat else None
        cap = f"ν_yx {_fmt_val(nu, 3)}" if nu is not None else "ν_yx 未提取"
        if wx is not None:
            cap += f" · ΔWx {_fmt_val(wx, 3)} mm"
        _text(d, (cx0 + 12, cy0 + ch - 26), cap, size=10, fill=MUTED)
    data = _save_png(img)
    return {
        "data": data, "mime": "image/png", "width": W, "height": H, "frames": 1, "duration_ms": 0,
        "note": "8 个等间隔加载阶段的三维线框示意拼图；用于快速对比整体变形趋势，非 ODB 云图。",
        "source": "应用实时生成 · 联系表 PNG",
    }


def _render_keyframes_curve(a):
    from PIL import Image, ImageDraw
    W, H = 1200, 760
    pts = _stress_pts(a)
    if len(pts) < 2:
        raise ValueError("缺少应力—应变曲线，无法生成关键帧拼图")
    xmax = pts[-1][0]
    ys = [p[1] for p in pts]
    ylim = _nice_lim(min(ys), max(ys), include_zero=True)
    if min(ys) >= 0:
        ylim = (0.0, ylim[1])
    peak = max(pts, key=lambda p: p[1])
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    _text(d, (30, 18), f"{_fit_text(a.get('job', ''), 620)} · 应力—应变曲线关键帧拼图", size=24, fill=TEXT, bold=True)
    _text(d, (30, 52), "4×2 加载阶段快照 · 名义应力—名义应变 · 应用内实时生成 PNG", size=12, fill=MUTED)
    cols, n = 4, 8
    cw, ch = 278, 304
    for i in range(n):
        frac = (i + 1) / n
        e = xmax * frac
        x0 = 30 + (i % cols) * (cw + 12)
        y0 = 86 + (i // cols) * (ch + 12)
        _panel(d, x0, y0, x0 + cw, y0 + ch, fill=PANEL, outline=BORDER, radius=10)
        _text(d, (x0 + 12, y0 + 10), f"阶段 {i + 1} · ε ≤ {e:.2f}%", size=13, fill=ORANGE, bold=True)
        box = (x0 + 46, y0 + 54, x0 + cw - 14, y0 + ch - 42)
        _plot_box(d, box, (0.0, xmax), ylim, xticks=3, yticks=3, x_suffix="%", tick_size=8)
        pref = _prefix_at(pts, e)
        _fill_area(d, box, (0.0, xmax), ylim, pref, (24, 42, 72))
        _polyline(d, box, (0.0, xmax), ylim, pref, BLUE, width=2)
        if pref:
            _head(d, box, (0.0, xmax), ylim, pref[-1][0], pref[-1][1], ORANGE, r=4)
        if e >= peak[0] - 1e-9:
            px, py = _map_xy(box, (0.0, xmax), ylim, peak[0], peak[1])
            d.ellipse([px - 4, py - 4, px + 4, py + 4], outline=ORANGE, width=1)
        cur = _interp(pts, e)
        _text(d, (x0 + 12, y0 + ch - 26), f"当前应力 {_fmt_val(cur, 2)} MPa", size=10, fill=MUTED)
    data = _save_png(img)
    return {
        "data": data, "mime": "image/png", "width": W, "height": H, "frames": 1, "duration_ms": 0,
        "note": "8 个加载阶段的应力—应变曲线快照，适合直接放入论文/组会 PPT 对比峰值与平台段。",
        "source": "应用实时生成 · 关键帧联系表 PNG",
    }


# ---------------------------------------------------------------------------
# Project-level animations
# ---------------------------------------------------------------------------

def _series_map(slims, kind):
    """Return list of dicts {job, points} for jobs with the requested series."""
    out = []
    for a in slims:
        if kind == "stress":
            pts = _clean_xy(a.get("strain_pct") or [], a.get("stress_avg_MPa") or [])
            unit = "MPa"
        elif kind == "sea":
            pts = _clean_xy(a.get("strain_pct") or [], a.get("sea_J_g") or [])
            unit = "J/g"
        else:
            pts = _clean_xy(a.get("strain_pct") or [], a.get("force_avg_N") or [])
            unit = "N"
        if len(pts) >= 2:
            out.append({"job": str(a.get("job") or "job"), "points": pts, "unit": unit})
    return out


def _render_overview_trace_gif(slims, project_name):
    from PIL import Image, ImageDraw
    W, H = 760, 440
    sm = _series_map(slims, "stress")[:8]
    if len(sm) < 2:
        raise ValueError("至少需要 2 个具有应力—应变曲线的作业才能生成对比动画")
    xmax_all = max(s["points"][-1][0] for s in sm)
    # show up to the smallest full range so every curve reaches the sweep front
    e_end = min(s["points"][-1][0] for s in sm)
    ys = [p[1] for s in sm for p in s["points"] if p[0] <= e_end]
    xlim = (0.0, max(e_end, 1e-6))
    ylim = _nice_lim(min(ys), max(ys), include_zero=True)
    if min(ys) >= 0:
        ylim = (0.0, ylim[1])
    ylim = (ylim[0], ylim[1] * 1.13)
    n_frames = 34
    frames = []
    for f in range(n_frames):
        frac = (f + 1) / n_frames
        e = e_end * frac
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        _text(d, (24, 14), f"{_fit_text(project_name, 380)} · 多作业曲线同步扫描", size=17, fill=TEXT, bold=True)
        _text(d, (24, 38), f"共同对比区间 ε ≤ {e_end:.2f}% · 名义应力—名义应变 · 应用内实时生成", size=10, fill=MUTED)
        _panel(d, 24, 60, W - 24, H - 42, fill=PANEL)
        box = (82, 104, W - 46, 330)
        _plot_box(d, box, xlim, ylim, xticks=5, yticks=4, xlabel="名义应变 ε (%)", ylabel="名义应力 σ (MPa)",
                  x_suffix="%")
        # legend (2 columns)
        lx, ly = 96, 74
        for i, s in enumerate(sm):
            col = SERIES_COLORS[i % len(SERIES_COLORS)]
            colx = lx + (i % 2) * 230
            coly = ly + (i // 2) * 17
            d.line([(colx, coly + 6), (colx + 16, coly + 6)], fill=col, width=3)
            _text(d, (colx + 22, coly), _fit_text(s["job"], 196, 9), size=9, fill=MUTED)
        for i, s in enumerate(sm):
            col = SERIES_COLORS[i % len(SERIES_COLORS)]
            pref = _prefix_at(s["points"], e)
            _polyline(d, box, xlim, ylim, pref, col, width=2)
            if pref:
                _head(d, box, xlim, ylim, pref[-1][0], pref[-1][1], col, r=4)
        # live readout card
        d.rounded_rectangle([W - 230, 76, W - 40, 100], radius=6, fill=(12, 24, 41), outline=BORDER)
        _text(d, (W - 222, 82), f"当前扫描应变 ε = {e:.2f}%", size=10, fill=ORANGE, bold=True)
        _draw_progress(d, 24, W - 24, H - 32, frac, f"第 {f + 1}/{n_frames} 帧 · 所有曲线同步扫描到共同最大应变")
        frames.append(img)
    data = _save_gif(frames, 105)
    return {
        "data": data, "mime": "image/gif", "width": W, "height": H, "frames": n_frames,
        "duration_ms": 105 * n_frames,
        "note": f"取所有参与作业共同可达到的最大应变 {e_end:.2f}% 作为扫描终点，逐帧绘制各作业曲线头点。",
        "source": "应用实时生成 · 多作业对比曲线",
    }


def _render_race_gif(slims, project_name, kind="sea"):
    from PIL import Image, ImageDraw
    W, H = 760, 440
    sm = _series_map(slims, kind)[:10]
    if len(sm) < 2:
        raise ValueError("至少需要 2 个具有该指标曲线的作业才能生成竞速动画")
    e_end = min(s["points"][-1][0] for s in sm)
    if e_end <= 0:
        raise ValueError("应变范围无效")
    unit = sm[0]["unit"]
    label = "SEA 比吸能" if kind == "sea" else "名义应力 σ"
    top_v = 0.0
    for s in sm:
        p = [v for _, v in s["points"] if _finite(v)]
        if p:
            top_v = max(top_v, max(p))
    top_v = max(top_v, 1e-6)
    n_frames = 34
    frames = []
    cols = 10
    x0, x1 = 250, W - 130
    for f in range(n_frames):
        frac = (f + 1) / n_frames
        e = e_end * frac
        vals = []
        for s in sm:
            v = _interp(s["points"], e) or 0.0
            vals.append((s["job"], max(0.0, v)))
        vals.sort(key=lambda t: t[1], reverse=True)
        peak_now = max([v for _, v in vals] + [1e-9])
        scale_max = max(top_v, peak_now)
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        _text(d, (24, 14), f"{_fit_text(project_name, 380)} · {label}竞速", size=17, fill=TEXT, bold=True)
        _text(d, (24, 38), f"共同对比区间 ε ≤ {e_end:.2f}% · 数值随应变实时插值并自动排序 · 应用内实时生成",
              size=10, fill=MUTED)
        _panel(d, 24, 62, W - 24, H - 44, fill=PANEL)
        d.rounded_rectangle([W - 250, 76, W - 40, 104], radius=8, fill=(12, 24, 41), outline=BORDER)
        _text(d, (W - 240, 84), f"当前应变 ε = {e:.2f}%", size=12, fill=ORANGE, bold=True)
        row_h = 30
        y0 = 108
        for i, (job, v) in enumerate(vals):
            yy = y0 + i * row_h
            col = SERIES_COLORS[i % len(SERIES_COLORS)]
            _text(d, (236, yy + 9), _fit_text(job, 158, 10), size=10, fill=TEXT, anchor="ra")
            w = (x1 - x0) * (v / scale_max) if scale_max > 0 else 0
            d.rounded_rectangle([x0, yy + 4, x0 + max(w, 2), yy + 23], radius=4, fill=col)
            _text(d, (x0 + max(w, 2) + 8, yy + 8), f"{_fmt_val(v, 2)} {unit}", size=10, fill=MUTED)
        _draw_progress(d, 24, W - 24, H - 32, frac, f"第 {f + 1}/{n_frames} 帧 · 最大量程 {_fmt_val(scale_max, 2)} {unit}")
        frames.append(img)
    data = _save_gif(frames, 105)
    return {
        "data": data, "mime": "image/gif", "width": W, "height": H, "frames": n_frames,
        "duration_ms": 105 * n_frames,
        "note": f"在共同应变区间 0–{e_end:.2f}% 内逐帧插值各作业 {label}，条形长度按当前最大值自适应并自动排序。",
        "source": "应用实时生成 · 多作业竞速条形动画",
    }


def _render_overview_keyframes_png(slims, project_name):
    from PIL import Image, ImageDraw
    W, H = 1200, 760
    sm = _series_map(slims, "stress")[:8]
    if len(sm) < 2:
        raise ValueError("至少需要 2 个具有应力—应变曲线的作业才能生成对比关键帧")
    e_end = min(s["points"][-1][0] for s in sm)
    ys = [p[1] for s in sm for p in s["points"] if p[0] <= e_end]
    ylim = _nice_lim(min(ys), max(ys), include_zero=True)
    if min(ys) >= 0:
        ylim = (0.0, ylim[1])
    ylim = (ylim[0], ylim[1] * 1.18)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    _text(d, (30, 18), f"{_fit_text(project_name, 620)} · 多作业曲线关键帧拼图", size=24, fill=TEXT, bold=True)
    _text(d, (30, 52), f"2×2 加载阶段快照 · 共同应变区间 0–{e_end:.2f}% · 应用内实时生成 PNG", size=12, fill=MUTED)
    stages = [0.25, 0.5, 0.75, 1.0]
    cw, ch = 558, 292
    for i, frac in enumerate(stages):
        x0 = 30 + (i % 2) * (cw + 24)
        y0 = 86 + (i // 2) * (ch + 18)
        _panel(d, x0, y0, x0 + cw, y0 + ch, fill=PANEL, outline=BORDER, radius=10)
        _text(d, (x0 + 14, y0 + 10), f"阶段 {i + 1} · 曲线延伸到 ε = {e_end * frac:.2f}%", size=13, fill=ORANGE, bold=True)
        box = (x0 + 64, y0 + 62, x0 + cw - 18, y0 + ch - 40)
        _plot_box(d, box, (0.0, e_end), ylim, xticks=4, yticks=3, x_suffix="%", tick_size=9)
        for j, s in enumerate(sm):
            col = SERIES_COLORS[j % len(SERIES_COLORS)]
            pref = _prefix_at(s["points"], e_end * frac)
            _polyline(d, box, (0.0, e_end), ylim, pref, col, width=2)
            if pref:
                _head(d, box, (0.0, e_end), ylim, pref[-1][0], pref[-1][1], col, r=3)
        # compact legend in upper-left of panel
        lx = x0 + cw - 208
        d.rounded_rectangle([lx - 8, y0 + 44, x0 + cw - 12, y0 + 44 + 14 * min(len(sm), 8) + 10],
                            radius=6, fill=(12, 24, 41), outline=BORDER)
        for j, s in enumerate(sm[:8]):
            ly = y0 + 48 + j * 14
            d.line([(lx, ly + 5), (lx + 12, ly + 5)], fill=SERIES_COLORS[j % len(SERIES_COLORS)], width=2)
            _text(d, (lx + 16, ly), _fit_text(s["job"], 150, 8), size=8, fill=MUTED)
    data = _save_png(img)
    return {
        "data": data, "mime": "image/png", "width": W, "height": H, "frames": 1, "duration_ms": 0,
        "note": "4 个加载阶段的多作业对比曲线快照拼图；可直接插入 PPT 或报告对比不同速度/构型。",
        "source": "应用实时生成 · 对比关键帧 PNG",
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def job_anim_keys_for_caps(caps):
    caps = set(caps or [])
    return [k for k, _t, _e, _d, required in JOB_ANIM_DEFS if any(c in caps for c in required)]


def overview_anim_keys_for_caps(caps_list):
    out = []
    for k, _t, _e, _d, cap in OVERVIEW_ANIM_DEFS:
        if sum(1 for caps in caps_list if cap in (caps or set())) >= 2:
            out.append(k)
    return out


def build_job_animation(a: dict, key: str) -> dict:
    if key not in ANIM_BY_KEY:
        raise ValueError("未知的动画类型：" + str(key))
    if key == "deformation":
        return _render_deformation_gif(a, "deformation")
    if key == "lateral_ux":
        return _render_deformation_gif(a, "ux")
    if key == "poisson_anim":
        return _render_poisson_gif(a)
    if key == "curve_trace":
        return _render_curve_gif(a, "stress_strain")
    if key == "energy_flow":
        return _render_curve_gif(a, "energy")
    if key == "keyframes_deform":
        return _render_keyframes_deform(a, "deformation")
    if key == "keyframes_ux":
        return _render_keyframes_deform(a, "ux")
    if key == "keyframes_curve":
        return _render_keyframes_curve(a)
    raise ValueError("未实现的动画类型：" + str(key))


def build_overview_animation(slims: list, key: str, project_name: str = "") -> dict:
    if key not in OVERVIEW_ANIM_BY_KEY:
        raise ValueError("未知的项目对比动画类型：" + str(key))
    if key == "overview_trace":
        return _render_overview_trace_gif(slims, project_name)
    if key == "overview_stress_race":
        return _render_race_gif(slims, project_name, "stress")
    if key == "overview_sea_race":
        return _render_race_gif(slims, project_name, "sea")
    if key == "overview_keyframes":
        return _render_overview_keyframes_png(slims, project_name)
    raise ValueError("未实现的对比动画类型：" + str(key))