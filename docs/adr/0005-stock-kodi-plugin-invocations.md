# ADR-0005 · 原厂 Kodi 的目录调用与档案隔离

实机回归后继续保留 [ADR-0003 第四项](0003-stock-kodi-liquid-glass-and-lazy-runtime.md) 的独立解释器，并遵守 [ADR-0002](0002-deep-module-seams-and-profile-fencing.md) 的档案隔离要求。本决策只涉及 `plugin.video.bobbi` 的目录和动作入口。原厂 Kodi 21.3 即可运行。

## 2026-12-26 的原厂实机修订

原厂 CoreELEC 21.3 的隔离档在卸载、修复皮肤并并发启动首页栏目时，曾在进入 Python 脚本之前的 `PySys_SetObject("argv", ...)` 处崩溃。独立的退出测试也在 Kodi 的异步回调清理中出现过崩溃。两处栈不同，现有证据不能把它们归为同一原因。主插件关闭原厂解释器复用，在入口执行前就隔离并发调用。下方记录保留原有复用试验的行为和约束。

服务脚本在读取安装日志前创建一次 `xbmc.Monitor`。Kodi 停止解释器时只对已经注册的监听器置位。注册必须覆盖耗时的模块导入、播放器初始化和换肤。辅助任务、首页与播控只在影院皮肤使用期间接收事件。

## 原厂的行为

[ScriptRunner](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/generic/ScriptRunner.cpp#L62-L80) 从插件元数据读取开关。[调度器](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/generic/ScriptInvocationManager.cpp#L180-L203) 只考虑上一次调用，[复用条件](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/generic/LanguageInvokerThread.h#L28-L31) 包括脚本路径相同且执行已完成。穿插其他脚本、并发访问或上次异常都可能冷启动。

[PythonInvoker](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/python/PythonInvoker.cpp#L237-L386) 每次重设参数并重新打开入口文件，同一个 `__main__` 和已导入模块仍可存在。它在脚本返回后等待子线程结束，随后才允许复用。服务、OSD 脚本和其他插件各自拥有执行环境。

## 一次调用由谁负责

- `bobbi.py` 在入口检查安装日志，然后将当前参数交给既有路由。默认所有自研业务模块的全局变量只属于本次调用。调用结束时释放已经使用的对话框、连接、设置快照、HTTP 会话和缓存，移除本次加载的业务模块及临时来源路径。失败的历史写入按原档案根目录保留操作记录，下一次访问该档案才允许提交。
- 若脚本返回时仍有子线程，入口推迟释放它仍可能使用的资源。下一次调用先确认线程已经退出，再完成清理。若 Kodi 直接终止这个解释器，由退出回调收尾。路由异常和 `SystemExit` 保持原语义。
- Trakt 登录信息和最近的在线搜索直接使用当前档案的存储。列表缓存按档案、用户和登录凭据摘要分开，网络调用前后核对归属。TMDb 配置由本次加载的客户端共享，语言、分页和登录状态不再写到进程环境。未启用的来源不会在根菜单加载客户端。

## 不同解释器共用的首屏内容

[public_page.py](../../addons/plugin.video.bobbi/lib/public_page.py) 仅为四条公开栏目保留首页前 20 张卡片的展示数据。后台任务可在已有本地数据上预热。读者同时核对当前皮肤会话、档案、语言和栏目修订。每份上限 128 Ki 个字符，最长保留 180 秒。登录状态、播放授权、Kodi 目录句柄和图片服务地址不进入这份数据。资源路径和上下文动作在交付前重新构建。

只有规范的第一页 URL 可命中。参数变化、取消、缓存失效或字段不合法时，原有目录协议仍负责请求。切换档案、离开影院和主动刷新会撤销此前的内容。首页先读本地快照。已有可用快照时，所有已启用栏目同时放行。如果没有一条公开栏目可用，先启动继续观看、资料库、媒体服务器和用户钉选。已有内容、调整过首行或隐藏了继续观看的档案直接放行推荐。空档案在首页停留三秒且空闲两秒后加载推荐。六秒后只要仍在首页、没打开弹窗也没在播放，就可以加载。此流程只控制首次挂载，不影响手动打开影视墙。初次读取失败时，Kodi 的计时器会在三秒后放行。

[原厂目录窗口](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/windows/GUIMediaWindow.cpp#L1575-L1607) 将插件刷新消息排到窗口初始化之后。[原厂控件](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/guilib/GUIControl.cpp#L317-L324) 先安排焦点动画，随后记录焦点状态。影院将一个不改变透明度的零时长焦点动作[排到渲染队列](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/guilib/GUIControl.cpp#L702-L727)，让 [OnFocus 回调](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/guilib/GUIControl.cpp#L791-L797) 在焦点生效后检查目录，不改变画面亮度。皮肤仅在首次取得焦点且确认有子项时跳过父目录。若弹窗、载入或刷新还未结束，交给计时器。两条路径消费同一份目录标记，后续主动返回上一级不会被弹回。

原厂 Kodi 在弹窗上层仍可报告主页处于活动状态。同一个控件编号在不同窗口中可能有不同含义。后台刷新、自动更新和焦点恢复都要检查 `System.HasVisibleModalDialog`。[Kodi 18 起弃用的旧条件](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/GUIInfoManager.cpp#L9833-L9835) 在 21.3 上会静默返回假。原厂兼容检查会拒绝仍使用旧条件的安装包。

## 复用试验及其代价

复用试验曾启用 `reuselanguageinvoker`。入口临时在 Python 的 `PathFinder` 之前安装一个仅处理自研源码的查找器。它沿用标准路径查找，复用编译结果，每次在全新的模块中执行。延迟解析类型注解，避免 `typing` 通过旧类保留整份模块。新增自研代码如需读取类型注解，应使用 `typing.get_type_hints`。

缓存按最近使用顺序淘汰，最多保存 96 个模块，所对应的源码总长不超过 1 MiB。该数值限制源码规模，实际堆占用另测。命中时核对路径、设备、文件编号、高精度时间和长度。入口与安装检查始终读取当前源码。安装事务或阶段变化时清空编译缓存，并重新解析插件此前加载的随包依赖。恢复、首次启动、用户切页都无需自行清缓存。

## 验收

`python -B -m pytest -q tests/test_plugin_invoker.py` 在隔离进程中反复执行入口脚本。测试保留 Home 和解释器，交错两套档案，覆盖登录变更、搜索键盘、目录句柄、播放、延迟线程、退出、更新与恢复。另用多份源码确认缓存淘汰，用 100 次连续切页检查存活线程、退出回调、模块、路径缓存和回收后的 Python 堆。

桌面测试只度量脚本行为。盒上须分别记录首次进入、连续翻页和穿插别的插件后再次进入，实测目录可用时间、进程常驻内存和待机开销。Yatse 请求也可能触发冷启动，不能据此保证所有页面的首屏时间。
