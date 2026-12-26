"""Manual personal-file entry using the existing native/stock playback owner."""
from threading import Event, Thread
from hashlib import sha256
import re
import time

from bobbi_core.server_ref import PROVIDERS as SERVER_PROVIDERS
from bobbi_platform.pan_accounts import PanError, scope
from bobbi_platform.pan_stream import body as stream_body


_CAPTURE_PLAYBACK = object()


def _entry_transport():
    from bobbi_platform.playback_client import capture_transport
    transport = capture_transport()
    status = transport[2]('status', {}, timeout=.25)
    adapter = status.get('playback_adapter') if type(status) is dict else None
    if adapter not in ('native', 'standard'):
        raise ValueError('PLAYBACK_ADAPTER_UNAVAILABLE')
    return transport, adapter


def _history_record(identifier, binding):
    from lib.db.file_history import FileHistory
    from lib.db.pickle_db import PickleDatabase
    binding.require_current()
    history = FileHistory(PickleDatabase(binding.root('plugin.video.bobbi')))
    result = history.get(identifier)
    binding.require_current()
    return result


def _emby_offset(saved, history, stamp):
    """Only the claimed writer may consume the previous observation it reserved."""
    if (not saved or saved.get('resume_stamp') != stamp or not stamp
            or any(saved.get(k) != history[k] for k in ('generation', 'session_id'))
            or saved.get('id') != history['file_ref']['id']
            or saved.get('sequence') != 0 or saved.get('completion_reason') == 'NATURAL_EOF'):
        return 0
    return saved['position'] if 0 < saved['position'] < (saved['duration'] or 864001) else 0


def _drive_offset(history, binding):
    """Resume only the original observation under the freshly claimed history writer."""
    if history:
        saved = _history_record(history['file_ref']['id'], binding)
        if (saved and saved.get('sequence') == 0 and saved.get('completion_reason') != 'NATURAL_EOF'
                and all(saved.get(key) == history[key] for key in ('file_ref', 'generation', 'session_id'))
                and 0 < saved['position'] < (saved['duration'] or 864001)):
            return saved['position']
    raise PanError('PAN_FILE_CHANGED')


def play(params, reservation=None, *, transport=_CAPTURE_PLAYBACK, playback_adapter=None):
    import xbmc
    import xbmcgui
    from lib.player import JacktookPLayer
    from bobbi_core.playback_request import context, data_identity
    from bobbi_platform.pan_ui import _failure

    vfs = params.get('action') == 'pan_vfs_play'
    ticket = params.get('ticket')
    if vfs:
        import sys
        import xbmcplugin
        handle = int(sys.argv[1])
        if handle < 0:
            return
        if (set(params) - {'resume'} != {'action', 'entry'} or params.get('resume', 'true') != 'true'
                or type(params['entry']) is not str
                or not re.fullmatch('[0-9a-f]{32}', params['entry'])):
            return xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
    elif type(ticket) is not str or not re.fullmatch('[0-9a-f]{32}', ticket):
        return
    expected = owner = player = failure = fallback = None
    native = False
    call = None
    cancelled, monitor = Event(), xbmc.Monitor()
    progress = xbmcgui.DialogProgress()
    try:
        if transport is _CAPTURE_PLAYBACK:
            transport, playback_adapter = _entry_transport()
        if transport is None or playback_adapter not in ('native', 'standard'):
            raise ValueError('PLAYBACK_BINDING_UNAVAILABLE')
        binding, playback_client, call = transport
        read_snapshot, select, owner_call = playback_client.read_snapshot, playback_client.select, playback_client.call
        native = playback_adapter == 'native'
        if reservation is not None:
            owner, expected = reservation['owner'], reservation['account']
        if vfs:
            # Yatse and Kodi may retain a directory while browsing. Mint the
            # single-use ticket on selection, never for every visible file.
            ticket = call('pan_directory', dict(play=params['entry']))['ticket']
            if type(ticket) is not str or not re.fullmatch('[0-9a-f]{32}', ticket):
                raise PanError('PAN_REPLY_INVALID')
        claimed = call('pan_claim_play', {'ticket': ticket})
        expected = scope(claimed['account'], authenticated=True)
        selected = claimed['selected']
        selected_body = stream_body(expected['provider'], selected, ticket)
        if claimed['request_id'] != ticket:
            raise PanError('PAN_SELECTION_INVALID')
        if reservation is not None and reservation['account'] != expected:
            raise PanError('PAN_ACCOUNT_CHANGED')
        from bobbi_core.file_ref import locator, same_file
        file_ref = claimed.get('file_ref')
        stable_locator = locator(file_ref) if file_ref is not None else selected_body['locator']
        if reservation is not None:
            if file_ref is None or (reservation.get('object_id') is not None
                                   and reservation['object_id'] != file_ref['id']):
                raise PanError('PAN_FILE_CHANGED')
            if reservation.get('file_ref') is not None and not same_file(reservation['file_ref'], file_ref):
                raise PanError('PAN_FILE_CHANGED')
        data = dict(request_id=ticket, _ui_reserved_request=ticket, _account=expected,
            _pan_file=True, _pan_locator=stable_locator, url=stable_locator,
            title=selected['name'], source_title=selected['name'], size=selected['size'],
            mode='file', ids={}, file_evidence='USER_CONFIRMED_FILE',
            selection_policy='exact', direct_playback_handoff=not vfs)
        if claimed.get('history') is not None:
            history = claimed['history']
            if (file_ref is None or type(history) is not dict
                    or set(history) != {'generation', 'session_id'}):
                raise PanError('PAN_REPLY_INVALID')
            data['_file_history'] = dict(history, file_ref=file_ref)
        if vfs and params.get('resume') == 'true':
            data['_file_resume_position'] = _drive_offset(data.get('_file_history'), binding)
        if reservation is not None:
            data['_file_resume_position'] = reservation['position']
            if reservation['position'] == 0:
                data['_bobbi_start_over'] = True  # Override any Kodi bookmark for this path.
            rwid = reservation.get('return_window_id')
            if type(rwid) is int and 13000 <= rwid <= 13099:
                data['_return_window_id'] = rwid
        if file_ref is not None:
            from bobbi_core.server_ref import resumable
            if not resumable(file_ref):
                data['_file_resume_position'] = 0
                data['_bobbi_start_over'] = True
        if native:
            owner = (reservation['owner'] if reservation is not None else
                     context(select(read_snapshot(), ticket, data_identity(data), account_scope=expected), ticket))
            data['_selection_context'] = owner
        elif reservation is None:
            call('standard_playback', dict(operation='select', request_id=ticket, account=expected))
        progress.create('正在打开原文件', _cancel_hint())
        job = {}
        def resolve():
            try:
                job['reply'] = call('pan_open_stream', dict(expected=expected, selected=selected, request_id=ticket), timeout=28)
            except Exception as error:
                job['error'] = error
        worker = Thread(target=resolve, name='bobbi-pan-selected-file', daemon=True)
        worker.start()
        deadline = time.monotonic() + 29
        while worker.is_alive():
            binding.require_current()
            if progress.iscanceled() or monitor.waitForAbort(.1) or time.monotonic() >= deadline:
                cancelled.set()
                return
        worker.join()
        binding.require_current()
        if progress.iscanceled() or monitor.abortRequested():
            cancelled.set()
            return
        if 'error' in job:
            raise job['error']
        reply = job.get('reply', {})
        if (reply.get('state') != 'ready' or reply.get('request_id') != ticket or reply.get('account') != expected
                or reply.get('guid') != selected_body['guid'] or reply.get('media') != selected_body['media']
                or reply.get('bytes') != selected['size'] or type(reply.get('url')) is not str
                or not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}/stream/[0-9a-f]{32}/video\.[a-z0-9]+', reply['url'])):
            raise PanError('PAN_REPLY_INVALID')
        data['url'] = reply['url']
        progress.close()
        history = data.get('_file_history')
        stamp = reply.get('resume_stamp')
        if history and expected['provider'] in SERVER_PROVIDERS and stamp is not None:
            if type(stamp) is not str or not re.fullmatch('[0-9a-f]{64}', stamp):
                raise PanError('PAN_REPLY_INVALID')
            data['_file_resume_stamp'] = stamp
            try:
                saved = _history_record(file_ref['id'], binding)
            except (ValueError, OSError, RuntimeError):
                binding.require_current()
                saved = None  # A missing bookmark cannot veto a verified playable original.
            offset = _emby_offset(saved, history, stamp)
            if offset and not (reservation or {}).get('restart'):
                if not (reservation or {}).get('from_history'):
                    seconds = int(offset)
                    choice = xbmcgui.Dialog().select('打开原文件', [
                        '从 %d:%02d 继续播放' % divmod(seconds, 60), '从头播放'])
                    if choice not in (0, 1):
                        return
                    accounts = call('pan_status', {})['providers']
                    if [r['account'] for r in accounts if r['provider'] == expected['provider']] != [expected]:
                        raise PanError('PAN_ACCOUNT_CHANGED')
                    if choice == 1:
                        offset = 0
                binding.require_current()
                if offset:
                    data.pop('_bobbi_start_over', None)
                    data['_file_resume_position'] = offset
        # Native bind/claim and standard current checks revalidate the reserved
        # selection. Resolution finishing late never selects a fresh request.
        options = dict(playback_adapter=playback_adapter, prepared_session=None)
        if native:
            options['history_binding'] = binding
        else:
            options['host_call'] = call
        player = JacktookPLayer(cancel_event=cancelled, playback_client=playback_client, **options)
        player.run(data)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        if str(error) == 'CATALOG_SINGLE_CHANGED' and reservation is not None and reservation.get('versions'):
            fallback = reservation['versions']
        else:
            failure = _failure(error)
    finally:
        progress.close()
        if vfs and not (player and player._resolution_answered):
            try:
                xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
            except RuntimeError:
                pass  # Kodi already closed this resolver.
        if expected is not None and call is not None and not (player and player._resolution_answered):
            cancelled.set()
            try:
                call('pan_close_stream', dict(expected=expected, request_id=ticket))
            except (OSError, ValueError, RuntimeError):
                pass
            try:
                if native and owner is not None:
                    owner_call(dict(owner, operation='cancel'))
                elif not native:
                    call('standard_playback', dict(operation='cancel', request_id=ticket))
            except (OSError, ValueError, RuntimeError):
                pass  # Scoped cancellation only; never global Stop/playlist changes.
    # A modal dialog can remain open indefinitely. Retire this selection before
    # waiting for acknowledgement; never leave its stream/owner pending behind it.
    if failure is not None and vfs:
        notify = getattr(xbmcgui.Dialog(), 'notification', None)
        if notify and not monitor.abortRequested():
            notify(_msg(None, '未打开网盘文件', 'Could Not Play Drive File'), failure)
    elif failure is not None:
        xbmcgui.Dialog().ok('未打开网盘文件', failure)
    if fallback is not None:
        binding.require_current()
        xbmc.executebuiltin('ActivateWindow(Videos,"' + fallback + '",return)')
    return bool(player and player._resolution_answered and not getattr(player, '_startup_failure_category', ''))


def _wait_result(action, body, timeout, progress, current, rpc):
    """One bounded IO wait for history, native files and mounted selections."""
    finished, job = Event(), {}
    def verify():
        try:
            job['reply'] = rpc(action, body, timeout=timeout)
        except Exception as error:
            job['error'] = error
        finally:
            finished.set()
    if progress.iscanceled() or not current():
        raise PanError('CATALOG_SELECTION_CANCELLED')
    Thread(target=verify, name='bobbi-file-verify', daemon=True).start()
    deadline = time.monotonic() + timeout + 1
    while not finished.wait(.1):
        if progress.iscanceled() or not current() or time.monotonic() >= deadline:
            raise PanError('CATALOG_SELECTION_CANCELLED')
    if progress.iscanceled() or not current():
        raise PanError('CATALOG_SELECTION_CANCELLED')
    if 'error' in job:
        raise job['error']
    return job.get('reply', {})


def _msg(msg_id, zh_text, en_text):
    try:
        from bobbi_platform.i18n import tr
        return tr(msg_id, zh_text, en_text, addon_id='plugin.video.bobbi')
    except Exception:
        try:
            import xbmc
            lang = str(xbmc.getInfoLabel('System.Language') or '')
        except Exception:
            lang = ''
        return en_text if lang.strip().lower().startswith('en') else zh_text


def _cancel_hint():
    return _msg(91994, '按返回取消', 'Press Back to cancel.')


def _prepare_ticket(action, body, request, title, rpc, binding):
    import xbmc
    import xbmcgui

    progress, monitor = xbmcgui.DialogProgress(), xbmc.Monitor()
    progress.create(title, _cancel_hint())
    try:
        current_body = dict(body, resumable=True)
        while True:
            reply = _wait_result(action, current_body, 28, progress,
                lambda: binding.is_current() and not monitor.abortRequested(), rpc)
            if reply.get('ticket') == request:
                return True
            if (reply.get('status') == 'incomplete' and reply.get('can_continue') is True
                    and type(reply.get('continuation')) is str
                    and re.fullmatch('[0-9a-f]{32}', reply['continuation'])):
                progress.close()
                if not binding.is_current() or monitor.abortRequested():
                    return False
                pages = reply.get('pages_scanned')
                if type(pages) is int and pages > 0:
                    fallback = 'Original file not found in the first %d pages. Keep looking?\nChoose No to select the file yourself in My Files.'
                    template = _msg(
                        91992,
                        '已查找前 %d 页，尚未找到原文件。继续查找？\n选「否」可回到「我的文件」自行选择。',
                        fallback,
                    )
                    try:
                        prompt = template % pages
                    except (TypeError, ValueError):
                        prompt = fallback % pages
                else:
                    prompt = _msg(
                        91993,
                        '尚未找到原文件。继续查找？\n选「否」可回到「我的文件」自行选择。',
                        'Original file not found yet. Keep looking?\nChoose No to select the file yourself in My Files.',
                    )
                if not xbmcgui.Dialog().yesno(title, prompt):
                    return False
                if not binding.is_current() or monitor.abortRequested():
                    return False
                progress = xbmcgui.DialogProgress()
                progress.create(title, _cancel_hint())
                current_body = dict(body, resumable=True, continuation=reply['continuation'])
                continue
            raise PanError('PAN_REPLY_INVALID')
    except PanError as error:
        if str(error) != 'CATALOG_SELECTION_CANCELLED':
            raise
        return False
    finally:
        progress.close()


def _cancel_prepared(expected, request, native, owner, *, playback_client, call):
    owner_call = playback_client.call
    if expected is None:
        return
    for action, body in (
        ('pan_cancel_operation', dict(expected=expected, operation_id=request)),
        ('pan_close_stream', dict(expected=expected, request_id=request))):
        try:
            call(action, body)
        except (OSError, ValueError, RuntimeError):
            pass
    try:
        if native and owner is not None:
            owner_call(dict(owner, operation='cancel'))
        elif not native:
            call('standard_playback', dict(operation='cancel', request_id=request))
    except (OSError, ValueError, RuntimeError):
        pass


def resume(params):
    """Reserve user intent before remote verification; routes carry only an ID."""
    import xbmc
    import xbmcgui
    from uuid import uuid4
    from bobbi_core.file_ref import locator
    from bobbi_core.playback_request import context, data_identity
    from bobbi_platform.pan_ui import _failure

    identifier = params.get('history_id')
    if type(identifier) is not str or not re.fullmatch('[0-9a-f]{64}', identifier):
        return
    request, expected, owner = uuid4().hex, None, None
    handed, native, transport = False, False, None
    try:
        transport, adapter = _entry_transport()
        binding, playback_client, call = transport
        read_snapshot, select = playback_client.read_snapshot, playback_client.select
        native = adapter == 'native'
        record = _history_record(identifier, binding)
        ref = record['file_ref']
        from bobbi_core.server_ref import resumable, verified_resume_record
        start_only = not resumable(ref) and not verified_resume_record(record)
        if start_only and params.get('start_over') != 'true':
            raise PanError('PAN_SERVER_RESUME_UNAVAILABLE')
        rows = call('pan_status', {})['providers']
        matches = [row for row in rows if row['provider'] == ref['provider']]
        if len(matches) != 1:
            raise PanError('PAN_LOGIN_REQUIRED')
        if matches[0]['account'].get('authenticated') is not True:
            raise PanError('PAN_LOGIN_REQUIRED')
        expected = scope(matches[0]['account'], authenticated=True)
        if expected['account_id'] != ref['account_id']:
            raise PanError('PAN_ACCOUNT_CHANGED')
        if native:
            identity = data_identity(dict(_pan_file=True, _pan_locator=locator(ref), url=locator(ref)))
            owner = context(select(read_snapshot(), request, identity, account_scope=expected), request)
        else:
            call('standard_playback', dict(operation='select', request_id=request, account=expected))
        body = dict(history_id=identifier, request_id=request)
        if start_only:
            body['start_only'] = True
        if not _prepare_ticket('pan_prepare_history_play', body, request,
                '从头播放' if start_only else '继续观看原文件', call, binding):
            return
        # A previously saved Continue Watching URL can outlive completion.
        # Only actual EOF counts: a manual stop near the credits still resumes.
        restart = params.get('start_over') == 'true' or record.get('completion_reason') == 'NATURAL_EOF'
        reservation = dict(account=expected, owner=owner, file_ref=ref,
                           position=0 if restart else record['position'], **(
                               dict(from_history=True, restart=restart) if ref['provider'] in SERVER_PROVIDERS else {}))
        play(dict(ticket=request), reservation=reservation, transport=transport, playback_adapter=adapter)
        handed = True
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        label = ('本地记录暂不可用，请从“我的文件”重新选择。'
                 if str(error).startswith('FILE_HISTORY_') else _failure(error))
        xbmcgui.Dialog().ok('未恢复原文件', label)
        if transport is not None and str(error) not in ('PAN_ACCOUNT_CHANGED', 'PAN_LOGIN_REQUIRED', 'PROFILE_CHANGED',
                              'CATALOG_SELECTION_CANCELLED', 'PAN_SERVER_RESUME_UNAVAILABLE'):
            _offer_history_versions(identifier, transport[2], transport[0].require_current)
    finally:
        if not handed and transport is not None:
            _cancel_prepared(expected, request, native, owner, playback_client=transport[1], call=transport[2])


def _offer_history_versions(identifier, call, current):
    """Recovery is explicit navigation; the failed original history is untouched."""
    import xbmc
    import xbmcgui
    from lib.utils.views.personal_catalog import route, scope_params
    try:
        current()
        rows = call('catalog_history_links', dict(history_ids=[identifier]))['items']
        match = next((row for row in rows if row['entity_id'] == identifier and row.get('parent_entity_id')), None)
        if match and not xbmc.Monitor().abortRequested() and xbmcgui.Dialog().yesno(
                '查看其他文件版本？', '原文件的观看记录仍保留。仅打开版本列表，由你决定是否选择另一文件。'):
            current()
            target = route(action='personal_catalog', view='files', parent_entity_id=match['parent_entity_id'],
                           **scope_params(match['expected']))
            xbmc.executebuiltin('ActivateWindow(Videos,"' + target + '",return)')
    except (ValueError, OSError, RuntimeError, KeyError, TypeError):
        pass


def single(params):
    """An explicit movie/episode click may skip one redundant file directory."""
    import xbmc
    import xbmcgui
    from lib.utils.views.personal_catalog import account_for, FILTER_FIELDS, route, scope_params
    from bobbi_core.catalog_query import parameters
    from bobbi_platform.pan_ui import _failure
    transport = None
    try:
        revision = params.get('projection_revision')
        if type(revision) is not str or not re.fullmatch('[0-9]{1,16}', revision):
            raise ValueError('CATALOG_SINGLE_CHANGED')
        query = parameters(dict(view='files', parent_entity_id=params.get('parent_entity_id'),
            **{key: value for key, value in params.items() if key in FILTER_FIELDS}))
        transport, adapter = _entry_transport()
        binding, _, call = transport
        accounts = [scope(row['account'], authenticated=True) for row in call('pan_status', {})['providers']
                    if 'provider' in row['account'] and row['account'].get('authenticated')]
        expected = account_for(params, accounts)
        versions = route(action='personal_catalog', **query, **scope_params(expected))
        page = call('catalog_query', dict(expected=expected, query=query, limit=2))
        rows = page['items']
        if (page.get('projection_revision') != int(revision) or page.get('next_cursor') is not None
                or page.get('truncated') or len(rows) != 1 or rows[0].get('review_state') != 'confirmed'
                or rows[0].get('availability') != 'observed_present' or rows[0].get('supplement')):
            binding.require_current()
            xbmc.executebuiltin('ActivateWindow(Videos,"' + versions + '",return)')
            return
        indexed(dict(params, object_id=rows[0]['entity_id']),
            single=dict(query=query, projection_revision=int(revision)), versions=versions,
            transport=transport, playback_adapter=adapter)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        xbmcgui.Dialog().ok('未打开片库文件', _failure(error))


def indexed(params, *, single=None, versions=None, transport=_CAPTURE_PLAYBACK, playback_adapter=None,
            control_snapshot=None, return_window_id=None, request_sink=None):
    """Reserve explicit user intent before IO; the index itself grants no playback right."""
    if params.get('source'):
        if single is None:
            return mounted(params)
        if set(single) != {'picker_match'} or not isinstance(single.get('picker_match'), dict):
            return False
        return mounted(params, handle=-1, transport=transport, picker_match=single['picker_match'],
                       playback_adapter=playback_adapter, control_snapshot=control_snapshot, request_sink=request_sink)
    import xbmcgui
    from uuid import uuid4
    from lib.utils.views.personal_catalog import account_for
    from bobbi_core.playback_request import context, data_identity
    from bobbi_platform.pan_ui import _failure
    identifier = params.get('object_id')
    if type(identifier) is not str or not re.fullmatch('[0-9a-f]{64}', identifier):
        return
    request, expected, owner = uuid4().hex, None, None
    if isinstance(request_sink, dict):
        request_sink['request_id'] = request
    captured = None if transport is _CAPTURE_PLAYBACK else transport
    native, handed, fallback = False, False, None
    try:
        if transport is _CAPTURE_PLAYBACK:
            transport, adapter = _entry_transport()
        else:
            adapter = playback_adapter
        captured = transport
        binding, playback_client, call = transport
        read_snapshot, select = playback_client.read_snapshot, playback_client.select
        native = adapter == 'native'
        accounts = [scope(row['account'], authenticated=True) for row in call('pan_status', {})['providers']
                    if 'provider' in row['account'] and row['account'].get('authenticated')]
        expected = account_for(params, accounts)
        position, history_ref = 0, None
        try:
            previous = _history_record(identifier, binding)
        except (ValueError, OSError, RuntimeError):
            previous = None
        from bobbi_core.server_ref import resumable
        if (resumable(expected) and previous and previous['position'] > 0
                and previous['completion_reason'] != 'NATURAL_EOF'):
            choice = xbmcgui.Dialog().select('打开原文件', ['继续上次位置', '从头播放'])
            if choice not in (0, 1):
                return
            if choice == 0:
                position, history_ref = previous['position'], previous['file_ref']
        locator = 'bobbipan://%s/%s' % (expected['provider'], identifier)
        if native:
            identity = data_identity(dict(_pan_file=True, _pan_locator=locator, url=locator))
            owner = context(select(control_snapshot if control_snapshot is not None else read_snapshot(),
                                   request, identity, account_scope=expected), request)
        else:
            call('standard_playback', dict(operation='select', request_id=request, account=expected))
        body = dict(expected=expected, object_id=identifier, request_id=request, intent='play')
        if single is not None:
            body['single'] = single
        if not _prepare_ticket('catalog_prepare_play', body, request, '正在查找原文件', call, binding):
            return
        reservation = dict(account=expected, owner=owner,
            object_id=identifier, file_ref=history_ref, position=position, versions=versions)
        if type(return_window_id) is int and 13000 <= return_window_id <= 13099:
            reservation['return_window_id'] = return_window_id
        opened = play(dict(ticket=request), reservation=reservation, transport=transport, playback_adapter=adapter)
        handed = True
        return opened
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        labels = {'CATALOG_RECHECK_INCOMPLETE': '尚未找到原文件，请到「我的文件」自行选择。',
                  'CATALOG_SOURCE_UNAVAILABLE': '索引来源暂不可用，原文件与观看记录仍保留。',
                  'PAN_ACCOUNT_CHANGED': '账号已变化，请返回片库重新选择。',
                  'CATALOG_SINGLE_CHANGED': '片库文件或作品关联已变化，请重新搜索后再选择。'}
        if str(error) == 'CATALOG_SINGLE_CHANGED' and versions is not None:
            fallback = versions
        else:
            xbmcgui.Dialog().ok('未打开片库文件', labels.get(str(error), _failure(error)))
    finally:
        if not handed and captured is not None:
            _cancel_prepared(expected, request, native, owner, playback_client=captured[1], call=captured[2])
    if fallback is not None:
        import xbmc
        binding.require_current()
        xbmc.executebuiltin('ActivateWindow(Videos,"' + fallback + '",return)')


MOUNTED_MESSAGES = {
    'CATALOG_SINGLE_CHANGED': '片库文件或作品关联已变化，请重新搜索后再选择。',
    'CATALOG_NETWORK_INCOMPLETE': '网络目录的文件列表不完整，请回原目录选择。',
    'CATALOG_NETWORK_METADATA_REQUIRED': '网络目录缺少文件大小或精确修改时间，请回原目录选择。',
    'CATALOG_CURSOR_STALE': '片库已更新，请返回刷新后继续。',
    'CATALOG_RECHECK_INCOMPLETE': '尚未找到原文件，请回原目录选择。',
    'CATALOG_SOURCE_UNAVAILABLE': '来源暂不可用，请检查目录或挂载状态。',
    'CATALOG_AUTHORITY_CHANGED': '来源设置或挂载已变化，请重新选择文件。',
    'CATALOG_FILE_CHANGED': '文件或来源已变化，请重新扫描后选择。',
    'CATALOG_SOURCE_UNSUPPORTED': '此目录不支持直接播放，请选择原目录中的文件。本地目录不支持符号链接。',
    'CATALOG_SCAN_BUSY': '已有扫描正在进行，可在扫描进度中查看或取消。',
}


def _reserve_mounted(request, source_id, object_id, rpc, *, adapter=None, snapshot=None):
    """Reuse the resident selection barrier, never claim native AV ownership."""
    if snapshot is None:
        snapshot = rpc('playback', dict(operation='snapshot'), timeout=2)
    if adapter is not None and snapshot.get('adapter', 'native') != adapter:
        raise ValueError('CATALOG_SELECTION_CANCELLED')
    if snapshot.get('adapter') == 'standard':
        # A real, possibly unauthenticated Host scope guards this lifecycle.
        # It is not a CD2 credential and no second cloud login is required.
        account = rpc('account_status', {}, timeout=2)
        rpc('playback', dict(operation='select', request_id=request, account=account), timeout=2)
        return dict(adapter='standard', request_id=request)
    identity = 'transport:' + sha256(('mounted:' + source_id + ':' + object_id).encode()).hexdigest()
    selected = rpc('playback', dict(operation='select', boot_id=snapshot['boot_id'],
        epoch=snapshot['epoch'], request_id=request, selection_identity=identity), timeout=2)
    from bobbi_core.playback_request import context
    return dict(context(selected, request), adapter='native')


def _owner_current(selection, rpc):
    snapshot = rpc('playback', dict(operation='snapshot'), timeout=2)
    desired = snapshot.get('desired') or {}
    if desired.get('request_id') != selection['request_id'] or desired.get('cancelled') is not False:
        return False
    if selection['adapter'] == 'standard':
        return snapshot.get('adapter') == 'standard'
    return all(snapshot.get(key) == selection[key] for key in ('boot_id', 'epoch'))


def _cancel_owner(request, rpc):
    # A lost select reply is not retried. Read once to cancel only our own
    # accepted request if present; never cancel a newer owner or global player.
    snapshot = rpc('playback', dict(operation='snapshot'), timeout=2)
    desired = snapshot.get('desired') or {}
    if desired.get('request_id') != request or desired.get('cancelled'):
        return
    body = dict(operation='cancel', request_id=request)
    if snapshot.get('adapter') != 'standard':
        body.update(boot_id=snapshot['boot_id'], epoch=snapshot['epoch'])
    rpc('playback', body, timeout=2)


def mounted(params, handle=None, rpc=None, *, transport=_CAPTURE_PLAYBACK, picker_match=None,
            playback_adapter=None, control_snapshot=None, request_sink=None):
    import sys
    from uuid import uuid4
    from lib.utils.views.personal_catalog import mounted_for, _profile_rpc
    handle = int(sys.argv[1]) if handle is None else handle
    supplied_rpc = rpc
    source_id, object_id = params.get('source', ''), params.get('object_id', '')
    import xbmc
    import xbmcgui
    import xbmcplugin
    import xbmcvfs
    from bobbi_platform.library_ui import registry
    from bobbi_platform.libraries import joined_path
    from bobbi_platform.kodi import standard_handoff
    request = uuid4().hex
    if isinstance(request_sink, dict):
        request_sink['request_id'] = request
    window = xbmcgui.Window(10000)
    progress, monitor = xbmcgui.DialogProgress(), xbmc.Monitor()
    handoff = None
    selection_attempted = False
    store = None
    failure = None
    binding = None
    def current():
        if binding is not None:
            binding.require_current()
        return not monitor.abortRequested() and window.getProperty('bobbi.portable_selection') == request
    from bobbi_core.typed_ref import action_prefix, request_scope
    prefix = action_prefix(params.get('reference_kind', 'mounted_path'))
    source_label = {'catalog_local_': '本地目录', 'catalog_network_': '网络目录（实验）'}.get(prefix, 'CD2')
    try:
        if picker_match is not None:
            if transport is _CAPTURE_PLAYBACK or not transport or not transport[0]:
                return False
            binding, _, rpc = transport
            binding.require_current()
        elif supplied_rpc is None or params.get('reference_kind') == 'network_path':
            binding, rpc = _profile_rpc(supplied_rpc)
        expected = mounted_for(params, rpc)
        if picker_match is None and not xbmcgui.Dialog().yesno(
                '从头播放当前文件？', '旧进度会保留，本次不续播。'):
            return
        window.setProperty('bobbi.portable_selection', request)
        progress.create('准备从头播放 · ' + source_label, _cancel_hint())
        selection_attempted = True
        selection = _reserve_mounted(request, source_id, object_id, rpc,
                                     adapter=playback_adapter, snapshot=control_snapshot)
        body = dict(request_scope(expected), object_id=object_id, request_id=request, intent='play_from_start')
        if picker_match is not None:
            # The picker identified an exact edition. A replacement at the same
            # path requires a new selection, even when starting from zero.
            body.update(intent='play', picker_match=picker_match)
        ticket = _wait_result(prefix + 'prepare', body, 28, progress, current, rpc)['ticket']
        if ticket != request or not current() or not _owner_current(selection, rpc):
            raise ValueError('CATALOG_SELECTION_CANCELLED')
        selected = _wait_result(prefix + 'claim', dict(ticket=ticket), 28, progress, current, rpc)
        if (selected['source_id'] != source_id or selected['object_id'] != object_id
                or not current() or not _owner_current(selection, rpc)):
            raise ValueError('CATALOG_SELECTION_CANCELLED')
        store = registry((lambda _: str(binding.root())) if binding is not None else xbmcvfs.translatePath)
        source = store.get(source_id)
        if params.get('reference_kind') == 'network_path':
            source, revision = store.source_snapshot(source_id)
            if revision != expected['generation']:
                raise ValueError('CATALOG_AUTHORITY_CHANGED')
        def same_source():
            return (store.source_snapshot(source_id) == (source, revision) if params.get('reference_kind') == 'network_path'
                    else store.get(source_id) == source)
        url = joined_path(source, selected['relative'])
        def ready():
            if not current() or not _owner_current(selection, rpc) or not same_source():
                return False
            valid = _wait_result(prefix + 'verify', dict(request_scope(expected), object_id=object_id,
                request_id=request), 8, progress, current, rpc)
            return (valid.get('valid') is True and current() and _owner_current(selection, rpc)
                    and same_source() and current() and not progress.iscanceled())
        handoff = standard_handoff(selected['identity'], handle, ready=ready)
        result = handoff.submit(selected['identity'], dict(url=url, title=selected['title'], _mounted_path=True))
        if not result['opened']:
            raise ValueError('CATALOG_SELECTION_CANCELLED')
        return True
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
        if handle >= 0 and (handoff is None or handoff.state in ('selected', 'cancelled')):
            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
        failure = str(error)
    finally:
        progress.close()
        if selection_attempted and (handoff is None or handoff.state in ('selected', 'cancelled')):
            for cancel in (
                lambda: rpc(prefix + 'cancel_play', dict(source_id=source_id, request_id=request), timeout=2),
                lambda: _cancel_owner(request, rpc)):
                try:
                    cancel()
                except (ValueError, OSError, RuntimeError, KeyError, TypeError):
                    pass
        if store is not None:
            store.close()
    if failure is not None and failure != 'CATALOG_SELECTION_CANCELLED':
        xbmcgui.Dialog().ok('从头播放 · ' + source_label, MOUNTED_MESSAGES.get(failure, '未收到播放确认，请检查播放器状态。'))
