"""Kodi page composition for the existing, pure artwork projection.

Capture one profile per synchronous page. No second cache, image worker or
global runtime registration; stale pages cannot adopt a newly selected root.
"""
from contextlib import contextmanager

from bobbi_core import artwork
from .paths import ProfileBinding


@contextmanager
def image_batch(public_shelf=False):
    if artwork.image_batch_active():
        yield
        return
    try:
        binding = ProfileBinding()
        root, current = binding.root(), binding.is_current
    except (ImportError, OSError, ValueError, RuntimeError):
        root, current = None, None
    with artwork.image_batch(root, is_current=current, public_shelf=public_shelf):
        yield


def image_url(value, size=None, root=None):
    if root is not None or artwork.image_batch_active():
        return artwork.image_url(value, size, root)
    # Empty or non-TMDb art needs no Kodi path lookup at all.
    if not value or not isinstance(value, str):
        return artwork.image_url(value, size)
    try:
        artwork.image_path(value, size)
    except (TypeError, ValueError):
        # A stored loopback image may still need the core's strict rebinding.
        if not value.startswith('http://127.0.0.1:'):
            return value
    with image_batch():
        return artwork.image_url(value, size)
