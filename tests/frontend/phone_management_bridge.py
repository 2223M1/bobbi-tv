"""Feed real upload handlers the browser's requests via stdio in a throwaway profile."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def emit(value):
    print(json.dumps(value), flush=True)


def run(root, grant):
    from lib.services import phone_management as phone
    from bobbi_platform.paths import ProfileBinding

    expected = dict(local_scope=grant)
    if grant == 'subtitle_upload':
        expected.update(target_id='1'*32, source_key='private-key', title='Sample')
    active = [root / 'A']
    binding = ProfileBinding(lambda addon: active[0] / addon)
    origin = 'http://127.0.0.1:9752'
    manager = phone.PhoneManagement(expected, origin, scopes={grant}, profile_binding=binding)
    emit(dict(ready=True, pairing_code=manager.pairing_url.split('#')[1]))
    try:
        for raw in sys.stdin.buffer:
            message = json.loads(raw)
            op = message['op']
            if op == 'handle':
                headers = dict(message['headers'], Host=manager.host, Origin=origin)
                try:
                    value, cookie = manager.handle(message['path'], headers, phone.encode(message['body']))
                    result = dict(status=200, value=value, cookie=cookie)
                except phone.PhoneError as error:
                    result = dict(status=error.status, value=dict(error=str(error)), cookie=None)
            elif op == 'state':
                result = dict(source=manager.committed_import is not None,
                              subtitle=manager.committed_subtitle is not None,
                              partial=manager._staged is not None,
                              registries=len(list(root.rglob('*.sqlite3'))))
            elif op == 'switch':
                active[0] = root / 'B'
                result = dict(switched=True)
            elif op == 'close':
                emit(dict(id=message['id'], result=dict(closed=True)))
                return
            else:
                raise ValueError('Unknown test operation')
            emit(dict(id=message['id'], result=result))
    finally:
        manager.revoke()


if __name__ == '__main__':
    addons = Path(sys.argv[1]) / 'addons'
    sys.path[:0] = [str(addons / name) for name in (
        'plugin.video.bobbi', 'script.module.bobbi.core/lib', 'script.module.bobbi.platform/lib')]
    with TemporaryDirectory() as temp:
        run(Path(temp), sys.argv[2])
