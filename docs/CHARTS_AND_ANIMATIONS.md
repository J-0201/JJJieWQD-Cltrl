# 图表与动图清单

> 所有条目均由应用**按需实时生成**，仅用于预览；点击“下载”才会输出文件。静态图表与曲线动图完全在内存中计算，不写磁盘；**Abaqus 真实云图**由独立的 `abaqus cae noGUI` 子进程只读逐帧导出到一次性临时目录，合成完成后立即删除。

## 一、单作业静态图（18 类）

| # | 标题 | key | 数据来源 / 用途 |
| --- | --- | --- | --- |
| 1 | 名义应力—名义应变 | `stress_strain` | 载荷 / 初始截面积；峰值应力、平台区与吸能效率分析 |
| 2 | 载荷—名义应变 | `force_strain` | 顶板 / 底板 / 平均压缩载荷随名义压缩应变 |
| 3 | 能量分量时程 | `energy_time` | 内能、动能、人工应变能、塑性耗散、外力功等随时间变化 |
| 4 | 累计吸能 EA—应变 | `energy_absorption` | 载荷—位移积分，有 ALLPD 时叠加塑性耗散 |
| 5 | 比吸能 SEA—应变 | `sea_strain` | 累计吸能 / 试件质量 |
| 6 | 吸能效率 η—应变 | `energy_efficiency` | η(ε)=∫σdε / σ(ε)，辅助判定致密化应变 |
| 7 | 准静态稳定性 KE/IE | `stability` | 动能/内能随应变，附 5% 参考线 |
| 8 | 动态泊松比—应变 | `poisson_global` | 全局动态泊松比 ν_yx、ν_yz |
| 9 | 分层泊松比 ν_yx—应变 | `poisson_layers_yx` | 按高度分层的增量泊松比 ν_yx |
| 10 | 分层泊松比 ν_yz—应变 | `poisson_layers_yz` | 按高度分层的增量泊松比 ν_yz |
| 11 | 侧向宽度变化—应变 | `lateral_expansion` | X/Z 方向宽度变化 |
| 12 | 分层轴向应变分布 | `layer_profile` | 典型全局应变下各高度层轴向应变 |
| 13 | 层应变演化热图 | `layer_heatmap` | 层号 × 全局应变 |
| 14 | 最大等效塑性应变 PEEQ—应变 | `peeq` | PEEQ 峰值发展 |
| 15 | 顶底板载荷一致性 | `load_balance` | 顶/底板载荷及差异 |
| 16 | 载荷—位移 | `force_displacement` | 与试验机原始数据对照 |
| 17 | 压头速度—时间 | `velocity` | 检查加载平台段稳定性 |
| 18 | STA 动能/总能量—时间 | `sta_energy` | 直接解析 `.sta`，无提取曲线时也可用 |

## 二、项目对比静态图（13 类）

| # | 标题 | key | 说明 |
| --- | --- | --- | --- |
| 1 | 多作业应力—应变对比 | `overview_stress_strain` | 各作业名义应力—应变叠加 |
| 2 | 多作业载荷—应变对比 | `overview_force_strain` | 各作业压缩载荷叠加 |
| 3 | 多作业吸能 EA—应变对比 | `overview_energy_strain` | 累计吸能对比 |
| 4 | 多作业比吸能 SEA—应变对比 | `overview_sea_strain` | 比吸能演进对比 |
| 5 | 多作业动态泊松比对比 | `overview_poisson` | ν_yx 随应变对比 |
| 6 | 峰值应力对比 | `overview_peak_stress` | 柱状对比 |
| 7 | 峰值载荷对比 | `overview_peak_force` | 柱状对比 |
| 8 | 比吸能 SEA 对比 | `overview_sea_bar` | 末态柱状对比 |
| 9 | 总吸能 EA 对比 | `overview_energy_bar` | 柱状对比 |
| 10 | 压溃力效率 CFE 对比 | `overview_cfe_bar` | 平台区取 20–40% 应变 |
| 11 | 3% 应变后最大 KE/IE 对比 | `overview_stability_bar` | 越低越接近准静态 |
| 12 | 末态动态泊松比 ν_yx 对比 | `overview_poisson_bar` | 柱状对比 |
| 13 | SEA—峰值应力权衡图 | `overview_tradeoff` | 散点图 + Pareto 前沿虚线 |

## 三、曲线动图与关键帧（单作业 4 类 + 项目对比 4 类，应用实时生成）

完全由已提取曲线数据在内存中逐帧绘制，不包含任何几何/云图模拟。

### 单作业（4 类）

| # | 标题 | key | 格式 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | 动态泊松比演化动图 | `poisson_anim` | GIF | 曲线生长与应变读数同步播放，实时读出 ν_yx、ν_yz |
| 2 | 应力—应变生长动图 | `curve_trace` | GIF | 曲线逐点生长、当前点读数、峰值/平台标记 |
| 3 | 吸能累积与能量分配动图 | `energy_flow` | GIF | EA 扫描 + 能量分量动态堆叠条 |
| 4 | 应力—应变曲线关键帧拼图 | `keyframes_curve` | PNG | 8 个加载阶段曲线快照 |

### 项目对比（4 类）

| # | 标题 | key | 格式 | 说明 |
| --- | --- | --- | --- | --- |
| 1 | 峰值应力竞速动图 | `overview_stress_race` | GIF | 各作业条形随应变增长并自动排序 |
| 2 | SEA 吸能竞速动图 | `overview_sea_race` | GIF | SEA(ε) 条形竞速 |
| 3 | 多作业曲线同步扫描动图 | `overview_trace` | GIF | 多作业曲线同步生长，头点实时标记 |
| 4 | 多作业曲线关键帧拼图 | `overview_keyframes` | PNG | 4 阶段 2×2 对比拼图 |

## 四、Abaqus 真实 ODB 云图（每个含 ODB 作业 7 类）

应用调用本机 `abaqus cae noGUI` 只读打开 ODB，使用 Abaqus 原生 viewport 逐帧 `printToFile` 导出 PNG（保留图例、坐标三轴、默认变形显示），再裁掉顶部的 ODB 标题条。**不是**应用重绘或合成的假云图。

| # | 标题 | key | 格式 | 变量 / 说明 |
| --- | --- | --- | --- | --- |
| 1 | S, Mises 真实云图动图 | `mises` | GIF | `S, Mises` 应力云图逐帧合成 |
| 2 | 位移 U1 真实云图动图 | `u1` | GIF | `U, U1` 位移云图，观察侧向收缩/内凹演化 |
| 3 | 位移 U2 真实云图动图 | `u2` | GIF | `U, U2` 压缩方向位移云图 |
| 4 | 位移幅值 \|U\| 真实云图动图 | `umag` | GIF | `U, Magnitude` 位移幅值云图 |
| 5 | 等效塑性应变 PEEQ 真实云图动图 | `peeq` | GIF | `PEEQ` 云图（ODB 含该场变量时可用；无该场会返回明确错误） |
| 6 | S, Mises 云图关键帧拼图 | `mises_keys` | PNG | 等间隔最多 6 帧拼成 3×2 总览图 |
| 7 | 位移 U1 云图关键帧拼图 | `u1_keys` | PNG | 等间隔最多 6 帧拼成 3×2 总览图 |

### 真实云图渲染参数与资源控制

- 导出分辨率为 840×560，每帧重新 `fitView` 并 `zoom(0.88)`，避免大变形后段出框；底部状态块关闭，顶部标题条在 Pillow 阶段按比例裁切。
- 帧数按 ODB 文件大小自适应：`>2000 MB` 6 帧、`>800 MB` 8 帧、`>250 MB` 10 帧，其余最多 12 帧；跳过 `t=0` 且只选实际包含目标场变量的帧。
- 全局同一时刻仅允许 1 个 CAE 导出子进程；子进程 `TEMP/TMP/TMPDIR` 与工作目录均指向本次请求的临时目录，超时 240 s 时终止整棵进程树，`finally` 删除临时目录。
- 动图宽度 760 px，底部 48 px 深色标题栏标注变量与当前帧时间；GIF 超过 3 MB 自动降到 56 色、超过 4.5 MB 缩到 680 px；关键帧拼图每格 480 px。
- 内存中只保留最近 4 组导出的 PNG 帧（按 ODB 路径、mtime、大小、变量、帧数做键）；`mises_keys` / `u1_keys` 复用对应动图帧；应用主进程从不加载 ODB 数组。
- 目录构建阶段只检查 `.odb` 文件是否存在且非空，**不会**启动 Abaqus；只有点击预览或下载真实云图条目才启动单个子进程。未安装 Abaqus 的机器只显示 warning，不影响其他功能。
- 若作业目录存在多个 `.odb`，优先选择与作业同名的 `<job>.odb`，否则选最大/最新的 ODB。

## 五、能力触发规则（节选）

- 曲线动画条目仅在作业具备相应数据能力时出现：`poisson_anim` 需要 `poisson_global`；`curve_trace` / `keyframes_curve` 需要 `stress_strain`；`energy_flow` 需要 `energy_absorption`。
- 项目对比动画需要至少 2 个作业具备 `stress_strain`（`overview_sea_race` 需要至少 2 个作业具备 `sea_strain`）。
- 真实云图条目只对含非空 `.odb` 的作业出现，每个作业固定 7 项，不依赖曲线提取结果；`PEEQ` 缺失时在预览/下载时给出明确提示。
- 静态图走 `analysis_charts.JOB_CHART_DEFS` / `OVERVIEW_CHART_DEFS`；曲线动图走 `animation_engine.JOB_ANIM_DEFS` / `OVERVIEW_ANIM_DEFS`；真实云图走 `odb_cloud_engine.ODB_ANIM_DEFS`。缺少 Pillow 时动图条目会明确提示而非导致服务崩溃。

## 六、渲染参数与导出命名

- 曲线 GIF：宽度 640/720/760 px 不等，32–34 帧，约 105–120 ms/帧，循环播放，96 色全局调色板；PNG 拼图 1200×760 px。
- 真实云图 GIF：宽 760 px + 48 px 标题栏，最多 12 帧；关键帧拼图约 1480×800 px 量级（随帧数与宽高比略有变化）。
- 下载文件名示例：`DEMO_FAST_3MPS_curve_trace.gif`、`DEMO_FAST_3MPS_odb_mises.gif`、`DEMO_FAST_3MPS_odb_mises_keys.png`、`项目对比_overview_sea_race.gif`。
- 导出 ID：`chart/job/<JOB>/<key>`、`chart/overview/<key>`、`anim/job/<JOB>/<key>`、`anim/overview/<key>`、`anim/odb/<JOB>/<key>`、`raw/<relpath>`。