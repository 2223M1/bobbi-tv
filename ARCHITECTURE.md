# 波比 TV 架构导览

从这里按用户操作定位代码与责任归属。统一的产品术语见 [GLOSSARY.md](GLOSSARY.md)，开发与验证命令见 [CONTRIBUTING.md](CONTRIBUTING.md)，工具脚本目录见 [tools/README.md](tools/README.md)；核心架构决策见 [ADR-0001](docs/adr/0001-coreelec-python-xml-and-optin-glass.md)、[ADR-0002](docs/adr/0002-deep-module-seams-and-profile-fencing.md) 与 [ADR-0003](docs/adr/0003-stock-kodi-liquid-glass-and-lazy-runtime.md)。

## 三层架构总览

```mermaid
flowchart TB
    subgraph UI["表现与入口层（大屏皮肤 + Kodi 插件入口）"]
        SKIN["skin.bobbi.cinema<br/>1080p XML 布局 / 焦点 / 皮肤变量"]
        PLUGIN["plugin.video.bobbi<br/>路由、选片、选源、播放适配与导航"]
        ENTRY["辅助插件<br/>library / torrent / start / setup / opensubtitles / repository / uisounds"]
        GLASS["ui/liquid_glass（可选）<br/>单文件 C GLES2 实时模糊与折射"]
    end

    subgraph PLATFORM["平台与设备适配层（script.module.bobbi.platform）"]
        HOST["Host & ProfileBinding<br/>Kodi 档案隔离、本地控制服务、账号管理"]
        EMBY["Emby / 网盘 / 本地存储<br/>emby_dynamic.py、emby_directory_fence.py、emby_session.py、libraries.py"]
        INSTALL["安装更新与玻璃门禁<br/>ce_installer.py、ce_glass_boot.py、ce_glass_host.py"]
    end

    subgraph CORE["纯 Python 核心层（script.module.bobbi.core + 目录模块）"]
        SEARCH["选源会话与调度<br/>progressive_search.py、source_list_session.py、ui_properties.py"]
        PLAY["播放状态与准备策略<br/>playback_owner.py、playback_authority.py、playback_handlers/"]
        INDEX["片库索引与目录匹配<br/>media_library_index.py、bobbi_catalog、bobbi_mdsub"]
    end

    SKIN --> PLUGIN
    SKIN -. "16×4 BOBILG 标记 PNG" .-> GLASS
    PLUGIN --> HOST
    ENTRY --> HOST
    PLUGIN --> SEARCH
    HOST --> PLAY
    EMBY --> INDEX
    INSTALL -. "systemd LD_PRELOAD" .-> GLASS
```

依赖方向由 [test_architecture_boundaries.py](tests/test_architecture_boundaries.py) 强制校验：`bobbi_core` 保持纯 Python（零 `xbmc*`、零 `bobbi_platform`、零 `plugin.video.bobbi` 反向导入），`bobbi_platform` 隔离 Kodi 与设备细节，不反向导入插件层。

## 13 个自研插件清单（`addons/`）

CoreELEC 正式发布包只包含 `addons/` 中的 13 个自研插件（外加 `third_party/addons/` 随包依赖），直接运行在原厂 CoreELEC / Kodi 21 上，修改 Python 或皮肤不需要编译 Kodi。各插件 ID 保持向后兼容，用户安装、账号与数据目录都绑定这些 ID。

| 目录（`addons/`） | 职责 | 推荐起点 |
| --- | --- | --- |
| `plugin.video.bobbi` | 主视频插件：路由、选片、选源、导航、播放器与桌面控制适配 | `lib/router.py`、`lib/search.py`、`lib/navigation.py`、`lib/gui/source_select.py`、`lib/portable_runtime.py` |
| `plugin.video.bobbi.library` | 动态片库目录插件（Emby / 个人片库入口） | `default.py` |
| `plugin.video.bobbi.torrent` | 受控 BT 本地解析与播放入口 | `default.py`、`lib/bobbi_torrent/entry.py` |
| `script.module.bobbi.core` | 纯 Python 核心：选源会话、播放状态裁决、准备策略、片库索引与字幕规则 | `lib/bobbi_core/source_list_session.py`、`progressive_search.py`、`playback_owner.py`、`playback_authority.py` |
| `script.module.bobbi.platform` | Kodi 与设备适配：档案绑定、常驻 `Host`、账号管理、Emby 动态目录、在线安装回退与液态玻璃启动门禁 | `lib/bobbi_platform/host.py`、`account_manager.py`、`paths.py`、`emby_dynamic.py`、`ce_glass_boot.py` |
| `script.module.bobbi.catalog` | 115 公开资源目录索引与检索模块 | `lib/bobbi_catalog/catalog.py` |
| `script.module.bobbi.mdsub` | 公开漫迪字幕与片库的精确作品匹配 | `lib/bobbi_mdsub/catalog.py` |
| `skin.bobbi.cinema` | 大屏影院皮肤：首页栏目、详情页、OSD、焦点逻辑与原版静态材质 | `1080p/Home.xml`、`1080p/Includes_Home.xml`、`1080p/Variables.xml` |
| `script.bobbi.start` | CoreELEC 首次安装引导与完整包入口 | `default.py` |
| `script.bobbi.setup` | 影院设置、在线更新检查、版本回退与诊断向导 | `default.py` |
| `script.bobbi.opensubtitles` | 独立找中文字幕脚本插件 | `script.py` |
| `repository.bobbi` | 官方在线插件源元数据定义 | `addon.xml` |
| `resource.uisounds.bobbi-modern` | 影院遥控器界面音效资源包 | `addon.xml`、`resources/sounds.xml` |

随 `script.module.bobbi.platform` 附带的唯一原生二进制是可选液态玻璃渲染器（源码位于 [ui/liquid_glass/bobbi_liquid_glass_gles2.c](ui/liquid_glass/bobbi_liquid_glass_gles2.c)，详细原理见 [ui/liquid_glass/README.md](ui/liquid_glass/README.md)）。跨平台 Kodi C++ 补丁与独立原生主机验证说明见 [native/README.md](native/README.md)。

## 新人第一天上手地图（按用户路径查代码）

1. **首页与大屏栏目**
   - 栏目声明位于 [ui/rails/home_rails.json](ui/rails/home_rails.json)，由 [tools/generate_home_rails.py](tools/generate_home_rails.py) 生成 `addons/skin.bobbi.cinema/1080p/Includes_Home*.generated.xml` 和 `addons/script.module.bobbi.platform/lib/bobbi_platform/home_rails_meta.py`。
   - 当前栏目焦点由 `HomeContentFocus`（控件 9791）提供，下栏预览由控件 9792 提供；只有当前栏目和预览栏处理卡片子树，避免其余栏目在空闲时消耗主线程 CPU。
   - **注意**：`addons/skin.bobbi.cinema/1080p/` 中仍保留部分历史兼容皮肤文件；改动皮肤后务必运行 `python -B tools/generate_home_rails.py --check` 与对应皮肤行为回归。
2. **路由与导航动作**
   - 所有插件动作在 [addons/plugin.video.bobbi/lib/router.py](addons/plugin.video.bobbi/lib/router.py) 的 `ROUTE_SPECS` 单点声明。
   - 动作直接指向处理函数。目录、脚本和播放动作各自保留 Kodi 完成方式。六组菜单位于 `lib/nav/`。[navigation.py](addons/plugin.video.bobbi/lib/navigation.py) 只保留仍需协调多个动作的入口。新增路由要检查已保存链接、冷进程导入和目录结束次数。
   - `DirectoryDelivery` 在发布前检查返回事件和档案。Kodi 拒收批次或结束回执丢失时，调用方不会再次提交。
3. **选源搜索与展示**
   - `_create_source_search`（[addons/plugin.video.bobbi/lib/search.py](addons/plugin.video.bobbi/lib/search.py)）与搜索计划模块 [addons/plugin.video.bobbi/lib/search_planner.py](addons/plugin.video.bobbi/lib/search_planner.py) 一次性捕获当前 Kodi 档案、搜索设置、来源与作品身份；档案切换后旧搜索永久失效。
   - `ProgressiveSearch` 负责调度、截止时间、取消与失败补查。`SourceListSession` 每次内容变化都会对全池重新判断资格、排序和去重。纯追加时复用已有分数，作品身份或分享状态变化时重算。确认播放从会话重新取得片源。
   - 选源窗口 [addons/plugin.video.bobbi/lib/gui/source_select.py](addons/plugin.video.bobbi/lib/gui/source_select.py) 负责 Kodi 控件交互，纯 Python 的片源卡片格式化、质量/标签徽章、筛选与列表规划位于 [addons/plugin.video.bobbi/lib/sources/source_presenter.py](addons/plugin.video.bobbi/lib/sources/source_presenter.py)（不依赖 `xbmcgui`，可直接做纯单元测试）。
4. **播放请求、状态裁决、播放器与字幕**
   - `portable_runtime.py` 按当前 Kodi 档案创建常驻 `Host` 并选择可用播放器适配：原生受控路径经 `PlaybackControlServer` 顺序分发给 `PlaybackAuthority`，标准原厂 Kodi 路径经 `StandardPlayback` 驱动。
   - `PlaybackOwner` 与 `PlaybackAuthority`（[addons/script.module.bobbi.core/lib/bobbi_core/playback_authority.py](addons/script.module.bobbi.core/lib/bobbi_core/playback_authority.py)）是唯一播放身份裁决者；具体操作按领域分布在 `addons/script.module.bobbi.core/lib/bobbi_core/playback_handlers/`（`session.py`、`windows.py`、`continuation.py`、`subtitles_segments.py`），通过显式分发表派发。
   - 播放器适配器 [addons/plugin.video.bobbi/lib/native_player.py](addons/plugin.video.bobbi/lib/native_player.py) 委托 `addons/plugin.video.bobbi/lib/playback/`（`scrobble_sync.py`、`subtitle_automation.py`、`next_episode.py`、`handoff_reconciler.py`）处理外部同步、自动找中文字幕、自动连播与起播交接核对；Trakt 客户端拆分为 `lib/api/trakt/`（`trakt.py`、`trakt_lists.py`、`trakt_sync.py`）。
   - GUI 里的“正在播放”和 Kodi 通用通知都不能代替实际文件核对；取消、换来源账号、晚到回调与自动连播下集都必须核对原播放请求。
5. **个人片库、Emby 与惰性档案存储**
   - Emby 动态浏览与首页栏目逻辑以纯 Python `emby_directory_fence.py` 隔离核心裁决，由 `emby_dynamic.py` 与 `emby_session.py`（含 WebSocket 监听与进度上报子模块）适配 Kodi/HTTP；本地注册源与片库索引分别落在 `libraries.sqlite3`（`libraries.py`）和 `media-index.sqlite3`（`media_library_index.py`）。
   - `ProfileBoundCacheProxy` 按档案绑定 SQLite，`LazyPickleDatabase` 保留本档案尚未提交的写入。同一次搜索的片名与片库索引由 `save_title` 在同一档案内合并提交。切档会撤销已绑定的工作，不能把旧工作重定向到新档案。
   - 旧版片名库按页组织本地记录。目录显示所需的公共元数据由 `frontend_metadata.catalog_page` 批读。缺少的海报与季卡交给 `MetadataQueue`。队列锁、待办文件、后台写入和刷新都归发起任务的档案。
6. **安装、恢复与更新**
   - 共享程序和恢复日志使用 `special://masterprofile`。自动更新偏好、通知和通道使用当前档案。恢复时区分已生效程序和防降级高水位。受管理的标准播放与原生播放共用 `CinemaMonitor` 的空闲任务。
7. **可选实时玻璃**
   - 主档案确认后，由 `HostOptics` 管理用户区启动项。`ce_glass_boot.py` 验证本次安装、宿主和材质，`RendererWatch` 核对当前窗口的绘制进展。原厂身份另按运行中二进制摘要核实。详见[渲染管线](ui/liquid_glass/README.md)和 [ADR-0003](docs/adr/0003-stock-kodi-liquid-glass-and-lazy-runtime.md)。

## 常见维护注意事项

- **跨层边界**：不要把 `xbmc*` 或 `bobbi_platform` 引入 `bobbi_core`；不要在 `bobbi_platform` 中反向导入 `plugin.video.bobbi/lib`。
- **`Window(10000)` 属性**：首页与选源界面通过 `bobbi_core/ui_properties.py` 声明的类型化 `Window(10000)` 键在皮肤 XML 与 Python 之间同步状态；不要将窗体属性当作播放控制或账号权限的唯一事实来源。
- **直接导入核心模块**：原 `addons/plugin.video.bobbi/` 下所有 `sys.modules[__name__]` `bobbi_core` 透传别名均已清除（由 `test_architecture_boundaries.py` 强制防回归），业务与测试代码一律直接从 `bobbi_core.*` 导入。
- **静态图、工具与历史归档**：[静态依赖图工具](docs/architecture/graph-tool.md) 用于静态引用分析；历史验证快照归档在 `docs/architecture/archive/`；日常脚本与 `tools/ce_lab/` 硬件实验脚本索引见 [tools/README.md](tools/README.md)；跨平台 C++ 补丁的精简测试夹具统一放在 `native/tests/`。
