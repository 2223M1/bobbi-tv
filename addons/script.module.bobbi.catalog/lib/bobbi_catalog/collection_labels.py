"""Public collection headings, keyed by a stable group hash. No file/share URLs."""
from functools import lru_cache
import json
from pathlib import Path
from bobbi_core.library_labels import ref


@lru_cache(maxsize=1)
def headings():
    # The package preserves the provider's original public directory. Only
    # the display copy receives local numbering, never the filter key.
    from bobbi_core.library_labels import display_headings
    original = json.loads((Path(__file__).resolve().parents[2] / 'resources/collection-headings.json').read_bytes())
    return display_headings(original)


def membership(group):
    identity = ref('qqdocs',group)
    name = headings().get(identity)
    return {identity:name} if name else {}
