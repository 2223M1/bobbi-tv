"""Stock Kodi dialog lifecycle over real per-profile SQLite and local scans."""
from types import SimpleNamespace
from pathlib import Path
import sys

import pytest

from test_catalog_ui_profile_admission import ui
from test_media_library_index import ref
from test_local_catalog_source import local, scan
from bobbi_platform import catalog_ui


@pytest.fixture
def batch(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'addons/plugin.video.bobbi'))
    from lib.utils.views import catalog_batch
    return catalog_batch


class Remote:
    def __init__(self, *steps, picks=(), consent=True):
        self.steps = list(steps)
        self.picks = list(picks)
        self.consent = consent
        self.receipts = []
        self.focus = []
        self.messages = []
        self.check = lambda kind: None

    def select(self, title, labels, **kwargs):
        self.check('select')
        if title.startswith('批量整理'):
            self.focus.append(labels[max(0, kwargs.get('preselect', -1))])
        choice = self.steps.pop(0)
        if choice is None:
            return -1
        return next(i for i, name in enumerate(labels) if name.startswith(choice))

    def multiselect(self, title, labels, preselect, useDetails):
        assert useDetails and all(r.label and r.label2 and r.offscreen for r in labels)
        self.labels = labels
        self.check('pick')
        return self.picks.pop(0)

    def yesno(self, title, text, *buttons):
        if title == '扫描当前已登记来源？':
            assert buttons == ('取消', '扫描')
        self.check('confirm')
        return self.consent

    def ok(self, title, text):
        self.messages.append(title)

    def notification(self, title, message):
        self.messages.append((title, message))

    def textviewer(self, title, text):
        self.receipts.append((title, text))
        self.check('preview')


def test_direct_remote_never_opens_phone_and_uses_the_real_typed_index(batch, local, monkeypatch, tmp_path):
    from lib.utils.views import personal_catalog
    owner, source, media, _ = local
    data = b'<movie><title>Film</title><tmdbid>12</tmdbid></movie>'
    nfo = media / 'Movie.nfo'
    nfo.write_bytes(data)
    assert scan(local)['state'] == 'completed'
    calls = []
    def send(action, body):
        calls.append(action)
        if action == 'pan_status':
            return dict(providers=[])
        return owner.dispatch(action, body)
    control = Remote(source.name, '筛选', '自动匹配', '勾选', '处理', '应用自动匹配', picks=[[0]])
    monkeypatch.setitem(sys.modules, 'xbmc', SimpleNamespace(getInfoLabel=lambda _: '', getSkinDir=lambda: 'skin.bobbi.cinema'))
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Dialog=lambda: control, ListItem=SimpleNamespace))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda url: str(tmp_path / url.rsplit('/',1)[-1])))
    result = personal_catalog.manage(dict(mode='batch'), rpc=send)
    assert result and result['saved'] == 1, (control.messages, calls)
    assert 'catalog_local_preview' not in calls and calls.count('catalog_local_apply') == 1
    assert not control.receipts and not control.steps and control.messages[-1][1] == '已保存 1 项'
    assert control.labels[0].label == 'Film' and 'Movie.mkv' in control.labels[0].label2
    records = owner.dispatch('catalog_local_items', dict(source_id=source.id, state='confirmed'))['items']
    assert len(records) == 1 and records[0]['mapping']['tmdb_id'] == 12
    assert nfo.read_bytes() == data and (media/'Movie.mkv').read_bytes() == b'original video'


def test_review_does_not_interpret_filenames_or_titles_as_kodi_markup():
    entry = dict(name='[CR]file.mkv',command=dict(action='confirm_match', expected_revision=3))
    mapping = dict(kind='movie', title='[COLOR red]Title\nchanged[/COLOR]', tmdb_id=4)
    name, description = catalog_ui.plain_label(entry['name']), catalog_ui._mapping_description(mapping)
    assert name == '［CR］file.mkv' and '［COLOR red］Title changed［/COLOR］' in description
    assert '[' not in description and ']' not in description and description.count('TMDb 4') == 1


def native_context(ui, calls):
    sys.modules['xbmcgui'].ListItem = SimpleNamespace
    def call(action, body, **_):
        calls.append((action, body))
        if action == 'catalog_items':
            return ui.indexes['A'].items(**body)
        return ui.rpc(action, body)
    return catalog_ui._review_context(ui.expected, rpc=call)


def test_cross_page_selection_preserves_original_ids_and_five_command_limit(batch, ui):
    files = [ref(i) for i in range(3, 26)]
    index = ui.indexes['A']
    task = index.start('a' * 32, ui.expected)
    index.begin(task)
    index.batch(task, files[:20], dict(page=1), 20)
    index.batch(task, [ui.main, ui.extra, *files[20:]], dict(page=2), 5)
    index.finish(task, 'completed')
    calls = []
    d = Remote('勾选', '下一页', '勾选', '处理', '忽略', picks=[list(range(20)), [0, 1, 2, 3, 4]])
    result = batch.run(d, ui.expected, native_context(ui, calls))
    assert result['complete'] and result['saved'] == 25 and not d.receipts and len(d.messages) == 1
    writes = [x for action, x in calls if action == 'catalog_apply']
    assert len(writes) == 5 and len({x['request_id'] for x in writes}) == 1
    assert all(len(x['commands']) == 5 for x in writes)
    assert {c['file_id'] for x in writes for c in x['commands']} == {
        f['id'] for f in [ui.main, ui.extra, *files]}
    assert len([1 for a, _ in calls if a == 'catalog_items']) == 5
    assert ui.indexes['B'].item(ui.expected, ui.extra['id'])['revision'] == 0


@pytest.mark.parametrize('step', ['select', 'pick', 'action'])
def test_profile_switch_at_any_dialog_prevents_all_writes(batch, ui, step):
    calls = []
    d = Remote('勾选', '处理', '忽略', picks=[[0,1]])
    def revoke(event):
        if event == step or (step == 'action' and event == 'select' and d.steps == ['忽略']):
            ui.active = 'B'
    d.check = revoke
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        batch.run(d, ui.expected, native_context(ui, calls))
    assert not any(a == 'catalog_apply' for a, _ in calls)
    assert all(db.item(ui.expected, ui.extra['id'])['revision'] == 0 for db in ui.indexes.values())


@pytest.mark.parametrize('consent', [False, True])
def test_cancel_or_ambiguous_commit_never_resubmits(batch, ui, consent):
    calls = []
    d = Remote('勾选', '处理', '忽略' if consent else None, None, picks=[[0,1]])
    binding, send = native_context(ui, calls)
    def invoke(action, **body):
        result = send(action, **body)
        if action == 'catalog_apply':
            raise TimeoutError('publication response lost')
        return result
    result = batch.run(d, ui.expected, (binding,invoke))
    if consent:
        assert result['saved'] == 2 and result['complete']
        assert [a for a,_ in calls][-2:] == ['catalog_apply','catalog_receipt']
        assert sum(a == 'catalog_apply' for a,_ in calls) == 1
    else:
        assert result is None and all(a != 'catalog_apply' for a,_ in calls)


def test_malformed_pages_bad_indices_and_limit_do_not_change_selection(batch, monkeypatch):
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(ListItem=SimpleNamespace))
    with pytest.raises(ValueError):
        batch._page(lambda *a, **kw: dict(items=[], next_offset=1), None, 0)
    selected = {str(i): object() for i in range(100)}
    original = dict(selected)
    d = Remote(picks=[[0],[True]])
    row = dict(file={'id':'f'*64,'name':'Test.mkv'},state='unmatched')
    batch._select(d, [row], selected, lambda: None)
    assert d.messages and selected == original
    with pytest.raises(ValueError):
        batch._select(d, [row], selected, lambda: None)
    assert selected == original


def registered_context(local):
    service, source, _, _ = local
    events = []
    owner = SimpleNamespace(valid=True)
    owner.root = lambda: service.root
    def current():
        if not owner.valid:
            raise ValueError('PROFILE_CHANGED')
    owner.require_current = current
    def request(action, body, **options):
        events.append((action, body))
        if action == 'catalog_local_jobs' and service.worker is not None:
            service.worker.join(5)
        return service.dispatch(action, body)
    expected = request('catalog_local_scope', dict(source_id=source.id))
    return expected, catalog_ui._review_context(expected, binding=owner, rpc=request), events


def test_blank_folder_to_scan_and_preview_without_reopening_or_picking_each_file(batch, local):
    owner, source, media, _ = local
    nfo = media/'Movie.nfo'
    nfo.write_text('<movie><title>Film</title><tmdbid>12</tmdbid></movie>', 'utf8')
    expected, context, events = registered_context(local)
    d = Remote('扫描此来源', None)
    assert batch.run(d, expected, context, name=source.name) is None
    if owner.worker:
        owner.worker.join(5)
    rows = owner.index.query(expected)['items']
    assert [row['metadata_key'] for row in rows if row['review_state']=='auto_matched']==['tmdb:movie:12']
    assert not d.receipts and d.messages[-1][1] == '正在扫描'
    assert sum(a=='catalog_local_scan' for a,_ in events)==1
    assert all(a not in ('catalog_local_apply','catalog_local_preview') for a,_ in events)
    assert (media/'Movie.mkv').read_bytes()==b'original video'


@pytest.mark.parametrize('consent',[True,False])
def test_one_action_covers_all_pages_and_excludes_unmatched_files(batch,local,consent):
    _,source,media,_ = local
    for n in range(25):
        (media/f'Lab{n}.mkv').write_bytes(b'sample')
        (media/f'Lab{n}.nfo').write_text(f'<movie><title>Lab {n}</title><tmdbid>{n+1}</tmdbid></movie>','utf8')
    assert scan(local)['state']=='completed'
    expected, context, events = registered_context(local)
    d = Remote('保存自动匹配' if consent else None)
    result = batch.run(d,expected,context,name=source.name)
    assert not d.receipts
    submitted = [r for a,r in events if a=='catalog_local_apply']
    if not consent:
        assert result is None and not submitted
        return
    assert result['saved']==25 and len(submitted)==5
    assert all(len(chunk['commands'])==5 for chunk in submitted)
    assert len({c['file_id'] for r in submitted for c in r['commands']})==25
    assert len({r['request_id'] for r in submitted})==1


@pytest.mark.parametrize('step',['scan','automatic'])
def test_automatic_and_scan_shortcuts_do_not_commit_late_dialog_results(batch,local,step):
    _,source,media,_=local
    (media/'Movie.nfo').write_text('<movie><tmdbid>1</tmdbid></movie>','utf8')
    if step!='scan':
        assert scan(local)['state']=='completed'
    expected, context, events=registered_context(local)
    d=Remote('扫描此来源' if step=='scan' else '保存自动匹配')
    def revoke(at):
        if at=='select':
            context[0].valid=False
    d.check=revoke
    with pytest.raises(ValueError,match='PROFILE_CHANGED'):
        batch.run(d,expected,context,name=source.name)
    assert not [a for a,_ in events if a in ('catalog_local_apply','catalog_local_scan')]


def test_organize_is_first_and_has_no_phone_grant(ui):
    seen=[]
    def choose(title,options):
        seen.extend(options)
        return 0
    ui.dialog.select=choose
    action=catalog_ui.manage_scope(ui.expected,dialog=ui.dialog,organize=lambda:'handled')
    assert action=='handled' and seen[0]=='批量整理资料库' and all('手机' not in label for label in seen)
    assert not ui.calls and not ui.views


@pytest.mark.parametrize('action,options,prefix', [
    ('勾选', dict(picks=[None]), '勾选文件'),
    ('勾选', dict(picks=[[0]]), '处理已选'),
    ('筛选', {}, '筛选'),
])
def test_back_keeps_the_originating_action_and_confirm_moves_to_review(batch, ui, action, options, prefix):
    calls = []
    steps = [action, None, None] if action == '筛选' else [action, None]
    d = Remote(*steps, **options)
    assert batch.run(d, ui.expected, native_context(ui, calls)) is None
    assert len(d.focus) == 2 and d.focus[-1].startswith(prefix)
    assert all(name != 'catalog_apply' for name, _ in calls)


def test_scan_starts_once_without_asking_and_refreshes_the_first_page(batch, local):
    expected, context, events = registered_context(local)
    d = Remote('扫描此来源', None, consent=False)
    d.yesno = lambda *a: pytest.fail('scan must not ask for confirmation')
    assert batch.run(d, expected, context) is None
    assert sum(name == 'catalog_local_items' for name, _ in events) == 2
    assert sum(name == 'catalog_local_scan' for name, _ in events) == 1
