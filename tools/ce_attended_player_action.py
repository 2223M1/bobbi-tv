"""Send one explicitly attended stock Kodi action, never an automatic cleanup."""
import argparse
import json
from pathlib import Path
import re

from ce_stock_player import stock_source
from ce_stock_control import STOCK_ACTIONS, control_source
import probe_ce_candidate as transport


REMOTE = stock_source() + control_source() + """
try:
    evidence = stock_action(stock_rpc, ACTION, file_sha256=FILE_SHA256, request=REQUEST,
                            percent=PERCENT, index=INDEX)
except Exception as error:
    evidence = dict(state='unconfirmed', error_type=type(error).__name__, retry_allowed=False)
print(json.dumps(evidence))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--transport-source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--request', help='Optional observed Bobbi request ID')
    parser.add_argument('--file-sha256', required=True, help='Current fingerprint from ce_handoff_observe.py')
    parser.add_argument('--action', choices=STOCK_ACTIONS, required=True)
    parser.add_argument('--percent', type=float)
    parser.add_argument('--audio-index', type=int, choices=range(256))
    parser.add_argument('--subtitle-index', type=int, choices=range(256))
    args = parser.parse_args()
    if (not re.fullmatch('[0-9a-f]{64}', args.file_sha256)
            or args.request is not None and not re.fullmatch('[0-9a-f]{32}', args.request)
            or args.output.exists()):
        parser.error('Current file fingerprint and new evidence path required')
    if ((args.action == 'seek-percent') != (args.percent is not None)
            or args.percent is not None and not 0 <= args.percent < 100):
        parser.error('seek-percent requires a finite value in [0,100)')
    if ((args.action == 'audio-index') != (args.audio_index is not None)
            or (args.action == 'subtitle-index') != (args.subtitle_index is not None)):
        parser.error('Track changes require the corresponding observed index')
    values = dict(REQUEST=args.request, FILE_SHA256=args.file_sha256, ACTION=args.action, PERCENT=args.percent,
                  INDEX=args.audio_index if args.audio_index is not None else args.subtitle_index)
    transport.REMOTE = '\n'.join(k + '=' + repr(v) for k, v in values.items()) + '\n' + REMOTE
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # Write pending before the only dispatch. Transport loss never requests a replay.
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump(dict(state='unconfirmed', request=args.request, file_sha256=args.file_sha256,
                       action=args.action, retry_allowed=False), stream)
    try:
        transport.run(args.transport_source, args.output)
    except Exception as error:
        print(json.dumps(dict(evidence=str(args.output), state='unconfirmed',
                              error_type=type(error).__name__, retry_allowed=False)))
        return 1
    result = json.loads(args.output.read_text(encoding='utf-8'))
    return 0 if result.get('state') in ('observed_after_action', 'idle_observed') else 1


if __name__ == '__main__':
    raise SystemExit(main())
