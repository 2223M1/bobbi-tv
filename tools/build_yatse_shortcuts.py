"""Optional Yatse v5 Built-In files. No host identity, button assignment or phone access.

The public examples at https://community.yatse.tv/t/useful-commands/1482
establish the interchange fields. Compatibility still depends on the phone.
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
    from bobbi_platform.remote_setup import SHORTCUTS
finally:
    sys.path.pop(0)

DIRECTIONS = (('上', 'Up'), ('下', 'Down'), ('左', 'Left'), ('右', 'Right'))
MOVES = tuple(('向' + zh, en, f'Action({en})') for zh, en in DIRECTIONS)
GUIDE = """波比 TV · Yatse 可选快捷指令

先在手机解压。选择需要的 .yac 文件，用 Android 的 Yatse 打开，核对命令后保存。
这是按公开导出样本生成的 v5 兼容文件。没有预设主机、账号或按键绑定。
若手机未识别文件，请在 Yatse 的自定义指令中选 Built-In，复制下方对应的整行。
绑定非导航按键可能需要 Unlocker。原方向键照常使用，电视菜单不依赖这个包。

快速移动还可以添加 JSON-RPC 指令。方法分别为 Input.Up、Input.Down、
Input.Left、Input.Right，参数为 {}。按方向键时一次只选一种方式。

"""


def command(title, action, order):
    return dict(source='Yatse', version='5', data=dict(
        color=0, description='', display_order=order, icon='',
        param1=action, param2='', param3='', param4='', param5='',
        source='xbmcleia', read_only=False, title='波比 · ' + title, type=3,
        unique_Id=str(uuid5(NAMESPACE_URL, 'bobbi.tv/yatse/' + action)),
        remote_button='', host_unique_Id=''))


def build(path):
    rows = (*SHORTCUTS, *MOVES)
    with ZipFile(path, 'x') as archive:
        def add(name, text):
            archive.writestr(ZipInfo(name), text.encode('utf-8'), compress_type=ZIP_DEFLATED)

        for index, (title, _, action) in enumerate(rows, 1):
            data = command(title, action, index)
            filename = title.replace('/', '·')
            add(f'{index:02d}-{filename}.yac', json.dumps(data, ensure_ascii=False, separators=(',', ':')))
        add('使用说明.txt', GUIDE + '\n\n'.join(
            f'{n:02d} · {zh} / {en}\n{action}' for n, (zh, en, action) in enumerate(rows, 1)) + '\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    build(parser.parse_args().output)
