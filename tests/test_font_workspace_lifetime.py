"""Completed font work may release only its own private extraction directory."""
from pathlib import Path
from copy import deepcopy
import hashlib

import pytest

from bobbi_core.release_font_loader import ReleaseFontLoader
from test_preparation_owner_binding import prepared_fonts, account_font_actor, font_bytes
from test_preparation_composition import setup


def loader(root):
    return ReleaseFontLoader(None, None, root, Path('unused-tool'), lambda: True)


def test_complete_workspace_can_be_released_repeatedly(tmp_path):
    owner = loader(tmp_path/'font-work')
    work = owner.root/('a'*32)
    (work/'decoded').mkdir(parents=True)
    (work/'decoded/font.ttf').write_bytes(b'fixture')
    other = owner.root/('b'*32)
    other.mkdir()
    (other/'pending.ttf').write_bytes(b'pending')
    result = {'workspace': str(work)}
    owner.release_workspace(result)
    owner.release_workspace(result)
    assert not work.exists()
    assert (other/'pending.ttf').read_bytes() == b'pending'


@pytest.mark.parametrize('location', ['parent', 'sibling', 'root', 'relative', 'non-task'])
def test_unowned_paths_are_preserved(tmp_path, location):
    owner = loader(tmp_path/'font-work')
    other = tmp_path/'another-task'
    other.mkdir()
    choices = {'parent': tmp_path, 'sibling': other, 'root': owner.root,
               'relative': Path('relative'), 'non-task': owner.root/'not-a-task'}
    with pytest.raises(ValueError, match='outside'):
        owner.release_workspace({'workspace': str(choices[location])})
    assert owner.root.is_dir() and other.is_dir()


def test_absent_workspace_has_no_cleanup(tmp_path):
    loader(tmp_path/'font-work').release_workspace({'fonts': []})



@pytest.mark.parametrize('deferred', [False, True])
def test_real_font_binding_releases_workspace_only_after_import(prepared_fonts, deferred):
    p = prepared_fonts
    worker = p.session.font_work
    work = worker.loader.root/('d'*32)
    work.mkdir()
    data = font_bytes('Current Font')
    font = work/'font.ttf'
    font.write_bytes(data)
    row = worker.queue.db.execute(
        'SELECT revision FROM subtitle_current WHERE binding_key=?',
        (p.font_record['key'],)).fetchone()
    plan = dict(binding=deepcopy(p.font_record), resource=p.body['resource_id'],
        revision=row['revision'], video=deepcopy(p.video), attempts=1)
    result = dict(state='FONT_INPUTS_NOT_NATIVE_OR_VISUAL_PROOF', workspace=str(work),
        fonts=[dict(path=str(font), sha256=hashlib.sha256(data).hexdigest())])
    worker.pending = deepcopy(plan)
    p.session.playing = deferred
    assert worker.complete(plan, result)
    if deferred:
        assert font.is_file()
        worker.pending = deepcopy(plan)
        p.session.playing = False
        assert worker.complete(plan, result)
    assert not work.exists()
    assert worker.cache.binding(p.video['release_key'], p.font_record['subtitle_sha256'])['selected']
