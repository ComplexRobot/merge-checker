"""The conflict corpus: one test per folder in tests/corpus, each a real `merge.py ci merge` run.

Run:  cd tests && python3 -B -m unittest -v corpus_tests
A case folder holds case.json and one folder of files per commit (an overlay on the commit's first parent).
case.json: what, commits [{name, parents}], main/head/original (default main, c, c), needs (binaries),
expect {exit, resolvers, base, replayed, contains, conflict_files, blocks, block_text, gate_rejected, names_new};
an `expect` folder lists files K must hold byte for byte.
"""
import json
import unittest
from pathlib import Path

from gitfix import AUTHOR, Repo, TempDirCase, ci_merge, need

CORPUS = Path(__file__).resolve().parent / 'corpus'


def overlay(folder):
    return {p.relative_to(folder).as_posix(): p.read_text() for p in sorted(folder.rglob('*')) if p.is_file()}


class CorpusTests(TempDirCase):
    def run_case(self, name):
        folder = CORPUS / name
        case = json.loads((folder / 'case.json').read_text())
        need(self, *case.get('needs', []))
        repo = Repo(self.tmp / 'repo')
        sha = {}
        for i, cm in enumerate(case['commits']):
            msg = (f'Change of the builder in {name}\n\nIts body, kept on K.\n' if cm['name'] == 'c'
                   else f'{name}: {cm["name"]}\n')
            sha[cm['name']] = repo.commit(overlay(folder / cm['name']), [sha[p] for p in cm.get('parents', [])],
                                          message=msg, date=1700000000 + i * 3600, tz='+0200')
        main, head, orig = (sha[case.get(k, d)] for k, d in (('main', 'main'), ('head', 'c'), ('original', 'c')))
        code, rec, out, err = ci_merge(repo, main, head, orig, '--ref', 'refs/heads/candidate')
        assert rec is not None, err
        ex = case['expect']
        self.assertEqual(code, ex['exit'], f'{name}: exit {code}, stderr:\n{err}')
        self.assertEqual(rec['exit'], code)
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
    def test_the_six_cases_of_the_plan_exist(self):
        names = {p.name for p in CORPUS.iterdir() if (p / 'case.json').is_file()}
        self.assertEqual(names, {'clean_replay', 'conflict_left', 'auto_accepted', 'auto_rejected', 'name_twice',
                                 'resolution_commit'})


if __name__ == '__main__':
    unittest.main()
