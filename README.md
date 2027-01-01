# JJJieWQD-Cltrl

> **桀桀桀出品** · 本地 Abaqus 仿真工作台 —— 把作业监控、受控仿真启停与断点恢复、数据整理和超材料图表预览装进一个轻量桌面应用。

![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20Web-3a7bd5)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](https://www.python.org/)
[![Version](https://img.shields.io/badge/version-0.7.0-ff9f43)](CHANGELOG.md)
[![License](https://img.shields.io/badge/license-MIT-36d399)](LICENSE)

**JJJieWQD-Cltrl** 面向 Abaqus 显式动力学 / 超材料（负泊松比、蜂窝、点阵、吸能结构）课题组：只读扫描本地项目目录，自动识别作业、STA、INP、ODB 与提取数据；可从任意 INP 创建独立受控副本并调节并行参数、绑定性能核，支持带磁盘断点的暂停与 `recover` 续算；在应用内**实时计算并预览 18 类单作业图表、13 类项目对比图表、4 类单作业曲线动图/拼图、4 类项目对比曲线动图/拼图，以及直接从真实 ODB 无界面导出的 Abaqus 云图动图与关键帧拼图**，觉得有用再逐文件下载，绝不把预览产物写进项目目录或磁盘缓存。

![主界面](docs/screenshots/main.png)

## 目录

- [核心特性](#核心特性)
- [受控仿真任务控制](#受控仿真任务控制)
- [预览不落盘：临时预览服务](#预览不落盘临时预览服务)
- [图表与动图](#图表与动图)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [桌面端构建](#桌面端构建)
- [环境变量](#环境变量)
- [目录结构](#目录结构)
- [数据格式与只读声明](#数据格式与只读声明)
- [意见反馈](#意见反馈)
- [贡献与许可](#贡献与许可)

## 核心特性

- **多项目管理**：添加任意本地项目目录，侧栏切换带缓存与切换遮罩；所有项目只登记路径，不搬移文件。
- **H0 自动识别**：从 INP 几何 / STA / 提取摘要自动推断试件初始高度，也可手动覆盖。
- **受控仿真任务控制（启动 / 断点暂停 / 恢复）**：点击顶部「▶ 启动仿真」，选择任意已扫描的 INP 作为模板，在项目中创建独立目录 `console_runs/<新作业名>/` 并复制一份带 `*RESTART, WRITE` 的输入文件后启动 Abaqus；源作业目录完全只读。可调 `cpus`（核数）、`domains`（计算域数）、`parallel=domain|loop`、`mp_mode=threads|mpi`、`threads_per_mpi_process`（每 MPI 进程线程数）、`memory`、`gpus`、`double`、进程优先级、Scratch 目录与高级附加参数；Windows 11 混合架构下支持仅绑定性能核 P-core、仅能效核 E-core 或自定义逻辑核心。暂停时等待下一个断点保存点落盘，再让 Abaqus 正常退出（不丢已保存进度）；之后可沿用参数直接继续，也可调整核数/域数/CPU 绑定后从断点 `recover`。对于不是工作台启动的外部作业，默认只读、不自动操作；用户可在详情「任务控制」显式选择冻结进程（`abaqus suspend/resume`，保留内存，适用于未开启重启动写出的旧作业）、或在检测到重启动写出开启时接管并安全暂停（保存断点后 `recover` 续算），以及接管外部已中断且留有断点的 Explicit 作业继续计算；断点暂停/恢复支持 Abaqus/Explicit（Standard 仅支持正常启动）。
- **既有作业只读监控**：读取 `.sta` / `.msg` / `.log` / 日志，展示运行中作业、增量步、应变与异常；对不是由本工作台启动的作业**默认只读、不自动终止、不删除**，仅在用户于详情「任务控制」显式点击冻结/接管等动作时执行对应控制。
- **底部资源状态栏**：实时采样本机 CPU、内存、GPU、显存、温度、磁盘剩余空间（Windows 下优先读取性能计数器 / nvidia-smi，失败时优雅降级）。
- **查找式导出中心**：默认按“单作业图表 / 项目对比 / 曲线动图与关键帧 / Abaqus 真实云图 / 派生数据表 / 报告与汇总 / 原始文件”折叠；按关键词、图表类型、作业/项目、范围检索；**逐文件勾选**，单选直接下载、多选只打包所选文件为 ZIP。
- **作业详情内置预览**：点击作业打开详情后，「反力曲线」直接由内置分析引擎实时解析历史/曲线 CSV、summary、STA 等生成 SVG 预览（无曲线但有 STA 时显示 STA 能量时程），「指标与模型」自动计算峰值载荷/应力、EA/SEA、KE/IE、动态泊松比、PEEQ 等并注明数据来源；均为内存生成，不落盘。
- **先预览、后下载（自选保存位置）**：点击条目即生成预览（SVG 图表、曲线 GIF 动图、真实云图 GIF、PNG 拼图或流式原始媒体），下载按钮只在用户确认后触发；点击下载先弹出系统原生“另存为”对话框，默认定位到当前用户的“下载”文件夹并预填文件名，保存成功后提示实际路径与大小。
- **超材料专属分析**：名义应力—应变、载荷—应变、能量分量、EA、SEA、吸能效率 η、KE/IE 稳定性、动态泊松比 ν_yx / ν_yz、分层泊松比、层应变热图、PEEQ、CFE、Pareto 权衡图等。
- **Abaqus 真实云图动图（核心特性）**：对项目目录中存在 `.odb` 的作业，应用按需以 `abaqus cae noGUI` 只读逐帧导出原生 viewport 云图，提供 **S, Mises / U, U1 / U, U2 / U, Magnitude / PEEQ 动图**与 **S, Mises / U, U1 关键帧拼图**。保留 Abaqus 原生图例与坐标三轴、默认变形显示；仅在预览或下载时启动单个 CAE 子进程，用完即杀并清理临时帧，应用主进程从不加载 ODB 数组。演示项目不含 ODB，不会出现该分类。
- **曲线动图与关键帧**：由已提取曲线在内存中逐帧生成的动态泊松比演化、应力—应变逐点生长、吸能累积与能量分配堆叠条、曲线关键帧拼图；项目对比含峰值应力/SEA 竞速、曲线同步扫描、2×2 关键帧。纯数据曲线动画，不冒充云图。
- **公平展示**：演示项目中的动画与图表均由合成数据生成，供界面与流程体验使用，不代表真实仿真或论文数据。
- **界面与品牌**：支持窗口全屏 / F11、导出中心贴边满屏、1366×768 至 2560×1440 响应式布局；背景极淡的“桀桀桀出品”行楷水印（不遮挡内容）与暖橙色应用图标。
- **📱 手机版（局域网控制台）**：电脑端侧栏点击「手机版」可一键开启临时局域网访问并复制手机地址（`http://<电脑局域网IP>:<端口>/m`）；手机浏览器即可查看项目/作业进度、详情、内置反力曲线与指标，并直接暂停/恢复受控作业、冻结/接管恢复外部作业。默认不暴露局域网，仅在可信 Wi-Fi 下手动开启。
- **低内存设计**：按需读取与实时生成，预览不缓存大数组、不落盘；真实云图限帧、限宽、串行执行，仅缓存最近 4 组小帧；原始大文件与最终下载均流式传输（桌面端保存对话框确认后由 Python 分块直写磁盘，不构造浏览器 Blob）；仅保留小型上下文 LRU 缓存并在切换项目时更新。

## 受控仿真任务控制

应用对所有已登记项目保持“既有作业只读”：只对通过工作台启动的**独立受控副本**自动执行启动、暂停与恢复；对**外部启动的作业**默认不发送任何命令，仅在用户于详情「任务控制」显式点击冻结 / 接管暂停 / 接管断点时才执行对应动作（见下文第 6 条）。

1. 点击顶部 **▶ 启动仿真**，选择源 INP 作业并填写唯一的新作业名。工作台在 `<项目>/console_runs/<新作业名>/` 创建目录（不覆盖任何已有作业），复制源 INP 并改写为 `<新作业名>.inp`：
   - Abaqus/Explicit 在每个 `*STEP` 的过程卡（如 `*DYNAMIC, EXPLICIT`）及其数据行之后注入 `*RESTART, WRITE, NUMBER INTERVAL=<断点保存点数>, TIME MARKS=NO`；
   - Abaqus/Standard 注入 `*RESTART, WRITE, FREQUENCY=<断点保存点数>`；
   - 相对路径的 `*INCLUDE, INPUT=...` 自动改写为绝对路径，避免副本目录找不到包含文件。
2. 参数面板支持：`cpus` 核数、`domains` 计算域数、`parallel=domain|loop`、`mp_mode=threads|mpi`、`threads_per_mpi_process`、`memory=<MB>mb`、`gpus`、`double=off|explicit|both|constraint`、进程优先级（普通 / 低于普通 / 高于普通 / 高）、Scratch 目录（同时作为子进程 `TEMP/TMP`，默认在运行目录下，避免写 C 盘）、高级附加参数（校验白名单，不能覆盖 `job/input/interactive/recover` 等保留项）。
3. **CPU 绑定**：Windows 11 下通过 `GetSystemCpuSetInformation` 读取逻辑处理器与 `EfficiencyClass`，识别混合架构中的性能核（P-core）与能效核（E-core）。支持自动（不绑定）、仅性能核、仅能效核、自定义逻辑核心；通过 `SetProcessAffinityMask` 应用到 Abaqus 根进程并持续同步到后续派生的求解器子进程（优先级同理）。所选绑定的逻辑处理器数量必须不少于 `cpus`。
4. **暂停并保存断点**：点击暂停后，记录进入“暂停中”，后台线程等待 `.sta` 中出现新的 `Restart Number`（说明断点状态文件已写入磁盘），再调用 `abaqus terminate job=<新作业名>`；进程退出并释放 `.lck` 后状态转为“已暂停”，同时在“控制记录”中保留断点编号与时间。等待超时（默认 1800 秒，可用 `FEA_CONSOLE_PAUSE_WAIT` 调整）不会粗暴杀进程，而是恢复为运行中并提示重试。
5. **继续仿真**：暂停后可“直接继续（沿用当前参数）”或“调整参数并继续”，工作台调用 `abaqus job=<新作业名> recover ... interactive` 从最近保存点续算。恢复前校验 `.abq/.mdl/.pac/.prt/.res/.sel/.stt` 等重启动文件完整性。断点暂停/恢复当前针对 Abaqus/Explicit；Abaqus/Standard 作业可正常启动但不提供断点暂停按钮。
6. **外部作业保护与显式接管**：不是由工作台启动的作业（包括通过脚本/CAE 提交的旧作业）默认只读，工作台不会自动发送 `terminate/suspend` 或修改它们目录里的输入/输出文件；详情「任务控制」提供显式按钮：
   - **冻结进程（保留内存）**：调用 `abaqus suspend job=<作业名>` 冻结外部作业、释放 CPU 但保留进程内存；点击「解冻并继续」调用 `abaqus resume` 原进程继续。适用于启动时未开启 `*RESTART, WRITE`（`.com` 中 `restartWrite:OFF`、`.sta` 无 `Restart Number`）的旧作业；**不是磁盘断点**，关机/进程结束后无法恢复。
   - **接管并安全暂停（保存断点）**：检测到 `.com` 中 `restartWrite:ON` 的外部 Explicit 作业，创建应用控制记录并等待下一个 `Restart Number` 落盘后 `terminate`，状态变为「已暂停」；之后可直接 `recover` 或调整参数续算（恢复时 `cpus/domains` 不可高于暂停前、`parallel/mp_mode` 需保持原值）。
   - **接管断点并继续**：外部 Explicit 作业已停止/被中断但目录里仍有有效重启动文件与断点时，可在详情中接管为「已暂停」并用 `recover` 继续。
   - 未接管的外部作业仍可一键以其 INP 为模板启动独立受控副本（自动注入 `*RESTART, WRITE`）。

控制记录是应用数据目录下很小的 `run_control.json`（只含选项、PID、时间戳、断点摘要与操作历史，不缓存求解数据）。运行目录会额外产生 `<新作业名>.inp` 副本、`.console.log` 与 Abaqus 重启动文件；断点保存点数越多，重启动状态文件越大，请确保项目所在盘有足够空间。

## 手机版访问

- 桌面端侧栏点击 **📱 手机版**，再点 **开启局域网访问**：工作台会临时监听一个空闲局域网端口（默认 `8765+1` 起，可用 `RHFP_MOBILE_PORT` 指定），弹窗里列出的地址可直接复制到手机浏览器打开，例如 `http://192.168.1.20:8766/m`。
- 手机与电脑需连接同一 Wi-Fi / 局域网；**Abaqus 求解仍在电脑上进行**，手机端只负责监控、预览内置反力曲线和发送控制指令（暂停/恢复、冻结/解冻、接管外部作业）。
- 该开关默认关闭，工作台默认只监听 `127.0.0.1`；关闭电脑端应用后手机访问自动失效。同一局域网内的设备都能访问该地址，请仅在可信网络开启。
- 源码/命令行方式可直接运行 `python server.py --lan`（或设置 `FEA_CONSOLE_HOST=0.0.0.0`）以局域网模式启动主服务。

## 预览不落盘：临时预览服务

应用的预览是一条**纯内存临时预览服务**链路：

| 预览类型 | 生成/传输方式 | 是否写入磁盘 |
| --- | --- | --- |
| 静态图表（SVG） | `analysis_charts.py` 在内存计算并返回 SVG 文本 | 否 |
| 曲线动图 / 关键帧（GIF / PNG） | `animation_engine.py` 用 Pillow 逐帧在内存绘制、压缩并返回字节，再以 data URL 交给预览区 | 否 |
| Abaqus 真实云图（GIF / PNG） | `odb_cloud_engine.py` 按需启动 `abaqus cae noGUI` 子进程，把 ODB 逐帧导出到一次性的系统临时目录，Pillow 在内存裁切、拼图/合成后**立即删除整个临时目录**；子进程超时会被整棵进程树终止 | 仅一次性临时帧，`finally` 自动清理，不写项目/应用目录 |
| 原始图片 / GIF 作业产物 | `/api/export/asset` 按 1 MB 分块流式内联读取原文件，不复制、不整体载入内存 | 否（只读原文件） |
| 原始文本 / CSV 表格 | 预览时按需读取，截断/分页逻辑见 `export_engine.py` | 否 |
| 点击“下载” | 先弹出系统原生“另存为”对话框（桌面端由 `DesktopApi.save_export` 调用；默认“下载”文件夹并预填文件名），确认后由桌面进程直接流式写盘；浏览器端用 `showSaveFilePicker` 流式写入 | 是（用户主动选择的位置） |
| 多选打包下载 | 仅在用户确认保存位置后创建一次性 ZIP（仅含所选条目），复制到目标路径后立即删除临时 ZIP | 目标文件 + 自动清理的临时 ZIP |

因此，**浏览、切换、反复预览静态图表与曲线动图不会在项目目录、应用目录或系统临时目录留下图片/GIF 文件**；真实云图导出时的临时帧目录在请求结束即被删除。退出应用即释放内存预览缓存。冒烟测试 `tests/test_smoke.py` 中 `test_preview_does_not_write_files` 会对项目目录做前后快照对比。

## 图表与动图

### 单作业静态图（18 类）

- **力学响应**：名义应力—名义应变、载荷—名义应变、载荷—位移、压头速度—时间、顶底板载荷一致性
- **能量与吸能**：能量分量时程、累计吸能 EA—应变、比吸能 SEA—应变、吸能效率 η—应变、3% 后 KE/IE 稳定性、STA 动能/总能量—时间
- **泊松比与变形**：动态泊松比 ν_yx / ν_yz、分层泊松比 ν_yx、分层泊松比 ν_yz、侧向宽度变化、分层轴向应变分布、层应变演化热图
- **塑性**：最大等效塑性应变 PEEQ—应变

### 项目对比静态图（13 类）

多作业应力—应变 / 载荷—应变 / EA—应变 / SEA—应变 / 动态泊松比曲线对比；峰值应力、峰值载荷、末态 SEA、总吸能 EA、压溃力效率 CFE、3% 后最大 KE/IE、末态动态泊松比柱状对比；SEA—峰值应力 Pareto 权衡散点图。

### 曲线动图与关键帧（单作业 4 类 + 项目对比 4 类，应用实时生成）

| 类型 | 产物 | 说明 |
| --- | --- | --- |
| 动态泊松比演化动图 | GIF | ν_yx、ν_yz 曲线与参考线同步展示 |
| 应力—应变生长动图 | GIF | 曲线逐点生长、当前点读数、峰值/平台标注 |
| 吸能累积与能量分配动图 | GIF | EA 扫描与能量分量动态堆叠条 |
| 曲线关键帧拼图 | PNG | 8 个加载阶段曲线快照拼成 4×2 总览图 |
| 峰值应力 / SEA 竞速动图 | GIF | 项目内各作业条形随应变增长并自动排序 |
| 多作业曲线同步扫描动图 | GIF | 多作业应力—应变同步扫描并标记当前头点 |
| 多作业曲线关键帧拼图 | PNG | 4 个加载阶段的 2×2 对比拼图 |

### Abaqus 真实云图动图（每个含 ODB 作业 7 类）

| 类型 | 产物 | 变量 / 说明 |
| --- | --- | --- |
| 真实云图动图 | GIF | `S, Mises`、`U, U1`、`U, U2`、`U, Magnitude`、`PEEQ` 逐帧导出合成，保留 Abaqus 原生图例与坐标三轴 |
| 真实云图关键帧拼图 | PNG | `S, Mises`、`U, U1` 等间隔帧拼成 3×2 总览图，适合直接放入汇报/论文 |

> 真实云图由本机 `abaqus cae noGUI` 只读打开 ODB，使用 Abaqus 默认变形显示逐帧 `printToFile` 导出，再由 Pillow 裁掉顶部标题条并合成；不重绘、不伪造云图。缺少 Abaqus 的机器仍会列出条目并提示安装/配置 `JJJ_ABAQUS_CMD`，不会崩溃或误启动计算。大 ODB 会自动降帧数（6–12 帧）并在预览后自动清理临时帧。

完整清单、ID 规则与渲染尺寸见 [docs/CHARTS_AND_ANIMATIONS.md](docs/CHARTS_AND_ANIMATIONS.md)。

| 导出中心（默认折叠） | 图表实时预览 |
| --- | --- |
| ![导出中心](docs/screenshots/export-center.png) | ![图表预览](docs/screenshots/chart-preview.png) |

| 动图实时预览 | 原始 GIF 产物流式预览 |
| --- | --- |
| ![动图预览](docs/screenshots/animation-preview.png) | ![原始产物预览](docs/screenshots/raw-media-preview.png) |

## 快速开始

### 环境要求

- Python **3.10+**（开发与测试使用 3.13）
- 预览图表 / 曲线动图需要 `Pillow>=10.0`；不安装 Pillow 时静态图表与 HTTP 控制台仍可用，动图条目会给出明确提示
- Windows 10/11 桌面端需要 WebView2 Runtime（Windows 11 默认自带）
- 可选：本机 Abaqus/CAE 2022–2026（仅用于**真实 ODB 云图**按需导出，命令名 `abaqus` 或 `abaqus.bat`；可用 `JJJ_ABAQUS_CMD` 指定）；演示项目不含 ODB，不需要 Abaqus

### 从源码运行（网页控制台 + 临时预览服务）

```powershell
git clone <your-fork-url>/JJJieWQD-Cltrl.git
cd JJJieWQD-Cltrl
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item projects.example.json projects.json
python server.py
```

启动后自动打开 `http://127.0.0.1:8765/`。`projects.json` 已包含相对路径演示项目 `examples/demo_project`，可立即体验全部图表与动图；随后点击侧栏“＋ 添加本地项目”登记自己的 Abaqus 项目目录。

> 不习惯命令行：双击 `start_console.bat`（要求 `python` 已在 PATH 中）。

### 演示项目

```powershell
python examples/make_demo_project.py   # 重新生成合成演示数据
python server.py --no-browser
```

演示数据全部由 `examples/make_demo_project.py` 合成，**不是**真实试验/论文数据，也**不是**可直接提交求解的 INP。每个演示作业含 `*_curve.csv`、`*.sta`、`*.inp`、`extracted/<job>/` 下的 `summary.json`、`layers.csv`、`peq.csv`、`lateral_frames.json`。另附带两个从生成动图复制的媒体样例（`DEMO_FAST_3MPS_PLATEN_deformation.gif`、`DEMO_FAST_3MPS_PLATEN_keyframes.png`），用于演示“原始作业产物”的流式预览；演示项目没有 ODB，因此“Abaqus 真实云图”分组只在你的真实作业目录中包含 `.odb` 时出现。

## 配置说明

`projects.json` 由应用自动维护，默认位于源码目录旁（桌面端会依次寻找 exe 同目录 / 父目录 / `data/projects.json`，也可用 `FEA_CONSOLE_DATA_DIR` 指定）。格式：

```json
{
  "projects": [
    {
      "id": "demo_project",
      "name": "demo_project",
      "path": "examples/demo_project",
      "height_mm": 6.1,
      "height_source": "INP 几何 · DEMO_MID_0P3MPS.inp / SPECIMEN（Y 向高度）",
      "note": "Synthetic demo project.",
      "added_at": "2026-12-30T00:00:00"
    }
  ]
}
```

- `path` 可以是绝对路径，也可以是**相对 `projects.json` 所在目录**的相对路径。
- `height_mm` 为试件初始高度 H0；可在界面顶部 H0 快捷弹层修改，或添加项目时自动识别。
- 真实项目配置属于个人数据，已被 `.gitignore` 忽略，请勿提交 `projects.json`。

## 桌面端构建

桌面端使用原生 WebView2 窗口（`pywebview`）承载同一套界面，由 PyInstaller 打包为便携单文件 exe：

```powershell
pip install -r requirements-desktop.txt
pwsh ./desktop/build_desktop.ps1 -Python "C:\Path\To\python.exe"
```

产物位于 `dist/JJJieWQD-Cltrl.exe`（默认），并生成 `desktop/app.ico`。脚本参数：

- `-Python`：打包使用的 Python（或设置 `FEA_BUILD_PYTHON`）
- `-DistDir` / `-WorkDir`：输出目录与构建临时目录
- `-AppName`：默认 `JJJieWQD-Cltrl`

> 仓库与源码压缩包不包含已构建 exe；CI 只运行冒烟测试，不发布二进制。

## 环境变量

| 变量 | 作用 |
| --- | --- |
| `RHFP_CONSOLE_PORT` | HTTP 端口，默认 `8765` |
| `FEA_CONSOLE_HOME` | 应用资源目录（默认 `server.py` 所在目录） |
| `FEA_CONSOLE_INDEX` | 指定 `index.html` 路径 |
| `FEA_CONSOLE_CONFIG` | 指定 `projects.json` 路径 |
| `FEA_CONSOLE_DATA_DIR` | 桌面端选择数据目录（优先于自动探测） |
| `ABAQUS_CMD` | 可选：Abaqus 命令路径（仅用于环境探测/显示） |
| `JJJ_ABAQUS_CMD` | 可选：真实 ODB 云图导出使用的 Abaqus 命令路径（优先于自动探测） |
| `ABAQUS_PROJECT_DIR` / `ABAQUS_ARCHIVE_DIR` | 可选：默认项目/归档目录提示 |
| `FEA_BUILD_PYTHON` | `build_desktop.ps1` 的 Python 路径 |

## 目录结构

```text
JJJieWQD-Cltrl/
├─ server.py                  # 标准库 HTTP 服务、只读项目/作业 API、系统状态、预览与下载路由
├─ export_engine.py           # 作业发现、数据能力探测、目录条目、预览与单/多选下载
├─ analysis_charts.py         # 纯标准库超材料图表引擎（18 单作业 + 13 项目对比，SVG）
├─ animation_engine.py        # Pillow 内存曲线动图与关键帧拼图引擎（4 单作业 + 4 项目对比）
├─ odb_cloud_engine.py        # 真实 Abaqus ODB 云图：CAE 子进程逐帧导出、内存裁切合成 GIF/PNG
├─ abaqus_cloud_export.py     # 由 odb_cloud_engine 交给 abaqus cae noGUI 执行的只读导出脚本
├─ index.html                 # 单文件前端（无外链资源；深色工作台 + 背景水印）
├─ start_console.bat          # Windows 源码启动脚本
├─ desktop/                   # WebView2 桌面壳、图标生成与 PyInstaller 构建脚本
├─ examples/                  # 合成演示数据与生成器（勿当作真实仿真数据）
├─ tests/                     # unittest 冒烟测试
├─ docs/                      # 架构、数据格式、图表/动图清单、截图
├─ .github/                   # CI 工作流与 Issue / PR 模板
├─ LICENSE                    # MIT
├─ CITATION.cff               # 学术引用元数据
└─ CHANGELOG.md               # 版本记录
```

## 数据格式与只读声明

应用只读取项目目录内文件，不会改写 INP/ODB/CSV/STA，也不会远程上传。识别的典型文件：

- `<job>.sta`：Abaqus 状态文件（动能 / 总能量稳定性解析）
- `<job>.inp`：仅解析试件包围盒与截面，用于推断 H0 / 初始截面积
- `<job>.odb`：只读识别并列入原始文件；仅当你点击“Abaqus 真实云图”条目时才由独立 CAE 子进程逐帧读取导出，主进程不加载其数组
- `<job>_curve.csv` 或 `<job>.history.csv`：主曲线（时间、压缩位移、名义应变、顶/底板载荷、速度、`ALLIE`/`ALLKE`/`ALLPD` 等能量列）
- `extracted/<job>/<job>_summary.json`：试件高度、初始面积、质量等
- `extracted/<job>/<job>_layers.csv`、`*_peeq.csv`、`*_lateral_frames.json`：分层应变/泊松比、PEEQ、侧向帧
- 作业目录中与作业同名或带常见关键词的 PNG / JPG / GIF：作为原始作业产物**直接流式预览**（不重新渲染、不改写）

列名别名、单位约定与示例见 [docs/DATA_FORMATS.md](docs/DATA_FORMATS.md)。

## 意见反馈

- 邮箱：**2381845510@qq.com**
- 应用侧栏底部“意见反馈”入口可直接复制邮箱或唤起邮件客户端；欢迎附上问题截图、作业名与数据文件类型。
- GitHub 上可通过 [Issues](../../issues) 提交问题；安全相关内容请按 [SECURITY.md](SECURITY.md) 私下联系，不要公开敏感项目数据。

![意见反馈](docs/screenshots/feedback.png)

## 贡献与许可

欢迎提交 Issue / PR！开始前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)、[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) 与 [SECURITY.md](SECURITY.md)。

- 许可证：[MIT](LICENSE)
- 版权：Copyright (c) 2026 JJJieWQD-Cltrl contributors
- 品牌标语：**桀桀桀出品** · 专注 · 高效 · 本地仿真
- 引用：科研使用请参考 [CITATION.cff](CITATION.cff)