"""Register for Kodi shutdown before reading the journal or loading the player."""
import xbmc


class ServiceMonitor(xbmc.Monitor):
    # Kodi signals the monitors that exist when it stops this invocation. The
    # same registration has to cover imports, skin changes and the final drain.
    maintenance = None
    _input = None

    def bind_input(self, callback):
        self._input = callback

    def onNotification(self, sender, method, data):
        if self._input is not None:
            self._input(sender, method)
        if self.maintenance:
            self.maintenance.notify(method)

    def onSettingsChanged(self):
        if self.maintenance:
            self.maintenance.settings_changed()

    def onScreensaverActivated(self):
        if self.maintenance:
            self.maintenance.pause()

    def onScreensaverDeactivated(self):
        if self.maintenance:
            self.maintenance.resume()


def serve(monitor):
    from lib.boot_gate import ready
    if ready() and not monitor.abortRequested():
        from lib.portable_runtime import main
        main(monitor)


serve(ServiceMonitor())
