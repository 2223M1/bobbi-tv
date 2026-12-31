"""One confirmed 115 request. The same read-only probe can outlive the initial wait."""
from time import monotonic

from bobbi_core.preparation import MANUAL_WINDOW
from bobbi_core.preparation_client import source_intent
from bobbi_core.prepared_retry import ReadyProbe, eligible
from .backend import BackendError


def prepared_media(owner, ready):
    _, entry, ticket = ready
    if owner.active() != ticket:
        raise BackendError('TORRENT_SUPERSEDED', 'superseded')
    choice = entry['video_context']['selected']
    owner.check_cancelled()
    return dict(prepared_resource_id=entry['key'], prepared_source_info_hash=choice['source_info_hash'],
                _probe_qualification=entry['prepared_qualification'],
                prepared_version_key=entry['prepared_version_key'], file_evidence='AUTO_VERIFIED_FILE',
                _torrent=dict(info_hash=choice['source_info_hash'], file=dict(id=choice['torrent_file_id'],
                    path=choice['torrent_path'], length=choice['torrent_file_bytes'])))


def cached_media(owner):
    """Check the exact indexed episode before even configuring the local engine."""
    from bobbi_core.prepared_index import selected_cloud
    data, session = owner.offline_data, owner.prepared_session
    if any(data.get(key) is not None for key in ('fileIdx', 'file_idx', 'expected_file', 'filename')):
        return None
    try:
        snapshot = session.load_index()
        entry = selected_cloud(data, snapshot)
        if not entry or snapshot.get('account_scope') != data['_account']:
            return None
        selected = entry['video_context']['selected']
        if selected['source_info_hash'] != data['info_hash']:
            return None
        intent = dict(request_id=owner.request_id, selected=selected)
        ready = session.verified_entry(data, None, intent, owner.cancelled)
    except BackendError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError):
        ready = None
    if ready:
        return prepared_media(owner, ready)
    owner.active()
    return None


def magnet_media(owner, choice, clock=monotonic):
    """Ask 115 before starting any local engine. A lost reply permits only reads."""
    from bobbi_core.manual_magnet import QUEUE_SECONDS, checked
    from bobbi_core.preparation_client import source_media
    from bobbi_core.prepared_transport import checked_url
    data, session = owner.offline_data, owner.prepared_session
    if (not choice or not callable(getattr(session, 'magnet', None))
            or data.get('mode') not in ('tv', 'anime', 'episode', 'movie', 'movies')
            or any(data.get(key) is not None for key in ('fileIdx', 'file_idx', 'expected_file', 'filename'))):
        return None
    ticket = owner.active()
    if not eligible(ticket, data, None):
        raise BackendError('TORRENT_SUPERSEDED', 'superseded')
    try:
        intent = checked(dict(request_id=owner.request_id, generation=ticket['generation'],
            source_info_hash=data['info_hash'], media=source_media(data),
            release_bytes=choice.release_bytes if choice.origin else 0))
    except (KeyError, ValueError, TypeError):
        return None
    start = clock()
    deadline = start + MANUAL_WINDOW
    status = renewed = retry = False
    failed_reads = 0
    task = {}
    with owner.show_progress(cloud=True):
        while clock() < deadline:
            owner.progress('offline', task or {'state': 'lookup'})
            try:
                if retry:
                    retry = False  # An uncertain acknowledgement permits status reads only.
                    reply = session.call('magnet_retry', intent)
                else:
                    reply = session.magnet(intent, status=status)
                failed_reads = 0
                if owner.active() != ticket:
                    raise BackendError('TORRENT_SUPERSEDED', 'superseded')
                if (reply.get('request_id') != owner.request_id
                        or reply.get('source_info_hash') != data['info_hash']):
                    break
                if reply.get('state') == 'login_required':
                    if renewed or not owner.renew_115:
                        break
                    owner.renew_login(ticket, clock, deadline)
                    status = renewed = retry = True
                    start, task = clock(), {}
                    continue
                if not renewed and (reply.get('state') == 'retired'
                        or reply.get('state') == 'missing' and not intent['release_bytes']):
                    return None  # A verified BT table must authorize any new transfer.
                if reply.get('state') == 'ready':
                    if (type(reply['bytes']) is not int or reply['bytes'] <= 0
                            or not isinstance(reply['filename'], str) or not reply['filename']):
                        break
                    owner.check_cancelled()
                    return dict(url=checked_url(reply['path']), filename=reply['filename'], size=reply['bytes'],
                                transient_url=True)
                if reply.get('state') != 'pending':
                    break
                task = reply.get('task', {})
                if not isinstance(task, dict) or (not task and clock() - start >= QUEUE_SECONDS):
                    break
            except BackendError:
                raise
            except OSError:
                failed_reads += 1
                if failed_reads >= 3:
                    break
            except (ValueError, TypeError, RuntimeError, KeyError, AttributeError):
                break
            status = True
            # Once the transfer is finished, only the local inspection
            # receipt is pending. Do not accelerate network download polls.
            interval = .1 if task.get('state') == 'checking' else .25
            owner.wait(min(interval, deadline - clock()))
    owner.active()
    # Preserve the local fallback, but never try a second preparation with
    # a different BT file or after a write whose reply was lost.
    owner.offline_data = owner.prepared_session = None
    return None


def _receipt(reply, request_id):
    if (not isinstance(reply, dict) or reply.get('request_id') != request_id
            or reply.get('state') not in ('queued', 'validating', 'accepted')
            or any(task.get('state') in ('failed', 'suppressed', 'space_blocked')
                   for task in reply.get('result', {}).get('tasks', []))):
        raise BackendError('TORRENT_OFFLINE_REJECTED', 'offline_unavailable')
    tasks = reply.get('result', {}).get('tasks', [])
    return tasks[0] if len(tasks) == 1 else {}


def wait_for_ready(owner, info_hash, file, clock, keep_alive=None):
    data, session = owner.offline_data, owner.prepared_session
    request = owner.request_id
    from bobbi_core.public_torrent import file_index
    try:
        index = file_index(data)
    except ValueError:
        raise BackendError('TORRENT_SELECTED_FILE_CHANGED', 'selected_file_missing') from None
    if index is not None and file['id'] != index + 1:
        raise BackendError('TORRENT_SELECTED_FILE_CHANGED', 'selected_file_missing')
    target = dict(session=request, request_id=request, source_info_hash=info_hash,
                  torrent_file_id=file['id'], torrent_path=file['path'], torrent_file_bytes=file['length'])
    intent = source_intent(data, target)
    if not intent or not eligible(owner.active(), data, None):
        raise BackendError('TORRENT_OFFLINE_SELECTION_INVALID', 'offline_unavailable')
    intent['purpose'] = 'manual'
    probe = owner.ready_probe = ReadyProbe(data, clock, verify=session.verified_entry)
    started = clock()
    deadline = started + MANUAL_WINDOW
    submitted = existing = False
    next_status = started
    next_refresh = started + 10
    task = {}
    while clock() < deadline:
        owner.progress('offline', task)
        try:
            if probe.poll(info_hash, file, owner.cancelled, deadline):
                owner.active()
                return
            owner.active()
            if keep_alive and next_refresh <= clock() < deadline:
                # An unsaved torrent without readers may expire while 115 works.
                # Refresh metadata only. Never re-add or start reading the movie.
                next_refresh = clock() + 10
                try:
                    keep_alive(deadline)
                except BackendError as error:
                    if error.category in ('cancelled', 'superseded', 'aborted'):
                        raise
                    owner.active()  # Local fallback will recheck the file itself.
            # A bound verification (including a pending one) already found
            # this exact file. Never turn a slow read into another upload.
            existing = existing or bool(probe.binding)
            if not submitted and not existing and probe.nonce is None and clock() < deadline:
                if session.account_current(data['_account']) is not True:
                    raise BackendError('TORRENT_OFFLINE_ACCOUNT_CHANGED', 'superseded')
                owner.active()
                submitted = True
                next_status = clock() + 2
                task = _receipt(session.call('prepare_selected', intent), request)
            elif submitted and next_status <= clock() < deadline:
                next_status = clock() + 2
                task = _receipt(session.call('status', dict(request_id=request)), request)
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
