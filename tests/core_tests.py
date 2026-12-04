"""Unit tests of the PR-mode core in merge.py, the ci/pr command groups, and the local mode.

Run:  python3 -B -m unittest discover -s tests -p '*_tests.py'     (from the repo root)
  or: cd tests && python3 -B -m unittest -v core_tests
"""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from gitfix import AUTHOR, MERGE, ROOT, Repo, TempDirCase, git_env, need, run_merge
from gitfix import ci_merge as _ci_merge


def ci_merge(repo, main, head, original, *extra, env=None):
    """gitfix.ci_merge with GITHUB_ACTIONS unset, so the tests behave the same on a runner and here.
    original None leaves --original out."""
    if original is None:
        return ci_merge_no_original(repo, main, head, *extra, env=env)
    return _ci_merge(repo, main, head, original, *extra, env=dict({'GITHUB_ACTIONS': ''}, **(env or {})))


def ci_merge_no_original(repo, main, head, *extra, env=None):
    with tempfile.TemporaryDirectory(prefix='mt-json-') as d:
        out = Path(d) / 'rec.json'
        code, so, se = run_merge(['ci', 'merge', '--repo', str(repo.path), '--main', main, '--head', head,
                                  '--json', str(out)] + list(extra), env=dict({'GITHUB_ACTIONS': ''}, **(env or {})))
        rec = json.loads(out.read_text()) if out.exists() else None
    return code, rec, so, se


def load_merge():
    spec = importlib.util.spec_from_file_location('merge_under_test', MERGE)
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod


M = load_merge()

RECORD_KEYS = {'schema', 'kind', 'status', 'exit', 'message', 'main', 'head', 'original', 'base', 'change', 'k',
               'replayed', 'message_from', 'subject', 'author', 'committer', 'settings_from', 'settings',
               'versions', 'audit', 'resolutions', 'files', 'tests_needed', 'conflicted', 'auto_resolved', 'gate',
               'choices', 'names', 'conflicts', 'ref', 'work', 'started', 'seconds'}
VERSION_KEYS = {'merge.py', 'python', 'pyyaml', 'git', 'platform', 'resolvers', 'weave', 'weave_sha256', 'mergiraf',
                'mergiraf_sha256'}
LOCK = json.loads((ROOT / 'tools.lock').read_text())['tools']


class SettingsTests(unittest.TestCase):
    def test_no_file_gives_the_defaults_and_the_default_resolvers(self):
        s = M.project_settings(None, 'x')
        self.assertEqual(s['branch_prefix'], 'agent/')
        self.assertEqual(s['prune'], {'candidate_hours': 24, 'branch_hours': 24, 'stale_pr_days': 7})
        self.assertNotIn('resolvers', s)

    def test_values_are_kept_and_prune_is_merged_with_its_defaults(self):
        s = M.project_settings(json.dumps({'branch_prefix': 'bot/', 'test_workflows': ['tests.yml'],
                                           'prune': {'stale_pr_days': 3}, 'resolvers': None,
                                           'treat_as': {'build.py.txt': '.py'},
                                           'committer': 'Merge Bot <bot@example.com>'}).encode(), 'x')
        self.assertEqual(s['prune'], {'candidate_hours': 24, 'branch_hours': 24, 'stale_pr_days': 3})
        self.assertIsNone(s['resolvers'])
        self.assertEqual(s['test_workflows'], ['tests.yml'])

    def test_unknown_keys_and_bad_values_are_refused(self):
        for raw in ('{"branch_prefixx": "a/"}', '[1]', 'not json', '{"branch_prefix": "agent"}',
                    '{"committer": "no email"}', '{"prune": {"stale_pr_days": 0}}', '{"prune": {"days": 3}}',
                    '{"resolvers": [{"name": "x"}]}', '{"treat_as": {"a": "py"}}', '{"test_workflows": "t.yml"}',
                    '{"identity_check": {"author": "A"}}', '{"resolvers": ["weave", "weave"]}',
                    '{"resolvers": ["kdiff3"]}', '{"resolvers": "weave"}', '{"main_branch": "-x"}',
                    '{"main_branch": "a..b"}', '{"main_branch": ""}', '{"test_workflows": ["dir/t.yml"]}',
                    '{"test_workflows": [{"file": "t.yml", "paths": []}]}',
                    '{"test_workflows": [{"file": "t.yml", "paths": ["!x"]}]}',
                    '{"test_workflows": [{"file": "t.yml", "when": "x"}]}', '[' * 100000 + ']' * 100000):
            with self.subTest(raw=raw), self.assertRaises(M.Stop) as e:
                M.project_settings(raw.encode(), 'cfg')
            self.assertEqual(e.exception.code, M.REFUSED)


    def test_resolvers_are_names_of_built_ins_and_a_command_is_refused(self):
        for rv in (['weave', 'mergiraf'], ['mergiraf'], [], None):
            self.assertEqual(M.project_settings(json.dumps({'resolvers': rv}).encode(), 'x')['resolvers'], rv)
        with self.assertRaises(M.Stop) as e:
            M.project_settings(json.dumps({'resolvers': [{'name': 'weave', 'command': ['sh', '-c', 'id']}]}).encode(),
                               'cfg')
        self.assertEqual(e.exception.code, M.REFUSED)
        self.assertIn('"command" is refused', str(e.exception))

    def test_main_branch_and_test_workflows_with_paths(self):
        s = M.project_settings(None, 'x')
        self.assertEqual(s['main_branch'], 'main')
        s = M.project_settings(json.dumps({'main_branch': 'trunk', 'test_workflows': [
            'tests.yml', {'file': 'test-action.yml', 'paths': ['render.py', '.github/workflows/test-action.yml']},
            {'file': 'docs.yml', 'paths': ['docs/**', '*.md']}, {'file': 'all.yaml'}]}).encode(), 'x')
        self.assertEqual(s['main_branch'], 'trunk')
        need = lambda files: M.needed_workflows(s, files)
        self.assertEqual(need(['app.py']), ['tests.yml', 'all.yaml'])
        self.assertEqual(need(['render.py']), ['tests.yml', 'test-action.yml', 'all.yaml'])
        self.assertEqual(need(['docs/a/b.txt', 'README.md']), ['tests.yml', 'docs.yml', 'all.yaml'])
        self.assertEqual(need(['sub/README.md']), ['tests.yml', 'all.yaml'])     # * stays within one name

    def test_path_globs(self):
        for pat, path, hit in (('**/x.py', 'x.py', True), ('**/x.py', 'a/b/x.py', True), ('a/**', 'a/b/c', True),
                               ('a/*', 'a/b/c', False), ('?.py', 'a.py', True), ('render.py', 'xrender.py', False),
                               ('a.b', 'aXb', False)):
            self.assertEqual(bool(M.path_glob(pat).fullmatch(path)), hit, (pat, path))


class ParseCheckTests(TempDirCase):
    """The parse checks never import a file of the repo or the caller's folder, and never crash."""
    def ctx(self, strict=False):
        return SimpleNamespace(ext_of=lambda label: Path(label).suffix, a=SimpleNamespace(strict=strict))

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
            got = {n: M.syntax_error(self.ctx(True), 'repo', n, here / n)
                   for n in ('good.py', 'bad.py', 'good.yml', 'bad.yml')}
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
        deep_json = b'[' * 200000 + b']' * 200000
        deep_yml = b'a: ' + b'[' * 200000 + b']' * 200000 + b'\n'
        versions = {'base': [b'X = 1\n'], 'old': [b'X = 1\n'], 'new': [b'X = 1\n']}
        self.assertTrue(M.accept(self.ctx(), 'repo', 'deep.py', deep_py, versions).startswith('does not parse'))
        self.assertIsNone(M.defs_of(deep_py))
        for name, data in (('deep.json', deep_json), ('deep.yml', deep_yml), ('deep.py', deep_py)):
            f = self.tmp / name
            f.write_bytes(data)
            with self.subTest(name=name):
                self.assertTrue(M.syntax_error(self.ctx(True), 'repo', name, f))

    def test_missing_pyyaml_is_a_setup_error_in_ci_mode_only(self):
        shadow = self.tmp / 'shadow' / 'yaml'
        shadow.mkdir(parents=True)
        (shadow / '__init__.py').write_text('raise ImportError("no yaml here")\n')
        f = self.tmp / 'a.yml'
        f.write_text('a: 1\n')
        old = os.environ.get('PYTHONPATH')
        os.environ['PYTHONPATH'] = str(shadow.parent)
        try:
            self.assertIsNone(M.syntax_error(self.ctx(False), 'repo', 'a.yml', f))
            with self.assertRaises(M.Stop) as e:
                M.syntax_error(self.ctx(True), 'repo', 'a.yml', f)
            self.assertIsNone(M.pyyaml_version())
        finally:
            if old is None:
                os.environ.pop('PYTHONPATH')
            else:
                os.environ['PYTHONPATH'] = old
        self.assertEqual(e.exception.code, M.ERROR)
        self.assertTrue(str(e.exception).startswith('setup: '))


class GroupTests(unittest.TestCase):
    def test_group_call_finds_the_group_after_an_optional_project(self):
        self.assertEqual(M.group_call(['ci', 'merge', '--main', 'a']), ('mt_ci', ['merge', '--main', 'a'], None))
        self.assertEqual(M.group_call(['--project', 'p', 'pr', 'open', 'abc']), ('mt_pr', ['open', 'abc'], 'p'))
        self.assertEqual(M.group_call(['--project=p', 'pr', 'wait', '3']), ('mt_pr', ['wait', '3'], 'p'))
        for argv in ([], ['--status'], ['abc123'], ['--project', 'p', 'abc'], ['audit', '--last', '2']):
            self.assertIsNone(M.group_call(argv), argv)

    def test_unbuilt_commands_exit_1_with_not_built(self):
        for argv in (['pr', 'open', 'abc'], ['pr', 'status'], ['pr', 'wait', '3'], ['pr', 'push', '3'],
                     ['pr', 'resolve', '3'], ['pr', 'land', '3'], ['pr', 'prune', '--apply'],
                     ['--project', 'p', 'pr', 'status', '4']):
            code, out, err = run_merge(argv)
            self.assertEqual((code, out), (1, ''), argv)
            self.assertIn('not built', err)

    def test_bad_group_usage_exits_2(self):
        for argv in (['ci'], ['ci', 'merge'], ['pr', 'wait'], ['ci', 'nope'], ['ci', 'land', '7']):
            self.assertEqual(run_merge(argv)[0], 2, argv)


class CiMergeTests(TempDirCase):
    def setUp(self):
        super().setUp()
        need(self, 'weave', 'mergiraf')          # ci merge refuses to run a resolver chain without its binaries
        self.r = Repo(self.tmp / 'repo')
        self.base = self.r.commit({'a.py': 'A = 1\n', 'b.py': 'B = 1\n'}, message='base\n')
        self.main = self.r.commit({'b.py': 'B = 2\n'}, [self.base], message='main moves\n')

    def builder(self, files=None, parents=None, **kw):
        kw.setdefault('message', 'Add the feature\n\nWhy it is needed.\n')
        return self.r.commit(files or {'a.py': 'A = 1\nA2 = 2\n'}, parents or [self.base], **kw)

    def test_replay_builds_k_with_main_as_parent_and_the_originals_message_and_author(self):
        c = self.builder(date=1650000000, tz='+0530')
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--ref', 'refs/heads/cand')
        self.assertEqual(code, 0, err)
        self.assertEqual(set(rec), RECORD_KEYS)
        k = out.strip()
        self.assertEqual((rec['k'], rec['status'], rec['exit'], rec['base'], rec['replayed']),
                         (k, 'ok', 0, self.base, True))
        hdr, msg = self.r.raw(k)
        ohdr, omsg = self.r.raw(c)
        self.assertEqual(hdr['parent'], [self.main])
        self.assertEqual(hdr['author'], ohdr['author'])
        self.assertTrue(hdr['author'][0].endswith('1650000000 +0530'))
        self.assertEqual(msg, omsg)
        self.assertEqual(self.r.show(k, 'a.py'), 'A = 1\nA2 = 2\n')
        self.assertEqual(self.r.show(k, 'b.py'), 'B = 2\n')
        self.assertTrue(rec['audit']['identical'])
        self.assertEqual(rec['ref'], 'refs/heads/cand')
        self.assertEqual(rec['subject'], 'Add the feature')
        self.assertEqual(set(rec['versions']), VERSION_KEYS)
        v = rec['versions']
        self.assertEqual(v['resolvers'], ['weave', 'mergiraf'])
        self.assertEqual(v['pyyaml'], subprocess.run([sys.executable, '-B', '-c', 'import yaml; print(yaml.__version__)'],
                                                     capture_output=True, text=True, cwd=self.tmp).stdout.strip())
        self.assertRegex(v['git'], r'^\d+\.\d+')
        for name in ('weave', 'mergiraf'):
            self.assertEqual(v[f'{name}_sha256'], LOCK[name]['platforms']['linux-x86_64']['binary_sha256'])
            self.assertIn(LOCK[name]['version'], v[name])
        self.assertEqual((rec['resolutions'], rec['files'], rec['tests_needed']), ([], ['a.py'], []))

    def test_head_on_main_already_lands_its_tree_with_nothing_replayed(self):
        c = self.builder(parents=[self.main])
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--ref', 'refs/heads/cand')
        self.assertEqual(code, 0, err)
        self.assertFalse(rec['replayed'])
        self.assertEqual(rec['base'], self.main)
        self.assertEqual(self.r.git('rev-parse', f'{out.strip()}^{{tree}}'), self.r.git('rev-parse', f'{c}^{{tree}}'))

    def test_later_commits_of_the_pr_are_part_of_k(self):
        c = self.builder()
        fix = self.r.commit({'a.py': 'A = 1\nA2 = 3\n'}, [c], message='Fix the test\n')
        code, rec, out, err = ci_merge(self.r, self.main, fix, c, '--ref', 'refs/heads/cand')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.r.show(out.strip(), 'a.py'), 'A = 1\nA2 = 3\n')
        self.assertEqual(self.r.raw(out.strip())[1], self.r.raw(c)[1])
        self.assertEqual(rec['message_from'], c)

    def test_amend_commit_replaces_the_message(self):
        c = self.builder()
        am = self.r.commit({}, [c], message='amend! Add the feature\n\nAdd the feature, better\n\nNew body.\n')
        code, rec, out, err = ci_merge(self.r, self.main, am, c, '--ref', 'refs/heads/cand')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.r.raw(out.strip())[1], 'Add the feature, better\n\nNew body.\n')
        self.assertEqual((rec['message_from'], rec['subject']), (am, 'Add the feature, better'))
        self.assertEqual(self.r.raw(out.strip())[0]['author'], self.r.raw(c)[0]['author'])

    def test_empty_amend_commit_is_refused(self):
        c = self.builder()
        am = self.r.commit({}, [c], message='amend! Add the feature\n')
        self.assertEqual(ci_merge(self.r, self.main, am, c)[0], 2)

    def test_committer_comes_from_mains_settings(self):
        main = self.r.commit({'.github/merge-tool.json': '{"committer": "Merge Bot <bot@example.com>"}\n'},
                             [self.main], message='settings\n')
        c = self.r.commit({'a.py': 'A = 9\n'}, [self.base], message='PR\n')
        code, rec, out, err = ci_merge(self.r, main, c, c, '--ref', 'refs/heads/cand')
        self.assertEqual(code, 0, err)
        self.assertEqual(rec['committer'], 'Merge Bot <bot@example.com>')
        self.assertTrue(self.r.raw(out.strip())[0]['committer'][0].startswith('Merge Bot <bot@example.com> '))
        self.assertEqual(rec['settings_from'], f'{main[:12]}:.github/merge-tool.json')
        main2 = self.r.commit({'.github/merge-tool.json': '{"branch_prefixx": 1}\n'}, [main], message='typo\n')
        self.assertEqual(ci_merge(self.r, main2, c, c)[0], 2)

    def test_settings_in_the_pr_are_not_read(self):
        c = self.r.commit({'a.py': 'A = 9\n', '.github/merge-tool.json': '{"branch_prefixx": 1}\n'}, [self.base],
                          message='PR adds a broken settings file\n')
        code, rec, _, err = ci_merge(self.r, self.main, c, c)
        self.assertEqual(code, 0, err)
        self.assertEqual(rec['settings_from'], 'defaults (no settings file in main)')

    def test_a_resolver_command_in_the_settings_is_refused_and_the_heads_settings_are_never_read(self):
        ran = self.tmp / 'ran.txt'
        cmd = json.dumps({'resolvers': [{'name': 'probe', 'include': ['*.py'], 'result': '{out}',
                                         'command': ['sh', '-c', f'echo x >> {ran}']}]}) + '\n'
        base = self.r.commit({'.github/merge-tool.json': cmd}, [self.main], message='settings\n')
        main = self.r.commit({'a.py': 'A = 5\n'}, [base], message='main edits A\n')
        c = self.r.commit({'a.py': 'A = 7\n'}, [base], message='PR edits A\n')
        code, rec, _, err = ci_merge(self.r, main, c, c)
        self.assertEqual(code, 2, err)
        self.assertIn('"command" is refused', rec['message'])
        main = self.r.commit({'a.py': 'A = 5\n'}, [self.main], message='main edits A\n')
        c = self.r.commit({'a.py': 'A = 7\n', '.github/merge-tool.json': cmd}, [self.main],
                          message='PR edits A and adds a resolver command\n')
        code, rec, _, err = ci_merge(self.r, main, c, c)
        self.assertEqual(code, 3, err)
        self.assertEqual(rec['settings_from'], 'defaults (no settings file in main)')
        self.assertNotIn('probe', [g['resolver'] for g in rec['gate']])
        self.assertFalse(ran.exists())

    def test_settings_from_reads_another_commit(self):
        cfg = self.r.commit({'.github/merge-tool.json': '{"committer": "Merge Bot <bot@example.com>"}\n'},
                            [self.base], message='settings elsewhere\n')
        c = self.builder()
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--settings-from', cfg)
        self.assertEqual(code, 0, err)
        self.assertEqual((rec['settings_from'], rec['committer']),
                         (f'{cfg[:12]}:.github/merge-tool.json', 'Merge Bot <bot@example.com>'))
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--settings-from', self.base)
        self.assertEqual(rec['settings_from'], f'defaults (no settings file in {self.base[:12]})')
        self.assertEqual(ci_merge(self.r, self.main, c, c, '--settings-from', 'f' * 40)[0], 2)

    def test_main_may_be_another_prs_candidate(self):
        first = self.builder({'c.py': 'C = 1\n'})
        code, _, k1, err = ci_merge(self.r, self.main, first, first, '--ref', 'refs/heads/cand1')
        self.assertEqual(code, 0, err)
        second = self.builder({'d.py': 'D = 1\n'}, message='Second PR\n')
        code, rec, out, err = ci_merge(self.r, k1.strip(), second, second, '--ref', 'refs/heads/cand2')
        self.assertEqual(code, 0, err)
        k2 = out.strip()
        self.assertEqual(self.r.raw(k2)[0]['parent'], [k1.strip()])
        self.assertEqual((self.r.show(k2, 'c.py'), self.r.show(k2, 'd.py')), ('C = 1\n', 'D = 1\n'))

    def test_without_settings_the_committer_is_the_originals(self):
        c = self.builder()
        code, rec, out, err = ci_merge(self.r, self.main, c, c)
        self.assertEqual(code, 0, err)
        self.assertEqual(rec['committer'], 'Test Committer <committer@example.com>')
        self.assertEqual(rec['settings_from'], 'defaults (no settings file in main)')

    def test_config_option_overrides_and_resolvers_null_skips_the_first_pass(self):
        main = self.r.commit({'a.py': 'A = 5\n'}, [self.main], message='main edits A\n')
        c = self.builder({'a.py': 'A = 7\n'})
        cfg = self.tmp / 'cfg.json'
        cfg.write_text('{"resolvers": null}')
        code, rec, out, err = ci_merge(self.r, main, c, c, '--config', str(cfg), env={'GITHUB_ACTIONS': 'false'})
        self.assertEqual(code, 3, err)
        self.assertEqual((rec['gate'], rec['k'], out), ([], None, ''))
        self.assertEqual(rec['conflicts'][0]['file'], 'a.py')
        self.assertEqual(rec['conflicts'][0]['blocks'][0]['new'], 'A = 7\n')
        self.assertIn('first pass: no resolvers configured', err)
        self.assertIn('NEW (1 lines)', err)
        code, rec, out, err = ci_merge(self.r, main, c, c, '--config', str(cfg), env={'GITHUB_ACTIONS': 'true'})
        self.assertEqual((code, rec['status']), (2, 'refused'), err)
        self.assertIn('GITHUB_ACTIONS=true', rec['message'])

    def test_refusals_exit_2(self):
        c = self.builder()
        other = self.r.commit({'a.py': 'A = 3\n'}, [self.base], message='other\n')
        merge2 = self.r.commit({}, [c, other], message='two parents\n')
        on_main = self.r.commit({'c.py': 'C = 1\n'}, [self.main], message='on main\n')
        main2 = self.r.commit({}, [on_main], message='later\n')
        same = self.r.commit({'b.py': 'B = 2\n'}, [self.base], message='same as main\n')
        for main, head, orig, why in ((self.main, 'f' * 40, c, 'no such commit'),
                                      (self.main, c, other, 'not in the history'),
                                      (self.main, merge2, merge2, 'parents'),
                                      (main2, on_main, on_main, 'already in main'),
                                      (self.main, same, same, 'nothing to land')):
            with self.subTest(why=why):
                code, rec, out, err = ci_merge(self.r, main, head, orig)
                self.assertEqual((code, rec['status'], out), (2, 'refused', ''), err)
                self.assertIn(why, rec['message'])

    def test_json_dash_puts_only_the_record_on_stdout(self):
        c = self.builder()
        code, out, err = run_merge(['ci', 'merge', '--repo', str(self.r.path), '--main', self.main, '--head', c,
                                    '--original', c, '--json', '-'])
        self.assertEqual(code, 0, err)
        rec = json.loads(out)
        self.assertEqual(rec['exit'], 0)
        self.assertNotIn(rec['k'], self.r.git('rev-list', '--all'))   # no --ref: the source repo is untouched

    def test_work_folder_is_kept_and_must_be_empty(self):
        c = self.builder()
        work = self.tmp / 'work'
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--work', str(work))
        self.assertEqual(code, 0, err)
        self.assertEqual(rec['work'], str(work))
        self.assertTrue((work / 'state' / 'logs' / 'merge.log').is_file())
        self.assertEqual(subprocess.run(['git', '-C', str(work / 'repo'), 'rev-parse', 'HEAD'], capture_output=True,
                                        text=True, env=git_env()).stdout.strip(), out.strip())
        self.assertEqual(ci_merge(self.r, self.main, c, c, '--work', str(work))[0], 2)

    def test_identity_check_of_mains_settings_applies_to_the_original(self):
        main = self.r.commit({'.github/merge-tool.json': '{"identity_check": {"author": "Someone <s@example.com>"}}'},
                             [self.main], message='settings\n')
        c = self.builder()
        code, rec, _, err = ci_merge(self.r, main, c, c)
        self.assertEqual(code, 6, err)
        self.assertIn(f'author {AUTHOR[0]} <{AUTHOR[1]}> is not the expected', rec['message'])


RESOLVED = 'Resolved-File: a.py | agent choice 1=new | sha256=' + 'ab' * 32


class CiHardeningTests(TempDirCase):
    """What ci merge refuses, fails closed on, or neutralizes, because it runs next to a token that can write."""
    def setUp(self):
        super().setUp()
        self.r = Repo(self.tmp / 'repo')
        self.base = self.r.commit({'a.py': 'A = 1\n', 'b.py': 'B = 1\n',
                                   '.github/merge-tool.json': '{"resolvers": []}\n'}, message='base\n')
        self.main = self.r.commit({'b.py': 'B = 2\n'}, [self.base], message='main moves\n')

    def builder(self, files=None, parents=None, message='Add the feature\n\nWhy it is needed.\n'):
        return self.r.commit(files or {'a.py': 'A = 1\nA2 = 2\n'}, parents or [self.base], message=message)

    def entry(self, parent, mode, path, value, message='PR\n'):
        """A commit on `parent` with one index entry of `mode` (value: link target, or a commit sha)."""
        idx = self.r.path / '.git' / 'tmp-index-entry'
        env = {'GIT_INDEX_FILE': str(idx)}
        self.r.git('read-tree', parent, env=env)
        if mode == 'delete':
            self.r.git('update-index', '--force-remove', '--', path, env=env)
        else:
            obj = value if mode == '160000' else self.r.git('hash-object', '-w', '--stdin', inp=value.encode())
            self.r.git('update-index', '--add', '--cacheinfo', f'{mode},{obj},{path}', env=env)
        tree = self.r.git('write-tree', env=env)
        idx.unlink()
        return self.r.git('commit-tree', tree, '-p', parent, inp=message.encode(), env={
            'GIT_AUTHOR_NAME': AUTHOR[0], 'GIT_AUTHOR_EMAIL': AUTHOR[1], 'GIT_AUTHOR_DATE': '1700000000 +0000'})

    def refused(self, main, head, original, why, *extra):
        code, rec, out, err = ci_merge(self.r, main, head, original, *extra)
        self.assertEqual((code, rec['status'], out), (2, 'refused', ''), err)
        self.assertIn(why, rec['message'])
        return rec

    # ---- fail closed ------------------------------------------------------------------
    def test_a_missing_or_wrong_binary_of_the_chain_is_a_setup_error(self):
        main = self.r.commit({'.github/merge-tool.json': '{"resolvers": ["weave"]}\n'}, [self.main], message='s\n')
        c = self.builder()
        ran = self.tmp / 'ran'
        fake = self.tmp / 'weave-driver'
        fake.write_text(f'#!/bin/sh\necho ran > {ran}\necho weave 0.7.1\n')
        fake.chmod(0o755)
        for path, why in ((str(self.tmp / 'nope'), 'resolver weave has no binary'),
                          (str(fake), f'weave binary {fake} has sha256 {hashlib.sha256(fake.read_bytes()).hexdigest()}')):
            with self.subTest(why=why):
                code, rec, out, err = ci_merge(self.r, main, c, c, env={'MERGE_TOOL_WEAVE': path})
                self.assertEqual((code, rec['status'], rec['k']), (1, 'error', None), err)
                self.assertTrue(rec['message'].startswith('setup: '), rec['message'])
                self.assertIn(why, rec['message'])
                self.assertEqual(set(rec['versions']), VERSION_KEYS)
        self.assertFalse(ran.exists(), 'a binary with the wrong sha256 was run')

    def test_an_empty_chain_needs_no_binary(self):
        c = self.builder()
        code, rec, out, err = ci_merge(self.r, self.main, c, c, env={'MERGE_TOOL_WEAVE': '/nonexistent/w',
                                                                     'MERGE_TOOL_MERGIRAF': '/nonexistent/m'})
        self.assertEqual(code, 0, err)
        v = rec['versions']
        self.assertEqual((v['resolvers'], v['weave'], v['weave_sha256'], v['mergiraf']), ([], 'missing', None, 'missing'))

    def test_without_pyyaml_ci_merge_stops_with_setup(self):
        shadow = self.tmp / 'shadow' / 'yaml'
        shadow.mkdir(parents=True)
        (shadow / '__init__.py').write_text('raise ImportError("no yaml here")\n')
        c = self.builder()
        code, rec, out, err = ci_merge(self.r, self.main, c, c, env={'PYTHONPATH': str(shadow.parent)})
        self.assertEqual(code, 1, err)
        self.assertTrue(rec['message'].startswith('setup: PyYAML cannot be imported'), rec['message'])
        self.assertIsNone(rec['versions']['pyyaml'])

    # ---- attributes -----------------------------------------------------------------------
    def test_no_gitattributes_line_changes_how_a_conflict_is_seen(self):
        """Each attribute that info/attributes overrides, set in main's .gitattributes: the conflict and its
        block text stay exactly as without it, and no filter runs."""
        ran = self.tmp / 'filter-ran'
        env = {'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'filter.probe.smudge',
               'GIT_CONFIG_VALUE_0': f'echo smudge >> {ran}; cat', 'GIT_CONFIG_KEY_1': 'filter.probe.clean',
               'GIT_CONFIG_VALUE_1': f'echo clean >> {ran}; cat'}
        base = self.r.commit({'limits.py': 'LIMIT = 20  # $Id$\n'}, [self.main], message='limits\n')
        c = self.r.commit({'limits.py': 'LIMIT = 40  # $Id$\n'}, [base], message='PR raises the limit\n')
        for line in ('*.py merge=union', '*.py filter=probe', '*.py ident', '*.py text eol=crlf',
                     '*.py working-tree-encoding=UTF-16', '*.py conflict-marker-size=3', '* merge=binary',
                     '* -merge'):
            with self.subTest(line=line):
                main = self.r.commit({'limits.py': 'LIMIT = 30  # $Id$\n', '.gitattributes': line + '\n'}, [base],
                                     message=f'main: {line}\n')
                code, rec, out, err = ci_merge(self.r, main, c, c, env=env)
                self.assertEqual(code, 3, err)
                self.assertEqual(rec['conflicted'], ['limits.py'])
                b = rec['conflicts'][0]['blocks'][0]
                self.assertEqual({k: b[k] for k in ('old', 'base', 'new')},
                                 {'old': 'LIMIT = 30  # $Id$\n', 'base': 'LIMIT = 20  # $Id$\n',
                                  'new': 'LIMIT = 40  # $Id$\n'})
        self.assertFalse(ran.exists(), 'a filter of .gitattributes ran')

    def test_the_clone_gets_the_attributes_line_before_checkout(self):
        c = self.builder()
        work = self.tmp / 'work'
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--work', str(work))
        self.assertEqual(code, 0, err)
        self.assertEqual((work / 'repo' / '.git' / 'info' / 'attributes').read_text(), M.CLONE_ATTRIBUTES)
        self.assertEqual(M.CLONE_ATTRIBUTES,
                         '* merge -filter -ident -text -working-tree-encoding !conflict-marker-size\n')

    # ---- refusals ---------------------------------------------------------------------------
    def test_symlinks_and_submodules_in_the_change_are_refused(self):
        link = self.entry(self.base, '120000', 'docs/passwd', '/etc/passwd')
        self.refused(self.main, link, link, 'docs/passwd (symlink, mode 000000 -> 120000)')
        retyped = self.entry(self.base, '120000', 'a.py', '/etc/passwd')
        self.refused(self.main, retyped, retyped, 'a.py (symlink, mode 100644 -> 120000)')
        sub = self.entry(self.base, '160000', 'vendor/lib', self.base)
        self.refused(self.main, sub, sub, 'vendor/lib (submodule, mode 000000 -> 160000)')
        main = self.entry(self.main, '120000', 'old-link', 'a.py', message='main has a link\n')
        drop = self.entry(main, 'delete', 'old-link', None, message='PR removes the link\n')
        code, rec, out, err = ci_merge(self.r, self.r.commit({}, [main], message='main moves on\n'), drop, drop)
        self.assertEqual(code, 0, err)           # deleting a link adds or alters none

    def test_a_skip_ci_text_in_the_landing_message_is_refused(self):
        for msg in ('Add it [skip ci]\n', 'Add it\n\nBody [CI SKIP] here.\n', '[no ci] Add it\n',
                    'Add it [skip actions]\n', 'Add it [Actions Skip]\n', 'Add it\n\nBody.\n\n\nskip-checks: true\n',
                    'Add it\n\nSkip-Checks:true\n'):
            with self.subTest(msg=msg):
                c = self.builder(message=msg)
                rec = self.refused(self.main, c, c, 'holds')
                self.assertIsNone(rec['k'])
        c = self.builder()
        am = self.r.commit({}, [c], message='amend! Add the feature\n\nAdd the feature [skip ci]\n')
        self.refused(self.main, am, c, "'[skip ci]'")
        c = self.builder(message='Teach the runner to skip CI for docs\n\nskip ci is not a marker without brackets.\n')
        self.assertEqual(ci_merge(self.r, self.main, c, c)[0], 0)

    def test_an_original_whose_parent_is_not_on_main_is_refused(self):
        other = self.builder({'c.py': 'C = 1\n'}, message="another builder's commit\n")
        c = self.builder(parents=[other])
        self.refused(self.main, c, c, f'the parent {other[:12]} of original {c[:12]} is not in the history of main')

    def test_merge_commits_in_the_head(self):
        c = self.builder()
        other = self.builder({'c.py': 'C = 1\n'}, message='not on main\n')
        trailer = f'merge-tool: resolve\n\nMerge-Tool-Resolution: 1\n{RESOLVED}\n'
        three = self.r.commit({}, [c, self.base, self.main], message=trailer)
        self.refused(self.main, three, c, 'with 3 parents that is not a resolution commit')
        by_hand = self.r.commit({}, [c, self.main], message="Merge branch 'main'\n")
        self.refused(self.main, by_hand, c, 'not a resolution commit')
        off_main = self.r.commit({}, [c, other], message=trailer)
        self.refused(self.main, off_main, c, f'its second parent {other[:12]} is not in the history of main')
        bad = self.r.commit({}, [c, self.main], message='r\n\nMerge-Tool-Resolution: 1\nResolved-File: a.py | x\n')
        self.refused(self.main, bad, c, 'malformed line')

    def test_a_resolution_commit_is_named_in_the_record_and_the_original_is_found(self):
        c = self.builder()
        x = self.r.commit({'a.py': 'A = 1\nA2 = 2\n', 'b.py': 'B = 2\n'}, [c, self.main],
                          message=f'merge-tool: resolve conflicts\n\nMerge-Tool-Resolution: 1\n{RESOLVED}\n')
        fix = self.r.commit({'d.py': 'D = 1\n'}, [x], message='Fix after the resolution\n')
        main2 = self.r.commit({'e.py': 'E = 1\n'}, [self.main], message='main moves again\n')
        code, rec, out, err = ci_merge(self.r, main2, fix, None)
        self.assertEqual(code, 0, err)
        self.assertEqual((rec['original'], rec['base'], rec['message_from']), (c, self.main, c))
        self.assertEqual(rec['resolutions'], [{'commit': x, 'file': 'a.py', 'how': 'agent choice 1=new',
                                               'sha256': 'ab' * 32}])
        au = rec['audit']
        self.assertFalse(au['identical'])
        self.assertIn({'file': 'a.py', 'by': f'resolution {x[:12]}: agent choice 1=new'}, au['changed'])
        self.assertIn('+A2 = 2', au['file_diffs']['a.py']['builder'])
        self.assertEqual(sorted(rec['files']), ['a.py', 'd.py'])

    def test_the_original_defaults_to_the_oldest_commit_of_the_first_parent_chain_not_on_main(self):
        c = self.builder()
        fix = self.r.commit({'a.py': 'A = 1\nA2 = 3\n'}, [c], message='Fix\n')
        code, rec, out, err = ci_merge(self.r, self.main, fix, None, '--ref', 'refs/heads/cand')
        self.assertEqual(code, 0, err)
        self.assertEqual(rec['original'], c)
        self.assertEqual(self.r.raw(out.strip())[1], 'Add the feature\n\nWhy it is needed.\n')

    def test_config_is_refused_under_github_actions(self):
        c = self.builder()
        cfg = self.tmp / 'cfg.json'
        cfg.write_text('{}')
        code, rec, out, err = ci_merge(self.r, self.main, c, c, '--config', str(cfg), env={'GITHUB_ACTIONS': 'true'})
        self.assertEqual(code, 2, err)
        self.assertIn('--config is refused when GITHUB_ACTIONS=true', rec['message'])
        self.assertEqual(ci_merge(self.r, self.main, c, c, '--config', str(cfg))[0], 0)
        self.refused(self.main, c, c, 'exclude each other', '--config', str(cfg), '--settings-from', self.main)

    def test_needed_test_workflows_come_from_the_files_k_changes(self):
        main = self.r.commit({'.github/merge-tool.json': json.dumps({'resolvers': [], 'test_workflows': [
            'tests.yml', {'file': 'docs.yml', 'paths': ['docs/**']}, {'file': 'app.yml', 'paths': ['*.py']}]})},
            [self.main], message='settings\n')
        c = self.builder({'docs/x.md': 'x\n'})
        code, rec, out, err = ci_merge(self.r, main, c, c)
        self.assertEqual(code, 0, err)
        self.assertEqual((rec['files'], rec['tests_needed']), (['docs/x.md'], ['tests.yml', 'docs.yml']))

    def test_k_that_changes_a_file_the_pr_does_not_change_is_exit_6(self):
        c = self.builder()
        pick = M.step_pick

        def bad_pick(ctx, cm, resume):            # a replay that also deletes b.py, which the PR never touched
            pick(ctx, cm, resume)
            ctx.git('rm', '-q', '--', 'b.py')
            ctx.git('commit', '-q', '--amend', '--no-edit', '--no-verify', env=cm['commit_env'])
        out = self.tmp / 'rec.json'
        a = argparse.Namespace(main=self.main, head=c, original=c, repo=str(self.r.path), config=None,
                               settings_from=None, json=str(out), work=None, ref=None, mergiraf=None, weave=None)
        saved = {k: os.environ.get(k) for k in ('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM')}
        os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
        M.step_pick = bad_pick
        try:
            with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
                code = M.ci_merge(a)
        finally:
            M.step_pick = pick
            M.SAY_FILE = None
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        rec = json.loads(out.read_text())
        self.assertEqual((code, rec['status']), (6, 'verify'), err.getvalue())
        self.assertIn('K changes 1 file(s) the PR does not change: b.py', rec['message'])


class CiParserTests(unittest.TestCase):
    def test_ci_merge_takes_settings_from_and_an_optional_original(self):
        code, out, err = run_merge(['ci', 'merge', '--help'])
        self.assertEqual(code, 0, err)
        self.assertIn('--settings-from SHA', out)
        self.assertRegex(out, r'\[--original SHA\]')


class ActionTests(unittest.TestCase):
    def test_action_sets_up_python_314_and_pyyaml_603_pinned_by_hash(self):
        text = (ROOT / 'action.yml').read_text()
        self.assertRegex(text, r"uses: actions/setup-python@v\d+\n +with:\n +python-version: '3\.14'\n")
        self.assertRegex(text, r'PyYAML==6\.0\.3 --hash=sha256:[0-9a-f]{64}\b')
        self.assertIn('--require-hashes', text)
        self.assertIn('--only-binary :all:', text)
        # binaries first: on a platform without a tools.lock entry the action stops there with exit 2
        self.assertLess(text.index('setup_tools.py'), text.index('--require-hashes'))


class LocalModeTests(TempDirCase):
    """The local mode of today keeps working next to the new command groups."""

    def test_init_status_and_a_local_replay_without_push(self):
        origin = self.tmp / 'origin.git'
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(origin)], check=True, env=git_env())
        r = Repo(self.tmp / 'work')
        base = r.commit({'a.py': 'A = 1\n'}, message='base\n')
        r.git('update-ref', 'refs/heads/main', base)
        r.git('checkout', '-q', 'main')
        r.git('remote', 'add', 'origin', str(origin))
        r.git('push', '-q', 'origin', 'main')
        c = r.commit({'b.py': 'B = 1\n'}, [base], message='builder\n')
        home = {'MERGE_TOOL_HOME': str(self.tmp / 'home')}
        code, out, err = run_merge(['init', '--project', 'demo', '--repo', str(r.path)], env=home)
        self.assertEqual(code, 0, out + err)
        code, out, err = run_merge(['--project', 'demo', '--status'], env=home)
        self.assertEqual((code, out.strip()), (0, 'no stopped run'))
        r.git('commit', '-q', '--allow-empty', '-m', 'main moves',
              env={'GIT_AUTHOR_NAME': 'Main', 'GIT_AUTHOR_EMAIL': 'main@example.com'})
        r.git('push', '-q', 'origin', 'main')
        code, out, err = run_merge(['--project', 'demo', '--no-push', '--no-github', c], env=home)
        self.assertEqual(code, 0, out + err)
        self.assertIn('== merge done ==', out)
        self.assertEqual(r.git('log', '-1', '--format=%s%n%P', 'HEAD').split('\n'),
                         ['builder', r.git('rev-parse', 'HEAD^')])
        self.assertEqual(r.show('HEAD', 'b.py'), 'B = 1\n')
        self.assertFalse(list(ROOT.glob('state')), 'tests must not write state/ into the repo')


class GitEnvTests(TempDirCase):
    def test_a_commit_without_an_author_fails_under_git_env(self):
        r = Repo(self.tmp / 'r')
        tree = r.git('write-tree')
        self.assertTrue(r.git('commit-tree', tree, inp=b'x\n',
                              env={'GIT_AUTHOR_NAME': AUTHOR[0], 'GIT_AUTHOR_EMAIL': AUTHOR[1]}))
        p = subprocess.run(['git', '-C', str(r.path), 'commit-tree', tree], input=b'x\n', capture_output=True,
                           env=git_env())
        self.assertNotEqual(p.returncode, 0, 'git guessed an author; git_env must refuse that on every machine')


if __name__ == '__main__':
    unittest.main()
