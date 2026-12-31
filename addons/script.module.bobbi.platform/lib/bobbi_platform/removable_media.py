"""CoreELEC USB partitions. List mounts, never walk content or run a command from a label."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from .environment import coreelec
from .i18n import toast


@dataclass(frozen=True)
class Volume:
    mount_id: str
    path: str
    source: str
    device: str
    filesystem: str
    generation: tuple

    @property
    def label(self):
        return self.path.rsplit('/', 1)[1].replace('[', '［').replace(']', '］') + '  ·  ' + self.source[5:]


_FILESYSTEMS = frozenset(('vfat', 'exfat', 'ext2', 'ext3', 'ext4', 'ntfs', 'ntfs3',
                          'fuseblk', 'hfsplus', 'xfs', 'btrfs'))
_DISK = re.compile(r'/dev/(?:(sd[a-z]{1,2})[0-9]{0,3}|(mmcblk[0-9]+)(?:p[0-9]{1,3})?)')
_LIMIT = 1024 * 1024


def _usb_identity(source, path, device, filesystem):
    """Require real USB ancestry as well as a live block node and matching mount."""
    try:
        block = (Path('/sys/class/block') / source[5:]).resolve(strict=True)
        if source.startswith('/dev/mmcblk'):
            # eMMC reports MMC, never SD. Never expose soldered or system media.
            disk = re.fullmatch(r'/dev/(mmcblk[0-9]+)(?:p[0-9]+)?', source)
            if not disk or (Path('/sys/class/block') / disk[1] / 'device/type').read_text().strip() != 'SD':
                return None
        elif not any(re.fullmatch(r'usb[0-9]+', part) for part in block.parts):
            return None
        node = os.lstat(source)
        mount = os.lstat(path)
        if not stat.S_ISBLK(node.st_mode) or not stat.S_ISDIR(mount.st_mode):
            return None
        if '{}:{}'.format(os.major(mount.st_dev), os.minor(mount.st_dev)) != device:
            return None
        if filesystem not in ('fuseblk', 'btrfs') and mount.st_dev != node.st_rdev:
            return None
        return (block.as_posix(), block.stat().st_ino, node.st_rdev, node.st_ino, mount.st_ino)
    except (RuntimeError, ValueError, OSError):
        return None


def parse_volumes(text, identify):
    """Limit actions to direct, unambiguous USB mounts. Never offer a system disk."""
    if len(text.encode('utf-8')) > _LIMIT:
        raise ValueError('MOUNT_TABLE_TOO_LARGE')
    candidates = []
    protected = set()
    paths = []
    devices = []
    for line in text.splitlines():
        before, sep, after = line.partition(' - ')
        fields, tail = before.split(), after.split()
        if not sep or len(fields) < 6 or len(tail) < 3:
            raise ValueError('INVALID_MOUNT_TABLE')
        mount_id, _, device, root, path = fields[:5]
        path = path.replace(r'\040', ' ')
        filesystem, source = tail[:2]
        paths.append(path)
        devices.append(source)
        disk = _DISK.fullmatch(source)
        if not disk:
            continue
        physical = disk[1] or disk[2]
        if not re.fullmatch('/var/media/[^/]+', path):
            protected.add(physical)
            continue
        label = path.rsplit('/', 1)[1]
        if (root != '/' or filesystem not in _FILESYSTEMS or len(label) > 128
                or not re.fullmatch(r'[0-9]+:[0-9]+', device) or not mount_id.isdecimal()
                or not label.isprintable() or label.strip() in ('', '.', '..')
                or any(c in label for c in '\\|$') or re.search(r'\[/?(?:CR|COLOR|B|I|UPPERCASE)\b', label, re.I)):
            continue
        candidates.append((physical, mount_id, path, source, device, filesystem))
        if len(candidates) > 32:
            raise ValueError('TOO_MANY_MOUNTS')
    result = []
    for disk, mount_id, path, source, device, filesystem in candidates:
        if (disk in protected or paths.count(path) != 1 or devices.count(source) != 1
                or any(entry.startswith(path + '/') for entry in paths)):
            continue
        generation = identify(source, path, device, filesystem)
        if generation is not None:
            result.append(Volume(mount_id, path, source, device, filesystem, generation))
    return tuple(sorted(result, key=lambda item: item.path))


def _mounts():
    if not coreelec():
        return ''
    with open('/proc/self/mountinfo', 'rb') as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError('MOUNT_TABLE_TOO_LARGE')
    return data.decode('utf-8')


def discover():
    return parse_volumes(_mounts(), _usb_identity)


def _unmount(path):
    # EjectTray operates optical drives. Use one normal Linux unmount, refusing
    # symlinks and busy mounts. No force, lazy detach, shell or power-off.
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        unmount = libc.umount2
    except (AttributeError, ImportError):
        raise OSError('UNMOUNT_UNAVAILABLE') from None
    unmount.argtypes = (ctypes.c_char_p, ctypes.c_int)
    unmount.restype = ctypes.c_int
    umount_nofollow = 8
    if unmount(os.fsencode(path), umount_nofollow):
        raise OSError(ctypes.get_errno(), 'USB_MOUNT_BUSY_OR_DENIED')


def _eject(dialog, host, volume):
    t = host.text
    title = t('安全推出', 'Eject safely')
    if not host.can_eject(volume.path):
        dialog.ok(title, t('请停止使用此存储设备并解锁主档案。', 'Stop using this drive and unlock the master profile.'))
        return
    if volume not in discover() or not host.can_eject(volume.path):
        raise ValueError('USB_CHANGED')
    _unmount(volume.path)
    if host.current():
        toast(dialog, title, t('已推出', 'Ejected'))


def _add(dialog, volume, store, current, confirm_folder):
    from .libraries import vfs_source
    from .i18n import tr

    def verify():
        if not current() or volume not in discover() or not current():
            raise ValueError('USB_CHANGED')

    verify()
    if any(source.location == volume.path + '/' for source in store.sources(kind='vfs')):
        toast(dialog, tr(None, '已在资料库中', 'Already in library'), volume.label)
        return False
    name = dialog.input(tr(None, '资料库名称', 'Name this library'), defaultt=volume.label.rsplit('  ·  ', 1)[0][:80])
    if not name or not current():
        return False
    source = vfs_source(name, volume.path)
    verify()
    store.save(source)
    if current():
        toast(dialog, tr(None, '已添加到资料库', 'Added to library'), source.name)
    return True


def offer(dialog, store, confirm_folder):
    """Prefer detected USB volumes in Add folder. None preserves the normal picker."""
    from .i18n import tr
    from .environment import DeviceSession
    try:
        volumes = discover()
    except (ValueError, OSError):
        return None
    if not volumes:
        return None
    host = DeviceSession()
    choice = dialog.select(tr(None, '选择媒体目录', 'Select media folder'),
                           [v.label for v in volumes] + [tr(None, '浏览其他目录…', 'Browse other folders…')])
    if not host.current():
        return False
    if choice == len(volumes):
        return None
    if not 0 <= choice < len(volumes):
        return False
    if store.path != host.binding.root() / 'libraries.sqlite3' or not host.writable():
        return False
    return _add(dialog, volumes[choice], store, host.writable, confirm_folder)


def show(dialog, host, confirm_folder):
    t = host.text
    title = t('USB 和 SD 卡', 'USB and SD cards')
    try:
        volumes = discover()
        if not host.current():
            return
        if not volumes:
            dialog.ok(title, t('请插入 USB 设备或 SD 卡。',
                               'Connect a USB drive or SD card.'))
            return
        choice = dialog.select(title, [v.label for v in volumes])
        if not 0 <= choice < len(volumes) or not host.current():
            return
        volume = volumes[choice]
        action = dialog.select(volume.label, [t('添加到资料库', 'Add to library'), t('安全推出', 'Eject safely')])
        if not host.current():
            return
        if action == 1:
            _eject(dialog, host, volume)
        elif action == 0:
            from .libraries import ProfileRegistryGate
            if not host.writable():
                raise ValueError('PROFILE_LOCKED')
            store = ProfileRegistryGate.for_binding(host.binding).open()
            try:
                _add(dialog, volume, store, host.writable, confirm_folder)
            finally:
                store.close()
    except (OSError, RuntimeError, ValueError):
        if host.current():
            dialog.ok(title, t('请检查设备连接和使用状态后重试。',
                               'Check the drive connection and close open files.'))
