# 在 Bobbi 使用 TVBox 订阅

打开 **我的媒体库 → 添加来源 → 小雅 / TVBox（T3 / T4）**，选择订阅网址、电视可见的 JSON 文件或手机扫码上传。电视会显示能导入的站点、跳过的数量和将要连接的主机。更新已有来源时，还会提醒哪些旧站点将被移除。核对后确认保存。

- **复制网址**时只复制一行完整的订阅地址。网址可以没有 `.json` 后缀。检测页显示的 HTTP 200 只表示检测时收到了响应。电视还要读到配置并识别其中的站点。
- **手机扫码**后，在「TVBox 订阅网址」粘贴地址，不选文件，点「发送到电视」。在电视选「核对上传」，确认网站后再读取。已选文件时，网址仅用于补全文件中的相对地址。保存前可以撤回。
- **T3 服务地址**只填已运行且支持这些站点的服务。仅有订阅网址时留空。如果有可直接使用的站点，选择仅导入这些站点。如果全部站点都依赖插件或脚本，需要先配置[匹配的服务](tvbox-spider-service.md)或更换订阅。已保存的服务可在同一资料中再次选择。
- **只有服务地址**时，新版 Bobbi 配套服务的完整地址和兼容宿主的 `/api/sites` 均可直接作为订阅网址使用。兼容宿主已有多份订阅且超过 128 个站点时，先输入原订阅，再用服务地址匹配该订阅中的站点。
- **网址跳转**仅在读取订阅时支持。公网 HTTP 普通网址可确认改用同一主机的 HTTPS。仅跟随经电视确认的同源 HTTPS 跳转，最多两次。跨域跳转请先核对最终地址。站点请求与服务连接仍禁止跟随跳转。
- **AList 地址**如果只有一个受限的外部 HTTP 地址，且只包含主机和可选端口，电视会在原输入框中建议同主机的 HTTPS 地址。显式端口会保留，80 改用 HTTPS 默认端口。电视不会自动测试或连接。请先确认该服务可信且支持 HTTPS，或改填对应的局域网 IP 与端口。清空或取消可跳过。手机已填的地址优先，最终仍需在电视核对并保存。
- **多仓**会列出子订阅名称和主机。电视只读取选中的一个，支持一层。文件中的相对路径需要原订阅网址才能补全。
- **混合订阅**支持保留可直接使用的站点。一个站点依赖外部服务时，其他站点仍可单独保存。
- **搜索**时，在订阅下选择「搜索全部」或单独进入某个站点。跨站搜索仅使用当前订阅启用搜索的站点。每站先显示最多 8 个结果，更多结果可进入该站继续查看。失败站点可以单独重试。相同地址、目录和请求头的 AList 别名仍可各自浏览，跨站搜索只请求一次。
- **直播**可从电视本地文件或网址选择一个直播入口，经格式检查后另存为 M3U8。支持常见 M3U 和分组文本。只含直播的配置不会写入点播片库。导出不会修改 PVR。界面显示的直播订阅入口条数与实际可播频道数可能不同。

## 哪些配置可以直接用

| JSON 中的类型 | 可用范围 | 需要留意 |
| --- | --- | --- |
| `type: 3` 的 AList、AListSh、OpenList、Xiaoya | 内联访客服务器和目录，可浏览、搜索及直接播放单文件。`ext` 内的 JSON 字符串也可带注释和末尾逗号。 | 共用同一地址的目录只需填一次，保留原目录和名称。带子路径的地址请手动填写完整地址。需要登录的库请使用独立媒体源入口。 |
| `type: 3` 的 AppYs、AppYsV2、MacCMS、CMS | `ext` 指向支持的应用接口或苹果 CMS 采集地址 | 支持 `api.php/app`、`xgapp.php/v1` 至 `v3`、部分 `api.php/v1.vod` 及 `provide/vod` 接口。私有签名、加密响应需要对应实现。 |
| `type: 3` 的 XBPQ | 内联 UTF-8 规则、静态分类、同源 GET、字面量截取、多线路、分集和直接播放 | 不执行脚本、正则、嗅探或网页解析。外部规则文件和动态规则需单独适配。 |
| 其他 `type: 3` | 选择「连接已运行的 T3 服务」后，仅导入服务已登记且与订阅 `key` 相符的站点 | [连接兼容的 Java 宿主或搭建 Python、JavaScript 服务](tvbox-spider-service.md)。JAR 与脚本在受信任的服务端运行。已有可用 T4 订阅可直接导入。 |
| `type: 0` 和 `type: 1` | 苹果 CMS UTF-8 RSS XML 和 JSON，支持分类、分页、搜索、详情、线路与分集 | 播放使用可直接识别的媒体地址。 |
| `type: 4` | 标准 HTTP JSON 接口，沿用已有分类、筛选、搜索、选集和播放 | 仅修改数字类型无法把 Spider 变成 T4 服务。 |

例如，下面是同一份订阅中的两个站点。使用前将示例地址、路径换成自己有权访问的实际服务。

```json
{
  "sites": [
    {
      "key": "home", "name": "家庭影院", "type": 3, "api": "csp_AListSh",
      "ext": [{"name": "电影", "server": "http://192.168.1.20:5244", "startPage": "/Movies"}]
    },
    {"key": "catalog", "name": "节目库", "type": 1, "api": "https://catalog.invalid/api.php/provide/vod/"}
  ]
}
```

配置文件支持单站对象、纯站点数组、`sites` 对象或 `urls` 多仓。可带行注释、块注释和末尾逗号，也支持部分 PNG 末尾附加 Base64 配置的订阅。站点类型须为整数，标识须唯一。每份配置最多 2 MiB，导入最多 128 个站点。使用 HTTPS 或支持的家庭网络地址。不要在名称、请求头或截图中放入凭据。

## 连接、播放和诊断

电视不会执行订阅里的代码。连接用户指定的 T3 服务时，先读取服务已登记的站点标识。浏览时服务会收到必要的标识、分类和搜索词，原始配置、Spider 文件和初始化参数不会随请求转交。保管好服务地址，地址中的私密路径也属于凭据。

站点请求头仅支持无凭据的 User-Agent、同源 Referer、Accept 和 Accept-Language。播放仍经当前资料、来源和文件身份核对。需要网页解析、代理或分离音频的线路无法直接播放。能导入、能列出目录、能读到媒体数据和电视实际解码是四个不同的结果。

维护者可用以下命令做本地结构检查。诊断文件可能含有私有站点标识，分享前请脱敏。

```bash
python -B tools/check_t4_bridge.py --config path/to/config.json
```

对自己有权测试的站点可加 `--probe-live` 进行协议与媒体读取检查。该选项会向站点发请求，不能代替 Kodi 解码测试。

实现参考了 [TVBox 示例配置](https://github.com/kjxhb/tvbox/blob/main/tvbox.json)、[Python Spider 接口](https://github.com/FongMi/TV/blob/ebb3b5b01325cd16da93e07646368e6df3a055c9/chaquo/src/main/python/base/spider.py)、[OpenList 文件接口](https://github.com/OpenListTeam/OpenList/blob/main/server/handles/fsread.go)、[苹果 CMS 采集接口](https://github.com/magicblack/maccms10/blob/master/application/api/controller/Provide.php)、[AppYsV2](https://github.com/bizhangjie/CatVodSpider/blob/0c9346d49d951557942f4dac476a2959d20832da/app/src/main/java/com/github/catvod/spider/AppYsV2.java) 和 [XBPQ 规则示例](https://lwang1997.github.io/2024/09/14/xbpq-jar-tvbox%E6%8E%A5%E5%8F%A3%E5%86%99%E6%BA%90%E6%95%99%E7%A8%8B/index.html)。
