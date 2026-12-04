"""Unit tests of the PR-mode core in merge.py, the ci/pr command groups, and the local mode.

Run:  python3 -B -m unittest discover -s tests -p '*_tests.py'     (from the repo root)
  or: cd tests && python3 -B -m unittest -v core_tests
"""
import importlib.util
import json
import subprocess
import sys
import unittest

from gitfix import AUTHOR, MERGE, ROOT, Repo, TempDirCase, ci_merge, git_env, run_merge


def load_merge():
    spec = importlib.util.spec_from_file_location('merge_under_test', MERGE)
    mod = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    spec.loader.exec_module(mod)
    return mod


M = load_merge()

RECORD_KEYS = {'schema', 'kind', 'status', 'exit', 'message', 'main', 'head', 'original', 'base', 'change', 'k',
               'replayed', 'message_from', 'subject', 'author', 'committer', 'settings_from', 'settings',
               'versions', 'audit', 'conflicted', 'auto_resolved', 'gate', 'choices', 'names', 'conflicts', 'ref',
               'work', 'started', 'seconds'}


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
                    '{"identity_check": {"author": "A"}}'):
            with self.subTest(raw=raw), self.assertRaises(M.Stop) as e:
                M.project_settings(raw.encode(), 'cfg')
            self.assertEqual(e.exception.code, M.REFUSED)


class GroupTests(unittest.TestCase):
    def test_group_call_finds_the_group_after_an_optional_project(self):
        self.assertEqual(M.group_call(['ci', 'merge', '--main', 'a']), ('mt_ci', ['merge', '--main', 'a'], None))
        self.assertEqual(M.group_call(['--project', 'p', 'pr', 'open', 'abc']), ('mt_pr', ['open', 'abc'], 'p'))
        self.assertEqual(M.group_call(['--project=p', 'pr', 'wait', '3']), ('mt_pr', ['wait', '3'], 'p'))
        for argv in ([], ['--status'], ['abc123'], ['--project', 'p', 'abc'], ['audit', '--last', '2']):
            self.assertIsNone(M.group_call(argv), argv)

    def test_unbuilt_commands_exit_1_with_not_built(self):
        for argv in (['ci', 'dispatch-tests'], ['ci', 'queue'], ['ci', 'prune'],
                     ['pr', 'open', 'abc'], ['pr', 'status'], ['pr', 'wait', '3'], ['pr', 'push', '3'],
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
        self.assertIn('merge.py', rec['versions'])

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

    def test_resolver_command_comes_from_the_base_even_when_the_head_changes_it(self):
        ran = self.tmp / 'ran.txt'

        def settings(word):
            return json.dumps({'resolvers': [{'name': 'probe', 'include': ['*.py'], 'result': '{out}',
                                              'command': ['sh', '-c', f'echo {word} >> {ran}']}]}) + '\n'
        base = self.r.commit({'.github/merge-tool.json': settings('base')}, [self.main], message='settings\n')
        main = self.r.commit({'a.py': 'A = 5\n'}, [base], message='main edits A\n')
        c = self.r.commit({'a.py': 'A = 7\n', '.github/merge-tool.json': settings('head')}, [base],
                          message='PR edits A and swaps the resolver command\n')
        code, rec, _, err = ci_merge(self.r, main, c, c)
        self.assertEqual(code, 3, err)
        self.assertEqual(ran.read_text(), 'base\n')
        self.assertEqual([g['resolver'] for g in rec['gate']], ['probe'])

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
        code, rec, out, err = ci_merge(self.r, main, c, c, '--config', str(cfg))
        self.assertEqual(code, 3, err)
        self.assertEqual((rec['gate'], rec['k'], out), ([], None, ''))
        self.assertEqual(rec['conflicts'][0]['file'], 'a.py')
        self.assertEqual(rec['conflicts'][0]['blocks'][0]['new'], 'A = 7\n')
        self.assertIn('first pass: no resolvers configured', err)
        self.assertIn('NEW (1 lines)', err)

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


if __name__ == '__main__':
    unittest.main()
