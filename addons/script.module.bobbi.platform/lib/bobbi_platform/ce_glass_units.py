"""Exact CoreELEC glass startup files shared by the installer and Cinema.

This module also runs inside the signed ZIP, before a skin or platform
has been installed. Keep it independent of Kodi, the GUI and the renderer.
"""
import hashlib
import re

GUARD_HASH = 'f6564f5146b020111eddafbb8a09fbd372e5158fac67663899e0f47c617429be'
CE2296_HASH = '6e22c9e053d6bdc58fe32d59f9abc0a53b49f233e97bd94123488240502ed812'
CE2284_HASH = '5b8292d8891d9c63261c81853437091512466a7b0c91c4f6d8f8acf48676a39a'
CE2276_HASH = 'd62d8e32fe0b8f36621a4eb7f8552085ed2575765059b7b036e5aa901666bb1b'
CE2261_HASH = '9f102047d81f5338e053c9f20ae6821f0524826f852131f6396f3540d96bf8c5'
EARLY_PREVIEW_HASH = '7e5ca0ce06ecc778943979d6df6baf64748d54d499add35bdda492fdf94da704'
CE2255_HASH = '3906d9351749e1ffd35edee01951e20505b6070058778ca6ff130f54e5b65a97'
CE2254_PROBE_HASH = '2de4f5e5dd11059ebb55304b5d2b6e5482ad17b9c1fa80346773c5d48a5195dd'
WAVE5_HASH = '91d9edcec1b6b080609659a8eb82b59a8c32f0e8bc8fe63a704eabcbf4432f3b'
CE2254_HASH = 'c4bcf36c5b3b6c78b6b4ce6459ae6112ff4d7eac50db9ac73956825e271131a1'
CE2240_HASH = '7af6146ab37682a6391e40640eef7a44621bd397bc03a2fb63c2b04294356f54'
PRE_R10_HASH = '5aa0da92b88ea36cb033f3750712d1179af1e59bd8eb773b10a9b301ebf3c605'
PRE_RESUME_HASH = '45219e670abe3884bbc30c84a89e978ba7ece2298b028500ed4a14207673ea34'
N3R1_HASH = '2dc5b5a1063ea6f4d89348bc8dc2fd8d3fe1ae19f02909dacebe2a8cf4286e90'
CE2185_HASH = '58eb1babf11a506fde4fb7e6bfc7acfaa6c43b3e8bc607deefb0197cdb3af0b3'
PREVIOUS_HASH = '810db4ef0e4ad787cc450e651d068c0926141050bc9fdb2055cfa99f0caedff6'
CE2183_HASH = '51cc4c15f7e7d4a99f63181e26ec3f5c79e31d63186d71a0ee8dabff10c4dbd7'
LEGACY_HASH = '08576e40aae95c1bc37fc7c5b43ce115a6bd34b42e74ff4e6bee9930a074ee38'
EARLIER_HASH = 'b6ea905c6f5d96731f37bc474f08c423d89d7d35fa0821aaa456d71ee2f376d2'

_OPT_IN = (
    '# Bobbi TV: user-enabled CE optics\n[Service]\n'
    'RuntimeDirectory=bobbi-glass\nRuntimeDirectoryMode=0700\n'
    'ExecStartPre=-/usr/bin/python3 -IB /storage/.local/share/bobbi-glass-optin/{}/ce_glass_boot.py'
    ' --opt-in\nEnvironmentFile=-/run/bobbi-glass/loader.env\n'
)
_STOCK = (
    '# Bobbi TV: user-enabled stock CE optics\n[Service]\n'
    'RuntimeDirectory=bobbi-glass\nRuntimeDirectoryMode=0700\n'
    'ExecStartPre=-/usr/bin/python3 -IB /storage/.local/share/bobbi-glass-optin/{}/ce_glass_boot.py'
    ' --stock-opt-in\nEnvironmentFile=-/run/bobbi-glass/loader.env\n'
)

OPT_IN = frozenset((
    GUARD_HASH, CE2296_HASH, CE2284_HASH, CE2276_HASH, CE2261_HASH, EARLY_PREVIEW_HASH, CE2255_HASH, CE2254_PROBE_HASH,
    WAVE5_HASH, CE2254_HASH, CE2240_HASH, PRE_R10_HASH, PRE_RESUME_HASH, N3R1_HASH,
))
STOCK = frozenset((CE2185_HASH, PREVIOUS_HASH, CE2183_HASH, LEGACY_HASH, EARLIER_HASH))


def unit_bytes(digest, kind):
    """Render a journal entry without granting ownership of an unknown file."""
    if not isinstance(digest, str) or not re.fullmatch('[a-f0-9]{64}', digest):
        return None
    if kind == 'opt_in':
        return _OPT_IN.format(digest).encode('ascii')
    if kind == 'stock':
        return _STOCK.format(digest).encode('ascii')
    return None


UNIT = unit_bytes(GUARD_HASH, 'opt_in')
OLD_UNITS = {key: unit_bytes(key, 'opt_in') for key in OPT_IN if key != GUARD_HASH}
OLD_UNITS.update({key: unit_bytes(key, 'stock') for key in STOCK})


def recognize(raw, installed_boot):
    """Match the entire unit, including a newer installed guard during rollback."""
    if raw == UNIT:
        return GUARD_HASH, 'opt_in'
    for digest, content in OLD_UNITS.items():
        if raw == content:
            return digest, 'stock' if digest in STOCK else 'opt_in'
    if installed_boot is not None:
        digest = hashlib.sha256(installed_boot).hexdigest()
        if raw == unit_bytes(digest, 'opt_in'):
            return digest, 'opt_in'
    return None
