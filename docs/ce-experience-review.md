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

## 输入与画面

* `actions` 每行填 `{"path":"r1","action":"category","cache":"cold","times_ms":[1000,null,1080,1150,1180],"ok":true,"dropped":0}`。按发键、收到回执、焦点变化、目标可操作、画面稳定填写同一时钟的毫秒值。只有 `r1` 和 `builtin` 可省回执，用 null 占位。另两条路径为 `local8080` 和 `lan8080`。冷暖 `cold`、`warm` 分开。各路径各动作各冷热至少 20 次，失败也写入。目录动作用 `category` 并加 `"directory":{"target":true,"first_card":true,"correct_focus":true,"parent":false,"updating":false,"busy":false}`。
* `screens` 每行填 `scene`、`file`（PNG）、`sha256`、`sample_sha256`、`focus`、`expected_focus`（控件号）、`clipped`、`damaged`（人工判定布尔值）。播控另填 `clock_ms`、`expected_clock_ms`。六屏逐一复核 PNG 结构、画布尺寸是否相同、文件摘要、样片、焦点及静帧评审。工具不能从图片推断文字裁切、动作流畅度或真实输出。

## 需要单独取证的功能

* `glass` 每行填 `{"scene":"source","window_id":12001,"draw_window_id":12001,"slot":3,"draws":1,"swaps":1,"probe_ms":300,"mode":"live"}`。对 `source`、`add_source`、`progress` 各采一条。两个计数均限本次新窗口探测开始后的同窗增量，分别为 Slot 3 实绘和含该实绘的成功交换。4 秒内未确认时保留 `classic` 记录，不能据此确认实时折射。
* `sound` 为对象，`before`、`selected`、`readback`、`before_exit`、`after` 表示同档进入前、选择写入、回读、退出前和退出后的完整主题 ID。另填切换前的 Kodi 界面音效模式 `mode`（整数）、音量 `gain`（0 至 100 的整数）及确认保留皮肤 `skin_kept`（布尔值）。`consent`、`accepted`、`loaded` 分别填写用户同意、Kodi 接受写入、已加载主题的布尔值。用原厂默认且音效开启的隔离档，先确认选择再测退出恢复。只有 Kodi 接受写入、回读匹配且退出前仍等于本次写值时才恢复原值。用户后改的主题必须保留。未获授权听验时省略 `heard`，否则按 `{"move":true,"select":true,"back":true,"slider":true}` 记录。回读、加载和实响分别判定。
* `recall` 每行填 `{"kind":"fixture","available":80,"valid_unique":50,"wrong":0,"healthy":true}`。固定响应提供至少 80 条合法片源时，按实际核实的去重结果验收，最低 50 条，错片为零。公网用 `public`，健康未知时省略 `healthy`。外部供给未确认时不认定已达标。公网结果不能补足固定响应。
