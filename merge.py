#!/usr/bin/env python3
"""merge.py: replay builder commits onto a project's branch, apply their hand-over diffs, run the
project's checks, push once (`merge.py watch <sha>` follows the CI, lock-free). Project settings: projects/<name>.json. Stops with a distinct exit code at the first
failing step; an agent fixes that step and runs `merge.py --continue` (or `--abort`).
See MERGE.txt next to this file. Python 3, standard library only.
"""
import argparse
import ast
import collections
import datetime as dt
import difflib
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HOME = Path(os.environ.get('MERGE_TOOL_HOME') or Path(__file__).resolve().parent)
ENV = os.environ.get

# Exit codes (also in MERGE.txt).
OK, ERROR, REFUSED, CONFLICT, DIFF, CHECKS, VERIFY, REMOTE, PUSH, RUNFAIL, TIMEOUT, NOTFIXED, RESOLVE, \
    DUPLICATE = range(14)
CODE_NAMES = {OK: 'ok', ERROR: 'error', REFUSED: 'refused', CONFLICT: 'conflict', DIFF: 'diff',
              CHECKS: 'checks', VERIFY: 'verify', REMOTE: 'remote', PUSH: 'push',
              RUNFAIL: 'run-failed', TIMEOUT: 'timeout', NOTFIXED: 'not-fixed', RESOLVE: 'resolve-failed',
              DUPLICATE: 'duplicate-name'}

DEFAULT_LIGHT = ['*.md', '*.txt', 'docs/**', 'LICENSE*']
POLICIES = ('wait', 'interrupt', 'auto')

TOKEN_RE = re.compile(r'(gh[pousr]_|github_pat_)[A-Za-z0-9_]+|(x-access-token:)[^@\s]+')


class Stop(Exception):
    """A step failed: exit with `code` after saving the state."""
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


def scrub(text):
    return TOKEN_RE.sub(lambda m: (m.group(1) or m.group(2) or '') + '[redacted]', text or '')


LOG = None
SAY_FILE = None                                   # None = stdout; `ci` commands send progress to stderr


def say(*parts):
    line = scrub(' '.join(str(p) for p in parts))
    print(line, flush=True, file=SAY_FILE or sys.stdout)
    if LOG:
        with open(LOG, 'a') as f:
            f.write(line + '\n')


def now():
    return time.time()


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_iso(s):
    return dt.datetime.strptime(s, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=dt.UTC).timestamp()


def sha256(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def child_env(extra=None):
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith('GIT_TRACE') or k in ('GH_DEBUG', 'GIT_CURL_VERBOSE', 'DEBUG'))}
    env.update(PYTHONDONTWRITEBYTECODE='1', GIT_TERMINAL_PROMPT='0', GH_PROMPT_DISABLED='1')
    env.update(extra or {})
    return env


class Ctx:
    def __init__(self, a, cfg, name):
        self.a, self.cfg, self.project = a, cfg, name
        self.repo = Path(cfg['repo']).resolve()
        self.branch = cfg.get('branch') or ''
        self.remote = cfg.get('remote') or ''
        self.push_cfg = list(cfg.get('push_git_config') or [])
        self.github = None if a.no_github else cfg.get('github')
        self.checks = cfg.get('checks')
        if a.checks_cmd:
            self.checks = dict(self.checks or {}, cmd=a.checks_cmd)
        ho = cfg.get('handover') or None
        self.tests = Path(ho['dir']).resolve() if ho and ho.get('dir') else None
        self.targets = dict((ho or {}).get('targets') or {})
        self.mirrors = [(m['patched'], m['copy']) for m in (ho or {}).get('mirrors') or []]
        self.treat_as = dict(cfg.get('treat_as') or {})
        self.watch_cfg = dict(cfg.get('watch') or {})
        self.push_policy = cfg.get('push_policy') or 'auto'
        lp = cfg.get('light_paths')
        self.light_paths = list(DEFAULT_LIGHT if lp is None else lp)
        self.identity = cfg.get('identity_check')
        self.state_dir = HOME / 'state' / name
        self.state_file = self.state_dir / 'merge-state.json'
        self.lock_file = self.state_dir / 'merge.lock'
        self.st = None

    def fill_defaults(self):
        """Branch and remote from the checkout when the config leaves them out."""
        if not self.branch:
            self.branch = self.git('symbolic-ref', '--short', '-q', 'HEAD', check=False).stdout.strip()
        if not self.remote:
            r = self.git('remote', 'get-url', '--push', 'origin', check=False)
            self.remote = r.stdout.strip()
            if not self.remote:
                raise Stop(REFUSED, f'{self.repo}: no "remote" in the config and no origin remote')

    def shared(self):
        """Shared out-of-repo files (relative to the hand-over dir): targets and mirror copies."""
        out = list(dict.fromkeys(list(self.targets.values()) + [m[1] for m in self.mirrors]))
        return out

    def ext_of(self, label):
        name = Path(label).name
        return self.treat_as.get(label) or self.treat_as.get(name) or Path(name).suffix

    # ---- git -------------------------------------------------------------------------
    def git(self, *args, check=True, env=None, remote=False):
        cmd = ['git', '-C', str(self.repo)]
        if remote:
            for kv in self.push_cfg:
                cmd += ['-c', kv]
        r = subprocess.run(cmd + list(args), capture_output=True, text=True,
                           env=child_env(env), stdin=subprocess.DEVNULL)
        if check and r.returncode:
            raise Stop(ERROR, f'git {" ".join(args)} failed ({r.returncode}): {scrub(r.stderr.strip())}')
        return r

    def out(self, *args):
        return self.git(*args).stdout.strip()

    def remote_head(self):
        r = self.git('ls-remote', self.remote, f'refs/heads/{self.branch}', check=False, remote=True)
        if r.returncode:
            raise Stop(REMOTE, f'git ls-remote failed: {scrub(r.stderr.strip())}')
        return r.stdout.split()[0] if r.stdout.strip() else ''

    def git_path(self, name):
        p = Path(self.out('rev-parse', '--git-path', name))
        return p if p.is_absolute() else self.repo / p

    def picking(self):
        return self.git_path('CHERRY_PICK_HEAD').exists()

    def ident(self, rev):
        an, ae, at, cn, ce, parents = self.out(
            'log', '-1', '--format=%an%x00%ae%x00%at%x00%cn%x00%ce%x00%P', rev).split('\0')
        return {'author': [an, ae, at], 'committer': [cn, ce], 'parents': parents.split()}

    def pycache(self):
        found = []
        for root, dirs, _ in os.walk(self.repo):
            keep = []
            for d in dirs:
                p = Path(root, d)
                if d == '.git' or (p / '.git').exists():   # skip git dir and nested worktrees
                    continue
                if d == '__pycache__':
                    found.append(str(p.relative_to(self.repo)))
                    continue
                keep.append(d)
            dirs[:] = keep
        return found

    # ---- mirrors (byte-identical pairs among the shared files) ----------------------
    def suites_equal(self):
        """(all mirror pairs equal, sha of the first differing patched file, sha of its copy)."""
        for p, cpy in self.mirrors:
            a, b = sha256(self.tests / p), sha256(self.tests / cpy)
            if a != b:
                return False, f'{p} {a}', f'{cpy} {b}'
        return True, '', ''

    def sync_mirrors(self):
        """Copy each patched file over its copy (shutil; never a command line), unless it has markers."""
        for p, cpy in self.mirrors:
            src = self.tests / p
            if src.is_file() and not file_blocks(src)[1] and sha256(src) != sha256(self.tests / cpy):
                shutil.copyfile(src, self.tests / cpy)
                say(f'merge: copied {p} over its mirror copy')

    # ---- state -----------------------------------------------------------------------
    def save(self):
        tmp = self.state_file.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.st, indent=1) + '\n')
        os.replace(tmp, self.state_file)

    def lock(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.lock_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f'{os.getpid()}\n'.encode())
                os.close(fd)
                self.locked = True
                return
            except FileExistsError:
                try:
                    pid = int(self.lock_file.read_text().split()[0])
                    os.kill(pid, 0)
                except (ValueError, IndexError, ProcessLookupError, FileNotFoundError):
                    say(f'merge: removing stale lock {self.lock_file}')
                    self.lock_file.unlink(missing_ok=True)
                    continue
                except PermissionError:
                    pass
                raise Stop(REFUSED, f'another merge.py run is active (pid {pid}, lock {self.lock_file})')
        raise Stop(REFUSED, f'could not take the lock {self.lock_file}')

    def unlock(self):
        if getattr(self, 'locked', False):
            self.lock_file.unlink(missing_ok=True)
            self.locked = False


# ---- hand-over folders ---------------------------------------------------------------
def target_for(c, diff_name):
    """Target of X.diff: the config's targets map by X, else a target whose base name is X
    (with or without its extension) when exactly one matches."""
    stem = diff_name[:-len('.diff')]
    if stem in c.targets:
        return c.targets[stem]
    hits = {t for t in c.targets.values()
            if stem in (t.rsplit('/', 1)[-1], t.rsplit('/', 1)[-1].rsplit('.', 1)[0])}
    return hits.pop() if len(hits) == 1 else None


def read_handover(c, folder):
    """[(diff path, target)] for a hand-over folder; Stop(REFUSED) on anything unusable."""
    d = Path(folder)
    if not d.is_dir():
        raise Stop(REFUSED, f'hand-over folder {d} does not exist')
    items, seen = [], {}
    for p in sorted(d.glob('*.diff')):
        t = target_for(c, p.name)
        if t is None:
            raise Stop(REFUSED, f'{p}: unknown diff name (no shared file called that); rename '
                                f'reference-only diffs to *.diff.txt or move them into a subfolder')
        if t in seen:
            raise Stop(REFUSED, f'{p} and {seen[t]} both target {t}')
        lines = p.read_text(errors='replace').splitlines()
        files = sum(1 for i in range(1, len(lines))
                    if lines[i].startswith('+++ ') and lines[i - 1].startswith('--- '))
        if files != 1 or not any(l.startswith('@@ ') for l in lines):
            raise Stop(REFUSED, f'{p}: must be a unified diff of exactly one file (found {files})')
        seen[t] = p.name
        items.append([str(p), t])
    return items


# ---- steps ---------------------------------------------------------------------------
def step_pick(c, cm, resume):
    st = c.st
    if cm.get('parent_head'):
        expected = cm['parent_head']
        if c.picking():
            unmerged = c.out('diff', '--name-only', '--diff-filter=U')
            if unmerged:
                raise Stop(NOTFIXED, f'cherry-pick of {cm["sha"][:12]} still has unmerged paths: '
                                     f'{unmerged.split()}; resolve, git add, then --continue')
            r = c.git('-c', 'core.editor=true', 'cherry-pick', '--continue', check=False,
                      env=cm['commit_env'])
            if r.returncode:
                raise Stop(NOTFIXED, f'git cherry-pick --continue failed: {scrub(r.stderr.strip())}')
            say(f'merge: finished the cherry-pick of {cm["sha"][:12]}')
        head = c.out('rev-parse', 'HEAD')
        if head == expected:
            if st.get('stopped', {}).get('code') == CONFLICT:
                raise Stop(NOTFIXED, 'the cherry-pick was aborted or skipped (HEAD is still the '
                                     'commit before it); redo it by hand or --abort')
        elif c.ident('HEAD')['parents'] == [expected]:
            return
        else:
            raise Stop(NOTFIXED, f'HEAD {head[:12]} is not a single commit on top of {expected[:12]}')
    cm['parent_head'] = c.out('rev-parse', 'HEAD')
    c.save()
    r = c.git('-c', 'merge.conflictStyle=diff3', 'cherry-pick', cm['sha'], check=False, env=cm['commit_env'])
    if r.returncode and c.picking():
        names = [n for n in c.git('diff', '--name-only', '-z', '--diff-filter=U').stdout.split('\0') if n]
        files = [(n, 'repo', c.repo / n) for n in names]
        cm['conflicted'] = list(names)
        c.save()
        left = first_pass(c, cm, files, 'pick') if files else ['?']
        if not left and not c.out('diff', '--name-only', '--diff-filter=U'):
            r2 = c.git('-c', 'core.editor=true', 'cherry-pick', '--continue', check=False, env=cm['commit_env'])
            if r2.returncode == 0:
                say(f'merge: every conflict of {cm["sha"][:12]} resolved automatically; cherry-pick finished')
                return
            r = r2
    if r.returncode:
        status = c.out('status', '--short')
        raise Stop(CONFLICT, f'git cherry-pick {cm["sha"][:12]} stopped:\n'
                             f'{scrub((r.stdout + r.stderr).strip())}\n{status}\n'
                             f'run merge.py conflicts, then merge.py resolve <file> <n>=old|new|both ..., '
                             f'then merge.py --continue (it finishes '
                             f'the cherry-pick with the original committer). Finishing it by hand instead: '
                             f'GIT_COMMITTER_NAME={shlex.quote(cm["commit_env"]["GIT_COMMITTER_NAME"])} '
                             f'GIT_COMMITTER_EMAIL={shlex.quote(cm["commit_env"]["GIT_COMMITTER_EMAIL"])} '
                             f'git -c core.editor=true cherry-pick --continue')


def run_patch(c, diff, target, dry, rej=None, merge=False):
    cmd = ['patch', '--fuzz=0', '--force', '--no-backup-if-mismatch', '-p0', f'--input={diff}', str(target)]
    cmd.insert(1, '--merge=diff3' if merge else f'--reject-file={rej or "-"}')
    if dry:
        cmd.insert(1, '--dry-run')
    return subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          env=child_env(), cwd=c.tests)


def step_diffs(c, cm, resume):
    if resume and c.st.get('stopped', {}).get('code') == DIFF:
        c.sync_mirrors()
        eq, a, b = c.suites_equal()
        if not eq:
            raise Stop(NOTFIXED, f'mirror files differ ({a[:60]} vs {b[:60]})')
        cm['diffs_by_hand'] = True
        say(f'merge: hand-over diffs of {cm["sha"][:12]} taken as resolved')
        return
    if not cm['diffs']:
        return
    if 'names_before' not in cm:                 # duplicate names before this commit's diffs (step_names)
        cm['names_before'] = {t: shared_defs(c, t) for _, t in cm['diffs'] if c.ext_of(t) == '.py'}
        pre = Path(c.st['log_dir'], 'presolve')
        pre.mkdir(exist_ok=True)
        cm['prediff'] = {}
        for i, (_, t) in enumerate(cm['diffs']):     # the shared file before this commit (audit)
            dst = pre / f'{c.st["index"] + 1}-prediff-{i:02d}.bak'
            if (c.tests / t).is_file():
                shutil.copyfile(c.tests / t, dst)
                cm['prediff'][t] = str(dst)
        c.save()
    bad = []
    for diff, t in cm['diffs']:
        r = run_patch(c, diff, c.tests / t, dry=True)
        if r.returncode:
            m = run_patch(c, diff, c.tests / t, dry=True, merge=True)
            text = m.stdout + m.stderr
            if 'NOT MERGED' not in text and m.returncode:   # malformed, or patch cannot merge at all
                raise Stop(DIFF, f'{diff} -> {t}: patch cannot apply or merge it; no shared file was '
                                 f'changed:\n{scrub(text.strip())}')
            bad.append((diff, t, r.stdout + r.stderr))
    if bad:
        bad_set = {d for d, _, _ in bad}
        cm['diff_status'] = {t: ('merged' if d in bad_set else 'clean') for d, t in cm['diffs']}
        lines = []
        for diff, t in cm['diffs']:
            merge = diff in bad_set
            r = run_patch(c, diff, c.tests / t, dry=False, merge=merge)
            out = (r.stdout + r.stderr).strip()
            if merge:
                lines.append(f'  {Path(diff).name} -> {t}: ' + '; '.join(
                    l.strip() for l in out.splitlines() if 'NOT MERGED' in l or 'FAILED' in l or 'succeeded' in l))
            elif r.returncode:
                raise Stop(DIFF, f'{diff} -> {t} failed after a clean dry run: {out}')
            else:
                say(f'merge: applied {Path(diff).name} -> {t}')
        marked = [(t, 'tests', c.tests / t) for _, t in cm['diffs'] if file_blocks(c.tests / t)[1]]
        cm['diff_conflicted'] = [t for t, _, _ in marked]
        c.save()
        left = first_pass(c, cm, marked, 'diffs') if marked else []
        c.sync_mirrors()
        if not left:
            say(f'merge: every hand-over conflict of {cm["sha"][:12]} resolved automatically')
            eq, a, b = c.suites_equal()
            if not eq:
                raise Stop(DIFF, f'mirror files differ after the first pass ({a[:60]} vs {b[:60]})')
            return
        raise Stop(DIFF, 'hand-over diff(s) do not apply with zero fuzz; applied the rest and left '
                   'diff3 conflict markers where hunks collide (OLD = shared file as it is, NEW = the '
                   'diff\'s side):\n' + '\n'.join(lines) + '\nrun merge.py conflicts, then merge.py '
                   'resolve <file> <n>=old|new|both ..., then merge.py --continue')
    cm['diff_status'] = {t: 'clean' for _, t in cm['diffs']}
    for diff, t in cm['diffs']:
        r = run_patch(c, diff, c.tests / t, dry=False)
        if r.returncode:
            raise Stop(DIFF, f'{diff} -> {t} failed after a clean dry run: {r.stdout}{r.stderr}')
        say(f'merge: applied {Path(diff).name} -> {t}')
    c.sync_mirrors()
    eq, a, b = c.suites_equal()
    if not eq:
        raise Stop(DIFF, f'mirror files differ after patching ({a[:60]} vs {b[:60]})')


# ---- duplicate names (a test defined twice silently stops running) --------------------
DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _exempt(n):
    """Legitimate repeats: `_`, @overload stubs, @x.setter/@x.deleter/@x.register on a def named x."""
    if n.name == '_':
        return True
    for d in getattr(n, 'decorator_list', []):
        d = d.func if isinstance(d, ast.Call) else d
        if (isinstance(d, ast.Name) and d.id == 'overload') or (isinstance(d, ast.Attribute) and (
                d.attr == 'overload' or (isinstance(d.value, ast.Name) and d.value.id == n.name))):
            return True
    return False


def py_dups(src):
    """{qualified name: [line, ...]} for every name bound by two or more def/class statements placed
    directly in one module or class body (classes at any depth, also inside functions). Statements
    inside if/try/with/for blocks are alternatives, not counted; function bodies are not scopes here."""
    found = {}

    def scan(node, qual):
        if isinstance(node, (ast.Module, ast.ClassDef)):
            seen = {}
            for n in node.body:
                if isinstance(n, DEFS) and not _exempt(n):
                    seen.setdefault(n.name, []).append(n.lineno)
            found.update({qual + k: v for k, v in seen.items() if len(v) > 1})
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, ast.ClassDef):
                scan(ch, f'{qual}{ch.name}.')
            elif isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                scan(ch, f'{qual}{getattr(ch, "name", "<lambda>")}.<locals>.')
            else:
                scan(ch, qual)
    scan(ast.parse(src), '')
    return found


def defs_of(data):
    """py_dups of bytes, or None when they do not parse."""
    try:
        return py_dups(data.decode('utf-8', 'replace') if isinstance(data, bytes) else data)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def shared_defs(c, rel):
    p = c.tests / rel
    return defs_of(p.read_bytes()) if p.is_file() else {}


def new_dups(before, after):
    """Names defined more often in `after` than in any of `before` (a list of py_dups results)."""
    return {k: v for k, v in after.items() if len(v) > max([len(b.get(k, [])) for b in before if b] or [0])}


def step_names(c, cm, resume):
    """After every replayed commit: no def/class name newly defined twice in a changed Python file."""
    st = c.st
    pairs = []                                     # (label, before, after)
    r = c.git('diff', '--name-only', '-z', '--no-renames', '--diff-filter=AM', cm['parent_head'], 'HEAD')
    for n in [x for x in r.stdout.split('\0') if x]:
        if c.ext_of(n) != '.py':
            continue
        prev = blob_at(c, f'{cm["parent_head"]}:{n}')            # absent before: a new file
        before = defs_of(prev) if prev is not None else {}
        pairs.append((n, before, defs_of(blob_at(c, f'HEAD:{n}') or b'')))
    for _, t in cm['diffs']:
        if c.ext_of(t) == '.py':
            pairs.append((t, (cm.get('names_before') or {}).get(t, {}), shared_defs(c, t)))
    bad, noted = [], st.setdefault('dup_noted', [])
    cm['names'] = rec = {'checked': [x[0] for x in pairs], 'notes': [], 'new': []}
    for label, before, after in pairs:
        if after is None:
            say(f'merge: names: {label} does not parse; not checked (the checks will see it)')
            continue
        fresh = new_dups([before or {}], after)
        for k, v in after.items():
            if k in fresh:
                bad.append(f'{label}: {k} defined {len(v)} times (lines {", ".join(map(str, v))})')
            elif f'{label}:{k}' not in noted:
                noted.append(f'{label}:{k}')
                rec['notes'].append(f'{label}: {k} already defined {len(v)} times')
                say(f'merge: names: note: {label}: {k} was already defined {len(v)} times before this commit')
    rec['new'] = bad
    if bad:
        raise Stop(DUPLICATE, f'{cm["sha"][:12]} leaves a name defined twice in one scope (the earlier '
                   'definition silently stops existing, e.g. a test stops running):\n  ' + '\n  '.join(bad)
                   + '\ntwo builders defined the same name: send it back to a builder (a merge never renames), '
                   'then merge.py --abort')
    say(f'merge: names: {len(pairs)} Python file(s) checked, no new duplicate')


def summary_lines(c, log_text):
    """Lines matching checks.summary_regex; for repeated 'name:' prefixes the last one wins."""
    rx = (c.checks or {}).get('summary_regex')
    if not rx:
        return [l for l in log_text.splitlines() if l.strip()][-3:]
    out = {}
    for l in log_text.splitlines():
        if re.search(rx, l):
            key = l.split(':', 1)[0]
            out.pop(key, None)                        # keep the order of the last occurrences
            out[key] = l
    return list(out.values())


def step_checks(c, cm, resume):
    if not c.checks or not c.checks.get('cmd'):
        say('merge: no checks configured for this project, skipped')
        cm['summary'] = []
        return
    n = cm.setdefault('check_runs', 0) + 1
    cm['check_runs'] = n
    log = Path(c.st['log_dir'], f'checks-{c.st["index"] + 1}-{cm["sha"][:12]}-{n}.log')
    ph = {'repo': str(c.repo), 'handover': str(c.tests or ''), 'home': str(HOME)}
    cmd = c.checks['cmd']
    cwd = str(c.checks.get('cwd') or c.repo).format(**ph)
    env = {k: str(v).format(**ph) for k, v in (c.checks.get('env') or {}).items()}
    say(f'merge: checks for {cm["sha"][:12]}: {cmd} in {cwd} (log {log})')
    timeout = c.checks.get('timeout')
    with open(log, 'w') as f:
        p = subprocess.Popen(cmd, shell=True, cwd=cwd, text=True, errors='replace', start_new_session=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             env=child_env(env))
        fired = []

        def kill():
            fired.append(1)
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        timer = threading.Timer(timeout, kill) if timeout else None
        if timer:
            timer.start()
        try:
            for line in p.stdout:
                f.write(scrub(line))
                f.flush()
            rc = p.wait()
        finally:
            if timer:
                timer.cancel()
        killed = bool(fired)
    text = log.read_text()
    cm['summary'] = summary_lines(c, text)
    cm['checks_log'] = str(log)
    if rc or killed:
        failing = [l.split(':')[0] for l in cm['summary'] if 'FAIL' in l]
        tail = '\n'.join(text.splitlines()[-40:])
        auto = ''.join(f'\nAUTOMATIC RESOLUTION in this commit: {x["file"]} by {x["resolver"]} ({x["blocks"]} '
                       f'block(s); pre-pass file {x["presolve"]}); suspect it first' for x in cm.get('auto_resolved', []))
        raise Stop(CHECKS, f'checks failed (exit {rc}{", timeout" if killed else ""}): '
                           f'{" ".join(failing) or "see log"}{auto}\nlog: {log}\n'
                           f'--- last 40 lines ---\n{tail}\n---\na merge applies no fixes: send the failure '
                           'back to the builder (then --abort), or --continue to re-run the checks')
    for l in cm['summary']:
        say('  ' + l)


def identity_errors(c, ident):
    """identity_check: {"author": "Name <email>", "committer": "Name <email>"} (either optional)."""
    errs = []
    for key, who in (('author', ident['author'][:2]), ('committer', ident['committer'][:2])):
        want = (c.identity or {}).get(key)
        if want and f'{who[0]} <{who[1]}>' != want:
            errs.append(f'{key} {who[0]} <{who[1]}> is not the expected {want}')
    return errs


def step_verify(c, cm, resume):
    errs = []
    new = c.ident('HEAD')
    orig = c.ident(cm['sha'])
    if len(new['parents']) != 1 or new['parents'] != [cm['parent_head']]:
        errs.append(f'HEAD parents {new["parents"]} != [{cm["parent_head"]}]')
    if new['author'] != orig['author']:
        errs.append(f'author {new["author"]} != original {orig["author"]}')
    if new['committer'] != orig['committer']:
        errs.append(f'committer {new["committer"]} != original {orig["committer"]}')
    errs += identity_errors(c, new)
    status = c.out('status', '--short', '--untracked-files=all')
    if status:
        errs.append('git status --short is not empty:\n' + status)
    pyc = c.pycache()
    if pyc:
        errs.append(f'__pycache__ in the repo: {pyc}')
    eq, a, b = c.suites_equal()
    if not eq:
        errs.append(f'mirror files differ ({a[:60]} vs {b[:60]})')
    if errs:
        raise Stop(VERIFY, 'post-commit checks failed for ' + cm['sha'][:12] + ':\n  ' + '\n  '.join(errs)
                   + '\nfix it (no amend of history beyond this commit), then merge.py --continue')
    cm['new_sha'] = c.out('rev-parse', 'HEAD')
    cm['subject'] = c.out('log', '-1', '--format=%s', 'HEAD')
    cm['audit'] = audit_commit(c, cm)
    write_history(c, 'running')


# ---- conflict blocks -----------------------------------------------------------------
MARK = {k: re.compile(rb'^' + re.escape(k * 7) + rb'(?:[ \t].*)?\r?\n?$') for k in (b'<', b'|', b'=', b'>')}


def split_lines(data):
    return re.findall(rb'[^\n]*\n|[^\n]+$', data)


def file_blocks(path):
    """(lines, blocks) of a file with conflict markers; a block is a dict of line indexes."""
    lines = split_lines(Path(path).read_bytes()) if Path(path).is_file() else []
    blocks, cur = [], None
    for i, l in enumerate(lines):
        if MARK[b'<'].match(l):
            if cur is not None:
                raise Stop(RESOLVE, f'{path}:{i + 1}: nested or unterminated conflict marker')
            cur = {'start': i, 'base': None, 'sep': None}
        elif cur is not None and MARK[b'|'].match(l) and cur['base'] is None and cur['sep'] is None:
            cur['base'] = i
        elif cur is not None and MARK[b'='].match(l) and cur['sep'] is None:
            cur['sep'] = i
        elif cur is not None and MARK[b'>'].match(l) and cur['sep'] is not None:
            cur['end'] = i
            blocks.append(cur)
            cur = None
    if cur is not None:
        raise Stop(RESOLVE, f'{path}:{cur["start"] + 1}: unterminated conflict block')
    return lines, blocks


def sides(lines, b):
    old = lines[b['start'] + 1:(b['base'] if b['base'] is not None else b['sep'])]
    base = lines[b['base'] + 1:b['sep']] if b['base'] is not None else None
    return old, base, lines[b['sep'] + 1:b['end']]


def conflict_files(c):
    """[(label, kind, abs path)] of every repo or shared file that holds a conflict block."""
    found, seen = [], set()
    r = c.git('grep', '-l', '-z', '-E', '-e', '^<<<<<<<( |$)', check=False)
    names = [n for n in r.stdout.split('\0') if n]
    names += c.git('diff', '--name-only', '-z', '--diff-filter=U', check=False).stdout.split('\0')
    for n in names:
        if n and n not in seen and file_blocks(c.repo / n)[1]:
            seen.add(n)
            found.append((n, 'repo', c.repo / n))
    for rel in (c.targets.values() if c.tests else []):
        p = c.tests / rel
        if p.is_file() and file_blocks(p)[1]:
            found.append((rel, 'tests', p))
    return found


def text(lines):
    return b''.join(lines).decode('utf-8', 'replace')


def conflict_report(c):
    """[{file, where, path, blocks: [{n, lines, old, base, new}]}] for every file with conflict blocks."""
    out = []
    for label, kind, path in conflict_files(c):
        lines, blocks = file_blocks(path)
        bl = []
        for n, b in enumerate(blocks, 1):
            old, base, new = sides(lines, b)
            bl.append({'n': n, 'lines': [b['start'] + 1, b['end'] + 1], 'old': text(old),
                       'base': None if base is None else text(base), 'new': text(new)})
        out.append({'file': label, 'where': kind, 'path': str(path), 'blocks': bl})
    return out


def cmd_conflicts(c, as_json):
    out = conflict_report(c)
    if as_json:
        print(json.dumps({'files': out}, indent=1))
        return OK
    if not out:
        say('no conflict blocks in the repo or the shared files')
        return OK
    say('OLD = what the branch (or the shared file) already has, NEW = what the replayed commit (diff) brings, '
        'BASE = their common start')
    for f in out:
        for b in f['blocks']:
            say(f'== {f["file"]} ({f["where"]}) block {b["n"]}/{len(f["blocks"])}, lines {b["lines"][0]}-{b["lines"][1]}')
            for name in ('old', 'base', 'new'):
                if b[name] is None:
                    continue
                ls = b[name].splitlines()
                say(f'  {name.upper()} ({len(ls)} lines)')
                for l in ls[:40]:
                    say(f'  {name.upper()[0]}| {l}')
                if len(ls) > 40:
                    say(f'  {name.upper()[0]}| ... {len(ls) - 40} more lines cut')
    return OK


CHOICES = ('old', 'new', 'both', 'both-new-first')


# Parse checks run in a child Python with -P (the script's folder is not on sys.path) and an empty temporary
# folder as cwd, so an ast.py or yaml.py in the caller's folder or the repo is never imported. The file comes on
# stdin, never as a name on the command line. Exit 0 parses, 1 does not parse, 3 PyYAML cannot be imported.
PARSE_PY = '''import ast, sys
try:
    ast.parse(sys.stdin.buffer.read())
except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
    sys.exit(f"{e.__class__.__name__}: {e}"[:300])
'''
PARSE_YAML = '''import sys
try:
    import yaml
except ImportError as e:
    print(f"PyYAML cannot be imported: {e}", file=sys.stderr)
    sys.exit(3)
try:
    yaml.safe_load(sys.stdin.buffer)
except (yaml.YAMLError, ValueError, RecursionError, MemoryError) as e:
    sys.exit(f"{e.__class__.__name__}: {e}"[:300])
'''
PROBE_YAML = 'import yaml; print(yaml.__version__)'
PARSE_TIMEOUT = 120


def py_child(code, stdin=subprocess.DEVNULL, timeout=PARSE_TIMEOUT):
    """CompletedProcess (text) of `python -B -P -c code` in an empty temporary folder; None on timeout."""
    with tempfile.TemporaryDirectory(prefix='merge-tool-py-') as cwd:
        try:
            return subprocess.run([sys.executable, '-B', '-P', '-c', code], stdin=stdin, capture_output=True,
                                  text=True, errors='replace', env=child_env(), cwd=cwd, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None


def pyyaml_version():
    """PyYAML's version as the parse check's child Python sees it, or None when it cannot import yaml."""
    r = py_child(PROBE_YAML, timeout=60)
    return r.stdout.strip() if r is not None and r.returncode == 0 else None


def syntax_error(c, kind, label, path):
    """None, or a message when the completed file does not parse. In ci mode (c.a.strict) a missing PyYAML is
    a setup error (exit 1), never a pass."""
    ext = c.ext_of(label)
    if ext in ('.py', '.yml', '.yaml'):
        with open(path, 'rb') as f:
            r = py_child(PARSE_PY if ext == '.py' else PARSE_YAML, stdin=f)
        if r is None:
            return f'parse check timed out after {PARSE_TIMEOUT}s'
        if ext != '.py' and r.returncode == 3:
            if getattr(c.a, 'strict', False):
                raise Stop(ERROR, f'setup: {r.stderr.strip()}; the YAML parse check cannot run')
            say(f'merge: {label}: PyYAML cannot be imported; YAML parse check skipped')
            return None
    elif ext == '.json':
        try:
            json.loads(Path(path).read_bytes().decode('utf-8'))
            return None
        except (ValueError, RecursionError, MemoryError) as e:
            return f'JSON: {e.__class__.__name__}: {e}'[:300]
    elif ext == '.sh':
        with tempfile.TemporaryDirectory(prefix='merge-tool-sh-') as cwd, open(path, 'rb') as f:
            r = subprocess.run(['sh', '-n'], stdin=f, capture_output=True, text=True, errors='replace',
                               env=child_env(), cwd=cwd)
    else:
        return None
    return None if r.returncode == 0 else (r.stderr.strip().splitlines() or ['parse failed'])[-1]


def cmd_resolve(c, file_arg, specs):
    files = conflict_files(c)
    cand = [f for f in files if file_arg in (f[0], str(f[2]), f'{f[1]}:{f[0]}')
            or str(Path(file_arg).resolve()) == str(f[2])]
    if len(cand) != 1:
        raise Stop(RESOLVE, f'{file_arg}: ' + ('no conflict blocks there' if not cand else
                   'ambiguous, prefix repo: or tests:') + '; files with blocks: '
                   + ', '.join(f'{k}:{l}' for l, k, _ in files))
    label, kind, path = cand[0]
    lines, blocks = file_blocks(path)
    pick = {}
    for s in specs:
        k, _, v = s.partition('=')
        if v not in CHOICES or (k != 'all' and not k.isdigit()):
            raise Stop(RESOLVE, f'bad choice {s!r}: use <n>=old|new|both|both-new-first or all=...')
        targets = range(1, len(blocks) + 1) if k == 'all' else [int(k)]
        for n in targets:
            if not 1 <= n <= len(blocks):
                raise Stop(RESOLVE, f'{label} has blocks 1..{len(blocks)}, not {n}')
            if n in pick and pick[n] != v:
                raise Stop(RESOLVE, f'block {n} chosen twice')
            pick[n] = v
    result, pos = [], 0
    for n, b in enumerate(blocks, 1):
        if n not in pick:
            continue
        old, _, new = sides(lines, b)
        chosen = {'old': old, 'new': new, 'both': old + new, 'both-new-first': new + old}[pick[n]]
        result += lines[pos:b['start']] + chosen
        pos = b['end'] + 1
    result += lines[pos:]
    data = b''.join(result)
    left = len(blocks) - len(pick)
    if left == 0:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.merge-resolve-', delete=False) as tmp:
            tmp.write(data)
        err = syntax_error(c, kind, label, tmp.name)
        if err:
            os.unlink(tmp.name)
            raise Stop(RESOLVE, f'{label}: the chosen sides do not parse ({err}); file left unchanged. '
                                'choose differently, or edit that block by hand and say why in the report')
        os.chmod(tmp.name, path.stat().st_mode & 0o7777)
        os.replace(tmp.name, path)
    else:
        path.write_bytes(data)
    if c.state_file.exists():                    # audit: the agent's choices and the bytes they gave
        c.st = json.loads(c.state_file.read_text())
        if c.st['index'] < len(c.st['commits']):
            cm = c.st['commits'][c.st['index']]
            cm.setdefault('choices', []).append(
                {'file': label, 'where': kind, 'phase': 'pick' if kind == 'repo' else 'diffs',
                 'choices': ' '.join(f'{n}={v}' for n, v in sorted(pick.items())), 'left': left,
                 'sha256': sha256(path)})
            c.save()
    say(f'merge: {label}: resolved ' + ', '.join(f'{n}={v}' for n, v in sorted(pick.items()))
        + f'; {left} block(s) left')
    if left:
        return OK
    if kind == 'repo':
        r = subprocess.run(['git', '-C', str(c.repo), 'add', '--pathspec-from-file=-'], input=label + '\n',
                           capture_output=True, text=True, env=child_env())
        if r.returncode:
            raise Stop(RESOLVE, f'git add {label} failed: {r.stderr.strip()}')
        say(f'merge: git add {label}')
    elif kind == 'tests' and any(m[0] == label for m in c.mirrors):
        c.sync_mirrors()
    if not conflict_files(c):
        say('merge: no conflict block left anywhere: run merge.py --continue')
    return OK


# ---- automatic first pass on conflict blocks (pluggable resolvers) -------------------
DEFAULT_RESOLVERS = [
    {'name': 'weave', 'include': ['*.py'], 'exclude': [],
     'command': ['{weave}', '{base}', '{old}', '{new}', '-o', '{out}', '-l', '7', '-p', '{path}'],
     'result': '{out}', 'timeout': 300},
    {'name': 'mergiraf', 'include': ['*.py', '*.yml', '*.yaml', '*.json'], 'exclude': [],
     'command': ['{mergiraf}', 'solve', '--keep-backup=false', '{merged}'], 'result': '{merged}', 'timeout': 300},
]
SAID_MISSING = set()
BUILTIN_RESOLVERS = {r['name']: r for r in DEFAULT_RESOLVERS}


def resolver_binary(c, name):
    """Path the {weave} / {mergiraf} placeholder of the built-in resolver `name` expands to."""
    if name == 'weave':
        return c.a.weave or str(HOME / 'bin' / 'weave-driver')
    return c.a.mergiraf or str(HOME / 'bin' / 'mergiraf')


def load_resolvers(c):
    """The project's ordered resolver list; key absent = the default list, [] = no first pass."""
    rv = c.cfg.get('resolvers', DEFAULT_RESOLVERS)
    if rv is None:
        return []
    if not isinstance(rv, list) or not all(isinstance(x, dict) and x.get('name') and x.get('command') for x in rv):
        raise Stop(ERROR, 'config "resolvers" must be a list of {name, include, exclude, command, result}')
    return rv


def merged_versions(lines, blocks):
    """(base, old, new) texts rebuilt from a file with diff3 markers (common parts shared)."""
    out = {'base': [], 'old': [], 'new': []}
    pos = 0
    for b in blocks:
        common = lines[pos:b['start']]
        old, base, new = sides(lines, b)
        for k, part in (('base', base if base is not None else old), ('old', old), ('new', new)):
            out[k] += common + part
        pos = b['end'] + 1
    for k in out:
        out[k] += lines[pos:]
    return out


GATE_MARK = re.compile(r'^(<{7}|>{7}|={7}$|\|{7})')


def accept(c, kind, label, data, versions):
    """The gate: None when `data` is an acceptable automatic resolution, else the reason. Rules, in order:
    no conflict marker line (unless old or new has that very line); parses (.py ast, .yml/.yaml PyYAML,
    .json, .sh sh -n); .py: no def/class name newly defined twice in one scope; and its non-blank lines,
    as a multiset, are exactly old + new - base (negative counts as 0)."""
    dec = lambda ls: b''.join(ls).decode('utf-8', 'replace')
    res, base, old, new = data.decode('utf-8', 'replace'), dec(versions['base']), dec(versions['old']), \
        dec(versions['new'])
    known = set(old.splitlines()) | set(new.splitlines())
    if any(GATE_MARK.match(l) and l not in known for l in res.splitlines()):
        return 'markers left'
    if c.ext_of(label) == '.py':
        try:
            ast.parse(res)
            dup = new_dups([defs_of(old), defs_of(new)], py_dups(res))
        except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
            return f'does not parse: {e.__class__.__name__}: {e}'[:300]
        if dup:
            k, v = next(iter(dup.items()))
            return f'{k} defined {len(v)} times (lines {", ".join(map(str, v))})'
    else:
        with tempfile.NamedTemporaryFile(prefix='merge-accept-', delete=False) as tmp:
            tmp.write(data)
        try:
            err = syntax_error(c, kind, label, tmp.name)
        finally:
            os.unlink(tmp.name)
        if err:
            return f'does not parse: {err}'
    cnt = lambda t: collections.Counter(l for l in t.splitlines() if l.strip())
    want = cnt(old) + cnt(new)
    want.subtract(cnt(base))
    got = cnt(res)
    extra = [k for k in got if got[k] > max(want.get(k, 0), 0)]
    lost = [k for k, v in want.items() if v > 0 and got[k] < v]
    if extra or lost:
        k = (extra or lost)[0]
        return (f'lines differ from old + new - base ({len(extra)} extra, {len(lost)} missing, e.g. '
                f'{"extra" if extra else "missing"} {k.strip()[:60]!r})')
    return None


def first_pass(c, cm, files, phase):
    """Run the configured resolvers on [(label, kind, path)]; return the files left unresolved."""
    resolvers = load_resolvers(c)
    if not resolvers:
        say('merge: first pass: no resolvers configured, skipped')
        return files
    left = []
    pre_dir = Path(c.st['log_dir'], 'presolve')
    for label, kind, path in files:
        try:
            lines, blocks = file_blocks(path)
        except Stop:
            left.append((label, kind, path))
            continue
        if not blocks:
            left.append((label, kind, path))
            continue
        name = Path(label).name
        ext = c.ext_of(label)
        eff = Path(name).stem + ext
        original = path.read_bytes()
        pre_dir.mkdir(exist_ok=True)
        (pre_dir / f'{c.st["index"] + 1}-{phase}-{label.replace("/", "__")}').write_bytes(original)
        versions = merged_versions(lines, blocks)
        if kind == 'repo' and phase == 'pick':       # three-way inputs from the index stages when there
            for k, stage in (('base', 1), ('old', 2), ('new', 3)):
                got = blob_at(c, f':{stage}:{label}')
                if got is not None:
                    versions[k] = split_lines(got)
        solved_by = None
        for rv in resolvers:
            pats = lambda key: any(fnmatch.fnmatch(x, p) for p in rv.get(key, []) for x in (label, name, eff))
            if not pats('include') or pats('exclude'):
                continue
            with tempfile.TemporaryDirectory(prefix='tg-merge-resolve-') as tmp:
                ph = {'merged': f'{tmp}/merged{ext}', 'base': f'{tmp}/base{ext}', 'old': f'{tmp}/old{ext}',
                      'new': f'{tmp}/new{ext}', 'out': f'{tmp}/out{ext}', 'ext': ext, 'path': f'merged{ext}',
                      'mergiraf': resolver_binary(c, 'mergiraf'),
                      'weave': resolver_binary(c, 'weave'), 'bin': str(HOME / 'bin'),
                      'home': str(HOME)}
                Path(ph['merged']).write_bytes(original)
                for k in ('base', 'old', 'new'):
                    Path(ph[k]).write_bytes(b''.join(versions[k]))
                cmd = [str(x).format(**ph) for x in rv['command']]
                exe = cmd[0] if '/' in cmd[0] else shutil.which(cmd[0])
                if not exe or not os.access(exe, os.X_OK):
                    if getattr(c.a, 'strict', False):
                        raise Stop(ERROR, f'setup: resolver {rv["name"]} has no binary ({cmd[0]}); '
                                          'ci merge skips no resolver')
                    if (rv['name'], cmd[0]) not in SAID_MISSING:
                        SAID_MISSING.add((rv['name'], cmd[0]))
                        say(f'merge: first pass: {rv["name"]} not found ({cmd[0]}), skipped')
                    continue
                t0 = now()
                env = {k: v for k, v in child_env().items() if not k.startswith('WEAVE_')}
                try:
                    r = subprocess.run(cmd, capture_output=True, cwd=tmp, env=env,
                                       stdin=subprocess.DEVNULL, timeout=rv.get('timeout', 300))
                except subprocess.TimeoutExpired:
                    say(f'merge: first pass: {label}: {rv["name"]} timed out')
                    continue
                res = rv.get('result', '{merged}')
                data = r.stdout if res == 'stdout' else Path(res.format(**ph)).read_bytes() \
                    if Path(res.format(**ph)).exists() else b''
                if data:
                    (pre_dir / f'{c.st["index"] + 1}-{phase}-{label.replace("/", "__")}.{rv["name"]}.out'
                     ).write_bytes(data)
                why = accept(c, kind, label, data, versions) if data else f'no output (exit {r.returncode})'
                secs = round(now() - t0, 2)
            cm.setdefault('gate', []).append({'file': label, 'phase': phase, 'resolver': rv['name'],
                                              'result': why or 'accepted', 'seconds': secs})
            if why:
                say(f'merge: first pass: {label}: {rv["name"]} rejected ({why}; {secs}s)')
                continue
            tmpf = path.with_name(f'.merge-resolve-{path.name}')
            tmpf.write_bytes(data)
            os.chmod(tmpf, path.stat().st_mode & 0o7777)
            os.replace(tmpf, path)
            solved_by = rv['name']
            cm.setdefault('auto_resolved', []).append(
                {'file': label, 'where': kind, 'phase': phase, 'resolver': rv['name'], 'blocks': len(blocks),
                 'sha256': hashlib.sha256(data).hexdigest(),
                 'seconds': secs, 'presolve': str(pre_dir / f'{c.st["index"] + 1}-{phase}-{label.replace("/", "__")}')})
            break
        if solved_by:
            if kind == 'repo':
                r = subprocess.run(['git', '-C', str(c.repo), 'add', '--pathspec-from-file=-'], input=label + '\n',
                                   capture_output=True, text=True, env=child_env())
                if r.returncode:
                    raise Stop(ERROR, f'git add {label} failed: {r.stderr.strip()}')
            say(f'merge: first pass: {label}: {len(blocks)} block(s), solved by {solved_by}: {len(blocks)}, left: 0')
        else:
            path.write_bytes(original)
            say(f'merge: first pass: {label}: {len(blocks)} block(s), solved: 0, left: {len(blocks)}')
            left.append((label, kind, path))
    return left


# ---- audit: a permanent record of what the replay changed --------------------------------
def blob_at(c, spec):
    """Bytes of <rev>:<path> (or :<stage>:<path>) via cat-file --batch on stdin, so no file name is ever
    on a command line; None when absent."""
    r = subprocess.run(['git', '-C', str(c.repo), 'cat-file', '--batch'], input=spec.encode() + b'\n',
                       capture_output=True, env=child_env())
    head, _, rest = r.stdout.partition(b'\n')
    parts = head.split()
    if r.returncode or len(parts) != 3 or parts[1] != b'blob':
        return None
    return rest[:int(parts[2])]


def gitb(c, *args, inp=None):
    """git in the repo, bytes in and out; '' on failure."""
    r = subprocess.run(['git', '-C', str(c.repo)] + list(args), input=inp, capture_output=True, env=child_env(),
                       **({} if inp is not None else {'stdin': subprocess.DEVNULL}))
    return r.stdout if r.returncode == 0 else b''


def patch_id(c, patch):
    out = gitb(c, 'patch-id', '--stable', inp=patch).split()
    return out[0].decode() if out else ''


def file_patches(c, sha):
    """{path: diff section bytes} of a single-parent commit (no rename detection)."""
    text = gitb(c, 'diff', '--no-renames', '--no-ext-diff', '--no-textconv', '-p', f'{sha}^', sha)
    out = {}
    for sec in re.split(rb'(?m)^(?=diff --git )', text):
        if not sec.startswith(b'diff --git '):
            continue
        m = re.search(rb'(?m)^\+\+\+ b/(.*)$', sec) or re.search(rb'(?m)^--- a/(.*)$', sec)
        name = (m.group(1) if m else sec.split(b'\n', 1)[0].rsplit(b' b/', 1)[-1]).decode('utf-8', 'replace')
        out[name] = sec
    return out


def strip_index(sec):
    return '\n'.join(l for l in sec.decode('utf-8', 'replace').splitlines() if not l.startswith('index '))


def resolution(cm, label, phase, final_sha):
    """How a conflicted file got its final bytes: resolver, agent choices, hand edit."""
    auto = [x for x in cm.get('auto_resolved', []) if x['file'] == label and x['phase'] == phase]
    ch = [x for x in cm.get('choices', []) if x['file'] == label and x['phase'] == phase]
    if auto and not ch:
        by = f'resolver {auto[-1]["resolver"]}'
        return by if auto[-1].get('sha256') in (None, final_sha) else by + ', then a hand edit'
    if ch:
        by = 'agent choice ' + ' | '.join(x['choices'] for x in ch)
        return by if ch[-1]['left'] == 0 and ch[-1]['sha256'] == final_sha else by + ', then a hand edit'
    return 'hand edit (no choice recorded)'


def audit_commit(c, cm):
    orig, new = cm['sha'], c.out('rev-parse', 'HEAD')
    po, pn = file_patches(c, orig), file_patches(c, new)
    a = {'patch_id_orig': patch_id(c, b''.join(po.values())), 'patch_id_new': patch_id(c, b''.join(pn.values()))}
    a['identical'] = bool(a['patch_id_orig']) and a['patch_id_orig'] == a['patch_id_new']
    a['changed'], a['file_diffs'] = [], {}
    if not a['identical']:
        conflicted = set(cm.get('conflicted', []))
        for f in sorted(set(po) | set(pn)):
            if f in po and f in pn and patch_id(c, po[f]) == patch_id(c, pn[f]):
                continue
            if f in conflicted:
                by = resolution(cm, f, 'pick', hashlib.sha256(blob_at(c, f'HEAD:{f}') or b'').hexdigest())
            else:
                by = 'git three-way merge, no conflict'
            a['changed'].append({'file': f, 'by': by})
            a['file_diffs'][f] = {'builder': strip_index(po.get(f, b'')), 'replayed': strip_index(pn.get(f, b''))}
    a['handover'] = []
    for diff, t in cm['diffs']:
        status = (cm.get('diff_status') or {}).get(t, 'clean')
        h = {'diff': Path(diff).name, 'target': t}
        if status == 'clean':
            h.update(identical=True, by='applied clean, zero fuzz')
        else:
            final = sha256(c.tests / t) if (c.tests / t).is_file() else ''
            by = (resolution(cm, t, 'diffs', final) if t in cm.get('diff_conflicted', [])
                  else 'patch --merge, no conflict block')
            pre = cm.get('prediff', {}).get(t)
            old = Path(pre).read_text(errors='replace').splitlines(True) if pre and Path(pre).is_file() else []
            cur = (c.tests / t).read_text(errors='replace').splitlines(True) if final else []
            h.update(identical=False, by='merged: ' + by, builder=Path(diff).read_text(errors='replace'),
                     replayed=''.join(difflib.unified_diff(old, cur, t, t)))
        a['handover'].append(h)
    return a


def tool_versions(c):
    v = {'merge.py': sha256(Path(__file__).resolve())}
    for k, exe in (('weave', c.a.weave or str(HOME / 'bin' / 'weave-driver')),
                   ('mergiraf', c.a.mergiraf or str(HOME / 'bin' / 'mergiraf'))):
        try:
            r = subprocess.run([exe, '--version'], capture_output=True, text=True, timeout=30,
                               stdin=subprocess.DEVNULL, env=child_env())
            v[k] = (r.stdout.strip() or r.stderr.strip())[:80]
        except (OSError, subprocess.TimeoutExpired):
            v[k] = 'missing'
    try:
        v['resolvers'] = [x['name'] for x in load_resolvers(c)]
    except Stop:
        v['resolvers'] = 'bad config'
    return v


def write_history(c, status):
    """state/<project>/history/<run-id>.json: kept forever; --abort never removes it."""
    st = c.st
    if not st:
        return
    hdir = c.state_dir / 'history'
    hdir.mkdir(parents=True, exist_ok=True)
    head = c.git('rev-parse', 'HEAD', check=False).stdout.strip()
    rec = {'project': c.project, 'run_id': st['run_id'], 'status': status, 'repo': st['repo'],
           'branch': st['branch'], 'start_sha': st['start_sha'], 'head': head, 'pushed': bool(st.get('pushed')),
           'started': iso(st['started']), 'updated': iso(now()), 'versions': st.get('versions', {}),
           'stopped': st.get('stopped'), 'push_policy': st.get('push_policy'),
           'pushed_sha': st.get('pushed_sha'), 'push_time': iso(st['push_time']) if st.get('pushed') else None,
           'ci': (('pending' if c.github else 'none') if st.get('pushed') else None), 'commits': []}
    for i, cm in enumerate(st['commits']):
        rec['commits'].append({
            'n': i + 1, 'original': cm['sha'], 'new': cm.get('new_sha'), 'subject': cm.get('subject'),
            'handover': cm.get('handover'), 'done': 'audit' in cm, 'audit': cm.get('audit'),
            'conflicted': cm.get('conflicted', []), 'diff_conflicted': cm.get('diff_conflicted', []),
            'auto_resolved': cm.get('auto_resolved', []), 'gate': cm.get('gate', []),
            'choices': cm.get('choices', []), 'names': cm.get('names'), 'checks_summary': cm.get('summary', [])})
    tmp = hdir / f'.{st["run_id"]}.tmp'
    tmp.write_text(json.dumps(rec, indent=1) + '\n')
    os.replace(tmp, hdir / f'{st["run_id"]}.json')


def cmd_audit(c, a):
    hdir = c.state_dir / 'history'
    recs = sorted((json.loads(p.read_text()) for p in hdir.glob('*.json')), key=lambda r: (r['started'], len(r['run_id']), r['run_id']),
                  reverse=True) if hdir.is_dir() else []
    if not recs:
        say(f'merge: audit: no audit record for project {c.project} ({hdir} is empty; runs made before the '
            'audit feature or by hand have none)')
        return REFUSED
    if a.file:
        want = a.file.rstrip('/')
        hit = False
        for r in recs:
            for cm in r['commits']:
                au = cm.get('audit') or {}
                rows = [x for x in au.get('changed', []) if x['file'] == want or x['file'].endswith('/' + want)]
                rows += [{'file': h['target'], 'by': h['by']} for h in au.get('handover', [])
                         if not h['identical'] and (h['target'] == want or Path(h['target']).name == want)]
                for x in rows:
                    hit = True
                    say(f'run {r["run_id"]} [{cm["n"]}] {cm["original"][:12]} -> {(cm["new"] or "-")[:12]}: '
                        f'{x["file"]} CHANGED IN REPLAY ({x["by"]})')
        if not hit:
            say(f'merge: audit: no run in {len(recs)} record(s) changed {want} in replay')
        return OK
    sel, note = recs[:max(1, a.last or 1)], ''
    if a.run:
        sel = [r for r in recs if r['run_id'] == a.run]
    elif a.commit:
        full = c.git('rev-parse', '--verify', '-q', a.commit + '^{commit}', check=False).stdout.strip() or a.commit
        sel = [r for r in recs if any(full in (cm['original'], cm.get('new') or '') or
                                      (len(a.commit) >= 7 and (cm['original'].startswith(a.commit) or
                                                               (cm.get('new') or '').startswith(a.commit)))
                                      for cm in r['commits'])]
        if not sel:
            for r in recs:                         # a later commit: the newest run whose commits it contains
                news = [cm['new'] for cm in r['commits'] if cm.get('new')]
                if news and c.git('merge-base', '--is-ancestor', news[-1], full, check=False).returncode == 0:
                    sel, note = [r], f'{a.commit} is not a replayed commit; newest run it contains:'
                    break
    if not sel:
        say(f'merge: audit: no audit record for {a.run or a.commit} (runs made before the audit feature or by '
            'hand have none)')
        return REFUSED
    if note:
        say(note)
    for r in sel:
        v = r.get('versions', {})
        say(f'run {r["run_id"]} {r["status"]}, {r["branch"]} {r["start_sha"][:12]} -> {r["head"][:12]}, pushed '
            f'{r["pushed"]}; merge.py {str(v.get("merge.py"))[:12]}, {v.get("weave")}, {v.get("mergiraf")}, '
            f'resolvers {v.get("resolvers")}')
        if r.get('stopped'):
            say(f'  stopped: exit {r["stopped"]["code"]}: {r["stopped"]["message"].splitlines()[0][:160]}')
        if r.get('pushed_sha') or r.get('push_policy'):
            pp = r.get('push_policy') or {}
            say(f'  push {str(r.get("pushed_sha") or "-")[:12]} at {r.get("push_time") or "-"}, policy '
                f'{pp.get("policy", "-")} ({pp.get("reason", "-")}); ci {r.get("ci")}'
                + (f'; failed jobs: {", ".join(r["ci_failed_jobs"])}' if r.get('ci_failed_jobs') else '')
                + (f'; superseded by {r["ci_superseded_by"][:12]}' if r.get('ci_superseded_by') else ''))
        for cm in r['commits']:
            au = cm.get('audit')
            head = f'  [{cm["n"]}] {cm["original"][:12]} -> {(cm["new"] or "-")[:12]} {cm.get("subject") or ""}'
            if not au:
                say(head + ': not finished in this run')
                for x in (cm.get('names') or {}).get('new', []):
                    say(f'      names: NEW DUPLICATE {x}')
                continue
            ch = au['changed']
            say(head + ': ' + ('identical' if au['identical'] else 'CHANGED IN REPLAY: ' + (
                '; '.join(f'{x["file"]} ({x["by"]})' for x in ch) or 'patch-id differs, no file named')))
            for h in au.get('handover', []):
                say(f'      hand-over {h["diff"]} -> {h["target"]}: ' + h['by'])
            for g in cm.get('gate', []):
                say(f'      gate: {g["file"]} {g["resolver"]}: {g["result"]}')
            for n in (cm.get('names') or {}).get('notes', []):
                say(f'      names note: {n}')
            if cm.get('checks_summary'):
                say('      checks: ' + ' | '.join(cm['checks_summary']))
            if a.diff:
                for f, d in au.get('file_diffs', {}).items():
                    say(f'      --- diff of the diffs, {f} (builder -> replayed):')
                    for l in difflib.unified_diff(d['builder'].splitlines(), d['replayed'].splitlines(),
                                                  'builder', 'replayed', lineterm='', n=1):
                        say('      ' + l)
                for h in au.get('handover', []):
                    if not h['identical']:
                        say(f'      --- hand-over {h["target"]} (builder diff -> replayed change):')
                        for l in difflib.unified_diff(h.get('builder', '').splitlines(),
                                                      h.get('replayed', '').splitlines(), 'builder', 'replayed',
                                                      lineterm='', n=1):
                            say('      ' + l)
    return OK


# ---- GitHub --------------------------------------------------------------------------
def gh_api(c, path):
    prefix = c.github.get('gh') or ['gh']
    prefix = prefix.split() if isinstance(prefix, str) else prefix
    cmd = [str(x).format(repo=c.github['repo']) for x in prefix] + ['api', path]
    last = ''
    for attempt in range(3):
        r = subprocess.run(cmd, capture_output=True, text=True, env=child_env(),
                           stdin=subprocess.DEVNULL, timeout=120)
        if r.returncode == 0:
            return json.loads(r.stdout)
        last = scrub(r.stderr.strip())[-400:]
        time.sleep(3 * (attempt + 1))
    raise Stop(ERROR, f'gh api {path} failed: {last}')


def active_runs(c):
    data = gh_api(c, f'repos/{c.github["repo"]}/actions/runs?branch={c.branch}&per_page=100')
    return [r for r in data.get('workflow_runs', []) if r.get('status') != 'completed']


def watch_settings(c):
    """(grace s, timeout s, poll s): options first, then the config's watch block."""
    w = c.watch_cfg
    grace = c.a.grace if c.a.grace is not None else int(w.get('min_wait_s', 180))
    tmin = c.a.timeout if c.a.timeout is not None else float(w.get('timeout_min', 45))
    poll = c.a.poll if c.a.poll is not None else int(w.get('poll_s', 15))
    return grace, int(tmin * 60), poll


def history_records(c):
    hdir = c.state_dir / 'history'
    out = []
    for p in (sorted(hdir.glob('*.json')) if hdir.is_dir() else []):
        try:
            out.append((p, json.loads(p.read_text())))
        except ValueError:
            pass
    return out


def record_for(c, sha):
    """(path, record) of the newest run that pushed `sha`, else (None, None)."""
    hits = [(p, r) for p, r in history_records(c)
            if r.get('pushed') and (r.get('pushed_sha') or r.get('head')) == sha]
    hits.sort(key=lambda x: (x[1].get('started') or '', x[1].get('run_id') or ''))
    return hits[-1] if hits else (None, None)


def update_record(path, fields):
    """Read-modify-write of one history record (atomic replace; the run that wrote it has ended)."""
    rec = json.loads(path.read_text())
    rec.update(fields)
    tmp = path.with_name(f'.{path.stem}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(rec, indent=1) + '\n')
    os.replace(tmp, path)


def newer_run(c, run):
    """Head SHA of the first later push run of the same workflow on the branch on another head SHA (the push
    that superseded `run`), else ''."""
    data = gh_api(c, f'repos/{c.github["repo"]}/actions/runs?branch={c.branch}&event=push&per_page=100')
    t = parse_iso(run['created_at'])
    later = sorted((r for r in data.get('workflow_runs', [])
                    if r.get('workflow_id') == run.get('workflow_id') and r.get('event') == 'push'
                    and r.get('head_sha') != run['head_sha'] and r.get('head_branch', c.branch) == c.branch
                    and parse_iso(r['created_at']) > t), key=lambda r: r['created_at'])
    for r in later:
        known = c.git('cat-file', '-e', r['head_sha'] + '^{commit}', check=False).returncode == 0
        if not known or c.git('merge-base', '--is-ancestor', run['head_sha'], r['head_sha'],
                              check=False).returncode == 0:
            return r['head_sha']                 # a later head of the branch (unknown locally: trusted)
    return ''


def watch(c, sha, since, no_run_ok=False):
    """Wait for every push run on `sha` (branch c.branch) created at/after `since`; one line per run.
    Returns {'ci': success|superseded|failed|timeout|no-run, 'code', 'runs', 'failed_jobs', 'superseded_by'}."""
    grace, timeout, poll = watch_settings(c)
    gh_repo = c.github['repo']
    t0 = now()
    grace_end = since + grace
    deadline = t0 + timeout
    runs, shown = {}, None
    res = {'ci': None, 'code': OK, 'runs': [], 'failed_jobs': [], 'superseded_by': ''}
    say(f'merge: watching push runs on {sha[:12]} ({c.branch}) created since {iso(since)} '
        f'(poll {poll}s, min wait {grace}s, timeout {timeout}s)')
    while True:
        data = gh_api(c, f'repos/{gh_repo}/actions/runs?head_sha={sha}&event=push&per_page=100')
        for r in data.get('workflow_runs', []):
            if (r.get('head_sha') == sha and r.get('event') == 'push' and r.get('head_branch', c.branch) == c.branch
                    and parse_iso(r['created_at']) >= since):
                runs[r['id']] = r
        done = sum(1 for r in runs.values() if r['status'] == 'completed')
        line = f'{len(runs)} runs, {done} completed'
        if line != shown:
            say(f'merge: watch: {line} ({int(now() - t0)}s)')
            shown = line
        t = now()
        if t >= grace_end and runs and done == len(runs):
            break
        if t >= grace_end and not runs and no_run_ok:
            say('merge: watch: no run started for this push (accepted: watch.no_run_ok)')
            res['ci'] = 'no-run'
            return res
        if t >= deadline:
            names = ', '.join(f'{r["name"]} {r["id"]} {r["status"]}' for r in runs.values())
            res.update(ci='timeout', code=TIMEOUT, runs=[{'name': r['name'], 'id': r['id'], 'conclusion': None}
                                                         for r in runs.values()])
            say(f'merge: watch timed out after {timeout}s; ' + (f'runs: {names}' if runs else 'no run found'))
            return res
        time.sleep(max(0.5, min(poll, deadline - t)))
    sup = []
    for rid, r in sorted(runs.items()):
        jobs = gh_api(c, f'repos/{gh_repo}/actions/runs/{rid}/jobs?per_page=100').get('jobs', [])
        passed = sum(1 for j in jobs if j.get('conclusion') == 'success')
        bad = [j['name'] for j in jobs if j.get('conclusion') not in ('success', 'skipped', 'neutral')]
        start = parse_iso(r.get('run_started_at') or r['created_at'])
        rec = {'name': r['name'], 'id': rid, 'conclusion': r.get('conclusion'),
               'duration_s': int(parse_iso(r['updated_at']) - start), 'jobs_passed': passed,
               'jobs_total': len(jobs), 'failed_jobs': bad, 'url': r.get('html_url')}
        if rec['conclusion'] == 'cancelled':
            rec['superseded_by'] = newer_run(c, r)
        tail = ''
        if rec.get('superseded_by'):
            sup.append(rec['superseded_by'])
            tail = f'  superseded by {rec["superseded_by"][:12]}'
        elif rec['conclusion'] != 'success':
            res['failed_jobs'] += [f'{rec["name"]}: {j}' for j in bad] or [f'{rec["name"]}: ({rec["conclusion"]})']
            tail = f'  failed: {", ".join(bad) or rec["conclusion"]}'
        res['runs'].append(rec)
        say(f'  {rec["name"]}  id {rid}  {rec["conclusion"]}  {rec["duration_s"]}s  jobs {passed}/{len(jobs)}' + tail)
    if res['failed_jobs']:
        res.update(ci='failed', code=RUNFAIL)
    elif sup:
        last = sup[-1]
        res.update(ci='superseded', superseded_by=last)
        say(f'merge: watch: superseded runs are not failures; the verdict for this code comes from: '
            f'merge.py --project {c.project} watch {last}')
    else:
        res['ci'] = 'success'
    return res


def cmd_watch(c, rev):
    """Lock-free: watch the CI runs of a pushed SHA, update the history record of the run that pushed it."""
    if not c.github:
        say('merge: watch: no CI configured')
        return OK
    c.fill_defaults()
    r = c.git('rev-parse', '--verify', '-q', rev + '^{commit}', check=False)
    sha = r.stdout.strip() if r.returncode == 0 else rev
    if not re.fullmatch(r'[0-9a-f]{40}', sha):
        raise Stop(REFUSED, f'{rev}: give a full SHA or one known to {c.repo}')
    path, rec = record_for(c, sha)
    if rec and rec.get('branch'):
        c.branch = rec['branch']
    if c.a.since:
        since = parse_iso(c.a.since)
    elif rec and rec.get('push_time'):
        since = parse_iso(rec['push_time']) - 10
    elif r.returncode == 0:
        since = int(c.out('log', '-1', '--format=%ct', sha)) - 60
    else:
        raise Stop(REFUSED, f'{sha[:12]} is unknown to {c.repo} and no run record pushed it: give --since')
    nro = c.watch_cfg.get('no_run_ok', 'light')
    light = bool(rec and (rec.get('push_policy') or {}).get('light'))
    ok = light if nro == 'light' else nro is True
    say(f'merge: watch: record {rec["run_id"]} (push policy {(rec.get("push_policy") or {}).get("policy")}, '
        f'light {light})' if rec else 'merge: watch: no run record pushed this SHA; nothing to update')
    res = watch(c, sha, since, ok)
    if path:
        update_record(path, {'ci': res['ci'], 'ci_runs': [{k: x.get(k) for k in ('name', 'id', 'conclusion',
                                                                                    'failed_jobs', 'superseded_by')}
                                                           for x in res['runs']],
                             'ci_failed_jobs': res['failed_jobs'], 'ci_superseded_by': res['superseded_by'] or None,
                             'ci_checked': iso(now())})
    say(f'WATCH {sha[:12]}: {res["ci"]}'
        + (f'; failed: {"; ".join(res["failed_jobs"])}' if res['failed_jobs'] else '')
        + (f'; verdict from watch {res["superseded_by"][:12]}' if res['superseded_by'] else '')
        + (f'; record {rec["run_id"]} updated' if rec else ''))
    return res['code']


def light_path(c, f):
    """A glob without "/" matches the file name at any depth; with "/" the whole path."""
    return any(fnmatch.fnmatchcase(f if '/' in g else Path(f).name, g) for g in c.light_paths)


def decide_policy(c):
    """WAIT or INTERRUPT for this push; prints one line, stores it in the state (and so the history)."""
    st = c.st
    files = [f for f in c.out('diff', '--name-only', f'{st["start_sha"]}..HEAD').splitlines() if f]
    heavy = [f for f in files if not light_path(c, f)]
    light = not heavy
    auto = ('interrupt', f'all {len(files)} changed file(s) are light paths: ' + ', '.join(files[:3])
            + (' ...' if len(files) > 3 else '')) if light else \
        ('wait', f'{heavy[0]} is not a light path' + (f'; {len(heavy) - 1} more' if len(heavy) > 1 else ''))
    opt = c.a.push_policy or 'auto'
    for v, where in ((opt, '--push-policy'), (c.push_policy, 'config push_policy')):
        if v not in POLICIES:
            raise Stop(REFUSED, f'{where} {v!r}: one of {", ".join(POLICIES)}')
    if opt != 'auto':
        policy, reason = opt, f'--push-policy {opt}; auto: {auto[0]}'
    elif c.push_policy != 'auto':
        policy, reason = c.push_policy, f'config push_policy; auto: {auto[0]}'
    else:
        policy, reason = auto
    st['push_policy'] = {'policy': policy, 'reason': reason, 'light': light, 'files': len(files)}
    say(f'push policy: {policy} ({reason})')
    return policy


def wait_for_idle(c):
    """WAIT: poll until no run on the branch is queued or in progress; Stop(REMOTE) at the timeout."""
    _, timeout, poll = watch_settings(c)
    t0 = now()
    deadline = t0 + timeout
    started = False
    while True:
        busy = active_runs(c)
        if not busy:
            break
        desc = ', '.join(f'{r["name"]} {r["id"]} {r["status"]} on {str(r.get("head_sha"))[:12]}' for r in busy)
        if not started:
            say(f'merge: wait: {len(busy)} CI run(s) queued or in progress on {c.branch} ({desc}); push when '
                f'none is (poll {poll}s, timeout {timeout}s)')
            started = True
        if now() >= deadline:
            raise Stop(REMOTE, f'CI runs still queued or in progress on {c.branch} after {timeout}s: {desc}; '
                               'nothing pushed. merge.py --continue waits again')
        time.sleep(max(0.5, min(poll, deadline - now())))
    if started:
        say(f'merge: wait over after {int(now() - t0)}s: no CI run queued or in progress on {c.branch}')


def step_push(c):
    st = c.st
    head = c.out('rev-parse', 'HEAD')
    remote = c.remote_head()
    if st.get('push_started') and not st.get('pushed') and remote == head:
        st['pushed'], st['pushed_sha'] = True, head
        say('merge: the interrupted push had landed')
        return
    moved = (f'remote {c.branch} is {{}}, not the starting {st["start_sha"][:12]}; nothing pushed. '
             f'--abort and replay on the new {c.branch}')
    if remote != st['start_sha']:
        raise Stop(REMOTE, moved.format(remote[:12] or '(missing)'))
    policy = decide_policy(c)
    c.save()
    if c.github and policy == 'wait':
        wait_for_idle(c)
        remote = c.remote_head()
        if remote != st['start_sha']:
            raise Stop(REMOTE, moved.format(remote[:12] or '(missing)'))
    revs = c.out('rev-list', '--parents', f'{st["start_sha"]}..HEAD').splitlines()
    if len(revs) != len(st['commits']) or any(len(l.split()) != 2 for l in revs):
        raise Stop(VERIFY, f'{st["start_sha"][:12]}..HEAD is not {len(st["commits"])} single-parent commits')
    say(f'merge: git log --oneline {st["start_sha"][:12]}..HEAD')
    for l in c.out('log', '--oneline', f'{st["start_sha"]}..HEAD').splitlines():
        say('  ' + l)
    st['push_time'] = now()
    st['push_started'] = True
    c.save()
    r = c.git('push', c.remote, f'{c.branch}:refs/heads/{c.branch}', check=False, remote=True)
    say(scrub((r.stdout + r.stderr).strip()))
    if r.returncode:
        raise Stop(PUSH, f'git push was rejected (exit {r.returncode}); nothing forced. '
                         'see the message above; merge.py --continue retries after the remote check')
    if c.remote_head() != head:
        raise Stop(PUSH, 'push returned 0 but the remote branch is not the new HEAD')
    st['pushed'], st['pushed_sha'] = True, head


# ---- driver --------------------------------------------------------------------------
def timed(cm_or_st, key, fn, *args):
    t = now()
    try:
        return fn(*args)
    finally:
        tm = cm_or_st.setdefault('seconds', {})
        tm[key] = round(tm.get(key, 0) + now() - t, 1)


def drive(c, resume):
    st = c.st
    steps = [('pick', step_pick), ('diffs', step_diffs), ('names', step_names), ('checks', step_checks),
             ('verify', step_verify)]
    order = [s for s, _ in steps]
    while st['index'] < len(st['commits']):
        cm = st['commits'][st['index']]
        for name, fn in steps[order.index(st['step']):]:
            st['step'] = name
            c.save()
            say(f'merge: [{st["index"] + 1}/{len(st["commits"])}] {cm["sha"][:12]} {name}')
            timed(cm, name, fn, c, cm, resume)
            resume = False
            st.pop('stopped', None)
        st['index'] += 1
        st['step'] = 'pick'
        c.save()
    if c.a.no_push:
        say('merge: --no-push: stopping before the push')
        st['step'] = 'done'
    else:
        if not st.get('pushed'):
            st['step'] = 'push'
            c.save()
            timed(st, 'push', step_push, c)
            st.pop('stopped', None)
            c.save()
        st['step'] = 'done'                  # the run ends at the push; `merge.py watch <head>` follows
    finish(c)


def finish(c):
    st = c.st
    mirrors_sha = {p: sha256(c.tests / p) for p, _ in c.mirrors}
    last = st['commits'][-1].get('summary', []) if st['commits'] else []
    result = {
        'project': c.project, 'repo': str(c.repo), 'branch': c.branch,
        'start_sha': st['start_sha'], 'head': c.out('rev-parse', 'HEAD'),
        'pushed': bool(st.get('pushed')),
        'commits': [{'original': cm['sha'], 'new': cm.get('new_sha'), 'subject': cm.get('subject'),
                     'handover': cm.get('handover'), 'diffs': [Path(d).name for d, _ in cm['diffs']],
                     'diffs_by_hand': cm.get('diffs_by_hand', False), 'seconds': cm.get('seconds', {}),
                     'auto_resolved': cm.get('auto_resolved', [])}
                    for cm in st['commits']],
        'checks_summary': last, 'mirrors_sha256': mirrors_sha, 'push_policy': st.get('push_policy'),
        'pushed_sha': st.get('pushed_sha'), 'push_time': iso(st['push_time']) if st.get('pushed') else None,
        'ci': ('pending' if c.github else 'none') if st.get('pushed') else None,
        'seconds': {'push': st.get('seconds', {}).get('push'), 'total_wall': round(now() - st['started'], 1)},
        'backup_dir': st['backup_dir'], 'log_dir': st['log_dir'],
    }
    write_history(c, 'done')
    rf = c.state_dir / f'merge-result-{st["run_id"]}.json'
    rf.write_text(json.dumps(result, indent=1) + '\n')
    say('== merge done ==')
    for cm in result['commits']:
        s = cm['seconds']
        say(f'  {cm["new"][:12]} {cm["subject"]}  (from {cm["original"][:12]}; pick {s.get("pick")}s, '
            f'diffs {s.get("diffs")}s, checks {s.get("checks")}s)')
        for x in cm['auto_resolved']:
            say(f'    auto-resolved {x["file"]} ({x["phase"]}) by {x["resolver"]}: {x["blocks"]} block(s)')
    for l in last:
        say('  ' + l)
    for p, h in mirrors_sha.items():
        say(f'  sha256 {p} {h}')
    say(f'  push {result["seconds"]["push"] or "-"}s, total {result["seconds"]["total_wall"]}s'
        + ('' if result['pushed'] else '  (not pushed)'))
    say(f'  result {rf}')
    c.state_file.unlink(missing_ok=True)
    if result['pushed']:
        say(f'PUSHED {st["start_sha"][:12]}..{result["head"][:12]}; watch: merge.py --project {c.project} watch '
            f'{result["head"]}' + ('' if c.github else ' (no CI configured)'))


def preflight(c, specs):
    if c.state_file.exists():
        raise Stop(REFUSED, f'a stopped run exists ({c.state_file}): use --status, --continue or --abort')
    if not (c.repo / '.git').exists():
        raise Stop(REFUSED, f'{c.repo} is not a git checkout')
    if shutil.which('patch') is None and c.tests:
        raise Stop(REFUSED, 'GNU patch is not installed')
    c.fill_defaults()
    branch = c.git('symbolic-ref', '--short', '-q', 'HEAD', check=False).stdout.strip()
    if branch != c.branch:
        raise Stop(REFUSED, f'{c.repo} is on {branch or "a detached HEAD"}, not {c.branch}')
    for name in ('CHERRY_PICK_HEAD', 'MERGE_HEAD', 'REVERT_HEAD', 'rebase-merge', 'rebase-apply'):
        if c.git_path(name).exists():
            raise Stop(REFUSED, f'{name} exists: a cherry-pick, merge, revert or rebase is in progress')
    status = c.out('status', '--short', '--untracked-files=all')
    if status:
        raise Stop(REFUSED, 'the repo is not clean:\n' + status)
    if c.pycache():
        raise Stop(REFUSED, f'__pycache__ in the repo: {c.pycache()}')
    head = c.out('rev-parse', 'HEAD')
    remote = c.remote_head()
    if remote != head:
        raise Stop(REFUSED, f'HEAD {head[:12]} is not remote {c.branch} {remote[:12] or "(missing)"}')
    if c.tests:
        if not c.tests.is_dir():
            raise Stop(REFUSED, f'hand-over dir {c.tests} does not exist')
        for rel in c.shared():
            if not (c.tests / rel).is_file():
                raise Stop(REFUSED, f'shared file {rel} is missing from {c.tests}')
        eq, x, y = c.suites_equal()
        if not eq:
            raise Stop(REFUSED, f'mirror files differ ({x[:60]} vs {y[:60]})')
    commits, seen = [], set()
    for spec in specs:
        rev, _, folder = spec.partition('=')
        r = c.git('rev-parse', '--verify', '-q', rev + '^{commit}', check=False)
        if r.returncode:
            raise Stop(REFUSED, f'{rev}: no such commit in {c.repo}')
        sha = r.stdout.strip()
        if sha in seen:
            raise Stop(REFUSED, f'{rev} is named twice')
        seen.add(sha)
        orig = c.ident(sha)
        if len(orig['parents']) != 1:
            raise Stop(REFUSED, f'{rev} has {len(orig["parents"])} parents; only single-parent commits are replayed')
        if c.git('merge-base', '--is-ancestor', sha, 'HEAD', check=False).returncode == 0:
            raise Stop(REFUSED, f'{rev} is already in {c.branch}')
        bad = identity_errors(c, orig)
        if bad:
            raise Stop(REFUSED, f'{rev}: ' + '; '.join(bad))
        if folder and not c.tests:
            raise Stop(REFUSED, f'{rev}={folder}: this project takes no hand-over folders (config "handover" is null)')
        diffs = read_handover(c, folder) if folder else []
        commits.append({'sha': sha, 'handover': str(Path(folder).resolve()) if folder else None,
                        'diffs': diffs, 'commit_env': {'GIT_COMMITTER_NAME': orig['committer'][0],
                                                       'GIT_COMMITTER_EMAIL': orig['committer'][1]}})
    if not commits:
        raise Stop(REFUSED, 'no commits named')
    return head, commits


def backup(c, stamp):
    """Copies of every shared file in state/<project>/backups/<stamp>/ with a sha256 manifest."""
    bdir = c.state_dir / 'backups' / stamp
    bdir.mkdir(parents=True)
    manifest = {}
    for i, rel in enumerate(c.shared() if c.tests else []):
        src = c.tests / rel
        stored = f'{i:02d}.bak'                       # neutral names: no test_*.py file is ever created
        if src.exists():
            shutil.copy2(src, bdir / stored)
            manifest[rel] = {'stored': stored, 'sha256': sha256(src)}
        else:
            manifest[rel] = None
    (bdir / 'manifest.json').write_text(json.dumps(manifest, indent=1) + '\n')
    return str(bdir)


def cmd_start(c, specs):
    st0 = now()
    head, commits = preflight(c, specs)
    stamp0 = stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
    n = 1
    while ((c.state_dir / 'logs' / stamp).exists() or (c.state_dir / 'history' / f'{stamp}.json').exists()
           or (c.state_dir / 'backups' / stamp).exists()):
        n += 1                                    # run ids are unique: a history record is never overwritten
        stamp = f'{stamp0}-{n}'
    log_dir = c.state_dir / 'logs' / stamp
    log_dir.mkdir(parents=True)
    global LOG
    LOG = log_dir / 'merge.log'
    c.st = {'version': 2, 'project': c.project, 'run_id': stamp, 'started': st0, 'repo': str(c.repo),
            'handover_dir': str(c.tests) if c.tests else None, 'branch': c.branch, 'remote': c.remote,
            'start_sha': head, 'commits': commits, 'index': 0, 'step': 'pick', 'log_dir': str(log_dir),
            'pid': os.getpid(),
            'options': {k: getattr(c.a, k) for k in ('no_push', 'no_github', 'checks_cmd', 'timeout', 'grace',
                                                     'poll', 'mergiraf', 'weave', 'push_policy')}}
    c.st['backup_dir'] = backup(c, stamp)
    c.st['versions'] = tool_versions(c)
    c.save()
    say(f'merge: project {c.project}: start {head[:12]} on {c.branch}, {len(commits)} commit(s); '
        f'backup {c.st["backup_dir"]}; state {c.state_file}')
    drive(c, resume=False)


def load_state(c):
    if not c.state_file.exists():
        raise Stop(REFUSED, f'no stopped run ({c.state_file} does not exist)')
    c.st = json.loads(c.state_file.read_text())
    global LOG
    LOG = Path(c.st['log_dir']) / 'merge.log'
    for k, v in c.st.get('options', {}).items():   # a resumed run keeps its options (--push-policy may change)
        setattr(c.a, k, (v or getattr(c.a, k)) if k in ('no_push', 'no_github') else
                (getattr(c.a, k) if getattr(c.a, k) is not None else v)
                if k in ('push_policy', 'timeout', 'grace', 'poll') else v)
    if c.a.no_github:
        c.github = None
    if c.a.checks_cmd:
        c.checks = dict(c.checks or {}, cmd=c.a.checks_cmd)
    c.branch, c.remote = c.st['branch'], c.st['remote']
    if str(c.repo) != c.st['repo']:
        raise Stop(REFUSED, f'state is for repo {c.st["repo"]}, the config now says {c.repo}')


def cmd_continue(c):
    load_state(c)
    left = conflict_files(c)
    if left:
        raise Stop(NOTFIXED, 'conflict markers remain in ' + ', '.join(f'{k}:{l}' for l, k, _ in left)
                   + '; run merge.py conflicts and merge.py resolve (or edit those blocks by hand)')
    say(f'merge: continue at commit {c.st["index"] + 1}/{len(c.st["commits"])}, step {c.st["step"]}'
        + (f' (stopped: {CODE_NAMES[c.st["stopped"]["code"]]})' if c.st.get('stopped') else ''))
    drive(c, resume=True)


def cmd_abort(c):
    load_state(c)
    st = c.st
    if st.get('pushed') or (st.get('push_started') and c.remote_head() != st['start_sha']):
        say('merge: the commits were pushed: nothing reset, shared files left as they are; state cleared')
        write_history(c, 'abort-after-push')
        c.state_file.unlink()
        return OK
    if c.picking():
        c.git('cherry-pick', '--abort')
        say('merge: git cherry-pick --abort')
    branch = c.git('symbolic-ref', '--short', '-q', 'HEAD', check=False).stdout.strip()
    anc = c.git('merge-base', '--is-ancestor', st['start_sha'], 'HEAD', check=False).returncode == 0
    if branch == st['branch'] and anc:
        c.git('reset', '--hard', st['start_sha'])
        say(f'merge: git reset --hard {st["start_sha"][:12]}')
    else:
        raise Stop(ERROR, f'not resetting: on {branch!r}, start is ancestor of HEAD: {anc}; fix by hand')
    bdir = Path(st['backup_dir'])
    manifest = json.loads((bdir / 'manifest.json').read_text())
    bad = []
    for rel, m in manifest.items():
        dst = c.tests / rel
        if m is None:
            if dst.exists():
                dst.unlink()
            continue
        if not dst.exists() or sha256(dst) != m['sha256']:
            shutil.copy2(bdir / m['stored'], dst)
            say(f'merge: restored {rel}')
        if sha256(dst) != m['sha256']:
            bad.append(rel)
    if bad:
        raise Stop(ERROR, f'restore failed for {bad}')
    write_history(c, 'aborted')
    c.state_file.unlink()
    say(f'merge: aborted; repo at {st["start_sha"][:12]}, shared files restored from {bdir}')
    return OK


def cmd_status(c):
    if c.lock_file.exists():
        say(f'lock: {c.lock_file} (pid {c.lock_file.read_text().strip()})')
    if not c.state_file.exists():
        say('no stopped run')
        return OK
    st = json.loads(c.state_file.read_text())
    say(f'run {st["run_id"]}: start {st["start_sha"][:12]}, commit {st["index"] + 1}/{len(st["commits"])}, '
        f'step {st["step"]}, pushed {bool(st.get("pushed"))}')
    if st.get('stopped'):
        say(f'stopped with exit {st["stopped"]["code"]} ({CODE_NAMES[st["stopped"]["code"]]}):')
        say(st['stopped']['message'])
    say(f'backup {st["backup_dir"]}; logs {st["log_dir"]}')
    return OK


def project_dir():
    return HOME / 'projects'


def find_project(a):
    """(name, config) from --project, else the config whose repo is this checkout's top level."""
    pdir = project_dir()
    if a.project:
        f = pdir / f'{a.project}.json'
        if not f.exists():
            raise Stop(REFUSED, f'no project config {f}; create it with: merge.py init --project '
                                f'{a.project} --repo <checkout>')
        return a.project, read_config(f)
    r = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, env=child_env())
    if r.returncode:
        raise Stop(REFUSED, f'{os.getcwd()} is not inside a git checkout; pass --project <name>')
    top = Path(r.stdout.strip()).resolve()
    hits = []
    for f in sorted(pdir.glob('*.json')):
        try:
            cfg = read_config(f)
        except Stop:
            continue
        if Path(cfg['repo']).resolve() == top:
            hits.append((f.stem, cfg))
    if len(hits) != 1:
        raise Stop(REFUSED, f'{"no" if not hits else "more than one"} project config in {pdir} has repo {top}'
                   + (f' ({", ".join(h[0] for h in hits)})' if hits else '; create one with merge.py init')
                   + '; or pass --project <name>')
    say(f'merge: project {hits[0][0]} (from the current directory)')
    return hits[0]


def read_config(f):
    try:
        cfg = json.loads(Path(f).read_text())
    except ValueError as e:
        raise Stop(REFUSED, f'{f}: not valid JSON ({e})')
    if not isinstance(cfg, dict) or not cfg.get('repo'):
        raise Stop(REFUSED, f'{f}: "repo" is required')
    return cfg


def cmd_init(a):
    if not a.project or not a.repo:
        raise Stop(REFUSED, 'usage: merge.py init --project <name> --repo <checkout>')
    if not re.fullmatch(r'[A-Za-z0-9._-]+', a.project):
        raise Stop(REFUSED, f'bad project name {a.project!r}')
    repo = Path(a.repo).resolve()
    g = lambda *x: subprocess.run(['git', '-C', str(repo)] + list(x), capture_output=True, text=True,
                                  env=child_env(), stdin=subprocess.DEVNULL).stdout.strip()
    if not g('rev-parse', '--git-dir'):
        raise Stop(REFUSED, f'{repo} is not a git checkout')
    top = Path(g('rev-parse', '--show-toplevel')).resolve()
    origin = g('remote', 'get-url', '--push', 'origin')
    m = re.search(r'github\.com[:/]([^/]+/[^/]+?)(?:\.git)?$', origin)
    cfg = {'repo': str(top), 'branch': g('symbolic-ref', '--short', '-q', 'HEAD') or None,
           'remote': origin or None, 'push_git_config': [],
           'github': {'repo': m.group(1), 'gh': ['gh']} if m else None,
           'checks': None, 'handover': None, 'treat_as': {},
           'watch': {'timeout_min': 45, 'min_wait_s': 180, 'poll_s': 15}, 'identity_check': None}
    f = project_dir() / f'{a.project}.json'
    if f.exists() and not a.force:
        raise Stop(REFUSED, f'{f} exists (use --force to overwrite)')
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(cfg, indent=1) + '\n')
    say(f'merge: wrote {f}')
    print(json.dumps(cfg, indent=1))
    return OK


# ---- PR mode core: the one commit K that would land for a pull request ----------------
SETTINGS_FILE = '.github/merge-tool.json'
SETTINGS_DEFAULTS = {'treat_as': {}, 'identity_check': None, 'committer': None, 'branch_prefix': 'agent/',
                     'main_branch': 'main', 'test_workflows': [],
                     'prune': {'candidate_hours': 24, 'branch_hours': 24, 'stale_pr_days': 7}}
SETTINGS_KEYS = set(SETTINGS_DEFAULTS) | {'resolvers', '$comment'}
PERSON_RE = re.compile(r'([^<>\n]*[^<>\s]) <([^<>\s]+)>')
BRANCH_RE = re.compile(r'(?!-)(?!.*\.\.)(?!.*//)[A-Za-z0-9._/-]+(?<![/.])(?<!\.lock)')
WORKFLOW_RE = re.compile(r'[A-Za-z0-9._-]+\.ya?ml')


def _workflow_entry_ok(x):
    """A test_workflows entry: "file.yml", or {"file": "file.yml", "paths": ["glob", ...]}."""
    if isinstance(x, str):
        return bool(WORKFLOW_RE.fullmatch(x))
    return (isinstance(x, dict) and 'file' in x and set(x) <= {'file', 'paths'} and isinstance(x['file'], str)
            and bool(WORKFLOW_RE.fullmatch(x['file'])) and ('paths' not in x or (
                isinstance(x['paths'], list) and x['paths'] and all(
                    isinstance(p, str) and p and not p.startswith('!') for p in x['paths']))))


def project_settings(data, where):
    """Settings from a project's .github/merge-tool.json (bytes; None = no file), defaults filled in.
    `resolvers` is kept only when the file has it (absent = the default chain, null or [] = no first pass);
    it holds names of built-in resolvers only, never a command."""
    raw = {}
    if data is not None:
        try:
            raw = json.loads(data.decode('utf-8') if isinstance(data, bytes) else data)
        except (ValueError, RecursionError) as e:
            raise Stop(REFUSED, f'{where}: not valid JSON ({e})')
        if not isinstance(raw, dict):
            raise Stop(REFUSED, f'{where}: must be a JSON object')
    bad = sorted(set(raw) - SETTINGS_KEYS)
    if bad:
        raise Stop(REFUSED, f'{where}: unknown key(s) {bad}; known: {sorted(SETTINGS_KEYS - {"$comment"})}')
    s = json.loads(json.dumps(SETTINGS_DEFAULTS))
    for k, v in raw.items():
        if k == '$comment':
            continue
        if k == 'prune' and isinstance(v, dict):
            v = dict(s['prune'], **v)
        s[k] = v
    errs = []
    rv = s.get('resolvers')
    if rv is not None:
        if not isinstance(rv, list):
            errs.append(f'resolvers must be a list of built-in resolver names {sorted(BUILTIN_RESOLVERS)}, or []')
        else:
            for x in rv:
                if isinstance(x, dict) and 'command' in x:
                    errs.append(f'resolvers: an entry with "command" is refused ({str(x.get("name"))[:40]!r}): '
                                f'the settings file names built-in resolvers only; command templates belong '
                                f'in the machine config of the local mode')
                elif not (isinstance(x, str) and x in BUILTIN_RESOLVERS):
                    errs.append(f'resolvers: {str(x)[:40]!r} is not a built-in resolver '
                                f'{sorted(BUILTIN_RESOLVERS)}')
            if len(set(map(str, rv))) != len(rv):
                errs.append('resolvers: a name is listed twice')
    if not (isinstance(s['treat_as'], dict) and all(isinstance(x, str) and x.startswith('.')
                                                    for x in s['treat_as'].values())):
        errs.append('treat_as must map file names to extensions such as ".py"')
    ic = s['identity_check']
    if ic is not None and not (isinstance(ic, dict) and set(ic) <= {'author', 'committer'} and all(
            isinstance(x, str) and PERSON_RE.fullmatch(x) for x in ic.values())):
        errs.append('identity_check must be null or {"author": "Name <email>", "committer": "Name <email>"}')
    if s['committer'] is not None and not (isinstance(s['committer'], str) and PERSON_RE.fullmatch(s['committer'])):
        errs.append('committer must be null or "Name <email>"')
    bp = s['branch_prefix']
    if not (isinstance(bp, str) and bp.endswith('/') and len(bp) > 1 and ' ' not in bp):
        errs.append('branch_prefix must be a name ending in "/", such as "agent/"')
    mb = s['main_branch']
    if not (isinstance(mb, str) and BRANCH_RE.fullmatch(mb)):
        errs.append('main_branch must be a branch name such as "main"')
    if not (isinstance(s['test_workflows'], list) and all(_workflow_entry_ok(x) for x in s['test_workflows'])):
        errs.append('test_workflows must be a list of workflow file names ("tests.yml") or '
                    '{"file": "tests.yml", "paths": ["glob", ...]}')
    pr = s['prune']
    if not (isinstance(pr, dict) and set(pr) <= set(SETTINGS_DEFAULTS['prune']) and all(
            isinstance(x, (int, float)) and not isinstance(x, bool) and x > 0 for x in pr.values())):
        errs.append(f'prune must be an object with positive numbers for {sorted(SETTINGS_DEFAULTS["prune"])}')
    if errs:
        raise Stop(REFUSED, f'{where}: ' + '; '.join(errs))
    return s


def path_glob(pattern):
    """A compiled regex for a path filter as GitHub writes them: ** any depth, * and ? within one name."""
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith('**/', i):
            out.append('(?:.*/)?')
            i += 3
        elif pattern.startswith('**', i):
            out.append('.*')
            i += 2
        elif pattern[i] == '*':
            out.append('[^/]*')
            i += 1
        elif pattern[i] == '?':
            out.append('[^/]')
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile(''.join(out))


def needed_workflows(s, files):
    """Workflow files of s['test_workflows'] that a change of `files` needs: entries without paths always,
    entries with paths when one of `files` matches one of them."""
    out = []
    for x in s['test_workflows']:
        name, paths = (x, None) if isinstance(x, str) else (x['file'], x.get('paths'))
        if paths is None or any(path_glob(p).fullmatch(f) for p in paths for f in files):
            out.append(name)
    return out


def commit_parts(c, rev):
    """(headers {name: value bytes}, raw message bytes) of a commit object, read with cat-file."""
    raw = gitb(c, 'cat-file', 'commit', rev)
    if not raw:
        raise Stop(ERROR, f'cannot read commit {rev}')
    head, _, msg = raw.partition(b'\n\n')
    hdr = {}
    for line in head.split(b'\n'):
        if line[:1] != b' ' and b' ' in line:
            k, _, v = line.partition(b' ')
            hdr.setdefault(k.decode(), v)
    return hdr, msg


def person_env(kind, value):
    """GIT_<KIND>_NAME/EMAIL/DATE from an `author`/`committer` header value (bytes)."""
    m = re.fullmatch(rb'(.*) <(.*)> (\d+) ([+-]\d{4})', value)
    if not m:
        raise Stop(ERROR, f'cannot parse {kind} {value[:80]!r}')
    k = kind.upper()
    return {f'GIT_{k}_NAME': m.group(1).decode('utf-8', 'replace'), f'GIT_{k}_EMAIL': m.group(2).decode(),
            f'GIT_{k}_DATE': f'@{m.group(3).decode()} {m.group(4).decode()}'}


def landing_message(c, original, base, head):
    """(message bytes, sha it came from): the original's message, or the newest `amend! ` commit's new
    message between base and head (as git's autosquash: first line and the blank lines after it dropped)."""
    msg, src = commit_parts(c, original)[1], original
    for sha in c.out('rev-list', '--reverse', f'{base}..{head}').split():
        if sha == original:
            continue
        m = commit_parts(c, sha)[1]
        if m.startswith(b'amend! '):
            new = m.partition(b'\n')[2].lstrip(b'\n')
            if not new.strip():
                raise Stop(REFUSED, f'amend! commit {sha[:12]} holds no new message')
            msg, src = new, sha
    return msg, src


SKIP_CI_RE = re.compile(rb'\[(?:skip ci|ci skip|no ci|skip actions|actions skip)\]', re.I)
SKIP_CHECKS_RE = re.compile(rb'(?im)^[ \t]*skip-checks[ \t]*:')
RESOLUTION_RE = re.compile(rb'(?m)^Merge-Tool-Resolution: 1[ \t]*$')
RESOLVED_FILE_RE = re.compile(r'Resolved-File: (\S(?:.*\S)?) \| (\S(?:.*\S)?) \| sha256=([0-9a-f]{64})')
# Written to the scratch clone's info/attributes before any checkout. info/attributes wins over every
# .gitattributes, so a line in the project cannot switch conflicts off (merge=union), run a filter, expand
# $Id$, convert line ends or encodings, or change the conflict marker size the tool looks for.
CLONE_ATTRIBUTES = '* merge -filter -ident -text -working-tree-encoding !conflict-marker-size\n'
LOCK_FILE = Path(__file__).resolve().parent / 'tools.lock'
TOKEN_VARS = ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN')


def platform_key():
    """tools.lock's platform key of this machine, such as linux-x86_64 (as setup_tools.py computes it)."""
    import platform
    machine = platform.machine().lower()
    machine = {'amd64': 'x86_64', 'x64': 'x86_64', 'arm64': 'aarch64'}.get(machine, machine)
    return f'{platform.system().lower()}-{machine}'


def ci_setup(c, chain):
    """(versions for the record, [problems]). ci merge fails closed: PyYAML must import in the parse check's
    child Python, and every resolver of the chain needs its binary with the sha256 that tools.lock pins.
    A binary runs (--version) only after its hash matched."""
    import platform
    v = {'merge.py': sha256(Path(__file__).resolve()), 'python': platform.python_version(),
         'pyyaml': pyyaml_version(), 'git': c.out('--version').replace('git version ', ''),
         'platform': platform_key(), 'resolvers': list(chain)}
    problems = []
    if v['pyyaml'] is None:
        problems.append(f'PyYAML cannot be imported by {sys.executable}')
    try:
        lock = json.loads(LOCK_FILE.read_text())['tools']
    except (OSError, ValueError, KeyError) as e:
        lock = {}
        problems.append(f'cannot read {LOCK_FILE.name}: {e}')
    for name in ('weave', 'mergiraf'):
        path = resolver_binary(c, name)
        got = sha256(path) if os.path.isfile(path) else None
        want = ((lock.get(name) or {}).get('platforms') or {}).get(v['platform'], {}).get('binary_sha256')
        v[f'{name}_sha256'] = got
        v[name] = 'missing' if got is None else 'not run: sha256 differs from tools.lock'
        if got is not None and got == want:
            try:
                r = subprocess.run([path, '--version'], capture_output=True, text=True, timeout=30,
                                   stdin=subprocess.DEVNULL, env=child_env())
                v[name] = (r.stdout.strip() or r.stderr.strip())[:80]
            except (OSError, subprocess.TimeoutExpired) as e:
                v[name] = f'--version failed: {e.__class__.__name__}'
        if name not in chain:
            continue
        if got is None or not os.access(path, os.X_OK):
            problems.append(f'resolver {name} has no binary at {path}')
        elif not want:
            problems.append(f'{LOCK_FILE.name} has no {name} entry for {v["platform"]}')
        elif got != want:
            problems.append(f'{name} binary {path} has sha256 {got}, {LOCK_FILE.name} says {want}')
    return v, problems


def changed_names(c, a, b):
    """Paths that differ between commits a and b (no rename detection)."""
    out = c.git('diff', '--name-only', '-z', '--no-renames', a, b).stdout
    return [n for n in out.split('\0') if n]


def odd_entries(c, a, b):
    """Paths of a..b that add or alter a symlink (120000) or a submodule (160000)."""
    out = c.git('diff', '--raw', '-z', '--no-renames', '--no-abbrev', a, b).stdout.split('\0')
    bad = []
    for meta, path in zip(out[0::2], out[1::2]):
        parts = meta.lstrip(':').split()
        if len(parts) >= 5 and parts[4] != 'D' and {parts[0], parts[1]} & {'120000', '160000'}:
            kind = 'submodule' if '160000' in (parts[0], parts[1]) else 'symlink'
            bad.append(f'{path} ({kind}, mode {parts[0]} -> {parts[1]})')
    return bad


def skip_ci_text(msg):
    """The skip-ci text a message holds, or None. GitHub skips push workflows for such a commit."""
    m = SKIP_CI_RE.search(msg) or SKIP_CHECKS_RE.search(msg)
    return m.group(0).decode('utf-8', 'replace').strip() if m else None


def resolution_commits(c, base, head, main):
    """[{commit, file, how, sha256}] from the merge commits of base..head. A commit with more than one parent
    is accepted only as a resolution commit: two parents, the line `Merge-Tool-Resolution: 1`, and a second
    parent that is in main's history. Anything else is refused."""
    out = []
    for x in c.out('rev-list', '--reverse', '--min-parents=2', f'{base}..{head}').split():
        parents = c.ident(x)['parents']
        msg = commit_parts(c, x)[1]
        if len(parents) != 2 or not RESOLUTION_RE.search(msg):
            raise Stop(REFUSED, f'head {head[:12]} holds the merge commit {x[:12]} with {len(parents)} parents '
                                'that is not a resolution commit of the merge tool (no line '
                                '"Merge-Tool-Resolution: 1"); a PR holds single-parent commits and the '
                                'tool\'s resolution commits only')
        if c.git('merge-base', '--is-ancestor', parents[1], main, check=False).returncode:
            raise Stop(REFUSED, f'resolution commit {x[:12]}: its second parent {parents[1][:12]} is not in the '
                                f'history of main {main[:12]}')
        for line in msg.decode('utf-8', 'replace').splitlines():
            if not line.startswith('Resolved-File:'):
                continue
            m = RESOLVED_FILE_RE.fullmatch(line.rstrip())
            if not m:
                raise Stop(REFUSED, f'resolution commit {x[:12]}: malformed line {line[:120]!r}; expected '
                                    '"Resolved-File: <path> | <how> | sha256=<64 hex>"')
            out.append({'commit': x, 'file': m.group(1), 'how': m.group(2), 'sha256': m.group(3)})
    return out


def ci_merge(a):
    """`merge.py ci merge`: replay the PR change (base..head) onto main in a scratch clone and build K.
    Exit 0 K built, 1 error (a setup problem says `setup:`), 2 refused, 3 conflict left, 6 K failed its own
    checks, 13 a name defined twice. The record (JSON) goes to --json; stdout gets K on exit 0 unless --json
    is '-'."""
    global SAY_FILE, LOG
    SAY_FILE = sys.stderr
    for k in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_COMMON_DIR',
              'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE') + TOKEN_VARS:
        os.environ.pop(k, None)                   # every git call names its repo with -C; no token reaches a child
    t0 = now()
    temp = not a.work
    work = Path(a.work).resolve() if a.work else Path(tempfile.mkdtemp(prefix='merge-tool-ci-'))
    rec = {'schema': 1, 'kind': 'pr-candidate', 'status': None, 'exit': None, 'message': None,
           'main': None, 'head': None, 'original': None, 'base': None, 'change': None, 'k': None,
           'replayed': None, 'message_from': None, 'subject': None, 'author': None, 'committer': None,
           'settings_from': None, 'settings': None, 'versions': None, 'audit': None, 'resolutions': [],
           'files': None, 'tests_needed': None, 'conflicted': [],
           'auto_resolved': [], 'gate': [], 'choices': [], 'names': None, 'conflicts': [], 'ref': None,
           'work': None if temp else str(work), 'started': iso(t0), 'seconds': None}
    code = OK
    try:
        if a.work:
            work.mkdir(parents=True, exist_ok=True)
            if any(work.iterdir()):
                raise Stop(REFUSED, f'--work {work} is not empty')
        code = _ci_merge(a, work, rec)
    except Stop as e:
        code = e.code
        rec['message'] = scrub(str(e))
        say(f'merge: STOP exit {e.code} ({CODE_NAMES[e.code]}): {e}')
    finally:
        LOG = None
    rec['status'], rec['exit'] = CODE_NAMES[code], code
    rec['seconds'] = round(now() - t0, 1)
    body = json.dumps(rec, indent=1) + '\n'
    if a.json == '-':
        sys.stdout.write(body)
    elif a.json:
        Path(a.json).write_text(body)
    if code == OK and a.json != '-':
        print(rec['k'], flush=True)
    if temp:
        shutil.rmtree(work, ignore_errors=True)
    return code


def _ci_merge(a, work, rec):
    global LOG
    settings_from = getattr(a, 'settings_from', None)
    if a.config and os.environ.get('GITHUB_ACTIONS') == 'true':
        raise Stop(REFUSED, '--config is refused when GITHUB_ACTIONS=true: in a workflow the settings come '
                            'from the settings commit (--settings-from, default --main), never from a file')
    if a.config and settings_from:
        raise Stop(REFUSED, '--config and --settings-from exclude each other')
    src = Path(a.repo or '.').resolve()
    r = subprocess.run(['git', '-C', str(src), 'rev-parse', '--git-dir'], capture_output=True, text=True,
                       env=child_env(), stdin=subprocess.DEVNULL)
    if r.returncode:
        raise Stop(REFUSED, f'{src} is not a git checkout')
    clone, state = work / 'repo', work / 'state'
    (state / 'logs').mkdir(parents=True)
    LOG = state / 'logs' / 'merge.log'
    r = subprocess.run(['git', 'clone', '--quiet', '--no-checkout', '--shared', str(src), str(clone)],
                       capture_output=True, text=True, env=child_env(), stdin=subprocess.DEVNULL)
    if r.returncode:
        raise Stop(ERROR, f'git clone of {src} failed: {scrub(r.stderr.strip())}')
    ns = argparse.Namespace(no_github=True, checks_cmd=None, mergiraf=a.mergiraf, weave=a.weave, strict=True)
    c = Ctx(ns, {'repo': str(clone)}, 'ci')
    attrs = c.git_path('info/attributes')        # before any checkout
    attrs.parent.mkdir(parents=True, exist_ok=True)
    attrs.write_text(CLONE_ATTRIBUTES)
    sha = {}
    for key, rev in (('main', a.main), ('head', a.head), ('original', a.original),
                     ('settings-from', settings_from)):
        if rev is None:
            continue
        r = c.git('rev-parse', '--verify', '-q', f'{rev}^{{commit}}', check=False)
        if r.returncode:
            raise Stop(REFUSED, f'--{key} {rev}: no such commit in {src}')
        sha[key] = r.stdout.strip()
        if key in rec:
            rec[key] = sha[key]
    M, H = sha['main'], sha['head']
    if c.git('merge-base', '--is-ancestor', H, M, check=False).returncode == 0:
        raise Stop(REFUSED, f'head {H[:12]} is already in main {M[:12]}')
    if 'original' in sha:
        C = sha['original']
    else:                                         # the oldest commit of head's first-parent chain not in main
        chain = c.out('rev-list', '--first-parent', H, '--not', M).split()
        C = rec['original'] = chain[-1]
        say(f'merge: ci merge: original {C[:12]}: the commit on the first-parent chain of head {H[:12]} '
            f'whose parent is in main')
    parents = c.ident(C)['parents']
    if len(parents) != 1:
        raise Stop(REFUSED, f'original {C[:12]} has {len(parents)} parents; it must have one')
    if c.git('merge-base', '--is-ancestor', C, H, check=False).returncode:
        raise Stop(REFUSED, f'original {C[:12]} is not in the history of head {H[:12]}')
    if c.git('merge-base', '--is-ancestor', parents[0], M, check=False).returncode:
        raise Stop(REFUSED, f'the parent {parents[0][:12]} of original {C[:12]} is not in the history of main '
                            f'{M[:12]}: the PR would carry commits that are not on main into one commit')
    bases = c.out('merge-base', '--all', M, H).split() if c.git('merge-base', M, H, check=False).stdout.strip() else []
    if len(bases) != 1:
        raise Stop(REFUSED, f'head {H[:12]} and main {M[:12]} have {len(bases)} merge bases; exactly one is needed')
    base = rec['base'] = bases[0]
    odd = odd_entries(c, base, H)
    if odd:
        raise Stop(REFUSED, f'the change {base[:12]}..{H[:12]} adds or alters a symlink or submodule: '
                            + ', '.join(odd[:10]))
    rec['resolutions'] = resolution_commits(c, base, H, M)
    if a.config:
        where, data = a.config, Path(a.config).read_bytes()
    else:
        S_FROM = sha.get('settings-from', M)
        where, data = f'{S_FROM[:12]}:{SETTINGS_FILE}', blob_at(c, f'{S_FROM}:{SETTINGS_FILE}')
    s = project_settings(data, where)
    rec['settings_from'] = where if data is not None else \
        f'defaults (no settings file in {sha["settings-from"][:12] if "settings-from" in sha else "main"})'
    rec['settings'] = s
    names = list(BUILTIN_RESOLVERS) if 'resolvers' not in s else (s['resolvers'] or [])
    cfg = {'repo': str(clone), 'treat_as': s['treat_as'], 'identity_check': s['identity_check'],
           'resolvers': [BUILTIN_RESOLVERS[n] for n in names]}
    c = Ctx(ns, cfg, 'ci')
    c.state_dir, c.state_file, c.lock_file = state, state / 'ci-state.json', state / 'ci.lock'
    rec['versions'], problems = ci_setup(c, names)
    if problems:
        raise Stop(ERROR, 'setup: ' + '; '.join(problems))
    hdr, _ = commit_parts(c, C)
    author = person_env('author', hdr['author'])
    msg, rec['message_from'] = landing_message(c, C, base, H)
    rec['subject'] = msg.decode('utf-8', 'replace').split('\n', 1)[0]
    skip = skip_ci_text(msg)
    if skip:
        raise Stop(REFUSED, f'the landing message (from {rec["message_from"][:12]}) holds {skip!r}: on main it '
                            'would stop the push workflows; change the message with an amend! commit')
    who = s['committer'] or (s['identity_check'] or {}).get('committer')
    if who:
        m = PERSON_RE.fullmatch(who)
        committer = {'GIT_COMMITTER_NAME': m.group(1), 'GIT_COMMITTER_EMAIL': m.group(2)}
    else:
        o = person_env('committer', hdr['committer'])
        committer = {k: o[k] for k in ('GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL')}
    rec['author'] = f'{author["GIT_AUTHOR_NAME"]} <{author["GIT_AUTHOR_EMAIL"]}> {author["GIT_AUTHOR_DATE"]}'
    rec['committer'] = f'{committer["GIT_COMMITTER_NAME"]} <{committer["GIT_COMMITTER_EMAIL"]}>'
    tree_h = c.out('rev-parse', f'{H}^{{tree}}')
    env_s = dict(author, **committer)
    S = subprocess.run(['git', '-C', str(clone), 'commit-tree', tree_h, '-p', base], capture_output=True, text=True,
                       input=f'merge-tool: change of {H[:12]} on {base[:12]}\n', env=child_env(env_s))
    if S.returncode:
        raise Stop(ERROR, f'git commit-tree failed: {scrub(S.stderr.strip())}')
    S = rec['change'] = S.stdout.strip()
    cm = {'sha': S, 'diffs': [], 'commit_env': committer}
    c.st = {'index': 0, 'log_dir': str(state / 'logs'), 'commits': [cm], 'dup_noted': []}
    rec['replayed'] = base != M
    say(f'merge: ci merge: main {M[:12]}, head {H[:12]}, original {C[:12]}, base {base[:12]}'
        + ('' if rec['replayed'] else ' (head is on main already: nothing to replay)'))
    try:
        if rec['replayed']:
            c.git('checkout', '--quiet', '--detach', M)
            try:
                step_pick(c, cm, False)
            except Stop as e:
                if e.code != CONFLICT:
                    raise
                if not c.out('diff', '--name-only', '--diff-filter=U') and \
                        c.git('diff', '--cached', '--quiet', 'HEAD', check=False).returncode == 0:
                    raise Stop(REFUSED, f'the change of head {H[:12]} is already in main {M[:12]}: nothing to land')
                rec['conflicts'] = conflict_report(c)
                say(f'merge: ci merge: conflict left after the automatic pass:')
                cmd_conflicts(c, False)
                n = sum(len(f['blocks']) for f in rec['conflicts'])
                raise Stop(CONFLICT, f'{n} conflict block(s) left in '
                                     f'{", ".join(f["file"] for f in rec["conflicts"]) or "(unmerged paths)"} '
                                     f'after replaying head {H[:12]} onto main {M[:12]}; no K was built')
        else:
            c.git('checkout', '--quiet', '--detach', S)
            cm['parent_head'] = M
        tree = c.out('rev-parse', 'HEAD^{tree}')
        if tree == c.out('rev-parse', f'{M}^{{tree}}'):
            raise Stop(REFUSED, f'the change of head {H[:12]} is already in main {M[:12]}: nothing to land')
        r = subprocess.run(['git', '-C', str(clone), 'commit-tree', tree, '-p', M], capture_output=True,
                           input=msg, env=child_env(dict(author, **committer)))
        if r.returncode:
            raise Stop(ERROR, f'git commit-tree failed: {scrub(r.stderr.decode(errors="replace").strip())}')
        K = r.stdout.decode().strip()
        c.git('checkout', '--quiet', '--detach', K)
        cm['parent_head'] = M
        step_names(c, cm, False)
        kh, km = commit_parts(c, K)
        errs = []
        if c.ident(K)['parents'] != [M]:
            errs.append(f'parents {c.ident(K)["parents"]} != [{M}]')
        if kh['author'] != hdr['author']:
            errs.append(f'author {kh["author"]!r} != original {hdr["author"]!r}')
        if km != msg:
            errs.append('message differs from the one chosen')
        if kh['tree'].decode() != tree:
            errs.append('tree differs from the replayed tree')
        rec['files'] = changed_names(c, M, K)
        extra = sorted(set(rec['files']) - set(changed_names(c, base, H)))
        if extra:
            errs.append(f'K changes {len(extra)} file(s) the PR does not change: {", ".join(extra[:10])}')
        errs += identity_errors(c, c.ident(K))
        if errs:
            raise Stop(VERIFY, f'K {K[:12]} failed its checks:\n  ' + '\n  '.join(errs))
        rec['tests_needed'] = needed_workflows(s, rec['files'])
        rec['k'] = K
        rec['audit'] = au = audit_commit(c, cm)
        if rec['resolutions']:                    # a resolution inside the head changed the builder's lines
            au['identical'] = False
            po, pk = file_patches(c, C), file_patches(c, K)
            for x in rec['resolutions']:
                au['changed'].append({'file': x['file'], 'by': f'resolution {x["commit"][:12]}: {x["how"]}'})
                au['file_diffs'].setdefault(x['file'], {'builder': strip_index(po.get(x['file'], b'')),
                                                        'replayed': strip_index(pk.get(x['file'], b''))})
        if a.ref:
            c.git('update-ref', 'refs/merge-tool/k', K)
            r = subprocess.run(['git', '-C', str(src), 'fetch', '--quiet', '--no-tags', str(clone),
                                f'refs/merge-tool/k:{a.ref}'], capture_output=True, text=True, env=child_env(),
                               stdin=subprocess.DEVNULL)
            if r.returncode:
                raise Stop(ERROR, f'storing K as {a.ref} in {src} failed: {scrub(r.stderr.strip())}')
            rec['ref'] = a.ref
        say(f'merge: ci merge: K {K} on main {M[:12]} ('
            + ('identical to the PR change' if au['identical'] else
               'CHANGED IN REPLAY: ' + ', '.join(f'{x["file"]} by {x["by"]}' for x in au['changed']))
            + ')')
        return OK
    finally:
        for k in ('conflicted', 'auto_resolved', 'gate', 'choices'):
            rec[k] = cm.get(k, [])
        rec['names'] = cm.get('names')


def ci_parser_compat(mod):
    """mt_ci.py as of 4766267 requires --original and has no --settings-from. When its `ci merge` parser
    lacks either, add them, so the core's interface is reachable whichever mt_ci.py is installed."""
    make = mod.parser
    if getattr(make, 'merge_compat', False):
        return

    def parser():
        p = make()
        for act in p._actions:
            if isinstance(act, argparse._SubParsersAction) and 'merge' in act.choices:
                m = act.choices['merge']
                opts = m._option_string_actions
                if '--original' in opts:
                    opts['--original'].required = False
                if '--settings-from' not in opts:
                    m.add_argument('--settings-from', metavar='SHA',
                                   help='read .github/merge-tool.json from this commit (default: --main)')
        return p
    parser.merge_compat = True
    mod.parser = parser


GROUPS = {'ci': 'mt_ci', 'pr': 'mt_pr'}


def group_call(argv):
    """(module name, rest, project) when argv is `[--project N] ci|pr ...`, else None."""
    project, i = None, 0
    while i < len(argv) and argv[i].startswith('-'):
        if argv[i] == '--project' and i + 1 < len(argv):
            project, i = argv[i + 1], i + 2
        elif argv[i].startswith('--project='):
            project, i = argv[i].split('=', 1)[1], i + 1
        else:
            return None
    if i < len(argv) and argv[i] in GROUPS:
        return GROUPS[argv[i]], argv[i + 1:], project
    return None


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    grp = group_call(argv)
    if grp:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import importlib
        mod = importlib.import_module(grp[0])
        if grp[0] == 'mt_ci':
            ci_parser_compat(mod)
        return mod.main(grp[1], core=sys.modules[__name__], project=grp[2])
    p = argparse.ArgumentParser(description='Replay builder commits onto a project branch; see MERGE.txt.')
    p.add_argument('commits', nargs='*', metavar='SHA[=HANDOVER_DIR]',
                   help='commits in replay order; or: init | conflicts [--json] | resolve FILE N=CHOICE ...')
    p.add_argument('--project', help='projects/<name>.json; default: the config whose repo is this checkout')
    p.add_argument('--repo', help='init: the checkout')
    p.add_argument('--force', action='store_true', help='init: overwrite an existing config')
    p.add_argument('--json', action='store_true', help='conflicts: print JSON')
    p.add_argument('--run', help='audit: this run id')
    p.add_argument('--commit', help='audit: the run that replayed (or produced) this commit')
    p.add_argument('--last', type=int, help='audit: the last N runs (default 1)')
    p.add_argument('--file', help='audit: every run that changed this file in replay, newest first')
    p.add_argument('--diff', action='store_true', help='audit: builder diff vs replayed diff of changed files')
    g = p.add_mutually_exclusive_group()
    g.add_argument('--continue', dest='cont', action='store_true', help='resume the stopped run')
    g.add_argument('--abort', action='store_true', help='undo the stopped run (if not pushed)')
    g.add_argument('--status', action='store_true')
    g.add_argument('--watch-only', metavar='SHA', help='alias of: watch SHA')
    p.add_argument('--since', help='watch: runs created at/after this UTC time (YYYY-mm-ddTHH:MM:SSZ); '
                                   'default: the push time in the run record')
    p.add_argument('--push-policy', choices=POLICIES, help='before the push: wait for runs on the branch to end, '
                                                           'interrupt them, or auto (default: config push_policy)')
    p.add_argument('--checks-cmd', help='override checks.cmd for this run')
    p.add_argument('--mergiraf', default=ENV('MERGE_TOOL_MERGIRAF'), help='path for the {mergiraf} placeholder')
    p.add_argument('--weave', default=ENV('MERGE_TOOL_WEAVE'), help='path for the {weave} placeholder')
    p.add_argument('--no-push', action='store_true', help='stop after the last commit')
    p.add_argument('--no-github', action='store_true', help='no CI: push without waiting; watch says no CI')
    p.add_argument('--timeout', type=float, help='minutes: watch timeout and WAIT limit (watch.timeout_min)')
    p.add_argument('--grace', type=int, help='min wait after the push for late runs, s (watch.min_wait_s)')
    p.add_argument('--poll', type=int, help='poll interval, s (watch.poll_s)')
    a = p.parse_args(argv)
    sub = a.commits[0] if a.commits and a.commits[0] in ('init', 'conflicts', 'resolve', 'audit', 'watch') else None
    if a.watch_only:                              # old spelling of `watch <sha>`
        sub, a.commits = 'watch', ['watch', a.watch_only]
    try:
        if sub == 'init':
            return cmd_init(a)
        name, cfg = find_project(a)
    except Stop as e:
        say(f'merge: STOP exit {e.code} ({CODE_NAMES[e.code]}): {e}')
        return e.code
    c = Ctx(a, cfg, name)
    if sub == 'watch':                            # no lock: any number of watches at once
        if len(a.commits) != 2:
            p.error('usage: merge.py [--project N] watch SHA [--since T] [--timeout MIN]')
        try:
            return cmd_watch(c, a.commits[1])
        except Stop as e:
            say(f'merge: STOP exit {e.code} ({CODE_NAMES[e.code]}): {e}')
            return e.code
    if a.status:
        return cmd_status(c)
    if sub:
        try:
            if sub == 'conflicts':
                return cmd_conflicts(c, a.json)
            if sub == 'audit':
                return cmd_audit(c, a)
            if len(a.commits) < 3:
                p.error('usage: merge.py resolve FILE N=old|new|both|both-new-first ... (or all=CHOICE)')
            c.lock()
            return cmd_resolve(c, a.commits[1], a.commits[2:])
        except Stop as e:
            say(f'merge: STOP exit {e.code} ({CODE_NAMES[e.code]}): {e}')
            return e.code
        finally:
            c.unlock()
    if bool(a.commits) == bool(a.cont or a.abort):
        p.error('name commits for a new run, or use --continue/--abort without commits')
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        c.lock()
        if a.abort:
            return cmd_abort(c)
        if a.cont:
            cmd_continue(c)
        else:
            cmd_start(c, a.commits)
        return OK
    except Stop as e:
        if c.st is not None and c.state_file.exists() and not a.abort:
            prev = c.st.get('stopped') or {}
            # a "not fixed yet" stop keeps the step's own code, so the next --continue resumes the same way
            code = prev['code'] if e.code == NOTFIXED and prev.get('code') else e.code
            c.st['stopped'] = {'code': code, 'last_exit': e.code, 'message': scrub(str(e)), 'at': iso(now())}
            c.save()
            write_history(c, f'stopped {CODE_NAMES[code]}')
        say(f'merge: STOP exit {e.code} ({CODE_NAMES[e.code]}): {e}')
        if c.st is not None and c.state_file.exists() and not a.abort:
            say('merge: send it back to a builder, then: merge.py --abort' if e.code == DUPLICATE else
                'merge: an agent fixes this step, then: merge.py --continue   (or --abort)')
        return e.code
    except KeyboardInterrupt:
        if c.st is not None and c.state_file.exists():
            c.save()
        say('merge: interrupted; state saved; merge.py --continue resumes')
        return ERROR
    finally:
        c.unlock()


if __name__ == '__main__':
    sys.exit(main())
