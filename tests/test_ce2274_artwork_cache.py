"""CE2274 public artwork cache and local control isolation."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import time
from urllib import request

import pytest

from bobbi_core import image_cache as images
from bobbi_platform import runtime
from test_image_cache import PNG


def get(cache, name):
    return cache.get(f'/t/p/w342/{name}.png', time.monotonic() + 5)[0]


def target(cache, name):
    return cache._file(f'/t/p/w342/{name}.png')


def fetch(*args):
    return dict(status=200, body=PNG)


def test_hot_hits_do_not_open_images_and_only_one_scan_for_cold_writes(tmp_path, monkeypatch):
    scans, reads = [], []
    scan, io = os.scandir, Path.open

    def observe_scan(root):
        scans.append(root)
        return scan(root)

    def observe_open(path, *args, **kwargs):
        if path.suffix == '.png':
            reads.append(path)
        return io(path, *args, **kwargs)

    monkeypatch.setattr(os, 'scandir', observe_scan)
    monkeypatch.setattr(Path, 'open', observe_open)
    cache = images.ImageCache(tmp_path, transport=fetch, max_files=16)
    assert not scans
    for n in range(32):
        assert get(cache, n) == PNG
    for n in range(128):
        assert get(cache, n % 16 + 16) == PNG
    assert scans == [tmp_path] and reads == []
    assert cache._hot_bytes == len(PNG) * 16
    assert cache._disk.size == len(PNG) * 16


def test_eight_mib_hot_lru_includes_disk_hits_and_refreshes_order(tmp_path):
    mib = 1024 * 1024
    raw = PNG[:8] + bytes(4 * mib - len(PNG)) + PNG[8:]
    cache = images.ImageCache(tmp_path, transport=lambda *a: dict(status=200, body=raw))
    for name in 'abac':
        assert get(cache, name) == raw
    assert cache._hot_bytes == 8 * mib
    assert list(cache._hot) == [target(cache, name) for name in 'ac']
    cache.transport = lambda *a: pytest.fail('expected a disk hit')
    assert get(cache, 'b') == raw
    assert list(cache._hot) == [target(cache, name) for name in 'cb']
    assert cache._hot_bytes == 8 * mib


def test_playback_pressure_drops_only_idle_duplicate_artwork(tmp_path):
    cache = images.ImageCache(tmp_path, transport=fetch)
    for name in 'ab':
        assert get(cache, name) == PNG
    cache.inflight['c'] = images._Flight()
    cache.release_hot()
    assert cache._hot_bytes == 2 * len(PNG)
    del cache.inflight['c']
    cache.release_hot()
    assert not cache._hot and cache._hot_bytes == 0
    assert list(cache._disk.files) == [target(cache, name) for name in 'ab']
    assert cache._disk.size == 2 * len(PNG) and not cache._disk.dirty
    cache.transport = lambda *args: pytest.fail('cached images are still on disk')
    assert get(cache, 'a') == PNG and cache._hot_bytes == len(PNG)


def test_overwrite_deletion_and_restart_preserve_exact_quota(tmp_path):
    large = PNG[:8] + bytes(len(PNG)) + PNG[8:]

    def start():
        return images.ImageCache(tmp_path, transport=fetch, max_files=3, max_bytes=3 * len(PNG))

    cache = start()
    for name in 'abc':
        assert get(cache, name) == PNG
    cache._store(target(cache, 'b'), large, time.monotonic() + 2)
    assert get(cache, 'b') == large
    assert cache._disk.size == 3 * len(PNG)
    assert not target(cache, 'a').exists()
    cache._store(target(cache, 'b'), PNG, time.monotonic() + 2)
    assert cache._disk.size == 2 * len(PNG)
    target(cache, 'b').unlink()
    assert get(cache, 'b') == PNG and target(cache, 'b').exists()
    assert get(cache, 'a') == PNG
    del cache
    cache = start()
    assert get(cache, 'b') == PNG and get(cache, 'd') == PNG
    assert target(cache, 'b').exists()
    assert cache._disk.size == sum(p.stat().st_size for p in tmp_path.iterdir()) == 3 * len(PNG)


def test_observe_external_replacement_corruption_and_changed_directory(tmp_path):
    root = tmp_path / 'images'
    cache = images.ImageCache(root, transport=fetch)
    assert get(cache, 'a') == PNG
    path = target(cache, 'a')
    replacement = tmp_path / 'new'
    other = PNG[:8] + b'x' + PNG[9:]
    replacement.write_bytes(other)
    os.replace(replacement, path)
    assert get(cache, 'a') == other
    path.write_bytes(b'bad')
    assert get(cache, 'a') == PNG and path.read_bytes() == PNG
    root.rename(tmp_path / 'old')
    root.mkdir()
    path.write_bytes(other)
    assert get(cache, 'a') == PNG and path.read_bytes() == other


def test_resized_file_is_recounted_and_linked_files_are_never_served_or_removed(tmp_path):
    cache = images.ImageCache(tmp_path, transport=fetch, max_bytes=2 * len(PNG))
    assert get(cache, 'a') == PNG
    large = PNG[:8] + bytes(len(PNG)) + PNG[8:]
    target(cache, 'a').write_bytes(large)
    assert get(cache, 'a') == large
    assert get(cache, 'b') == PNG
    assert not target(cache, 'a').exists()
    alias = tmp_path / 'foreign'
    alias.write_bytes(large)
    os.link(alias, target(cache, 'c'))
    assert get(cache, 'c') == PNG and get(cache, 'd') == PNG
    assert alias.samefile(target(cache, 'c')) and alias.read_bytes() == large
    assert cache._disk.size == 2 * len(PNG)


def test_expired_or_cancelled_service_cannot_serve_hot_bytes(tmp_path):
    cache = images.ImageCache(tmp_path, transport=fetch)
    assert get(cache, 'a') == PNG
    with pytest.raises(images.MetadataError, match='TIMEOUT'):
        cache.get('/t/p/w342/a.png', time.monotonic() - 1)
    cache.stopped.set()
    with pytest.raises(images.MetadataError, match='CANCELLED'):
        get(cache, 'a')


def test_listener_handoff_shares_accounting_during_concurrent_writes(tmp_path):
    caches = [images.ImageCache(tmp_path, transport=fetch, max_files=4) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda n: get(caches[n % 2], n), range(32)))
    assert results == [PNG] * 32
    assert len(list(tmp_path.iterdir())) == 4
    assert all(cache._disk.size == len(PNG) * 4 for cache in caches)


def test_failed_replace_is_not_counted_and_retry_uses_free_space(tmp_path, monkeypatch):
    cache = images.ImageCache(tmp_path, transport=fetch, max_files=1)
    get(cache, 'a')
    with monkeypatch.context() as scoped:
        def denied(*args):
            raise PermissionError()
        scoped.setattr(os, 'replace', denied)
        assert get(cache, 'b') == PNG
    assert cache._disk.size == cache._hot_bytes == 0 and not list(tmp_path.iterdir())
    assert get(cache, 'b') == PNG and target(cache, 'b').exists()


def test_zero_files_does_not_publish_or_cache_an_image(tmp_path):
    cache = images.ImageCache(tmp_path, transport=fetch, max_files=0)
    assert get(cache, 'a') == PNG
    assert not cache._hot and not list(tmp_path.iterdir())


def test_control_and_cancellable_directory_never_consult_system_proxies(tmp_path, monkeypatch):
    def forbidden(*args):
        pytest.fail('system proxy lookup in loopback control')
    monkeypatch.setenv('http_proxy', 'http://127.0.0.1:1')
    monkeypatch.setenv('no_proxy', '')
    monkeypatch.setattr(request, 'getproxies', forbidden)
    monkeypatch.setattr(request, 'proxy_bypass', forbidden)
    server = runtime.Runtime(lambda action, body: action, tmp_path / 'runtime.json')
    server.start()
    try:
        call = runtime.bind_call(server.path)
        assert call('status', {}) == 'status'
        assert call('library_directory', {}, cancelled=lambda: False) == 'library_directory'
    finally:
        server.close()
