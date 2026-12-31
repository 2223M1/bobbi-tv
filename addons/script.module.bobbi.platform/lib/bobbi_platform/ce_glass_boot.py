"""Load the optional CE renderer only for an explicitly verified product tuple."""
import hashlib
import json
import os
import re
import stat
import struct
from pathlib import Path
from xml.etree import ElementTree as ET

# CoreELEC 21.3-Omega, Amlogic-ng.arm, published SYSTEM from the official tar.
STOCK_CE213_AMLOGIC_NG = '855ad0dcae612ad3590b1962ef8d0239bedbc2badd28d97cc49bf79fc73e528e'
# Starting with CE2186 each signed ZIP carries its complete optical manifest.
FIRST_MANIFEST_SEQUENCE = 2026102186
PACKAGED_FILE = Path('script.module.bobbi.platform/resources/renderer/ce-armhf/libbobbi_liquid_glass.so')
GLASS_ASSETS_FILE = Path('script.module.bobbi.platform/resources/renderer/glass_assets.json')
GLASS_PROTOCOL = 'bobilg-16x4-v2'
GLASS_REQUIRED_ADDONS = (
    'skin.bobbi.cinema',
    'plugin.video.bobbi',
    'script.module.bobbi.platform',
    'script.module.bobbi.core',
)
DEFAULT_LIB_DIRS = (Path('/usr/lib'), Path('/lib'))

REFINED_RENDERER = 'd09f0df617dd7be20ccb6250c920a1c1d8433aac68ccac123a53ae176d99f330'
CE2240_RENDERER = '43ce08d19e4b876df9d60c81185344b80a1b868a30eeaa81df7167929ccac399'
CE2254_RENDERER = '412845696b3370d7e190ee4045138cda46855bd6f8d2c7c99a0c7bc9a37c0647'
WAVE5_RENDERER = '2bd2a0984b64447968842ea55a2355213e6e5a92bf897bb632e6e3035a6d4289'
CE2255_RENDERER = '4fecd295d4c184ffa675e6ee34f1eaa6102a260cd0d373d7f18bb30dacd2bd75'
CE2261_RENDERER = '888a26264c6a4f9a7358574cdde08bdb87638dbad22e76807f4fde803f31cdd3'
CE2276_RENDERER = '465e2ccb13dbfb0082e90f15e3ec1e01366c57784716bd3c878590b29a8c5fbc'
CE2284_RENDERER = 'e0cd868509073935a9947bb067ad74d6c66f668d386ed44f42c126363283a63b'
PACKAGED_RENDERER = 'f7a4367e9b6dfc2db8c0b8386aea0363ce4319d0a6249a78fbddfdf6b35d68d7'
CE2254_PROBE_RENDERER = '7e9f6382a02166cb5dfcfe60d482058301c097394f635cfc57efdf1cc1be35ec'
RUNTIME = Path('/run/bobbi-glass')

REQUIRED_GLES2_SYMBOLS = (
    'glActiveTexture',
    'glAttachShader',
    'glBindAttribLocation',
    'glBindBuffer',
    'glBindFramebuffer',
    'glBindTexture',
    'glBlendFunc',
    'glBlendFuncSeparate',
    'glBufferData',
    'glBufferSubData',
    'glCheckFramebufferStatus',
    'glClear',
    'glClearColor',
    'glColorMask',
    'glCompileShader',
    'glCompressedTexImage2D',
    'glCompressedTexSubImage2D',
    'glCopyTexImage2D',
    'glCopyTexSubImage2D',
    'glCreateProgram',
    'glCreateShader',
    'glDeleteBuffers',
    'glDeleteFramebuffers',
    'glDeleteProgram',
    'glDeleteShader',
    'glDeleteTextures',
    'glDisable',
    'glDisableVertexAttribArray',
    'glDrawArrays',
    'glDrawElements',
    'glEnable',
    'glEnableVertexAttribArray',
    'glFramebufferTexture2D',
    'glGenFramebuffers',
    'glGenTextures',
    'glGetAttribLocation',
    'glGetError',
    'glGetIntegerv',
    'glGetProgramInfoLog',
    'glGetProgramiv',
    'glGetShaderInfoLog',
    'glGetShaderiv',
    'glGetUniformLocation',
    'glIsProgram',
    'glLinkProgram',
    'glScissor',
    'glShaderSource',
    'glTexImage2D',
    'glTexParameteri',
    'glTexSubImage2D',
    'glUniform1f',
    'glUniform1i',
    'glUniform2f',
    'glUniform4f',
    'glUniformMatrix4fv',
    'glUseProgram',
    'glVertexAttribPointer',
    'glViewport',
)
OPTIONAL_GLES3_UBO_SYMBOL = 'glBindBufferBase'
REQUIRED_EGL_SYMBOLS = ('eglGetCurrentContext', 'eglGetCurrentSurface', 'eglMakeCurrent', 'eglSwapBuffers')


def sha(path):
    with path.open('rb') as fd:
        h = hashlib.sha256()
        for block in iter(lambda: fd.read(1 << 20), b''):
            h.update(block)
        return h.hexdigest()


def _ordinary_file(path, limit=None):
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        return None
    try:
        info = path.stat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        return None
    if limit is not None and info.st_size > limit:
        return None
    return info


def _record(path, limit=1024 * 1024):
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise ValueError('Indirect installation record')
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= limit:
        raise ValueError('Invalid installation record')
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) != info.st_size:
        raise ValueError('Installation record changed')
    data = json.loads(raw)
    if not isinstance(data, dict) or type(data.get('sequence')) is not int or data['sequence'] < 1:
        raise ValueError('Invalid installation sequence')
    return data


def _release(state, installation):
    """Never borrow an older tuple when the authoritative install is in doubt."""
    maintained = _record(state)
    user = _record(installation) if installation is not None else None
    if user is None:
        return maintained
    if (type(user.get('schema')) is not int or user['schema'] != 1 or user.get('host_pending') is not None
            or user.get('phase') not in ('complete', 'restored')):
        return None
    # Older rollback journals name the attempted version. New ones publish
    # the restored vector, backed by a fresh matching transaction receipt.
    if user['phase'] == 'restored':
        attempted = user.get('attempted_sequence')
        if type(attempted) is not int or attempted < 1:
            return maintained
    elif maintained and maintained['sequence'] > user['sequence']:
        return maintained
    seq, tx, versions = user['sequence'], user.get('tx'), user.get('versions')
    items = user.get('items')
    if (not isinstance(tx, str) or not re.fullmatch('[a-f0-9]{32}', tx)
            or type(user.get('high_watermark')) is not int or user['high_watermark'] < seq
            or not isinstance(versions, dict) or not isinstance(items, list)
            or len(items) != len(versions) or not 1 <= len(items) <= 64
            or any(not isinstance(i, dict) or type(i.get('had_old')) is not bool for i in items)
            or (user['phase'] == 'restored' and not all(i['had_old'] for i in items))
            or {i.get('id') for i in items} != set(versions)):
        return None
    # The journal is the commit point. Backup-pruning receipts may already
    # have been retired. The live add-on versions and native bytes are checked
    # below, and the same journal must still be current after qualification.
    if maintained and maintained['sequence'] == seq:
        if any(maintained['versions'].get(k) != v for k, v in versions.items()):
            return None
    return user


def _read_uleb128(buf, pos, end):
    result = 0
    shift = 0
    while pos < end:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, pos
        shift += 7
        if shift > 35:
            raise ValueError('ULEB128_OVERFLOW')
    raise ValueError('ULEB128_TRUNCATED')


def _read_ntbs(buf, pos, end):
    nul = buf.find(b'\x00', pos, end)
    if nul < 0:
        raise ValueError('NTBS_TRUNCATED')
    return buf[pos:nul].decode('latin1'), nul + 1


def _parse_arm_attributes(section_bytes):
    if not section_bytes or section_bytes[0] != 0x41:
        return None
    attrs = {}
    pos = 1
    total = len(section_bytes)
    while pos + 4 <= total:
        sec_len = struct.unpack_from('<I', section_bytes, pos)[0]
        if sec_len < 5 or pos + sec_len > total:
            break
        sec_end = pos + sec_len
        vendor, cur = _read_ntbs(section_bytes, pos + 4, sec_end)
        if vendor == 'aeabi':
            while cur < sec_end:
                sub_tag, next_cur = _read_uleb128(section_bytes, cur, sec_end)
                if next_cur + 4 > sec_end:
                    break
                sub_size = struct.unpack_from('<I', section_bytes, next_cur)[0]
                sub_end = cur + sub_size
                if sub_size < (next_cur + 4 - cur) or sub_end > sec_end:
                    break
                p = next_cur + 4
                if sub_tag in (2, 3):  # Section / Symbol scope carry ULEB128 index list until 0
                    while p < sub_end:
                        idx, p = _read_uleb128(section_bytes, p, sub_end)
                        if idx == 0:
                            break
                while p < sub_end:
                    tag, p = _read_uleb128(section_bytes, p, sub_end)
                    if tag in (4, 5, 65, 67) or (tag > 32 and (tag & 1) == 1):
                        val, p = _read_ntbs(section_bytes, p, sub_end)
                    elif tag == 32:
                        flag, p = _read_uleb128(section_bytes, p, sub_end)
                        name, p = _read_ntbs(section_bytes, p, sub_end)
                        val = (flag, name)
                    else:
                        val, p = _read_uleb128(section_bytes, p, sub_end)
                    if sub_tag == 1 or tag not in attrs:
                        attrs[tag] = val
                cur = sub_end
        pos = sec_end
    return attrs


def inspect_elf32_arm(path, *, require_sections=False):
    """Inspect an ELF32 little-endian ARM hard-float binary and its dynamic tables."""
    with path.open('rb') as handle:
        raw = handle.read()
    if len(raw) < 52 or raw[:4] != b'\x7fELF':
        return {'ok': False, 'reason': 'NOT_ELF'}
    if raw[4] != 1:
        return {'ok': False, 'reason': 'ELF_NOT_32BIT'}
    if raw[5] != 1:
        return {'ok': False, 'reason': 'ELF_NOT_LITTLE_ENDIAN'}
    (e_type, e_machine, _e_version, _e_entry, e_phoff, e_shoff, e_flags,
     _e_ehsize, e_phentsize, e_phnum, e_shentsize, e_shnum, _e_shstrndx) = struct.unpack_from(
        '<HHIIIIIHHHHHH', raw, 16
    )
    if e_machine != 40 or e_type not in (2, 3):
        return {'ok': False, 'reason': 'ELF_NOT_ARM_EXEC_OR_DYN'}
    if (e_flags & 0xFF000000) != 0x05000000:
        return {'ok': False, 'reason': 'ELF_BAD_EABI'}
    if (e_flags & 0x00000200) != 0 or (e_flags & 0x00000400) == 0:
        return {'ok': False, 'reason': 'ELF_NOT_HARD_FLOAT'}

    sections = []
    if e_shoff and e_shnum and e_shentsize >= 40 and e_shoff + e_shnum * e_shentsize <= len(raw):
        for idx in range(e_shnum):
            sh = struct.unpack_from('<10I', raw, e_shoff + idx * e_shentsize)
            sections.append(sh)
    elif require_sections:
        return {'ok': False, 'reason': 'ELF_MISSING_SECTIONS'}

    def slice_section(sh):
        off, size = sh[4], sh[5]
        if off + size > len(raw):
            raise ValueError('ELF_SECTION_TRUNCATED')
        return raw[off:off + size]

    def cstr(tab, off):
        if off < 0 or off >= len(tab):
            return ''
        end = tab.find(b'\x00', off)
        return tab[off:(len(tab) if end < 0 else end)].decode('ascii', 'replace')

    arm_attrs = None
    dt_needed = []
    exported_symbols = set()
    verdef = set()
    verneed = {}

    try:
        for sh in sections:
            sh_type = sh[1]
            if sh_type == 0x70000003:  # SHT_ARM_ATTRIBUTES
                arm_attrs = _parse_arm_attributes(slice_section(sh))
            elif sh_type == 6:  # SHT_DYNAMIC
                if sh[6] < len(sections):
                    dynstr = slice_section(sections[sh[6]])
                    dyn = slice_section(sh)
                    for off in range(0, len(dyn) - 7, 8):
                        d_tag, d_val = struct.unpack_from('<iI', dyn, off)
                        if d_tag == 0:
                            break
                        if d_tag == 1:
                            name = cstr(dynstr, d_val)
                            if name:
                                dt_needed.append(name)
            elif sh_type == 11:  # SHT_DYNSYM
                if sh[6] < len(sections):
                    strtab = slice_section(sections[sh[6]])
                    symtab = slice_section(sh)
                    entsize = sh[9] or 16
                    for off in range(0, len(symtab) - entsize + 1, entsize):
                        st_name, _val, _sz, st_info, _oth, st_shndx = struct.unpack_from('<IIIBBH', symtab, off)
                        bind = st_info >> 4
                        if st_name != 0 and st_shndx != 0 and bind in (1, 2, 10):
                            sym = cstr(strtab, st_name)
                            if sym:
                                exported_symbols.add(sym)
            elif sh_type == 0x6FFFFFFD:  # SHT_GNU_verdef
                if sh[6] < len(sections):
                    dynstr = slice_section(sections[sh[6]])
                    vd_buf = slice_section(sh)
                    pos = 0
                    while 0 <= pos <= len(vd_buf) - 20:
                        _ver, vd_flags, _ndx, vd_cnt, _hash, vd_aux, vd_next = struct.unpack_from('<HHHHIII', vd_buf, pos)
                        if vd_cnt > 0 and (vd_flags & 0x1) == 0 and pos + vd_aux <= len(vd_buf) - 8:
                            vda_name, _vda_next = struct.unpack_from('<II', vd_buf, pos + vd_aux)
                            vname = cstr(dynstr, vda_name)
                            if vname:
                                verdef.add(vname)
                        if vd_next == 0:
                            break
                        pos += vd_next
            elif sh_type == 0x6FFFFFFE:  # SHT_GNU_verneed
                if sh[6] < len(sections):
                    dynstr = slice_section(sections[sh[6]])
                    vn_buf = slice_section(sh)
                    pos = 0
                    while 0 <= pos <= len(vn_buf) - 16:
                        _ver, vn_cnt, vn_file, vn_aux, vn_next = struct.unpack_from('<HHIII', vn_buf, pos)
                        fname = cstr(dynstr, vn_file)
                        reqs = verneed.setdefault(fname, set()) if fname else set()
                        aux_pos = pos + vn_aux
                        for _ in range(vn_cnt):
                            if aux_pos > len(vn_buf) - 16:
                                break
                            _vhash, vna_flags, _voth, vna_name, vna_next = struct.unpack_from('<IHHII', vn_buf, aux_pos)
                            if (vna_flags & 0x2) == 0:  # ignore VER_FLG_WEAK
                                req_name = cstr(dynstr, vna_name)
                                if req_name:
                                    reqs.add(req_name)
                            if vna_next == 0:
                                break
                            aux_pos += vna_next
                        if vn_next == 0:
                            break
                        pos += vn_next
    except (ValueError, struct.error):
        return {'ok': False, 'reason': 'ELF_CORRUPT_TABLES'}

    return {
        'ok': True,
        'reason': 'OK',
        'sha256': hashlib.sha256(raw).hexdigest(),
        'e_flags': e_flags,
        'arm_attrs': arm_attrs,
        'dt_needed': dt_needed,
        'exported_symbols': exported_symbols,
        'verdef': verdef,
        'verneed': verneed,
    }


def _read_proc_bytes(path, limit=256 * 1024):
    path = Path(path)
    if path.is_symlink() or any(p.is_symlink() for p in path.parents):
        return None
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        with path.open('rb') as fd:
            raw = fd.read(limit + 1)
    except OSError:
        return None
    if not raw or len(raw) > limit:
        return None
    return raw


def _inspect_auxv_arm_capability(auxv_path):
    raw = _read_proc_bytes(auxv_path, limit=16 * 1024)
    if not raw or len(raw) < 8 or (len(raw) % 8) != 0:
        return None
    hwcap = 0
    hwcap2 = 0
    found_nul = False
    for off in range(0, len(raw), 8):
        a_type, a_val = struct.unpack_from('<II', raw, off)
        if a_type == 0:
            found_nul = True
            break
        if a_type == 16:
            hwcap = a_val
        elif a_type == 26:
            hwcap2 = a_val
    if not found_nul:
        return None
    if (hwcap & (1 << 12)) and (hwcap2 & 0x1F):
        return {
            'ok': True,
            'reason': 'OK',
            'cpu_arch': 8,
            'simd': True,
            'digest': hashlib.sha256(raw).hexdigest(),
        }
    return None


def inspect_host_cpu_capability(*, proc_root=Path('/proc')):
    """Inspect host CPU architecture >= ARMv8 and NEON/ASIMD independently of 32-bit ELF build targets."""
    proc_dir = Path(proc_root)
    raw_cpuinfo = _read_proc_bytes(proc_dir / 'cpuinfo', limit=256 * 1024)
    if raw_cpuinfo:
        text = raw_cpuinfo.decode('utf-8', errors='replace')
        arch_nums = []
        arch_hints = False
        feature_sets = []
        for line in text.splitlines():
            if ':' not in line:
                continue
            key, _, val = line.partition(':')
            k = key.strip().lower()
            v = val.strip().lower()
            if k == 'cpu architecture':
                m = re.match(r'^(\d+)', v)
                if m:
                    arch_nums.append(int(m.group(1)))
                elif 'aarch64' in v:
                    arch_nums.append(8)
            elif k in ('processor', 'model name', 'hardware', 'isa', 'cpu model'):
                if any(tok in v for tok in ('aarch64', 'armv8', 'armv9', 'v8l', 'v9l')):
                    arch_hints = True
            elif k in ('features', 'flags'):
                feature_sets.append(set(v.split()))
        if arch_nums and min(arch_nums) < 8:
            return {'ok': False, 'reason': 'HOST_CPU_ARCH_UNSUPPORTED', 'cpu_arch': min(arch_nums)}
        arch = max(arch_nums) if arch_nums else (8 if arch_hints else None)
        if arch is not None and feature_sets:
            if any(('neon' in fs or 'asimd' in fs) for fs in feature_sets):
                return {
                    'ok': True,
                    'reason': 'OK',
                    'cpu_arch': arch,
                    'simd': True,
                    'digest': hashlib.sha256(raw_cpuinfo).hexdigest(),
                }
            return {'ok': False, 'reason': 'HOST_SIMD_MISSING', 'cpu_arch': arch}
    auxv_res = _inspect_auxv_arm_capability(proc_dir / 'self/auxv')
    if auxv_res is not None:
        return auxv_res
    return {'ok': False, 'reason': 'HOST_CPU_CAPABILITY_UNKNOWN'}


def qualify_host(executable, renderer, *, lib_dirs=None, expected_renderer_sha=PACKAGED_RENDERER, proc_root=Path('/proc')):
    """Verify host ELF32/hard-float ABI, real ARMv8+NEON CPU, DT_NEEDED resolution, GLIBC_2.34, and GLES2/EGL symbols."""
    try:
        exe_path = Path(executable)
        ren_path = Path(renderer)
        if _ordinary_file(ren_path, limit=512 * 1024) is None:
            return {'ok': False, 'reason': 'RENDERER_NOT_ORDINARY'}
        try:
            exe_stat = exe_path.stat()
        except OSError:
            return {'ok': False, 'reason': 'EXECUTABLE_MISSING'}
        if not stat.S_ISREG(exe_stat.st_mode) or exe_stat.st_size <= 0:
            return {'ok': False, 'reason': 'EXECUTABLE_NOT_REGULAR'}

        ren_elf = inspect_elf32_arm(ren_path, require_sections=True)
        if not ren_elf['ok']:
            return {'ok': False, 'reason': 'RENDERER_' + ren_elf['reason']}
        if expected_renderer_sha is not None and ren_elf['sha256'] != expected_renderer_sha:
            return {'ok': False, 'reason': 'RENDERER_SHA_MISMATCH'}
        ren_attrs = ren_elf['arm_attrs'] or {}
        if ren_attrs.get(6, 0) < 14 or ren_attrs.get(12, 0) < 1 or ren_attrs.get(28, 1) != 1:
            return {'ok': False, 'reason': 'RENDERER_ABI_MISMATCH'}

        exe_elf = inspect_elf32_arm(exe_path, require_sections=False)
        if not exe_elf['ok']:
            return {'ok': False, 'reason': exe_elf['reason']}
        exe_attrs = exe_elf['arm_attrs']
        exe_cpu_arch = exe_attrs.get(6) if isinstance(exe_attrs, dict) else None
        if isinstance(exe_attrs, dict) and 28 in exe_attrs and exe_attrs[28] != 1:
            return {'ok': False, 'reason': 'ELF_VFP_ARGS_MISMATCH', 'exe_cpu_arch': exe_cpu_arch}

        host_cpu = inspect_host_cpu_capability(proc_root=proc_root)
        if not host_cpu['ok']:
            return {'ok': False, 'reason': host_cpu['reason'], 'exe_cpu_arch': exe_cpu_arch}

        needed = list(ren_elf['dt_needed'])
        for must_have in ('libGLESv2.so', 'libEGL.so', 'libc.so.6'):
            if must_have not in needed:
                return {'ok': False, 'reason': f'RENDERER_MISSING_NEEDED:{must_have}'}

        search_dirs = tuple(Path(d) for d in (lib_dirs if lib_dirs is not None else DEFAULT_LIB_DIRS))
        resolved_libs = {}
        lib_shas = {}
        lib_elfs = {}
        by_file = {}
        for soname in needed:
            if '/' in soname or '\\' in soname or soname in ('', '.', '..'):
                return {'ok': False, 'reason': f'INVALID_SONAME:{soname}'}
            found = None
            for folder in search_dirs:
                candidate = folder / soname
                try:
                    st = candidate.stat()
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                    found = candidate
                    break
            if found is None:
                return {'ok': False, 'reason': f'MISSING_DT_NEEDED:{soname}'}
            # On Mali, EGL and GLES are often symlinks to the same large ELF.
            # Reuse only this call's fully inspected file, never an old install.
            identity = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
            dep_elf = by_file.get(identity) if st.st_ino else None
            if dep_elf is None:
                dep_elf = inspect_elf32_arm(found, require_sections=False)
                by_file[identity] = dep_elf
            if not dep_elf['ok']:
                return {'ok': False, 'reason': f'INVALID_DEP_ELF:{soname}:{dep_elf["reason"]}'}
            resolved_libs[soname] = str(found)
            lib_shas[soname] = dep_elf['sha256']
            lib_elfs[soname] = dep_elf

        verneed = dict(ren_elf['verneed'])
        libc_reqs = set(verneed.get('libc.so.6', set())) | {'GLIBC_2.34'}
        verneed['libc.so.6'] = libc_reqs
        for soname, req_versions in sorted(verneed.items()):
            dep_elf = lib_elfs.get(soname)
            if dep_elf is None:
                return {'ok': False, 'reason': f'MISSING_VERNEED_TARGET:{soname}'}
            missing_vers = sorted(req_versions - dep_elf['verdef'])
            if missing_vers:
                return {'ok': False, 'reason': f'MISSING_VERSION:{soname}:{missing_vers[0]}'}

        gles_exports = lib_elfs['libGLESv2.so']['exported_symbols']
        for sym in REQUIRED_GLES2_SYMBOLS:
            if sym not in gles_exports:
                return {'ok': False, 'reason': f'MISSING_GLES_SYMBOL:{sym}'}

        egl_exports = lib_elfs['libEGL.so']['exported_symbols']
        for sym in REQUIRED_EGL_SYMBOLS:
            if sym not in egl_exports:
                return {'ok': False, 'reason': f'MISSING_EGL_SYMBOL:{sym}'}

        return {
            'ok': True,
            'reason': 'QUALIFIED',
            'exe_sha256': exe_elf['sha256'],
            'renderer_sha256': ren_elf['sha256'],
            'cpu_arch': host_cpu['cpu_arch'],
            'exe_cpu_arch': exe_cpu_arch,
            'resolved_libs': resolved_libs,
            'lib_shas': lib_shas,
            'glibc_versions': sorted(lib_elfs['libc.so.6']['verdef']),
            'ubo_supported': OPTIONAL_GLES3_UBO_SYMBOL in gles_exports,
        }
    except OSError as exc:
        return {'ok': False, 'reason': f'IO_ERROR:{exc.__class__.__name__}'}


def verify_glass_assets(addons):
    """Check the renderer contract and binary materials. UI XML may change independently."""
    manifest_path = Path(addons) / GLASS_ASSETS_FILE
    if _ordinary_file(manifest_path, limit=512 * 1024) is None:
        return None
    raw = manifest_path.read_bytes()
    manifest_sha = hashlib.sha256(raw).hexdigest()
    data = json.loads(raw.decode('utf-8'))
    if (not isinstance(data, dict)
            or type(data.get('schema')) is not int or data['schema'] != 1
            or data.get('protocol') != GLASS_PROTOCOL
            or data.get('renderer') != PACKAGED_FILE.as_posix()
            or data.get('renderer_sha256') != PACKAGED_RENDERER):
        return None
    materials = data.get('materials')
    if not isinstance(materials, dict) or not materials:
        return None
    dialogs = data.get('modal_dialogs', [])
    if (not isinstance(dialogs, list) or any(not isinstance(path, str) or path not in materials
                                             for path in dialogs)):
        return None
    addons_root = Path(addons)
    for rel, expected in materials.items():
        if (not isinstance(rel, str) or not isinstance(expected, str)
                or not re.fullmatch('[a-f0-9]{64}', expected)
                or rel.startswith('/') or '\\' in rel
                or any(part in ('', '.', '..') for part in rel.split('/'))):
            return None
        target = addons_root / rel
        if _ordinary_file(target, limit=32 * 1024 * 1024) is None:
            return None
        layout = rel.startswith('skin.bobbi.cinema/1080p/') and rel.endswith('.xml')
        if not layout and sha(target) != expected:
            return None
    return data, manifest_sha


def changes_kodi_startup(name, raw):
    """Never share an optical loader with a different Kodi executable or launcher."""
    if name == '60-am6b-subtitle284.conf':
        return True
    # Ignore comments, descriptions and unrelated service tuning. A change
    # to the executable, its libraries or mount namespace still disqualifies it.
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith((b'#', b';')):
            continue
        key = line.partition(b'=')[0].strip()
        if key == b'Description':
            continue
        if (key.startswith(b'ExecStart') or key in (b'EnvironmentFile', b'BindReadOnlyPaths',
                b'BindPaths', b'RootImage', b'RootDirectory') or b'LD_PRELOAD' in line
                or b'LD_LIBRARY_PATH' in line or b'bobbi-glass' in line):
            return True
    return False


def _dropins_safe_for_boot(dropin_dir):
    if not dropin_dir.exists():
        return True
    if dropin_dir.is_symlink() or any(p.is_symlink() for p in dropin_dir.parents):
        return False
    try:
        entries = sorted(dropin_dir.glob('*.conf'))
    except OSError:
        return False
    for conf in entries:
        if conf.name == '86-bobbi-opt-in-glass.conf':
            continue
        if _ordinary_file(conf, limit=32768) is None:
            return False
        if changes_kodi_startup(conf.name, conf.read_bytes()):
            return False
    return True


def verified_module(state, addons, executable, module=None, *, installation=None, lib_dirs=None, proc_root=Path('/proc')):
    """Only the renderer and material set in a completed Kodi ZIP can load."""
    try:
        data = _release(state, installation)
        if data is None or data['sequence'] < FIRST_MANIFEST_SEQUENCE:
            return None
        if (installation is None or data.get('phase') not in ('complete', 'restored')
                or _record(installation) != data):
            return None
        versions = data.get('versions')
        if not isinstance(versions, dict) or any(req not in versions for req in GLASS_REQUIRED_ADDONS):
            return None
        for ident, version in versions.items():
            if (not isinstance(ident, str) or not re.fullmatch('[a-z0-9][a-z0-9._-]{0,126}', ident)
                    or not isinstance(version, str)):
                return None
            metadata = addons / ident / 'addon.xml'
            if _ordinary_file(metadata, limit=1024*1024) is None:
                return None
            row = ET.parse(metadata).getroot()
            if (row.get('id'), row.get('version')) != (ident, version):
                return None
        if verify_glass_assets(addons) is None:
            return None
        packaged = addons / PACKAGED_FILE
        if module is not None and module != packaged:
            return None
        if _ordinary_file(packaged, limit=512 * 1024) is None or sha(packaged) != PACKAGED_RENDERER:
            return None
        qual = qualify_host(executable, packaged, lib_dirs=lib_dirs, proc_root=proc_root)
        if not qual['ok']:
            return None
        if _release(state, installation) == data:
            return packaged
        return None
    except (OSError, ET.ParseError, ValueError, KeyError, TypeError, AttributeError):
        return None


def runtime_copy(module, runtime):
    # The signed addon can be replaced during an update. Only load a verified
    # snapshot in systemd's private RuntimeDirectory, never the writable addon.
    with module.open('rb') as stream:
        data = stream.read(128 * 1024 + 1)
    if (len(data) > 128 * 1024
            or hashlib.sha256(data).hexdigest() not in (REFINED_RENDERER, PACKAGED_RENDERER)):
        return None
    dest = runtime / 'libbobbi_liquid_glass.so'
    dest.unlink(missing_ok=True)
    with dest.open('xb') as output:
        output.write(data)
    dest.chmod(0o500)
    return dest


def opted_in(userdata):
    """A reset, uninstall or missing master-profile choice must fail closed."""
    pref = userdata / 'addon_data/skin.bobbi.cinema/settings.xml'
    try:
        if pref.is_symlink() or any(p.is_symlink() for p in pref.parents) or pref.stat().st_size > 256 * 1024:
            return False
        flags = [n for n in ET.parse(pref).getroot().iter('setting')
                 if n.get('id', '').casefold() == 'bobbiliquidglassenabled']
        return len(flags) == 1 and flags[0].text == 'true'
    except (OSError, ET.ParseError):
        return False


def main(*, opt_in=False, stock_opt_in=False, storage=Path('/storage'),
         exe=Path('/usr/lib/kodi/kodi.bin'), runtime=None, lib_dirs=None, proc_root=Path('/proc')):
    runtime = Path(runtime) if runtime is not None else RUNTIME
    storage = Path(storage)
    exe = Path(exe)
    env = runtime / 'loader.env'
    env.unlink(missing_ok=True)
    if os.environ.get('LD_PRELOAD'):
        return
    if not (opt_in or stock_opt_in) or not opted_in(storage / '.kodi/userdata'):
        return
    if not _dropins_safe_for_boot(storage / '.config/system.d/kodi.service.d'):
        return
    addons = storage / '.kodi/addons'
    module = verified_module(
        storage / '.local/share/bobbi-private-updates/state.json',
        addons,
        exe,
        installation=storage / '.kodi/userdata/addon_data/script.bobbi.start/installation.json',
        lib_dirs=lib_dirs,
        proc_root=proc_root,
    )
    packaged = addons / PACKAGED_FILE
    if module != packaged:
        return
    try:
        module = runtime_copy(module, runtime)
    except OSError:
        return  # Missing optional optics must never prevent Kodi starting.
    if module is not None:
        with env.open('x', encoding='ascii') as fd:
            fd.write('LD_PRELOAD=' + str(module) + '\n')


if __name__ == '__main__':
    import sys
    if sys.argv[1:] in ([], ['--opt-in'], ['--stock-opt-in']):
        main(
            opt_in=(sys.argv[1:] == ['--opt-in']),
            stock_opt_in=(sys.argv[1:] == ['--stock-opt-in']),
        )
