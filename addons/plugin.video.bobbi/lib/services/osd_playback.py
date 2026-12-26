"""Direct Kodi controls used by the compact sidebar and saved remote actions.

VideoOSD and the track popovers normally use the resident input path. Never
keep a directory of pending actions, a player shell or a replayable command.
"""
import re
from types import MappingProxyType

# Left and Right on the scrubber are symmetric. Keep the dedicated +30s
# transport shortcut and previously saved remote commands working.
SEEK_SECONDS = MappingProxyType({'seek_back': -10, 'step_forward': 10, 'seek_forward': 30})


def seek_value(ms):
    total, millis = divmod(ms, 1000)
    return {'time': {'hours': total // 3600, 'minutes': total // 60 % 60,
                     'seconds': total % 60, 'milliseconds': millis}}


def step_chapter(action, player, kodi, require, seek_current, rows=()):
    """Seek once. Return a target only when verified from the current local file."""
    from bobbi_platform.osd_media import chapter_marks
    forward = action == 'chapter_next'
    verified = ()
    points = [at for at, _, _ in rows]
    if not points and not kodi.getCondVisibility('Integer.IsGreater(Playlist.Length(video),1)'):
        duration = player.getTotalTime()
        points = chapter_marks(kodi.getInfoLabel('Player.Chapters'),
                               kodi.getInfoLabel('Player.ChapterCount'), duration)
        if points:
            path = player.getPlayingFile()
            require()
            if path.startswith('/'):
                from bobbi_platform.local_sidecars import local_chapters
                verified = local_chapters(path, duration, points)
                points = verified or points
    if not points:
        # Retain stock queue navigation and unchaptered file handling.
        require()
        kodi.executebuiltin('PlayerControl(Next)' if forward else 'PlayerControl(Previous)')
        return
    now = player.getTime() * 1000
    if forward:
        # A paused stock seek to 10s can settle on the preceding frame
        # (e.g. 9.983s). Do not keep jumping to the very same marker.
        threshold = now if rows else now + 100
        target = next((at for at in points if at > threshold), None)
    else:
        target = next((at for at in reversed(points) if at < now - 1000), 0)
    if target is not None:
        seek_current(target)  # Rechecks the original playback immediately before Seek.
        if verified:
            return target


def _tr(po_id, zh_text):
    try:
        from bobbi_platform.i18n import tr
        return tr(po_id, zh_text, '', addon_id='plugin.video.bobbi')
    except Exception:
        return zh_text


def _notice(status):
    from xbmcgui import Dialog
    messages = {
        'rejected': (91205, '播放状态已变化，请重新打开面板'),
        'failed': (91206, '播放器未完成操作'),
        'unavailable': (91207, '当前无法安全控制此播放，请稍后重试'),
    }
    Dialog().notification(_tr(91201, '播放控制'), _tr(*messages.get(status, (91208, '当前操作不可用'))))


def confirm_stop(dialog):
    from bobbi_platform.i18n import action_labels
    return dialog.yesno(_tr(91201, '播放控制'), _tr(91209, '确定关闭播放吗？'),
                        *action_labels('停止播放', 'Stop'))


def _confirm(xbmc, dialog):
    return xbmc.getCondVisibility('Skin.HasSetting(backstopplay)') or confirm_stop(dialog)


def run(bobbi_osd):
    import xbmc
    from xbmcgui import Dialog
    from bobbi_platform.kodi import rpc
    from bobbi_platform.playback_client import capture_transport
    from lib.services.native_streams import current_video

    if bobbi_osd == 'refresh':
        return
    if bobbi_osd == 'confirm_stop':
        xbmc.executebuiltin('Dialog.Close(1126,true)')
        if xbmc.getCondVisibility('Player.HasAudio + !Player.HasVideo'):
            try:
                player = xbmc.Player()
                path = player.getPlayingFile()
                if path and _confirm(xbmc, Dialog()) and player.isPlayingAudio() and player.getPlayingFile() == path:
                    return rpc('Player.Stop', dict(playerid=0))
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                _notice('rejected')
            return
    try:
        binding, _, call = capture_transport()
        if binding is None:
            return _notice('unavailable')

        def capture():
            binding.require_current()
            result = call('standard_playback', dict(operation='video_context'))
            if not isinstance(result, dict) or not re.fullmatch('[a-f0-9]{64}', str(result.get('proof', ''))):
                raise ValueError('OSD_VISIT_INVALID')
            return result['proof'], current_video(rpc)

        before = capture()
        player_id = before[1][0]
        if bobbi_osd == 'confirm_stop' and not _confirm(xbmc, Dialog()):
            return
        if bobbi_osd == 'seek':
            seconds = Dialog().numeric(0, _tr(91210, '跳转到第几秒'))
            if not seconds:
                return
            if not seconds.isascii() or not seconds.isdecimal() or len(seconds) > 6:
                return _notice('rejected')
        if before != capture() or not binding.is_current():
            return _notice('rejected')

        if bobbi_osd in ('confirm_stop', 'stop'):
            return rpc('Player.Stop', dict(playerid=player_id))
        if bobbi_osd in ('toggle_pause', 'resume'):
            resume = xbmc.getCondVisibility('Player.Paused | Player.Forwarding | Player.Rewinding')
            if resume or bobbi_osd == 'toggle_pause':
                return rpc('Player.PlayPause', dict(playerid=player_id, play=resume))
            return
        if bobbi_osd == 'seek':
            return rpc('Player.Seek', dict(playerid=player_id, value=seek_value(int(seconds) * 1000)))
        if bobbi_osd in SEEK_SECONDS:
            return rpc('Player.Seek', dict(playerid=player_id, value={'seconds': SEEK_SECONDS[bobbi_osd]}))
        if bobbi_osd == 'chapters':
            return xbmc.executebuiltin('ActivateWindow(videobookmarks)')
        if bobbi_osd in ('chapter_previous', 'chapter_next'):
            def require():
                if before != capture() or not binding.is_current():
                    raise ValueError('OSD_VISIT_RETIRED')

            def jump(ms):
                require()
                return rpc('Player.Seek', dict(playerid=player_id, value=seek_value(ms)))

            return step_chapter(bobbi_osd, xbmc.Player(), xbmc, require, jump)
        return _notice('rejected')
    except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError):
        return _notice('unavailable')
