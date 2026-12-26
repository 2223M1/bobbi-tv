"""Direct Kodi controls used by the compact sidebar and saved remote actions.

VideoOSD and the track popovers normally use the resident input path. Never
keep a directory of pending actions, a player shell or a replayable command.
"""
import re
from types import MappingProxyType

# Left and Right on the scrubber are symmetric. Keep the dedicated +30s
# transport shortcut and previously saved remote commands working.
SEEK_SECONDS = MappingProxyType({'seek_back': -10, 'step_forward': 10, 'seek_forward': 30})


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


def _confirm(xbmc, dialog):
    return xbmc.getCondVisibility('Skin.HasSetting(backstopplay)') or dialog.yesno(
        _tr(91201, '播放控制'), _tr(91209, '确定关闭播放吗？'))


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
            total = int(seconds)
            return rpc('Player.Seek', dict(playerid=player_id, value={'time': {
                'hours': total // 3600, 'minutes': total // 60 % 60,
                'seconds': total % 60, 'milliseconds': 0}}))
        if bobbi_osd in SEEK_SECONDS:
            return rpc('Player.Seek', dict(playerid=player_id, value={'seconds': SEEK_SECONDS[bobbi_osd]}))
        controls = {'chapter_previous': 'PlayerControl(Previous)', 'chapter_next': 'PlayerControl(Next)',
                    'chapters': 'ActivateWindow(videobookmarks)'}
        if bobbi_osd in controls:
            return xbmc.executebuiltin(controls[bobbi_osd])
        return _notice('rejected')
    except (AttributeError, OSError, KeyError, RuntimeError, TypeError, ValueError):
        return _notice('unavailable')
