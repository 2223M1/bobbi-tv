"""On-demand subtitle search for the current stock Kodi video."""
import sys


class SearchSession:
    def __init__(self):
        import xbmc
        import xbmcaddon
        from bobbi_platform.paths import ProfileBinding

        class SubtitleBinding(ProfileBinding):
            ADDONS = ProfileBinding.ADDONS + ('script.bobbi.opensubtitles',)

        self.monitor = xbmc.Monitor()
        self.binding = SubtitleBinding()
        self.addon = xbmcaddon.Addon()
        self.player = xbmc.Player()

    def text(self, code):
        from bobbi_platform.i18n import tr
        return tr(code, addon_id='script.bobbi.opensubtitles')

    def capture(self, expected=None):
        from bobbi_core.runtime_paths import ProfilePath
        from bobbi_platform.runtime import bind_call
        from bobbi_platform.standard_subtitle_ui import SubtitleVisit

        self.bound = bind_call(self.binding.root() / 'runtime.json')
        self.visit = SubtitleVisit(self.player, self.call, expected)
        self.profile = self.binding.root('script.bobbi.opensubtitles')
        self.plugin = self.binding.root('plugin.video.bobbi')
        self.root = ProfilePath('subtitle-browser', profile=self.plugin)
        self.binding.require_current()
        self.api_key = self.addon.getSetting('api_key').strip()
        self.revoked = False

    def call(self, action, body, **options):
        self.binding.require_current()
        result = self.bound(action, body, **options)
        self.binding.require_current()
        return result

    def current(self):
        if not self.revoked:
            self.revoked = (not self.binding.is_current()
                            or self.addon.getSetting('api_key').strip() != self.api_key)
        return not self.revoked

    def provider(self, directory, *, personal=True):
        if self.api_key and personal:
            from resources.lib.provider import Provider
            return Provider(directory, api_key=self.api_key)
        from resources.lib.shared_search import SharedSearch
        return SharedSearch(self.plugin, self.root, self.current, self.visit.metadata.get('subtitle_catalog'))


def main():
    if sys.argv[0].startswith('plugin://'):
        from resources.lib.native import directory
        return directory(sys.argv, SearchSession)

    import xbmcgui
    from bobbi_platform.kodi import rpc
    from bobbi_platform.standard_subtitle_ui import offer
    from resources.lib.ui import run

    # RunScript may pin the observation from before this interpreter started.
    expected = next((arg.partition('=')[2] for arg in sys.argv[1:] if arg.startswith('bobbi_context=')), None)
    session = SearchSession()
    try:
        session.capture(expected)
        if offer(session.player, xbmcgui.Dialog(), session.call, session.visit.current):
            return
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        if not session.monitor.abortRequested() and session.binding.is_current():
            xbmcgui.Dialog().notification(session.text(32027), session.text(32009), time=5500, sound=False)
        return
    return run(rpc, xbmcgui.Dialog(), xbmcgui.DialogProgress, session.monitor,
               session.provider, session.profile, root=session.root, visit=session.visit,
               current=session.current, hash_local=bool(session.api_key))


if __name__ == "__main__":
    main()
