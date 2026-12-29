# -*- coding: utf-8 -*-
"""Real Abaqus ODB contour animations for JJJieWQD-Cltrl.

Unlike the curve animations in :mod:`animation_engine` (which draw extracted
data with Pillow), this module asks the locally installed Abaqus/CAE to open a
completed ODB read-only and export actual viewport contour frames
(S, Mises / U, U1 / U, U2 / U, Magnitude / PEEQ).  Frames are PNGs written to
a private temporary directory for the duration of one request, then assembled
into a GIF or keyframe contact sheet in memory and deleted immediately.

Resource policy
---------------
* No Abaqus process is started while scanning projects or opening the catalog.
* At most one Abaqus/CAE export process runs at a time (global lock).
* Frames are down-sampled to a bounded count depending on ODB size, PNGs are
  read once, and only a tiny LRU cache (4 ODB variables max) is retained in
  memory.  The app process never loads ODB arrays.
* The subprocess timeout kills the whole Abaqus process tree; temporary files
  are removed in ``finally``.
"""
from __future__ import annotations

import io
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from functools import lru_cache
from pathlib import Path

# key, title, extension, description, contour variable
ODB_ANIM_DEFS = [
    ("mises", "S, Mises 真实云图动图", "gif",
     "调用本机 Abaqus/CAE 只读打开 ODB，逐帧导出 S, Mises 云图并合成 GIF；保留 Abaqus 原生图例与坐标三轴，非合成示意。",
     "mises"),
    ("u1", "位移 U1 真实云图动图", "gif",
     "Abaqus/CAE 逐帧导出的 U, U1 位移云图（变形后网格）；适合观察侧向收缩/内凹随加载的演化。",
     "u1"),
    ("u2", "位移 U2 真实云图动图", "gif",
     "Abaqus/CAE 逐帧导出的 U, U2（压缩方向）位移云图，观察上压板向下压缩时试件内部的位移梯度。",
     "u2"),
    ("umag", "位移幅值 |U| 真实云图动图", "gif",
     "Abaqus/CAE 逐帧导出的 U, Magnitude 位移幅值云图，可快速定位变形/压溃最剧烈的区域。",
     "umag"),
    ("peeq", "等效塑性应变 PEEQ 真实云图动图", "gif",
     "Abaqus/CAE 逐帧导出的 PEEQ 等效塑性应变云图；仅当该 ODB 含有 PEEQ 场变量时可用。",
     "peeq"),
    ("mises_keys", "S, Mises 云图关键帧拼图", "png",
     "从 S, Mises 真实云图中等间隔抽取最多 6 帧拼成关键帧总览图（PNG），适合直接放进组会/论文。",
     "mises"),
    ("u1_keys", "位移 U1 云图关键帧拼图", "png",
     "从 U, U1 真实云图中等间隔抽取最多 6 帧拼成关键帧总览图（PNG），对比各加载阶段的侧向位移分布。",
     "u1"),
]
ODB_ANIM_BY_KEY = {
    k: {"key": k, "title": t, "ext": e, "desc": d, "var": v}
    for k, t, e, d, v in ODB_ANIM_DEFS
}
VAR_TITLES = {
    "mises": "S, Mises",
    "u1": "U, U1",
    "u2": "U, U2",
    "umag": "U, Magnitude",
    "peeq": "PEEQ",
}

EXPORT_W, EXPORT_H = 840, 560
GIF_TARGET_W = 760
GIF_FOOTER_H = 48
GIF_COLORS = 80
KEY_CELL_W = 480
KEY_HEADER_H = 58
KEY_FOOTER_H = 34
KEY_GAP = 14
KEY_LABEL_H = 28
SUBPROCESS_TIMEOUT_S = 240

BG = (8, 16, 28)
FOOTER_BG = (10, 20, 35)
FOOTER_LINE = (57, 208, 255)
TEXT = (235, 243, 255)
MUTED = (150, 172, 200)

_FRAME_CACHE = OrderedDict()   # key -> manifest dict with png_bytes
_FRAME_CACHE_MAX = 4
_CLOUD_LOCK = threading.Lock()
_CACHE_LOCK = threading.RLock()
_LAST_ERROR = ""


class OdbCloudError(Exception):
    """User-facing error for ODB contour export."""


# ---------------------------------------------------------------------------
# Environment / capability detection
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def find_abaqus_command() -> str:
    """Locate the Abaqus launcher (abaqus.bat / abq2025.bat / ...)."""
    for env_name in ("JJJ_ABAQUS_CMD", "ABAQUS_CMD"):
        value = (os.environ.get(env_name) or "").strip().strip('"')
        if value and Path(value).exists():
            return value
    for name in ("abaqus.bat", "abq2026.bat", "abq2025.bat", "abq2024.bat", "abq2023.bat",
                 "abaqus", "abq2026", "abq2025", "abq2024", "abq2023"):
        found = shutil.which(name)
        if found:
            return found
    for drive in ("C:", "D:", "E:", "F:"):
        for name in ("abaqus.bat", "abq2026.bat", "abq2025.bat", "abq2024.bat", "abq2023.bat"):
            cand = Path(f"{drive}\\SIMULIA\\Commands\\{name}")
            if cand.exists():
                return str(cand)
    return ""


def cloud_capability() -> dict:
    cmd = find_abaqus_command()
    if cmd:
        return {"available": True, "command": cmd, "message": ""}
    return {
        "available": False,
        "command": "",
        "message": "未找到 Abaqus 命令（abaqus.bat / abq2025.bat）。真实云图需要本机安装 Abaqus/CAE；可在启动前设置环境变量 JJJ_ABAQUS_CMD 指向 abaqus.bat。",
    }


def helper_script_path() -> Path:
    home = Path(os.environ.get("FEA_CONSOLE_HOME") or Path(__file__).resolve().parent)
    for base in (home, Path(__file__).resolve().parent):
        p = base / "abaqus_cloud_export.py"
        if p.is_file():
            return p
    return home / "abaqus_cloud_export.py"


def frame_count_for_odb(size_bytes: int) -> int:
    """Bound rendered frame count for large ODBs (time and memory control)."""
    try:
        size_mb = float(size_bytes or 0) / (1024.0 * 1024.0)
    except Exception:
        size_mb = 0.0
    if size_mb > 2000:
        return 6
    if size_mb > 800:
        return 8
    if size_mb > 250:
        return 10
    return 12


def clear_cache():
    """Drop in-memory exported frame cache (called on project/source reset)."""
    with _CACHE_LOCK:
        _FRAME_CACHE.clear()
    try:
        find_abaqus_command.cache_clear()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Abaqus/CAE subprocess export
# ---------------------------------------------------------------------------

def _tail(text: bytes, limit: int = 1600) -> str:
    try:
        s = (text or b"").decode("utf-8", errors="replace")
    except Exception:
        s = ""
    s = s.strip()
    return s[-limit:] if len(s) > limit else s


def _kill_tree(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=8)
    except Exception:
        pass


def _run_cae_export(odb_path: str, var: str, count: int):
    """Run Abaqus/CAE once, return manifest with in-memory PNG bytes."""
    cmd = find_abaqus_command()
    if not cmd:
        raise OdbCloudError(cloud_capability()["message"])
    helper = helper_script_path()
    if not helper.is_file():
        raise OdbCloudError("应用缺少云图导出组件 abaqus_cloud_export.py，请重新安装或检查开源包完整性。")

    tmpdir = tempfile.mkdtemp(prefix="jjj_odb_cloud_")
    proc = None
    started = time.time()
    try:
        env = os.environ.copy()
        env.update({
            "JJJ_CLOUD_OUTDIR": tmpdir,
            "JJJ_CLOUD_ODB": str(odb_path),
            "JJJ_CLOUD_VAR": var,
            "JJJ_CLOUD_FRAME_COUNT": str(int(count)),
            "JJJ_CLOUD_WIDTH": str(EXPORT_W),
            "JJJ_CLOUD_HEIGHT": str(EXPORT_H),
            "TEMP": tmpdir,
            "TMP": tmpdir,
            "TMPDIR": tmpdir,
            "PYTHONUTF8": "1",
        })
        args = [cmd, "cae", "noGUI=" + str(helper)]
        if cmd.lower().endswith((".bat", ".cmd")):
            args = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c"] + args
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.Popen(
            args,
            cwd=tmpdir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
        try:
            out, _ = proc.communicate(timeout=SUBPROCESS_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            raise OdbCloudError(
                "Abaqus/CAE 云图导出超时（>%d 秒）。该 ODB 可能过大或仍在写入；可稍后重试或换较小 ODB。"
                % SUBPROCESS_TIMEOUT_S
            )

        manifest_path = Path(tmpdir) / "manifest.json"
        if not manifest_path.is_file():
            tail = _tail(out, 800)
            raise OdbCloudError(
                "Abaqus/CAE 未生成云图（退出码 %s，%.1fs）。%s"
                % (proc.returncode, time.time() - started, ("日志尾部：" + tail) if tail else "请确认 ODB 已完成求解且可被当前版本 Abaqus 打开。")
            )
        import json
        try:
            info = json.loads(manifest_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            raise OdbCloudError("Abaqus/CAE 云图清单损坏，无法读取。")
        if not info.get("ok"):
            msg = (info.get("error") or "").strip()
            if not msg:
                tb = (info.get("traceback") or "").strip().splitlines()
                msg = tb[-1] if tb else "Abaqus/CAE 导出失败"
            raise OdbCloudError(msg)

        png_bytes = []
        for name in info.get("pngs") or []:
            p = Path(tmpdir) / name
            if not p.is_file() or p.stat().st_size < 200:
                raise OdbCloudError("Abaqus/CAE 云图帧不完整：" + str(name))
            png_bytes.append(p.read_bytes())
        if not png_bytes:
            raise OdbCloudError("Abaqus/CAE 未返回任何云图帧。")
        info["png_bytes"] = png_bytes
        info["crop"] = {
            "x0": int(round(EXPORT_W * 0.016)),
            "y0": int(round(EXPORT_H * 0.060)),
            "x1": EXPORT_W - int(round(EXPORT_W * 0.016)),
            "y1": EXPORT_H - int(round(EXPORT_H * 0.014)),
        }
        info["served_width"] = EXPORT_W
        info["served_height"] = EXPORT_H
        return info
    finally:
        _kill_tree(proc)
        try:
            shutil.rmtree(tmpdir, ignore_errors=True)
        except Exception:
            pass


def _export_frames(odb_path: str, var: str, count: int):
    """Return cached or freshly exported real ODB frames.

    Caller must hold ``_CLOUD_LOCK``.
    """
    p = Path(odb_path)
    if not p.is_file():
        raise OdbCloudError("已找不到该作业的 ODB 文件（可能已被移动或删除）。")
    try:
        st = p.stat()
    except Exception:
        raise OdbCloudError("无法读取 ODB 文件信息。")
    if st.st_size <= 0:
        raise OdbCloudError("ODB 文件为空（0 字节），无法导出真实云图。")
    lck = Path(str(p) + ".lck")
    if lck.exists():
        raise OdbCloudError("该 ODB 仍有 .lck 锁文件，可能正在被 Abaqus 写入；请等作业结束后再生成真实云图。")

    key = (str(p.resolve()), int(st.st_mtime_ns), int(st.st_size), var, int(count))
    with _CACHE_LOCK:
        hit = _FRAME_CACHE.get(key)
        if hit is not None:
            _FRAME_CACHE.move_to_end(key)
            return hit

    info = _run_cae_export(str(p.resolve()), var, count)
    with _CACHE_LOCK:
        _FRAME_CACHE[key] = info
        _FRAME_CACHE.move_to_end(key)
        while len(_FRAME_CACHE) > _FRAME_CACHE_MAX:
            _FRAME_CACHE.popitem(last=False)
    return info


# ---------------------------------------------------------------------------
# Pillow composition (strictly in memory)
# ---------------------------------------------------------------------------

def _pil():
    try:
        from PIL import Image, ImageDraw, ImageFont
        return Image, ImageDraw, ImageFont
    except Exception as exc:
        raise OdbCloudError("缺少 Pillow 图像库，无法合成云图动图；请安装 requirements.txt 中的 Pillow。 (%s)" % exc)


def _font(size, bold=False):
    Image, _ImageDraw, ImageFont = _pil()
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
            return ImageFont.truetype(name, int(size))
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def _fmt_time(t):
    try:
        v = float(t)
    except Exception:
        return "—"
    if v == 0:
        return "0"
    av = abs(v)
    if av < 1e-3 or av >= 1e5:
        return "%.2e" % v
    return ("%.4g" % v)


def _fmt_frame_label(info, seq):
    try:
        fi = int(info["frames"][seq])
        total = int(info.get("total_frames") or 0)
        t = info.get("times", [])[seq] if seq < len(info.get("times", [])) else 0
    except Exception:
        fi, total, t = 0, 0, 0
    return "帧 %d/%d · t=%s s" % (fi + 1, total, _fmt_time(t))


def _crop_view(im, info):
    w, h = im.size
    crop = info.get("crop") or {}
    x0 = int(crop.get("x0", round(w * 0.016)))
    y0 = int(crop.get("y0", round(h * 0.060)))
    x1 = int(crop.get("x1", w - round(w * 0.016)))
    y1 = int(crop.get("y1", h - round(h * 0.014)))
    if x1 <= x0 + 10 or y1 <= y0 + 10:
        return im
    return im.crop((x0, y0, x1, y1))


def _fit_text(draw, text, font, max_w):
    try:
        w = draw.textlength(text, font=font)
    except Exception:
        w = len(text) * 8
    if w <= max_w:
        return text
    s = str(text)
    while len(s) > 1:
        s = s[:-1]
        try:
            if draw.textlength(s + "…", font=font) <= max_w:
                break
        except Exception:
            break
    return s + "…"


def _compose_gif(info, title, width=GIF_TARGET_W, colors=GIF_COLORS):
    Image, ImageDraw, _ImageFont = _pil()
    frames_rgb = []
    for raw in info["png_bytes"]:
        im = Image.open(io.BytesIO(raw))
        im.load()
        im = im.convert("RGB")
        im = _crop_view(im, info)
        if im.width != width:
            nh = max(1, int(round(im.height * width / float(im.width))))
            im = im.resize((width, nh), Image.BILINEAR)
        frames_rgb.append(im)
    if not frames_rgb:
        raise OdbCloudError("没有可合成的云图帧。")
    fw, fh = frames_rgb[0].size
    footer_h = GIF_FOOTER_H
    canvas_w, canvas_h = fw, fh + footer_h
    title_font = _font(15, bold=True)
    small_font = _font(12)
    out_frames = []
    for seq, im in enumerate(frames_rgb):
        canvas = Image.new("RGB", (canvas_w, canvas_h), FOOTER_BG)
        canvas.paste(im, (0, 0))
        d = ImageDraw.Draw(canvas)
        y0 = fh
        d.rectangle([0, y0, canvas_w, y0 + 2], fill=FOOTER_LINE)
        d.rectangle([0, y0 + 2, canvas_w, canvas_h], fill=FOOTER_BG)
        left = "Abaqus ODB 真实云图 · " + title
        right = _fmt_frame_label(info, seq)
        try:
            rw = d.textlength(right, font=small_font)
        except Exception:
            rw = len(right) * 7
        left_max = max(80, canvas_w - rw - 38)
        left = _fit_text(d, left, title_font, left_max)
        d.text((14, y0 + 14), left, font=title_font, fill=TEXT)
        d.text((canvas_w - 14 - rw, y0 + 17), right, font=small_font, fill=MUTED)
        out_frames.append(canvas.convert("P", palette=Image.ADAPTIVE, colors=int(colors)))
    duration = 280 if len(out_frames) >= 6 else 520
    bio = io.BytesIO()
    out_frames[0].save(
        bio, format="GIF", save_all=True, append_images=out_frames[1:],
        duration=duration, loop=0, optimize=True, disposal=2,
    )
    data = bio.getvalue()
    # Keep preview/download small: re-encode once at lower colours if needed.
    if len(data) > 3_000_000 and colors > 56:
        return _compose_gif(info, title, width=width, colors=56)
    if len(data) > 4_500_000 and width > 680:
        return _compose_gif(info, title, width=680, colors=56)
    return data, canvas_w, canvas_h, len(out_frames), duration


def _pick_keyframe_indices(n, limit=6):
    if n <= limit:
        return list(range(n))
    out = []
    for i in range(limit):
        idx = int(round(i * (n - 1) / float(limit - 1)))
        if idx not in out:
            out.append(idx)
    return out


def _compose_keyframes(info, title, var):
    Image, ImageDraw, _ImageFont = _pil()
    n = len(info["png_bytes"])
    idxs = _pick_keyframe_indices(n, 6)
    cols = min(3, len(idxs)) or 1
    rows = (len(idxs) + cols - 1) // cols
    inner_w = 812
    inner_h = 518
    ratio = KEY_CELL_W / float(inner_w)
    cell_img_h = int(round(inner_h * ratio))
    cell_h = cell_img_h + KEY_LABEL_H
    W = cols * KEY_CELL_W + (cols + 1) * KEY_GAP
    body_h = rows * cell_h + (rows - 1) * KEY_GAP
    H = KEY_HEADER_H + body_h + KEY_FOOTER_H
    canvas = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(canvas)

    # Header
    d.rectangle([0, 0, W, KEY_HEADER_H - 4], fill=(11, 22, 39))
    d.rectangle([0, KEY_HEADER_H - 4, W, KEY_HEADER_H], fill=FOOTER_LINE)
    d.text((18, 15), "Abaqus/CAE 真实云图", font=_font(21, bold=True), fill=TEXT)
    hw = d.textlength("Abaqus/CAE 真实云图", font=_font(21, bold=True))
    d.text((24 + hw, 19), "· " + title, font=_font(16), fill=(255, 197, 130))
    sub = "只读逐帧导出 · 非合成示意"
    sw = d.textlength(sub, font=_font(12))
    if W - 18 - sw > 24 + hw + 120:
        d.text((W - 18 - sw, 22), sub, font=_font(12), fill=MUTED)

    label_font = _font(12)
    for k, seq in enumerate(idxs):
        r, c = divmod(k, cols)
        x = KEY_GAP + c * (KEY_CELL_W + KEY_GAP)
        y = KEY_HEADER_H + r * (cell_h + KEY_GAP)
        im = Image.open(io.BytesIO(info["png_bytes"][seq]))
        im.load()
        im = im.convert("RGB")
        im = _crop_view(im, info)
        im = im.resize((KEY_CELL_W, cell_img_h), Image.BILINEAR)
        canvas.paste(im, (x, y))
        d = ImageDraw.Draw(canvas)
        d.rectangle([x, y + cell_img_h, x + KEY_CELL_W, y + cell_h], fill=(16, 30, 50))
        label = _fmt_frame_label(info, seq)
        d.text((x + 8, y + cell_img_h + 6), label, font=label_font, fill=TEXT)
        d.rectangle([x, y, x + KEY_CELL_W - 1, y + cell_h - 1], outline=(38, 64, 98), width=1)

    foot = "真实 Abaqus/CAE 云图 · %s · 数据源：%s · 临时帧已自动清理" % (
        VAR_TITLES.get(var, var), Path(info.get("odb") or "").name)
    foot = _fit_text(d, foot, _font(12), W - 28)
    d.text((14, H - KEY_FOOTER_H + 10), foot, font=_font(12), fill=MUTED)

    bio = io.BytesIO()
    canvas.save(bio, format="PNG", optimize=True)
    return bio.getvalue(), W, H


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def build_odb_animation(odb_path: str, key: str, job: str = "") -> dict:
    """Export real ODB contour frames and return an in-memory GIF/PNG result."""
    if key not in ODB_ANIM_BY_KEY:
        raise OdbCloudError("未知的真实云图类型：" + str(key))
    meta = ODB_ANIM_BY_KEY[key]
    var = meta["var"]
    is_keys = key.endswith("_keys")
    p = Path(odb_path)
    if not p.is_file():
        raise OdbCloudError("该作业没有可用的 ODB 文件，无法导出真实云图。")
    try:
        size = p.stat().st_size
    except Exception:
        size = 0
    count = frame_count_for_odb(size)
    if is_keys:
        count = max(count, 6)

    if not _CLOUD_LOCK.acquire(timeout=180):
        raise OdbCloudError("已有另一个 Abaqus 真实云图任务在导出，请稍候再试。")
    try:
        info = _export_frames(str(p), var, count)
    except OdbCloudError:
        raise
    except Exception as exc:
        raise OdbCloudError("Abaqus/CAE 真实云图导出失败：%s" % exc)
    finally:
        try:
            _CLOUD_LOCK.release()
        except Exception:
            pass

    title = VAR_TITLES.get(var, var)
    nframes = len(info.get("png_bytes") or [])
    total = info.get("total_frames") or nframes
    if is_keys:
        data, w, h = _compose_keyframes(info, title, var)
        note = (
            "从 Abaqus/CAE 直接导出的 %s 真实云图中选取 %d 帧拼成关键帧总览（原始 ODB 共 %s 帧）。"
            "保留 Abaqus 原生云图与图例，按默认变形显示；临时帧已自动清理，预览/下载前不占用项目目录。"
            % (title, min(6, nframes), total)
        )
        return {
            "data": data, "mime": "image/png", "width": w, "height": h,
            "frames": 1, "duration_ms": 0,
            "note": note, "source": "Abaqus/CAE 真实云图 · ODB 只读逐帧导出 · 临时文件已清理",
            "real_odb": True, "job": job, "odb_name": p.name,
        }

    data, w, h, fr, dur = _compose_gif(info, title)
    note = (
        "Abaqus/CAE 直接读取 ODB 并逐帧导出的 %s 真实云图（%d 帧，原始 ODB 共 %s 帧）。"
        "保留 Abaqus 原生图例与坐标三轴，按 Abaqus 默认变形显示；合成后临时帧已自动删除，不占用本地存储。"
        % (title, fr, total)
    )
    return {
        "data": data, "mime": "image/gif", "width": w, "height": h,
        "frames": fr, "duration_ms": dur,
        "note": note, "source": "Abaqus/CAE 真实云图 · ODB 只读逐帧导出 · 临时文件已清理",
        "real_odb": True, "job": job, "odb_name": p.name,
    }