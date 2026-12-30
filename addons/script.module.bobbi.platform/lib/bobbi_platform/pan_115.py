"""Experimental personal 115 adapter using the existing QR/account owner.

Protocol evidence: ChenyangGao/p115client revision
856e4f8f09ce034534bd458f06d3dee4474a1698 client.py fs_files/fs_file/
download_url_app, clouddownload_task_del/_clouddownload_web_request,
tool/attr.py normalize_attr_web. Independent local ShareLib
0.81 ARM64 ListUserFiles/Get115FilePickCodeByFID/ResolveUserPlay corroborate
the directory -> file ID -> pick code -> chrome original-download sequence.
This is protocol attribution, not a verified MIT license claim; the adapted
wire codec's conflicting pinned license evidence remains unresolved.
No share fallback, transcoding, transfer, new worker or credential store.
"""
import hashlib
import json
import re

from . import pan_115_cipher as cipher
from .pan_accounts import PanError
from .pan_http import (Session, credentials, OFFLINE_115, PERSONAL115_DOWNLOAD as DOWNLOAD,
                       PERSONAL115_DOWNLOAD_USER_AGENT as USER_AGENT)
from .pan_tokens import decimal, identifier, listing, number, original_url, page_number, text

WEB = 'https://webapi.115.com'
CDN = ('115.com', '115cdn.com', '115cdn.net')


def _reply(value):
    if type(value) is not dict:
        raise PanError('PAN_REPLY_INVALID')
    if value.get('state') is not True:
        raise PanError('PAN_API_REJECTED')
    return value


def _integer(value):
    return number(int(decimal(value)))


def _offline_ok(value):
    return all(str(value.get(field, 0)) == '0'
               for field in ('errno', 'errNo', 'errcode', 'errCode', 'code', 'msg_code'))


def _sha(value):
    if type(value) is not str or not re.fullmatch('[a-fA-F0-9]{40}', value):
        raise PanError('PAN_REPLY_INVALID')
    return value.lower()


def _entry(row, parent):
    if type(row) is not dict:
        raise PanError('PAN_REPLY_INVALID')
    directory = 'fid' not in row
    fid = decimal(row.get('cid') if directory else row.get('fid'))
    actual_parent = decimal(row.get('pid') if directory else row.get('cid'))
    if fid == '0' or actual_parent != parent or directory and fid == parent:
        raise PanError('PAN_DIRECTORY_UNAVAILABLE')
    result = dict(file_id=fid, name=text(row.get('n') or row.get('fn') or row.get('file_name')),
                  size=0 if directory else _integer(row.get('s', row.get('fs'))), directory=directory)
    if not directory:
        result.update(sha1=_sha(row.get('sha') or row.get('sha1')), parent=parent)
    return result


class Client:
    def __init__(self, value, session=None):
        self.subject = credentials('115', value)[0]
        self.session = session if session is not None else Session('115', value)

    def __repr__(self):
        return '<115 personal drive: credentials hidden>'

    def list_files(self, parent='0', page=1, size=10):
        parent = decimal(parent)
        page_number(page, size)
        offset = (page - 1) * size
        value = _reply(self.session.request(WEB + '/files', query=dict(
            aid=1, cid=parent, offset=offset, limit=size, show_dir=1,
            count_folders=1, record_open_time=0, cur=1)))
        # The web API can silently return root for an invalid cid. A path is
        # authoritative even for an empty folder; row parent checks alone are
        # insufficient. Never index that fallback under the requested source.
        path = value.get('path')
        if (type(path) is not list or not path or len(path) > 256
                or any(type(row) is not dict for row in path)
                or decimal(path[-1].get('cid')) != parent):
            raise PanError('PAN_DIRECTORY_UNAVAILABLE')
        if _integer(value.get('offset')) != offset:
            raise PanError('PAN_REPLY_INVALID')
        total, rows = _integer(value.get('count')), value.get('data')
        if (type(rows) is not list or offset > total or len(rows) != min(size, total - offset)):
            raise PanError('PAN_REPLY_INVALID')
        result = listing(rows, total, page, size, lambda row: _entry(row, parent))
        operation = getattr(self.session, 'operation', None)
        if operation is not None and operation.kind == 'scan':
            # Clients are short-lived per page. Keep bounded pagination proof
            # on the existing scan operation, not a provider worker/cache.
            # A changing total or repeated file cannot close a full scan.
            progress = getattr(operation, '_115_directories', None)
            if progress is None:
                progress = operation._115_directories = {}
            previous = progress.get(parent)
            ids = {item['file_id'] for item in result['items']}
            if previous is not None:
                count, following, seen = previous
                if total != count or offset != following or seen.intersection(ids):
                    raise PanError('PAN_REPLY_INVALID')
                ids.update(seen)
            if len(progress) >= 1024 and parent not in progress or len(ids) > 12000:
                raise PanError('PAN_BUDGET_EXHAUSTED')
            progress[parent] = total, offset + len(rows), ids
        return result

    def _offline_page(self, page):
        if type(page) is not int or not 1 <= page <= 10000:
            raise PanError('PAN_PAGE_INVALID')
        data = _reply(self.session.request(OFFLINE_115, query={'ac': 'task_lists', 'page': page, 'page_size': 30}))
        # A successful task_lists response can carry real_state=false.
        # Use the advertised per-task actions, not a mutation receipt.
        verified = _offline_ok(data)
        rows = data.get('tasks')
        # The API's "total" is the account quota. "count" counts actual tasks.
        count = _integer(data.get('count'))
        if (type(rows) is not list or _integer(data.get('page')) != page
                or _integer(data.get('page_size')) != 30 or len(rows) > 30
                or len(rows) != min(30, max(0, count - (page - 1) * 30))):
            raise PanError('PAN_REPLY_INVALID')
        items = []
        for row in rows:
            if not isinstance(row, dict):
                raise PanError('PAN_REPLY_INVALID')
            name = row.get('name')
            if (type(name) is not str or not name.strip() or len(name) > 512
                    or re.search(r'://|magnet:|[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]', name, re.I)):
                name = ''
            # Remote filenames may contain literal Kodi formatting tags.
            name = name.strip().replace('[', '［').replace(']', '］')
            percent = row.get('display_percent', row.get('percentDone'))
            entry = dict(name=name, status=row.get('status') if type(row.get('status')) is int else None,
                         percent=int(percent) if type(percent) in (float, int) and 0 <= percent <= 100 else None)
            # This is the provider's destination directory. A task hash,
            # download URL or file ID cannot stand in for it.
            if entry['status'] == 2:
                try:
                    entry['destination'] = decimal(row.get('wp_path_id'))
                except PanError:
                    pass  # An unreported or invalid folder leaves task information available.
            identity = row.get('info_hash')
            if isinstance(identity, str) and re.fullmatch('[a-fA-F0-9]{40}', identity):
                entry['key'] = hashlib.sha256((self.subject + ':' + identity.lower()).encode()).hexdigest()
                # A BTIH can reappear after re-adding the same magnet. Require
                # the original task instance and the same targets on recheck.
                created = row.get('add_time')
                actions = row.get('available_actions')
                can_delete = (isinstance(actions, list) and 'delete' in actions if 'available_actions' in row
                              else data.get('real_state', True) in (True, '1'))
                if (verified and can_delete and name and entry['status'] is not None and type(created) in (int, str)
                        and re.fullmatch('[1-9][0-9]{0,18}', str(created))):
                    fields = ('add_time', 'name', 'status', 'size', 'wp_path_id',
                              'file_id', 'delete_file_id', 'del_path')
                    stamp = json.dumps([row.get(k) for k in fields], sort_keys=True)
                    entry['revision'] = hashlib.sha256(stamp.encode()).hexdigest()
            items.append(entry)
        return dict(items=items, count=count, has_more=page * 30 < count), rows

    def offline_tasks(self, page):
        return self._offline_page(page)[0]

    def magnet_tasks(self):
        """Host-only lookup. A partial page cannot establish a unique BTIH."""
        data = _reply(self.session.request(OFFLINE_115, query={'ac': 'task_lists', 'page': 1, 'page_size': 1000}))
        rows = data.get('tasks')
        if (not _offline_ok(data) or type(rows) is not list or len(rows) > 1000
                or _integer(data.get('page')) != 1 or _integer(data.get('page_size')) != 1000
                or len(rows) != _integer(data.get('count'))):
            raise PanError('PAN_REPLY_INVALID')
        result = []
        for row in rows:
            if type(row) is not dict:
                raise PanError('PAN_REPLY_INVALID')
            digest = row.get('info_hash')
            if not isinstance(digest, str) or not re.fullmatch('[a-fA-F0-9]{40}', digest):
                continue  # HTTP transfers have no torrent identity.
            # Keep even malformed/unfinished matches for duplicate detection.
            # Do not expose names, pick codes, URLs or deletion capabilities.
            item = dict(info_hash=digest.lower(), status=None)
            result.append(item)
            if type(row.get('status')) is not int:
                continue
            if row['status'] in (0, 1, 3):
                item.update(status=row['status'])
                progress = row.get('display_percent', row.get('percentDone'))
                if type(progress) in (int, float) and 0 <= progress <= 100:
                    item.update(progress_percent=progress)
            elif row['status'] == 2:
                try:
                    root, parent = decimal(row.get('file_id')), decimal(row.get('wp_path_id'))
                except PanError:
                    continue
                if root != parent and '0' not in (root, parent):
                    item.update(status=2, file_id=root, parent_id=parent)
        return result

    def delete_offline_task(self, page, key, revision, delete_files, operation):
        if type(delete_files) is not bool or not key or not revision:
            raise PanError('PAN_SELECTION_INVALID')
        result, rows = self._offline_page(page)
        matches = [(item, row) for item, row in zip(result['items'], rows) if item.get('key') == key]
        if len(matches) != 1 or matches[0][0].get('revision') != revision:
            raise PanError('PAN_FILE_CHANGED')
        # The write API accepts a hash, not an instance ID. Check the other
        # pages only on explicit confirmation, never on ordinary browsing.
        pages = (result['count'] + 29) // 30
        if pages > 32:
            raise PanError('PAN_BUDGET_EXHAUSTED')
        for number in range(1, pages + 1):
            if number != page:
                other = self.offline_tasks(number)
                if other['count'] != result['count'] or any(r.get('key') == key for r in other['items']):
                    raise PanError('PAN_FILE_CHANGED')
        if pages > 1:
            latest, _ = self._offline_page(page)
            revisions = [r.get('revision') for r in latest['items'] if r.get('key') == key]
            if latest['count'] != result['count'] or revisions != [revision]:
                raise PanError('PAN_FILE_CHANGED')
        # Use only the provider's single-task operation. Never send a folder
        # or file ID, even when the task reports a destination and source IDs.
        operation.check()
        reply = _reply(self.session.request(OFFLINE_115, form={
            'ac': 'task_del', 'hash[0]': matches[0][1]['info_hash'], 'flag': int(delete_files)}))
        if not _offline_ok(reply) or reply.get('real_state', True) not in (True, '1'):
            raise PanError('PAN_API_REJECTED')
        return matches[0][1]['info_hash'].lower()  # Consumed in the Host, never sent to the picker.

    def locate_file(self, parent, file_id):
        """Verified read-only by-ID lookup; caller still enforces full directory admission."""
        parent = decimal(parent)
        fid = decimal(file_id)
        value = _reply(self.session.request(WEB + '/files/get_info', query={'file_id': fid}))
        rows = value.get('data')
        if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict:
            raise PanError('PAN_FILE_CHANGED')
        if _integer(rows[0].get('aid')) != 1:
            raise PanError('PAN_FILE_CHANGED')
        try:
            current = _entry(rows[0], parent)
        except PanError as error:
            if str(error) == 'PAN_DIRECTORY_UNAVAILABLE':
                raise PanError('PAN_FILE_CHANGED') from None
            raise
        if current.get('directory') is not False or current.get('file_id') != fid:
            raise PanError('PAN_FILE_CHANGED')
        return current

    def resolve_original(self, selected):
        if (type(selected) is not dict or set(selected) !=
                {'file_id', 'name', 'size', 'directory', 'sha1', 'parent'}
                or selected['directory'] is not False):
            raise PanError('PAN_SELECTION_INVALID')
        fid, parent = decimal(selected['file_id']), decimal(selected['parent'])
        number(selected['size'], 1)
        _sha(selected['sha1'])
        value = _reply(self.session.request(WEB + '/files/get_info', query={'file_id': fid}))
        rows = value.get('data')
        if type(rows) is not list or len(rows) != 1:
            raise PanError('PAN_FILE_CHANGED')
        current = _entry(rows[0], parent)
        # get_info also knows some permanently deleted files. Only the
        # normal personal-drive area is supported; no deleted/instant area.
        if _integer(rows[0].get('aid')) != 1:
            raise PanError('PAN_DIRECTORY_UNAVAILABLE')
        if current != selected:
            raise PanError('PAN_FILE_CHANGED')
        pickcode = identifier(rows[0].get('pc'))
        payload = json.dumps(dict(pickcode=pickcode, user_id=int(self.subject)), separators=(',', ':'))
        value = _reply(self.session.request(DOWNLOAD, form={'data': cipher.encrypt(payload)}))
        try:
            files = json.loads(cipher.decrypt(value.get('data')))
        except (ValueError, UnicodeError):
            raise PanError('PAN_REPLY_INVALID') from None
        if type(files) is not dict or set(files) != {fid} or type(files[fid]) is not dict:
            raise PanError('PAN_FILE_CHANGED')
        item = files[fid]
        if (item.get('pick_code') != pickcode or item.get('file_name') != selected['name']
                or _integer(item.get('file_size')) != selected['size']
                or _sha(item.get('sha1')) != selected['sha1']):
            raise PanError('PAN_FILE_CHANGED')
        address = item.get('url')
        if type(address) is not dict:
            raise PanError('PAN_FILE_CHANGED')
        url = original_url(address.get('url'), CDN)
        if re.search(r'[\x00-\x20\x7f|]', url):
            raise PanError('PAN_DOWNLOAD_ORIGIN_REJECTED')
        # The exact request UA is required by the signed download URL. Account
        # cookies remain in the API CookieJar; never forward them to a CDN.
        return dict(url=url, size=selected['size'], original=True, headers={'User-Agent': USER_AGENT})
