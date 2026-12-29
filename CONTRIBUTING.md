# Contributing to JJJieWQD-Cltrl

感谢愿意改进 **JJJieWQD-Cltrl**！无论是 Bug 反馈、新图表/动图建议、文档修正还是代码 PR 都欢迎。

## 行为准则

参与本项目即表示同意遵守 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。

## 提交 Issue

- 使用仓库的 Issue 模板（Bug report / Feature request）。
- 请附：操作系统与 Python 版本、应用版本（`/api/health` 或界面版本）、复现步骤、期望结果与实际结果；如方便请附截图或脱敏后的最小数据样例。
- **不要上传个人项目路径、未公开的论文数据、ODB 大文件或邮箱等隐私信息**。
- 功能建议请说明超材料/仿真工作流场景：希望看什么曲线、数据来自哪个文件（INP / STA / CSV / 提取 JSON）。

## 开发环境

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-desktop.txt   # 含运行依赖 Pillow、pywebview、pyinstaller
Copy-Item projects.example.json projects.json
python server.py --no-browser
```

- 仅改静态图表/服务：`requirements.txt` 足够。
- 桌面端打包：`pwsh ./desktop/build_desktop.ps1 -Python <python>`。

## 代码约定

- 运行时仅依赖 Python 标准库 + Pillow（动图）；不要引入重量级框架或前端 CDN 外链。
- 保持界面为单文件 `index.html`（内联 CSS/JS），新增资源请用本地或内联方式。
- **只读原则**：任何预览/扫描/统计路径不得写入用户项目目录；预览产物必须在内存中生成。
- **低内存原则**：大数据流式读取/流式发送；不要一次把整个 ODB/GIF 读入内存；新增大数组时使用 `keep=` 列筛选或生成器。
- **避免假云图**：应用内动图的试件几何为数据驱动示意，必须保留“非 ODB 云图”的说明；不要伪造 FEA 场变量分布。
- 命名：应用名严格拼写为 `JJJieWQD-Cltrl`；品牌标语为“桀桀桀出品”。
- 修改版本号时同步：`server.py` 版本与 `/api/health`、`desktop/desktop_app.py` 的 `APP_VERSION`/`REQUIRED_SERVER_VERSION`、`CITATION.cff`、`CHANGELOG.md`。

## 测试与检查

```powershell
python -m unittest discover -s tests -v
```

提交前请确保：

- 冒烟测试全部通过（包含“预览不写文件”断言）；
- 演示项目 18 类单作业图、13 类对比图、4 类单作业曲线动图/拼图、4 类项目对比曲线动图均可在界面预览；含 `.odb` 的真实作业可额外验证 7 个 Abaqus 真实云图条目（需要本机 Abaqus/CAE）；
- 界面在 1366×768 与 1920×1080 下无明显溢出；
- 未提交 `projects.json`、`__pycache__`、构建产物或真实仿真数据。

## Pull Request

1. 从 `main` 建分支，保持改动聚焦；一个 PR 尽量只解决一个主题。
2. 填写 PR 模板：改动说明、测试方式、界面截图（如涉及 UI）、是否影响内存/磁盘使用。
3. 不要提交格式化无关文件或大二进制；截图请放 `docs/screenshots/` 并用相对链接引用。
4. 维护者可能会请求补充测试或调整文档；合并需要至少一次通过 CI。

## 许可证

贡献的代码默认以 [MIT License](LICENSE) 授权。
