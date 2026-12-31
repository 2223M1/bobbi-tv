"""No Kodi installation, network, device, or playback operations required."""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import types

import pytest


ROOT = Path(__file__).resolve().parents[1] / "addons/script.bobbi.opensubtitles"
sys.path.insert(0, str(ROOT.parent / 'script.module.bobbi.core/lib'))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


context = load("bobbi_subtitle_context_test", ROOT / "resources/lib/context.py")
previous = sys.modules.get("resources.lib.context")
sys.modules["resources.lib.context"] = context
try:
    ui = load("bobbi_subtitle_ui_test", ROOT / "resources/lib/ui.py")
finally:
    if previous is None:
        sys.modules.pop("resources.lib.context", None)
    else:
        sys.modules["resources.lib.context"] = previous


class RPC:
    def __init__(self):
        self.state = {"playback": {"request_id": "a"*32, "subtitle_intent": 2, "epoch": 0}}
        self.metadata = {}
        self.item = {"type": "movie", "title": "中文电影", "originaltitle": "A Film", "year": 2008,
                     "uniqueid": {"tmdb": "98765432", "imdb": "tt0780536"},
                     "file": "https://media.invalid/A.Film.2008.mkv?token=not-exported"}
        self.calls = []
        self.after_item = None

    def __call__(self, method, params):
        self.calls.append(method)
        if method == "Player.GetActivePlayers":
            return [{"playerid": 1, "type": "video"}] if self.state["playback"] else []
        if method == "Player.GetItem":
            result = {"item": copy.deepcopy(self.item)}
            if self.after_item:
                self.after_item()
            return result
        if method == "Player.GetProperties":
            return {"totaltime": {"hours": 1, "minutes": 47, "seconds": 3, "milliseconds": 125}}
        raise AssertionError("Unexpected mutating or unrelated RPC: " + method)


    def visit(self, calls=None):
        baseline = copy.deepcopy(self.state)
        def current():
            self.calls.append('visit')
            return baseline == self.state
        def load(path):
            if not current():
                return False
            calls.append(path)
            return True
        return types.SimpleNamespace(current=current, load=load, metadata=self.metadata)


def test_read_context_sandwiched_and_url_never_escapes():
    rpc = RPC()
    info = context.capture(rpc, rpc.visit())
    assert info["title"] == "A Film"
    assert info["tmdb"] == 98765432
    assert info["duration"] == 6423.125
    assert info["release"] == "A.Film.2008.mkv"
    assert "token" not in json.dumps(info)
    assert rpc.calls[0] == rpc.calls[-1] == "visit"


@pytest.mark.parametrize("field,value", [("request_id", "b" * 32), ("subtitle_intent", 3), ("epoch", 1)])
def test_capture_rejects_identity_or_manual_intent_race(field, value):
    rpc = RPC()
    rpc.after_item = lambda: rpc.state["playback"].update({field: value})
    with pytest.raises(context.ContextUnavailable, match="PLAYBACK_CHANGED"):
        context.capture(rpc, rpc.visit())


def test_episode_uses_series_metadata_and_specials_zero():
    rpc = RPC()
    rpc.item.update(type="episode", showtitle="A Show", season=0, episode=3,
                    uniqueid={"tmdb": "1234", "imdb": "tt0999999"})
    info = context.capture(rpc, rpc.visit())
    assert info["mode"] == "tv" and info["season"] == 0 and info["episode"] == 3
    assert info["tmdb"] is None and info["imdb"] is None
    rpc.metadata = {"tmdb": 345}
    assert context.capture(rpc, rpc.visit())["tmdb"] == 345
    rpc.item["uniqueid"]["tmdb.tv"] = "4567"
    assert context.capture(rpc, rpc.visit())["tmdb"] == 4567


@pytest.mark.parametrize("changes", [{"type": "episode", "showtitle": "Show", "season": -1, "episode": 3}])
def test_missing_media_identity_not_guessed(changes):
    rpc = RPC()
    rpc.item.update(changes)
    with pytest.raises(context.ContextUnavailable, match="MEDIA_CONTEXT_UNAVAILABLE"):
        context.capture(rpc, rpc.visit())


class Progress:
    def __init__(self):
        self.cancel = False
        self.closed = False

    def create(self, *args):
        pass

    def iscanceled(self):
        return self.cancel

    def close(self):
        self.closed = True


class Dialogs:
    def __init__(self, select=0):
        self.selection, self.messages = select, []
        self.onselect = None

    def notification(self, *args, time, sound):
        assert not sound and 4000 <= time <= 8000
        self.messages.append(args)

    def select(self, *args):
        self.messages.append(args)
        if self.onselect:
            self.onselect()
        return self.selection

    def yesno(self, *args, **kwargs):
        pytest.fail("A subtitle pick must not ask for confirmation")


def on_delivery(monkeypatch, callback):
    # Model a queued Kodi event while the download progress dialog closes.
    close = Progress.close
    closed = []
    def dispatch(self):
        close(self)
        closed.append(self)
        if len(closed) == 2:
            callback()
    monkeypatch.setattr(Progress, 'close', dispatch)


class NoLock:
    def __init__(self, unused):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Provider:
    def __init__(self, unused):
        self.searches, self.downloads = 0, 0
        self.onsearch, self.ondownload = None, None

    def search(self, ctx, deadline, cancelled):
        self.searches += 1
        assert 0 < deadline - __import__("time").monotonic() <= 20
        if self.onsearch:
            self.onsearch()
        return [{"title": "A Film 2008 BluRay", "language": "zh-cn", "file_id": 7}]

    def download(self, candidate, ctx, deadline, cancelled, root):
        self.downloads += 1
        if self.ondownload:
            self.ondownload()
        return artifact(root)


def artifact(root):
    raw = "1\n00:00:10,000 --> 00:00:12,000\n中文测试\n".encode()
    digest = hashlib.sha256(raw).hexdigest()
    target = Path(root) / (digest[:32] + ".srt")
    target.write_bytes(raw)
    if os.name == "posix":
        target.chmod(0o444)
    return dict(path=str(target), sha256=digest, bytes=len(raw), language="zh-cn", sync_verified=False)


def harness(tmp_path, dialogs=None):
    rpc, dialogs, provider, calls, progresses = RPC(), dialogs or Dialogs(), Provider(None), [], []
    def factory():
        value = Progress()
        progresses.append(value)
        return value
    def run():
        return ui.run(rpc, dialogs, factory, types.SimpleNamespace(abortRequested=lambda: False),
                      lambda unused: provider, str(tmp_path), str(tmp_path), visit=rpc.visit(calls),
                      lock_factory=NoLock)
    return run, rpc, dialogs, provider, calls, progresses


def test_download_then_explicit_load_for_same_playback(tmp_path):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path)
    assert run() == "loaded"
    assert provider.downloads == 1
    assert len(calls) == 1 and calls[0].is_file()
    assert all(p.closed for p in progresses)
    names = [p.name for p in tmp_path.iterdir()]
    assert any(n.startswith("A Film 2008-简中-") for n in names)
    assert "字幕已加载" in dialogs.messages[-1][1] and len(dialogs.messages) == 2


def test_cancel_selection_never_downloads(tmp_path):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path, Dialogs(select=-1))
    assert run() == "cancelled"
    assert provider.downloads == 0 and not calls


@pytest.mark.parametrize("stage", ["search", "select", "download", "delivery"])
def test_late_film_or_subtitle_change_never_applies(tmp_path, stage, monkeypatch):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path)
    change = lambda: rpc.state["playback"].update(subtitle_intent=3)
    if stage == "search":
        provider.onsearch = change
    elif stage == "select":
        dialogs.onselect = change
    elif stage == "download":
        provider.ondownload = change
    else:
        on_delivery(monkeypatch, change)
    assert run() == "cancelled"
    assert not calls
    if stage in {"search", "select"}:
        assert provider.downloads == 0
    assert all(p.closed for p in progresses)


def test_local_file_needs_no_metadata_and_movie_hash_reads_only_the_video(tmp_path):
    rpc = RPC()
    file = tmp_path / 'A.Film.1080p.mkv'
    file.write_bytes((1).to_bytes(8, 'little') * 16384)
    rpc.item = {'file': str(file)}
    visit = rpc.visit()
    visit.path = str(file)
    result = context.capture(rpc, visit, hash_local=True)
    assert result['title'] == 'A Film' and not result['year']
    assert result['moviehash'] == f'{131072 + 16384:016x}'
    assert not result['tmdb'] and not result['imdb'] and str(tmp_path) not in str(result)


def test_missing_title_prompts_for_a_keyword_without_forwarding_url(tmp_path):
    run, rpc, dialogs, provider, calls, _ = harness(tmp_path)
    rpc.item = {'file': 'https://media.invalid/private?token=never-share'}
    queries = []
    dialogs.input = lambda _, value: 'A Film'
    search = provider.search
    def find(ctx, *args):
        queries.append(ctx['_manual_query'])
        assert 'never-share' not in repr(ctx)
        return search(ctx, *args)
    provider.search = find
    assert run() == 'loaded' and queries == ['A Film'] and len(calls) == 1


@pytest.mark.parametrize('query', ['https://example.com/movie', 'film?key=abc', 'movie|header', 'a' * 129])
def test_manual_search_never_forwards_locators_or_secrets(tmp_path, query):
    run, rpc, dialogs, provider, calls, _ = harness(tmp_path)
    rpc.item = {}
    dialogs.input = lambda *_: query
    assert run() == 'failed' and not provider.searches and not calls


def test_alias_preserves_original_and_deduplicates(tmp_path):
    result = artifact(tmp_path)
    ctx = dict(mode="movie", title="Title / [x]", year=2008)
    alias = ui.readable_alias(result, ctx, str(tmp_path))
    assert alias == ui.readable_alias(result, ctx, str(tmp_path))
    assert alias.read_bytes() == Path(result["path"]).read_bytes()
    assert alias.parent == tmp_path and "待校准" not in alias.name


def test_alias_rejects_wrong_root_hash_and_false_sync_claim(tmp_path):
    result = artifact(tmp_path)
    ctx = dict(mode="movie", title="Title", year=2008)
    for changes in ({"path": str(tmp_path.parent / "wrong.srt")},
                    {"sha256": "0" * 64}, {"sync_verified": True}, {"bytes": True}):
        with pytest.raises(ValueError):
            ui.readable_alias(dict(result, **changes), ctx, str(tmp_path))


def test_bilingual_language_code_does_not_claim_simplified(tmp_path):
    result = dict(artifact(tmp_path), language="ze", bilingual=True)
    alias = ui.readable_alias(result, dict(mode="movie", title="Title", year=2008), str(tmp_path))
    assert "中英双语" in alias.name and "简中" not in alias.name and "双语双语" not in alias.name


def test_alias_filename_uses_utf8_byte_limit_for_four_byte_cjk(tmp_path):
    result = artifact(tmp_path)
    alias = ui.readable_alias(result, dict(mode="movie", title="\U00020000" * 64, year=2008), str(tmp_path))
    assert len(alias.name.encode("utf-8")) <= 240
    assert alias.name.endswith(".srt") and "待校准" not in alias.name


@pytest.mark.parametrize('failure', ['encoding', 'link'])
@pytest.mark.parametrize('outcome', ['load', 'changed', 'collision'])
def test_shared_ass_on_ascii_filesystems_is_rechecked_before_loading(tmp_path, monkeypatch, failure, outcome):
    from bobbi_core.runtime_paths import ProfilePath
    from bobbi_core.subtitle_candidates import publish
    shared = load('manual_shared_search', ROOT / 'resources/lib/shared_search.py')
    root = ProfilePath('subtitle-browser', profile=tmp_path)
    provider = shared.SharedSearch(tmp_path, root, lambda: True)
    raw = ('[Script Info]\n[Events]\nDialogue: 0,0:00:05.00,0:00:07.50,Default,,0,0,0,,中文字幕\n'
           .encode('utf-8').ljust(229110))
    original = publish(raw, '.ass', root)
    provider.source.candidates = lambda *_a, **_kw: dict(file=original, bilingual=False)
    expected = Path(root) / ('subtitle-' + original['sha256'][:32] + '.ass')
    rpc, calls = RPC(), []
    dialogs = Dialogs()
    if outcome == 'changed':
        def tamper():
            expected.chmod(0o600)
            expected.write_bytes(b'X' * len(raw))
            expected.chmod(0o444)
        on_delivery(monkeypatch, tamper)
    if outcome == 'collision':
        expected.write_bytes(b'X' * len(raw))
        expected.chmod(0o444)
    encode = os.fsencode
    operation = 'rename' if os.name == 'nt' else 'link'
    create = getattr(os, operation)
    def ascii_name(name):
        if isinstance(name, str) and ('简中' in name or '中文' in name):
            return name.encode('ascii')
        return encode(name)
    def ascii_link(src, dest):
        Path(dest).name.encode('ascii')
        return create(src, dest)
    with monkeypatch.context() as patch:
        if failure == 'encoding':
            patch.setattr(os, 'fsencode', ascii_name)
        else:
            patch.setattr(os, operation, ascii_link)
        result = ui.run(rpc, dialogs, Progress, types.SimpleNamespace(abortRequested=lambda: False),
                        lambda _: provider, tmp_path, root, visit=rpc.visit(calls), lock_factory=NoLock)
    assert result == ('loaded' if outcome == 'load' else 'failed')
    assert calls == ([expected] if outcome == 'load' else [])
    assert Path(original['path']).read_bytes() == raw and not list(Path(root).glob('.manual-source-*'))
    assert expected.read_bytes() == (raw if outcome == 'load' else b'X' * len(raw))


def test_guard_cancelled_immediately_and_subtitle_read_is_throttled():
    rpc, progress = RPC(), Progress()
    snap = rpc.visit()
    tick = [10.0]
    guard = ui.Guard(snap, types.SimpleNamespace(abortRequested=lambda: False), progress, lambda: tick[0])
    assert not guard()
    count = len(rpc.calls)
    assert not guard() and len(rpc.calls) == count
    progress.cancel = True
    assert guard()


def test_no_playback_does_not_create_provider_or_load(tmp_path):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path)
    rpc.state["playback"] = None
    assert run() == "failed"
    assert not provider.searches and not calls and not progresses
    assert "先开始播放" in dialogs.messages[-1][1]


def test_missing_personal_key_has_useful_message():
    assert 'API 密钥' in ui._failure(RuntimeError('PROVIDER_NOT_CONFIGURED'))
    assert '播放器不支持' in ui._failure(RuntimeError('READ_ONLY_RPC_UNAVAILABLE'))


@pytest.mark.parametrize("remaining", [0, 4])
def test_fresh_remaining_quota_is_displayed_as_provider_report(remaining):
    message = ui._completion_message(dict(remaining=remaining, cached=False))
    assert "还可下载 {} 次".format(remaining) in message
    assert "不占下载次数" not in message and "上次记录" not in message


@pytest.mark.parametrize("remaining", [0, 4])
def test_cached_result_does_not_report_stale_quota(remaining):
    message = ui._completion_message(dict(remaining=remaining, cached=True))
    assert message == "字幕已加载"


@pytest.mark.parametrize("remaining", [True, -1, "4", None])
def test_invalid_remaining_is_not_displayed(remaining):
    assert "还可下载" not in ui._completion_message(dict(remaining=remaining))


def test_two_independent_invocations_do_not_share_lock(tmp_path):
    with ui.InvocationLock(str(tmp_path)):
        with pytest.raises(ui.AlreadyRunning):
            with ui.InvocationLock(str(tmp_path)):
                pytest.fail("parallel invocation accepted")
    assert (tmp_path / "manual-source.lock").exists()
    with ui.InvocationLock(str(tmp_path)):
        pass


def test_empty_search_keeps_video_focus_and_uses_a_silent_notice(tmp_path):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path)
    provider.search = lambda *args: []
    assert run() == 'empty'
    assert not calls and not provider.downloads and len(dialogs.messages) == 1
    assert dialogs.messages[0][1] == '未找到中文字幕'


def test_full_manual_folder_replaces_only_least_recently_used_owned_cache_files(tmp_path):
    from bobbi_core.subtitle_candidates import publish
    user = tmp_path / 'personal.srt'
    user.write_bytes(b'user original')
    unrelated = tmp_path / ('0' * 32 + '.srt')
    unrelated.write_bytes(b'not a real cache file')
    # Even if the oldest file resembles a cache entry, a wrong digest never grants deletion.
    os.utime(unrelated, (99999, 99999))
    unrelated.chmod(0o444)
    paths = []
    for i in range(479):
        raw = str(i).encode()
        path = tmp_path / (hashlib.sha256(raw).hexdigest()[:32] + '.srt')
        path.write_bytes(raw)
        os.utime(path, (100000 + i, 100000 + i))
        path.chmod(0o444)
        paths.append(path)
    # Reuse an older checked object. Its new timestamp must protect it from eviction.
    publish(b'0', '.srt', tmp_path)
    source = publish(b'current', '.srt', tmp_path)
    alias = ui.readable_alias(dict(source, sync_verified=False), {'title': 'Feature'}, tmp_path)
    assert alias.read_bytes() == Path(source['path']).read_bytes() == b'current'
    assert paths[0].is_file() and not paths[1].exists() and paths[2].is_file()
    assert user.read_bytes() == b'user original' and unrelated.read_bytes() == b'not a real cache file'


def test_trim_ignores_links_and_stops_on_profile_change(tmp_path):
    from bobbi_core.subtitle_candidates import trim_cache
    raw = b'known'
    target = tmp_path / (hashlib.sha256(raw).hexdigest()[:32] + '.srt')
    target.write_bytes(raw)
    target.chmod(0o444)
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        trim_cache(tmp_path, 20, lambda: False, limit=1)
    second = tmp_path / 'user.srt'
    os.link(target, second)
    trim_cache(tmp_path, 20, lambda: True, limit=1)
    assert second.read_bytes() == target.read_bytes() == raw


def test_manual_query_can_replace_the_suggested_title(tmp_path):
    run, rpc, dialogs, provider, calls, _ = harness(tmp_path)
    queries = []
    choices = iter((1, 0))
    dialogs.select = lambda *_: next(choices)
    dialogs.input = lambda _, initial: 'Alternate title'
    search = provider.search
    def find(ctx, *args):
        queries.append(ctx.get('_manual_query') or ctx['title'])
        return search(ctx, *args)
    provider.search = find
    assert run() == 'loaded' and len(calls) == provider.downloads == 1
    assert queries == ['A Film', 'Alternate title']


def test_user_can_add_a_year_to_distinguish_remakes_without_changing_the_video_binding():
    info = dict(mode='movie', title='Film', year=None)
    context.search_query(info, 'Film (2010)')
    assert info['_manual_query'] == 'Film' and info['_query_year'] == 2010 and info['year'] is None
    context.search_query(info, 'Another Title')
    assert info['_manual_query'] == 'Another Title' and '_query_year' not in info


def test_library_plugin_route_uses_local_visit_path_for_filename_and_hash_only(tmp_path):
    rpc = RPC()
    file = tmp_path / 'Coast.S01E01.mp4'
    file.write_bytes((2).to_bytes(8, 'little') * 16384)
    route = 'plugin://plugin.video.bobbi.library/?action=play&source=' + 'a' * 32 + '&relative=Coast.S01E01.mp4'
    rpc.item = {'file': route}
    rpc.metadata = {'title': 'Coast.S01E01.mp4', 'release': 'Coast.S01E01.mp4'}
    visit = rpc.visit()
    visit.path = str(file)
    info = context.capture(rpc, visit, hash_local=True)
    assert info['mode'] == 'tv' and info['title'] == 'Coast' and info['showtitle'] == 'Coast'
    assert (info['season'], info['episode']) == (1, 1) and info['release'] == 'Coast.S01E01.mp4'
    assert info['moviehash'] == f'{131072 + 2 * 16384:016x}' and str(tmp_path) not in str(info)

    rpc.metadata = {'title': 'Coast', 'showtitle': 'Coast', 'season': 1, 'episode': 1, 'release': 'Coast.S01E01.mp4'}
    remote_visit = rpc.visit()
    remote_visit.path = 'smb://user:secret-pass@nas.example/Videos/Coast.S01E01.mp4'
    remote = context.capture(rpc, remote_visit, hash_local=True)
    assert remote['mode'] == 'tv' and remote['title'] == 'Coast' and remote['moviehash'] is None
    assert 'secret-pass' not in json.dumps(remote)
