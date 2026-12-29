"""Picker rows for a mounted personal library and an independently qualified 115 file."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from bobbi_core.ledger import resource_id
from bobbi_core.prepared_index import document, load, publish
from lib.clients.bobbi_library import find_sources, load_index
from test_cinema_prepared_index_resolve import prepared


@pytest.fixture
def library(prepared):
    queue, _, root = prepared
    projection = document(queue, 'account')
    title, = projection['titles']
    proof, = title['sources']
    personal = {key: proof[key] for key in ('title', 'path', 'bytes', 'season', 'episode')}
    personal.update(key='personal-scan', subtitles=[])
    legacy = dict(schema_version=1, mount_root=projection['mount_root'],
                  titles=[dict(title, sources=[personal])])
    (root / 'bobi-library.json').write_text(json.dumps(legacy), encoding='utf-8')
    path = root / 'bobi-prepared.json'
    publish(queue, path, 'account')
    session = SimpleNamespace(root=root, account='account', account_current=lambda a: a == 'account',
                              load_index=lambda: load(path))
    merged = load_index(session=session)
    assert merged['titles'][0]['sources'] == [proof, personal]
    return merged


@pytest.mark.parametrize('reverse', [False, True])
def test_identical_mount_and_verified_file_keep_only_the_verified_choice(library, reverse):
    rows = library['titles'][0]['sources']
    proof, personal = rows
    if reverse:
        rows.reverse()
    before = deepcopy(library)
    chosen, = find_sources(library, '1', 'anime', '1', '1')
    assert chosen.guid == 'bobi:' + proof['key']
    assert chosen.preparedResourceId == proof['key']
    assert chosen.preparedInfoHash == proof['prepared_source_info_hash']
    assert chosen.preparedVersionKey == proof['prepared_version_key']
    assert library == before

    # A later search can lose the verified transport while the mount survives.
    rows[:] = [personal]
    fallback, = find_sources(library, 1, 'tv', 1, 1)
    assert fallback.guid == 'bobi:personal-scan' and not fallback.preparedResourceId
    assert (fallback.url, fallback.size) == (chosen.url, chosen.size)


def test_other_versions_and_same_name_in_another_directory_keep_their_order(library):
    rows = library['titles'][0]['sources']
    proof, personal = rows
    other = dict(personal, key='other', path='/115open/another/' + personal['title'])
    edition = dict(personal, key='edition', title='Series S01E01 4K.mkv',
                   path='/115open/inbox/Series S01E01 4K.mkv', bytes=2000)
    rows[:] = [other, personal, proof, edition]
    found = find_sources(library, 1, 'episode', 1, 1)
    assert [item.guid for item in found] == ['bobi:other', 'bobi:' + proof['key'], 'bobi:edition']


def test_personal_rows_alone_are_never_collapsed(library):
    rows = library['titles'][0]['sources']
    personal = rows[1]
    rows[:] = [personal, dict(personal, key='another-scan')]
    found = find_sources(library, 1, 'tv', 1, 1)
    assert [row.guid for row in found] == ['bobi:personal-scan', 'bobi:another-scan']
    assert not any(row.preparedResourceId for row in found)


@pytest.mark.parametrize('conflict', ['size', 'second_proof', 'second_size', 'missing_token', 'missing_file_id',
                                      'missing_account', 'missing_hash', 'missing_version'])
def test_conflicting_or_incomplete_file_proof_preserves_all_choices(library, conflict):
    rows = library['titles'][0]['sources']
    proof, personal = rows
    if conflict == 'size':
        personal['bytes'] += 1
    elif conflict in ('second_proof', 'second_size'):
        other = dict(proof, prepared_file_id='another-id', prepared_qualification='e' * 64)
        other['key'] = resource_id(dict(provider='115', account='account', file_id=other['prepared_file_id']))
        if conflict == 'second_size':
            other['bytes'] += 1
        rows.append(other)
    else:
        proof.pop({'missing_token': 'prepared_qualification', 'missing_file_id': 'prepared_file_id',
                   'missing_account': 'prepared_account', 'missing_hash': 'prepared_source_info_hash',
                   'missing_version': 'prepared_version_key'}[conflict])
    expected = ['bobi:' + row['key'] for row in rows]
    assert [item.guid for item in find_sources(library, 1, 'tv', 1, 1)] == expected


@pytest.mark.parametrize('field', ['season', 'episode', 'tmdb_id'])
def test_a_proof_for_another_title_or_episode_cannot_hide_a_personal_file(library, field):
    title, = library['titles']
    proof, personal = title['sources']
    if field == 'tmdb_id':
        title['sources'] = [proof]
        library['titles'].append(dict(title, tmdb_id='2', sources=[personal]))
    else:
        personal[field] = 2
    parameters = dict(tmdb_id=1, season=1, episode=1, mode='tv')
    parameters[field] = 2
    found, = find_sources(library, **parameters)
    assert found.guid == 'bobi:personal-scan' and not found.preparedResourceId
