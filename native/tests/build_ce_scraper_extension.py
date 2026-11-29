"""Build typed multi-extension scraper dispatch on the exact CE2209 Kodi host."""
from ce_candidate_builder import main

def unit(source, folder, archive):
    return (source, f'build/{folder}/CMakeFiles/{archive}.dir/{source.rsplit("/", 1)[-1]}.o',
            f'build/{folder}/{archive}.a')


UNITS = (
    unit('xbmc/settings/dialogs/GUIDialogContentSettings.cpp', 'settings/dialogs', 'settings_dialogs'),
    unit('xbmc/video/VideoDatabase.cpp', 'video', 'video'),
    unit('xbmc/filesystem/PluginDirectory.cpp', 'filesystem', 'filesystem'),
    unit('xbmc/addons/Scraper.cpp', 'addons', 'addons'),
)
PROFILE = dict(name='scraper_extension', prefix='ce-scraper-extension-',
               series='ce-scraper-extension-series.json', patch='ce-scraper-extension.patch',
               predecessor_sha256='b0b6ffeeefdd464f36793fd55f24c1fcdf74c909db8729a9e0d3214280617d08',
               predecessor_proof_sha256='f0d81fa18bd56cae97798d3fa3981d3a9e82e47e48a9f4f81eab36c5ff3b427d',
               copy_sources=tuple(u[0] for u in UNITS) + ('xbmc/filesystem/PluginDirectory.h',),
               units=UNITS, extra_archives=tuple(u[2] for u in UNITS), exact_patch_counts=True)

if __name__ == '__main__':
    main(PROFILE, __file__, __doc__)
