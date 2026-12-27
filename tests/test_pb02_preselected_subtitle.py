"""Preselected files on the production stock source picker and one-shot handoff."""
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

from bobbi_core import manual_subtitle
from bobbi_platform import paths
from test_portable_picker import picker, source
from test_standard_product import product, selected, handoff, track_table

PLUGIN = Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'


def _load_subtitle_server(tmp_path, monkeypatch):
    utils = ModuleType('lib.utils.kodi.utils')
    utils.ADDON_PROFILE_PATH = str(tmp_path)
    utils.kodilog = lambda *a, **k: None
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', utils)
    spec = importlib.util.spec_from_file_location(
        'pb02_subtitle_server', PLUGIN / 'lib/services/subtitle_server.py'
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_paired_phone_upload_cancel_and_late_upload_isolation(tmp_path, monkeypatch):
    """PhoneManagement paired upload: committed subtitle works when scoped, and discards on cancel/switch."""
    monkeypatch.syspath_prepend(str(PLUGIN))
    monkeypatch.setitem(sys.modules, 'lib.services.subtitle_server', _load_subtitle_server(tmp_path, monkeypatch))
    pm_mod = importlib.import_module('lib.services.phone_management')
    from bobbi_platform.paths import ProfileBinding

    binding = ProfileBinding(lambda addon='plugin.video.bobbi': tmp_path / addon)
    target_a = 'a' * 32
    target_b = 'b' * 32
    still_ok = [True]

    manager = pm_mod.PhoneManagement(
        {'local_scope': 'subtitle_upload', 'target_id': target_a, 'source_key': 'src:A', 'title': 'Movie A'},
        'http://127.0.0.1:8081',
        scopes=pm_mod.SUBTITLE_UPLOAD_SCOPES,
        profile_binding=binding,
        target_current=lambda: still_ok[0],
    )
    # Pair session & commit a subtitle through real PhoneManagement handle() API
    pair_body, pair_cookie = manager.handle(
        '/manage/api/pair',
        {'Host': '127.0.0.1:8081', 'Origin': 'http://127.0.0.1:8081'},
        json.dumps({'code': manager._challenge}).encode('utf-8'),
    )
    csrf = pair_body['csrf']
    hdrs = {
        'Host': '127.0.0.1:8081',
        'Origin': 'http://127.0.0.1:8081',
        'Cookie': pair_cookie.split(';', 1)[0],
        'X-Bobbi-CSRF': csrf,
    }
    import base64
    raw = '1\n00:00:01,000 --> 00:00:02,000\n手机上传测试\n'.encode('utf-8')
    uid = 'f' * 32
    manager.handle('/manage/api', hdrs, json.dumps({
        'action': 'subtitle_upload_begin',
        'params': {
            'upload_id': uid,
            'target_id': target_a,
            'file_name': 'phone.srt',
            'total_bytes': len(raw),
            'sha256': hashlib.sha256(raw).hexdigest(),
        },
    }).encode('utf-8'))
    manager.handle('/manage/api', hdrs, json.dumps({
        'action': 'subtitle_upload_chunk',
        'params': {'upload_id': uid, 'offset': 0, 'data_b64': base64.b64encode(raw).decode('ascii')},
    }).encode('utf-8'))
    manager.handle('/manage/api', hdrs, json.dumps({
        'action': 'subtitle_upload_commit',
        'params': {'upload_id': uid},
    }).encode('utf-8'))
    assert manager.committed_subtitle is not None
    committed_path = Path(manager.committed_subtitle['path'])
    assert committed_path.is_file()

    # Late upload / switch to Movie B: target_current flips False -> consume fails and unlinks file!
    still_ok[0] = False
    assert manager.consume_committed_subtitle(target_a, 'src:A') is None
    assert not committed_path.exists()
    with pytest.raises(pm_mod.PhoneError) as exc:
        manager.handle('/manage/api', hdrs, json.dumps({
            'action': 'subtitle_upload_status', 'params': {},
        }).encode('utf-8'))
    assert str(exc.value) == 'SUBTITLE_TARGET_CHANGED'
    assert exc.value.status == 409
    assert manager.consume_committed_subtitle(target_b, 'src:B') is None


@pytest.fixture
def local(tmp_path, monkeypatch):
    active = ['A']
    monkeypatch.setattr(paths, '_translated_profile_root', lambda addon: tmp_path / active[0] / addon)
    file = tmp_path / '字幕.srt'
    file.write_text("1\n00:00:00,100 --> 00:00:01,000\nSubtitle\n", encoding='utf8')
    return SimpleNamespace(path=file, active=active)


@pytest.mark.parametrize('origin', ['local', 'phone_upload'])
@pytest.mark.parametrize('source_type', ['Direct', 'Torrent'])
def test_picker_keeps_manual_file_only_for_one_final_playback(picker, local, origin, source_type, monkeypatch):
    chosen = source(type=source_type, infoHash='1'*40, title='Feature')
    window = picker.window([])
    if source_type == 'Torrent':
        monkeypatch.setattr(picker.module, 'resolve_torrent',
            lambda *a: ('f'*64, dict(url='http://127.0.0.1:10001/stream?index=1', file_id=1)))
    sent = []
    original = picker.module.call
    def observe(action, body):
        sent.append(body.get('operation'))
        return original(action, body)
    monkeypatch.setattr(picker.module, 'call', observe)
    def modal():
        picker.module.queue_selected(window, chosen, local_subtitle=str(local.path), local_subtitle_origin=origin)
    assert picker.module.manual_modal(window, modal)
    assert 'subtitle_start' not in sent and len(picker.opened) == 1
    data = picker.opened[0][-1][1]
    assert data['subtitles_path'] == [str(local.path)] and data['_manual_subtitles']
    assert window._standard_options['manual'].proof['origin'] == origin
    assert 'subtitles_path' not in window.item_information
    assert all('manual' not in k for k in window.item_information)
    window._selection_locked = False
    picker.module.queue_selected(window, source())
    assert window._standard_options['manual'] is None


@pytest.mark.parametrize('change', ['file', 'profile', 'request', 'account'])
def test_late_preselection_never_attaches_to_changed_source(picker, local, change):
    chosen = source()
    window = picker.window([])
    def resolver(_):
        if change == 'file':
            local.path.write_text('Changed', encoding='utf8')
        if change == 'profile':
            local.active[0] = 'B'
        if change == 'request':
            window.item_information['request_id'] = '0' * 32
        if change == 'account':
            window.item_information['_account']['epoch'] += 1
        return dict(url=chosen.url)
    window._ensure_playback_info = resolver
    visits = []
    def modal():
        if not visits:
            visits.append(1)
            picker.module.queue_selected(window, chosen, local_subtitle=str(local.path))
    assert not picker.module.manual_modal(window, modal)
    assert not picker.opened


def test_account_change_before_confirm_rejects_without_sending_select(picker, local):
    window = picker.window([])
    window._picker_account = dict(epoch=99, account_id='', authenticated=False)
    picker.module.queue_selected(window, source(), local_subtitle=str(local.path))
    assert not window._selection_locked and not window._pending_selection
    assert picker.actor.current is None


def test_wrong_owner_receipt_does_not_close_picker(picker, monkeypatch):
    window = picker.window([])
    monkeypatch.setattr(picker.module, 'call', lambda action, body: {'request_id':'0'*32})
    picker.module.queue_selected(window, source())
    assert not window._selection_locked and not window._pending_selection and not window.closed


@pytest.mark.parametrize('invalid', ['bad_request', 'other_account', 'age', 'size', 'digest', 'path', 'origin'])
def test_manual_file_checks_reject_unverifiable_inputs(local, invalid):
    account = dict(account_id='', epoch=42, authenticated=False)
    proof = manual_subtitle.create(str(local.path), 'a'*32, account_scope=account, now=100)
    assert manual_subtitle.checked(proof, 'a'*32, now=101, account_current=lambda a: a == account)
    if invalid == 'bad_request':
        proof['request_id'] = 'b'*32
    elif invalid == 'other_account':
        account['epoch'] += 1
    elif invalid == 'age':
        proof['issued_at'] = 999
    elif invalid == 'size':
        proof['bytes'] += 1
    elif invalid == 'digest':
        proof['sha256'] = '0'*64
    elif invalid == 'path':
        proof['path'] = 'https://remote.invalid/track.srt'
    else:
        proof['origin'] = []
    assert manual_subtitle.checked(proof, 'a'*32, now=101, account_current=lambda a: a == account) is None


def test_real_kodi_listitem_receives_one_path_and_manual_off_is_never_undone(product, local):
    from bobbi_platform.standard_subtitle_ui import SelectedSubtitle
    data = selected(product)
    choice = SelectedSubtitle(str(local.path), 'phone_upload', data['request_id'], data['_account'])
    choice.apply(data)
    item = handoff(product, data)
    assert item.subs == [str(local.path)]
    result = product.actor.dispatch(dict(operation='subtitle_start', request_id=data['request_id'], data=data))
    assert result == {'state': 'stale'}
    product.actor.player.onAVChange()
    product.actor.tick()
    assert not product.state.subtitles


def test_actual_immutable_publication_becomes_a_path_not_a_descriptor(product, track_table, tmp_path, monkeypatch):
    from bobbi_core.subtitle_candidates import publish
    from lib.services import subtitle_fallback
    host = product.actor.host
    host.check_profile = lambda: True
    host.subtitle_root = tmp_path / 'subtitle-browser'
    descriptor = publish(b'bounded user subtitle', '.srt', host.subtitle_root)
    provider = SimpleNamespace(candidate_current=lambda record: True,
        candidates=lambda *a, **kw: dict(file=descriptor, origin='assrt:test'))
    host.subtitle_candidates = lambda: provider
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.settings',
                        SimpleNamespace(subtitle_automation_enabled=lambda: True))
    monkeypatch.setitem(sys.modules, 'lib.utils.kodi.utils', SimpleNamespace(get_setting=lambda _: 'Chinese'))
    # The product fixture replaces the provider path. Restore just the real
    # discovery function, leaving Kodi, accounts and all IO providers isolated.
    spec = importlib.util.spec_from_file_location('stock_subtitle_discovery',
        PLUGIN / 'lib/services/standard_playback.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(product.module, 'discover', module.discover)
    data = selected(product)
    product.actor.session.next_loader = None
    product.actor.dispatch(dict(operation='subtitle_start', request_id=data['request_id'], data=data))
    item = handoff(product, data)
    assert not item.subs
    product.clock[0] += 2
    product.actor.tick()
    product.actor.subtitle_worker.join(1)
    product.actor.tick()
    product.actor.tick()
    assert product.state.subtitles == [descriptor['path']]
