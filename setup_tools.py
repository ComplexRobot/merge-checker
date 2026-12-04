#!/usr/bin/env python3
"""setup_tools.py: install the resolver binaries pinned in tools.lock, checked by sha256.

  python3 -B setup_tools.py --dest DIR [--lock tools.lock] [--archives DIR] [--platform KEY]
                            [--check-only] [--github-env FILE]

For each tool: a binary already in DIR with the pinned hash is kept. Otherwise the archive is downloaded
(or taken from --archives), its sha256 checked, the one member extracted, and the binary's sha256 checked
before it is moved into place. --github-env appends MERGE_TOOL_WEAVE=... and MERGE_TOOL_MERGIRAF=... lines.
Exit 0 all present and checked, 1 download or file error, 2 no entry for this platform, 3 a hash differs.
Python 3 standard library only.
"""
import argparse
import hashlib
import json
import os
import platform
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
OK, ERROR, NO_PLATFORM, MISMATCH = 0, 1, 2, 3


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def platform_key(system=None, machine=None):
    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    machine = {'amd64': 'x86_64', 'x64': 'x86_64', 'arm64': 'aarch64'}.get(machine, machine)
    return f'{system}-{machine}'


def load_lock(path):
    lock = json.loads(Path(path).read_text())
    tools = lock.get('tools')
    if not isinstance(tools, dict) or not tools:
        raise Fail(ERROR, f'{path}: no "tools"')
    for name, t in tools.items():
        for k in ('version', 'binary', 'env', 'platforms'):
            if k not in t:
                raise Fail(ERROR, f'{path}: {name} has no "{k}"')
        for key, p in t['platforms'].items():
            for k in ('url', 'archive_sha256', 'member', 'binary_sha256'):
                if not p.get(k):
                    raise Fail(ERROR, f'{path}: {name} {key} has no "{k}"')
            for k in ('archive_sha256', 'binary_sha256'):
                if len(p[k]) != 64 or any(ch not in '0123456789abcdef' for ch in p[k]):
                    raise Fail(ERROR, f'{path}: {name} {key} {k} is not a sha256')
    return tools


def download(url, dest, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'merge-tool-setup'})
            with urllib.request.urlopen(req, timeout=120) as r, open(dest, 'wb') as f:
                shutil.copyfileobj(r, f)
            return
        except OSError as e:
            last = e
            time.sleep(2 * (i + 1))
    raise Fail(ERROR, f'download of {url} failed: {last}')


def extract_member(archive, member, dest):
    """Copy exactly one regular file out of a .tar.gz; nothing else is written."""
    with tarfile.open(archive, 'r:gz') as tar:
        try:
            info = tar.getmember(member)
        except KeyError:
            raise Fail(ERROR, f'{archive}: no member {member!r}')
        if not info.isfile():
            raise Fail(ERROR, f'{archive}: {member!r} is not a regular file')
        with tar.extractfile(info) as src, open(dest, 'wb') as out:
            shutil.copyfileobj(src, out)


def install(name, tool, key, dest, archives=None, check_only=False, say=print):
    entry = tool['platforms'].get(key)
    if entry is None:
        raise Fail(NO_PLATFORM, f'{name} {tool["version"]}: tools.lock has no entry for {key} '
                                f'(it has: {", ".join(sorted(tool["platforms"]))})')
    target = dest / tool['binary']
    if target.is_file():
        got = sha256(target)
        if got == entry['binary_sha256']:
            os.chmod(target, 0o755)
            say(f'{name} {tool["version"]}: {target} ok (sha256 {got})')
            return target
        if check_only:
            raise Fail(MISMATCH, f'{name}: {target} has sha256 {got}, tools.lock says {entry["binary_sha256"]}')
        say(f'{name}: {target} has the wrong sha256 {got}; installing again')
    elif check_only:
        raise Fail(ERROR, f'{name}: {target} is missing')
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.merge-tool-setup-', dir=dest) as tmp:
        archive = Path(tmp) / entry['url'].rsplit('/', 1)[-1]
        if archives:
            src = Path(archives) / archive.name
            if not src.is_file():
                raise Fail(ERROR, f'{name}: {src} is missing')
            shutil.copyfile(src, archive)
        else:
            download(entry['url'], archive)
        got = sha256(archive)
        if got != entry['archive_sha256']:
            raise Fail(MISMATCH, f'{name}: archive {archive.name} has sha256 {got}, tools.lock says '
                                 f'{entry["archive_sha256"]}')
        out = Path(tmp) / 'binary'
        extract_member(archive, entry['member'], out)
        got = sha256(out)
        if got != entry['binary_sha256']:
            raise Fail(MISMATCH, f'{name}: binary {entry["member"]} has sha256 {got}, tools.lock says '
                                 f'{entry["binary_sha256"]}')
        os.chmod(out, 0o755)
        os.replace(out, target)
    say(f'{name} {tool["version"]}: installed {target} (archive and binary sha256 match tools.lock)')
    return target


def main(argv=None):
    p = argparse.ArgumentParser(description='Install the binaries pinned in tools.lock.')
    p.add_argument('--dest', required=True, help='folder for the binaries')
    p.add_argument('--lock', default=str(HERE / 'tools.lock'))
    p.add_argument('--archives', help='take archives from this folder instead of downloading them')
    p.add_argument('--platform', help='platform key such as linux-x86_64 (default: this machine)')
    p.add_argument('--check-only', action='store_true', help='only check the binaries already in --dest')
    p.add_argument('--github-env', help='append MERGE_TOOL_* paths to this file (GITHUB_ENV)')
    a = p.parse_args(argv)
    dest = Path(a.dest).resolve()
    key = a.platform or platform_key()
    lines = []
    try:
        tools = load_lock(a.lock)
        for name, tool in tools.items():
            path = install(name, tool, key, dest, a.archives, a.check_only)
            lines.append(f'{tool["env"]}={path}')
    except Fail as e:
        print(f'setup_tools: FAILED exit {e.code}: {e}', file=sys.stderr)
        return e.code
    except (OSError, ValueError, tarfile.TarError) as e:
        print(f'setup_tools: FAILED exit {ERROR}: {e.__class__.__name__}: {e}', file=sys.stderr)
        return ERROR
    if a.github_env:
        with open(a.github_env, 'a') as f:
            f.write(''.join(l + '\n' for l in lines))
    for l in lines:
        print(l)
    return OK


if __name__ == '__main__':
    sys.exit(main())
