# 原厂 Kodi 体验记录复核

在电脑上运行 `python -B tools/ce_experience_review.py record.json`。工具只读本地文件，向标准输出写一份 JSON。每份记录只对应一组程序、设备、档案、显示模式和片源。分组、稳定窗口和活动边界由采集者在试验前确定。工具不连接设备，也不会核验刷机、安装、播放授权或发版资格。

缺失的部分可先省略。使用同一输入文件重跑时，可比对报告中的 `record_sha256` 、原始渲染器 CSV 的 `trace_sha256` 及各截图摘要。未达标、缺项、外部未证实分别进入 `failures`、`incomplete`、`external`。三者都为空时返回 0，只表示这份记录满足所列检查。其余返回 1，输入无法解析返回 2。不要把链接、检索词、账号、真实档案名或观看历史写进记录。

## 同组身份

顶层 `schema` 为整数 1。`identity` 含 `commit`（7 至 40 位十六进制）、`package_sha256`、`renderer_sha256`（运行中的库）、`firmware_sha256`、`display_mode`、`profile_id`（脱敏代号）和 `sample_sha256`。所有摘要均为 64 位十六进制。换样片或用本地片兜底时另存一份。文件路径相对输入 JSON 所在目录，且不得越出该目录。

## 帧与内存

以下均为顶层数组。六场景用 `home`、`category`、`detail`、`settings`、`source`、`osd`。

* `segments` 每行一个连续活动段。填 `{"scene":"home","csv":"swaps-123.csv","start_ns":5000000000,"end_ns":7000000000}`，时间为设备 `time.monotonic_ns()`，左闭右开。保留原始渲染器 CSV。也可填 `{"scene":"home","period_ms":16.666667,"swaps":[[5000,1,1],[5017,0,0],[5034,1,0]]}`，三列为单调毫秒、交换成功 0/1、实绘玻璃 0/1。活动段内不得过滤失败或长帧。静止、切进程、换上下文、切刷新率时另起一段。CSV 会按进程、序号断点、surface 和周期再断开。每槽运行、命中和提交时间之和含交换失败帧。
* 在每段内对前后成功交换做差。失败单列，期间耗时保留。两端都绘制玻璃的相邻区间另表。每个场景按实测周期汇总，周期统一换算到整数纳秒。同一批数据的计时精度应保持一致。P50 取中位数，P95、P99 按向上取整的秩取值。实测刷新率与 60 Hz 相差不足 0.1 Hz 时适用以下目标。各场景至少 1,000 个有效间隔，P95 ≤ 18 ms、P99 ≤ 25 ms，跨至少两周期的间隔数占比 < 3%。周期数按最近整数取整，半周期向上取。≥ 120 ms 的间隔仍计入分位数。其他刷新率只给读数。
* `idle` 每行填 `{"process_id":"pid-start","samples":[[1.0,12.5,320000,7.1,180000]]}`。完整稳定后从第一个整秒开始，依次为累计秒、Kodi 进程 CPU 百分比（100 为一核）、VmRSS KiB、主线程 CPU 百分比、RssAnon KiB。末两列未采可省略，报告会标出缺项。以固定一秒时点采样，单个间隔和整轮累计时间均给 ±0.1 秒误差。三次独立进程各取 180 个连续一秒区间，每轮中位 CPU ≤ 20%、峰值 VmRSS ≤ 350 MiB。
* `stationary` 与 `idle` 同格式，另加 `scene`，用 `empty`、`browse`、`paused`、`paused_browse`、`playing_browse`。每组 240 个连续区间，主线程连续 30 秒 ≥ 90% 单列阻断。不套用冷首页内存上限。

### 反复起播与回到首页

用同一份本地样片和同一刷新率，分开测直接播放与经插件播放。每轮保留发起、播放时钟首次大于零、持续推进、停止和回到可操作首页的时间。记录 20 次操作的整段 CPU 与内存峰值，再记录最后一次停止后 60 秒的驻留量。播放中途换屏、丢帧、提前结束和没有回到首页的动作也要保留。该组数据与冷启动的三轮静置分列。

* 首页栏目保留提供方的顺序。进度成功落盘或移除后，已有工作线程按档案和内容摘要更新受影响的栏目。单独验证固定的本地来源在修改后还能刷新。检验 CPU 时要同时核对继续观看卡片、服务器更新和焦点。
* 在 CoreELEC 上，首页工作线程沿用 10 秒检查间隔。没有播放且匿名内存处在高位时，可在无阻塞弹窗的首页静置 4 秒后，或已完成查询的影院选源列表静置 2 秒后，尝试用 [glibc 的 malloc_trim](https://man7.org/linux/man-pages/man3/malloc_trim.3.html) 归还空闲页。释放量取决于分配器。结合 RssAnon、RssFile 和下一次按键与起播的耗时判断效果。采样过程中不要手动清理内存、清缓存或重启以改变峰值。
* 另记起播后 3 秒前后的内存和丢帧。原厂 AV 回调与当前文件匹配，且在同一播放代次的 3 秒内走时至少 2 秒后，已有的历史写入线程在队列空闲时有一次检查机会。匿名内存达到 224 MiB 时，复核影片身份、播放状态和窗口，无缓冲、跳转、暂停或弹窗才尝试归还空页。没有图片请求在途时同步释放最多 8 MiB 的公共海报内存副本，磁盘图片保持可用。另测退回首页的首屏时间。播放前的高水位仍计入总峰值。
* 手动换源需单独记录旧片播放、停播到提交新片之间的空档、新片起播和退回首页四段。用同一进程连续从本机 4K 切换至 115，分别比较各段的 VmRSS、RssAnon、丢帧及起播耗时。仅在收到匹配的旧片停播回调、播放器空闲且新片仍在选源时，已有的历史写入线程才有一次检查机会。待写记录优先，匿名内存门槛从 256 MiB 起算。旧片仍在播放时的峰值须单列，不能用后续回落替代。

## 输入与画面

* `actions` 每行填 `{"path":"r1","action":"category","cache":"cold","times_ms":[1000,null,1080,1150,1180],"ok":true,"dropped":0}`。按发键、收到回执、焦点变化、目标可操作、画面稳定填写同一时钟的毫秒值。只有 `r1` 和 `builtin` 可省回执，用 null 占位。另两条路径为 `local8080` 和 `lan8080`。冷暖 `cold`、`warm` 分开。各路径各动作各冷热至少 20 次，失败也写入。目录动作用 `category` 并加 `"directory":{"target":true,"first_card":true,"correct_focus":true,"parent":false,"updating":false,"busy":false}`。
* `screens` 每行填 `scene`、`file`（PNG）、`sha256`、`sample_sha256`、`focus`、`expected_focus`（控件号）、`clipped`、`damaged`（人工判定布尔值）。播控另填 `clock_ms`、`expected_clock_ms`。六屏逐一复核 PNG 结构、画布尺寸是否相同、文件摘要、样片、焦点及静帧评审。工具不能从图片推断文字裁切、动作流畅度或真实输出。

## 逐个窗口复核玻璃

`glass` 每行记录一次访问。以当前窗口与该窗自己的 `Window().Property(Bobbi.Glass.DrawMode)` 为准，不能照抄 Home 的绘制模式。`window_id` 取实际前台窗口编号。Python 弹窗限 13000 至 13099。`xmlfile` 取该窗口的 XML，接受插件目录起始的完整路径，以及带 `special://home/addons/` 或 `/storage/.kodi/addons/` 前缀的同一路径。XML 读不到时保留空值，结果为未证实。

| `scene` | 当前窗口及 XML | 验收证据 |
|---|---|---|
| `source` | `plugin.video.bobbi/resources/skins/Default/1080i/` 中的 `source_select.xml`、`source_select_direct.xml` 或 `source_pack_select.xml` | `classic_confirmed` |
| `progress` 原生 | 10101 对应 `DialogConfirm.xml`，10138 和 10160 对应 `DialogBusy.xml`，10151 对应 `DialogExtendedProgressBar.xml` | `classic_confirmed`，单列为 `native_progress` |
| `add_source` | `script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml` | `live_verified` |
| `progress` Python | `plugin.video.bobbi/resources/skins/Default/1080i/` 中的 `custom_progress_dialog.xml` 或 `search_status.xml` | `live_verified` |

四行各取证至少一次。原生窗口编号按 Kodi 21.3 对应的构造器判定，不能用同名 XML 的其他弹窗替代。Python 路径同时对照本检出版本 `glass_assets.json` 的 `modal_dialogs`，复核时应选与受测版本相符的工作树。

经典窗只填本窗自己的玻璃实绘 `draws` 和含它的成功交换 `swaps`，两项都应为 0。背景页面的玻璃活动留在 `segments` 中。实时窗另取本次弹窗从 `probe` 到 `live` 的观察记录。`visit_id` 可用首次看到本次探测的设备单调时钟值，`draw_visit_id` 要来自同一连续观察。窗口关闭、被覆盖再返回或重新分配编号后，重新取证。不要从窗口编号推算访问代次。

```json
[
  {"scene":"source","window_id":13001,"xmlfile":"plugin.video.bobbi/resources/skins/Default/1080i/source_select.xml","mode":"classic","draws":0,"swaps":0},
  {"scene":"progress","window_id":10138,"xmlfile":"DialogBusy.xml","mode":"classic","draws":0,"swaps":0},
  {"scene":"add_source","window_id":13002,"xmlfile":"script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml","visit_id":8200000000,
   "mode":"live","draw_window_id":13002,"draw_xmlfile":"script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml","draw_visit_id":8200000000,
   "slot":3,"draws":2,"swaps":1,"swap_before":19,"swap_after":20,"probe_ms":300},
  {"scene":"progress","window_id":13002,"xmlfile":"plugin.video.bobbi/resources/skins/Default/1080i/search_status.xml","visit_id":11000000000,
   "mode":"live","draw_window_id":13002,"draw_xmlfile":"plugin.video.bobbi/resources/skins/Default/1080i/search_status.xml","draw_visit_id":11000000000,
   "slot":3,"draws":1,"swaps":1,"swap_before":36,"swap_after":37,"probe_ms":180}
]
```

上例仅演示字段。`draw_window_id` 和 `draw_xmlfile` 取确认成功帧时观察到的前台窗口。`swap_before`、`swap_after` 取该次探测起点和首次确认时的 `total_swaps`，两次之间至少增加 `swaps`，且 `draws ≥ swaps > 0`。实绘需在 Slot 3。若同时提供 `glass_slots_last_frame`，其四位掩码必须包含第 3 位。多进程另填脱敏 `process_id` 区分交换计数。相同编号的新访问必须使用新证据，已确认的帧不得重复领用。

`probe_ms` 是从开始探测到首次确认或回退的时长，覆盖期间不重新计时。到 4,000 ms 仍未确认应回退经典。`glass_evidence` 分别列出经典与实绘结果，`glass_reuse` 记录编号复用，`glass_fallback` 记录超时后观察到的经典回退。回退不授予实绘结果。只看到初始经典画面或探测、缺失同窗证据，均列为未证实。

## 音效和召回

* `sound` 为对象，`before`、`selected`、`readback`、`before_exit`、`after` 表示同档进入前、选择写入、回读、退出前和退出后的完整主题 ID。另填切换前的 Kodi 界面音效模式 `mode`（整数）、音量 `gain`（0 至 100 的整数）及确认保留皮肤 `skin_kept`（布尔值）。`consent`、`accepted`、`loaded` 分别填写用户同意、Kodi 接受写入、已加载主题的布尔值。用原厂默认且音效开启的隔离档，先确认选择再测退出恢复。只有 Kodi 接受写入、回读匹配且退出前仍等于本次写值时才恢复原值。用户后改的主题必须保留。未获授权听验时省略 `heard`，否则按 `{"move":true,"select":true,"back":true,"slider":true}` 记录。回读、加载和实响分别判定。
* `recall` 每行填 `{"kind":"fixture","available":80,"valid_unique":50,"wrong":0,"healthy":true}`。固定响应提供至少 80 条合法片源时，按实际核实的去重结果验收，最低 50 条，错片为零。公网用 `public`，健康未知时省略 `healthy`。外部供给未确认时不认定已达标。公网结果不能补足固定响应。
