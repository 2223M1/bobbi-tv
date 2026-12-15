"""PB-02 regression tests: request-bound single-consumption pre-selected manual subtitles on CE native exact path."""
from __future__ import annotations

import ast
from copy import deepcopy
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import re
import sys
from threading import Event
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / 'addons/plugin.video.bobbi'
TORRENT_ADDON = ROOT / 'addons/plugin.video.bobbi.torrent'
CORE = ROOT / 'addons/script.module.bobbi.core/lib'
PLATFORM = ROOT / 'addons/script.module.bobbi.platform/lib'

for _p in (str(CORE), str(PLATFORM), str(TORRENT_ADDON / 'lib'), str(PLUGIN)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from bobbi_core import manual_subtitle
from bobbi_core import playback_request
from bobbi_core.playback_authority import PlaybackAuthority
from bobbi_core.playback_owner import PlaybackOwner
from bobbi_torrent.backend import BackendError
from bobbi_torrent.entry import execute as torrent_execute, parse_request as torrent_parse_request
from bobbi_torrent.owner import Owner as TorrentOwner

RID_A = 'a' * 32
RID_B = 'b' * 32
INFO_HASH = '1' * 40
MAGNET = 'magnet:?xt=urn:btih:' + INFO_HASH
ACCT_A = {'account_id': '115:' + 'a' * 64, 'epoch': 1, 'authenticated': True}
ACCT_B = {'account_id': '115:' + 'b' * 64, 'epoch': 2, 'authenticated': True}


def _extract_method(path: Path, name: str, namespace: dict, cls: str | None = None):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    nodes = tree.body
    if cls:
        nodes = next(n for n in nodes if isinstance(n, ast.ClassDef) and n.name == cls).body
    node = deepcopy(next(n for n in nodes if isinstance(n, ast.FunctionDef) and n.name == name))
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(path), 'exec'), namespace)
    return namespace[name]


def _extract_class(path: Path, original: str, name: str, methods: list[str], namespace: dict):
    tree = ast.parse(path.read_text(encoding='utf-8'))
    src = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == original)
    nodes = [deepcopy(n) for n in src.body if isinstance(n, ast.FunctionDef) and n.name in methods]
    assert {n.name for n in nodes} == set(methods)
    cls_def = ast.ClassDef(name=name, bases=[], keywords=[], body=nodes, decorator_list=[])
    mod = ast.fix_missing_locations(ast.Module(body=[cls_def], type_ignores=[]))
    exec(compile(mod, str(path), 'exec'), namespace)
    return namespace[name]


class RecordingListItem:
    def __init__(self, label='', path='', **kwargs):
        self.label = label
        self.path = path
        self.kwargs = kwargs
        self.properties: dict[str, str] = {}
        self.subtitles: list[list[str]] = []
        self.art: dict[str, str] = {}
        self.mime: str | None = None
        self.content_lookup: bool | None = None
        self.resume_point = None
        self.title = label

    def setPath(self, path):
        self.path = path

    def setProperty(self, key, value):
        self.properties[key] = value

    def getProperty(self, key):
        return self.properties.get(key, '')

    def setProperties(self, mapping):
        self.properties.update(mapping)

    def setSubtitles(self, paths):
        self.subtitles.append(list(paths))

    def setMimeType(self, mime):
        self.mime = mime

    def setContentLookup(self, lookup):
        self.content_lookup = lookup

    def setArt(self, art):
        self.art.update(art)

    def getVideoInfoTag(self):
        item = self
        return SimpleNamespace(
            setTitle=lambda v: setattr(item, 'title', v),
            setPlot=lambda v: None,
            setUniqueID=lambda *a, **k: None,
            setResumePoint=lambda *a, **k: setattr(item, 'resume_point', a),
        )


def _make_owner_client(request_id=RID_A, selection_identity='transport:' + '9' * 64):
    owner = PlaybackOwner(boot_id='c' * 32)
    owner.select(owner.boot_id, owner.epoch, request_id, selection_identity)
    bound = {'url_sha256': None}

    def rpc(message, **kwargs):
        op = message['operation']
        if op == 'snapshot':
            return owner.snapshot()
        if op == 'select':
            return owner.select(
                message['boot_id'],
                message['epoch'],
                message['request_id'],
                message['selection_identity'],
                retry_from=message.get('retry_from'),
            )
        if op == 'bind_file':
            ok = owner.bind_file(
                message['boot_id'],
                message['epoch'],
                message['request_id'],
                message['selection_identity'],
                message['file_identity'],
                message.get('file_evidence', 'AUTO_VERIFIED_FILE'),
            )
            if ok:
                bound['url_sha256'] = message['url_sha256']
            return {'bound': ok}
        if op == 'claim_start':
            ok = owner.claim_start(
                message['boot_id'],
                message['epoch'],
                message['request_id'],
                message.get('route', 'resolved_url'),
            )
            if not ok:
                return {'status': 'ALREADY_CLAIMED'}
            receipt = {
                'boot_id': message['boot_id'],
                'epoch': message['epoch'],
                'request_id': message['request_id'],
                'claim_id': message.get('claim_id'),
                'route': message.get('route', 'resolved_url'),
                'file_identity': owner.desired['file_identity'],
                'url_sha256': bound['url_sha256'],
            }
            return {'status': 'CLAIMED', 'receipt': receipt}
        if op == 'torrent_subtitle_context':
            return {'registered': True}
        if op == 'register_manual_subtitle':
            return {'registered': False, 'reason': 'SUBTITLE_ROOT_UNAVAILABLE'}
        if op == 'cancel':
            return {'cancelled': owner.cancel(message['boot_id'], message['epoch'], message['request_id'])}
        if op == 'auto_chinese_subtitle':
            raise AssertionError('auto_chinese_subtitle must not be called for manual pre-selected subtitle')
        raise AssertionError(f'Unexpected playback operation: {op}')

    client = playback_request.Client(rpc)
    return owner, client, bound


def _make_prepared_session(initial_account=ACCT_A, current_ref=None):
    holder = [dict(initial_account)] if current_ref is None else current_ref
    return SimpleNamespace(
        account=dict(initial_account),
        account_current=lambda scope: scope == holder[0],
        prepare_fonts=lambda *a, **k: {'state': 'skipped', 'reason': 'TEST'},
        verified_entry=lambda *a, **k: None,
        _holder=holder,
    )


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


def _make_real_play_video_player(monkeypatch, *, client, prepared_session=None, props=None):
    props = {} if props is None else props
    resolved_calls = []
    played_calls = []
    auto_sub_calls = []

    monkeypatch.setitem(
        sys.modules,
        'lib.clients.tmdb.original_audio',
        SimpleNamespace(cached_hint=lambda *a, **k: None),
    )
    monkeypatch.setitem(
        sys.modules,
        'lib.cinema.frontend_contract',
        SimpleNamespace(progress=lambda *a, **k: 0),
    )
    monkeypatch.setitem(
        sys.modules,
        'lib.services.subtitle_fallback',
        SimpleNamespace(playback_context=lambda *a, **k: {'mode': 'movie'}),
    )

    ns = dict(
        re=re,
        uuid4=uuid4,
        hashlib=hashlib,
        json_dumps=json.dumps,
        monotonic=lambda: 10.0,
        xbmc=SimpleNamespace(LOGINFO=1, LOGWARNING=2, LOGDEBUG=0, getSkinDir=lambda: 'skin.bobbi.cinema'),
        get_addon_handle=lambda: 7,
        setResolvedUrl=lambda handle, ok, item: resolved_calls.append((handle, ok, item)),
        close_busy_dialog=lambda: None,
        kodilog=lambda *a, **k: None,
        notification=lambda *a, **k: None,
        get_property=lambda k: props.get(k, ''),
        set_property=lambda k, v: props.__setitem__(k, v),
        get_setting=lambda k, d=None: d,
        subtitle_automation_enabled=lambda: True,
        ACTIVE_PLAYER_SESSION_PROPERTY='bobbi_active_player_session',
    )
    cls = _extract_class(
        PLUGIN / 'lib/native_player.py',
        'JacktookPLayer',
        'PB02Player',
        ['play_video', 'handle_subtitles', 'check_cinema_subtitles', 'notify_cinema_subtitles_changed',
         'onAVChange', '_owns_playback_session'],
        ns,
    )
    player = cls()
    player.playback_client = client
    player.prepared_session = prepared_session
    player._cinema_cancel = Event()
    player._cinema_phase = lambda phase: None
    player._check_volume = lambda: True
    player._handle_trakt_scrobble = lambda item: None
    player._handle_simkl_scrobble = lambda: None
    player._matches_requested_playback = lambda: True
    player.getTotalTime = lambda: 7200.0
    player.monitor = lambda: None
    player.play = lambda url, item: played_calls.append((url, item))
    player.run_error = lambda err: (_ for _ in ()).throw(err)
    player.cancel_playback = lambda: None
    player._resolution_answered = False
    player._manual_subtitle_consumed = False
    player._cinema_subtitle_manual = False
    player._cinema_subtitle_done = False
    player._cinema_subtitle_attempts = 0
    player._cinema_subtitle_due = 0.0
    player._cinema_subtitle_observed = None
    player._native_instance = str(uuid4())
    player.subtitles_found = False
    player.resolved_calls = resolved_calls
    player.played_calls = played_calls
    player.auto_sub_calls = auto_sub_calls
    return player


def _run_resolver_source(
    *,
    data: dict,
    local_subtitle_path: str | None,
    local_subtitle_origin: str = 'local',
    prepared_session=None,
    cancel_event: Event | None = None,
    owns_selection: bool = True,
    props: dict | None = None,
):
    props = {} if props is None else props
    captured: dict[str, Any] = {}

    def factory(**callbacks):
        player = SimpleNamespace(_resolution_answered=False)

        def run(*, data):
            captured['data'] = deepcopy(data)

        player.run = run
        return player

    resolve = _extract_method(
        PLUGIN / 'lib/gui/resolver_window.py',
        'resolve_source',
        dict(
            Any=Any,
            Dict=Dict,
            Optional=Optional,
            kodilog=lambda *a, **k: None,
            xbmc=SimpleNamespace(LOGINFO=1),
            JacktookPLayer=factory,
            set_property=lambda k, v: props.__setitem__(k, v),
        ),
        'ResolverWindow',
    )
    window = SimpleNamespace(
        cancel_event=cancel_event or Event(),
        _owns_selection=lambda: owns_selection,
        source=SimpleNamespace(isPack=False, debridType=''),
        pack_select=False,
        item_information=dict(request_id=data.get('request_id', '')),
        is_subtitle_download=False,
        local_subtitle_path=local_subtitle_path,
        local_subtitle_origin=local_subtitle_origin,
        prepared_session=prepared_session,
        playback_info=None,
        player=None,
        playback_client=object(),
        _modeless=data.get('selection_policy') == 'exact',
        _window_context={'request_id': data.get('request_id', '')},
    )
    window.resolve_single_source = lambda: setattr(window, 'playback_info', deepcopy(data))
    for cb in (
        'handle_playback_started',
        'handle_playback_error',
        'update_progress',
        'handle_handoff_confirmed',
        'handle_presentation_deferred',
    ):
        setattr(window, cb, lambda *a, **k: None)
    resolve(window)
    return captured.get('data'), props


# ==============================================================================
# 1. Direct CE native exact path: local SRT/ASS + paired browser upload
# ==============================================================================


@pytest.mark.parametrize(
    'filename,content,origin',
    [
        ('manual.srt', '1\n00:00:01,000 --> 00:00:02,500\n手动外挂中文字幕\n', 'local'),
        (
            '特效双语.ass',
            '[Script Info]\nTitle: Fixture\n[Events]\nDialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,测试ASS字幕\n',
            'local',
        ),
        ('手机上传.简繁.srt', '\ufeff1\n00:00:02,000 --> 00:00:04,000\n手机配对上传字幕\n', 'phone_upload'),
    ],
)
def test_direct_exact_consumes_preselected_subtitle_once_and_blocks_auto_override(
    tmp_path, monkeypatch, filename, content, origin
):
    sub_mod = _load_subtitle_server(tmp_path, monkeypatch)
    if origin == 'phone_upload':
        stored = sub_mod.store_validated_subtitle(tmp_path / 'uploads', filename, content.encode('utf-8'))
        sub_path = stored['path']
    else:
        p = tmp_path / filename
        p.write_text(content, encoding='utf-8')
        sub_path = str(p)

    owner, client, _ = _make_owner_client(RID_A)
    prepared = _make_prepared_session(ACCT_A)
    props: dict[str, str] = {}
    base_data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'title': 'Direct Movie',
        'url': 'https://cdn.example.invalid/direct-movie.mkv',
        'mode': 'movies',
        'ids': {'tmdb_id': 42},
    }

    resolved_data, props = _run_resolver_source(
        data=base_data,
        local_subtitle_path=sub_path,
        local_subtitle_origin=origin,
        prepared_session=prepared,
        props=props,
    )
    assert resolved_data is not None
    assert '_manual_subtitle_intent' in resolved_data
    assert resolved_data['_manual_subtitle_intent']['origin'] == origin
    assert resolved_data['_manual_subtitle_intent']['request_id'] == RID_A
    # Exact path MUST NEVER leak global search_subtitles property!
    assert 'search_subtitles' not in props

    player = _make_real_play_video_player(monkeypatch, client=client, prepared_session=prepared, props=props)
    player.data = deepcopy(resolved_data)
    player.url = resolved_data['url']
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(owner.snapshot(), RID_A)

    item = RecordingListItem(label='Direct Movie', path=player.url)
    player.play_video(item)

    assert len(player.resolved_calls) == 1
    assert player.resolved_calls[0][1] is True
    assert item.properties['no-ext-subs-scan'] == 'true'
    assert item.properties['bobitv.request_id'] == RID_A
    assert item.properties['bobitv.manual_subtitle.request_id'] == RID_A
    assert item.properties['bobitv.manual_subtitle.origin'] == origin
    assert item.subtitles == [[sub_path]]
    assert player.subtitles_found is True
    assert player._manual_subtitle_consumed is True
    assert player._cinema_subtitle_manual is True
    assert '_manual_subtitle_intent' not in player.data

    # Single consumption: a duplicate handle_subtitles call NEVER attaches again.
    player.handle_subtitles(item)
    assert item.subtitles == [[sub_path]]

    # Post-AV automatic subtitle discovery & onAVChange NEVER overwrite or re-enable.
    player.check_cinema_subtitles()
    player.onAVChange()
    player.check_cinema_subtitles()
    assert item.subtitles == [[sub_path]]


def test_exact_repro_witness_attaches_uploaded_subtitle_once(tmp_path, monkeypatch):
    """Inverted witness of repro_preselected_subtitle.py: uploaded SRT is consumed once, never twice."""
    sub_mod = _load_subtitle_server(tmp_path, monkeypatch)
    stored = sub_mod.store_validated_subtitle(
        tmp_path, 'manual.srt', '1\n00:00:01,000 --> 00:00:02,000\n手动上传字幕\n'.encode('utf-8')
    )
    handle = _extract_method(
        PLUGIN / 'lib/native_player.py',
        'handle_subtitles',
        dict(get_property=lambda name: '', get_setting=lambda name: False),
        'JacktookPLayer',
    )
    resolved_data, props = _run_resolver_source(
        data={
            'selection_policy': 'exact',
            'request_id': RID_A,
            'title': 'Chosen source',
            'url': 'https://fixture.invalid/chosen.mkv',
            'mode': 'movies',
            'ids': {},
        },
        local_subtitle_path=stored['path'],
    )
    assert 'search_subtitles' not in props
    player = SimpleNamespace(_resolution_answered=False, data=deepcopy(resolved_data))
    item = RecordingListItem()
    handle(player, item)
    assert item.subtitles == [[stored['path']]]
    assert player.subtitles_found is True
    assert player._cinema_subtitle_manual is True

    # Calling a second time must NOT duplicate-load.
    handle(player, item)
    assert item.subtitles == [[stored['path']]]


def test_direct_exact_auto_discovery_protection_remains_intact(tmp_path, monkeypatch):
    """Without explicit _manual_subtitle_intent, exact path still ignores subtitles_path/search_subtitles/Stremio."""
    sub_file = tmp_path / 'auto_stremio.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nAuto\n', encoding='utf-8')

    owner, client, _ = _make_owner_client(RID_A)
    props = {'search_subtitles': 'true'}
    player = _make_real_play_video_player(monkeypatch, client=client, props=props)
    player.data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'title': 'No Manual Sub Movie',
        'url': 'https://cdn.example.invalid/movie.mkv',
        'subtitles_path': [str(sub_file)],
    }
    player.url = player.data['url']
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(owner.snapshot(), RID_A)

    item = RecordingListItem(label='No Manual Sub Movie', path=player.url)
    player.play_video(item)

    assert item.subtitles == []
    assert player.subtitles_found is False
    assert player._cinema_subtitle_manual is False


# ==============================================================================
# 2. BT CE native exact path: final reconstructed ListItem consumption
# ==============================================================================


@pytest.mark.parametrize('origin', ['local', 'phone_upload'])
def test_bt_exact_consumes_preselected_subtitle_once_on_final_reconstructed_item(
    tmp_path, monkeypatch, origin
):
    sub_mod = _load_subtitle_server(tmp_path, monkeypatch)
    if origin == 'phone_upload':
        stored = sub_mod.store_validated_subtitle(
            tmp_path / 'uploads', 'bt_phone.ass', '[Script Info]\nTitle: BT\n'.encode('utf-8')
        )
        sub_path = stored['path']
    else:
        p = tmp_path / 'bt_local.srt'
        p.write_text('1\n00:00:01,000 --> 00:00:02,000\nBT本地字幕\n', encoding='utf-8')
        sub_path = str(p)

    bt_selection = 'bt:' + INFO_HASH
    owner_model, client, _ = _make_owner_client(RID_A, selection_identity=bt_selection)
    prepared = _make_prepared_session(ACCT_A)

    bt_plugin_url = (
        'plugin://plugin.video.bobbi.torrent/play_magnet?'
        + urlencode({'magnet': MAGNET, 'selection_policy': 'exact', 'request_id': RID_A, 'title': 'BT Movie'})
    )
    resolved_data, props = _run_resolver_source(
        data={
            'selection_policy': 'exact',
            'request_id': RID_A,
            'title': 'BT Movie',
            'url': bt_plugin_url,
            'is_torrent': True,
            'mode': 'movies',
            'ids': {'tmdb_id': 99},
        },
        local_subtitle_path=sub_path,
        local_subtitle_origin=origin,
        prepared_session=prepared,
    )
    assert 'search_subtitles' not in props
    assert '_manual_subtitle_intent' in resolved_data

    # Stage 1: JacktookPLayer.play_video hands off to plugin://plugin.video.bobbi.torrent
    player = _make_real_play_video_player(monkeypatch, client=client, prepared_session=prepared)
    player.data = deepcopy(resolved_data)
    player.url = resolved_data['url']
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(owner_model.snapshot(), RID_A)

    parent_item = RecordingListItem(label='BT Movie', path=player.url)
    player.play_video(parent_item)

    # Parent temporary plugin ListItem MUST NOT have subtitles attached!
    assert parent_item.subtitles == []
    assert player._manual_subtitle_consumed is True
    assert player._cinema_subtitle_manual is True
    assert '_manual_subtitle_intent' not in player.data
    assert 'manual_subtitle=' in player.url

    # Stage 2: plugin.video.bobbi.torrent parses URL, resolves final file, builds NEW final ListItem
    base_url, query = player.url.split('?', 1)
    parsed_req = torrent_parse_request([base_url, '7', '?' + query])
    assert 'manual_subtitle' in parsed_req

    window_stub = SimpleNamespace(
        getProperty=lambda key: RID_A if key == 'bobbi_active_player_session' else '',
        setProperty=lambda key, value: None,
    )
    monitor_stub = SimpleNamespace(abortRequested=lambda: False, waitForAbort=lambda s: False)
    bt_owner = TorrentOwner(RID_A, protocol=client, window=window_stub, monitor=monitor_stub)
    bt_owner.prepared_session = prepared

    chosen_file = {'id': 3, 'path': 'Season 01/Movie.2025.2160p.Remux.mkv', 'length': 42_000_000_000}
    final_stream_url = f'http://127.0.0.1:18090/stream?link={INFO_HASH}&index=3&play'
    resolution = client.resolve_torrent(RID_A, MAGNET, INFO_HASH, INFO_HASH)

    class StubResolver:
        def __init__(self, backend, owner, session):
            pass

        def resolve(self, request):
            return {
                'info_hash': INFO_HASH,
                'file': chosen_file,
                'resolution': resolution,
                'file_evidence': 'USER_CONFIRMED_FILE',
                'url': final_stream_url,
            }

    bt_resolved = []
    ok = torrent_execute(
        parsed_req,
        bt_owner,
        None,
        None,
        RecordingListItem,
        lambda success, item: bt_resolved.append((success, item)),
        resolver_factory=StubResolver,
    )
    assert ok is True
    assert len(bt_resolved) == 1
    success, final_item = bt_resolved[0]
    assert success is True
    assert final_item.path == final_stream_url
    assert final_item.properties['no-ext-subs-scan'] == 'true'
    assert final_item.properties['bobitv.request_id'] == RID_A
    assert final_item.properties['bobitv.file_identity'].startswith('bt:' + INFO_HASH)
    assert final_item.properties['bobitv.manual_subtitle.request_id'] == RID_A
    assert final_item.properties['bobitv.manual_subtitle.origin'] == origin
    assert final_item.subtitles == [[sub_path]]

    # Calling Owner.bind a second time on the same Owner must NOT duplicate-load!
    # Use a fresh claim receipt stub so bind_and_claim can run again if invoked,
    # proving Owner's single-consumption guard prevents duplicate setSubtitles.
    bt_owner_model_2, bt_client_2, _ = _make_owner_client(RID_A, selection_identity=bt_selection)
    bt_owner.protocol = bt_client_2
    resolution_2 = bt_client_2.resolve_torrent(RID_A, MAGNET, INFO_HASH, INFO_HASH)
    bt_owner.bind(final_item, INFO_HASH, chosen_file, final_stream_url, resolution_2,
                  manual_subtitle=parsed_req['manual_subtitle'])
    assert final_item.subtitles == [[sub_path]]


def test_bt_forged_or_mismatched_manual_subtitle_is_stripped_and_rejected(tmp_path, monkeypatch):
    sub_file = tmp_path / 'a.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nA\n', encoding='utf-8')
    intent_a = manual_subtitle.create(str(sub_file), RID_A)
    assert intent_a is not None

    # 1. Forged query parameter with wrong request_id rejected by parse_request
    bad_q = urlencode({
        'magnet': MAGNET,
        'selection_policy': 'exact',
        'request_id': RID_B,
        'manual_subtitle': json.dumps(intent_a),
    })
    with pytest.raises(BackendError, match='TORRENT_REQUEST_INVALID'):
        torrent_parse_request(['plugin://plugin.video.bobbi.torrent/play_magnet', '7', '?' + bad_q])

    # 2. Remote URI scheme rejected by create() and parse_request()
    assert manual_subtitle.create('https://evil.invalid/sub.srt', RID_A) is None
    bad_uri = dict(intent_a, path='https://evil.invalid/sub.srt')
    bad_q2 = urlencode({
        'magnet': MAGNET,
        'selection_policy': 'exact',
        'request_id': RID_A,
        'manual_subtitle': json.dumps(bad_uri),
    })
    with pytest.raises(BackendError, match='TORRENT_REQUEST_INVALID'):
        torrent_parse_request(['plugin://plugin.video.bobbi.torrent/play_magnet', '7', '?' + bad_q2])

    # 3. Untrusted manual_subtitle query param already on self.url is stripped when data has no intent
    owner_model, client, _ = _make_owner_client(RID_A, selection_identity='bt:' + INFO_HASH)
    player = _make_real_play_video_player(monkeypatch, client=client)
    smuggled_url = 'plugin://plugin.video.bobbi.torrent/play_magnet?' + urlencode({
        'magnet': MAGNET,
        'selection_policy': 'exact',
        'request_id': RID_A,
        'manual_subtitle': json.dumps(intent_a),
    })
    player.data = {'selection_policy': 'exact', 'request_id': RID_A, 'url': smuggled_url}
    player.url = smuggled_url
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(owner_model.snapshot(), RID_A)
    player.play_video(RecordingListItem(path=smuggled_url))
    assert 'manual_subtitle' not in parse_qs(urlsplit(player.url).query)


# ==============================================================================
# 3. Cancel / switch movie / switch account / late upload / file tamper isolation
# ==============================================================================


def test_cancel_movie_switch_and_file_tamper_never_attach_or_leak(tmp_path, monkeypatch):
    sub_file = tmp_path / 'movie_a.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nMovie A\n', encoding='utf-8')

    # A. Cancelled ResolverWindow never produces _manual_subtitle_intent
    cancel_ev = Event()
    cancel_ev.set()
    data_cancelled, _ = _run_resolver_source(
        data={'selection_policy': 'exact', 'request_id': RID_A, 'url': 'https://cdn.example.invalid/a.mkv'},
        local_subtitle_path=str(sub_file),
        cancel_event=cancel_ev,
    )
    assert data_cancelled is None

    # B. Movie A intent injected onto Movie B (different request_id) is rejected on Direct exact
    intent_a = manual_subtitle.create(str(sub_file), RID_A)
    owner_b, client_b, _ = _make_owner_client(RID_B)
    player_b = _make_real_play_video_player(monkeypatch, client=client_b)
    player_b.data = {
        'selection_policy': 'exact',
        'request_id': RID_B,
        'url': 'https://cdn.example.invalid/b.mkv',
        '_manual_subtitle_intent': deepcopy(intent_a),
    }
    player_b.url = player_b.data['url']
    player_b.playback_session_id = RID_B
    player_b._owner_context = playback_request.context(owner_b.snapshot(), RID_B)
    item_b = RecordingListItem(path=player_b.url)
    player_b.play_video(item_b)
    assert item_b.subtitles == []
    assert player_b.subtitles_found is False

    # C. File modified/deleted between selection and playback fails sha256/size verification
    owner_a, client_a, _ = _make_owner_client(RID_A)
    player_tamper = _make_real_play_video_player(monkeypatch, client=client_a)
    player_tamper.data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'url': 'https://cdn.example.invalid/a.mkv',
        '_manual_subtitle_intent': deepcopy(intent_a),
    }
    player_tamper.url = player_tamper.data['url']
    player_tamper.playback_session_id = RID_A
    player_tamper._owner_context = playback_request.context(owner_a.snapshot(), RID_A)
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nTAMPERED\n', encoding='utf-8')
    item_tamper = RecordingListItem(path=player_tamper.url)
    player_tamper.play_video(item_tamper)
    assert item_tamper.subtitles == []
    assert player_tamper.subtitles_found is False

    # D. Transport recovery child NEVER duplicates manual subtitle attachment
    sub_file2 = tmp_path / 'recovery.srt'
    sub_file2.write_text('1\n00:00:01,000 --> 00:00:02,000\nRec\n', encoding='utf-8')
    owner_rec, client_rec, _ = _make_owner_client(RID_A)
    player_rec = _make_real_play_video_player(monkeypatch, client=client_rec)
    player_rec._transport_recovery_child = True
    player_rec.data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'url': 'https://cdn.example.invalid/a.mkv',
        '_manual_subtitle_intent': manual_subtitle.create(str(sub_file2), RID_A),
    }
    player_rec.url = player_rec.data['url']
    player_rec.playback_session_id = RID_A
    player_rec._owner_context = playback_request.context(owner_rec.snapshot(), RID_A)
    item_rec = RecordingListItem(path=player_rec.url)
    player_rec.play_video(item_rec)
    assert item_rec.subtitles == []


def test_account_switch_blocks_subtitle_at_source_select_direct_and_bt(tmp_path, monkeypatch):
    sub_file = tmp_path / 'acct_a.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nAccount A Sub\n', encoding='utf-8')

    # 1. Account switches during SourceSelect._upload_subtitle_local -> _resolve_item NEVER called
    active_account = [dict(ACCT_A)]
    prepared = _make_prepared_session(ACCT_A, current_ref=active_account)
    resolved_invocations = []

    class FakeBrowseDialog:
        def browse(self, *args, **kwargs):
            active_account[0] = dict(ACCT_B)  # Account switches while dialog is open!
            return str(sub_file)

    upload_local = _extract_method(
        PLUGIN / 'lib/gui/source_select.py',
        '_upload_subtitle_local',
        dict(
            get_property=lambda k: 'sess-1',
            xbmcgui=SimpleNamespace(Dialog=FakeBrowseDialog),
            translation=lambda n: str(n),
            kodilog=lambda *a, **k: None,
        ),
        '_SourcePicker',
    )
    ss = SimpleNamespace(
        prepared_session=prepared,
        _selection_locked=False,
        _resolve_item=lambda *a, **k: resolved_invocations.append((a, k)),
    )
    upload_local(ss, SimpleNamespace(title='Movie'))
    assert resolved_invocations == []

    # 2. Account switches between ResolverWindow and JacktookPLayer.play_video (Direct) -> rejected
    active_account_2 = [dict(ACCT_A)]
    prepared_2 = _make_prepared_session(ACCT_A, current_ref=active_account_2)
    intent = manual_subtitle.create(str(sub_file), RID_A, account_scope=ACCT_A)
    assert intent is not None
    active_account_2[0] = dict(ACCT_B)  # Account switched!

    owner_model, client, _ = _make_owner_client(RID_A)
    player = _make_real_play_video_player(monkeypatch, client=client, prepared_session=prepared_2)
    player.data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'url': 'https://cdn.example.invalid/a.mkv',
        '_manual_subtitle_intent': deepcopy(intent),
    }
    player.url = player.data['url']
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(owner_model.snapshot(), RID_A)
    item = RecordingListItem(path=player.url)
    player.play_video(item)
    assert item.subtitles == []
    assert player.subtitles_found is False

    # 3. Account switches before BT Owner.bind -> final BT ListItem does NOT receive Account A's subtitle!
    bt_owner_model, bt_client, _ = _make_owner_client(RID_A, selection_identity='bt:' + INFO_HASH)
    bt_window = SimpleNamespace(
        getProperty=lambda key: RID_A if key == 'bobbi_active_player_session' else '',
        setProperty=lambda key, value: None,
    )
    bt_owner = TorrentOwner(
        RID_A, protocol=bt_client, window=bt_window, monitor=SimpleNamespace(abortRequested=lambda: False)
    )
    bt_owner.prepared_session = prepared_2  # Currently Account B!
    resolution = bt_client.resolve_torrent(RID_A, MAGNET, INFO_HASH, INFO_HASH)
    final_bt_item = RecordingListItem(path='http://127.0.0.1:18090/stream?index=1')
    bt_owner.bind(
        final_bt_item,
        INFO_HASH,
        {'id': 1, 'path': 'Movie.mkv', 'length': 1000},
        'http://127.0.0.1:18090/stream?index=1',
        resolution,
        manual_subtitle=json.dumps(intent),
    )
    assert final_bt_item.subtitles == []


def test_paired_phone_upload_cancel_and_late_upload_isolation(tmp_path, monkeypatch):
    """PhoneManagement paired upload: committed subtitle works when scoped, and discards on cancel/switch."""
    _load_subtitle_server(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, 'lib.services.subtitle_server', sys.modules.get('pb02_subtitle_server') or importlib.import_module('lib.services.subtitle_server'))
    if str(PLUGIN) not in sys.path:
        sys.path.insert(0, str(PLUGIN))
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


def test_source_select_resolve_item_passes_origin_only_for_that_pending_selection(tmp_path):
    """SourceSelect._resolve_item scopes local_subtitle_path/origin to one _pending_selection only."""
    sub_file = tmp_path / 'picked.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nPicked\n', encoding='utf-8')
    owner, client, _ = _make_owner_client(RID_A)
    props: dict[str, str] = {}
    resolve_item = _extract_method(
        PLUGIN / 'lib/gui/source_select.py',
        '_resolve_item',
        dict(
            Optional=Optional,
            uuid4=uuid4,
            set_property=lambda k, v: props.__setitem__(k, v),
        ),
        '_SourcePicker',
    )
    ss = SimpleNamespace(
        _native_owner=True,
        _selection_locked=False,
        last_error='',
        item_information={'title': 'Movie A', 'mode': 'movies'},
        playback_client=client,
        _control_snapshot=owner.snapshot(),
        _pending_selection=None,
        position=0,
        source_session=None,
        setProperty=lambda k, v: props.__setitem__(k, v),
        close=lambda: None,
    )
    source = SimpleNamespace(
        title='Movie.A.2025.1080p.mkv',
        url='https://cdn.example.invalid/movie-a.mkv',
        guid='guid-a',
        infoHash='',
        debridType='',
        type='Direct',
    )
    resolve_item(ss, source, local_subtitle_path=str(sub_file), local_subtitle_origin='phone_upload')
    assert ss._pending_selection is not None
    chosen_src, opts = ss._pending_selection
    assert chosen_src is source
    assert opts['local_subtitle_path'] == str(sub_file)
    assert opts['local_subtitle_origin'] == 'phone_upload'
    # item_information MUST NOT retain local_subtitle_path so next movie never inherits it!
    assert 'local_subtitle_path' not in ss.item_information
    assert '_manual_subtitle_intent' not in ss.item_information

    # Second normal selection without subtitle has local_subtitle_path=None and no origin key
    ss._selection_locked = False
    ss._control_snapshot = owner.snapshot()
    resolve_item(ss, source)
    _, opts2 = ss._pending_selection
    assert opts2['local_subtitle_path'] is None
    assert 'local_subtitle_origin' not in opts2


# ==============================================================================
# 4. Manual Subtitle Off, Standard Path, and OSD Subtitle Control Preservation
# ==============================================================================


def test_manual_subtitle_off_never_overridden_by_authority_or_osd():
    """PlaybackAuthority preserves manual Subtitle Off (subtitle_intent != subtitle_auto_intent) & OSD controls work."""
    inst = str(uuid4())
    url_hash = '3' * 64
    file_id = 'direct:' + '4' * 64
    state = {
        'protocol': 1,
        'selection_epoch': 1,
        'gui_generation': 1,
        'gui_user_intent': 0,
        'fullscreen_instance': '',
        'windows': [],
        'playback': None,
    }
    av_started_row = {
        'protocol': 1,
        'native_instance': inst,
        'request_id': RID_A,
        'file_identity': file_id,
        'url_sha256': url_hash,
        'phase': 'AV_STARTED',
        'sequence': 2,
        'user_intent': 0,
        'subtitle_intent': 1,       # User manually turned Subtitle Off!
        'subtitle_auto_intent': 0,
        'audio_intent': 0,
        'paused': False,
    }
    stream_key = '5' * 64
    commands = []

    class FakeNative:
        def state(self):
            return deepcopy(state)

        def intent(self, cmd):
            state['selection_epoch'] += 1
            return {'reserved': True, 'selection_epoch': state['selection_epoch']}

        def subtitles(self):
            return {
                'control_protocol': 1,
                'status': 'READY',
                'selection_epoch': state['selection_epoch'],
                'receipt': deepcopy(state['playback']),
                'visible': False,
                'current_index': 0,
                'streams': [
                    {'index': 0, 'language': 'und', 'name': 'manual.srt', 'stream_key': stream_key,
                     'isforced': False, 'isimpaired': False},
                    {'index': 1, 'language': 'zho', 'name': 'Chinese', 'stream_key': '6' * 64,
                     'isforced': False, 'isimpaired': False},
                ],
                'audio_streams': [],
                'chapters': [],
                'position_ms': 12000,
                'duration_ms': 600000,
                'can_seek': True,
                'transport_protocol': 1,
                'transport_state': 'playing',
                'can_pause': True,
                'can_resume': False,
                'can_stop': True,
            }

        def control(self, cmd):
            commands.append(cmd)
            return {'queued': True, 'command_id': cmd['command_id']}

        def subtitle(self, cmd):
            commands.append(cmd)
            return {'queued': True}

        def subtitle_file(self, cmd):
            commands.append(cmd)
            return {'queued': True}

    auth = PlaybackAuthority(FakeNative())
    snap = auth.dispatch({'operation': 'select', 'boot_id': auth.owner.boot_id, 'epoch': 0,
                          'request_id': RID_A, 'selection_identity': 'direct:1'})
    ctx = {'boot_id': snap['boot_id'], 'epoch': snap['epoch'], 'request_id': RID_A}
    assert auth.dispatch({**ctx, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                          'file_identity': file_id, 'url_sha256': url_hash})['bound'] is True
    assert auth.dispatch({**ctx, 'operation': 'claim_start', 'route': 'resolved_url'})['status'] == 'CLAIMED'
    state['playback'] = dict(deepcopy(av_started_row), open_epoch=state['selection_epoch'])
    state['fullscreen_instance'] = inst
    auth.refresh()

    # Auto Chinese subtitle MUST return MANUAL_PRESERVED and issue ZERO commands!
    res = auth.dispatch({**ctx, 'operation': 'auto_chinese_subtitle', 'native_instance': inst})
    assert res == {'status': 'MANUAL_PRESERVED'}
    assert commands == []

    # OSD presentation still lists the external manual subtitle track and accepts explicit OSD selection
    view = auth.dispatch({'operation': 'playback_presentation', 'include_owner': True})
    assert view['mode'] == 'managed'
    assert view['available'] is True
    assert view['subtitle_visible'] is False
    assert [s['name'] for s in view['subtitles']] == ['manual.srt', 'Chinese']

    if str(PLUGIN) not in sys.path:
        sys.path.insert(0, str(PLUGIN))
    osd_mod = importlib.import_module('lib.services.osd_playback')
    captured_cmd = osd_mod.Client.capture(
        view, 'manual_subtitle_stream', {'index': 0, 'stream_key': stream_key}
    )
    reply = auth.dispatch({'operation': 'playback_command', 'command': captured_cmd})
    assert reply['status'] == 'queued'
    assert len(commands) == 1
    assert commands[0]['action'] == 'manual_subtitle_stream'
    assert commands[0]['index'] == 0


def test_standard_kodi_make_item_still_attaches_subtitles_path(tmp_path, monkeypatch):
    sub_file = tmp_path / 'standard.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nStandard\n', encoding='utf-8')
    fake_xbmcgui = ModuleType('xbmcgui')
    fake_xbmcgui.ListItem = RecordingListItem
    monkeypatch.setitem(sys.modules, 'xbmcgui', fake_xbmcgui)
    from bobbi_platform.kodi import make_item

    item = make_item(
        'https://cdn.example.invalid/standard.mkv',
        {'title': 'Standard Movie', 'request_id': RID_A, 'subtitles_path': [str(sub_file)]},
    )
    assert item.subtitles == [[str(sub_file)]]


# ---------------------------------------------------------------------------
# PB-02R: Actual selection & visibility consumer on active CE native instance
# ---------------------------------------------------------------------------

def _make_native_subtitle_harness(
    tmp_path,
    *,
    initial_current_index=1,
    initial_visible=True,
    initial_subtitle_intent=0,
    initial_auto_intent=0,
    initial_account=ACCT_A,
    queue_accepts=True,
    apply_succeeds=True,
):
    """Build real PlaybackAuthority + faithful C++ VideoPlayer BobiSubtitleFile double.

    Models CVideoPlayer::OpenDefaultStreams (prior saved embedded track or saved
    SubtitleOn=false leaving subtitle_intent == subtitle_auto_intent == 0) and
    CVideoPlayer::HandleMessages action == 'subtitle_file_auto'.
    """
    sub_root = tmp_path / 'subtitle-browser'
    sub_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    holder = [dict(initial_account)] if initial_account is not None else [None]

    class FakeAccounts:
        def is_current(self, scope):
            return holder[0] is not None and scope == holder[0]

        def snapshot(self):
            return deepcopy(holder[0])

        def run_if_current(self, scope, fn):
            if not self.is_current(scope):
                raise RuntimeError('ACCOUNT_CHANGED')
            return fn()

    inst = str(uuid4())
    streams = [
        {'index': 0, 'stream_key': '0' * 64, 'language': 'eng', 'name': 'English (Embedded)', 'isforced': False, 'isimpaired': False, 'path': ''},
        {'index': 1, 'stream_key': '1' * 64, 'language': 'jpn', 'name': 'Japanese (Embedded)', 'isforced': False, 'isimpaired': False, 'path': ''},
    ]
    state = {
        'protocol': 1,
        'selection_epoch': 0,
        'gui_generation': 1,
        'gui_user_intent': 0,
        'fullscreen_instance': '',
        'windows': [],
        'playback': None,
    }
    sim = {
        'instance': inst,
        'streams': streams,
        'current_index': initial_current_index,
        'visible': initial_visible,
        'subtitle_intent': initial_subtitle_intent,
        'subtitle_auto_intent': initial_auto_intent,
        'subtitle_file_applied': False,
        'subtitle_file_sha256': None,
        'commands': [],
        'published_statuses': [],
        'active_request': '',
        'active_file_id': '',
        'active_url_sha': '',
    }

    def _playback_row():
        if state['playback'] is None:
            return None
        row = dict(state['playback'])
        row['subtitle_intent'] = sim['subtitle_intent']
        row['subtitle_auto_intent'] = sim['subtitle_auto_intent']
        row['subtitle_file_applied'] = sim['subtitle_file_applied']
        if sim['subtitle_file_applied'] and sim['subtitle_file_sha256']:
            row['subtitle_file_sha256'] = sim['subtitle_file_sha256']
        else:
            row.pop('subtitle_file_sha256', None)
        return row

    class FakeNative:
        def state(self):
            out = deepcopy(state)
            out['playback'] = _playback_row()
            return out

        def intent(self, payload):
            if payload['expected_epoch'] != state['selection_epoch']:
                return {'reserved': False, 'selection_epoch': state['selection_epoch']}
            state['selection_epoch'] += 1
            return {'reserved': True, 'selection_epoch': state['selection_epoch']}

        def subtitles(self):
            row = _playback_row()
            if not row or row.get('phase') != 'AV_STARTED':
                return {}
            return {
                'status': 'READY',
                'receipt': deepcopy(row),
                'selection_epoch': state['selection_epoch'],
                'current_index': sim['current_index'],
                'visible': sim['visible'],
                'streams': [
                    {k: v for k, v in s.items() if k != 'path'} for s in sim['streams']
                ],
            }

        def subtitle(self, cmd):
            sim['commands'].append(('subtitle', deepcopy(cmd)))
            return {'queued': True}

        def subtitle_file(self, cmd):
            sim['commands'].append(('subtitle_file', deepcopy(cmd)))
            if not queue_accepts:
                return {'queued': False}
            if apply_succeeds:
                # Faithful C++ VideoPlayer::HandleMessages subtitle_file_auto checks
                row = _playback_row()
                if (
                    row is not None
                    and row.get('phase') == 'AV_STARTED'
                    and row['native_instance'] == cmd['native_instance']
                    and row['request_id'] == cmd['request_id']
                    and row['subtitle_intent'] == cmd['subtitle_intent']
                    and row['subtitle_intent'] == row['subtitle_auto_intent']
                    and not row.get('subtitle_file_applied')
                    and cmd['selection_epoch'] == state['selection_epoch']
                ):
                    raw = Path(cmd['path']).read_bytes()
                    if len(raw) == cmd['bytes'] and hashlib.sha256(raw).hexdigest() == cmd['sha256']:
                        # AddSubtitleFile deduplicates by exact path, else appends at end (index 2, never guessing 0!)
                        existing_idx = next(
                            (s['index'] for s in sim['streams'] if s['path'] == cmd['path']),
                            None,
                        )
                        if existing_idx is None:
                            existing_idx = len(sim['streams'])
                            sim['streams'].append({
                                'index': existing_idx,
                                'stream_key': hashlib.sha256(
                                    (inst + cmd['path']).encode('utf-8')
                                ).hexdigest(),
                                'language': 'und',
                                'name': Path(cmd['path']).name,
                                'isforced': False,
                                'isimpaired': False,
                                'path': cmd['path'],
                            })
                        sim['current_index'] = existing_idx
                        sim['visible'] = True
                        sim['subtitle_file_applied'] = True
                        sim['subtitle_file_sha256'] = cmd['sha256']
            return {'queued': True, 'command_id': cmd['command_id']}

        def publish_subtitle_status(self, captured, status, final_attempt=False):
            sim['published_statuses'].append((status, final_attempt))
            return True

        def control(self, cmd):
            sim['commands'].append(('control', deepcopy(cmd)))
            return {'queued': True, 'command_id': cmd['command_id']}

        def set_torrent_context(self, request_id, file_identity, metadata):
            return True

    auth = PlaybackAuthority(FakeNative(), subtitle_root=sub_root, profile_current=lambda: True)
    if initial_account is not None:
        auth.configure_accounts(FakeAccounts())

    def start_av(request_id, file_identity, url_sha256, *, attached_sub_path=None):
        """Simulate Kodi opening the bound item with ListItem.setSubtitles + OpenDefaultStreams."""
        if attached_sub_path is not None:
            # ListItem.setSubtitles adds external track to available streams;
            # OpenDefaultStreams still applies prior saved index / saved Off!
            if not any(s['path'] == attached_sub_path for s in sim['streams']):
                sim['streams'].append({
                    'index': len(sim['streams']),
                    'stream_key': hashlib.sha256((inst + attached_sub_path).encode('utf-8')).hexdigest(),
                    'language': 'und',
                    'name': Path(attached_sub_path).name,
                    'isforced': False,
                    'isimpaired': False,
                    'path': attached_sub_path,
                })
        state['playback'] = {
            'protocol': 1,
            'native_instance': inst,
            'open_epoch': state['selection_epoch'],
            'request_id': request_id,
            'file_identity': file_identity,
            'url_sha256': url_sha256,
            'phase': 'AV_STARTED',
            'paused': False,
            'sequence': 1,
            'user_intent': 0,
            'audio_intent': 0,
            'subtitle_intent': sim['subtitle_intent'],
            'subtitle_auto_intent': sim['subtitle_auto_intent'],
            'control_protocol': 1,
            'handoff_protocol': 1,
        }
        state['fullscreen_instance'] = inst
        auth.refresh()

    client = playback_request.Client(lambda msg, **kw: auth.dispatch(msg))
    return auth, client, sim, state, holder, sub_root, start_av


def _make_runtime_subtitle_player(monkeypatch, *, client, prepared_session=None, auto_enabled=False):
    ns = {
        'xbmc': SimpleNamespace(getSkinDir=lambda: 'skin.bobbi.cinema', LOGINFO=1, LOGDEBUG=0),
        'kodilog': lambda *a, **k: None,
        'notification': lambda *a, **k: None,
        'get_setting': lambda k, default=None: False,
        'get_property': lambda k: None,
        'clear_property': lambda k: None,
        'subtitle_automation_enabled': lambda: auto_enabled,
        'get_language_code': lambda v: 'zh',
        'translation': lambda x: str(x),
        'monotonic': [100.0],
        'setResolvedUrl': lambda *a, **k: None,
        'close_busy_dialog': lambda: None,
        'get_addon_handle': lambda: 7,
    }
    clock = ns['monotonic']
    ns['monotonic'] = lambda: clock[0]

    PlayerCls = _extract_class(
        PLUGIN / 'lib/native_player.py',
        'JacktookPLayer',
        'RuntimeManualSubPlayer',
        ['play_video', 'handle_subtitles', 'handle_subtitle_selection', 'check_manual_subtitle', 'check_cinema_subtitles'],
        ns,
    )
    player = PlayerCls()
    player.playback_client = client
    player.prepared_session = prepared_session
    player._cinema_cancel = Event()
    player._manual_subtitle_consumed = False
    player._manual_subtitle_pending = False
    player._manual_subtitle_done = False
    player._manual_subtitle_attempts = 0
    player._manual_subtitle_due = 0.0
    player._cinema_subtitle_manual = False
    player._cinema_subtitle_done = False
    player._cinema_subtitle_attempts = 0
    player._cinema_subtitle_due = 0.0
    player._transport_recovery_child = False
    player._transport_handoff = None
    player._owns_playback_session = lambda: True
    player._matches_requested_playback = lambda: True
    player._cinema_phase = lambda *a, **k: None
    player._check_volume = lambda: True
    player._handle_trakt_scrobble = lambda item: None
    player._handle_simkl_scrobble = lambda: None
    player.run_error = lambda err: (_ for _ in ()).throw(err)
    player.cancel_playback = lambda: None
    player._resolution_answered = False
    player.build_list_item = lambda: RecordingListItem()
    player.play = lambda url, item: None
    player.monitor = lambda: None
    player.getTotalTime = lambda: 7200.0
    player.clock = clock
    return player


@pytest.mark.parametrize(
    'scenario,init_index,init_visible',
    [
        ('prior_saved_embedded_track', 1, True),
        ('prior_saved_subtitle_off', 0, False),
    ],
)
def test_pb02r_direct_applies_and_confirms_over_prior_saved_track_and_off(
    tmp_path, monkeypatch, scenario, init_index, init_visible
):
    sub_file = tmp_path / f'{scenario}.srt'
    sub_bytes = '1\n00:00:01,000 --> 00:00:03,000\nExplicit Direct Manual Sub\n'.encode('utf-8')
    sub_file.write_bytes(sub_bytes)
    sub_sha = hashlib.sha256(sub_bytes).hexdigest()

    auth, client, sim, state, holder, sub_root, start_av = _make_native_subtitle_harness(
        tmp_path,
        initial_current_index=init_index,
        initial_visible=init_visible,
        initial_account=ACCT_A,
    )
    snap = auth.dispatch({
        'operation': 'select',
        'boot_id': auth.owner.boot_id,
        'epoch': 0,
        'request_id': RID_A,
        'selection_identity': 'direct:1',
        'account_scope': ACCT_A,
    })
    prepared = _make_prepared_session(ACCT_A, current_ref=holder)
    intent = manual_subtitle.create(str(sub_file), RID_A, origin='phone_upload', account_scope=ACCT_A)

    player = _make_runtime_subtitle_player(monkeypatch, client=client, prepared_session=prepared, auto_enabled=False)
    media_url = 'http://127.0.0.1:18080/media/movie.mkv'
    player.data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'title': 'Direct Movie',
        'url': media_url,
        'mode': 'movies',
        '_manual_subtitle_intent': intent,
    }
    player.url = media_url
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(snap, RID_A)

    item = RecordingListItem(label='Direct Movie', path=media_url)
    player.play_video(item)

    # Staged into private subtitle_root and deduplicated on ListItem
    assert len(item.subtitles) == 1
    staged_path = item.subtitles[0][0]
    assert staged_path.startswith(str(sub_root))
    assert player._manual_subtitle_pending is True
    assert player._cinema_subtitle_manual is True

    # Kodi opens video: OpenDefaultStreams restores prior saved embedded track (1) or Off (visible=False)
    media_url_sha = hashlib.sha256(media_url.encode('utf-8')).hexdigest()
    start_av(RID_A, player._owner_context['file_identity'], media_url_sha, attached_sub_path=staged_path)
    player._native_instance = sim['instance']
    assert sim['current_index'] == init_index
    assert sim['visible'] is init_visible

    # AV_STARTED tick 1: handle_subtitle_selection -> check_manual_subtitle submits BobiSubtitleFile
    player.handle_subtitle_selection()
    assert len(sim['commands']) == 1
    assert sim['commands'][0][0] == 'subtitle_file'
    assert sim['commands'][0][1]['path'] == staged_path
    assert sim['commands'][0][1]['sha256'] == sub_sha
    # Uploaded subtitle is now the active track (index 2, NOT guessed 0!) and visible!
    assert sim['current_index'] == 2
    assert sim['streams'][sim['current_index']]['path'] == staged_path
    assert sim['visible'] is True
    assert sim['subtitle_file_applied'] is True

    # AV_STARTED tick 2: confirms once and retires pending state
    player.clock[0] += 0.5
    player.check_manual_subtitle()
    assert player._manual_subtitle_done is True
    assert player._manual_subtitle_pending is False
    assert any(st == 'MANUAL_SUBTITLE_CONFIRMED' for st, _ in sim['published_statuses'])

    # User later turns subtitles Off manually -> late poll MUST NOT re-enable or re-call BobiSubtitleFile!
    sim['visible'] = False
    sim['subtitle_intent'] += 1
    player.clock[0] += 1.0
    player.check_manual_subtitle()
    late = auth.dispatch({
        'boot_id': auth.owner.boot_id,
        'epoch': snap['epoch'],
        'request_id': RID_A,
        'operation': 'apply_manual_subtitle',
        'native_instance': sim['instance'],
    })
    assert late['status'] == 'MANUAL_SUBTITLE_CONFIRMED'
    assert len(sim['commands']) == 1
    assert sim['visible'] is False


def test_pb02r_bt_final_reconstructed_item_applies_and_confirms_over_saved_off(tmp_path, monkeypatch):
    sub_file = tmp_path / 'bt_explicit.ass'
    sub_bytes = '[Script Info]\nTitle: BT Explicit\n'.encode('utf-8')
    sub_file.write_bytes(sub_bytes)
    sub_sha = hashlib.sha256(sub_bytes).hexdigest()

    auth, client, sim, state, holder, sub_root, start_av = _make_native_subtitle_harness(
        tmp_path,
        initial_current_index=1,
        initial_visible=False,
        initial_account=ACCT_A,
    )
    bt_selection = 'bt:' + INFO_HASH
    snap = auth.dispatch({
        'operation': 'select',
        'boot_id': auth.owner.boot_id,
        'epoch': 0,
        'request_id': RID_A,
        'selection_identity': bt_selection,
        'account_scope': ACCT_A,
    })
    prepared = _make_prepared_session(ACCT_A, current_ref=holder)
    intent = manual_subtitle.create(str(sub_file), RID_A, origin='local', account_scope=ACCT_A)
    bt_plugin_url = (
        'plugin://plugin.video.bobbi.torrent/play_magnet?'
        + urlencode({'magnet': MAGNET, 'selection_policy': 'exact', 'request_id': RID_A, 'title': 'BT Movie'})
    )

    # Stage 1: JacktookPLayer passes intent in BT plugin URL and marks _manual_subtitle_pending
    player = _make_runtime_subtitle_player(monkeypatch, client=client, prepared_session=prepared, auto_enabled=False)
    player.data = {
        'selection_policy': 'exact',
        'request_id': RID_A,
        'title': 'BT Movie',
        'url': bt_plugin_url,
        'is_torrent': True,
        'mode': 'movies',
        '_manual_subtitle_intent': intent,
    }
    player.url = bt_plugin_url
    player.playback_session_id = RID_A
    player._owner_context = playback_request.context(snap, RID_A)

    parent_item = RecordingListItem(label='BT Movie', path=bt_plugin_url)
    player.play_video(parent_item)
    assert parent_item.subtitles == []
    assert player._manual_subtitle_pending is True
    assert 'manual_subtitle=' in player.url

    # Stage 2: plugin.video.bobbi.torrent binds final selected file and registers with real PlaybackAuthority
    base_url, query = player.url.split('?', 1)
    parsed_req = torrent_parse_request([base_url, '7', '?' + query])
    window_stub = SimpleNamespace(
        getProperty=lambda key: RID_A if key == 'bobbi_active_player_session' else '',
        setProperty=lambda key, value: None,
    )
    monitor_stub = SimpleNamespace(abortRequested=lambda: False, waitForAbort=lambda s: False)
    bt_owner = TorrentOwner(RID_A, protocol=client, window=window_stub, monitor=monitor_stub)
    bt_owner.prepared_session = prepared
    chosen_file = {'id': 5, 'path': 'Season 01/BT.2160p.Remux.mkv', 'length': 30_000_000_000}
    final_stream_url = f'http://127.0.0.1:18090/stream?link={INFO_HASH}&index=5&play'
    resolution = client.resolve_torrent(RID_A, MAGNET, INFO_HASH, INFO_HASH)

    class StubResolver:
        def __init__(self, backend, owner, session):
            pass

        def resolve(self, request):
            return {
                'info_hash': INFO_HASH,
                'file': chosen_file,
                'resolution': resolution,
                'file_evidence': 'USER_CONFIRMED_FILE',
                'url': final_stream_url,
            }

    bt_resolved = []
    assert torrent_execute(
        parsed_req, bt_owner, None, None, RecordingListItem,
        lambda success, item: bt_resolved.append((success, item)),
        resolver_factory=StubResolver,
    ) is True
    success, final_item = bt_resolved[0]
    assert success is True
    staged_path = final_item.subtitles[0][0]
    assert staged_path.startswith(str(sub_root))
    assert final_item.properties['bobitv.manual_subtitle.sha256'] == sub_sha

    # Stage 3: Final BT file reaches AV_STARTED with prior saved embedded index=1 and visible=False
    final_file_id = final_item.properties['bobitv.file_identity']
    final_url_sha = hashlib.sha256(final_stream_url.encode('utf-8')).hexdigest()
    start_av(RID_A, final_file_id, final_url_sha, attached_sub_path=staged_path)
    player._native_instance = sim['instance']
    assert sim['current_index'] == 1
    assert sim['visible'] is False

    player.handle_subtitle_selection()
    assert len(sim['commands']) == 1
    assert sim['commands'][0][0] == 'subtitle_file'
    assert sim['commands'][0][1]['sha256'] == sub_sha
    assert sim['current_index'] == 2
    assert sim['streams'][2]['path'] == staged_path
    assert sim['visible'] is True

    player.clock[0] += 0.5
    player.check_manual_subtitle()
    assert player._manual_subtitle_done is True
    assert player._manual_subtitle_pending is False


def test_pb02r_later_user_manual_off_or_track_switch_wins_over_delayed_callback(tmp_path):
    sub_file = tmp_path / 'delayed.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nDelayed\n', encoding='utf-8')
    auth, client, sim, state, holder, sub_root, start_av = _make_native_subtitle_harness(
        tmp_path, initial_current_index=1, initial_visible=False, initial_account=ACCT_A
    )
    snap = auth.dispatch({
        'operation': 'select', 'boot_id': auth.owner.boot_id, 'epoch': 0,
        'request_id': RID_A, 'selection_identity': 'direct:1', 'account_scope': ACCT_A,
    })
    ctx = {'boot_id': snap['boot_id'], 'epoch': snap['epoch'], 'request_id': RID_A}
    file_id = 'direct:1|transport:' + 'd' * 64
    url_sha = 'e' * 64
    assert auth.dispatch({**ctx, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                          'file_identity': file_id, 'url_sha256': url_sha})['bound'] is True
    assert auth.dispatch({**ctx, 'operation': 'claim_start', 'route': 'resolved_url'})['status'] == 'CLAIMED'
    intent = manual_subtitle.create(str(sub_file), RID_A, origin='phone_upload', account_scope=ACCT_A)
    reg = auth.dispatch({**ctx, 'operation': 'register_manual_subtitle',
                         'file_identity': file_id, 'manual_subtitle': intent})
    assert reg['registered'] is True

    start_av(RID_A, file_id, url_sha, attached_sub_path=reg['path'])
    # Before delayed callback runs, user explicitly toggled Off (or picked track 1),
    # incrementing native subtitle_intent above subtitle_auto_intent!
    sim['subtitle_intent'] = 1
    sim['visible'] = False
    res = auth.dispatch({**ctx, 'operation': 'apply_manual_subtitle', 'native_instance': sim['instance']})
    assert res == {'status': 'MANUAL_PRESERVED'}
    assert sim['commands'] == []
    assert sim['visible'] is False
    assert sim['current_index'] == 1


def test_pb02r_cancel_title_switch_account_change_tamper_and_control_failure_isolated(tmp_path):
    sub_file = tmp_path / 'isolated.srt'
    sub_file.write_text('1\n00:00:01,000 --> 00:00:02,000\nIsolated\n', encoding='utf-8')

    # Case 1a: Playback-scoped account change raises at PlaybackAuthority outer gate (ZERO subtitle_file sent)
    auth, client, sim, state, holder, sub_root, start_av = _make_native_subtitle_harness(
        tmp_path / 'acct', initial_current_index=1, initial_visible=False, initial_account=ACCT_A
    )
    snap = auth.dispatch({
        'operation': 'select', 'boot_id': auth.owner.boot_id, 'epoch': 0,
        'request_id': RID_A, 'selection_identity': 'direct:1', 'account_scope': ACCT_A,
    })
    ctx = {'boot_id': snap['boot_id'], 'epoch': snap['epoch'], 'request_id': RID_A}
    file_id = 'direct:1|transport:' + '1' * 64
    url_sha = '2' * 64
    assert auth.dispatch({**ctx, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                          'file_identity': file_id, 'url_sha256': url_sha})['bound'] is True
    assert auth.dispatch({**ctx, 'operation': 'claim_start', 'route': 'resolved_url'})['status'] == 'CLAIMED'
    intent = manual_subtitle.create(str(sub_file), RID_A, origin='phone_upload', account_scope=ACCT_A)
    reg = auth.dispatch({**ctx, 'operation': 'register_manual_subtitle',
                         'file_identity': file_id, 'manual_subtitle': intent})
    assert reg['registered'] is True
    start_av(RID_A, file_id, url_sha, attached_sub_path=reg['path'])
    holder[0] = dict(ACCT_B)
    with pytest.raises(RuntimeError, match='ACCOUNT_CHANGED'):
        auth.dispatch({**ctx, 'operation': 'apply_manual_subtitle', 'native_instance': sim['instance']})
    assert sim['commands'] == []

    # Case 1b: Subtitle-scoped account change (unscoped playback, account-bound subtitle) returns STALE
    auth1b, _, sim1b, _, holder1b, _, start_av1b = _make_native_subtitle_harness(
        tmp_path / 'acct1b', initial_current_index=1, initial_visible=False, initial_account=ACCT_A
    )
    snap1b = auth1b.dispatch({
        'operation': 'select', 'boot_id': auth1b.owner.boot_id, 'epoch': 0,
        'request_id': RID_A, 'selection_identity': 'direct:1',
    })
    ctx1b = {'boot_id': snap1b['boot_id'], 'epoch': snap1b['epoch'], 'request_id': RID_A}
    assert auth1b.dispatch({**ctx1b, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                            'file_identity': file_id, 'url_sha256': url_sha})['bound'] is True
    assert auth1b.dispatch({**ctx1b, 'operation': 'claim_start', 'route': 'resolved_url'})['status'] == 'CLAIMED'
    reg1b = auth1b.dispatch({**ctx1b, 'operation': 'register_manual_subtitle',
                             'file_identity': file_id, 'manual_subtitle': intent})
    assert reg1b['registered'] is True
    start_av1b(RID_A, file_id, url_sha, attached_sub_path=reg1b['path'])
    holder1b[0] = dict(ACCT_B)
    assert auth1b.dispatch({**ctx1b, 'operation': 'apply_manual_subtitle',
                            'native_instance': sim1b['instance']}) == {'status': 'STALE'}
    assert sim1b['commands'] == []

    # Case 2: Switch title (new select) clears prior manual_subtitle so it never leaks to RID_B
    auth2, _, sim2, _, _, _, start_av2 = _make_native_subtitle_harness(
        tmp_path / 'switch', initial_current_index=1, initial_visible=False, initial_account=ACCT_A
    )
    snap_a = auth2.dispatch({
        'operation': 'select', 'boot_id': auth2.owner.boot_id, 'epoch': 0,
        'request_id': RID_A, 'selection_identity': 'direct:1', 'account_scope': ACCT_A,
    })
    ctx_a = {'boot_id': snap_a['boot_id'], 'epoch': snap_a['epoch'], 'request_id': RID_A}
    auth2.dispatch({**ctx_a, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                    'file_identity': file_id, 'url_sha256': url_sha})
    auth2.dispatch({**ctx_a, 'operation': 'claim_start', 'route': 'resolved_url'})
    assert auth2.dispatch({**ctx_a, 'operation': 'register_manual_subtitle',
                           'file_identity': file_id, 'manual_subtitle': intent})['registered'] is True
    snap_b = auth2.dispatch({
        'operation': 'select', 'boot_id': auth2.owner.boot_id, 'epoch': snap_a['epoch'],
        'request_id': RID_B, 'selection_identity': 'direct:2', 'account_scope': ACCT_A,
    })
    assert auth2.manual_subtitle is None
    ctx_b = {'boot_id': snap_b['boot_id'], 'epoch': snap_b['epoch'], 'request_id': RID_B}
    file_id_b = 'direct:2|transport:' + '3' * 64
    auth2.dispatch({**ctx_b, 'operation': 'bind_file', 'selection_identity': 'direct:2',
                    'file_identity': file_id_b, 'url_sha256': '4' * 64})
    auth2.dispatch({**ctx_b, 'operation': 'claim_start', 'route': 'resolved_url'})
    start_av2(RID_B, file_id_b, '4' * 64)
    assert auth2.dispatch({**ctx_b, 'operation': 'apply_manual_subtitle',
                           'native_instance': sim2['instance']}) == {'status': 'NO_MANUAL_SUBTITLE'}
    assert sim2['commands'] == []

    # Case 3: Control unavailable does not falsely claim confirmed; retries stop
    auth3, _, sim3, _, _, _, start_av3 = _make_native_subtitle_harness(
        tmp_path / 'ctrlfail', initial_current_index=1, initial_visible=False,
        initial_account=ACCT_A, queue_accepts=False,
    )
    snap3 = auth3.dispatch({
        'operation': 'select', 'boot_id': auth3.owner.boot_id, 'epoch': 0,
        'request_id': RID_A, 'selection_identity': 'direct:1', 'account_scope': ACCT_A,
    })
    ctx3 = {'boot_id': snap3['boot_id'], 'epoch': snap3['epoch'], 'request_id': RID_A}
    auth3.dispatch({**ctx3, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                    'file_identity': file_id, 'url_sha256': url_sha})
    auth3.dispatch({**ctx3, 'operation': 'claim_start', 'route': 'resolved_url'})
    reg3 = auth3.dispatch({**ctx3, 'operation': 'register_manual_subtitle',
                           'file_identity': file_id, 'manual_subtitle': intent})
    assert reg3['registered'] is True
    start_av3(RID_A, file_id, url_sha, attached_sub_path=reg3['path'])
    assert auth3.dispatch({**ctx3, 'operation': 'apply_manual_subtitle',
                           'native_instance': sim3['instance']}) == {'status': 'CONTROL_UNAVAILABLE'}
    assert len(sim3['commands']) == 1
    # Second call stays retired (no infinite retry loop)
    assert auth3.dispatch({**ctx3, 'operation': 'apply_manual_subtitle',
                           'native_instance': sim3['instance']}) == {'status': 'CONTROL_UNAVAILABLE'}
    assert len(sim3['commands']) == 1

    # Case 4: Unsupported format (.txt) does not register for native BobiSubtitleFile or guess index 0
    txt_sub = tmp_path / 'notes.txt'
    txt_sub.write_text('not srt\n', encoding='utf-8')
    txt_intent = manual_subtitle.create(str(txt_sub), RID_A, origin='local', account_scope=ACCT_A)
    assert txt_intent is not None
    auth4, _, _, _, _, _, _ = _make_native_subtitle_harness(tmp_path / 'fmt', initial_account=ACCT_A)
    snap4 = auth4.dispatch({
        'operation': 'select', 'boot_id': auth4.owner.boot_id, 'epoch': 0,
        'request_id': RID_A, 'selection_identity': 'direct:1', 'account_scope': ACCT_A,
    })
    ctx4 = {'boot_id': snap4['boot_id'], 'epoch': snap4['epoch'], 'request_id': RID_A}
    auth4.dispatch({**ctx4, 'operation': 'bind_file', 'selection_identity': 'direct:1',
                    'file_identity': file_id, 'url_sha256': url_sha})
    auth4.dispatch({**ctx4, 'operation': 'claim_start', 'route': 'resolved_url'})
    reg4 = auth4.dispatch({**ctx4, 'operation': 'register_manual_subtitle',
                           'file_identity': file_id, 'manual_subtitle': txt_intent})
    assert reg4['registered'] is False
    assert auth4.manual_subtitle is None
