"""Local search reports and a separate, user-controlled optimization outbox."""
import json
import shutil
import sqlite3
import time
from uuid import uuid4
from .i18n import is_english, tr, toast

PROVIDERS = {'setup': '查询准备', 'coordinator': '查询调度', 'preferred': '上次选择',
    'local-entry': '本地片源', '115-local-index': '115 本地索引', '漫迪 mdsub': '漫迪',
    'qqdocs': '115 资源目录', 'sharelib': '115 资源目录', 'jackett': 'BT 检索',
    'animegarden': '动漫检索', 'other': '其他来源'}
PROVIDERS_EN = {'setup': 'Search Setup', 'coordinator': 'Search Coordinator', 'preferred': 'Preferred Source',
    'local-entry': 'Local Candidate', '115-local-index': '115 Local Index', '漫迪 mdsub': 'MDsub',
    'qqdocs': '115 Share Catalog', 'sharelib': '115 Share Catalog', 'jackett': 'Jackett BT',
    'animegarden': 'AnimeGarden', 'other': 'Other Source'}
STATES = {'PENDING': '等待中', 'RUNNING': '查询中', 'COMPLETE': '已完成',
    'PARTIAL': '部分结果', 'FAILED': '失败', 'TIMEOUT': '超时', 'CANCELLED': '已结束等待'}
STATES_EN = {'PENDING': 'Pending', 'RUNNING': 'Running', 'COMPLETE': 'Completed',
    'PARTIAL': 'Partial', 'FAILED': 'Failed', 'TIMEOUT': 'Timed Out', 'CANCELLED': 'Cancelled'}
STAGES = {'rss_parsed': '索引解析', 'catalog_input': '身份过滤前',
    'catalog_kept': '身份过滤后', 'provider_return': '来源返回', 'processed': '处理后',
    'session_pool': '匹配结果', 'ranked': '排序 / 合并后', 'visible': '可选片源'}
STAGES_EN = {'rss_parsed': 'Feed Parsed', 'catalog_input': 'Pre-Identity Filter',
    'catalog_kept': 'Post-Identity Filter', 'provider_return': 'Provider Return', 'processed': 'Processed',
    'session_pool': 'Session Pool', 'ranked': 'Ranked / Merged', 'visible': 'Visible Candidates'}
ERRORS = {'PREVIOUS_SEARCH_IO_BUSY': '上次搜索仍在进行，请稍后重试。',
          'SEARCH_DEADLINE': '搜索超时。',
          'CANDIDATE_CAPACITY_EXCEEDED': '片源数量已达上限，部分结果未列出。',
          'RETRY_PROVIDER_UNAVAILABLE': '此来源未启用或暂时无法查询。'}
ERRORS_EN = {'PREVIOUS_SEARCH_IO_BUSY': 'Previous search I/O is still draining; retry shortly.',
             'SEARCH_DEADLINE': 'Search time budget reached; discovered sources remain selectable.',
             'CANDIDATE_CAPACITY_EXCEEDED': 'Candidate cap reached; some results were omitted.',
             'RETRY_PROVIDER_UNAVAILABLE': 'This source is disabled or temporarily unavailable.'}


def storage_text(directory):
    en = is_english()
    try:
        usage = shutil.disk_usage(directory)
    except OSError:
        return 'Storage unavailable' if en else '无法读取存储空间'
    return ('{} MB free of {} MB' if en else '可用 {} MB，共 {} MB').format(
        usage.free // (1024 * 1024), usage.total // (1024 * 1024))


def report_text(report):
    en = is_english()
    prov_map = PROVIDERS_EN if en else PROVIDERS
    state_map = STATES_EN if en else STATES
    stage_map = STAGES_EN if en else STAGES
    err_map = ERRORS_EN if en else ERRORS
    lines = []
    stages, providers = {}, []
    for event in report['events']:
        if event['stage'] == 'providers':
            providers = event['providers']
        else:
            stages[event['stage']] = event
    for key, event in stages.items():
        if en:
            origin = {'cache': ' (local cache)', 'network': ' (live query)'}.get(event['state'], '')
            lines.append('{} · {} items{}'.format(stage_map.get(key, 'Stage'), event['count'], origin))
        else:
            origin = {'cache': '（本地缓存）', 'network': '（本次查询）'}.get(event['state'], '')
            lines.append('{} · {} 条{}'.format(stage_map.get(key, '阶段'), event['count'], origin))
    if not report['events']:
        lines.append('No recorded events yet; enable recording and open source selection once.'
                     if en else '尚无可读取的事件，请开启记录后重新进入一次选源。')
    for row in providers:
        if en:
            lines.append('\n{} · {} · Last batch {} items'.format(
                prov_map.get(row['provider'], 'Other Source'), state_map.get(row['state'], 'Unknown'), row['count']))
        else:
            lines.append('\n{} · {} · 最近批次 {} 条'.format(
                prov_map.get(row['provider'], '其他来源'), state_map.get(row['state'], '未知'), row['count']))
        counts = row['completion']
        if counts:
            if en:
                lines.append('Queries {}/{}; failed {}; timed out {}; skipped {}'.format(
                    counts.get('succeeded', 0), counts.get('planned', 0), counts.get('failed', 0),
                    counts.get('timed_out', 0), counts.get('skipped', 0)))
            else:
                lines.append('查询 {}/{}；失败 {}；超时 {}；未执行 {}'.format(
                    counts.get('succeeded', 0), counts.get('planned', 0), counts.get('failed', 0),
                    counts.get('timed_out', 0), counts.get('skipped', 0)))
        if counts.get('stale'):
            lines.append(('Using cache from ~{} min ago; sources may have changed.' if en else
                          '使用约 {} 分钟前的缓存，资源可能已变化。').format(counts.get('snapshot_age', 0) // 60))
        if counts.get('truncated'):
            lines.append('Reached query or page limit; provider was not exhaustively searched.'
                         if en else '达到查询 / 分页上限，尚未搜遍该来源。')
        if row.get('error') in err_map:
            lines.append(err_map[row['error']])
        if row['state'] in ('FAILED', 'TIMEOUT') or counts.get('failed') or counts.get('timed_out'):
            lines.append('Choose "Retry Failed Sources" in the source picker.'
                         if en else '请在选源页选择“补查失败来源”。')
    if report['incomplete']:
        lines.append('\nSome events are missing.'
                     if en else '\n部分记录缺失。')
    return '\n'.join(lines)


def _select_report(dialog, directory):
    from bobbi_core.search_trace import reports, read_report
    en = is_english()
    paths = reports(directory)
    if not paths:
        dialog.ok(
            tr(None, '尚无搜索记录', 'No Search Logs Yet'),
            tr(None, '先开启记录，再重新进入影片选源页。', 'Enable recording first, then open source selection for a title.'),
        )
        return None
    labels = [
        time.strftime('%m-%d %H:%M:%S', time.localtime(path.stat().st_mtime))
        + (' · Search Log {}'.format(index + 1) if en else ' · 搜索记录 {}'.format(index + 1))
        for index, path in enumerate(paths)
    ]
    selected = dialog.select(tr(None, '选择本地搜索记录', 'Select Local Search Log'), labels)
    if selected < 0 or selected >= len(paths):
        return None
    return read_report(paths[selected])


def _export(dialog, report, current=lambda: True):
    import xbmcvfs
    if not current():
        return
    folder = dialog.browse(0, tr(None, '选择诊断保存目录', 'Select Export Folder'), 'files')
    if not folder or not current():
        return
    name = 'BobbiTV-search-' + time.strftime('%Y%m%d-%H%M%S') + '-' + uuid4().hex[:8] + '.json'
    target = folder.rstrip('/\\') + '/' + name
    if xbmcvfs.exists(target):
        raise OSError('Export destination exists')
    raw = (json.dumps(report, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    if not current():
        return
    stream = xbmcvfs.File(target, 'w')
    try:
        written = stream.write(raw)
        if written is not True and not (type(written) is int and written == len(raw)):
            raise OSError('Incomplete diagnostic export')
    finally:
        stream.close()
    if current():
        toast(dialog, tr(None, '诊断已保存', 'Diagnostic saved'), name)


def show(dialog):
    import xbmc
    import xbmcvfs
    from bobbi_core import search_trace
    from .paths import profile, ProfileBinding
    from . import optimization
    binding = ProfileBinding()
    directory = profile('script.module.bobbi.core')
    while binding.is_current() and not xbmc.Monitor().abortRequested():
        try:
            en = is_english()
            active = search_trace.enabled(directory)
            count = len(search_trace.reports(directory))
            if en:
                state = ('Quota full' if count >= search_trace.MAX_REPORTS else
                         'Recording (stops in 15 min)' if active else 'Off')
            else:
                state = ('记录已满' if count >= search_trace.MAX_REPORTS else
                         '已开启 15 分钟' if active else '未开启')
            enabled, pending = optimization.status(binding.root())
            choice = dialog.select(tr(32089, '检查与诊断', 'Check & Diagnostics'), [
                tr(32090, '检查本机状态', 'Check Local Status'),
                (tr(None, '关闭搜索记录', 'Stop Search Recording') if active else
                 tr(None, '开启搜索记录（15 分钟）', 'Start Search Recording (15 min)')),
                ('{} · {}'.format(f'View Search Logs · {count}', state) if en else
                 '查看搜索记录 · {} 份 · {}'.format(count, state)),
                tr(None, '导出搜索记录', 'Export Search Log'),
                tr(None, '清除搜索记录', 'Clear Search Logs'),
                (('System Optimization · Auto Telemetry: ' + ('On' if enabled else 'Off')) if en else
                 ('系统优化 · 自动回传诊断：' + ('开' if enabled else '关'))),
            ])
            if choice < 0:
                return
            binding.require_current()
            if choice == 0:
                from .capabilities import probe
                from .device_health import report as device_report
                from .kodi import rpc
                from .onboarding import summary, steps
                from .bt_setup import helper_state
                from .environment import private_path
                capability = probe(rpc, 'kodi')
                state = helper_state(xbmcvfs.translatePath, private_path(xbmcvfs.translatePath, 'helper-pairing.json'))
                bt = dict(steps(capability, helper_state=state))['helper']
                glass_extra = ''
                try:
                    from .glass_settings import runtime_summary_line
                    glass_line = runtime_summary_line()
                    if glass_line:
                        glass_extra = '\n\n' + glass_line
                except Exception:
                    glass_extra = ''
                device = device_report(getattr(xbmc, 'getInfoLabel', lambda _: ''), rpc,
                                       binding.root().parent.parent, english=en)
                if not binding.is_current():
                    return
                dialog.textviewer(
                    tr(32091, '本机状态', 'Local Status'),
                    summary(capability) + '\n\n' + device + '\n\n' + bt + '\n\n' + storage_text(directory)
                    + glass_extra,
                )
            elif choice == 1:
                if not active and count >= search_trace.MAX_REPORTS:
                    dialog.ok(
                        tr(None, '本地记录已满', 'Local Log Quota Full'),
                        tr(None, '请清除旧记录后重试。',
                           'Clear older logs and try again.'),
                    )
                    continue
                search_trace.set_enabled(directory, not active)
                toast(dialog, tr(None, '搜索记录', 'Search logs'),
                      tr(None, '已关闭', 'Off') if active else tr(None, '已开启 15 分钟', 'Recording for 15 minutes'))
            elif choice in (2, 3):
                report = _select_report(dialog, directory)
                if report is not None and binding.is_current():
                    if choice == 2:
                        dialog.textviewer(tr(None, '本地搜索诊断', 'Local Search Diagnostic'), report_text(report))
                    else:
                        _export(dialog, report, binding.is_current)
            elif choice == 4:
                search_trace.clear(directory)
                toast(dialog, tr(None, '搜索记录', 'Search logs'), tr(None, '已清除', 'Cleared'))
            elif choice == 5:
                index = dialog.select(tr(None, '系统优化 · 诊断日志', 'System Optimization · Telemetry'), [
                    (tr(None, '关闭并清空待发记录', 'Disable & Clear Pending Outbox') if enabled else
                     tr(None, '开启自动回传', 'Enable Auto Telemetry')),
                    ('View Scope · {} pending'.format(pending) if en else '查看收集范围 · 待发 {} 条'.format(pending)),
                ])
                if index == 0:
                    binding.require_current()
                    optimization.set_enabled(binding.root(), not enabled)
                elif index == 1:
                    dialog.textviewer(
                        tr(None, '诊断日志 · 默认开启', 'Diagnostic Telemetry · Enabled by Default'),
                        tr(None,
                           '诊断数据包括版本、操作结果和耗时，保留约 14 天。关闭后会清空待发记录。',
                           'Diagnostics include versions, results and durations for up to 14 days. Turning this off clears pending reports.'),
                    )
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            dialog.ok(
                tr(None, '诊断未完成', 'Diagnostic Incomplete'),
                tr(None, '请返回后重试。', 'Go back and try again.'),
            )
