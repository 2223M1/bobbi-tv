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
    assert hashlib.sha256((Path(__file__).resolve().parents[1]/FOLLOWUP).read_bytes()).hexdigest() == 'c9f4a62527a355626342b0fe6c2e9eb5f048fc7fce5060a04e3f6e4dee3a5d1d'
    main(PROFILE, __file__, __doc__)
