"""TV reclassification preserves each file's independent version description."""
from copy import deepcopy
from itertools import cycle

import pytest

from bobbi_platform import catalog_ui
from test_catalog_tv_candidates import tv, writes
from test_media_library_index import index


def test_group_reclassification_keeps_existing_version_notes_without_rewriting_prior_manual_episodes(tv):
    versions = ('影院版 · 原始音轨', '导演剪辑版', None)
    initial = []
    for entry, version in zip(tv.entries, versions):
        command = deepcopy(entry['command'])
        command['mapping']['version'] = version
        initial.append(command)
    tv.index.apply(tv.expected, 'e' * 32, initial)
    anchor = tv.index.item(tv.expected, tv.files[0]['id'])

    result = catalog_ui.review_group(tv.dialog, tv.expected, anchor,
        dict(media_kind='tv', title='Show', tmdb_id=123, year=2020), candidate_tools=tv.candidate_tools)

    assert result['complete'] and result['saved'] == len(tv.files) - 2
    for file, version in zip(tv.files, versions):
        saved = tv.index.item(tv.expected, file['id'])['mapping']
        assert saved['version'] == version
    commands = {cmd['file_id']: cmd for body in writes(tv) for cmd in body['commands']}
    assert commands[tv.files[0]['id']]['mapping']['version'] == versions[0]
    assert all(f['id'] not in commands for f in tv.files[1:3])
    assert not tv.views
