import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
for addon in ('script.module.bobbi.core', 'plugin.video.bobbi'):
    path = ROOT / 'addons' / addon
    sys.path.insert(0, str(path / 'lib' if addon.startswith('script') else path))


def test_actual_portable_service_entrypoint_with_empty_profile(tmp_path):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([
        str(ROOT / 'addons/script.module.bobbi.platform/lib'),
        str(ROOT / 'addons/script.module.bobbi.core/lib'), str(ROOT / 'addons/plugin.video.bobbi')]))
    script = '''import sys, types
from pathlib import Path
class Monitor:
 def __init__(self): self.n=0
 def abortRequested(self): return False
 def waitForAbort(self, seconds): self.n+=1; return self.n>1
class Player:
 def isPlaying(self): return False
 def isPlayingVideo(self): return False
xbmc=types.SimpleNamespace(Monitor=Monitor,Player=Player,getGlobalIdleTime=lambda:0,
 log=lambda *a:None,LOGINFO=1)
sys.modules['xbmc']=xbmc
sys.modules['xbmcvfs']=types.SimpleNamespace(translatePath=lambda p:str(Path(sys.argv[1])/p.split('/')[-1]))
from lib.portable_runtime import main
main(xbmc.Monitor())
assert 'lib.native_player' not in sys.modules
assert 'bobbi_core.preparation_host' not in sys.modules
assert 'bobbi_platform.native_engine' not in sys.modules
assert not list(Path(sys.argv[1]).rglob('runtime.json'))
'''
    subprocess.run([sys.executable, '-B', '-c', script, str(tmp_path)], env=env, check=True, timeout=10)


def module(name):
    path = ROOT / 'addons/plugin.video.bobbi/lib/clients/tmdb' / (name + '.py')
    spec = importlib.util.spec_from_file_location('portable_test_' + name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


@pytest.mark.parametrize('name', ['frontend-metadata', 'season-cards'])
def test_card_queue_lock_uses_real_portable_exclusion(tmp_path, name):
    from lib.clients.tmdb.metadata_queue import MetadataQueue
    from bobbi_platform.paths import ProfileBinding
    profile = [tmp_path / 'A']
    queue = MetadataQueue(name, ProfileBinding(lambda addon: profile[0] / addon))
    with queue.lock('queue') as first:
        assert first
        assert queue.replace(['tv:123'])
        with queue.lock('queue') as second:
            assert second is False
    with queue.lock('queue') as available:
        assert available
        profile[0] = tmp_path / 'B'
        assert not queue.replace(['tv:456'])
    assert queue.read(1024) == ['tv:123']
    assert not profile[0].exists()
    profile[0] = tmp_path / 'A'
    with queue.lock('worker') as revoked:
        assert revoked is False


class Cache:
    def __init__(self):
        self.data = {}
    def get(self, key):
        return self.data.get(key)
    def set(self, key, data, expires):
        self.data[key] = data


def test_detail_refresh_with_cross_interpreter_lease_works_on_windows(tmp_path):
    target = module('detail_cache')
    expected = dict(id=1, name='Fixture', seasons=[{'season_number': 1}])
    assert target.get('tv_details', {'id': 1}, 'zh', Cache(), lambda _: expected,
                      lock_root=tmp_path) == expected


def test_search_admission_uses_explicit_profile_not_global_storage(tmp_path):
    from bobbi_core.search_admission import try_acquire
    first = None
    try:
        first = try_acquire(tmp_path / 'search-admission')
        assert first is not None
        assert (tmp_path / 'search-admission/active.lock').is_file()
        assert try_acquire(tmp_path / 'search-admission') is None
    finally:
        if first:
            first.release()
