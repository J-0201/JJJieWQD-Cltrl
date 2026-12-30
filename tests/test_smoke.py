# -*- coding: utf-8 -*-
"""Smoke tests for JJJieWQD-Cltrl (run: python -m unittest discover -s tests -v)."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import export_engine  # noqa: E402

DEMO = ROOT / "examples" / "demo_project"
PROJECT = {
    "id": "demo_project",
    "name": "demo_project",
    "path": str(DEMO),
    "height_mm": 6.1,
}


def _all_items(catalog: dict) -> list:
    items = []
    for group in catalog.get("groups", []):
        items.extend(group.get("items", []))
        for sub in group.get("subgroups", []) or []:
            items.extend(sub.get("items", []))
    return items


def _snapshot(path: Path) -> dict:
    snap = {}
    for p in sorted(path.rglob("*")):
        if p.is_file():
            st = p.stat()
            snap[str(p.relative_to(path)).replace("\\", "/")] = (st.st_size, st.st_mtime_ns)
    return snap


class ExportEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ctx = export_engine.get_context(PROJECT, 6.1, refresh=True)
        cls.catalog = export_engine.build_catalog(cls.ctx)
        cls.items = _all_items(cls.catalog)

    def test_catalog_counts(self):
        counts = self.catalog["counts"]
        self.assertEqual(counts["total"], 116)
        self.assertEqual(counts["generated"], 92)
        self.assertEqual(counts["charts"], 67)
        self.assertEqual(counts["animations"], 16)
        self.assertEqual(counts["raw"], 24)
        self.assertEqual(counts["jobs"], 3)
        self.assertEqual(counts["real_odb"], 0)
        self.assertEqual(len(self.items), 116)

    def test_odb_cloud_catalog_without_running_abaqus(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            odb = Path(td) / "DEMO_FAST_3MPS.odb"
            odb.write_bytes(b"fake odb only for catalog discovery")
            fake_ctx = dict(self.ctx)
            fake_ctx["jobs"] = [dict(j, odb_path=str(odb)) for j in self.ctx["jobs"]]
            cat = export_engine.build_catalog(fake_ctx)
            expected = len(fake_ctx["jobs"]) * len(export_engine.odb_cloud.ODB_ANIM_DEFS)
            self.assertEqual(cat["counts"]["real_odb"], expected)
            self.assertEqual(cat["counts"]["animations"], 16)
            group = next(g for g in cat["groups"] if g["id"] == "odb_cloud")
            self.assertEqual(len(group["items"]), expected)
            self.assertTrue(all(it["kind"] == "anim_odb" and it["real_odb"] for it in group["items"]))
            self.assertTrue(all(it["id"].startswith("anim/odb/DEMO_") for it in group["items"]))

    def test_all_static_charts_preview(self):
        ids = [i["id"] for i in self.items
               if i.get("kind") in ("chart_job", "chart_overview")]
        self.assertEqual(len(ids), 67)
        entries = export_engine.select_entries(self.ctx, ids)
        for entry in entries:
            with self.subTest(chart=entry["id"]):
                result = export_engine.preview_entry(self.ctx, entry)
                self.assertEqual(result.get("type"), "svg")
                self.assertIn("<svg", result.get("svg", ""))
                self.assertGreater(len(result["svg"]), 1000)

    def test_animation_and_keyframe_previews(self):
        samples = [
            ("anim/job/DEMO_FAST_3MPS/curve_trace", "gif"),
            ("anim/job/DEMO_FAST_3MPS/poisson_anim", "gif"),
            ("anim/overview/overview_sea_race", "gif"),
            ("anim/job/DEMO_FAST_3MPS/keyframes_curve", "png"),
            ("anim/overview/overview_keyframes", "png"),
        ]
        entries = export_engine.select_entries(self.ctx, [s[0] for s in samples])
        for entry, (_, fmt) in zip(entries, samples):
            with self.subTest(anim=entry["id"]):
                result = export_engine.preview_entry(self.ctx, entry)
                self.assertEqual(result.get("type"), "image")
                data_url = result.get("data_url", "")
                self.assertTrue(data_url.startswith(f"data:image/{fmt};base64,"))
                self.assertGreater(result.get("frames", 0), 8 if fmt == "gif" else 0)
                data, mime, filename = export_engine.render_download(self.ctx, entry)
                self.assertTrue(filename.lower().endswith("." + fmt))
                self.assertEqual(mime, f"image/{fmt}")
                if fmt == "gif":
                    self.assertTrue(data[:6] in (b"GIF89a", b"GIF87a"))
                    self.assertGreater(len(data), 20_000)
                else:
                    self.assertTrue(data.startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertGreater(len(data), 20_000)

    def test_preview_does_not_write_files(self):
        before = _snapshot(DEMO)
        chart = export_engine.preview_entry(self.ctx, export_engine.select_entries(
            self.ctx, ["chart/job/DEMO_FAST_3MPS/stress_strain"])[0])
        anim = export_engine.preview_entry(self.ctx, export_engine.select_entries(
            self.ctx, ["anim/job/DEMO_FAST_3MPS/keyframes_curve"])[0])
        raw = export_engine.preview_entry(self.ctx, export_engine.select_entries(
            self.ctx, ["raw/DEMO_FAST_3MPS_PLATEN_deformation.gif"])[0])
        self.assertEqual(chart.get("type"), "svg")
        self.assertEqual(anim.get("type"), "image")
        self.assertEqual(raw.get("type"), "media")
        after = _snapshot(DEMO)
        self.assertEqual(before, after, "preview must not create, delete or modify project files")


class HttpSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        cls.port = sock.getsockname()[1]
        sock.close()
        env = os.environ.copy()
        env.update({
            "PYTHONUTF8": "1",
            "FEA_CONSOLE_HOME": str(ROOT),
            "FEA_CONSOLE_INDEX": str(ROOT / "index.html"),
            "FEA_CONSOLE_CONFIG": str(ROOT / "projects.example.json"),
            "RHFP_CONSOLE_PORT": str(cls.port),
        })
        cls.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--no-browser"],
            cwd=str(ROOT), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        cls.base = f"http://127.0.0.1:{cls.port}"
        deadline = time.time() + 20
        last_err = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(cls.base + "/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except Exception as exc:  # server still starting
                last_err = exc
                time.sleep(0.2)
        cls.tearDownClass()
        raise RuntimeError(f"server did not start on port {cls.port}: {last_err}")

    @classmethod
    def tearDownClass(cls):
        proc = getattr(cls, "proc", None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    def _get_json(self, path):
        with urllib.request.urlopen(self.base + path, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_health_and_catalog(self):
        health = self._get_json("/api/health")
        self.assertTrue(health.get("ok"))
        self.assertEqual(health.get("version"), "0.5.3")
        catalog = self._get_json("/api/export/catalog?project=demo_project")
        self.assertEqual(catalog["counts"]["charts"], 67)
        self.assertEqual(catalog["counts"]["animations"], 16)

    def test_preview_and_streaming_asset(self):
        from urllib.parse import urlencode
        q = urlencode({"project": "demo_project", "file": "chart/job/DEMO_FAST_3MPS/stress_strain"})
        preview = self._get_json("/api/export/preview?" + q)
        self.assertEqual(preview.get("type"), "svg")
        self.assertIn("<svg", preview.get("svg", ""))
        qa = urlencode({"project": "demo_project", "file": "raw/DEMO_FAST_3MPS_PLATEN_deformation.gif"})
        with urllib.request.urlopen(self.base + "/api/export/asset?" + qa, timeout=20) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers.get("Content-Type"), "image/gif")
            head = resp.read(6)
            self.assertIn(head, (b"GIF89a", b"GIF87a"))
        qp = urlencode({"project": "demo_project", "file": "anim/job/DEMO_FAST_3MPS/keyframes_curve"})
        pv = self._get_json("/api/export/preview?" + qp)
        self.assertEqual(pv.get("type"), "image")
        self.assertTrue(pv.get("data_url", "").startswith("data:image/png;base64,"))


class VelocityBoundaryTests(unittest.TestCase):
    def test_velocity_boundary_is_integrated_with_amplitude(self):
        import server

        inp = """
*AMPLITUDE, NAME=RAMP, DEFINITION=SMOOTH STEP
0., 0., 0.00006, 1., 0.00023, 1.
*STEP
*DYNAMIC, EXPLICIT
, 0.00023
*BOUNDARY, AMPLITUDE=RAMP, TYPE=VELOCITY
RP_TOP, 2, 2, -5000.
*END STEP
"""
        total_t, _smooth, targets, meta = server._scan_inp_tail(inp)
        self.assertAlmostEqual(total_t, 0.00023, places=9)
        self.assertTrue(targets)
        # Velocity -5000 mm/s * integral(amplitude dt)=0.0002 s -> 1.0 mm, NOT 5000 mm (25000 %).
        self.assertAlmostEqual(max(targets), 1.0, places=6)
        self.assertAlmostEqual(meta["velocity_mm_s"], 5000.0, places=6)
        self.assertTrue(meta["amplitude_smooth"])

    def test_displacement_boundary_unchanged(self):
        import server

        inp = "*STEP\n*STATIC\n1., 1.\n*BOUNDARY\nRP_TOP, 2, 2, -0.5\n*END STEP\n"
        _t, _smooth, targets, meta = server._scan_inp_tail(inp)
        self.assertEqual(targets, [0.5])
        self.assertEqual(meta["velocity_mm_s"], 0.0)


class DetailPreviewTests(unittest.TestCase):
    def test_builtin_detail_preview_without_legacy_curve(self):
        import tempfile
        import server

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            history = root / "DEMO_HIST.history.csv"
            history.write_text(
                "time_s,shortening_mm,nominal_strain_pct,load_top_n,load_bot_n,load_avg_n\n"
                "0,0,0,0,0,0\n"
                "0.1,0.5,5.0,8.0,7.8,7.9\n"
                "0.2,1.0,10.0,12.0,11.8,11.9\n",
                encoding="utf-8",
            )
            project = {"id": "tmp_preview", "name": "tmp", "path": td, "height_mm": 10.0}
            builtin = server.detail_builtin_preview(
                project, root, "DEMO_HIST", "", legacy_curve_has_rows=False,
                legacy_metric_has_data=False, h0=10.0,
            )
            self.assertTrue(builtin.get("available"))
            self.assertIn("force_strain", builtin.get("caps", []))
            chart = builtin.get("chart") or {}
            self.assertEqual(chart.get("key"), "force_strain")
            self.assertTrue(chart.get("svg", "").startswith("<svg"))
            self.assertAlmostEqual(builtin["metrics"]["peak_force_N"], 11.9, places=4)
            self.assertIn("DEMO_HIST.history.csv", builtin.get("sources_note", ""))


class DesktopHelperTests(unittest.TestCase):
    def test_safe_save_filename_and_version(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("desktop_app", ROOT / "desktop" / "desktop_app.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.APP_VERSION, "0.5.3")
        self.assertEqual(mod._safe_save_filename(r"..\evil/name.svg"), "name.svg")
        self.assertEqual(mod._safe_save_filename(""), "JJJieWQD-Cltrl_export.bin")
        self.assertEqual(mod._safe_save_filename('a<b>c:d"e|f?g*h'), "abcdefgh")
        self.assertEqual(len(mod._safe_save_filename("x" * 400)), 180)


if __name__ == "__main__":
    unittest.main(verbosity=2)
