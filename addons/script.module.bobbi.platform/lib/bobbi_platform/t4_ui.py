"""TVBox import and native Kodi directory navigation with persistent opaque tokens."""
from html import unescape
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from bobbi_core import t4
from bobbi_core.library_contract import LibraryError, MAX_CATALOG_BYTES, _text
from bobbi_core.playback_request import SelectionChanged
from .i18n import is_english, tr
from .source_media_http import localized_message
from .t4_http import SubscriptionRedirect, _opaque, read, selection, selection_with_play_token, selection_with_token
from .t4_tokens import T4TokenStore

BASE_ROUTE = 'plugin://plugin.video.bobbi.library/?'
DETAIL_PAGE_SIZE = 200


def _route(**params):
    return BASE_ROUTE + urlencode(params)


def _clean_label(value, limit=240, fallback=''):
    if not isinstance(value, str):
        return fallback
    return (
        ''.join(c if ord(c) >= 32 else ' ' for c in value[:limit])
        .strip()
        .replace('[', '［')
        .replace(']', '］')
        or fallback
    )


def _media_cards(plugin, handle):
    setter = getattr(plugin, 'setProperty', None)
    if handle >= 0 and callable(setter):
        setter(handle, 'Bobbi.MediaCards', 'true')


def _search_properties(plugin, handle, source, generation, site, term):
    """Only opaque IDs go into the skin's edit command. The labels are for display."""
    setter = getattr(plugin, 'setProperty', None)
    if (handle < 0 or not callable(setter) or not re.fullmatch('[0-9a-f]{32}', source.id)
            or not re.fullmatch('[0-9a-f]{64}', generation) or not re.fullmatch('all|[0-9]{1,3}', site)):
        return
    scope = source.name if site == 'all' else source.metadata['sites'][int(site)]['name']
    setter(handle, 'Bobbi.SearchTerm', _clean_label(term, 120))
    setter(handle, 'Bobbi.SearchScope', _clean_label(scope, 120))
    setter(handle, 'Bobbi.SearchSource', source.id)
    setter(handle, 'Bobbi.SearchRev', generation)
    setter(handle, 'Bobbi.SearchSite', site)


def _show_text(value, limit):
    """Provider descriptions may contain markup and embedded resource URLs."""
    if not isinstance(value, str):
        return ''
    text = unescape(value[:4096])
    text = re.sub(r'(?is)<(script|style)\b[^>]*>.*?(?:</\1\s*>|\Z)', ' ', text)
    text = re.sub(r'(?i)<[^>]*>|\[/?(?:CR|B|I|COLOR(?: [^]]*)?)\]', ' ', text)
    text = re.sub(r'(?i)\b[a-z][a-z0-9+.-]*://\S+', '', text)
    return _clean_label(' '.join(text.split()), limit)


def _show_properties(plugin, handle, site, detail, title, plot):
    setter = getattr(plugin, 'setProperty', None)
    if handle < 0 or not callable(setter):
        return
    facts = [_show_text(detail.get(k), 120) for k in ('year', 'type_name', 'remarks')]
    poster = t4.image_url(detail.get('poster'))
    art = t4.image_url(detail.get('landscape')) or poster
    setter(handle, 'Bobbi.ShowTitle', title)
    setter(handle, 'Bobbi.ShowSummary', plot)
    setter(handle, 'Bobbi.ShowSource', _show_text(site['name'], 120))
    setter(handle, 'Bobbi.ShowFacts', ' · '.join(v for v in facts if v))
    setter(handle, 'Bobbi.ShowArt', art)
    setter(handle, 'Bobbi.ShowPoster', poster)


def _current_search(folder, source_id, generation, site):
    """Read the existing term only from the matching concrete result directory."""
    if (not isinstance(folder, str) or not folder.startswith(BASE_ROUTE) or len(folder) > 8192
            or '#' in folder or re.search(r'%(?![0-9A-Fa-f]{2})', folder)):
        return ''
    try:
        pairs = parse_qsl(folder[len(BASE_ROUTE):], keep_blank_values=True, strict_parsing=True,
                          max_num_fields=6, errors='strict')
        values = dict(pairs)
        if len(values) != len(pairs):
            return ''
        if 'pg' in values and site != 'all':
            _positive_int(values.pop('pg'), 10000)
        term = _text(values.pop('q', ''), 120).strip()
        if values == dict(action='t4_search', source=source_id, rev=generation, site=site):
            return term
    except ValueError:
        pass
    return ''


def _folder_art(entry, row, api):
    thumb = t4.image_url(row.get('thumb'), api) or t4.image_url(row.get('type_pic'), api)
    if thumb:
        entry[1].setArt({'thumb': thumb})


def _episode_mark(label):
    # Episode order may differ from its number (specials, reverse-sorted or
    # partial seasons). A positional index must never become an episode label.
    match = re.match(r'(?i)^(?:(?:第\s*)?(\d{1,4})\s*[集话期]|(?:S\d+)?E(?:P(?:ISODE)?)?\s*(\d{1,4})'
                     r'(?=\s|[·:：-]|$)|(\d{1,3})$)', label.strip())
    return match.group(match.lastindex).zfill(2) if match else ''


def _pick(dialog, title, entries):
    if not entries:
        return None
    i = dialog.select(title, [label for label, value in entries])
    return entries[i][1] if 0 <= i < len(entries) else None


def export_probed_lives_playlist(raw_config: bytes, export_dir, *, index: int = 0, fetch_fn=None) -> dict:
    """Format-probed standalone M3U8 export for TVBox lives entries; NEVER touches PVR settings (R19-09, R19-10)."""
    import hashlib
    from pathlib import Path
    import time

    doc = t4.document(raw_config, config=True)
    lives = doc.get('lives')
    if not isinstance(lives, list) or not (0 <= index < len(lives)) or not isinstance(lives[index], dict):
        raise LibraryError('INVALID_DOCUMENT')
    entry = lives[index]
    raw_url = str(entry.get('url') or '').strip()
    checked_url = t4.endpoint(raw_url)
    end = time.monotonic() + 8.0
    raw_body = (fetch_fn(checked_url) if fetch_fn is not None else read(checked_url, end, lambda: False))
    if not isinstance(raw_body, (bytes, bytearray)) or not (1 <= len(raw_body) <= 512 * 1024):
        raise LibraryError('T4_LIMIT')
    try:
        text_body = bytes(raw_body).decode('utf-8-sig')
    except UnicodeError:
        raise LibraryError('INVALID_DOCUMENT') from None
    stripped = text_body.lstrip()
    if not stripped or stripped.startswith(('<', '{', '[')):
        raise LibraryError('INVALID_DOCUMENT')

    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    m3u_lines = ['#EXTM3U']
    channel_count = 0
    if lines[0].upper().startswith('#EXTM3U'):
        for ln in lines[1:]:
            if ln.upper().startswith('#EXTINF:'):
                m3u_lines.append(ln)
            elif ln.startswith(('http://', 'https://')) and ' ' not in ln:
                m3u_lines.append(ln)
                channel_count += 1
    else:
        current_group = 'Live' if is_english() else '直播'
        for ln in lines:
            if ln.endswith(',#genre#'):
                current_group = _clean_label(ln[:-8], 60, 'Live' if is_english() else '直播')
                continue
            cname, sep, curl = ln.partition(',')
            curl = curl.strip()
            if sep and cname.strip() and curl.startswith(('http://', 'https://')) and ' ' not in curl:
                safe_name = _clean_label(cname, 120, 'Channel' if is_english() else '频道')
                m3u_lines.append(f'#EXTINF:-1 group-title="{current_group}",{safe_name}')
                m3u_lines.append(curl)
                channel_count += 1

    if channel_count == 0:
        raise LibraryError('INVALID_DOCUMENT')

    out_dir = Path(export_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(checked_url.encode('utf-8')).hexdigest()[:8]
    out_path = out_dir / f'bobbi-lives-{digest}.m3u8'
    out_path.write_text('\n'.join(m3u_lines) + '\n', encoding='utf-8')
    return {
        'path': str(out_path),
        'channel_count': channel_count,
        'name': str(entry.get('name') or f'live_{index + 1}')[:80],
    }


def offer_lives_export(dialog, raw_bytes: bytes, diag: dict, export_dir, *, operation_fn=None) -> dict | None:
    """User-reachable import preview action for TVBox lives playlist export (SRC-GAP-02)."""
    en = is_english()
    lives_subs = diag.get('lives_subscriptions') or []
    lives_cnt = (diag.get('counts') or {}).get('lives', 0)
    if lives_cnt <= 0 or not lives_subs:
        return None
    if not dialog.yesno(
        'Export Live Playlist?' if en else '导出直播订阅列表？',
        (f'Detected {lives_cnt} live subscription entries (entry count, not channel count). Probe format and export a standalone M3U8 file without modifying PVR settings?'
         if en else
         f'检测到 {lives_cnt} 个直播入口（仅代表入口数，非频道数）。是否探测格式并导出独立 M3U8 文件（不自动修改 PVR 设置）？'),
    ):
        return None
    idx = lives_subs[0].get('index', 0)
    if len(lives_subs) > 1:
        picked = _pick(
            dialog,
            'Select Live Entry to Export' if en else '选择要导出的直播入口',
            [(_clean_label(s.get('name'), 80, f'Live {i + 1}' if en else f'直播 {i + 1}'), i) for i, s in enumerate(lives_subs)],
        )
        if picked is None:
            return None
        idx = lives_subs[picked].get('index', picked)
    if operation_fn is not None:
        exported = operation_fn(
            lambda end, stop: export_probed_lives_playlist(
                raw_bytes,
                export_dir,
                index=idx,
                fetch_fn=lambda u: read(u, end, stop),
            )
        )
    else:
        exported = export_probed_lives_playlist(raw_bytes, export_dir, index=idx)
    if exported:
        dialog.ok(
            'Live Playlist Exported' if en else '直播列表已导出',
            (f"Probed {exported['channel_count']} channel entries and saved to:\n{exported['path']}"
             if en else
             f"已探测到 {exported['channel_count']} 个频道条目，已保存至：\n{exported['path']}"),
        )
    return exported


def classify_t4_url_input(raw_location: str) -> str:
    """Validate URL input while explicitly distinguishing unreachable phone-local paths (R19-02)."""
    if not isinstance(raw_location, str) or not raw_location.strip():
        raise LibraryError('T4_URL')
    trimmed = raw_location.strip()
    lower = trimmed.lower()
    if (
        lower.startswith(('content://', 'file://', 'intent://', 'android.resource://'))
        or lower.startswith(('/storage/', '/sdcard/', '/mnt/user/', '/data/user/', '/data/data/', '/var/mobile/'))
        or re.match(r'^[a-zA-Z]:[/\\]', trimmed)
        or trimmed.startswith('/')
    ):
        raise LibraryError('T4_PHONE_LOCAL_PATH')
    return t4.endpoint(trimmed)


def _subscription_address(dialog, value, *, phone=False):
    if not re.match(r'^https?://', value.strip(), re.I):
        return classify_t4_url_input(value)
    url, upgrade = t4.subscription_url(value.strip())
    if phone or upgrade:
        u = urlsplit(url)
        title = (tr(None, '改用 HTTPS 读取订阅？', 'Try this subscription over HTTPS?') if upgrade
                 else tr(None, '读取手机发送的订阅？', 'Read the subscription from your phone?'))
        body = u.scheme + '://' + u.netloc + '\n' + tr(
            None, '只读取配置，核对后再保存。', 'Read the configuration now. Review before saving.')
        if not dialog.yesno(title, body):
            return None
    return url


def _address_key(url):
    u = urlsplit(url)
    return u.scheme, u.hostname, u.port or (443 if u.scheme == 'https' else 80), u.path or '/', u.query


def _read_subscription(dialog, url):
    from .source_library_ui import operation
    visited = set()
    while True:
        visited.add(_address_key(url))
        try:
            raw = operation(lambda end, stop: read(url, end, stop))
            return raw, url
        except SubscriptionRedirect as redirect:
            if _address_key(redirect.target) in visited or len(visited) >= 3:
                raise LibraryError('T4_REDIRECT') from None
            if not dialog.yesno(tr(None, '继续读取同一网站的订阅？', 'Follow this subscription redirect?'),
                                'https://' + urlsplit(url).netloc):
                return None, url
            url = redirect.target


def _import_error(dialog, diag):
    message = localized_message(diag.get('error_code')) or localized_message('T4_CONFIG')
    if diag.get('error_code') == 'INVALID_DOCUMENT':
        message = tr(None, '未读到 TVBox 配置。请复制单条订阅的完整网址，或选择配置文件。',
                     'No TVBox configuration found. Copy one full subscription URL or choose a config file.')
    dialog.ok(tr(None, '未导入 TVBox 站点', 'No TVBox Sites Imported'), message)


def saved_services(store):
    """Reuse reviewed services from this profile only. Do not keep a second credential store."""
    services = {}
    for source in store.sources():
        if source.kind != 't4':
            continue
        for site in source.metadata['sites']:
            url = site['api']
            if site.get('protocol') == 'spider':
                if '/api/spider/' not in url:
                    continue
                url = url.rsplit('/api/spider/', 1)[0] + '/api/sites'
            elif site.get('protocol') != 't3bridge':
                continue
            services.setdefault(url, urlsplit(url).netloc)
    return [(tr(None, '使用已保存的服务', 'Use saved service') + f' · {n} · {host}', url)
            for n, (url, host) in enumerate(services.items(), 1)]


def prepare_import(dialog, raw_bytes, location, diag, *, addresses=None, subscription='', services=None):
    """Only an explicitly selected T3 service is contacted during preview."""
    from .source_library_ui import operation
    if not diag.get('ok'):
        _import_error(dialog, diag)
        return None
    options = {}

    def wrong_service():
        dialog.ok(tr(None, '需要 T3 服务地址', 'T3 service URL needed'),
                  tr(None, '这是 TVBox 订阅网址。请填写已运行并配置了这些站点的 T3 服务地址。',
                     'This is a subscription URL. Enter the URL of a running T3 service with these sites.'))

    def add_address(kind, prompt, *, suggestion='', saved=''):
        nonlocal location, diag
        answer = saved or (addresses or {}).get(kind)
        if not answer:
            answer = dialog.input(prompt, defaultt=suggestion) if suggestion else dialog.input(prompt)
        if not answer or not answer.strip():
            return
        updated = dict(options)
        base = location
        try:
            # A remote keyboard often supplies a bare LAN IPv4 address and port.
            # The normal endpoint policy still decides whether HTTP is allowed.
            if kind != 'base' and re.match(r'^\d{1,3}(?:\.\d{1,3}){3}(?:[:/]|$)', answer.strip()):
                answer = 'http://' + answer.strip()
            if kind == 'bridge_url' and answer.strip().lower().startswith(('http://', 'https://')):
                candidate, _ = t4.subscription_url(answer.strip())
                if any(_address_key(candidate) == _address_key(url) for url in (location, subscription) if url):
                    return wrong_service()
            address = classify_t4_url_input(answer)
            if kind == 'bridge_url' and (addresses or {}).get(kind):
                u = urlsplit(address)
                body = u.scheme + '://' + u.netloc + '\n' + tr(
                    None, '现在只读取站点列表。\n搜索时会发送站点标识和搜索词。',
                    'Read the site list now.\nSearches send site IDs and search terms.')
                if not dialog.yesno(tr(None, '读取手机指定的 T3 服务？', 'Read the T3 service from your phone?'), body):
                    return
            if kind == 'base':
                base = address
            else:
                updated[kind] = address
            if kind == 'bridge_url':
                try:
                    registered = operation(lambda end, stop: t4.bridge_keys(address, lambda url: read(url, end, stop)))
                except (ValueError, OSError, RuntimeError) as exc:
                    if getattr(exc, 'code', None) == 'T4_BRIDGE_SUBSCRIPTION':
                        return wrong_service()
                    dialog.ok(tr(None, '无法读取 T3 服务', 'Cannot read the T3 service'),
                              tr(None, '请检查服务地址和连接。仍可导入其他站点。',
                                 'Check the service address and connection. You can still import other sites.'))
                    return
                if registered is None:
                    return
                updated['bridge_keys'] = registered
            checked = t4.diagnose_config(raw_bytes, base, **updated)
            if not checked.get('ok'):
                raise LibraryError(checked.get('error_code'))
            if kind == 'bridge_url' and not any(s['protocol'] in ('t3bridge', 'spider') for s in checked['importable_sites']):
                dialog.ok(tr(None, '没有匹配的站点', 'No matching sites'),
                          tr(None, '请确认 T3 服务已安装同一份订阅。', 'Check that the T3 service has the same subscription.'))
                return
            if kind == 'alist_url' and not any(s['protocol'] == 'alist' for s in checked['importable_sites']):
                raise LibraryError('T4_URL')
        except LibraryError as exc:
            dialog.ok(tr(None, '未使用这个地址', 'Address Not Used'),
                      localized_message(exc.code) or localized_message('T4_URL'))
            return
        location, diag = base, checked
        options.update(updated)

    if not location and diag.get('missing_base_count'):
        add_address('base', tr(None, '%d 个站点使用相对地址。输入原配置的完整网址，留空跳过',
                               '%d relative sites · Enter the original config URL or leave blank') % diag['missing_base_count'])
    if diag.get('collection_count'):
        options = [(_clean_label(name) + ' · ' + urlsplit(url).netloc, url)
                   for name, url in t4.collection(raw_bytes, location)]
        chosen = _pick(dialog, tr(None, '选择要读取的订阅', 'Choose one subscription to open'), options)
        if not chosen:
            return None
        child, effective = _read_subscription(dialog, chosen)
        if child is None:
            return None
        checked = t4.diagnose_config(child, effective)
        if checked.get('collection_count'):
            _import_error(dialog, {'error_code': 'T4_CONFIG'})
            return None
        return prepare_import(dialog, child, effective, checked, addresses=addresses, subscription=chosen,
                              services=services)
    if diag.get('alist_needs_server'):
        hint = '' if (addresses or {}).get('alist_url') else t4.preview(raw_bytes, location).alist_https_hint
        prompt = (tr(None, 'AList / OpenList · %d 个目录。仅在信任且支持 HTTPS 时确认，可改内网 IP 或留空跳过',
                     'AList / OpenList · %d folders. Confirm only if trusted and HTTPS works, edit or clear to skip.')
                  if hint else tr(None, '为 %d 个无法直连的目录填写 AList / OpenList 地址（内网 IP 或 HTTPS，留空跳过）',
                                  'AList / OpenList URL for %d unreachable folders (LAN IP or HTTPS, optional)'))
        add_address('alist_url', prompt % diag['alist_needs_server'], suggestion=hint)
    if diag.get('pending_spiders'):
        from .local_spider import installed_sites
        local = installed_sites()
        if any(s['key'] in local for s in diag['pending_spiders']):
            options['local'] = local
            diag = t4.diagnose_config(raw_bytes, location, **options)
    pending = len(diag.get('pending_spiders') or ())
    if pending:
        ready = len(diag.get('importable_sites') or ())
        known = services() if services and not (addresses or {}).get('bridge_url') else []
        action = _pick(
            dialog,
            (tr(None, '%d 个站点需要 T3 服务', 'Sites needing a T3 service · %d') if ready else
             tr(None, '已读到 %d 个 T3 站点，需配套服务', 'Found %d T3 sites · Service required')) % pending,
            [
                (tr(None, '仅导入可直接使用的 %d 个站点', 'Import the %d ready sites only') % ready
                 if ready else tr(None, '为什么不能直接导入？', 'Why do these sites need a service?'), 'skip'),
                (tr(None, '连接已运行的 T3 服务', 'Connect an existing T3 service'), 'connect'),
                *known,
            ],
        )
        if not action:
            return None
        if action == 'skip' and not ready:
            dialog.ok(tr(None, '订阅已读取', 'Subscription read'),
                      tr(None, '没有可用的直连站点。Bobbi 不执行订阅中的 Android 插件或脚本。请连接支持这些站点的 T3 服务，或换用含直连站点的配置。',
                         'No direct sites are available. Bobbi does not run Android plugins or scripts from subscriptions. Connect a matching T3 service or choose a configuration with direct sites.'))
            return None
        if action != 'skip' and ((addresses or {}).get('bridge_url') or dialog.yesno(
            tr(None, '连接 T3 服务？', 'Connect to a T3 service?'),
            tr(None, '电视会读取服务的站点列表。\n浏览和搜索时会发送站点标识和搜索词。\n订阅文件留在电视上。',
               'Read the list of sites from this service.\nIt receives site IDs and search terms.\nThe subscription file stays on the TV.'),
        )):
            add_address('bridge_url', tr(None, 'T3 服务地址（支持 /api/sites，请勿填订阅网址）',
                                         'T3 service URL (supports /api/sites)'),
                        saved='' if action == 'connect' else action)
        if not diag.get('can_save'):
            return None
    if not diag.get('can_save'):
        _import_error(dialog, diag)
        return None
    return t4.preview(raw_bytes, location, **options), subscription or location, diag, raw_bytes


def import_snapshot(store, location, parsed=None):
    if location or parsed:
        existing = next((s for s in store.sources() if s.kind == 't4' and s.location == location
                         and (location or s.metadata['sites'] == parsed.sites)), None)
        if existing:
            return store.source_snapshot(existing.id)
    return None, None


def confirm_import(dialog, parsed, diag, previous=None):
    """Only validated origins and counts belong in the TV authorization dialog."""
    try:
        from xbmc import Monitor
        aborted = Monitor().abortRequested
    except (ImportError, AttributeError):
        aborted = lambda: False
    protocols = [site.get('protocol', 't4') for site in parsed.sites]
    labels = (
        ('T4', ('t4',)), ('AList', ('alist',)),
        (tr(None, '采集站', 'CMS'), ('cms0', 'cms1')), ('App', ('app',)), ('XBPQ', ('xbpq',)),
        (tr(None, 'T3 服务', 'T3 service'), ('t3bridge', 'spider')),
        (tr(None, '本机扩展', 'Installed extension'), ('localspider',)),
    )
    summary = ' · '.join('%s × %d' % (label, count) for label, keys in labels
                         if (count := sum(protocols.count(key) for key in keys)))
    lines = [summary]
    pending = len(diag.get('pending_spiders') or ())
    if pending:
        lines.append(tr(None, '另有 %d 个站点需要 T3 服务，暂不导入。', '%d other sites need a T3 service and will be skipped.') % pending)
    skipped = parsed.invalid + parsed.unsupported + parsed.unsupported_headers - pending
    if skipped > 0:
        lines.append(tr(None, '跳过 %d 个不兼容的站点。', 'Skipping %d incompatible sites.') % skipped)
    removed = set()
    if previous:
        removed = {s['key'] for s in previous.metadata['sites']} - {s['key'] for s in parsed.sites}
        if removed:
            lines.append(tr(None, '更新后将移除原有的 %d 个站点。', 'Updating will remove %d existing sites.') % len(removed))
    if 't3bridge' in protocols or 'spider' in protocols:
        lines.append(tr(None, 'T3 服务会收到站点标识和搜索词。', 'T3 receives site IDs and search terms.'))
    origins = {u.scheme + '://' + u.netloc for u in (urlsplit(s['api']) for s in parsed.sites)
               if u.scheme in ('http', 'https')}
    if 'localspider' in protocols:
        lines.append(tr(None, '由已安装的本机扩展处理浏览和搜索。', 'The installed extension handles browsing and search.'))
    title = (tr(None, '更新为 %d 个 TVBox 站点？', 'Update TVBox sites · %d') if previous
             else tr(None, '导入 %d 个 TVBox 站点？', 'Import TVBox sites · %d')) % len(parsed.sites)
    origin_lines = sorted(origins)
    if len(origins) == 1:
        origin_lines = [tr(None, '允许连接 %s？', 'Allow access to %s?') % origin_lines[0]]
    details = [summary, *origin_lines, *lines[1:]]
    body = '\n'.join(details)
    if (len(origins) > 1 or len(details) > 3 or max(map(len, details)) > 52) and hasattr(dialog, 'textviewer'):
        dialog.textviewer(tr(None, '核对 TVBox 站点与地址', 'Review TVBox sites and addresses'), body)
        prompt = tr(None, '允许连接刚才列出的地址？', 'Allow access to the addresses shown?')
        body = '\n'.join([summary, prompt] + ([tr(None, '将移除原有的 %d 个站点。', 'Sites to remove: %d') % len(removed)] if removed else []))
    # During shutdown Kodi can close a modal with its default button selected.
    return not aborted() and dialog.yesno(title, body) and not aborted()


def add(dialog, vfs, store, previous=None, *, _handoff=None):
    from .paths import ProfileBinding
    from .source_library_ui import operation
    en = is_english()
    binding = ProfileBinding()
    expected = store.source_snapshot(previous.id) if previous else (None, None)
    method = _pick(
        dialog,
        tr(32094, '小雅 / TVBox（T3 / T4）', 'Xiaoya / TVBox (T3 / T4)'),
        [
            ('Enter Subscription URL (supports Yatse paste)' if en else '输入订阅网址（支持 Yatse 粘贴）', 'url'),
            ('Select Local / USB / Shared JSON File' if en else '选择本机 / U盘 / 共享 JSON 文件', 'file'),
            ('Send a URL or File via Phone QR' if en else '手机扫码发送订阅网址或配置文件', 'phone'),
            ('Connect Native WebDAV / AList or Emby Server Instead' if en else '改连原生 WebDAV / AList 或 Emby 媒体服', 'native_handoff'),
        ],
    )
    if not method:
        return False
    if method == 'phone':
        import xbmc
        xbmc.executebuiltin('RunPlugin(plugin://plugin.video.bobbi/?action=source_import_manage_phone)')
        if isinstance(_handoff, list):
            _handoff.append('NAVIGATED')
        return False
    if method == 'native_handoff':
        from . import library_ui, server_ui
        target = _pick(
            dialog,
            'Select Native Connection Type' if en else '选择原生连接方式',
            [
                ('WebDAV / AList Cloud' if en else 'WebDAV / AList 网盘', 'webdav'),
                ('Emby / Jellyfin Media Server' if en else 'Emby / Jellyfin 媒体服务器', 'server'),
            ],
        )
        if target == 'webdav':
            src = library_ui._network(dialog, 'webdav')
            if src is not None and dialog.yesno(
                (f'Add "{src.name}"' if en else '添加“' + src.name + '”'),
                src.location + ('\nSaved locally only.' if en else '\n仅保存到本机。'),
            ):
                store.save(src)
                return True
        elif target == 'server':
            return bool(server_ui.add(dialog, store))
        return False
    subscription = ''
    if method == 'url':
        location = dialog.input('Enter TVBox Config URL (saved locally only)' if en else '输入 TVBox 配置网址（仅本机保存）')
        if not location:
            return False
        subscription = _subscription_address(dialog, location)
        if not subscription:
            return False
        if previous is None:
            expected = import_snapshot(store, subscription)
            previous = expected[0]
        raw_bytes, location = _read_subscription(dialog, subscription)
        if raw_bytes is None:
            return False
    else:
        location = ''
        path = dialog.browse(1, 'Select TVBox Config File' if en else '选择 TVBox 配置文件', 'files', mask='.json')
        if not path:
            return False
        fh = vfs.File(path)
        try:
            raw_bytes = bytes(fh.readBytes(MAX_CATALOG_BYTES + 1))
        finally:
            fh.close()
    return save_config(dialog, store, binding, raw_bytes, location, subscription, expected, previous, operation)


def save_config(dialog, store, binding, raw_bytes, location, subscription, expected, previous, operation):
    """Review already-read content without repeating the request or the source chooser."""
    en = is_english()
    diag = t4.diagnose_config(raw_bytes, location)
    lives_cnt = (diag.get('counts') or {}).get('lives', 0)
    prepared = None if diag.get('live_only') else prepare_import(
        dialog, raw_bytes, location, diag, subscription=subscription, services=lambda: saved_services(store))
    if not prepared:
        if diag.get('ok') and lives_cnt > 0:
            export_root = binding.root() / 'exports' if hasattr(binding, 'root') else store.path.parent / 'exports'
            offer_lives_export(dialog, raw_bytes, diag, export_root, operation_fn=operation)
        return False
    parsed, location, diag, raw_bytes = prepared
    lives_cnt = diag['counts']['lives']
    if previous is None:
        expected = import_snapshot(store, location, parsed)
        previous = expected[0]
    if not confirm_import(dialog, parsed, diag, previous):
        return False
    binding.require_current()
    store.save(parsed.source(location, previous), expected_snapshot=expected)
    dialog.ok(
        'TVBox Sites Saved' if en else 'TVBox 站点已保存',
        'Open "Library" to browse and search by site.' if en else '打开“资料库”可按站点浏览与搜索。',
    )
    if lives_cnt > 0:
        export_root = binding.root() / 'exports' if hasattr(binding, 'root') else store.path.parent / 'exports'
        offer_lives_export(dialog, raw_bytes, diag, export_root, operation_fn=operation)
    return True


def manage(dialog, vfs, store, source, *, _handoff=None):
    en = is_english()
    action = _pick(
        dialog,
        source.name,
        [
            ('Re-import Config' if en else '重新导入配置', 'edit'),
            ('Remove Source' if en else '移除来源', 'remove'),
        ],
    )
    if action == 'edit':
        return add(dialog, vfs, store, source, _handoff=_handoff)
    if action == 'remove' and dialog.yesno(
        'Remove TVBox Source?' if en else '移除 TVBox 来源？',
        'Remote config and media are untouched.' if en else '不会修改远端配置或媒体。',
    ):
        if store.get(source.id) != source:
            raise LibraryError('T4_CHANGED')
        store.remove(source.id)
        return True
    return False


def _rows(value, key, id_key, label_key):
    rows = value.get(key, [])
    if not isinstance(rows, list) or len(rows) > t4.MAX_ROWS:
        raise LibraryError('INVALID_DOCUMENT')
    out, seen = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise LibraryError('INVALID_DOCUMENT')
        ident = t4.identifier(row.get(id_key))
        if ident in seen:
            raise LibraryError('T4_CHANGED')
        seen.add(ident)
        out.append((_text(row.get(label_key), 240), ident))
    return out


def _vod_cards(value, key='list', *, api=''):
    rows = value.get(key, [])
    if not isinstance(rows, list) or len(rows) > t4.MAX_ROWS:
        raise LibraryError('INVALID_DOCUMENT')
    out, seen = [], {}
    for row in rows:
        if not isinstance(row, dict):
            raise LibraryError('INVALID_DOCUMENT')
        ident = t4.identifier(row.get('vod_id'))
        if ident in seen:
            if seen[ident] == row:
                continue
            raise LibraryError('T4_CHANGED')
        seen[ident] = row
        title = _clean_label(row.get('vod_name'), 240)
        if not title:
            raise LibraryError('INVALID_DOCUMENT')
        remarks = _clean_label(row.get('vod_remarks'), 120)
        out.append((title, ident, remarks, t4.card_art(row, api)))
    return out


def _filter_options(home, category):
    cfg = home.get('filters')
    filters = cfg.get(category) if isinstance(cfg, dict) else None
    for spec in filters[:16] if isinstance(filters, list) else ():
        if (not isinstance(spec, dict) or not isinstance(spec.get('value'), list)
                or not isinstance(spec.get('name'), str) or not isinstance(spec.get('key'), str)):
            continue
        values = [(v['n'], v['v']) for v in spec['value'][:128] if isinstance(v, dict)
                  and isinstance(v.get('v'), str) and isinstance(v.get('n'), str)]
        if values:
            yield spec['name'], spec['key'], values


def _fetch_site_url(site, url, end, stop, payload=None):
    from .t4_http import site_read
    return site_read(site, url, end, stop, payload, reader=read)


def _positive_int(raw_val: str, maximum: int) -> int:
    if not isinstance(raw_val, str) or not re.fullmatch(r'[0-9]{1,5}', raw_val):
        raise LibraryError('INVALID_VALUE')
    val = int(raw_val)
    if not 1 <= val <= maximum:
        raise LibraryError('INVALID_VALUE')
    return val


def remaining_episodes(detail, play_meta):
    """Only successors in the exact line the viewer selected, in the provider's order."""
    for line, entries in detail['lines']:
        if _opaque(line) == play_meta['line']:
            for i, (_, ep) in enumerate(entries):
                if _opaque(ep) == play_meta['episode']:
                    return line, entries[i:]
    raise LibraryError('T4_CHANGED')


def queue_episodes(detail, anchor, fallback):
    line, entries = remaining_episodes(detail, anchor)
    title = _clean_label(detail['title'], 72, fallback)
    display_line = _clean_label(line, 80, fallback)
    for name, episode in entries:
        caption = ' · '.join((title, display_line, _clean_label(name, 120, '—')))
        yield _opaque(episode), (line, episode, caption)


def queue_selection(tokens, scope, anchor_key, detail, anchor, desired, fallback):
    """Mint just the selected episode. A long Kodi queue cannot evict its first episode."""
    for key, entry in queue_episodes(detail, anchor, fallback):
        if key == desired:
            return tokens.put_play_batch(*scope, anchor['item_token'], anchor['vod_id'],
                                         [entry], pinned_tokens=(anchor_key,))[0]
    raise LibraryError('T4_CHANGED')


def _add_site_results(rows, item, tokens, source, generation, index, data, *, pinned=(), grouped=False):
    """Publish one site's rows. Paths and remote IDs never enter a Kodi route."""
    site = source.metadata['sites'][index]
    fs = site.get('protocol') == 'alist'
    folders = _rows(data, 'class', 'type_id', 'type_name') if fs else []
    cards = _vod_cards(data, api=site['api'])
    scope = (source.id, generation, _opaque(site['key']))
    route = dict(source=source.id, rev=generation, site=str(index))
    group = _clean_label(site['name'], 120) if grouped else ''
    keep = list(pinned)
    for pos, (name, path) in enumerate(folders):
        token = tokens.put_category(*scope, path, facets=[], name=name)
        keep.append(token)
        parent = ''
        if fs and not pinned:
            parent = path[len(site['extend'].rstrip('/')):].strip('/').rpartition('/')[0]
        secondary = ' · '.join(x for x in (group, _clean_label(parent, 120)) if x)
        rows.append(item(_clean_label(name), _route(action='t4_cat', **route, cat=token, pg='1'), True,
                         label2=secondary or tr(None, '文件夹', 'Folder')))
        _folder_art(rows[-1], data['class'][pos], site['api'])
    if cards:
        itoks = tokens.put_item_batch(*scope, [c[1] for c in cards], pinned_tokens=keep)
        if fs:
            from bobbi_core.tvbox_alist import LINE, episode
            entries = [(tok, vid, LINE, episode(vid), title) for (title, vid, _, _), tok in zip(cards, itoks)]
            itoks = tokens.put_file_batch(*scope, entries, pinned_tokens=keep)
        for (title, _, remarks, art), token in zip(cards, itoks):
            secondary = ' · '.join(x for x in (group, remarks) if x)
            target = _route(action='t4_play', **route, ptok=token) if fs else _route(action='t4_detail', **route, tok=token)
            entry = item(title, target, not fs, label2=secondary or (_clean_label(site['name']) if fs else ''))
            if not fs and not art and remarks and len(remarks) <= 12:
                setter = getattr(entry[1], 'setProperty', None)
                if callable(setter):
                    setter('Bobbi.Preview.Mark', remarks)
                    setter('Bobbi.Preview.Origin', group or _clean_label(site['name']))
            if not fs:
                entry[1].setInfo('video', {'title': title, 'mediatype': 'tvshow'})
            if art:
                entry[1].setArt(art)
            rows.append(entry)


def _search_subscription(handle, params, dialog, source, generation, root, item, require_current):
    import xbmcplugin
    from .source_library_ui import operation
    from .tvbox_search import search
    if set(params) - {'action', 'source', 'rev', 'q', 'site'}:
        raise LibraryError('INVALID_VALUE')
    term = (params.get('q') or dialog.input(tr(None, '搜索此订阅', 'Search this subscription'))).strip()
    if not term:
        return False
    _text(term, 120)
    sites = source.metadata['sites']
    require_current()
    replies = operation(lambda deadline, stop: search(sites, term, _fetch_site_url, deadline, stop))
    if replies is None:
        return False
    require_current()
    rows, retries = [], []
    with T4TokenStore(root / 't4-tokens.sqlite3') as tokens:
        for index, data, error in replies:
            label = _clean_label(sites[index]['name'], 120)
            target = _route(action='t4_search', source=source.id, rev=generation, site=str(index), q=term)
            if data is not None:
                try:
                    _add_site_results(rows, item, tokens, source, generation, index, data, grouped=True)
                except LibraryError as exc:
                    if exc.code not in ('INVALID_DOCUMENT', 'INVALID_VALUE', 'T4_CHANGED'):
                        raise
                    error = 'INVALID_DOCUMENT'
                else:
                    if data['pagecount'] > 1:
                        rows.append(item(tr(None, '查看更多 · ', 'More from ') + label, target, True,
                                         properties={'Bobbi.NextPage': 'true'}))
            if error:
                retries.append(item(tr(None, '重试 · ', 'Retry · ') + label, target, True,
                                    label2=localized_message(error) or tr(None, '没有收到有效结果', 'No valid response')))
    if not rows and not retries:
        rows.append(item(tr(None, '没有匹配结果 · 重新搜索', 'No matches · Search again'),
                         _route(action='t4_search', source=source.id, rev=generation, site='all', edit='1'),
                         False, playable=False))
    rows.extend(retries)
    require_current()
    xbmcplugin.setPluginCategory(handle, source.name + ' · ' + _clean_label(term))
    xbmcplugin.setContent(handle, 'files')
    _media_cards(xbmcplugin, handle)
    _search_properties(xbmcplugin, handle, source, generation, 'all', term)
    require_current()
    return xbmcplugin.addDirectoryItems(handle, rows, len(rows)) is not False


def execute_directory(handle, params, store, item, *, binding=None):
    """Native Kodi directory views for T4 sites (posters, plots, filters, bounded pagination, owned playback)."""
    import time
    import xbmc
    import xbmcgui
    import xbmcplugin
    from .owned_playback import library_source_scope, reserve_playback
    from .paths import ProfileBinding
    from .source_streams import local_media_url

    en = is_english()
    binding = binding or ProfileBinding()
    dialog = xbmcgui.Dialog()
    action = params.get('action', 'browse')
    is_play = action == 't4_play'
    submitted = False

    def finish(ok=False):
        nonlocal submitted
        if not submitted:
            submitted = True
            if is_play:
                xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
            elif handle >= 0:
                xbmcplugin.endOfDirectory(handle, succeeded=ok, cacheToDisc=False)

    try:
        if not binding.is_current():
            raise LibraryError('T4_CHANGED')
        root = binding.root()
        source, generation = store.source_snapshot(params.get('source', ''))
        if source.kind != 't4':
            raise LibraryError('T4_CHANGED')
        if action == 'browse':
            if set(params) != {'action', 'source'}:
                raise LibraryError('INVALID_VALUE')
        elif params.get('rev') != generation:
            raise LibraryError('T4_CHANGED')

        sites = source.metadata['sites']

        def is_current():
            if xbmc.Monitor().abortRequested() or not binding.is_current():
                return False
            try:
                return store.source_snapshot(source.id) == (source, generation)
            except LibraryError:
                return False

        def require_current():
            if not is_current():
                raise LibraryError('T4_CHANGED')

        if action == 'browse' and len(sites) > 1:
            rows = []
            from .tvbox_search import searchable_indices
            count = len(searchable_indices(sites))
            if count > 1:
                rows.append(item(tr(None, '搜索全部 %d 个站点', 'Search all %d sites') % count,
                                 _route(action='t4_search', source=source.id, rev=generation, site='all'), False, playable=False,
                                 label2=source.name))
            for idx, s in enumerate(sites):
                rows.append(item(
                    _clean_label(s['name'], 120, f'Site {idx + 1}' if en else f'站点 {idx + 1}'),
                    _route(action='t4_site', source=source.id, rev=generation, site=str(idx)),
                    True,
                    label2={'cms0': 'CMS · XML', 'cms1': 'CMS · JSON', 'alist': 'AList / OpenList',
                            'app': 'AppYs', 'xbpq': 'XBPQ', 'spider': 'T3',
                            'localspider': tr(None, '本机扩展', 'Installed extension'),
                            't3bridge': tr(None, 'T3 服务', 'T3 service')}.get(s.get('protocol'), 'T4')
                    + (' · ' + tr(None, '支持搜索', 'Searchable') if s.get('searchable') else ''),
                ))
            require_current()
            xbmcplugin.setPluginCategory(handle, source.name)
            xbmcplugin.setContent(handle, 'files')
            _media_cards(xbmcplugin, handle)
            require_current()
            finish(xbmcplugin.addDirectoryItems(handle, rows, len(rows)) is not False)
            return

        site_idx_str = '0' if action == 'browse' else params.get('site', '')
        if action == 't4_search' and handle < 0:
            # A keyboard is a command, not a folder. Kodi refreshes the active
            # folder after playback, so open the same concrete result URL used
            # by global search instead of re-running the keyboard on each stop.
            edit = params.get('edit') == '1'
            allowed = {'action', 'source', 'rev', 'site'}
            if edit:
                allowed.add('edit')
            if set(params) != allowed:
                raise LibraryError('INVALID_VALUE')
            if site_idx_str == 'all':
                prompt = tr(None, '搜索此订阅', 'Search this subscription')
            else:
                if not re.fullmatch(r'[0-9]{1,3}', site_idx_str) or int(site_idx_str) >= len(sites):
                    raise LibraryError('INVALID_VALUE')
                selected_site = sites[int(site_idx_str)]
                if not selected_site['searchable']:
                    raise LibraryError('T4_NO_SEARCH')
                prompt = tr(None, '搜索 %s', 'Search %s') % _clean_label(selected_site['name'], 120)
            if edit:
                origin = xbmc.getInfoLabel('Container.FolderPath')
                previous = _current_search(origin, source.id, generation, site_idx_str)
                if not previous:
                    return
                term = (dialog.input(prompt, defaultt=previous) or '').strip()
                if term == previous or xbmc.getInfoLabel('Container.FolderPath') != origin:
                    return
            else:
                term = (dialog.input(prompt) or '').strip()
            if term:
                require_current()
                target = _route(action='t4_search', source=source.id, rev=generation,
                                site=site_idx_str, q=_text(term, 120))
                xbmc.executebuiltin('Container.Update("' + target + '")')
            return
        if action == 't4_search' and site_idx_str == 'all':
            finish(_search_subscription(handle, params, dialog, source, generation, root, item, require_current))
            return
        if not re.fullmatch(r'[0-9]{1,3}', site_idx_str) or int(site_idx_str) >= len(sites):
            raise LibraryError('INVALID_VALUE')
        site_idx = int(site_idx_str)
        site = sites[site_idx]
        site_hash = _opaque(site['key'])

        def fetch(url, payload=None):
            require_current()
            end = time.monotonic() + 12.0
            raw = _fetch_site_url(site, url, end, lambda: not is_current(), payload)
            require_current()
            return raw

        client = t4.Client(site, fetch)

        play_fields = {'action', 'source', 'rev', 'site', 'ptok'}
        token_scope = (source.id, generation, site_hash)
        if action == 't4_line_queue':
            if set(params) != play_fields:
                raise LibraryError('INVALID_VALUE')
            anchor = params['ptok']
            with T4TokenStore(root / 't4-tokens.sqlite3', read_only=True) as tokens:
                meta = tokens.get_play(*token_scope, anchor)
            detail = client.detail_record(meta['vod_id'])
            queued = list(queue_episodes(detail, meta, site['name']))
            playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
            if playlist.size() and not dialog.yesno(_clean_label(queued[0][1][0], 80, site['name']),
                    'Replace the current video queue?' if en else '用所选线路替换当前视频队列？'):
                return
            require_current()
            playlist.clear()
            try:
                for i, (key, (_, _, caption)) in enumerate(queued):
                    if i and i % 64 == 0:
                        require_current()
                    route = _route(action='t4_play', source=source.id, rev=generation,
                                   site=site_idx_str, ptok=anchor, queue_ep=key)
                    li = xbmcgui.ListItem(label=caption)
                    li.setProperty('IsPlayable', 'true')
                    playlist.add(route, li)
                require_current()
            except LibraryError:
                playlist.clear()
                raise
            xbmc.Player().play(playlist)
            return

        if is_play:
            queued = 'queue_ep' in params
            if set(params) != (play_fields | {'queue_ep'} if queued else play_fields):
                raise LibraryError('INVALID_VALUE')
            token = params['ptok']
            with T4TokenStore(root / 't4-tokens.sqlite3', read_only=True) as tstore:
                play_meta = tstore.get_play(*token_scope, token)
            if queued:
                if not re.fullmatch('[0-9a-f]{64}', params['queue_ep']):
                    raise LibraryError('INVALID_VALUE')
                detail = client.detail_record(play_meta['vod_id'])
                require_current()
                with T4TokenStore(root / 't4-tokens.sqlite3') as tstore:
                    token = queue_selection(tstore, token_scope, token, detail, play_meta, params['queue_ep'], site['name'])
                    play_meta = tstore.get_play(*token_scope, token)
            choice = selection_with_play_token(site, token)
            scope = library_source_scope(source.id, generation)
            with reserve_playback(
                f't4://{source.id}/{token}',
                scope,
                binding=binding,
                allow_starting=True,
            ) as reservation:
                result = None
                for _hop_prompt in range(5):
                    try:
                        result = reservation.host_call('source_stream_open', {
                            'source_id': source.id,
                            'generation': generation,
                            'request_id': reservation.request_id,
                            'selection': choice,
                        }, timeout=18)
                        break
                    except LibraryError as err:
                        if err.code != 'T4_MEDIA_ORIGIN':
                            raise
                        cand_origin = getattr(err, 'blocked_origin', None)
                        if not cand_origin:
                            with T4TokenStore(root / 't4-tokens.sqlite3') as tstore:
                                cand_origin = tstore.pop_blocked_origin(
                                    source.id,
                                    generation,
                                    reservation.request_id,
                                )
                        if not cand_origin:
                            raw_vid = play_meta.get('vod_id') or ''
                            if not raw_vid:
                                with T4TokenStore(root / 't4-tokens.sqlite3', read_only=True) as tstore:
                                    raw_vid = tstore.get_item(source.id, generation, site_hash, play_meta['item_token'])
                            for lname, eps in client.detail(raw_vid):
                                if _opaque(lname) == play_meta['line']:
                                    for _, ep_id in eps:
                                        if _opaque(ep_id) == play_meta['episode']:
                                            m_url, _ = client.play(lname, ep_id)
                                            u_m = urlsplit(m_url)
                                            cand_origin = f'{u_m.scheme.lower()}://{u_m.netloc.lower()}'
                        if not cand_origin or not dialog.yesno(
                            'Allow External Media Origin?' if en else '允许连接外部媒体域名？',
                            (f'This stream is hosted at {cand_origin}. Allow this source to read from it on demand (site credentials are never forwarded)?'
                             if en else
                             f'此片源位于 {cand_origin}，是否允许当前来源按需读取（不会发送站点凭据）？'),
                        ):
                            return
                        require_current()
                        reservation.require_current()
                        with T4TokenStore(root / 't4-tokens.sqlite3') as tstore:
                            tstore.approve_origin(source.id, generation, cand_origin)
                if result is None:
                    raise LibraryError('MEDIA_REDIRECT')

                media_url = local_media_url(result)
                reservation.submit(
                    handle,
                    media_url,
                    title=play_meta['title'] or site['name'],
                    mime='application/vnd.apple.mpegurl' if result.get('identity_mode')=='vod_playlist' else None,
                    source_meta={
                        'provider': 't4',
                        'source_id': source.id,
                        'source_generation': generation,
                        'item_id': token,
                        'identity_mode': str(result.get('identity_mode', 'strong_etag')),
                    },
                    start_over=True,
                    ready=is_current,
                )
                submitted = True
                return

        rows = []
        content = 'videos'
        category_label = site['name'] if source.name == site['name'] else f"{source.name} · {site['name']}"
        filesystem = site.get('protocol') == 'alist'
        media_cards = 'pick' not in params

        try:
            with T4TokenStore(root / 't4-tokens.sqlite3') as tstore:
                if action in ('browse', 't4_site'):
                    if action == 't4_site' and set(params) != {'action', 'source', 'rev', 'site'}:
                        raise LibraryError('INVALID_VALUE')
                    if filesystem:
                        content = 'files'
                        home = client.category(site['extend'], 1)
                    else:
                        home = client.home()
                    if site.get('searchable'):
                        rows.append(item(
                            'Search This Site' if en else '搜索本站',
                            _route(action='t4_search', source=source.id, rev=generation, site=site_idx_str),
                            False, playable=False,
                            label2=(f"Search titles in {site['name']}" if en else f"在「{site['name']}」中搜索影视"),
                        ))
                    cat_tokens = []
                    categories = [] if filesystem else _rows(home, 'class', 'type_id', 'type_name')
                    for pos, (cname, cid) in enumerate(categories):
                        facets = list(_filter_options(home, cid))
                        ctok = tstore.put_category(
                            source.id,
                            generation,
                            site_hash,
                            cid,
                            facets=facets,
                            name=cname,
                        )
                        cat_tokens.append(ctok)
                        rows.append(item(
                            _clean_label(cname, 120),
                            _route(action='t4_cat', source=source.id, rev=generation, site=site_idx_str, cat=ctok, pg='1'),
                            True,
                            label2=('Category · Filterable' if facets else 'Category') if en else ('分类 · 可筛选' if facets else '分类'),
                        ))
                        _folder_art(rows[-1], home['class'][pos], site['api'])
                    _add_site_results(rows, item, tstore, source, generation, site_idx, home, pinned=cat_tokens)
                    if filesystem and home.get('pagecount', 1) > 1:
                        root_tok = tstore.put_category(*token_scope, site['extend'], facets=[], name=site['name'])
                        rows.append(item('Next Page' if en else '下一页',
                                         _route(action='t4_cat', source=source.id, rev=generation,
                                                site=site_idx_str, cat=root_tok, pg='2'), True,
                                         properties={'Bobbi.NextPage': 'true'}))

                elif action in ('t4_cat', 't4_search'):
                    if action == 't4_search':
                        if set(params) - {'action', 'source', 'rev', 'site', 'pg', 'q'}:
                            raise LibraryError('INVALID_VALUE')
                        page = _positive_int(params.get('pg', '1'), 10000)
                        term = params.get('q', '').strip()
                        if not term:
                            term = dialog.input(f"Search {site['name']}" if en else f"搜索 {site['name']}").strip()
                            if not term:
                                return
                        data = client.search(term, page)
                        category_label += (' · Search: ' if en else ' · 搜索：') + _clean_label(term, 120)
                        if filesystem:
                            content = 'files'
                        _add_site_results(rows, item, tstore, source, generation, site_idx, data)
                        if not rows and page == 1:
                            rows.append(item(tr(None, '没有匹配结果 · 重新搜索', 'No matches · Search again'),
                                             _route(action='t4_search', source=source.id, rev=generation,
                                                    site=site_idx_str, edit='1'), False, playable=False))
                        try:
                            last_pg = int(data.get('pagecount', page))
                        except (TypeError, ValueError):
                            last_pg = page
                        if page > 1:
                            rows.append(item(
                                'Previous Page' if en else '上一页',
                                _route(action='t4_search', source=source.id, rev=generation, site=site_idx_str, pg=str(page - 1), q=term),
                                True,
                                properties={'Bobbi.PrevPage': 'true'},
                            ))
                        if page < min(10000, last_pg):
                            rows.append(item(
                                'Next Page' if en else '下一页',
                                _route(action='t4_search', source=source.id, rev=generation, site=site_idx_str, pg=str(page + 1), q=term),
                                True,
                                properties={'Bobbi.NextPage': 'true'},
                            ))
                    else:
                        allowed = {'action', 'source', 'rev', 'site', 'cat', 'pg', 'flt', 'pick'}
                        if not {'action', 'source', 'rev', 'site', 'cat'} <= set(params) or set(params) - allowed:
                            raise LibraryError('INVALID_VALUE')
                        cat_meta = tstore.get_category_meta(source.id, generation, site_hash, params['cat'])
                        raw_cat = cat_meta['type_id']
                        facets = cat_meta['facets']
                        if facets is None:
                            facets = list(_filter_options(client.home(), raw_cat))
                        active_filters = (
                            tstore.get_filter(source.id, generation, site_hash, raw_cat, params['flt'])
                            if params.get('flt')
                            else {}
                        )
                        pinned = (params['cat'], *([params['flt']] if params.get('flt') else ()))
                        if 'pick' in params:
                            if 'pg' in params:
                                raise LibraryError('INVALID_VALUE')
                            content = 'files'
                            pick_mode = params['pick']
                            if pick_mode == 'all':
                                category_label += (' · Filters' if en else ' · 筛选条件')
                                if active_filters:
                                    rows.append(item(
                                        'Clear All Filters' if en else '清除全部筛选',
                                        _route(action='t4_cat', source=source.id, rev=generation, site=site_idx_str, cat=params['cat'], pg='1'),
                                        True,
                                        label2='Restore all results' if en else '恢复默认全部结果',
                                    ))
                                for f_idx, (fname, fkey, fvals) in enumerate(facets):
                                    cur_v = active_filters.get(fkey, '')
                                    all_lbl = 'All' if en else '全部'
                                    cur_n = next((n for n, v in fvals if v == cur_v), all_lbl)
                                    f_route_kw = dict(
                                        action='t4_cat',
                                        source=source.id,
                                        rev=generation,
                                        site=site_idx_str,
                                        cat=params['cat'],
                                        pick=str(f_idx),
                                    )
                                    if params.get('flt'):
                                        f_route_kw['flt'] = params['flt']
                                    sep = ': ' if en else '：'
                                    rows.append(item(
                                        f'{_clean_label(fname, 80, fkey)}{sep}{_clean_label(cur_n, 80, all_lbl)}',
                                        _route(**f_route_kw),
                                        True,
                                        label2='Choose filter value' if en else '选择筛选值',
                                    ))
                            else:
                                if not re.fullmatch(r'[0-9]{1,2}', pick_mode) or int(pick_mode) >= len(facets):
                                    raise LibraryError('INVALID_VALUE')
                                fname, fkey, fvals = facets[int(pick_mode)]
                                category_label += (f' · Filter: {_clean_label(fname, 80, fkey)}' if en else f' · 筛选：{_clean_label(fname, 80, fkey)}')
                                cur_v = active_filters.get(fkey, '')
                                all_lbl = 'All' if en else '全部'
                                for opt_n, opt_v in fvals:
                                    next_f = dict(active_filters)
                                    if opt_v == '':
                                        next_f.pop(fkey, None)
                                    else:
                                        next_f[fkey] = opt_v
                                    opt_kw = dict(
                                        action='t4_cat',
                                        source=source.id,
                                        rev=generation,
                                        site=site_idx_str,
                                        cat=params['cat'],
                                        pg='1',
                                    )
                                    if next_f:
                                        opt_kw['flt'] = tstore.put_filter(
                                            source.id,
                                            generation,
                                            site_hash,
                                            raw_cat,
                                            next_f,
                                            pinned_tokens=pinned,
                                        )
                                    selected_mark = '✓ ' if opt_v == cur_v else ''
                                    rows.append(item(
                                        selected_mark + _clean_label(opt_n, 120, opt_v or all_lbl),
                                        _route(**opt_kw),
                                        True,
                                        label2=('Selected' if en else '当前已选') if opt_v == cur_v else '',
                                    ))
                        else:
                            page = _positive_int(params.get('pg', '1'), 10000)
                            data = client.category(raw_cat, page, active_filters or None)
                            if filesystem:
                                content = 'files'
                            if cat_meta['name']:
                                category_label += f" · {_clean_label(cat_meta['name'], 80)}"
                            if facets:
                                summary_parts = []
                                for fname, fkey, fvals in facets:
                                    if fkey in active_filters:
                                        vn = next((n for n, v in fvals if v == active_filters[fkey]), active_filters[fkey])
                                        summary_parts.append(_clean_label(vn, 40))
                                flt_kw = dict(
                                    action='t4_cat',
                                    source=source.id,
                                    rev=generation,
                                    site=site_idx_str,
                                    cat=params['cat'],
                                    pick='all',
                                )
                                if params.get('flt'):
                                    flt_kw['flt'] = params['flt']
                                flt_title = (
                                    ('Filters' + (f" ({' · '.join(summary_parts)})" if summary_parts else ''))
                                    if en else
                                    ('筛选条件' + (f"（{' · '.join(summary_parts)}）" if summary_parts else ''))
                                )
                                rows.append(item(
                                    flt_title,
                                    _route(**flt_kw),
                                    True,
                                    label2='Filter this category' if en else '按条件过滤当前分类',
                                    properties={'Bobbi.FilterEntry': 'true'},
                                ))
                            _add_site_results(rows, item, tstore, source, generation, site_idx, data, pinned=pinned)
                            try:
                                last_pg = int(data.get('pagecount', page))
                            except (TypeError, ValueError):
                                last_pg = page
                            base_pg_kw = dict(
                                action='t4_cat',
                                source=source.id,
                                rev=generation,
                                site=site_idx_str,
                                cat=params['cat'],
                            )
                            if params.get('flt'):
                                base_pg_kw['flt'] = params['flt']
                            if page > 1:
                                rows.append(item(
                                    'Previous Page' if en else '上一页',
                                    _route(**base_pg_kw, pg=str(page - 1)),
                                    True,
                                    properties={'Bobbi.PrevPage': 'true'},
                                ))
                            if page < min(10000, last_pg):
                                rows.append(item(
                                    'Next Page' if en else '下一页',
                                    _route(**base_pg_kw, pg=str(page + 1)),
                                    True,
                                    properties={'Bobbi.NextPage': 'true'},
                                ))

                elif action == 't4_detail':
                    allowed_detail = {'action', 'source', 'rev', 'site', 'tok', 'ln', 'pg'}
                    if not {'action', 'source', 'rev', 'site', 'tok'} <= set(params) or set(params) - allowed_detail:
                        raise LibraryError('INVALID_VALUE')
                    raw_vid = tstore.get_item(source.id, generation, site_hash, params['tok'])
                    detail = client.detail_record(raw_vid)
                    vtitle = _show_text(detail['title'], 240) or _show_text(site['name'], 120)
                    plot = _show_text(detail.get('plot', ''), 4096)
                    series_art = {k: detail[k] for k in ('poster', 'thumb', 'landscape') if detail.get(k)}
                    episode_thumbs = detail.get('episode_thumbs', {})
                    lines = detail['lines']
                    queueable = {name for name,episodes in lines if len(episodes)>1}
                    total_eps = sum(len(eps) for _, eps in lines)
                    multi_line = len(lines) > 1
                    category_label = vtitle

                    def _append_episode_batch(batch_specs):
                        ptoks = tstore.put_play_batch(
                            source.id,
                            generation,
                            site_hash,
                            params['tok'],
                            raw_vid,
                            [(ln_n, ep_i, f_title) for ln_n, ep_i, f_title, _, _ in batch_specs],
                            pinned_tokens=(params['tok'],),
                        )
                        for (_ln_n, _ep_i, _f_title, disp, ep_num), ptok in zip(batch_specs, ptoks):
                            info = {
                                'title': disp,
                                'tvshowtitle': vtitle,
                                'mediatype': 'episode',
                                'episode': ep_num,
                            }
                            if plot:
                                info['plot'] = plot
                            li_row = item(
                                disp,
                                _route(action='t4_play', source=source.id, rev=generation, site=site_idx_str, ptok=ptok),
                                False,
                                label2='' if multi_line else _show_text(detail.get('remarks'), 120),
                                info=info,
                                playable=True,
                            )
                            menu=getattr(li_row[1], 'addContextMenuItems', None)
                            if _ln_n in queueable and callable(menu):
                                queue=_route(action='t4_line_queue',source=source.id,rev=generation,site=site_idx_str,ptok=ptok)
                                menu([('Play this line from here' if en else '从本集起连播这条线路','RunPlugin('+queue+')')])
                            art = dict(series_art)
                            thumbs = episode_thumbs.get(_ln_n)
                            if thumbs and thumbs[ep_num - 1]:
                                art['thumb'] = thumbs[ep_num - 1]
                            mark = _episode_mark(lines_by_name[_ln_n][ep_num - 1][0]) if not art else ''
                            if mark and hasattr(li_row[1], 'setProperty'):
                                li_row[1].setProperty('Bobbi.Preview.Episode', mark)
                            if art:
                                li_row[1].setArt(art)
                            rows.append(li_row)

                    lines_by_name = dict(lines)
                    if 'ln' not in params and 'pg' not in params and total_eps <= DETAIL_PAGE_SIZE:
                        content = 'episodes'
                        batch_specs = []
                        for line_name, episodes in lines:
                            clean_line = _clean_label(line_name, 80, 'Line' if en else '线路')
                            for idx, (ep_label, ep_id) in enumerate(episodes, start=1):
                                clean_ep = _clean_label(ep_label, 160, f'Episode {idx}' if en else f'第 {idx} 集')
                                disp = f'{clean_line} · {clean_ep}' if multi_line else clean_ep
                                batch_specs.append((
                                    line_name,
                                    ep_id,
                                    f'{vtitle} · {clean_ep}',
                                    disp,
                                    idx,
                                ))
                        _append_episode_batch(batch_specs)
                    elif 'ln' not in params and multi_line:
                        if 'pg' in params:
                            raise LibraryError('INVALID_VALUE')
                        content = 'files'
                        for l_idx, (line_name, episodes) in enumerate(lines):
                            clean_line = _clean_label(line_name, 80, f'Line {l_idx + 1}' if en else f'线路 {l_idx + 1}')
                            rows.append(item(
                                f'{clean_line} ({len(episodes)} eps)' if en else f'{clean_line}（共 {len(episodes)} 集）',
                                _route(
                                    action='t4_detail',
                                    source=source.id,
                                    rev=generation,
                                    site=site_idx_str,
                                    tok=params['tok'],
                                    ln=str(l_idx),
                                    pg='1',
                                ),
                                True,
                                label2=f'Paginated ({DETAIL_PAGE_SIZE} eps/page)' if en else f'分页选集（每页 {DETAIL_PAGE_SIZE} 集）',
                            ))
                            if series_art:
                                rows[-1][1].setArt(series_art)
                    else:
                        content = 'episodes'
                        if 'ln' in params:
                            if not re.fullmatch(r'[0-9]{1,3}', params['ln']) or int(params['ln']) >= len(lines):
                                raise LibraryError('INVALID_VALUE')
                            l_idx = int(params['ln'])
                        else:
                            l_idx = 0
                        page = _positive_int(params.get('pg', '1'), 1000)
                        line_name, episodes = lines[l_idx]
                        clean_line = _clean_label(line_name, 80, 'Line' if en else '线路')
                        start = (page - 1) * DETAIL_PAGE_SIZE
                        if start >= len(episodes) and episodes:
                            raise LibraryError('INVALID_VALUE')
                        end = min(page * DETAIL_PAGE_SIZE, len(episodes))
                        total_pages = max(1, (len(episodes) + DETAIL_PAGE_SIZE - 1) // DETAIL_PAGE_SIZE)
                        category_label = (f'{vtitle} · {clean_line} (Page {page}/{total_pages})'
                                          if en else f'{vtitle} · {clean_line}（第 {page}/{total_pages} 页）')
                        batch_specs = []
                        for idx in range(start + 1, end + 1):
                            ep_label, ep_id = episodes[idx - 1]
                            clean_ep = _clean_label(ep_label, 160, f'Episode {idx}' if en else f'第 {idx} 集')
                            disp = f'{clean_line} · {clean_ep}' if multi_line else clean_ep
                            batch_specs.append((
                                line_name,
                                ep_id,
                                f'{vtitle} · {clean_ep}',
                                disp,
                                idx,
                            ))
                        _append_episode_batch(batch_specs)
                        nav_base = dict(
                            action='t4_detail',
                            source=source.id,
                            rev=generation,
                            site=site_idx_str,
                            tok=params['tok'],
                        )
                        if 'ln' in params or multi_line:
                            nav_base['ln'] = str(l_idx)
                        if page > 1:
                            rows.append(item(
                                'Previous Page' if en else '上一页',
                                _route(**nav_base, pg=str(page - 1)),
                                True,
                                properties={'Bobbi.PrevPage': 'true'},
                            ))
                        if end < len(episodes):
                            rows.append(item(
                                'Next Page' if en else '下一页',
                                _route(**nav_base, pg=str(page + 1)),
                                True,
                                properties={'Bobbi.NextPage': 'true'},
                            ))
                else:
                    raise LibraryError('INVALID_VALUE')
        except LibraryError as tok_err:
            if tok_err.code != 'T4_TOKEN_EXPIRED' or action not in ('t4_cat', 't4_detail'):
                raise
            # Same-generation expired directory token provides an explicit refresh path back to site home (A08-03).
            content = 'files'
            media_cards = False
            rows = [
                item(
                    'Return to Site Home' if en else '返回站点主页',
                    _route(action='t4_site', source=source.id, rev=generation, site=site_idx_str),
                    True,
                    label2='This page has expired. Reopen the directory.' if en else '页面已过期，请重新打开目录',
                    properties={'Bobbi.ExpiredRefresh': 'true'},
                )
            ]

        require_current()
        xbmcplugin.setPluginCategory(handle, category_label)
        xbmcplugin.setContent(handle, content)
        if media_cards:
            _media_cards(xbmcplugin, handle)
        if action == 't4_search':
            _search_properties(xbmcplugin, handle, source, generation, site_idx_str, term)
        elif action == 't4_detail' and media_cards:
            _show_properties(xbmcplugin, handle, site, detail, vtitle, plot)
        require_current()
        finish(xbmcplugin.addDirectoryItems(handle, rows, len(rows)) is not False)
    except SelectionChanged:
        finish(False)
    finally:
        finish(False)
