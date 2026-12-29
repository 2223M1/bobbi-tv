"""Display snapshots are account-scoped. Every authority check still runs."""
from unittest.mock import Mock
from uuid import uuid4

import pytest

from bobbi_platform.pan_accounts import PanError
from test_catalog_playback import catalog, play
from test_ce2096_pan_accounts import saved
from test_media_library_index import command, insert, ref


@pytest.fixture
def reads(catalog, monkeypatch):
    owner, pans, account, file, source, state = catalog
    reader = owner.index.query_reader
    state.now = 1.
    reader.clock = pans.clock = lambda: state.now
    state.files = Mock(wraps=reader._file_details)
    state.pages = Mock(wraps=reader._sql)
    monkeypatch.setattr(reader, '_file_details', state.files)
    monkeypatch.setattr(reader, '_sql', state.pages)
    state.counts = lambda: (state.calls, state.pages.call_count, state.files.call_count)
    state.detail = lambda: owner.dispatch('catalog_describe', dict(expected=state.account, file_ids=[file['id']]))
    state.page = lambda **args: owner.dispatch('catalog_query', dict(expected=state.account, **args))
    state.folder = lambda **args: pans.list_files(state.account, file['parent'], 1, **args)
    state.account = account
    return state


def test_drive_folder_grouped_page_and_file_detail_expire_independently(catalog, reads):
    owner, pans, account, file, source, state = catalog
    facts = owner.index.file_facts = Mock(return_value={})
    for tick, counts in [(1, (1, 1, 1)), (20, (1, 1, 1)), (21, (2, 2, 1)), (61, (3, 3, 2))]:
        reads.now = tick
        for result in (reads.folder(), reads.page(), reads.detail()):
            assert len(result['items']) == 1
            result['items'].clear()
        assert reads.counts() == counts
    assert facts.call_count == 4 and facts.call_args.args[0] == [file]
    reads.folder(refresh=True)
    assert reads.counts() == (4, 3, 2)
    assert not pans.play_tickets
    # A cached description or page must not replace fresh file admission.
    state.items[0]['size'] += 1
    with pytest.raises(PanError, match='FILE_CHANGED'):
        play(catalog)
    assert state.calls == 5 and not pans.play_tickets


def test_new_epoch_or_retired_profile_cannot_reuse_an_old_display(catalog, reads):
    owner, pans, account, file, source, state = catalog
    reads.folder(), reads.page(), reads.detail()
    new = pans.accounts.install(saved(session='login2'), account)
    assert new['account_id'] == account['account_id'] and new['epoch'] != account['epoch']
    for read in (reads.folder, reads.page, reads.detail):
        with pytest.raises(PanError, match='ACCOUNT_CHANGED'):
            read()
    reads.account = new
    reads.folder(), reads.page(), reads.detail()
    assert reads.counts() == (2, 2, 2)
    owner.profile_current = lambda: False
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        reads.page()
    owner.profile_current = lambda: True
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        reads.detail()


def test_manual_edit_and_rebuild_invalidate_both_layers_before_expiry(catalog, reads):
    owner, pans, account, file, source, state = catalog
    reads.page(), reads.detail()
    owner.index.apply(account, uuid4().hex, [command(file, title='Corrected')])
    assert reads.page()['items'][0]['display_title'] == 'Corrected'
    assert reads.detail()['items'][0]['work_title'] == 'Corrected'
    assert reads.counts() == (0, 2, 2)
    owner.index.rebuild_projection()
    reads.page(), reads.detail()
    assert reads.counts() == (0, 3, 3)


def test_partial_detail_hit_fetches_only_missing_rows_and_pages_issue_new_cursors(catalog, reads):
    owner, pans, account, first, source, state = catalog
    second = ref(2, expected=account)
    insert(owner.index, [first, second], source['id'], account)
    reads.detail()
    ids = [first['id'], second['id']]
    result = owner.dispatch('catalog_describe', dict(expected=account, file_ids=ids))
    assert [item['entity_id'] for item in result['items']] == sorted(ids)
    assert [row['id'] for row in reads.files.call_args.args[1]] == [second['id']]
    a, b = reads.page(limit=1), reads.page(limit=1)
    assert a['next_cursor'] and b['next_cursor'] and a['next_cursor'] != b['next_cursor']
    assert reads.page(cursor=a['next_cursor'], limit=1) == reads.page(cursor=b['next_cursor'], limit=1)
    assert reads.pages.call_count == 2
    with pytest.raises(ValueError, match='CURSOR_STALE'):
        reads.page(cursor='f' * 32, limit=1)


def test_failed_directory_or_descriptor_is_not_cached(catalog, reads):
    def fail():
        raise PanError('PAN_REPLY_INVALID')
    reads.before = fail
    reads.files.side_effect = reads.pages.side_effect = RuntimeError('index unavailable')
    with pytest.raises(PanError, match='REPLY_INVALID'):
        reads.folder()
    for read in (reads.page, reads.detail):
        with pytest.raises(RuntimeError, match='index unavailable'):
            read()
    reads.before = lambda: None
    reads.files.side_effect = reads.pages.side_effect = None
    reads.folder(), reads.page(), reads.detail()
    assert reads.counts() == (2, 2, 2)


def test_display_limit_and_no_uncommitted_reads(catalog, reads):
    owner, pans, account, first, source, state = catalog
    reader = owner.index.query_reader
    reader.details.limit = reader.directories.limit = 1
    second = ref(2, expected=account)
    insert(owner.index, [first, second], source['id'], account)
    reads.page(), reads.detail()
    reads.page(query={'sort': 'recent_added'})
    owner.dispatch('catalog_describe', dict(expected=account, file_ids=[second['id']]))
    assert len(reader.details.entries) == len(reader.directories.entries) == 1
    reads.page(), reads.detail()
    assert reads.counts() == (0, 3, 3)
    before = reads.detail()
    with pytest.raises(RuntimeError, match='rollback'):
        with owner.index.transaction():
            owner.index.db.execute("UPDATE catalog_rows SET title='Uncommitted' WHERE id=?", (first['id'],))
            assert reads.detail()['items'][0]['work_title'] == 'Uncommitted'
            raise RuntimeError('rollback')
    assert reads.detail() == before
