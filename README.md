# merge-checker

A GitHub Action that answers one question: does this pull request merge cleanly into the tip of its base branch?

It simulates one merge of the pull request's head commit into the base tip in a scratch clone (`git merge -s ort --no-commit`), the way the pull request will land. The history between the merge base and the head does not matter: it may hold merge commits, for example when the base branch was merged into the pull request's branch to resolve a conflict. When the base tip is already in the head, there is nothing to merge. When there are several merge bases, git merges them into one virtual base first.

Where git leaves a file in conflict, Weave and then Mergiraf try that file. A resolver's result counts only when it passes a gate: no conflict markers left, the file still parses (Python, YAML, JSON, shell), no Python function or class newly defined twice, and its lines are exactly the lines of both sides minus the common base.

Then the name check looks at every Python file the merge changes, also when git reported no conflict. A file fails when the merged result defines a function or class name twice in one module or class body more often than the base side and the head side each do. Python keeps only the last definition, so the first one silently stops existing. Two branches that each add a test with the same name to one class merge in git with no conflict, and one test stops running. This check catches that. The name `_`, `@overload` stubs and `@x.setter`, `@x.deleter` or `@x.register` on a def named `x` are exempt.

Nothing changes in the checkout. The check creates no ref, makes no commit and pushes nothing.

## Workflow example

```yaml
name: Merge check
on: pull_request
permissions:
  contents: read
jobs:
  merge-check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: ComplexRobot/merge-checker@v1
```

On a `pull_request` or `pull_request_target` event the action takes the base and head commits from the event data (`pull_request.base.sha` and `pull_request.head.sha`). On `pull_request`, `actions/checkout` checks out GitHub's own merge commit; the action does not use it. When the checkout lacks a commit, the action fetches `refs/heads/<base branch>` or `refs/pull/<number>/head`. The optional inputs `base` and `head` override both. The checkout needs the full history (`fetch-depth: 0`): in a shallow clone the merge base is unknown, and the check stops with exit 2.

The action runs `merge_check.py` from this repository, never code from the pull request. It needs no token. Its only network calls are that fetch and the download of the two binaries. It writes nothing outside `$RUNNER_TEMP/merge-checker`.

## Green and red

- Green: the merge leaves no conflict and no name defined twice. The last line is `merge check: success: ...` with the counts, or `merge check: success: nothing to merge` when one commit already contains the other.
- Red, exit 1: the merge leaves a conflict that no resolver settled, or it defines a Python name twice. The lines above list each file with its conflict blocks and what each resolver did, or the name and its line numbers. The last line is `merge check: failure: ...` and names the files, at most five, then "and N more".
- Red, exit 2: the check could not run. The last line starts with `merge check: error:`. Causes: a binary is missing or its sha256 differs from tools.lock, PyYAML cannot be imported, a commit is missing, base and head share no history, the clone is shallow, or the folder is not a git repository. A check that could not run never reports success.

## Exit codes

| code | meaning |
|---|---|
| 0 | success |
| 1 | failure: a conflict is left or a name is defined twice |
| 2 | error: the check could not run |

## Running it elsewhere

```
python3 -B merge_check.py --base <rev> --head <rev> [--repo DIR]
```

It needs Python 3.11 or newer, PyYAML, and the binaries in `MERGE_TOOL_WEAVE` and `MERGE_TOOL_MERGIRAF` (default: `bin/` next to the script). `python3 -B setup_tools.py --dest DIR` downloads the binaries pinned in [tools.lock](tools.lock) and checks the sha256 of each archive and each binary.

## Rules a pull request cannot change

- The scratch clone gets `.git/info/attributes` with `* merge -filter -ident -text -working-tree-encoding !conflict-marker-size` before any checkout. That file wins over every `.gitattributes`, so a line such as `*.py merge=union`, which makes git take both sides and report no conflict, cannot hide a conflict.
- Parse checks run in a child `python3 -B -P` whose working folder is an empty temporary folder, with the file on stdin. An `ast.py` or `yaml.py` in the repository is never imported.
- A binary runs only after its sha256 matched tools.lock.

## Platform

Linux x86-64 only. tools.lock pins Weave 0.7.1 and Mergiraf 0.20.0 for that platform, and the action installs PyYAML 6.0.3 for Python 3.14 pinned by hash. On any other platform the action stops with exit 2.

## Tests

```
python3 -B -m unittest discover -s tests -p '*_tests.py'
```

Set `MERGE_TOOL_WEAVE` and `MERGE_TOOL_MERGIRAF`, or the corpus tests are skipped. With `MERGE_TOOL_REQUIRE_BINARIES=1` a missing binary fails them. Test modules are named `*_tests.py`, not `test_*.py`, because a cleanup tool on the machine where this was written deletes files named `test_*.py`.

## License

AGPL-3.0, see [LICENSE](LICENSE).
