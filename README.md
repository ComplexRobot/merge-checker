# merge-checker

A GitHub Action that answers one question: can this pull request's commits be replayed onto the tip of its base branch?

It replays the commits of `base..head`, oldest first, one at a time, onto the base tip in a scratch clone. Where git leaves a file in conflict, Weave and then Mergiraf try that file. A resolver's result counts only when it passes a gate: no conflict markers left, the file still parses (Python, YAML, JSON, shell), no Python function or class newly defined twice, and its lines are exactly the lines of both sides minus the common base. Nothing changes in the checkout. The check creates no ref, makes no commit you can see and pushes nothing.

## Workflow example

```yaml
name: Merge check
on: pull_request_target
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

On a pull request event the action takes `refs/remotes/origin/<base branch>` as fetched by `actions/checkout` for the base, and the pull request's head commit for the head. When the checkout lacks the head commit, the action fetches `refs/pull/<number>/head`. The optional inputs `base` and `head` override both.

The action runs `merge_check.py` from this repository, never code from the pull request. It needs no token. Its only network calls are that fetch and the download of the two binaries. It writes nothing outside `$RUNNER_TEMP/merge-checker`.

## Green and red

- Green: every commit replays with no conflict left. The last line is `merge check: success: ...` with the counts.
- Red, exit 1: a commit leaves a conflict. The check stops at that commit and prints each conflicted file with its number of conflict blocks and what each resolver did. The last line is `merge check: failure: ...`.
- Red, exit 2: the check could not run. The last line starts with `merge check: error:`. Causes: a binary is missing or its sha256 differs from tools.lock, PyYAML cannot be imported, a commit is missing, `base..head` holds a merge commit, or the folder is not a git repository. A check that could not run never reports success.

An empty `base..head` is a success with "nothing to replay".

## Exit codes

| code | meaning |
|---|---|
| 0 | success |
| 1 | failure: a conflict is left |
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
