"""Visible local pages, offline metadata, disc handoff and large-directory seek."""
from contextlib import closing, nullcontext
from io import StringIO
import os
import posixpath
import stat
from threading import Event
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit, unquote
import json

import pytest

from bobbi_core.catalog_display import filename_specs
from bobbi_platform.libraries import LibraryError, Registry, vfs_source
from bobbi_platform import library_listing
from bobbi_platform.host import Host
from test_library_plugin import plugin


def browse(plugin, root):
    source = vfs_source('Movies', str(root))
    with closing(Registry(plugin.path)) as store:
        store.save(source)
    plugin.module.execute(17, dict(action='browse', source=source.id))
    return source


def params(url):
    return dict(parse_qsl(urlsplit(url).query))


@pytest.mark.parametrize('filename,specs', [
    ('Film.2160p.HEVC.DV.Atmos.mkv', '4K · HEVC · DV · Atmos'),
    ('Film.1080i.AVC.DTS-X.iso', '1080i · H.264 · DTS:X · ISO'),
    ('1080p.x264.HDR10Plus.TrueHD.mkv', '1080p · H.264 · HDR10+ · TrueHD'),
    ('Film.8K.4K.mkv', ''),
    ('small.atmospheric.mkv', ''),
    ('Film.SDR.HDR10.mkv', ''),
])
def test_filename_claims_do_not_invent_file_observations(filename, specs):
    assert filename_specs(filename) == specs


@pytest.mark.parametrize('folder,marker,kind', [
    ('BDMV', 'index.bdmv', 'Blu-ray'), ('VIDEO_TS', 'VIDEO_TS.IFO', 'DVD')])
def test_offline_disc_collapses_to_the_checked_entry_and_keeps_sidecars(plugin, tmp_path, folder, marker, kind):
    root = tmp_path / '我的电影'
    (root / folder).mkdir(parents=True)
    (root / ('CERTIFICATE' if folder == 'BDMV' else 'AUDIO_TS')).mkdir()
    (root / folder / marker).write_bytes(b'disc')
    (root / folder / 'trailer.m2ts').write_bytes(b'extra')
    (root / 'movie.nfo').write_text(
        '<movie><title>离线片名</title><year>1998</year><thumb>https://unsafe.invalid/remote</thumb></movie>',
        encoding='utf-8')
    (root / 'poster.jpg').write_bytes(b'local art')
    browse(plugin, root)
    (target, card, is_folder), = plugin.rows
    assert not is_folder and card.properties['IsPlayable'] == 'true'
    assert card.label == '离线片名' and card.info['year'] == 1998 and card.info['size'] == -1
    assert card.label2 == kind and card.art['poster'] == str(root / 'poster.jpg')
    assert 'unsafe.invalid' not in str(card.art)
    assert params(target)['relative'] == folder + '/' + marker
    plugin.module.execute(17, params(target))
    (handle, opened, selected), = plugin.resolved
    assert opened and handle == 17
    if folder == 'BDMV':
        assert selected.path.startswith('bluray://') and '我的电影' in unquote(selected.path)
    else:
        assert selected.path.endswith('VIDEO_TS.IFO')


def test_missing_disc_index_leaves_normal_folder_browsable(plugin, tmp_path):
    root = tmp_path / 'Plain'
    (root / 'BDMV').mkdir(parents=True)
    (root / 'BDMV' / 'video.mkv').write_bytes(b'film')
    browse(plugin, root)
    (target, _, folder), = plugin.rows
    assert folder and params(target)['action'] == 'browse'


def test_changed_disc_marker_is_checked_again_at_playback(plugin, tmp_path):
    root = tmp_path / 'Disc'
    (root / 'BDMV').mkdir(parents=True)
    marker = root / 'BDMV' / 'index.bdmv'
    marker.write_bytes(b'disc')
    browse(plugin, root)
    target, = [params(url) for url, _, folder in plugin.rows if not folder]
    marker.write_bytes(b'')
    with pytest.raises(LibraryError, match='INVALID_MEDIA_URL'):
        plugin.module.execute(17, target)
    assert len(plugin.resolved) == 1 and not plugin.resolved[0][1]


def test_current_network_disc_response_does_not_generate_more_stat_or_credential_urls(plugin, monkeypatch):
    requests = []
    def rpc(raw):
        request = json.loads(raw)
        requests.append(request['method'])
        base = request['params']['directory']
        return json.dumps({'result': {'files': [
            dict(file=base + 'index.bdmv', filetype='file', size=888),
            dict(file=base + 'STREAM/', filetype='directory'),
            dict(file=base + 'CLIPINF/', filetype='directory'),
        ]}})
    monkeypatch.setattr(plugin.module.xbmc, 'executeJSONRPC', rpc, raising=False)
    plugin.module.execute(17, dict(action='browse', source=plugin.source.id, relative='Movie/BDMV'))
    (target, card, folder), = plugin.rows
    assert not folder and card.label2 == 'Blu-ray' and card.info['size'] == -1
    assert 'test-secret' not in target and 'nas.example' not in target
    assert params(target)['relative'] == 'Movie/BDMV/index.bdmv'
    plugin.module.execute(17, params(target))
    assert requests == ['Files.GetDirectory']
    assert plugin.resolved[0][2].path.startswith('smb://')


def test_nfo_consumes_only_visible_matching_local_files_and_never_external_images(plugin, tmp_path, monkeypatch):
    root = tmp_path / 'Library'
    root.mkdir()
    for name in ('A.4K', 'B'):
        (root / (name + '.mkv')).write_bytes(b'video')
        (root / (name + '.nfo')).write_text(
            '<movie><title>Title ' + name + '</title><year>2020</year><thumb>https://unsafe.invalid/image.jpg</thumb></movie>')
    monkeypatch.setattr(plugin.module, 'PAGE_SIZE', 1)
    from bobbi_platform import local_sidecars
    read = local_sidecars.read_nfo
    calls = []
    monkeypatch.setattr(local_sidecars, 'read_nfo', lambda path: calls.append(str(path)) or read(path))
    browse(plugin, root)
    card = plugin.rows[0][1]
    assert card.label == 'Title A.4K' and card.info['year'] == 2020
    assert len(calls) == 1 and 'A.4K.nfo' in calls[0]
    assert card.art == {'icon': 'DefaultVideo.png'}
    assert 'A.4K.mkv' in card.label2
    assert params(plugin.rows[0][0])['relative'] == 'A.4K.mkv'


@pytest.mark.parametrize('mount,allowed', [
    ('fuseblk /dev/sda1 rw', True),
    ('fuse.exfat /dev/mmcblk1p1 rw', True),
    (r'9p D:\134 rw,aname=drvfs;path=D:\;cache=0x5,trans=fd', True),
    ('9p share rw,trans=tcp', False),
    ('fuse.clouddrive cloudfs rw', False),
    ('nfs4 server:/video rw', False),
    ('cifs //server/media rw', False),
])
def test_mounted_cloud_folders_do_not_open_nfo_bodies_but_local_disks_do(monkeypatch, mount, allowed):
    from bobbi_platform import local_sidecars
    entries = [SimpleNamespace(name=name, is_dir=lambda: False,
               stat=lambda **kwargs: SimpleNamespace(st_mode=stat.S_IFREG, st_size=128, st_mtime=1700000000))
               for name in (b'Demo.mkv', b'Demo.nfo')]
    fake = SimpleNamespace(name='posix', fspath=str, path=posixpath, scandir=lambda _: nullcontext(entries),
                           lstat=lambda _: SimpleNamespace(st_mode=stat.S_IFDIR))
    mounts = '20 0 0:1 / / rw - ext4 /dev/fixed rw\n21 20 8:1 / /media rw - ' + mount + '\n'
    monkeypatch.setattr(library_listing, 'os', fake)
    monkeypatch.setattr(library_listing.local_sidecars, 'os', fake)
    monkeypatch.setattr(local_sidecars, 'open', lambda *_a, **_kw: StringIO(mounts), raising=False)
    opened = []
    monkeypatch.setattr(local_sidecars, 'read_nfo',
                        lambda path: opened.append(path) or dict(title='Test film'))
    _, metadata = library_listing.local_listing('/media/Films')
    assert bool(opened) is allowed
    assert bool(metadata['Demo.mkv'].get('title')) is allowed


def test_local_page_seek_past_ten_thousand_and_insert_before_cursor_does_not_repeat(plugin, tmp_path, monkeypatch):
    stats = []
    inserted = []
    class Entry:
        def __init__(self, name):
            self.name = name

        def is_dir(self):
            return False

        def stat(self):
            stats.append(self.name)
            return SimpleNamespace(st_size=123, st_mtime=1700000000)

    names = [f'{i:05}.mkv' for i in reversed(range(10003))]
    def scan(path):
        return nullcontext(Entry(name) for name in names + inserted)

    monkeypatch.setattr(library_listing, 'os', SimpleNamespace(name='nt', fspath=str, scandir=scan))
    source = browse(plugin, tmp_path)
    assert stats == [f'{n:05}.mkv' for n in range(200)]
    token = params(plugin.rows[-1][0])
    assert token['after'] == 'f00199.mkv' and token['source'] == source.id
    inserted.append('00000-new.mkv')
    stats.clear()
    plugin.rows.clear()
    plugin.module.execute(17, token)
    assert stats == [f'{n:05}.mkv' for n in range(200, 400)]
    stats.clear()
    plugin.rows.clear()
    plugin.module.execute(17, dict(token, after='f09999.mkv', offset='10000'))
    assert stats == ['10000.mkv', '10001.mkv', '10002.mkv']
    assert [item.label for _, item, folder in plugin.rows if not folder] == stats


def test_host_keeps_one_bounded_network_listing_and_splits_by_wire_size(plugin, tmp_path, monkeypatch):
    names = [f'{n:04d}-' + '片名' * 50 + '.mkv' for n in range(533)]
    requests = []
    def rpc(raw):
        request = json.loads(raw)
        requests.append(request['method'])
        root = request['params']['directory']
        return json.dumps({'result': {'files': [
            dict(file=root + name, filetype='file', size=1 + n) for n, name in enumerate(names)
        ]}})
    monkeypatch.setattr(plugin.module.xbmc, 'executeJSONRPC', rpc, raising=False)
    monkeypatch.setattr(plugin.module.xbmcvfs, 'exists', lambda *_: pytest.fail('A second remote probe'))
    host = Host(tmp_path)
    host.start()
    try:
        route = dict(action='browse', source=plugin.source.id)
        seen = []
        while route:
            plugin.rows.clear()
            plugin.module.execute(17, route)
            assert all('test-secret' not in url and 'nas.example' not in url for url, _, _ in plugin.rows)
            seen.extend(card.label for _, card, folder in plugin.rows if not folder)
            route = params(plugin.rows[-1][0]) if plugin.rows[-1][2] else None
            if route:
                assert int(route['offset']) == len(seen) <= len(names)
        assert seen == names and requests == ['Files.GetDirectory']
        assert len(plugin.ended) > 3
    finally:
        host.close()


def test_back_while_kodi_reads_a_share_releases_invoker_before_late_reply(plugin, tmp_path, monkeypatch):
    started, release, finished = Event(), Event(), Event()
    def slow(raw):
        root = json.loads(raw)['params']['directory']
        started.set()
        release.wait(3)
        finished.set()
        return json.dumps({'result': {'files': [dict(file=root + 'late.mkv', filetype='file')]}})
    def post(handle, rows, count):
        assert not rows
        return not started.is_set()
    monkeypatch.setattr(plugin.module.xbmc, 'executeJSONRPC', slow, raising=False)
    monkeypatch.setattr(plugin.module.xbmcplugin, 'addDirectoryItems', post)
    host = Host(tmp_path)
    host.start()
    try:
        before = time.monotonic()
        plugin.module.execute(17, dict(action='browse', source=plugin.source.id))
        assert started.is_set() and not finished.is_set() and time.monotonic() - before < .6
        assert not plugin.ended[0][1]['succeeded'] and not plugin.calls
    finally:
        release.set()
        host.close()
    assert finished.is_set() and not plugin.rows and len(plugin.ended) == 1


def test_chapter_reader_excludes_remote_files_before_stat(monkeypatch):
    from bobbi_platform import local_sidecars as side
    fake = SimpleNamespace(name='posix', path=posixpath, lstat=lambda _: pytest.fail('remote stat'))
    mounts = ('20 0 0:1 / / rw - ext4 /dev/fixed rw\n'
              '21 20 8:1 / /media/Cloud\\040Box rw - fuse.clouddrive cloudfs rw\n'
              '22 20 8:2 / /media/NAS\\011Films rw - cifs //server/films rw\n')
    monkeypatch.setattr(side, 'os', fake)
    monkeypatch.setattr(side, 'open', lambda *a, **kw: StringIO(mounts), raising=False)
    monkeypatch.setattr(side, '_read', lambda *a, **kw: pytest.fail('unexpected read'))
    assert side.local_storage('/storage/video.mkv', seek=True)
    marks = (10000,)
    for path in ('/media/Cloud Box/A.mkv', '/media/NAS\tFilms/B.mkv', 'smb://share/A.mkv',
                 'https://example.invalid/C.mkv', '//share/A.mkv', '/tmp/../media/A.mkv', '/a.mp4'):
        assert side.local_chapters(path, 24., marks) is marks


@pytest.mark.skipif(os.name != 'posix', reason='POSIX native chapter refinement')
def test_chapter_reader_handles_real_files_and_declines_links_and_fifo(tmp_path, monkeypatch):
    from bobbi_platform import local_sidecars as side
    from test_matroska_qualification import chapter_prefix
    monkeypatch.setattr(side, 'local_storage', lambda *a, **kw: True)
    folder = tmp_path / '本地'
    folder.mkdir()
    film = folder / 'A.mkv'
    prefix, size = chapter_prefix()
    with film.open('wb') as f:
        f.write(prefix)
        f.truncate(size)
    marks = (10000,)
    assert side.local_chapters(str(film), 1500., marks) == (10500,)
    directory_link = tmp_path / 'alias'
    directory_link.symlink_to(folder, target_is_directory=True)
    file_link = tmp_path / 'alias.mkv'
    file_link.symlink_to(film)
    pipe = tmp_path / 'pipe.mkv'
    os.mkfifo(pipe)
    for unsafe in (directory_link / 'A.mkv', file_link, pipe):
        assert side.local_chapters(str(unsafe), 1500., marks) is marks


@pytest.mark.parametrize('changed', ['size', 'name'])
def test_skip_sidecar_if_changed_during_read(tmp_path, monkeypatch, changed):
    from bobbi_platform import local_sidecars as side
    film = tmp_path / 'A.nfo'
    film.write_text('<movie><title>A</title></movie>', encoding='utf-8')
    assert side.read_nfo(film)['title'] == 'A'
    substitute = tmp_path / 'other.nfo'
    substitute.write_bytes(film.read_bytes())
    def changed_open(path, flags):
        if changed == 'size':
            with film.open('ab') as f:
                f.write(b' ')
        return os.open(path, flags)
    def changed_stat(path, **kw):
        if changed == 'name' and calls:
            return os.stat(substitute, **kw)
        calls.append(path)
        return os.stat(path, **kw)
    calls = []
    monkeypatch.setattr(side, 'os', SimpleNamespace(**{**vars(os), 'stat': changed_stat, 'open': changed_open}))
    assert side.read_nfo(film) is None
