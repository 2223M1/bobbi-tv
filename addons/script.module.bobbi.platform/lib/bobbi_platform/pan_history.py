"""Host-only revalidation of a trusted history record, never a UI FileRef."""
import re
from threading import Event
from uuid import uuid4

from bobbi_core.file_ref import from_selected, same_file, validate
from .pan_accounts import PanError, scope, scope_key
from .pan_providers import descriptor

PAGE_BUDGET = 8
SCAN_PAGE_SIZE = 20
REQUEST_BUDGET = 20
STEP_SECONDS = 24
MAX_TOTAL_PAGES = 64
_HINT_STALE_ERRORS = frozenset(('PAN_PAGE_EXPIRED', 'PAN_REPLY_INVALID', 'PAN_INCOMPLETE_PAGE', 'PAN_PAGE_INVALID'))


def _receipt_binding(expected, ref):
    fp = ref['fingerprint']
    return (scope_key(expected), ref['id'], ref['parent'], ref['size'],
            (fp['kind'], fp['value']) if fp is not None else None)


def _valid_hint(provider, hint):
    if type(hint) is not dict:
        return None
    page = hint.get('page')
    size = hint.get('size', SCAN_PAGE_SIZE)
    cursor = hint.get('cursor')
    if type(page) is not int or not 2 <= page <= 10000 or type(size) is not int or not 1 <= size <= 20:
        return None
    pagination = descriptor(provider).pagination
    if pagination == 'cursor':
        if type(cursor) is not str or not 0 < len(cursor) <= 2048:
            return None
        return page, cursor, size
    if cursor not in (None, ''):
        return None
    return page, None, size


def _clear_scan_transient(operation):
    dirs_115 = getattr(operation, '_115_directories', None)
    if isinstance(dirs_115, dict):
        dirs_115.clear()
    for attr in ('_server_pages', '_single_dir_window'):
        transient = getattr(operation, attr, None)
        if isinstance(transient, dict):
            transient.clear()
        elif transient is not None:
            setattr(operation, attr, None)


def history_summary(service, expected, offset=0, limit=5, history=None, catalog=None):
    """Read-only phone projection of current-account unfinished file history.

    The profile-bound adapter is injected by plugin composition, never IPC.
    Reading never reserves a session, resolves a file or refreshes credentials.
    """
    expected = scope(expected, authenticated=True)
    if (type(offset) is not int or not 0 <= offset <= 500
            or type(limit) is not int or not 1 <= limit <= 5):
        raise ValueError('CATALOG_PAGE_INVALID')
    service.accounts.require_current(expected)
    if history is None:
        raise OSError('FILE_HISTORY_UNAVAILABLE')
    rows = [row for row in history.rows()
            if (row['file_ref']['provider'], row['file_ref']['account_id']) ==
               (expected['provider'], expected['account_id'])]
    descriptions = {}
    selected = rows[offset:offset + limit]
    if catalog is not None and selected:
        from types import SimpleNamespace
        from .catalog_navigation import history_links
        try:
            descriptions = {row['entity_id']: row for row in history_links(catalog, service,
                [row['id'] for row in selected], history=SimpleNamespace(rows=lambda: selected))['items']}
        except (ValueError, OSError, RuntimeError):
            pass  # Optional local index cannot prevent original-file history.
    def publish():
        if service.closed:
            raise PanError('PAN_SERVICE_CLOSED')
        items = [dict(id=row['id'], name=row['file_ref']['name'][:240],
            position=row['position'], duration=row['duration'], updated_at=row['updated_at'],
            completion_reason=row['completion_reason']) for row in selected]
        from bobbi_core.server_ref import resumable, verified_resume_record
        for item, row in zip(items, selected):
            if not resumable(row['file_ref']) and not verified_resume_record(row):
                item['start_only'] = True
        for item in items:
            card = descriptions.get(item['id'])
            if card:
                from bobbi_core.catalog_display import file_description
                item.update(work_title=card['work_title'], version_label=card['version_label'],
                    description=file_description(card),
                    navigation=dict(view='files', parent_entity_id=card['parent_entity_id']))
        return dict(items=items, next_offset=offset + limit if len(rows) > offset + limit else None)
    return service.accounts.run_if_current(expected, publish)


def prepare_history_play(service, record, request_id, start_only=False, *,
                         continuation=None, locator=None, resumable=False):
    if type(start_only) is not bool or type(resumable) is not bool:
        raise PanError('PAN_SELECTION_INVALID')
    ref = validate(record['file_ref'])
    from bobbi_core.server_ref import resumable as ref_resumable, verified_resume_record
    if not ref_resumable(ref) and not start_only and not verified_resume_record(record):
        raise PanError('PAN_SERVER_RESUME_UNAVAILABLE')
    current = service.accounts.snapshot(ref['provider'])
    if current.get('authenticated') is not True:
        raise PanError('PAN_LOGIN_REQUIRED')
    expected = scope(current, authenticated=True)
    hint = locator if locator is not None else record.get('locator')
    return prepare_file_play(service, ref, expected, request_id,
                             continuation=continuation, locator=hint, resumable=resumable)


def prepare_file_play(service, ref, expected, request_id, publish=None, *,
                      continuation=None, locator=None, resumable=False):
    """Host-trusted reference, explicit account generation, shared admission.

    Callers load references from their authority. No UI-supplied selected/ref
    enters here. Any locator/hint accelerates lookup only; final playback still
    passes fresh verification and existing directory admission (prepare_play).
    """
    if type(request_id) is not str or not re.fullmatch('[0-9a-f]{32}', request_id) or type(resumable) is not bool:
        raise PanError('PAN_SELECTION_INVALID')
    if continuation is not None and (type(continuation) is not str or not re.fullmatch('[0-9a-f]{32}', continuation)):
        raise PanError('PAN_PAGE_EXPIRED')
    ref = validate(ref)
    expected = scope(expected, authenticated=True)
    service.accounts.require_current(expected)
    if (expected['provider'], expected['account_id']) != (ref['provider'], ref['account_id']):
        raise PanError('PAN_ACCOUNT_CHANGED')
    binding = _receipt_binding(expected, ref)
    pagination = descriptor(expected['provider']).pagination

    def folder_revision():
        return service.directory_revision(expected, ref['parent'])

    def live():
        with service.lock:
            if (service.closed or request_id in service.cancelled_streams
                    or request_id in service.cancelled_relocations):
                raise PanError('PAN_SELECTION_CANCELLED')
        service.accounts.require_current(expected)

    live()
    if publish is None:
        with service.lock:
            service._prune()
            prior = service.history_play_receipts.get(request_id)
            if prior is not None:
                if prior[1] != binding:
                    raise PanError('PAN_SELECTION_INVALID')
                live()
                return dict(prior[2])

    start_page, start_cursor, scan_size = 1, None, SCAN_PAGE_SIZE
    prior_pages, prior_items = 0, 0
    seen_cursors = set()
    expected_total = [None]
    observed_total = [None]
    dir_revision = None
    state_created_at = service.clock()
    step_op_id = request_id
    step_max_pages = PAGE_BUDGET

    if continuation is not None:
        with service.lock:
            service._prune()
            state = service.relocation_states.get(continuation)
            if state is None:
                raise PanError('PAN_PAGE_EXPIRED')
            if state['scope_key'] != scope_key(expected) or state['expected'] != expected:
                raise PanError('PAN_ACCOUNT_CHANGED')
            service.relocation_states.pop(continuation, None)
            if (state['cancelled_event'].is_set() or request_id in service.cancelled_streams
                    or request_id in service.cancelled_relocations):
                raise PanError('PAN_SELECTION_CANCELLED')
            if (state['request_id'] != request_id or state['ref_id'] != ref['id']
                    or state['parent'] != ref['parent']
                    or state['directory_revision'] != folder_revision()):
                raise PanError('PAN_PAGE_EXPIRED')
            if state['pages_scanned'] >= MAX_TOTAL_PAGES:
                raise PanError('PAN_BUDGET_EXHAUSTED')
            start_page = state['next_page']
            start_cursor = state['next_cursor']
            scan_size = state['page_size']
            prior_pages = state['pages_scanned']
            prior_items = state['items_scanned']
            seen_cursors = set(state['seen_cursors'])
            expected_total[0] = state['declared_total']
            dir_revision = state['directory_revision']
            state_created_at = state['created_at']
        step_max_pages = min(PAGE_BUDGET, MAX_TOTAL_PAGES - prior_pages)
        step_op_id = uuid4().hex

    # Shared finite budget across every upstream page, local continuation,
    # authentication check and retry. No filename matching / whole-drive scan.
    with service.scan_operation(expected, step_op_id, max_pages=step_max_pages,
                                max_items=step_max_pages * SCAN_PAGE_SIZE,
                                max_requests=REQUEST_BUDGET, seconds=STEP_SECONDS, kind='scan') as operation:
        operation.owner_request_id = request_id
        operation.frontier_managed = True

        def _verify_page(_v_parent, raw_items, *, page, size, total=None, has_more=False, from_adapter=False):
            ids = {row.get('file_id') for row in raw_items}
            if len(ids) != len(raw_items):
                raise PanError('PAN_REPLY_INVALID')
            observed_total[0] = total
            if expected_total[0] is not None and total is not None and total != expected_total[0]:
                raise PanError('PAN_PAGE_EXPIRED')

        operation.frontier_verifier = _verify_page

        def _admit(selected, page_meta=None):
            live()
            operation.check()
            prepare = lambda: service.prepare_play(expected, selected, request_id=request_id)
            result = publish(prepare) if publish is not None else prepare()
            if page_meta is not None:
                service.record_location_hint(expected, ref['id'], ref['parent'],
                                             page_meta[0], page_meta[1], page_meta[2])
            if publish is None:
                with service.lock:
                    service.history_play_receipts[request_id] = (service.clock(), binding, dict(result))
                    service.history_play_receipts.move_to_end(request_id)
                    while len(service.history_play_receipts) > 128:
                        service.history_play_receipts.popitem(last=False)
            return result

        def _match(items):
            for selected in items:
                if selected.get('directory') is not False:
                    continue
                current = from_selected(expected, selected, ref['parent'])
                if current['id'] != ref['id']:
                    continue
                if not same_file(ref, current):
                    raise PanError('PAN_FILE_CHANGED')
                return selected
            return None

        def _fetch_page(page_num, page_cursor, page_size, *, refresh_flag):
            local_cont = None
            last_result = None
            count = 0
            for _ in range(64):  # Local IPC subdivisions are bounded separately.
                live()
                operation.check()
                observed_total[0] = None
                try:
                    result = service.list_files(expected, ref['parent'], page_num, cursor=page_cursor,
                        refresh=refresh_flag and local_cont is None, continuation=local_cont,
                        operation=operation, size=page_size)
                finally:
                    _clear_scan_transient(operation)
                live()
                matched = _match(result['items'])
                if matched is not None:
                    return 'found', matched, result
                count += len(result['items'])
                last_result = result
                local_cont = result.get('continuation')
                if not local_cont:
                    return 'miss', count, last_result
            raise PanError('PAN_BUDGET_EXHAUSTED')

        # 1. Prefer verified provider stable-ID lookup when available.
        if continuation is None:
            live()
            operation.check()
            located = service.locate_file(expected, ref, operation=operation)
            live()
            if located is not None:
                return _admit(located)

        # 2. Try validated page/cursor hint on round 1 before walking from page 1.
        refreshed_folder = continuation is not None
        checked_pages = {}
        scanned_items_total = 0

        if continuation is None:
            raw_hint = locator if locator is not None else service.get_location_hint(expected, ref['id'], ref['parent'])
            parsed_hint = _valid_hint(expected['provider'], raw_hint)
            if parsed_hint is not None:
                hint_page, hint_cursor, hint_size = parsed_hint
                try:
                    status, payload, last_result = _fetch_page(hint_page, hint_cursor, hint_size, refresh_flag=True)
                except PanError as error:
                    if str(error) not in _HINT_STALE_ERRORS:
                        raise
                    service.clear_location_hint(expected, ref['id'], ref['parent'])
                    expected_total[0] = None
                    observed_total[0] = None
                else:
                    if status == 'found':
                        return _admit(payload, (hint_page, hint_cursor, hint_size))
                    service.clear_location_hint(expected, ref['id'], ref['parent'])
                    scanned_items_total += payload
                    if pagination == 'page':
                        refreshed_folder = True
                        with service.lock:
                            dir_revision = folder_revision()
                        if observed_total[0] is not None:
                            expected_total[0] = observed_total[0]
                        checked_pages[(hint_page, hint_size)] = last_result
                        # Check +/-1 neighboring pages for small insertions/deletions.
                        neighbors = []
                        if last_result.get('has_more'):
                            neighbors.append(hint_page + 1)
                        if hint_page > 1:
                            neighbors.append(hint_page - 1)
                        for n_page in neighbors:
                            if operation.pages >= operation.max_pages:
                                break
                            try:
                                n_status, n_payload, n_result = _fetch_page(n_page, None, hint_size, refresh_flag=False)
                            except PanError as error:
                                if str(error) not in _HINT_STALE_ERRORS:
                                    raise
                                expected_total[0] = None
                                observed_total[0] = None
                                refreshed_folder = False
                                checked_pages.clear()
                                break
                            if n_status == 'found':
                                return _admit(n_payload, (n_page, None, hint_size))
                            scanned_items_total += n_payload
                            checked_pages[(n_page, hint_size)] = n_result
                    else:
                        # Cursor hint missed; restart sequential walk cleanly from page 1.
                        expected_total[0] = None
                        observed_total[0] = None
                        refreshed_folder = False

        # 3. Bounded sequential walk (fresh on page 1, or resuming verified continuation).
        page, cursor = start_page, start_cursor
        while True:
            live()
            operation.check()
            if (pagination == 'page' and (page, scan_size) in checked_pages
                    and dir_revision is not None):
                with service.lock:
                    same_rev = folder_revision() == dir_revision
                if same_rev:
                    cached_result = checked_pages[(page, scan_size)]
                    if not cached_result.get('has_more'):
                        raise PanError('PAN_FILE_CHANGED')
                    page += 1
                    continue
            if operation.pages >= operation.max_pages:
                break
            do_refresh = continuation is None and page == 1 and not refreshed_folder
            status, payload, last_result = _fetch_page(page, cursor, scan_size, refresh_flag=do_refresh)
            if do_refresh:
                refreshed_folder = True
                with service.lock:
                    dir_revision = folder_revision()
            if observed_total[0] is not None:
                if expected_total[0] is None:
                    expected_total[0] = observed_total[0]
                elif observed_total[0] != expected_total[0]:
                    raise PanError('PAN_PAGE_EXPIRED')
            if status == 'found':
                return _admit(payload, (page, cursor, scan_size))
            scanned_items_total += payload
            if not last_result.get('has_more'):
                raise PanError('PAN_FILE_CHANGED')
            next_page = page + 1
            next_cursor = last_result.get('next_cursor') if pagination == 'cursor' else None
            if pagination == 'cursor':
                if (type(next_cursor) is not str or not 0 < len(next_cursor) <= 2048
                        or next_cursor in seen_cursors):
                    raise PanError('PAN_PAGE_EXPIRED')
                seen_cursors.add(next_cursor)
            page, cursor = next_page, next_cursor
            if operation.pages >= operation.max_pages:
                break

        # 4. Bounded step finished with more pages remaining: save resumable checkpoint.
        live()
        operation.check()
        total_pages_scanned = prior_pages + operation.pages
        total_items_scanned = prior_items + scanned_items_total
        if total_pages_scanned >= MAX_TOTAL_PAGES:
            raise PanError('PAN_BUDGET_EXHAUSTED')
        with service.lock:
            if service.closed or request_id in service.cancelled_streams or request_id in service.cancelled_relocations:
                raise PanError('PAN_SELECTION_CANCELLED')
            if dir_revision is not None and folder_revision() != dir_revision:
                raise PanError('PAN_PAGE_EXPIRED')
            rev = dir_revision if dir_revision is not None else folder_revision()
            token = uuid4().hex
            state = dict(
                token=token,
                expected=dict(expected),
                scope_key=scope_key(expected),
                request_id=request_id,
                ref_id=ref['id'],
                parent=ref['parent'],
                directory_revision=rev,
                page_size=scan_size,
                next_page=page,
                next_cursor=cursor,
                pages_scanned=total_pages_scanned,
                items_scanned=total_items_scanned,
                seen_cursors=set(seen_cursors),
                declared_total=expected_total[0],
                created_at=state_created_at,
                updated_at=service.clock(),
                cancelled_event=Event(),
            )
            def _store_state():
                service.relocation_states[token] = state
                service.relocation_states.move_to_end(token)
                while len(service.relocation_states) > 64:
                    _, evicted = service.relocation_states.popitem(last=False)
                    evicted['cancelled_event'].set()
            service.accounts.run_if_current(expected, _store_state)
        if resumable:
            return dict(
                status='incomplete',
                continuation=token,
                pages_scanned=total_pages_scanned,
                items_scanned=total_items_scanned,
                next_page=page,
                can_continue=True,
            )
        exhausted = PanError('PAN_BUDGET_EXHAUSTED')
        exhausted.continuation = token
        exhausted.pages_scanned = total_pages_scanned
        raise exhausted
