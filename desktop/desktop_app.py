# -*- coding: utf-8 -*-
"""JJJieWQD-Cltrl - Windows desktop shell for the local Abaqus console.

Starts the existing standard-library HTTP backend in a background thread and
presents index.html inside a native WebView2 window. No external browser tab is
required. Project configuration is stored next to the executable (portable
data directory) with a fallback to %LOCALAPPDATA% if that location is read-only.
"""
from __future__ import annotations

import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

APP_NAME = "JJJieWQD-Cltrl"
APP_TITLE = "JJJieWQD-Cltrl · Abaqus 本机工作台"
APP_VERSION = "0.7.0"
APP_USER_MODEL_ID = "JJJieWQD.Cltrl.Desktop.0.7.0"
REQUIRED_SERVER_VERSION = "0.7.0"
DEFAULT_PORT = 8765


def resource_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    here = Path(__file__).resolve().parent
    # Source checkout: desktop_app.py lives in desktop/, while index.html lives
    # in the repository root.
    return here.parent if (here.parent / "index.html").exists() else here


def executable_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    here = Path(__file__).resolve().parent
    return here.parent if (here.parent / "index.html").exists() else here


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except Exception:
        return False


def choose_data_dir() -> Path:
    candidates = []
    if os.environ.get("FEA_CONSOLE_DATA_DIR"):
        candidates.append(Path(os.environ["FEA_CONSOLE_DATA_DIR"]))
    candidates.append(executable_dir() / "data")
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    candidates.append(Path(local) / "JJJieWQD-Cltrl")
    for candidate in candidates:
        if _is_writable_dir(candidate):
            return candidate
    return Path.cwd()


def show_error(message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, message, APP_NAME, 0x10)
    except Exception:
        pass


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def server_health(port: int, timeout: float = 0.8):
    """Return the /api/health payload, or None when this port is not our server."""
    try:
        with _NO_PROXY_OPENER.open(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, dict) and data.get("ok") else None
    except Exception:
        return None


def health_ok(port: int, timeout: float = 0.8) -> bool:
    data = server_health(port, timeout)
    return bool(data and str(data.get("version") or "") == REQUIRED_SERVER_VERSION)


def prepare_environment() -> tuple[Path, Path, Path]:
    resources = resource_dir()
    data_dir = choose_data_dir()
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    index_file = resources / "index.html"
    explicit_config = os.environ.get("FEA_CONSOLE_CONFIG")
    if explicit_config:
        config_file = Path(explicit_config)
    elif not os.environ.get("FEA_CONSOLE_DATA_DIR"):
        # Share a registry with the web console / source checkout when present:
        #   dist/JJJieWQD-Cltrl.exe next to repo/projects.json
        #   portable folder next to repo/abaqus_console/projects.json
        exe_dir = executable_dir()
        shared = [
            exe_dir / "projects.json",
            exe_dir.parent / "projects.json",
            exe_dir.parent / "abaqus_console" / "projects.json",
            exe_dir.parent / "JJJieWQD-Cltrl" / "projects.json",
        ]
        config_file = next((p for p in shared if p.exists()), data_dir / "projects.json")
    else:
        config_file = data_dir / "projects.json"
    if not config_file.exists():
        for seed in (resources / "projects.json", executable_dir() / "projects.json"):
            if seed.exists():
                try:
                    shutil.copyfile(seed, config_file)
                    break
                except Exception:
                    pass

    os.environ["FEA_CONSOLE_HOME"] = str(resources)
    os.environ["FEA_CONSOLE_INDEX"] = str(index_file)
    os.environ["FEA_CONSOLE_CONFIG"] = str(config_file)
    # Tiny run-control records belong in the writable data directory, never in
    # the PyInstaller temp dir or next to the read-only source tree.
    os.environ.setdefault("FEA_CONSOLE_STATE_DIR", str(data_dir))
    os.environ.setdefault("PYTHONUTF8", "1")
    return resources, data_dir, config_file


def start_backend(preferred_port: int):
    """Return (port, httpd_or_None, reused_existing_server)."""
    if health_ok(preferred_port):
        return preferred_port, None, True

    import server  # imported after env paths are configured

    if not server.INDEX_FILE.exists():
        raise RuntimeError(f"界面文件缺失：{server.INDEX_FILE}")

    ports = [preferred_port] + [p for p in range(DEFAULT_PORT, DEFAULT_PORT + 12) if p != preferred_port]
    last_error = None
    for port in ports:
        # Never take over an unrelated healthy console discovered on another port.
        if port != preferred_port and health_ok(port, timeout=0.25):
            last_error = OSError(f"端口 {port} 已被现有控制台占用")
            continue
        try:
            httpd = server.ThreadingHTTPServer((os.environ.get("FEA_CONSOLE_HOST") or "127.0.0.1", port), server.Handler)
        except OSError as exc:
            last_error = exc
            continue
        httpd.daemon_threads = True
        thread = threading.Thread(target=httpd.serve_forever, name="fea-console-http", daemon=True)
        thread.start()
        try:
            server.warm_caches_async()
        except Exception:
            pass
        for _ in range(40):
            if health_ok(port, timeout=0.4):
                return port, httpd, False
            time.sleep(0.1)
        httpd.shutdown()
        httpd.server_close()
        last_error = RuntimeError("本机服务启动后未通过健康检查")
    raise RuntimeError(f"无法启动本机控制台服务：{last_error}")


def _downloads_dir() -> Path:
    """Best-effort Windows Downloads folder, with a portable fallback."""
    try:
        import winreg

        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        )
        try:
            value, _ = winreg.QueryValueEx(key, "{374DE290-123F-4565-9164-39C4925E467B}")
        finally:
            winreg.CloseKey(key)
        expanded = Path(os.path.expandvars(str(value)))
        if expanded.exists():
            return expanded
    except Exception:
        pass
    candidate = Path.home() / "Downloads"
    return candidate if candidate.exists() else Path.home()


def _safe_save_filename(name: str) -> str:
    """Keep only a safe basename for the Save dialog's suggested name."""
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    base = "".join(ch for ch in base if ch not in '<>:"/\\|?*' and ord(ch) >= 32)
    base = base.strip(". ")
    return base[:180] or "JJJieWQD-Cltrl_export.bin"


class DesktopApi:
    """JavaScript bridge exposed to the WebView2 page as window.pywebview.api."""

    def __init__(self) -> None:
        self._window = None

    def _bind(self, window) -> None:
        self._window = window

    def toggle_fullscreen(self) -> dict:
        """Toggle the native desktop window between fullscreen and windowed."""
        window = self._window
        if window is None:
            return {"ok": False, "error": "桌面窗口尚未就绪"}
        try:
            window.toggle_fullscreen()
            return {"ok": True}
        except Exception as exc:
            logging.exception("Toggle fullscreen failed")
            return {"ok": False, "error": str(exc)}

    def pick_folder(self) -> dict:
        """Open the native Windows folder picker owned by the desktop window."""
        window = self._window
        if window is None:
            return {"path": "", "error": "桌面窗口尚未就绪"}

        result = {"path": "", "error": ""}

        def _show() -> None:
            try:
                import webview

                initial = executable_dir().parent
                if not initial.exists():
                    initial = executable_dir()
                picked = window.create_file_dialog(
                    webview.FileDialog.FOLDER,
                    directory=str(initial),
                )
                if picked:
                    result["path"] = os.fspath(picked[0])
            except Exception as exc:
                result["error"] = str(exc)
                logging.exception("Native folder dialog failed")

        try:
            native = getattr(window, "native", None)
            if native is not None:
                # Run the WinForms dialog on the GUI thread and make it owned by
                # the app window, so it opens in front instead of behind WebView2.
                from System import Action

                native.Invoke(Action(_show))
            else:
                _show()
        except Exception as exc:
            result["error"] = str(exc)
            logging.exception("Could not invoke native folder dialog")
        return result

    def save_export(self, project_id: str, file_ids: list, suggested_name: str = "") -> dict:
        """Show the native Save As dialog (default: Downloads) and save selected exports.

        The write happens inside this desktop process: raw files and ZIP archives
        are streamed straight to disk with shutil.copyfile (no large browser Blob),
        so memory stays low and the user explicitly picks the destination path.
        """
        window = self._window
        if window is None:
            return {"ok": False, "error": "桌面窗口尚未就绪"}
        ids = [str(x).strip() for x in (file_ids or []) if str(x).strip()]
        if not ids:
            return {"ok": False, "error": "请至少勾选一个文件"}
        suggested = _safe_save_filename(suggested_name or "JJJieWQD-Cltrl_export.bin")
        downloads = _downloads_dir()
        picked = {"path": "", "error": ""}

        def _show() -> None:
            try:
                import webview

                picked_raw = window.create_file_dialog(
                    webview.FileDialog.SAVE,
                    directory=str(downloads),
                    save_filename=suggested,
                )
                if isinstance(picked_raw, str):
                    picked["path"] = picked_raw
                elif picked_raw:
                    picked["path"] = os.fspath(picked_raw[0])
            except Exception as exc:
                picked["error"] = str(exc)
                logging.exception("Native save dialog failed")

        try:
            native = getattr(window, "native", None)
            if native is not None:
                from System import Action

                native.Invoke(Action(_show))
            else:
                _show()
        except Exception as exc:
            logging.exception("Could not invoke native save dialog")
            return {"ok": False, "error": str(exc)}
        if picked["error"]:
            return {"ok": False, "error": picked["error"]}
        if not picked["path"]:
            return {"ok": True, "cancelled": True}
        dest = Path(picked["path"])
        try:
            import export_engine
            import server

            project = server.get_project(str(project_id or ""))
            if not project:
                raise ValueError("未找到项目，请刷新后重试")
            h0 = server.parse_h0(Path(project["path"]), project)
            ctx = export_engine.get_context(project, h0)
            entries = export_engine.select_entries(ctx, ids)
            if dest.exists() and dest.is_dir():
                raise ValueError("保存位置是一个文件夹，请选择文件名")
            dest.parent.mkdir(parents=True, exist_ok=True)
            if len(entries) == 1:
                entry = entries[0]
                if entry["kind"] == "raw":
                    src = Path(entry["path"])
                    if not src.is_file():
                        raise FileNotFoundError("原始文件已不存在：" + entry["filename"])
                    if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dest)):
                        raise ValueError("不能覆盖项目里的原始文件，请另选保存位置")
                    shutil.copyfile(src, dest)
                    size = dest.stat().st_size
                else:
                    data, _ctype, _filename = export_engine.render_download(ctx, entry)
                    dest.write_bytes(data)
                    size = len(data)
            else:
                tmp_path = None
                try:
                    tmp_path, _zip_name = export_engine.build_zip(ctx, entries)
                    shutil.copyfile(tmp_path, dest)
                    size = dest.stat().st_size
                finally:
                    if tmp_path:
                        try:
                            os.unlink(tmp_path)
                        except Exception:
                            pass
            logging.info("Export saved to %s (%s bytes, %d file id(s))", dest, size, len(ids))
            return {
                "ok": True, "saved": True, "path": str(dest),
                "name": dest.name, "size": int(size),
            }
        except Exception as exc:
            logging.exception("Saving export failed")
            return {"ok": False, "error": str(exc) or "保存失败"}


def launch_edge_fallback(url: str, data_dir: Path) -> None:
    edge_candidates = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    ]
    edge = next((p for p in edge_candidates if p.exists()), None)
    if edge:
        profile = data_dir / "edge_app_profile"
        proc = subprocess.Popen([
            str(edge), f"--app={url}", f"--user-data-dir={profile}",
            "--window-size=1440,940", "--no-first-run", "--no-default-browser-check",
        ])
        proc.wait()
    else:
        import webbrowser
        webbrowser.open(url)


def skin_native_titlebar(title: str, timeout: float = 8.0) -> bool:
    """Switch the Windows title bar to a dark caption matching the app UI."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi
        target_pid = os.getpid()
        found = {"hwnd": None}

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _enum_proc(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                pid = wintypes.DWORD()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value != target_pid:
                    return True
                buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buf, 512)
                text = buf.value or ""
                if text == title or ("JJJieWQD" in text):
                    found["hwnd"] = hwnd
                    return False
            except Exception:
                pass
            return True

        deadline = time.time() + timeout
        while time.time() < deadline:
            user32.EnumWindows(_enum_proc, 0)
            if found["hwnd"]:
                break
            time.sleep(0.15)
        hwnd = found["hwnd"]
        if not hwnd:
            return False

        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        applied = False
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win10 20H1+ / older)
            if dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark)) == 0:
                applied = True
                break
        # Win11 22H2+ caption/border/text colors; silently ignored on older Windows.
        for attr, color in ((35, 0x001F1107), (36, 0x00FFF5ED), (34, 0x0030180C)):
            value = ctypes.c_uint32(color)
            try:
                dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value), ctypes.sizeof(value))
            except Exception:
                pass
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)  # NOMOVE|NOSIZE|NOZORDER|FRAMECHANGED
        return applied
    except Exception:
        logging.debug("Dark titlebar skin skipped", exc_info=True)
        return False


def main() -> int:
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass

    resources, data_dir, config_file = prepare_environment()
    log_file = data_dir / "logs" / "desktop.log"
    logging.basicConfig(
        filename=str(log_file), level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s", encoding="utf-8",
    )
    logging.info("Starting %s %s (frozen=%s, data=%s)", APP_NAME, APP_VERSION, getattr(sys, "frozen", False), data_dir)

    httpd = None
    try:
        preferred = int(os.environ.get("RHFP_CONSOLE_PORT") or DEFAULT_PORT)
        port, httpd, reused = start_backend(preferred)
        url = f"http://127.0.0.1:{port}/"
        logging.info("Backend ready: %s (reused=%s, config=%s)", url, reused, config_file)

        icon_path = resources / "app.ico"
        use_webview = os.environ.get("FEA_CONSOLE_FORCE_EDGE", "") != "1"
        if use_webview:
            try:
                import webview

                api = DesktopApi()
                window = webview.create_window(
                    APP_TITLE, url,
                    js_api=api,
                    width=1440, height=940,
                    min_size=(1080, 700),
                    background_color="#07111f",
                    confirm_close=False,
                    text_select=True,
                    zoomable=True,
                )
                api._bind(window)
                webview.start(
                    func=skin_native_titlebar,
                    args=(APP_TITLE,),
                    gui="edgechromium",
                    debug=False,
                    private_mode=False,
                    storage_path=str(data_dir / "webview"),
                    icon=str(icon_path) if icon_path.exists() else None,
                )
                logging.info("WebView window closed normally")
            except Exception:
                logging.exception("WebView2 launch failed, falling back to Edge app window")
                launch_edge_fallback(url, data_dir)
        else:
            launch_edge_fallback(url, data_dir)
    except Exception as exc:
        logging.exception("Desktop startup failed")
        show_error(f"{APP_NAME} 启动失败：\n{exc}\n\n日志：{log_file}")
        return 1
    finally:
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
