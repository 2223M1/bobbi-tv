# 电视布局与遥控验收

设计参考 [Apple TV 4K 的 tvOS 27 侧栏](https://support.apple.com/guide/tv/navigate-the-apple-tv-app-atvb59b423ba/27/tvos/27)、[播放控制](https://support.apple.com/guide/tv/control-video-playback-atvb7944597f/27/tvos/27) 和 Apple 的人机界面指南。实际界面由原厂 Kodi 皮肤、窗口和播放器提供。Apple 指南定义了布局、材料与行为的参考，无法据此证明不同的字体、合成器和显示设备输出逐像素相同的画面。

## 设计时如何换算

用 1920 × 1080 的逻辑画布，一点对应一个皮肤坐标单位。先计算父容器的位置和缩放，再检查最终绘制尺寸。设备输出可能为 1080p 或 4K。背景可铺满到边缘，保证标题、操作和状态在可读范围。

| 检查 | Bobbi TV 使用的尺寸和行为 |
| --- | --- |
| [安全区及网格](https://developer.apple.com/design/human-interface-guidelines/layout) | 主内容左右各留 80，上下各留 60。全宽三、四、七列分别按 560、410、217 设计。卡片间水平留 40，行间至少留 100。窄栏根据剩余宽度计算，列表和按钮组单独排版。 |
| [文字](https://developer.apple.com/design/human-interface-guidelines/typography) | 正文参考 29，辅助文字下限 23。用随包字体完成中文、英文和混排。检查真实中文长标题、英文日期、片源和文件名。资料库的来源卡仅显示简短的类别和账号状态，完整位置放在下方详情区。分集和文件夹的分类行在返回按钮下方留出间距。 |
| [可操作区域](https://developer.apple.com/design/human-interface-guidelines/accessibility) | 常用操作优先 66 × 66，最小 56 × 56。细滑杆和页码箭头保留细小图形，用独立点击区域承接操作。 |
| [焦点](https://developer.apple.com/design/human-interface-guidelines/focus-and-selection) | 用轮廓、尺寸、明暗传递焦点。已勾选项同时保留勾号。减少动态效果后，仍须看得出选中的条目和当前落点。 |
| [材料](https://developer.apple.com/design/human-interface-guidelines/materials) | 玻璃用于导航、操作与浮层。长文本、海报和视频保持清晰。每个独立窗口需要现场确认实时采样。不兼容时保留有足够对比的内置材质。 |

## 提交前检查

1. 运行 `python -B -m pytest -q tests/test_tvos_design.py tests/test_media_preview_cards.py tests/test_skin_directory_focus.py tests/test_dpad_yatse_navigation.py`。几何断言覆盖具体的窗口、模板、部分变换和固定尺寸的交互区域。动态内容需另看屏幕。
2. 在空白档确认首次操作能进入「添加来源」，试一次粘贴、取消和原样返回。用有内容的档案测试未加载、成功、无内容和加载失败。移动焦点只改变预览，按确定才打开目标。
3. 从遥控器进入影视墙，先等首张可操作，再快速连续移动，检查主动回到父目录时不会跳回第一张。换档案时观察上一档案的海报、片名和已勾选项是否清空。
4. 播放受控样片，分别在有字幕和无字幕时查进度、音轨、速度、书签和延迟。焦点在进度条上时，左右发送往回或向前 10 秒的请求。实际落点取决于视频关键帧和原厂播放器。暂停、返回和停止各自单独验证。
5. 按 [Apple 遥控交互建议](https://developer.apple.com/design/human-interface-guidelines/remotes) 检查确认、方向和逐层返回。分别记录目录接口返回时间、从遥控按键到可操作的时间、玻璃绘制和播放帧率。这几个指标不能互相代替。
6. 切到原厂皮肤，再切回影院。检查光学效果随皮肤退出、重入，确认其他插件的窗口能独立使用。测试删除、重装和切档时只能使用有备份的独立测试档案。
