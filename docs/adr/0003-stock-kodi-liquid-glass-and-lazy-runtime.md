# ADR-0003：原厂 CoreELEC `kodi.bin` 实时液态玻璃与零导入期 I/O 惰性运行时

- **状态**：已采纳（CoreELEC 21.3 原厂宿主基线）
- **决策范围**：`libbobbi_liquid_glass.so` 面向原厂 CoreELEC `kodi.bin` 的渲染与构建契约、插件运行时存储与入口的惰性初始化策略，以及 `reuselanguageinvoker` 分阶段启用策略

> 本文延续 [ADR-0001](0001-coreelec-python-xml-and-optin-glass.md) 与 [ADR-0002](0002-deep-module-seams-and-profile-fencing.md)，沿用 `codebase-design` 词汇（**module**、**interface**、**implementation**、**depth**、**seam**、**adapter**、**leverage**、**locality**）与 [GLOSSARY.md](../../GLOSSARY.md) 领域词汇。

## 背景

在完成纯 Python + XML 插件主链路与深模块接缝整理后，波比 TV 在 AM6B+（CoreELEC 21.3 / Mali-G52）上面临两个决定长期可维护性与客厅体验上限的关键问题：

1. **原厂 `kodi.bin` 能否直接跑满 60fps 实时液态玻璃？**
   早期真机验证曾使用带定制字幕/渲染补丁的 `kodi.bin` bind-mount；但正式交付给普通用户的核心承诺是“原厂 CoreELEC 21 免刷机、不替换系统 `kodi.bin`”。同时，单缓冲全分辨率 `texSharp` 截图与单帧重复写入 `fboEighth` 会占用 `~10.9 MiB` 显存并在 Mali-G52 上造成跨帧写后读停顿。
2. **冷启动导入 I/O 与 `reuselanguageinvoker` 阻碍**
   在 Kodi 默认 `reuselanguageinvoker=false` 下，每次路由调用都会冷启动新解释器；若模块导入期即触发 `translatePath`、`os.makedirs`、`sqlite3.connect`、`pickle.load` 或 `xbmcaddon.Addon()` / `requests` 装载，不仅拖慢每次导航和搜索响应，也会在开启 `reuselanguageinvoker=true` 时把旧 **Kodi 档案**路径或状态固化到进程级单例中。

## 决策

### 1. 液态玻璃原生层直接面向 100% 原厂 CoreELEC 21.3 `kodi.bin`

- **零 `kodi.bin` 分叉依赖**：`ui/liquid_glass/bobbi_liquid_glass_gles2.c` 使用官方 CoreELEC 21 Amlogic-ng ARMHF 工具链（`armv8a-libreelec-linux-gnueabihf-gcc`）编译为独立单文件 `libbobbi_liquid_glass.so`，仅依赖原厂系统提供的标准 `libGLESv2.so`、`libEGL.so` 与 `libc.so.6`（`GLIBC <= 2.34`）。
- **准入接缝（seam）**：`ce_glass_boot.py` 与 `ce_glass_host.py` 面向原厂 `/usr/lib/kodi/kodi.bin` 与打包渲染器执行显式 SHA-256、ELF 符号、GL/EGL 契约与 `glass_assets.json` 清单校验，不要求任何定制 `kodi.bin` bind-mount；关闭、未授权或符号不匹配时零副作用回退至原版静态皮肤材质。
- **Mali-G52 60fps 渲染优化**：
  - Tier >= 1 启用 GLES3 `glBlitFramebuffer` 半分辨率直接采集（跳过全分辨率 `texSharp` 分配）并采用双缓冲 ping-pong 抓帧/模糊目标（`texHalf[2]` / `texBlur[2]`）与独立 `fboEighthUp`，消除跨帧与帧内写后读停顿、显著削减显存占用；
  - 结合 Mali tile discard、静态 64B VBO、24p 自适应 VSync 统计与稳态 `1 Hz` `RendererWatch` 轮询，保证 24p 播放不误计掉帧且空闲主线程低开销。
  - 所有 C 层渲染语义由 WSL Mesa 无头 EGL 回归（`ui/liquid_glass/test_resume.sh`）在每次编译前离线验证。

### 2. 全链路零导入期 I/O 惰性运行时与分阶段 `reuselanguageinvoker`

- **导入零副作用原则**：在 `lib/db/cached.py`、`lib/utils/general/utils.py`、`lib/utils/kodi/utils.py`、`lib/api/trakt/base_cache.py`、`lib/utils/tmdb_init.py`、`lib/utils/torrent/torrserver_init.py` 中，模块导入期禁止执行 `translatePath`、目录创建、SQLite 打开、Pickle 反序列化、Kodi `Addon()`/`PlayList()` 构造或重型网络库加载；所有状态通过 PEP 562 `__getattr__` 或 `Kodi 档案` 感知代理（`ProfileBoundCacheProxy`、`LazyPickleDatabase`）在首次调用时按当前活跃档案绑定。
- **插件退出显式回收**：`bobbi.py` 在 `finally:` 阶段统一关闭当前请求的缓存句柄与临时状态，避免跨 **Kodi 档案**串写。
- **分阶段启用 `reuselanguageinvoker`**：
  - `plugin.video.bobbi.torrent` 经完整审计确认零跨调用可变全局状态，并在 `default.py` 对 `sys.path` 注入加去重守卫后，正式启用 `<reuselanguageinvoker>true</reuselanguageinvoker>`（`0.1.23`）。
  - 主插件 `plugin.video.bobbi` 在所有遗留子模块完成跨调用状态审计与档案切换实测前，继续保守维持 `<reuselanguageinvoker>false</reuselanguageinvoker>`，不以牺牲 **Kodi 档案**隔离换取过早复用。

## 权衡与后果

- **收益**：
  - **原厂可交付性**：普通 CoreELEC 用户在 100% 原厂系统与原厂 `kodi.bin` 上即可直接获得实时 **液态玻璃** 与完整大屏体验，同时保留 Dolby Vision / HDR 原厂硬件播放与一键回退。
  - **低冷启动成本与低空闲占用**：零导入期 I/O、皮肤字体面收缩（`Font.xml` 17 组字体面）与首页静态求值精简共同将空闲常驻内存压入 500 MiB 以内，所有后台 Python 线程空闲合计低于 3% CPU。
  - **清晰演进路径**：`plugin.video.bobbi.torrent` 已验证复用模式可行；主插件所有热点存储与入口已完成惰性解耦，后续启用复用只需补齐剩余独立子模块的实机隔离验证。
- **代价与约束**：
  - 每次修改 `ui/liquid_glass/bobbi_liquid_glass_gles2.c` 并重编 ARMHF `.so` 后，必须同步通过 `test_resume.sh`、更新 `ce_glass_boot.py` / `ce_glass_host.py` / `glass_settings.py` / `ce_installer.py` 的历史兼容哈希清单，并刷新 `glass_assets.json` 与 `release/source-inventory.json`。
  - 惰性代理与 PEP 562 `__getattr__` 必须保持对既有测试 monkeypatch 点的透明兼容，且严禁在模块间引入顶层循环导入。

## 相关文档

- [架构导览](../../ARCHITECTURE.md)
- [ADR-0001：CoreELEC 纯插件与按需液态玻璃](0001-coreelec-python-xml-and-optin-glass.md)
- [ADR-0002：深模块接缝与 Kodi 档案隔离策略](0002-deep-module-seams-and-profile-fencing.md)
- [液态玻璃实时渲染管线](../../ui/liquid_glass/README.md)
