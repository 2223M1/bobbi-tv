"""Exercise the actual CE action router and menu results with fake GUI windows."""
import argparse
from pathlib import Path
import subprocess
import tempfile


def method(text, name):
    start = text.index(name)
    return text[start:text.index('\n}', start) + 2]


def run(directory, modified):
    gui = (directory / 'xbmc/guilib/GUIWindowManager.cpp').read_text()
    menu = (directory / 'xbmc/dialogs/GUIDialogContextMenu.cpp').read_text()
    header = (directory / 'xbmc/dialogs/GUIDialogContextMenu.h').read_text()
    functions = [method(gui, 'bool CGUIWindowManager::HandleAction(')]
    functions += [method(menu, signature) for signature in (
        'void CGUIDialogContextMenu::OnInitWindow(', 'int CGUIDialogContextMenu::Show(',
        'int CGUIDialogContextMenu::ShowAndGetChoice(')]
    if modified:
        functions.append(method(menu, 'bool CGUIDialogContextMenu::OnBack('))
    template = Path(__file__).with_name('ce_home_context_navigation.cpp.in').read_text()
    flags = [s.strip() for s in header.splitlines() if
             'WasDismissedFromHome()' in s or 'static constexpr int DISMISSED_FROM_HOME' in s]
    body = template.replace('@FLAGS@', '\n'.join(flags)).replace('@METHODS@', '\n'.join(functions))
    with tempfile.TemporaryDirectory(prefix='bobbi-menu-contract-') as folder:
        src = Path(folder) / 'test.cpp'
        exe = src.with_suffix('.bin')
        src.write_text(body)
        subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror', '-UNDEBUG',
                        f'-DCANDIDATE={int(modified)}', str(src), '-o', str(exe)], check=True)
        subprocess.run([str(exe)], check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    args = parser.parse_args()
    run(args.baseline, False)
    run(args.candidate, True)
