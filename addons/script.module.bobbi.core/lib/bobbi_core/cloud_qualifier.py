"""Service-private exact mapping and real header qualification adapter."""
from contextlib import closing
from hashlib import sha256
from threading import Lock
from urllib.parse import quote, urlsplit

from bobbi_core.cloud_mapping import map_torrent_file
from bobbi_core.ledger import resource_id, valid_probe_method
from bobbi_core.media_probe import RangeBudget, http_range_reader, probe


def _same_mounted_file(provider, account, path, size, resource):
    """A CD2 lookup by path must still identify the one registered object."""
    matches = [item for item in provider.identified_files(path.rsplit('/', 1)[0])
               if item.get('path') == path]
    if len(matches) != 1:
        return False
    item = matches[0]
    if (item.get('directory') or item.get('forbidden') or type(item.get('bytes')) is not int
            or item['bytes'] != size or not item.get('file_id')):
        return False
    return resource_id(dict(provider='115', account=account, file_id=item['file_id'])) == resource


class CloudQualifier:
    def __init__(self, binary, endpoint, capability, cancelled=lambda: False, inspect=probe):
        parsed = urlsplit(endpoint)
        if (parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', '::1')
                or parsed.username or parsed.password or parsed.path not in ('', '/')
                or parsed.query or parsed.fragment or not parsed.port):
            raise ValueError('Pinned loopback CD2 endpoint required')
        if capability not in {'observed-0.8.20', 'GetDownloadUrlPath'}:
            raise ValueError('Download capability must be verified, not guessed')
        self.binary, self.endpoint, self.capability = binary, endpoint.rstrip('/'), capability
        self.cancelled, self.inspect = cancelled, inspect
        self._signals, self._lock = {}, Lock()

    def __call__(self, provider, request):
        if self.cancelled() or len(request.get('targets', [])) != 1:
            return None
        target = request['targets'][0]
        selection = target.get('_selection')
        if not selection:
            return None
        observations = [item for item in provider.offline_tasks(request['destination'])
                        if item['info_hash'] == request['source_hash']]
        if len(observations) != 1:
            return None
        observation = observations[0]
        old = request['observation']
        if (old.get('state') != 'finished' or observation['status'] != 2
                or any(observation[key] != old[key] for key in ('file_id', 'parent_id'))):
            return None
        item = map_torrent_file(provider, request['destination'], observation, selection['file'])
        inspected = self.inspect_video(provider, item, self.cancelled)
        if not inspected:
            return None
        result, codec, method, coverage = inspected
        file = dict(provider='115', account=request['account'], file_id=item['file_id'], cloud_path=item['path'],
                    bytes=item['bytes'], kind='video', media_id=target['media_id'], version_key=target['version_key'])
        qualification = dict(file_id=item['file_id'], bytes=item['bytes'], version_key=target['version_key'],
                             source_binding=True, duration=result['duration'], video_codec=codec,
                             read_bytes=result['read_bytes'], probe_sha256=result['probe_sha256'])
        qualification.update(probe_method=method,probe_coverage=coverage)
        if method == 'ffprobe':
            from bobbi_core.release_media_profile import media_profile
            try:
                qualification['media_profile'] = media_profile(result['streams'])
            except ValueError:
                # Ordinary playback qualification is unchanged. Missing facts must
                # not grant the stronger permission to reconcile release variants.
                pass
        elif (method == 'matroska_container_header' and target['media_id'].startswith('tmdb:tv:')
              and result.get('pack_profile')):
            # These facts are only for comparing two members of one verified
            # pack. A header inspection is not a full demux measurement.
            from bobbi_core.release_media_profile import checked_profile
            try:
                profile = checked_profile(result['pack_profile'])
            except ValueError:
                pass  # Missing comparison facts do not invalidate an otherwise playable episode.
            else:
                if profile['video']['codec'] == qualification['video_codec']:
                    qualification['pack_profile'] = profile
        mapping = dict(source_info_hash=request['source_hash'], cloud_root_id=observation['file_id'],
                       cloud_file_id=item['file_id'], cloud_path=item['path'], torrent_path=item['torrent_path'],
                       torrent_file_id=item['torrent_file_id'], bytes=item['bytes'])
        if method == 'matroska_container_header' and result.get('static_hdr'):
            key = self._key(resource_id(file), request['source_hash'], selection['file'])
            self._remember(key, result['static_hdr'])
        return dict(file=file, qualification=qualification, mapping=mapping)

    def inspect_video(self, provider, item, cancelled):
        if cancelled():
            return None
        url = self.download_url(provider, item)
        result = self.inspect(self.binary, item['bytes'], http_range_reader(provider.session, url, item['bytes']), cancelled)
        if cancelled() or not result['duration'] >= 300:
            return None
        video = [stream for stream in result['streams'] if stream.get('codec_type') == 'video'
                 and not stream.get('disposition', {}).get('attached_pic')]
        if not video or not video[0].get('codec_name'):
            return None
        # Legacy demux output omits both fields. Reject null or partial pairs.
        if 'method' not in result and 'coverage' not in result:
            method, coverage = 'ffprobe', 'bounded_demux'
        else:
            method, coverage = result.get('method'), result.get('coverage')
        if valid_probe_method(method, coverage):
            return result, video[0]['codec_name'], method, coverage

    @staticmethod
    def _key(resource, digest, file):
        # The ledger resource binds 115 account + cloud file ID. A signed
        # URL may rotate or become a mount without changing the actual video.
        return resource, digest, file['id'], sha256(file['path'].encode()).digest(), file['length']

    def _remember(self, key, signal):
        # Account-lease memory only. No URLs, raw packets or additions to the
        # qualification ledger, playback request or file verification token.
        with self._lock:
            self._signals[key] = signal
            if len(self._signals) > 32:
                self._signals.pop(next(iter(self._signals)))

    def playback_hdr(self, row, provider_factory, cancelled):
        """Worker for an explicit process-info visit. No caller-supplied URL."""
        from .matroska_hdr import from_prefix
        from .preparation import scope_path
        from .prepared_index import MOUNT_ROOT
        from .prepared_transport import checked_url, resolve_address, verified_playback

        receipt = row.get('prepared_binding')

        def current():
            return (not cancelled() and row.get('prepared_binding') is receipt
                    and row['state'] in ('submitted', 'playing') and verified_playback(row))

        if not current():
            return None
        data = row['data']
        resource, origin = data['prepared_resource_id'], data['url']
        path = scope_path(origin[len(MOUNT_ROOT):]) if origin.startswith(MOUNT_ROOT + '/115open/') else None
        if path is None:
            url = checked_url(origin, self.endpoint)
        digest, file = data['_torrent']['info_hash'], data['_torrent']['file']
        key = self._key(resource, digest, file)
        with self._lock:
            cached = self._signals.get(key)
        if cached is not None or not file['path'].lower().endswith('.mkv'):
            return cached
        # Older qualifications have no retained facts. Never open or stat the
        # FUSE path. Resolve only its exact, still unique CD2 object off-thread.
        size = file['length']
        limit = min(size, 128 * 1024)
        provider = provider_factory()
        with closing(provider.session) as session:
            account = provider.account_scope()
            if not current():
                return None
            if path is not None:
                if not _same_mounted_file(provider, account, path, size, resource) or not current():
                    return None
                url = resolve_address(provider, {'path': path}, self)
                if not current():
                    return None
            budget = RangeBudget(size, http_range_reader(session, url, size), cancelled)
            prefix = b''.join(budget.chunks(0, limit - 1))
            # A prefix cannot be checked against a whole-file hash. Reject
            # a concurrent rename or same-size replacement before caching.
            if path and (not current() or not _same_mounted_file(provider, account, path, size, resource)):
                return None
        if not current():
            return None
        signal = from_prefix(prefix, size)
        self._remember(key, signal)
        return signal

    def download_url(self, provider, item):
        """Reuse the observed/declared CD2 route for exact files; never log it."""
        if self.capability == 'observed-0.8.20':
            if not provider.runtime_info()['version'].startswith('0.8.20 '):
                raise ValueError('Observed route cannot be reused on another CD2 version')
            url = self.endpoint + '/static/http/' + urlsplit(self.endpoint).netloc + '/False/' + quote(item['path'], safe='')
        else:
            route = provider.download_path(item['path'])
            if not route.startswith('/') or route.startswith('//') or '\\' in route:
                raise ValueError('Unrecognized download route')
            route = route.replace('{SCHEME}', 'http').replace('{HOST}', urlsplit(self.endpoint).netloc).replace('{PREVIEW}', 'false')
            if '{' in route or '}' in route:
                raise ValueError('Unknown route placeholders')
            url = self.endpoint + route
        return url
