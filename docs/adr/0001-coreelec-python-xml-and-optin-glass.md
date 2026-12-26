# ADR-0001：CoreELEC 发布采用纯 Python + XML 插件与按需启用的单文件 GLES2 液态玻璃

原厂插件和可选玻璃的原则仍有效。保留独立补丁及双播放器的决定已经由 [ADR-0004](0004-stock-kodi-only.md) 取代。下文记录当时的取舍。
- **决策范围**：CoreELEC 正式更新包（`script.bobbi.start-*.zip` 与签名组件包）的交付形态与原生补丁边界

## 背景

波比 TV 面向客厅电视与 CoreELEC（主力设备 AM6B+ / Kodi 21 Omega）用户。历史上项目同时探索过两类技术路线：

1. 直接在 Kodi C++ 源码上打补丁（原音轨优先、播放交接胶囊、JSON-RPC 扩展等），编译替换系统 `kodi.bin`；
2. 保持原厂系统 Kodi 21 不变，将选片、选源、片库、播放控制和界面全部实现为纯 Python + XML Kodi 插件，仅把需要像素级实时背景模糊与折射的「液态玻璃」外观封装为可选的单文件 C OpenGL ES 2.0 `LD_PRELOAD` 共享库。

随着 CoreELEC 走向面向普通用户的免 SSH、在线静默升级与一键回退，必须明确哪些代码进入正式发布包，哪些原生 C++ 补丁保留在独立验证轨道。

## 决策

1. **CoreELEC 正式发布包只交付纯 Python + XML 插件与按需启用的 `libbobbi_liquid_glass.so`**。
   - 用户只需在原厂 CoreELEC / Kodi 21 上安装签名 ZIP，不需要刷系统、不需要开启 SSH、不需要替换系统 `kodi.bin`。
   - 所有选片、选源、账号隔离、播放身份核对、字幕准备与在线更新回退均在 `addons/` 的 13 个自研插件内完成。
   - 液态玻璃由 `ui/liquid_glass/bobbi_liquid_glass_gles2.c` 单独编译为 ARMhf 共享库：新装通过 `BobbiLiquidGlassAuto` 自动请求光学外观，而 CoreELEC 侧的 `LD_PRELOAD` 启动注入仍保持显式门禁——只有通过用户授权及 `ce_glass_boot.py` 的安装、清单与 GLES2/EGL 符号校验后，才通过 systemd drop-in 注入；未授权、关闭或异常时完整回退到原版静态皮肤材质。
2. **定制 Kodi C++ 补丁不打入 CoreELEC 正式插件发布包**。
   - 跨平台的 Kodi 21.3 C++ 补丁以最小有序补丁集保留在 `native/patches/`，由 `native/tests/` 的主机语义测试门禁独立验证；不再在仓库中保留整份 Kodi 源码快照副本。
   - 如未来在特定设备上需要原生播放引擎增强，仍通过独立的受控原生安装与回退通道交付，与插件发布包解耦。

## 权衡与后果

- **收益**：
  - **安装与升级安全**：普通用户免 SSH 即可在原厂 CoreELEC 上安装、在线更新及一键回退上一版本，不破坏系统只读分区和 Dolby Vision / HDR 原厂硬件播放链路。
  - **维护与测试效率**：改动业务逻辑与大屏界面无需交叉编译 Kodi；绝大部分回归可在桌面 Python 3.11+ 环境秒级执行。
  - **渲染风险隔离**：唯一随包分发的原生 C 模块被限制在单文件 GLES2 渲染拦截层，不介入解码与播放控制，异常时逐帧回退原版材质。
- **代价与约束**：
  - 标准原厂 Kodi 路径无法依赖自定义 `Player.Bobi*` C++ JSON-RPC 扩展，必须在 `plugin.video.bobbi` 中并行维护标准 Kodi 播放适配（`lib/services/standard_playback.py`）与原生受控适配（`lib/services/playback_control.py`）。
  - 皮肤 XML 仍受 Kodi 21 GUI 引擎渲染模型约束，必须控制首页 `$VAR` 分支与非当前栏目的卡片子树开销，并严格通过 `glass_assets.json` 绑定液态玻璃标记图与关键 XML。

## 相关文档

- [架构导览](../../ARCHITECTURE.md)
- [液态玻璃实时渲染管线](../../ui/liquid_glass/README.md)
- [原厂 Kodi 的安装与播放边界](0004-stock-kodi-only.md)
