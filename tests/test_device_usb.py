"""No actual disk, mount or syscall. Isolate the kernel seam and use the real profile registry."""
import ctypes
import errno
from types import SimpleNamespace
import stat

import pytest

from bobbi_platform import environment, library_ui, removable_media as usb
from bobbi_platform.libraries import Registry
from device_rig import device


SYSTEM = '15 0 179:2 / /storage rw - ext4 /dev/mmcblk0p2 rw\n'
USB = '91 1 8:1 / /var/media/My\\040Movies rw - ext4 /dev/sda1 rw\n'
OTHER = '92 1 8:2 / /var/media/Second rw - vfat /dev/sda2 rw\n'


@pytest.fixture
def mounts(monkeypatch):
    state = SimpleNamespace(table=SYSTEM + USB, generation=(1, 2), calls=[], response=SYSTEM)

    def unmount(path):
        state.calls.append(path)
        if isinstance(state.response, Exception):
            raise state.response
        state.table = state.response
    monkeypatch.setattr(environment, 'coreelec', lambda: True)
    monkeypatch.setattr(usb, '_mounts', lambda: state.table)
    monkeypatch.setattr(usb, '_usb_identity', lambda *args: state.generation)
    monkeypatch.setattr(usb, '_unmount', unmount)
    return state


def test_discovery_uses_mount_identity_without_touching_media(mounts):
    mounts.table += OTHER
    assert [volume.path for volume in usb.discover()] == ['/var/media/My Movies', '/var/media/Second']
    item = usb.discover()[0]
    assert item.source == '/dev/sda1' and item.device == '8:1' and item.mount_id == '91'
    assert not mounts.calls
    mounts.generation = None
    assert not usb.discover()


@pytest.mark.parametrize('bad', [
    USB.replace('/var/media/', '/storage/'), USB.replace('/var/media/', '/flash/'),
    USB.replace('/var/media/', '/var/media/../'), USB.replace('My\\040Movies', '..'),
    USB.replace('My\\040Movies', 'BAD[CR]'), USB.replace('My\\040Movies', 'BAD\\012LABEL'),
    USB.replace('My\\040Movies', 'BAD|cmd'), USB.replace('My\\040Movies', 'movie$info'),
    USB.replace('sda1', 'mmcblk0p2'), USB.replace('sda1', 'loop0'), USB.replace('sda1', '../sdb2'),
    USB.replace('ext4', 'nfs'), USB.replace('ext4', 'cifs'), USB.replace('ext4', 'fuse.clouddrive'),
    USB.replace('/ /var/', '/bind /var/'), USB.replace('8:1', '8:?'), USB + USB,
    USB + OTHER.replace('/var/media/Second', '/storage'), USB + OTHER.replace('/var/media/Second', '/flash'),
    USB + OTHER.replace('Second', 'My\\040Movies').replace('sda2', 'sdb2'),
    USB + OTHER.replace('Second', 'My\\040Movies/sub').replace('sda2', 'sdb2'),
    USB + OTHER.replace('sda2', 'sda1'),
])
def test_no_system_disks_bind_mounts_ambiguous_paths_cloud_or_unsafe_labels_are_ever_offered(mounts, bad):
    mounts.table = SYSTEM + bad
    assert not usb.discover() and not mounts.calls


@pytest.mark.parametrize('bad', ['truncated', 'x' * (1024 * 1024 + 1), USB * 33],
                         ids=['truncated', 'oversized', 'too-many-volumes'])
def test_bad_or_large_mount_table_is_not_an_empty_disk(bad):
    with pytest.raises(ValueError):
        usb.parse_volumes(bad, lambda *_: (1,))


def test_setup_usb_eject_rechecks_identity_and_never_writes_kodi_settings(device, mounts):
    device.dialog.choices = ['USB 和 SD 卡', 0, '安全推出']
    device.run('device_tools')
    assert mounts.calls == ['/var/media/My Movies']
    assert '已推出' in repr(device.dialog.events)
    assert not device.settings_written and not device.commands and not device.writes
    assert not list(device.master.iterdir())


@pytest.mark.parametrize('change', ['cancel', 'profile', 'guest', 'locked', 'playback', 'abort', 'disconnected',
                                    'different_block', 'different_mount', 'remounted', 'alias'])
def test_eject_is_blocked_after_any_stale_confirmation(device, mounts, change):
    if change == 'guest':
        device.profile = device.other

    def confirm():
        if change == 'profile':
            device.profile = device.other
        elif change == 'locked':
            device.locked = True
        elif change == 'playback':
            device.playing = True
        elif change == 'abort':
            device.aborted = True
        elif change == 'disconnected':
            mounts.table = SYSTEM
        elif change == 'different_block':
            mounts.table = SYSTEM + USB.replace('sda1', 'sdb1')
        elif change == 'different_mount':
            mounts.table = SYSTEM + USB.replace('91 1', '92 1')
        elif change == 'remounted':
            mounts.generation = (3, 4)
        elif change == 'alias':
            mounts.table += OTHER.replace('sda2', 'sda1')
        return change != 'cancel'

    device.dialog.choices = ['USB 和 SD 卡', 0, lambda: 1 if confirm() else -1]
    device.run('device_tools')
    assert not mounts.calls and '已推出' not in repr(device.dialog.events)


@pytest.mark.parametrize('response', [
    SYSTEM + USB, SYSTEM + USB.replace('91 1', '99 1'), SYSTEM + USB.replace('sda1', 'sdb2'), '',
    SYSTEM + 'invalid', PermissionError('PRIVATE'), OSError(errno.EBUSY, 'PRIVATE'),
])
def test_failed_or_unconfirmed_eject_never_prompts_unplug(device, mounts, response):
    mounts.response = response
    device.dialog.choices = ['USB 和 SD 卡', 0, '安全推出']
    device.run('device_tools')
    assert len(mounts.calls) == 1
    assert 'PRIVATE' not in repr(device.dialog.events)
    assert ('已推出' in repr(device.dialog.events)) == (not isinstance(response, Exception))
    assert not any(e[0] == 'confirm' for e in device.dialog.events)


def test_normal_non_forced_no_follow_unmount_only_with_mocked_libc(monkeypatch):
    calls = []

    def syscall(path, flags):
        calls.append((path, flags))
        return -1
    monkeypatch.setattr(ctypes, 'CDLL', lambda *args, **kwargs: SimpleNamespace(umount2=syscall))
    monkeypatch.setattr(ctypes, 'get_errno', lambda: errno.EBUSY)
    with pytest.raises(OSError) as caught:
        usb._unmount('/var/media/Fake test')
    assert caught.value.errno == errno.EBUSY and calls == [(b'/var/media/Fake test', 8)]


@pytest.mark.parametrize('fault', ['internal', 'symlink', 'device-swap', 'wrong-block', 'not-block', None])
def test_kernel_identity_requires_usb_ancestry_a_real_block_device_and_current_mount(monkeypatch, fault):
    class Block:
        def __truediv__(self, name):
            assert name == 'sda1'
            return self

        def resolve(self, strict):
            assert strict
            self.parts = ('devices', 'ata1' if fault == 'internal' else 'usb1', 'block', 'sda1')
            return self

        def stat(self):
            return SimpleNamespace(st_ino=77)

        def as_posix(self):
            return '/'.join(self.parts)

    def node(path):
        if path == '/dev/sda1':
            return SimpleNamespace(st_mode=stat.S_IFREG if fault == 'not-block' else stat.S_IFBLK,
                                   st_rdev=3 if fault == 'wrong-block' else 2, st_ino=89)
        assert path == '/var/media/Disk'
        return SimpleNamespace(st_mode=stat.S_IFLNK if fault == 'symlink' else stat.S_IFDIR, st_dev=2, st_ino=91)

    monkeypatch.setattr(usb, 'Path', lambda _: Block())
    monkeypatch.setattr(usb, 'os', SimpleNamespace(lstat=node, major=lambda _: 8,
                                                   minor=lambda _: 2 if fault == 'device-swap' else 1))
    identity = usb._usb_identity('/dev/sda1', '/var/media/Disk', '8:1', 'ext4')
    if fault is None:
        assert identity == ('devices/usb1/block/sda1', 77, 2, 89, 91)
    else:
        assert identity is None


def test_device_and_library_add_are_the_same_local_source_and_do_not_duplicate(device, mounts):
    device.dialog.choices = ['USB 和 SD 卡', 0, '添加到资料库']
    device.run('device_tools')
    path = device.master / 'addon_data/script.module.bobbi.platform/libraries.sqlite3'
    store = Registry(path)
    try:
        (source,) = store.sources()
        assert source.location == '/var/media/My Movies/' and source.name == 'My Movies'
        assert not source.password and not source.username
        device.dialog.choices = [0]
        assert not library_ui.add_source(device.dialog, object(), store, kind_key='folder')
        assert '已在资料库中' in repr(device.dialog.events) and len(store.sources()) == 1
        assert not mounts.calls
    finally:
        store.close()


def test_library_manual_picker_survives_absent_or_invalid_mounts_and_user_opt_out(device, mounts, tmp_path):
    store = Registry(tmp_path / 'registry.sqlite3')
    try:
        for i, table in enumerate((SYSTEM, 'malformed', SYSTEM + USB)):
            mounts.table = table
            called = []
            device.dialog.browse = lambda *args: called.append(args) or f'/tmp/Manual{i}'
            device.dialog.choices = ['浏览其他目录']
            assert library_ui.add_source(device.dialog, object(), store, kind_key='folder')
            assert len(called) == 1
        assert len(store.sources()) == 3 and not mounts.calls
    finally:
        store.close()


def test_inflight_usb_replacement_never_registers_a_new_device_under_the_old_label(device, mounts):
    device.dialog.choices = ['USB 和 SD 卡', 0, '添加到资料库']
    device.dialog.input = lambda *a, **kw: setattr(mounts, 'generation', (6, 7)) or 'Replacement'
    device.run('device_tools')
    path = device.master / 'addon_data/script.module.bobbi.platform/libraries.sqlite3'
    store = Registry(path)
    try:
        assert not store.sources()
        assert not mounts.calls and '请检查设备' in repr(device.dialog.events)
    finally:
        store.close()


def test_add_folder_never_writes_an_old_profiles_registry_after_a_switch(device, mounts):
    path = device.master / 'addon_data/script.module.bobbi.platform/libraries.sqlite3'
    store = Registry(path)
    try:
        device.profile = device.other
        device.dialog.choices = [0]
        assert not library_ui.add_source(device.dialog, object(), store, kind_key='folder')
        assert not store.sources()
        device.profile = device.master
        device.dialog.choices = [0]
        assert library_ui.add_source(device.dialog, object(), store, kind_key='folder')
        assert store.sources()[0].location == '/var/media/My Movies/'
        assert not mounts.calls
    finally:
        store.close()


def test_removable_sd_and_common_labels_but_never_system_partition(mounts):
    mounts.table += USB.replace('sda1', 'mmcblk1p1').replace('My\\040Movies', '[4K]电影')
    assert [v.path for v in usb.discover()] == ['/var/media/My Movies', '/var/media/[4K]电影']
    assert '[' not in usb.discover()[-1].label
    mounts.table += OTHER.replace('sda2', 'mmcblk1p2').replace('/var/media/Second', '/flash')
    assert [v.source for v in usb.discover()] == ['/dev/sda1']


@pytest.mark.parametrize('item,allowed', [('/var/media/My Movies/a.mkv', False), ('/var/media/Other/a.mkv', True)])
def test_only_related_playback_blocks_eject(device, mounts, monkeypatch, item, allowed):
    import xbmc
    device.playing = True
    monkeypatch.setattr(xbmc, 'Player', lambda: SimpleNamespace(isPlaying=lambda: True, getPlayingFile=lambda: item))
    device.dialog.choices = ['USB 和 SD 卡', 0, '安全推出']
    device.run('device_tools')
    assert bool(mounts.calls) == allowed and not device.commands


@pytest.mark.parametrize('card', ['SD', 'MMC', 'SDIO', ''])
def test_sd_requires_removable_card_not_embedded_flash(monkeypatch, tmp_path, card):
    block = tmp_path / 'mmcblk1'
    part = tmp_path / 'mmcblk1p1'
    (block / 'device').mkdir(parents=True)
    part.mkdir()
    (block / 'device/type').write_text(card)
    monkeypatch.setattr(usb, 'Path', lambda _: tmp_path)
    monkeypatch.setattr(usb, 'os', SimpleNamespace(major=lambda _: 179, minor=lambda _: 1,
        lstat=lambda path: SimpleNamespace(st_mode=stat.S_IFBLK if path.startswith('/dev/') else stat.S_IFDIR,
                                           st_rdev=2, st_dev=2, st_ino=1)))
    identity = usb._usb_identity('/dev/mmcblk1p1', '/var/media/Movies', '179:1', 'exfat')
    assert bool(identity) == (card == 'SD')
