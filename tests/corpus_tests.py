"""The conflict corpus: one test per folder in tests/corpus, each a real `merge.py ci merge` run.

Run:  cd tests && python3 -B -m unittest -v corpus_tests
A case folder holds case.json and one folder of files per commit (an overlay on the commit's first parent).
case.json: what, commits [{name, parents, message, links {path: target}}], main/head/original (default main, c, c),
cwd_checkout (a commit checked out into the folder merge.py runs in), expect {exit, resolvers, base, replayed,
contains, conflict_files, blocks, block_text, gate_rejected, gate, names_new, refused, resolutions, identical,
changed_by, absent_in_cwd}; an `expect` folder lists files K must hold byte for byte.
Every case needs both binaries: `ci merge` refuses to run a resolver chain whose binaries are missing.
"""
import json
import tempfile
import unittest
from pathlib import Path

from gitfix import AUTHOR, Repo, TempDirCase, need, run_merge

CORPUS = Path(__file__).resolve().parent / 'corpus'


def overlay(folder):
    return {p.relative_to(folder).as_posix(): p.read_text() for p in sorted(folder.rglob('*')) if p.is_file()}


def make_commit(repo, files, links, parents, message, date, tz):
    """Repo.commit with symlinks: `links` {path: target} become entries of mode 120000."""
    index = repo.path / '.git' / 'tmp-index-corpus'
    env = {'GIT_INDEX_FILE': str(index)}
    try:
        if parents:
            repo.git('read-tree', parents[0], env=env)
        for mode, entries in (('100644', files), ('120000', links)):
            for path, content in entries.items():
                blob = repo.git('hash-object', '-w', '--stdin', inp=content.encode())
                repo.git('update-index', '--add', '--cacheinfo', f'{mode},{blob},{path}', env=env)
        tree = repo.git('write-tree', env=env)
    finally:
        index.unlink(missing_ok=True)
    args = ['commit-tree', tree]
    for p in parents:
        args += ['-p', p]
    return repo.git(*args, inp=message.encode(), env={
        'GIT_AUTHOR_NAME': AUTHOR[0], 'GIT_AUTHOR_EMAIL': AUTHOR[1], 'GIT_AUTHOR_DATE': f'{date} {tz}'})


def run_ci_merge(repo, main, head, original, *extra, cwd=None):
    """(exit code, record, stdout, stderr) of `merge.py ci merge`, run in `cwd`."""
    with tempfile.TemporaryDirectory(prefix='mt-json-') as d:
        out = Path(d) / 'rec.json'
        code, so, se = run_merge(['ci', 'merge', '--repo', str(repo.path), '--main', main, '--head', head,
                                  '--original', original, '--json', str(out)] + list(extra),
                                 env={'GITHUB_ACTIONS': ''}, cwd=cwd)
        rec = json.loads(out.read_text()) if out.exists() else None
    return code, rec, so, se


class CorpusTests(TempDirCase):
    def run_case(self, name):
        folder = CORPUS / name
        case = json.loads((folder / 'case.json').read_text())
        need(self, 'weave', 'mergiraf')
        repo = Repo(self.tmp / 'repo')
        sha = {}
        for i, cm in enumerate(case['commits']):
            msg = cm.get('message') or (f'Change of the builder in {name}\n\nIts body, kept on K.\n'
                                        if cm['name'] == 'c' else f'{name}: {cm["name"]}\n')
            files = overlay(folder / cm['name']) if (folder / cm['name']).is_dir() else {}
            sha[cm['name']] = make_commit(repo, files, cm.get('links', {}), [sha[p] for p in cm.get('parents', [])],
                                          msg, 1700000000 + i * 3600, '+0200')
        main, head, orig = (sha[case.get(k, d)] for k, d in (('main', 'main'), ('head', 'c'), ('original', 'c')))
        cwd = None
        if case.get('cwd_checkout'):
            repo.git('checkout', '-q', '-f', sha[case['cwd_checkout']])
            cwd = repo.path
        code, rec, out, err = run_ci_merge(repo, main, head, orig, '--ref', 'refs/heads/candidate', cwd=cwd)
        assert rec is not None, err
        ex = case['expect']
        self.assertEqual(code, ex['exit'], f'{name}: exit {code}, stderr:\n{err}')
        self.assertEqual(rec['exit'], code)
        for f in ex.get('absent_in_cwd', []):
            self.assertFalse((repo.path / f).exists(), f'{name}: {f} exists: a file of the repo was run')
        if 'refused' in ex:
            self.assertIn(ex['refused'], rec['message'])
        if 'gate' in ex:
            self.assertEqual(rec['gate'], ex['gate'])
        if 'resolutions' in ex:
            self.assertEqual([[x['file'], x['how']] for x in rec['resolutions']], ex['resolutions'])
            self.assertTrue(all(x['commit'] == sha['x'] for x in rec['resolutions']))
        if 'identical' in ex:
            self.assertEqual(rec['audit']['identical'], ex['identical'])
        for f, by in ex.get('changed_by', {}).items():
            self.assertTrue(any(x['file'] == f and x['by'].startswith(by) for x in rec['audit']['changed']),
                            rec['audit']['changed'])
        if 'conflicted' in ex:
            self.assertEqual(rec['conflicted'], ex['conflicted'], 'files git left conflicted before the first pass')
        got_resolvers = [x['resolver'] for x in rec['auto_resolved']]
        if 'resolvers' in ex:
            self.assertEqual(got_resolvers, ex['resolvers'], rec['gate'])
        if 'base' in ex:
            self.assertEqual(rec['base'], sha[ex['base']])
        if 'replayed' in ex:
            self.assertEqual(rec['replayed'], ex['replayed'])
        if code == 0:
            k = out.strip()
            self.assertEqual(k, rec['k'])
            self.assertEqual(repo.git('rev-parse', 'refs/heads/candidate'), k)
            hdr, msg = repo.raw(k)
            ohdr, omsg = repo.raw(orig)
            self.assertEqual(hdr['parent'], [main])
            self.assertEqual(hdr['author'], ohdr['author'])
            self.assertEqual(msg, omsg)
            self.assertTrue(hdr['author'][0].startswith(f'{AUTHOR[0]} <{AUTHOR[1]}>'))
            if (folder / 'expect').is_dir():
                for path, text in overlay(folder / 'expect').items():
                    self.assertEqual(repo.show(k, path), text, f'{name}: {path} in K')
            for path, parts in ex.get('contains', {}).items():
                body = repo.show(k, path)
                for part in parts:
                    self.assertEqual(body.count(part), 1, f'{name}: {part!r} in {path}:\n{body}')
        else:
            self.assertIsNone(rec['k'])
        if 'conflict_files' in ex:
            self.assertEqual([f['file'] for f in rec['conflicts']], ex['conflict_files'])
            self.assertEqual(sum(len(f['blocks']) for f in rec['conflicts']), ex['blocks'])
            self.assertEqual(rec['auto_resolved'], [])
        if 'block_text' in ex:
            b = rec['conflicts'][0]['blocks'][0]
            self.assertEqual({k: b[k] for k in ('old', 'base', 'new')}, ex['block_text'])
        if 'gate_rejected' in ex:
            self.assertTrue(any(g['result'].startswith(ex['gate_rejected']) for g in rec['gate']), rec['gate'])
        if 'names_new' in ex:
            self.assertEqual(len(rec['names']['new']), 1, rec['names'])
            self.assertIn(ex['names_new'], rec['names']['new'][0])
        return rec


def _add(name):
    def test(self):
        self.run_case(name)
    test.__doc__ = f'corpus: {name}'
    setattr(CorpusTests, f'test_{name}', test)


for _case in sorted(p.name for p in CORPUS.iterdir() if (p / 'case.json').is_file()):
    _add(_case)


class CorpusShapeTests(unittest.TestCase):
    def test_the_cases_of_the_plan_exist(self):
        names = {p.name for p in CORPUS.iterdir() if (p / 'case.json').is_file()}
        self.assertEqual(names, {'clean_replay', 'conflict_left', 'auto_accepted', 'auto_rejected', 'name_twice',
                                 'tool_resolution', 'hand_merge_commit', 'python_shadow', 'union_attribute',
                                 'symlink_added', 'skip_ci_message', 'settings_command'})


if __name__ == '__main__':
    unittest.main()
