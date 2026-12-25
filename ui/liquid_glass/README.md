# 波比 TV · 液态玻璃（Liquid Glass）实时渲染管线

面向原厂 **CoreELEC 21.3 / Kodi 21（AM6B+ Amlogic S922X-J / Mali-G52 MP6）** 的单文件 OpenGL ES 2.0 实时模糊与折射引擎。新装默认通过 `BobbiLiquidGlassAuto` 自动请求玻璃外观，但 CoreELEC 侧的 `LD_PRELOAD` 启动注入仍严格受用户授权与宿主资格门禁保护，不修改系统 `kodi.bin`，未授权或异常时逐帧零闪烁回退到 Kodi 原版静态材质。

## 4 跳完整管线（60 秒读懂）

```mermaid
flowchart LR
    XML["1. 皮肤 XML<br/>skin.bobbi.cinema / source_select.xml"]
    TAG["2. 16×4 PNG 隐写标记<br/>绿色通道 LSB · BOBILG + CRC-8"]
    BOOT["3. CoreELEC 启动门禁<br/>ce_glass_boot.py → systemd LD_PRELOAD"]
    GL["4. 单文件 C GLES2 渲染器<br/>bobbi_liquid_glass_gles2.c"]

    XML -->|"引用 lg-*.png"| TAG
    TAG -->|"glTexImage2D 上传识别"| GL
    BOOT -->|"校验宿主与清单后注入 .so"| GL
    GL -->|"捕获背景 → Kawase 模糊 + SDF 折射"| OUT["实时液态玻璃 / 失败即原版材质"]
```

1. **皮肤 XML 声明材质**
   `addons/skin.bobbi.cinema/1080p/` 与 `addons/plugin.video.bobbi/resources/skins/Default/1080i/source_select.xml` 通过普通 `<texture>` 引用成对镜像的 `media/bobbi/glass/lg-*.png` 标记图；同时打包原版静态降级图（`sidebar-classic.png`、`cc-*.png` 等）。未注入渲染器时，Kodi 只渲染安全静态外观。
2. **16×4 RGBA PNG 绿色通道 LSB 协议（`bobilg-16x4-v2`）**
   每张 `lg-*.png` 是 16×4 像素（64 像素）的 8 位 RGBA PNG：每个像素绿色通道高 6 位固定 ≥252，最低 2 位拼出 16 字节载荷——前 6 字节魔数 `BOBILG`，后续字节编码控件类型（`kind`）、背景层级与模糊档位（`slot` = `layer` + `blur_tier`）、圆角/ROI 形态（`shape_or_roi`），末字节为 `CRC-8`。`tools/update_glass_assets.py` 解码校验全部 `lg-*.png` 镜像与关键 XML/字体，生成 `addons/script.module.bobbi.platform/resources/renderer/glass_assets.json`。
3. **启动资格核验与 systemd `LD_PRELOAD` 注入**
   用户在设置中开启液态玻璃并重启 Kodi 时，`addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py` 逐项核对：安装完成状态、四个必需插件版本、`glass_assets.json` 全量 SHA-256、预编译 ARMv7 渲染器 `libbobbi_liquid_glass.so` 摘要，以及当前宿主 ELF 的 GLES2/EGL 导出符号；全部通过才写入 `86-bobbi-opt-in-glass.conf` systemd drop-in 为 Kodi 注入 `LD_PRELOAD`，不改写系统只读分区。
4. **单文件 GLES2 实时拦截与渲染（`bobbi_liquid_glass_gles2.c`）**
   通过 `dlsym(RTLD_NEXT, ...)` 拦截 `glTexImage2D`、`glDraw*`、`eglSwapBuffers`：
   - **纹理上传期**：扫描 16×4 纹理绿色通道 LSB，匹配 `BOBILG` + `CRC-8` 后登记该纹理 ID 的层级与光学参数；记录普通纹理内容纪元（`contentEpoch`）。
   - **绘制与合成期**：在 4 个独立逻辑背景层（Base/Hero、Nav、Sidebar、Modal/ControlCenter）按需分配带光晕边距的 ROI FBO，执行多级下采样 Kawase 模糊（含 1/16 深度磨砂档）与 C1/C2 连续圆角 SDF 折射高光；完整保存/恢复调用方 GL 状态并保留透明视频通道 Alpha（避免压暗 4K HDR / Dolby Vision 视频层）。
   - **遥测与回退**：运行指标写入 `/run/bobbi-glass/stats.json`，由 `ce_glass_host.py` 巡检；任何校验或 GL 异常立即回退至 Kodi 原版绘制，绝不阻塞播放。

## 关键文件与校验命令

| 文件 / 命令 | 用途 |
| --- | --- |
| `ui/liquid_glass/bobbi_liquid_glass_gles2.c` | 单文件 C GLES2 渲染器源码 |
| `addons/script.module.bobbi.platform/resources/renderer/ce-armhf/libbobbi_liquid_glass.so` | 随包分发的 CoreELEC ARMhf 编译产物 |
| `addons/script.module.bobbi.platform/resources/renderer/glass_assets.json` | 渲染器、标记 PNG 与关键 XML 的 SHA-256 清单 |
| `addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py` | 启动门禁、符号检查与 drop-in 管理 |
| `addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_host.py` | 运行态状态读取与 `/run/bobbi-glass/stats.json` 巡检 |
| `python -B tools/update_glass_assets.py --check` | 校验标记 PNG 协议与 `glass_assets.json` 一致性 |
