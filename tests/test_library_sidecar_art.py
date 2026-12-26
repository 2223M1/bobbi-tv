"""Single-scan local sidecars, without changing Kodi listing, navigation or remote access."""
from contextlib import closing, contextmanager
import json
import os
import stat
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import pytest

from bobbi_platform import library_listing
from bobbi_platform.libraries import Registry, vfs_source
from test_library_plugin import plugin


def test_sibling_art_for_movies_folder_and_pointer_keeps_paging_and_metadata(plugin, tmp_path, monkeypatch):
    root = tmp_path / '本地目录'
    root.mkdir()
    (root / 'Season.1').mkdir()
    for name in ('Season.1.JPG', 'A.mp4', 'A.jpg', 'A-poster.PNG', 'A-thumb.webp', 'A-fanart.jpg',
                 'B.mkv', 'b.png', 'B.jpg', 'C.strm', 'C-thumb.png', 'ignored.nfo'):
        (root / name).write_bytes(b'fixture')
    source = vfs_source('Local', str(root))
    with closing(Registry(plugin.path)) as store:
        store.save(source)
        _, revision = store.source_snapshot(source.id)
    monkeypatch.setattr(plugin.module, 'PAGE_SIZE', 2)
    monkeypatch.setattr(plugin.module.xbmcvfs, 'listdir', lambda *_: pytest.fail('second scan'))
    plugin.module.execute(17, {'action': 'browse', 'source': source.id})
    folder, movie, more = plugin.rows
    assert folder[2] and folder[1].label == 'Season.1'
    assert folder[1].art == {'icon': 'DefaultFolder.png', 'poster': str(root / 'Season.1.JPG'),
                             'thumb': str(root / 'Season.1.JPG')}
    assert not movie[2] and movie[1].properties['IsPlayable'] == 'true'
    assert movie[1].info['size'] == 7 and set(movie[1].info) == {'size', 'date'}
    assert movie[1].art == {'icon': 'DefaultVideo.png', 'poster': str(root / 'A-poster.PNG'),
                           'thumb': str(root / 'A-thumb.webp'), 'landscape': str(root / 'A-fanart.jpg'),
                           'fanart': str(root / 'A-fanart.jpg')}
    assert more[1].properties == {'Bobbi.NextPage': 'true'} and more[2]
    assert all(str(root) not in url and '.jpg' not in url and 'thumb' not in url for url, _, _ in plugin.rows)
    params = dict(parse_qsl(urlsplit(more[0]).query))
    assert params['offset'] == '2'
    plugin.rows.clear()
    plugin.module.execute(17, params)
    film, pointer = plugin.rows
    assert film[1].art['thumb'] == film[1].art['poster'] == str(root / 'B.jpg')
    assert pointer[1].art == {'icon': 'DefaultVideo.png', 'thumb': str(root / 'C-thumb.png')}
    assert dict(parse_qsl(urlsplit(pointer[0]).query)) == {
        'action': 'play_pointer', 'source': source.id, 'relative': 'C.strm', 'rev': revision}
    assert not plugin.calls


def test_scan_matches_once_and_skips_links_reparse_points_and_special_files(monkeypatch):
    scans, stats, parents = [], [], []
    entries = []

    def add(name, mode=stat.S_IFREG, attrs=0):
        def info(**kw):
            stats.append((name, kw))
            return SimpleNamespace(st_mode=mode, st_file_attributes=attrs, st_size=100, st_mtime=1700000000)
        entries.append(SimpleNamespace(name=name.encode(), is_dir=lambda: False, stat=info))

    for n in range(240):
        add(f'影片{n}.mkv')
        add(f'影片{n}.jpg')
    for stem in ('link', 'junction', 'pipe', 'ambiguous', 'missing'):
        add(stem + '.mp4')
    add('link.jpg', stat.S_IFLNK)
    add('junction.png', attrs=stat.FILE_ATTRIBUTE_REPARSE_POINT)
    add('pipe.webp', stat.S_IFIFO)
    add('ambiguous.jpg')
    add('AMBIGUOUS.JPG')

    @contextmanager
    def scan(path):
        scans.append(path)
        yield iter(entries)

    def lstat(path):
        parents.append(path)
        return SimpleNamespace(st_mode=stat.S_IFDIR)

    # Exercise CE byte paths even when the test host uses Windows paths.
    import posixpath
    fake = SimpleNamespace(name='posix', fspath=os.fspath, path=posixpath, scandir=scan, lstat=lstat)
    monkeypatch.setattr(library_listing, 'os', fake)
    monkeypatch.setattr(library_listing.local_sidecars, 'os', fake)
    listing, metadata = library_listing.local_listing('/mnt/影视/')
    assert len(listing) == 245 and len(metadata.artwork) == 240
    assert metadata.artwork['影片1.mkv']['thumb'] == '/mnt/影视/影片1.jpg'
    assert scans == ['/mnt/影视/'.encode()]
    assert len(stats) == len(entries)
    assert all(kw == {'follow_symlinks': False} for name, kw in stats if not name.endswith(('.mkv', '.mp4')))
    assert parents == [b'/mnt', '/mnt/影视'.encode()]
    fake.lstat = lambda _: SimpleNamespace(st_mode=stat.S_IFLNK)
    same, blocked = library_listing.local_listing('/mnt/影视/')
    assert same == listing and blocked == metadata and not blocked.artwork


@pytest.mark.parametrize('path', ['smb://user:secret@server/Movies/', '//server/share/', 'relative/', '/a/../b/'])
def test_nonlocal_or_ambiguous_roots_cannot_publish_artwork(path):
    assert not library_listing.local_sidecars.checked_directory(path)


def test_remote_listing_uses_one_existing_call_and_never_exposes_credentials(plugin, monkeypatch):
    calls = []

    def directory(raw):
        query = json.loads(raw)
        calls.append(query['method'])
        path = query['params']['directory']
        assert query['params']['properties'] == ['size', 'lastmodified']
        return json.dumps({'result': {'files': [
            {'filetype': 'file', 'file': path + 'A.mkv', 'size': 7,
             'thumbnail': 'image://' + path + 'A.jpg?token=private'},
            {'filetype': 'file', 'file': path + 'A.jpg', 'size': 4},
        ]}})

    monkeypatch.setattr(plugin.module.xbmc, 'executeJSONRPC', directory, raising=False)
    plugin.module.execute(17, {'action': 'browse', 'source': plugin.source.id})
    assert calls == ['Files.GetDirectory'] and not plugin.calls
    (url, item, folder), = plugin.rows
    assert not folder and item.info == {'size': 7}
    assert item.art == {'icon': 'DefaultVideo.png'}
    assert all(value not in url + str(item.art) for value in ('test-secret', 'private', 'nas.example', '.jpg'))
