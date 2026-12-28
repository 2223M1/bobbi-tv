"""Endpoint snapshots are local to one projection, never a service registry."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
from threading import Barrier
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons/script.module.bobbi.core/lib'))
from bobbi_core import artwork as core_images
from bobbi_platform import artwork as images


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    calls = []
    real = core_images._configuration
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(tmp_path)))
    monkeypatch.setattr(core_images, '_configuration', lambda path: (calls.append(path), real(path))[1])
    monkeypatch.setattr('socket.socket.connect', lambda *a, **kw: pytest.fail('No presentation HTTP'))
    def publish(port=12345, root=tmp_path):
        root.mkdir(exist_ok=True)
        (root / 'image-runtime.json').write_text(json.dumps(dict(port=port, token='a' * 64)))
    publish()
    return tmp_path, calls, publish


def test_non_tmdb_does_not_read_profile_or_configuration(endpoint, monkeypatch):
    _, calls, _ = endpoint
    monkeypatch.setattr(sys.modules['xbmcvfs'], 'translatePath', lambda _: pytest.fail('No profile access'))
    assert images.image_url('') == ''
    assert images.image_url(None) == ''
    assert images.image_url(12) == 12
    assert images.image_url('https://other.example/a.jpg') == 'https://other.example/a.jpg'
    assert calls == []


def test_nested_scope_reuses_and_exception_discards_snapshot(endpoint):
    _, calls, publish = endpoint
    with pytest.raises(RuntimeError):
        with images.image_batch():
            first = images.image_url('/p.jpg', 'w342')
            publish(23456)
            with images.image_batch():
                assert images.image_url('/p.jpg', 'w342') == first
            assert images.image_url('/p.jpg', 'w342') == first
            raise RuntimeError('renderer failed')
    assert len(calls) == 1
    assert ':23456/' in images.image_url('/p.jpg', 'w342')
    assert len(calls) == 2


@pytest.mark.parametrize('broken', ['missing', 'invalid', 'wrong_port', 'too_large', 'read_error'])
def test_failed_configuration_is_only_cached_for_current_projection(endpoint, broken, monkeypatch):
    root, calls, publish = endpoint
    config = root / 'image-runtime.json'
    if broken == 'missing': config.unlink()
    elif broken == 'invalid': config.write_text('{')
    elif broken == 'wrong_port': config.write_text(json.dumps(dict(port=True, token='a' * 64)))
    elif broken == 'too_large': config.write_text(' ' * 513)
    else:
        real = sys.modules['xbmcvfs'].translatePath
        monkeypatch.setattr(sys.modules['xbmcvfs'], 'translatePath', lambda _: (_ for _ in ()).throw(OSError('unavailable')))
    with images.image_batch():
        assert images.image_url('/p.jpg', 'w342') == 'https://image.tmdb.org/t/p/w342/p.jpg'
        publish()
        if broken == 'read_error': monkeypatch.setattr(sys.modules['xbmcvfs'], 'translatePath', real)
        assert images.image_url('/p.jpg', 'w342') == 'https://image.tmdb.org/t/p/w342/p.jpg'
    with images.image_batch():
        assert ':12345/' in images.image_url('/p.jpg', 'w342')
    assert len(calls) == (1 if broken == 'read_error' else 2)


def test_removal_and_corruption_never_survive_into_next_batch(endpoint):
    root, calls, publish = endpoint
    with images.image_batch(): assert ':12345/' in images.image_url('/p.jpg')
    (root / 'image-runtime.json').unlink()
    with images.image_batch(): assert images.image_url('/p.jpg').startswith('https://image.tmdb.org/')
    publish(23456)
    with images.image_batch(): assert ':23456/' in images.image_url('/p.jpg')
    (root / 'image-runtime.json').write_text('[]')
    with images.image_batch(): assert images.image_url('/p.jpg').startswith('https://image.tmdb.org/')
    assert len(calls) == 4


def test_explicit_profiles_stay_independent_and_fresh_inside_default_batch(endpoint):
    root, calls, publish = endpoint
    other = root / 'other'
    publish(23456, other)
    with images.image_batch():
        assert ':12345/' in images.image_url('/p.jpg')
        assert ':23456/' in images.image_url('/p.jpg', root=other)
        publish(34567, other)
        assert ':34567/' in images.image_url('/p.jpg', root=other)
        assert ':12345/' in images.image_url('/p.jpg')
    assert len(calls) == 3


def test_concurrent_renderer_does_not_inherit_another_thread_snapshot(endpoint):
    _, _, publish = endpoint
    barrier = Barrier(2)
    def first():
        with images.image_batch():
            before = images.image_url('/p.jpg')
            barrier.wait(timeout=2)
            barrier.wait(timeout=2)
            return before, images.image_url('/p.jpg')
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(first)
        barrier.wait(timeout=2)
        publish(23456)
        with images.image_batch(): assert ':23456/' in images.image_url('/p.jpg')
        barrier.wait(timeout=2)
        before, after = future.result(timeout=2)
    assert before == after and ':12345/' in before


def test_decorated_projection_refreshes_between_calls_and_preserves_return(endpoint):
    _, calls, publish = endpoint
    @images.image_batch()
    def render():
        return images.image_url('/p.jpg'), images.image_url('/q.jpg')
    assert all(':12345/' in value for value in render())
    publish(23456)
    assert all(':23456/' in value for value in render())
    assert len(calls) == 2


def test_profile_switch_drops_old_endpoint_without_retarget_or_aba(endpoint, monkeypatch):
    root, calls, publish = endpoint
    other = root / 'other'
    publish(23456, other)
    active = [root]
    monkeypatch.setattr(sys.modules['xbmcvfs'], 'translatePath', lambda _: str(active[0]))
    with images.image_batch():
        assert ':12345/' in images.image_url('/p.jpg')
        active[0] = other
        assert images.image_url('/p.jpg').startswith('https://image.tmdb.org/')
        active[0] = root
        assert images.image_url('/p.jpg').startswith('https://image.tmdb.org/')
    assert len(calls) == 1
    with images.image_batch():
        assert ':12345/' in images.image_url('/p.jpg')
    assert len(calls) == 2


def test_pure_projection_does_not_discover_any_profile(endpoint, monkeypatch):
    root, calls, _ = endpoint
    monkeypatch.setattr(sys.modules['xbmcvfs'], 'translatePath', lambda _: pytest.fail('environment lookup'))
    assert core_images.image_url('/p.jpg') == 'https://image.tmdb.org/t/p/original/p.jpg'
    with core_images.image_batch(root):
        assert ':12345/' in core_images.image_url('/p.jpg')
    assert len(calls) == 1


def test_rendering_a_poster_in_a_cold_interpreter_does_not_import_the_http_server():
    import subprocess
    root = Path(__file__).resolve().parents[1] / 'addons'
    script = """
import sys
sys.path[:0] = sys.argv[1:]
from bobbi_platform.artwork import image_batch, image_url
with image_batch():
    assert image_url('/p.jpg', 'w342') == 'https://image.tmdb.org/t/p/w342/p.jpg'
assert not {'http.server', 'bobbi_core.image_cache', 'bobbi_core.metadata_transport'} & sys.modules.keys()
"""
    subprocess.run([sys.executable, '-IB', '-c', script,
                    str(root / 'script.module.bobbi.platform/lib'),
                    str(root / 'script.module.bobbi.core/lib')], check=True)


def test_one_poster_and_backdrop_share_a_check_but_each_new_card_revalidates(endpoint):
    root, _, _ = endpoint
    answers = iter([True, False, True])
    checks = []

    def current():
        checks.append(1)
        return next(answers)

    with core_images.image_batch(root, is_current=current):
        one = core_images.poster_art('/movie.jpg', '/backdrop.jpg')
        assert len(checks) == 1
        assert all(v.startswith('http://127.0.0.1:12345/') for v in one.values())
        assert one['icon'] == one['thumb'] and one['poster'].endswith('/w342/movie.jpg')
        for _ in range(2):
            next_card = core_images.poster_art('/movie.jpg', '/backdrop.jpg')
            assert all(v.startswith('https://image.tmdb.org/') for v in next_card.values())
    assert len(checks) == 2


def test_poster_group_never_uses_the_local_endpoint_for_other_origins(endpoint):
    root, calls, _ = endpoint
    with core_images.image_batch(root, is_current=lambda: True):
        art = core_images.poster_art('https://example.org/cover.jpg', '//elsewhere/back.jpg')
    assert art == dict(poster='https://example.org/cover.jpg', icon='https://example.org/cover.jpg',
                       thumb='https://example.org/cover.jpg', fanart='//elsewhere/back.jpg')
    assert calls == []


@pytest.mark.parametrize('fault', ['absent', 'wrong_size', 'truncated', 'link', 'directory', 'bad_registration'])
def test_early_shelf_never_adopts_untrusted_cache_entries(endpoint, fault):
    import os
    from test_image_cache import PNG
    root, _, _ = endpoint
    registration = root / 'image-runtime.json'
    registration.unlink()
    folder = root / 'images'
    folder.mkdir()
    target = core_images.cache_path(folder, '/t/p/w342/a.png')
    if fault == 'wrong_size':
        core_images.cache_path(folder, '/t/p/w500/a.png').write_bytes(PNG)
    elif fault == 'truncated':
        target.write_bytes(PNG[:-4])
    elif fault == 'link':
        (root / 'other').write_bytes(PNG)
        os.link(root / 'other', target)
    elif fault == 'directory':
        target.mkdir()
    elif fault == 'bad_registration':
        target.write_bytes(PNG)
        registration.write_text('{')
    with images.image_batch(public_shelf=True):
        art = core_images.poster_art('/a.png', 'https://other.invalid/private.jpg')
        assert art['poster'] == 'https://image.tmdb.org/t/p/w342/a.png'
        assert art['fanart'] == 'https://other.invalid/private.jpg'


def test_early_shelf_checks_only_requested_files_and_rejects_profile_aba(endpoint, monkeypatch):
    from test_image_cache import PNG
    root, calls, _ = endpoint
    (root/'image-runtime.json').unlink()
    active = [root]
    other = root/'other'
    for profile in (root, other):
        folder = profile/'images'
        folder.mkdir(parents=True)
        core_images.cache_path(folder, '/t/p/w342/a.png').write_bytes(PNG)
    monkeypatch.setattr(sys.modules['xbmcvfs'], 'translatePath', lambda _: str(active[0]))
    monkeypatch.setattr('os.scandir', lambda *_: pytest.fail('no cache scan'))
    with images.image_batch(public_shelf=True):
        art = core_images.poster_art('/a.png')
        assert Path(art['poster']).parent == root/'images'
        assert art['thumb'] == 'https://image.tmdb.org/t/p/w185/a.png'
        for profile in (other, root):
            active[0] = profile
            assert core_images.poster_art('/a.png')['poster'].startswith('https://image.tmdb.org/')
    assert len(calls) == 1
