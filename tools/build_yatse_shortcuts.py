"""Portable Yatse v5 commands and their exact Kodi JSON-RPC requests.

The community Built-In examples establish the envelope. The JSON-RPC field
layout follows the editor order and still requires Android import verification.
"""
import argparse
import json
from pathlib import Path
import sys
from uuid import NAMESPACE_URL, uuid5
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'addons/script.module.bobbi.platform/lib'))
try:
    from bobbi_platform.remote_commands import COMMANDS
finally:
    sys.path.pop(0)

DIRECTIONS = (('上', 'Up'), ('下', 'Down'), ('左', 'Left'), ('右', 'Right'))
GUIDE = """波比 TV · Yatse 可选快捷指令

在电视上打开「遥控器与设备」，连接 Yatse。使用 Kodi 的 HTTP 端口，默认 8080。
解压后用 Yatse 打开所需的 .yac 文件，再选择保存。
「上一集」和「下一集」使用与播放底栏相同的操作。打开剧集后可以直接切集。
如果无法导入，选择自定义 JSON-RPC 指令，填入下列方法和参数。
部分功能需要 Unlocker。方向键每次只选一种方式。免费客户端也可以浏览视频插件。

"""


def rpc(key, action):
    """Map only packaged, fixed operations. RunAddon on a video plugin opens a directory."""
    if action.startswith('ActivateWindow('):
        window, *params = action[15:-1].split(',')
        if not window.isalpha():
            raise ValueError('Only named Kodi windows can leave the device')
        return 'GUI.ActivateWindow', dict(window=window.lower(), **({'parameters': params} if params else {}))
    if action.startswith('Action('):
        return 'Input.ExecuteAction', dict(action=action[7:-1].lower())
    if action.startswith('RunPlugin('):
        return 'Addons.ExecuteAddon', dict(addonid='script.bobbi.setup', params=['remote', key])
    if action.startswith('RunScript('):
        script, *params = action[10:-1].split(',')
        return 'Addons.ExecuteAddon', dict(addonid=script, **({'params': params} if params else {}))
    raise ValueError('Unknown shortcut')


def shortcuts():
    for key, zh, en, action in COMMANDS:
        yield zh, en, action, *rpc(key, action)
    for zh, en in DIRECTIONS:
        yield '向' + zh, en, f'Action({en})', 'Input.' + en, {}


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def command(title, method, params, order):
    return dict(source='Yatse', version='5', data=dict(
        color=0, description='', display_order=order, icon='',
        param1=method, param2=encode(params), param3='', param4='', param5='',
        source='xbmcleia', read_only=False, title='波比 · ' + title, type=4,
        unique_Id=str(uuid5(NAMESPACE_URL, 'bobbi.tv/yatse/' + method + '/' + encode(params))),
        remote_button='', host_unique_Id=''))


def build(path):
    with ZipFile(path, 'x') as archive:
        def add(name, text):
            archive.writestr(ZipInfo(name), text.encode('utf-8'), compress_type=ZIP_DEFLATED)

        guide, requests = [], []
        for n, (title, en, fallback, method, params) in enumerate(shortcuts(), 1):
            filename = title.replace('/', '·')
            add(f'{n:02d}-{filename}.yac', encode(command(title, method, params, n)))
            requests.append(dict(jsonrpc='2.0', id=n, method=method, params=params))
            guide.append(f'{n:02d} · {title} / {en}\n{method}\n{encode(params)}\nBuilt-In\n{fallback}')
        add('使用说明.txt', GUIDE + '\n\n'.join(guide) + '\n')
        # Independent requests, never a batch that would activate all commands at once.
        add('kodi-http.jsonl', ''.join(encode(row) + '\n' for row in requests))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    build(parser.parse_args().output)
