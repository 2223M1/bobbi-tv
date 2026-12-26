# Modified for bobbi portability and explicit credentials, 2026-10-19.
"""Manual search and explicit loading, bound to the active playback adapter."""
import json
import sys


def main():
    import xbmc
    import xbmcaddon
    import xbmcgui
    from resources.lib.provider import Provider
    from resources.lib.ui import run
    from bobbi_platform.runtime import bind_call
    from bobbi_platform.paths import ProfileBinding
    from bobbi_core.runtime_paths import ProfilePath
    # Capture before dialogs/worker admission, including this script's own state.
    class SubtitleBinding(ProfileBinding):
        ADDONS = ProfileBinding.ADDONS + ('script.bobbi.opensubtitles',)
    binding = SubtitleBinding()
    try:
        bound_call = bind_call(binding.root() / 'runtime.json')
    except (OSError, ValueError, RuntimeError):
        bound_call = None  # A missing resident owner never binds to a later host.
    def call(action, body, **options):
        binding.require_current()
        if bound_call is None:
            raise OSError('RUNTIME_NOT_CAPTURED')
        result = bound_call(action, body, **options)
        binding.require_current()
        return result
    stock = None
    expected = next((arg.partition('=')[2] for arg in sys.argv[1:] if arg.startswith('bobbi_context=')), None)
    if bound_call is not None:
        try:
            view = call('playback', dict(operation='playback_presentation', include_owner=True), timeout=.6)
            if isinstance(view, dict) and view.get('mode') == 'standard' and view.get('available') is False:
                from bobbi_platform.standard_subtitle_ui import SubtitleVisit, offer
                player = xbmc.Player()
                stock = SubtitleVisit(player, call, expected)
                if offer(player, xbmcgui.Dialog(), call, stock.current):
                    return
            elif expected is not None:
                raise ValueError('PLAYBACK_CHANGED')
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            if binding.is_current():
                addon = xbmcaddon.Addon()
                xbmcgui.Dialog().notification(addon.getLocalizedString(32027), addon.getLocalizedString(32009))
            return

    def rpc(method, params):
        response = json.loads(xbmc.executeJSONRPC(json.dumps(
            dict(jsonrpc="2.0", id=1, method=method, params=params))))
        if "error" in response:
            raise RuntimeError("READ_ONLY_RPC_UNAVAILABLE")
        return response.get("result")

    addon = xbmcaddon.Addon()
    api_key = addon.getSetting('api_key')
    profile = binding.root('script.bobbi.opensubtitles')
    root = ProfilePath('subtitle-browser', profile=binding.root('plugin.video.bobbi'))
    binding.require_current()
    def provider(directory):
        if api_key and api_key.strip():
            return Provider(directory, api_key=api_key)
        from resources.lib.shared_search import SharedSearch
        return SharedSearch(binding.root('plugin.video.bobbi'), root, binding.is_current)
    return run(rpc, xbmcgui.Dialog(), xbmcgui.DialogProgress, xbmc.Monitor(),
               xbmc.executebuiltin, provider, profile, root=root,
               account_reader=lambda: call('account_status', {}, timeout=.2), current=binding.is_current, stock=stock)


if __name__ == "__main__":
    main()
