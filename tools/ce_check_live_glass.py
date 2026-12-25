"""Read-only CoreELEC acceptance. Require this build's renderer and real advancing draws."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time


def check(seconds=8, *, official=False, storage=Path('/storage'), proc=Path('/proc')):
    addons = storage / '.kodi/addons'
    sys.path.insert(0, str(addons / 'script.module.bobbi.platform/lib'))
    from bobbi_platform import ce_glass_boot as boot, ce_glass_host as host

    state = storage / '.local/share/bobbi-private-updates/state.json'
    journal = storage / '.kodi/userdata/addon_data/script.bobbi.start/installation.json'
    opted = boot.opted_in(storage / '.kodi/userdata')
    release = boot._release(state, journal)
    result = dict(opted_in=opted, sequence=(release or {}).get('sequence'), passed=False)
    pids = subprocess.run(['pidof', 'kodi.bin'], capture_output=True, text=True).stdout.split()
    if len(pids) != 1 or not opted:
        return dict(result, reason='KODI_PID_OR_OPT_IN')
    pid = int(pids[0])
    folder = proc / str(pid)
    executable = (folder / 'exe').resolve(strict=True)
    executable_sha = boot.sha(folder / 'exe')
    result.update(pid=pid, executable_sha256=executable_sha,
                  official_ce213=executable_sha == boot.STOCK_CE213_AMLOGIC_NG)
    if official and not result['official_ce213']:
        return dict(result, reason='NOT_OFFICIAL_CE213')
    if (not executable.samefile(folder / 'exe') or boot.verified_module(
            state, addons, executable, installation=journal, proc_root=proc) != addons / boot.PACKAGED_FILE):
        return dict(result, reason='INSTALL_TUPLE_OR_MATERIALS_NOT_VERIFIED')

    def mapped():
        return host.mapped_renderer_digest(folder / 'maps', boot.RUNTIME, storage, verify_inode=True)

    result['mapped_sha256'] = mapped()
    if result['mapped_sha256'] != boot.PACKAGED_RENDERER:
        return dict(result, reason='MAPPED_RENDERER_DIFFERS')
    process = host.renderer_process(proc, pid, boot.RUNTIME, storage, use_cache=False)
    if process[0] is None or process[1] is not True:
        return dict(result, reason='PROCESS_NOT_VERIFIED')
    # Use the same validated sample for both the verdict and the counters.
    # Reopening stats.json here would race its next atomic replacement.
    first_swaps = None
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if host._proc_start_ticks(folder / 'stat') != process[0]:
            return dict(result, reason='KODI_PROCESS_CHANGED')
        sample = host.inspect_runtime_status(opted_in=True, is_coreelec=True, host_available=True,
            owned_86_present=False, storage=storage, pid=pid, proc_root=proc,
            runtime_dir=boot.RUNTIME, process=process, cjk=False)
        result.update(state=sample['state'], reason=sample['detail'])
        if sample['state'] == 'live_active':
            swaps = sample['total_swaps']
            if first_swaps is None:
                first_swaps = swaps
            result.update(quads=sample['glass_quads_last_frame'], slots=sample.get('glass_slots_last_frame'),
                          tags=sample['tags_registered'],
                          blur_runs=sample['blur_runs'], swap_delta=swaps-first_swaps,
                          starttime_ticks=sample['starttime_ticks'])
            if swaps > first_swaps:
                if (mapped() != boot.PACKAGED_RENDERER or host._proc_start_ticks(folder / 'stat') != process[0]
                        or boot._release(state, journal) != release):
                    return dict(result, reason='PROCESS_OR_RELEASE_CHANGED')
                return dict(result, passed=True)
        time.sleep(.1)
    return dict(result, reason='NO_ADVANCING_GLASS_FRAME') if first_swaps is not None else result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seconds', type=int, choices=range(2, 31), default=8, metavar='2..30')
    parser.add_argument('--official', action='store_true', help='Require the official 21.3 Omega Amlogic-ng ARM executable')
    args = parser.parse_args()
    result = check(args.seconds, official=args.official)
    print(json.dumps(result, sort_keys=True))
    raise SystemExit(0 if result['passed'] else 1)
