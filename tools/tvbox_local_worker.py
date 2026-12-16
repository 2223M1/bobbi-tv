"""One request from the Bobbi TV companion. Executed by a separate Python interpreter."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import json
import os
from pathlib import Path
import sys


def main():
    root = Path(__file__).resolve().parent
    request = json.loads(sys.stdin.buffer.read(65537))
    raw = (root / 'sites.json').read_bytes()
    if len(raw) > 65536 or hashlib.sha256(raw).hexdigest() != request['digest']:
        return 1
    registry = json.loads(raw)
    key = request['key']
    if key not in registry['sites']:
        return 1
    sys.path.insert(0, str(root))
    import serve_tvbox_spiders as service
    sys.path.append(str(root / 'lib'))
    operation = service._operation(request['query'])
    with open(os.devnull, 'w') as sink, redirect_stdout(sink), redirect_stderr(sink):
        spider = service.load_spiders(root / 'lib' / 'registry.json', only=key)[key]
        data = service._invoke(spider, *operation)
        reply = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    if len(reply) > service.MAX_BYTES:
        return 1
    sys.stdout.buffer.write(reply)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        sys.exit(1)
