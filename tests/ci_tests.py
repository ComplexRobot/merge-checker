"""Tests of `merge.py ci run` (mt_ci.py) and of examples/project/.

No test calls GitHub: a stand-in `gh` on PATH answers from a JSON file and records every call, and a local bare
repo is the remote. The core is a stand-in (to provoke each exit) or the real merge.py.

Run:  python3 -B -m unittest discover -s tests -p '*_tests.py'     (from the repo root)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from gitfix import AUTHOR, MERGE, ROOT, Repo, TempDirCase, git_env

sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
import mt_ci  # noqa: E402

try:
    import yaml
except ImportError:                               # the workflow tests need PyYAML; the rest do not
    yaml = None

EXAMPLES = ROOT / 'examples' / 'project'
REAL_GIT = shutil.which('git')
TOKEN = 'ghs_standintoken0123456789'
REPO_NAME = 'o/r'

GH = r'''
import json, os, subprocess, sys
from urllib.parse import parse_qs, urlsplit
argv = sys.argv[1:]
stdin = sys.stdin.read() if '--input' in argv else ''
with open(os.environ['FAKE_GH_LOG'], 'a') as f:
    f.write(json.dumps({'argv': argv, 'stdin': stdin, 'token': os.environ.get('GH_TOKEN', ''), 'cwd': os.getcwd()}) + '\n')
path_st = os.environ['FAKE_GH_STATE']
st = json.load(open(path_st))
def save():
    json.dump(st, open(path_st, 'w'))
def fail(msg):
    sys.stderr.write(msg + '\n')
    sys.exit(1)
def on_remote(sha):
    return subprocess.run([os.environ['FAKE_REAL_GIT'], '-C', os.environ['FAKE_GH_REMOTE'], 'cat-file', '-e',
                           sha + '^{commit}'], capture_output=True).returncode == 0
if argv[:1] == ['api']:
    rest, method = argv[1:], 'GET'
    if rest[0] == '-X':
        method, rest = rest[1], rest[2:]
    u = urlsplit(rest[0])
    parts, query = u.path.split('/'), parse_qs(u.query)
    body = json.loads(stdin) if stdin else None
    if parts[:1] != ['repos'] or '/'.join(parts[1:3]) != st['repo']:
        fail('HTTP 404: Not Found')
    t = parts[3:]
    if method == 'GET' and t[:1] == ['pulls'] and len(t) == 2:
        if t[1] not in st['pulls']:
            fail('HTTP 404: Not Found')
        print(json.dumps(st['pulls'][t[1]]))
    elif method == 'POST' and t[:1] == ['statuses']:
        if not on_remote(t[1]):
            fail('HTTP 422: No commit found for SHA: ' + t[1])
        st['statuses'].append(dict(body, sha=t[1]))
        save()
        print('{}')
    elif method == 'GET' and t[:1] == ['issues'] and t[2:] == ['comments']:
        page = int(query.get('page', ['1'])[0])
        mine = [c for c in st['comments'] if c['issue'] == int(t[1])]
        print(json.dumps(mine[(page - 1) * 100:page * 100]))
    elif method == 'POST' and t[:1] == ['issues'] and t[2:] == ['comments']:
        st['next_id'] += 1
        st['comments'].append({'id': st['next_id'], 'issue': int(t[1]), 'body': body['body'],
                               'user': {'login': 'github-actions[bot]'}})
        save()
        print(json.dumps(st['comments'][-1]))
    elif method == 'PATCH' and t[:2] == ['issues', 'comments']:
        for c in st['comments']:
            if c['id'] == int(t[2]):
                if c['user']['login'] != 'github-actions[bot]':
                    fail('HTTP 403: not yours')
                c['body'] = body['body']
                save()
                print(json.dumps(c))
                break
        else:
            fail('HTTP 404: Not Found')
    else:
        fail('stand-in gh: unknown call ' + ' '.join(argv))
elif argv[:2] == ['workflow', 'run']:
    st['dispatches'].append({'file': argv[2], 'argv': argv[3:]})
    save()
    print('Created workflow_dispatch event for %s' % argv[2])
    print('https://github.com/%s/actions/runs/%d' % (st['repo'], 9000 + len(st['dispatches'])))
else:
    fail('stand-in gh: unknown call ' + ' '.join(argv))
'''

# A stand-in for the core with the interface of M1b: --original optional, --settings-from.
CORE = r'''
import argparse, json, os, subprocess, sys
p = argparse.ArgumentParser()
p.add_argument('group'); p.add_argument('cmd')
for o in ('--repo', '--main', '--head', '--settings-from', '--json', '--ref', '--original', '--config'):
    p.add_argument(o)
a = p.parse_args()
with open(os.environ['FAKE_CORE_LOG'], 'a') as f:
    f.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'cwd_entries': os.listdir('.'),
                        'tokens': [k for k in ('GH_TOKEN', 'GITHUB_TOKEN') if k in os.environ],
                        'safe_path': sys.flags.safe_path, 'dont_write_bytecode': sys.flags.dont_write_bytecode}) + '\n')
mode = os.environ.get('FAKE_CORE_MODE', 'ok')
def git(*args, inp=None):
    return subprocess.run(['git', '-C', a.repo] + list(args), capture_output=True, input=inp, check=True).stdout.decode().strip()
rec = {'k': None, 'original': a.head, 'versions': {'merge.py': 'stand-in', 'weave': '0.7.1'}}
code = {'ok': 0, 'changed': 0, 'conflict': 3, 'dup': 13, 'refused': 2, 'setup': 1, 'verify': 6, 'odd': 9, 'norecord': 1}[mode]
if mode in ('ok', 'changed'):
    who = git('log', '-1', '--format=%an%x00%ae%x00%ad', '--date=raw', a.head).split('\0')
    msg = git('log', '-1', '--format=%B', a.head) + '\n'
    env = dict(os.environ, GIT_AUTHOR_NAME=who[0], GIT_AUTHOR_EMAIL=who[1], GIT_AUTHOR_DATE=who[2],
               GIT_COMMITTER_DATE='1800000000 +0000')
    k = subprocess.run(['git', '-C', a.repo, 'commit-tree', a.head + '^{tree}', '-p', a.main], input=msg.encode(),
                       capture_output=True, env=env, check=True).stdout.decode().strip()
    git('update-ref', a.ref, k)
    rec['k'] = k
    rec['audit'] = {'identical': True, 'changed': []} if mode == 'ok' else {'identical': False, 'changed': [
        {'file': 'a.py', 'by': 'resolution 0123456789ab: agent choice 1=both'},
        {'file': 'x`y\n](http://evil)', 'by': 'git three-way merge, no conflict'}]}
elif mode == 'conflict':
    rec['conflicts'] = [{'file': 'a.py', 'blocks': [{'n': 1, 'old': 'SECRET_OLD_TEXT', 'new': 'SECRET_NEW_TEXT'},
                                                   {'n': 2, 'old': 'SECRET_OLD_TEXT', 'new': 'x'}]},
                        {'file': 'b`c.py', 'blocks': [{'n': 1, 'old': 'SECRET_OLD_TEXT', 'new': 'y'}]}]
elif mode == 'dup':
    rec['names'] = {'new': ['a.py: helper defined 2 times (lines 1, 9)'], 'checked': ['a.py']}
if mode != 'norecord':
    open(a.json, 'w').write(json.dumps(rec))
if code == 0:
    print(rec['k'])
sys.exit(code)
'''

DRIVER = r'''
import os, sys, types
sys.dont_write_bytecode = True
sys.path.insert(0, os.environ['MT_ROOT'])
import mt_ci
sys.exit(mt_ci.main(sys.argv[2:], core=types.SimpleNamespace(__file__=sys.argv[1])))
'''

GIT_WRAP = r'''
import json, os, sys
argv = sys.argv[1:]
i = 0
while i < len(argv) and argv[i] in ('-C', '-c'):
    i += 2
with open(os.environ['FAKE_GIT_LOG'], 'a') as f:
    f.write(json.dumps({'sub': argv[i] if i < len(argv) else '', 'argv': argv,
                        'token': bool(os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN'))}) + '\n')
os.execv(os.environ['FAKE_REAL_GIT'], ['git'] + argv)
'''

SETTINGS = {'branch_prefix': 'agent/', 'main_branch': 'main', 'resolvers': ['weave', 'mergiraf'],
            'test_workflows': ['tests.yml', {'file': 'test-action.yml', 'paths': ['render.py', 'action.yml']}]}


def script(path, body):
    path.write_text(f'#!{sys.executable} -B\n' + textwrap.dedent(body))
    path.chmod(0o755)
    return path


class CiRunCase(TempDirCase):
    settings = SETTINGS
    core_mode = 'ok'

    def setUp(self):
        super().setUp()
        t = self.tmp
        self.bin = t / 'bin'
        self.bin.mkdir()
        script(self.bin / 'gh', GH)
        self.core = script(t / 'core.py', CORE)
        self.driver = script(t / 'driver.py', DRIVER)
        self.remote = t / 'remote.git'
        subprocess.run([REAL_GIT, 'init', '-q', '--bare', '-b', 'main', str(self.remote)], check=True, env=git_env())
        self.rgit('config', 'uploadpack.allowAnySHA1InWant', 'true')
        self.w = Repo(t / 'work')
        self.m0 = self.w.commit({'.github/merge-tool.json': json.dumps(self.settings),
                                 '.github/workflows/tests.yml': 'name: Tests\n', 'a.py': 'A = 1\n',
                                 'render.py': 'R = 1\n', 'README.md': 'readme\n'}, message='base\n')
        self.push(self.m0, 'main')
        self.checkout = t / 'checkout'
        subprocess.run([REAL_GIT, 'clone', '-q', str(self.remote), str(self.checkout)], check=True, env=git_env())
        self.state_file, self.gh_log, self.core_log = t / 'gh-state.json', t / 'gh-log.jsonl', t / 'core-log.jsonl'
        self.git_log = t / 'git-log.jsonl'
        self.record = t / 'record.json'
        self.state = {'repo': REPO_NAME, 'pulls': {}, 'statuses': [], 'comments': [], 'dispatches': [], 'next_id': 100}
        self.save_state()

    # -- fixture helpers ---------------------------------------------------------------------------------
    def rgit(self, *args):
        return subprocess.run([REAL_GIT, '-C', str(self.remote)] + list(args), capture_output=True, text=True,
                              env=git_env(), check=True).stdout.strip()

    def push(self, sha, branch):
        self.w.git('push', '-q', '-f', str(self.remote), f'{sha}:refs/heads/{branch}')

    def refs(self):
        out = self.rgit('for-each-ref', '--format=%(refname) %(objectname)')
        return dict(line.split(' ') for line in out.splitlines())

    def save_state(self):
        self.state_file.write_text(json.dumps(self.state))

    def load_state(self):
        self.state = json.loads(self.state_file.read_text())
        return self.state

    def set_pr(self, head, n=7, ref='agent/feature', state='open', base='main', head_repo=REPO_NAME,
               base_repo=REPO_NAME):
        self.state['pulls'][str(n)] = {
            'number': n, 'state': state,
            'head': {'sha': head, 'ref': ref, 'repo': None if head_repo is None else {'full_name': head_repo}},
            'base': {'ref': base, 'repo': {'full_name': base_repo}}}
        self.save_state()

    def pr_commit(self, files, parent=None, ref='agent/feature', n=7, message='Add a feature\n\nBody.\n', **pr):
        c = self.w.commit(files, [parent or self.main()], message=message)
        self.push(c, ref)
        self.set_pr(c, n=n, ref=ref, **pr)
        return c

    def main(self):
        return self.refs()['refs/heads/main']

    def run_ci(self, *args, mode=None, env=None, core=None, pr='7', nonce='n-1', wrap_git=False):
        argv = ['run', '--pr', pr, '--record', str(self.record)] + (['--nonce', nonce] if nonce is not None else [])
        path = str(self.bin)
        if wrap_git:
            wb = self.tmp / 'wrapbin'
            wb.mkdir(exist_ok=True)
            script(wb / 'git', GIT_WRAP)
            path = f'{wb}:{path}'
        e = git_env({'PATH': f'{path}:{os.environ["PATH"]}', 'GH_TOKEN': TOKEN, 'GITHUB_TOKEN': TOKEN,
                     'GITHUB_REPOSITORY': REPO_NAME, 'GITHUB_RUN_ID': '555', 'GITHUB_RUN_ATTEMPT': '1',
                     'GITHUB_SERVER_URL': 'https://github.com', 'FAKE_GH_STATE': str(self.state_file),
                     'FAKE_GH_LOG': str(self.gh_log), 'FAKE_GH_REMOTE': str(self.remote),
                     'FAKE_REAL_GIT': REAL_GIT, 'FAKE_CORE_LOG': str(self.core_log), 'FAKE_GIT_LOG': str(self.git_log),
                     'FAKE_CORE_MODE': mode or self.core_mode, 'MT_ROOT': str(ROOT)})
        e.update(env or {})
        r = subprocess.run([sys.executable, '-B', str(self.driver), str(core or self.core)] + argv + list(args),
                           capture_output=True, text=True, env=e, cwd=self.checkout, stdin=subprocess.DEVNULL,
                           timeout=600)
        self.load_state()
        return r.returncode, r.stdout, r.stderr

    def lines(self, path):
        return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []

    def gh_calls(self):
        return self.lines(self.gh_log)

    def writes(self):
        """Every gh call that changes something on GitHub."""
        return [c for c in self.gh_calls() if c['argv'][:2] == ['workflow', 'run'] or
                (c['argv'][:1] == ['api'] and c['argv'][1:2] == ['-X'] and c['argv'][2] != 'GET')]

    def statuses(self, sha=None):
        return [(s['state'], s['description']) for s in self.state['statuses'] if sha is None or s['sha'] == sha]

    def comment(self):
        self.assertEqual(len(self.state['comments']), 1)
        return self.state['comments'][0]['body']

    def assert_nothing_written(self, before):
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.lines(self.core_log), [], 'the core must not run')
        self.assertFalse(self.record.exists())


class ArgumentTests(CiRunCase):
    def test_a_pr_that_is_not_digits_or_a_bad_nonce_is_refused_before_any_call(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        before = self.refs()
        for pr, nonce in (('7;id', 'n'), ('07', 'n'), ('$(id)', 'n'), ('7', 'a b'), ('7', 'x' * 41), ('7', '$(id)')):
            with self.subTest(pr=pr, nonce=nonce):
                code, _, err = self.run_ci(pr=pr, nonce=nonce)
                self.assertEqual(code, 2, err)
                self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.statuses(c), [])

    def test_an_empty_nonce_becomes_one_from_the_run_id(self):
        self.pr_commit({'a.py': 'A = 2\n'})
        code, _, err = self.run_ci(nonce='')
        self.assertEqual(code, 0, err)
        self.assertIn('nonce=run-555-1', self.state['dispatches'][0]['argv'])

    def test_the_stubs_are_gone_and_ci_run_is_reached_through_merge_py(self):
        for argv in (['ci', 'dispatch-tests'], ['ci', 'queue'], ['ci', 'prune'], ['ci', 'land', '7']):
            r = subprocess.run([sys.executable, '-B', str(MERGE)] + argv, capture_output=True, text=True,
                               env=git_env(), stdin=subprocess.DEVNULL)
            self.assertEqual(r.returncode, 2, argv)
        r = subprocess.run([sys.executable, '-B', str(MERGE), 'ci', 'run', '--pr', '7x'], capture_output=True,
                           text=True, env=git_env(), stdin=subprocess.DEVNULL)
        self.assertEqual(r.returncode, 2)
        self.assertIn('digits only', r.stderr)

    def test_merge_accepts_settings_from_and_no_original(self):
        a = mt_ci.parser().parse_args(['merge', '--main', 'm', '--head', 'h', '--settings-from', 's'])
        self.assertEqual((a.original, a.settings_from, a.config), (None, 's', None))


class GuardTests(CiRunCase):
    """a. A PR that fails the guard: exit 0, no write, no core, no push, no record."""

    def test_each_kind_of_guarded_pr_writes_nothing(self):
        cases = {
            'fork': dict(head_repo='someone/r'),
            'fork deleted': dict(head_repo=None),
            'branch outside the prefix': dict(ref='other/feature'),
            'candidate branch as head': dict(ref='agent/candidate/pr-7-x'),
            'base is not main': dict(base='dev'),
            'base in another repo': dict(base_repo='someone/r'),
            'closed': dict(state='closed'),
        }
        for name, kw in cases.items():
            for event in ('pull_request_target', 'workflow_dispatch'):
                with self.subTest(name, event=event):
                    self.gh_log.unlink(missing_ok=True)
                    c = self.pr_commit({'a.py': f'A = "{name}"\n'}, **kw)
                    before = self.refs()
                    code, _, err = self.run_ci(env={'GITHUB_EVENT_NAME': event})
                    self.assertEqual(code, 0, err)
                    self.assertIn('is not checked', err)
                    self.assert_nothing_written(before)
                    self.assertEqual([x['argv'][:2] for x in self.gh_calls()], [['api', f'repos/{REPO_NAME}/pulls/7']])
                    self.assertEqual(self.statuses(c), [])

    def test_an_unknown_pr_is_an_error_without_writes(self):
        before = self.refs()
        code, _, err = self.run_ci(pr='99')
        self.assertEqual(code, 1, err)
        self.assert_nothing_written(before)

    def test_a_branch_name_with_shell_text_is_never_run(self):
        ref = 'agent/$(touch${IFS}pwned)`touch${IFS}pwned2`'
        c = self.pr_commit({'a.py': 'A = 2\n'}, ref=ref)
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertEqual(sorted(p.name for p in self.tmp.rglob('pwned*')), [])
        branch = f'agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}'
        self.assertEqual(self.statuses(c)[-1][0], 'success')
        self.assertIn(f'refs/heads/{branch}', self.refs())
        self.assertNotIn('touch', json.dumps(self.state['dispatches']))


class LandingTests(CiRunCase):
    """c. The run that a landing's pushes start does nothing at all."""

    def test_head_that_is_a_candidate_of_this_pr_on_main(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        k = self.w.commit({'a.py': 'A = 2\n'}, [self.m0], message='Add a feature\n\nBody.\n')
        self.push(k, f'agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}')
        self.push(k, 'agent/feature')            # push 1: the PR branch forced to K
        self.set_pr(k)
        before = self.refs()
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertIn('landing in progress', err)
        self.assert_nothing_written(before)

    def test_head_already_on_main(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        self.push(c, 'main')                       # push 2: main fast-forwarded to it
        before = self.refs()
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertIn('landing in progress', err)
        self.assert_nothing_written(before)

    def test_a_candidate_of_another_pr_as_head_is_checked(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        self.push(c, f'agent/candidate/pr-8-{c[:12]}-{self.m0[:12]}')
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertNotIn('landing in progress', err)
        self.assertEqual(self.statuses(c)[0][0], 'success')


class CoreChildTests(CiRunCase):
    """d. The core runs in a child: no token, an empty cwd, -P, --settings-from M, never --config."""

    def test_the_child_gets_no_token_and_an_empty_cwd(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        (call,) = self.lines(self.core_log)
        self.assertEqual(call['tokens'], [])
        self.assertEqual(call['cwd_entries'], [])
        self.assertNotEqual(Path(call['cwd']).resolve(), self.checkout.resolve())
        self.assertTrue(call['safe_path'])
        self.assertTrue(call['dont_write_bytecode'])
        argv = call['argv']
        self.assertEqual(argv[:2], ['ci', 'merge'])
        self.assertEqual(argv[argv.index('--settings-from') + 1], self.m0)
        self.assertEqual(argv[argv.index('--main') + 1], self.m0)
        self.assertEqual(argv[argv.index('--head') + 1], c)
        self.assertNotIn('--config', argv)
        self.assertEqual(argv[argv.index('--original') + 1], c)

    def test_main_is_the_live_tip_not_the_checkout(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        m1 = self.w.commit({'README.md': 'newer\n'}, [self.m0], message='main moves\n')
        self.push(m1, 'main')                      # the checkout still has m0
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        argv = self.lines(self.core_log)[0]['argv']
        self.assertEqual(argv[argv.index('--main') + 1], m1)
        self.assertIn(f'refs/heads/agent/candidate/pr-7-{c[:12]}-{m1[:12]}', self.refs())

    def test_the_token_reaches_git_only_in_ls_remote_fetch_and_push(self):
        self.pr_commit({'a.py': 'A = 2\n'})
        out, genv = self.tmp / 'gh-output', self.tmp / 'gh-env'
        out.write_text('')
        genv.write_text('')
        code, _, err = self.run_ci(wrap_git=True, env={'GITHUB_OUTPUT': str(out), 'GITHUB_ENV': str(genv)})
        self.assertEqual(code, 0, err)
        calls = self.lines(self.git_log)
        with_token = sorted({c['sub'] for c in calls if c['token']})
        self.assertEqual(with_token, ['fetch', 'ls-remote', 'push'])
        self.assertTrue(any(not c['token'] and c['sub'] == 'commit-tree' for c in calls), 'the core called git')
        for c in calls:
            self.assertNotIn(TOKEN, json.dumps(c['argv']))
        self.assertEqual((out.read_text(), genv.read_text()), ('', ''))
        self.assertNotIn(TOKEN, err + self.record.read_text() + self.comment())

    def test_a_core_without_a_record_is_an_error(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        code, _, err = self.run_ci(mode='norecord')
        self.assertEqual(code, 1, err)
        self.assertEqual(self.statuses(c), [('error', f'error base={self.m0[:12]}')])


class VerdictTests(CiRunCase):
    """e. Verdicts without a candidate: status on H, one comment, no push, no test."""

    def check(self, mode, code, state, desc):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        before = self.refs()
        got, _, err = self.run_ci(mode=mode)
        self.assertEqual(got, code, err)
        self.assertEqual(self.statuses(), [(state, desc)])
        self.assertEqual(self.state['statuses'][0]['sha'], c)
        self.assertEqual(self.state['statuses'][0]['target_url'], f'https://github.com/{REPO_NAME}/actions/runs/555')
        self.assertEqual(self.state['dispatches'], [])
        self.assertEqual(self.refs(), before)
        rec = json.loads(self.record.read_text())
        self.assertEqual((rec['exit'], rec['k'], rec['pushed']), (code, None, False))
        body = self.comment()
        self.assertIn('actions/runs/555', body)
        self.assertIn('No candidate was made', body)
        return body

    def test_conflict(self):
        body = self.check('conflict', 3, 'failure', f'conflict base={self.m0[:12]} 3 blocks in 2 files')
        self.assertIn('`a.py`: 2 blocks', body)
        self.assertIn('`b?c.py`: 1 blocks', body)
        data = mt_ci.read_record(body)
        self.assertEqual(data['conflicts'], [{'path': 'a.py', 'blocks': 2}, {'path': 'b`c.py', 'blocks': 1}])
        self.assertEqual((data['k'], data['verdict']), (None, 'conflict'))
        self.assertNotIn('SECRET', json.dumps(data))
        self.assertNotIn('SECRET', body)

    def test_duplicate_name(self):
        body = self.check('dup', 13, 'failure', f'duplicate-name base={self.m0[:12]}')
        self.assertIn('in: `a.py`', body)
        self.assertNotIn('helper', body.split('\n', 1)[1])
        self.assertEqual(mt_ci.read_record(body)['names']['new'], ['a.py: helper defined 2 times (lines 1, 9)'])

    def test_refused(self):
        self.check('refused', 2, 'failure', f'refused base={self.m0[:12]}')

    def test_setup(self):
        self.check('setup', 1, 'error', f'setup base={self.m0[:12]}')

    def test_verify(self):
        self.check('verify', 1, 'error', f'verify base={self.m0[:12]}')

    def test_an_unknown_exit_is_an_error(self):
        self.check('odd', 1, 'error', f'error base={self.m0[:12]}')

    def test_a_second_run_updates_the_one_comment_and_leaves_others(self):
        self.pr_commit({'a.py': 'A = 2\n'})
        self.state['comments'].append({'id': 5, 'issue': 7, 'body': f'{mt_ci.RECORD_PREFIX}e30= -->\nby someone else',
                                       'user': {'login': 'hermes-000[bot]'}})
        self.save_state()
        self.run_ci(mode='conflict')
        self.run_ci(mode='conflict')
        self.run_ci(mode='ok')
        mine = [c for c in self.state['comments'] if c['user']['login'] == 'github-actions[bot]']
        self.assertEqual(len(mine), 1)
        self.assertIn('candidate built', mine[0]['body'])
        self.assertEqual(self.state['comments'][0]['body'], f'{mt_ci.RECORD_PREFIX}e30= -->\nby someone else')
        methods = [c['argv'][2] for c in self.writes() if c['argv'][3].endswith('comments') or '/comments/' in c['argv'][3]]
        self.assertEqual(methods, ['POST', 'PATCH', 'PATCH'])


class CandidateTests(CiRunCase):
    """f, g, h. The candidate: pushed once, tests started, statuses, older candidates deleted."""

    def test_clean_pr_pushes_k_and_starts_only_the_needed_tests(self):
        c = self.pr_commit({'README.md': 'docs\n'})
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        branch = f'agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}'
        k = self.refs()[f'refs/heads/{branch}']
        self.assertEqual(self.rgit('rev-parse', f'{k}^'), self.m0)
        self.assertEqual([d['file'] for d in self.state['dispatches']], ['tests.yml'])
        self.assertEqual(self.state['dispatches'][0]['argv'],
                         ['-R', REPO_NAME, '--ref', branch, '-f', 'pr=7', '-f', 'nonce=n-1'])
        desc = f'candidate K={k} base={self.m0[:12]}'
        self.assertEqual(self.statuses(c), [('success', desc)])
        self.assertEqual(self.statuses(k), [('success', desc)])
        rec = json.loads(self.record.read_text())
        self.assertEqual((rec['k'], rec['candidate'], rec['pushed'], rec['verdict']), (k, branch, True, 'candidate'))
        self.assertEqual(rec['tests'], [{'file': 'tests.yml', 'run': f'https://github.com/{REPO_NAME}/actions/runs/9001'}])
        body = self.comment()
        for text in (f'K `{k}`', f'main `{self.m0}`', 'identical to the PR change', 'actions/runs/9001', branch):
            self.assertIn(text, body)

    def test_a_change_in_a_listed_path_also_starts_that_workflow(self):
        self.pr_commit({'render.py': 'R = 2\n'})
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertEqual([d['file'] for d in self.state['dispatches']], ['tests.yml', 'test-action.yml'])

    def test_a_changed_replay_is_named_in_the_comment_without_markup(self):
        self.pr_commit({'a.py': 'A = 2\n'})
        code, _, err = self.run_ci(mode='changed')
        self.assertEqual(code, 0, err)
        body = self.comment()
        self.assertIn('replay: CHANGED', body)
        self.assertIn('`a.py` by `resolution 0123456789ab: agent choice 1=both`', body)
        self.assertIn('`x?y?](http://evil)`', body)

    def test_an_existing_equal_candidate_is_reused_not_pushed(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        branch = f'agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}'
        tree = self.w.git('rev-parse', f'{c}^{{tree}}')
        old = self.w.git('commit-tree', tree, '-p', self.m0, inp=b'Add a feature\n\nBody.\n', env={
            'GIT_AUTHOR_NAME': AUTHOR[0], 'GIT_AUTHOR_EMAIL': AUTHOR[1], 'GIT_AUTHOR_DATE': self.author_date(c),
            'GIT_COMMITTER_DATE': '1600000000 +0000'})
        self.push(old, branch)
        before = self.refs()
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.statuses(old), [('success', f'candidate K={old} base={self.m0[:12]}')])
        self.assertFalse(json.loads(self.record.read_text())['pushed'])
        self.assertEqual(len(self.state['dispatches']), 1)

    def test_an_existing_different_candidate_is_an_error(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        branch = f'agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}'
        other = self.w.commit({'a.py': 'A = 3\n'}, [self.m0], message='Add a feature\n\nBody.\n')
        self.push(other, branch)
        before = self.refs()
        code, _, err = self.run_ci()
        self.assertEqual(code, 1, err)
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.statuses(), [('error', f'candidate differs base={self.m0[:12]}')])
        self.assertEqual(self.state['dispatches'], [])

    def test_a_workflow_change_pushes_nothing_and_names_the_tree(self):
        c = self.pr_commit({'.github/workflows/tests.yml': 'name: Tests 2\n'})
        before = self.refs()
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.refs(), before)
        tree = self.w.git('rev-parse', f'{c}^{{tree}}')
        self.assertEqual(self.statuses(), [('success', f'tree={tree} base={self.m0[:12]} push=bot')])
        self.assertEqual(self.state['statuses'][0]['sha'], c)
        self.assertEqual(self.state['dispatches'], [])
        rec = json.loads(self.record.read_text())
        self.assertEqual((rec['verdict'], rec['tree'], rec['pushed']), ('push-bot', tree, False))

    def test_older_candidates_of_this_pr_go_and_others_stay(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        old7 = f'refs/heads/agent/candidate/pr-7-{"1" * 12}-{"2" * 12}'
        keep = [f'refs/heads/agent/candidate/pr-70-{"1" * 12}-{"2" * 12}', f'refs/heads/agent/candidate/pr-8-{"1" * 12}-x']
        for ref in [old7] + keep:
            self.push(self.m0, ref[len('refs/heads/'):])
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        refs = self.refs()
        self.assertNotIn(old7, refs)
        for ref in keep:
            self.assertIn(ref, refs)
        self.assertIn(f'refs/heads/agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}', refs)
        self.assertEqual(json.loads(self.record.read_text())['deleted'], [old7])

    def author_date(self, sha):
        return self.w.git('log', '-1', '--format=%ad', '--date=raw', sha)


class RealCoreTests(CiRunCase):
    """The real merge.py as the core, with settings that the core at 4766267 accepts."""
    settings = {'branch_prefix': 'agent/', 'resolvers': [], 'test_workflows': ['tests.yml']}

    def test_replay_onto_a_moved_main(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        m1 = self.w.commit({'README.md': 'newer\n'}, [self.m0], message='main moves\n')
        self.push(m1, 'main')
        code, _, err = self.run_ci(core=MERGE)
        self.assertEqual(code, 0, err)
        k = self.refs()[f'refs/heads/agent/candidate/pr-7-{c[:12]}-{m1[:12]}']
        self.assertEqual(self.rgit('rev-parse', f'{k}^@'), m1)
        self.assertEqual(self.rgit('show', f'{k}:a.py'), 'A = 2')
        self.assertEqual(self.rgit('show', f'{k}:README.md'), 'newer')
        fmt = '--format=%an <%ae> %ad%n%B'
        self.assertEqual(self.rgit('log', '-1', fmt, k), self.rgit('log', '-1', fmt, c))
        data = mt_ci.read_record(self.comment())
        self.assertEqual((data['k'], data['original'], data['main'], data['identical']), (k, c, m1, True))
        self.assertEqual(self.statuses(k), [('success', f'candidate K={k} base={m1[:12]}')])
        self.assertEqual(json.loads(self.record.read_text())['core']['k'], k)

    def test_a_real_conflict(self):
        c = self.pr_commit({'a.py': 'A = "pr side"\n'})
        m1 = self.w.commit({'a.py': 'A = "main side"\n'}, [self.m0], message='main moves\n')
        self.push(m1, 'main')
        before = self.refs()
        code, _, err = self.run_ci(core=MERGE)
        self.assertEqual(code, 3, err)
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.statuses(c), [('failure', f'conflict base={m1[:12]} 1 blocks in 1 files')])
        body = self.comment()
        self.assertIn('- `a.py`: 1 blocks', body)
        self.assertNotIn('side', body)


    @unittest.skipUnless('main_branch' in MERGE.read_text(), 'needs M1b: main_branch, resolvers by name and '
                         'test_workflows entries with paths in the settings the core reads')
    def test_m1b_settings_with_the_real_core(self):
        m1 = self.w.commit({'.github/merge-tool.json': json.dumps(SETTINGS)}, [self.m0], message='settings\n')
        self.push(m1, 'main')
        c = self.pr_commit({'render.py': 'R = 2\n'}, parent=m1)
        code, _, err = self.run_ci(core=MERGE)
        self.assertEqual(code, 0, err)
        self.assertEqual([d['file'] for d in self.state['dispatches']], ['tests.yml', 'test-action.yml'])
        self.assertIn(f'refs/heads/agent/candidate/pr-7-{c[:12]}-{m1[:12]}', self.refs())

class OriginalTests(CiRunCase):
    """ci run finds C itself and always passes --original, so the core at 4766267 and after M1b get the same."""

    def original_passed(self):
        argv = self.lines(self.core_log)[-1]['argv']
        return argv[argv.index('--original') + 1]

    def test_two_commits_on_the_branch_give_the_first(self):
        c1 = self.w.commit({'a.py': 'A = 2\n'}, [self.m0], message='first\n')
        c2 = self.pr_commit({'a.py': 'A = 3\n'}, parent=c1)
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.original_passed(), c1)
        self.assertEqual(mt_ci.read_record(self.comment())['original'], c1)
        self.assertNotEqual(c1, c2)

    def test_a_resolution_commit_on_top_is_followed_to_c(self):
        c = self.w.commit({'a.py': 'A = 2\n'}, [self.m0], message='builder\n')
        m1 = self.w.commit({'README.md': 'newer\n'}, [self.m0], message='main moves\n')
        self.push(m1, 'main')
        x = self.pr_commit({'README.md': 'newer\n'}, parent=c, message='merge-tool: resolve\n\nMerge-Tool-Resolution: 1\n')
        x2 = self.w.git('commit-tree', self.w.git('rev-parse', f'{x}^{{tree}}'), '-p', c, '-p', m1,
                        inp=b'merge-tool: resolve\n\nMerge-Tool-Resolution: 1\n',
                        env={'GIT_AUTHOR_NAME': AUTHOR[0], 'GIT_AUTHOR_EMAIL': AUTHOR[1]})
        self.push(x2, 'agent/feature')
        self.set_pr(x2)
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.original_passed(), c)

    def test_no_commit_with_its_parent_on_main_is_refused_without_the_core(self):
        root = self.w.commit({'z.py': 'Z = 1\n'}, message='unrelated root\n')
        h = self.pr_commit({'z.py': 'Z = 2\n'}, parent=root)
        before = self.refs()
        code, _, err = self.run_ci()
        self.assertEqual(code, 2, err)
        self.assertEqual(self.lines(self.core_log), [])
        self.assertEqual(self.refs(), before)
        self.assertEqual(self.statuses(h), [('failure', f'refused base={self.m0[:12]}')])
        data = mt_ci.read_record(self.comment())
        self.assertEqual((data['verdict'], data['original'], data['k']), ('refused', None, None))


class RecordTests(CiRunCase):
    """The record line of the one comment (plan A8, point 2)."""

    def test_the_record_round_trips_and_holds_the_named_fields(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        body = self.comment()
        first = body.split('\n', 1)[0]
        self.assertRegex(first, r'^<!-- merge-tool-record v1 [A-Za-z0-9+/]+=* -->$')
        data = mt_ci.read_record(body)
        k = self.refs()[f'refs/heads/agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}']
        for key in ('schema', 'pr', 'original', 'head', 'main', 'k', 'tree', 'identical', 'changed', 'resolutions',
                    'gate', 'names', 'versions', 'run_id'):
            self.assertIn(key, data)
        self.assertEqual((data['schema'], data['pr'], data['head'], data['main'], data['k'], data['run_id']),
                         (1, 7, c, self.m0, k, 555))
        self.assertEqual(data['tree'], self.rgit('rev-parse', f'{k}^{{tree}}'))
        self.assertEqual((data['identical'], data['changed'], data['versions']['weave']), (True, [], '0.7.1'))
        self.assertEqual(mt_ci.read_record(mt_ci.record_line(data) + '\nx'), data)

    def test_case_c_leaves_the_comment_byte_identical(self):
        c = self.pr_commit({'a.py': 'A = 2\n'})
        self.run_ci()
        body = self.comment()
        k = self.refs()[f'refs/heads/agent/candidate/pr-7-{c[:12]}-{self.m0[:12]}']
        self.rgit('update-ref', 'refs/heads/agent/feature', k)   # push 1 of the landing
        self.set_pr(k)
        self.gh_log.unlink()
        code, _, err = self.run_ci()
        self.assertEqual(code, 0, err)
        self.assertIn('landing in progress', err)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.comment(), body)

    def rec(self, changed):
        return {'pr': 7, 'verdict': 'candidate', 'run_id': 555, 'original': 'c' * 40, 'head': 'h' * 40,
                'main': 'm' * 40, 'k': 'k' * 40, 'tree': 't' * 40, 'candidate': 'agent/candidate/pr-7-x', 'tests': [],
                'message': None, 'core': {'audit': {'identical': False, 'changed': changed}, 'versions': {}}}

    def job(self):
        return type('J', (), {'run_url': 'https://github.com/o/r/actions/runs/555'})()

    def test_a_hostile_path_cannot_break_out(self):
        evil = 'a-->b`c<script>alert(1)</script>\n## d.py'
        body = mt_ci.comment_body(self.job(), self.rec([{'file': evil, 'by': 'x --> <b>y</b>\n`z`'}]))
        first, rest = body.split('\n', 1)
        self.assertTrue(first.startswith(mt_ci.RECORD_PREFIX) and first.endswith(' -->'))
        for bad in ('-->', '<', '>'):
            self.assertNotIn(bad, rest)
        self.assertNotIn('\n## d.py', rest)
        line = [x for x in rest.split('\n') if 'alert' in x]
        self.assertEqual(len(line), 1)
        self.assertEqual(line[0].count('`'), 4)       # two code spans, nothing outside them
        self.assertEqual(mt_ci.read_record(body)['changed'], [{'path': evil, 'by': 'x --> <b>y</b>\n`z`'}])

    def test_the_changed_list_is_cut_at_60000_characters(self):
        changed = [{'file': f'dir/{i:05d}/' + 'p' * 80 + '.py', 'by': 'git three-way merge, no conflict'}
                   for i in range(3000)]
        body = mt_ci.comment_body(self.job(), self.rec(changed))
        self.assertLessEqual(len(body), 60000)
        data = mt_ci.read_record(body)
        self.assertGreater(data['changed_cut'], 0)
        self.assertEqual(len(data['changed']) + data['changed_cut'], 3000)
        self.assertEqual(data['changed'], [{'path': c['file'], 'by': c['by']} for c in changed[:len(data['changed'])]])
        self.assertIn(f'{data["changed_cut"]} files were cut', body)
        small = mt_ci.comment_body(self.job(), self.rec(changed[:3]))
        self.assertNotIn('changed_cut', mt_ci.read_record(small))

    def test_a_foreign_or_broken_first_line_is_no_record(self):
        for body in ('hello', mt_ci.RECORD_PREFIX + 'not base64! -->', mt_ci.RECORD_PREFIX + 'WzFd -->', ''):
            self.assertIsNone(mt_ci.read_record(body), body)


class MatchTests(unittest.TestCase):
    def test_github_path_patterns(self):
        yes = [('render.py', 'render.py'), ('playground/**', 'playground/a/b.js'), ('*.md', 'README.md'),
               ('docs/*', 'docs/a'), ('**/x.py', 'a/b/x.py'), ('a?.py', 'ab.py')]
        no = [('render.py', 'src/render.py'), ('*.md', 'docs/a.md'), ('docs/*', 'docs/a/b'), ('a?.py', 'a/.py')]
        for p, f in yes:
            self.assertTrue(mt_ci.glob_match(p, f), (p, f))
        for p, f in no:
            self.assertFalse(mt_ci.glob_match(p, f), (p, f))
        self.assertFalse(mt_ci.paths_match(['docs/**', '!docs/skip/**'], ['docs/skip/a']))
        self.assertTrue(mt_ci.paths_match(['docs/**', '!docs/skip/**'], ['docs/skip/a', 'docs/b']))

    def test_needed_workflows(self):
        tw = SETTINGS['test_workflows']
        self.assertEqual(mt_ci.needed_workflows(tw, ['README.md']), ['tests.yml'])
        self.assertEqual(mt_ci.needed_workflows(tw, ['action.yml']), ['tests.yml', 'test-action.yml'])

    def test_bad_settings_are_an_error(self):
        for raw in ([1], {'main_branch': 'a b'}, {'branch_prefix': 'agent'}, {'test_workflows': ['$(x).yml']},
                    {'test_workflows': [{'file': 't.yml', 'paths': []}]}, {'test_workflows': [{'file': 't.yml', 'x': 1}]},
                    {'test_workflows': 't.yml'}):
            with self.subTest(raw=raw), self.assertRaises(mt_ci.Fail):
                mt_ci.check_settings(raw, 'x')


@unittest.skipIf(yaml is None, 'PyYAML is not installed')
class ExampleTests(unittest.TestCase):
    def setUp(self):
        self.text = (EXAMPLES / 'pr-check.yml').read_text()
        self.wf = yaml.safe_load(self.text)
        self.on = self.wf.get('on', self.wf.get(True))
        self.job = self.wf['jobs']['merge']

    def uses(self):
        return [s['uses'] for s in self.job['steps'] if 'uses' in s]

    def test_triggers(self):
        self.assertEqual(set(self.on), {'pull_request_target', 'workflow_dispatch'})
        self.assertEqual(self.on['pull_request_target'], {'types': ['opened', 'reopened', 'synchronize'],
                                                          'branches': ['main']})
        self.assertEqual(set(self.on['workflow_dispatch']['inputs']), {'pr', 'nonce'})

    def test_permissions_concurrency_and_job(self):
        self.assertEqual(self.wf['permissions'], {'contents': 'write', 'actions': 'write',
                                                  'pull-requests': 'write', 'statuses': 'write'})
        self.assertEqual(list(self.wf['jobs']), ['merge'])
        self.assertEqual(self.wf['concurrency'], {
            'group': 'pr-check-${{ github.event.pull_request.number || inputs.pr }}', 'cancel-in-progress': True})
        self.assertEqual(self.wf['run-name'],
                         'PR check ${{ github.event.pull_request.number || inputs.pr }} ${{ inputs.nonce }}')
        self.assertEqual((self.job['runs-on'], self.job['timeout-minutes']), ('ubuntu-24.04', 15))
        cond = ' '.join(self.job['if'].split())
        self.assertEqual(cond, "github.event_name == 'workflow_dispatch' || "
                               "(github.event.pull_request.head.repo.full_name == github.repository && "
                               "startsWith(github.event.pull_request.head.ref, 'agent/'))")

    def test_steps(self):
        steps = self.job['steps']
        self.assertEqual(steps[0]['uses'], 'actions/checkout@v7')
        self.assertEqual(steps[0]['with'], {'ref': '${{ github.event.repository.default_branch }}',
                                            'persist-credentials': False, 'fetch-depth': 0})
        self.assertEqual(steps[2]['run'],
                         'merge.py ci run --pr "$PR" --nonce "$NONCE" --record "$RUNNER_TEMP/record.json"')
        art = steps[-1]
        self.assertEqual((art['if'], art['uses']), ('always()', 'actions/upload-artifact@v7'))
        self.assertEqual(art['with']['name'],
                         'merge-record-pr-${{ github.event.pull_request.number || inputs.pr }}-${{ github.run_id }}')

    def test_no_expression_in_shell_text_and_no_secret(self):
        for s in self.job['steps']:
            if 'run' in s:
                self.assertNotIn('${{', s['run'])
                self.assertNotIn('set -x', s['run'])
        self.assertNotIn('secrets.', self.text)
        exprs = set(re.findall(r'\$\{\{\s*(.*?)\s*\}\}', self.text))
        self.assertEqual(exprs, {'github.event.pull_request.number || inputs.pr', 'inputs.nonce', 'github.token',
                                 'github.event.repository.default_branch', 'github.run_id', 'runner.temp'})

    def test_the_setup_action_is_pinned_by_one_full_sha(self):
        tool = [u for u in self.uses() if u.startswith('ComplexRobot/merge-tool@')]
        self.assertEqual(len(tool), 1)
        self.assertRegex(tool[0], r'^ComplexRobot/merge-tool@[0-9a-f]{40}$')

    def test_release_check_no_placeholder_pin(self):
        """With MT_RELEASE_CHECK=1 this fails until the 40 zeros are replaced by a real commit."""
        sha = [u for u in self.uses() if u.startswith('ComplexRobot/merge-tool@')][0].split('@')[1]
        if os.environ.get('MT_RELEASE_CHECK') != '1':
            self.assertEqual(sha, '0' * 40, 'a real pin: also drop the MERGE_TOOL_PIN_PLACEHOLDER comment')
            self.assertIn('MERGE_TOOL_PIN_PLACEHOLDER', self.text)
            self.skipTest('the pin is a placeholder; MT_RELEASE_CHECK=1 makes this a failure')
        self.assertNotEqual(sha, '0' * 40, 'pr-check.yml still pins the placeholder SHA of 40 zeros')

    def test_the_example_settings(self):
        raw = json.loads((EXAMPLES / 'merge-tool.json').read_text())
        s = mt_ci.check_settings(raw, 'example')
        self.assertEqual((s['main_branch'], s['branch_prefix']), ('main', 'agent/'))
        self.assertTrue(raw['resolvers'] and all(isinstance(x, str) for x in raw['resolvers']))
        self.assertEqual(len([e for e in raw['test_workflows'] if isinstance(e, dict) and 'paths' in e]), 1)


if __name__ == '__main__':
    unittest.main()
