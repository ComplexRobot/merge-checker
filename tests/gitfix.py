"""Helpers for the tests: throwaway git repos built without a work tree, and a runner for merge.py.

Not a test module itself. Run the tests with:  python3 -B -m unittest discover -s tests -p '*_tests.py'
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MERGE = ROOT / 'merge.py'
AUTHOR = ('Ada Builder', 'ada@example.com')


def git_env(extra=None):
    """An environment that ignores the user's and the system's git config.

    user.useConfigOnly makes git refuse to guess an author from the account name, so a commit
    without GIT_AUTHOR_* fails here as it does on a CI runner whose account has no name.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', PYTHONDONTWRITEBYTECODE='1',
               GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='user.useConfigOnly', GIT_CONFIG_VALUE_0='true',
               GIT_COMMITTER_NAME='Test Committer', GIT_COMMITTER_EMAIL='committer@example.com',
               GIT_COMMITTER_DATE='1700000000 +0000')
    env.update(extra or {})
    return env


def binary(name):
    """Path of mergiraf or weave-driver: MERGE_TOOL_MERGIRAF / MERGE_TOOL_WEAVE, else bin/ in the repo."""
    var = {'mergiraf': 'MERGE_TOOL_MERGIRAF', 'weave': 'MERGE_TOOL_WEAVE'}[name]
    p = os.environ.get(var) or str(ROOT / 'bin' / ('weave-driver' if name == 'weave' else name))
    return p if os.access(p, os.X_OK) else None


def need(test, *names):
    """Skip (or fail, with MERGE_TOOL_REQUIRE_BINARIES=1) when a resolver binary is missing."""
    missing = [n for n in names if not binary(n)]
    if missing:
        msg = f'missing binaries: {missing} (set MERGE_TOOL_MERGIRAF / MERGE_TOOL_WEAVE)'
        if os.environ.get('MERGE_TOOL_REQUIRE_BINARIES') == '1':
            test.fail(msg)
        raise unittest.SkipTest(msg)


class Repo:
    """A git repo in a temporary folder; commits are made from overlays with a private index."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.git('init', '-q', '-b', 'main')
        self.n = 0

    def git(self, *args, inp=None, env=None, check=True):
        r = subprocess.run(['git', '-C', str(self.path)] + list(args), input=inp, capture_output=True,
                           env=git_env(env), **({} if inp is not None else {'stdin': subprocess.DEVNULL}))
        if check and r.returncode:
            raise AssertionError(f'git {args} failed: {r.stderr.decode(errors="replace")}')
        return r.stdout.decode().strip()

    def commit(self, files, parents=(), message=None, author=AUTHOR, date=None, tz='+0000'):
        """A commit whose tree is the first parent's tree with `files` ({path: text or None}) applied."""
        self.n += 1
        index = self.path / '.git' / f'tmp-index-{self.n}'
        env = {'GIT_INDEX_FILE': str(index)}
        try:
            if parents:
                self.git('read-tree', parents[0], env=env)
            for path, content in files.items():
                if content is None:
                    self.git('update-index', '--force-remove', '--', path, env=env)
                    continue
                blob = self.git('hash-object', '-w', '--stdin', inp=content.encode())
                self.git('update-index', '--add', '--cacheinfo', f'100644,{blob},{path}', env=env)
            tree = self.git('write-tree', env=env)
        finally:
            index.unlink(missing_ok=True)
        args = ['commit-tree', tree]
        for p in parents:
            args += ['-p', p]
        when = f'{date or 1700000000 + self.n * 60} {tz}'
        return self.git(*args, inp=(message or f'commit {self.n}\n').encode(), env={
            'GIT_AUTHOR_NAME': author[0], 'GIT_AUTHOR_EMAIL': author[1], 'GIT_AUTHOR_DATE': when})

    def show(self, rev, path):
        r = subprocess.run(['git', '-C', str(self.path), 'show', f'{rev}:{path}'], capture_output=True,
                           env=git_env(), stdin=subprocess.DEVNULL)
        return r.stdout.decode() if r.returncode == 0 else None

    def raw(self, rev):
        """(header lines {name: value}, message) of a commit."""
        out = subprocess.run(['git', '-C', str(self.path), 'cat-file', 'commit', rev], capture_output=True,
                             env=git_env(), stdin=subprocess.DEVNULL).stdout.decode()
        head, _, msg = out.partition('\n\n')
        hdr = {}
        for line in head.splitlines():
            k, _, v = line.partition(' ')
            hdr.setdefault(k, []).append(v)
        return hdr, msg


def run_merge(args, env=None, cwd=None):
    """(exit code, stdout, stderr) of python3 -B merge.py ARGS."""
    r = subprocess.run([sys.executable, '-B', str(MERGE)] + list(args), capture_output=True, text=True,
                       env=git_env(env), cwd=cwd, stdin=subprocess.DEVNULL, timeout=600)
    return r.returncode, r.stdout, r.stderr


def ci_merge(repo, main, head, original, *extra, env=None):
    """(exit code, record, stdout, stderr) of `merge.py ci merge` with the record written to a file."""
    with tempfile.TemporaryDirectory(prefix='mt-json-') as d:
        out = Path(d) / 'rec.json'
        code, so, se = run_merge(['ci', 'merge', '--repo', str(repo.path), '--main', main, '--head', head,
                                  '--original', original, '--json', str(out)] + list(extra), env=env)
        rec = json.loads(out.read_text()) if out.exists() else None
    return code, rec, so, se


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='mt-tests-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
