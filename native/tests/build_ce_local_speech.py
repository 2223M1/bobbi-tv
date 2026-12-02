"""Overlay local speech on the complete paused-position host, retaining every archive."""
from ce_candidate_builder import main
from build_ce_parity_host import VOICE, SPEECH


PROFILE = dict(name='local_speech', prefix='ce-local-speech-',
    series='ce-local-speech-series.json', patch='ce-speech-alternatives.patch',
    predecessor_sha256='7c149cd68130160f5a083b4b24e8bd5ce7e99def6568569e6195300f5a48f2d4',
    predecessor_proof_sha256='8adc90d0eb3ad6437364817683569319e3182294c248bd72325be17daeeb0b87',
    exact_patch_counts=True, units=(VOICE, SPEECH), copy_sources=(VOICE[0], SPEECH[0]),
    extra_archives=(VOICE[2], SPEECH[2]))


if __name__ == '__main__':
    main(PROFILE, __file__, __doc__)
