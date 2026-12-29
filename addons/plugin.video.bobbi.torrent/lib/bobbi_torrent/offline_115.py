"""One viewer-confirmed offline request. Only a verified ready file may leave this wait."""
from bobbi_core.preparation_client import source_intent
from bobbi_core.prepared_retry import ReadyProbe, eligible
from .backend import BackendError


def _receipt(reply, request_id):
    if (not isinstance(reply, dict) or reply.get('request_id') != request_id
            or reply.get('state') not in ('queued', 'validating', 'accepted')
            or any(task.get('state') in ('failed', 'suppressed', 'space_blocked')
                   for task in reply.get('result', {}).get('tasks', []))):
        raise BackendError('TORRENT_OFFLINE_REJECTED', 'offline_unavailable')


def wait_for_ready(owner, info_hash, file, clock):
    data, session = owner.offline_data, owner.prepared_session
    request = owner.request_id
    target = dict(session=request, request_id=request, source_info_hash=info_hash,
                  torrent_file_id=file['id'], torrent_path=file['path'], torrent_file_bytes=file['length'])
    intent = source_intent(data, target)
    if not intent or not eligible(owner.active(), data, None):
        raise BackendError('TORRENT_OFFLINE_SELECTION_INVALID', 'offline_unavailable')
    intent['purpose'] = 'manual'
    probe = owner.ready_probe = ReadyProbe(data, clock, verify=session.verified_entry)
    started = clock()
    deadline = started + 100
    submitted = existing = False
    next_status = started
    while clock() < deadline:
        owner.progress('offline', int(clock() - started))
        try:
            if probe.poll(info_hash, file, owner.cancelled, deadline):
                owner.active()
                return
            owner.active()
            # A bound verification (including a pending one) already found
            # this exact file. Never turn a slow read into another upload.
            existing = existing or bool(probe.binding)
            if not submitted and not existing and probe.nonce is None and clock() < deadline:
                if not session.account_current(data['_account']):
                    raise BackendError('TORRENT_OFFLINE_ACCOUNT_CHANGED', 'offline_unavailable')
                owner.active()
                submitted = True
                next_status = clock() + 2
                _receipt(session.call('prepare_selected', intent), request)
            elif submitted and next_status <= clock() < deadline:
                next_status = clock() + 2
                _receipt(session.call('status', dict(request_id=request)), request)
        except BackendError:
            raise
        except OSError:
            # A lost write reply is not authority to resubmit. Read only.
            pass
        except (RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            owner.active()
            raise BackendError('TORRENT_OFFLINE_UNAVAILABLE', 'offline_unavailable') from None
        owner.wait(min(.5, deadline - clock()))
    raise BackendError('TORRENT_OFFLINE_TIMEOUT', 'offline_timeout')
