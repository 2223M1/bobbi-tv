"""Official attribution, loaded only when its user-facing page is opened."""
import xbmcgui
from bobbi_core.project_metadata import tmdb_key, ATTRIBUTION


class MetadataCredits(xbmcgui.WindowXMLDialog):
    def onInit(self):
        from bobbi_platform.i18n import tr
        self.getControl(100).setText(
            (tr(None, '影片和剧集资料由 TMDb 提供。', 'Movie and series information from TMDb.')
             if tmdb_key() else tr(None, '请重新安装波比 TV 以获取影视资料。', 'Reinstall Bobbi TV to load metadata.'))
            + '\n\n' + ATTRIBUTION + '\n\nhttps://www.themoviedb.org')

    def onClick(self, control_id):
        if control_id == 9001:
            self.close()

    def onAction(self, action):
        if action.getId() in (9, 10, 92):
            self.close()
