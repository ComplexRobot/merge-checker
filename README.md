# merge-tool

`merge.py` replays agent commits onto a branch one at a time. Before it stops for a person or an agent, it lets Weave and Mergiraf try each conflict, and a gate rejects any automatic result that drops or doubles lines. Each change lands as one single-parent commit that keeps the builder's message, author and author date.

It has two modes:

- **Local mode** (works today): `merge.py --project NAME SHA ...` cherry-picks builder commits onto a project checkout, runs the project's checks and pushes once. [MERGE.txt](MERGE.txt) documents the exit codes, config keys and the steps an agent takes after a stop.
- **PR mode** (being built): each builder commit goes in through a pull request. The workflow builds the one commit K that would land, the tests run on K, and an agent lands the PRs one at a time in the order the orchestrator gives. So far only `ci merge` exists. The other `ci` and `pr` commands exit 1 with "not built".

Python 3.11 or newer, standard library only. Git 2.28 or newer.

## `merge.py ci merge`

```
merge.py ci merge --main M --head H --original C [--repo DIR] [--config FILE]
                  [--json PATH|-] [--work DIR] [--ref REF] [--mergiraf PATH] [--weave PATH]
```

- `M` is the commit to replay onto: main's tip, or another PR's candidate.
- `H` is the PR head. `C` is the builder's commit: it has one parent and is in H's history.
- The base is the one merge base of M and H. The tool commits H's tree on that base, then cherry-picks that commit onto M in a scratch clone of `--repo`. The cherry-pick runs the same steps as local mode: automatic first pass, gate, duplicate-name check.
- K gets the replayed tree and one parent, M. Its message, author and author date come from C. If the PR has an `amend! ` commit, the newest one supplies the message instead, the way git's autosquash does it. The committer comes from the settings `committer` key, then from `identity_check.committer`, then from C.
- The settings are read from `.github/merge-tool.json` in M's tree, never from the PR. A PR cannot change the resolver commands that run on it.
- The scratch clone is deleted at the end unless `--work` names an empty folder to keep it in. `--ref` stores K in `--repo` under that ref.

Exit codes: 0 K built (stdout holds only K), 1 error, 2 refused (unknown commit, C not in H, C with two parents, H already in M, nothing to land, bad settings), 3 conflict left (blocks in the record's `conflicts`, also printed to stderr), 6 K failed its own checks, 13 a def or class name newly defined twice.

`--json` writes the audit record; `-` sends it to stdout in place of K. Fields: `schema` (1), `kind`, `status`, `exit`, `message`, `main`, `head`, `original`, `base`, `change` (the commit with H's tree on the base), `k`, `replayed` (false when the base is M), `message_from`, `subject`, `author`, `committer`, `settings_from`, `settings`, `versions`, `audit` (`patch_id_orig`, `patch_id_new`, `identical`, `changed`, `file_diffs`), `conflicted`, `auto_resolved`, `gate`, `choices`, `names`, `conflicts`, `ref`, `work`, `started`, `seconds`. Progress lines go to stderr.

## Settings file `.github/merge-tool.json`

All keys are optional. An unknown key is refused.

| key | default | meaning |
|---|---|---|
| `resolvers` | Weave, then Mergiraf | ordered resolver list as in MERGE.txt; `null` or `[]` turns the first pass off |
| `treat_as` | `{}` | parse a file as another type, e.g. `{"build.py.txt": ".py"}` |
| `identity_check` | `null` | `{"author": "Name <email>", "committer": "Name <email>"}` |
| `committer` | `null` | committer of K |
| `branch_prefix` | `"agent/"` | prefix of PR and candidate branches |
| `test_workflows` | `[]` | workflow files that test a candidate |
| `prune` | 24, 24, 7 | `candidate_hours`, `branch_hours`, `stale_pr_days` |

## Setup action

```yaml
- uses: ComplexRobot/merge-tool@<full commit sha>   # vX.Y.Z
```

The action downloads the archives pinned in [tools.lock](tools.lock) and checks the sha256 of each archive and each binary. Any mismatch fails the step. On a cache hit it still checks the binaries. It puts `merge.py` on PATH and sets `MERGE_TOOL_WEAVE` and `MERGE_TOOL_MERGIRAF`. Output: `bin-dir`.

tools.lock pins Weave 0.7.1, whose archive hash is in the release's `checksums.txt`, and Mergiraf 0.20.0, which publishes no checksum, so its values are hashes of the copy tested here. Only `linux-x86_64` has entries. On macOS, Windows or Linux on ARM the action exits 2 with "no entry".

## Tests

```
python3 -B -m unittest discover -s tests -p '*_tests.py'
```

`tests/core_tests.py` covers the new code and the local mode. `tests/corpus_tests.py` runs one real `ci merge` per case in `tests/corpus/`: clean replay, conflict left, automatic resolution accepted, automatic resolution rejected by the gate, name defined twice, and a branch that already holds a resolution commit. `tests/tools_tests.py` covers tools.lock, `setup_tools.py` and the workflow files. The corpus needs the two binaries. Point `MERGE_TOOL_WEAVE` and `MERGE_TOOL_MERGIRAF` at them, or the two cases that need them are skipped. With `MERGE_TOOL_REQUIRE_BINARIES=1`, a missing binary fails those cases. The Self-test workflow sets that.

Test modules are named `*_tests.py`, not `test_*.py`, because a cleanup tool on the machine where this was written deletes files named `test_*.py`.

[STOPS.md](STOPS.md) logs silent merge errors and what was changed so they cannot happen again.

## License

AGPL-3.0, see [LICENSE](LICENSE).
