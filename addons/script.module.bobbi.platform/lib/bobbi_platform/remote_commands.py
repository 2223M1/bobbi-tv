"""Fixed remote actions. Only the local Kodi host resolves skin-specific dialogs."""

PASTE = 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_paste_intake)'

# A JSON-RPC client selects a name, never a URL, window number or Built-In.
_PANELS = {
    'subtitles': ('1144', 'OSDSubtitleSettings'),
    'audio': ('1145', 'OSDAudioSettings'),
    'vs10': ('1116', 'OSDVideoSettings'),
    'speed': ('1115', 'OSDVideoSettings'),
}

COMMANDS = (
    ('search', '搜索', 'Search', 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_search_prompt&section=multi)'),
    ('paste', '粘贴地址或分享码', 'Paste a link or share code', PASTE),
    ('find', '播放时找中文字幕', 'Find Chinese subtitles during playback', 'RunScript(script.bobbi.opensubtitles)'),
    ('health', '设备与信号体检', 'Device and signal check', 'RunScript(script.bobbi.setup,device_health)'),
    ('process', '播放信息与 DV FEL/MEL 信号', 'Playback information and DV FEL/MEL', 'ActivateWindow(PlayerProcessInfo)'),
    ('subtitles', '字幕轨道（波比皮肤）', 'Subtitle tracks (Bobbi skin)', 'RunScript(script.bobbi.setup,remote,subtitles)'),
    ('audio', '音轨（波比皮肤）', 'Audio tracks (Bobbi skin)', 'RunScript(script.bobbi.setup,remote,audio)'),
    ('vs10', 'VS10 菜单（波比皮肤，需设备支持）', 'VS10 menu (Bobbi skin, supported devices)', 'RunScript(script.bobbi.setup,remote,vs10)'),
    ('center', '控制中心', 'Control center', 'ActivateWindow(ShutdownMenu)'),
    ('library', '资料库', 'Library', 'ActivateWindow(Videos,plugin://plugin.video.bobbi.library/)'),
    ('works', '全部作品', 'All titles', 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=works)'),
    ('review', '批量整理片库', 'Organize library', 'RunPlugin(plugin://plugin.video.bobbi/?action=personal_catalog_manage&mode=batch)'),
    ('watch', '继续观看', 'Continue watching', 'RunPlugin(plugin://plugin.video.bobbi/?action=bobbi_remote_page&section=watch)'),
    ('playbar', '播放控制', 'Playback controls', 'ActivateWindow(VideoOSD)'),
    ('subtitle_delay', '字幕延迟', 'Subtitle delay', 'Action(SubtitleDelay)'),
    ('audio_delay', '音频延迟', 'Audio delay', 'Action(AudioDelay)'),
    ('bookmarks', '书签与章节', 'Bookmarks and chapters', 'ActivateWindow(VideoBookmarks)'),
    ('speed', '播放速度（波比皮肤）', 'Playback speed (Bobbi skin)', 'RunScript(script.bobbi.setup,remote,speed)'),
    ('previous_episode', '上一集', 'Previous episode', 'RunScript(script.bobbi.setup,remote,previous_episode)'),
    ('next_episode', '下一集', 'Next episode', 'RunScript(script.bobbi.setup,remote,next_episode)'),
)

SHORTCUTS = tuple((zh, en, action) for _, zh, en, action in COMMANDS)


def open_page(key):
    import os
    import xbmc
    import xbmcgui

    target = {'works': 'personal_catalog&wall=1', 'watch': 'continue_watching_menu'}.get(key)
    if not target or xbmc.Monitor().abortRequested():
        return False
    # A fresh visit opens the top level even after the user left a subfolder.
    uri = 'plugin://plugin.video.bobbi/?action=' + target + '&visit=' + os.urandom(16).hex()
    if xbmcgui.getCurrentWindowId() == 10025:
        xbmc.executebuiltin('Container.Update("' + uri + '")')
    else:
        xbmc.executebuiltin('ActivateWindow(Videos,"' + uri + '",return)')
    return True


def _episode(kodi, direction):
    """Bind this one remote command to the existing player and menu visit."""
    import re
    from time import monotonic
    import xbmcgui
    from bobbi_core.ui_properties import OsdProperties as Keys
    from .paths import ProfileBinding
    from .standard_subtitle_ui import request_id

    if not kodi.getCondVisibility('Player.HasVideo'):
        return False
    home = xbmcgui.Window(10000)
    player = kodi.Player()
    binding, monitor = ProfileBinding(), kodi.Monitor()
    request, owner = request_id(player), home.getProperty(Keys.STOCK)
    if not owner or not request or kodi.getSkinDir() != 'skin.bobbi.cinema':
        return False
    active = lambda: kodi.getCondVisibility('Window.IsActive(videoosd)')
    if not active() and kodi.getCondVisibility('System.HasVisibleModalDialog'):
        return False
    visit = home.getProperty(Keys.TRANSPORT_SCOPE if active() else Keys.NEXT_SCOPE)
    if not re.fullmatch('[a-f0-9]{32}', visit):
        return False
    if not active():
        kodi.executebuiltin('ActivateWindow(videoosd)')
    deadline = monotonic() + 1.5
    while not monitor.abortRequested() and binding.is_current() and monotonic() < deadline:
        claimed = home.getProperty(Keys.TRANSPORT_SCOPE)
        if (owner != home.getProperty(Keys.STOCK) or claimed and claimed != visit
                or not player.isPlayingVideo() or request_id(player) != request):
            return False
        if claimed == visit and home.getProperty(Keys.TAP_SCOPE) == visit:
            if not active() or xbmcgui.getCurrentWindowDialogId() != 12901:
                return False
            # The resident consumes the same action as the OSD button. It alone
            # may resolve and play. A second script cannot bypass its reservation.
            kodi.executebuiltin('Control.SetFocus(600,%d)' % (4 if direction == 'next' else 0))
            kodi.executebuiltin('NotifyAll(bobbi.osd,BobbiTap.transport_%s.%s)' % (direction, visit))
            return True
        if monitor.waitForAbort(.04):
            break
    return False


def execute(key):
    import xbmc

    if xbmc.Monitor().abortRequested():
        return False
    if key in ('previous_episode', 'next_episode'):
        return _episode(xbmc, key.split('_')[0])
    if key in ('works', 'watch'):
        return open_page(key)
    if key in _PANELS:
        if not xbmc.getCondVisibility('Player.HasVideo'):
            return False
        custom, stock = _PANELS[key]
        window = custom if xbmc.getSkinDir() == 'skin.bobbi.cinema' else stock
        xbmc.executebuiltin('ActivateWindow(' + window + ')')
        return True
    for name, _, _, action in COMMANDS:
        if key == name and action.startswith('RunPlugin('):
            xbmc.executebuiltin(action)
            return True
    return False
