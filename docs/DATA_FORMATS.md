# 数据格式与识别约定

对既有作业只做**只读**解析：不会改写或重新生成原作业目录内的 INP / ODB / STA / CSV / JSON 文件。只有用户主动通过「启动仿真」创建的受控副本会在 `<项目>/console_runs/<新作业名>/` 下生成独立输入副本、重启动输出与控制记录；对不是工作台启动的外部作业，默认只读，仅在用户显式点击「冻结进程（保留内存）」「接管并安全暂停」「接管断点并继续」时由 Abaqus 自身或 `recover` 写入其运行目录，工作台不会改写其 INP。下文为当前版本（0.7.1）实际支持的来源约定。

## 1. 作业发现

- 项目根目录含 `.sta` / `.inp` / `.odb` 的目录会被扫描；当根目录本身含这些文件时优先按根目录识别，否则递归（最多 `MAX_SCAN_DEPTH` 层，跳过 `archive`、`snapshot`、`__pycache__` 等目录）。
- 仅有 `extracted/<job>/` 下 CSV / JSON 的作业（没有 INP/STA/ODB）也会被识别为“提取结果作业”。
- 作业名需匹配 `JOB_NAME_RE`（字母开头，由字母/数字/下划线/点/连字符组成）。
- 项目根目录的 `*metrics*.csv` 会被当作**指标明细表**，按 `job` 列关联到各作业（用于 `mass_g`、`area_mm2` 等字段兜底）。

## 2. 结果文件来源（按作业名 `<job>`）

| 文件 | 位置 | 用途 |
| --- | --- | --- |
| `<job>.sta` | 作业目录 | STA 状态解析（动能/总能量） |
| `<job>_curve.csv` | 作业目录 | 传统曲线主文件 |
| `<job>.history.csv` 或 `extracted/<job>/*_history.csv` | 作业目录 | 新提取历史曲线 |
| `*_summary.json` | `extracted/<job>/` | 高度、截面积、质量等元数据 |
| `*_layers.csv` | `extracted/<job>/` | 分层应变与增量泊松比 |
| `*_peeq.csv` | `extracted/<job>/` | PEEQ 峰值历史 |
| `*_lateral_frames.json` | `extracted/<job>/` | 侧向帧：ν/N、宽度变化、Ux 驱动 |
| `<job>.msg` / `.dat` / `.log` / `.inp` / `.odb` / 其他同名 CSV | 作业目录 | 在“原始文件”中逐个列出，可勾选下载 |

`extracted/` 也会在项目根目录、作业目录、`results/`、`post/` 下寻找，并兼容带作业名前缀的子目录名（最多 8 个候选）。精确逻辑见 `analysis_charts.discover_job_sources()`。

## 3. 主曲线列名别名

列名大小写不敏感。`analysis_charts._map_main_columns()` 识别的规范语义：

| 语义 | 可识别的列名（示例） |
| --- | --- |
| 时间 | `time_s`, `time`, `time_sec` |
| 压缩位移 / 缩短量 | `shortening_mm`, `u2_top_mm`, `displacement_mm`, `compression_mm`, `u2_mm` |
| 名义应变（%） | `nominal_strain_pct`, `strain_pct`, `global_strain_pct`, `axial_strain_pct` |
| 顶板载荷 (N) | `load_top_n`, `rf2_top_n`, `top_rf2_n`, `force_top_n`, `top_force_n`, `top_load_n` |
| 底板载荷 (N) | `load_bot_n`, `load_bottom_n`, `bottom_rf2_n`, `rf2_bot_n`, `force_bottom_n`, `bot_force_n`, `bottom_force_n` |
| 平均载荷 (N) | `load_avg_n`, `force_avg_n`, `average_force_n`, `avg_force_n` |
| 加载速度 (mm/s) | `v2_top_mm_s`, `velocity_mm_s`, `v_top_mm_s`, `v2_mm_s` |
| 能量列 | 任意 `ALL*` / `ETOTAL`，可带 `_mj` / `_j` / `_kj` 单位后缀（如 `ALLIE`、`ALLKE`、`ALLPD`、`allse_j`） |

示例表头（来自合成演示项目，仅作格式示意）：

```csv
time_s,shortening_mm,nominal_strain_pct,load_top_n,load_bot_n,load_avg_n,v2_top_mm_s,ALLIE,ALLKE,ALLPD,ALLSE,ALLAE,ALLVD,ALLWK
0,0,0,0,0,0,-3000,1e-06,4e-10,6.6e-07,2.4e-07,2e-08,6e-08,0
```

- 若缺少 `nominal_strain_pct`，则由压缩位移 / H0 换算。
- 名义应力需要初始截面积 `area_mm2`（见下）；SEA 需要质量 `mass_g` 与位移。
- 能量列同一类别只取一次（`ALLIE` 与子项 `ALLPD/ALLSE/ALLKE/...` 不重复叠加）。

## 4. 元数据

`extracted/<job>/<job>_summary.json` 示例：

```json
{
  "job": "DEMO_FAST_3MPS",
  "nominal_height_mm": 6.1,
  "nominal_area_mm2": 100.0,
  "mass_g": 0.732,
  "density_t_mm3": 1.2e-09,
  "loading_speed_mm_s": 3000.0
}
```

- 高度别名：`nominal_height_mm`、`height_mm` 或 `parameters.height_mm` / `parameters.H0` / `parameters.H0_mm`。
- 面积别名：`nominal_area_mm2`、`area_mm2`、`initial_area_mm2`，也可来自指标 CSV 或 INP 截面包围盒推断（`infer_inp_area`）。
- 质量别名：`mass_g`、`specimen_mass_g`。
- 也可在 `<job>.inp` 中提供 `*Part`/`*Instance` 节点坐标，由应用推断高度与截面积（演示 INP 含 `*Part, name=SPECIMEN` 与 `*Instance, name=SPECIMEN-1`）。

## 5. 分层与泊松数据

### `*_layers.csv`

必需列：`global_strain_pct`、`layer_from_bottom`；可选 `ey`、`ex`、`ez`、`nu_yx_inc`、`nu_yz_inc`、`time_s`。

```csv
global_strain_pct,layer_from_bottom,ey,ex,ez,nu_yx_inc,nu_yz_inc,time_s
0.000,1,-0.000000,-0.000000,-0.000000,-0.13440,-0.03800,0
```

- `layer_from_bottom` 唯一值数量 ≥2 → 层应变分布 / 泊松比分层曲线；
- `ey` 有效行 ≥2 → 层应变热图；
- `nu_yx_inc` / `nu_yz_inc` 有效行 ≥2 → 对应分层泊松比曲线。初始段（<1% 应变）和极端增量会被自动剔除。

### `*_lateral_frames.json`

顶层为 `frames` 数组，每帧字段：

```json
{
  "time_s": 0.0,
  "axial_strain": 0.0,
  "nu_yx": -0.14,
  "nu_yz": -0.04,
  "eps_x": 0.0,
  "eps_z": 0.0,
  "width_x_change_mm": 0.0,
  "width_z_change_mm": 0.0
}
```

- 有 `nu_yx` / `nu_yz` → 全局动态泊松比曲线与相关动图；
- 有 `width_x_change_mm` 或 `eps_x` → 侧向宽度变化静态图（曲线动画不再根据侧向宽度合成几何示意）。

### `*_peeq.csv`

必需 `peeq_max`，以及 `strain_pct` 或 `time_s` 之一：

```csv
strain_pct,time_s,peeq_max,warn_peak,other_peak
0.000,0,0.001000,0.001180,0.000610
```

## 6. STA 文件

标准 Abaqus `.sta` 文本，每行增量步记录含时间、增量步长、总时间、CPU 时间、稳定时间增量、总能量百分比等字段；应用解析其中动能列与总能量以绘制 `STA 动能/总能量—时间`。至少 2 个有限动能点才启用该图。

## 7. 原始媒体产物

作业目录中满足以下任一条件的 PNG / JPG / JPEG / WEBP / BMP / GIF 会进入“原始文件”分组（每作业最多 16 个），并可通过 `/api/export/asset` 流式内联预览、通过下载路由原样下载：

1. 文件名以 `<job>.` 或 `<job>_` 开头；
2. 文件名包含常见关键词：`keyframes`、`deformation`、`contour`、`mises`、`anim`、`field`、`ux` 等。

## 8. Abaqus ODB 与真实云图

- 作业目录中与作业同名或同目录最大的非空 `.odb` 会作为该作业的真实云图来源（优先 `<job>.odb`），在导出中心"原始文件"中原样列出，同时自动生成 7 个"Abaqus 真实云图"条目。
- 应用不会在主进程打开 ODB；只有预览/下载真实云图时才由 `abaqus cae noGUI=abaqus_cloud_export.py` 只读打开，按 `S, Mises` / `U, U1` / `U, U2` / `U, Magnitude` / `PEEQ` 逐帧导出 viewport PNG。若 ODB 缺少某场变量（例如未输出 PEEQ）或没有有效帧，会返回中文错误提示，不影响其他条目。
- 导出脚本跳过 t=0 帧，只在包含目标场的帧中等间隔取样，最多 12 帧，并按 ODB 大小自动降帧；原始 ODB 永不被改写。

## 9. 演示项目说明

`examples/demo_project` 由 `examples/make_demo_project.py` 生成（0–35% 名义应变，含 3 个演示作业），纯属合成数据；额外复制的 `DEMO_FAST_3MPS_PLATEN_deformation.gif` 与 `DEMO_FAST_3MPS_PLATEN_keyframes.png` 用于演示原始媒体流式预览，重新运行生成器不会覆盖它们。
