"""DATA-01 positive regression suite: deep-directory history & catalog relocation.

Covers production PanService, pan_history, CatalogService, Host, pan_playback,
and real provider adapters (115, Aliyun, Xunlei, Quark/paginated, cursor).
Uses controlled in-memory/loopback fixtures; no live cloud credentials or device IO.
"""
from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.core/lib'))

from bobbi_core.file_ref import from_selected
from bobbi_platform import pan_115, pan_115_cipher, pan_aliyun, pan_xunlei
from bobbi_platform.account_manager import AccountManager
from bobbi_platform.catalog_service import CatalogService
from bobbi_platform.host import Host
from bobbi_platform.libraries import Registry
from bobbi_platform.pan_accounts import PanError
from bobbi_platform.pan_history import MAX_TOTAL_PAGES, prepare_file_play, prepare_history_play
from bobbi_platform.pan_service import PanService
from test_accounts import credential
from test_ce2096_pan_accounts import saved as quark_saved
from test_ce2096_pan_playback import entry as playback_entry
from test_ce2097_file_history import database, history, playback
from test_media_library_index import insert


def _make_files(count, *, prefix='f', ext='.mkv', size=1024):
    return [
        dict(file_id=f'{prefix}{i:04d}', name=f'Episode {i:04d}{ext}', size=size, directory=False)
        for i in range(1, count + 1)
    ]


def _make_quark_service(tmp_path, files_by_parent, *, clock=None, cap_page_size=None, report_total=False):
    calls = []
    kwargs = {'clock': clock} if clock is not None else {}
    service = PanService(tmp_path, SimpleNamespace(snapshot=lambda: {}), **kwargs)
    expected = service.accounts.install(quark_saved(), service.accounts.snapshot('quark'))

    def listing(parent, page, size):
        calls.append(dict(parent=parent, page=page, size=size))
        rows = files_by_parent.get(parent, [])
        effective = min(size, cap_page_size) if cap_page_size else size
        offset = (page - 1) * effective
        if offset > len(rows):
            raise PanError('PAN_REPLY_INVALID')
        chunk = deepcopy(rows[offset:offset + effective])
        has_more = offset + len(chunk) < len(rows)
        reply = dict(items=chunk, page=page, has_more=has_more)
        if report_total:
            op = getattr(listing, '_op', None)
            if op is not None and callable(getattr(op, 'frontier_verifier', None)):
                op.frontier_verifier(parent, chunk, page=page, size=effective, total=len(rows), has_more=has_more)
            reply['declared_total'] = len(rows)
        return reply

    class _Client:
        def __init__(self):
            self.session = SimpleNamespace(operation=None)

        def list_files(self, parent, page, size):
            listing._op = self.session.operation
            return listing(parent, page, size)

    service.client_factory = lambda *a: _Client()
    return service, expected, calls


# ---------------------------------------------------------------------------
# 1. 100-item fixture: items 80, 81, 100 + legacy history + ordinary page 9
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('position', [80, 81, 100])
def test_100_item_legacy_history_relocates_80_81_100_and_preserves_ordinary_page_9(tmp_path, position):
    files = _make_files(100)
    service, expected, calls = _make_quark_service(tmp_path, {'0': files})
    try:
        target = files[position - 1]
        ref = from_selected(expected, target, '0')
        req = uuid4().hex
        # Legacy history record: no locator field at all.
        result = prepare_history_play(service, dict(file_ref=ref), req)
        assert result == {'ticket': req}
        claimed = service.claim_play(req)
        assert claimed['file_ref'] == ref and claimed['selected'] == target

        # Ordinary page-9 browsing (size=10) still works identically.
        page9 = service.list_files(expected, '0', 9)
        assert [row['file_id'] for row in page9['items']] == [f'f{i:04d}' for i in range(81, 91)]
        direct_req = uuid4().hex
        direct = service.prepare_play(expected, page9['items'][0], request_id=direct_req)
        assert direct == {'ticket': direct_req}
        assert service.claim_play(direct_req)['selected']['file_id'] == 'f0081'
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 2. Deeper directories (>100: 210 & 350 items), bounded continuation, ceiling
# ---------------------------------------------------------------------------

def test_210_item_directory_resumable_continuation_without_locator(tmp_path):
    files = _make_files(210)
    service, expected, calls = _make_quark_service(tmp_path, {'0': files})
    try:
        target = files[209]  # Item 210 -> page 11 at size=20
        ref = from_selected(expected, target, '0')
        req = uuid4().hex

        round1 = prepare_history_play(service, dict(file_ref=ref), req, resumable=True)
        assert round1['status'] == 'incomplete'
        assert round1['can_continue'] is True
        assert round1['pages_scanned'] == 8
        assert round1['next_page'] == 9
        assert len(calls) == 8
        assert not service.play_tickets

        round2 = prepare_history_play(
            service, dict(file_ref=ref), req, continuation=round1['continuation'], resumable=True
        )
        assert round2 == {'ticket': req}
        assert [c['page'] for c in calls] == list(range(1, 12))
        claimed = service.claim_play(req)
        assert claimed['file_ref'] == ref and claimed['selected'] == target
    finally:
        service.close()


def test_210_item_non_resumable_raises_budget_exhausted_with_continuation_and_resumes(tmp_path):
    files = _make_files(210)
    service, expected, calls = _make_quark_service(tmp_path, {'0': files})
    try:
        target = files[209]
        ref = from_selected(expected, target, '0')
        req = uuid4().hex
        with pytest.raises(PanError, match='^PAN_BUDGET_EXHAUSTED$') as exc:
            prepare_history_play(service, dict(file_ref=ref), req)
        token = getattr(exc.value, 'continuation', None)
        assert token and not service.play_tickets
        resumed = prepare_history_play(service, dict(file_ref=ref), req, continuation=token)
        assert resumed == {'ticket': req}
        assert service.claim_play(req)['selected'] == target
    finally:
        service.close()


def test_provider_capped_10_per_page_reaches_item_210_across_three_bounded_rounds(tmp_path):
    files = _make_files(220)
    service, expected, calls = _make_quark_service(tmp_path, {'0': files}, cap_page_size=10)
    try:
        target = files[209]  # Item 210 -> page 21 when upstream caps to 10/page
        ref = from_selected(expected, target, '0')
        req = uuid4().hex
        r1 = prepare_history_play(service, dict(file_ref=ref), req, resumable=True)
        assert r1['status'] == 'incomplete' and r1['pages_scanned'] == 8
        r2 = prepare_history_play(service, dict(file_ref=ref), req, continuation=r1['continuation'], resumable=True)
        assert r2['status'] == 'incomplete' and r2['pages_scanned'] == 16
        r3 = prepare_history_play(service, dict(file_ref=ref), req, continuation=r2['continuation'], resumable=True)
        assert r3 == {'ticket': req}
        assert len(calls) == 21
        assert service.claim_play(req)['selected'] == target
    finally:
        service.close()


def test_hard_page_ceiling_prevents_infinite_scan(tmp_path):
    service, expected, calls = _make_quark_service(tmp_path, {'0': []})
    try:
        ref = from_selected(expected, dict(file_id='missing', name='Gone.mkv', size=1024, directory=False), '0')
        count = [0]
        def endless(parent, page, size):
            count[0] += 1
            return dict(
                items=[dict(file_id=f'other-{page}-{i}', name=f'Other {page}-{i}.mkv', size=1024, directory=False)
                       for i in range(size)],
                page=page,
                has_more=True,
            )
        service.client_factory = lambda *a: SimpleNamespace(list_files=endless)
        req = uuid4().hex
        token = None
        rounds = 0
        with pytest.raises(PanError, match='^PAN_BUDGET_EXHAUSTED$') as exc:
            while True:
                rounds += 1
                res = prepare_history_play(service, dict(file_ref=ref), req, continuation=token, resumable=True)
                token = res['continuation']
                assert rounds <= 20
        assert getattr(exc.value, 'continuation', None) is None
        assert count[0] == MAX_TOTAL_PAGES
        assert not service.play_tickets
    finally:
        service.close()


def test_cursor_paginated_provider_resumes_and_rejects_cursor_cycle(tmp_path):
    files = _make_files(210)
    service = PanService(tmp_path, SimpleNamespace(snapshot=lambda: {}))
    try:
        creds = dict(
            provider='139', subject='13800138000', auth_token='tok',
            device_id='dev123', pds=True, route='https://personal.yun.139.com/hcy',
        )
        expected = service.accounts.install(creds, service.accounts.snapshot('139'))
        calls = []
        cycle_mode = [False]

        def list_cursor(parent, page, size=10, cursor=''):
            calls.append((page, cursor, size))
            offset = (page - 1) * size
            chunk = deepcopy(files[offset:offset + size])
            for row in chunk:
                row['listing'] = dict(parent=parent, page=page, size=size, cursor=cursor)
            has_more = offset + len(chunk) < len(files)
            nxt = 'cur-loop' if cycle_mode[0] else (f'cur-{page + 1}' if has_more else '')
            return dict(items=chunk, page=page, has_more=has_more, next_cursor=nxt)

        service.client_factory = lambda *a: SimpleNamespace(list_files=list_cursor)
        target = files[209]
        ref = from_selected(expected, target, '0')
        req = uuid4().hex
        r1 = prepare_history_play(service, dict(file_ref=ref), req, resumable=True)
        assert r1['status'] == 'incomplete' and r1['pages_scanned'] == 8
        r2 = prepare_history_play(service, dict(file_ref=ref), req, continuation=r1['continuation'], resumable=True)
        assert r2 == {'ticket': req}
        claimed = service.claim_play(req)
        assert claimed['file_ref'] == ref
        assert claimed['selected']['listing']['cursor'] == 'cur-11'

        # Cursor cycle must fail explicitly with PAN_PAGE_EXPIRED (cold scan with no hint).
        service.location_hints.clear()
        cycle_mode[0] = True
        with pytest.raises(PanError, match='^PAN_PAGE_EXPIRED$'):
            prepare_history_play(service, dict(file_ref=ref), uuid4().hex, resumable=True)
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 3. Provider stable-ID locate_file: 115, Aliyun, Xunlei (verified admission)
# ---------------------------------------------------------------------------

def test_115_locate_file_deep_directory_and_closed_loop_history_resume(tmp_path, database, monkeypatch):
    legacy = AccountManager(tmp_path / '115-os_linux.json')
    legacy.install(credential(), legacy.snapshot())
    rows = [
        dict(fid=str(1000 + i), cid='42', n=f'Movie {i:03d}.mkv', s='1024', sha=f'{i:040x}', pc=f'pc{i}', aid=1)
        for i in range(1, 251)
    ]
    wire_calls = []

    class Wire115:
        def __init__(self):
            self.operation = None
            self.target_row = deepcopy(rows[249])  # Item 250

        def request(self, url, **kwargs):
            if self.operation is not None:
                self.operation.consume_request()
            wire_calls.append((url, deepcopy(kwargs)))
            if url == pan_115.WEB + '/files':
                q = kwargs['query']
                off, lim = q['offset'], q['limit']
                return dict(state=True, path=[dict(cid=q['cid'])], count=len(rows),
                            offset=off, data=deepcopy(rows[off:off + lim]))
            if url == pan_115.WEB + '/files/get_info':
                fid = kwargs['query']['file_id']
                if fid == self.target_row['fid']:
                    return dict(state=True, data=[deepcopy(self.target_row)])
                return dict(state=True, data=[])
            raise AssertionError(f'Unexpected URL {url}')

    wire = Wire115()
    pans = PanService(tmp_path, legacy, client_factory=lambda p, s: pan_115.Client(s, session=wire))
    try:
        expected = pans.accounts.snapshot('115')
        # Directory -> play -> stop -> history resume on item 250 (page 25 at size=10).
        page25 = pans.list_files(expected, '42', 25)
        item250 = page25['items'][-1]
        assert item250['file_id'] == '1250'
        play_ticket = pans.prepare_play(expected, item250)['ticket']
        claimed = pans.claim_play(play_ticket)
        storage, _ = database
        files_db = history.FileHistory(storage.PickleDatabase())
        ctx = files_db.begin(claimed['file_ref'])
        assert files_db.save(playback(ctx, position=42))
        record = files_db.get(claimed['file_ref']['id'])

        # Simulate restart / empty cache and no location hints.
        pans.directory_cache.clear()
        pans.location_hints.clear()
        wire_calls.clear()

        resume_req = uuid4().hex
        resumed = prepare_history_play(pans, record, resume_req)
        assert resumed == {'ticket': resume_req}
        assert [url for url, _ in wire_calls] == [pan_115.WEB + '/files/get_info']
        resumed_claim = pans.claim_play(resume_req)
        assert resumed_claim['file_ref'] == claimed['file_ref']
        assert resumed_claim['selected'] == item250

        # Same-ID rename keeps identity and succeeds per same_file contract.
        wire.target_row['n'] = 'Renamed 250.mkv'
        rename_req = uuid4().hex
        assert prepare_history_play(pans, record, rename_req) == {'ticket': rename_req}
        assert pans.claim_play(rename_req)['selected']['name'] == 'Renamed 250.mkv'

        # Wrong parent, trashed (aid!=1), size change, sha1 change all fail with PAN_FILE_CHANGED.
        for field, bad_value in [('cid', '999'), ('aid', 120), ('s', '2048'), ('sha', 'f' * 40)]:
            saved_row = deepcopy(wire.target_row)
            wire.target_row[field] = bad_value
            try:
                with pytest.raises(PanError, match='^PAN_FILE_CHANGED$'):
                    prepare_history_play(pans, record, uuid4().hex)
                assert not pans.play_tickets
            finally:
                wire.target_row = saved_row
    finally:
        pans.close()


def test_aliyun_locate_file_verifies_parent_and_falls_back_when_parent_omitted(tmp_path):
    service = PanService(tmp_path, SimpleNamespace(snapshot=lambda: {}))
    try:
        creds = dict(
            provider='aliyun', subject='u1', access_token='at', refresh_token='rt',
            expires_at=9999999999, device_id='dev1', drives={'default': 'drv1'},
        )
        expected = service.accounts.install(creds, service.accounts.snapshot('aliyun'))
        files = [
            dict(drive_id='drv1', file_id=f'af{i:04d}', parent_file_id='dir1',
                 name=f'Ep {i:04d}.mkv', size=2048, type='file', content_hash=f'h{i:04d}')
            for i in range(1, 211)
        ]
        target_row = deepcopy(files[209])
        mode = {'omit_parent': False, 'wrong_parent': False, 'trashed': False, 'not_found': False, 'bad_hash': False}
        api_calls = []

        class FakeAliyunSession:
            operation = None

            def request(self, url, body=None, headers=None):
                if self.operation is not None:
                    self.operation.consume_request()
                api_calls.append(url)
                if url.endswith('/v2/file/get'):
                    if mode['not_found']:
                        return {'code': 'NotFound.File'}
                    row = deepcopy(target_row)
                    if mode['omit_parent']:
                        row.pop('parent_file_id', None)
                    if mode['wrong_parent']:
                        row['parent_file_id'] = 'otherdir'
                    if mode['trashed']:
                        row['trashed'] = True
                    if mode['bad_hash']:
                        row['content_hash'] = 'tampered'
                    return row
                if url.endswith('/adrive/v3/file/list'):
                    marker = body.get('marker', '')
                    start = int(marker) if marker else 0
                    lim = body['limit']
                    chunk = deepcopy(files[start:start + lim])
                    nxt = str(start + len(chunk)) if start + len(chunk) < len(files) else ''
                    return {'items': chunk, 'next_marker': nxt}
                raise AssertionError(url)

        service.client_factory = lambda p, s: pan_aliyun.Client(s, session=FakeAliyunSession())
        ref = from_selected(expected, pan_aliyun.entry(target_row, 'drv1'), 'drv1:dir1')

        # 1. Direct locate succeeds in 1 API call for item #210.
        req1 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req1) == {'ticket': req1}
        assert len(api_calls) == 1 and api_calls[0].endswith('/v2/file/get')
        assert service.claim_play(req1)['file_ref'] == ref

        # 2. Wrong parent, trashed, not_found, bad_hash all reject with PAN_FILE_CHANGED.
        for flag in ('wrong_parent', 'trashed', 'not_found', 'bad_hash'):
            mode[flag] = True
            try:
                with pytest.raises(PanError, match='^PAN_FILE_CHANGED$'):
                    prepare_history_play(service, dict(file_ref=ref), uuid4().hex)
            finally:
                mode[flag] = False

        # 3. Missing parent_file_id safely falls back to bounded resumable cursor listing.
        mode['omit_parent'] = True
        api_calls.clear()
        req2 = uuid4().hex
        r1 = prepare_history_play(service, dict(file_ref=ref), req2, resumable=True)
        assert r1['status'] == 'incomplete' and r1['pages_scanned'] == 8
        r2 = prepare_history_play(service, dict(file_ref=ref), req2, continuation=r1['continuation'], resumable=True)
        assert r2 == {'ticket': req2}
        assert service.claim_play(req2)['file_ref'] == ref
    finally:
        service.close()


def test_xunlei_locate_file_verifies_parent_hash_and_trashed(tmp_path):
    service = PanService(tmp_path, SimpleNamespace(snapshot=lambda: {}))
    try:
        creds = dict(
            provider='xunlei', subject='xu1', access_token='at', refresh_token='rt',
            expires_at=9999999999, device_id='dev1',
        )
        expected = service.accounts.install(creds, service.accounts.snapshot('xunlei'))
        raw = dict(
            id='xf250', parent_id='folder9', name='Film 250.mkv', size='4096',
            kind='drive#file', trashed=False, phase='PHASE_TYPE_COMPLETE',
            modified_time='2026-12-01T00:00:00Z', hash='abc123',
        )
        current_raw = [deepcopy(raw)]

        class FakeXunleiSession:
            operation = None

            def request(self, url, query=None, body=None, headers=None):
                if self.operation is not None:
                    self.operation.consume_request()
                if 'captcha/init' in url:
                    return dict(captcha_token='cap-tok', expires_in=300)
                if url.endswith('/drive/v1/files/xf250'):
                    return deepcopy(current_raw[0])
                raise AssertionError(url)

        service.client_factory = lambda p, s: pan_xunlei.Client(s, session=FakeXunleiSession())
        ref = from_selected(expected, pan_xunlei.entry(raw), 'folder9')
        req = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req) == {'ticket': req}
        assert service.claim_play(req)['file_ref'] == ref

        for bad in (dict(raw, parent_id='wrong'), dict(raw, trashed=True), dict(raw, hash='different')):
            current_raw[0] = bad
            with pytest.raises(PanError, match='^PAN_FILE_CHANGED$'):
                prepare_history_play(service, dict(file_ref=ref), uuid4().hex)
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 4. Hints, shifts (+/-1 page), reordering, stale/expired locator, mutations
# ---------------------------------------------------------------------------

def test_hint_accelerates_deep_relocation_and_handles_insertions_deletions_reorders(tmp_path):
    files = _make_files(220)
    service, expected, calls = _make_quark_service(tmp_path, {'0': files})
    try:
        target = files[209]  # Item 210
        ref = from_selected(expected, target, '0')
        # Browse page 21 (size=10) and prepare_play -> records warm hint (page=21, size=10).
        p21 = service.list_files(expected, '0', 21)
        t0 = service.prepare_play(expected, p21['items'][9])['ticket']
        service.claim_play(t0)
        calls.clear()

        # 1. Warm hint hits item 210 in 1 fresh call!
        req1 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req1) == {'ticket': req1}
        assert len(calls) == 1 and calls[0]['page'] == 21
        assert service.claim_play(req1)['selected'] == target

        # 2. Insertion shifts item 210 -> position 215 (page 22 at size=10): found via +1 neighbor!
        for k in range(5):
            files.insert(0, dict(file_id=f'ins{k}', name=f'Inserted {k}.mkv', size=512, directory=False))
        calls.clear()
        req2 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req2) == {'ticket': req2}
        assert len(calls) == 2 and [c['page'] for c in calls] == [21, 22]
        assert service.claim_play(req2)['selected'] == target

        # 3. Deletion shifts item back from page 22 -> page 21: found via -1 neighbor!
        del files[:10]
        calls.clear()
        req3 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req3) == {'ticket': req3}
        assert 2 <= len(calls) <= 3 and calls[0]['page'] == 22
        assert service.claim_play(req3)['selected'] == target

        # 4. Major reorder moves target to position 3 (page 1): stale hint cleared, falls back to page 1!
        files.remove(target)
        files.insert(2, target)
        calls.clear()
        req4 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req4) == {'ticket': req4}
        assert service.claim_play(req4)['selected'] == target

        # 5. Stale out-of-range / malformed locator is safely discarded, never grants access.
        req5 = uuid4().hex
        assert prepare_history_play(
            service, dict(file_ref=ref), req5, locator=dict(page=999, size=20)
        ) == {'ticket': req5}
        assert service.claim_play(req5)['selected'] == target
    finally:
        service.close()


def test_directory_mutation_between_rounds_invalidates_continuation(tmp_path):
    files = _make_files(210)
    service, expected, calls = _make_quark_service(tmp_path, {'0': files}, report_total=True)
    try:
        target = files[209]
        ref = from_selected(expected, target, '0')
        req = uuid4().hex
        r1 = prepare_history_play(service, dict(file_ref=ref), req, resumable=True)
        assert r1['status'] == 'incomplete'

        # Mutate directory size on server between Round 1 and Round 2.
        files.insert(0, dict(file_id='new1', name='New.mkv', size=512, directory=False))
        with pytest.raises(PanError, match='^PAN_PAGE_EXPIRED$'):
            prepare_history_play(service, dict(file_ref=ref), req, continuation=r1['continuation'], resumable=True)
        assert not service.play_tickets

        # Also: explicit directory refresh invalidates pending continuation via directory_revision.
        req2 = uuid4().hex
        r1b = prepare_history_play(service, dict(file_ref=ref), req2, resumable=True)
        service.list_files(expected, '0', 1, refresh=True)
        with pytest.raises(PanError, match='^PAN_PAGE_EXPIRED$'):
            prepare_history_play(service, dict(file_ref=ref), req2, continuation=r1b['continuation'], resumable=True)
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 5. Duplicate filenames, wrong parent, deleted, rename vs size/fingerprint
# ---------------------------------------------------------------------------

def test_duplicate_filenames_deleted_wrong_parent_and_rename_vs_size(tmp_path):
    files = _make_files(100)
    # Put a same-named imposter with same size on page 1!
    files[0] = dict(file_id='imposter', name='Episode 0081.mkv', size=1024, directory=False)
    other_dir = [deepcopy(files[80])]
    service, expected, _ = _make_quark_service(tmp_path, {'0': files, 'other': other_dir})
    try:
        real81 = files[80]
        ref = from_selected(expected, real81, '0')

        # Must skip page-1 imposter and admit real f0081 on page 5.
        req1 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req1) == {'ticket': req1}
        assert service.claim_play(req1)['selected']['file_id'] == 'f0081'

        # Same-ID rename succeeds per existing same_file contract.
        files[80] = dict(real81, name='Episode 0081 Director Cut.mkv')
        req2 = uuid4().hex
        assert prepare_history_play(service, dict(file_ref=ref), req2) == {'ticket': req2}
        assert service.claim_play(req2)['selected']['name'] == 'Episode 0081 Director Cut.mkv'

        # Size change on same ID fails with PAN_FILE_CHANGED.
        files[80] = dict(real81, size=2048)
        with pytest.raises(PanError, match='^PAN_FILE_CHANGED$'):
            prepare_history_play(service, dict(file_ref=ref), uuid4().hex)

        # Delete real f0081 while same-named imposter remains in '0' and real copy exists in 'other'.
        files.pop(80)
        with pytest.raises(PanError, match='^PAN_FILE_CHANGED$'):
            prepare_history_play(service, dict(file_ref=ref), uuid4().hex)
        assert not service.play_tickets
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 6. Account switch, epoch, cancel, deadline, late request, idempotency
# ---------------------------------------------------------------------------

def test_account_switch_aba_epoch_cancel_late_request_deadline_and_idempotency(tmp_path):
    now = [100.0]
    files = _make_files(210)
    service, expected_a, calls = _make_quark_service(tmp_path, {'0': files}, clock=lambda: now[0])
    try:
        target = files[209]
        ref_a = from_selected(expected_a, target, '0')

        # 1. Account switch A -> B blocks continuation token from A, and A -> B -> A never revives it.
        req_a = uuid4().hex
        r1 = prepare_history_play(service, dict(file_ref=ref_a), req_a, resumable=True)
        expected_b = service.accounts.install(quark_saved(uid='user-b'), expected_a)
        ref_b = from_selected(expected_b, target, '0')
        with pytest.raises(PanError, match='^PAN_ACCOUNT_CHANGED$'):
            prepare_history_play(service, dict(file_ref=ref_a), req_a, continuation=r1['continuation'], resumable=True)
        with pytest.raises(PanError, match='^(PAN_ACCOUNT_CHANGED|PAN_PAGE_EXPIRED)$'):
            prepare_history_play(service, dict(file_ref=ref_b), req_a, continuation=r1['continuation'], resumable=True)
        # Switch back to A (new epoch): old token is permanently cancelled/invalid!
        service.accounts.install(quark_saved(), expected_b)
        with pytest.raises(PanError, match='^(PAN_ACCOUNT_CHANGED|PAN_PAGE_EXPIRED|PAN_SELECTION_CANCELLED)$'):
            prepare_history_play(service, dict(file_ref=ref_a), req_a, continuation=r1['continuation'], resumable=True)

        # Re-establish current scope for subsequent checks.
        expected = service.accounts.snapshot('quark')
        ref = from_selected(expected, target, '0')

        # 2. Late/mismatched request_id cannot hijack another request's continuation token.
        req1 = uuid4().hex
        req2 = uuid4().hex
        r_owner = prepare_history_play(service, dict(file_ref=ref), req1, resumable=True)
        with pytest.raises(PanError, match='^PAN_PAGE_EXPIRED$'):
            prepare_history_play(service, dict(file_ref=ref), req2, continuation=r_owner['continuation'], resumable=True)

        # 3. Explicit cancellation between rounds prevents continuation.
        req_c = uuid4().hex
        rc = prepare_history_play(service, dict(file_ref=ref), req_c, resumable=True)
        service.cancel_operation(expected, req_c)
        with pytest.raises(PanError, match='^PAN_SELECTION_CANCELLED$'):
            prepare_history_play(service, dict(file_ref=ref), req_c, continuation=rc['continuation'], resumable=True)

        # 4. Deadline expiry yields PAN_BUDGET_EXHAUSTED with NO continuation token.
        orig_factory = service.client_factory
        def slow_factory(*a):
            inner = orig_factory(*a)
            orig_list = inner.list_files
            def slow_list(parent, page, size):
                now[0] += 10.0  # 3 pages exceed 24s deadline
                return orig_list(parent, page, size)
            inner.list_files = slow_list
            return inner
        service.client_factory = slow_factory
        with pytest.raises(PanError, match='^PAN_BUDGET_EXHAUSTED$') as dl_exc:
            prepare_history_play(service, dict(file_ref=ref), uuid4().hex, resumable=True)
        assert getattr(dl_exc.value, 'continuation', None) is None
        service.client_factory = orig_factory

        # 5. Same-request idempotency (before and after claim) + conflict rejection.
        req_idem = uuid4().hex
        calls.clear()
        p1 = prepare_history_play(service, dict(file_ref=ref), req_idem, resumable=True)
        p2 = prepare_history_play(service, dict(file_ref=ref), req_idem, continuation=p1['continuation'], resumable=True)
        assert p2 == {'ticket': req_idem}
        calls_after_ok = len(calls)
        # Repeat before claim -> returns same ticket, 0 extra calls.
        assert prepare_history_play(service, dict(file_ref=ref), req_idem) == {'ticket': req_idem}
        assert len(calls) == calls_after_ok
        # Claim once, then repeat -> returns same ticket without reminting!
        assert service.claim_play(req_idem)['selected'] == target
        assert prepare_history_play(service, dict(file_ref=ref), req_idem) == {'ticket': req_idem}
        assert not service.play_tickets and len(calls) == calls_after_ok
        # Reusing req_idem for a different file fails explicitly!
        other_ref = from_selected(expected, files[0], '0')
        with pytest.raises(PanError, match='^PAN_SELECTION_INVALID$'):
            prepare_history_play(service, dict(file_ref=other_ref), req_idem)
    finally:
        service.close()


# ---------------------------------------------------------------------------
# 7. Shared CatalogService path & pan_playback UI continuation
# ---------------------------------------------------------------------------

def test_catalog_service_deep_relocation_continuation_idempotency_and_real_errors(tmp_path):
    files = _make_files(210)
    pans, expected, calls = _make_quark_service(tmp_path, {'folder': files})
    registry = Registry(tmp_path / 'libraries.sqlite3')
    source = registry.save_directory('Long Folder', expected, 'folder')
    registry.close()
    catalog = CatalogService(tmp_path, pans)
    try:
        ref81 = from_selected(expected, files[80], 'folder')
        ref210 = from_selected(expected, files[209], 'folder')
        ref_gone = from_selected(expected, dict(file_id='gone', name='Gone.mkv', size=1024, directory=False), 'folder')
        insert(catalog.index, [ref81, ref210, ref_gone], source['id'], expected)

        # Item 81 succeeds in 1 call through catalog_prepare_play.
        req81 = uuid4().hex
        res81 = catalog.dispatch('catalog_prepare_play', dict(
            expected=expected, object_id=ref81['id'], request_id=req81, intent='play'
        ))
        assert res81 == {'ticket': req81}
        assert pans.claim_play(req81)['file_ref'] == ref81

        # Item 210 succeeds via bounded resumable continuation + stays idempotent.
        req210 = uuid4().hex
        c1 = catalog.dispatch('catalog_prepare_play', dict(
            expected=expected, object_id=ref210['id'], request_id=req210, intent='play', resumable=True
        ))
        assert c1['status'] == 'incomplete' and c1['can_continue'] is True
        # Wrong continuation token is rejected, never succeeds.
        with pytest.raises(ValueError, match='^CATALOG_RECHECK_INCOMPLETE$'):
            catalog.dispatch('catalog_prepare_play', dict(
                expected=expected, object_id=ref210['id'], request_id=req210,
                intent='play', continuation='0' * 32, resumable=True,
            ))
        c2 = catalog.dispatch('catalog_prepare_play', dict(
            expected=expected, object_id=ref210['id'], request_id=req210,
            intent='play', continuation=c1['continuation'], resumable=True,
        ))
        assert c2 == {'ticket': req210}
        assert pans.claim_play(req210)['file_ref'] == ref210
        # Idempotent replay after claim does not remint.
        assert catalog.dispatch('catalog_prepare_play', dict(
            expected=expected, object_id=ref210['id'], request_id=req210, intent='play',
        )) == {'ticket': req210}
        assert not pans.play_tickets

        # Genuine deleted file still raises PAN_FILE_CHANGED (never masked as success/incomplete!).
        req_gone = uuid4().hex
        g1 = catalog.dispatch('catalog_prepare_play', dict(
            expected=expected, object_id=ref_gone['id'], request_id=req_gone, intent='play', resumable=True
        ))
        assert g1['status'] == 'incomplete'
        with pytest.raises(PanError, match='^PAN_FILE_CHANGED$'):
            catalog.dispatch('catalog_prepare_play', dict(
                expected=expected, object_id=ref_gone['id'], request_id=req_gone,
                intent='play', continuation=g1['continuation'], resumable=True,
            ))

        # Source removal between Round 1 and Round 2 is enforced.
        pans.location_hints.clear()
        req_rm = uuid4().hex
        rm1 = catalog.dispatch('catalog_prepare_play', dict(
            expected=expected, object_id=ref210['id'], request_id=req_rm, intent='play', resumable=True
        ))
        catalog.dispatch('catalog_remove', dict(expected=expected, source_id=source['id']))
        with pytest.raises(ValueError, match='^CATALOG_SOURCE_UNAVAILABLE$'):
            catalog.dispatch('catalog_prepare_play', dict(
                expected=expected, object_id=ref210['id'], request_id=req_rm,
                intent='play', continuation=rm1['continuation'], resumable=True,
            ))
    finally:
        catalog.close()
        pans.close()


@pytest.mark.parametrize('user_continues', [True, False])
def test_pan_playback_advances_automatically_until_visit_revoked(playback_entry, monkeypatch, user_continues):
    entry = playback_entry
    req = uuid4().hex
    rpc_calls = []
    prompts = []

    def rpc(action, body, timeout=28):
        rpc_calls.append((action, deepcopy(body)))
        if 'continuation' not in body:
            return dict(status='incomplete', continuation='a' * 32, pages_scanned=8, can_continue=True)
        assert body['continuation'] == 'a' * 32
        return dict(ticket=req)

    monkeypatch.setattr(
        sys.modules['xbmcgui'],
        'Dialog',
        lambda: SimpleNamespace(yesno=lambda title, msg: prompts.append((title, msg)) or user_continues),
    )
    binding = SimpleNamespace(is_current=lambda: not rpc_calls or user_continues)
    ok = entry.module._prepare_ticket(
        'pan_prepare_history_play', dict(history_id='1' * 64, request_id=req), req, '继续观看原文件', rpc, binding
    )
    assert ok is user_continues
    assert not prompts
    assert len(rpc_calls) == (2 if user_continues else 1)
    assert rpc_calls[0][1]['resumable'] is True
    if user_continues:
        assert rpc_calls[1][1]['continuation'] == 'a' * 32
