"""Keep fresh horizontal home navigation during the context menu exit animation."""
from build_ce_scraper_extension import unit
from ce_candidate_builder import main


UNITS = (
    unit('xbmc/dialogs/GUIDialogContextMenu.cpp', 'dialogs', 'dialogs'),
    unit('xbmc/guilib/GUIWindowManager.cpp', 'guilib', 'guilib'),
)
PROFILE = dict(
    name='home_context_navigation', prefix='ce-home-context-navigation-',
    series='ce-home-context-navigation-series.json', patch='ce-home-context-navigation.patch',
    predecessor_sha256='c024efd605aa31a5077602a39c1f0071ceab5972560a0dc59a30bb4cb85f7fcd',
    predecessor_proof_sha256='fe526cc280c5169e419123e4189112d07b8908686ecb8f4ed90e1ac374e587ec',
    copy_sources=tuple(u[0] for u in UNITS) + ('xbmc/dialogs/GUIDialogContextMenu.h',),
    units=UNITS, extra_archives=tuple(u[2] for u in UNITS), exact_patch_counts=True)


if __name__ == '__main__':
    main(PROFILE, __file__, __doc__)
