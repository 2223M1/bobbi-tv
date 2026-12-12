"""Display platform names without changing source identity or transport.

These exact internal indexer values are emitted by the existing 115 providers.
Title text, addon aliases and BT metadata never establish a different platform.
This is presentation only, not an availability or file-identity assertion.
"""

from bobbi_core.library_labels import ref

_SHARED = ('自选源库 · 115', '自选源库 · 115分享')
_DOCS = ('115 资源目录', '腾讯文档 · 115分享')
_115_INDEXERS = frozenset((*_SHARED, *_DOCS, '115 · CD2', '115 · CD2 · 漫迪'))


def source_platform_label(source):
    indexer = getattr(source, 'indexer', '')
    if getattr(source, 'type', '') == 'Direct' and indexer in _115_INDEXERS:
        return '115 网盘'
    if indexer == '漫迪 MDsub' and getattr(source, 'type', '') == 'Direct':
        return '网页直连'
    return indexer


# The picker groups by the adapter's declared playback route. A filename,
# link remark or release group cannot establish a transport or an account.
DELIVERY = {'115': (91874, '115 网盘'), 'bt': (91875, 'BT 磁力'),
            'direct': (91876, '直连视频'), 'debrid': (91877, '解限服务')}


def delivery_key(source):
    kind = getattr(source, 'type', '')
    if kind == 'Stremio' and getattr(source, 'debridType', ''):
        return 'debrid'
    # A plugin URI may be HTTP, a magnet or a delegated player. Its presence
    # alone does not establish a direct route, much less a cache receipt.
    if kind == 'Stremio' or (kind == 'Torrent' and getattr(source, 'stremioMetadata', None)
                            and not getattr(source, 'addedToDebrid', False)):
        from lib.clients.stremio.playback import classify
        try:
            decision = classify(source)
        except (TypeError, ValueError):
            return ''
        return {'direct_http': 'direct', 'torrent_hash': 'bt'}.get(decision.source_class, '')
    if kind == 'Direct':
        return '115' if getattr(source, 'indexer', '') in _115_INDEXERS else 'direct'
    if kind == 'Torrent':
        return 'debrid' if getattr(source, 'addedToDebrid', False) and getattr(source, 'debridType', '') else 'bt'
    if kind == 'Debrid':
        return 'debrid'
    return ''


def source_libraries(source):
    """Memberships are supplied by the owning adapter, never guessed from a release name."""
    if getattr(source, 'type', '') != 'Direct':
        return {}
    site = getattr(source, 'indexer', '')
    if site in ('Emby', 'Jellyfin'):
        from lib.clients.owned_sources import OwnedFile
        if isinstance(source, OwnedFile):
            return source.sourceLibraries
    if site == '漫迪 MDsub' and getattr(source, 'guid', '').startswith('mdsub:'):
        return {ref('mdsub', 'public'): '漫迪公开片库'}
    if site in _SHARED and getattr(source, 'guid', '').startswith('sharelib:'):
        return getattr(source, 'sourceLibraries', {}) or {}
    if site in _DOCS and getattr(source, 'guid', '').startswith('qqdocs:'):
        return getattr(source, 'sourceLibraries', {}) or {ref('qqdocs', 'catalogue'): '腾讯文档目录'}
    if site in ('115 · CD2', '115 · CD2 · 漫迪'):
        return {ref('personal', site): '我的 115 片库' if site == '115 · CD2' else '漫迪片库'}
    return {}
