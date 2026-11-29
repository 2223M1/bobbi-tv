"""Rebuild the verified host with exact paused positions for standard Kodi playback."""
from ce_candidate_builder import main

PROFILE = dict(name='paused_plugin_position', prefix='ce-paused-plugin-position-',
    series='ce-paused-plugin-position-series.json', patch='ce-paused-plugin-position.patch', exact_patch_counts=True,
    predecessor_sha256='b41c2a0a0c4f94124979597dae1b7957860c2efc0b97e2785c8feaa032f4ba83',
    units=(('xbmc/cores/VideoPlayer/VideoPlayer.cpp', 'build/cores/VideoPlayer/CMakeFiles/VideoPlayer.dir/VideoPlayer.cpp.o',
            'build/cores/VideoPlayer/VideoPlayer.a'),))

if __name__ == '__main__':
    main(PROFILE, __file__, __doc__)
