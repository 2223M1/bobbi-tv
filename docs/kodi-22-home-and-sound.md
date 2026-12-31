# Kodi 21 与 22 的首页和界面音效

## 遥控器

- 首页从第一排按上，进入当前影片的主操作区。按左右选择播放或继续、更多、信息、下一个。按下返回当前内容行，按上或返回打开导航。播放和续播始终使用该行的原始条目。
- 进入主操作区时展开简介，移动到卡片时让出空间。开启减少动效后直接切换布局。参考 [Apple TV 的主页](https://support.apple.com/guide/tv/atvb6339cf5a/27/tvos/27)与[侧栏](https://support.apple.com/guide/tv/navigate-the-apple-tv-app-atvb59b423ba/27/tvos/27)。保留 Bobbi 的片源、账号和播放操作。
- 在「主页布局」选择预设，或分别编辑主页栏目和侧边栏。每次调整都会保存，按返回即可退出。
- 首次进入影院时，波比 TV 会在界面音效已开启且音量大于零时选用导航音效。切到其他皮肤时恢复之前的音效包。你可以在「影院导航音效」切换。
- 在「界面音效音量」按左右键调整，按下可选静音。按确定保存，按返回取消。调高音量会开启界面音效，影片音量保持原值。
- 兼容的 CoreELEC 设备首次进入影院时会开启液态玻璃。之后可在外观设置切换到经典外观。再次开启时如需重启，可以选择「立即重启」或「稍后」。

## Kodi 22 兼容

感谢 [shawmsean 的分支](https://github.com/shawmsean/bobbi-tv)定位[缺字](https://github.com/shawmsean/bobbi-tv/commit/cee9c33fbb6f5a01268df3d53dd0282e5be54b93)、[目录句柄](https://github.com/shawmsean/bobbi-tv/commit/fea1ee7c711a540ecfcd1133fc0c53712c738d6c)和[选源窗口](https://github.com/shawmsean/bobbi-tv/commit/b96ef86f4d684b6bd66410bbae1d021c6b2186e8)问题。

- 皮肤词条使用 31000–31999，扩展自身的字典独立编号。新增首页行和分区时修改 `ui/rails/home_rails.json`，重新运行 `python tools/generate_home_rails.py`，同时维护两种语言。详见 [Kodi 语言资源说明](https://kodi.wiki/view/Language_support)。
- 保留 Kodi 21 可加载的 GUI 最低版本。每次调用 Kodi 原生插件接口时读取本次的整数句柄，构造下一页链接时读取当前调用的基础地址，以支持解释器复用。
- 现有选源逻辑通过普通 Python mixin 复用，分别派生自原生 WindowXML 和 WindowXMLDialog。无需动态替换 Kodi 类型或复制私有字段。
- 本轮覆盖的是指定版本和路径。第三方插件及其依赖、硬件解码、音频直通和真实设备的图形后端需按实际平台另测。
