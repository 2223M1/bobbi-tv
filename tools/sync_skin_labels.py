"""Refresh skin-owned copies of add-on labels for Kodi's first local install."""
import argparse
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SOURCES = {
    'script.bobbi.setup': {
        31920: 32108, 31921: 32105, 31922: 32073, 31924: 32114, 31925: 32117,
        31926: 32099, 31928: 32106, 31929: 32107, 31930: 32115,
    },
    'plugin.video.bobbi': {
        31923: 91928, 31927: 91880, 31931: 91881, 31932: 91882, 31933: 91895,
        31934: 91925, 31935: 91926, 31936: 91956, 31937: 91927, 31938: 91953,
        31939: 91954, 31940: 91955,
    },
}


def _entry(body, code):
    # Copy PO literal strings verbatim, including escape sequences.
    hits = list(re.finditer(fr'^msgctxt "#{code}"\nmsgid "(.+)"\nmsgstr "(.*)"$', body, re.M))
    if len(hits) != 1:
        raise ValueError(f'Expected one single-line PO entry for #{code}')
    return hits[0]


def updates(root=ROOT):
    addons = root / 'addons'
    for locale in ('en_gb', 'zh_cn'):
        dest = addons / 'skin.bobbi.cinema/language' / f'resource.language.{locale}/strings.po'
        text = current = dest.read_text(encoding='utf-8')
        for addon, ids in SOURCES.items():
            path = addons / addon / 'resources/language'
            english = 'English' if addon == 'plugin.video.bobbi' else 'resource.language.en_gb'
            en = (path / english / 'strings.po').read_text(encoding='utf-8')
            zh = (path / 'resource.language.zh_cn/strings.po').read_text(encoding='utf-8')
            for key, source in ids.items():
                original = _entry(en, source)[1]
                translated = _entry(zh, source)
                if translated[1] != original or not translated[2].strip():
                    raise ValueError(f'Incomplete {addon} translation for #{source}')
                label = translated[2] if locale == 'zh_cn' else ''
                block = f'msgctxt "#{key}"\nmsgid "{original}"\nmsgstr "{label}"'
                target = _entry(text, key)
                text = text[:target.start()] + block + text[target.end():]
        if current != text:
            yield dest, text


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    pending = list(updates())
    if args.check and pending:
        raise SystemExit('Run python tools/sync_skin_labels.py to update the skin dictionaries')
    for path, content in pending:
        path.write_bytes(content.encode('utf-8'))
