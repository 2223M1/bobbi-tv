# 实时液态玻璃

影院在没有渲染器时仍能用 Kodi 的静态材质浏览和播放。AM6B+ 上的实时折射需要兼容的 CoreELEC、用户明确开启以及一次 Kodi 服务重启。首次开启外观偏好只影响皮肤，不会自行改启动项。

## 从开关到屏幕

```mermaid
flowchart LR
    A["主档案确认开启"] --> B["HostOptics 配置可撤销启动项"]
    B --> C["Kodi 启动前校验回执、材质和 ELF"]
    C --> D["加载本次验证的 ARMHF 库"]
    X["皮肤 XML 引用 16×4 标记"] --> D
    D --> E["抓取背景、模糊、折射"]
    E --> F["成功交换后记录统计"]
    F --> G["检查进程、窗口、图层与帧进展"]
    G --> H["实时绘制或静态回退"]
```

- `glass_settings.py` 负责开关、用户确认和 `86-bobbi-opt-in-glass.conf`。`ce_glass_host.py` 检查已有启动项，识别冲突和旧版本。`ce_glass_boot.py` 在服务启动前校验已生效的安装记录、插件版本、材质摘要和宿主 ABI。符合条件时把已验证的库复制到 `/run/bobbi-glass` 并生成 `loader.env`。不替换 Kodi 可执行文件。
- `lg-*.png` 的 16×4 RGBA 像素用绿色通道低两位保存 16 字节参数。`BOBILG` 魔数和 CRC-8 通过后才登记纹理。`tools/update_glass_assets.py` 检查皮肤及弹窗标记、关键 XML 和字体，生成平台插件中的 `resources/renderer/glass_assets.json`。
- [渲染器](bobbi_liquid_glass_gles2.c) 按四个背景层的可见区域分配缓存。ES3 可尝试分离读写帧缓冲区，失败时回到兼容路径。多级模糊使用独立的上采样目标。背景内容、区域、上下文或分辨率改变时要重新抓取。同纹理最后一次更新也必须显示。复合时恢复 Kodi 的 GL 状态，并保留硬件视频平面的透明区域。
- `RendererWatch` 只在已识别的窗口接受新鲜证据。Python 弹窗还要核对自己的 XML 和模态层绘制。切换窗口会重置证明。静止时可保留当前已经确认的帧。探测超过 4 秒会停止本次探测并用静态材质。

## 怎样验证

1. 在主档案的外观设置里选择实时折射，确认启动项。重启 Kodi 服务后进入影院。普通用户可在影院设置里查看状态。
2. 维护者可在设备上运行 `python3 -IB ce_check_live_glass.py --official --seconds 10`，同时用遥控器移动焦点。若测试已知的非原厂宿主，去掉 `--official` 并单独记录宿主摘要。
3. 检查 `passed`、`executable_sha256`、`mapped_sha256`、`quads`、`slots` 和 `swap_delta`。工具核对运行中映射文件的设备号与 inode，要求同一进程有新增的成功交换。静止窗口无法提供新的交换证据时，移动焦点再测。
4. `/run/bobbi-glass/stats.json` 提供帧间隔、绘制与背景抓取数据。观察者显示 `live_active` 表明已看到玻璃绘制。帧率和遥控延迟分别测量。截图只包含 GUI 平面，不能据此评估硬件 HDR 视频。

## 排查局部重绘

交换后每层都要重新收到本帧的抓取标记。相同绘制面和区域上，完整背景、清屏颜色、裁剪范围、纹理内容和标记都一致时可以命中缓存。仅重画了局部、无法覆盖模糊采样范围时回退静态材质。外部颜色 blit 的来源可以原地改变，需要重新抓取。对话框也要看到下层玻璃的位置变化。

需要逐帧区分空交换和回退时，在诊断进程启动前显式指定 `BOBBI_GLASS_TRACE=markers`。原有 `=1` 仍输出 20 列，默认关闭。两种模式都只向运行时 tmpfs 新建 `swaps-<pid>.csv`，每次交换写一行。先核对 `ok`、`surface`、`quads` 和 `slots`。标记模式末尾四列分别记录本次尝试收到的抓取标记（`barriers`）、玻璃请求（`requests`）、请求时缺少有效抓取的层（`unarmed`）和交回原始材质的层（`fallbacks`）。每列用 1、2、4、8 分别表示底层、导航、侧栏和弹窗，可以组合。请求与回退都为零的一次交换，不能据此断言屏幕闪烁。

## 修改材质或 C 代码

在仓库根目录执行下列命令。Mesa 测试需要本机 EGL、GLES 开发文件，输出目录必须尚未创建。交叉编译的 `CC` 指向 CoreELEC Amlogic-ng ARMHF 工具链。

```sh
sh ui/liquid_glass/test_resume.sh ../glass-mesa
CC=armv8a-libreelec-linux-gnueabihf-gcc sh ui/liquid_glass/build.sh ../glass-armhf.so
python -B tools/update_glass_assets.py --check
```

更新二进制时核对两次构建摘要、动态依赖和 ELF 浮点 ABI。同步启动守卫、新版摘要及已交付旧版本的兼容记录，再运行 `python -B tools/update_glass_assets.py` 和[源码清单检查](../../CONTRIBUTING.md)。保留旧版只用于识别和迁移，实时验收要求本次交付的渲染器。
