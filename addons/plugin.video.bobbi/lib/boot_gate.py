"""Read only the shared journal before loading any replaceable dependencies."""
import json
import os
import stat


def ready():
    """A truthy installation identity, or False while startup is blocked."""
    import xbmcvfs
    path = xbmcvfs.translatePath('special://masterprofile/addon_data/script.bobbi.start/installation.json')
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return ('unmanaged', path)  # Legacy installation without a journal.
    except (OSError, TypeError, ValueError):
        return False
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= 1024 * 1024:
        return False
    try:
        with open(path, 'rb') as stream:
            raw = stream.read(info.st_size + 1)
        if len(raw) != info.st_size:
            return False
        state = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return False
    # This lightweight gate cannot grant installation or recovery authority.
    # The installer separately validates the complete journal and signed package.
    valid = (type(state) is dict and type(state.get('schema')) is int and state['schema'] == 1
            and state.get('phase') in ('activation_pending', 'restore_pending', 'complete', 'restored')
            and type(state.get('sequence')) is int and state['sequence'] > 0
            and isinstance(state.get('tx'), str) and len(state['tx']) == 32
            and isinstance(state.get('items'), list)
            and all(isinstance(row, dict) and isinstance(row.get('id'), str)
                    and type(row.get('had_old')) is bool for row in state['items']))
    return (path, state['tx'], state['sequence'], state['phase']) if valid else False
