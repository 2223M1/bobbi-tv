"""Optional, per-visit static facts for Kodi's native process dialog."""
from threading import Thread

from bobbi_core.ui_properties import OsdProperties as Keys
from bobbi_platform.osd_media import hdmi_signal
from lib.services.osd_session import Video

FIELDS = (Keys.DV_CONFIG, Keys.STATIC_LIGHT, Keys.HDMI_SIGNAL)


def _need_file(kodi):
    def positive(key):
        value = kodi.getInfoLabel('Player.Process(video.' + key + ')')
        return value.isdecimal() and 0 < int(value) <= 10000

    if not positive('dovi.profile'):
        return True
    return not ((kodi.getInfoLabel('Player.Process(video.dovi.has.l6)') != '0' and positive('dovi.l6.max.cll'))
                or (kodi.getInfoLabel('Player.Process(video.hdr.has.cll)') != '0' and positive('hdr.max.cll')))


class ProcessInfo:
    """One optional read independent of the command/dialog worker."""
    def __init__(self):
        self.visit = self.worker = self.finished = None

    def retire(self):
        self.visit = None

    def show(self, osd, *, video=None):
        from bobbi_core.prepared_transport import verified_playback

        self.retire()
        osd._clear(*FIELDS)
        try:
            if not osd._visible('playerprocessinfo') or not osd.owner.player.isPlayingVideo():
                return
            if not osd.kodi.getInfoLabel('Player.Process(amlogic.eoft_gamut)'):
                output = hdmi_signal()
                if output:
                    osd.window.setProperty(Keys.HDMI_SIGNAL, output)
            row = osd.owner.session.current
            if not row or not verified_playback(row) or not _need_file(osd.kodi):
                return
            video = video or Video.observe(osd.owner, osd.rpc, osd.generation)
            if not video.request or video.require(osd.owner, osd.generation) is not row['data']:
                return
            self.visit = ticket = object()
            if self.worker:
                return  # Reopen after the old, cancelled read drains.
            host = osd.owner.host
            cancelled = lambda: osd.closed or self.visit is not ticket or video.generation != osd.generation

            def read():
                result = None
                try:
                    result = host.preparation.playback_hdr(row, cancelled)
                except Exception:
                    pass  # No notifications, paths or provider diagnostics on the OSD.
                finally:
                    self.finished = (ticket, video, row, result)
                    host.wake_owner()

            worker = Thread(target=read, name='bobbi-osd-signal', daemon=True)
            worker.start()
            self.worker = worker
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            self.retire()

    def publish(self, osd):
        from bobbi_core.prepared_transport import verified_playback

        ticket, video, row, signal = self.finished
        self.worker.join()
        self.worker = self.finished = None
        try:
            if not self.visit or not osd._ours() or not osd._visible('playerprocessinfo'):
                return
            if ticket is not self.visit:
                self.show(osd)
                return
            if (signal is None or video.require(osd.owner, osd.generation) is not row['data']
                    or osd.owner.session.current is not row or not verified_playback(row)):
                return
            if signal.profile:
                osd.window.setProperty(Keys.DV_CONFIG, signal.profile)
            if signal.light:
                cll, fall = signal.light
                osd.window.setProperty(Keys.STATIC_LIGHT, f'MaxCLL {cll}  ·  MaxFALL {fall} nits')
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            self.retire()
