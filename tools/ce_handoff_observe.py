"""Bounded read-only stock playback trace. No conclusion about why an item changed."""
import argparse
import json
from pathlib import Path
import re

from ce_stock_player import stock_source
import probe_ce_candidate as transport


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--transport-source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--request', help='Optionally require this observed Bobbi request at the start')
    parser.add_argument('--seconds', type=int, default=25)
    args = parser.parse_args()
    if ((args.request is not None and not re.fullmatch('[0-9a-f]{32}', args.request))
            or not 1 <= args.seconds <= 60 or args.output.exists()):
        parser.error('New evidence path and 1..60 seconds required')
    transport.REMOTE = stock_source() + '\nprint(json.dumps(stock_trace(stock_rpc, %d, %r)))\n' % (
        args.seconds, args.request)
    transport.run(args.transport_source, args.output, deadline_seconds=args.seconds + 20)
    rows = json.loads(args.output.read_text(encoding='utf-8')).get('samples', [])
    if not rows or all(row.get('state') == 'unavailable' for row in rows):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
