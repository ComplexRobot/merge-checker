# merge-tool

`merge.py` replays agent commits onto a branch one at a time. Before it stops for a person or an agent, it lets Weave and Mergiraf try each conflict, and a gate rejects any automatic result that drops or doubles lines. Each change lands as one single-parent commit that keeps the builder's message, author and author date.

It has two modes:

- **Local mode** (works today): `merge.py --project NAME SHA ...` cherry-picks builder commits onto a project checkout, runs the project's checks and pushes once. [MERGE.txt](MERGE.txt) documents the exit codes, config keys and the steps an agent takes after a stop.
- **PR mode** (being built): each builder commit goes in through a pull request. The workflow builds the one commit K that would land, the tests run on K, and an agent lands the PRs one at a time in the order the orchestrator gives. So far only `ci merge` exists. The other `ci` and `pr` commands exit 1 with "not built".

Python 3.11 or newer (the PR workflow pins 3.14), standard library only; PR mode also needs PyYAML. Git 2.28 or newer.

## `merge.py ci merge`

```
merge.py ci merge --main M --head H [--original C] [--settings-from SHA] [--repo DIR] [--config FILE]
                  [--json PATH|-] [--work DIR] [--ref REF] [--mergiraf PATH] [--weave PATH]
```

- `M` is the commit to replay onto: main's tip, or another PR's candidate.
- `H` is the PR head. `C` is the builder's commit: one parent, in H's history, and its parent is in M's history. Without `--original` the tool takes the oldest commit of H's first-parent chain that is not in M.
- The base is the one merge base of M and H. The tool commits H's tree on that base, then cherry-picks that commit onto M in a scratch clone of `--repo`. The cherry-pick runs the same steps as local mode: automatic first pass, gate, duplicate-name check.
- K gets the replayed tree and one parent, M. Its message, author and author date come from C. If the PR has an `amend! ` commit, the newest one supplies the message instead, the way git's autosquash does it. The committer comes from the settings `committer` key, then from `identity_check.committer`, then from C.
- After K is built, every file that `M..K` changes must be a file that `base..H` changes. Otherwise the exit is 6.
- The settings are read from `.github/merge-tool.json` in the tree of `--settings-from` (default M), never from the PR. `--config FILE` replaces them for local tests only: it is refused when `GITHUB_ACTIONS=true`.
- The scratch clone is deleted at the end unless `--work` names an empty folder to keep it in. `--ref` stores K in `--repo` under that ref.

The tool runs next to a token that can write, so it is strict about what it takes in:

- Refused with exit 2: a change `base..H` that adds or alters a symlink (mode 120000) or a submodule (160000); a landing message that holds `[skip ci]`, `[ci skip]`, `[no ci]`, `[skip actions]`, `[actions skip]` (any case) or a `skip-checks:` line; a C whose parent is not in M's history, because the commits under it would land inside C's one commit; a merge commit in `base..H` unless it is a resolution commit (below); `--config` under `GITHUB_ACTIONS=true`.
- Resolution commits: a commit with two parents is accepted only when its message holds the line `Merge-Tool-Resolution: 1` and its second parent is in M's history. Its lines `Resolved-File: <path> | <how> | sha256=<64 hex>` go into the record's `resolutions`. `audit.identical` is then false, and each path is in `audit.changed` with `by` = `resolution <sha12>: <how>`. Without this the replay of a head that already holds the resolution would compare equal and hide it.
- Fails closed with exit 1 and a message that starts `setup:`: PyYAML cannot be imported, a resolver of the chain has no binary, or a binary's sha256 differs from tools.lock. No resolver is skipped. A binary runs only after its hash matched.
- The scratch clone gets `.git/info/attributes` with `* merge -filter -ident -text -working-tree-encoding !conflict-marker-size` before any checkout. That file wins over every `.gitattributes`, so a line such as `*.py merge=union` (git would take both sides and report no conflict), a filter, `$Id$` expansion, line-end or encoding conversion, or another conflict marker size cannot change what the tool sees.
- Parse checks run in a child `python3 -B -P` whose working folder is an empty temporary folder, with the file on stdin. An `ast.py` or `yaml.py` in the repo or the caller's folder is never imported. Deep nesting (RecursionError, MemoryError) counts as "does not parse". `GH_TOKEN` and `GITHUB_TOKEN` are removed from the environment before anything runs.

Exit codes: 0 K built (stdout holds only K), 1 error (`setup:` for the checks above), 2 refused, 3 conflict left (blocks in the record's `conflicts`, also printed to stderr), 6 K failed its own checks, 13 a def or class name newly defined twice.

`--json` writes the audit record; `-` sends it to stdout in place of K. Fields: `schema` (1), `kind`, `status`, `exit`, `message`, `main`, `head`, `original`, `base`, `change` (the commit with H's tree on the base), `k`, `replayed` (false when the base is M), `message_from`, `subject`, `author`, `committer`, `settings_from`, `settings`, `versions` (`merge.py` sha256, `python`, `pyyaml`, `git`, `platform`, `resolvers`, `weave` and `mergiraf` versions, `weave_sha256`, `mergiraf_sha256`), `audit` (`patch_id_orig`, `patch_id_new`, `identical`, `changed`, `file_diffs`), `resolutions`, `files` (paths `M..K` changes), `tests_needed` (the `test_workflows` files K needs), `conflicted`, `auto_resolved`, `gate`, `choices`, `names`, `conflicts`, `ref`, `work`, `started`, `seconds`. Progress lines go to stderr.

## Settings file `.github/merge-tool.json`

All keys are optional. An unknown key is refused. The file is read from main, and a file that lands there is code that runs in the job with the write token, so it names built-in resolvers and never holds a command. Command templates for resolvers stay in the machine config of local mode.

| key | default | meaning |
|---|---|---|
| `resolvers` | `["weave", "mergiraf"]` | built-in resolvers in order; `[]` or `null` turns the first pass off. An entry with `command` is refused |
| `treat_as` | `{}` | parse a file as another type, e.g. `{"build.py.txt": ".py"}` |
| `identity_check` | `null` | `{"author": "Name <email>", "committer": "Name <email>"}` |
| `committer` | `null` | committer of K |
| `branch_prefix` | `"agent/"` | prefix of PR and candidate branches |
| `main_branch` | `"main"` | the branch PRs land on |
| `test_workflows` | `[]` | workflows that test a candidate: `"tests.yml"`, always needed, or `{"file": "test-action.yml", "paths": ["render.py", "docs/**"]}`, needed only when K changes a matching path (`**` any depth, `*` and `?` within one name) |
| `prune` | 24, 24, 7 | `candidate_hours`, `branch_hours`, `stale_pr_days` |

## Setup action

```yaml
- uses: ComplexRobot/merge-tool@<full commit sha>   # vX.Y.Z
```

The action sets up Python 3.14, downloads the archives pinned in [tools.lock](tools.lock) and checks the sha256 of each archive and each binary. Any mismatch fails the step. On a cache hit it still checks the binaries. Then it installs PyYAML 6.0.3 with `pip --require-hashes`, pinned to the sha256 of the wheel `pyyaml-6.0.3-cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl`. It puts `merge.py` on PATH and sets `MERGE_TOOL_WEAVE` and `MERGE_TOOL_MERGIRAF`. Output: `bin-dir`.

tools.lock pins Weave 0.7.1, whose archive hash is in the release's `checksums.txt`, and Mergiraf 0.20.0, which publishes no checksum, so its values are hashes of the copy tested here. tools.lock covers linux-x86_64 only. On any other platform (macOS, Windows, Linux on ARM) the action stops with exit 2 and "no entry", and `ci merge` stops with `setup:` when its chain needs a binary.

## Tests

```
python3 -B -m unittest discover -s tests -p '*_tests.py'
```

`tests/core_tests.py` covers the new code and the local mode. `tests/corpus_tests.py` runs one real `ci merge` per case in `tests/corpus/`: clean replay, conflict left, automatic resolution accepted, automatic resolution rejected by the gate, name defined twice, a head with the tool's resolution commit, a head with a hand-made merge commit, a tree with `ast.py` and `yaml.py` at its root, `merge=union` in main's `.gitattributes`, a symlink added, a `[skip ci]` message, and a settings file with a resolver command. `tests/tools_tests.py` covers tools.lock, `setup_tools.py` and the workflow files. `ci merge` and the corpus need the two binaries and PyYAML. Point `MERGE_TOOL_WEAVE` and `MERGE_TOOL_MERGIRAF` at the binaries, or those tests are skipped. With `MERGE_TOOL_REQUIRE_BINARIES=1`, a missing binary fails them. The Self-test workflow sets that.

Test modules are named `*_tests.py`, not `test_*.py`, because a cleanup tool on the machine where this was written deletes files named `test_*.py`.

[STOPS.md](STOPS.md) logs silent merge errors and what was changed so they cannot happen again.

## License

AGPL-3.0, see [LICENSE](LICENSE).
