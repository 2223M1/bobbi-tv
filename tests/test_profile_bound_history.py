"""Profile handoff uses captured paths, never credentials or a second writer."""
import sys
from types import SimpleNamespace

import pytest

from bobbi_platform import paths


def test_binding_checks_both_roots_without_creating_them_and_never_revives(tmp_path):
    current = {'profile': 'A'}
    resolve = lambda addon: tmp_path / current['profile'] / addon
    binding = paths.ProfileBinding(resolve)
    assert binding.root() == tmp_path / 'A' / 'script.module.bobbi.platform'
    assert binding.root('plugin.video.bobbi') == tmp_path / 'A' / 'plugin.video.bobbi'
    assert binding.is_current() and not list(tmp_path.iterdir())
    current['profile'] = 'B'
    assert not binding.is_current()
    current['profile'] = 'A'
    assert not binding.is_current()
    with pytest.raises(ValueError, match='^PROFILE_CHANGED$'):
        binding.require_current()
    assert not list(tmp_path.iterdir())


def test_binding_rejects_capture_spanning_profile_switch(tmp_path):
    calls = []

    def resolve(addon):
        calls.append(addon)
        return tmp_path / ('A' if len(calls) <= 2 else 'B') / addon

    with pytest.raises(ValueError, match='^PROFILE_CHANGED$'):
        paths.ProfileBinding(resolve)


def test_plugin_root_change_alone_revokes_binding(tmp_path):
    plugin = {'root': 'A'}
    binding = paths.ProfileBinding(lambda addon: tmp_path /
        (plugin['root'] if addon == 'plugin.video.bobbi' else 'platform') / addon)
    plugin['root'] = 'B'
    assert not binding.is_current()


def test_resolution_failure_revokes_binding(tmp_path):
    fail = {'active': False}

    def resolve(addon):
        if fail['active']:
            raise OSError('Fixture inaccessible profile')
        return tmp_path / addon

    binding = paths.ProfileBinding(resolve)
    fail['active'] = True
    assert not binding.is_current()
    fail['active'] = False
    assert not binding.is_current()


def test_profile_root_is_read_only_and_refuses_unresolved_special_path(tmp_path, monkeypatch):
    target = tmp_path / 'not-yet-created'
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(target)))
    assert paths.profile_root() == target
    assert not target.exists()
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda value: value))
    with pytest.raises(ValueError, match='Absolute profile path required'):
        paths.profile_root()


@pytest.mark.parametrize('addon', ['plugin.bobbi/../../outside', 'plugin.bobbi\\outside', 'script.other', None])
def test_profile_root_rejects_addon_path_injection(addon, monkeypatch):
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: pytest.fail('Invalid addon resolved')))
    with pytest.raises(ValueError):
        paths.profile_root(addon)


def test_pending_receipts_are_profile_bound_even_with_identical_account_scopes(tmp_path, monkeypatch):
    from bobbi_platform import catalog_ui
    expected = dict(provider='quark', account_id='quark:' + 'a' * 64, epoch=1, authenticated=True)
    active = {'root': tmp_path / 'A'}
    properties = {}
    window = SimpleNamespace(getProperty=lambda key: properties.get(key, ''), setProperty=properties.__setitem__)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda _: window))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(active['root'])))
    catalog_ui._pending_receipts(expected, request_id='a' * 32, count=1)
    active['root'] = tmp_path / 'B'
    assert catalog_ui._pending_receipts(expected) == []
    catalog_ui._pending_receipts(expected, request_id='b' * 32, count=2)
    # A's delayed result uses its admission root, not whichever UI is active.
    catalog_ui._pending_receipts(expected, request_id='c' * 32, count=3, profile_root=tmp_path / 'A')
    assert catalog_ui._pending_receipts(expected) == [dict(request_id='b' * 32, count=2)]
    active['root'] = tmp_path / 'A'
    assert catalog_ui._pending_receipts(expected) == [dict(request_id='a' * 32, count=1), dict(request_id='c' * 32, count=3)]


def test_receipt_lookup_never_rebinds_after_profile_changes_before_read(tmp_path, monkeypatch):
    from bobbi_platform import catalog_ui, runtime
    expected = dict(provider='quark', account_id='quark:' + 'a' * 64, epoch=1, authenticated=True)
    active = {'root': tmp_path / 'A'}
    calls = []
    properties = {}
    window = SimpleNamespace(getProperty=lambda key: properties.get(key, ''), setProperty=properties.__setitem__)
    monkeypatch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(Window=lambda _: window))
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(translatePath=lambda _: str(active['root'])))
    monkeypatch.setattr(runtime, 'bind_call', lambda path: lambda *args, **kwargs: calls.append(path) or dict(items=[]))
    catalog_ui._pending_receipts(expected, request_id='a' * 32, count=1)

    context = catalog_ui._review_context(expected)
    active['root'] = tmp_path / 'B'
    dialog = SimpleNamespace(notification=lambda *args: pytest.fail('Old result displayed in B'))
    with pytest.raises(ValueError, match='PROFILE_CHANGED'):
        catalog_ui.query_receipt(dialog, expected, context=context)
    assert not calls
    assert catalog_ui._pending_receipts(expected) == []
