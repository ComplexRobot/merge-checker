"""Tests of tools.lock, setup_tools.py, action.yml and the self-test workflow. No network: archives are faked.

Run:  cd tests && python3 -B -m unittest -v tools_tests
"""
import hashlib
import importlib.util
import io
import json
import re
import tarfile
import unittest

from gitfix import ROOT, TempDirCase


def load(name):
    spec = importlib.util.spec_from_file_location(f'{name}_under_test', ROOT / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ST = load('setup_tools')


class LockTests(unittest.TestCase):
    def test_lock_pins_both_tools_for_linux_x86_64_only(self):
        tools = ST.load_lock(ROOT / 'tools.lock')
        self.assertEqual(sorted(tools), ['mergiraf', 'weave'])
        self.assertEqual((tools['weave']['version'], tools['mergiraf']['version']), ('0.7.1', '0.20.0'))
        for t in tools.values():
            self.assertEqual(list(t['platforms']), ['linux-x86_64'])
            self.assertIn(f'v{t["version"]}', t['platforms']['linux-x86_64']['url'])

    def test_platform_keys(self):
        self.assertEqual(ST.platform_key('Linux', 'x86_64'), 'linux-x86_64')
        self.assertEqual(ST.platform_key('Linux', 'AMD64'), 'linux-x86_64')
        self.assertEqual(ST.platform_key('Darwin', 'arm64'), 'darwin-aarch64')


class SetupToolsTests(TempDirCase):
    def fake(self, payload=b'#!/bin/sh\necho fake 1.0\n', member='tool'):
        """(lock path, archives dir) for one fake tool whose archive holds `member`."""
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode='w:gz') as tar:
            info = tarfile.TarInfo(member)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        arch = self.tmp / 'arch'
        arch.mkdir(exist_ok=True)
        (arch / 'tool.tar.gz').write_bytes(buf.getvalue())
        lock = {'tools': {'fake': {'version': '1.0', 'binary': 'fake-bin', 'env': 'MERGE_TOOL_FAKE', 'platforms': {
            'linux-x86_64': {'url': 'https://example.invalid/tool.tar.gz', 'member': 'tool',
                             'archive_sha256': hashlib.sha256(buf.getvalue()).hexdigest(),
                             'binary_sha256': hashlib.sha256(payload).hexdigest()}}}}}
        path = self.tmp / 'tools.lock'
        path.write_text(json.dumps(lock))
        return path, arch, lock

    def run_setup(self, lock, arch, *extra):
        return ST.main(['--lock', str(lock), '--archives', str(arch), '--dest', str(self.tmp / 'bin'),
                        '--platform', 'linux-x86_64'] + list(extra))

    def test_install_then_cached(self):
        lock, arch, _ = self.fake()
        self.assertEqual(self.run_setup(lock, arch), 0)
        self.assertTrue((self.tmp / 'bin' / 'fake-bin').stat().st_mode & 0o100)
        (arch / 'tool.tar.gz').unlink()                    # a cached binary needs no archive
        self.assertEqual(self.run_setup(lock, arch), 0)
        self.assertEqual([p.name for p in (self.tmp / 'bin').iterdir()], ['fake-bin'])

    def test_wrong_archive_hash_exits_3_and_installs_nothing(self):
        lock, arch, data = self.fake()
        data['tools']['fake']['platforms']['linux-x86_64']['archive_sha256'] = '0' * 64
        lock.write_text(json.dumps(data))
        self.assertEqual(self.run_setup(lock, arch), 3)
        self.assertFalse((self.tmp / 'bin' / 'fake-bin').exists())

    def test_wrong_binary_hash_exits_3_and_a_changed_binary_is_fetched_again(self):
        lock, arch, data = self.fake()
        self.assertEqual(self.run_setup(lock, arch), 0)
        (self.tmp / 'bin' / 'fake-bin').write_bytes(b'tampered')
        self.assertEqual(self.run_setup(lock, arch), 0)    # fetched again and checked
        self.assertNotEqual((self.tmp / 'bin' / 'fake-bin').read_bytes(), b'tampered')
        data['tools']['fake']['platforms']['linux-x86_64']['binary_sha256'] = '1' * 64
        lock.write_text(json.dumps(data))
        (self.tmp / 'bin' / 'fake-bin').unlink()
        self.assertEqual(self.run_setup(lock, arch), 3)
        self.assertFalse((self.tmp / 'bin' / 'fake-bin').exists())

    def test_other_platform_exits_2_and_missing_member_exits_1(self):
        lock, arch, _ = self.fake()
        self.assertEqual(ST.main(['--lock', str(lock), '--archives', str(arch), '--dest', str(self.tmp / 'b'),
                                  '--platform', 'darwin-aarch64']), 2)
        lock, arch, _ = self.fake(member='other')
        self.assertEqual(self.run_setup(lock, arch), 1)


class WorkflowTests(unittest.TestCase):
    def test_selftest_runs_on_push_reads_only_and_uses_no_secret(self):
        text = (ROOT / '.github' / 'workflows' / 'selftest.yml').read_text()
        self.assertRegex(text, r'(?m)^on:\n  push:\n')
        self.assertRegex(text, r'(?m)^permissions:\n  contents: read\n\n')
        self.assertNotIn('secrets.', text)
        self.assertIn("MERGE_TOOL_REQUIRE_BINARIES: '1'", text)
        self.assertIn("-p '*_tests.py'", text)
        self.assertIn('uses: ./merge-checker', text)

    def test_actions_are_pinned_to_major_tags(self):
        for f in ('action.yml', '.github/workflows/selftest.yml'):
            for ref in re.findall(r'uses: (\S+)', (ROOT / f).read_text()):
                if not ref.startswith('./'):
                    self.assertRegex(ref, r'^actions/[a-z-]+@v\d+$', f)

    def test_action_needs_no_input_or_token_and_writes_only_its_scratch_folder(self):
        text = (ROOT / 'action.yml').read_text()
        self.assertIn('using: composite', text)
        self.assertRegex(text, r'(?m)^inputs:\n  base:\n')
        self.assertEqual(text.count('required: false'), 2)
        for word in ('token', 'secrets.', 'GITHUB_OUTPUT', 'GITHUB_ENV', 'GITHUB_PATH', 'GITHUB_STEP_SUMMARY',
                     'actions/cache', 'api.github.com', 'curl', 'git push', 'update-ref'):
            self.assertNotIn(word, text)
        self.assertIn('setup_tools.py" --dest "$scratch/bin"', text)
        self.assertIn('--require-hashes --target "$scratch/pylib"', text)
        self.assertIn('git fetch --quiet --no-tags origin "refs/pull/$PR_NUMBER/head"', text)
        self.assertIn('merge_check.py" --base "$base" --head "$head"', text)
        for step in text.split('\n    - ')[1:]:            # inputs and event fields reach a shell only through env
            if 'run: |' in step:
                self.assertNotIn('${{', step.split('run: |', 1)[1])


if __name__ == '__main__':
    unittest.main()
