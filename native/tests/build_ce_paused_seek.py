"""Rebuild the verified parity host with an exact paused, user-owned seek near EOF."""
from ce_candidate_builder import main

PROFILE = dict(name='paused_user_seek', prefix='ce-paused-user-seek-',
    series='ce-paused-user-seek-series.json', patch='ce-paused-user-seek.patch', exact_patch_counts=True,
    predecessor_sha256='65a5962bc79dd70e635afc51713dd0bf03ec1208d0d6050531818d970a018988',
    units=(('xbmc/cores/VideoPlayer/VideoPlayer.cpp', 'build/cores/VideoPlayer/CMakeFiles/VideoPlayer.dir/VideoPlayer.cpp.o',
            'build/cores/VideoPlayer/VideoPlayer.a'),))

if __name__ == '__main__':
    main(PROFILE, __file__, __doc__)
