#!/usr/bin/env python3
"""merge_check.py: does head merge into base?

  python3 -B merge_check.py --base REV --head REV [--repo DIR]

Simulates one merge of head into base (`git merge -s ort --no-commit`) in a scratch clone of DIR (default:
the current folder), as the pull request would land. Any history between the merge base and head is fine,
merge commits too; when base is already in head there is nothing to merge. Where git leaves a file in
conflict, Weave and then Mergiraf try that file, and a result counts only when the gate accepts it. Then
every Python file the merge changes must not define a def/class name twice in one scope more often than
base and head each do. Nothing changes in DIR: no ref, no commit, no push.

Exit 0 success (the merge leaves no conflict and no name defined twice), 1 failure (a conflict is left or a
name is defined twice; the last line names the files), 2 error (the check could not run). The last line
starts with `merge check: success`, `merge check: failure`
or `merge check: error`.

The binaries come from MERGE_TOOL_WEAVE and MERGE_TOOL_MERGIRAF (default: bin/ next to this file) and run
only when their sha256 matches tools.lock. Parse checks need PyYAML. Python 3.11 or newer.
"""
import argparse
import ast
import collections
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK_FILE = HERE / 'tools.lock'
SUCCESS, FAILURE, ERROR = 0, 1, 2
# Written to the scratch clone's info/attributes before any checkout. info/attributes wins over every
# .gitattributes, so a line in the project cannot switch conflicts off (merge=union), run a filter, expand
# $Id$, convert line ends or encodings, or change the conflict marker size the check looks for.
CLONE_ATTRIBUTES = '* merge -filter -ident -text -working-tree-encoding !conflict-marker-size\n'
# The merge in the scratch clone runs with this author and committer.
IDENTITY = {'GIT_AUTHOR_NAME': 'merge check', 'GIT_AUTHOR_EMAIL': 'merge-check@localhost',
            'GIT_COMMITTER_NAME': 'merge check', 'GIT_COMMITTER_EMAIL': 'merge-check@localhost'}
REPO_VARS = ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY', 'GIT_COMMON_DIR',
             'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE')
TOKEN_VARS = ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN')


class Error(Exception):
    """The check could not run: exit 2."""


def say(line):
    print(line, flush=True)


def clean(text):
    """One printable line: control characters (newlines too) become '?'."""
    return re.sub(r'[\x00-\x1f\x7f]', '?', str(text))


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


class Clone:
    """The scratch clone: git with -C, text or bytes."""

    def __init__(self, path):
        self.repo = Path(path)

    def git(self, *args, check=True, env=None, inp=None):
        r = subprocess.run(['git', '-C', str(self.repo)] + list(args), capture_output=True, text=True,
                           errors='replace', env=child_env(env), input=inp,
                           **({} if inp is not None else {'stdin': subprocess.DEVNULL}))
        if check and r.returncode:
            raise Error(f'git {" ".join(args)} failed ({r.returncode}): {r.stderr.strip()}')
        return r

    def out(self, *args):
        return self.git(*args).stdout.strip()

    def unmerged(self):
        return [n for n in self.git('diff', '--name-only', '-z', '--diff-filter=U').stdout.split('\0') if n]

    @staticmethod
    def ext_of(label):
        return Path(Path(label).name).suffix


# ---- conflict blocks ----------------------------------------------------------------
MARK = {k: re.compile(rb'^' + re.escape(k * 7) + rb'(?:[ \t].*)?\r?\n?$') for k in (b'<', b'|', b'=', b'>')}


class BadMarkers(Exception):
    pass


def split_lines(data):
    return re.findall(rb'[^\n]*\n|[^\n]+$', data)


def file_blocks(path):
    """(lines, blocks) of a file with conflict markers; a block is a dict of line indexes."""
    lines = split_lines(Path(path).read_bytes()) if Path(path).is_file() else []
    blocks, cur = [], None
    for i, l in enumerate(lines):
        if MARK[b'<'].match(l):
            if cur is not None:
                raise BadMarkers(f'{path}:{i + 1}: nested or unterminated conflict marker')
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
        raise BadMarkers(f'{path}:{cur["start"] + 1}: unterminated conflict block')
    return lines, blocks


def sides(lines, b):
    old = lines[b['start'] + 1:(b['base'] if b['base'] is not None else b['sep'])]
    base = lines[b['base'] + 1:b['sep']] if b['base'] is not None else None
    return old, base, lines[b['sep'] + 1:b['end']]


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


# ---- duplicate names (part of the gate for .py results) ----------------------------------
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


def new_dups(before, after):
    """Names defined more often in `after` than in any of `before` (a list of py_dups results)."""
    return {k: v for k, v in after.items() if len(v) > max([len(b.get(k, [])) for b in before if b] or [0])}


def step_names(c, base, head):
    """(bad, checked): every Python file the merge changes (index against base, conflicts left aside) whose
    merged text defines a def/class name twice in one scope more often than both the base side and the head
    side do. bad is [(label, {name: [line, ...]})]; checked counts the files looked at."""
    r = c.git('diff', '--cached', '--name-only', '-z', '--no-renames', '--diff-filter=AM', base, '--')
    bad, checked = [], 0
    for n in [x for x in r.stdout.split('\0') if x]:
        if c.ext_of(n) != '.py':
            continue
        after = defs_of(blob_at(c, f':0:{n}') or b'')
        checked += 1
        if after is None:
            say(f'  {clean(n)}: does not parse; names not checked')
            continue
        before = [defs_of(x) if x is not None else {} for x in (blob_at(c, f'{base}:{n}'), blob_at(c, f'{head}:{n}'))]
        fresh = new_dups([b or {} for b in before], after)
        for k, v in after.items():
            if k not in fresh:
                say(f'  {clean(n)}: note: {clean(k)} is defined {len(v)} times on the base or head side already')
        if fresh:
            bad.append((n, fresh))
    return bad, checked


LIST_MAX = 5


def file_list(names):
    """'a, b, c, d, e and 2 more': at most LIST_MAX names, one printable line."""
    names = [clean(n) for n in names]
    more = len(names) - LIST_MAX
    return ', '.join(names[:LIST_MAX]) + (f' and {more} more' if more > 0 else '')


# ---- parse checks ----------------------------------------------------------------------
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
    with tempfile.TemporaryDirectory(prefix='merge-check-py-') as cwd:
        try:
            return subprocess.run([sys.executable, '-B', '-P', '-c', code], stdin=stdin, capture_output=True,
                                  text=True, errors='replace', env=child_env(), cwd=cwd, timeout=timeout)
        except subprocess.TimeoutExpired:
            return None


def pyyaml_version():
    """PyYAML's version as the parse check's child Python sees it, or None when it cannot import yaml."""
    r = py_child(PROBE_YAML, timeout=60)
    return r.stdout.strip() if r is not None and r.returncode == 0 else None


def syntax_error(c, label, path):
    """None, or a message when the completed file does not parse. A missing PyYAML is an error (exit 2),
    never a pass."""
    ext = c.ext_of(label)
    if ext in ('.py', '.yml', '.yaml'):
        with open(path, 'rb') as f:
            r = py_child(PARSE_PY if ext == '.py' else PARSE_YAML, stdin=f)
        if r is None:
            return f'parse check timed out after {PARSE_TIMEOUT}s'
        if ext != '.py' and r.returncode == 3:
            raise Error(f'setup: {r.stderr.strip()}; the YAML parse check cannot run')
    elif ext == '.json':
        try:
            json.loads(Path(path).read_bytes().decode('utf-8'))
            return None
        except (ValueError, RecursionError, MemoryError) as e:
            return f'JSON: {e.__class__.__name__}: {e}'[:300]
    elif ext == '.sh':
        with tempfile.TemporaryDirectory(prefix='merge-check-sh-') as cwd, open(path, 'rb') as f:
            r = subprocess.run(['sh', '-n'], stdin=f, capture_output=True, text=True, errors='replace',
                               env=child_env(), cwd=cwd)
    else:
        return None
    return None if r.returncode == 0 else (r.stderr.strip().splitlines() or ['parse failed'])[-1]


# ---- resolvers and the gate ----------------------------------------------------------------
RESOLVERS = [
    {'name': 'weave', 'include': ['*.py'], 'exclude': [],
     'command': ['{weave}', '{base}', '{old}', '{new}', '-o', '{out}', '-l', '7', '-p', '{path}'],
     'result': '{out}', 'timeout': 300},
    {'name': 'mergiraf', 'include': ['*.py', '*.yml', '*.yaml', '*.json'], 'exclude': [],
     'command': ['{mergiraf}', 'solve', '--keep-backup=false', '{merged}'], 'result': '{merged}', 'timeout': 300},
]
BINARY = {'weave': ('MERGE_TOOL_WEAVE', 'weave-driver'), 'mergiraf': ('MERGE_TOOL_MERGIRAF', 'mergiraf')}


def resolver_binary(name):
    """Path the {weave} / {mergiraf} placeholder expands to."""
    var, file = BINARY[name]
    return os.environ.get(var) or str(HERE / 'bin' / file)


GATE_MARK = re.compile(r'^(<{7}|>{7}|={7}$|\|{7})')


def accept(c, label, data, versions):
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
            err = syntax_error(c, label, tmp.name)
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


def first_pass(c, files):
    """Run the resolvers on the conflicted files [label]. Returns (left, solved, tried): the labels still in
    conflict, {label: resolver} of the accepted results, and {label: [(resolver, result)]}."""
    left, solved, tried = [], {}, {}
    for label in files:
        path = c.repo / label
        tried[label] = []
        try:
            lines, blocks = file_blocks(path)
        except BadMarkers:
            left.append(label)
            continue
        if not blocks:
            left.append(label)
            continue
        name = Path(label).name
        ext = c.ext_of(label)
        eff = Path(name).stem + ext
        original = path.read_bytes()
        versions = merged_versions(lines, blocks)
        for k, stage in (('base', 1), ('old', 2), ('new', 3)):   # three-way inputs from the index stages
            got = blob_at(c, f':{stage}:{label}')
            if got is not None:
                versions[k] = split_lines(got)
        solved_by = None
        for rv in RESOLVERS:
            pats = lambda key: any(fnmatch.fnmatch(x, p) for p in rv.get(key, []) for x in (label, name, eff))
            if not pats('include') or pats('exclude'):
                continue
            with tempfile.TemporaryDirectory(prefix='merge-check-resolve-') as tmp:
                ph = {'merged': f'{tmp}/merged{ext}', 'base': f'{tmp}/base{ext}', 'old': f'{tmp}/old{ext}',
                      'new': f'{tmp}/new{ext}', 'out': f'{tmp}/out{ext}', 'ext': ext, 'path': f'merged{ext}',
                      'mergiraf': resolver_binary('mergiraf'), 'weave': resolver_binary('weave')}
                Path(ph['merged']).write_bytes(original)
                for k in ('base', 'old', 'new'):
                    Path(ph[k]).write_bytes(b''.join(versions[k]))
                cmd = [str(x).format(**ph) for x in rv['command']]
                if not os.access(cmd[0], os.X_OK):
                    raise Error(f'setup: resolver {rv["name"]} has no binary ({cmd[0]}); no resolver is skipped')
                env = {k: v for k, v in child_env().items() if not k.startswith('WEAVE_')}
                try:
                    r = subprocess.run(cmd, capture_output=True, cwd=tmp, env=env,
                                       stdin=subprocess.DEVNULL, timeout=rv.get('timeout', 300))
                except subprocess.TimeoutExpired:
                    tried[label].append((rv['name'], 'timed out'))
                    continue
                res = rv.get('result', '{merged}')
                data = r.stdout if res == 'stdout' else Path(res.format(**ph)).read_bytes() \
                    if Path(res.format(**ph)).exists() else b''
                why = accept(c, label, data, versions) if data else f'no output (exit {r.returncode})'
            tried[label].append((rv['name'], why or 'accepted'))
            if why:
                continue
            tmpf = path.with_name(f'.merge-resolve-{path.name}')
            tmpf.write_bytes(data)
            os.chmod(tmpf, path.stat().st_mode & 0o7777)
            os.replace(tmpf, path)
            solved_by = rv['name']
            break
        if solved_by:
            c.git('add', '--pathspec-from-file=-', inp=label + '\n')
            solved[label] = solved_by
        else:
            path.write_bytes(original)
            left.append(label)
    return left, solved, tried


# ---- setup checks ----------------------------------------------------------------------------
def platform_key():
    machine = platform.machine().lower()
    machine = {'amd64': 'x86_64', 'x64': 'x86_64', 'arm64': 'aarch64'}.get(machine, machine)
    return f'{platform.system().lower()}-{machine}'


def setup_problems():
    """[problem]: PyYAML must import in the parse check's child Python, and both binaries must be there with
    the sha256 tools.lock pins. Nothing is run here."""
    problems = []
    if pyyaml_version() is None:
        problems.append(f'PyYAML cannot be imported by {sys.executable}')
    try:
        lock = json.loads(LOCK_FILE.read_text())['tools']
    except (OSError, ValueError, KeyError) as e:
        lock = {}
        problems.append(f'cannot read {LOCK_FILE.name}: {e}')
    key = platform_key()
    for name in ('weave', 'mergiraf'):
        path = resolver_binary(name)
        want = ((lock.get(name) or {}).get('platforms') or {}).get(key, {}).get('binary_sha256')
        got = sha256(path) if os.path.isfile(path) else None
        if got is None or not os.access(path, os.X_OK):
            problems.append(f'resolver {name} has no binary at {path}')
        elif not want:
            problems.append(f'{LOCK_FILE.name} has no {name} entry for {key}')
        elif got != want:
            problems.append(f'{name} binary {path} has sha256 {got}, {LOCK_FILE.name} says {want}')
    return problems


# ---- the check ---------------------------------------------------------------------------------
def resolve_rev(src, rev, what):
    r = subprocess.run(['git', '-C', str(src), 'rev-parse', '--verify', '-q', '--end-of-options',
                        f'{rev}^{{commit}}'], capture_output=True, text=True, env=child_env(),
                       stdin=subprocess.DEVNULL)
    if r.returncode or not r.stdout.strip():
        raise Error(f'--{what} {rev}: no such commit in {src}')
    return r.stdout.strip()


def check(base_rev, head_rev, repo, work):
    src = Path(repo).resolve()
    r = subprocess.run(['git', '-C', str(src), 'rev-parse', '--git-dir'], capture_output=True, text=True,
                       env=child_env(), stdin=subprocess.DEVNULL)
    if r.returncode:
        raise Error(f'{src} is not a git repository')
    r = subprocess.run(['git', '-C', str(src), 'rev-parse', '--is-shallow-repository'], capture_output=True,
                       text=True, env=child_env(), stdin=subprocess.DEVNULL)
    if r.stdout.strip() != 'false':
        raise Error(f'{src} is a shallow clone, so the merge base is unknown; fetch the full history '
                    '(actions/checkout: fetch-depth: 0)')
    problems = setup_problems()
    if problems:
        raise Error('setup: ' + '; '.join(problems))
    base, head = resolve_rev(src, base_rev, 'base'), resolve_rev(src, head_rev, 'head')
    clone = work / 'repo'
    r = subprocess.run(['git', 'clone', '--quiet', '--no-checkout', '--shared', str(src), str(clone)],
                       capture_output=True, text=True, env=child_env(), stdin=subprocess.DEVNULL)
    if r.returncode:
        raise Error(f'git clone of {src} failed: {r.stderr.strip()}')
    c = Clone(clone)
    attrs = Path(c.out('rev-parse', '--git-path', 'info/attributes'))
    attrs = attrs if attrs.is_absolute() else clone / attrs
    attrs.parent.mkdir(parents=True, exist_ok=True)
    attrs.write_text(CLONE_ATTRIBUTES)               # before any checkout
    say(f'merge check: base {base[:12]} ({clean(base_rev)}), head {head[:12]} ({clean(head_rev)})')
    for a, b in ((base, head), (head, base)):
        r = c.git('merge-base', '--is-ancestor', a, b, check=False)
        if r.returncode not in (0, 1):
            raise Error(f'git merge-base --is-ancestor failed ({r.returncode}): {r.stderr.strip()}')
        if r.returncode == 0:
            say(f'merge check: success: nothing to merge ({"base" if a == base else "head"} {a[:12]} is already '
                f'in {"head" if a == base else "base"} {b[:12]})')
            return SUCCESS
    bases = c.git('merge-base', '--all', base, head, check=False).stdout.split()
    if not bases:
        raise Error(f'base {base[:12]} and head {head[:12]} have no merge base (unrelated or shallow history)')
    say(f'merge base: {", ".join(b[:12] for b in bases)}' +
        (f' ({len(bases)} merge bases; git merges them into one virtual base first)' if len(bases) > 1 else ''))
    c.git('checkout', '--quiet', '--detach', base)
    r = c.git('-c', 'merge.conflictStyle=diff3', 'merge', '--quiet', '--no-commit', '--no-ff', '--no-edit',
              '-s', 'ort', head, check=False, env=IDENTITY)
    solved, tried, left = {}, {}, []
    if r.returncode:
        files = c.unmerged()
        if not files:
            raise Error(f'git merge of {head[:12]} into {base[:12]} failed: {r.stderr.strip()}')
        left, solved, tried = first_pass(c, files)
        left = sorted(set(left) | set(c.unmerged()))
    say('git merge: ' + (f'{len(left) + len(solved)} file(s) in conflict' if r.returncode else 'clean'))
    for label, name in solved.items():
        say(f'  {clean(label)}: resolved by {name}')
    blocks = 0
    for label in left:
        try:
            n = len(file_blocks(c.repo / label)[1])
        except BadMarkers as e:
            n = 0
            say(f'  {clean(label)}: {clean(e)}')
        blocks += n
        how = ', '.join(f'{name} ' + (res if res in ('accepted', 'timed out') else f'rejected ({clean(res)})')
                        for name, res in tried.get(label, [])) or \
            'none (no resolver takes this file, or it has no conflict block)'
        say(f'  {clean(label)}: {n} conflict block(s); resolvers tried: {how}')
    dups, checked = step_names(c, base, head)
    for label, fresh in dups:
        for k, v in fresh.items():
            say(f'  {clean(label)}: {clean(k)} defined {len(v)} times (lines {", ".join(map(str, v))}); '
                'the earlier definition silently stops existing')
    if left or dups:
        why = []
        if left:
            why.append(f'the merge leaves {blocks} conflict block(s) in {len(left)} file(s): {file_list(left)}')
        if dups:
            why.append(f'the merge defines a name twice in {len(dups)} file(s): ' + file_list(
                f'{label} ({", ".join(fresh)})' for label, fresh in dups))
        say('merge check: failure: ' + '; '.join(why))
        return FAILURE
    say(f'final tree {c.out("write-tree")}')
    say(f'merge check: success: head {head[:12]} merges into base {base[:12]}, {len(solved)} conflicted file(s) '
        f'resolved by Weave or Mergiraf, 0 conflicts left, {checked} Python file(s) with no name defined twice')
    return SUCCESS


def main(argv=None):
    p = argparse.ArgumentParser(description='Does head merge into base? Exit 0 success, 1 failure (conflict '
                                            'left or a name defined twice), 2 error.')
    p.add_argument('--base', required=True, help='tip of the branch to merge into')
    p.add_argument('--head', required=True, help='head commit of the pull request')
    p.add_argument('--repo', default='.', help='git repository (default: the current folder)')
    try:
        a = p.parse_args(argv)
    except SystemExit as e:
        if e.code:
            say('merge check: error: bad arguments')
            return ERROR
        raise
    for k in REPO_VARS + TOKEN_VARS:
        os.environ.pop(k, None)                       # every git call names its repo with -C
    work = Path(tempfile.mkdtemp(prefix='merge-check-'))
    try:
        return check(a.base, a.head, a.repo, work)
    except Error as e:
        say(f'merge check: error: {clean(str(e).replace(chr(10), " | "))}')
        return ERROR
    except Exception as e:                            # never success when something broke
        say(f'merge check: error: {e.__class__.__name__}: {clean(e)}')
        return ERROR
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == '__main__':
    sys.exit(main())
