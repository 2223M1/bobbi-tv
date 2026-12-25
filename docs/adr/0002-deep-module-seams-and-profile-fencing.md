# ADR-0002：深模块接缝（Deep Module Seams）与 Kodi 档案隔离策略

- **状态**：已采纳（Architecture Deepening 基线）
- **决策范围**：`script.module.bobbi.core`、`script.module.bobbi.platform` 与 `plugin.video.bobbi` 之间的模块接口、接缝（seam）落点、Kodi 档案隔离与可测性约束

> 本文严格沿用统一的设计词汇（**module**、**interface**、**implementation**、**depth**、**seam**、**adapter**、**leverage**、**locality**）与产品领域词汇（[GLOSSARY.md](../../GLOSSARY.md) 中的**作品**、**片源**、**个人文件**、**来源**、**栏目**、**Kodi 档案**、**来源账号**、**播放请求**、**准备任务**、**下栏预览**、**液态玻璃**）。

## 背景

在多轮面向 CoreELEC 21 / Kodi 21 的功能演进中，代码库曾积累出四类典型的“浅模块（shallow module）”与跨层耦合问题：

1. **透传别名膨胀**：`addons/plugin.video.bobbi/` 中曾保留 62 个仅做 `sys.modules[__name__] = import_module('bobbi_core.*')` 的薄模块，它们不增加任何行为深度，反而让同一实现出现双路径导入和隐式兼容负担。
2. **大泥球适配器混杂策略与宿主 I/O**：`emby_dynamic.py`、`search.py`、`source_select.py`、`navigation.py`、`playback_authority.py` 与 `native_player.py` 将纯业务规则（目录隔离、片源规划、卡片呈现、播放请求裁决、外部同步与连播）与 Kodi 窗体、文件句柄、线程调度揉在同一模块中，导致单点改动牵连全局，且难以脱离 Kodi 环境测试。
3. **导入期隐式全局状态**：`lib/db/cached.py` 与 `lib/utils/general/utils.py` 曾在模块导入期即打开 SQLite/Pickle 存储并绑定固定路径，阻碍 **Kodi 档案**切换隔离与 `reuselanguageinvoker` 演进；通用存储 `PickleDatabase` 还混入了 `:playback_start` 领域清理规则。
4. **无类型字符串散落跨模块**：`Window(10000)` 窗体属性键在皮肤、导航、首页**栏目**、**播放请求**与**液态玻璃**适配器之间以裸字符串重复拼写，缺少单一定义点。

## 决策

围绕“**小接口承载大实现（depth）、接缝落在实际变化点（seam）、调用方与测试共用同一接口（leverage & locality）**”的原则，确立以下核心深模块与接缝：

### 1. 纯 Python 深模块接缝（`bobbi_core` 与纯逻辑层）

- **`EmbyDirectoryFence`（`bobbi_platform/emby_directory_fence.py`）**
  - **接缝与深度**：把**来源**浏览、**个人文件**目录映射与首页**栏目**缓存的隔离裁决封装为纯 Python 模块；`emby_dynamic.py` 退化为薄 Kodi 目录适配器，去除跨插件 `sys.modules` 窥探。
- **`SearchPlanner`（`lib/search_planner.py`）**
  - **接缝与深度**：将一次**作品**搜源所需的 **Kodi 档案**快照、配置读取、TMDb 元数据解析与并发来源调度收口到单一不可变计划接口，消除并发字典写冲突，并将单次搜索的配置读取与元数据解码降为一次。
- **`PlaybackAuthority` + `playback_handlers/`（`bobbi_core/playback_authority.py`、`playback_handlers/{session,windows,continuation,subtitles_segments}.py`）**
  - **接缝与深度**：对外维持 `PlaybackAuthority` 窄接口（单入口顺序派发**播放请求**与**准备任务**事件），内部按领域表驱动分发替代 500+ 行巨型 `if/elif` 分支，保证取消、换**来源账号**与晚到回调的局部可维护性（locality）。
- **`SourcePresenter`（`lib/sources/source_presenter.py`）**
  - **接缝与深度**：将**片源**卡片文案、画质/音轨徽章、多维筛选与排序规划抽离为零 `xbmcgui` 依赖的纯 Python 模块；`lib/gui/source_select.py` 只保留 Kodi 窗口控件绑定与遥控器事件适配。
- **`lib/playback/` 与统一有界合并写入器（`lib/playback/{scrobble_sync,subtitle_automation,next_episode,handoff_reconciler}.py`）**
  - **接缝与深度**：将 `native_player.py` 拆解为薄 Kodi 播放器适配器 + 4 个高内聚子模块（外部进度订阅、自动找中文字幕、自动连播下一集、起播交接核对），并把**个人文件**异步观看记录的键合并/有界队列写入统一为单一复用实现，避免两套队列语义漂移。
- **`ui_properties.py`（`bobbi_core/ui_properties.py`）**
  - **接缝与深度**：在零 `xbmc*` 依赖的 `bobbi_core` 中声明跨插件共享的 `Window(10000)` 键常量与类型化适配器辅助（覆盖首页**栏目**、**下栏预览**、**液态玻璃**与**播放请求**状态），取代跨文件散落的裸字符串键名。

### 2. 删除零深度透传别名（Deletion Test）

- 依据删除测试（deletion test），全部 62 个 `addons/plugin.video.bobbi/` 下的 `sys.modules[__name__]` `bobbi_core` 透传别名均不承载独立语义，已全部删除；所有调用方与测试直接导入 `bobbi_core.*`，并由 `tests/test_architecture_boundaries.py` 强制防回归。
- 导航门面 `lib/navigation.py` 仅保留面向 `router.py` 的领域路由入口并委托 `lib/nav/{catalog_menus,playback_actions,trackers_nuvio,settings_maintenance}.py`，避免大文件膨胀。

### 3. Kodi 档案隔离与按需加载

- **`ProfileBoundCacheProxy` 与 `LazyPickleDatabase`（`lib/db/cached.py`、`lib/db/pickle_db.py`）**
  - 模块导入阶段禁止触发 `translatePath`、目录创建、SQLite 打开或 `database.pickle` 反序列化。
  - 可复用的入口按当前档案绑定，新请求可以打开新档案。之前的待提交写入继续由原档案保管。入口关闭只释放干净的存储。
- **观看与播放** 个人文件进度由 `FileHistory` 约束。普通片名历史与片库索引在一次数据库调用中写入。清空操作核对确认前的记录，跳过并发换新的行。
- **每次提交都检查档案** 同一轮事件循环内也可能发生切档。列表接收结果、确认播放、续播和缓存最终写入之前分别检查原绑定。已撤销的绑定不会因切回原档案而恢复。
- **程序恢复** 多个档案使用同一组已安装插件。安装日志、恢复锁和防降级高水位跟随主档案。通知、更新选择与观看记录跟随当前档案。

## 权衡与后果

- **收益**：
  - **高杠杆（Leverage）与高局部性（Locality）**：复杂业务规则集中在纯 Python 深模块中，一处修复即可覆盖原生播放、标准播放、桌面测试与 ARM 真机路径。
  - **测试即接口（Interface as Test Surface）**：核心逻辑无需构造 Kodi 进程即可在桌面秒级单测；适配层仅需轻量契约回归与真机冒烟。
  - **强档案安全**：惰性档案绑定与显式关闭消除了跨 **Kodi 档案**串数据的结构性诱因。
- **代价与约束**：
  - 所有接缝必须接受外部依赖注入而非在内部隐式抓取全局状态；只存在唯一实现的内部细节不提前抽象出假想适配器（遵循“两个适配器才构成真实接缝”）。
  - 历史兼容测试中直接按 AST 解析顶层函数的旧钩子，在迁移期间仍需在门面处维持受控导出，待测试迁移到深模块接口后再逐步收缩。

## 相关文档

- [架构导览](../../ARCHITECTURE.md)
- [领域词汇](../../GLOSSARY.md)
- [ADR-0001：CoreELEC 纯插件与按需液态玻璃](0001-coreelec-python-xml-and-optin-glass.md)
- [工具脚本索引](../../tools/README.md)
