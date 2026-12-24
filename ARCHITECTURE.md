# 波比 TV 架构

从这里定位一条实际用户操作，再读相关 module。产品术语见 [GLOSSARY.md](GLOSSARY.md)，测试与构建见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 发布给 CoreELEC 的内容

主产品在 `addons/`。各插件的 ID 保持兼容，用户安装、账号和数据目录都依赖这些 ID。`third_party/addons/` 提供随包分发的依赖。

| 目录 | 主要职责 | 从哪里开始 |
| --- | --- | --- |
| `plugin.video.bobbi` | 选片、选源和播放器适配 | `lib/router.py`、`lib/search.py`、`lib/portable_runtime.py` |
| `script.module.bobbi.core` | 片源会话、播放状态与准备策略 | `lib/bobbi_core/source_list_session.py`、`progressive_search.py`、`playback_owner.py` |
| `script.module.bobbi.platform` | Kodi、账号、存储和设备操作 | `lib/bobbi_platform/host.py`、`account_manager.py`、`paths.py` |
| `skin.bobbi.cinema` | 大屏布局、焦点和原版材质 | `1080p/Home.xml`、`Includes_Home.xml` |
| `plugin.video.bobbi.library` | 动态片库目录入口 | `default.py` |
| `script.bobbi.start` | 安装入口与更新引导 | `default.py` |
| `script.module.bobbi.mdsub` | 公开漫迪目录的精确作品匹配 | `lib/bobbi_mdsub/catalog.py` |
| `ui/liquid_glass` | 可选 GLES2 实时绘制 | `bobbi_liquid_glass_gles2.c` |

普通 CoreELEC 插件安装使用系统 Kodi。修改 Python 或皮肤不需要编译 Kodi。原生宿主与补丁有独立验证流程，见 [native/README.md](native/README.md)。

## 选源怎样得到结果

```mermaid
flowchart LR
    Entry[选片入口] --> Search[搜索会话]
    Search --> Local[精确本地目录]
    Search --> Remote[远端搜索]
    Local --> List[候选列表]
    Remote --> List
    List --> Choice[用户选择或自动选择]
    Choice --> Playback[播放请求与实际文件核对]
```

`_create_source_search` 捕获本次 Kodi 档案、搜索设置、来源和作品身份。读取期间保留同一个档案，切换后旧搜索永久撤销。`ProgressiveSearch` 负责并发、截止时间、取消、重试和资源回收。`SourceListSession` 负责接纳候选及展示快照。

本地目录与远端查询共享调度。精确本地目录已经核对作品身份，结果直接进入会话，远端结果仍执行原有过滤。失败的远端设置不能抹掉独立本地结果。查询结束后继续等待已接纳的操作释放资源，避免取消后提前关闭仍在使用的缓存。

这里的 seam 是搜索 module 的 interface。真实来源和受控测试来源是两个 adapter。测试从候选、取消与重试结果验证 depth，调度细节留在 implementation。这样 locality 集中在会话，leverage 同时覆盖选源窗口和后台预搜。

## 播放怎样保持身份

`portable_runtime.py` 创建当前档案的 Host，并选择可用的播放器适配。`Host` 处理本地请求和账号变化。原生路径由 `PlaybackControlServer` 顺序处理通知，标准 Kodi 路径由 `StandardPlayback` 处理。

`PlaybackOwner` 保存期望与已观察的播放身份。GUI 里的“正在播放”和 Kodi 的通用通知都不足以证明具体文件已经开始。取消、换账号、晚到回调和下集交接仍要核对原请求。

后台空闲时稀疏执行。Kodi 通知仍在有限等待中派发，新请求无需等完整空闲周期。准备任务由请求、账号变化和操作完成唤醒，数据库扫描按到期时间执行。身份校验保留在每次提交处，未使用跨请求的身份缓存。

## 观看记录怎样保存

`PickleDatabase` 保留兼容的数据格式，以跨进程锁合并操作，再原子替换文件。文件同步和目录同步保护掉电恢复，二者职责不同。

一次搜索同时更新片名历史和片库索引，只提交一次。个人文件的播放回调通过现有异步写入通道保存，按文件会话序号合并晚到快照。原生与标准播放的队列容量和关闭方式不同，维护时保留各自的过载与排空规则。

## 首页的手写与生成内容

`ui/rails/home_rails.json` 声明栏目和导航目的地，`tools/generate_home_rails.py` 生成三个 `Includes_Home*.generated.xml` 以及 `home_rails_meta.py`。

当前栏目由 `HomeContentFocus` 选择，控件 9791 提供其结果。背景、评分和播放文案都使用这个结果。9792 提供下栏预览。列表保持运行以接纳异步内容，只有当前栏目和预览栏处理卡片子树。

调整栏目时修改声明，运行生成器并查看行为测试。生成器的 `--check` 只检查。外观逐文件快照由 `tools/appearance_snapshot.py` 管理，它报告具体变化文件，不再还原多轮历史补丁。

## 液态玻璃怎样工作

皮肤中的 16×4 标记 PNG 带有小型绘制标记。可选渲染器在 GLES2 上传与绘制调用中识别标记，捕获背景并进行模糊与折射。标记协议由生成工具、渲染器与回归共同核对。

启动加载器核对用户偏好、宿主、渲染器与包内材质清单。运行观察再确认实际绘制状态。加载失败或运行失效时使用原版材质。变更关键 XML 后运行 `tools/update_glass_assets.py`，正常安装时由完整签名包更新相应安装身份。

## 其他资料

- [静态依赖图工具](docs/architecture/graph-tool.md) 用于查引用和保存静态证据。
- `docs/architecture/` 内的旧验收材料按其版本阅读。
- `native/ce-original-audio-handoff-20261022` 的测试夹具和 `native/ce-jsonrpc-schema-20261022` 的协议与编译工具仍被回归引用。
- 已删除的独立实验可从 Git 的 `781c877` 查回。产品不会打包这些快照。

