"""CoreELEC USB partitions. List mounts, never walk content or run a command from a label."""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat

from .environment import coreelec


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
        return self.path.rsplit('/', 1)[1] + '  ·  ' + self.source[5:]


_FILESYSTEMS = frozenset(('vfat', 'exfat', 'ext2', 'ext3', 'ext4', 'ntfs', 'ntfs3',
                          'fuseblk', 'hfsplus', 'xfs', 'btrfs'))
_DISK = re.compile(r'/dev/(sd[a-z]{1,2})[0-9]{0,3}')
_LIMIT = 1024 * 1024


def _usb_identity(source, path, device, filesystem):
    """Require real USB ancestry as well as a live block node and matching mount."""
    try:
        block = (Path('/sys/class/block') / source[5:]).resolve(strict=True)
        if not any(re.fullmatch(r'usb[0-9]+', part) for part in block.parts):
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
        if not re.fullmatch('/var/media/[^/]+', path):
            protected.add(disk[1])
            continue
        label = path.rsplit('/', 1)[1]
        if (root != '/' or filesystem not in _FILESYSTEMS or len(label) > 128
                or not re.fullmatch(r'[0-9]+:[0-9]+', device) or not mount_id.isdecimal()
                or not label.isprintable() or label.strip() in ('', '.', '..')
                or any(c in label for c in '\\|$[]')):
            continue
        candidates.append((disk[1], mount_id, path, source, device, filesystem))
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
    title = t('安全弹出 USB 分区', 'Eject USB partition')
    if not host.can_manage_device():
        dialog.ok(title, t('请先停止播放，并在已解锁的主档案中操作。', 'Stop playback and use an unlocked master profile.'))
        return
    if not dialog.yesno(title, volume.label + '\n' + t(
            '请先结束所有读写。仅卸载这个分区，盘内文件和片库入口保留。',
            'Finish all transfers first. Only this partition will be unmounted. Files and library entries are kept.'),
            t('取消', 'Cancel'), t('弹出', 'Eject')):
        return
    if not host.can_manage_device() or volume not in discover() or not host.can_manage_device():
        raise ValueError('USB_CHANGED')
    _unmount(volume.path)
    # A disappearing sysfs node, a failed mount-table read or a changed mount
    # is not proof of success. Check the raw table, including non-USB mounts.
    text = _mounts()
    if not text:
        raise ValueError('UNCONFIRMED_EJECT')
    for line in text.splitlines():
        before, sep, after = line.partition(' - ')
        fields, tail = before.split(), after.split()
        if (not sep or len(fields) < 6 or len(tail) < 3 or fields[4].replace(r'\040', ' ') == volume.path
                or fields[0] == volume.mount_id or tail[1] == volume.source):
            raise ValueError('UNCONFIRMED_EJECT')
    if host.current():
        dialog.ok(title, t('已卸载这个分区。请确认同一设备的其他分区也已卸载后再拔盘。',
                           'Partition unmounted. Unmount all other partitions on this device before unplugging.'))


def _add(dialog, volume, store, current, confirm_folder):
    from .libraries import vfs_source
    from .i18n import tr

    def verify():
        if not current() or volume not in discover() or not current():
            raise ValueError('USB_CHANGED')

    verify()
    if any(source.location == volume.path + '/' for source in store.sources(kind='vfs')):
        dialog.ok(tr(None, '已在资料库中', 'Already in library'), volume.label)
        return False
    name = dialog.input(tr(None, '给这个片库起名', 'Name this library'), defaultt=volume.path.rsplit('/', 1)[1][:80])
    if not name or not current():
        return False
    return confirm_folder(dialog, store, vfs_source(name, volume.path), current=verify)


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
    title = t('USB 存储', 'USB storage')
    try:
        volumes = discover()
        if not host.current():
            return
        if not volumes:
            dialog.ok(title, t('未发现可操作的 USB 分区。仍可从资料库手动浏览目录。',
                               'No eligible USB partitions. You can still browse folders in Library.'))
            return
        choice = dialog.select(title, [v.label for v in volumes])
        if not 0 <= choice < len(volumes) or not host.current():
            return
        volume = volumes[choice]
        action = dialog.select(volume.label, [t('添加到资料库', 'Add to library'), t('安全弹出', 'Eject safely')])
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
            dialog.ok(title, t('操作未确认，请勿拔盘。检查档案权限、挂载和读写状态后重试。',
                               'Unconfirmed. Do not unplug. Check permissions, mounts and file activity before retrying.'))
