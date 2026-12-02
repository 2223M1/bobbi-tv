"""Observe one context-menu return in an already owned, isolated Kodi session.

No transport or device discovery. The caller supplies its existing JSON-RPC
client and a focused Home container. No filenames, titles or URLs are emitted.
"""
from time import perf_counter, sleep


def measure(rpc, rail, *, timeout=8, dwell=0, clock=perf_counter, wait=sleep):
    rail = str(int(rail))
    prefix = 'Container(' + rail + ').'
    labels = ['Window.Property(xmlfile)', 'System.CurrentControlID'] + [
        prefix + field for field in ('CurrentItem', 'Position', 'ListItem.Label',
                                     'ListItemPosition(0).Label', 'ListItem.Property(Bobbi.CardKey)')]
    zero = clock()
    events = []
    if not 0 <= dwell <= 5:
        raise ValueError('Invalid menu dwell')
    out = {'rail': int(rail), 'events': events, 'restored': False, 'dwell_ms': dwell * 1000}

    def elapsed():
        return round((clock() - zero) * 1000, 3)

    def call(method, **params):
        event = {'method': method, 'start_ms': elapsed()}
        events.append(event)
        try:
            return rpc(method, **params)
        except (ValueError, OSError, RuntimeError) as exc:
            event['error'] = type(exc).__name__
            raise
        finally:
            event['end_ms'] = elapsed()

    def snapshot():
        reply = call('XBMC.GetInfoLabels', labels=labels)
        xml, ctrl, ordinal, slot, title, anchor, key = (reply.get(k, '') for k in labels)
        home = str(xml).lower() == 'home.xml' and str(ctrl) == rail
        pos = int(slot) if str(slot).isdigit() else None
        index = int(ordinal) if str(ordinal).isdigit() else None
        events[-1].update(focused=home, ordinal=index, slot=pos)
        if home and index and pos is not None and title and anchor:
            return (index, pos, title, anchor, key)

    def poll(sample, match):
        deadline = clock() + timeout
        while clock() < deadline:
            try:
                if match(sample()):
                    return True
            except (ValueError, OSError, RuntimeError):
                wait(.04)
                continue
            wait(.035)
        return False

    try:
        original = snapshot()
        if not original:
            out['status'] = 'no_focused_card'
            return out
        call('Input.ContextMenu')
        def menu_window():
            wid = call('GUI.GetProperties', properties=['currentwindow'])['currentwindow']['id']
            events[-1]['window_id'] = int(wid)
            return wid
        if not poll(menu_window, lambda wid: wid == 10106):
            out['status'] = 'menu_not_confirmed'
            return out
        if dwell:
            wait(dwell)
            if menu_window() != 10106:
                out['status'] = 'menu_closed_during_dwell'
                return out
        start = clock()
        call('Input.Back')
        out['restored'] = poll(snapshot, lambda state: state == original)
        out['back_to_card_ms'] = round((clock() - start) * 1000, 3)
        out['status'] = 'restored' if out['restored'] else 'restore_timeout'
    except (ValueError, OSError, RuntimeError) as exc:
        out['status'] = 'rpc_error'
        out['error'] = type(exc).__name__
    return out
