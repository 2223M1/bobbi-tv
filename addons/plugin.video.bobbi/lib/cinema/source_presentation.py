"""Source-picker display fields, separate from search and playback identity."""
from urllib.parse import unquote
from bobbi_core.search_completion import provider_diagnostics, provider_failed

from lib.cinema.frontend_contract import chinese, clean_title, image_url, integer, text, translations


def window_fields(info, details=None, season_details=None):
    details, season_details = details or {}, season_details or {}
    mode = info.get('mode') or info.get('media_type')
    movie = mode in ('movie', 'movies')
    titles = translations(details, 'movie' if movie else 'tv')
    zh = titles['zh'] or chinese(info.get('bobbi_title_zh')) or chinese(clean_title(info.get('title')))
    en = titles['en'] or text(info.get('bobbi_title_en'))
    original = text(details.get('original_title') or details.get('original_name') or info.get('original_title'))
    work = zh or en or clean_title(info.get('title') or info.get('query')) or original
    result = dict(display_title=work, original_title=en or original,
                  season_episode='', display_subtitle='',
                  poster=image_url(details.get('poster_path') or info.get('poster'), 'w342'),
                  fanart=image_url(details.get('backdrop_path') or info.get('fanart'), 'w1280'))
    if movie:
        year = integer(text(details.get('release_date'))[:4]) or integer(info.get('year'))
        runtime = integer(details.get('runtime')) or integer(info.get('runtime'))
        result['display_subtitle'] = ' · '.join(v for v in (
            str(year) if year else '', '{}分钟'.format(runtime) if runtime else '') if v)
    elif mode in ('tv', 'tvshow', 'episode', 'anime'):
        tv = info.get('tv_data') if isinstance(info.get('tv_data'), dict) else {}
        season = integer(info.get('display_season', tv.get('season')))
        episode = integer(info.get('display_episode', tv.get('episode')))
        result['season_episode'] = ' · '.join(v for v in (
            '特别篇' if season == 0 else '第{}季'.format(season) if season is not None else '',
            '第{}集'.format(episode) if episode is not None else '') if v)
        # Lookup uses the original catalogue pair, not the production-season label.
        exact_episode = integer(tv.get('episode'))
        row = next((e for e in season_details.get('episodes', [])
                    if e.get('episode_number') == exact_episode), {})
        title = row.get('name') or tv.get('display_name_zh') or info.get('episode_title_zh') or tv.get('display_name') or tv.get('name') or info.get('episode_display_title')
        result['display_subtitle'] = unquote(text(title))
    return result


_SHARELIB_FAILURE_TEXT = {
    'auth': '授权检查未通过，请检查共享目录授权',
    'access': '服务拒绝访问，请检查目录权限',
    'rate': '服务限流，请稍后重试',
    'service': '服务暂不可用，请稍后重试',
    'response': '响应格式无法读取，可先选其他来源',
    'size': '响应超出处理上限，可先选其他来源',
    'network': '传输未完成，请检查连接后重试',
    'retry': '暂不能重试授权，请稍后重试',
}


def _bt_failure(key, row):
    if key.casefold().partition(':')[0] != 'jackett':
        return ''
    receipt = row.get('completion') or {}
    if row.get('state') == 'FAILED' and receipt.get('local_refused') is True:
        return '本机 BT 检索服务拒绝连接'
    planned = receipt.get('planned')
    if (row.get('state') == 'TIMEOUT' and type(planned) is int and planned > 0
            and receipt.get('timed_out') == planned):
        return 'BT 检索全部超时' if planned > 1 else 'BT 检索超时'
    return ''


def empty_search_failure(providers, retryable):
    failed = [(key, row) for key, row in providers.items() if provider_failed(row)]
    # A single service must not stand in for other failed providers.
    issue = _bt_failure(*failed[0]) if len(failed) == 1 else ''
    hint = '建议等 10 秒再选择“补查失败来源”' if issue else '选择“补查失败来源”重试'
    return issue or '来源查询未完成', hint if retryable else ''


def search_status(providers, has_results):
    """PARTIAL can mean a deliberate query budget, not a failed provider."""
    terminal = {'COMPLETE', 'PARTIAL', 'FAILED', 'TIMEOUT', 'CANCELLED'}
    pending = sum(row.get('state') not in terminal for row in providers.values())
    partial = sum(row.get('state') == 'PARTIAL' for row in providers.values())
    failures = sum(provider_failed(row) for row in providers.values())
    names = {'sharelib': '共享目录', 'qqdocs': '腾讯文档', 'jackett': 'BT 检索', 'animegarden': '动漫检索',
             '115-local-index': '我的 115 片库', 'prowlarr': 'Prowlarr', '漫迪 mdsub': '漫迪'}
    from bobbi_core.library_labels import PUBLIC_STATIONS
    notes = []
    for key, row in providers.items():
        if not provider_failed(row):
            continue
        name = names.get(key.casefold().split(':')[0], '其他来源')
        receipt = row.get('completion') or {}
        sites = [PUBLIC_STATIONS[s] for s in receipt.get('failed_stations', ()) if s in PUBLIC_STATIONS]
        if name == 'BT 检索' and sites:
            name += '（' + '、'.join(dict.fromkeys(sites)) + '）'
        issue = _bt_failure(key, row)
        if issue:
            note = issue
        elif receipt.get('stale') and row.get('count', 0):
            note = name + '更新失败，显示上次结果'
        elif row.get('state') == 'PARTIAL':
            note = name + ('部分超时' if receipt.get('timed_out') else '部分查询失败')
        else:
            note = name + ('查询超时' if row.get('state') == 'TIMEOUT' else '查询失败')
        issue = receipt.get('sharelib_issue')
        if name == '共享目录' and row.get('state') == 'FAILED' and isinstance(issue, str):
            specific = _SHARELIB_FAILURE_TEXT.get(issue)
            if specific:
                note = name + specific
        if has_results and not receipt.get('stale') and row.get('count', 0):
            note += '，已收到 {} 个候选'.format(row['count'])
        if note not in notes:
            notes.append(note)
    status = ('正在查询 {} 个来源'.format(pending) if pending else
              '部分来源未完成' if failures and has_results else '暂无片源 · 来源查询未完成' if failures
              else '查询完成' if has_results else '未找到匹配片源')
    detail = '；'.join(notes)
    diagnostic = detail if has_results else ''
    if not failures and partial:
        diagnostic = '{} 个来源仅返回部分结果'.format(partial)
    return status, (detail if not has_results else ''), diagnostic


def source_status(source):
    """Only actual share failures and service receipts belong on a card."""
    failure = {'share_revoked': '分享已失效', 'identity_changed': '文件已变化'}.get(getattr(source, 'shareFailure', ''))
    if failure:
        return failure
    # These services include unfinished jobs in their cloud list. The legacy
    # isCached flag also controls selection, so it can't prove readiness here.
    if source.isCached and source.type == 'Debrid':
        if source.debridType not in ('RealDebrid', 'AllDebrid'):
            return '已缓存'
        receipt = getattr(source, 'debridListState', '')
        if receipt:
            return {'ready': '已缓存', 'queued': '排队中', 'downloading': '下载中',
                    'failed': '任务失败', 'listed': '已添加'}.get(receipt, '')
    if source.addedToDebrid and source.debridType:
        return '已提交'
    return ''


def source_site_label(label, source_type, filter_option=False):
    """Project user-facing labels without changing provider identities.

    Cards already say BT种子. Filters still need a selectable label; neither
    projection changes the source's indexer, provider, aliases or identity.
    """
    key = text(label).casefold()
    if source_type == 'Direct' and key in {'sharelib', 'sharelib · 115分享', '自选源库 · 115分享'}:
        return '115 资源目录'
    if key == 'animegarden':
        return '动漫检索'
    if key == 'jacktook':
        return '影院来源'
    if key == 'torrserver':
        return '本机 BT 后台'
    if source_type == 'Torrent' and key == 'jackett':
        return 'BT种子' if filter_option else ''
    return label
