"""First-use consent, host ownership and the sealed stock launcher."""
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'addons/script.module.bobbi.platform/lib'))
from bobbi_platform import glass_settings as s


class Dialog:
    def __init__(self, yes):
        self.yes, self.questions = yes, []

    def yesno(self, *args):
        self.questions.append(args)
        return self.yes


@pytest.mark.parametrize('yes', [False, True])
@pytest.mark.parametrize('mode', ['live', 'stock', 'material'])
def test_only_confirming_an_enable_can_arm_stock(yes, mode):
    dialog, events = Dialog(yes), []
    class Host:
        def mode(self): return mode
        def enable(self): events.append('arm')
        def disable(self): events.append('disarm')
    s.toggle(dialog, Host(), lambda:False, events.append, lambda:True)
    assert len(dialog.questions) == 1
    assert events == ([] if not yes else ['arm', True] if mode == 'stock' else [True])
    assert ('可撤销' in dialog.questions[0][1]) == (mode == 'stock')
    assert dialog.questions[0][2:] == ('取消', '开启')
    assert s.glass_host.toggle_dialog_copy(mode, cjk=False)[2:] == ('Cancel', 'Enable')
    s.toggle(dialog, Host(), lambda:True, events.append, lambda:True)
    assert len(dialog.questions) == 1 and events[-2:] == [False, 'disarm']


def test_profile_or_support_changing_during_prompt_cannot_enable():
    for current, modes in (([True,False], ['stock']), ([True,True], ['stock','material'])):
        host = type('Host', (), {'mode': lambda _:modes.pop(0)})()
        s.toggle(Dialog(True), host, lambda:False, pytest.fail, lambda:current.pop(0))


def test_failed_arm_never_changes_skin():
    class Host:
        def mode(self): return 'stock'
        def enable(self): raise OSError('full')
    with pytest.raises(OSError):
        s.toggle(Dialog(True), Host(), lambda:False, pytest.fail, lambda:True)


def test_owned_files_are_exclusive_revocable_and_match_shipped_guard(tmp_path, monkeypatch):
    monkeypatch.setattr(s.HostOptics,'storage',tmp_path)
    monkeypatch.setattr(s,'coreelec',lambda:True)
    host = s.HostOptics(True)
    monkeypatch.setattr(host,'available',lambda:True)
    host.enable()
    assert host.drop.read_bytes() == s.UNIT
    assert hashlib.sha256(host.snapshot.read_bytes()).hexdigest() == s.GUARD_HASH
    host.enable()
    host.disable()
    assert not host.drop.exists() and not host.snapshot.exists()
    host.drop.write_text('administrator')
    with pytest.raises(ValueError):
        host.enable()
    host.disable()
    assert host.drop.read_text() == 'administrator'
    assert b'ExecStartPre=-' in s.UNIT and b'--opt-in' in s.UNIT


@pytest.fixture
def owned(tmp_path, monkeypatch):
    from bobbi_platform import ce_glass_units as units
    from bobbi_platform import paths
    monkeypatch.setattr(paths, 'profile_root', lambda: Path('/storage/.kodi/userdata/addon_data/script.module.bobbi.platform'))
    monkeypatch.setattr(s, 'coreelec', lambda: True)
    monkeypatch.setattr(s.HostOptics, 'storage', tmp_path)
    monkeypatch.setattr(s.HostOptics, 'available', lambda self: self.inspect_dropins()['available'])
    monkeypatch.setattr(s.HostOptics, 'systemctl_runner', staticmethod(lambda cmd: True))
    host = s.HostOptics(True)
    host.journal.parent.mkdir(parents=True)
    host.journal.write_text(json.dumps(dict(schema=1, tx='a'*32, phase='complete', sequence=2,
        items=[dict(id='script.module.bobbi.platform', had_old=True)])))
    host.pref = host.journal.parent.parent / s.SKIN / 'settings.xml'
    host.pref.parent.mkdir()
    host.pref.write_text('<settings><setting id="BobbiLiquidGlassEnabled">true</setting></settings>')
    host.drop.parent.mkdir(parents=True)
    host.drop.write_bytes(s.OLD_UNITS[units.CE2284_HASH])
    return host


@pytest.mark.parametrize('old,consent,eligible,changed', [(True, True, True, True), (False, True, True, False), (True, False, True, False), (True, True, False, False)])
@pytest.mark.parametrize('old_unit', tuple(s.OLD_UNITS.values()))
def test_upgrade_only_refreshes_previously_owned_opt_in(owned, monkeypatch, old, consent, eligible, changed, old_unit):
    monkeypatch.setattr(s.HostOptics, 'available', lambda self: eligible)
    monkeypatch.setattr(s.boot, 'opted_in', lambda _: consent)
    host = owned
    original = old_unit if old else b'local owner'
    host.drop.write_bytes(original)
    s.refresh_owned()
    assert host.drop.read_bytes() == (s.UNIT if changed else original)
    assert host.snapshot.exists() == changed


@pytest.mark.parametrize('case', [
    'first', 'auto', 'disabled', 'child', 'stale_tx', 'pending', 'other', 'removed', 'busy', 'same', 'edited',
])
def test_background_upgrade_never_enrolls_or_overrides(owned, monkeypatch, case):
    state = json.loads(owned.journal.read_bytes())
    if case == 'first':
        state['items'][0]['had_old'] = False
    elif case == 'pending':
        state['phase'] = 'activation_pending'
    elif case == 'auto':
        owned.pref.write_text('<settings><setting id="BobbiLiquidGlassAuto">true</setting></settings>')
    elif case == 'disabled':
        owned.pref.write_text('<settings><setting id="BobbiLiquidGlassEnabled">false</setting></settings>')
    elif case == 'child':
        monkeypatch.setattr(s, '_is_master_profile', lambda: False)
    elif case == 'other':
        (owned.drop.parent / '99-admin.conf').write_bytes(b'[Service]\nExecStart=/bin/false\n')
    elif case == 'removed':
        owned.drop.unlink()
    elif case == 'same':
        owned.drop.write_bytes(s.UNIT)
        monkeypatch.setattr(s.HostOptics, 'available', lambda _: pytest.fail('Unnecessary host scan'))
    elif case == 'edited':
        owned.drop.write_bytes(owned.drop.read_bytes() + b'# administrator')
    owned.journal.write_text(json.dumps(state))
    before = owned.drop.read_bytes() if owned.drop.exists() else None
    assert not s.refresh_owned(tx=('b' if case == 'stale_tx' else 'a') * 32, current=lambda: case != 'busy')
    assert (owned.drop.read_bytes() if owned.drop.exists() else None) == before
    assert not owned.snapshot.exists()


@pytest.mark.parametrize('case', ['stopped', 'opt_out', 'removed', 'replaced', 'disk_error'])
def test_late_change_or_failed_publication_preserves_exact_unit(owned, monkeypatch, case):
    previous = owned.drop.read_bytes()
    active = [True]
    write = s.glass_host._atomic_write_json

    def disk_error(*_):
        raise OSError('full')

    def interrupt(path, receipt):
        write(path, receipt)
        if receipt['stage'] != 'quarantine_85':
            return
        if case == 'removed':
            owned.drop.unlink()
        elif case == 'replaced':
            owned.drop.write_bytes(b'local owner')
        elif case == 'stopped':
            active[0] = False
        elif case == 'opt_out':
            owned.pref.unlink()
        else:
            monkeypatch.setattr(s.os, 'replace', disk_error)
    monkeypatch.setattr(s.glass_host, '_atomic_write_json', interrupt)
    with pytest.raises((ValueError, OSError)):
        s.refresh_owned(current=lambda: active[0])
    if case == 'removed':
        assert not owned.drop.exists()
    else:
        assert owned.drop.read_bytes() == (b'local owner' if case == 'replaced' else previous)


@pytest.mark.parametrize('case', ['after_replace', 'reload_failed', 'removed_after_failure'])
def test_retry_only_pending_owned_reload(owned, monkeypatch, case):
    attempts = []

    def reload(cmd):
        attempts.append(cmd)
        return case == 'after_replace' or len(attempts) > 1
    monkeypatch.setattr(s.HostOptics, 'systemctl_runner', staticmethod(reload))

    def refresh():
        return s.refresh_owned(current=lambda: True)

    if case == 'after_replace':
        write = s.glass_host._atomic_write_json
        def crash(path, receipt):
            if receipt['stage'] == 'publish_86':
                raise OSError('interrupted before receipt')
            write(path, receipt)
        with monkeypatch.context() as mp:
            mp.setattr(s.glass_host, '_atomic_write_json', crash)
            with pytest.raises(OSError):
                refresh()
    else:
        assert refresh() is False
    assert owned.drop.read_bytes() == s.UNIT
    if case == 'removed_after_failure':
        owned.drop.unlink()
        assert not refresh() and not owned.drop.exists() and len(attempts) == 1
        return
    assert refresh() is True
    assert refresh() is None
    assert len(attempts) == (1 if case == 'after_replace' else 2)


def test_guard_requires_explicit_persisted_preference(tmp_path):
    settings=tmp_path/'addon_data/skin.bobbi.cinema/settings.xml'
    settings.parent.mkdir(parents=True)
    assert not s.boot.opted_in(tmp_path)
    for xml, expected in [('',False), ('<settings/>',False),
        ('<settings><setting id="BobbiGlassPrerendered">false</setting></settings>',False),
        ('<settings><setting id="bobbiliquidglassenabled">false</setting></settings>',False),
        ('<settings><setting id="bobbiliquidglassenabled">true</setting></settings>',True)]:
        settings.write_text(xml)
        assert s.boot.opted_in(tmp_path) == expected


def test_positive_switch_is_the_only_skin_action_and_is_not_run_on_load():
    folder=ROOT/'addons/skin.bobbi.cinema/1080p'
    skin=ET.parse(folder/'SkinSettings.xml')
    row=next(c for c in skin.iter('include') if c.findtext("param[@name='id']")=='9106')
    assert row.findtext("param[@name='setting']")==s.SETTING and row.findtext("param[@name='glass']")=='true'
    control=ET.parse(folder/'Includes_Dialogs.xml').find("include[@name='SkinToggle']/definition/control")
    assert [(a.get('condition'),a.text) for a in control.findall('onclick')][:2] == [
        ('!$PARAM[glass]', 'Skin.ToggleSetting($PARAM[setting])'),
        ('$PARAM[glass]', 'RunScript(script.bobbi.setup,liquid_glass)')]
    for xml in [*folder.glob('*.xml'),*(ROOT/'addons/plugin.video.bobbi/resources/skins/Default/1080i').glob('*.xml')]:
        raw=xml.read_text(encoding='utf-8')
        assert 'BobbiGlassPrerendered' not in raw and 'Skin.SetBool(BobbiLiquidGlassEnabled)' not in raw
