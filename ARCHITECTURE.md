# 波比 TV 架构导览

产品只在原厂 Kodi 上运行。先读 [ADR-0004](docs/adr/0004-stock-kodi-only.md) 了解交付、播放和实时玻璃的边界，再读 [ADR-0005](docs/adr/0005-stock-kodi-plugin-invocations.md) 了解目录缓存和档案隔离。电视界面遵循[布局与遥控验收](docs/tv-layout.md)。领域名词见 [GLOSSARY.md](GLOSSARY.md)。

## 从按键到屏幕

```mermaid
flowchart TB
    INPUT["遥控器 / Yatse / Kodi Remote"] --> KODI["原厂 Kodi 键盘、目录与事件"]
    KODI --> SKIN["影院皮肤 / 焦点与导航"]
    KODI --> VFS["媒体库目录"]
    SKIN --> PLUGIN["bobbi.py / 路由、选片、选源"]
    VFS --> HOST["档案绑定的 Host"]
    PLUGIN --> HOST
    PLUGIN --> SEARCH["来源搜索与选择会话"]
    HOST --> STORE["注册表与媒体索引"]
    HOST --> SERVER["Emby、Jellyfin、Plex 与网盘适配"]
    PLUGIN --> PLAYER["Kodi 播放器"]
    PLAYER --> OBS["StandardPlayback / 观察实际文件与时钟"]
    OBS --> SESSION["StandardSession / 进度与下一集"]
    SKIN --> OSD["常驻播放菜单"]
    OSD --> PLAYER
    SESSION --> HISTORY["当前档案历史与受限服务器报告"]
    HISTORY --> RESUME["继续观看"]
    RESUME --> SKIN
    SKIN -. "可选折射标记" .-> GLASS["CoreELEC 用户授权的 GLES 渲染器"]
```

图中的箭头表示调用或数据流。模块依赖方向由 [边界测试](tests/test_architecture_boundaries.py) 和 [静态依赖图](docs/architecture/graph-tool.md) 检查。规则和存储逻辑放在 `bobbi_core`。平台层提供 Kodi、设备与网络能力。插件入口组装两者，平台层不反向加载主插件。

## 13 个自研插件清单（`addons/`）

CoreELEC 正式发布包只包含 `addons/` 中的 13 个自研插件（外加 `third_party/addons/` 随包依赖），直接运行在原厂 CoreELEC / Kodi 21 上，修改 Python 或皮肤不需要编译 Kodi。各插件 ID 保持向后兼容，用户安装、账号与数据目录都绑定这些 ID。

| 目录（`addons/`） | 职责 | 推荐起点 |
| --- | --- | --- |
| `plugin.video.bobbi` | 主视频插件，负责导航、选源、播放观察和遥控 | `lib/router.py`、`lib/search.py`、`lib/navigation.py`、`lib/gui/source_select.py`、`lib/portable_runtime.py` |
| `plugin.video.bobbi.library` | 媒体服务器、网盘、本地与网络目录 | `default.py` |
| `plugin.video.bobbi.torrent` | 受控 BT 本地解析与播放入口 | `default.py`、`lib/bobbi_torrent/entry.py` |
| `script.module.bobbi.core` | 选源会话、准备策略、片库索引与字幕规则 | `lib/bobbi_core/source_list_session.py`、`progressive_search.py`、`media_library_index.py`、`catalog_match.py` |
| `script.module.bobbi.platform` | 档案绑定、常驻服务、账号、在线目录、安装恢复与玻璃启动检查 | `lib/bobbi_platform/host.py`、`account_manager.py`、`paths.py`、`emby_dynamic.py`、`ce_glass_boot.py` |
| `script.module.bobbi.catalog` | 115 公开资源目录索引与检索模块 | `lib/bobbi_catalog/catalog.py` |
| `script.module.bobbi.mdsub` | 公开漫迪字幕与片库的精确作品匹配 | `lib/bobbi_mdsub/catalog.py` |
| `skin.bobbi.cinema` | 首页栏目、详情、播放菜单、焦点与静态材质 | `1080p/Home.xml`、`1080p/Includes_Home.xml`、`1080p/Variables.xml` |
| `script.bobbi.start` | CoreELEC 首次安装引导与完整包入口 | `default.py` |
| `script.bobbi.setup` | 影院设置、在线更新检查、版本回退与诊断向导 | `default.py` |
| `script.bobbi.opensubtitles` | 独立找中文字幕脚本插件 | `script.py` |
| `repository.bobbi` | 官方在线插件源元数据定义 | `addon.xml` |
| `resource.uisounds.bobbi-modern` | 影院遥控器界面音效资源包 | `addon.xml`、`resources/sounds.xml` |

随 `script.module.bobbi.platform` 附带的唯一原生二进制是可选液态玻璃渲染器（源码位于 [ui/liquid_glass/bobbi_liquid_glass_gles2.c](ui/liquid_glass/bobbi_liquid_glass_gles2.c)，详细原理见 [ui/liquid_glass/README.md](ui/liquid_glass/README.md)）。

## 按用户操作查代码

| 用户操作 | 实现与约束 |
| --- | --- |
| 安装、更新或恢复 | `script.bobbi.start/default.py` 调用 `ce_install_ui.py` 和 `ce_installer.py`。`ce_entry.py` 核对启动组件字节，`ce_kodi_host.py` 负责宿主操作。共享安装日志在主档案，偏好跟随当前档案。已生效版本与防降级序号独立记录。 |
| 手机粘贴来源 | `remote_setup.py` 显示当前 Kodi 控制设置。`paste_intake.py` 调起原厂键盘，`source_intake.py` 识别输入。用户确认后，适配器才接收内容。网页仅用于来源文件和字幕上传。批量整理与回执核对由电视端完成，见 [遥控指南](docs/phone-remote-and-device-health.md)。 |
| 移动焦点 | [栏目声明](ui/rails/home_rails.json) 经 [生成器](tools/generate_home_rails.py) 生成皮肤 XML 与 `home_rails_meta.py`。9791 记录当前栏目，9792 给出预览。未绑定的钉选栏目不发起内容请求。 |
| 打开目录、快速返回 | `bobbi.py` 管理一次调用，`router.py` 的 `ROUTE_SPECS` 指明动作和完成方式。提交前核对档案与取消状态。Kodi 拒收或结束回复丢失后不重复提交。 |
| 扫描片库 | `CatalogService` 管理档案内的索引和扫描。来源注册在 `libraries.sqlite3`。观察、自动匹配、审核与投影保存在 `media-index.sqlite3`。作品可以合并显示，权限仍按账号、来源代次和具体文件核对。 |
| 在线浏览 | `server_online.py` 选择服务器适配器。`emby_dynamic.py` 交付当前页。`emby_ws_client.py` 共享一个事件循环。进度上报与目录读取分开，后者不能授权写入。 |
| 搜片与选源 | `search.py` 捕获档案、设置和作品。`catalog_picker.py` 查询已索引候选。`SourceListSession` 维护可见行、推荐与用户选择。失败时留在同一列表，切档案后旧选择失效。 |
| 播放和字幕 | `stock_player.py` 和 `portable.py` 复核选择后交给 `playback.py`。常驻 `standard_playback.py` 观察 Kodi，按实际进度触发已授权的准备工作。`standard_osd.py` 在当前播放上下文处理轨道、章节、倍速与切版本。 |
| [整季准备与续播](docs/architecture/continuity.md) | `episode_sequence.py` 解释集序，`prepared_continuity.py` 和 `emby_session.py` 核对相邻文件。`PlaybackClock` 区分自然播完和跳过片尾。`StandardSession` 将底栏切集与自动连播交给同一个文件核验任务。 |
| 继续观看 | `HistoryWriter` 按捕获的档案写入。服务器上报按版本与初始状态核验。`continue_watching.py` 先展示本机和已缓存的服务器记录，再按同一档案和页面补齐。 |
| 开启实时折射 | 主档案同意后，`glass_settings.py` 管理可撤销的用户区启动配置。`ce_glass_boot.py` 核对安装状态、宿主和材质。`RendererWatch` 在当前窗口核对绘制进展。无法验证时保留静态材质。 |

## 修改后的验证

- [开发与验证指南](CONTRIBUTING.md) 列出回归、界面生成和重现构建命令。实际生成的组件还要通过 [原厂交付检查](tools/check_stock_kodi.py)。
- [职责清单](docs/architecture/ownership-manifest.json) 的锚点指向现行源码，[能力矩阵](release/capability-matrix.json) 列出入口、实现、测试和限制。静态映射不能证明设备表现。
- [历史记录](docs/architecture/archive/) 按当时的版本查阅。新版本独立记录安装包、实际设备、运行中的 Kodi 摘要、测试场景和缺口。
