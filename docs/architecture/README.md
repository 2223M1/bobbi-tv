# 架构资料

[从产品架构开始](../../ARCHITECTURE.md)，再按需要查阅专题资料与架构决策记录。

## 现行文档与静态清单

- [领域词汇](../../GLOSSARY.md)
- [开发与验证](../../CONTRIBUTING.md)
- [工具脚本索引](../../tools/README.md)
- [ADR-0001：CoreELEC 纯 Python + XML 与按需液态玻璃](../adr/0001-coreelec-python-xml-and-optin-glass.md)
- [ADR-0002：深模块接缝与 Kodi 档案隔离策略](../adr/0002-deep-module-seams-and-profile-fencing.md)
- [ADR-0003：原厂 CoreELEC `kodi.bin` 实时液态玻璃与零导入期 I/O 惰性运行时](../adr/0003-stock-kodi-liquid-glass-and-lazy-runtime.md)
- [ADR-0004 · 安装和播放只面向原厂 Kodi](../adr/0004-stock-kodi-only.md)
- [ADR-0005 · 主插件解释器复用与档案隔离](../adr/0005-stock-kodi-plugin-invocations.md)
- [静态依赖图工具](graph-tool.md)
- [能力与验收基线](current-capabilities.md)
- [整季准备与续播](continuity.md)
- [静态归属清单](ownership-manifest.json) / [依赖债务清单](dependency-debt.json) / [交互覆盖索引](interaction-coverage.json)
- [R18 真机验收基线](r18-device-acceptance.md) / [R19 液态玻璃记录](r19-glass.md)

## 历史归档（`archive/`）

[`archive/`](archive/) 保留历史版本的逐提交验证快照（`validation-*.json`）、早期收敛记录（`convergence.md`）与阶段评审备忘（`ce2183-dynamic-library.md`、`glass-frame-resume.md`、`r19-playback-continuity.md`、`sys090-server-metadata-review.md`）。阅读时请核对文档对应提交与当前代码，历史归档仅作溯源参考。
