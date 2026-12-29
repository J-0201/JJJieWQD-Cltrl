# 架构说明

## 总览

```text
┌────────────────────────────────────────────────────────────────┐
│  index.html（单文件前端，无外链 CDN）                             │
│  主界面 · 导出中心弹窗 · 意见反馈弹窗 · 底部系统状态栏            │
└───────────────────────────▲────────────────────────────────────┘
                            │ HTTP / JSON（仅监听 127.0.0.1）
┌───────────────────────────┴────────────────────────────────────┐
│  server.py（Python 标准库 ThreadingHTTPServer）                 │
│  /api/health /api/projects /api/system /api/export/*             │
└───────────────┬───────────────────────────────┬────────────────┘
                │                               │
   ┌────────────▼───────────┐       ┌────────────▼──────────────┐
   │ export_engine.py       │       │ 系统探测（CPU/内存/GPU/盘） │
   │ 作业发现 / 能力探测     │       └───────────────────────────┘
   │ 目录树 / 上下文 LRU     │
   └──────┬──────┬───────┬──┘
          │      │       │
┌─────────▼───┐ ┌▼───────────────┐ ┌▼────────────────────────┐
│ analysis_   │ │ animation_     │ │ odb_cloud_engine.py     │
│ charts.py   │ │ engine.py      │ │ 串行 CAE 子进程 + 帧缓存 │
│ 标准库 SVG   │ │ Pillow GIF/PNG │ │ 调用 abaqus_cloud_export │
└─────────────┘ └────────────────┘ └─────────────────────────┘
```

桌面端 `desktop/desktop_app.py` 负责：定位 `projects.json` 与资源目录、启动本地 `server.py` 子进程（等待健康检查）、在 WebView2 窗口中加载 `index.html`，并暴露最小化的 JS 桥（`toggle_fullscreen`、`pick_folder`）。

## 请求链路

1. 前端加载后调用 `/api/projects`、`/api/system`、`/api/projects/current` 等接口刷新页面。
2. 打开导出中心：
   - `GET /api/export/catalog?project=...` → `export_engine.get_context()`（结果按 `(id, path, h0)` 做小容量 LRU 缓存）→ `build_catalog()` 生成分组树与计数。
   - 用户点击条目 → `GET /api/export/preview?project=...&file=<id>` → `select_entries()` → `preview_entry()`：
     - `chart/job|overview/*`：`analysis_charts.render_*` 返回 SVG 文本并内联给前端；
     - `anim/job|overview/*`：`animation_engine.build_*` 返回曲线 GIF/PNG 字节，转为 `data:` URL；
     - `anim/odb/<JOB>/<key>`：`odb_cloud_engine.build_odb_animation()` 启动单个 `abaqus cae noGUI` 子进程只读导出真实云图帧到一次性临时目录，裁切/合成后返回 GIF/PNG 字节并立即删除临时目录；目录构建阶段不启动 Abaqus；
     - `raw/*` 图片/GIF：返回 `type:"media"`，前端用 `<img src="/api/export/asset?...">` 由服务端按 1 MB 分块流式输出原文件；
     - 表格/JSON/文本：在大小限制内生成预览。
3. 用户点击下载：
   - 单选：`GET /api/export/download?files=<id>`；原始文件流式发送，生成类（SVG/GIF/PNG/CSV/JSON/报告）在请求时生成并作为附件返回。
   - 多选：`POST /api/export/download` → `build_zip()` 仅打包所选条目；ZIP 写系统临时文件、发送后立即删除。

## 内存与磁盘策略

- `export_engine._CTX_CACHE`：最多保留少量项目上下文（内含轻量探针与数据汇总），带 TTL，项目切换时不再重新扫描全部目录。
- `analysis_charts._read_numeric_columns(..., keep=...)`：只保留当前绘图所需列；大历史文件按行流式读取。
- `animation_engine`：逐帧绘制单帧并立即写入 GIF 缓冲；Pillow 仅在首次生成动图时导入；帧不落盘。
- `odb_cloud_engine`：主进程不加载 ODB；仅预览/下载真实云图时全局串行启动 1 个 CAE 子进程，按 ODB 大小限制 6–12 帧、限宽导出，超时 240 s 整树终止；一次性临时帧目录在 `finally` 删除；内存仅保留 4 组 PNG 帧 LRU 小缓存，并给子进程设置独立 `TEMP/TMP/TMPDIR` 与工作目录，避免污染应用/项目目录。
- 原始媒体预览与原始文件下载均为流式 I/O（1 MB chunk），不会把大 GIF 整体读入内存；`.odb` 只在用户显式请求真实云图时由 CAE 子进程内部处理，不作为原始文件流式预览。
- 所有预览接口都是只读的；不向项目目录写入任何文件。

## 前端结构（index.html）

- CSS 变量主题、响应式网格（`content-grid`、`hero-grid`、`export-modal`）；
- 导出中心采用三栏/两栏自适应布局：搜索与筛选 → 折叠目录树（默认不铺开）→ 实时预览区；
- 查找优先：`fxCat` / `fxNavGroups` 按“单作业图表 / 项目对比 / 曲线动图与关键帧 / Abaqus 真实云图 / 数据表 / 报告 / 原始文件”组织；搜索默认截断到 24 行并提示继续输入；打开导出中心默认不自动触发真实云图预览（避免无谓启动 CAE），点击真实云图条目才加载并显示“临时导出帧已自动清理”；
- `#sysBar` 固定底部显示 CPU、内存、GPU、显存、温度与所选磁盘剩余空间；
- `.app-bg-watermark` 为 `position:fixed`、`pointer-events:none`、`mix-blend-mode:screen` 的低透明度小字号行楷水印层，不拦截任何点击；`@media print` 隐藏；
- 意见反馈入口位于侧栏底部，弹窗只展示邮箱 `2381845510@qq.com`，提供复制与 `mailto:` 链接，不发送任何后台请求。

## 扩展指南

- **新增静态图表**：在 `analysis_charts.JOB_CHART_DEFS` 或 `OVERVIEW_CHART_DEFS` 增加 `(key, 标题, 说明)`，在 `_job_chart_result` / `overview` 分发中实现渲染并返回 `_job_chart_result(...)`；若需要新数据能力，扩展 `probe_job()` 的 `caps`。
- **新增动图/拼图**：在 `animation_engine.JOB_ANIM_DEFS` 或 `OVERVIEW_ANIM_DEFS` 增加定义并更新 `JOB_ANIM_BY_KEY` / 能力触发函数 `job_anim_keys_for_caps()` 或 `overview_anim_keys_for_caps()`，在 `build_job_animation()` / `build_overview_animation()` 中实现；注意 GIF 必须在内存中生成，不写磁盘。
- **新增真实云图变量**：在 `odb_cloud_engine.ODB_ANIM_DEFS` 增加 `(key, 标题, 扩展名, 说明, Abaqus 变量标识)`，并在 `abaqus_cloud_export.SPECS` 中登记对应 `odbAccess` 变量名（如 `(INVARIANT,'Mises')`、`(COMPONENT,'U1')`）；`export_engine._odb_cloud_items()` 会自动按作业 `.odb` 生成条目，`build_odb_animation()` 按 `gif`/`png(keys)` 合成。不要在主进程导入/加载 ODB。
- **新增原始产物类型**：更新 `export_engine.py` 的 `MEDIA_IMAGE_EXTS` / `MEDIA_GIF_EXTS` / `MEDIA_TOKENS` 与 `server.py` 中 `_serve_asset` 的 MIME 映射。
- 修改后请运行 `python -m unittest discover -s tests -v`（演示项目应生成 67 张静态图 + 16 个曲线动图/拼图），并在含真实 ODB 的作业上手动确认 7 个真实云图条目均可预览/下载、临时目录已清理。