"""Build the current CE2209-derived host with typed scraper dispatch and keyboard alternatives."""
import hashlib
from pathlib import Path
from ce_candidate_builder import main
from build_ce_scraper_extension import PROFILE as BASE, unit

VOICE = unit('xbmc/dialogs/GUIDialogKeyboardGeneric.cpp', 'dialogs', 'dialogs')
FOLLOWUP = 'patches/ce-speech-alternatives.patch'
PROFILE = dict(BASE, name='parity_host', prefix='ce-parity-host-', platform_patch=FOLLOWUP,
               units=(*BASE['units'], VOICE), copy_sources=(*BASE['copy_sources'], VOICE[0]),
               extra_archives=(*BASE['extra_archives'], VOICE[2]))

if __name__ == '__main__':
    assert hashlib.sha256((Path(__file__).resolve().parents[1]/FOLLOWUP).read_bytes()).hexdigest() == '8bc6d409bc4c8ad8da0d1dba24aa7afb6ba93e2a58a5799bf6b478c2e2b8bd2e'
    main(PROFILE, __file__, __doc__)
