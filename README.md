<div align="center">

<img src="assets/bobbi-play.svg" alt="波比 TV" width="84" />

<h1>波比 TV</h1>

<p><strong>把客厅里的 CoreELEC / Kodi，做成每天都想打开的私人影院。</strong></p>

<p>
  跑在官方原版 CoreELEC 21.3 / Kodi 21 之上——免刷机、免 SSH、不改系统内核。<br />
  实时液态玻璃交互、全来源统一海报墙、专业级原片硬解，装完一个 ZIP 直接开看。
</p>

<p>
  <a href="https://github.com/2223M1/bobbi-tv/releases/latest"><strong>下载最新版</strong></a> ·
  <a href="https://gitcode.com/BobbiZerri/bobbi-tv-updates/releases">国内镜像 (GitCode)</a> ·
  <a href="#核心体验">核心体验</a> ·
  <a href="#三步安装">三步安装</a> ·
  <a href="#进阶与日常">进阶与日常</a> ·
  <a href="https://github.com/2223M1/bobbi-tv/issues">反馈</a>
</p>

<br />

<img src="assets/screenshots/home.png" alt="波比 TV 首页、侧边栏与实时液态玻璃控制中心" width="100%" />

</div>

---

CoreELEC 和 Kodi 拥有客厅里最顶级的音画底子——真 4K、杜比视界、无损源码直通、帧率自适应。但原生界面停留在十年前，找片、整理、选字幕、切版本处处都在消磨看片的心情。

**波比 TV** 不重造播放器，而是给这套顶级解码引擎换上现代、克制、顺手的影院外壳：打开电视就是海报墙，点开就能接着看。

## 核心体验

### 实时液态玻璃，原版 Kodi 直接运行
为 CoreELEC 打造的实时 GLES 折射毛玻璃控制中心与侧边栏。通透有层次，焦点反馈干脆利落，配套影院级导航音效，并支持自由编排首页栏目、显隐与海报墙密度。

### 一面海报墙，收拢所有片源
支持 **Emby、Jellyfin、Plex、115 网盘、CloudDrive2、SMB / NFS / WebDAV、本地与 U 盘目录**，以及 [TVBox 与苹果 CMS](docs/tvbox-t4-bridge.md)。后台静默刮削、新片持续自动入库、同片多版本归为一体，所有片源自然汇成一面干净的海报墙。

### 追剧不断档，记住你的每一次选择
首页「继续观看」打通本机与多台媒体服务器，同一影片的不同版本各自保存进度。播放底栏一键切换 **上一集 / 下一集**，拖到片尾自动顺滑衔接下集；切集或切换版本时，自动沿用你选好的音轨与中文字幕。

### 发烧级原片输出，一寸不妥协
完整保留原厂 Kodi 播放核心，帧率匹配、音频源码直通、蓝光原盘与杜比视界规格原汁原味呈现。播放中一键直达音轨切换、中文字幕查找、倍速、音画延迟与实时信号编码面板。

### 手机就是最好的遥控器
原生配合 Android **Yatse** 与 iOS **Official Kodi Remote**。用手机直接粘贴地址与分享码，免去遥控器方向键逐字拼写；提供 [22 条影院快捷指令](docs/phone-remote-and-device-health.md)，一键呼出搜索、字幕、音轨、VS10 与控制中心。

### 家庭多档案，省心免维护
家人共用一台盒子，各自拥有独立的片库、偏好与观看进度。内置 GitHub / GitCode 双镜像在线更新、一键设备体检、遥控器按键预设、U 盘安全弹出与一键版本回退，装好之后长期无感使用。

---

## 三步安装

前往 [GitHub Releases](https://github.com/2223M1/bobbi-tv/releases/latest) 或 [GitCode 国内镜像](https://gitcode.com/BobbiZerri/bobbi-tv-updates/releases)，下载文件名带 **`Kodi-Installer`**（完整安装包）的 ZIP，放入 U 盘或局域网共享目录即可。

> 发布页中的 `.bobbi-update.zip` 仅供电视端在线自动更新使用，无需手动安装。

1. **安装完整包** — 打开 Kodi，进入 **插件 → 从 ZIP 文件安装**，选中完整安装包 ZIP（首次安装按提示允许未知来源）。
2. **进入波比影院** — 打开程序插件 **波比 TV · 开始使用**，按屏幕引导确认即可完成配置（兼容的 CoreELEC 设备会自动启用实时液态玻璃）。
3. **接入你的内容** — 进入 **添加来源**，连接 Emby / Jellyfin / Plex、网盘、NAS 或本地目录，立刻开看。

---

## 进阶与日常

- **手机遥控与快捷指令** — 在电视进入 **设置 → 账号与来源 → 手机遥控 · Yatse / iOS** 完成配对；完整配置与 22 条快捷指令见 [手机遥控与设备体检指南](docs/phone-remote-and-device-health.md)。
- **家庭多档案** — 切换到新的 Kodi 档案后，在程序插件里打开 **波比 TV · 开始使用 → 在当前档案启用影院**，无需重装。
- **扩展片源** — TVBox / 苹果 CMS 接入方式见 [TVBox 与 T4 桥接说明](docs/tvbox-t4-bridge.md) 与 [T3 外部服务说明](docs/tvbox-spider-service.md)；需要 BT 时可在影院设置中一键启用本地助手。
- **更新、切换与卸载** — 在 **影院设置 → 更新与恢复** 可一键在线更新或回退至上一版本；在 Kodi 外观设置中随时切回其他皮肤；需要彻底移除时，通过 **波比 TV · 开始使用** 一键卸载，个人片库与观看记录不受影响。

---

## 开发与参与

产品代码位于 `addons/`，Python 与皮肤 XML 修改即生效，无需编译 Kodi。

- 了解整体设计与模块边界：[架构导览](ARCHITECTURE.md) · [领域词汇](GLOSSARY.md)
- 本地测试、构建与验证：[开发与验证指南](CONTRIBUTING.md)
- 问题反馈与建议：欢迎提交 [Issue](https://github.com/2223M1/bobbi-tv/issues)，附上设备型号、版本号与现象描述。

---

## 致谢

感谢波比梓狸伟大的构想与实现。
