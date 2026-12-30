"""Small per-test Kodi 21 adapter. Unsupported calls fail like missing APIs."""
import sys
from types import SimpleNamespace


class ListItem:
    def __init__(self, label='', label2='', path='', *, offscreen=False):
        self.label, self.label2, self.path = label, label2, path
        self.offscreen = offscreen
        self.props = self.properties = {}
        self.art, self.subs, self.ids = {}, [], {}
        self.tag = self

    def setProperty(self, key, value): self.props[key] = value
    def getProperty(self, key): return self.props.get(key, '')
    def setLabel2(self, value): self.label2 = value
    def setInfo(self, kind, value): self.info_kind, self.info = kind, value
    def setContentLookup(self, value): self.lookup = value
    def setMimeType(self, value): self.mime = value
    def setArt(self, value): self.art.update(value)
    def setSubtitles(self, value): self.subs = value
    def getVideoInfoTag(self): return self.tag
    def setUniqueID(self, value, key): self.ids[key] = value
    def getUniqueID(self, key): return self.ids.get(key, '')
    def setTitle(self, value): self.title = value
    def setSeason(self, value): self.season = value
    def setEpisode(self, value): self.episode = value


class FakeKodiHost(SimpleNamespace):
    """Home survives profile changes. Virtual paths always follow the active user."""

    def __init__(self, **values):
        super().__init__(props={}, commands=[], aborted=False, playing=False)
        vars(self).update(values)
        self.home = SimpleNamespace(getProperty=lambda k: self.props.get(k, ''),
                                    setProperty=lambda k, v: self.props.update({k: v}),
                                    clearProperty=lambda k: self.props.pop(k, None))

    def translate(self, path):
        for key in ('profile', 'masterprofile'):
            prefix = 'special://' + key + '/'
            if path.startswith(prefix):
                root = self.profile if key == 'profile' else self.master
                result = (root / path[len(prefix):]).resolve()
                if not result.is_relative_to(root.resolve()):
                    raise ValueError('outside test profile')
                return str(result)
        return path

    def install(self, patch, *, kodi=None, gui=None, plugin=None, vfs=None, addon=None):
        xbmc = dict(Monitor=lambda: SimpleNamespace(abortRequested=lambda: self.aborted),
                    Player=lambda: SimpleNamespace(isPlaying=lambda: self.playing),
                    executebuiltin=self.commands.append)
        xbmcgui = dict(ListItem=ListItem, Window=lambda _: self.home)
        patch.setitem(sys.modules, 'xbmc', SimpleNamespace(**{**xbmc, **(kodi or {})}))
        patch.setitem(sys.modules, 'xbmcgui', SimpleNamespace(**{**xbmcgui, **(gui or {})}))
        if vfs is not None:
            patch.setitem(sys.modules, 'xbmcvfs', SimpleNamespace(**{'translatePath':self.translate, **vfs}))
        if plugin is not None:
            patch.setitem(sys.modules, 'xbmcplugin', SimpleNamespace(**plugin))
        if addon is not None:
            patch.setitem(sys.modules, 'xbmcaddon', SimpleNamespace(Addon=addon))


def standard_handoff(host, invoke, *args):
    """Drive the real owner on its own thread while Kodi invokes a directory."""
    from threading import Thread
    from time import monotonic
    from bobbi_platform.standard_session import StandardSession

    session = StandardSession(host.playback_accounts)
    host.bind_owner(session.dispatch)
    invoker = Thread(target=invoke, args=args, daemon=True)
    invoker.start()
    deadline = monotonic() + 6
    while invoker.is_alive() and monotonic() < deadline:
        host.tick()
        invoker.join(.01)
    assert not invoker.is_alive()
    return session
