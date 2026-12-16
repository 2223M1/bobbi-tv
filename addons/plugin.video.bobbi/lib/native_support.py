"""Capability-based client dispatch. Never infer protocol from CPU or platform."""
import time

_fallback = None


def _available(*, anchor):
    global _fallback
    # Re-read the resident owner even when the picker has just checked the ABI.
    # A startup fallback must never override a switch to standard playback.
    try:
        from bobbi_platform.runtime import call
        state = call('status', {}, timeout=.25)
        adapter = state.get('playback_adapter') if isinstance(state, dict) else None
        if adapter == 'standard':
            return False
        if adapter == 'native':
            if not anchor:
                return True
            if 'return_anchor_protocol' in state:
                protocol = state['return_anchor_protocol']
                return type(protocol) is int and protocol == 1
    except (OSError, ValueError, RuntimeError):
        pass

    # One Kodi introspection returns both answers. Publish them together, but
    # retry a negative capability sooner than a confirmed positive capability.
    key = 'native_return_anchor_available' if anchor else 'native_contract_available'
    snapshot = _fallback
    if snapshot is not None:
        checked, capabilities = snapshot
        present = capabilities.get(key) is True
        if time.monotonic() < checked + (30 if present else 2):
            return present
    from bobbi_platform.capabilities import probe
    from bobbi_platform.kodi import rpc
    capabilities = probe(rpc)
    _fallback = time.monotonic(), capabilities
    return capabilities.get(key) is True


def available():
    return _available(anchor=False)


def return_anchor_available():
    return _available(anchor=True)
