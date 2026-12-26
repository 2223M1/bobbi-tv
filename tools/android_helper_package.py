"""Pinned standalone Android companion. Kodi is installed by its own distributor."""
import hashlib
from io import BytesIO
from pathlib import Path, PurePosixPath
import re
import stat
from xml.etree import ElementTree as ET
from zipfile import ZipFile


def repository_archive(root):
    """Select by the published stable index, never by guessing the newest ZIP."""
    repo = Path(root) / 'repository/stable'
    entries = ET.parse(repo / 'addons.xml').findall("./addon[@id='repository.bobbi']")
    if len(entries) != 1 or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', entries[0].get('version', '')):
        raise ValueError('Missing or ambiguous stable Kodi repository')
    version = entries[0].get('version')
    filename = 'repository.bobbi-' + version + '.zip'
    path = repo / 'repository.bobbi' / filename
    sidecar = path.with_suffix('.zip.sha256')
    if path.is_symlink() or sidecar.is_symlink() or path.stat().st_size > 1024 ** 2:
        raise ValueError('Unsafe repository archive')
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != sidecar.read_text(encoding='ascii').strip():
        raise ValueError('Stable Kodi repository checksum mismatch')
    with ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        if (sum(file.file_size for file in files) > 4 * 1024 ** 2
                or len(files) != len(set(archive.namelist()))
                or any(stat.S_ISLNK(file.external_attr >> 16) or not re.fullmatch(
                    r'repository\.bobbi/(?:addon\.xml|resources/language/resource\.language\.[a-z0-9_-]+/strings\.po)',
                    file.filename) for file in files)):
            raise ValueError('Expected a metadata-only repository add-on')
        metadata = ET.fromstring(archive.read('repository.bobbi/addon.xml'))
        if (metadata.get('id') != 'repository.bobbi' or metadata.get('version') != version
                or metadata.find("./extension[@point='xbmc.addon.repository']") is None):
            raise ValueError('Repository add-on identity differs from the stable index')
    return filename, data


def check_layout(archive, lock, root):
    """Only the two independently pinned local torrent executables belong in lib/."""
    expected = {'lib/' + abi + '/libbobbi_torrserver.so' for abi in lock['engine']['binaries']}
    names = set()
    for member in archive.infolist():
        name = member.filename
        path = PurePosixPath(name)
        if (not path.parts or path.is_absolute() or '..' in path.parts or path.as_posix() != name.rstrip('/')
                or '\\' in name or ':' in name or name.casefold() in names
                or stat.S_ISLNK(member.external_attr >> 16) or name != member.orig_filename):
            raise ValueError('Unsafe Android companion member')
        names.add(name.casefold())
        if member.is_dir() or name in expected or name == 'assets/repository.bobbi.zip':
            continue
        lower = name.casefold()
        if (lower.startswith(('lib/', 'assets/kodi/', 'assets/xbmc/', 'assets/system/', 'assets/addons/'))
                or lower.endswith(('.so', '.apk', '.zip', '.exe', '.patch', '/kodi.bin'))):
            raise ValueError('Unexpected native code or Kodi image in Android helper')
        with archive.open(member) as stream:
            if stream.read(4).startswith((b'\x7fELF', b'MZ', b'PK\x03\x04')):
                raise ValueError('Unexpected embedded executable in Android helper')
    if not expected.issubset(archive.namelist()):
        raise ValueError('Android helper engine ABI is missing')
    name = 'assets/repository.bobbi.zip'
    if name not in archive.namelist() or archive.getinfo(name).file_size > 1024 ** 2:
        raise ValueError('Missing or oversized companion repository')
    if archive.read(name) != repository_archive(root)[1]:
        raise ValueError('Bundled repository differs from the stock Kodi installer')
