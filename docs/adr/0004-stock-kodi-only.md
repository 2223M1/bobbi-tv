# ADR-0004 · 原厂 Kodi 是唯一运行目标

已采纳。取代 [ADR-0001](0001-coreelec-python-xml-and-optin-glass.md) 与 [ADR-0003](0003-stock-kodi-liquid-glass-and-lazy-runtime.md) 中保留宿主补丁、探测私有接口和双播放器的决定。沿用 [档案隔离](0002-deep-module-seams-and-profile-fencing.md) 和逐窗口验证玻璃的要求。解释器生命周期见 [ADR-0005](0005-stock-kodi-plugin-invocations.md)。

## 安装由谁负责

用户在原厂 Kodi 的插件浏览器选择完整安装 ZIP，再打开“波比 TV · 开始使用”。安装器核对签名、版本、存储空间、依赖和已有档案的数据兼容性。它只更新属于 Bobbi 的程序，保留 Kodi 管理的上游依赖。切换皮肤仍由 Kodi 限时确认。恢复中断安装、回退上一套程序、恢复个人偏好是三个独立操作。

常规影院功能只依赖插件、皮肤和公开的 Kodi 接口。仓库不再提供定制 Kodi 构建、二进制替换或私有播放器分支。Android 外部助手单独分发，不能替换 Kodi，也不是安装影院的前提。构建后运行 [交付检查](../../tools/check_stock_kodi.py) 逐组件检查清单、入口和归档内容。检查对象是实际交付文件，设备上仍须独立比对运行进程和安装结果。

## 选择与播放如何衔接

1. 一次选源只捕获一个 Kodi 档案、服务和账号。候选来自本地索引或在线查询。自动归类没有替用户选择文件的权限。手选、直连、挂载与受控 BT 在交付前复核原文件、请求与取消状态。
2. [交付](../../addons/script.module.bobbi.platform/lib/bobbi_platform/playback.py) 只使用 Kodi 解析回调或原厂播放器入口。已交付不代表已经起播。常驻 [StandardPlayback](../../addons/plugin.video.bobbi/lib/services/standard_playback.py) 从实际项目、路径、时钟和终止事件收集证据，[StandardSession](../../addons/script.module.bobbi.platform/lib/bobbi_platform/standard_session.py) 决定何时保存进度、释放资源或继续下一集。归属不明时不推断看完。
3. 精确文件的历史按档案、请求、文件、代次和会话隔离。唯一写入队列在饱和时才合并同一会话的新报告。旧档案已接收的写入只排空到原位置。服务器报告需要可比较的用户状态和准确版本。首页合并显示不赋予跨文件、跨服务器的写权限。
4. 播放菜单通过 Kodi 通知交给常驻观察者。弹窗返回后复核原播放和轨道。原厂 JSON-RPC 无法把读取与执行合成一个原子操作，结果不明时不重发。远端控制走 Kodi 的事件、目录与文本接口。普通遥控不需要浏览器、付费快捷键或额外常驻端口。

## 实时玻璃的额外条件

包内皮肤材质开箱可用。兼容的 CoreELEC 主档案首次安装时，首选项是「进入影院 · 实时玻璃」，同时列出经典外观。只有用户明确选择实时玻璃并在 Kodi 里保留皮肤后，[首装流程](../../addons/script.module.bobbi.platform/lib/bobbi_platform/cinema_start.py) 才能启用实时折射。后台启动、自动更新和新建子档案不代替用户选择。此选项在用户区写入可撤销的 `/storage/.config/system.d/kodi.service.d/86-bobbi-opt-in-glass.conf` 和守卫副本，经 Kodi 重启加载已验证的 GLES 库。它会改变该进程的启动环境。只有系统已重新读取启动配置、Kodi 已保存偏好、档案和版本未变且没有播放或弹窗时，首装才发送一次原厂 [RestartApp](https://kodi.wiki/view/List_of_built-in_functions) 动作。[CoreELEC 服务](https://github.com/CoreELEC/CoreELEC/blob/21.3-Omega/packages/mediacenter/kodi/system.d/kodi.service) 负责再次启动 Kodi。主程序、固件、内核和 CEC 设置保持原样。不接受额外启动配置时可一直使用静态材质。

[启动守卫](../../addons/script.module.bobbi.platform/lib/bobbi_platform/ce_glass_boot.py) 只接受明确授权、已完成的安装记录、配套材质和兼容的运行环境。冲突的已有启动文件不接管。加载、绘制、交换帧分别验证。切换场景或窗口后重新确认，无法确认时退回皮肤材质。不要用皮肤设置、映射库或单帧截图代替实际绘制证据。

## 如何复核

先运行 [持续集成检查](../../.github/workflows/verify.yml)。再在原厂空白档安装同一份签名 ZIP，验证拒绝和接受选项、回退与重启。家庭设备另记程序身份、已安装文件、用户数据摘要和同条件冷暖延迟。协议模拟、局域网实机和实体手机 App 分开记录。没有真实服务器、显示链或外设时，保留相应验收缺口。
