## 改动说明 / Summary

<!-- 简要说明本 PR 解决了什么问题、如何解决。关联 Issue：Closes #... -->

## 改动类型 / Type

- [ ] Bug 修复 / Fix
- [ ] 新功能 / Feature
- [ ] 文档 / Docs
- [ ] 性能或内存优化 / Performance or memory
- [ ] 界面与视觉 / UI

## 测试方式 / How tested

- [ ] `python -m unittest discover -s tests -v` 通过
- [ ] 在演示项目上预览了受影响的静态图 / 动图 / 原始文件
- [ ] 在 1366×768 与 1920×1080 下检查过界面（如涉及 UI）

## 检查项 / Checklist

- [ ] 预览链路不写入项目目录、应用目录或系统临时目录（生成类在内存中完成）
- [ ] 未新增外链 CDN 资源或重量级依赖（运行时依赖仍为标准库 + Pillow）
- [ ] 新增动图明确标注“数据驱动几何示意，非 ODB 云图”
- [ ] 未提交 `projects.json`、`__pycache__`、构建产物、真实项目数据或含个人路径的截图
- [ ] 如涉及版本号，已同步 `server.py`、`desktop/desktop_app.py`、`CITATION.cff`、`CHANGELOG.md`