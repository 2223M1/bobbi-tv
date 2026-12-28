import base64
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from threading import Event
import time
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'addons/script.module.bobbi.core/lib'))
from bobbi_core.image_cache import ImageCache, ImageService, image_path, image_url, MetadataError

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aT1cAAAAASUVORK5CYII=')


def test_helper_only_reads_local_configuration_never_fetches(tmp_path, monkeypatch):
    import bobbi_core.image_cache as module
    monkeypatch.setattr(module, 'fetch', lambda *a,**k:pytest.fail('No GUI network'))
    assert image_url('/poster.jpg', 'w342', tmp_path) == 'https://image.tmdb.org/t/p/w342/poster.jpg'
    (tmp_path/'image-runtime.json').write_text(json.dumps(dict(port=12345, token='a'*64)))
    assert image_url('/poster.jpg', 'w342', tmp_path) == 'http://127.0.0.1:12345/art/'+'a'*64+'/w342/poster.jpg'
    assert image_url('http://image.tmdb.org/t/p/w500/poster.jpg','w342',tmp_path).endswith('/w342/poster.jpg')
    assert image_url('https://other.example/art.jpg','w342',tmp_path) == 'https://other.example/art.jpg'


@pytest.mark.parametrize('value', ['//foreign/a.jpg','https://image.tmdb.org.evil/t/p/w342/a.jpg',
    'https://user@image.tmdb.org/t/p/w342/a.jpg','https://image.tmdb.org/t/p/w342/a.jpg?api_key=forbidden',
    'https://image.tmdb.org/t/p/w342/../secret','https://image.tmdb.org:444/t/p/w342/a.jpg'])
def test_only_bounded_keyless_tmdb_image_paths(value):
    with pytest.raises(ValueError):
        image_path(value)


def test_success_cache_is_offline_and_keeps_original_bytes(tmp_path):
    calls = []
    def fetch(url, deadline, cancelled):
        calls.append(url)
        return dict(status=200, body=PNG)
    cache = ImageCache(tmp_path, transport=fetch)
    expected = (PNG, 'image/png')
    assert cache.get('/t/p/w342/a.png', time.monotonic()+1) == expected
    cache.transport = lambda *a:pytest.fail('Disk cache must work offline')
    assert cache.get('/t/p/w342/a.png', time.monotonic()+1) == expected
    assert calls == ['https://image.tmdb.org/t/p/w342/a.png']
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.parametrize('result', [dict(status=403,body=PNG),dict(status=200,body=b'<html>error'),dict(status=200,body=PNG[:-4])])
def test_failure_never_becomes_cached_art_and_cools_down(tmp_path, result):
    calls = []
    cache = ImageCache(tmp_path, transport=lambda *a:(calls.append(1),result)[1])
    with pytest.raises(MetadataError):
        cache.get('/t/p/w342/a.png',time.monotonic()+1)
    with pytest.raises(MetadataError,match='COOLDOWN'):
        cache.get('/t/p/w342/a.png',time.monotonic()+1)
    assert calls == [1] and not list(tmp_path.iterdir())


def test_same_image_is_single_flight(tmp_path):
    entered, release, calls = Event(), Event(), []
    def fetch(*args):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        return dict(status=200,body=PNG)
    cache = ImageCache(tmp_path,transport=fetch)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first=pool.submit(cache.get,'/t/p/w342/a.png',time.monotonic()+3)
        assert entered.wait(1)
        second=pool.submit(cache.get,'/t/p/w342/a.png',time.monotonic()+3)
        release.set()
        assert first.result() == second.result() == (PNG,'image/png')
    assert calls == [1]


def test_quota_evicts_only_owned_cache_images(tmp_path):
    (tmp_path/'do-not-touch.txt').write_text('unrelated')
    cache=ImageCache(tmp_path,transport=lambda *a:dict(status=200,body=PNG),max_files=2,max_bytes=len(PNG)*2)
    for name in ('one','two','three'):
        cache.get('/t/p/w342/'+name+'.png',time.monotonic()+1)
    assert len(list(tmp_path.glob('*.png'))) == 2
    assert (tmp_path/'do-not-touch.txt').read_text() == 'unrelated'


def test_shutdown_or_deadline_cannot_publish_late_bytes(tmp_path):
    stop=Event()
    def fetch(*a):
        stop.set()
        return dict(status=200,body=PNG)
    cache=ImageCache(tmp_path,stopped=stop,transport=fetch)
    with pytest.raises(MetadataError,match='CANCELLED'):
        cache.get('/t/p/w342/a.png',time.monotonic()+1)
    assert not list(tmp_path.iterdir()) and not cache.failures


def test_queue_expiry_does_not_blacklist_an_untried_image(tmp_path):
    calls, reports = [], []
    cache = ImageCache(tmp_path, report=reports.append,
        transport=lambda *a: (calls.append(1), dict(status=200, body=PNG))[1])
    path = '/t/p/w342/wait.png'
    for _ in range(6):
        assert cache.downloads.acquire(False)
    try:
        with pytest.raises(MetadataError, match='TIMEOUT'):
            cache.get(path, time.monotonic() + .1)
        assert not calls and not cache.failures and not cache.inflight
        assert reports == ['IMAGE_QUEUE_TIMEOUT']
    finally:
        for _ in range(6):
            cache.downloads.release()
    assert cache.get(path, time.monotonic() + 1) == (PNG, 'image/png')
    assert calls == [1]


@pytest.mark.parametrize('stage', ['CANCELLED', 'TIMEOUT', 'HTTP_503', 'TLS'])
def test_only_an_upstream_failure_cools_the_image(tmp_path, stage):
    calls = []
    def fetch(*args):
        calls.append(1)
        if len(calls) == 1:
            raise MetadataError(stage)
        return dict(status=200, body=PNG)
    cache = ImageCache(tmp_path, transport=fetch)
    path = '/t/p/w342/poster.png'
    with pytest.raises(MetadataError, match=stage):
        cache.get(path, time.monotonic()+1)
    if stage == 'CANCELLED':
        assert cache.get(path, time.monotonic()+1) == (PNG, 'image/png')
        assert calls == [1, 1]
    else:
        with pytest.raises(MetadataError, match='COOLDOWN'):
            cache.get(path, time.monotonic()+1)
        assert calls == [1]


def test_ended_service_never_returns_a_late_disk_hit(tmp_path, monkeypatch):
    cache = ImageCache(tmp_path, transport=lambda *a: pytest.fail('unexpected network'))
    def slow_read(target):
        cache.stopped.set()
        return PNG, 'image/png'
    monkeypatch.setattr(cache, '_cached', slow_read)
    with pytest.raises(MetadataError, match='CANCELLED'):
        cache.get('/t/p/w342/poster.png', time.monotonic()+1)
    assert not cache.failures


def test_loopback_503_causes_are_distinct_bounded_and_private(tmp_path):
    reports = []
    def denied(*args):
        raise ValueError('private account and server details')
    service = ImageService(tmp_path, report=reports.append, private_art=denied,
        transport=lambda *a: dict(status=503, body=b''))
    opener = build_opener(ProxyHandler({}))
    service.start()
    public = image_url('/poster.png', 'w342', tmp_path)
    private = 'http://127.0.0.1:%d/emby-art/sensitive' % service.server.server_port
    def refused(url):
        with pytest.raises(HTTPError) as response:
            opener.open(url, timeout=2)
        with response.value as error:
            assert error.code == 503 and error.headers['Cache-Control'] == 'no-store'
            assert not error.read()
    try:
        refused(public)
        refused(public)
        refused(public)
        refused(private)
        for _ in range(6):
            assert service.cache.downloads.acquire(timeout=1)
        try:
            refused(private)
        finally:
            for _ in range(6):
                service.cache.downloads.release()
        for _ in range(32):
            assert service.server.slots.acquire(timeout=1)
        try:
            refused(public)
        finally:
            for _ in range(32):
                service.server.slots.release()
    finally:
        service.close()
    assert reports == ['IMAGE_HTTP_503', 'IMAGE_COOLDOWN', 'IMAGE_PRIVATE_UNAVAILABLE',
                       'IMAGE_PRIVATE_BUSY', 'IMAGE_LISTENER_BUSY']


@pytest.mark.parametrize('idle', [True, False])
def test_full_listener_bounds_its_read_and_replies_without_opening_a_worker(tmp_path, idle):
    import socket
    from unittest.mock import Mock
    service = ImageService(tmp_path, transport=lambda *a: pytest.fail('unexpected network'))
    request = Mock()
    if idle:
        request.recv.side_effect = socket.timeout()
    try:
        for _ in range(32):
            assert service.server.slots.acquire(False)
        service.server.process_request(request, ('127.0.0.1', 50000))
        request.recv.assert_called_once_with(8192)
        assert sum(call.args[0] for call in request.settimeout.call_args_list) <= .1
        assert request.sendall.call_args.args[0].startswith(b'HTTP/1.1 503 ')
        request.shutdown.assert_called_once_with(socket.SHUT_WR)
        request.close.assert_called_once()
        assert not service.server.slots.acquire(False)
    finally:
        service.close()


def test_storage_timeout_is_local_and_failed_reporting_preserves_retry(tmp_path, monkeypatch):
    reports = []
    def report(code):
        reports.append(code)
        raise RuntimeError('reporter unavailable')
    cache = ImageCache(tmp_path, report=report, transport=lambda *a: dict(status=200, body=PNG))
    path = '/t/p/w342/storage.png'
    with monkeypatch.context() as scoped:
        def timeout(*args):
            raise MetadataError('TIMEOUT')
        scoped.setattr(cache, '_store', timeout)
        with pytest.raises(MetadataError, match='TIMEOUT'):
            cache.get(path, time.monotonic()+1)
    assert reports == ['IMAGE_STORE_TIMEOUT'] and not cache.failures
    assert cache.get(path, time.monotonic()+1) == (PNG, 'image/png')


def test_private_art_cancelled_during_fetch_cannot_serve_late_bytes(tmp_path):
    reports = []
    def fetch(*args):
        service.stop.set()
        return PNG, 'image/png'
    service = ImageService(tmp_path, report=reports.append, private_art=fetch)
    service.start()
    try:
        private = 'http://127.0.0.1:%d/emby-art/private' % service.server.server_port
        with pytest.raises(HTTPError) as response:
            build_opener(ProxyHandler({})).open(private, timeout=2)
        with response.value as error:
            assert error.code == 503 and not error.read()
        assert reports == ['IMAGE_CANCELLED'] and not service.cache.failures
    finally:
        service.close()


def test_loopback_service_has_readonly_scope_and_requires_exact_host_token_path(tmp_path):
    calls=[]
    service=ImageService(tmp_path,transport=lambda url,*a:(calls.append(url),dict(status=200,body=PNG))[1])
    service.start()
    opener=build_opener(ProxyHandler({}))
    try:
        url=image_url('/test.png','w342',tmp_path)
        with opener.open(url,timeout=2) as response:
            assert response.read() == PNG and response.headers['Content-Type']=='image/png'
        with opener.open(url,timeout=2) as response:
            assert response.read() == PNG
        for bad in (url.replace(service.server.token,'b'*64),url.replace('/w342/test.png','/../../control'),
                    url+'?url=https://foreign.invalid/a'):
            with pytest.raises(HTTPError):
                opener.open(bad,timeout=2)
        with pytest.raises(HTTPError) as rejected:
            opener.open(Request(url,headers={'Host':'foreign.invalid'}),timeout=2)
        assert rejected.value.code == 403
        assert calls == ['https://image.tmdb.org/t/p/w342/test.png']
    finally:
        service.close()
    assert not (tmp_path/'image-runtime.json').exists()
    assert list((tmp_path/'images').glob('*.png'))


def test_old_service_cannot_remove_new_registration(tmp_path):
    service=ImageService(tmp_path)
    service.start()
    replacement=dict(port=12345,token='c'*64)
    (tmp_path/'image-runtime.json').write_text(json.dumps(replacement))
    service.close()
    assert json.loads((tmp_path/'image-runtime.json').read_text()) == replacement


def test_restart_keeps_art_url_identity_and_kodi_texture_cache(tmp_path):
    first=ImageService(tmp_path,transport=lambda *a:dict(status=200,body=PNG))
    first.start()
    original=image_url('/test.png','w342',tmp_path)
    with build_opener(ProxyHandler({})).open(original,timeout=2) as response:
        assert response.read()==PNG
    first.close()
    second=ImageService(tmp_path,transport=lambda *a:dict(status=200,body=PNG))
    second.start()
    try:
        assert image_url('/test.png','w342',tmp_path)==original
        with build_opener(ProxyHandler({})).open(original,timeout=2) as response:
            assert response.read()==PNG
    finally:second.close()


def test_same_token_relocated_service_is_not_removed_by_old_close(tmp_path):
    first=ImageService(tmp_path);first.start()
    second=ImageService(tmp_path);second.start()
    try:
        assert first.server.token==second.server.token
        assert first.server.server_port!=second.server.server_port
        first.close()
        assert json.loads((tmp_path/'image-runtime.json').read_text())['port']==second.server.server_port
    finally:
        first.close();second.close()


def test_old_local_art_is_rebound_without_allowing_arbitrary_loopback_paths(tmp_path):
    (tmp_path/'image-runtime.json').write_text(json.dumps(dict(port=12345,token='b'*64)))
    old='http://127.0.0.1:54321/art/'+'a'*64+'/w342/poster.jpg'
    assert image_url(old,root=tmp_path)=='http://127.0.0.1:12345/art/'+'b'*64+'/w342/poster.jpg'
    assert image_url('http://127.0.0.1:54321/control',root=tmp_path)=='http://127.0.0.1:54321/control'


def test_cached_poster_is_not_refused_behind_four_slow_misses(tmp_path):
    from threading import Lock
    entered,release,lock=Event(),Event(),Lock()
    count=[0]
    def fetch(url,*args):
        if 'hot.png' not in url:
            with lock:
                count[0]+=1
                if count[0]>=4:entered.set()
            assert release.wait(3)
        return dict(status=200,body=PNG)
    service=ImageService(tmp_path,transport=fetch)
    service.start()
    service.cache.get('/t/p/w342/hot.png',time.monotonic()+1)
    def get(name):
        with build_opener(ProxyHandler({})).open(image_url('/'+name+'.png','w342',tmp_path),timeout=4) as response:
            return response.read()
    try:
        with ThreadPoolExecutor(max_workers=5) as pool:
            futures=[pool.submit(get,'cold'+str(n)) for n in range(4)]
            assert entered.wait(1)
            try:
                assert pool.submit(get,'hot').result(timeout=1)==PNG
            finally:release.set()
            assert all(f.result()==PNG for f in futures)
    finally:
        release.set();service.close()
