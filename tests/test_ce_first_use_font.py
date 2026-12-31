from types import SimpleNamespace

import pytest

from bobbi_platform import ce_install_ui as ui


@pytest.mark.parametrize('skin,font', [('skin.bobbi.cinema','Default'), ('skin.estuary','Arial'), ('skin.estuary','User')])
def test_keeps_existing_skin_or_font(monkeypatch, skin, font):
    monkeypatch.setattr(ui.kodi, 'rpc',lambda method,params: {'value':font})
    host=SimpleNamespace(skin=lambda:skin)
    assert ui.readable_text(host,object()) is True


@pytest.mark.parametrize('response', ['stored', 'noop', 'rpc_error', 'playing'])
def test_estuary_font_is_optional_silent_and_read_back(monkeypatch, response):
    calls, remembered = [], []
    font = ['Default']

    def rpc(method, params):
        assert params['setting'] == 'lookandfeel.font'
        calls.append(method)
        if method == 'Settings.GetSettingValue':
            return {'value': font[0]}
        assert params['value'] == 'Arial'
        if response == 'rpc_error':
            raise RuntimeError('busy')
        if response == 'stored':
            font[0] = 'Arial'
        return True

    def idle():
        if response == 'playing':
            raise ui.PlaybackActive('PLAYBACK_ACTIVE')

    monkeypatch.setattr(ui.kodi, 'rpc', rpc)
    host = SimpleNamespace(skin=lambda: 'skin.estuary', check_idle=idle,
                           remember_stock_font=lambda: remembered.append(font[0]))
    assert ui.readable_text(host, object()) is (response == 'stored')
    assert remembered == (['Arial'] if response == 'stored' else [])
    assert calls.count('Settings.SetSettingValue') == int(response != 'playing')
    assert calls.count('Settings.GetSettingValue') == (2 if response in ('stored', 'noop') else 1)


@pytest.mark.parametrize('kind', ['return', 'other_language', 'other_skin', 'new_profile', 'custom', 'unseen', 'aborted'])
def test_only_reinstate_the_previous_chinese_estuary_font(tmp_path, monkeypatch, kind):
    import sys
    context = dict(name='A', skin='skin.estuary', locale='resource.language.zh_cn', font='Arial')
    calls = []
    def setting(method, args):
        assert args['setting'] == 'lookandfeel.font'
        if method == 'Settings.GetSettingValue':
            return dict(value=context['font'])
        calls.append(args['value'])
        context['font'] = args['value']
        return True
    monkeypatch.setattr(ui.kodi, 'rpc', setting)
    monkeypatch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(
        translatePath=lambda value: str(tmp_path / context['name'] / value.rsplit('/', 1)[-1])))
    host = ui.KodiHost.__new__(ui.KodiHost)
    host.xbmc = SimpleNamespace(getSkinDir=lambda: context['skin'])
    host.monitor = SimpleNamespace(abortRequested=lambda: kind == 'aborted')
    host.skin = lambda: context['skin']
    host.locale = lambda: context['locale']
    if kind != 'unseen':
        host.remember_stock_font()
    context.update(font='Default')
    if kind == 'custom':
        context['font'] = 'Personal'
    if kind == 'other_skin':
        context['skin'] = 'skin.other'
    if kind == 'other_language':
        context['locale'] = 'resource.language.en_gb'
    if kind == 'new_profile':
        context['name'] = 'B'
    host.restore_stock_font()
    host.restore_stock_font()
    assert calls == (['Arial'] if kind == 'return' else [])
