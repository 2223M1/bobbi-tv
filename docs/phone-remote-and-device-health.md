# 手机遥控与设备体检

安装后可直接进入波比影院。需要手机输入时，在电视上打开「设置 → 账号与来源 → 手机遥控」。使用 Kodi 默认皮肤时，也可直接打开「影院设置」里的手机遥控。

## 家人用自己的 Kodi 档案

第一次切换到独立档案时，Kodi 可能停用第三方插件。进入「我的插件 → 程序插件」，启用并打开「波比 TV · 开始使用」。选择「在当前档案启用影院」，在 Kodi 询问是否保持皮肤时选择「是」。

多个档案共用已安装的程序。每个档案单独保存波比 TV 账号、观看记录和偏好。Kodi 的媒体数据库和目录是否共享，取决于创建档案时的选择。

## 连接手机

1. 让手机和电视连接同一家庭网络。在已解锁的主档案中打开「手机遥控」，选择「配对手机」，输入 4 到 6 位数字作为遥控密码。如果 Kodi 提示开启远程控制，请按屏幕提示操作。
2. 在 Android 的 Yatse 或 iOS 的 Official Kodi Remote 中添加 Kodi。使用电视显示的地址、端口、用户名 kodi 和刚才设置的数字密码。电视不会再次显示密码。
3. 如果已经开启 Kodi 网页服务，在「连接步骤与设置状态」查看当前地址和端口，用已有账号连接。需要修改密码时，选择「打开 Kodi 服务设置」。也可以在手机遥控菜单开启或关闭自动发现。
4. 选择「试用手机键盘」。电视显示输入框后，用手机输入网址或分享码。要上传文件，请在「添加来源」里选择「从手机上传文件」。

**请保留 HTTP 认证，并将遥控端口限制在家庭网络内。** HTTP 传输不加密。若在 Kodi 中另行启用局域网应用控制，同一网络中的设备可通过 TCP 9090 或 UDP 9777 免密控制 Kodi。手机配对不自动开启这两项。

详见 [Kodi 控制设置](https://kodi.wiki/view/Settings/Services/Control)、[Kodi 21.3 服务开关](https://github.com/xbmc/xbmc/blob/21.3-Omega/system/settings/settings.xml) 和 [Yatse 连接指南](https://www.yatse.tv/wiki/configure-kodi-remote-control-access)。

## 用遥控器接上 NAS

打开「资料库 → 添加来源」。选择「浏览附近的共享」查找家庭网络上的目录，也可粘贴 SMB、WebDAV 或 AList 地址。选择「查找媒体服务器」可发现 Emby、Jellyfin 和 Plex。

公开目录使用访客访问。私有目录请在账号和密码输入框分别填写登录信息。添加后可直接浏览，也可以选择扫描目录，让影片出现在资料库。

## 在电视上批量整理

打开「批量整理资料库」，选择来源和要整理的文件。可按季整理剧集，或按片名和年份查找匹配结果。提交后，电视显示本次保存的数量。如果文件列表已更改，请刷新后重新选择。

## 可选的 Yatse 快捷指令

在 Android Yatse 的自定义指令面板点「+」，选 **Built-In**。显示名可自定，指令栏逐条粘贴下面的完整内容，包含括号。部分自定义功能或按键绑定可能需要 Unlocker。免费用户和 iOS 用户可以通过电视上的相应菜单操作。也可以使用单独的可选指令包。操作方法见 [Yatse 自定义指令](https://www.yatse.tv/wiki/yatse-custom-commands)。

| 目的 | Built-In 指令 |
| --- | --- |
| 搜索 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_search_prompt&section=multi)` |
| 粘贴地址或分享码 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)` |
| 播放时找中文字幕 | `RunScript(script.bobbi.opensubtitles)` |
| 一键设备体检 | `RunScript(script.bobbi.setup,device_health)` |
| 播放信息与 DV FEL/MEL 信号 | `ActivateWindow(PlayerProcessInfo)` |
| 切换字幕 | `RunScript(script.bobbi.setup,remote,subtitles)` |
| 波比皮肤的音轨 | `RunScript(script.bobbi.setup,remote,audio)` |
| VS10 菜单，需波比皮肤和设备支持 | `RunScript(script.bobbi.setup,remote,vs10)` |
| 控制中心 | `ActivateWindow(ShutdownMenu)` |
| 资料库 | `ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)` |
| 全部作品 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=works)` |
| 批量整理资料库 | `RunPlugin(plugin://plugin.video.bobbi/?action=personal_catalog_manage&mode=batch)` |
| 继续观看 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=watch)` |
| 播放控制 | `ActivateWindow(VideoOSD)` |
| 上一集 | `RunScript(script.bobbi.setup,remote,previous_episode)` |
| 下一集 | `RunScript(script.bobbi.setup,remote,next_episode)` |
| 字幕延迟 | `Action(SubtitleDelay)` |
| 音频延迟 | `Action(AudioDelay)` |
| 书签与章节 | `ActivateWindow(VideoBookmarks)` |
| 播放速度（波比皮肤） | `RunScript(script.bobbi.setup,remote,speed)` |

在全屏播放时打开播放工具，按返回键收起。速度面板根据播放器能力显示倍速或快进快退。要查看电视或功放接收的信号，请打开对应设备的信号信息。

**章节与队列**　单个文件的「上一个」「下一个」优先使用经过核对的服务器片段，否则采用 [Kodi 进度条公布的章节刻度](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/guilib/guiinfo/PlayerGUIInfo.cpp#L692-L706) 和当前播放时间。在 AM6B+ 上，硬解缓冲期间 Kodi 报告的章节名称可能领先画面。暂停栏显示片名、时长和刻度，章节列表从「书签与章节」打开。跳转由原厂播放器执行，实际位置受关键帧和刻度精度影响。对本地 MKV，按切章键时会读取文件开头最多 64 KiB。在单一平面章节表、总时长、章节数和每个整秒刻度都对应时，采用[文件中的章节起点](https://www.matroska.org/technical/elements.html#ChapterTimeStart)补足[原厂 Kodi 截掉的不足一秒的部分](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/cores/VideoPlayer/DVDDemuxers/DVDDemuxFFmpeg.cpp#L1931-L1942)。网络地址、云盘挂载和无法核实的文件沿用原厂刻度。多项队列与无刻度的普通视频保留 [Kodi 自己的上一项、下一项处理](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/builtins/PlayerBuiltins.cpp#L698-L739)。

在 Amlogic 上长时间暂停后跳转，[硬解超时可能清空解码缓冲](https://github.com/CoreELEC/xbmc/blob/acc0fc66bc6af69c31a93c5d17e36900343263b7/xbmc/cores/VideoPlayer/DVDCodecs/Video/AMLCodec.cpp#L2531-L2537)。对于已核对的本地 MKV，如果播放控制面板仍打开、播放器仍暂停，且两次读到的时间都明显超过章节起点，影院会再定位一次。换片、关闭面板、恢复播放或发出新的跳转都会中止这次检查。

### 可选的手机指令包和快速移动

包内包括上表 20 条命令和四个方向操作。优先在 Yatse 里配置 Kodi 的 HTTP 服务，默认端口 8080。传输方式、主机和认证由客户端管理。指令包使用 [Kodi 21.3 的 JSON-RPC 接口](https://kodi.wiki/view/JSON-RPC_API/v13.5)。字幕、音轨、VS10 与速度操作由盒子按当前皮肤解析。使用其他皮肤时打开 Kodi 自带的字幕、音轨或视频设置。

在 Android 手机解压 BobbiTV-Yatse-Shortcuts.zip，选择需要的 .yac 文件，用 Yatse 打开并检查方法和参数。文件沿用 [Yatse 社区公开样例](https://community.yatse.tv/t/useful-commands/1482) 的 v5 外层格式，内部根据 [JSON-RPC 编辑器字段](https://www.yatse.tv/wiki/yatse-custom-commands) 生成。Android 导入仍待实测。如未识别，请按包内使用说明手动填写方法和参数，或使用上表的 Built-In 备用指令。kodi-http.jsonl 中每行都是一条独立的 POST /jsonrpc 请求体，请勿整批执行。

快速移动可试用 Input.Up、Input.Down、Input.Left、Input.Right，参数均为空对象。每次只选一种方式。Yatse 的按键重映射面向非导航键。可以在源码目录用 python -B tools/build_yatse_shortcuts.py BobbiTV-Yatse-Shortcuts.zip 生成相同内容。

[原厂 Kodi 的事件客户端](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/network/EventClient.cpp#L352-L417) 可以合并仍在排队的同名按键。[方向动作队列](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/input/InputManager.cpp#L284-L309) 处理数字方向动作时不会按模拟量去重。结果仍会受到局域网、手机和当前界面负载的影响。

## 设备体检、存储和恢复

- 在「设置 → 更新与系统 → 一键设备体检」查看 HDMI、HDR、杜比视界、音频直通、CEC、遥控、可用空间和液态玻璃状态。缺少的数据标为「未知」。
- 在 CoreELEC 上插入 U 盘或 SD 卡。选择「USB、遥控器与档案备份 → USB 和 SD 卡」，打开分区，选择「添加到资料库」并命名。
- 推出前先关闭正在使用该分区的影片和文件。在已解锁的主档案中选择「安全推出」。如果设备有多个分区，请逐一推出后再拔出。
- 选择「遥控器按键预设」可应用 Ugoos UR02、CMCC 或 Zidoo V12。预设只使用驱动已经识别的按键。选择「还原原有按键」可撤销。Kodi 会让其他档案继承主档案映射，子档案可单独覆盖。已有自定义 `bobbi_remote.xml` 会备份为 `bobbi_remote.xml.bak`。详见 [Kodi 21.3 的按键映射加载顺序](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/input/keymaps/ButtonTranslator.cpp#L68-L72)。
- 选择「备份当前档案偏好」保存在本机。每个档案只保留最近一份。选择「恢复当前档案偏好」并确认即可恢复。备份包含常用播放开关和影院首页设置。删除整个档案也会删除本地备份。
