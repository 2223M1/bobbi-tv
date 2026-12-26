"""Remote-friendly, local-only selection. The existing Host owns every preview and edit."""
from bobbi_core import catalog_review
from bobbi_core.catalog_query import opaque
from bobbi_core.typed_ref import KINDS as PATH_KINDS
from bobbi_platform import catalog_ui
from bobbi_platform.i18n import action_labels, tr

_COUNT = 20
_MAX = 100


def _t(zh, en):
    return tr(None, zh, en)


def _row(item):
    """Keep status and file evidence separate from the title in Kodi's detail layout."""
    import xbmcgui
    work = item.get('automatic') or item.get('mapping') or {}
    title = catalog_ui.plain_label(work.get('title') or '')
    name = catalog_ui.plain_label(item['file']['name'])
    evidence = catalog_ui._lbl(item['state'])
    if title:
        evidence += '  ·  ' + name
    if work.get('version'):
        evidence += '  ·  ' + catalog_ui.plain_label(work['version'])
    return xbmcgui.ListItem(label=title or name, label2=evidence, offscreen=True)


def _page(invoke, state, offset):
    """Keep a bounded UI page. A wire page may contain fewer than five long names."""
    rows = []
    while len(rows) < _COUNT:
        size = min(5, _COUNT - len(rows))
        page = invoke('catalog_items', state=state, offset=offset, limit=size)
        items, following = page['items'], page.get('next_offset')
        if (len(items) > size or following is not None and (
                not items or type(following) is not int or following != offset + len(items))):
            raise ValueError('CATALOG_PAGE_INVALID')
        rows.extend(items)
        if following is None:
            break
        offset = following
    if len({row['file']['id'] for row in rows}) != len(rows):
        raise ValueError('CATALOG_PAGE_CHANGED')
    return rows, following


def _choose(dialog, title, options, check, focus=None):
    # Remember the action, never an index that can change when options appear.
    labels = [label for _, label in options]
    position = next((i for i, (key, _) in enumerate(options) if key == focus), -1)
    check()
    n = dialog.select(title, labels, preselect=position) if position >= 0 else dialog.select(title, labels)
    check()
    return options[n][0] if type(n) is int and 0 <= n < len(options) else None


def _select(dialog, rows, selected, check):
    ids = [r['file']['id'] for r in rows]
    indices = dialog.multiselect(_t('选择文件 · 尚未修改', 'Select files · No changes yet'),
                                 [_row(r) for r in rows], useDetails=True,
                                 preselect=[n for n, key in enumerate(ids) if key in selected])
    check()
    if indices is None:
        return
    if (not isinstance(indices, list) or any(type(i) is not int or not 0 <= i < len(rows) for i in indices)
            or len(set(indices)) != len(indices)):
        raise ValueError('CATALOG_SELECTION_INVALID')
    if len(selected.keys() - set(ids)) + len(indices) > _MAX:
        dialog.ok(_t('本次最多选择 100 项', 'Select up to 100 files'), _t('原选择已保留。', 'Previous selection kept.'))
        return
    for key in ids:
        selected.pop(key, None)
    selected.update((ids[i], rows[i]) for i in sorted(indices))
    return True


def _matched(row):
    return row['state'] == 'auto_matched' and row.get('available') and row.get('automatic')


def _edit(dialog, expected, selected, context):
    binding, _ = context
    choices = []
    if all(map(_matched, selected)):
        choices.append(('confirm_match', _t('确认各自的自动匹配', 'Confirm each automatic match')))
    if len(selected) == 1:
        choices.append(('details', _t('单独核对 · 匹配作品或编辑分集', 'Review title or episodes')))
    if all(r.get('mapping') for r in selected):
        choices.append(('version', _t('统一版本备注', 'Set version notes')))
    choices.append(('ignore', _t('忽略所选文件', 'Ignore selected files')))
    if all(r.get('mapping') or r.get('automatic') for r in selected):
        choices.append(('unbind', _t('解除作品关联', 'Remove title links')))
    if all(r['revision'] > 0 for r in selected):
        choices.append(('undo', _t('逐个撤回上次修改', 'Undo the last edit for each file')))
    action = _choose(dialog, _t('核对 %d 项', 'Review %d files') % len(selected), choices, binding.require_current)
    if not action:
        return
    if action == 'details':
        from lib.clients.tmdb import catalog_candidates
        return catalog_ui.review_item(dialog, expected, selected[0], context=context,
                                      candidate_tools=catalog_candidates)
    note = None
    if action == 'version':
        note = dialog.input(_t('输入版本备注 · 最多 80 字', 'Version note · Up to 80 characters')).strip()
        binding.require_current()
        if not note:
            return
        try:
            note = catalog_review.text(note, 80)
        except ValueError:
            dialog.ok(_t('未修改备注', 'No changes'), _t('请使用 80 字以内的普通文字。', 'Use plain text up to 80 characters.'))
            return
    return _preview(dialog, expected, selected, context, action, note)


def _preview(dialog, expected, selected, context, action, note=None):
    binding, invoke = context
    entries = []
    for item in selected:
        file = item['file']
        value = None
        if action == 'confirm_match':
            value = dict(candidate_key=opaque(file['observation_key'], item['automatic']))
        elif action == 'version':
            value = dict(item['mapping'], version=note)
        cmd = dict(file_id=file['id'], expected_revision=item['revision'],
                   action='confirm' if action == 'version' else action, mapping=value)
        entries.append(dict(name=file['name'], command=cmd))
    return catalog_ui.review_entries(dialog, expected, entries, invoke=invoke,
                                     scope_check=binding.require_current, profile_root=binding.root())


def choose_scope(dialog, candidates, unavailable, check):
    check()
    if not candidates:
        from bobbi_platform.library_ui import open_library
        if dialog.yesno(_t('还没有可整理的来源', 'No libraries ready'),
                        _t('先添加或检查资料库来源，打开文件夹后选择扫描。现在打开资料库吗？',
                           'Add or check a library source, then choose Scan in the folder. Open Library?'),
                        *action_labels('打开资料库', 'Open Library')):
            check()
            open_library(dialog)
        return None
    title = _t('选择要整理的片库', 'Choose a library')
    if unavailable:
        title += _t(' · %d 个来源暂不可用', ' · %d unavailable') % len(unavailable)
    return _choose(dialog, title, [(pair, catalog_ui.plain_label(pair[0])) for pair in candidates], check)


def scan(dialog, expected, context, name=''):
    """Scan a registered folder only after validating the original source and profile."""
    if expected.get('reference_kind') not in PATH_KINDS:
        raise ValueError('CATALOG_SCOPE_INVALID')
    binding, invoke = context
    message = tr(91578, '只建立本机作品索引，不移动或修改原文件。',
                 'Index on this device only. Media files are not moved or changed.', addon_id='plugin.video.bobbi')
    if name and '://' not in name:
        message = catalog_ui.plain_label(name) + '\n' + message
    binding.require_current()
    if dialog.yesno(tr(91577, '扫描当前已登记来源？', 'Scan this registered source?',
                       addon_id='plugin.video.bobbi'), message, *action_labels('扫描', 'Scan')):
        binding.require_current()
        invoke('catalog_scan')
        catalog_ui._jobs(dialog, expected, context=context)
        return True
    return False


def _automatic(dialog, expected, context):
    binding, invoke = context
    rows, _ = _page(invoke, 'auto_matched', 0)
    binding.require_current()
    matched = [row for row in rows if _matched(row)]
    if not matched:
        dialog.ok(_t('没有可确认的自动匹配', 'No matches to confirm'),
                  _t('可以先扫描来源，或勾选文件单独核对。', 'Scan the source or select individual files to review.'))
        return
    # The same revision, observation, two previews and per-batch confirmations
    # are required as for a manually checked set. Never accept a hidden page.
    return _preview(dialog, expected, matched, context, 'confirm_match')


def run(dialog, expected, context, *, name=''):
    """A selection never crosses a source or survives a dialog session."""
    binding, invoke = context
    check = binding.require_current
    filters = [(None, _t('全部文件', 'All files'))]
    filters.extend((s, catalog_ui._lbl(s)) for s in catalog_review.STATES)
    selected, stack, state = {}, [0], None
    current = focus = None
    while True:
        check()
        if current != (state, stack[-1]):
            rows, more = _page(invoke, state, stack[-1])
            current = state, stack[-1]
        count = len(selected)
        options = []
        if count:
            options.append(('review', _t('处理已选的 %d 项', 'Review %d selected files') % count))
        if not count and state is None and len(stack) == 1:
            if rows:
                options.append(('automatic', _t('预览自动匹配 · 最多 %d 项', 'Preview automatic matches · Up to %d') % _COUNT))
            if expected.get('reference_kind') in PATH_KINDS:
                options.append(('scan', _t('扫描此来源', 'Scan this source')))
        if rows:
            options.append(('pick', _t('勾选文件 · 第 %d 页', 'Select files · Page %d') % len(stack)))
        if more is not None:
            options.append(('next', _t('下一页', 'Next page')))
        if len(stack) > 1:
            options.append(('back', _t('上一页', 'Previous page')))
        options.append(('filter', _t('筛选 · ', 'Filter · ') + dict(filters)[state]))
        if count:
            options.append(('clear', _t('清空选择', 'Clear selection')))
        options.extend((('sources', _t('来源与扫描', 'Sources and scans')),
                        ('jobs', _t('查看后台任务', 'Background tasks')),
                        ('receipts', _t('核对原提交回执', 'Check previous receipts'))))
        title = _t('批量整理 · 本页 %d 项', 'Organize · %d files on this page') % len(rows)
        op = _choose(dialog, title, options, check, focus)
        focus = None
        if op is None:
            return
        if op == 'pick':
            changed = _select(dialog, rows, selected, check)
            focus = 'review' if changed and selected else 'pick'
        elif op == 'scan':
            if scan(dialog, expected, context, name):
                current = None
            else:
                focus = 'scan'
        elif op in ('review', 'automatic'):
            result = (_automatic(dialog, expected, context) if op == 'automatic' else
                      _edit(dialog, expected, list(selected.values()), context))
            if result is not None:
                return result
        elif op == 'clear':
            selected.clear()
        elif op == 'filter':
            choice = _choose(dialog, _t('按整理状态筛选', 'Filter by status'),
                             list(enumerate(label for _, label in filters)), check)
            if choice is None:
                focus = 'filter'
            else:
                state, stack = filters[choice][0], [0]
        elif op == 'next':
            stack.append(more)
            focus = 'pick'
        elif op == 'back':
            stack.pop()
            focus = 'pick'
        elif op == 'sources':
            return catalog_ui.manage_sources(expected, dialog, context=context)
        elif op == 'jobs':
            return catalog_ui._jobs(dialog, expected, context=context)
        elif op == 'receipts':
            return catalog_ui.query_receipt(dialog, expected, context=context)
