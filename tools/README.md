# 工具脚本索引（`tools/`）

本目录存放波比 TV 的构建、发布、代码生成、静态门禁与实机验证脚本。日常开发、CI 与自动化测试依赖的脚本保留在根目录；一次性 CoreELEC 硬件实验室排查与历史实验脚本归档在 [`tools/ce_lab/`](ce_lab/)。

> **维护规则**：根目录下所有被 `.github/workflows/verify.yml`、`tests/` 或发布手册引用的脚本保持路径稳定，不随意改名或移动。

## 支持范围

用户在原厂 CoreELEC 21.x / Kodi 21 Omega 里直接安装完整 ZIP，无须 SSH、编译宿主、刷机或替换系统文件。随包插件使用 Python 3.11+ 和 Kodi 插件接口。安装器保留符合下限的 Kodi 自管依赖，HTTP 兼容范围由 [运行时策略](../release/http-runtime-policy.json) 和实际消费端测试共同约束。

`check_stock_kodi.py` 对照已审查的源码清单核对 ZIP、插件身份和文件摘要，拒绝混入宿主程序、补丁、替换命令、链接或新原生库。唯一允许的原生库是经材质清单核验的可选 ARMhf GLES 液态玻璃渲染器。语言包单独核验来源。检查过程只读构建目录，不接触 Kodi 档案或系统插件清单。

## 1. 构建、打包与发布

| 脚本 | 用途 |
| --- | --- |
| `build_release.py` | 按 `release/source-inventory.json` 构建可重现的离线组件包，支持 `--refresh-inventory` 与 `--source-check` |
| `build_ce_entry.py` | 组装单文件 CoreELEC 首次安装引导包（`script.bobbi.start-*.zip`） |
| `build_online_repository.py` | 生成在线插件源元数据与引导包发布物 |
| `build_component_assets.py` | 在本地生成不可变组件发布资产（不推送远端 feed） |
| `build_preview.py` | 构建诊断预览包（用于离线调试，非正式影院发布） |
| `sign_private_bundle.py` | 维护者 RSA 签名工具（私钥不入库） |
| `ce_release_gate.py` | 冻结 CoreELEC 发布输入并在远端实测可读后校验/推进双镜像 feed |
| `ce_legacy_pointer.py` | 推进 GitHub 兼容 `repository/current.json` 稳定指针 |
| `package_public.py` | 组装显式命名的公开 Release 资产 |
| `delivery_policy.py` | 源码包与签名产物的卫生与白名单策略 |
| `audit_ce_entry.py` | 审计用户安装 ZIP、内嵌签名载荷及引导导入边界 |
| `configure_tmdb_project.py` | 通过一次性本地回环表单写入应用级 TMDb 配置 |

## 2. 静态门禁、依赖审计与验证

| 脚本 | 用途 |
| --- | --- |
| `architecture_graph.py` | 离线静态依赖图与跨层边界检查器（`--fail-on-boundary`，详见 [graph-tool.md](../docs/architecture/graph-tool.md)） |
| `check_release_versions.py` | 对比已发布 `current.json` 检查变更插件版本号是否按规则递增 |
| `check_stock_kodi.py` | 执行 `python -B tools/check_stock_kodi.py dist/repository-check --source-check` 验证非安装用组件。正式构建、签名前和发布准备阶段复用同一套检查 |
| `check_repository.py` | 逐字节比对两次构建产物，验证可重现构建一致性 |
| `check_http_runtime_matrix.py` | 在 Kodi 最低运行时基线与随包依赖下验证 HTTP 契约 |
| `vendor_licenses.py` | 校验第三方随包依赖许可证声明（离线门禁） |
| `appearance_snapshot.py` | 校验皮肤语义契约与二进制视觉素材清单（`--record` 更新基线） |
| `check_t4_bridge.py` | TVBox / T4 订阅与本地 HTTP 桥接只读校验器 |
| `check_bt_playback_parity.py` | 对脱敏导出的 AM6B+ BT 播放记录执行成对一致性评分 |
| `check_diagnostic_receipt.py` | 本地历史诊断回执离线核验 |
| `closure_gate.py` | 记录单条本地验证命令执行结果 |
| `am6b_cec_test_guard.py` | 防止 AM6B+ 回归测试意外通过 HDMI-CEC 唤醒电视或切信号源 |
| `benchmark_catalog_pages.py` | 合成只读数据模型下的目录分页性能基准 |

## 3. 代码生成与资产同步

| 脚本 | 用途 |
| --- | --- |
| `generate_home_rails.py` | 由 `ui/rails/home_rails.json` 生成首页栏目/英雄区/导航 XML 与 `home_rails_meta.py`（CI 运行 `--check`） |
| `build_yatse_shortcuts.py` | 将电视向导中的内置指令和四个方向动作写入可选的 Yatse v5 兼容包，见[手机指南](../docs/phone-remote-and-device-health.md) |
| `generate_source_rows.py` | 同步两套选源窗口共享的列表行布局定义 |
| `update_glass_assets.py` | 生成并校验液态玻璃渲染器与材质清单 `glass_assets.json` |
| `build_catalog_headings.py` | 从权威摘要构建离线筛选索引 |
| `sanitize_skin.py` | 皮肤隔离审校与净化候选生成器 |
| `prepare_candidate.py` | 命名空间与本地审校候选准备脚本 |

## 4. TVBox、Android 与依赖维护辅助

- **TVBox 本地扩展服务**：`serve_tvbox_spiders.py`、`build_tvbox_extension.py`、`tvbox_local_worker.py`、`tvbox_module.mjs`
- **独立 Android 助手和验证**　`bootstrap_android.py`、`android_helper_package.py`、`prepare_android_design.py`、`package_android_preview.py`、`sign_android.py`、`verify_android_apk.py`。助手只使用两个已锁定 ABI 的本机 BT 引擎，插件源 ZIP 跟随稳定索引。Kodi 由用户单独安装。
- **第三方资源与维护**　`vendor_fonts.py`、`vendor_official_addons.py`、`vendor_kodi.py`、`vendor_qr.py`、`private_maintenance.py`、`verify_remote.py`、`approved_xbt.py`、`audit_private_artifacts.py`、`audit_upstream_findings.py`、`export_baseline.py`、`export_public_catalogs.py`、`finalize_public_sources.py`、`import_private_regression.py`、`inspect_port.py`、`integrate_private_delta.py`、`materialize_source.py`、`repair_internal_imports.py`、`restore_private_assets.py`

## 5. 受测试覆盖的 CoreELEC 实机验收与演练工具

### 原厂播放器观察与现场按键

以下操作只用于已获授权的独占测试盒子，普通用户安装和播放不需要这些工具。盒端使用 Kodi 自带的回环 TCP JSON-RPC（默认端口 9090）。工具不会打开网络服务，不要求开启局域网匿名访问。

```sh
python -B tools/ce_handoff_observe.py --transport-source "$LAB" --seconds 3 --output observed.json
python -B tools/ce_attended_player_action.py --transport-source "$LAB" --file-sha256 "$FILE_SHA256" --action pause --output pause.json
python -B tools/ce_attended_player_action.py --transport-source "$LAB" --file-sha256 "$FILE_SHA256" --action resume --output resume.json
```

`LAB` 指向已配置的实验室传输工具目录。先从 `observed.json` 的 `samples[].video.file_sha256` 取当前文件摘要。有请求编号时加上 `--request` 核对。选音轨用 `--action audio-index --audio-index 0`，选字幕用 `--action subtitle-index --subtitle-index 0`，序号须以当前轨道列表为准。跳转可用 `--action seek-percent --percent 50`。停止用 `--action stop`。每条命令都使用新输出文件。

- `ce_stock_player.py` 读取 [Kodi 21.3 公开播放接口](https://github.com/xbmc/xbmc/blob/21.3-Omega/xbmc/interfaces/json-rpc/schema/methods.json)，核对同一个播放项，在回执里保留摘要和可用的请求编号。缺少播放器、存在多个播放器、文件变化或等待超时均阻止发令。
- `ce_stock_control.py` 一次只发一条现场指令。原厂 Kodi 没有供外部命令使用的原子实例校验。响应丢失后不重发，看到播放器空闲也无法判定停止原因。续播观察只记录切片，不据此宣称自动续播成功。
- `ce_115_direct_trial.py` 与 `ce_115_direct_start.py` 针对新的普通选源记录使用 `--target-version 2`。保留的请求、账号、历史和资料库文件必须一致。观察结束后由现场操作者停止播放。
- `ce_torr_fault.py` 只核对本地 BT 后台、当前文件及准备状态。不会暂停进程、发送信号或注入故障。真实 EventServer 按键时序仍由 `ce_incident_remote.py` 采集。

以下脚本被 `tests/` 或运维手册（[am6b-viewing-regression.md](../docs/operations/am6b-viewing-regression.md)）直接引用，保留在 `tools/` 根目录：

- **部署与迁移**：`deploy_ce_candidate.py`、`deploy_ce_remote.py`、`inspect_ce_deployment.py`、`ce_state_migration.py`、`ce_entry_device.py`
- **基础探针与界面预览**：`probe_ce_candidate.py`、`ce_check_live_glass.py`、`ce_incident_remote.py`、`ce_ui_preview.py`、`ce_ui_preview_remote.py`、`ce_keyboard_smoke.py`、`ce_subtitle_layout.py`、`home_menu_trace.py`
- **播放、片库与准备验收**：`ce_playback_trial.py`、`ce_trial_campaign.py`、`ce_trial_metrics.py`、`ce_trial_remote.py`、`ce_trial_cases.json`、`ce_standard_real.py`、`ce_standard_real_remote.py`、`ce_attended_player_action.py`、`ce_handoff_observe.py`、`ce_playback_log_probe.py`、`ce_startup_logging.py`、`ce_transport_mode.py`、`ce_transport_readiness_probe.py`、`ce_catalog_health.py`、`ce_personal_catalog_health.py`、`ce_personal_smoke_remote.py`、`ce_preparation_status.py`、`ce_preparation_diagnose.py`、`ce_preparation_readonly.py`
- **115 直连、EBML 与 BT 观察**　`ce_115_direct_kodi.py`、`ce_115_direct_remote.py`、`ce_115_direct_start.py`、`ce_115_direct_trial.py`、`ce_cloud_ebml_directory.py`、`ce_cloud_qualification_candidate.py`、`ce_ebml_directory.py`、`ce_bt_test_preflight.py`、`ce_torr_fault.py`、`ce_torr_fault_remote.py`

## 6. `tools/ce_lab/` — CoreELEC 硬件实验室与历史排查脚本

[`tools/ce_lab/`](ce_lab/) 收录实机探测、历史回退演练和专题诊断脚本。根目录的 `ce_keyboard_smoke.py` 会从这里读取键盘和片库探针，并与 `ce_ui_preview_remote.py` 一同放入隔离测试目录。个人片库旧探针继续停用。

- **版本诊断与恢复演练**：`ce2023_*.py`、`ce2048_rollback_probe.py`、`ce_managed_recovery*.py`、`ce_recovery_diagnostics.py`、`ce_restart_idle.py`、`ce_restore_existing_cd2.py`、`ce_upgrade_preflight_probe.py`、`ce_verify_installed.py`、`ce_final_artifacts.py`
- **环境、覆盖层与网络探针**：`ce_general_probe.py`、`ce_runtime_probe.py`、`ce_repository_network_probe.py`、`inspect_ce_upstream.py`、`probe_ce_dependencies.py`、`probe_ce_entry_binding.py`、`probe_ce_migration.py`
- **选片、字幕、图片与界面实验**：`ce_addon_browser.py`、`ce_font_archive_trial.py`、`ce_grant_probe.py`、`ce_identity_review.py`、`ce_image_benchmark.py`、`ce_image_probe.py`、`ce_keyboard_smoke_remote.py`、`ce_library_smoke_remote.py`、`ce_navigation_cache_probe.py`、`ce_navigation_probe.py`、`ce_parity_catalog.py`、`ce_parity_probe.py`、`ce_recent_terminal_probe.py`、`ce_search_trace.py`、`ce_standard_fixture*.py`、`ce_subtitle_content_probe.py`、`ce_subtitle_layout_probe.py`、`ce_subtitle_margin.py`、`ce_ui_smoke*.py`、`check_trial_identities.py`、`probe_ce_final_works.py`、`probe_ce_new_work_candidates.py`、`probe_ce_test_identities.py`
