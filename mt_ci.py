"""mt_ci.py: the commands the PR workflow calls, as `merge.py ci <command>`.

ci merge  the core: replay a PR onto main and build K (`ci_merge` in merge.py).
ci run    the job of the workflow `PR check` (examples/project/pr-check.yml): guard the PR, run the core in a
          child process, push K to a candidate branch, start the test workflows on it, set the status
          `merge-step` and keep one comment on the PR up to date. It never lands anything.
"""
import argparse
import base64
import binascii
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SHA_RE = re.compile(r'[0-9a-f]{40}')
PR_RE = re.compile(r'[1-9][0-9]{0,9}')
NONCE_RE = re.compile(r'[A-Za-z0-9-]{1,40}')
REPO_RE = re.compile(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+')
BRANCH_RE = re.compile(r'[A-Za-z0-9._/-]+')
WORKFLOW_RE = re.compile(r'[A-Za-z0-9_.-]+\.ya?ml')
RUN_URL_RE = re.compile(r'https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+')
TOKEN_VARS = ('GH_TOKEN', 'GITHUB_TOKEN')
CONTEXT = 'merge-step'
RECORD_PREFIX = '<!-- merge-tool-record v1 '   # + base64 of the UTF-8 JSON record + ' -->': the comment's first line
COMMENT_LIMIT = 60000                            # characters; above it the `changed` list is cut
COMMENT_LOGIN = 'github-actions[bot]'            # the workflow token's identity: the only comment this job edits
SETTINGS_FILE = '.github/merge-tool.json'
CORE_REF = 'refs/merge-tool/ci-run-k'            # where the core stores K in the checkout
# The token reaches git only through this helper, and only in the environment of an ls-remote, fetch or push.
CRED_HELPER = '!f() { test "$1" = get || exit 0; echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'
VERDICT = {3: ('failure', 'conflict'), 13: ('failure', 'duplicate-name'), 2: ('failure', 'refused'),
           1: ('error', 'setup'), 6: ('error', 'verify')}


def parser():
    p = argparse.ArgumentParser(prog='merge.py ci', description='Commands for the PR workflow.')
    sub = p.add_subparsers(dest='cmd', required=True, metavar='COMMAND')
    m = sub.add_parser('merge', help='replay a PR onto main and build the one commit K that would land',
                       description='Replay the change of HEAD (base..HEAD, base = the merge base of MAIN and '
                                   'HEAD) onto MAIN in a scratch clone and build K: one parent MAIN, the tree '
                                   'of the replay, the message, author and author date of ORIGINAL. '
                                   'Exit 0 K built (K on stdout), 1 error, 2 refused, 3 conflict left, '
                                   '6 K failed its own checks, 13 a name defined twice.')
    m.add_argument('--main', required=True, metavar='SHA', help="the commit to replay onto (M): main's tip, or another PR's candidate")
    m.add_argument('--head', required=True, metavar='SHA', help='the head commit of the PR branch (H)')
    m.add_argument('--original', metavar='SHA',
                   help="the builder's commit C, one parent, in the history of HEAD; default: the commit on "
                        "HEAD's first-parent chain whose parent is an ancestor of MAIN")
    m.add_argument('--settings-from', metavar='SHA',
                   help=f'read {SETTINGS_FILE} from this commit (default: MAIN; never the PR head)')
    m.add_argument('--repo', default='.', help='the project checkout that holds the three commits (default .)')
    m.add_argument('--config', metavar='FILE',
                   help='settings file, local mode only (refused in a workflow); default: see --settings-from')
    m.add_argument('--json', metavar='PATH', help="write the audit record there; '-' = stdout instead of K")
    m.add_argument('--work', metavar='DIR', help='keep the scratch clone and logs in DIR (must be empty); '
                                                 'default: a temporary folder, removed at the end')
    m.add_argument('--ref', metavar='REF', help='also store K in the project checkout under this ref '
                                                '(e.g. refs/heads/agent/candidate/pr-7-abc1234)')
    m.add_argument('--mergiraf', default=os.environ.get('MERGE_TOOL_MERGIRAF'), help='path of mergiraf')
    m.add_argument('--weave', default=os.environ.get('MERGE_TOOL_WEAVE'), help='path of weave-driver')
    r = sub.add_parser('run', help="PR check: replay a PR onto main's tip, push the candidate, start its tests",
                       description='The job of PR check. Reads PR N through gh and applies the guard (open, base '
                                   'is main_branch, head repo is this repo, head branch under branch_prefix and '
                                   'not under <prefix>candidate/). Runs `ci merge` onto the live tip of main in a '
                                   'child without the token. Then pushes K to <prefix>candidate/pr-N-<H12>-<M12> '
                                   'and starts the needed test workflows on it or, when K changes a workflow '
                                   "file, names K's tree for the bot. Sets the status merge-step on the head. "
                                   'Exit 0 checked (green, guarded, or landing in progress), 1 error, 2 refused, '
                                   '3 conflict, 13 a name defined twice.')
    r.add_argument('--pr', required=True, metavar='N', help='the PR number (digits only)')
    r.add_argument('--nonce', default='', metavar='TEXT', help='[A-Za-z0-9-]{1,40}, passed to the test workflows; '
                                                              'default: run-<run id>-<attempt>')
    r.add_argument('--record', metavar='PATH', help='write the record of the check there (JSON)')
    r.add_argument('--repo', default='.', help="the project's checkout of main, remote origin (default .)")
    r.add_argument('--github-repo', default=os.environ.get('GITHUB_REPOSITORY', ''), metavar='OWNER/NAME',
                   help='default: $GITHUB_REPOSITORY')
    return p


def main(argv, core, project=None):
    a = parser().parse_args(argv)
    if a.cmd == 'merge':
        return core.ci_merge(a)
    return ci_run(a, core)


class Fail(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def say(*parts):
    print('ci run:', *parts, file=sys.stderr, flush=True)


def plain_env(token=False):
    """The environment of a child: never a token, unless `token` (gh, or one git ls-remote/fetch/push)."""
    env = {k: v for k, v in os.environ.items()
           if k not in TOKEN_VARS and not k.startswith('GIT_TRACE')
           and k not in ('GH_DEBUG', 'GIT_CURL_VERBOSE', 'GIT_ASKPASS', 'SSH_ASKPASS')}
    env.update(GIT_TERMINAL_PROMPT='0', GH_PROMPT_DISABLED='1', PYTHONDONTWRITEBYTECODE='1')
    if token:
        t = os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
        if t:
            env['GH_TOKEN'] = t
    return env


def code_span(s, n=200):
    """Text from a PR (a file name, a resolver's how) made safe inside a Markdown code span: no backtick, no
    control character (so no newline), no < or >."""
    s = re.sub(r'[`<>\x00-\x1f\x7f]', '?', str(s))[:n]
    return f'`{s or "?"}`'


def record_line(data):
    """The comment's first line. Base64 has no `-`, `<`, `>` or newline, so text from a PR cannot end the HTML
    comment or reach the page's markup."""
    raw = json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return RECORD_PREFIX + base64.b64encode(raw).decode('ascii') + ' -->'


def read_record(body):
    """The record (dict) in a comment body written by `ci run`, or None."""
    first = (body or '').split('\n', 1)[0].rstrip('\r')
    if not (first.startswith(RECORD_PREFIX) and first.endswith(' -->')):
        return None
    try:
        data = json.loads(base64.b64decode(first[len(RECORD_PREFIX):-4], validate=True).decode('utf-8'))
    except (binascii.Error, ValueError):
        return None
    return data if isinstance(data, dict) else None


def glob_match(pattern, path):
    """GitHub's path filter syntax: ** any characters, * any but /, ? one character but /."""
    out, i = '', 0
    while i < len(pattern):
        if pattern.startswith('**', i):
            out, i = out + '.*', i + 2
        elif pattern[i] == '*':
            out, i = out + '[^/]*', i + 1
        elif pattern[i] == '?':
            out, i = out + '[^/]', i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.fullmatch(out, path) is not None


def paths_match(patterns, files):
    """True when a file matches the list; a later `!pattern` takes files out again, as on GitHub."""
    for f in files:
        hit = False
        for p in patterns:
            if p.startswith('!'):
                hit = hit and not glob_match(p[1:], f)
            elif glob_match(p, f):
                hit = True
        if hit:
            return True
    return False


def needed_workflows(entries, changed):
    """The test workflow files to start for a K that changes the files `changed`."""
    out = []
    for e in entries:
        f, paths = (e, None) if isinstance(e, str) else (e.get('file'), e.get('paths'))
        if (paths is None or paths_match(paths, changed)) and f not in out:
            out.append(f)
    return out


def check_settings(raw, where):
    """main_branch, branch_prefix and test_workflows of a settings file (None = no file)."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise Fail(1, f'{where}: must be a JSON object')
    s = {'main_branch': raw.get('main_branch', 'main'), 'branch_prefix': raw.get('branch_prefix', 'agent/'),
         'test_workflows': raw.get('test_workflows', [])}
    mb, bp, tw = s['main_branch'], s['branch_prefix'], s['test_workflows']
    if not (isinstance(mb, str) and BRANCH_RE.fullmatch(mb) and '..' not in mb and not mb.endswith('/')):
        raise Fail(1, f'{where}: main_branch must be a branch name')
    if not (isinstance(bp, str) and BRANCH_RE.fullmatch(bp) and bp.endswith('/') and len(bp) > 1):
        raise Fail(1, f'{where}: branch_prefix must be a name ending in "/"')
    ok = isinstance(tw, list)
    for e in tw if ok else ():
        if isinstance(e, str):
            ok = ok and bool(WORKFLOW_RE.fullmatch(e))
        elif isinstance(e, dict):
            ok = ok and set(e) <= {'file', 'paths'} and isinstance(e.get('file'), str) \
                and bool(WORKFLOW_RE.fullmatch(e['file'])) and ('paths' not in e or (
                    isinstance(e['paths'], list) and e['paths'] and all(isinstance(x, str) and x for x in e['paths'])))
        else:
            ok = False
    if not ok:
        raise Fail(1, f'{where}: test_workflows must hold workflow file names or {{"file": ..., "paths": [...]}}')
    return s


class Job:
    def __init__(self, a, core):
        self.a, self.core = a, core
        self.n = a.pr
        self.repo_name = a.github_repo
        self.checkout = Path(a.repo).resolve()
        self.tmp = Path(tempfile.mkdtemp(prefix='merge-tool-ci-run-'))
        self.empty = self.tmp / 'cwd'
        self.empty.mkdir()
        server = os.environ.get('GITHUB_SERVER_URL', 'https://github.com')
        url = f'{server}/{self.repo_name}/actions/runs/{os.environ.get("GITHUB_RUN_ID", "")}'
        self.run_url = url if RUN_URL_RE.fullmatch(url) else None

    def git(self, *args, net=False, check=True, binary=False):
        """git in the checkout. Only `net` calls (ls-remote, fetch, push) see the token, through CRED_HELPER."""
        cmd = ['git', '-C', str(self.checkout)]
        if net:
            cmd += ['-c', 'credential.helper=', '-c', f'credential.helper={CRED_HELPER}']
        r = subprocess.run(cmd + list(args), capture_output=True, env=plain_env(token=net), cwd=self.empty,
                           stdin=subprocess.DEVNULL, timeout=600)
        if not check:
            return r
        if r.returncode:
            raise Fail(1, f'git {args[0]} failed: {r.stderr.decode(errors="replace").strip()[-400:]}')
        return r.stdout if binary else r.stdout.decode().strip()

    def gh(self, args, body=None):
        r = subprocess.run(['gh'] + args, capture_output=True, text=True, env=plain_env(token=True),
                           cwd=self.empty, timeout=120, input=json.dumps(body) if body is not None else '')
        if r.returncode:
            raise Fail(1, f'gh {" ".join(args[:2])} failed: {r.stderr.strip()[-400:]}')
        return r.stdout

    def api(self, path, method=None, body=None):
        args = ['api'] + (['-X', method] if method else []) + [path] + (['--input', '-'] if body is not None else [])
        out = self.gh(args, body)
        return json.loads(out) if out.strip() else None

    def settings_at(self, rev):
        r = self.git('cat-file', 'blob', f'{rev}:{SETTINGS_FILE}', check=False)
        raw = None
        if r.returncode == 0:
            try:
                raw = json.loads(r.stdout.decode('utf-8'))
            except ValueError as e:
                raise Fail(1, f'{rev[:12]}:{SETTINGS_FILE}: not valid JSON ({e})')
        return check_settings(raw, f'{rev[:12]}:{SETTINGS_FILE}')

    def remote_heads(self):
        heads = {}
        for line in self.git('ls-remote', '--heads', 'origin', net=True).splitlines():
            sha, _, ref = line.partition('\t')
            heads[ref] = sha
        return heads

    def commit(self, sha):
        """(headers, message) of a commit; headers['parent'] lists every parent."""
        raw = self.git('cat-file', 'commit', sha, binary=True)
        head, _, msg = raw.partition(b'\n\n')
        hdr = {'parent': []}
        for line in head.split(b'\n'):
            k, _, v = line.partition(b' ')
            if k == b'parent':
                hdr['parent'].append(v.decode())
            elif line[:1] != b' ':
                hdr.setdefault(k.decode(), v)
        return hdr, msg

    def is_ancestor(self, a, b):
        return self.git('merge-base', '--is-ancestor', a, b, check=False).returncode == 0

    def names(self, *args):
        return [x for x in self.git('diff', '--name-only', '--no-renames', '-z', *args).split('\0') if x]

    def status(self, sha, state, desc):
        body = {'state': state, 'context': CONTEXT, 'description': desc[:140]}
        if self.run_url:
            body['target_url'] = self.run_url
        self.api(f'repos/{self.repo_name}/statuses/{sha}', 'POST', body)
        say(f'status {CONTEXT} on {sha[:12]}: {state}: {desc}')

    def comment(self, body):
        """Create or update the one comment of this job: it starts with the record line and the workflow token
        wrote it. A comment by anyone else is never touched, whatever it holds."""
        page = 1
        while True:
            got = self.api(f'repos/{self.repo_name}/issues/{self.n}/comments?per_page=100&page={page}') or []
            for c in got:
                if (c.get('body') or '').startswith(RECORD_PREFIX) and (c.get('user') or {}).get('login') == COMMENT_LOGIN \
                        and isinstance(c.get('id'), int):
                    self.api(f'repos/{self.repo_name}/issues/comments/{c["id"]}', 'PATCH', {'body': body})
                    return
            if len(got) < 100:
                break
            page += 1
        self.api(f'repos/{self.repo_name}/issues/{self.n}/comments', 'POST', {'body': body})


def guard(pr, s, repo_name):
    """Why this PR is not checked, or None."""
    head, base = pr.get('head') or {}, pr.get('base') or {}
    ref, pre = head.get('ref') or '', s['branch_prefix']
    if pr.get('state') != 'open':
        return f'the PR is {pr.get("state")}, not open'
    if base.get('ref') != s['main_branch'] or (base.get('repo') or {}).get('full_name') != repo_name:
        return f'its base is not {s["main_branch"]} of {repo_name}'
    if (head.get('repo') or {}).get('full_name') != repo_name:
        return 'its head branch is in another repo (a fork)'
    if not ref.startswith(pre) or ref.startswith(pre + 'candidate/'):
        return f'its head branch is not under {pre}, or is under {pre}candidate/'
    if not SHA_RE.fullmatch(head.get('sha') or ''):
        return 'its head SHA is not a SHA'
    return None


def ci_run(a, core):
    if not PR_RE.fullmatch(a.pr or ''):
        say('--pr must be a PR number (digits only)')
        return 2
    if not a.nonce:
        rid, att = os.environ.get('GITHUB_RUN_ID', ''), os.environ.get('GITHUB_RUN_ATTEMPT', '1')
        a.nonce = f'run-{rid}-{att}' if rid.isdigit() and att.isdigit() else 'run-' + os.urandom(6).hex()
    if not NONCE_RE.fullmatch(a.nonce):
        say('--nonce must match [A-Za-z0-9-]{1,40}')
        return 2
    if not REPO_RE.fullmatch(a.github_repo or ''):
        say('--github-repo (or $GITHUB_REPOSITORY) must be OWNER/NAME')
        return 2
    j = Job(a, core)
    try:
        return _run(j)
    except Fail as e:
        say(f'STOP exit {e.code}: {e}')
        return e.code
    finally:
        shutil.rmtree(j.tmp, ignore_errors=True)


def find_original(j, H, M):
    """C: the newest commit on H's first-parent chain whose first parent is an ancestor of M (plan A2). Passed to
    the core as --original, so every core version gets the same C."""
    for c in j.git('rev-list', '--first-parent', '--max-count=1000', H).split():
        parents = j.commit(c)[0]['parent']
        if parents and j.is_ancestor(parents[0], M):
            return c
    return None


def _run(j):
    n, R = j.n, j.repo_name
    if j.git('rev-parse', '--is-inside-work-tree', check=False).returncode:
        raise Fail(1, f'{j.checkout} is not a git checkout')
    # a. The guard, read from the API: a dispatched run has no PR in its event.
    pr = j.api(f'repos/{R}/pulls/{n}')
    s = j.settings_at('HEAD')
    why = guard(pr, s, R)
    if why:
        say(f'pr {n} is not checked: {why}. Nothing written.')
        return 0
    # b. M is the live tip of main, H the PR's head; both fetched by SHA.
    H = pr['head']['sha']
    heads = j.remote_heads()
    M = heads.get(f'refs/heads/{s["main_branch"]}', '')
    if not SHA_RE.fullmatch(M):
        raise Fail(1, f'origin has no branch {s["main_branch"]}')
    j.git('fetch', '--quiet', '--no-tags', '--no-write-fetch-head', 'origin', M, H, net=True)
    for x in (M, H):
        if j.git('rev-parse', '--verify', '-q', f'{x}^{{commit}}', check=False).returncode:
            raise Fail(1, f'fetching {x[:12]} gave no commit')
    s2 = j.settings_at(M)
    if (s2['main_branch'], s2['branch_prefix']) != (s['main_branch'], s['branch_prefix']):
        raise Fail(1, 'main_branch or branch_prefix in main differs from the checkout: run the check again')
    s = s2
    prefix = f'refs/heads/{s["branch_prefix"]}candidate/pr-{n}-'
    cands = {ref: sha for ref, sha in heads.items() if ref.startswith(prefix)}
    # c. The push of a landing: H on main already, or H a candidate of this PR on M. Write nothing at all, so the
    #    comment keeps the record of the candidate that lands.
    if j.is_ancestor(H, M) or (H in cands.values() and j.commit(H)[0]['parent'] == [M]):
        say(f'pr {n}: landing in progress (head {H[:12]} is on main {M[:12]} or is its candidate). Nothing written.')
        return 0
    rid = os.environ.get('GITHUB_RUN_ID', '')
    rec = {'schema': 1, 'kind': 'pr-check', 'repo': R, 'pr': int(n), 'nonce': j.a.nonce, 'run': j.run_url,
           'run_id': int(rid) if rid.isdigit() else None, 'head': H, 'main': M, 'original': None,
           'verdict': None, 'exit': None, 'message': None, 'k': None, 'tree': None, 'candidate': None,
           'pushed': False, 'tests': [], 'deleted': [], 'core': None}
    try:
        try:
            rec['exit'] = _check(j, s, H, M, cands, rec)
            return rec['exit']
        except Exception as e:
            err = e if isinstance(e, Fail) else Fail(1, f'{type(e).__name__}: {e}')
            rec['verdict'], rec['exit'], rec['message'] = 'error', err.code, str(err)
            try:
                j.status(H, 'error', f'error base={M[:12]}')
                j.comment(comment_body(j, rec))
            except Fail as e2:
                say(f'could not report the error: {e2}')
            raise err
    finally:
        if j.a.record:
            Path(j.a.record).write_text(json.dumps(rec, indent=1) + '\n')


def run_core(j, H, M, C):
    """d. ci merge in a child: no token in its environment, an empty cwd, -P, never --config. --original is
    passed explicitly and --settings-from M names what both core versions read anyway."""
    out = j.tmp / 'core.json'
    j.git('update-ref', '-d', CORE_REF, check=False)
    cmd = [sys.executable, '-B', '-P', str(Path(j.core.__file__).resolve()), 'ci', 'merge',
           '--repo', str(j.checkout), '--main', M, '--head', H, '--original', C, '--settings-from', M,
           '--json', str(out), '--ref', CORE_REF]
    env = plain_env()
    env['PYTHONSAFEPATH'] = '1'
    say(f'ci merge: head {H[:12]} (original {C[:12]}) onto main {M[:12]}')
    r = subprocess.run(cmd, cwd=j.empty, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                       timeout=900)
    try:
        crec = json.loads(out.read_text())
    except (OSError, ValueError):
        crec = None
    return r.returncode, r.stdout.strip(), crec


def _check(j, s, H, M, cands, rec):
    R, n, M12 = j.repo_name, j.n, M[:12]
    C = rec['original'] = find_original(j, H, M)
    if C is None:
        rec['verdict'], rec['message'] = 'refused', "no commit on the head's first-parent chain has its parent on main"
        j.status(H, 'failure', f'refused base={M12}')
        j.comment(comment_body(j, rec))
        return 2
    code, out, crec = run_core(j, H, M, C)
    rec['core'] = crec
    if not isinstance(crec, dict):
        raise Fail(1, f'ci merge ended with {code} and wrote no record')
    # e. A verdict without a candidate.
    if code != 0:
        state, word = VERDICT.get(code, ('error', 'error'))
        rec['verdict'] = word
        if code == 3:
            files = [f for f in crec.get('conflicts') or [] if isinstance(f, dict)]
            blocks = sum(len(f.get('blocks') or []) for f in files)
            desc = f'conflict base={M12} {blocks} blocks in {len(files)} files'
        else:
            desc = f'{word} base={M12}'
        j.status(H, state, desc)
        j.comment(comment_body(j, rec))
        return code if code in (2, 3, 13) else 1
    K = crec.get('k') or ''
    if not SHA_RE.fullmatch(K) or out.splitlines()[-1:] != [K]:
        raise Fail(1, 'ci merge ended with 0 but named no K')
    if j.git('rev-parse', '--verify', '-q', CORE_REF, check=False).stdout.decode().strip() != K:
        raise Fail(1, f'K {K[:12]} is not stored in the checkout')
    # f. The candidate branch: created once, never moved.
    branch = f'{s["branch_prefix"]}candidate/pr-{n}-{H[:12]}-{M12}'
    ref = f'refs/heads/{branch}'
    rec['candidate'] = branch
    existed = ref in cands
    if existed:
        tip = cands[ref]
        j.git('fetch', '--quiet', '--no-tags', '--no-write-fetch-head', 'origin', tip, net=True)
        (th, tm), (kh, km) = j.commit(tip), j.commit(K)
        if [th.get('tree'), th['parent'], th.get('author'), tm] != [kh.get('tree'), kh['parent'], kh.get('author'), km]:
            rec['verdict'], rec['message'] = 'error', f'the branch {branch} exists and its tip differs from K'
            j.status(H, 'error', f'candidate differs base={M12}')
            j.comment(comment_body(j, rec))
            return 1
        K = tip
    rec['k'] = K
    rec['tree'] = tree = j.git('rev-parse', f'{K}^{{tree}}')
    changed = j.names(M, K)
    workflows = j.names(M, K, '--', '.github/workflows')
    # g. Push and start the tests, or name the tree for the bot.
    if not workflows:
        if not existed:
            # create only: the empty lease makes the remote refuse the push when the branch exists
            j.git('push', '--quiet', f'--force-with-lease={ref}:', 'origin', f'{K}:{ref}', net=True)
            rec['pushed'] = True
            say(f'pushed {K[:12]} as {branch}')
        for f in needed_workflows(s['test_workflows'], changed):
            o = j.gh(['workflow', 'run', f, '-R', R, '--ref', branch, '-f', f'pr={n}', '-f', f'nonce={j.a.nonce}'])
            urls = [u for u in re.findall(r'https://\S+', o) if RUN_URL_RE.fullmatch(u)]
            rec['tests'].append({'file': f, 'run': urls[-1] if urls else None})
            say(f'started {f} on {branch}' + (f': {urls[-1]}' if urls else ''))
        desc = f'candidate K={K} base={M12}'
        j.status(H, 'success', desc)
        j.status(K, 'success', desc)
        rec['verdict'] = 'candidate'
    else:
        j.status(H, 'success', f'tree={tree} base={M12} push=bot')
        rec['verdict'] = 'push-bot'
        say(f'K changes {len(workflows)} workflow file(s): pushed nothing; the bot pushes K with tree {tree}')
    # h. Older candidates of this PR go; the comment carries the record of this candidate.
    for old in sorted(cands):
        if old != ref:
            r = j.git('push', '--quiet', 'origin', '--delete', old, net=True, check=False)
            if r.returncode:
                say(f'could not delete {old}: {r.stderr.decode(errors="replace").strip()[-200:]}')
            else:
                rec['deleted'].append(old)
    j.comment(comment_body(j, rec))
    return 0


def _short(x, n=200):
    return str(x)[:n]


def pr_record(rec):
    """The JSON of the comment's record line: what was replayed and how, without file text or diffs."""
    crec = rec.get('core')
    crec = crec if isinstance(crec, dict) else {}
    audit = crec.get('audit') if isinstance(crec.get('audit'), dict) else {}
    names = crec.get('names') if isinstance(crec.get('names'), dict) else None
    return {
        'schema': 1, 'pr': rec['pr'], 'verdict': rec['verdict'], 'run_id': rec['run_id'],
        'original': rec['original'], 'head': rec['head'], 'main': rec['main'], 'k': rec['k'], 'tree': rec['tree'],
        'candidate': rec['candidate'], 'tests': [t['run'] for t in rec['tests'] if t.get('run')],
        'identical': audit.get('identical') if rec['k'] else None,
        'changed': [{'path': _short(c.get('file'), 1000), 'by': _short(c.get('by'))}
                    for c in audit.get('changed') or [] if isinstance(c, dict)],
        'resolutions': [_short(x, 1200) for x in crec.get('resolutions') or []][:1000],
        'conflicts': [{'path': _short(f.get('file'), 1000), 'blocks': len(f.get('blocks') or [])}
                      for f in crec.get('conflicts') or [] if isinstance(f, dict)],
        # first line only: a parser's message can quote the file
        'gate': [{'path': _short(g.get('file'), 1000), 'phase': g.get('phase'), 'resolver': g.get('resolver'),
                  'result': _short(str(g.get('result')).split('\n', 1)[0])}
                 for g in crec.get('gate') or [] if isinstance(g, dict)][:1000],
        'names': None if names is None else {k: [_short(x) for x in names.get(k) or []][:200]
                                             for k in ('checked', 'new', 'notes')},
        'versions': crec.get('versions') if isinstance(crec.get('versions'), dict) else None,
    }


HEADLINE = {'candidate': 'candidate built', 'push-bot': 'K changes a workflow file: the bot pushes the candidate'}


def human(data, run_url, message):
    """The short human form below the record line. Text from a PR only inside code spans."""
    v = data['verdict']
    out = [f'**PR check: {HEADLINE.get(v, v)}**', '',
           f'- head `{data["head"]}`', f'- main `{data["main"]}`']
    if data['original']:
        out.append(f'- original `{data["original"]}`')
    if data['k']:
        out += [f'- K `{data["k"]}`, tree `{data["tree"]}`',
                f'- candidate {code_span(data["candidate"])}' + (' (not pushed: `pr candidate` does it)'
                                                                if v == 'push-bot' else '')]
        if data['identical']:
            out.append('- replay: identical to the PR change')
        else:
            out.append('- replay: CHANGED')
            out += [f'  - {code_span(c["path"])} by {code_span(c["by"], 120)}' for c in data['changed'][:50]]
            if len(data['changed']) > 50:
                out.append(f'  - and {len(data["changed"]) - 50} more files (in the record)')
    else:
        out.append('- No candidate was made and no test started.')
    if data.get('changed_cut'):
        out.append(f'- {data["changed_cut"]} files were cut from the changed list to keep this comment under '
                   f'{COMMENT_LIMIT} characters.')
    if data['conflicts']:
        out.append('- conflict blocks left after the automatic pass:')
        out += [f'  - {code_span(f["path"])}: {f["blocks"]} blocks' for f in data['conflicts'][:50]]
    if v == 'duplicate-name' and data['names']:
        files = sorted({x.split(': ', 1)[0] for x in data['names']['new']})
        out.append('- a name is defined twice in one scope in: ' + ', '.join(code_span(f) for f in files[:50]))
    if message and v in ('error', 'refused', 'setup', 'verify') and not data['k']:
        out.append('- see the run log for the reason.')
    for t in data['tests']:
        out.append(f'- started test run {t}')
    if data['versions']:
        out.append('- tools: ' + ', '.join(f'{code_span(k, 40)} {code_span(x, 80)}'
                                           for k, x in sorted(data['versions'].items())))
    if run_url:
        out += ['', f'[The run]({run_url})']
    return '\n'.join(out) + '\n'


def comment_body(j, rec):
    """Record line + human form, at most COMMENT_LIMIT characters: the `changed` list is cut when needed."""
    data = pr_record(rec)
    full = data['changed']

    def build(keep):
        d = dict(data, changed=full[:keep])
        if keep < len(full):
            d['changed_cut'] = len(full) - keep
        return record_line(d) + '\n' + human(d, j.run_url, rec.get('message'))

    body = build(len(full))
    if len(body) <= COMMENT_LIMIT:
        return body
    lo, hi = 0, len(full)                        # the largest `keep` that fits
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(build(mid)) <= COMMENT_LIMIT:
            lo = mid
        else:
            hi = mid - 1
    body = build(lo)
    if len(body) > COMMENT_LIMIT:
        raise Fail(1, f'the record does not fit into {COMMENT_LIMIT} characters even without the changed list')
    return body
