"""Exercise the real PhoneManagement gate and subtitle file lifecycle."""
from concurrent.futures import ThreadPoolExecutor
import base64
from hashlib import sha256
import importlib
import importlib.util
from io import BytesIO
from pathlib import Path
import sys
from threading import Event
from types import ModuleType

import pytest


ROOT = Path(__file__).resolve().parents[1]
SOURCE = 'addons/plugin.video.bobbi/lib/services/phone_management.py'
SUBTITLE = b'1\n00:00:00,000 --> 00:00:01,250\nHello\n\n'
TARGET, FIRST, OTHER = 'a' * 32, 'b' * 32, 'c' * 32


@pytest.fixture
def phone(monkeypatch, tmp_path):
    for relative in ('script.module.bobbi.core/lib', 'script.module.bobbi.platform/lib', 'plugin.video.bobbi'):
        monkeypatch.syspath_prepend(str(ROOT / 'addons' / relative))
    # Supply just the Kodi settings shim used by subtitle_server, not a mock
    # writer or part of the production pairing / authorization implementation.
    kodi = ModuleType('lib.utils.kodi.utils')
    kodi.ADDON_PROFILE_PATH = str(tmp_path)
    kodi.kodilog = lambda *_: None
    monkeypatch.setitem(sys.modules, kodi.__name__, kodi)
    selected = ROOT / SOURCE
    spec = importlib.util.spec_from_file_location('lib.services.phone_management', selected)
    pm = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, pm)
    spec.loader.exec_module(pm)

    class Profile:
        def root(self, component):
            return tmp_path / component

        def require_current(self):
            pass

        def is_current(self):
            return True

    origin = 'http://127.0.0.1:18065'
    manager = pm.PhoneManagement({'local_scope': 'subtitle_upload', 'target_id': TARGET,
                                  'source_key': 'film-a'}, origin, scopes=pm.SUBTITLE_UPLOAD_SCOPES,
                                 profile_binding=Profile(), target_current=lambda: True)
    headers = {'Host': manager.host, 'Origin': manager.origin}
    desc, cookie = manager.handle('/manage/api/pair', headers, pm.encode({'code': manager.pairing_url.split('#')[1]}))
    headers.update({'Cookie': cookie.split(';')[0], 'X-Bobbi-CSRF': desc['csrf']})

    def command(action, **data):
        if action == 'multipart':
            body = (b'--movie\r\nContent-Disposition: form-data; name="file"; filename="Other.srt"\r\n\r\n'
                    + SUBTITLE + b'\r\n--movie--\r\n')
            return manager.handle_subtitle_multipart({
                **headers, 'Content-Type': 'multipart/form-data; boundary=movie',
                'Content-Length': str(len(body))}, BytesIO(body))[0]
        return manager.handle('/manage/api', headers,
                              pm.encode({'action': 'subtitle_upload_' + action, 'params': data}))[0]

    def stage(uid):
        command('begin', upload_id=uid, file_name='Test.srt', total_bytes=len(SUBTITLE),
                sha256=sha256(SUBTITLE).hexdigest(), target_id=TARGET)
        command('chunk', upload_id=uid, offset=0, data_b64=base64.b64encode(SUBTITLE).decode('ascii'))
        return Path(manager._staged_subtitle['path'])

    return manager, command, stage, pm.PhoneError


def assert_missing(command, error, action, uid):
    with pytest.raises(error, match='^UPLOAD_NOT_FOUND$') as missing:
        command(action, upload_id=uid)
    assert missing.value.status == 404


def test_valid_cancel_removes_staging_and_repeat_cannot_commit(phone):
    _, command, stage, error = phone
    temp = stage(FIRST)
    assert temp.is_file()
    assert command('cancel', upload_id=FIRST) == {'state': 'idle', 'target_id': TARGET, 'cancelled': True}
    assert not temp.exists()
    assert_missing(command, error, 'cancel', FIRST)
    assert_missing(command, error, 'commit', FIRST)


def test_late_cancel_cannot_remove_newer_receiving_upload(phone):
    _, command, stage, error = phone
    stage(FIRST)
    temp = stage(OTHER)
    with pytest.raises(error, match='^UPLOAD_NOT_FOUND$'):
        try:
            command('cancel', upload_id=FIRST)
        finally:
            assert temp.read_bytes() == SUBTITLE
    assert temp.read_bytes() == SUBTITLE
    assert command('status')['upload_id'] == OTHER
    assert command('commit', upload_id=OTHER)['committed'] is True


@pytest.mark.parametrize('cancel_id', [FIRST, OTHER])
def test_cancel_after_commit_leaves_file_consumable_by_original_target(phone, cancel_id):
    manager, command, stage, error = phone
    stage(FIRST)
    assert command('commit', upload_id=FIRST)['committed'] is True
    path = Path(manager.committed_subtitle['path'])
    with pytest.raises(error, match='^UPLOAD_NOT_FOUND$'):
        try:
            command('cancel', upload_id=cancel_id)
        finally:
            assert path.is_file()
    assert command('status')['state'] == 'committed'
    assert manager.consume_committed_subtitle(TARGET, 'film-a')['path'] == str(path)
    assert path.read_bytes() == SUBTITLE


@pytest.mark.parametrize('first', ['chunked', 'multipart'])
@pytest.mark.parametrize('second', ['chunked', 'multipart'])
def test_second_tab_cannot_replace_a_subtitle_waiting_for_tv(phone, first, second):
    manager, command, stage, error = phone
    if first == 'chunked':
        stage(FIRST)
        command('commit', upload_id=FIRST)
    else:
        command('multipart')
    original = command('status')
    path = Path(manager.committed_subtitle['path'])
    with pytest.raises(error, match='^SUBTITLE_PENDING$') as pending:
        stage(OTHER) if second == 'chunked' else command('multipart')
    assert pending.value.status == 409
    assert_missing(command, error, 'cancel', OTHER)
    assert command('status') == original
    assert manager.consume_committed_subtitle(TARGET, 'film-a')['path'] == str(path)
    assert path.read_bytes() == SUBTITLE
    assert manager.consume_committed_subtitle(TARGET, 'film-a') is None


def test_cancel_waiting_on_inflight_commit_does_not_undo_tv_handoff(phone, monkeypatch):
    manager, command, stage, error = phone
    stage(FIRST)
    subtitle = importlib.import_module('lib.services.subtitle_server')
    store = subtitle.store_validated_subtitle
    commit_locked, complete_commit, cancelling = Event(), Event(), Event()

    def hold(*args):
        commit_locked.set()
        assert complete_commit.wait(5)
        return store(*args)

    def cancel():
        cancelling.set()
        assert_missing(command, error, 'cancel', FIRST)

    monkeypatch.setattr(subtitle, 'store_validated_subtitle', hold)
    with ThreadPoolExecutor(max_workers=2) as executor:
        committing = executor.submit(command, 'commit', upload_id=FIRST)
        try:
            assert commit_locked.wait(5)
            pending = executor.submit(cancel)
            assert cancelling.wait(5)
            assert not pending.done()
        finally:
            complete_commit.set()
        assert committing.result(timeout=5)['committed'] is True
        pending.result(timeout=5)
    assert manager.consume_committed_subtitle(TARGET, 'film-a') is not None
