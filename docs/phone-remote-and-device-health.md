# 手机遥控与设备体检

安装后可直接进入波比影院。需要手机输入时，在电视上打开「设置 → 账号与来源 → 手机遥控 · Yatse / iOS」。使用 Kodi 默认皮肤时，也可直接打开「影院设置」里的手机遥控。

## 家人用自己的 Kodi 档案

第一次切到独立档案时，Kodi 可能默认停用第三方插件。在「我的插件 → 程序插件」里启用并打开「波比 TV · 开始使用」。选择「在当前档案启用影院」并确认，然后在新手向导里进入影院。已经启用的档案会直接显示「影院设置」。

多个档案共用已安装的程序。启用时会核对版本和服务状态，无需再装完整包。波比不会把另一档案的账号或观看记录复制过来。Kodi 的媒体数据库和目录是否共享，取决于你创建档案时的选择。新档案的控制设置需单独检查。

## 连接手机

1. 让手机和电视盒子连到同一个可信家庭网络。打开向导的「连接步骤与设置状态」，核对盒子的 IP 和实际 HTTP 端口。Kodi 默认使用 8080，已改过端口就沿用当前值。
2. 选择「设置密码和应用控制」，进入 Kodi 的「服务 → 控制」。保留「要求认证」，设置专用用户名和密码。开启 HTTP 遥控时，Kodi 会要求确认。已设好密码的用户也可以在主档案里直接选「启用 Kodi 认证遥控」。
3. 在 Android 的 Yatse 或 iOS 的 Official Kodi Remote 中添加 Kodi，输入 IP、端口和刚才的用户名密码，在手机上测试连接。若不想手动输入地址，可以在向导里选择启用 Zeroconf 自动发现。MAC 可供支持网络唤醒的设备使用。
4. 在向导中选择「试用手机键盘」，或从电视的「设置 → 账号与来源 → 粘贴地址或分享码」进入。出现 Kodi 输入框后，使用手机遥控的键盘输入。没有自动弹出键盘时，在遥控应用里打开键盘，或直接使用电视输入框。上传片库或配置文件另有入口。

**请勿将遥控端口暴露给公网。** HTTP 不加密。完整遥控可能还需要在「服务 → 控制」中允许本机和其他系统的应用控制 Kodi。其他系统使用的 JSON-RPC TCP（默认 9090）和 EventServer UDP（默认 9777）无需密码，同一网络的人都可能操作 Kodi。向导显示这些开关，是否启用由你在 Kodi 原生设置中决定。在公共网络、访客网络或不确定谁能接入时，保持关闭。向导只回读设置，实际连通性、端口和网络唤醒请用手机验证。

详见 [Kodi 控制设置](https://kodi.wiki/view/Settings/Services/Control)、[Kodi 21.3 服务开关](https://github.com/xbmc/xbmc/blob/21.3-Omega/system/settings/settings.xml) 和 [Yatse 连接指南](https://www.yatse.tv/wiki/configure-kodi-remote-control-access)。

## 用遥控器接上 NAS

在波比影院打开 **添加来源 → 快速添加**。知道地址时，选择「粘贴地址或分享码」。不知道地址时，选择「查找媒体服务器」找 Emby、Jellyfin 和 Plex，或「浏览附近的共享」打开 Kodi 自带的网络位置。设备需要在同一受信任局域网且已公开相应服务。搜索不到时仍可在「文件夹」中选择 SMB / NFS，或在「网盘」中输入 WebDAV 地址。

粘贴 SMB、WebDAV 或 AList 共享地址后，电视会显示协议和主机。公开目录选 **匿名添加**，需要认证就选 **使用账号**，按提示单独填写用户名和密码。NFS 选 **添加**。请勿把密码放进地址。选 **取消** 或按返回可以退出。添加后可以直接浏览，也能稍后再选 **扫描** 加入海报墙。

选择设备内的实际影片文件夹。波比只保存确认过的地址和单独填写的认证信息。请核对来源名称、主机及路径，遇到未加密提示时优先使用 HTTPS。若 Kodi 已经保存这个目录，在「更多方式」中可以直接选 **查找 Kodi 已保存的共享**。

## 在电视上批量整理

从 **设置 → 账号与来源 → 批量整理片库** 选择当前来源。本机、CD2 和网络文件夹还没有收录作品时，可直接选「扫描此来源」。完成后，选「预览自动匹配」一次检查最多 20 个可用文件。也可以按状态筛选，跨页勾选最多 100 个文件，再选「处理已选的项目」。核对片名、原文件和版本后，只有确认保存才会写入人工整理记录。

每 5 项为一批。返回或停止只取消还没提交的批次。网络中断后可核对原提交回执，避免反复写入。多人共用盒子时，切换 Kodi 档案会终止原有选择。

## 可选的 Yatse 快捷指令

在 Android Yatse 的自定义指令面板点「+」，选 **Built-In**。显示名可自定，指令栏逐条粘贴下面的完整内容，包含括号。部分自定义功能或按键绑定可能需要 Unlocker。免费用户和 iOS 用户可以通过电视上的相应菜单操作。也可以使用单独的可选指令包。操作方法见 [Yatse 自定义指令](https://www.yatse.tv/wiki/yatse-custom-commands)。

| 目的 | Built-In 指令 |
| --- | --- |
| 搜索 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_search_prompt&section=multi)` |
| 粘贴地址或分享码 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)` |
| 播放时找中文字幕 | `RunScript(script.bobbi.opensubtitles)` |
| 一键设备体检 | `RunScript(script.bobbi.setup,device_health)` |
| 播放信息与 DV FEL/MEL 信号 | `ActivateWindow(PlayerProcessInfo)` |
| 波比皮肤的字幕轨道 | `RunScript(script.bobbi.setup,remote,subtitles)` |
| 波比皮肤的音轨 | `RunScript(script.bobbi.setup,remote,audio)` |
| VS10 菜单，需波比皮肤和设备支持 | `RunScript(script.bobbi.setup,remote,vs10)` |
| 控制中心 | `ActivateWindow(ShutdownMenu)` |
| 资料库 | `ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)` |
| 全部作品 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=works)` |
| 批量整理片库 | `RunPlugin(plugin://plugin.video.bobbi/?action=personal_catalog_manage&mode=batch)` |
| 继续观看 | `RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=watch)` |
| 播放控制 | `ActivateWindow(VideoOSD)` |
| 上一集 | `RunScript(script.bobbi.setup,remote,previous_episode)` |
| 下一集 | `RunScript(script.bobbi.setup,remote,next_episode)` |
| 字幕延迟 | `Action(SubtitleDelay)` |
| 音频延迟 | `Action(AudioDelay)` |
| 书签与章节 | `ActivateWindow(VideoBookmarks)` |
| 播放速度（波比皮肤） | `RunScript(script.bobbi.setup,remote,speed)` |

播放工具请在视频全屏播放时打开，按返回键收起。速度面板根据原厂播放器的能力显示倍速或快进快退。打开延迟面板不会改动数值。播放信息仅显示播放器可提供的数据，无法据此认定电视接收到了完整信号。

**章节与队列**　单个文件的「上一个」「下一个」优先使用经过核对的服务器片段，否则采用 [Kodi 进度条公布的章节刻度](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/guilib/guiinfo/PlayerGUIInfo.cpp#L692-L706) 和当前播放时间。在 AM6B+ 上，硬解缓冲期间 Kodi 报告的章节名称可能领先画面。暂停栏显示片名、时长和刻度，章节列表从「书签与章节」打开。跳转由原厂播放器执行，实际位置受关键帧和刻度精度影响。对本地 MKV，按切章键时会读取文件开头最多 64 KiB。在单一平面章节表、总时长、章节数和每个整秒刻度都对应时，采用[文件中的章节起点](https://www.matroska.org/technical/elements.html#ChapterTimeStart)补足[原厂 Kodi 截掉的不足一秒的部分](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/cores/VideoPlayer/DVDDemuxers/DVDDemuxFFmpeg.cpp#L1931-L1942)。网络地址、云盘挂载和无法核实的文件沿用原厂刻度。多项队列与无刻度的普通视频保留 [Kodi 自己的上一项、下一项处理](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/builtins/PlayerBuiltins.cpp#L698-L739)。

在 Amlogic 上长时间暂停后跳转，[硬解超时可能清空解码缓冲](https://github.com/CoreELEC/xbmc/blob/acc0fc66bc6af69c31a93c5d17e36900343263b7/xbmc/cores/VideoPlayer/DVDCodecs/Video/AMLCodec.cpp#L2531-L2537)。对于已核对的本地 MKV，如果播放控制面板仍打开、播放器仍暂停，且两次读到的时间都明显超过章节起点，影院会再定位一次。换片、关闭面板、恢复播放或发出新的跳转都会中止这次检查。

### 可选的手机指令包和快速移动

包内包括上表 20 条命令和四个方向操作。优先在 Yatse 里配置 Kodi 的 HTTP 服务，默认端口 8080。传输方式、主机和认证由客户端管理。指令包使用 [Kodi 21.3 的 JSON-RPC 接口](https://kodi.wiki/view/JSON-RPC_API/v13.5)。字幕、音轨、VS10 与速度操作由盒子按当前皮肤解析。使用其他皮肤时打开 Kodi 自带的字幕、音轨或视频设置。

在 Android 手机解压 BobbiTV-Yatse-Shortcuts.zip，选择需要的 .yac 文件，用 Yatse 打开并检查方法和参数。文件沿用 [Yatse 社区公开样例](https://community.yatse.tv/t/useful-commands/1482) 的 v5 外层格式，内部根据 [JSON-RPC 编辑器字段](https://www.yatse.tv/wiki/yatse-custom-commands) 生成。Android 导入仍待实测。如未识别，请按包内使用说明手动填写方法和参数，或使用上表的 Built-In 备用指令。kodi-http.jsonl 中每行都是一条独立的 POST /jsonrpc 请求体，请勿整批执行。

快速移动可试用 Input.Up、Input.Down、Input.Left、Input.Right，参数均为空对象。每次只选一种方式。Yatse 的按键重映射面向非导航键。可以在源码目录用 python -B tools/build_yatse_shortcuts.py BobbiTV-Yatse-Shortcuts.zip 生成相同内容。

[原厂 Kodi 的事件客户端](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/network/EventClient.cpp#L352-L417) 可以合并仍在排队的同名按键。[方向动作队列](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/input/InputManager.cpp#L284-L309) 处理数字方向动作时不会按模拟量去重。结果仍会受到局域网、手机和当前界面负载的影响。

## 设备体检、USB 和恢复

- 打开「设置 → 更新与系统 → 一键设备体检」，查看本机报告的 HDMI、HDR、杜比视界、直通设置、CEC、遥控设置、可用空间及液态玻璃状态。未获取的数据标为「未报告」。体检不启动播放、探测网络或修改设置。
- 在 CoreELEC 上插入 U 盘，在「资料库 → 添加来源 → 本机 / U盘 / 已保存目录」选择检测到的分区。也可从「USB、遥控器与档案备份 → USB 存储」添加。系统盘、网络挂载、存在嵌套挂载或设备身份不明的目录不会提供弹出操作。仍可使用普通目录选择器。
- 弹出前先停止播放并结束拷贝。在已解锁的主档案中选中分区，选择「安全弹出」。每次仅处理一个分区，所有分区均已卸载后再拔盘。未确认卸载时请勿拔盘。
- 选择「遥控器按键预设」可应用 Ugoos UR02、CMCC 或 Zidoo V12。预设只使用驱动已经识别的按键。选择「还原原有按键」可撤销。Kodi 会让其他档案继承主档案映射，子档案可单独覆盖。已有自定义 `bobbi_remote.xml` 会保留。详见 [Kodi 21.3 的按键映射加载顺序](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/input/keymaps/ButtonTranslator.cpp#L68-L72)。
- 选择「备份当前档案偏好」保存在本机，同一档案保留最近一份。恢复时选择「恢复当前档案偏好」。备份包含常用播放开关，使用波比皮肤时还包括内置栏目顺序、显隐、导航和界面偏好。账号、密码、网址、来源、钉选内容、观看记录、远控权限和 Kodi 系统设置不会进入备份。删除整个档案也会删除其本地备份。
