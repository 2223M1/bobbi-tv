"""Build an optional Kodi ZIP from a trusted provider's local modules, without running them."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import zipfile

import serve_tvbox_spiders as service

ADDON = 'script.module.bobbi.spiders'
TOOLS = Path(__file__).resolve().parent
XML = """<?xml version="1.0" encoding="UTF-8"?>
<addon id="script.module.bobbi.spiders" name="Bobbi TV · 本机扩展" version="{version}" provider-name="Local">
  <requires><import addon="xbmc.python" version="3.0.1"/></requires>
  <extension point="xbmc.python.module" library="empty"/>
  <extension point="xbmc.addon.metadata">
    <summary lang="zh_CN">在独立进程中为波比 TV 提供本机站点</summary>
    <summary lang="en_GB">Local providers for Bobbi TV in separate processes</summary>
    <description lang="zh_CN">仅安装来自可信提供者的扩展。在我的媒体库中添加站点。</description>
    <description lang="en_GB">Install only trusted providers. Add their sites from My Library.</description>
    <platform>all</platform>
  </extension>
</addon>
"""


def build(folder, output, version):
    if not re.fullmatch(r'\d{1,5}\.\d{1,5}\.\d{1,5}', version):
        raise ValueError('Invalid version')
    files = {'addon.xml': XML.format(version=version).encode(), 'empty/.keep': b'',
             'worker.py': (TOOLS / 'tvbox_local_worker.py').read_bytes(),
             'serve_tvbox_spiders.py': (TOOLS / 'serve_tvbox_spiders.py').read_bytes(),
             'tvbox_module.mjs': (TOOLS / 'tvbox_module.mjs').read_bytes()}
    raw = (folder / 'registry.json').read_bytes()
    if len(raw) > service.MAX_BYTES:
        raise ValueError('Registry too large')
    registry = json.loads(raw, object_pairs_hook=service._unique)
    if (not isinstance(registry, dict) or set(registry) != {'sites'}
            or not isinstance(registry['sites'], dict) or not 1 <= len(registry['sites']) <= 128):
        raise ValueError('Expected a local registration table')
    files['lib/registry.json'] = raw
    sites = {}
    for key, row in registry['sites'].items():
        if service._text(key, 128) != key.strip() or not isinstance(row, dict):
            raise ValueError('Invalid entry')
        if set(row) - {'ext'} == {'adapter'}:
            adapter = row['adapter']
            if not service._ADAPTER.fullmatch(adapter) or '.' in adapter:
                raise ValueError('Use a local Python module and class')
            name = adapter.split(':')[0] + '.py'
            sites[key] = 'python'
        elif set(row) - {'ext'} == {'module'} and re.fullmatch(r'[A-Za-z0-9_-]+\.mjs', row['module']):
            name = row['module']
            sites[key] = 'node'
        else:
            raise ValueError('Unsupported adapter')
        module = folder / name
        if module.is_symlink() or not module.is_file() or module.stat().st_size > service.MAX_BYTES:
            raise ValueError('Missing or invalid module')
        files['lib/' + name] = module.read_bytes()
    if sum(map(len, files.values())) > 16 * 1024 * 1024:
        raise ValueError('Package too large')
    manifest = dict(schema=1, sites=sites, files={n:hashlib.sha256(v).hexdigest() for n,v in files.items()})
    files['sites.json'] = json.dumps(manifest,ensure_ascii=False,sort_keys=True).encode()
    if len(files['sites.json']) > 65536:
        raise ValueError('Manifest too large')
    path = output / (ADDON + '-' + version + '.zip')
    with zipfile.ZipFile(path, 'x') as archive:
        for name, data in files.items():
            archive.writestr(zipfile.ZipInfo(ADDON + '/' + name), data, compress_type=zipfile.ZIP_DEFLATED)
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('--output', type=Path, default=Path.cwd())
    parser.add_argument('--version', default='1.0.0')
    args = parser.parse_args()
    print(build(args.folder, args.output, args.version))
