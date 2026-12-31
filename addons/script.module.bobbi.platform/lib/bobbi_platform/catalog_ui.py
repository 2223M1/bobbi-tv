"""Optional TV detail dialogs. Default browsing and source selection stay put."""
from bobbi_core.typed_ref import KINDS as PATH_KINDS, action_prefix, request_scope
from bobbi_core.catalog_review import MAX_SELECTION
import json
import re
import time
from .runtime import call

LABELS = {'none': '尚未扫描', 'cancel_requested': '正在取消',
          'queued': '排队中', 'running': '扫描中', 'completed': '扫描完成',
          'interrupted': '已中断', 'failed': '未完成', 'canceled': '已取消',
          'unmatched': '待匹配', 'ambiguous': '待确认', 'proposed': '文件名建议',
          'confirmed': '人工确认', 'auto_matched': '自动匹配', 'ignored': '已忽略', 'uncertain': '待确认',
          'unknown': '状态未知', 'suppressed': '已停止准备'}
PREPARATION_LABELS = dict(LABELS, running='准备中', completed='准备完成')
SEGMENT_LABELS = {'intro': '片头', 'recap': '回顾', 'outro': '片尾', 'credits_scene': '彩蛋'}
SCAN_REASONS = {
    'SCAN_IDLE_PAUSED': '空闲时继续扫描',
    'SCAN_RESUMED_PARTIAL': '已分批扫描',
    'PAN_BUDGET_EXHAUSTED': '请再次扫描以继续',
    'SERVICE_STOPPED': '扫描已停止，请重试',
    'SERVICE_RESTART': '服务已重启，请重新扫描',
    'ACCOUNT_REVOKED': '请登录后重新扫描',
    'CATALOG_AUTHORITY_CHANGED': '请检查账号和目录权限',
    'SCAN_ITEMS_SKIPPED': '部分文件无法读取，请重新扫描',
    'PROFILE_CHANGED': '已切换用户，扫描已停止',
    'CATALOG_NETWORK_INCOMPLETE': '目录加载不完整，请重试',
    'CATALOG_NETWORK_METADATA_REQUIRED': '请检查网络文件的大小和日期',
    'PAN_INCOMPLETE_PAGE': '目录加载不完整，请重试',
    'PAN_PAGE_EXPIRED': '目录已更改，请重新扫描',
    'SCAN_PAGE_CYCLE': '目录内容重复，请重新扫描',
    'SCAN_INCOMPLETE_PAGE': '目录加载不完整，请重试',
}


def _scan_hint(state, reason):
    if state == 'interrupted':
        if reason == 'SCAN_IDLE_PAUSED':
            return _t(None, '已暂停，空闲时自动续扫', 'Paused · Resumes when idle')
        if reason == 'SCAN_RESUMED_PARTIAL':
            return _t(None, '已分批核对', 'Checked in batches')
    if state in ('interrupted', 'failed') and reason in ('ACCOUNT_REVOKED', 'CATALOG_AUTHORITY_CHANGED'):
        return _t(None, '请核对账号和目录权限后重扫', 'Check account access')
    return ''


def _scan_label(row):
    return _scan_hint(row['state'], row.get('result_summary')) or _lbl(row['state'])


def source_status(source, *, compact=False):
    """One bounded source observation; task details still use the existing jobs UI."""
    observation = source.get('observation') or {}
    if not observation:
        return ''
    state = observation.get('latest_state', 'none')
    counts = observation.get('counts') or {}
    offline = observation.get('availability') == 'source_unavailable'
    hint = '' if offline else _scan_hint(state, observation.get('scan_hint'))
    total = observation.get('indexed_count', 0)
    rescan = (not offline and not hint and observation.get('recheck_required')
              and state not in ('none', 'queued', 'running', 'cancel_requested'))
    action = _t(None, '来源离线', 'Source offline') if offline else hint or _lbl(state)
    if compact:
        # DialogSelect has one line below the name. Per-run counts live in Jobs.
        if rescan:
            action = _t(None, '请重新扫描', 'Rescan needed')
        if state != 'none' or total:
            return action + _t(None, ' · 已收录 %s', ' · %s indexed') % total
        return action
    lines = [action]
    if observation.get('coverage') == 'partial':
        lines.append(_t(None, '部分结果', 'Partial results'))
    if state != 'none':
        lines.append(_t(None, '本次扫描 %s 项 / 发现 %s 文件 · 累计收录 %s', 'Scanned %s / Found %s files this time · %s indexed in total') % (
            counts.get('scanned', 0), counts.get('discovered', 0), total))
    if rescan:
        lines.append(_t(None, '请重新扫描以更新文件状态', 'Rescan to update file status'))
    return ' · '.join(lines)


def _call(action, expected, **body):
    if expected.get('reference_kind') in PATH_KINDS:
        prefix = action_prefix(expected['reference_kind'])
        return call(action.replace('catalog_', prefix, 1),
                    dict(body, **request_scope(expected)), timeout=2)
    return call(action, dict(expected=expected, **body), timeout=2)


def add_directory(expected, parent, context=None):
    import xbmcgui
    binding, invoke = context or _review_context(expected)
    binding.require_current()
    dialog = xbmcgui.Dialog()
    from .pan_accounts import SERVER_PROVIDERS
    name = dialog.input(_t(None, '资料库名称', 'Library Name'), defaultt=_t(None, '我的服务器片库', 'My Server Library') if expected['provider'] in dict(SERVER_PROVIDERS) else _t(None, '我的网盘片库', 'My Cloud Library'))
    if not name:
        return False
    binding.require_current()
    try:
        result = invoke('catalog_add', name=name, parent=parent)
        invoke('catalog_scan', source_id=result['source_id'])
        dialog.notification(name, _t(None, '正在扫描', 'Scanning library'))
        return True
    except (ValueError, OSError, RuntimeError):
        dialog.notification(name, _t(None, '请刷新查看扫描进度', 'Refresh to check scan progress'))
        return False


def _mapping(dialog, item):
    kind = dialog.select(_t(None, '匹配方式', 'Match By'), [_t(None, '自定义名称', 'Custom Title'), _t(None, '电影 TMDb 编号', 'Movie TMDb ID'), _t(None, '剧集 TMDb 编号', 'TV Series TMDb ID')])
    if kind not in (0, 1, 2):
        return None
    current = item.get('mapping') or {}
    title = dialog.input(_t(None, '显示名称', 'Display Title'), defaultt=current.get('title') or item['file']['name'])
    if not title:
        return None
    value = dict(kind=('custom', 'movie', 'tv')[kind], title=title,
                 tmdb_id=None, season=None, episode=None, version=current.get('version'))
    if kind:
        raw = dialog.input(_t(None, 'TMDb 编号', 'TMDb ID'))
        if not raw.isdecimal():
            return None
        value['tmdb_id'] = int(raw)
    if kind == 2:
        season = dialog.input(_t(None, '季号（特别篇为 0，未知请取消）', 'Season Number (0 for specials; cancel if unknown)'))
        episode = dialog.input(_t(None, '集号（未知请取消）', 'Episode Number (cancel if unknown)'))
        if not season.isdecimal() or not episode.isdecimal():
            return None
        value['season'], value['episode'] = int(season), int(episode)
    return value


def review_item(dialog, expected, item, source_id=None, context=None, *, candidate_tools=None):
    context = context or _review_context(expected)
    binding, invoke = context
    binding.require_current()
    automatic = item.get('automatic')
    choices = [_t(None, '搜索作品', 'Find a Title'), _t(None, '文件详情', 'File Details'),
        _t(None, '解除绑定', 'Unbind'), _t(None, '忽略此项', 'Ignore Item'), _t(None, '撤回上次修改', 'Undo Last Edit'), _t(None, '手动填写', 'Enter Details'), _t(None, '整理同目录分集', 'Organize Folder Episodes'), _t(None, '编辑文件版本备注', 'Edit Version Note'),
        _t(None, '编辑片段标记', 'Edit Markers'), _t(None, '查看片段标记', 'View Markers')]
    if automatic:
        choices.append(_t(None, '确认自动匹配 · ', 'Confirm automatic match · ') + automatic['title'])
    choice = dialog.select(item['file']['name'], choices)
    binding.require_current()
    candidate = None
    if choice == 10 and automatic:
        from bobbi_core.catalog_query import opaque
        action = 'confirm_match'
        value = dict(candidate_key=opaque(item['file']['observation_key'], automatic))
    elif choice in (0, 6):
        candidate = choose_candidate(dialog, item, candidate_tools=candidate_tools)
        if candidate is None:
            return
        if choice == 6:
            return review_group(dialog, expected, item, candidate, source_id=source_id, context=context,
                                candidate_tools=candidate_tools)
        try:
            value = candidate_tools.candidate_mapping(candidate, item)
        except ValueError:
            value = _candidate_episode(dialog, candidate)
        if value is None:
            return
        value['version'] = (item.get('mapping') or {}).get('version')
        action = 'confirm'
    elif choice == 1:
        evidence = item.get('candidates') or []
        reasons = {
            'folder_series': _t(None, '同目录剧集', 'Series in this folder'),
            'nfo': _t(None, '本机 NFO 作品编号', 'Local NFO work ID'),
            'tag': _t(None, '文件名中的 TMDb 编号', 'TMDb ID in filename'),
            'server': _t(None, '媒体服务器提供的电影编号', 'Movie ID from media server'),
            'public_cache': _t(None, '本机缓存中的片名和年份唯一匹配', 'Unique cached title and year'),
            'IDENTITY_CONFLICT': _t(None, '请检查片名和集数', 'Check the title and episode number.'),
        }
        detail = item['file']['parent'] + '\n' + reasons.get(item['reason'], item['reason'])
        if automatic:
            detail += '\n' + _mapping_description(automatic)
        if evidence and evidence[0].get('season') is not None:
            detail += _t(None, '\n文件名提示 S%02dE%02d', '\nFilename hint S%02dE%02d') % (evidence[0]['season'], evidence[0]['episode'])
        dialog.ok(_t(None, '文件详情', 'File Details'), detail)
        return
    elif choice == 9:
        dialog.textviewer(_t(None, '片段标记', 'Markers'), _segments_description(item.get('segments')))
        return
    elif choice == 8:
        value = _edit_segments(dialog, item)
        if value is None:
            return
        action = 'segments'
    elif choice == 7:
        value = dict(item.get('mapping') or dict(kind='custom', title=item['file']['name'],
            tmdb_id=None, season=None, episode=None, version=None))
        version = dialog.input(_t(None, '版本备注', 'Version Note'), defaultt=value.get('version') or '').strip()
        if len(version) > 80:
            dialog.ok(_t(None, '备注过长', 'Note Too Long'), _t(None, '最多输入 80 个字符', 'Enter up to 80 characters.'))
            return
        value['version'], action = version or None, 'confirm'
    elif choice in (2, 3, 4, 5):
        value = _mapping(dialog, item) if choice == 5 else None
        if choice == 5 and value is None:
            return
        action = {5: 'confirm', 2: 'unbind', 3: 'ignore', 4: 'undo'}[choice]
    else:
        return
    if candidate and candidate['media_kind'] == 'tv' and value.get('episode') is not None:
        return review_group(dialog, expected, item, candidate, source_id=source_id, context=context,
                            candidate_tools=candidate_tools, anchor_value=value)
    return review_entries(dialog, expected, [dict(name=item['file']['name'], command=dict(
        file_id=item['file']['id'], expected_revision=item['revision'], action=action, mapping=value))],
        invoke=invoke, scope_check=binding.require_current, profile_root=binding.root())


def _candidate_tools_available(dialog, candidate_tools):
    if not all(callable(getattr(candidate_tools, name, None)) for name in
               ('query_hint', 'search', 'candidate_mapping')):
        dialog.ok(_t(None, '搜索暂不可用', 'Search Unavailable'), _t(None, '请手动填写片名或编号', 'Enter a title or ID manually.'))
        return False
    return True


def choose_candidate(dialog, item, *, candidate_tools=None):
    if not _candidate_tools_available(dialog, candidate_tools):
        return
    query = dialog.input(_t(None, '搜索作品', 'Find a Title'), defaultt=candidate_tools.query_hint(item['file']['name']))
    if not query:
        return None
    evidence = (item.get('candidates') or [{}])[0]
    try:
        import xbmc
        candidates = candidate_tools.search(query, year=evidence.get('year'), cancelled=xbmc.Monitor().abortRequested)['items']
    except (ValueError, OSError, RuntimeError):
        dialog.ok(_t(None, '搜索失败', 'Search Failed'), _t(None, '请重试或手动填写编号', 'Try again or enter an ID.'))
        return None
    if not candidates:
        dialog.ok(_t(None, '未找到作品', 'No Matches'), _t(None, '请修改关键词或手动填写编号', 'Try another title or enter an ID.'))
        return None
    heading = _t(None, '选择 TMDb 作品', 'Select a TMDb title')
    labels = []
    for row in candidates:
        kind = _t(None, '剧集', 'TV') if row['media_kind'] == 'tv' else _t(None, '电影', 'Movie')
        original = row['original_title'] if row['original_title'] != row['title'] else ''
        detail = ' · '.join(filter(None, (kind, str(row['year'] or ''), row['basis'], original)))
        labels.append((row['title'], detail))
    # Native detailed select supports the same constrained public poster origin.
    try:
        import xbmcgui
        choices = []
        for (label, detail), row in zip(labels, candidates):
            choice = xbmcgui.ListItem(label=label, label2=detail, offscreen=True)
            if row['poster_path']:
                choice.setArt({'thumb': 'https://image.tmdb.org/t/p/w185' + row['poster_path']})
            choices.append(choice)
        selected = dialog.select(heading, choices, useDetails=True)
    except (AttributeError, TypeError):
        selected = dialog.select(heading, [' · '.join(parts) for parts in labels])
    return candidates[selected] if 0 <= selected < len(candidates) else None


def _candidate_episode(dialog, candidate):
    from bobbi_core.catalog_review import mapping
    season = dialog.input(_t(None, '明确季号（特别篇为 0；合集 / 多集文件请取消）', 'Season Number (0 for specials; cancel for multi-episode packs)'))
    episode = dialog.input(_t(None, '集号', 'Episode'))
    if not season.isdecimal() or not episode.isdecimal():
        return None
    try:
        return mapping(dict(kind='tv', title=candidate['title'], tmdb_id=candidate['tmdb_id'],
                            season=int(season), episode=int(episode), version=None))
    except ValueError:
        return None


def review_group(dialog, expected, anchor, candidate, source_id=None, start=0, context=None, *, candidate_tools=None, anchor_value=None):
    context = context or _review_context(expected)
    binding, invoke = context
    binding.require_current()
    if not _candidate_tools_available(dialog, candidate_tools):
        return
    if candidate['media_kind'] != 'tv':
        dialog.ok(_t(None, '请选择剧集', 'Choose a Series'), _t(None, '电影不生成季集映射。', 'Movies do not generate season/episode mappings.'))
        return
    rows, offset, group, revision = [], start, None, None
    deadline = time.monotonic() + 60
    if start:
        fresh = invoke('catalog_group', file_id=anchor['file']['id'], source_id=source_id, offset=0, limit=5)
        group, revision, source_id = fresh['group_id'], fresh['projection_revision'], fresh['source_id']
    while True:
        if time.monotonic() >= deadline:
            dialog.ok(_t(None, '目录加载超时', 'Folder Timed Out'), _t(None, '请重试或选择较小的目录', 'Retry or choose a smaller folder.'))
            return
        params = dict(file_id=anchor['file']['id'], offset=offset, limit=5)
        if source_id:
            params['source_id'] = source_id
        if revision is not None:
            params['projection_revision'] = revision
        try:
            result = invoke('catalog_group', **params)
        except ValueError as error:
            if str(error) != 'CATALOG_GROUP_AMBIGUOUS' or source_id is not None:
                raise
            # Overlapping registrations are not evidence of a trusted group.
            # Let the user choose one; core still checks anchor membership.
            sources = invoke('catalog_sources')['items']
            choice = dialog.select(_t(None, '选择来源', 'Choose Source'),
                                   [row['name'] + ' · ' + row['id'][:8] for row in sources])
            if not 0 <= choice < len(sources):
                return
            source_id = sources[choice]['id']
            try:
                result = invoke('catalog_group', **dict(params, source_id=source_id))
            except ValueError as changed:
                if str(changed) != 'CATALOG_SOURCE_UNAVAILABLE':
                    raise
                dialog.ok(_t(None, '所选来源不包含此文件', 'Selected Source Does Not Contain This File'), _t(None, '请重新选择来源', 'Choose a different source.'))
                return
        if group is not None and (group != result['group_id'] or revision != result['projection_revision']):
            raise ValueError('CATALOG_CURSOR_STALE')
        group, revision, source_id = result['group_id'], result['projection_revision'], result['source_id']
        rows.extend(result['items'])
        following = result['next_offset']
        if len(rows) > MAX_SELECTION or following is not None and len(rows) == MAX_SELECTION:
            dialog.notification(candidate['title'], _t(None, '目录较大，请按季选择', 'Choose a season for this large folder.'))
            return
        if following is None:
            break
        if type(following) is not int or following <= offset:
            raise ValueError('CATALOG_CURSOR_STALE')
        offset = following
    entries = []
    hint = candidate_tools.query_hint(anchor['file']['name']).casefold()
    for item in rows:
        original = item['file']['id'] == anchor['file']['id']
        if original and item['revision'] != anchor['revision']:
            raise ValueError('CATALOG_CURSOR_STALE')
        evidence = (item.get('candidates') or [{}])[0]
        try:
            value = anchor_value if original and anchor_value else candidate_tools.candidate_mapping(candidate, item)
        except ValueError:
            continue
        if not value or item.get('available') is False:
            continue
        if not original and (
                item['state'] in ('ambiguous', 'confirmed', 'ignored') or item.get('mapping')
                or item['file'].get('truncated') or item.get('supplement') or not hint
                or item.get('provenance') == 'manual' or item.get('reason') == 'MANUAL_UNBIND'
                or candidate_tools.query_hint(item['file']['name']).casefold() != hint
                or evidence.get('year') and candidate.get('year') and evidence['year'] != candidate['year']
                or (item.get('automatic') or {}).get('tmdb_id') not in (None, candidate['tmdb_id'])):
            continue
        value = dict(value, version=(item.get('mapping') or {}).get('version'))
        entries.append(dict(name=item['file']['name'], command=dict(file_id=item['file']['id'],
            expected_revision=item['revision'], action='confirm', mapping=value)))
    if not any(entry['command']['file_id'] == anchor['file']['id'] for entry in entries):
        dialog.notification(candidate['title'], _t(None, '请先指定本集的季号和集号', 'Set the season and episode first.'))
        return
    return review_entries(dialog, expected, entries, invoke=invoke, projection_revision=revision,
        scope_check=binding.require_current, profile_root=binding.root())


def plain_label(value):
    """File and metadata text in Kodi lists and text viewers must stay literal."""
    return ' '.join(str(value).split()).replace('[', '［').replace(']', '］')


def _mapping_description(value):
    """Display only; retain the Host's original mapping and review command."""
    if not value:
        return _t(None, '未设置', 'Unset')
    parts = [value.get('title') or _t(None, '未填写名称', 'Untitled'),
             {'tv': _t(None, '剧集', 'TV'), 'movie': _t(None, '电影', 'Movie'), 'custom': _t(None, '自定义名称', 'Custom')}.get(value.get('kind'), _t(None, '类型待核对', 'Unknown kind'))]
    if value.get('tmdb_id') is not None:
        parts.append('TMDb %s' % value['tmdb_id'])
    if value.get('kind') == 'tv':
        season, episode = value.get('season'), value.get('episode')
        parts.append('S%02dE%02d' % (season, episode) if type(season) is int and type(episode) is int else _t(None, '季集未明确', 'S/E unset'))
    parts.append(_t(None, '版本备注 %s', 'Version note %s') % (value.get('version') or _t(None, '未填写', 'None')))
    return plain_label(' · '.join(parts))


def _segment_seconds(value):
    return ('%.3f' % (value / 1000)).rstrip('0').rstrip('.')


def _segments_description(value):
    if not value:
        return _t(None, '还没有片段标记', 'No markers yet.')
    lines = [_t(None, '%s · %s–%s 秒', '%s · %s–%s s') % (_seg_lbl(row['kind']),
             _segment_seconds(row['start_ms']), _segment_seconds(row['end_ms'])) for row in value['items']]
    if value['state'] != 'matched':
        lines.append(_t(None, '文件已更改，请重新标记', 'File changed. Set new markers.'))
    return '\n'.join(lines)


def _edit_segments(dialog, item):
    from bobbi_core.catalog_segments import KINDS, descriptor
    key = item['file'].get('observation_key')
    if type(key) is not str or not re.fullmatch('[0-9a-f]{64}', key):
        dialog.ok(_t(None, '请刷新原文件', 'Refresh Original File'), _t(None, '请刷新后重试', 'Refresh and try again.'))
        return
    saved = item.get('segments')
    choice = dialog.select(_t(None, '编辑片段标记', 'Edit Markers'),
        [_seg_lbl(kind) for kind in KINDS] + [_t(None, '删除一类片段', 'Remove One Segment Type'), _t(None, '清空全部片段', 'Clear All Segments')])
    if choice not in range(6):
        return
    if choice == 5:
        if not saved or not dialog.yesno(_t(None, '清空标记', 'Clear Markers'),
                                         _t(None, '删除本文件的所有片段标记？', 'Delete all markers for this file?')):
            return
        return dict(observation_key=key, duration_ms=None, items=[])
    matched = saved is not None and saved.get('state') == 'matched'
    items = [dict(row) for row in saved['items']] if matched else []
    if choice == 4:
        if not items:
            dialog.ok(_t(None, '没有当前适用片段', 'No Active Segments'), _t(None, '请重新标记片段', 'Add markers again.'))
            return
        selected = dialog.select(_t(None, '删除哪一类片段？', 'Remove Which Segment?'), [_seg_lbl(row['kind']) for row in items])
        if not 0 <= selected < len(items):
            return
        if not dialog.yesno(_t(None, '删除标记', 'Delete Marker'), _seg_lbl(items[selected]['kind'])):
            return
        items.pop(selected)
        return dict(observation_key=key, duration_ms=saved['duration_ms'] if items else None, items=items)
    if saved and not matched and not dialog.yesno(_t(None, '文件已更改', 'File Changed'),
            _t(None, '替换原来的片段标记？', 'Replace the previous markers?')):
        return
    kind = KINDS[choice]
    prior = next((row for row in items if row['kind'] == kind), {})

    def read(label, value=None):
        raw = dialog.input(label, defaultt=_segment_seconds(value) if value is not None else '').strip()
        if not raw:
            return None
        if not re.fullmatch(r'[0-9]{1,6}(?:\.[0-9]{1,3})?', raw):
            raise ValueError('CATALOG_SEGMENTS_INVALID')
        seconds, _, fraction = raw.partition('.')
        return int(seconds) * 1000 + int(fraction.ljust(3, '0') or '0')

    try:
        duration = item['file'].get('duration_ms') or (saved.get('duration_ms') if matched else None)
        start = read(_seg_lbl(kind) + _t(None, '开始（秒，可填 0）', ' Start (seconds, 0 allowed)'), prior.get('start_ms'))
        if start is None:
            return
        end = read(_seg_lbl(kind) + _t(None, '结束（秒）', ' End (seconds)'), prior.get('end_ms'))
        if end is None:
            return
        return descriptor(dict(observation_key=key, duration_ms=duration,
            items=[row for row in items if row['kind'] != kind] + [dict(kind=kind, start_ms=start, end_ms=end)]))
    except ValueError:
        dialog.notification(_t(None, '片段标记', 'Markers'), _t(None, '请检查起止时间和重叠片段', 'Check times and overlapping markers.'))


def _review_context(expected, *, binding=None, rpc=None):
    from .paths import ProfileBinding
    from .runtime import bind_call
    binding = binding or ProfileBinding()
    rpc = rpc or bind_call(binding.root() / 'runtime.json')

    def invoke(action, **body):
        binding.require_current()
        if expected.get('reference_kind') in PATH_KINDS:
            prefix = action_prefix(expected['reference_kind'])
            result = rpc(action.replace('catalog_', prefix, 1),
                dict(body, **request_scope(expected)), timeout=2)
        else:
            result = rpc(action, dict(expected=expected, **body), timeout=2)
        binding.require_current()
        return result

    return binding, invoke


def _saved_count(reply, total):
    rows = reply.get('items', [])
    if (reply.get('count') == total and type(reply.get('saved')) is int
            and 0 <= reply['saved'] <= total):
        return reply['saved']
    if len(rows) == total and all(row.get('index', i) == i for i, row in enumerate(rows)):
        return sum(row.get('status') == 'applied' for row in rows)


def review_entries(dialog, expected, entries, invoke=None, scope_check=None, profile_root=None, *, projection_revision=None):
    """Send one selection as wire pages. Only the final page opens a transaction."""
    from bobbi_core.catalog_review import plan
    if invoke is None:
        binding, invoke = _review_context(expected)
        scope_check, profile_root = binding.require_current, binding.root()
    elif profile_root is None:
        from .paths import profile_root as current_root
        profile_root = current_root()
    check = scope_check or (lambda: None)
    check()
    chunks = plan(entries)
    request_id, total = chunks[0]['request_id'], len(entries)
    title = _t(None, '整理资料库', 'Organize Library')
    deadline = time.monotonic() + 120
    offset, saved = 0, None
    for chunk in chunks:
        check()
        if time.monotonic() >= deadline:
            dialog.notification(title, _t(None, '保存超时，请重试', 'Timed out. Try again.'))
            return
        commands = [entry['command'] for entry in chunk['entries']]
        last = offset + len(commands) == total
        try:
            params = dict(request_id=request_id, commands=commands)
            if total > 1 or projection_revision is not None:
                params.update(offset=offset, total=total)
                if projection_revision is not None:
                    params['projection_revision'] = projection_revision
            result = invoke('catalog_apply', **params)
            offset += len(commands)
            if not last:
                if result.get('staged') != offset:
                    raise ValueError('CATALOG_BATCH_CHANGED')
                continue
            saved = _saved_count(result, total)
        except (ValueError, OSError, RuntimeError) as exc:
            if not last or str(exc) in ('CATALOG_CURSOR_STALE', 'CATALOG_BATCH_CHANGED'):
                check()
                dialog.notification(title, _t(None, '保存失败，请重试', 'Could not save. Try again.'))
                return dict(saved=0, total=total, complete=False, refresh_required=True)
            # A lost acknowledgement can follow a commit. Never resubmit a write.
            try:
                check()
                saved = _saved_count(invoke('catalog_receipt', request_id=request_id), total)
            except (ValueError, OSError, RuntimeError):
                pass
    pending = None
    if saved is None:
        saved = 0
        pending = request_id
        _pending_receipts(expected, request_id=request_id, count=total, profile_root=profile_root)
    check()
    message = (_t(None, '已保存 %d 项', 'Saved %d items') % total if saved == total else
               _t(None, '正在保存，请稍后刷新', 'Saving. Refresh shortly.') if pending else
               _t(None, '条目已更改，请刷新后重试', 'Items changed. Refresh and try again.'))
    dialog.notification(title, message)
    return dict(saved=saved, total=total, complete=saved == total, pending_request_id=pending,
                refresh_required=not pending and saved != total)


def _open_catalog(expected, **query):
    """Legacy management URLs enter the sole cursor-based directory renderer."""
    import xbmc
    from .catalog_routes import route, scope_params
    xbmc.executebuiltin('ActivateWindow(Videos,"' + route(
        action='personal_catalog', **scope_params(expected), **query) + '",return)')


def _pending_receipts(expected, request_id=None, count=None, remove=False, profile_root=None):
    """A bounded UI reminder, not a receipt or mutation authority."""
    try:
        import xbmcgui
        from bobbi_core.catalog_query import opaque, scope_key
        if profile_root is None:
            from .paths import profile_root as current_root
            profile_root = current_root()
        window = xbmcgui.Window(10000)
        key = 'Bobbi.Catalog.Pending.' + opaque(str(profile_root), *scope_key(expected))
        raw = window.getProperty(key)
        rows = json.loads(raw) if raw else []
        if type(rows) is not list:
            rows = []
        rows = [row for row in rows if type(row) is dict and
                re.fullmatch('[0-9a-f]{32}', str(row.get('request_id', ''))) and
                type(row.get('count')) is int and 1 <= row['count'] <= MAX_SELECTION]
        if request_id:
            rows = [row for row in rows if row['request_id'] != request_id]
            if not remove:
                rows.append(dict(request_id=request_id, count=count))
            rows = rows[-20:]
            window.setProperty(key, json.dumps(rows))
        return rows
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        return []


def query_receipt(dialog, expected, request_id=None, context=None):
    """Recover only the original request. Never make a new plan or write."""
    binding, invoke = context or _review_context(expected)
    binding.require_current()
    pending = _pending_receipts(expected, profile_root=binding.root())
    title = _t(None, '保存进度', 'Save Progress')
    if request_id is None:
        if not pending:
            dialog.notification(title, _t(None, '没有进行中的保存', 'No pending saves.'))
            return
        request_id = pending[-1]['request_id']
    if type(request_id) is not str or not re.fullmatch('[0-9a-f]{32}', request_id):
        return
    try:
        receipt = invoke('catalog_receipt', request_id=request_id)
    except (ValueError, OSError, RuntimeError):
        receipt = {}
    binding.require_current()
    rows = receipt.get('items', [])
    count = next((row['count'] for row in pending if row['request_id'] == request_id), len(rows))
    saved = _saved_count(receipt, count)
    if count and saved is not None:
        _pending_receipts(expected, request_id=request_id, remove=True, profile_root=binding.root())
        dialog.notification(title, _t(None, '已保存 %d 项', 'Saved %d items') % saved)
    else:
        dialog.notification(title, _t(None, '请稍后刷新', 'Refresh shortly.'))
    return receipt


def _jobs(dialog, expected, context=None):
    context = context or _review_context(expected)
    binding, invoke = context
    binding.require_current()
    offset = 0
    while True:
        result = invoke('catalog_jobs', offset=offset)
        rows = result['items']
        if not rows:
            dialog.ok(_t(None, '暂无后台任务', 'No Background Tasks'), _t(None, '尚未提交目录扫描。', 'No folder scans have been submitted yet.'))
            return
        choice = dialog.select(_t(32086, '扫描任务', 'Scan Tasks'), [
            _t(None, '%s · 已扫描 %d / 已发现 %d%s', '%s · Scanned %d / Discovered %d%s') % (_scan_label(r),
                r['counts']['scanned'], r['counts']['discovered'], _t(None, ' · 正在取消', ' · Cancelling') if r['cancel_requested'] and r['state'] in ('queued', 'running') else '')
            for r in rows] + ([_t(None, '下一页', 'Next Page')] if result['next_offset'] is not None else []) + [_t(None, '实时查看本页任务（最长 2 分钟）', 'Watch Current Page Live (up to 2 min)')])
        binding.require_current()
        if choice < 0:
            return
        if choice == len(rows) + int(result['next_offset'] is not None):
            _watch_jobs(expected, offset=offset, context=context)
            continue
        if choice == len(rows) and result['next_offset'] is not None:
            offset = result['next_offset']
            continue
        row = rows[choice]
        if row['state'] in ('running', 'queued') and dialog.yesno(_t(None, '停止扫描？', 'Stop Scanning?'), _t(None, '下次可以重新扫描此目录。', 'You can scan this folder again later.')):
            invoke('catalog_cancel', task_id=row['task_id'])
        else:
            dialog.ok(_t(None, '任务状态', 'Task Status'), _scan_label(row) + '\n' +
                      _reason_lbl(row['result_summary']))


def watch_preparation(expected=None, dialog=None):
    """Existing 115 authority, separate from native-pan phone/catalog sessions."""
    import xbmcgui
    from bobbi_core.account_scope import validate_snapshot
    dialog = dialog or xbmcgui.Dialog()
    try:
        current = validate_snapshot(call('account_status', {}, timeout=2), authenticated=True)
        if expected is not None and expected != current:
            raise ValueError('ACCOUNT_CHANGED')
        _watch_jobs(current, kind='preparation')
    except (ValueError, OSError, RuntimeError):
        dialog.ok(_t(None, '准备任务暂不可读', 'Preparation Tasks Unavailable'), _t(None, '请检查当前 115 登录和后台状态。未重新登录、创建或重试任何准备任务。', 'Check current 115 sign-in and background service status. No tasks were created or retried.'))


def _watch_jobs(expected, offset=0, kind='scan', context=None):
    """Visible, single-flight observation; closing never cancels a Host job."""
    import xbmc
    import xbmcgui
    progress, monitor = xbmcgui.DialogProgress(), xbmc.Monitor()
    progress.create(_t(None, '任务进度', 'Task Progress'), _t(None, '只显示真实已扫描 / 已发现数量；总数未知，不估算完成百分比。', 'Displays actual scanned/discovered counts without guessing percentages.'))
    deadline, delay = time.monotonic() + 120, 5
    try:
        while time.monotonic() < deadline and not progress.iscanceled() and not monitor.abortRequested():
            try:
                if kind == 'preparation':
                    # Read current authority every observation. No pan scope is
                    # substituted for the 115 account's independent generation.
                    from bobbi_core.account_scope import validate_snapshot
                    current = validate_snapshot(call('account_status', {}, timeout=2), authenticated=True)
                    if current != expected:
                        raise ValueError('CATALOG_ACCOUNT_MISMATCH')
                    value = _call('jobs', expected, kind='preparation', offset=offset, limit=5)
                else:
                    value = (context[1]('catalog_jobs', offset=offset, limit=5) if context else
                             _call('catalog_jobs', expected, offset=offset, limit=5))
                rows = value['items']
            except (ValueError, OSError, RuntimeError) as error:
                if str(error) in ('CATALOG_ACCOUNT_MISMATCH', 'CATALOG_SERVICE_CLOSED', 'ACCOUNT_SCOPE_INVALID',
                                  'PROFILE_CHANGED', 'CATALOG_PROFILE_CHANGED', 'RUNTIME_INSTANCE_CHANGED'):
                    progress.update(0, _t(None, '账号或服务已变化，已停止读取。请返回重新选择账号。', 'Account or service changed; stopped reading. Return and reselect your account.'))
                    return
                progress.update(0, _t(None, '正在更新进度', 'Updating progress'))
                delay = min(30, delay * 2)
            else:
                delay = 5
                lines = []
                for row in rows:
                    counts = row.get('counts') or {}
                    state = _prep_lbl(row['state']) if kind == 'preparation' else _scan_label(row)
                    if row.get('cancel_requested') and row['state'] in ('queued', 'running'):
                        state += _t(None, ' · 正在取消', ' · Cancelling')
                    lines.append(state if kind == 'preparation' else
                                 _t(None, '%s · 已扫描 %s / 已发现 %s', '%s · Scanned %s / Discovered %s') % (state, counts.get('scanned', 0), counts.get('discovered', 0)))
                # The native widget requires a numeric argument. Keep its bar
                # at zero; no invented completion percentage enters the text.
                progress.update(0, '\n'.join(lines or [_t(None, '当前页暂无任务。', 'No tasks on this page.')]))
                if not rows or all(row['state'] not in ('queued', 'running') for row in rows):
                    return
            until = min(deadline, time.monotonic() + delay)
            while time.monotonic() < until and not progress.iscanceled():
                if monitor.waitForAbort(min(.1, until - time.monotonic())):
                    return
    finally:
        progress.close()


def manage_scope(expected, dialog=None, context=None, *, organize=None):
    """Use the same captured source for single edits, batch review and jobs."""
    import xbmcgui
    context = context or _review_context(expected)
    binding, _ = context
    binding.require_current()
    dialog = dialog or xbmcgui.Dialog()
    choices = []
    if organize:
        choices.append((_t(None, '批量整理片库', 'Organize library'), organize))
    choices.extend((
        (_t(32113, '待整理工作台', 'Organize Workbench'), lambda: _open_catalog(expected, mode='review')),
        (_t(32115, '管理索引来源', 'Manage Indexed Sources'), lambda: manage_sources(expected, dialog, context=context)),
        (_t(32110, '后台任务', 'Background Tasks'), lambda: _jobs(dialog, expected, context=context)),
        (_t(32111, '实时查看任务', 'Live Task Status'), lambda: _watch_jobs(expected, context=context)),
        (_t(None, '保存进度', 'Save Progress'), lambda: query_receipt(dialog, expected, context=context)),
    ))
    index = dialog.select(_t(32085, '当前片库管理', 'Current Library Management'), [label for label, _ in choices])
    binding.require_current()
    if 0 <= index < len(choices):
        return choices[index][1]()


def manage_sources(expected, dialog, context=None):
    context = context or _review_context(expected)
    binding, invoke = context
    binding.require_current()
    if expected.get('reference_kind') in PATH_KINDS:
        from .library_ui import open_library
        return open_library(dialog)
    sources = invoke('catalog_sources')['items']
    selected = dialog.select(_t(None, '索引来源 · 在原目录中添加', 'Sources · Add from Files'),
        ['\n'.join(filter(None, (plain_label(row['name']), source_status(row, compact=True)))) for row in sources])
    if not 0 <= selected < len(sources):
        return
    source = sources[selected]
    options = [_t(None, '查看作品', 'View Works'), _t(None, '待整理工作台', 'Organize Workbench'),
               _t(None, '重新完整扫描', 'Run Full Rescan'), _t(None, '移除此索引来源', 'Remove Indexed Source')]
    matching = source.get('title_match')
    if type(matching) is bool:
        options.append(_t(None, '联网匹配片名 · 已开启', 'Online title matching · On') if matching else
                       _t(None, '联网匹配片名 · 已关闭', 'Online title matching · Off'))
    name = plain_label(source['name'])
    choice = dialog.select(name, options)
    binding.require_current()
    if choice in (0, 1):
        return _open_catalog(expected, source_id=source['id'],
                             **(dict(mode='review') if choice == 1 else dict(view='works')))
    if choice == 2:
        invoke('catalog_scan', source_id=source['id'])
        dialog.notification(name, _t(None, '正在扫描', 'Scanning library'))
    elif choice == 3 and dialog.yesno(_t(None, '移除来源？', 'Remove Indexed Source?'), _t(None, '从资料库移除该目录？原文件会保留。', 'Remove this folder from the library? Original files will be kept.')):
        invoke('catalog_remove', source_id=source['id'])
    elif choice == 4 and type(matching) is bool:
        invoke('catalog_title_match', source_id=source['id'], enabled=not matching,
               revision=source['title_revision'])
        dialog.notification(_t(None, '联网匹配片名', 'Online title matching'),
                            _t(None, '已关闭', 'Off') if matching else _t(None, '已开启', 'On'))


def manage(scope_check=None):
    import xbmcgui
    from .pan_ui import _status, provider_display_name
    dialog = xbmcgui.Dialog()
    try:
        if scope_check is None:
            from .paths import ProfileBinding
            scope_check = ProfileBinding().require_current
        scope_check()
        accounts = [r for r in _status() if 'list_files' in r['capabilities'] and r['account']['authenticated']]
        scope_check()
        if not accounts:
            from .library_ui import open_library
            scope_check()
            return open_library(dialog)
        selected = dialog.select(_t(None, '选择当前账号的片库', 'Select Account Library'), [provider_display_name(r['provider']) for r in accounts]) if len(accounts) > 1 else 0
        if not 0 <= selected < len(accounts):
            return
        scope_check()
        expected = accounts[selected]['account']
        return _open_catalog(expected, mode='review')
    except (ValueError, OSError, RuntimeError, ImportError):
        dialog.ok(_t(None, '资料库暂不可用', 'Library Unavailable'), _t(None, '请检查账号后重试', 'Check your account and try again.'))


LABELS_EN = {
    'none': 'Not scanned',
    'cancel_requested': 'Cancel requested',
    'queued': 'Queued',
    'running': 'Scanning',
    'completed': 'Completed',
    'interrupted': 'Interrupted',
    'failed': 'Incomplete',
    'canceled': 'Cancelled',
    'unmatched': 'Unmatched',
    'ambiguous': 'Ambiguous identity',
    'proposed': 'Filename suggestion',
    'auto_matched': 'Automatic match',
    'confirmed': 'Confirmed',
    'ignored': 'Ignored',
    'uncertain': 'Needs verification',
    'unknown': 'Unknown state',
    'suppressed': 'Preparation stopped',
}
PREPARATION_LABELS_EN = dict(LABELS_EN, running='Preparing', completed='Prepared')
SEGMENT_LABELS_EN = {'intro': 'Intro', 'recap': 'Recap', 'outro': 'Outro', 'credits_scene': 'Stinger'}
SCAN_REASONS_EN = {
    'SCAN_IDLE_PAUSED': 'Scanning resumes when idle.',
    'SCAN_RESUMED_PARTIAL': 'Scanned in batches.',
    'PAN_BUDGET_EXHAUSTED': 'Scan again to continue.',
    'SERVICE_STOPPED': 'Scan stopped. Try again.',
    'SERVICE_RESTART': 'Service restarted. Scan again.',
    'ACCOUNT_REVOKED': 'Sign in and scan again.',
    'CATALOG_AUTHORITY_CHANGED': 'Check account and folder access.',
    'SCAN_ITEMS_SKIPPED': 'Some files could not be read. Scan again.',
    'PROFILE_CHANGED': 'Profile changed. Scan stopped.',
    'CATALOG_NETWORK_INCOMPLETE': 'Folder listing incomplete. Try again.',
    'CATALOG_NETWORK_METADATA_REQUIRED': 'Check file sizes and dates.',
    'PAN_INCOMPLETE_PAGE': 'Folder listing incomplete. Try again.',
    'PAN_PAGE_EXPIRED': 'Folder changed. Scan again.',
    'SCAN_PAGE_CYCLE': 'Repeated entries. Scan again.',
    'SCAN_INCOMPLETE_PAGE': 'Folder listing incomplete. Try again.',
}


def _t(msg_id, zh_text, en_text):
    from .i18n import tr
    return tr(msg_id, zh_text, en_text)


def _lbl(state):
    from .i18n import is_english
    return (LABELS_EN if is_english() else LABELS).get(state, state)


def _prep_lbl(state):
    from .i18n import is_english
    return (PREPARATION_LABELS_EN if is_english() else PREPARATION_LABELS).get(state, state)


def _seg_lbl(kind):
    from .i18n import is_english
    return (SEGMENT_LABELS_EN if is_english() else SEGMENT_LABELS)[kind]


def _reason_lbl(reason):
    from .i18n import is_english
    return (SCAN_REASONS_EN if is_english() else SCAN_REASONS).get(reason, reason)
