"""Unit tests of merge_check.py: when it cannot run (exit 2), the gate, the parse checks and the git identity.

Run:  cd tests && python3 -B -m unittest -v check_tests
"""
import importlib.util
import os
import subprocess
from pathlib import Path

from gitfix import AUTHOR, Repo, ROOT, TempDirCase, git_env, need, run_check

spec = importlib.util.spec_from_file_location('merge_check_under_test', ROOT / 'merge_check.py')
M = importlib.util.module_from_spec(spec)
spec.loader.exec_module(M)


class CannotRunTests(TempDirCase):
    """Exit 2 with `merge check: error:`, never success, when the check cannot run."""
    def setUp(self):
        super().setUp()
        self.r = Repo(self.tmp / 'repo')
        self.base = self.r.commit({'a.py': 'A = 1\n'}, message='base\n')
        self.main = self.r.commit({'b.py': 'B = 1\n'}, [self.base], message='main\n')
        self.c = self.r.commit({'a.py': 'A = 2\n'}, [self.base], message='PR\n')   # replays clean

    def error(self, why, base=None, head=None, repo=None, env=None):
        code, lines, out = run_check(repo or self.r.path, base or self.main, head or self.c, env=env)
        self.assertEqual(code, 2, out)
        self.assertTrue(lines[-1].startswith('merge check: error: '), out)
        self.assertIn(why, lines[-1])
        self.assertNotIn('merge check: success', out)

    def test_a_missing_binary_is_an_error_even_when_no_resolver_is_needed(self):
        self.error('setup: resolver weave has no binary', env={'MERGE_TOOL_WEAVE': str(self.tmp / 'nope')})
        self.error('setup: resolver mergiraf has no binary', env={'MERGE_TOOL_MERGIRAF': str(self.tmp / 'nope')})

    def test_a_binary_with_the_wrong_hash_is_an_error_and_never_runs(self):
        ran = self.tmp / 'ran'
        fake = self.tmp / 'weave-driver'
        fake.write_text(f'#!/bin/sh\necho ran > {ran}\n')
        fake.chmod(0o755)
        self.error(f'weave binary {fake} has sha256 ', env={'MERGE_TOOL_WEAVE': str(fake)})
        self.assertFalse(ran.exists(), 'a binary with the wrong sha256 was run')

    def test_without_pyyaml_it_is_an_error(self):
        shadow = self.tmp / 'shadow' / 'yaml'
        shadow.mkdir(parents=True)
        (shadow / '__init__.py').write_text('raise ImportError("no yaml here")\n')
        self.error('setup: PyYAML cannot be imported', env={'PYTHONPATH': str(shadow.parent)})

    def test_not_a_repo_and_a_missing_commit_are_errors(self):
        (self.tmp / 'plain').mkdir()
        self.error('is not a git repository', repo=self.tmp / 'plain')
        self.error('--head 0123456789abcdef: no such commit', head='0123456789abcdef')
        self.error('--base no-such-branch: no such commit', base='no-such-branch')

    def test_a_shallow_clone_is_an_error(self):
        shallow = self.tmp / 'shallow'
        self.r.git('update-ref', 'refs/heads/main', self.main)
        subprocess.run(['git', 'clone', '-q', '--depth', '1', '-b', 'main', f'file://{self.r.path}', str(shallow)],
                       check=True, capture_output=True, env=git_env(), stdin=subprocess.DEVNULL)
        self.error('is a shallow clone', repo=shallow, base='HEAD', head='HEAD')

    def test_bad_arguments_exit_2(self):
        r = subprocess.run(['python3', '-B', str(ROOT / 'merge_check.py'), '--base', 'x'], capture_output=True,
                           text=True, env=git_env(), stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(r.stdout.splitlines()[-1], 'merge check: error: bad arguments')


class RedLineTests(TempDirCase):
    """What the last line of a red result names, and what the name check leaves alone."""
    def setUp(self):
        super().setUp()
        need(self, 'weave', 'mergiraf')
        self.r = Repo(self.tmp / 'repo')

    def test_the_last_line_names_at_most_five_files(self):
        names = [f'f{i}.txt' for i in range(7)]
        base = self.r.commit({n: 'x = 1\n' for n in names}, message='base\n')
        main = self.r.commit({n: 'x = 2\n' for n in names}, [base], message='main\n')
        pr = self.r.commit({n: 'x = 3\n' for n in names}, [base], message='PR\n')
        code, lines, out = run_check(self.r.path, main, pr)
        self.assertEqual(code, 1, out)
        self.assertEqual(lines[-1], 'merge check: failure: the merge leaves 7 conflict block(s) in 7 file(s): '
                                    'f0.txt, f1.txt, f2.txt, f3.txt, f4.txt and 2 more')

    def test_a_name_already_twice_on_the_base_side_is_no_failure(self):
        twice = 'def f():\n    return 1\n\n\ndef f():\n    return 2\n'
        base = self.r.commit({'a.py': twice + '\n\nX = 1\n'}, message='base\n')
        main = self.r.commit({'b.py': 'B = 1\n'}, [base], message='main\n')
        pr = self.r.commit({'a.py': twice + '\n\nX = 2\n'}, [base], message='PR\n')
        code, lines, out = run_check(self.r.path, main, pr)
        self.assertEqual(code, 0, out)
        self.assertIn('  a.py: note: f is defined 2 times on the base or head side already', lines)
        self.assertTrue(lines[-1].endswith(', 1 Python file(s) with no name defined twice'), out)


class GateTests(TempDirCase):
    """The acceptance gate, as merge.py of the local tool applies it."""
    V = {'base': [b'A = 1\n'], 'old': [b'A = 1\n', b'B = 2\n'], 'new': [b'A = 1\n', b'C = 3\n']}

    def test_accepts_exactly_old_plus_new_minus_base(self):
        self.assertIsNone(M.accept(M.Clone, 'x.py', b'A = 1\nB = 2\nC = 3\n', self.V))

    def test_rejects_lost_or_extra_lines_markers_and_new_duplicate_names(self):
        self.assertTrue(M.accept(M.Clone, 'x.py', b'A = 1\nB = 2\n', self.V).startswith('lines differ'))
        self.assertTrue(M.accept(M.Clone, 'x.py', b'A = 1\nB = 2\nC = 3\nD = 4\n', self.V).startswith('lines'))
        self.assertEqual(M.accept(M.Clone, 'x.txt', b'<<<<<<< ours\nA = 1\n', self.V), 'markers left')
        v = {'base': [b''], 'old': [b'def f():\n', b'    return 1\n'], 'new': [b'def f():\n', b'    return 2\n']}
        got = M.accept(M.Clone, 'x.py', b'def f():\n    return 1\ndef f():\n    return 2\n', v)
        self.assertIn('f defined 2 times', got)

    def test_clone_attributes_line(self):
        self.assertEqual(M.CLONE_ATTRIBUTES, '* merge -filter -ident -text -working-tree-encoding !conflict-marker-size\n')


class ParseCheckTests(TempDirCase):
    """The parse checks never import a file of the repo or the caller's folder, and never crash."""
    def test_children_ignore_ast_py_and_yaml_py_in_the_cwd(self):
        here = self.tmp / 'checkout'
        here.mkdir()
        for name in ('ast', 'yaml'):
            (here / f'{name}.py').write_text(f'open({str(here / ("RAN-" + name))!r}, "w").write("x")\n'
                                              f'raise SystemExit("{name}.py of the checkout ran")\n')
        (here / 'good.py').write_text('X = 1\n')
        (here / 'bad.py').write_text('X = (\n')
        (here / 'good.yml').write_text('a: [1, 2]\n')
        (here / 'bad.yml').write_text('a: [1, 2\n')
        cwd = os.getcwd()
        os.chdir(here)
        try:
            got = {n: M.syntax_error(M.Clone, n, here / n) for n in ('good.py', 'bad.py', 'good.yml', 'bad.yml')}
            version = M.pyyaml_version()
        finally:
            os.chdir(cwd)
        self.assertEqual((got['good.py'], got['good.yml']), (None, None))
        self.assertIn('SyntaxError', got['bad.py'])
        self.assertTrue(got['bad.yml'])
        self.assertRegex(version or '', r'^\d+\.\d+')
        self.assertEqual(sorted(p.name for p in here.glob('RAN-*')), [])

    def test_deep_nesting_does_not_parse_instead_of_crashing(self):
        deep_py = ('X = ' + '+'.join(['1'] * 200000) + '\n').encode()
        versions = {'base': [b'X = 1\n'], 'old': [b'X = 1\n'], 'new': [b'X = 1\n']}
        self.assertTrue(M.accept(M.Clone, 'deep.py', deep_py, versions).startswith('does not parse'))
        for name, data in (('deep.json', b'[' * 200000 + b']' * 200000),
                           ('deep.yml', b'a: ' + b'[' * 200000 + b']' * 200000 + b'\n'), ('deep.py', deep_py)):
            f = self.tmp / name
            f.write_bytes(data)
            with self.subTest(name=name):
                self.assertTrue(M.syntax_error(M.Clone, name, f))


class GitEnvTests(TempDirCase):
    def test_a_commit_without_an_author_fails_under_git_env(self):
        r = Repo(self.tmp / 'r')
        tree = r.git('write-tree')
        p = subprocess.run(['git', '-C', str(r.path), 'commit-tree', tree], input=b'x\n', capture_output=True,
                           env=git_env({'GIT_AUTHOR_NAME': AUTHOR[0], 'GIT_AUTHOR_EMAIL': AUTHOR[1]}))
        self.assertNotEqual(p.returncode, 0, 'git guessed a committer; git_env must refuse that on every machine')
        p = subprocess.run(['git', '-C', str(r.path), 'commit-tree', tree], input=b'x\n', capture_output=True,
                           env=git_env())
        self.assertNotEqual(p.returncode, 0, 'git guessed an author; git_env must refuse that on every machine')


if __name__ == '__main__':
    import unittest
    unittest.main()
