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


@pytest.mark.parametrize("changes", [{"year": 0}, {"originaltitle": "", "title": ""},
    {"type": "episode", "showtitle": "Show", "season": -1, "episode": 3}])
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
    def __init__(self, select=0, browse=True):
        self.selection, self.browse, self.messages = select, browse, []
        self.onselect = None
        self.onyes = None

    def notification(self, *args, time, sound):
        assert not sound and 4000 <= time <= 8000
        self.messages.append(args)

    def select(self, *args):
        self.messages.append(args)
        if self.onselect:
            self.onselect()
        return self.selection

    def yesno(self, *args, **kwargs):
        self.messages.append(args)
        if self.onyes:
            self.onyes()
        return self.browse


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
    assert any("手动下载-A Film 2008-简中-待校准-" in n for n in names)
    assert "加载这份字幕" in dialogs.messages[-1][1]
    assert "时间可能需要调整" in dialogs.messages[-1][1]


def test_cancel_selection_never_downloads(tmp_path):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path, Dialogs(select=-1))
    assert run() == "cancelled"
    assert provider.downloads == 0 and not calls


@pytest.mark.parametrize("stage", ["search", "select", "download", "confirm"])
def test_late_film_or_subtitle_change_never_applies(tmp_path, stage):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path)
    change = lambda: rpc.state["playback"].update(subtitle_intent=3)
    if stage == "search":
        provider.onsearch = change
    elif stage == "select":
        dialogs.onselect = change
    elif stage == "download":
        provider.ondownload = change
    else:
        dialogs.onyes = change
    assert run() in {"cancelled", "downloaded"}
    assert not calls
    if stage in {"search", "select"}:
        assert provider.downloads == 0
    assert all(p.closed for p in progresses)


def test_download_can_be_saved_without_loading(tmp_path):
    run, rpc, dialogs, provider, calls, progresses = harness(tmp_path, Dialogs(browse=False))
    assert run() == "downloaded"
    assert provider.downloads == 1 and not calls


def test_alias_preserves_original_and_deduplicates(tmp_path):
    result = artifact(tmp_path)
    ctx = dict(mode="movie", title="Title / [x]", year=2008)
    alias = ui.readable_alias(result, ctx, str(tmp_path))
    assert alias == ui.readable_alias(result, ctx, str(tmp_path))
    assert alias.read_bytes() == Path(result["path"]).read_bytes()
    assert alias.parent == tmp_path and "待校准" in alias.name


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
    assert "中文双语" in alias.name and "简中" not in alias.name and "双语双语" not in alias.name


def test_alias_filename_uses_utf8_byte_limit_for_four_byte_cjk(tmp_path):
    result = artifact(tmp_path)
    alias = ui.readable_alias(result, dict(mode="movie", title="\U00020000" * 64, year=2008), str(tmp_path))
    assert len(alias.name.encode("utf-8")) <= 240
    assert alias.name.endswith(".srt") and "待校准" in alias.name


@pytest.mark.parametrize('failure', ['encoding', 'link'])
@pytest.mark.parametrize('outcome', ['load', 'later', 'changed', 'collision'])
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
    expected = Path(root) / ('manual-unsynced-' + original['sha256'][:32] + '.ass')
    rpc, calls = RPC(), []
    dialogs = Dialogs(browse=outcome != 'later')
    if outcome == 'changed':
        def tamper():
            expected.chmod(0o600)
            expected.write_bytes(b'X' * len(raw))
            expected.chmod(0o444)
        dialogs.onyes = tamper
    if outcome == 'collision':
        expected.write_bytes(b'X' * len(raw))
        expected.chmod(0o444)
    encode = os.fsencode
    operation = 'rename' if os.name == 'nt' else 'link'
    create = getattr(os, operation)
    def ascii_name(name):
        if isinstance(name, str) and name.startswith('手动下载-'):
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
    assert result == {'load': 'loaded', 'later': 'downloaded'}.get(outcome, 'failed')
    assert calls == ([expected] if outcome == 'load' else [])
    assert Path(original['path']).read_bytes() == raw and not list(Path(root).glob('.manual-source-*'))
    assert expected.read_bytes() == (raw if outcome in ('load', 'later') else b'X' * len(raw))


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
    assert 'API Key' in ui._failure(RuntimeError('PROVIDER_NOT_CONFIGURED'))
    assert '播放器不支持' in ui._failure(RuntimeError('READ_ONLY_RPC_UNAVAILABLE'))


@pytest.mark.parametrize("remaining", [0, 4])
def test_fresh_remaining_quota_is_displayed_as_provider_report(remaining):
    message = ui._completion_message(Path("example.srt"), dict(remaining=remaining, cached=False))
    assert "还可下载 {} 次，以网站为准".format(remaining) in message
    assert "不占下载次数" not in message and "上次记录" not in message


@pytest.mark.parametrize("remaining", [0, 4])
def test_cached_remaining_is_explicitly_historical(remaining):
    message = ui._completion_message(Path("example.srt"), dict(remaining=remaining, cached=True))
    assert "使用已下载文件，不占下载次数" in message
    assert "上次记录还可下载 {} 次，以网站为准".format(remaining) in message


@pytest.mark.parametrize("remaining", [True, -1, "4", None])
def test_invalid_remaining_is_not_displayed(remaining):
    assert "还可下载" not in ui._completion_message(Path("example.srt"), dict(remaining=remaining))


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
    assert '原字幕保留' in dialogs.messages[0][1]
