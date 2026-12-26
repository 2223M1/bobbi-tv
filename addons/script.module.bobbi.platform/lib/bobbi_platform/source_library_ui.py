"""The existing cinema dialogs own URL entry and cancellable connection checks."""
from threading import Event, Thread
import re
import time
from urllib.parse import urlsplit
from .i18n import is_english, tr


def message(error):
    code = getattr(error, 'code', '')
    # Stable classification only; never URL, response body, token or exception text.
    try:
        import xbmc
        safe = code if isinstance(code, str) and re.fullmatch('[A-Za-z0-9_]{1,80}', code) else type(error).__name__
        xbmc.log('[bobbi] source-library ' + safe, xbmc.LOGWARNING)
    except (ImportError, AttributeError):
        pass
    en = is_english()
    if code == 'SOURCE_URL':
        return ('Enter an HTTPS source-library API URL or JSON catalog URL without embedded credentials.'
                if en else '请填写 HTTPS 源库接口地址，或片库 JSON 网址，不要带账号密码。')
    if code in ('SOURCE_FORMAT', 'RESPONSE_SCHEMA', 'API_REJECTED', 'HTTP_404',
                'INVALID_DOCUMENT', 'REDIRECT'):
        return ('Unsupported source-library URL. Enter a supported source-library API URL or a bobbi-library-v1 JSON URL.'
                if en else '此地址不是支持的源库。请填写源库接口地址或 bobbi-library-v1 片库 JSON 网址。')
    if code in ('HTTP_401', 'HTTP_403', 'AUTH_REAUTHORIZE'):
        return ('The source library refused access. Confirm your permissions with the provider.'
                if en else '源库拒绝了连接，请向提供者确认访问权限。')
    if code in ('HTTP_429', 'AUTH_RETRY_LATER'):
        return ('Too many requests; please try again later. Existing source is kept.'
                if en else '请求太频繁，请稍后重试。原来源保留。')
    if code in ('RESPONSE_LIMIT', 'CATALOG_TOO_LARGE'):
        return ('Catalog is too large. Each direct-link catalog supports up to 2 MB and 2000 items.'
                if en else '片库过大。直链片库每份最多 2 MB、2000 个条目。')
    if code == 'CRYPTO_UNAVAILABLE':
        return ('Required connection component is missing. Repair using the full release package and retry.'
                if en else '缺少连接组件，请用完整安装包修复后重试。')
    return ('Cannot connect right now. Check the URL and network, then retry. Existing source is kept.'
            if en else '暂时连不上，请检查网址和网络后重试。原来源保留。')


def operation(action, *, heading=None, message_text=None, timeout=18):
    import xbmc
    import xbmcgui
    from bobbi_core.source_library import SourceLibraryError
    stopped, done, result = Event(), Event(), {}
    deadline = time.monotonic() + timeout
    def work():
        try:
            result['value'] = action(deadline, stopped.is_set)
        except Exception as error:
            result['error'] = error
        finally:
            done.set()
    progress = xbmcgui.DialogProgress()
    progress.create(
        heading or tr(32092, '连接源库', 'Connect Source Library'),
        message_text or tr(None, '正在读取，可以取消。', 'Reading; press Back to cancel.'),
    )
    monitor = xbmc.Monitor()
    worker = Thread(target=work, name='bobbi-source-check', daemon=True)
    worker.start()
    try:
        while not done.wait(.1):
            if progress.iscanceled() or monitor.abortRequested():
                return None
            if time.monotonic() >= deadline:
                raise SourceLibraryError('DEADLINE')
        if progress.iscanceled() or monitor.abortRequested():
            return None
        if 'error' in result:
            raise result['error']
        return result.get('value')
    finally:
        stopped.set()
        progress.close()


def add(dialog, store, previous=None, *, source_store=None, address=''):
    from bobbi_core import source_library as source
    from .source_libraries import capture
    source_store = source_store or (previous.owner if previous is not None else capture())
    starting = source_store.current()
    value = address or dialog.input(
        tr(32093, '源库接口或片库 JSON 网址', 'Source Library API or JSON URL'),
        defaultt=previous.endpoint if previous else '',
    )
    if not value:
        return False
    try:
        url = source.normalize(value, document=True)
        # Root URLs are catalogue APIs. A document path is fetched as bounded
        # JSON, never guessed as HTML, a script, or an executable repository.
        if urlsplit(url).path:
            imported = operation(lambda deadline, cancelled: source.read_document(
                url, deadline, source_store.cancelled(cancelled)))
            if imported is None:
                return False
            source_store.require_current()
            store.save(imported)
            dialog.ok(
                tr(None, '片库已导入', 'Catalog Imported'),
                (tr(None, '共 %d 个视频，可到“资料库”打开。', '%d videos imported; open them in "Library".')
                 % len(imported.items)),
            )
        else:
            endpoint = operation(lambda deadline, cancelled: source_store.check(url, deadline, cancelled))
            if endpoint is None:
                return False
            source_store.require_current()
            if source_store.current() != starting:
                dialog.ok(
                    tr(None, '来源已变化', 'Source Changed'),
                    tr(None, '请重新打开源库设置后再试。', 'Reopen Source Library settings and try again.'),
                )
                return False
            source_store.save(endpoint)
            dialog.ok(
                tr(None, '源库已连接', 'Source Library Connected'),
                tr(None, '现在会一起搜索这套片源。共享目录将在空闲时加载。',
                   'Searches will now include this source library. Shared catalogs load when idle.'),
            )
        return True
    except Exception as error:
        dialog.ok(tr(None, '未能添加源库', 'Could Not Add Source Library'), message(error))
        return False


def browse_titles(dialog, source, row):
    from urllib.parse import urlencode
    from bobbi_core.library_directory import library_titles
    page = 0
    while source.owner.current() == source:
        result = library_titles(source, row['key'], page)
        if not result or (not result[0] and not page):
            dialog.ok(row['name'], tr(None, '本机尚未索引这个库的影片。', 'There are no locally indexed titles for this library yet.'))
            return False
        titles, more = result
        labels = []
        for item in titles:
            title = item['title'] or ('TMDb %d' % item['id'])
            kind = tr(None, '电影', 'Movie') if item['kind'] == 'movie' else tr(None, '剧集', 'Series')
            labels.append(tr(None, '%s · %s · %d 个文件', '%s · %s · %d files') % (title, kind, item['files']))
        controls = ([tr(None, '上一页', 'Previous page')] if page else []) + ([tr(None, '下一页', 'Next page')] if more else [])
        idx = dialog.select(row['name'], labels + controls)
        if idx < 0 or idx >= len(labels)+len(controls) or source.owner.current() != source:
            return False
        if idx >= len(titles):
            page += -1 if page and idx == len(labels) else 1
            continue
        # Recheck visibility after the modal; hand off a media identity, never a share locator.
        current = library_titles(source, row['key'], page)
        item = titles[idx]
        if not current or item not in current[0]:
            continue
        import xbmc
        movie = item['kind'] == 'movie'
        url = 'plugin://plugin.video.bobbi/?' + urlencode(dict(action='show_tmdb_item',
            id=item['id'], title=item['title'], mode='movies' if movie else 'tv', media_type=item['kind']))
        xbmc.executebuiltin(('RunPlugin(%s)' if movie else 'ActivateWindow(Videos,"%s",return)') % url)
        return True
    return False


def browse_public(dialog, source):
    from bobbi_core.library_directory import catalog_rows, set_alias
    import sqlite3
    title = tr(None, '公开源库目录', 'Public Source Libraries')
    while source.owner.current() == source:
        rows = catalog_rows(source)
        if not rows:
            dialog.ok(title, tr(None, '当前还没有可浏览的公开库缓存。', 'There are no cached public libraries to browse yet.'))
            return
        def info(row):
            parts = [row['name']]
            if row.get('alias'):
                parts.append(tr(None, '本机别名', 'Local name'))
            if 'shareType' in row:
                parts.append(tr(None, '持续更新', 'Subscription') if row['shareType'] == 2 else tr(None, '快照', 'Snapshot'))
            if 'itemCount' in row:
                parts.append(tr(None, '库内 %d 部', '%d titles in library') % row['itemCount'])
            return ' · '.join(parts)
        idx = dialog.select(title, [info(r) for r in rows])
        if not 0 <= idx < len(rows) or source.owner.current() != source:
            return
        row = rows[idx]
        details = [info(row)]
        if row['public_name']:
            details.append(tr(None, '公开名：', 'Public name: ') + row['public_name'])
        if row.get('creatorName'):
            details.append(tr(None, '发布者：', 'Published by: ') + row['creatorName'])
        choices = [tr(None, '查看库资料', 'Library details'), tr(None, '设置本机别名', 'Set local name')]
        browse_idx = len(choices) + int(bool(row['alias']))
        if row['alias']:
            choices.append(tr(None, '恢复原名', 'Remove local name'))
        choices.append(tr(None, '浏览已索引影片', 'Browse indexed titles'))
        action = dialog.select(row['name'], choices)
        if action == browse_idx:
            if browse_titles(dialog, source, row):
                return
            continue
        if action == 0:
            dialog.textviewer(title, '\n'.join(details))
        elif action in (1, 2):
            name = dialog.input(choices[1], defaultt=row['alias'] or row['public_name']) if action == 1 else None
            if action == 1 and not name:
                continue
            try:
                ok = set_alias(source, row['key'], name)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                ok = False
            if not ok:
                dialog.ok(title, tr(None, '名称未保存。请检查来源和名称后重试。', 'Name was not saved. Check the source and name and try again.'))


def manage(dialog, store, source):
    source_store = source.owner
    choice = dialog.select(source.name, [
        tr(None, '检查连接', 'Check Connection'),
        tr(None, '更换网址', 'Change URL'),
        tr(None, '移除来源', 'Remove Source'),
        tr(None, '浏览公开源库与别名', 'Browse public libraries and local names'),
    ])
    if choice == 0:
        try:
            if operation(lambda deadline, cancelled: source_store.check(source.endpoint, deadline, cancelled)):
                dialog.ok(
                    tr(None, '连接正常', 'Connection OK'),
                    tr(None, '搜索影片时会一起查找这套片源。', 'This source library will be queried when searching for titles.'),
                )
        except Exception as error:
            dialog.ok(tr(None, '未能连接源库', 'Could Not Connect Source Library'), message(error))
    elif choice == 1:
        return add(dialog, store, source)
    elif choice == 2 and dialog.yesno(
        tr(None, '移除来源？', 'Remove Source?'),
        tr(None, '此后不再连接这套源库。网盘账号和媒体文件保留。',
           'Stops connecting to this source library. Cloud accounts and media files are kept.'),
    ):
        if source_store.current() != source:
            return False
        source_store.remove()
        return True
    elif choice == 3:
        browse_public(dialog, source)
    return False
