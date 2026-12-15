"""Exercise the shipped Kodi modules with coercing and strict Python bindings."""
import importlib.util
import operator
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from lib.clients.webdav import client as webdav
from lib.gui import base_window, source_select
from lib.utils.general import utils as general
from lib.utils.kodi import utils as kodi


def fresh(module):
    """Run the original module without replacing its import cache entry."""
    spec = importlib.util.spec_from_file_location(module.__name__, Path(module.__file__))
    new = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(new)
    return new


@pytest.mark.parametrize('argv', [[], ['service.py'], ['script.py', 'not-a-handle'], ['script.py', None]])
def test_non_plugin_import_does_not_bind_a_later_invocation(monkeypatch, argv):
    monkeypatch.setattr(sys, 'argv', argv)
    helpers = fresh(kodi)
    assert helpers.get_addon_handle() == 0
    monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', '19', '?action=search'])
    assert helpers.get_addon_handle() == 19
    assert helpers.get_url(page=2) == 'plugin://plugin.video.bobbi/?page=2'


@pytest.mark.parametrize('major', [21, 22])
def test_directory_and_resolution_use_real_current_handle(monkeypatch, major):
    calls = []

    def binding(name):
        def native(handle, *args, **kwargs):
            if major == 22 and type(handle) is not int:
                raise TypeError(f"{name} argument 1 of type 'int'")
            calls.append((name, operator.index(handle)))
        return native

    class Proxy:
        def __index__(self):
            return 9

    # Ensure this harness reproduces the rejected argument before exercising Bobbi.
    if major == 22:
        with pytest.raises(TypeError, match='setPluginCategory'):
            binding('setPluginCategory')(Proxy())
    else:
        binding('setPluginCategory')(Proxy())
        assert calls.pop() == ('setPluginCategory', 9)

    for module, names in (
        (general, ('setPluginCategory', 'setContent', 'addDirectoryItem')),
        (kodi, ('addDirectoryItems', 'endOfDirectory', 'setResolvedUrl')),
        (webdav, ('addDirectoryItem', 'addSortMethod')),
    ):
        for name in names:
            monkeypatch.setattr(module, name, binding(name))
    monkeypatch.setattr(webdav, 'get_setting', lambda *_: '')
    monkeypatch.setattr(webdav, 'WebDAVClient', lambda *args: SimpleNamespace(
        list_dir=lambda path: [dict(name='Folder', type='folder')]))
    monkeypatch.setitem(sys.modules, 'lib.utils.simkl_indicators',
                        SimpleNamespace(apply_simkl_indicators=lambda _: None))
    monkeypatch.setitem(sys.modules, 'lib.clients.tmdb.frontend_metadata',
                        SimpleNamespace(flush=lambda: None))

    for handle in (17, 82, 0):
        # A fresh argv, the same imported handlers and bound Python functions.
        monkeypatch.setattr(sys, 'argv', ['plugin://plugin.video.bobbi/', str(handle), ''])
        assert type(kodi.get_addon_handle()) is int
        general.set_pluging_category('Movies')
        general.set_content_type('movies')
        general.add_next_button('search')
        kodi.add_directory_items_batch([('plugin://example/', object(), True)])
        webdav.list_webdav({})
        kodi.finish_action()
        assert calls == [(name, handle) for name in (
            'setPluginCategory', 'setContent', 'addDirectoryItem', 'addDirectoryItems',
            'addDirectoryItem', 'addSortMethod', 'addSortMethod', 'endOfDirectory', 'setResolvedUrl')]
        calls.clear()
    sys.argv[1] = '-1'
    assert kodi.get_addon_handle() == -1


@pytest.mark.parametrize('major', [21, 22])
def test_picker_super_keeps_exact_native_window_type(monkeypatch, major):
    gui = sys.modules['xbmcgui']
    lifecycle = []

    class NativeMeta(type):
        def __setattr__(cls, name, value):
            if major == 22:
                raise AttributeError('cannot modify read-only attribute ' + name)
            super().__setattr__(name, value)

    class Native(gui.Window, metaclass=NativeMeta):
        def __init__(self, xml, location):
            lifecycle.append(('opened', self, xml, location))

        def close(self):
            lifecycle.append(('closed', self))

    class WindowXML(Native):
        pass

    class WindowXMLDialog(Native):
        pass

    monkeypatch.setattr(gui, 'WindowXML', WindowXML)
    monkeypatch.setattr(gui, 'WindowXMLDialog', WindowXMLDialog)
    if major == 22:
        with pytest.raises(AttributeError, match='read-only'):
            WindowXML.extra_method = lambda self: None

    # Execute both class declarations under the restricted native metaclass.
    base = fresh(base_window)
    monkeypatch.setitem(sys.modules, base_window.__name__, base)
    ui = fresh(source_select)
    for picker, parent, native in (
            (ui.SourceSelect, base.BaseWindow, WindowXMLDialog),
            (ui.SourceSelectWindow, base.BaseRegularWindow, WindowXML)):
        assert picker.__mro__[1:5] == (ui._SourcePicker, parent, base.BaseWindowMixin, native)
        assert type(ui._SourcePicker) is type
        win = picker('source_select.xml', 'addon', playback_client=object())
        assert lifecycle == [('opened', win, 'source_select.xml', 'addon')]
        assert win._uses_return_anchor() is (native is WindowXML)
        if native is WindowXML:
            win._anchor_window_id = 13004
            monkeypatch.setattr(gui, 'getCurrentWindowId', lambda: 12005)
            win.close()
            assert len(lifecycle) == 1  # Do not close the fullscreen player behind the picker.
            monkeypatch.setattr(gui, 'getCurrentWindowId', lambda: 13004)
        win.close()
        assert lifecycle[1:] == [('closed', win)]
        lifecycle.clear()
