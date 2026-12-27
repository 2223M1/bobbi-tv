# ADR-0002 · 原厂 Kodi 中的档案、播放与更新边界

已采纳，2026 年 12 月按 CE2256 实现修订。本文约定一次操作如何获得数据和提交权限。术语见 [领域词汇](../../GLOSSARY.md)。

## 为什么要在交付时复核

电视在等待用户确认、服务器回包或播放器启动时，可能已经换了 Kodi 档案、登录或影片版本。即使最后切回同一个名字，旧的请求也可能已经失效。每个入口只捕获一次档案，在交付前复查该绑定。观察到切换后，旧绑定永久失效。新操作重新取得绑定。

## 各模块负责的决定

| 操作 | 负责模块 | 交付前必须成立的条件 |
| --- | --- | --- |
| 浏览与遥控 | `lib.router`、`lib.nav.plugin_root`、`bobbi_platform.remote_commands` | 只接受预定义动作。根目录只发布文件夹。皮肤专用窗口只由盒子为当前皮肤解析。 |
| 来源与登录 | `ProfileBinding`、`ProfileRegistryGate`、`server_accounts.Accounts` | 档案、来源及代际仍与发起请求时一致。切回旧名称不复活旧登录。 |
| 扫描与海报墙 | `CatalogService`、`MediaIndex`、`catalog_match` | 先限定当前可见来源，再按作品聚合。自动候选遇到冲突就留待确认，人工修订优先。 |
| 服务器浏览 | `server_online`、`server_emby`、`server_plex`、`EmbyDirectoryFence` | 协议适配器校验用户、媒体与版本。目录页只能给同一来源的海报提供短时标签。 |
| 起播与续播 | `OwnedPlaybackReservation`、`StandardSession`、`StandardPlayback` | 播放请求仍有效，文件及原来源核验通过。提交 URL 后还需 Kodi 的实际播放事件。 |
| 观看记录 | `HistoryWriter`、`FileHistory`、`EmbySessionReporter` | 按请求和文件核对位置与结束原因。服务器写回还要复查账号、选定版本与远端进度。 |
| 手机上传 | `CompanionDrop`、`PhoneManagement` | 一次扫码只接收来源文件或当前片源的字幕。片库编辑、提交回执与任务管理留在电视端。 |
| 安装恢复 | `ce_install_ui`、`ce_kodi_host`、`Installer`、`ce_entry` | 安装锁、签名、版本、日志和 Kodi 回读共同决定可执行的步骤。恢复只处理程序和本次安装拥有的状态。 |

`bobbi_core` 保存与 Kodi 无关的规则。协议、档案和存储适配器位于 `bobbi_platform`。插件把 Kodi 窗口、播放器和设备生命周期连接到这些接口。测试通过 [FakeKodiHost](../../tests/fake_kodi_host.py) 提供 Kodi 调用替身，涉及文件、事务或进程退出时使用真实临时目录、SQLite 和独立解释器。

## 共享数据库与撤销

- 每个档案拥有自己的 `libraries.sqlite3`。首次写入启用 WAL。读取旧档案不迁移库。短时海报请求在同一 Host 内串行复用只读连接，文件原子替换后重开连接。
- 读快照可能与并发注销重叠。播放准入和本地提交使用新核验或短事务，在同一连接内重查来源身份。事务内的嵌套核验复用该连接。若外部设置已变化，释放事务后再通知撤销，避免回调重入锁。
- 服务器推送只提供待核对的编号。已完成扫描的登记目录可以接纳经服务器确认的新增成员。撤销目录、离线、超时或单条删除事件都不能把一批作品判为缺席。完整条件见 [个人片库约定](../personal-library-contract.md)。
- 在线片名匹配默认关闭。明确授权后，空闲时只查询规范化片名，年份、季集、来源信息留在本机。返回后重新检查档案、来源、人工修订和文件状态。

## 皮肤和程序有不同的生命周期

`plugin.video.bobbi` 关闭解释器复用。Python 自行校验字节码。每次目录调用释放自己持有的连接和资源，细节见 [ADR-0005](0005-stock-kodi-plugin-invocations.md)。

原厂 Kodi 拥有播放器。切出影院会撤销这次皮肤访问的输入、栏目订阅和空闲任务，保留正在播放的会话。切回时重新取得窗口和来源。StockOSD 由事件唤醒，Host 保留处理 Kodi 回调和退出所需的常规节拍。原厂限制与渲染回退见 [ADR-0003](0003-stock-kodi-liquid-glass-and-lazy-runtime.md)。

多个档案共用已安装的程序。安装日志、恢复锁和防降级高水位归主档案，通知和偏好跟随当前档案。CE2255 的启动入口按固定清单提取平台文件。CE2256 构建时也把新增依赖放进签名启动组件，两份内容必须相同。这样旧入口能够升级，新入口能够独立运行，仓库只维护一份源码。

## 验证

运行 `python -B -m pytest -q tests/test_server_stream_registration.py tests/test_catalog_server_updates.py tests/test_catalog_keywords.py tests/test_yatse_shortcuts.py tests/test_android_maintenance.py` 检查关键交付点。设备验收另行记录原厂二进制、皮肤切换、安装恢复、真实播放、按键落点和实时绘制。模拟测试无法核实手机导入或 HDMI 接收端的实际信号。
