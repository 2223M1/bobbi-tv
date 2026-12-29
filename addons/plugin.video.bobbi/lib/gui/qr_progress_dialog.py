from contextlib import suppress

import xbmcgui

from lib.utils.kodi.utils import translation


class QRProgressDialog(xbmcgui.WindowXMLDialog):
    def __init__(
        self,
        xml_file: str,
        location: str,
    ):
        super().__init__(xml_file, location)
        self.title = translation(90558)
        self.message = ""
        self.progress = 0
        self.iscanceled = False
        self.qr_image_path = ""

    def setup(
        self,
        title,
        qr_code,
        url,
        user_code="",
        debrid_type="",
        is_debrid=True,
        url_label_id=90557,
        custom_message=None,
    ):
        self.title = title
        if self.qr_image_path is not qr_code:
            self._release_image()
        self.qr_image_path = qr_code

        # If custom message provided, use it directly (bypass translation formatting)
        if custom_message:
            self.message = custom_message
        elif is_debrid:
            if debrid_type == "RealDebrid":
                self.message = "{}\n\n{}".format(
                    translation(90541) % "https://real-debrid.com/device",
                    translation(90542) % user_code,
                )
            else:
                self.message = translation(90555) % (url, user_code)
        else:
            # For non-debrid services (like Trakt)
            if user_code:
                self.message = translation(90556) % (url, user_code)
            else:
                # Avoid format errors if translation string doesn't have placeholder
                trans = translation(url_label_id)
                try:
                    self.message = trans % url
                except TypeError:
                    # Translation string doesn't have %s, use as-is
                    self.message = trans

    def show_dialog(self):
        self.show()
        self.onInit()

    def close_dialog(self):
        self.close()

    def _release_image(self):
        # Ordinary paths (including CompanionDrop) are owned by the caller.
        release = getattr(self.qr_image_path, "release_qr", None)
        self.qr_image_path = ""
        if release:
            with suppress(OSError):
                release()

    def close(self):
        try:
            super().close()
        finally:
            self._release_image()

    def onInit(self):
        self.getControl(12001).setLabel(self.title)  # Title label
        self.getControl(12002).setLabel(self.message)  # Message / instructions
        self.getControl(12004).setPercent(self.progress)  # Progress bar
        if getattr(self, 'button_label', None):
            self.getControl(12003).setLabel(self.button_label)
        self.getControl(12006).setImage(str(self.qr_image_path or ""), False)
        self.setFocusId(12003)  # Focus on Close button

    def update_progress(self, percent, message=None):
        self.progress = percent
        self.getControl(12004).setPercent(percent)
        if message:
            self.getControl(12002).setLabel(message)

    def onClick(self, controlId):
        if controlId == 12003:  # Close button
            review = getattr(self, 'on_review', None)
            if review and review():
                return
            self.iscanceled = True
            self.close_dialog()

    def onAction(self, action):
        if action.getId() in (10, 92):
            self.iscanceled = True
            self.close_dialog()
