# 在波比 TV 连接 Plex

在“添加来源”里选 Plex，按电视提示在手机浏览器打开 [plex.tv/link](https://plex.tv/link)，输入电视显示的四位短码。选择 Plex Home 用户和服务器，确认后即可在“资料库”浏览电影、剧集和分区。登录阶段需要连接 Plex 账号站点。日常浏览和原片播放直接访问已保存的服务器。

同一个 Kodi 档案可以保存不同服务器和不同来源账号。要增加另一个用户，请重新添加服务器。要替换过期的登录，在原连接上选择“重新核验 / 更新连接”。旧设置连接仍可通过原入口核验，使用短码重新核验后可打开在线海报目录。

CE2293 起，旧设置连接需要一次“核验旧版 Plex 设置”。核验同时确认服务器和用户，并在该连接原有的本机登记事务中保存一条登录一致性标记。两份令牌仍只保存在原设置中。令牌变动、标记缺失或无法核验时，旧登录不能继续浏览、播放或写入片库。用同一账号重新核验后会更新连接版本。注销、删除或改为短码登录会清理该标记。已短码登录的连接无需这一步。

- 配对前请确认当前 Kodi 档案适合保存这个用户的访问权限。以后打开已保存的连接时，使用该档案的人可以直接浏览该用户有权访问的内容。需要隔离时请使用不同的 Kodi 档案。
- “附近的服务器”只在用户打开时发送局域网发现请求。粘贴地址和发现结果都要与该用户可用的 Plex 连接匹配。优先选择本地 HTTPS，明文 HTTP 仅用于可信的本地网络。列表不包含中继地址。
- 可使用 Kodi 目录或能浏览插件目录的遥控器翻页。服务器海报和原片通过本机受控地址交给 Kodi。目录和首页无需先做全库扫描。
- 多版本或分卷时需手动选文件。服务器给影片记录的进度不属于某个具体版本。只有能核对基线与唯一文件的播放才会向 Plex 报告进度。其他设备先改动了进度、账号凭证变更或来源移除后，旧播放不能继续覆盖服务器进度。

## 接口与验证范围

[Plex 官方 PMS API](https://developer.plex.tv/pms/) 说明了传统短码登录、按设备授权、使用独立的服务器令牌、媒体目录和播放时间轴。本实现通过 `X-Plex-Token` 请求头认证，使用 `POST /:/timeline` 报告毫秒进度，显式已看和未看动作用 `PUT /:/scrobble` 与 `PUT /:/unscrobble`。PMS 未提供原子条件更新。每次写入前都要重读并核对服务器状态，仍可能与其他设备在最后一次读取之后的同步操作重叠。

[官方网络端口说明](https://support.plex.tv/articles/201543147-what-network-ports-do-i-need-to-allow-through-my-firewall-/) 列出了 GDM 使用的 UDP 端口。服务器发现按 [PlexAPI 的 GDM 互操作记录](https://python-plexapi.readthedocs.io/en/latest/_modules/plexapi/gdm.html) 使用组播，限制在本地网络，无需向公网开放这些端口。

[Plex Home 用户切换](https://forums.plex.tv/t/api-viewcount/506375) 和部分服务器的通知路径涉及版本兼容。受保护的用户 PIN 仅通过 HTTPS 请求体提交。通知优先使用 [PlexAPI 使用的复数路径](https://python-plexapi.readthedocs.io/en/master/_modules/plexapi/alert.html)，仅在服务器返回 404 时尝试官方文档的单数路径。通知只触发重新核对，不能授权播放或直接改写观看记录。

在仓库根目录可运行 `python -m pytest -q tests/test_plex_link.py tests/test_plex_dynamic.py tests/test_nearby_servers.py`。测试使用合成账号、模拟发现响应、本机 HTTP 与 WebSocket 回环和 Kodi 接口替身。真实 Plex 账号、带 PIN 的家庭成员、具体 PMS 版本和手机遥控器仍需在获得授权的环境中验证。
