"""Build the current CE2209-derived host with typed scraper dispatch and keyboard alternatives."""
import hashlib
from pathlib import Path
from ce_candidate_builder import main
from build_ce_scraper_extension import PROFILE as BASE, unit

VOICE = unit('xbmc/dialogs/GUIDialogKeyboardGeneric.cpp', 'dialogs', 'dialogs')
SPEECH = unit('xbmc/platform/common/speech/SpeechRecognitionStub.cpp',
              'platform/common/speech', 'platform_common_speech')
FOLLOWUP = 'patches/ce-speech-alternatives.patch'
PROFILE = dict(BASE, name='parity_host', prefix='ce-parity-host-', platform_patch=FOLLOWUP,
               units=(*BASE['units'], VOICE, SPEECH),
               copy_sources=(*BASE['copy_sources'], VOICE[0], SPEECH[0]),
               extra_archives=(*BASE['extra_archives'], VOICE[2], SPEECH[2]))

if __name__ == '__main__':
    assert hashlib.sha256((Path(__file__).resolve().parents[1]/FOLLOWUP).read_bytes()).hexdigest() == '7e54346d9b2c81525e0478f67c5a223adf8db26e343be32768efc247c239a577'
    main(PROFILE, __file__, __doc__)
