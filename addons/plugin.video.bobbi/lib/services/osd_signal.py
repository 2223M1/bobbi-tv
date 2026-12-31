"""Per-visit audio streams and optional HDR facts for Kodi's process dialog."""
from threading import Thread

from bobbi_core.ui_properties import OsdProperties as Keys
from bobbi_platform.osd_media import hdmi_signal, process_audio
from lib.services.native_streams import snapshot
from lib.services.osd_session import Video

_AUDIO = (Keys.SOURCE_AUDIO, Keys.PROCESS_AUDIO_BADGE)
FIELDS = (Keys.DV_CONFIG, Keys.STATIC_LIGHT, Keys.HDMI_SIGNAL, *_AUDIO)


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
        self.video = self.visit = self.worker = self.finished = None

    def retire(self):
        self.video = self.visit = None

    def refresh_audio(self, osd):
        """A direct key need not open VideoOSD. Never borrow its selection or scope."""
        video = self.video
        try:
            osd._clear(*_AUDIO)
            if not osd._visible('playerprocessinfo') or not video:
                return
            if not video.request and video.file_key[-1] != video.path:
                return
            data = video.require(osd.owner, osd.generation)
            seen = snapshot(osd.rpc, 'audio', 'standard', observed=(video.player_id, video.file_key))
            source, current = process_audio(seen, data.get('_osd') if data.get('_owned_source') else None)
            video.require(osd.owner, osd.generation)
            if self.video is video and osd.visit.current() and osd._visible('playerprocessinfo'):
                if source:
                    osd.window.setProperty(Keys.SOURCE_AUDIO, source)
                if current:
                    osd.window.setProperty(Keys.PROCESS_AUDIO_BADGE, current)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            pass  # Optional audio cannot suppress native labels or the independent HDR read.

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
            video = video or Video.observe(osd.owner, osd.rpc, osd.generation)
            self.video = video
            self.refresh_audio(osd)
            row = osd.owner.session.current
            if (not row or not verified_playback(row) or not _need_file(osd.kodi)
                    or not osd.visit.current() or not osd._visible('playerprocessinfo')):
                return
            if not video.request or video.require(osd.owner, osd.generation) is not row.data:
                return
            self.visit = ticket = object()
            if self.worker:
                return  # Reopen after the old, cancelled read drains.
            host = osd.owner.host
            cancelled = lambda: osd.visit.closed or self.visit is not ticket or video.generation != osd.generation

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
            self.visit = None

    def publish(self, osd):
        from bobbi_core.prepared_transport import verified_playback

        ticket, video, row, signal = self.finished
        self.worker.join()
        self.worker = self.finished = None
        try:
            if not self.visit or not osd.visit.current() or not osd._visible('playerprocessinfo'):
                return
            if ticket is not self.visit:
                self.show(osd)
                return
            if (signal is None or video.require(osd.owner, osd.generation) is not row.data
                    or osd.owner.session.current is not row or not verified_playback(row)):
                return
            if signal.profile:
                osd.window.setProperty(Keys.DV_CONFIG, signal.profile)
            if signal.light:
                cll, fall = signal.light
                osd.window.setProperty(Keys.STATIC_LIGHT, f'MaxCLL {cll}  ·  MaxFALL {fall} nits')
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            self.visit = None
