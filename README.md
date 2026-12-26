<div align="center">

<h1>波比 TV</h1>

<p><strong>为客厅大屏打造的 Kodi 21 影院体验</strong></p>

<p>
  跑在官方原版 CoreELEC 21.3 / Kodi 21 上，免刷机、免 SSH。<br />
  用遥控器浏览自己的片库、网盘与订阅，交给 Kodi 播放。兼容的 CoreELEC 设备可启用实时液态玻璃。
</p>

<p>
  <a href="https://github.com/2223M1/bobbi-tv/releases/latest"><strong>下载最新版</strong></a> ·
  <a href="https://gitcode.com/BobbiZerri/bobbi-tv-updates/releases">国内镜像 (GitCode)</a> ·
  <a href="#核心能力">核心能力</a> ·
  <a href="#快速安装">快速安装</a> ·
  <a href="#日常使用">日常使用</a> ·
  <a href="https://github.com/2223M1/bobbi-tv/issues">反馈</a>
</p>

<br />

<img src="assets/screenshots/home.png" alt="波比 TV 首页、侧边栏与实时液态玻璃控制中心" width="100%" />

</div>

---

## 核心能力

| 在客厅想做什么 | 从这里开始 |
| --- | --- |
| 接着上次看 | 首页“继续观看”汇总本机、Emby、Jellyfin 和 Plex。相同影片的不同版本各自保留进度。服务器能提供明确版本和用户进度时，播放会按对应账号同步。 |
| 找片和选版本 | 打开电影、剧集或动漫，查看演员、相关推荐和可用版本。可把常用目录钉到首页，自定义栏目顺序、显隐与海报密度。 |
| 添加自己的内容 | 支持媒体服务器、网盘、CD2、SMB、NFS、WebDAV、本地或 USB 目录，以及 [TVBox 和苹果 CMS](docs/tvbox-t4-bridge.md)。自动归类会参考本地 NFO、服务器信息、片名标识和已有缓存，冲突时保留人工选择。 |
| 用手机遥控 | 用 Yatse 或 iOS 的 Official Kodi Remote 代替遥控器输入地址、搜索和播放。文件上传和批量整理可临时打开手机页面。关闭授权后页面失效。 |
| 播放中调整 | 打开播放菜单切换音轨、找字幕、调延迟或倍速。可用选项取决于当前影片和播放器。播放信息按 Kodi 实际报告显示。 |

## 快速安装

从 [GitHub Releases](https://github.com/2223M1/bobbi-tv/releases/latest) 或 [GitCode 镜像](https://gitcode.com/BobbiZerri/bobbi-tv-updates/releases) 下载名称包含 **Kodi-Installer** 或 **完整安装包** 的 ZIP。把它原样放到 U 盘或盒子能访问的目录。发布页的 `.bobbi-update.zip` 供电视端自动更新使用，`Source code` 供开发者查看。

1. 打开 Kodi 的 **插件 → 从 ZIP 文件安装**。首次安装时按 Kodi 提示允许未知来源，选择完整安装包。
2. 在程序插件里打开 **波比 TV · 开始使用**，按屏幕提示确认。若 Kodi 询问是否保留临时皮肤，选 **是**。
3. 选择第一项进入影院。Kodi 询问“保持皮肤？”时选 **是**。兼容的原厂 CoreELEC 主档案首次安装默认选中实时玻璃。选择它会在用户区添加可撤销的启动项，保存皮肤后只重启 Kodi。选 **经典外观** 可直接进入，无需添加启动项。错过倒计时可重新打开 **波比 TV · 影院设置**。
4. 从 **粘贴地址或分享码** 或 **资料库 → 添加来源** 连接自己的内容。只看本地目录不需要登录第三方账号。需要 BT 时再到影院设置启用本地助手。

安装中断时重新打开 **波比 TV · 开始使用**，按提示恢复或重试。发行版与开发分支的菜单可能略有差异。

## 日常使用

- **手机键盘**　进入“手机遥控 · Yatse / iOS”，在可信局域网按向导设置 Kodi 认证。电视弹出输入框后，用手机键盘粘贴。手机没有自动弹出键盘时，可手动打开。详见[连接指南与九条可选快捷指令](docs/phone-remote-and-device-health.md)。
- **实时液态玻璃**　在 **设置 → 外观与交互 → 液态玻璃** 查看状态或关闭。开启后，原厂 Kodi 启动时加载已核验的渲染库。系统未读入新启动配置时，盒子下次启动后生效。该功能有设备和驱动要求，未通过验证的窗口使用内置材质。主程序、固件和播放器保持原样。关闭后移除波比创建的启动项。
- **片库和订阅**　把目录加入片库后，进入“片库索引与任务”检查匹配结果。人工修正优先，原文件保持不变。部分 T3 站点需要[外部服务](docs/tvbox-spider-service.md)。电视端不执行上传的未知脚本或 JAR。
- **设备与备份**　从设置打开“一键设备体检”查看显示、音频和遥控状态。“USB、遥控器与档案备份”可管理可移动盘和遥控预设，备份当前档案的常用偏好。偏好备份不包含账号、片库和观看记录。
- **更新与恢复**　停播后进入“影院设置 → 更新与恢复”。程序回退只恢复上一套可用程序。选择“返回 Kodi 界面”可切回原皮肤。“检查与诊断”中可关闭默认开启的匿名版本与步骤耗时回传。

## 反馈与开发

- 欢迎提交 [Issue](https://github.com/2223M1/bobbi-tv/issues)，附上设备型号、CoreELEC / Kodi 与波比 TV 版本、片源类型及报错截图即可。
- 产品源码主要位于 `addons/`，Python 与皮肤开发无需编译 Kodi。可先阅读 [架构导览](ARCHITECTURE.md)、[开发与验证指南](CONTRIBUTING.md) 与 [领域词汇](GLOSSARY.md)。

---

## 致谢

感谢波比梓狸伟大的构想与实现。
