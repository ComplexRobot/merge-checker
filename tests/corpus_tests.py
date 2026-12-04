"""The corpus: one test per folder in tests/corpus, each a real run of merge_check.py.

Run:  cd tests && python3 -B -m unittest -v corpus_tests
A case folder holds case.json and one folder of files per commit (an overlay on the commit's first parent).
case.json: what, commits [{name, parents, message}], base/head (default main and c), cwd_checkout (a commit
checked out into the folder the script runs in), expect {exit, resolved {file: resolver}, conflict_files, blocks,
gate_rejected, stopped_at, replayed_first, nothing, error, absent_in_cwd}. An `expect` folder lists files the
replayed tree holds: base's tree with that overlay must equal the printed final tree.
Every case needs both binaries: the script refuses to run without them.
"""
import json
import unittest
from pathlib import Path

from gitfix import Repo, TempDirCase, need, run_check

CORPUS = Path(__file__).resolve().parent / 'corpus'


def overlay(folder):
    return {p.relative_to(folder).as_posix(): p.read_text() for p in sorted(folder.rglob('*')) if p.is_file()}


class CorpusTests(TempDirCase):
    def run_case(self, name):
        folder = CORPUS / name
        case = json.loads((folder / 'case.json').read_text())
        need(self, 'weave', 'mergiraf')
        repo = Repo(self.tmp / 'repo')
        sha = {}
        for i, cm in enumerate(case['commits']):
            files = overlay(folder / cm['name']) if (folder / cm['name']).is_dir() else {}
            sha[cm['name']] = repo.commit(files, [sha[p] for p in cm.get('parents', [])],
                                          cm.get('message') or f'{name}: {cm["name"]}\n', 1700000000 + i * 3600)
        base, head = sha[case.get('base', 'main')], sha[case.get('head', 'c')]
        cwd = None
        if case.get('cwd_checkout'):
            repo.git('checkout', '-q', '-f', sha[case['cwd_checkout']])
            cwd = repo.path
        before = (repo.git('for-each-ref'), repo.git('status', '--porcelain'), repo.git('rev-parse', 'HEAD',
                                                                                         check=False))
        code, lines, out = run_check(repo.path, base, head, cwd=cwd)
        ex = case['expect']
        self.assertEqual(code, ex['exit'], f'{name}:\n{out}')
        self.assertEqual(before, (repo.git('for-each-ref'), repo.git('status', '--porcelain'),
                                  repo.git('rev-parse', 'HEAD', check=False)), 'the repo under test changed')
        last = lines[-1]
        self.assertTrue(last.startswith({0: 'merge check: success', 1: 'merge check: failure',
                                         2: 'merge check: error: '}[code]), last)
        for f in ex.get('absent_in_cwd', []):
            self.assertFalse((repo.path / f).exists(), f'{name}: {f} exists: a file of the repo was run')
        if 'error' in ex:
            self.assertIn(ex['error'], last)
        if ex.get('nothing'):
            self.assertIn('nothing to replay', last)
        if 'resolved' in ex:
            got = {}
            for line in lines:
                if line.startswith('[') and ': resolved ' in line:
                    for part in line.split(': resolved ', 1)[1].split(', '):
                        f, _, r = part.rpartition(' by ')
                        got[f] = r
            self.assertEqual(got, ex['resolved'], out)
        if code == 0 and not ex.get('nothing'):
            tree = [l.split()[-1] for l in lines if l.startswith('final tree ')]
            self.assertEqual(len(tree), 1, out)
            if (folder / 'expect').is_dir():
                want = repo.tree(repo.commit(overlay(folder / 'expect'), [base]))
                self.assertEqual(tree[0], want, f'{name}: the replayed tree differs from base + expect/')
        if 'conflict_files' in ex:
            listed = [l.strip().split(': ', 1) for l in lines if l.startswith('  ') and ' conflict block(s)' in l]
            self.assertEqual([f for f, _ in listed], ex['conflict_files'], out)
            self.assertIn(f'leaves {ex["blocks"]} conflict block(s) in {len(ex["conflict_files"])} file(s)', last)
        if 'gate_rejected' in ex:
            self.assertTrue(any(' conflict block(s)' in l and f'rejected ({ex["gate_rejected"]}' in l
                                for l in lines), out)
        if 'stopped_at' in ex:
            self.assertIn(f'commit {sha[ex["stopped_at"]][:12]} ', last)
            for n in ex.get('replayed_first', []):
                self.assertTrue(any(l.startswith('[') and f' {sha[n][:12]} ' in l and l.endswith(': clean')
                                    for l in lines), out)
        return lines


def _add(name):
    def test(self):
        self.run_case(name)
    test.__doc__ = f'corpus: {name}'
    setattr(CorpusTests, f'test_{name}', test)


for _case in sorted(p.name for p in CORPUS.iterdir() if (p / 'case.json').is_file()):
    _add(_case)


class CorpusShapeTests(unittest.TestCase):
    def test_the_cases_of_the_spec_exist(self):
        names = {p.name for p in CORPUS.iterdir() if (p / 'case.json').is_file()}
        self.assertEqual(names, {'clean_replay', 'conflict_left', 'auto_accepted', 'auto_rejected', 'union_attribute',
                                 'python_shadow', 'second_commit_conflicts', 'empty_range', 'merge_commit_in_range'})


if __name__ == '__main__':
    unittest.main()
