"""Frozen R10 toolchain, schema and static archive checks for ce_candidate_builder.

Only the profiled builder owns a build. The deleted CE2038 candidate directory
is neither a default input nor a reproducible source for a new candidate.
"""
import hashlib
import json
from pathlib import Path
import re
import subprocess

TARGET = Path('/opt/am6b-maintainable-r10-20260922/build.CoreELEC-Amlogic-ng.arm-21')
SOURCE = TARGET/'build/kodi-e0614d7a6713369bbcfe42152223f1cdaec3dbf1'
BUILD = SOURCE/'.armv8a-libreelec-linux-gnueabihf'
TOOLS = TARGET/'toolchain/bin'
RPC_SOURCE = 'xbmc/interfaces/json-rpc/JSONRPC.cpp'
RPC_OBJECT = 'build/interfaces/json-rpc/CMakeFiles/jsonrpc_interface.dir/JSONRPC.cpp.o'
DESCRIPTION_SOURCE = 'xbmc/interfaces/json-rpc/JSONServiceDescription.cpp'
DESCRIPTION_OBJECT = 'build/interfaces/json-rpc/CMakeFiles/jsonrpc_interface.dir/JSONServiceDescription.cpp.o'
SCHEMA_CONSUMERS = {RPC_OBJECT, DESCRIPTION_OBJECT}
ARCHIVES = ('build/cores/VideoPlayer/VideoPlayer.a', 'build/application/application.a',
            'build/interfaces/json-rpc/jsonrpc_interface.a',
            'build/cores/playercorefactory/playercorefactory.a')


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def command(target):
    return subprocess.check_output([str(TOOLS/'ninja'), '-C', str(BUILD), '-t',
                                    'commands', target], text=True).splitlines()[-1]


def tool(name, *args, binary=False):
    return subprocess.check_output([str(TOOLS/('armv8a-libreelec-linux-gnueabihf-'+name)),
                                    *map(str, args)], text=not binary)


def output_arg(argv, option, value):
    assert argv.count(option) == 1
    argv[argv.index(option)+1] = str(value)


def schema_consumers():
    output = subprocess.check_output([str(TOOLS/'ninja'), '-C', str(BUILD), '-t', 'deps'], text=True)
    header = str(BUILD/'build/ServiceDescription.h')
    consumers = {block.splitlines()[0].split(':', 1)[0] for block in output.split('\n\n')
                 if any(line.strip() == header for line in block.splitlines())}
    assert consumers == SCHEMA_CONSUMERS, 'SCHEMA_CONSUMER_DRIFT:'+repr(sorted(consumers))
    # Independently close the direct include set, rather than relying on a
    # possibly incomplete/stale dependency database alone.
    includes = {str(path.relative_to(SOURCE)) for path in (SOURCE/'xbmc').rglob('*.cpp')
                if re.search(r'^\s*#\s*include\s*[<"]ServiceDescription\.h[>"]',
                             path.read_text(errors='strict'), re.M)}
    assert includes == {RPC_SOURCE, DESCRIPTION_SOURCE}, 'SCHEMA_INCLUDE_DRIFT:'+repr(sorted(includes))
    return sorted(consumers), sorted(includes)


def deps(path):
    return Path(path).read_text().replace('\\\n', ' ').split()


def binary_method(path):
    prefix = b'"Player.BobiControl": {'
    records = [json.loads(b'{'+part+b'}')['Player.BobiControl']
               for part in Path(path).read_bytes().split(b'\0') if part.startswith(prefix)]
    assert len(records) == 1, 'BINARY_BOBICONTROL_COUNT:'+str(len(records))
    return records[0]


def retained_members(before, after, replaced=()):
    members = tool('ar', 't', before).splitlines()
    assert members == tool('ar', 't', after).splitlines(), 'ARCHIVE_MEMBER_DRIFT'
    assert len(members) == len(set(members)), 'AMBIGUOUS_ARCHIVE_MEMBER'
    result = {}
    for member in members:
        previous = tool('ar', 'p', before, member, binary=True)
        current = tool('ar', 'p', after, member, binary=True)
        if member not in replaced:
            assert previous == current, 'RETAINED_MEMBER_CHANGED:'+member
            result[member] = hashlib.sha256(current).hexdigest()
    return result
