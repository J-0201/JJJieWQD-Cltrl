# JJJieWQD-Cltrl

> **桀桀桀出品** · A local Abaqus console for metamaterial research — monitor jobs, search per-file exports and preview publication-style charts and animations without writing preview artefacts to disk.

![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Web-3a7bd5)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](https://www.python.org/)
[![Version](https://img.shields.io/badge/version-0.7.0-ff9f43)](CHANGELOG.md)
[![License](https://img.shields.io/badge/license-MIT-36d399)](LICENSE)

中文说明请见 [README.md](README.md)。

![Main window](docs/screenshots/main.png)

## Highlights

- **Multi-project workspace** with cached project switching, automatic specimen-height (H0) detection and read-only Abaqus job monitoring.
- **Search-first export center**: collapsed categories, filters, keyword/type/job scope, **per-file checkboxes**, single download or ZIP of only the selected entries. Preview first, download only when you decide — every download opens a native **Save As** dialog defaulting to your Downloads folder with a suggested filename and confirms the saved path and size.
- **Built-in job detail previews**: the job modal's force-curve and metrics tabs now reuse the export analysis engine — history/curve CSV, summary JSON, layer/lateral/PEEQ files and `.sta` are parsed on demand into an in-memory SVG chart (STA energy chart fallback) and scalar metrics without requiring a legacy `extract_results.py` output or writing anything to disk.
- **In-memory preview service**: static charts are computed as SVG in memory; curve GIF animations and PNG keyframe sheets are rendered frame-by-frame with Pillow in memory; raw image/GIF artefacts are streamed inline. Browsing previews leaves **no files** in your project, app, or temp folders. For real ODB contours, a single `abaqus cae noGUI` child process exports viewport frames into a one-shot temp directory that is always deleted in `finally`; disk writes happen only on explicit download, and multi-file ZIPs are deleted after transfer.
- **Metamaterial chart pack** — 18 per-job charts + 13 project comparison charts:
  nominal stress–strain, force–strain, force–displacement, energy components, EA, SEA, energy-absorption efficiency η, KE/IE stability, global/layer-wise dynamic Poisson's ratio, lateral width change, layer strain profiles/heatmaps, PEEQ, load balance, indenter velocity, STA energy, peak/CFE/SEA bar comparisons and SEA–peak-stress Pareto trade-off.
- **Real Abaqus ODB contour animations** — for every job with a non-empty `.odb`, 5 GIFs (`S, Mises`, `U, U1`, `U, U2`, `U, Magnitude`, `PEEQ`) and 2 PNG contact sheets (`S, Mises`, `U, U1`) exported read-only from Abaqus/CAE viewport, preserving native legend and triad. Abaqus is started only on preview/download, one serial child process at a time with frame cap and timeout; the main app never loads ODB arrays.
- **Curve animations & keyframes** — 4 per-job + 4 project-level entries: dynamic Poisson evolution, growing stress–strain curve, cumulative energy flow, curve keyframe sheet, peak-stress and SEA races, multi-job curve sweep and 2×2 overview sheet. Data-curve animations only, never disguised as contours.
- **Host status bar** for CPU / memory / GPU / VRAM / temperature / disk space; full-screen and F11 support; responsive from 1366×768 to 2560×1440.
- **Low-memory design**: lazy column selection, streaming raw I/O, small LRU context cache, no preview files, serial CAE child process with capped frames and a 4-entry PNG frame cache (only for real contours), optional Pillow import for animations.
- **Feedback** from the sidebar (copies **2381845510@qq.com** or opens a `mailto:` draft).

| Export center | Live chart preview |
| --- | --- |
| ![Export center](docs/screenshots/export-center.png) | ![Chart preview](docs/screenshots/chart-preview.png) |

| Live GIF preview | Raw GIF artefact preview |
| --- | --- |
| ![Animation preview](docs/screenshots/animation-preview.png) | ![Raw media preview](docs/screenshots/raw-media-preview.png) |

## Mobile web companion

- Click **📱 手机版** in the desktop sidebar and press **开启局域网访问** to start a temporary LAN listener (free port starting at `8765+1`, override with `RHFP_MOBILE_PORT`) and copy the shown URL such as `http://192.168.1.20:8766/m` into a phone browser on the same Wi-Fi/LAN.
- The phone page lists projects and jobs with live progress, opens a bottom-sheet job detail with overview/control/force-curve tabs, and can pause/resume controlled jobs or freeze/adopt external jobs through the same server-side checks. Abaqus still runs on the PC.
- LAN access is opt-in and stops when the desktop app exits; the default bind is still `127.0.0.1`. Only enable it on a trusted network. CLI users can run `python server.py --lan`.

## Simulation job control

- **Start controlled copies**: create an isolated `console_runs/<new-job>/` copy from any INP, with `*RESTART, WRITE` injected, adjustable `cpus / domains / parallel / mp_mode / memory / gpus / double / priority / affinity (P-core / E-core / custom) / Scratch / extra args`, then pause at the next on-disk checkpoint and resume with `abaqus recover`.
- **External (non-console) jobs**: read-only by default; explicit actions in the job detail “Task Control” tab:
  - **Freeze / unfreeze**: `abaqus suspend` / `abaqus resume` keeps the original process and memory; for old jobs without `restartWrite=ON` this is a process freeze, not a disk checkpoint.
  - **Adopt and pause safely** (when `.com` has `restartWrite:ON`): wait for the next `Restart Number` then `terminate`; resume later with `recover`.
  - **Adopt an interrupted job** with valid checkpoint files and continue from its latest `Restart Number`.
- **Resume limits**: Abaqus/Explicit `recover` cannot increase `cpus`/`domains` or change `parallel`/`mp_mode`; the UI warns and the server validates these limits. CPU affinity, priority, memory/GPU options remain adjustable.

## Quick start

```powershell
git clone <your-fork-url>/JJJieWQD-Cltrl.git
cd JJJieWQD-Cltrl
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item projects.example.json projects.json
python server.py
```

The console starts at `http://127.0.0.1:8765/` (override with `RHFP_CONSOLE_PORT`). `projects.example.json` registers the synthetic `examples/demo_project`, which contains **no real simulation or experimental data**; use “＋ 添加本地项目” to register your own Abaqus project folders.

Run the smoke tests:

```powershell
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

Build the portable Windows desktop executable (WebView2 shell + PyInstaller):

```powershell
pip install -r requirements-desktop.txt
pwsh ./desktop/build_desktop.ps1 -Python "C:\Path\To\python.exe"
```

The executable is written to `dist/JJJieWQD-Cltrl.exe`; prebuilt binaries are not committed to this repository.

## Documentation

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — modules, request flow, memory/disk strategy
- [docs/DATA_FORMATS.md](docs/DATA_FORMATS.md) — recognised files, column aliases, extracted data conventions
- [docs/CHARTS_AND_ANIMATIONS.md](docs/CHARTS_AND_ANIMATIONS.md) — full chart and animation catalogue
- [CHANGELOG.md](CHANGELOG.md) — release history
- [CONTRIBUTING.md](CONTRIBUTING.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) · [SECURITY.md](SECURITY.md)

## Environment variables

| Variable | Purpose |
| --- | --- |
| `RHFP_CONSOLE_PORT` | Local HTTP port (default `8765`) |
| `FEA_CONSOLE_HOME` / `FEA_CONSOLE_INDEX` / `FEA_CONSOLE_CONFIG` | Override resources / `index.html` / `projects.json` |
| `FEA_CONSOLE_DATA_DIR` | Desktop data directory override |
| `JJJ_ABAQUS_CMD` / `ABAQUS_CMD` | Optional path to `abaqus.bat` / `abaqus` used for real ODB contour export |
| `FEA_BUILD_PYTHON` | Python used by `desktop/build_desktop.ps1` |

## Feedback & license

Feedback: **2381845510@qq.com** (sidebar “意见反馈” entry in the app), or open a GitHub Issue with the provided templates. See [SECURITY.md](SECURITY.md) for private reporting.

Licensed under the [MIT License](LICENSE). Copyright (c) 2026 JJJieWQD-Cltrl contributors. Citation metadata is in [CITATION.cff](CITATION.cff).
