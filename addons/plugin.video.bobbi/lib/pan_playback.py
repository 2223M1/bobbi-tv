"""Resolve the selected personal file once through the captured stock Kodi session."""
from threading import Event, Thread
import re
import time

from bobbi_core.server_ref import PROVIDERS as SERVER_PROVIDERS
from bobbi_platform.pan_accounts import PanError, scope
from bobbi_platform.pan_stream import body as stream_body


_CAPTURE_PLAYBACK = object()


def _entry_transport(transport=_CAPTURE_PLAYBACK):
    if transport is _CAPTURE_PLAYBACK:
        from bobbi_platform.playback_client import capture_transport
        transport = capture_transport()
    if not isinstance(transport, tuple) or len(transport) != 3 or transport[0] is None or not callable(transport[2]):
        raise ValueError('PLAYBACK_BINDING_UNAVAILABLE')
    transport[0].require_current()
    return transport


def _select(request, account, call, *, after_login=None):
    body = dict(operation='select', request_id=request, account=account)
    if after_login is not None:
        body['after_login'] = after_login
    selected = call('standard_playback', body, timeout=2)
    if not isinstance(selected, dict) or selected.get('request_id') != request:
        raise PanError('PAN_SELECTION_CANCELLED')


def _owner_current(request, call):
    status = call('standard_playback', dict(operation='current', request_id=request), timeout=2)
    return isinstance(status, dict) and status.get('current') is True


def _cancel(call, request, *operations):
    # Each operation is scoped to our request. No global player or playlist changes.
    for action, body in (*operations, ('standard_playback', dict(operation='cancel', request_id=request))):
        try:
            call(action, body, timeout=2)
        except (OSError, ValueError, RuntimeError):
            pass


def _history_record(identifier, binding):
    from lib.db.file_history import FileHistory
    from lib.db.pickle_db import PickleDatabase
    binding.require_current()
    history = FileHistory(PickleDatabase(binding.root('plugin.video.bobbi')))
    result = history.get(identifier)
    binding.require_current()
    return result


def _server_offset(saved, history, stamp):
    """Only the claimed writer may consume the previous observation it reserved."""
    if (not saved or saved.get('resume_stamp') != stamp or not stamp
            or any(saved.get(k) != history[k] for k in ('generation', 'session_id'))
            or saved.get('id') != history['file_ref']['id']
            or saved.get('sequence') != 0 or saved.get('completion_reason') == 'NATURAL_EOF'):
        return 0
    return saved['position'] if 0 < saved['position'] < (saved['duration'] or 864001) else 0


def _drive_offset(history, binding, *, optional=False):
    """Resume only the original observation under the freshly claimed history writer."""
    if optional and (not history or history['generation'] == 1):
        # FileHistory.begin starts at one only when there was no previous row.
        return 0
    if history:
        try:
            saved = _history_record(history['file_ref']['id'], binding)
        except (ValueError, OSError, RuntimeError):
            binding.require_current()
            if not optional:
                raise
            return 0
        if saved and (saved.get('sequence') != 0 or saved.get('generation') != history['generation']
                      or saved.get('session_id') != history['session_id']):
            raise PanError('CATALOG_SELECTION_CANCELLED')
        if saved and saved.get('file_ref') == history['file_ref']:
            if saved.get('completion_reason') == 'NATURAL_EOF':
                return 0
            if 0 < saved['position'] < (saved['duration'] or 864001):
                return saved['position']
    if optional:
        return 0
    raise PanError('PAN_FILE_CHANGED')


def _choose_position(seconds):
    import xbmcgui
    return xbmcgui.Dialog().select(_msg(None, '打开原文件', 'Open Original File'), [
        _msg(None, '从 %d:%02d 继续播放', 'Resume from %d:%02d') % divmod(int(seconds), 60),
        _msg(None, '从头播放', 'Play from Start')])


def play(params, reservation=None, *, transport=_CAPTURE_PLAYBACK):
    import xbmc
    import xbmcgui
    from lib.stock_player import JacktookPLayer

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
            return xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
    elif type(ticket) is not str or not re.fullmatch('[0-9a-f]{32}', ticket):
        return
    expected = player = failure = fallback = None
    call = None
    cancelled, monitor = Event(), xbmc.Monitor()
    progress = xbmcgui.DialogProgress()
    try:
        binding, _, call = _entry_transport(transport)
        if reservation is not None:
            expected = reservation['account']
        if vfs:
            # Yatse and Kodi may retain a directory while browsing. Mint the
            # single-use ticket on selection, never for every visible file.
            ticket = call('pan_directory', dict(play=params['entry']))['ticket']
            if type(ticket) is not str or not re.fullmatch('[0-9a-f]{32}', ticket):
                raise PanError('PAN_REPLY_INVALID')
        try:
            claimed = call('pan_claim_play', {'ticket': ticket})
        except OSError:
            if vfs:  # The Host may already have selected this fresh directory ticket.
                _cancel(call, ticket)
            raise
        account = scope(claimed['account'], authenticated=True)
        if expected is not None and account != expected:
            raise PanError('PAN_ACCOUNT_CHANGED')
        expected = account
        selected = claimed['selected']
        selected_body = stream_body(expected['provider'], selected, ticket)
        if claimed['request_id'] != ticket:
            raise PanError('PAN_SELECTION_INVALID')
        from bobbi_core.file_ref import from_selected, locator, same_file
        file_ref = claimed.get('file_ref')
        if file_ref is not None and from_selected(expected, selected, file_ref['parent']) != file_ref:
            raise PanError('PAN_FILE_CHANGED')
        stable_locator = locator(file_ref) if file_ref is not None else selected_body['locator']
        if reservation is not None:
            if reservation.get('after_login') is not None and reservation['file_ref'] != file_ref:
                raise PanError('PAN_FILE_CHANGED')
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
        position = reservation['position'] if reservation is not None else None
        history = data.get('_file_history')
        personal_115 = expected['provider'] == '115'
        # During verification the previous session may commit a seek or EOF.
        # Its early position expresses intent only, never the final offset.
        if (vfs and params.get('resume') == 'true') or (personal_115 and position):
            position = _drive_offset(history, binding)
            if vfs and not position:  # A stale, explicit Resume command cannot become Play from Start.
                raise PanError('PAN_FILE_CHANGED')
        if reservation is None:
            if vfs and personal_115 and claimed.get('owner_selected') is True:
                if not _owner_current(ticket, call):
                    return
            else:
                _select(ticket, expected, call)
        if personal_115 and position is None:
            position = _drive_offset(history, binding, optional=True)
            if position and not (reservation or {}).get('from_history'):
                choice = _choose_position(position)
                binding.require_current()
                if choice not in (0, 1) or monitor.abortRequested() or not _owner_current(ticket, call):
                    return
                position = _drive_offset(history, binding) if choice == 0 else 0
        if file_ref is not None:
            from bobbi_core.server_ref import resumable
            if not resumable(file_ref):
                position = 0
        if position is not None:
            data['_file_resume_position'] = position
            if position == 0:
                data['_bobbi_start_over'] = True  # Override any Kodi bookmark for this path.
        progress.create('正在打开原文件', _cancel_hint())
        def current():
            binding.require_current()
            return not monitor.abortRequested()
        reply = _wait_result('pan_open_stream', dict(expected=expected, selected=selected, request_id=ticket),
                             28, progress, current, call)
        if (reply.get('state') != 'ready' or reply.get('request_id') != ticket or reply.get('account') != expected
                or reply.get('guid') != selected_body['guid'] or reply.get('media') != selected_body['media']
                or reply.get('bytes') != selected['size'] or type(reply.get('url')) is not str
                or not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}/stream/[0-9a-f]{32}/video\.[a-z0-9]+', reply['url'])):
            raise PanError('PAN_REPLY_INVALID')
        data['url'] = reply['url']
        progress.close()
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
            offset = _server_offset(saved, history, stamp)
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
        # The stock player rechecks this reservation before register and handoff.
        player = JacktookPLayer(cancel_event=cancelled, prepared_session=None, host_call=call)
        player.run(data)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        if str(error) == 'CATALOG_SELECTION_CANCELLED':
            return
        if str(error) == 'CATALOG_SINGLE_CHANGED' and reservation is not None and reservation.get('versions'):
            fallback = reservation['versions']
        else:
            from bobbi_platform.pan_ui import _failure
            failure = _failure(error)
    finally:
        progress.close()
        unknown = getattr(player, '_startup_failure_category', '') == 'submission_unknown'
        unanswered = not unknown and not (player and player._resolution_answered)
        if vfs and unanswered:
            try:
                xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
            except RuntimeError:
                pass  # Kodi already closed this resolver.
        if expected is not None and call is not None and unanswered:
            cancelled.set()
            _cancel(call, ticket, ('pan_close_stream', dict(expected=expected, request_id=ticket)))
    # A modal dialog can remain open indefinitely. Retire this selection before
    # waiting for acknowledgement; never leave its stream/owner pending behind it.
    if unknown:
        return False  # The resident may still observe the original handoff.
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
    """One bounded IO wait for history, cloud files and mounted selections."""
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


def _prepare_and_play(transport, action, body, title, reservation):
    """Reserve once before remote verification, then pass the same request to playback."""
    request, account = body['request_id'], reservation['account']
    binding, _, call = transport
    handed = False
    try:
        _select(request, account, call, after_login=reservation.get('after_login'))
        if not _prepare_ticket(action, body, request, title, call, binding):
            return False
        handed = True
        return play(dict(ticket=request), reservation=reservation, transport=transport)
    finally:
        if not handed:
            _cancel(call, request,
                    ('pan_cancel_operation', dict(expected=account, operation_id=request)),
                    ('pan_close_stream', dict(expected=account, request_id=request)))


def resume(params):
    """Reserve user intent before remote verification; routes carry only an ID."""
    import xbmcgui
    from uuid import uuid4
    from bobbi_platform.pan_ui import _failure

    identifier = params.get('history_id')
    if type(identifier) is not str or not re.fullmatch('[0-9a-f]{64}', identifier):
        return
    transport = None
    try:
        transport = _entry_transport()
        binding, _, call = transport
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
        row = matches[0]
        expected = scope(row['account'], ref['provider'])
        body = dict(history_id=identifier, request_id=uuid4().hex)
        after_login = None
        if not expected['authenticated']:
            if ref.get('id') != identifier:
                raise PanError('PAN_FILE_CHANGED')
            if (ref['provider'] in SERVER_PROVIDERS
                    or not {'qr_login', 'personal_play'} <= set(row.get('capabilities', ()))):
                raise PanError('PAN_LOGIN_REQUIRED')
            from bobbi_platform.playback_login import login_for_file
            result = login_for_file(binding, call, xbmcgui.Dialog(), body['request_id'], expected,
                original=ref['account_id'], current=lambda: _history_record(identifier, binding) == record)
            if not result:
                return False
            expected, after_login = result
        if expected['account_id'] != ref['account_id']:
            raise PanError('PAN_ACCOUNT_CHANGED')
        if start_only:
            body['start_only'] = True
        # A previously saved Continue Watching URL can outlive completion.
        # Only actual EOF counts: a manual stop near the credits still resumes.
        restart = params.get('start_over') == 'true' or record.get('completion_reason') == 'NATURAL_EOF'
        position = 0 if restart else record['position']
        if ref['provider'] == '115' and not position and params.get('start_over') != 'true':
            position = None  # The last stop may still be queued behind a zero first sample.
        reservation = dict(account=expected, file_ref=ref, after_login=after_login,
                           position=position, from_history=True, restart=restart)
        return _prepare_and_play(transport, 'pan_prepare_history_play', body,
                                 '从头播放' if start_only else '继续观看原文件', reservation)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        if str(error) in ('PROFILE_CHANGED', 'PAN_SELECTION_CANCELLED'):
            return False
        label = ('本地记录暂不可用，请从“我的文件”重新选择。'
                 if str(error).startswith('FILE_HISTORY_') else _failure(error))
        xbmcgui.Dialog().ok('未恢复原文件', label)
        if transport is not None and str(error) not in ('PAN_ACCOUNT_CHANGED', 'PAN_LOGIN_REQUIRED', 'PROFILE_CHANGED',
                              'CATALOG_SELECTION_CANCELLED', 'PAN_SERVER_RESUME_UNAVAILABLE'):
            _offer_history_versions(identifier, transport[2], transport[0].require_current)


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
        transport = _entry_transport()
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
            transport=transport)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        xbmcgui.Dialog().ok('未打开片库文件', _failure(error))


def indexed(params, *, single=None, versions=None, transport=_CAPTURE_PLAYBACK, request_sink=None):
    """Reserve explicit user intent before IO; the index itself grants no playback right."""
    if params.get('source'):
        if single is None:
            return mounted(params, transport=transport, request_sink=request_sink)
        if (not isinstance(single, dict) or set(single) != {'picker_match'}
                or not isinstance(single.get('picker_match'), dict)):
            return False
        return mounted(params, handle=-1, transport=transport, picker_match=single['picker_match'],
                       request_sink=request_sink)
    import xbmcgui
    from uuid import uuid4
    from lib.utils.views.personal_catalog import account_for
    from bobbi_platform.pan_ui import _failure
    identifier = params.get('object_id')
    if type(identifier) is not str or not re.fullmatch('[0-9a-f]{64}', identifier):
        return
    request = uuid4().hex
    if isinstance(request_sink, dict):
        request_sink['request_id'] = request
    fallback = None
    try:
        transport = _entry_transport(transport)
        binding, _, call = transport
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
            choice = _choose_position(previous['position'])
            if choice not in (0, 1):
                return
            if choice == 0:
                position, history_ref = previous['position'], previous['file_ref']
        elif expected['provider'] == '115':
            position = None  # No explicit start-over decision. Check the claimed writer.
        body = dict(expected=expected, object_id=identifier, request_id=request, intent='play')
        if single is not None:
            body['single'] = single
        reservation = dict(account=expected, object_id=identifier, file_ref=history_ref,
                           position=position, versions=versions)
        return _prepare_and_play(transport, 'catalog_prepare_play', body, '正在查找原文件', reservation)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        labels = {'CATALOG_RECHECK_INCOMPLETE': '尚未找到原文件，请到「我的文件」自行选择。',
                  'CATALOG_SOURCE_UNAVAILABLE': '索引来源暂不可用，原文件与观看记录仍保留。',
                  'PAN_ACCOUNT_CHANGED': '账号已变化，请返回片库重新选择。',
                  'CATALOG_SINGLE_CHANGED': '片库文件或作品关联已变化，请重新搜索后再选择。'}
        if str(error) == 'CATALOG_SINGLE_CHANGED' and versions is not None:
            fallback = versions
        else:
            xbmcgui.Dialog().ok('未打开片库文件', labels.get(str(error), _failure(error)))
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


def mounted(params, handle=None, rpc=None, *, transport=_CAPTURE_PLAYBACK, picker_match=None, request_sink=None):
    import sys
    from uuid import uuid4
    from lib.utils.views.personal_catalog import mounted_for, _profile_rpc
    handle = int(sys.argv[1]) if handle is None else handle
    source_id, object_id = params.get('source', ''), params.get('object_id', '')
    import xbmc
    import xbmcgui
    import xbmcplugin
    from bobbi_core.library_contract import public_vfs_path
    from bobbi_platform.library_ui import registry
    from bobbi_platform.libraries import joined_path
    from bobbi_platform.kodi import standard_handoff
    from bobbi_platform.owned_playback import library_source_scope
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
        if transport is not _CAPTURE_PLAYBACK:
            binding, _, rpc = _entry_transport(transport)
        elif picker_match is not None:
            return False  # A stale picker cannot rediscover a different Host.
        else:
            binding, rpc = _profile_rpc(rpc)
        expected = mounted_for(params, rpc)
        if picker_match is None and not xbmcgui.Dialog().yesno(
                '从头播放当前文件？', '旧进度会保留，本次不续播。'):
            return
        window.setProperty('bobbi.portable_selection', request)
        progress.create('准备从头播放 · ' + source_label, _cancel_hint())
        # A mounted drive belongs to its own saved source. Switching an
        # unrelated cloud login must not cancel it or give access to it.
        binding.require_current()
        store = registry(lambda _: str(binding.root()))
        source, revision = store.source_snapshot(source_id)
        if params.get('reference_kind') == 'network_path' and revision != expected['generation']:
            raise ValueError('CATALOG_AUTHORITY_CHANGED')
        account = library_source_scope(source_id, revision)
        selection_attempted = True
        _select(request, account, rpc)
        body = dict(request_scope(expected), object_id=object_id, request_id=request, intent='play_from_start')
        if picker_match is not None:
            # The picker identified an exact edition. A replacement at the same
            # path requires a new selection, even when starting from zero.
            body.update(intent='play', picker_match=picker_match)
        ticket = _wait_result(prefix + 'prepare', body, 28, progress, current, rpc)['ticket']
        if ticket != request or not current() or not _owner_current(request, rpc):
            raise ValueError('CATALOG_SELECTION_CANCELLED')
        selected = _wait_result(prefix + 'claim', dict(ticket=ticket), 28, progress, current, rpc)
        if (selected['source_id'] != source_id or selected['object_id'] != object_id
                or not current() or not _owner_current(request, rpc)):
            raise ValueError('CATALOG_SELECTION_CANCELLED')
        def same_source():
            return store.source_snapshot(source_id) == (source, revision)
        url = joined_path(source, selected['relative'])
        def ready():
            if not current() or not _owner_current(request, rpc) or not same_source():
                return False
            valid = _wait_result(prefix + 'verify', dict(request_scope(expected), object_id=object_id,
                request_id=request), 8, progress, current, rpc)
            if not (valid.get('valid') is True and current() and same_source() and not progress.iscanceled()):
                return False
            # Only Kodi's VFS receives the authenticated path. The resident
            # correlates the first frame with the request and public path.
            observed = dict(request_id=request, _account=account, _mounted_path=True,
                            file_evidence='USER_CONFIRMED_FILE', url=public_vfs_path(url))
            reply = rpc('standard_playback', dict(
                operation='register', request_id=request, data=observed), timeout=2)
            return (isinstance(reply, dict) and reply.get('accepted') is True and current() and _owner_current(request, rpc)
                    and same_source() and current() and not progress.iscanceled())
        handoff = standard_handoff(selected['identity'], handle, ready=ready)
        result = handoff.submit(selected['identity'],
                                dict(url=url, title=selected['title'], _mounted_path=True, request_id=request))
        if not result['opened']:
            raise ValueError('CATALOG_SELECTION_CANCELLED')
        return True
    except (ValueError, OSError, RuntimeError, KeyError, TypeError) as error:
        if handle >= 0 and (handoff is None or handoff.state in ('selected', 'cancelled')):
            xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem(offscreen=True))
        failure = str(error)
    finally:
        progress.close()
        if selection_attempted and (handoff is None or handoff.state in ('selected', 'cancelled')):
            _cancel(rpc, request, (prefix + 'cancel_play', dict(source_id=source_id, request_id=request)))
        if store is not None:
            store.close()
    if failure is not None and failure != 'CATALOG_SELECTION_CANCELLED':
        xbmcgui.Dialog().ok('从头播放 · ' + source_label, MOUNTED_MESSAGES.get(failure, '未收到播放确认，请检查播放器状态。'))
