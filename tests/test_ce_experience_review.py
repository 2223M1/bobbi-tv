"""Synthetic records exercise the offline reviewer, never a Kodi installation."""
import csv
from hashlib import sha256
import json
from pathlib import Path

import pytest

from tools import ce_experience_review as gate


ROOT = Path(__file__).resolve().parents[1]
STOCK = 'resource.uisounds.kodi'
BOBBI = 'resource.uisounds.bobbi-modern'
PICKER = 'script.module.bobbi.platform/resources/skins/Default/1080i/source-picker.xml'
PLUGIN = 'plugin.video.bobbi/resources/skins/Default/1080i/'


def segment(scene, start, intervals, period=16.666667):
    swaps = [[start, 1, 1]]
    for delay in intervals:
        swaps.append([swaps[-1][0] + delay, 1, 1])
    return dict(scene=scene, period_ms=period, swaps=swaps)


def samples(size):
    return [[i+1, 20, 350*1024, 12, 150*1024] for i in range(size)]


def action(path, cache, i):
    start = i * 250
    ack = None if path in ('builtin', 'r1') else start + 5
    return dict(path=path, action='category', cache=cache, ok=True, dropped=0,
                times_ms=[start, ack, start+24, start+90, start+100],
                directory=dict(target=True, first_card=True, correct_focus=True, parent=False, updating=False, busy=False))


def modal(scene, window, xml, visit, before):
    return dict(scene=scene, window_id=window, xmlfile='special://home/addons/' + xml, visit_id=visit,
                draw_window_id=window, draw_xmlfile='/storage/.kodi/addons/' + xml, draw_visit_id=visit,
                slot=3, draws=2, swaps=1, swap_before=before, swap_after=before+1, probe_ms=300, mode='live')


@pytest.fixture
def record(tmp_path):
    identity = dict(commit='abcdef1', package_sha256='1'*64, renderer_sha256='2'*64, firmware_sha256='3'*64,
                    display_mode='720p60', profile_id='lab', sample_sha256='4'*64)
    screens = []
    # Only file integrity is under test. The fixtures cannot establish real screen or speaker quality.
    assets = ROOT / 'addons/skin.bobbi.cinema/media/bobbi/glass'
    files = ('cc-scrim', 'scrim-bottom', 'scrim-left', 'scrim-top', 'scrim-vignette', 'stage-ambient')
    for scene, name in zip(gate.SCENES, files):
        data = (assets / f'{name}.png').read_bytes()
        (tmp_path / f'{name}.png').write_bytes(data)
        screens.append(dict(scene=scene, file=f'{name}.png', sha256=sha256(data).hexdigest(),
                            sample_sha256='4'*64, focus=50, expected_focus=50, clipped=False, damaged=False))
    screens[-1].update(clock_ms=30000, expected_clock_ms=30000)
    return dict(schema=1, identity=identity, screens=screens,
                segments=[segment(scene, i*20000, [16.67]*1000) for i, scene in enumerate(gate.SCENES)],
                idle=[dict(process_id=f'pid-{n}', samples=samples(180)) for n in range(3)],
                stationary=[dict(scene=s, process_id='pid-4', samples=samples(240)) for s in gate.STATIONARY],
                actions=[action(p, c, i) for p in gate.PATHS for c in ('cold', 'warm') for i in range(20)],
                glass=[dict(scene='source', window_id=13001, xmlfile=PLUGIN+'source_select.xml',
                            mode='classic', draws=0, swaps=0),
                       modal('add_source', 13002, PICKER, 1, 10),
                       modal('progress', 13003, PLUGIN+'custom_progress_dialog.xml', 2, 20),
                       dict(scene='progress', window_id=10138, xmlfile='DialogBusy.xml', mode='classic', draws=0, swaps=0)],
                sound=dict(before=STOCK, selected=BOBBI, readback=BOBBI, before_exit=BOBBI, after=STOCK,
                           mode=1, gain=43, accepted=True,
                           consent=True, loaded=True, skin_kept=True, heard=dict(move=True, select=True, back=True, slider=True)),
                recall=[dict(kind=k, available=80, valid_unique=50, wrong=0, healthy=True) for k in ('fixture', 'public')])


def test_cli_separates_measured_missing_failed_and_malformed_records(tmp_path, record, capsys):
    path = tmp_path / 'record.json'
    for expected, data, status in ((0, json.dumps(record), 'measured'), (1, '{"schema":1}', 'incomplete'),
                                   (1, '{"schema":1,"recall":[{"wrong":1,"kind":"fixture"}]}', 'failed'),
                                   (2, '{"schema":1,"schema":1}', 'invalid'), (2, '{}', 'invalid')):
        path.write_text(data, encoding='utf-8')
        assert gate.main([str(path)]) == expected
        report = json.loads(capsys.readouterr().out)
        assert report['status'] == status
        if expected != 2:
            assert report['record_sha256'] == sha256(path.read_bytes()).hexdigest()


def test_each_active_segment_resets_but_failed_swap_elapsed_time_is_retained(tmp_path):
    segment1 = dict(scene='home', period_ms=16.666667, swaps=[
        [1, 1, 1], [15, 0, 1], [121, 1, 1], [137, 1, 0], [137.5, 1, 1], [155, 1, 1]])
    result = gate.review(dict(schema=1, segments=[segment1, segment('home', 50000, [300])]), tmp_path)
    group, = result['frame_groups']
    assert group['failed_swaps'] == 1 and 'segments[0].failed_swaps' in result['failures']
    assert [s['all_ms']['n'] for s in result['segments']] == [4, 1]
    assert group['all_ms']['n'] == 5 and group['all_ms']['maximum'] == 300
    assert group['all_ms']['long_120ms'] == 2 and group['all_ms']['missed_ratio'] == 2/5
    assert group['all_ms']['missed_cycles'] == 6+17
    assert group['glass_ms']['n'] == 3 and group['glass_ms']['missed_ratio'] == 2/3


@pytest.mark.parametrize('late,n,fail', [(25, 29, False), (25, 30, True), (25.01, 11, True), (18.01, 51, True)])
def test_tail_thresholds_strict_ratio_and_half_up_rounding(tmp_path, late, n, fail):
    row = segment('home', 0, [16.66]*(1000-n) + [late]*n, period=16.66)
    result = gate.review(dict(schema=1, segments=[row]), tmp_path)
    assert ('frames.home.budget' in result['failures']) == fail
    assert gate.frame_stats([25, 35], 10)['missed_cycles'] == 5


def test_csv_preserves_failed_slot_totals_and_breaks_at_surface_period_sequence_and_explicit_edges(tmp_path):
    trace = tmp_path / 'swaps-10.csv'
    with trace.open('w', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(gate.CSV_FIELDS)
        for seq, surface, period in [(1, 1, 16666667), (2, 1, 16666667), (3, 1, 16666667), (4, 1, 16666667),
                                     (5, 2, 16666667), (6, 2, 41666667), (7, 2, 41666667), (8, 2, 0),
                                     (10, 2, 0), (11, 2, 0), (12, 2, 0)]:
            writer.writerow([10, seq, seq*20_000_000, int(seq != 3), 1, 2, period, surface,
                             0, 0, 0, 1, int(seq==3), 100, 0, 0, 0, 0, 0, 0])
    segment1 = dict(scene='home', csv=trace.name, start_ns=40_000_000, end_ns=240_000_000)
    result = gate.review(dict(schema=1, segments=[segment1]), tmp_path)
    first = result['segments'][0]
    assert result['trace_sha256'] == [sha256(trace.read_bytes()).hexdigest()]
    assert first['slots_including_failures']['hits1'] == 1 and first['slots_including_failures']['submit_ns1'] == 300
    assert first['all_ms']['maximum'] == 40 and first['glass_ms']['n'] == 1
    assert [s['attempted'] for s in result['segments']] == [3, 1, 2, 1, 2]
    assert [s['all_ms']['n'] for s in result['frame_groups']] == [1, 1, 1]
    assert result['frame_groups'][0]['all_ms']['missed_ratio'] is None
    assert 'segments[0].sequence_or_clock_gap' in result['incomplete']
    assert 'segments[0].unknown_period' in result['incomplete']


def test_no_60hz_claim_from_24hz_or_overlapping_or_idle_samples(tmp_path):
    home = segment('home', 0, [16.67]*500)
    osd = segment('osd', 10000, [41.67]*1000, 41.67)
    result = gate.review(dict(schema=1, segments=[home, home, osd, segment('detail', 60000, [])]), tmp_path)
    assert 'segments[1].overlap' in result['incomplete'] and 'frames.home.under_1000' in result['incomplete']
    assert 'frames.osd.no_60hz' in result['incomplete'] and 'frames.osd.budget' not in result['failures']
    assert result['segments'][-1]['all_ms']['p95'] is None


def test_idle_requires_complete_independent_process_windows_and_never_uses_lowest_rss(tmp_path, record):
    first, second, third = record['idle']
    first['samples'][0][2] += 1
    first['samples'][-1][1] = 98
    second['process_id'] = first['process_id']
    second['samples'][56][0] += 0.6
    third['samples'] = [[i, 20.01, 256*1024] for i in range(1, 181)]
    result = gate.review(record, tmp_path)
    assert result['idle'][0]['kodi_cpu_pct']['p50'] == 20 and result['idle'][0]['kodi_cpu_pct']['maximum'] == 98
    assert result['failures'] == ['idle[0].rss', 'idle[2].cpu']
    assert {'idle[1].repeated_process', 'idle[1].cadence_or_length',
            'idle[2].thread_or_anon', 'idle.under_three_processes'} <= set(result['incomplete'])


def test_paused_directory_blocks_continuous_main_thread_saturation_only(tmp_path, record):
    for i, row in enumerate(record['stationary'][3]['samples']):
        row[2] = 600 * 1024
        if i < 29 or 30 <= i < 60:
            row[1] = row[3] = 90
    result = gate.review(record, tmp_path)
    assert result['failures'] == ['stationary[3].sustained_main_cpu']
    assert result['stationary'][3]['longest_main_at_least_90_s'] == 30
    record['stationary'][3]['samples'][59][0] = 59.95
    assert gate.review(record, tmp_path)['failures'] == []


def test_actions_keep_paths_cache_and_landmarks_separate(tmp_path, record):
    rows = record['actions']
    rows[0]['times_ms'][1] = None
    rows[1]['directory']['busy'] = True
    rows[2]['dropped'] = 1
    rows[3]['ok'] = False
    rows[4]['times_ms'][-1] = 0
    report = gate.review(record, tmp_path)
    groups = {(row['path'], row['cache']): row for row in report['actions']}
    local = groups['local8080', 'cold']
    assert local['attempted'] == 20 and local['valid'] == 15 and local['dropped'] == 1
    assert groups['local8080', 'warm']['valid'] == 20
    assert groups['r1', 'cold']['from_send_ms']['ack']['n'] == 0
    assert groups['builtin', 'warm']['from_send_ms']['ready']['p95'] == 90
    assert local['send_gap_ms']['p50'] == 250
    assert len(report['failures']) == 3 and 'actions.local8080.category.cold.under_20' in report['incomplete']


def test_screens_need_independent_files_same_sample_and_explicit_checks(tmp_path, record):
    home, category, detail, settings, source, osd = record['screens']
    category.update(file=home['file'], sha256=home['sha256'])
    detail['clipped'] = True
    settings['focus'] += 1
    source.pop('damaged')
    osd.update(sample_sha256='b'*64, clock_ms=0)
    result = gate.review(record, tmp_path)
    assert {'screens[1].duplicate_or_hash', 'screens[2].clipped', 'screens[3].focus',
            'screens[5].sample', 'screens[5].clock_ms'} <= set(result['failures'])
    assert 'screens[4].damaged' in result['incomplete']


def test_broken_png_relative_path_escape_and_missing_bindings_cannot_pass(tmp_path, record):
    record['identity'].pop('firmware_sha256')
    record['screens'][0]['file'] = '../outside.png'
    one = record['screens'][1]
    path = tmp_path / one['file']
    path.write_bytes(path.read_bytes()[:-8])
    one['sha256'] = sha256(path.read_bytes()).hexdigest()
    record['segments'][0] = dict(scene='home', csv='notfound.csv', start_ns=1, end_ns=2)
    record['segments'][1]['commit'] = '123abcd'
    report = gate.review(record, tmp_path)
    assert {'screens.home', 'screens.category', 'identity.firmware_sha256',
            'segments[0].invalid_trace'} <= set(report['incomplete'])
    assert 'segments[1].identity' in report['failures']


@pytest.mark.parametrize('change', [
    dict(draw_window_id=10000), dict(slot=1), dict(swaps=0), dict(draws=0), dict(probe_ms=4000),
    dict(draw_xmlfile=PLUGIN+'custom_progress_dialog.xml'), dict(draw_visit_id=2), dict(draw_visit_id=True),
    dict(swap_after=10), dict(swaps=2), dict(glass_slots_last_frame=7), dict(glass_slots_last_frame=24)])
def test_glass_requires_successful_same_window_slot_3_evidence(tmp_path, record, change):
    record['glass'][1].update(change)
    result = gate.review(record, tmp_path)
    assert result['glass_live'] == ['progress']
    assert 'glass[1].invalid_live_claim' in result['failures']
    assert 'glass.add_source' in result['incomplete']


@pytest.mark.parametrize('filename', ['source_select.xml', 'source_select_direct.xml', 'source_pack_select.xml'])
def test_classic_file_selectors_never_take_credit_for_background_glass(tmp_path, record, filename):
    from bobbi_platform import glass_settings
    row = record['glass'][0]
    row.update(xmlfile=PLUGIN+filename)
    assert not glass_settings._qualified((10025, 13001, row['xmlfile']))
    result = gate.review(record, tmp_path)
    assert result['status'] == 'measured' and result['glass_classic'] == ['native_progress', 'source']
    assert result['glass_live'] == ['add_source', 'progress']
    assert [(item['window_id'], item['result']) for item in result['glass_evidence']] == [
        (13001, 'classic_confirmed'), (13002, 'live_verified'), (13003, 'live_verified'), (10138, 'classic_confirmed')]
    # The underlying page in this run draws on every swap. Only the overlay has no layer.
    assert result['segments'][4]['drawn_swaps'] > 0
    row.update(draws=1, swaps=1, draw_window_id=10000)
    assert 'glass[0].invalid_classic_claim' in gate.review(record, tmp_path)['failures']
    row.update(mode='live', draws=0, swaps=0)
    assert 'glass[0].invalid_classic_claim' in gate.review(record, tmp_path)['failures']


@pytest.mark.parametrize('window,filename', [(10101, 'DialogConfirm.xml'), (10138, 'DialogBusy.xml'),
                                             (10151, 'DialogExtendedProgressBar.xml'), (10160, 'DialogBusy.xml')])
def test_native_progress_is_classic_and_cannot_replace_python_progress(tmp_path, record, window, filename):
    from bobbi_platform import glass_settings
    row = record['glass'][3]
    row.update(window_id=window, xmlfile='special://skin/1080p/'+filename)
    assert not glass_settings._qualified((10025, window))
    assert gate.review(record, tmp_path)['status'] == 'measured'
    row['mode'] = 'probe'
    assert 'glass[3].invalid_classic_claim' in gate.review(record, tmp_path)['failures']
    row['mode'] = 'classic'
    record['glass'].pop(2)
    assert 'glass.progress' in gate.review(record, tmp_path)['incomplete']


@pytest.mark.parametrize('window', [10000, 10025, 12000, 12999, 13100])
def test_repeated_home_or_other_window_cannot_prove_any_dialog(tmp_path, record, window):
    for row in record['glass']:
        row.update(window_id=window, draw_window_id=window)
    result = gate.review(record, tmp_path)
    assert result['status'] == 'failed'
    assert result['glass_live'] == result['glass_classic'] == []


@pytest.mark.parametrize('index,xml', [(0, 'other/resources/skins/Default/1080i/source_select.xml'),
                                       (1, PLUGIN+'source-picker.xml'), (2, PLUGIN+'customdialog.xml'),
                                       (3, 'DialogConfirm.xml')])
def test_window_id_and_exact_dialog_path_must_agree(tmp_path, record, index, xml):
    record['glass'][index].update(xmlfile=xml, draw_xmlfile=xml)
    assert f'glass[{index}].wrong_xml' in gate.review(record, tmp_path)['failures']


@pytest.mark.parametrize('index,key', [(0, 'xmlfile'), (1, 'draw_xmlfile'), (1, 'visit_id'), (1, 'swap_after'),
                                       (2, 'draw_visit_id'), (3, 'xmlfile'), (3, 'swaps')])
def test_missing_dialog_observation_stays_unconfirmed(tmp_path, record, index, key):
    record['glass'][index][key] = None
    result = gate.review(record, tmp_path)
    assert result['status'] == 'incomplete' and not result['failures'] and not result['glass_fallback']


def test_python_progress_requires_declared_modal_and_fresh_draw(tmp_path, record, monkeypatch):
    from bobbi_platform import glass_settings
    search = PLUGIN+'search_status.xml'
    assert glass_settings._qualified((10025, 13003, search))
    record['glass'][2] = modal('progress', 13003, search, 2, 20)
    assert gate.review(record, tmp_path)['status'] == 'measured'
    manifest = tmp_path / 'assets.json'
    manifest.write_text(json.dumps(dict(modal_dialogs=[PICKER])))
    monkeypatch.setattr(gate, 'GLASS_MANIFEST', manifest)
    assert 'glass[2].modal_manifest' in gate.review(record, tmp_path)['incomplete']


def test_recycled_id_and_identical_xml_need_a_new_visit_and_a_later_frame(tmp_path, record):
    replacement = modal('add_source', 13002, PICKER, 3, 30)
    replacement['glass_slots_last_frame'] = 9
    record['glass'].append(replacement)
    result = gate.review(record, tmp_path)
    assert result['status'] == 'measured' and result['glass_fallback'] == []
    assert result['glass_reuse'] == [dict(index=4, previous=1, window_id=13002, same_xml=True)]
    replacement.update(swap_before=10, swap_after=11)
    assert 'glass[4].replayed_frame' in gate.review(record, tmp_path)['failures']
    replacement.update(visit_id=1, draw_visit_id=1)
    assert 'glass[4].replayed_visit' in gate.review(record, tmp_path)['failures']


def test_different_dialog_cannot_reuse_the_same_confirming_swap(tmp_path, record):
    progress = record['glass'][2]
    progress.update(swap_before=10, swap_after=11)
    assert 'glass[2].replayed_frame' in gate.review(record, tmp_path)['failures']
    progress['process_id'] = 'second-process'
    assert gate.review(record, tmp_path)['status'] == 'measured'


def test_probe_timeout_is_a_real_fallback_even_after_a_successful_visit(tmp_path, record):
    record['glass'].append(dict(scene='progress', window_id=13002, xmlfile=PLUGIN+'search_status.xml',
                                mode='classic', visit_id=3, probe_ms=4000, draws=0, swaps=0))
    report = gate.review(record, tmp_path)
    assert report['status'] == 'incomplete' and not report['failures']
    assert report['glass_fallback'][0]['index'] == 4 and not report['glass_reuse'][0]['same_xml']
    assert 'glass[4].probe_timeout' in report['incomplete']
    record['glass'][-1]['mode'] = 'probe'
    assert 'glass[4].probe_overrun' in gate.review(record, tmp_path)['failures']


@pytest.mark.parametrize('change', [dict(consent=False), dict(skin_kept=False), dict(gain=0), dict(mode=0),
                                    dict(before='resource.uisounds.user'), dict(before='OFF')])
def test_sound_theme_override_is_forbidden_even_if_temporarily_loaded(tmp_path, record, change):
    row = record['sound']
    row.update(change)
    row['after'] = row['before']
    assert 'sound.override' in gate.review(record, tmp_path)['failures']
    row['selected'] = row['readback'] = row['before_exit'] = row['before']
    report = gate.review(record, tmp_path)
    assert report['failures'] == [] and 'sound.opt_in_unobserved' in report['incomplete']


def test_sound_readback_and_owned_exit_preserve_an_intervening_user_choice(tmp_path, record):
    row = record['sound']
    row.update(before_exit='resource.uisounds.user', readback=STOCK)
    assert set(gate.review(record, tmp_path)['failures']) == {'sound.exit', 'sound.selection_or_readback'}
    row.update(readback=BOBBI, after=row['before_exit'])
    assert gate.review(record, tmp_path)['status'] == 'measured'
    row['loaded'] = False
    row['heard']['slider'] = False
    assert set(gate.review(record, tmp_path)['failures']) == {'sound.load', 'sound.heard.slider'}


def test_failed_or_missing_kodi_setter_receipt_does_not_authorize_reversion(tmp_path, record):
    row = record['sound']
    row['accepted'] = False
    assert set(gate.review(record, tmp_path)['failures']) == {'sound.setter_rejected', 'sound.exit'}
    del row['accepted']
    row['after'] = row['before_exit']
    assert 'sound.setter' in gate.review(record, tmp_path)['incomplete']
    del row['before_exit']
    assert 'sound.exit' in gate.review(record, tmp_path)['incomplete']


def test_external_supply_and_unheard_audio_cannot_be_inferred_from_install_or_fixture(tmp_path, record):
    record['sound'].pop('heard')
    fixture, public = record['recall']
    public.update(valid_unique=0, healthy=None)
    result = gate.review(record, tmp_path)
    assert result['status'] == 'incomplete' and result['failures'] == result['incomplete'] == []
    assert 'recall[1].public_supply' in result['external'] and 'sound.heard.select' in result['external']
    fixture.update(valid_unique=49, wrong=1)
    public.update(valid_unique=80, healthy=True)
    assert set(gate.review(record, tmp_path)['failures']) == {'recall[0].under_50', 'recall[0].wrong'}
    fixture.update(available=60, valid_unique=55, wrong=0)
    assert 'recall[0].fixture_supply' in gate.review(record, tmp_path)['incomplete']


def test_invalid_flags_negative_milliseconds_and_unknown_fields_do_not_become_measurements(tmp_path):
    record = dict(schema=1, private_url='https://secret.local',
                  segments=[dict(scene='home', period_ms=16.67, swaps=[[0, 1, True], [17, 1, 1]])],
                  idle=[dict(process_id='test', samples=[[1, True, 1234]])],
                  actions=[dict(action('r1', 'cold', 0), times_ms=[-1, None, 1, 2, 3])],
                  recall=[dict(kind='fixture', available=80, valid_unique=float('nan'), wrong=0)])
    report = gate.review(record, tmp_path)
    assert 'secret.local' not in json.dumps(report, allow_nan=False)
    assert report['status'] == 'incomplete' and not report['segments']
    assert report['idle'][0]['kodi_cpu_pct']['n'] == report['actions'][0]['valid'] == 0
    assert 'recall[0].counts' in report['incomplete']
