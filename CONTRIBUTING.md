# 开发与验证

先读 [ARCHITECTURE.md](ARCHITECTURE.md)，按用户操作定位代码。功能词汇见 [GLOSSARY.md](GLOSSARY.md)。

## 环境

当前验证使用 Python 3.11 或更新版本、Node.js 24 和 Git。Linux 覆盖网络、文件锁、进程与打包行为，Windows 补充平台专项。测试依赖固定在 `requirements-test.txt`。

```powershell
python -m venv .venv
.venv/Scripts/python -m pip install -r requirements-test.txt
```

Linux 使用 `.venv/bin/python`。以下命令中的 `python` 指安装了测试依赖的解释器。

## 先跑相关回归

```powershell
python -B -m pytest -q tests/test_skin_native_home.py tests/test_home_hero_identity.py
python -B -m pytest -q tests/test_preparation_host.py tests/test_preparation_owner_binding.py
python -B -m pytest -q tests/test_watched_title_atomic.py tests/test_native_history_coalescing.py tests/test_standard_history_saturation.py
python -B -m pytest -q tests/test_plugin_invoker.py tests/test_standard_navigation_entry.py tests/test_standard_osd.py
python -B -m pytest -q tests/test_device_health_remote.py tests/test_source_setup.py tests/test_stock_kodi_delivery.py
```

`tests/private_baseline` 使用继承的 Kodi 模拟环境。它和主测试、准备任务回归各自运行在独立解释器进程中，与 CI 保持一致。

## 架构和入口验证

用 `python -B tools/ci.py ../bobbi-check --workers 6` 在干净工作树验证。快门禁限时 45 秒。通过后运行 4 至 6 个主测试分片，原有模拟环境保持独立。所有权清单按限定符号和 XML 元素定位，符号改名或移动到其他文件时复核对应职责。新动作同时验证 Kodi 的成功、空目录、返回取消和拒收结果。入口测试在全新解释器中运行，覆盖首次写入和真实路由目标。

```powershell
python -B -m pytest -q tests/test_architecture_graph.py tests/test_navigation_decomposition.py
python -B -m pytest -q tests/private_baseline/test_ce2081_lazy_providers.py tests/private_baseline/test_catalog_delivery.py
python -B tools/architecture_graph.py --output ../bobbi-graph --manifest docs/architecture/ownership-manifest.json --fail-on-boundary
```

## 完整回归

```powershell
python -B -m pytest -q tests --ignore=tests/private_baseline --ignore=tests/preparation_regression
python -B -m pytest -q tests/private_baseline
python -B -m pytest -q tests/preparation_regression
python -B -m pytest -q android/tests
node --test tests/frontend/test_*.cjs
node --test infra/diagnostics/intake.test.mjs
```

机器能找到 FFmpeg 和 ffprobe 时，大附件测试会生成短样片，与独立读取的头信息比对。为旧安装器兼容回归设置 `BOBBI_ARCHIVED_FEED` 可指向保留的原始仓库目录。测试先校验历史 ZIP 摘要。Windows 维护进程测试需要 Windows，双栈连接测试需本机同时支持 IPv4 和 IPv6。

完整 CI 入口在 [verify.yml](.github/workflows/verify.yml)。Linux 或 WSL 上，在已安装 Mesa EGL 和 GLES 开发包的环境中运行下面的离机验证。最后一条命令需要一个尚未创建的输出目录。桌面通过后，仍须在 ARM 设备验证播放、遥控焦点和长时间运行。

```sh
python -B -m pytest -q tests/test_stock_kodi_delivery.py
python -B tools/build_release.py --source-check --output dist/repository-check
python -B tools/check_stock_kodi.py dist/repository-check --source-check
sh ui/liquid_glass/test_resume.sh "$(mktemp -d)/glass"
```

## 皮肤与栏目生成

首次安装时，Kodi 可能尚未载入内附插件的翻译。皮肤中的共享按钮用自身的语言表。
修改主插件或设置插件的中英文菜单后，运行 `python -B tools/sync_skin_labels.py` 同步对应条目。

```powershell
python -B tools/sync_skin_labels.py --check
python -B tools/generate_home_rails.py
python -B tools/generate_home_rails.py --check
python -B tools/generate_source_rows.py --check
python -B tools/appearance_snapshot.py
python -B tools/update_glass_assets.py --check
```

先检查布局、焦点、空状态和原版回退。确认改动后，用 `python -B tools/appearance_snapshot.py --record` 更新逐文件外观记录，提交时查看列出的具体差异。行为回归保持独立。

关键材质、版本或 XML 改变后，运行 `python -B tools/update_glass_assets.py` 更新加载器使用的清单。

## 可重现的源码检查包

```powershell
python -B tools/build_release.py --refresh-inventory --source-check --output ../build-source-check
python -B tools/build_release.py --source-check --output ../build-source-repeat
python -B tools/check_repository.py ../build-source-check ../build-source-repeat
```

这些检查包不含本地应用配置，不能签名或安装。正常发布另外使用维护者输入与签名流程。改动产品插件后递增该插件版本，更新需要联动安装的依赖版本，运行发布版本检查。不要手改已发布目录来模拟发布。

## 改动怎样提交

每项重构覆盖完整用户路径，测试通过后独立提交。保留取消、账号切换、晚到结果、失败重试和回退用例。性能结论记录版本、样本数量、场景和实测值。主机测试、设备测试和预期收益分别写明。

Python 兼容导出、历史数据格式和插件 ID 可能有真实使用者。删除前先查调用者，再运行原有接口的行为回归。拆小文件本身不是目的，衡量重构是否有效的标准是职责更清晰、修改更局部、可测性更强且行为零回归。

交付边界见 [原厂 Kodi](docs/adr/0004-stock-kodi-only.md)。更改路由、模块状态或加载方式时同时复核 [解释器复用](docs/adr/0005-stock-kodi-plugin-invocations.md) 和 [档案隔离](docs/adr/0002-deep-module-seams-and-profile-fencing.md)。
