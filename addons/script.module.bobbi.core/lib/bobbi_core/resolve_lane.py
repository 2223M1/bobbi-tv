"""Bounded read-only playback lane; all ledger work remains on the owner thread."""
from concurrent.futures import ThreadPoolExecutor
import time


class ResolveLane:
    def __init__(self, resolver, clock=time.monotonic):
        self.resolver, self.clock = resolver, clock
        self.records = {}
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='cinema-resolve-io')
        self.future = self.active = None

    def _drop(self, key):
        record = self.records.pop(key)
        self.resolver.finish(record['plan'], False)

    def confirms(self, body):
        """Read a completed verification without starting IO or renewing a lease.

        This can run inside a font activation transaction. Calling request()
        here would re-arm playback protection and nest a ledger write.
        """
        from .prepared_qualification import qualification_token
        if not isinstance(body, dict) or not isinstance(body.get('verification_id'), str):
            return False
        record = self.records.get(body['verification_id'])
        if (not record or record['state'] != 'done' or record['expires'] <= self.clock()
                or record['result'].get('state') != 'ready'):
            return False
        plan = record['plan']
        requested = plan['body']
        if any(requested.get(key) != body.get(key)
               for key in ('request_id', 'verification_id', 'resource_id', 'source_info_hash')):
            return False
        try:
            queue = self.resolver.queue
            current = queue.ledger.get(body['resource_id'])
            return (current['state'] == 'ready' and not current['suppressed']
                    and all(current[key] == plan['file'][key] for key in
                            ('account', 'file_id', 'cloud_path', 'bytes', 'version_key', 'media_id'))
                    and ('qualification' in requested or queue.generation() == requested['generation'])
                    and qualification_token(queue, current, body['source_info_hash']) == plan['qualification'])
        except (KeyError, ValueError, RuntimeError):
            return False

    def _finish(self, plan, verified):
        try:
            return self.resolver.finish(plan, verified)
        except (ValueError, RuntimeError) as error:
            # An expired/rejected playback binding is this request's failure,
            # not permission to terminate the service and every cloud task.
            # Cleanup must itself succeed; DB/integrity errors still propagate.
            self.resolver.finish(plan, False)
            return dict(state='unavailable', reason='resolve_finish_rejected',
                        error_type=type(error).__name__)

    def request(self, body):
        # A new verification nonce is used for each consumption stage. Polls
        # reuse it; BaseWindow and actual player startup never share cached IO.
        now = self.clock()
        for key, record in list(self.records.items()):
            if record['expires'] <= now and key != self.active:
                self._drop(key)
        key = body.get('verification_id') if isinstance(body, dict) else None
        record = self.records.get(key)
        if record:
            if record['plan']['body'] != body:
                raise ValueError('Resolve verification cannot be retargeted')
            if record['expires'] <= now:
                return {'state': 'unavailable'}
            if record['state'] == 'done' and record['result'].get('state') in ('ready', 'verified'):
                # Suppression and generation changes must also invalidate a
                # short-lived completed response between client polls.
                record['result'] = self._finish(record['plan'], record['verified'])
            return record['result']
        if len(self.records) >= 32:
            raise ValueError('Resolve queue is full')
        plan = self.resolver.plan(body)
        result = {'state': 'pending', 'request_id': body['request_id'], 'verification_id': key}
        self.records[key] = dict(plan=plan, state='queued', expires=now + 3, result=result)
        return result

    def tick(self, allow_submit=True):
        now = self.clock()
        if self.future is not None and self.future.done():
            record = self.records[self.active]
            reason = None
            try:
                # The resolver owns the proof contract (mounted True or an
                # exact portable address), including rejection of other values.
                # Keep that proof for the same short-lived nonce's rechecks.
                verified = self.future.result()
                if now >= record['expires'] or not allow_submit:
                    verified = False
            except Exception as error:
                from .prepared_transport import verification_reason
                reason = verification_reason(error)
                verified = False
            result = self._finish(record['plan'], verified)
            if reason and reason != 'unavailable' and result.get('state') == 'unavailable':
                result.setdefault('reason', reason)
            expires = now + 2
            if result.get('state') == 'ready' and result.get('qualification'):
                # A lost reply can be polled for the full original verification
                # window. Recheck the same proof instead of issuing another URL.
                expires = max(expires, record['expires'])
            record.update(state='done', result=result, expires=expires, verified=verified)
            self.future = self.active = None
        for key, record in list(self.records.items()):
            if record['expires'] <= now and key != self.active:
                self._drop(key)
        if self.future is None and allow_submit:
            key = next((key for key, record in self.records.items() if record['state'] == 'queued'), None)
            if key is not None:
                self.active = key
                self.records[key]['state'] = 'checking'
                self.future = self.executor.submit(self.resolver.perform, self.records[key]['plan'])

    def close(self):
        self.executor.shutdown(wait=True)  # Python 3.8; at most one IO future.
        for key in list(self.records):
            self._drop(key)
