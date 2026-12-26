"""On-demand subtitle search for the current stock Kodi video."""
import sys


def main():
    import xbmc
    import xbmcaddon
    import xbmcgui
    from resources.lib.provider import Provider
    from resources.lib.ui import run
    from bobbi_core.runtime_paths import ProfilePath
    from bobbi_platform.kodi import rpc
    from bobbi_platform.paths import ProfileBinding
    from bobbi_platform.runtime import bind_call
    from bobbi_platform.standard_subtitle_ui import SubtitleVisit, offer

    class SubtitleBinding(ProfileBinding):
        ADDONS = ProfileBinding.ADDONS + ('script.bobbi.opensubtitles',)

    monitor = xbmc.Monitor()
    binding = SubtitleBinding()
    addon = xbmcaddon.Addon()
    try:
        # Capture once, including independent Yatse invocations. The OSD can
        # also pin the exact observation from before this interpreter started.
        expected = next((arg.partition('=')[2] for arg in sys.argv[1:] if arg.startswith('bobbi_context=')), None)
        bound = bind_call(binding.root() / 'runtime.json')

        def call(action, body, **options):
            binding.require_current()
            result = bound(action, body, **options)
            binding.require_current()
            return result

        player = xbmc.Player()
        visit = SubtitleVisit(player, call, expected)
        if offer(player, xbmcgui.Dialog(), call, visit.current):
            return
        profile = binding.root('script.bobbi.opensubtitles')
        root = ProfilePath('subtitle-browser', profile=binding.root('plugin.video.bobbi'))
        binding.require_current()
        api_key = addon.getSetting('api_key')
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        if not monitor.abortRequested() and binding.is_current():
            xbmcgui.Dialog().notification(addon.getLocalizedString(32027), addon.getLocalizedString(32009),
                                          time=5500, sound=False)
        return

    def provider(directory):
        if api_key and api_key.strip():
            return Provider(directory, api_key=api_key)
        from resources.lib.shared_search import SharedSearch
        return SharedSearch(binding.root('plugin.video.bobbi'), root, binding.is_current)

    return run(rpc, xbmcgui.Dialog(), xbmcgui.DialogProgress, monitor,
               provider, profile, root=root, visit=visit, current=binding.is_current)


if __name__ == "__main__":
    main()
